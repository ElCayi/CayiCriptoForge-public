//! Lo que se manda a la API de Bot de Telegram y cómo se lee lo que contesta.
//!
//! La respuesta de `getUpdates` es entrada no fiable: la escribe cualquiera que hable con el bot.
//! Se parsea con `serde_json::Value` (sin `raw_value`), con su límite de anidamiento de 128, y
//! de cada actualización solo se miran unos pocos campos con su tipo exacto.

use serde_json::{Value, json};

/// El texto del botón de los urgentes.
pub const ACK_BUTTON: &str = "Got it";

/// El cuerpo de `sendMessage`: texto plano (sin `parse_mode`), sin vista previa de enlaces, sin
/// sonido si no es urgente y, con `ack`, el botón "Got it" que devuelve `ack` al pulsarlo.
pub fn send_message(chat_id: i64, text: &str, urgent: bool, ack: Option<&str>) -> Vec<u8> {
    let mut body = json!({
        "chat_id": chat_id,
        "text": text,
        "link_preview_options": {"is_disabled": true},
        "disable_notification": !urgent,
    });
    if let Some(data) = ack {
        body["reply_markup"] =
            json!({"inline_keyboard": [[{"text": ACK_BUTTON, "callback_data": data}]]});
    }
    body.to_string().into_bytes()
}

/// El cuerpo de `getUpdates`: sin espera (el bucle ya sondea) y solo pulsaciones de botón. Sin
/// `offset`, Telegram da lo que aún no se confirmó.
pub fn get_updates(offset: Option<i64>, limit: u32) -> Vec<u8> {
    let mut body = json!({"timeout": 0, "limit": limit, "allowed_updates": ["callback_query"]});
    if let Some(offset) = offset {
        body["offset"] = json!(offset);
    }
    body.to_string().into_bytes()
}

/// El cuerpo de `answerCallbackQuery`, para que el botón deje de girar, con lo que verá Cayi.
pub fn answer_callback(query_id: &str, text: &str) -> Vec<u8> {
    json!({"callback_query_id": query_id, "text": text})
        .to_string()
        .into_bytes()
}

/// Lo que contestó Telegram a una llamada.
#[derive(Debug, PartialEq)]
pub enum Reply {
    /// `ok: true`, con su `result`.
    Ok(Value),
    /// Demasiadas llamadas: hay que esperar estos segundos.
    RetryAfter(u64),
    /// Telegram dijo que no a esta llamada (un 4xx que no es 429): reintentarla igual no
    /// cambiará nada pronto. `chat`: el "no" es al bot o al chat (el token, el bot fuera del
    /// grupo, un chat que no existe o que cambió de id), no a este mensaje. Si el grupo pasó a
    /// supergrupo, trae su id nuevo.
    Refused {
        why: String,
        migrate_to: Option<i64>,
        chat: bool,
    },
    /// No llegó una respuesta de Telegram que se entienda (un 5xx, otra cosa que JSON…): es del
    /// camino, no del mensaje.
    Broken(String),
}

/// Lee la respuesta de una llamada a la API.
pub fn reply(bytes: &[u8]) -> Reply {
    let Ok(Value::Object(mut v)) = serde_json::from_slice::<Value>(bytes) else {
        return Reply::Broken("the answer is not a JSON object".into());
    };
    if v.get("ok") == Some(&Value::Bool(true)) {
        return Reply::Ok(v.remove("result").unwrap_or(Value::Null));
    }
    let code = v.get("error_code").and_then(Value::as_i64).unwrap_or(0);
    let parameters = v.get("parameters");
    if code == 429 {
        let wait = parameters
            .and_then(|p| p.get("retry_after"))
            .and_then(Value::as_u64);
        return Reply::RetryAfter(wait.unwrap_or(30).clamp(1, 3600));
    }
    let what = v
        .get("description")
        .and_then(Value::as_str)
        .unwrap_or("no description");
    let why = format!(
        "Telegram error {code}: {}",
        crate::run::printable(what.as_bytes())
    );
    if (400..500).contains(&code) {
        let migrate_to = parameters
            .and_then(|p| p.get("migrate_to_chat_id"))
            .and_then(Value::as_i64);
        let chat = migrate_to.is_some() || about_the_chat(code, what);
        return Reply::Refused {
            why,
            migrate_to,
            chat,
        };
    }
    Reply::Broken(why)
}

/// Dice si un "no" de Telegram es al bot o al chat y no a un mensaje: 401 (el token), 403 (el
/// bot fuera del grupo), 404 (la URL del bot) y los 400 que hablan del chat ("chat not found",
/// "PEER_ID_INVALID", "not enough rights to send text messages to the chat"…).
fn about_the_chat(code: i64, description: &str) -> bool {
    let d = description.to_ascii_lowercase();
    matches!(code, 401 | 403 | 404)
        || (code == 400 && ["chat", "peer_id", "rights"].iter().any(|w| d.contains(w)))
}

/// Una pulsación de botón que viene del usuario que se espera, aún sin comprobar su id.
#[derive(Debug, PartialEq)]
pub struct Press {
    pub query_id: String,
    pub chat_id: i64,
    pub data: String,
}

/// Lee el `result` de `getUpdates`: el siguiente offset y las pulsaciones del usuario `user_id`.
///
/// Todo lo demás (otro usuario, otro tipo de actualización, campos que faltan o con otro tipo)
/// se descarta, pero avanza el offset: Telegram no lo vuelve a mandar. Una entrada sin
/// `update_id` entero no avanza nada.
pub fn presses(result: &Value, user_id: i64) -> (Option<i64>, Vec<Press>) {
    let mut next = None;
    let mut found = Vec::new();
    for update in result.as_array().map(Vec::as_slice).unwrap_or_default() {
        let Some(update_id) = update
            .get("update_id")
            .and_then(Value::as_i64)
            .filter(|u| *u >= 0)
        else {
            continue;
        };
        next = next.max(Some(update_id.saturating_add(1)));
        if let Some(press) = press(update, user_id) {
            found.push(press);
        }
    }
    (next, found)
}

fn press(update: &Value, user_id: i64) -> Option<Press> {
    let query = update.get("callback_query")?;
    if query.get("from")?.get("id")?.as_i64()? != user_id {
        return None;
    }
    let chat_id = query.get("message")?.get("chat")?.get("id")?.as_i64()?;
    let query_id = query.get("id")?.as_str()?;
    let data = query.get("data")?.as_str()?;
    if query_id.is_empty() || query_id.len() > 64 || data.len() > 64 {
        return None;
    }
    Some(Press {
        query_id: query_id.to_string(),
        chat_id,
        data: data.to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_message_is_plain_text_without_preview() {
        let body: Value =
            serde_json::from_slice(&send_message(-5, "a <b> *c*", false, None)).unwrap();
        assert_eq!(
            body,
            json!({"chat_id": -5, "text": "a <b> *c*", "link_preview_options": {"is_disabled": true},
                   "disable_notification": true})
        );
        let urgent: Value =
            serde_json::from_slice(&send_message(-5, "x", true, Some("alarms/ab"))).unwrap();
        assert_eq!(urgent["disable_notification"], json!(false));
        assert_eq!(
            urgent["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
            json!("alarms/ab")
        );
        assert!(urgent.get("parse_mode").is_none());
    }

    #[test]
    fn replies_are_read_strictly() {
        assert_eq!(reply(br#"{"ok":true,"result":[1]}"#), Reply::Ok(json!([1])));
        assert_eq!(
            reply(br#"{"ok":false,"error_code":429,"parameters":{"retry_after":7}}"#),
            Reply::RetryAfter(7)
        );
        assert_eq!(
            reply(br#"{"ok":false,"error_code":400,"description":"Bad\nRequest"}"#),
            Reply::Refused {
                why: "Telegram error 400: Bad Request".into(),
                migrate_to: None,
                chat: false,
            }
        );
        let migrated = br#"{"ok":false,"error_code":400,"description":"Bad Request: group chat was upgraded to a supergroup chat","parameters":{"migrate_to_chat_id":-1001234567890}}"#;
        assert!(matches!(
            reply(migrated),
            Reply::Refused {
                migrate_to: Some(-1001234567890),
                chat: true,
                ..
            }
        ));
        // Hallazgo 4 del revisor 3 (R3-4 = b): un "no" al bot o al chat no es de un mensaje.
        let to_the_chat = [
            &br#"{"ok":false,"error_code":401,"description":"Unauthorized"}"#[..],
            br#"{"ok":false,"error_code":403,"description":"Forbidden: bot was kicked from the group chat"}"#,
            br#"{"ok":false,"error_code":404,"description":"Not Found"}"#,
            br#"{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}"#,
            br#"{"ok":false,"error_code":400,"description":"Bad Request: PEER_ID_INVALID"}"#,
            br#"{"ok":false,"error_code":400,"description":"Bad Request: not enough rights to send text messages to the chat"}"#,
        ];
        for answer in to_the_chat {
            assert!(
                matches!(reply(answer), Reply::Refused { chat: true, .. }),
                "{answer:?}"
            );
        }
        let to_the_message =
            br#"{"ok":false,"error_code":400,"description":"Bad Request: message is too long"}"#;
        assert!(matches!(
            reply(to_the_message),
            Reply::Refused { chat: false, .. }
        ));
        // Lo que no es un "no" de Telegram a este mensaje es un fallo del camino.
        let broken = [
            &b"<html>502</html>"[..],
            b"",
            b"[]",
            br#"{"ok":"true"}"#,
            br#"{"ok":false,"error_code":500,"description":"Internal Server Error"}"#,
            br#"{"ok":false}"#,
        ];
        for junk in broken {
            assert!(matches!(reply(junk), Reply::Broken(_)), "{junk:?}");
        }
    }

    fn update(update_id: Value, from: Value, chat: Value, data: Value) -> Value {
        json!({"update_id": update_id, "callback_query": {"id": "99", "from": {"id": from},
               "message": {"message_id": 1, "chat": {"id": chat}}, "data": data}})
    }

    #[test]
    fn only_presses_from_the_user_come_out_and_everything_moves_the_offset() {
        let result = json!([
            update(json!(10), json!(7), json!(-5), json!("alarms/ab")),
            update(json!(11), json!(8), json!(-5), json!("alarms/ab")),   // otro usuario
            update(json!(12), json!("7"), json!(-5), json!("alarms/ab")), // id en texto
            update(json!(13), json!(7), json!(-5), json!(1)),             // data no es texto
            update(json!(14), json!(7), json!(-5), json!("x".repeat(65))),
            {"update_id": 15, "message": {"text": "hola", "from": {"id": 7}}},
            {"update_id": "16", "callback_query": {}},
            {"callback_query": {}},
            "garbage",
            update(json!(9), json!(7), json!(-6), json!("alarms/cd")),
        ]);
        let (next, found) = presses(&result, 7);
        assert_eq!(next, Some(16));
        assert_eq!(
            found,
            vec![
                Press {
                    query_id: "99".into(),
                    chat_id: -5,
                    data: "alarms/ab".into()
                },
                Press {
                    query_id: "99".into(),
                    chat_id: -6,
                    data: "alarms/cd".into()
                },
            ]
        );
        assert_eq!(presses(&json!({"not": "a list"}), 7), (None, vec![]));
    }

    #[test]
    fn nesting_without_end_is_refused_not_a_crash() {
        let deep = format!(
            "{{\"ok\":true,\"result\":{}{}}}",
            "[".repeat(100_000),
            "]".repeat(100_000)
        );
        assert!(matches!(reply(deep.as_bytes()), Reply::Broken(_)));
    }
}
