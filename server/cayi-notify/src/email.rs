//! El correo que se manda (RFC 5322) y cómo se lee lo que contesta `email.sh`.
//!
//! El mensaje sale solo de `text_pub`, el texto que el productor escribió para el correo
//! (docs/live.md). Aquí no hay direcciones ni contraseña: `From` y `To` los
//! pone el script, que es quien lee la cuenta de su credencial.

use serde_json::Value;

use crate::spool::invisible;

/// Lo más largo que puede ser el asunto, en caracteres: lo que pase va entero en el cuerpo.
const MAX_SUBJECT: usize = 200;
/// Los bytes de texto que caben en una palabra codificada (RFC 2047: 75 caracteres en total, y 76
/// por línea: la primera la comparte con `Subject: `).
const WORD_BYTES: usize = 45;
const FIRST_WORD_BYTES: usize = 39;
/// Los bytes que caben en una línea de base64 del cuerpo (76 caracteres).
const LINE_BYTES: usize = 57;
/// El dominio de `Message-ID` y `List-Id`: `.invalid` no puede ser de nadie (RFC 2606).
const DOMAIN: &str = "cayicriptoforge.invalid";

/// Un correo por escribir. `source` e `id` ya vienen comprobados (`valid_source`, `valid_id`).
#[derive(Debug, Clone, Copy)]
pub struct Mail<'a> {
    pub source: &'a str,
    /// Lo que lo identifica: el mismo correo, si se reintenta, lleva el mismo `Message-ID`.
    pub id: &'a str,
    pub urgent: bool,
    /// Su primera línea hace de asunto; el cuerpo lo lleva entero.
    pub text: &'a str,
    /// La hora del envío, en ms desde 1970 (la cabecera `Date`).
    pub now_ms: u64,
}

impl Mail<'_> {
    /// Escribe el mensaje, sin `From` ni `To`: las cabeceras, una línea vacía y el cuerpo.
    ///
    /// Ninguna cabecera puede ganar una línea desde el sobre: el asunto va codificado entero en
    /// base64 (RFC 2047), y `source` e `id` no admiten más que letras, cifras, `-` y `_`.
    pub fn write(&self) -> Vec<u8> {
        let line = clean(
            self.text
                .lines()
                .find(|l| !clean(l).trim().is_empty())
                .unwrap_or(""),
        );
        let urgent = if self.urgent { "URGENT · " } else { "" };
        let subject: String = format!("[CCF] {} · {urgent}{}", self.source, line.trim())
            .chars()
            .take(MAX_SUBJECT)
            .collect();
        let head = [
            format!("Subject: {}", encoded_words(&subject)),
            format!("Date: {}", rfc5322_date(self.now_ms)),
            format!("Message-ID: <{}.{}@{DOMAIN}>", self.source, self.id),
            format!("List-Id: <{}.{DOMAIN}>", self.source),
            "Auto-Submitted: auto-generated".into(),
            "MIME-Version: 1.0".into(),
            "Content-Type: text/plain; charset=utf-8".into(),
            "Content-Transfer-Encoding: base64".into(),
        ];
        let body: Vec<String> = self.text.lines().map(clean).collect();
        let body = format!("{}\r\n", body.join("\r\n"));
        let mut out = head.join("\r\n");
        out.push_str("\r\n\r\n");
        for chunk in body.as_bytes().chunks(LINE_BYTES) {
            out.push_str(&base64(chunk));
            out.push_str("\r\n");
        }
        out.into_bytes()
    }
}

/// Lee el `text_pub` de un sobre: `Ok(None)` si no lo lleva, y un porqué si no es un texto.
pub fn text_pub(envelope: &Value) -> Result<Option<String>, String> {
    match envelope.get("text_pub") {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) if !clean(text).trim().is_empty() => Ok(Some(text.clone())),
        Some(_) => Err("\"text_pub\" is not a non-empty string".into()),
    }
}

/// Cómo fue un envío, o una entrada en la cuenta.
#[derive(Debug, PartialEq)]
pub enum Reply {
    /// El servidor lo aceptó.
    Ok,
    /// La red, el servidor caído o un 4xx antes de darle el mensaje: es de todos, y pasa.
    Broken(String),
    /// Un "no" a la cuenta, al remitente, al destinatario o a su TLS: es de todos, y no pasa solo.
    Account(String),
    /// El proveedor dice que se llegó a su límite diario: es de todos, y pasa en unas horas.
    Limit(String),
    /// Un "luego" a este mensaje (un 4xx cuando ya lo tenía): Gmail lo usa también por lo que lleva.
    Later(String),
    /// Un "no" a este mensaje (un 5xx cuando ya lo tenía).
    Refused(String),
    /// Se cortó con el mensaje ya dado y sin respuesta: puede que haya llegado.
    Unknown(String),
}

/// Lee la línea de `email.sh`: `smtp=550 status=5.4.5 data=1 curl=8`.
///
/// `smtp` es el último código que dio el servidor; `status`, el ampliado (RFC 3463); `data`, si
/// llegó a pedir el mensaje, y `curl`, su código de salida.
pub fn reply(out: &[u8]) -> Reply {
    let line = crate::run::printable(out);
    let field = |name: &str| {
        line.split(' ')
            .find_map(|w| w.strip_prefix(name)?.strip_prefix('='))
    };
    let number = |name: &str| field(name).and_then(|v| v.parse::<u32>().ok());
    let (Some(curl), Some(smtp), Some(data)) = (number("curl"), number("smtp"), number("data"))
    else {
        return Reply::Broken("email.sh did not say how it went".into());
    };
    if curl == 0 {
        return Reply::Ok;
    }
    let status = field("status").filter(|s| *s != "-");
    let said = match (smtp, status) {
        (0, _) => "no answer".to_string(),
        (_, None) => format!("SMTP {smtp}"),
        (_, Some(status)) => format!("SMTP {smtp} {status}"),
    };
    let why = |what: &str| format!("{what} ({said}, curl {curl})");
    let data = data == 1;
    match (curl, smtp) {
        // El límite de Gmail: "550 5.4.5 Daily user sending limit exceeded", al pedir el envío o
        // con el mensaje ya dado.
        _ if status == Some("5.4.5") => Reply::Limit(why("the daily sending limit")),
        (67 | 94, _) | (_, 530 | 534 | 535 | 538) => {
            Reply::Account(why("the server refuses the login"))
        }
        // Sin TLS o con un certificado que no vale: puede ser otro el que contesta.
        (51 | 60 | 64 | 77 | 83 | 90 | 91, _) => {
            Reply::Account(why("no TLS, or its certificate is not valid"))
        }
        (_, 500..600) if data => Reply::Refused(why("the server refuses this message")),
        (_, 500..600) => Reply::Account(why("the server refuses the sender or the recipient")),
        (_, 400..500) if data => Reply::Later(why("the server puts this message off")),
        (_, 400..500) => Reply::Broken(why("the server asks to try later")),
        (_, 354) => Reply::Unknown(why("cut before the server answered")),
        // Lo aceptó, y lo que falló vino después (la despedida): repetirlo sería mandarlo dos veces.
        (_, 250) if data => Reply::Ok,
        (6, _) => Reply::Broken(why("cannot resolve the server")),
        (7, _) => Reply::Broken(why("cannot connect")),
        (28, _) => Reply::Broken(why("timed out")),
        _ => Reply::Broken(why("the connection failed")),
    }
}

/// Deja una línea con solo lo que se ve: los caracteres de control y los separadores de línea, por
/// un espacio, y los invisibles y los que cambian la dirección del texto, fuera.
///
/// Con ellos, lo que se ve no sería lo que hay: un texto dado la vuelta, o
/// uno entero escrito con las etiquetas de U+E0000, que no se ven.
fn clean(line: &str) -> String {
    let visible = |c: char| match c {
        c if c.is_control() => Some(' '),
        '\u{2028}' | '\u{2029}' => Some(' '),
        c if invisible(c) => None,
        c => Some(c),
    };
    line.chars().filter_map(visible).collect()
}

/// Codifica un texto en base64 (RFC 4648), con su relleno.
fn base64(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for three in bytes.chunks(3) {
        let at = |i: usize| three.get(i).copied().map_or(0, u32::from);
        let bits = at(0) << 16 | at(1) << 8 | at(2);
        for i in 0..4 {
            if i <= three.len() {
                out.push(char::from(ALPHABET[(bits >> (18 - 6 * i) & 63) as usize]));
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// Escribe un texto como palabras codificadas (RFC 2047), una por línea, sin partir un carácter.
fn encoded_words(text: &str) -> String {
    let mut words: Vec<String> = vec![String::new()];
    for c in text.chars() {
        let room = if words.len() == 1 {
            FIRST_WORD_BYTES
        } else {
            WORD_BYTES
        };
        if words[words.len() - 1].len() + c.len_utf8() > room {
            words.push(String::new());
        }
        let last = words.len() - 1;
        words[last].push(c);
    }
    let words: Vec<String> = words
        .iter()
        .map(|w| format!("=?UTF-8?B?{}?=", base64(w.as_bytes())))
        .collect();
    words.join("\r\n ")
}

/// Escribe una hora (ms desde 1970) como la quiere `Date`: `Fri, 18 Dec 2026 13:15:07 +0000`.
fn rfc5322_date(ms: u64) -> String {
    const DAYS: [&str; 7] = ["Thu", "Fri", "Sat", "Sun", "Mon", "Tue", "Wed"]; // 1970 empezó en jueves
    const MONTHS: [&str; 12] = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    let secs = ms / 1000;
    let days = secs / 86_400;
    // De días desde 1970 a fecha, con años que empiezan en marzo (Hinnant, `civil_from_days`).
    let z = days + 719_468;
    let (era, doe) = (z / 146_097, z % 146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = (mp + 2) % 12; // 0 es enero
    let year = yoe + era * 400 + u64::from(month < 2);
    format!(
        "{}, {day:02} {} {year:04} {:02}:{:02}:{:02} +0000",
        DAYS[(days % 7) as usize],
        MONTHS[month as usize],
        secs / 3600 % 24,
        secs / 60 % 60,
        secs % 60,
    )
}

#[cfg(test)]
pub mod tests {
    use serde_json::json;

    use super::*;

    /// Deshace `base64`.
    pub fn unbase64(text: &str) -> Vec<u8> {
        let value = |c: u8| match c {
            b'A'..=b'Z' => c - b'A',
            b'a'..=b'z' => c - b'a' + 26,
            b'0'..=b'9' => c - b'0' + 52,
            b'+' => 62,
            _ => 63,
        };
        let digits: Vec<u8> = text.bytes().filter(|c| *c != b'=').map(value).collect();
        let mut out = Vec::new();
        for four in digits.chunks(4) {
            let bits =
                four.iter().fold(0u32, |b, d| b << 6 | u32::from(*d)) << (6 * (4 - four.len()));
            out.extend_from_slice(&bits.to_be_bytes()[1..four.len()]);
        }
        out
    }

    /// Lee un mensaje escrito: sus cabeceras tal cual, el asunto y el cuerpo ya descodificados.
    pub fn read(message: &[u8]) -> (Vec<String>, String, String) {
        let text = std::str::from_utf8(message).unwrap();
        let (head, body) = text.split_once("\r\n\r\n").unwrap();
        let head = head.replace("\r\n ", " ");
        let lines: Vec<String> = head.split("\r\n").map(String::from).collect();
        let subject = lines.iter().find_map(|l| l.strip_prefix("Subject: "));
        let subject: Vec<u8> = subject
            .unwrap()
            .split(' ')
            .flat_map(|w| {
                let word = w.strip_prefix("=?UTF-8?B?").unwrap();
                unbase64(word.strip_suffix("?=").unwrap())
            })
            .collect();
        let body: String = body.split("\r\n").collect();
        (
            lines,
            String::from_utf8(subject).unwrap(),
            String::from_utf8(unbase64(&body)).unwrap(),
        )
    }

    fn mail(text: &str, urgent: bool) -> Mail<'_> {
        Mail {
            source: "alarms",
            id: "a1b2c3d4e5f60718",
            urgent,
            text,
            now_ms: 1_797_599_707_000,
        }
    }

    const LINE: &str =
        "BTC 15m touch_up 46,500 · high 46,512 · Dec 18, 14h Madrid (15m bar) · a1b2c3d4";

    #[test]
    fn a_message_has_its_headers_and_the_text_for_a_mail() {
        let (head, subject, body) = read(&mail(LINE, true).write());
        assert_eq!(subject, format!("[CCF] alarms · URGENT · {LINE}"));
        assert_eq!(body, format!("{LINE}\r\n"));
        assert_eq!(
            head[1..],
            [
                "Date: Fri, 18 Dec 2026 13:15:07 +0000",
                "Message-ID: <alarms.a1b2c3d4e5f60718@cayicriptoforge.invalid>",
                "List-Id: <alarms.cayicriptoforge.invalid>",
                "Auto-Submitted: auto-generated",
                "MIME-Version: 1.0",
                "Content-Type: text/plain; charset=utf-8",
                "Content-Transfer-Encoding: base64",
            ]
        );
        let quiet = "Recovered 2 alerts while down (no sound):\nBTC 1m …\nBTC 1m …";
        let (_, subject, body) = read(&mail(quiet, false).write());
        assert_eq!(
            subject,
            "[CCF] alarms · Recovered 2 alerts while down (no sound):"
        );
        assert_eq!(body, quiet.replace('\n', "\r\n") + "\r\n");
        // El mismo sobre, otra vez: el mismo Message-ID.
        assert_eq!(mail(LINE, true).write(), mail(LINE, true).write());
    }

    #[test]
    fn nothing_in_the_text_can_add_a_header_or_break_a_line() {
        let long = format!(
            "x\r\nBcc: evil\u{85}\u{0}\ry\n\r\n.\r\n{}",
            "é🔔".repeat(2000)
        );
        for text in [
            long.as_str(),
            LINE,
            "\r\n\r\nBcc: evil\r\n",
            "a\rBcc: evil",
            "",
            "🔔",
        ] {
            let message = mail(text, true).write();
            let written = String::from_utf8(message.clone()).unwrap();
            assert!(written.is_ascii() && written.ends_with("\r\n"));
            assert!(
                written
                    .split("\r\n")
                    .all(|l| l.len() <= 76 && !l.starts_with('.'))
            );
            assert!(!written.replace("\r\n", "").contains(['\r', '\n']));
            let (head, subject, _) = read(&message);
            assert_eq!(head.len(), 8, "{head:?}");
            assert!(subject.chars().count() <= MAX_SUBJECT && !subject.contains(['\r', '\n']));
        }
        let (_, _, body) = read(&mail(&long, true).write());
        assert_eq!(body.matches('🔔').count(), 2000);
    }

    #[test]
    fn what_cannot_be_seen_or_turns_the_text_around_does_not_go_out() {
        // Hallazgo 8 de la revisión del correo. Las etiquetas (U+E0000…) esconden un texto entero.
        let hidden: String = "text"
            .chars()
            .map(|c| char::from_u32(0xe0000 + c as u32).unwrap())
            .collect();
        let text = format!(
            "BTC\u{202e}\u{200b} up\u{2028}now{hidden}\u{feff}\nsecond\u{2066} 🔔\u{fe0f} é·"
        );
        let (_, subject, body) = read(&mail(&text, false).write());
        assert_eq!(subject, "[CCF] alarms · BTC up now");
        assert_eq!(body, "BTC up now\r\nsecond 🔔 é·\r\n");
        // Uno que solo lleva eso no es un texto.
        assert!(text_pub(&json!({"text_pub": "\u{200b}\u{202e}"})).is_err());
    }

    #[test]
    fn base64_and_dates_are_the_standard_ones() {
        // Los vectores de la RFC 4648.
        for (text, coded) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foo", "Zm9v"),
            ("foobar", "Zm9vYmFy"),
        ] {
            assert_eq!(base64(text.as_bytes()), coded);
            assert_eq!(unbase64(coded), text.as_bytes());
        }
        // Los de `date -u -R -d @<s>`.
        for (secs, said) in [
            (0, "Thu, 01 Jan 1970 00:00:00 +0000"),
            (951_782_399, "Mon, 28 Feb 2000 23:59:59 +0000"),
            (951_782_400, "Tue, 29 Feb 2000 00:00:00 +0000"),
            (1_798_761_599, "Thu, 31 Dec 2026 23:59:59 +0000"),
            (1_835_395_200, "Tue, 29 Feb 2028 00:00:00 +0000"),
            (4_107_542_400, "Mon, 01 Mar 2100 00:00:00 +0000"),
        ] {
            assert_eq!(rfc5322_date(secs * 1000), said);
        }
    }

    #[test]
    fn every_way_to_fail_goes_to_its_place() {
        // Lo que dio email.sh con el curl de Debian 13 (8.14.1) y un servidor SMTP falso; el
        // mismo reparto lo prueba con el curl que haya tests/test_cayi_notify_email.py.
        let kind = |line: &str| match reply(format!("{line}\n").as_bytes()) {
            Reply::Ok => "ok",
            Reply::Broken(_) => "broken",
            Reply::Account(_) => "account",
            Reply::Limit(_) => "limit",
            Reply::Later(_) => "later",
            Reply::Refused(_) => "refused",
            Reply::Unknown(_) => "unknown",
        };
        for (line, wanted) in [
            ("smtp=250 status=2.0.0 data=1 curl=0", "ok"),
            ("smtp=250 status=2.0.0 data=1 curl=56", "ok"),
            ("smtp=250 status=2.1.0 data=0 curl=56", "broken"),
            ("smtp=535 status=5.7.8 data=0 curl=67", "account"),
            ("smtp=454 status=4.7.0 data=0 curl=67", "account"),
            ("smtp=550 status=5.4.5 data=0 curl=55", "limit"),
            ("smtp=550 status=5.4.5 data=1 curl=8", "limit"),
            ("smtp=550 status=5.1.1 data=0 curl=55", "account"),
            ("smtp=550 status=5.7.1 data=1 curl=8", "refused"),
            ("smtp=451 status=4.3.0 data=1 curl=8", "later"),
            ("smtp=421 status=4.7.0 data=1 curl=8", "later"),
            ("smtp=421 status=4.3.0 data=0 curl=55", "broken"),
            ("smtp=354 status=- data=1 curl=55", "unknown"),
            ("smtp=354 status=- data=1 curl=28", "unknown"),
            ("smtp=0 status=- data=0 curl=60", "account"),
            ("smtp=250 status=- data=0 curl=64", "account"),
            ("smtp=0 status=- data=0 curl=6", "broken"),
            ("smtp=0 status=- data=0 curl=28", "broken"),
            ("", "broken"),
            ("curl=0", "broken"),
            ("smtp=x status=- data=1 curl=0", "broken"),
        ] {
            assert_eq!(kind(line), wanted, "{line}");
        }
        assert_eq!(
            reply(b"smtp=535 status=5.7.8 data=0 curl=67\n"),
            Reply::Account("the server refuses the login (SMTP 535 5.7.8, curl 67)".into())
        );
    }

    #[test]
    fn an_envelope_without_its_text_for_a_mail_has_no_email() {
        assert_eq!(text_pub(&json!({"text": "secret"})), Ok(None));
        assert_eq!(text_pub(&json!({"text_pub": null})), Ok(None));
        assert_eq!(text_pub(&json!({"text_pub": "a"})), Ok(Some("a".into())));
        for bad in [json!(1), json!(" \n"), json!(["a"])] {
            assert!(text_pub(&json!({"text_pub": bad})).is_err());
        }
    }
}
