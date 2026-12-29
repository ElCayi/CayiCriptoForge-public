//! El repartidor de punta a punta, con un script de Telegram falso y un reloj inyectado.

use std::collections::BTreeMap;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::time::{Duration, UNIX_EPOCH};

use serde_json::{Value, json};

use super::*;
use crate::routes::{MAX_AGE_S, Route, Telegram};
use crate::testutil::{FakeClock, TempDir, script};

const USER: i64 = 7;
const CHAT: i64 = -5;
const T0: u64 = 1_765_000_000_000;

/// Una bandeja con su script falso de Telegram (apunta cada llamada en `calls.log`) y el de
/// Healthchecks (`pings.log`).
///
/// El script obedece a unos archivos: `net-down` (todo falla como curl sin red), `send-fail` (lo
/// mismo, solo `sendMessage`), `send-always.json` (la respuesta de cada `sendMessage`),
/// `send.json` y `updates.json` (la respuesta de la llamada siguiente, una vez) y `send-<n>.json`
/// (la del `sendMessage` número n).
struct World {
    dir: TempDir,
    clock: FakeClock,
}

const FAKE_TELEGRAM: &str = r#"
printf '%s ' "$1" >> "$D/calls.log"; cat >> "$D/calls.log"; echo >> "$D/calls.log"
if [ -e "$D/net-down" ]; then echo 'curl: (6) Could not resolve host' >&2; exit 6; fi
case "$1" in
  sendMessage)
    if [ -e "$D/send-fail" ]; then echo 'curl: (7) Failed to connect' >&2; exit 7; fi
    n=$(($(cat "$D/sends" 2>/dev/null || echo 0) + 1)); echo "$n" > "$D/sends"
    if [ -e "$D/send-always.json" ]; then cat "$D/send-always.json"
    elif [ -e "$D/send-$n.json" ]; then cat "$D/send-$n.json"
    elif [ -e "$D/send.json" ]; then cat "$D/send.json"; rm "$D/send.json"
    else echo '{"ok":true,"result":{"message_id":1}}'; fi ;;
  getUpdates)
    if [ -e "$D/updates.json" ]; then cat "$D/updates.json"; rm "$D/updates.json"
    else echo '{"ok":true,"result":[]}'; fi ;;
  answerCallbackQuery) echo '{"ok":true,"result":true}' ;;
  *) exit 2 ;;
esac"#;

impl World {
    fn new(name: &str) -> Self {
        let dir = TempDir::new(name);
        let d = dir.path().display().to_string();
        script(
            dir.path(),
            "telegram.sh",
            &format!("D='{d}'{FAKE_TELEGRAM}"),
        );
        script(
            dir.path(),
            "healthcheck.sh",
            &format!("echo ping >> '{d}/pings.log'"),
        );
        World {
            dir,
            clock: FakeClock::at(T0),
        }
    }

    fn routes(&self) -> Routes {
        let mut sources = BTreeMap::new();
        sources.insert(
            "alarms".into(),
            Route {
                urgent: Some("alarms".into()),
                quiet: Some("alarms".into()),
            },
        );
        sources.insert(
            "incubation".into(),
            Route {
                urgent: None,
                quiet: Some("alarms".into()),
            },
        );
        Routes {
            spool: self.dir.path().join("spool"),
            telegram: Telegram {
                script: self.dir.path().join("telegram.sh"),
                user_id: USER,
                chats: BTreeMap::from([("alarms".to_string(), CHAT)]),
            },
            healthcheck: Some(self.dir.path().join("healthcheck.sh")),
            sources,
            max_age_s: MAX_AGE_S,
        }
    }

    fn notifier(&self) -> Notifier<&FakeClock> {
        Notifier::new(self.routes(), &self.clock)
    }

    /// Deja un sobre escrito ahora (por el reloj falso).
    fn put(&self, source: &str, id: &str, urgent: bool, muted: Option<&str>) {
        self.put_at(source, id, urgent, muted, self.clock.now.get());
    }

    /// Deja un sobre con su mtime a la hora `at` (ms): la edad sale de ahí.
    fn put_at(&self, source: &str, id: &str, urgent: bool, muted: Option<&str>, at: u64) {
        let mut data = json!({"kind": "alert"});
        if let Some(why) = muted {
            data["muted"] = json!(why);
        }
        let env = json!({"v": 1, "id": id, "source": source, "urgent": urgent,
                         "text": format!("BTC 1m touch_up · {id}"), "data": data});
        self.put_raw(source, &format!("{id}.json"), &env.to_string(), at);
    }

    /// Deja, escrito ahora, un sobre con la hora del hecho (`ts`) y su grupo.
    fn put_ts(&self, id: &str, urgent: bool, ts: u64, group: Option<&str>) {
        self.put_ts_at(id, urgent, ts, group, self.clock.now.get());
    }

    /// Lo mismo, con su mtime a la hora `at` (ms).
    fn put_ts_at(&self, id: &str, urgent: bool, ts: u64, group: Option<&str>, at: u64) {
        let mut env = json!({"v": 1, "id": id, "source": "alarms", "urgent": urgent,
                             "text": format!("BTC 1m touch_up · {id}"), "data": {}, "ts": ts});
        if let Some(group) = group {
            env["group"] = json!(group);
        }
        self.put_raw("alarms", &format!("{id}.json"), &env.to_string(), at);
    }

    fn put_raw(&self, source: &str, name: &str, text: &str, at: u64) {
        let dir = self.dir.path().join("spool/outbox").join(source);
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join(name);
        fs::write(&path, text).unwrap();
        let file = fs::File::options().write(true).open(&path).unwrap();
        file.set_modified(UNIX_EPOCH + Duration::from_millis(at))
            .unwrap();
    }

    fn file(&self, name: &str) -> PathBuf {
        self.dir.path().join(name)
    }

    fn flag(&self, name: &str, on: bool) {
        if on {
            fs::write(self.file(name), "").unwrap();
        } else {
            let _ = fs::remove_file(self.file(name));
        }
    }

    fn mark(&self, source: &str, id_kind: &str) -> PathBuf {
        self.dir
            .path()
            .join("spool/state")
            .join(source)
            .join(id_kind)
    }

    /// Las llamadas a Telegram de un método, con lo que recibió cada una por stdin.
    fn calls(&self, method: &str) -> Vec<Value> {
        let log = fs::read_to_string(self.file("calls.log")).unwrap_or_default();
        log.lines()
            .filter_map(|l| l.strip_prefix(&format!("{method} ")))
            .map(|body| serde_json::from_str(body).unwrap())
            .collect()
    }

    fn pings(&self) -> usize {
        fs::read_to_string(self.file("pings.log"))
            .unwrap_or_default()
            .lines()
            .count()
    }

    fn advance(&self, ms: u64) {
        self.clock.advance(ms);
    }

    fn updates(&self, result: Value) {
        fs::write(
            self.file("updates.json"),
            json!({"ok": true, "result": result}).to_string(),
        )
        .unwrap();
    }

    /// Lanza ciclos cada 2 s durante `ms`.
    fn run_for(&self, n: &mut Notifier<&FakeClock>, ms: u64) {
        let end = self.clock.mono.get() + ms;
        while self.clock.mono.get() < end {
            n.cycle();
            self.advance(2_000);
        }
    }
}

fn press(update_id: i64, from: i64, chat: i64, data: &str) -> Value {
    json!({"update_id": update_id, "callback_query": {"id": format!("q{update_id}"),
           "from": {"id": from, "is_bot": false}, "message": {"message_id": 3, "chat": {"id": chat}},
           "data": data}})
}

fn lines_with(n: &Notifier<&FakeClock>, needle: &str) -> usize {
    n.journal
        .lines
        .iter()
        .filter(|l| l.contains(needle))
        .count()
}

#[test]
fn a_quiet_envelope_goes_out_once_without_sound_or_button() {
    let w = World::new("quiet");
    w.put("alarms", "aaaa000000000001", false, None);
    let mut n = w.notifier();
    n.cycle();
    w.advance(3 * REPEAT_MS);
    n.cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0]["chat_id"], json!(CHAT));
    assert_eq!(sent[0]["text"], json!("BTC 1m touch_up · aaaa000000000001"));
    assert_eq!(sent[0]["disable_notification"], json!(true));
    assert_eq!(
        sent[0]["link_preview_options"],
        json!({"is_disabled": true})
    );
    assert!(sent[0].get("reply_markup").is_none() && sent[0].get("parse_mode").is_none());
    assert_eq!(
        fs::read_to_string(w.mark("alarms", "aaaa000000000001.sent")).unwrap(),
        format!("{T0}\n")
    );
}

#[test]
fn a_muted_envelope_never_leaves() {
    let w = World::new("muted");
    w.put("alarms", "aaaa000000000001", true, Some("once"));
    w.put("alarms", "aaaa000000000002", false, Some("recovered"));
    let mut n = w.notifier();
    for _ in 0..3 {
        n.cycle();
        w.advance(REPEAT_MS);
    }
    assert!(w.calls("sendMessage").is_empty());
    assert!(!w.mark("alarms", "aaaa000000000001.sent").exists());
}

#[test]
fn an_envelope_without_a_route_is_not_delivered() {
    let w = World::new("noroute");
    w.put("incubation", "aaaa000000000001", true, None); // incubation no tiene ruta urgente
    w.put("news", "aaaa000000000002", false, None); // news no está en routes.json
    w.put("incubation", "aaaa000000000003", false, None);
    w.notifier().cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0]["text"], json!("BTC 1m touch_up · aaaa000000000003"));
}

#[test]
fn what_is_not_an_envelope_is_said_once_and_does_not_stop_the_rest() {
    // Sondas T5, T7 y T11: un FIFO, un nombre que no es un id, `muted` que no es un motivo.
    let w = World::new("odd");
    let long = "f".repeat(64); // un alarm_sha256 no es un id de sobre
    w.put_raw("alarms", &format!("{long}.json"), "{}", T0);
    w.put_raw("alarms", "2026-12-13.stale-data.json", "{}", T0);
    let fifo = w
        .dir
        .path()
        .join("spool/outbox/alarms/bbbb000000000009.json");
    let made = std::process::Command::new("mkfifo")
        .arg(&fifo)
        .status()
        .unwrap();
    assert!(made.success());
    let muted_false = json!({"v": 1, "id": "cccc000000000001", "source": "alarms",
        "urgent": true, "text": "x", "data": {"muted": false}});
    w.put_raw(
        "alarms",
        "cccc000000000001.json",
        &muted_false.to_string(),
        T0,
    );
    w.put("alarms", "aaaa000000000001", true, None);
    let mut n = w.notifier();
    for _ in 0..3 {
        n.cycle();
        w.advance(2_000);
    }
    let sent = w.calls("sendMessage");
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0]["text"], json!("BTC 1m touch_up · aaaa000000000001"));
    assert_eq!(
        lines_with(&n, &format!("{long}.json: not delivered, not an envelope")),
        1
    );
    assert_eq!(
        lines_with(&n, "2026-12-13.stale-data.json: not delivered"),
        1
    );
    assert_eq!(lines_with(&n, "bbbb000000000009.json: not delivered"), 1);
    assert_eq!(
        lines_with(&n, "cccc000000000001: not delivered, bad envelope"),
        1
    );
}

#[test]
fn an_urgent_envelope_rings_with_a_button_and_repeats_until_got_it() {
    let w = World::new("urgent");
    let id = "bbbb000000000001";
    w.put("alarms", id, true, None);
    let mut n = w.notifier();
    n.cycle();
    w.advance(REPEAT_MS - 1);
    n.cycle();
    assert_eq!(w.calls("sendMessage").len(), 1);
    w.advance(1);
    n.cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(sent.len(), 2);
    assert_eq!(sent[1]["disable_notification"], json!(false));
    let button = &sent[1]["reply_markup"]["inline_keyboard"][0][0];
    assert_eq!(
        button,
        &json!({"text": "Got it", "callback_data": format!("alarms/{id}")})
    );
    w.updates(json!([press(41, USER, CHAT, &format!("alarms/{id}"))]));
    w.advance(10_000);
    n.cycle();
    assert!(w.mark("alarms", &format!("{id}.acked")).exists());
    assert_eq!(
        w.calls("answerCallbackQuery"),
        vec![json!({"callback_query_id": "q41", "text": "OK"})]
    );
    w.advance(10 * REPEAT_MS);
    n.cycle();
    assert_eq!(w.calls("sendMessage").len(), 2);
    // Lo pedido después lleva el offset siguiente, también tras reiniciar.
    w.advance(IDLE_POLL_MS);
    n.cycle();
    assert_eq!(w.calls("getUpdates").last().unwrap()["offset"], json!(42));
    let offset = w.notifier().spool().offset().unwrap();
    assert_eq!(offset.next, 42);
}

#[test]
fn an_urgent_envelope_nobody_confirms_gives_up_after_fifteen_sends() {
    let w = World::new("gaveup");
    let id = "cccc000000000001";
    w.put("alarms", id, true, None);
    let mut n = w.notifier();
    for _ in 0..20 {
        n.cycle();
        w.advance(REPEAT_MS);
    }
    assert_eq!(w.calls("sendMessage").len(), MAX_SENDS);
    let gaveup = fs::read_to_string(w.mark("alarms", &format!("{id}.gaveup"))).unwrap();
    assert_eq!(
        gaveup,
        format!("{} no Got it after 15 sends\n", T0 + WINDOW_MS)
    );
    // Pulsar después no vale, pero se contesta: el botón no se queda girando.
    w.updates(json!([press(50, USER, CHAT, &format!("alarms/{id}"))]));
    n.cycle();
    assert!(!w.mark("alarms", &format!("{id}.acked")).exists());
    assert_eq!(
        w.calls("answerCallbackQuery"),
        vec![json!({"callback_query_id": "q50", "text": "Too late"})]
    );
}

#[test]
fn an_unconfirmed_urgent_rings_again_after_a_stop_within_six_hours_and_after_that_is_told() {
    // Hallazgo 5 del revisor 3 (R3-5), sonda U10: sonó una vez y el repartidor cayó 45 min.
    let w = World::new("u10");
    let (rang, never) = ("cccc000000000002", "cccc000000000003");
    w.put_ts(rang, true, T0, None);
    w.put_ts(never, true, T0, None);
    let state = w.dir.path().join("spool/state/alarms");
    fs::create_dir_all(&state).unwrap();
    fs::write(state.join(format!("{rang}.sent")), format!("{T0}\n")).unwrap();
    w.advance(45 * 60_000);
    let mut n = w.notifier();
    w.run_for(&mut n, WINDOW_MS + 4 * REPEAT_MS);
    let sent = w.calls("sendMessage");
    let rings = |id: &str| {
        sent.iter()
            .filter(|s| s["text"].as_str().unwrap().ends_with(id))
            .filter(|s| s["disable_notification"] == json!(false))
            .count()
    };
    // Los dos suenan, cada uno con su ventana de 30 min desde que vuelve.
    assert_eq!((rings(rang), rings(never)), (MAX_SENDS, MAX_SENDS));
    assert_eq!(
        lines_with(&n, &format!("{rang}: sent (urgent, send 1/15)")),
        1
    );
    // Pasadas las 6 h de Urg-1, ya no suena: se dice en el chat, sin sonido, y se abandona.
    let late = "cccc000000000004";
    w.put_ts(late, true, w.clock.now.get(), None);
    let mut again = w.notifier();
    again.cycle();
    w.advance(URGENT_MAX_DELAY + 60_000);
    let before = w.calls("sendMessage").len();
    let mut third = w.notifier();
    w.run_for(&mut third, 2 * REPEAT_MS);
    let after = w.calls("sendMessage")[before..].to_vec();
    assert_eq!(after.len(), 1, "{after:?}");
    assert_eq!(after[0]["disable_notification"], json!(true));
    assert!(after[0].get("reply_markup").is_none());
    let text = after[0]["text"].as_str().unwrap();
    assert!(
        text.starts_with(TOO_LATE_HEADER) && text.ends_with(late),
        "{text}"
    );
    let gaveup = fs::read_to_string(w.mark("alarms", &format!("{late}.gaveup"))).unwrap();
    assert!(
        gaveup.contains("more than 6 h late: told without sound"),
        "{gaveup}"
    );
}

#[test]
fn every_press_by_cayi_is_answered_and_only_one_on_a_pending_id_counts() {
    let w = World::new("presses");
    let urgent = "dddd000000000001";
    let quiet = "dddd000000000002";
    w.put("alarms", urgent, true, None);
    w.put("alarms", quiet, false, None);
    let mut n = w.notifier();
    n.cycle();
    let mut big = vec![press(60, USER, CHAT, "alarms/eeee000000000009")]; // un id que no existe
    big.push(press(61, 8, CHAT, &format!("alarms/{urgent}"))); // otro usuario
    big.push(press(62, USER, -6, &format!("alarms/{urgent}"))); // otro chat
    big.push(press(63, USER, CHAT, &format!("alarms/{quiet}"))); // no es urgente
    big.push(press(64, USER, CHAT, &format!("incubation/{urgent}"))); // otro source
    big.push(press(65, USER, CHAT, &format!("alarms/../alarms/{urgent}")));
    big.push(json!({"update_id": 66, "callback_query": {"from": {"id": USER}, "data": format!("alarms/{urgent}")}}));
    big.push(json!({"update_id": 67, "message": {"text": "x".repeat(4000)}}));
    w.updates(json!(big));
    w.advance(5_000);
    n.cycle();
    assert!(!w.mark("alarms", &format!("{urgent}.acked")).exists());
    let answers = w.calls("answerCallbackQuery");
    let ids: Vec<&str> = answers
        .iter()
        .map(|a| a["callback_query_id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, ["q60", "q62", "q63", "q64", "q65"]); // las de Cayi; la de otro, no
    assert!(
        answers
            .iter()
            .all(|a| a["text"] == json!("Nothing pending"))
    );
    assert_eq!(n.offset.unwrap().next, 68);
    // Pulsar dos veces: la segunda dice que ya estaba.
    let data = format!("alarms/{urgent}");
    w.updates(json!([
        press(70, USER, CHAT, &data),
        press(71, USER, CHAT, &data)
    ]));
    w.advance(2_000);
    n.cycle();
    let answers = w.calls("answerCallbackQuery");
    assert_eq!(answers[answers.len() - 2]["text"], json!("OK"));
    assert_eq!(
        answers[answers.len() - 1]["text"],
        json!("Already confirmed")
    );
}

#[test]
fn garbage_from_get_updates_is_survived_and_asked_again_one_by_one() {
    let w = World::new("garbage");
    let id = "ffff000000000001";
    w.put("alarms", id, true, None);
    let mut n = w.notifier();
    n.cycle();
    let deep = format!(
        "{{\"ok\":true,\"result\":{}{}}}",
        "[".repeat(50_000),
        "]".repeat(50_000)
    );
    let huge = format!("{{\"ok\":true,\"result\":[\"{}\"]}}", "x".repeat(6 << 20));
    for junk in [
        deep,
        huge,
        "<html>bad gateway</html>".into(),
        "{\"ok\":true,\"result\":".into(),
    ] {
        fs::write(w.file("updates.json"), junk).unwrap();
        w.advance(2_000);
        n.cycle();
        assert_eq!(n.offset, None);
    }
    // Menor 19: tras una respuesta que no se puede leer, se pide de una en una.
    let limits: Vec<Value> = w
        .calls("getUpdates")
        .iter()
        .map(|c| c["limit"].clone())
        .collect();
    assert_eq!(
        limits,
        [json!(100), json!(100), json!(1), json!(1), json!(1)]
    );
    assert!(!w.mark("alarms", &format!("{id}.acked")).exists());
    // Sigue vivo y atento: la pulsación buena de después vale, y vuelve a pedir 100.
    w.updates(json!([press(70, USER, CHAT, &format!("alarms/{id}"))]));
    w.advance(2_000);
    n.cycle();
    assert!(w.mark("alarms", &format!("{id}.acked")).exists());
    w.advance(IDLE_POLL_MS);
    n.cycle();
    assert_eq!(w.calls("getUpdates").last().unwrap()["limit"], json!(100));
}

#[test]
fn an_offset_older_than_six_days_is_not_used_and_a_lower_next_is_taken() {
    // Hallazgo 5 y sonda T9: tras una semana sin pulsaciones, Telegram puede dar ids menores.
    let w = World::new("offset");
    let id = "abab000000000001";
    w.put("alarms", id, true, None);
    let state = w.dir.path().join("spool/state");
    fs::create_dir_all(&state).unwrap();
    let week_ago = T0 - 7 * 86_400_000;
    fs::write(
        state.join("telegram-offset"),
        format!("900000000 {week_ago}\n"),
    )
    .unwrap();
    let mut n = w.notifier();
    n.cycle();
    assert!(w.calls("getUpdates")[0].get("offset").is_none());
    w.updates(json!([press(5000, USER, CHAT, &format!("alarms/{id}"))]));
    w.advance(2_000);
    n.cycle();
    assert!(w.mark("alarms", &format!("{id}.acked")).exists());
    assert_eq!(
        fs::read_to_string(state.join("telegram-offset")).unwrap(),
        format!("5001 {}\n", T0 + 2_000)
    );
    w.advance(IDLE_POLL_MS);
    n.cycle();
    assert_eq!(w.calls("getUpdates").last().unwrap()["offset"], json!(5001));
    // Uno de hace un día sí vale; uno sin hora (de antes), no.
    let day_ago = T0 - 86_400_000;
    fs::write(state.join("telegram-offset"), format!("77 {day_ago}\n")).unwrap();
    w.notifier().cycle();
    assert_eq!(w.calls("getUpdates").last().unwrap()["offset"], json!(77));
    fs::write(state.join("telegram-offset"), "77\n").unwrap();
    w.notifier().cycle();
    assert!(
        w.calls("getUpdates")
            .last()
            .unwrap()
            .get("offset")
            .is_none()
    );
}

#[test]
fn one_message_per_second_per_chat() {
    let w = World::new("rate");
    for k in 1..=3 {
        w.put("alarms", &format!("1111{k:012}"), false, None);
    }
    w.notifier().cycle();
    let mut times: Vec<u64> = (1..=3)
        .map(|k| {
            let sent = fs::read_to_string(w.mark("alarms", &format!("1111{k:012}.sent"))).unwrap();
            sent.trim().parse().unwrap()
        })
        .collect();
    times.sort();
    assert!(
        times.windows(2).all(|p| p[1] - p[0] >= CHAT_GAP_MS),
        "{times:?}"
    );
    assert!(w.clock.slept.get() >= 2 * CHAT_GAP_MS);
}

#[test]
fn dying_between_delivering_and_marking_delivers_again() {
    let w = World::new("die");
    let id = "2222000000000001";
    w.put("alarms", id, false, None);
    let mut n = w.notifier();
    n.die_after_send = true;
    n.cycle();
    assert!(!w.mark("alarms", &format!("{id}.sent")).exists());
    drop(n);
    w.advance(5_000);
    w.notifier().cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(sent.len(), 2);
    assert!(
        sent.iter()
            .all(|s| s["text"].as_str().unwrap().ends_with(id))
    );
    assert!(w.mark("alarms", &format!("{id}.sent")).exists());
}

#[test]
fn a_quiet_envelope_is_not_lost_when_telegram_fails_once() {
    // Hallazgo 1, sonda T1: un 500 y luego bien. Antes se daba por hecho al primer intento.
    let w = World::new("t1");
    let id = "3333000000000001";
    w.put("alarms", id, false, None);
    fs::write(
        w.file("send.json"),
        r#"{"ok":false,"error_code":500,"description":"Internal Server Error"}"#,
    )
    .unwrap();
    let mut n = w.notifier();
    w.run_for(&mut n, 10_000);
    assert_eq!(w.calls("sendMessage").len(), 2);
    assert!(w.mark("alarms", &format!("{id}.sent")).exists());
    // Lo mismo con un 502 de una pasarela, que no es JSON.
    let id = "3333000000000002";
    w.put("alarms", id, false, None);
    fs::write(w.file("send.json"), "<html>502 Bad Gateway</html>").unwrap();
    w.run_for(&mut n, 10_000);
    assert_eq!(w.calls("sendMessage").len(), 4);
    assert!(w.mark("alarms", &format!("{id}.sent")).exists());
}

#[test]
fn the_network_coming_back_is_noticed_in_one_cycle() {
    // Hallazgo 8, sonda T8: la espera es de todos y vuelve a cero con la primera llamada buena.
    let w = World::new("t8");
    let id = "3333000000000003";
    w.put("alarms", id, true, None);
    w.flag("net-down", true);
    let mut n = w.notifier();
    w.run_for(&mut n, 16_000); // los intentos fallidos ya piden esperar más que eso
    assert!(!w.mark("alarms", &format!("{id}.sent")).exists());
    w.flag("net-down", false);
    n.cycle();
    assert!(w.mark("alarms", &format!("{id}.sent")).exists());
    // La caída se dijo una vez, y su vuelta otra.
    assert_eq!(
        lines_with(&n, "Telegram: getUpdates: telegram.sh failed"),
        1
    );
    assert_eq!(lines_with(&n, "Telegram: works again"), 1);
}

#[test]
fn a_no_to_the_chat_gives_nothing_up_and_when_fixed_the_usual_rules_apply() {
    // Hallazgo 4 del revisor 3 (R3-4 = b): el grupo pasó a supergrupo. Lo de ese chat espera, sin
    // ping, y al arreglarlo suena lo que aún está en sus 6 h (Urg-1) y lo demás sale sin sonido.
    let w = World::new("t3");
    let (urgent, quiet, late) = ("4444000000000001", "4444000000000002", "4444000000000003");
    w.put_ts(urgent, true, T0, None);
    w.put("alarms", quiet, false, None);
    w.put_ts(late, true, T0 - URGENT_MAX_DELAY + 600_000, None);
    fs::write(
        w.file("send-always.json"),
        r#"{"ok":false,"error_code":400,"description":"Bad Request: group chat was upgraded to a supergroup chat","parameters":{"migrate_to_chat_id":-1009}}"#,
    )
    .unwrap();
    let mut n = w.notifier();
    w.run_for(&mut n, 2 * WINDOW_MS);
    let tries = w.calls("sendMessage").len();
    assert!((5..40).contains(&tries), "{tries} tries");
    for id in [urgent, quiet, late] {
        assert!(!w.mark("alarms", &format!("{id}.gaveup")).exists());
    }
    assert_eq!(w.pings(), 0); // getUpdates va bien, pero nada llega
    assert_eq!(lines_with(&n, "the chat is now -1009"), 1); // dicho una vez
    w.flag("send-always.json", false);
    w.run_for(&mut n, MAX_RETRY_MS + 4_000);
    let sent = w.calls("sendMessage")[tries..].to_vec();
    let to = |id: &str| -> Vec<&Value> {
        sent.iter()
            .filter(|s| s["text"].as_str().unwrap().ends_with(id))
            .collect()
    };
    assert_eq!(to(urgent)[0]["disable_notification"], json!(false));
    assert_eq!(to(quiet).len(), 1);
    assert_eq!(to(late).len(), 1);
    assert_eq!(to(late)[0]["disable_notification"], json!(true)); // ya pasaba de las 6 h
    assert_eq!(lines_with(&n, "chat -5: works again"), 1);
    w.run_for(&mut n, PING_GAP_MS);
    assert!(w.pings() >= 1);
}

#[test]
fn what_telegram_refuses_is_retried_for_thirty_minutes_then_given_up_and_no_ping_meanwhile() {
    // Hallazgos 1 y 2, sonda T3: un "no" a este mensaje, no al chat.
    let w = World::new("t3-message");
    let (urgent, quiet) = ("4444000000000011", "4444000000000012");
    w.put("alarms", urgent, true, None);
    w.put("alarms", quiet, false, None);
    fs::write(
        w.file("send-always.json"),
        r#"{"ok":false,"error_code":400,"description":"Bad Request: message is too long"}"#,
    )
    .unwrap();
    let mut n = w.notifier();
    w.run_for(&mut n, WINDOW_MS - 10_000);
    let tries = w.calls("sendMessage").len();
    assert!((10..40).contains(&tries), "{tries} tries");
    assert!(!w.mark("alarms", &format!("{urgent}.gaveup")).exists());
    assert_eq!(w.pings(), 0);
    w.run_for(&mut n, 20_000);
    for id in [urgent, quiet] {
        let gaveup = fs::read_to_string(w.mark("alarms", &format!("{id}.gaveup"))).unwrap();
        assert!(
            gaveup.contains("Telegram refused it for 30 min: Telegram error 400"),
            "{gaveup}"
        );
        assert!(!w.mark("alarms", &format!("{id}.sent")).exists());
    }
    assert_eq!(lines_with(&n, "gave up: Telegram refused it"), 2);
    // Sin nada que mandar, el ping vuelve.
    w.run_for(&mut n, PING_GAP_MS);
    assert!(w.pings() >= 1);
}

#[test]
fn healthchecks_hears_only_when_all_is_well_and_once_a_minute() {
    let w = World::new("ping");
    fs::write(w.file("updates.json"), "not json").unwrap();
    let mut n = w.notifier();
    n.cycle(); // getUpdates no vale y no hay nada que mandar: sin ping
    assert_eq!(w.pings(), 0);
    w.advance(IDLE_POLL_MS);
    n.cycle(); // getUpdates vale
    assert_eq!(w.pings(), 1);
    w.put("alarms", "5555000000000001", false, None);
    w.advance(10_000);
    n.cycle(); // un envío aceptado, pero aún no ha pasado el minuto
    assert_eq!(w.pings(), 1);
    w.advance(PING_GAP_MS);
    n.cycle();
    assert_eq!(w.pings(), 2);
    // Telegram no acepta nada durante varios minutos: no hay ping.
    fs::write(w.file("send-fail"), "").unwrap();
    w.put("alarms", "5555000000000002", false, None);
    for _ in 0..5 {
        fs::write(w.file("updates.json"), "not json").unwrap();
        w.advance(PING_GAP_MS);
        n.cycle();
    }
    assert_eq!(w.pings(), 2);
}

#[test]
fn an_outbox_that_cannot_be_listed_stops_the_ping() {
    // Hallazgo 2, sonda T6: sin poder leer la bandeja no se entrega nada; no puede haber ping.
    let w = World::new("t6");
    let outbox = w.dir.path().join("spool/outbox");
    fs::create_dir_all(&outbox).unwrap();
    fs::write(outbox.join("alarms"), "").unwrap(); // un archivo: falla también para root
    let mut n = w.notifier();
    w.run_for(&mut n, 3 * PING_GAP_MS);
    assert_eq!(w.pings(), 0);
    assert_eq!(lines_with(&n, "the alarms outbox: cannot list it"), 1);
    fs::remove_file(outbox.join("alarms")).unwrap();
    w.run_for(&mut n, PING_GAP_MS);
    assert!(w.pings() >= 1);
    assert_eq!(lines_with(&n, "the alarms outbox: works again"), 1);
}

#[test]
fn marks_that_cannot_be_written_still_count_and_got_it_still_works() {
    // Hallazgo 3, sonda T2: antes, un urgente sonaba cada 2 s y "Got it" no lo paraba.
    let w = World::new("t2");
    let id = "6666000000000001";
    let marks = w.dir.path().join("spool/state/alarms");
    fs::create_dir_all(&marks).unwrap();
    fs::set_permissions(&marks, fs::Permissions::from_mode(0o500)).unwrap();
    assert!(
        fs::write(marks.join("probe"), "").is_err(),
        "this test needs a user that file permissions stop (not root)"
    );
    w.put("alarms", id, true, None);
    let mut n = w.notifier();
    assert!(n.preflight().unwrap_err().contains("cannot write in"));
    w.run_for(&mut n, 20_000);
    assert_eq!(w.calls("sendMessage").len(), 1); // el ritmo sigue: cada 2 min, no cada 2 s
    w.run_for(&mut n, REPEAT_MS);
    assert_eq!(w.calls("sendMessage").len(), 2);
    w.updates(json!([press(80, USER, CHAT, &format!("alarms/{id}"))]));
    n.cycle();
    assert_eq!(
        w.calls("answerCallbackQuery"),
        vec![json!({"callback_query_id": "q80", "text": "OK"})]
    );
    w.run_for(&mut n, 3 * REPEAT_MS);
    assert_eq!(w.calls("sendMessage").len(), 2); // confirmado en memoria: no suena más
    assert_eq!(w.pings(), 0); // sin poder escribir no hay ping
    assert_eq!(lines_with(&n, "state/: cannot write"), 1);
    // El disco vuelve: lo de memoria se escribe y el ping también vuelve.
    fs::set_permissions(&marks, fs::Permissions::from_mode(0o755)).unwrap();
    w.run_for(&mut n, PING_GAP_MS);
    assert_eq!(
        fs::read_to_string(w.mark("alarms", &format!("{id}.sent")))
            .unwrap()
            .lines()
            .count(),
        2
    );
    assert!(w.mark("alarms", &format!("{id}.acked")).exists());
    assert!(w.pings() >= 1);
}

#[test]
fn an_old_urgent_does_not_ring_and_a_very_old_one_is_not_delivered() {
    // Hallazgo 4, sonda T4: una bandeja vieja (el repartidor parado, `state/` perdido). Sin `ts`,
    // la edad sale del mtime. Los topes, de sus constantes: cambiarlos no rompe esto.
    let w = World::new("t4");
    let (urgent_max, max) = (URGENT_MAX_DELAY, MAX_AGE_S * 1000);
    let late = "7777000000000001"; // urgente atrasado: no suena
    let fresh = "7777000000000002"; // urgente a tiempo: suena
    let old_urgent = "7777000000000003"; // demasiado viejo: no se entrega
    let old_quiet = "7777000000000004";
    w.put_at("alarms", late, true, None, T0 - urgent_max - 60_000);
    w.put_at("alarms", fresh, true, None, T0 - urgent_max / 2);
    w.put_at("alarms", old_urgent, true, None, T0 - max - 60_000);
    w.put_at("alarms", old_quiet, false, None, T0 - 2 * max);
    let mut n = w.notifier();
    w.run_for(&mut n, 3 * REPEAT_MS);
    let sent = w.calls("sendMessage");
    let texts: Vec<&str> = sent.iter().map(|s| s["text"].as_str().unwrap()).collect();
    // El atrasado sale una vez, sin sonido ni botón; el fresco suena y se repite.
    let late_sends: Vec<&Value> = sent
        .iter()
        .filter(|s| s["text"].as_str().unwrap().ends_with(late))
        .collect();
    assert_eq!(late_sends.len(), 1);
    assert_eq!(late_sends[0]["disable_notification"], json!(true));
    assert!(late_sends[0].get("reply_markup").is_none());
    assert!(texts.iter().filter(|t| t.ends_with(fresh)).count() >= 2);
    for id in [old_urgent, old_quiet] {
        assert!(!texts.iter().any(|t| t.ends_with(id)));
        let gaveup = fs::read_to_string(w.mark("alarms", &format!("{id}.gaveup"))).unwrap();
        let why = format!("older than {MAX_AGE_S} s, not delivered\n");
        assert!(gaveup.ends_with(&why), "{gaveup}");
    }
    let notices: Vec<&&str> = texts.iter().filter(|t| t.contains("older than")).collect();
    assert_eq!(notices, [&stale_text(2, MAX_AGE_S).as_str()]);
    // Tras reiniciar, el atrasado sigue sin sonar (su primer envío ya era tarde).
    let mut again = w.notifier();
    w.run_for(&mut again, 3 * REPEAT_MS);
    let after = w.calls("sendMessage");
    let late_after = after
        .iter()
        .filter(|s| s["text"].as_str().unwrap().ends_with(late))
        .count();
    assert_eq!(late_after, 1);
}

#[test]
fn an_urgent_rings_up_to_six_hours_after_its_ts_and_not_a_ms_more() {
    // Urg-1: la hora la da el sobre (`ts`), no cuándo se escribió.
    let w = World::new("urg1");
    w.put_ts("aaaa000000000011", true, T0 - URGENT_MAX_DELAY, None);
    w.put_ts("aaaa000000000012", true, T0 - URGENT_MAX_DELAY - 1, None);
    let mut n = w.notifier();
    n.cycle();
    let sent = w.calls("sendMessage");
    let rings: Vec<bool> = sent
        .iter()
        .map(|s| s["disable_notification"] == json!(false) && s.get("reply_markup").is_some())
        .collect();
    assert_eq!(rings, [true, false]);
    assert!(
        sent[1]["text"]
            .as_str()
            .unwrap()
            .ends_with("aaaa000000000012")
    );
    assert_eq!(lines_with(&n, "no \"ts\""), 0);
    // Sin `ts`, la edad sale del mtime, y se dice una vez.
    w.put("alarms", "aaaa000000000013", false, None);
    w.run_for(&mut n, 6_000);
    assert_eq!(
        lines_with(
            &n,
            "aaaa000000000013: no \"ts\", its age comes from its mtime"
        ),
        1
    );
}

#[test]
fn of_pending_urgents_of_a_group_only_the_newest_rings_and_the_rest_go_together() {
    // Urg-2: tres atrasados de una alarma (el repartidor estuvo parado) suenan una vez, el
    // último; los otros dos, en un mensaje sin sonido. Otra alarma suena por su cuenta.
    let w = World::new("urg2");
    let hour = 3_600_000;
    w.put_ts("bbbb000000000001", true, T0 - 3 * hour, Some("touch"));
    w.put_ts("bbbb000000000002", true, T0 - 2 * hour, Some("touch"));
    w.put_ts("bbbb000000000003", true, T0 - hour, Some("touch"));
    w.put_ts("bbbb000000000004", true, T0 - 2 * hour, Some("pb"));
    w.put_ts(
        "bbbb000000000005",
        true,
        T0 - URGENT_MAX_DELAY - 1,
        Some("touch"),
    ); // ya no suena
    let mut n = w.notifier();
    n.cycle();
    let sent = w.calls("sendMessage");
    let ringing: Vec<&str> = sent
        .iter()
        .filter(|s| s["disable_notification"] == json!(false))
        .map(|s| s["text"].as_str().unwrap())
        .collect();
    assert_eq!(
        ringing,
        [
            "BTC 1m touch_up · bbbb000000000003",
            "BTC 1m touch_up · bbbb000000000004"
        ]
    );
    let folded: Vec<&str> = sent
        .iter()
        .map(|s| s["text"].as_str().unwrap())
        .filter(|t| t.starts_with("2 earlier"))
        .collect();
    assert_eq!(
        folded,
        [
            "2 earlier urgent alerts, no sound:\nBTC 1m touch_up · bbbb000000000002\nBTC 1m touch_up · bbbb000000000001"
        ]
    );
    assert_eq!(sent.len(), 4); // los dos que suenan, el de los anteriores y el de más de 6 h
    for id in ["bbbb000000000001", "bbbb000000000002"] {
        assert!(w.mark("alarms", &format!("{id}.sent")).exists());
        let gaveup = fs::read_to_string(w.mark("alarms", &format!("{id}.gaveup"))).unwrap();
        assert!(
            gaveup.contains("earlier urgent alerts of its group"),
            "{gaveup}"
        );
    }
    // Tras reiniciar, los anteriores no suenan; el último sigue repitiéndose.
    let mut again = w.notifier();
    w.run_for(&mut again, REPEAT_MS + 2_000);
    let after = &w.calls("sendMessage")[4..];
    assert!(after.iter().all(|s| {
        let t = s["text"].as_str().unwrap();
        t.ends_with("bbbb000000000003") || t.ends_with("bbbb000000000004")
    }));
}

#[test]
fn a_fresh_urgent_rings_alone_over_late_ones_of_its_group() {
    let w = World::new("urg2-fresh");
    w.put_ts("cccc000000000021", true, T0 - 3_600_000, Some("touch"));
    w.put_ts("cccc000000000022", true, T0 - 1_800_000, Some("touch"));
    w.put_ts("cccc000000000023", true, T0, Some("touch"));
    w.notifier().cycle();
    let sent = w.calls("sendMessage");
    let ringing: Vec<&Value> = sent
        .iter()
        .filter(|s| s["disable_notification"] == json!(false))
        .collect();
    assert_eq!(ringing.len(), 1);
    assert!(
        ringing[0]["text"]
            .as_str()
            .unwrap()
            .ends_with("cccc000000000023")
    );
    assert!(
        sent.iter()
            .any(|s| s["text"].as_str().unwrap().starts_with("2 earlier"))
    );
}

#[test]
fn the_earlier_alerts_fit_in_one_message_newest_first() {
    let long = "x".repeat(1000);
    let texts: Vec<&str> = (0..10).map(|_| long.as_str()).collect();
    let text = folded_text(&texts);
    assert!(text.encode_utf16().count() <= MAX_TEXT);
    assert!(text.starts_with("10 earlier urgent alerts, no sound:\n"));
    assert!(
        text.ends_with("\n… and 6 older"),
        "{}",
        &text[text.len() - 30..]
    );
    assert_eq!(folded_text(&["a"]), "1 earlier urgent alert, no sound:\na");
}

#[test]
fn the_stale_message_says_hours_when_it_can() {
    assert_eq!(
        stale_text(2, 86_400),
        "2 envelopes older than 24 h not delivered"
    );
    assert_eq!(
        stale_text(1, 90),
        "1 envelope older than 90 s not delivered"
    );
}

#[test]
fn a_wall_clock_that_jumps_does_not_stall_or_end_an_urgent() {
    // Menor 16, sonda T12: el ritmo va con el reloj monótono.
    let w = World::new("t12");
    let id = "8888000000000001";
    w.put("alarms", id, true, None);
    let state = w.dir.path().join("spool/state/alarms");
    fs::create_dir_all(&state).unwrap();
    // Un `.sent` de una hora en el futuro (el reloj se corrigió hacia atrás)…
    fs::write(
        state.join(format!("{id}.sent")),
        format!("{}\n", T0 + 3_600_000),
    )
    .unwrap();
    let mut n = w.notifier();
    w.run_for(&mut n, REPEAT_MS + 2_000);
    assert_eq!(w.calls("sendMessage").len(), 1); // …cuenta como ahora: repite a los 2 min
    // Un salto de la pared de 30 min hacia delante no lo abandona.
    w.clock.now.set(w.clock.now.get() + WINDOW_MS);
    w.run_for(&mut n, REPEAT_MS);
    assert_eq!(w.calls("sendMessage").len(), 2);
    assert!(!w.mark("alarms", &format!("{id}.gaveup")).exists());
    // Y un `.sent` editado a mano con un número enorme no da la vuelta (menor 22).
    let id = "8888000000000002";
    w.put("alarms", id, true, None);
    fs::write(state.join(format!("{id}.sent")), format!("{}\n", u64::MAX)).unwrap();
    let before = w.calls("sendMessage").len();
    let mut again = w.notifier();
    w.run_for(&mut again, 20_000);
    let after: Vec<Value> = w.calls("sendMessage")[before..].to_vec();
    assert!(
        after
            .iter()
            .all(|s| !s["text"].as_str().unwrap().ends_with(id))
    );
}

#[test]
fn marks_of_envelopes_that_are_gone_are_pruned_at_start_and_once_a_day() {
    // Hallazgo 7: `state/` es solo del repartidor; la poda de sus marcas, también.
    let w = World::new("prune");
    let kept = "9999000000000001";
    w.put("alarms", kept, false, None);
    let state = w.dir.path().join("spool/state/alarms");
    fs::create_dir_all(&state).unwrap();
    for name in [
        "9999000000000002.sent",
        "9999000000000002.acked",
        "notes.txt",
    ] {
        fs::write(state.join(name), "1\n").unwrap();
    }
    let mut n = w.notifier();
    n.cycle();
    assert!(!state.join("9999000000000002.sent").exists());
    assert!(!state.join("9999000000000002.acked").exists());
    assert!(state.join("notes.txt").exists());
    assert!(state.join(format!("{kept}.sent")).exists());
    // El productor poda el sobre: su marca se va al día siguiente, y `done` lo olvida al momento.
    fs::remove_file(
        w.dir
            .path()
            .join(format!("spool/outbox/alarms/{kept}.json")),
    )
    .unwrap();
    w.advance(2_000);
    n.cycle();
    assert!(n.done.is_empty());
    assert!(state.join(format!("{kept}.sent")).exists());
    w.advance(24 * 3_600_000);
    n.cycle();
    assert!(!state.join(format!("{kept}.sent")).exists());
}

#[test]
fn telegram_asking_to_wait_is_obeyed() {
    let w = World::new("429");
    let id = "4444000000000009";
    w.put("alarms", id, false, None);
    fs::write(
        w.file("send.json"),
        r#"{"ok":false,"error_code":429,"parameters":{"retry_after":10}}"#,
    )
    .unwrap();
    let mut n = w.notifier();
    n.cycle();
    w.advance(9_000);
    n.cycle();
    assert_eq!(w.calls("sendMessage").len(), 1);
    w.advance(1_000);
    n.cycle();
    assert_eq!(w.calls("sendMessage").len(), 2);
    assert!(w.mark("alarms", &format!("{id}.sent")).exists());
}

/// Los textos de lo que salió con sonido, en orden.
fn ringing_texts(sent: &[Value]) -> Vec<String> {
    sent.iter()
        .filter(|s| s["disable_notification"] == json!(false))
        .map(|s| s["text"].as_str().unwrap().to_string())
        .collect()
}

#[test]
fn a_ts_in_the_future_is_not_believed() {
    // Hallazgo 1 del revisor 3, sonda U3: un sobre de hace 3 días con `ts` una hora, un año o en
    // ns por delante sonaba con botón. Uno 4 min por delante (el reloj del VPS atrasado), sí.
    let w = World::new("u3");
    let three_days_ago = T0 - 3 * 86_400_000;
    w.put_ts_at(
        "dddd000000000031",
        true,
        T0 + 3_600_000,
        None,
        three_days_ago,
    );
    w.put_ts_at(
        "dddd000000000032",
        true,
        T0 + 365 * 86_400_000,
        None,
        three_days_ago,
    );
    w.put_ts_at(
        "dddd000000000033",
        true,
        T0 * 1_000_000,
        None,
        three_days_ago,
    );
    w.put_ts_at("dddd000000000034", true, T0 + 4 * 60_000, None, T0);
    let mut n = w.notifier();
    w.run_for(&mut n, 10_000);
    let sent = w.calls("sendMessage");
    assert_eq!(ringing_texts(&sent), ["BTC 1m touch_up · dddd000000000034"]);
    assert_eq!(sent.len(), 2);
    assert_eq!(sent[1]["text"], json!(stale_text(3, MAX_AGE_S)));
    for id in ["dddd000000000031", "dddd000000000032", "dddd000000000033"] {
        assert!(w.mark("alarms", &format!("{id}.gaveup")).exists());
    }
    assert_eq!(lines_with(&n, "its \"ts\" is in the future"), 3);
}

#[test]
fn a_ts_in_the_future_does_not_silence_the_real_urgents_of_its_group() {
    // Sonda U3b: un sobre confirmado de hace 10 días, con `ts` 30 días por delante, callaba a los
    // urgentes de verdad de su alarma en el primer ciclo tras cada arranque.
    let w = World::new("u3b");
    let (day, hour) = (86_400_000, 3_600_000);
    let old = "eeee000000000041";
    w.put_ts_at(old, true, T0 + 30 * day, Some("touch"), T0 - 10 * day);
    let state = w.dir.path().join("spool/state/alarms");
    fs::create_dir_all(&state).unwrap();
    fs::write(
        state.join(format!("{old}.sent")),
        format!("{}\n", T0 - 10 * day),
    )
    .unwrap();
    fs::write(state.join(format!("{old}.acked")), "1\n").unwrap();
    w.put_ts("eeee000000000042", true, T0 - 2 * hour, Some("touch"));
    w.put_ts("eeee000000000043", true, T0 - hour, Some("touch"));
    w.notifier().cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(ringing_texts(&sent), ["BTC 1m touch_up · eeee000000000043"]);
    assert_eq!(
        sent.last().unwrap()["text"],
        json!("1 earlier urgent alert, no sound:\nBTC 1m touch_up · eeee000000000042")
    );
}

#[test]
fn an_urgent_with_a_ts_ahead_does_not_mute_a_fresh_one_of_its_group() {
    // Sonda U3d: el fresco de verdad salía mudo, como "anterior".
    let w = World::new("u3d");
    w.put_ts("ffff000000000051", true, T0 + 2 * 3_600_000, Some("touch"));
    let mut n = w.notifier();
    n.cycle();
    w.advance(4_000);
    w.put_ts("ffff000000000052", true, w.clock.now.get(), Some("touch"));
    n.cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(
        ringing_texts(&sent),
        [
            "BTC 1m touch_up · ffff000000000051",
            "BTC 1m touch_up · ffff000000000052"
        ]
    );
    assert_eq!(sent.len(), 2);
}

#[test]
fn the_earlier_ones_stay_quiet_when_their_message_waits_and_cayi_confirms() {
    // Hallazgos 2 y 11 del revisor 3, sondas U4 y U4b: el mensaje de los anteriores recibe un 429,
    // un 502 o un "no" a ese mensaje, y Cayi confirma el que suena en segundos. Antes sonaba el
    // anterior; y con el "no", los anteriores se abandonaban sin llegar.
    let answers = [
        r#"{"ok":false,"error_code":429,"parameters":{"retry_after":8}}"#,
        "<html>502 Bad Gateway</html>",
        r#"{"ok":false,"error_code":400,"description":"Bad Request: message is too long"}"#,
    ];
    for answer in answers {
        let w = World::new("u4");
        let hour = 3_600_000;
        for (k, ago) in [(1, 3), (2, 2), (3, 1)] {
            w.put_ts(
                &format!("gggg00000000006{k}"),
                true,
                T0 - ago * hour,
                Some("touch"),
            );
        }
        fs::write(w.file("send-2.json"), answer).unwrap();
        let mut n = w.notifier();
        n.cycle();
        w.advance(2_000);
        w.updates(json!([press(90, USER, CHAT, "alarms/gggg000000000063")]));
        n.cycle();
        assert!(
            w.mark("alarms", "gggg000000000063.acked").exists(),
            "{answer}"
        );
        w.run_for(&mut n, 20_000);
        let sent = w.calls("sendMessage");
        assert_eq!(
            ringing_texts(&sent),
            ["BTC 1m touch_up · gggg000000000063"],
            "{answer}"
        );
        let folded: Vec<&Value> = sent
            .iter()
            .filter(|s| s["text"].as_str().unwrap().starts_with("2 earlier"))
            .collect();
        assert_eq!(folded.len(), 2, "{answer}"); // el que no salió y el que sí
        for id in ["gggg000000000061", "gggg000000000062"] {
            assert!(w.mark("alarms", &format!("{id}.sent")).exists(), "{answer}");
            let gaveup = fs::read_to_string(w.mark("alarms", &format!("{id}.gaveup"))).unwrap();
            assert!(
                gaveup.contains("earlier urgent alerts"),
                "{answer}: {gaveup}"
            );
        }
    }
}

#[test]
fn the_earlier_ones_wait_while_the_newest_has_not_rung() {
    // Sonda U9: Telegram rechaza al más reciente; los anteriores no salen mudos antes de que suene.
    let w = World::new("u9");
    let hour = 3_600_000;
    w.put_ts("hhhh000000000071", true, T0 - 2 * hour, Some("touch"));
    w.put_ts("hhhh000000000072", true, T0 - hour, Some("touch"));
    fs::write(
        w.file("send-1.json"),
        r#"{"ok":false,"error_code":400,"description":"Bad Request: message is too long"}"#,
    )
    .unwrap();
    let mut n = w.notifier();
    n.cycle();
    assert_eq!(w.calls("sendMessage").len(), 1); // solo el intento del más reciente
    w.run_for(&mut n, 10_000);
    let texts: Vec<String> = w
        .calls("sendMessage")
        .iter()
        .map(|s| s["text"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        texts,
        [
            "BTC 1m touch_up · hhhh000000000072",
            "BTC 1m touch_up · hhhh000000000072",
            "1 earlier urgent alert, no sound:\nBTC 1m touch_up · hhhh000000000071",
        ]
    );
}

#[test]
fn dying_between_the_marks_of_an_earlier_one_does_not_make_it_ring() {
    // Menor 9 del revisor 3, sonda U6: `.gaveup` va antes que `.sent`.
    let w = World::new("u6");
    let hour = 3_600_000;
    w.put_ts("iiii000000000071", true, T0 - 2 * hour, Some("touch"));
    w.put_ts("iiii000000000072", true, T0 - hour, Some("touch"));
    let mut n = w.notifier();
    n.die_between_marks = true;
    n.cycle();
    drop(n);
    w.advance(2_000);
    let mut again = w.notifier();
    w.run_for(&mut again, REPEAT_MS + 4_000); // lo que sonaba se repite a los 2 min
    let rings = ringing_texts(&w.calls("sendMessage"));
    assert_eq!(rings.len(), 2);
    assert!(
        rings.iter().all(|t| t.ends_with("iiii000000000072")),
        "{rings:?}"
    );
}

#[test]
fn the_notice_of_what_is_too_old_is_not_lost_if_it_cannot_be_sent() {
    // Menor 11 del revisor 3: el aviso de lo demasiado viejo no salía y no cortaba el ping, y su
    // cuenta vivía solo en memoria.
    let w = World::new("stale-notice");
    let id = "jjjj000000000081";
    w.put_at("alarms", id, false, None, T0 - 2 * MAX_AGE_S * 1000);
    w.flag("send-fail", true);
    let mut n = w.notifier();
    w.run_for(&mut n, 3 * PING_GAP_MS);
    assert!(!w.mark("alarms", &format!("{id}.gaveup")).exists());
    assert_eq!(w.pings(), 0);
    drop(n);
    w.flag("send-fail", false);
    w.notifier().cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(
        sent.last().unwrap()["text"],
        json!("1 envelope older than 24 h not delivered")
    );
    assert!(w.mark("alarms", &format!("{id}.gaveup")).exists());
}

#[test]
fn an_envelope_with_a_wallet_address_is_never_sent_and_stops_the_ping() {
    // Priv-1: la dirección con la que opera el bot nunca sale de su máquina.
    let w = World::new("priv1");
    let addr = "0xab12ab12ab12ab12ab12ab12ab12ab12ab12ab12";
    let leak = json!({"v": 1, "id": "kkkk000000000091", "source": "alarms", "urgent": true,
                      "text": "fill", "data": {"fill": {"wallet": addr}}});
    w.put_raw("alarms", "kkkk000000000091.json", &leak.to_string(), T0);
    w.put("alarms", "kkkk000000000092", false, None);
    let mut n = w.notifier();
    w.run_for(&mut n, 3 * PING_GAP_MS);
    let sent = w.calls("sendMessage");
    assert_eq!(sent.len(), 1);
    assert!(
        sent[0]["text"]
            .as_str()
            .unwrap()
            .ends_with("kkkk000000000092")
    );
    let gaveup = fs::read_to_string(w.mark("alarms", "kkkk000000000091.gaveup")).unwrap();
    assert!(gaveup.contains("wallet address (0xab12…)"), "{gaveup}");
    assert!(!gaveup.contains(&addr[..8]));
    assert!(n.journal.lines.iter().all(|l| !l.contains(&addr[..8])));
    assert_eq!(lines_with(&n, "kkkk000000000091: ERROR, not sent"), 1);
    assert_eq!(w.pings(), 0);
    // Visto y reiniciado, el ping vuelve.
    w.run_for(&mut w.notifier(), PING_GAP_MS);
    assert!(w.pings() >= 1);
}

#[test]
fn without_the_outbox_folder_nothing_is_forgotten() {
    // Menor 7 del revisor 3, sonda PA: `state/` restaurado antes que la bandeja.
    let w = World::new("pa");
    let id = "llll000000000001";
    let state = w.dir.path().join("spool/state/alarms");
    fs::create_dir_all(&state).unwrap();
    fs::write(state.join(format!("{id}.sent")), format!("{T0}\n")).unwrap();
    fs::write(state.join(format!("{id}.acked")), format!("{T0}\n")).unwrap();
    let mut n = w.notifier();
    w.run_for(&mut n, 4_000);
    assert!(state.join(format!("{id}.acked")).exists());
    assert_eq!(lines_with(&n, "pruned"), 0);
    w.put("alarms", id, true, None); // vuelve la bandeja
    w.run_for(&mut n, 10_000);
    assert!(w.calls("sendMessage").is_empty());
}

#[test]
fn a_long_429_with_something_pending_stops_the_ping() {
    // Hallazgo 7 del revisor 4, sonda R4j: con un 429 de 600 s y un urgente esperando, el ping
    // seguía cada minuto. Ahora calla mientras le falte más de un minuto, y vuelve después.
    let w = World::new("r4j");
    let id = "4444000000000010";
    w.put_ts(id, true, T0, None);
    fs::write(
        w.file("send.json"),
        r#"{"ok":false,"error_code":429,"parameters":{"retry_after":600}}"#,
    )
    .unwrap();
    let mut n = w.notifier();
    w.run_for(&mut n, 530_000);
    assert_eq!(w.calls("sendMessage").len(), 1);
    assert_eq!(w.pings(), 0);
    w.run_for(&mut n, 90_000);
    assert_eq!(w.calls("sendMessage").len(), 2);
    assert!(w.mark("alarms", &format!("{id}.sent")).exists());
    assert!(w.pings() >= 1);
}

#[test]
fn a_short_429_does_not_stop_the_ping() {
    // Telegram suele pedir segundos: eso no es un fallo.
    let w = World::new("r4j-short");
    w.put_ts("4444000000000011", true, T0, None);
    fs::write(
        w.file("send.json"),
        r#"{"ok":false,"error_code":429,"parameters":{"retry_after":30}}"#,
    )
    .unwrap();
    let mut n = w.notifier();
    // Unos ciclos, no uno: un script recién escrito puede dar ETXTBSY una vez si otro test
    // lanza procesos a la vez, y eso es un fallo del camino con su propia espera.
    w.run_for(&mut n, 20_000);
    assert_eq!(w.calls("sendMessage").len(), 1);
    assert!(w.pings() >= 1);
}

#[test]
fn a_bad_ts_is_said_in_one_line() {
    // Detalle 11 del revisor 4, sonda U8: salían "no ts" y "ts is not a time in ms" a la vez.
    let w = World::new("u8");
    let env = json!({"v": 1, "id": "aaaa000000000021", "source": "alarms", "urgent": false,
                     "text": "BTC 1m touch_up · aaaa000000000021", "data": {}, "ts": "soon"});
    w.put_raw("alarms", "aaaa000000000021.json", &env.to_string(), T0);
    let mut n = w.notifier();
    w.run_for(&mut n, 6_000);
    assert_eq!(w.calls("sendMessage").len(), 1);
    assert_eq!(
        lines_with(&n, "aaaa000000000021: \"ts\" is not a time in ms"),
        1
    );
    assert_eq!(lines_with(&n, "no \"ts\""), 0);
}

#[test]
fn a_big_outbox_of_muted_envelopes_does_not_hold_back_an_urgent() {
    // Hallazgo 2 del revisor 4: los silenciados quedan hechos en la primera pasada, sin guardar
    // el sobre; el urgente de su mismo grupo suena en el primer ciclo, y el ping sigue.
    let w = World::new("big");
    let group = "a".repeat(64);
    for k in 0..2_000u64 {
        let id = format!("{k:016x}");
        let env = json!({"v": 1, "id": id, "source": "alarms", "urgent": true,
                         "text": format!("BTC 1m close_above · {id}"),
                         "data": {"muted": "once"}, "ts": T0 - k * 60_000, "group": group});
        w.put_raw(
            "alarms",
            &format!("{id}.json"),
            &env.to_string(),
            T0 - k * 60_000,
        );
    }
    w.put_ts("ffff000000000001", true, T0 - 30_000, Some(&group));
    let mut n = w.notifier();
    n.cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(ringing_texts(&sent), ["BTC 1m touch_up · ffff000000000001"]);
    assert_eq!(sent.len(), 1);
    assert_eq!(w.pings(), 1);
    assert_eq!(n.done.len(), 2_000);
}

#[test]
fn what_the_email_asks_to_say_waits_until_nothing_is_pending_and_never_sounds() {
    let w = World::new("notice");
    let id = "dddd000000000001";
    w.put("alarms", id, true, None);
    let mut n = w.notifier();
    n.tell("Email has not worked for over 1 h".into());
    n.cycle();
    w.advance(2_000);
    n.cycle();
    // Con un urgente sonando, solo sale el urgente.
    assert_eq!(w.calls("sendMessage").len(), 1);
    w.updates(json!([press(41, USER, CHAT, &format!("alarms/{id}"))]));
    w.advance(2_000);
    n.cycle();
    let sent = w.calls("sendMessage");
    assert_eq!(sent.len(), 2);
    assert_eq!(sent[1]["text"], json!("Email has not worked for over 1 h"));
    assert_eq!(sent[1]["disable_notification"], json!(true));
    assert!(sent[1].get("reply_markup").is_none());
    // Una vez; y si Telegram no está, espera sin callar el ping de lo que sí funciona después.
    w.run_for(&mut n, 10_000);
    assert_eq!(w.calls("sendMessage").len(), 2);
    w.flag("net-down", true);
    n.tell("Email works again.".into());
    w.run_for(&mut n, 10_000);
    w.flag("net-down", false);
    let pings = w.pings();
    w.run_for(&mut n, 5 * 60_000);
    let sent = w.calls("sendMessage");
    assert_eq!(sent.last().unwrap()["text"], json!("Email works again."));
    assert!(w.pings() > pings);
}
