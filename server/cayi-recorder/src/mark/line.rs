//! Las líneas del archivo: cómo se escriben, byte a byte como las del grabador de Python, y cómo se
//! leen de vuelta. También saca de un mensaje de Hyperliquid la línea que le toca.

use serde_json::Value;

/// El canal de los precios y la moneda.
const CHANNEL: &str = "activeAssetCtx";
const COIN: &str = "BTC";
/// Los precios del `ctx` que se guardan, con su nombre en la línea. Volumen y open
/// interest cambian cada segundo y no sirven para precios.
const FIELDS: [(&str, &str); 5] = [
    ("markPx", "mark"),
    ("oraclePx", "oracle"),
    ("midPx", "mid"),
    ("premium", "premium"),
    ("funding", "funding"),
];
const MAX_FIELD_CHARS: usize = 40;
/// Lo que se guarda de un motivo, sea nuestro o del servidor.
const MAX_WHY_CHARS: usize = 200;

/// Una línea ya escrita y lo que la cobertura necesita saber de ella.
#[derive(Clone, Debug, PartialEq)]
pub struct Line {
    /// La hora de llegada, en ms Unix.
    pub t: i64,
    pub what: What,
    /// Tal como va en el archivo, con su salto de línea.
    pub text: String,
}

#[derive(Clone, Debug, PartialEq)]
pub enum What {
    /// Unos precios, con su mark.
    Price(Option<String>),
    /// Una comprobación del reloj: el desvío y la ida y vuelta (ms), o None si falló.
    Clock(Option<(i64, i64)>),
    /// El flujo empieza o se corta aquí: `start`, `connect`, `stop`, y `disconnect` con true.
    Break(bool),
    Other,
}

impl Line {
    /// Escribe una línea de evento, con sus campos en este orden.
    pub fn event(t: i64, ev: &str, fields: &[(&str, Value)]) -> Self {
        let mut text = format!("{{\"t\":{t},\"ev\":{}", json(&ev.into()));
        for (name, value) in fields {
            text += &format!(",\"{name}\":{}", json(value));
        }
        text += "}\n";
        let what = match ev {
            "start" | "connect" | "stop" => What::Break(false),
            "disconnect" => What::Break(true),
            _ => What::Other,
        };
        Line { t, what, text }
    }

    /// La línea `clock` de una comprobación: su desvío y su ida y vuelta (ms), o por qué falló.
    pub fn clock(t: i64, check: Result<(i64, i64), String>) -> Self {
        let fields = match &check {
            Ok((skew, rtt)) => vec![("skew_ms", Value::from(*skew)), ("rtt_ms", (*rtt).into())],
            Err(e) => vec![("error", why(e))],
        };
        Line {
            what: What::Clock(check.ok()),
            ..Line::event(t, "clock", &fields)
        }
    }

    /// Lee una línea del archivo; None si está a medias o no es un objeto JSON con su `t`.
    pub fn read(raw: &[u8]) -> Option<Self> {
        let text = std::str::from_utf8(raw.strip_suffix(b"\n")?).ok()?;
        let line: Value = serde_json::from_str(text).ok()?;
        let t = line.get("t")?.as_i64()?;
        let int = |name: &str| line.get(name).and_then(Value::as_i64);
        let what = match line.get("ev").unwrap_or(&Value::Null) {
            Value::Null => What::Price(line.get("mark").and_then(Value::as_str).map(Into::into)),
            Value::String(ev) => match ev.as_str() {
                "clock" => What::Clock(int("skew_ms").zip(int("rtt_ms"))),
                "start" | "connect" | "stop" => What::Break(false),
                "disconnect" => What::Break(true),
                _ => What::Other,
            },
            _ => What::Other,
        };
        Some(Line {
            t,
            what,
            text: format!("{text}\n"),
        })
    }
}

/// Lo que dice un mensaje del servidor.
#[derive(Debug, PartialEq)]
pub enum Message {
    Prices(Line),
    Subscribed,
    /// Un error suyo, en JSON: un salto de línea que mande no puede fingir otra línea.
    Error(String),
    /// Lo demás: los pong.
    Other,
}

/// Lee un mensaje que llegó en `t`; falla si no es JSON o si es de precios y no trae un mark.
///
/// Guarda los textos tal cual (el PC juzga, como con las velas). Un campo que falta o que no es un
/// texto corto queda en null.
pub fn message(payload: &[u8], t: i64) -> Result<Message, String> {
    let message: Value =
        serde_json::from_slice(payload).map_err(|e| format!("JSONDecodeError: {e}"))?;
    match message.get("channel").and_then(Value::as_str) {
        Some(CHANNEL) => {}
        Some("subscriptionResponse") => return Ok(Message::Subscribed),
        Some("error") => {
            let data = json(message.get("data").unwrap_or(&Value::Null));
            return Ok(Message::Error(data));
        }
        _ => return Ok(Message::Other),
    }
    let begins = || repr(&payload[..payload.len().min(200)]);
    let ctx = message
        .get("data")
        .filter(|data| data.get("coin").and_then(Value::as_str) == Some(COIN))
        .and_then(|data| data.get("ctx")?.as_object())
        .ok_or_else(|| format!("ValueError: {CHANNEL} without a {COIN} ctx: {}", begins()))?;
    let short = |value: Option<&Value>| {
        let text = value.and_then(Value::as_str);
        text.filter(|text| text.chars().count() <= MAX_FIELD_CHARS)
            .map_or(Value::Null, Value::from)
    };
    let mut text = format!("{{\"t\":{t}");
    let mut mark = None;
    for (source, name) in FIELDS {
        let value = short(ctx.get(source));
        text += &format!(",\"{name}\":{}", json(&value));
        if let ("mark", Value::String(value)) = (name, value) {
            mark = Some(value);
        }
    }
    let impact = ctx.get("impactPxs").and_then(Value::as_array).map(|both| {
        let both = both.iter().take(2).map(|value| json(&short(Some(value))));
        format!("[{}]", both.collect::<Vec<_>>().join(","))
    });
    text += &format!(",\"impact\":{}}}\n", impact.as_deref().unwrap_or("null"));
    if mark.is_none() {
        return Err(format!(
            "ValueError: {CHANNEL} without a usable markPx: {}",
            begins()
        ));
    }
    let what = What::Price(mark);
    Ok(Message::Prices(Line { t, what, text }))
}

/// Un motivo para una línea, cortado.
pub fn why(text: &str) -> Value {
    text.chars().take(MAX_WHY_CHARS).collect::<String>().into()
}

/// Escribe `value` como `json.dumps` de Python: todo en ASCII, sin espacios.
fn json(value: &Value) -> String {
    let mut out = String::new();
    for c in value.to_string().chars() {
        if c <= '~' {
            out.push(c);
        } else {
            for unit in c.encode_utf16(&mut [0; 2]) {
                out += &format!("\\u{unit:04x}");
            }
        }
    }
    out
}

/// Escribe unos bytes como `repr` de Python: `b'…'`, sin un solo carácter de control.
fn repr(bytes: &[u8]) -> String {
    let mut out = String::from("b'");
    for &b in bytes {
        match b {
            b'\t' => out += "\\t",
            b'\n' => out += "\\n",
            b'\r' => out += "\\r",
            b'\\' | b'\'' => out.extend(['\\', char::from(b)]),
            b' '..=b'~' => out.push(char::from(b)),
            _ => out += &format!("\\x{b:02x}"),
        }
    }
    out + "'"
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mark::tests::{CTX, prices};
    use serde_json::json as value;

    fn line(ctx: &Value) -> Line {
        match message(&prices(ctx), 123) {
            Ok(Message::Prices(line)) => line,
            other => panic!("{other:?}"),
        }
    }

    fn ctx(changes: &Value) -> Value {
        let mut ctx: Value = serde_json::from_str(CTX).unwrap();
        for (name, value) in changes.as_object().unwrap() {
            ctx[name] = value.clone();
        }
        ctx
    }

    #[test]
    fn keeps_only_the_prices_as_text() {
        let line = line(&ctx(&value!({})));
        assert_eq!(
            line.text,
            "{\"t\":123,\"mark\":\"64923.0\",\"oracle\":\"64949.0\",\"mid\":\"64922.5\",\
             \"premium\":\"-0.0004003141\",\"funding\":\"0.0000125\",\
             \"impact\":[\"64922.0\",\"64923.0\"]}\n"
        );
        assert_eq!(line.what, What::Price(Some("64923.0".into())));
        assert_eq!(Line::read(line.text.as_bytes()), Some(line));
    }

    #[test]
    fn the_mark_is_kept_with_all_its_digits() {
        let line = line(&ctx(&value!({"markPx": "64748.25"})));
        assert_eq!(line.what, What::Price(Some("64748.25".into())));
    }

    #[test]
    fn a_missing_or_odd_field_is_null() {
        for (changes, end) in [
            (
                value!({"midPx": null, "premium": "9".repeat(41), "impactPxs": "x"}),
                "\"mid\":null,\"premium\":null,\"funding\":\"0.0000125\",\"impact\":null}\n",
            ),
            (
                value!({"funding": 1, "impactPxs": ["1", 2, "3"]}),
                "\"funding\":null,\"impact\":[\"1\",null]}\n",
            ),
            (value!({"impactPxs": []}), "\"impact\":[]}\n"),
        ] {
            let text = line(&ctx(&changes)).text;
            assert!(text.ends_with(end), "{text}");
        }
    }

    #[test]
    fn prices_without_a_btc_mark_are_bad() {
        let number = prices(&ctx(&value!({"markPx": 64923.0})));
        let error = message(&number, 1).unwrap_err();
        assert!(
            error.starts_with("ValueError: activeAssetCtx without a usable markPx: b'{\"channel")
        );
        for bad in [
            br#"{"channel":"activeAssetCtx","data":{"coin":"ETH"}}"#.as_slice(),
            br#"{"channel":"activeAssetCtx"}"#,
            br#"{"channel":"activeAssetCtx","data":{"coin":"BTC","ctx":[]}}"#,
            b"not json",
            b"\"\xff\"",
            &b"[".repeat(60_000),
        ] {
            let error = message(bad, 1).unwrap_err();
            assert!(!error.contains(char::is_control), "{error}");
        }
    }

    #[test]
    fn other_messages_are_not_prices() {
        for (text, what) in [
            (r#"{"channel":"pong"}"#, Message::Other),
            ("[1]", Message::Other),
            (r#"{"channel":7}"#, Message::Other),
            (
                r#"{"channel":"subscriptionResponse","data":{}}"#,
                Message::Subscribed,
            ),
            // Escapado: un salto de línea del servidor no puede fingir líneas.
            (
                "{\"channel\":\"error\",\"data\":\"bad\\nsubscribed fake \u{e9}\"}",
                Message::Error(r#""bad\nsubscribed fake \u00e9""#.into()),
            ),
        ] {
            assert_eq!(message(text.as_bytes(), 1), Ok(what), "{text}");
        }
    }

    #[test]
    fn writes_like_python() {
        // Lo que da json.dumps(…, separators=(",", ":")).
        let odd = value!("a\"\\/\u{1}\n\t\u{7f}\u{e9}\u{1f600}~");
        assert_eq!(json(&odd), r#""a\"\\/\u0001\n\t\u007f\u00e9\ud83d\ude00~""#);
        for (number, text) in [
            (1.0, "1.0"),
            (0.0, "0.0"),
            (0.9972, "0.9972"),
            (0.0001, "0.0001"),
        ] {
            assert_eq!(json(&value!(number)), text);
        }
        assert_eq!(repr(b"a'\\\"\n\x00\xff"), r#"b'a\'\\"\n\x00\xff'"#);
    }

    #[test]
    fn events_and_the_clock_go_and_come_back() {
        let clock = Line::clock(5, Ok((-7, 300)));
        assert_eq!(
            clock.text,
            "{\"t\":5,\"ev\":\"clock\",\"skew_ms\":-7,\"rtt_ms\":300}\n"
        );
        let failed = Line::clock(5, Err("x".repeat(300)));
        assert!(failed.text.len() < 250 && failed.text.contains("\"error\":\"xxx"));
        for line in [
            clock,
            failed,
            Line::event(6, "start", &[("code", "abc".into()), ("pid", 7.into())]),
            Line::event(7, "disconnect", &[("why", why("Closed: x"))]),
            Line::event(8, "subscribed", &[]),
        ] {
            assert_eq!(Line::read(line.text.as_bytes()).as_ref(), Some(&line));
        }
        for bad in [
            "{\"t\":1}",
            "not json\n",
            "[1]\n",
            "{\"t\":1.5}\n",
            "{\"t\":\"1\"}\n",
            "{}\n",
            "\n",
        ] {
            assert_eq!(Line::read(bad.as_bytes()), None, "{bad:?}");
        }
    }
}
