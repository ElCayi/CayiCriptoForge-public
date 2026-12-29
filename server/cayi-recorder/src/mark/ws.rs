//! El cliente websocket (RFC 6455), lo justo para un servidor y un canal: el saludo y las tramas, con
//! topes antes de leer. No toca la red: recibe y devuelve bytes.

use std::fs::File;
use std::io::{self, Read};

use crate::run::printable;

const GUID: &str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
const MAX_HEADER_BYTES: usize = 8192;
/// Un mensaje de `activeAssetCtx` ocupa unos 320 bytes.
const MAX_MESSAGE_BYTES: usize = 65_536;

const CONTINUATION: u8 = 0;
pub const TEXT: u8 = 1;
const BINARY: u8 = 2;
pub const CLOSE: u8 = 8;
const PING: u8 = 9;
pub const PONG: u8 = 10;

/// Lo que llega entero del servidor.
#[derive(Debug, PartialEq)]
pub enum Received {
    Text(Vec<u8>),
    Binary,
    /// Con su código, si lo trae.
    Close(Option<u16>),
    Ping(Vec<u8>),
    Pong,
}

/// Una clave nueva para el saludo.
pub fn new_key() -> io::Result<String> {
    Ok(base64(&random::<16>()?))
}

/// La petición HTTP que abre el websocket en `host`.
pub fn handshake_request(host: &str, path: &str, key: &str) -> String {
    format!(
        "GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\
         Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
}

/// Busca en `buf` la respuesta al saludo con `key`: devuelve dónde empiezan las tramas, o None si
/// la cabecera aún no ha llegado entera.
pub fn handshake_answer(buf: &[u8], key: &str) -> Result<Option<usize>, String> {
    let end = buf.windows(4).position(|w| w == b"\r\n\r\n");
    if end.unwrap_or(buf.len().saturating_sub(3)) > MAX_HEADER_BYTES {
        return Err(format!(
            "ProtocolError: handshake header longer than {MAX_HEADER_BYTES} bytes"
        ));
    }
    let Some(end) = end else { return Ok(None) };
    check_handshake(&buf[..end], key).map_err(|e| format!("ProtocolError: {e}"))?;
    Ok(Some(end + 4))
}

/// Comprueba que la cabecera acepta el websocket pedido con `key`, sin extensiones.
fn check_handshake(head: &[u8], key: &str) -> Result<(), String> {
    let head = String::from_utf8_lossy(head);
    let mut lines = head.split("\r\n");
    let status = lines.next().unwrap_or_default();
    let good = status.strip_prefix("HTTP/1.1 101");
    if !good.is_some_and(|rest| rest.is_empty() || rest.starts_with(' ')) {
        let status = printable(status.as_bytes(), 100);
        return Err(format!("expected 101, got '{status}'"));
    }
    let mut headers = Vec::new();
    for line in lines {
        let Some((name, value)) = line.split_once(':') else {
            let line = printable(line.as_bytes(), 100);
            return Err(format!("bad header line '{line}'"));
        };
        headers.push((name.trim().to_lowercase(), value.trim()));
    }
    let get = |name: &str| {
        let found = headers.iter().rev().find(|(n, _)| n == name);
        found.map(|(_, value)| *value)
    };
    if !get("upgrade").is_some_and(|v| v.eq_ignore_ascii_case("websocket")) {
        return Err("no Upgrade: websocket".into());
    }
    let mut connection = get("connection").unwrap_or_default().split(',');
    if !connection.any(|v| v.trim().eq_ignore_ascii_case("upgrade")) {
        return Err("no Connection: Upgrade".into());
    }
    if get("sec-websocket-accept") != Some(&accept_for(key)) {
        return Err("wrong Sec-WebSocket-Accept".into());
    }
    // No se pidió ninguna: una extensión cambiaría el significado de los bits RSV.
    if get("sec-websocket-extensions").is_some() || get("sec-websocket-protocol").is_some() {
        return Err("the server chose an extension or subprotocol we did not ask for".into());
    }
    Ok(())
}

/// El `Sec-WebSocket-Accept` que un servidor honrado responde a `key`.
fn accept_for(key: &str) -> String {
    base64(&sha1(format!("{key}{GUID}").as_bytes()))
}

/// Una trama de cliente, enmascarada como exige el protocolo. `payload`, de menos de 64 kB.
pub fn client_frame(opcode: u8, payload: &[u8]) -> io::Result<Vec<u8>> {
    let mask = random::<4>()?;
    let mut frame = vec![0x80 | opcode];
    match u8::try_from(payload.len()) {
        Ok(n) if n < 126 => frame.push(0x80 | n),
        _ => {
            let n = u16::try_from(payload.len()).map_err(io::Error::other)?;
            frame.push(0x80 | 126);
            frame.extend(n.to_be_bytes());
        }
    }
    frame.extend(mask);
    frame.extend(payload.iter().zip(mask.iter().cycle()).map(|(b, m)| b ^ m));
    Ok(frame)
}

/// Junta las tramas del servidor en mensajes y rechaza lo que el protocolo no permite.
///
/// Se le dan los bytes según llegan. Nunca guarda más de un mensaje a medias: la longitud se
/// comprueba antes de esperar el cuerpo.
#[derive(Default)]
pub struct Parser {
    buf: Vec<u8>,
    /// El mensaje en curso, si llegó en fragmentos: su tipo y lo que hay.
    partial: Option<(u8, Vec<u8>)>,
}

impl Parser {
    /// Añade `data` y pasa a `out` los mensajes completos, en orden.
    ///
    /// Los de control salen solos, también entre los fragmentos de otro. Si falla, lo que ya pasó a
    /// `out` es bueno: llegó antes de la trama mala. Tras un error no se puede seguir.
    pub fn feed(&mut self, data: &[u8], out: &mut Vec<Received>) -> Result<(), String> {
        self.buf.extend_from_slice(data);
        let mut at = 0;
        while let Some(used) = self
            .frame(at, out)
            .map_err(|e| format!("ProtocolError: {e}"))?
        {
            at += used;
        }
        self.buf.drain(..at);
        Ok(())
    }

    /// Lee la trama que empieza en `at`; devuelve lo que ocupa, o None si no ha llegado entera.
    fn frame(&mut self, at: usize, out: &mut Vec<Received>) -> Result<Option<usize>, String> {
        let buf = &self.buf[at..];
        let [b0, b1, ..] = *buf else { return Ok(None) };
        let (fin, opcode) = (b0 & 0x80 != 0, b0 & 0x0f);
        if b0 & 0x70 != 0 {
            return Err("RSV bits set without an extension".into());
        }
        if b1 & 0x80 != 0 {
            return Err("masked frame from the server".into());
        }
        if ![CONTINUATION, TEXT, BINARY, CLOSE, PING, PONG].contains(&opcode) {
            return Err(format!("unknown opcode {opcode}"));
        }
        let control = opcode >= CLOSE;
        if control && (b1 > 125 || !fin) {
            return Err("control frame longer than 125 bytes or fragmented".into());
        }
        let (head, len) = match b1 {
            126 => match *buf {
                [_, _, a, b, ..] => (4, u64::from(u16::from_be_bytes([a, b]))),
                _ => return Ok(None),
            },
            127 => match buf.get(2..10).and_then(|n| n.try_into().ok()) {
                Some(n) => (10, u64::from_be_bytes(n)),
                None => return Ok(None),
            },
            n => (2, u64::from(n)),
        };
        if !control {
            match (&self.partial, opcode) {
                (None, CONTINUATION) => {
                    return Err("continuation frame without a message to continue".into());
                }
                (Some(_), TEXT | BINARY) => {
                    return Err("a new message started inside a fragmented one".into());
                }
                _ => {}
            }
        }
        let so_far = match &self.partial {
            Some((_, body)) if !control => body.len(),
            _ => 0,
        };
        let room = MAX_MESSAGE_BYTES - so_far;
        let Some(len) = usize::try_from(len).ok().filter(|len| *len <= room) else {
            return Err(format!("message longer than {MAX_MESSAGE_BYTES} bytes"));
        };
        let Some(payload) = buf.get(head..head + len) else {
            return Ok(None);
        };
        match opcode {
            CLOSE => out.push(Received::Close(
                payload.first_chunk().map(|code| u16::from_be_bytes(*code)),
            )),
            PING => out.push(Received::Ping(payload.to_vec())),
            PONG => out.push(Received::Pong),
            _ => {
                let (_, body) = self.partial.get_or_insert_with(|| (opcode, Vec::new()));
                body.extend_from_slice(payload);
                if fin && let Some((opcode, body)) = self.partial.take() {
                    out.push(match opcode {
                        TEXT => Received::Text(body),
                        _ => Received::Binary,
                    });
                }
            }
        }
        Ok(Some(head + len))
    }
}

fn random<const N: usize>() -> io::Result<[u8; N]> {
    let mut bytes = [0; N];
    File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(bytes)
}

fn base64(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::new();
    for chunk in bytes.chunks(3) {
        let n = chunk.iter().fold(0, |n, b| n << 8 | usize::from(*b)) << (8 * (3 - chunk.len()));
        for i in 0..4 {
            let digit = DIGITS[n >> (18 - 6 * i) & 63];
            out.push(if i <= chunk.len() { digit.into() } else { '=' });
        }
    }
    out
}

/// SHA-1 (FIPS 180-4). El saludo lo pide para saber que el otro habla websocket, no como seguridad.
pub fn sha1(data: &[u8]) -> [u8; 20] {
    let mut h: [u32; 5] = [
        0x6745_2301,
        0xefcd_ab89,
        0x98ba_dcfe,
        0x1032_5476,
        0xc3d2_e1f0,
    ];
    let mut padded = data.to_vec();
    padded.push(0x80);
    padded.resize(padded.len().next_multiple_of(64), 0);
    if data.len() % 64 >= 56 {
        padded.resize(padded.len() + 64, 0);
    }
    let end = padded.len() - 8;
    padded[end..].copy_from_slice(&(data.len() as u64 * 8).to_be_bytes());
    for block in padded.chunks_exact(64) {
        let mut w = [0u32; 80];
        for (word, bytes) in w.iter_mut().zip(block.chunks_exact(4)) {
            *word = bytes.iter().fold(0, |n, b| n << 8 | u32::from(*b));
        }
        for i in 16..80 {
            w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
        }
        let [mut a, mut b, mut c, mut d, mut e] = h;
        for (i, word) in w.iter().enumerate() {
            let (f, k) = match i {
                0..20 => (b & c | !b & d, 0x5a82_7999),
                20..40 => (b ^ c ^ d, 0x6ed9_eba1),
                40..60 => (b & c | b & d | c & d, 0x8f1b_bcdc),
                _ => (b ^ c ^ d, 0xca62_c1d6_u32),
            };
            let next = [a.rotate_left(5), f, e, k, *word];
            (e, d, c, b) = (d, c, b.rotate_left(30), a);
            a = next.into_iter().fold(0, u32::wrapping_add);
        }
        for (sum, n) in h.iter_mut().zip([a, b, c, d, e]) {
            *sum = sum.wrapping_add(n);
        }
    }
    let mut out = [0; 20];
    for (bytes, n) in out.chunks_exact_mut(4).zip(h) {
        bytes.copy_from_slice(&n.to_be_bytes());
    }
    out
}

#[cfg(test)]
pub mod tests {
    use super::*;

    /// Una trama como las de un servidor, sin máscara.
    pub fn server_frame(opcode: u8, payload: &[u8], fin: bool) -> Vec<u8> {
        let mut frame = vec![if fin { 0x80 } else { 0 } | opcode];
        match payload.len() {
            n @ 0..126 => frame.push(u8::try_from(n).unwrap()),
            n @ 126..65_536 => {
                frame.push(126);
                frame.extend(u16::try_from(n).unwrap().to_be_bytes());
            }
            n => {
                frame.push(127);
                frame.extend((n as u64).to_be_bytes());
            }
        }
        frame.extend(payload);
        frame
    }

    fn feed(data: &[u8]) -> (Vec<Received>, Result<(), String>) {
        let mut out = Vec::new();
        let result = Parser::default().feed(data, &mut out);
        (out, result)
    }

    #[test]
    fn joins_fragments_and_lets_control_frames_through_between_them() {
        let data = [
            server_frame(TEXT, b"{\"a\":", false),
            server_frame(PING, b"hi", true),
            server_frame(CONTINUATION, b" 1", false),
            server_frame(CONTINUATION, b"}", true),
            server_frame(PONG, b"", true),
        ];
        let want = [
            Received::Ping(b"hi".to_vec()),
            Received::Text(b"{\"a\": 1}".to_vec()),
            Received::Pong,
        ];
        assert_eq!(feed(&data.concat()), (want.into(), Ok(())));
    }

    #[test]
    fn a_frame_fed_byte_by_byte_is_the_same() {
        for len in [0, 125, 126, 300, MAX_MESSAGE_BYTES] {
            let (mut parser, mut out) = (Parser::default(), Vec::new());
            for b in server_frame(TEXT, &vec![b'x'; len], true) {
                parser.feed(&[b], &mut out).unwrap();
            }
            assert_eq!(out, [Received::Text(vec![b'x'; len])]);
            assert!(parser.buf.is_empty());
        }
    }

    #[test]
    fn rejects_what_the_protocol_does_not_allow() {
        let mut rsv = server_frame(TEXT, b"x", true);
        rsv[0] |= 0x40;
        for (data, error) in [
            (rsv, "RSV"),
            (b"\x81\x81maskx".to_vec(), "masked"),
            (server_frame(PING, &[b'p'; 126], true), "control frame"),
            (server_frame(PING, b"p", false), "control frame"),
            (server_frame(3, b"x", true), "unknown opcode 3"),
            (server_frame(CONTINUATION, b"x", true), "continuation"),
            (
                [
                    server_frame(TEXT, b"a", false),
                    server_frame(TEXT, b"b", true),
                ]
                .concat(),
                "new message",
            ),
        ] {
            let (out, result) = feed(&data);
            let said = result.unwrap_err();
            assert!(
                said.starts_with("ProtocolError: ") && said.contains(error),
                "{said}"
            );
            assert_eq!(out, []);
        }
    }

    #[test]
    fn a_too_long_message_is_rejected_before_its_body_arrives() {
        for len in [MAX_MESSAGE_BYTES as u64 + 1, 1 << 63, u64::MAX] {
            let head = [b"\x81\x7f".as_slice(), &len.to_be_bytes()].concat();
            assert!(feed(&head).1.unwrap_err().contains("longer than"));
        }
        // El tope es del mensaje entero, sumando sus fragmentos.
        let half = vec![b'x'; MAX_MESSAGE_BYTES / 2 + 1];
        let (mut parser, mut out) = (Parser::default(), Vec::new());
        parser
            .feed(&server_frame(TEXT, &half, false), &mut out)
            .unwrap();
        let more = parser.feed(&server_frame(CONTINUATION, &half, true)[..4], &mut out);
        assert!(more.unwrap_err().contains("longer than"));
    }

    #[test]
    fn a_million_empty_fragments_take_no_memory() {
        let (mut parser, mut out) = (Parser::default(), Vec::new());
        parser
            .feed(&server_frame(TEXT, b"", false), &mut out)
            .unwrap();
        let empty = server_frame(CONTINUATION, b"", false).repeat(8192);
        for _ in 0..128 {
            parser.feed(&empty, &mut out).unwrap();
        }
        assert_eq!((parser.partial.unwrap().1.capacity(), out.len()), (0, 0));
    }

    #[test]
    fn what_came_before_a_bad_frame_or_a_close_is_not_lost() {
        let texts = [
            server_frame(TEXT, b"one", true),
            server_frame(TEXT, b"two", true),
        ]
        .concat();
        let want = [Received::Text(b"one".into()), Received::Text(b"two".into())];
        let (out, result) = feed(&[texts.as_slice(), b"\xc1\x01x"].concat());
        assert!(out == want && result.is_err());
        let close = server_frame(CLOSE, &1001u16.to_be_bytes(), true);
        let (out, _) = feed(&[texts, close].concat());
        assert_eq!(out[2], Received::Close(Some(1001)));
        assert_eq!(
            feed(&server_frame(CLOSE, b"", true)).0,
            [Received::Close(None)]
        );
    }

    /// El ejemplo del RFC 6455: "the sample nonce".
    const KEY: &str = "dGhlIHNhbXBsZSBub25jZQ==";

    pub fn answer(key: &str) -> String {
        format!(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\
             Sec-WebSocket-Accept: {}\r\n\r\n",
            accept_for(key)
        )
    }

    #[test]
    fn accepts_the_rfc_example_and_says_where_the_frames_begin() {
        assert_eq!(base64(b"the sample nonce"), KEY);
        assert_eq!(accept_for(KEY), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=");
        let answer = answer(KEY);
        for cut in 0..answer.len() {
            assert_eq!(handshake_answer(&answer.as_bytes()[..cut], KEY), Ok(None));
        }
        let more = [answer.as_bytes(), &[0; 20_000]].concat();
        assert_eq!(handshake_answer(&more, KEY), Ok(Some(answer.len())));
    }

    #[test]
    fn rejects_a_bad_handshake() {
        let good = answer(KEY);
        for (answer, error) in [
            (
                good.replace("101", "200"),
                "expected 101, got 'HTTP/1.1 200 Switching",
            ),
            (good.replace("101 ", "1010 "), "expected 101"),
            (good.replace("s3pP", "AAAA"), "Sec-WebSocket-Accept"),
            (
                good.replace("\r\n\r\n", "\r\nSec-WebSocket-Extensions: x\r\n\r\n"),
                "extension",
            ),
            (
                good.replace("Upgrade: websocket\r\n", ""),
                "Upgrade: websocket",
            ),
            (
                good.replace("Connection: Upgrade", "Connection: close"),
                "Connection",
            ),
            (
                good.replace("Connection: Upgrade", "no colon \x1b[31mhere"),
                "bad header line",
            ),
            ("X".repeat(MAX_HEADER_BYTES + 4), "longer than"),
        ] {
            let said = handshake_answer(answer.as_bytes(), KEY).unwrap_err();
            assert!(
                said.contains(error) && !said.contains(char::is_control),
                "{said}"
            );
        }
    }

    #[test]
    fn the_client_masks_its_frames() {
        for len in [0, 5, 125, 126, 60_000] {
            let payload = vec![b'x'; len];
            let frame = client_frame(TEXT, &payload).unwrap();
            assert_eq!(frame[0], 0x81);
            let head = if len < 126 { 2 } else { 4 };
            assert!(frame[1] & 0x80 != 0 && frame.len() == head + 4 + len);
            let (mask, body) = frame[head..].split_at(4);
            let clear: Vec<u8> = body
                .iter()
                .zip(mask.iter().cycle())
                .map(|(b, m)| b ^ m)
                .collect();
            assert_eq!(clear, payload);
        }
        assert_ne!(new_key().unwrap(), new_key().unwrap());
    }

    #[test]
    fn sha1_and_base64_are_the_standard_ones() {
        let hex =
            |data: &[u8]| -> String { sha1(data).iter().map(|b| format!("{b:02x}")).collect() };
        // Los de FIPS 180, y las longitudes en las que cambia el relleno.
        assert_eq!(hex(b""), "da39a3ee5e6b4b0d3255bfef95601890afd80709");
        assert_eq!(hex(b"abc"), "a9993e364706816aba3e25717850c26c9cd0d89d");
        assert_eq!(
            hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "84983e441c3bd26ebaae4aa1f95129e5e54670f1"
        );
        assert_eq!(
            hex(&[b'a'; 1_000_000]),
            "34aa973cd4c4daa4f61eeb2bdbad27316534016f"
        );
        for (n, want) in SHA1_OF_ZEROS {
            assert_eq!(hex(&vec![0; n]), want, "{n} zeros");
        }
        for (bytes, text) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foob", "Zm9vYg=="),
        ] {
            assert_eq!(base64(bytes.as_bytes()), text);
        }
        assert_eq!(base64(&[0xff, 0xfe, 0xfb]), "//77");
    }

    /// De Python, con hashlib.
    const SHA1_OF_ZEROS: [(usize, &str); 6] = [
        (55, "8e8832c642a6a38c74c17fc92ccedc266c108e6c"),
        (56, "9438e360f578e12c0e0e8ed28e2c125c1cefee16"),
        (63, "0b8bf9fc37ad802cefa6733ec62b09d5f43a1b75"),
        (64, "c8d7d0ef0eedfa82d2ea1aa592845b9a6d4b02b7"),
        (119, "85634f17f58bda0e4f0515dfb68bc1af922a031f"),
        (120, "b110a88a11436b215220486c1081dec2fb0f389a"),
    ];
}
