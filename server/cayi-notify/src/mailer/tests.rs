//! El canal de correo, con un `email.sh` falso y un reloj inyectado.

use std::fs;
use std::path::PathBuf;
use std::sync::mpsc::{Receiver, channel};
use std::time::{Instant, UNIX_EPOCH};

use super::*;
use crate::email::tests::read;
use crate::notifier::Notifier;
use crate::routes::{MAX_AGE_S, parse};
use crate::testutil::{FakeClock, TempDir, script};

const T0: u64 = 1_797_599_707_000;
const MIN: u64 = 60_000;
const NO_LOGIN: &str = "smtp=535 status=5.7.8 data=0 curl=67";
const NO_NET: &str = "smtp=0 status=- data=0 curl=6";
const REFUSED: &str = "smtp=550 status=5.7.1 data=1 curl=8";
const LATER: &str = "smtp=451 status=4.3.0 data=1 curl=8";
const CUT: &str = "smtp=354 status=- data=1 curl=56";

/// Una bandeja con su `email.sh` falso: guarda cada mensaje que le llega en `mail-<n>` y contesta
/// lo que diga `check` o `send` (sin ellos, que bien). Con `only` (una expresión de grep), solo
/// falla el que la lleve.
struct World {
    dir: TempDir,
    clock: FakeClock,
}

const FAKE_EMAIL: &str = r#"
n=$(($(cat "$D/n" 2>/dev/null || echo 0) + 1))
if [ "$1" = check ]; then
  echo check >> "$D/calls"; cat "$D/check" 2>/dev/null || echo 'smtp=250 status=2.0.0 data=0 curl=0'
  exit 0
fi
echo "$n" > "$D/n"; cat > "$D/mail-$n"; echo send >> "$D/calls"
if [ -e "$D/only" ] && ! grep -q "$(cat "$D/only")" "$D/mail-$n"; then ok=1; fi
if [ -e "$D/send" ] && [ -z "$ok" ]; then cat "$D/send"; else echo 'smtp=250 status=2.0.0 data=1 curl=0'; fi"#;

type Fake<'a> = Mailer<&'a FakeClock>;

impl World {
    fn new(name: &str) -> Self {
        let dir = TempDir::new(name);
        let d = dir.path().display().to_string();
        script(dir.path(), "email.sh", &format!("D='{d}'{FAKE_EMAIL}"));
        fs::create_dir_all(dir.path().join("spool/outbox/alarms")).unwrap();
        World {
            dir,
            clock: FakeClock::at(T0),
        }
    }

    fn spool(&self) -> Spool {
        Spool::new(&self.dir.path().join("spool"))
    }

    fn mailer(&self) -> (Fake<'_>, Receiver<String>) {
        let email = Email {
            script: self.file("email.sh"),
            sources: ["alarms".to_string()].into(),
        };
        let (tell, told) = channel();
        let mailer = Mailer::new(email, self.spool(), MAX_AGE_S, &self.clock, tell);
        (mailer, told)
    }

    fn file(&self, name: &str) -> PathBuf {
        self.dir.path().join(name)
    }

    fn set(&self, name: &str, text: Option<&str>) {
        match text {
            Some(text) => fs::write(self.file(name), format!("{text}\n")).unwrap(),
            None => drop(fs::remove_file(self.file(name))),
        }
    }

    /// Deja un sobre escrito ahora, con `ts` ahora y su `text_pub`.
    fn put(&self, id: &str, urgent: bool) {
        self.put_with(id, urgent, &format!("BTC 1m touch_up · {id}"), json!({}));
    }

    fn put_with(&self, id: &str, urgent: bool, text_pub: &str, data: Value) {
        let env = json!({"v": 1, "id": id, "source": "alarms", "urgent": urgent,
            "text": "SECRET 14:15", "text_pub": text_pub, "data": data,
            "ts": self.clock.now.get()});
        self.put_raw(id, &env);
    }

    fn put_raw(&self, id: &str, env: &Value) {
        let path = self.file("spool/outbox/alarms").join(format!("{id}.json"));
        fs::write(&path, env.to_string()).unwrap();
        let file = fs::File::options().write(true).open(&path).unwrap();
        file.set_modified(UNIX_EPOCH + Duration::from_millis(self.clock.now.get()))
            .unwrap();
    }

    /// Los asuntos y cuerpos de lo que llegó al script, en orden.
    fn mails(&self) -> Vec<(String, String)> {
        (1..)
            .map_while(|n| fs::read(self.file(&format!("mail-{n}"))).ok())
            .map(|m| {
                let (_, subject, body) = read(&m);
                (subject, body)
            })
            .collect()
    }

    fn subjects(&self) -> Vec<String> {
        self.mails().into_iter().map(|(s, _)| s).collect()
    }

    fn marked(&self, id_kind: &str) -> bool {
        self.file("spool/state/alarms").join(id_kind).exists()
    }

    fn calls(&self, how: &str) -> usize {
        let calls = fs::read_to_string(self.file("calls")).unwrap_or_default();
        calls.lines().filter(|l| *l == how).count()
    }

    /// Corre como el hilo durante `ms`: sin pausa mientras haya algo que mandar.
    fn run_for(&self, m: &mut Fake<'_>, ms: u64) {
        let end = self.clock.mono.get() + ms;
        while self.clock.mono.get() < end {
            if !m.cycle() {
                m.pause();
            }
        }
    }
}

fn said(m: &Fake<'_>, needle: &str) -> usize {
    let lines = &m.journal.lines;
    lines.iter().filter(|l| l.contains(needle)).count()
}

#[test]
fn each_alert_goes_out_once_with_only_its_text_for_a_mail() {
    let w = World::new("mail-once");
    let (mut m, told) = w.mailer();
    w.put("aaaa000000000001", false);
    w.put("bbbb000000000001", true);
    w.put_with("cccc000000000001", true, "muted", json!({"muted": "once"}));
    w.run_for(&mut m, MIN);
    // Lo urgente antes; lo silenciado, nunca.
    assert_eq!(
        w.subjects(),
        [
            "[CCF] alarms · URGENT · BTC 1m touch_up · bbbb000000000001",
            "[CCF] alarms · BTC 1m touch_up · aaaa000000000001",
        ]
    );
    assert_eq!(w.mails()[1].1, "BTC 1m touch_up · aaaa000000000001\r\n");
    assert!(
        !w.mails()
            .iter()
            .any(|(s, b)| s.contains("SECRET") || b.contains("SECRET"))
    );
    assert!(w.marked("aaaa000000000001.mailed") && !w.marked("cccc000000000001.mailed"));
    assert_eq!(said(&m, "email: alarms/bbbb000000000001: sent"), 1);
    // Tampoco tras reiniciar, ni con la carpeta tocada otra vez.
    let (mut again, _) = w.mailer();
    w.put("aaaa000000000002", false);
    w.run_for(&mut again, MIN);
    assert_eq!(w.subjects().len(), 3);
    assert!(told.try_recv().is_err());
}

#[test]
fn an_envelope_without_text_pub_or_with_an_address_is_not_mailed() {
    let w = World::new("mail-none");
    let (mut m, _told) = w.mailer();
    for id in ["aaaa000000000001", "aaaa000000000002"] {
        w.put_raw(
            id,
            &json!({"v": 1, "id": id, "source": "alarms", "urgent": true, "text": "t", "data": {}}),
        );
    }
    let address = format!("0x{}", "ab12".repeat(10));
    w.put_with("bbbb000000000001", true, "t", json!({"wallet": address}));
    w.put_with("bbbb000000000002", true, &address, json!({}));
    w.put_with("bbbb000000000003", true, " ", json!({}));
    w.run_for(&mut m, MIN);
    assert_eq!(w.mails(), []);
    assert_eq!(said(&m, "has no \"text_pub\""), 1);
    assert_eq!(said(&m, "bbbb000000000003: not mailed"), 1);
}

#[test]
fn turning_it_on_does_not_mail_what_was_already_there() {
    let w = World::new("mail-since");
    w.put("aaaa000000000001", true);
    w.clock.advance(MIN);
    let (mut m, _told) = w.mailer();
    w.clock.advance(1_000);
    w.put("aaaa000000000002", true);
    w.run_for(&mut m, MIN);
    // Reiniciar no es encenderlo: lo de mientras, sí sale.
    w.put("aaaa000000000003", true);
    let (mut m, _told) = w.mailer();
    w.run_for(&mut m, MIN);
    assert_eq!(w.subjects().len(), 2);
    // Apagarlo y volver a encenderlo, sí: lo de en medio se queda en Telegram.
    off(&w.spool(), "no account");
    w.put("aaaa000000000004", true);
    w.clock.advance(1_000);
    let (mut m, _told) = w.mailer();
    w.run_for(&mut m, MIN);
    assert_eq!(w.subjects().len(), 2);
    assert_eq!(m.state.sent.len(), 2); // lo mandado sigue contando para el límite
    assert!(
        !w.subjects()
            .iter()
            .any(|s| s.contains("01") || s.contains("04"))
    );
}

#[test]
fn without_email_nothing_is_written() {
    let w = World::new("mail-off");
    off(&w.spool(), "no account");
    assert!(!w.file("spool/state").exists());
}

#[test]
fn a_dead_account_gives_up_nothing_and_is_told_once_in_telegram() {
    let w = World::new("mail-account");
    let (mut m, told) = w.mailer();
    w.run_for(&mut m, MIN);
    w.put("aaaa000000000001", true);
    w.set("send", Some(NO_LOGIN));
    w.run_for(&mut m, 59 * MIN);
    assert!(told.try_recv().is_err()); // aún no lleva una hora
    let tries = w.calls("send");
    assert!((3..=7).contains(&tries), "{tries}"); // sin insistir: 1 min, 2, 4… hasta 30
    w.run_for(&mut m, 5 * 60 * MIN);
    let notices: Vec<String> = told.try_iter().collect();
    assert_eq!(
        notices,
        [
            "Email has not worked for over 1 h: the server refuses the login (SMTP 535 5.7.8, curl 67). \
          The alerts keep coming here."
        ]
    );
    assert_eq!(said(&m, "not working"), 1);
    // Reiniciar no lo repite; al arreglarlo sale, y se dice.
    let (mut m, told) = w.mailer();
    w.run_for(&mut m, 2 * 60 * MIN);
    assert!(told.try_recv().is_err());
    w.set("send", None);
    w.run_for(&mut m, 40 * MIN);
    assert_eq!(told.try_iter().collect::<Vec<_>>(), ["Email works again."]);
    assert!(w.marked("aaaa000000000001.mailed"));
    assert!(!m.state.told);
}

#[test]
fn it_logs_in_before_sending_and_only_an_accepted_email_says_it_is_back() {
    let w = World::new("mail-login");
    w.set("check", Some(NO_LOGIN));
    let (mut m, told) = w.mailer();
    w.put("aaaa000000000001", true);
    w.run_for(&mut m, 2 * 60 * MIN);
    assert_eq!((w.calls("send"), told.try_iter().count()), (0, 1));
    w.set("check", None);
    fs::remove_file(w.file("spool/outbox/alarms/aaaa000000000001.json")).unwrap();
    w.run_for(&mut m, 40 * MIN);
    assert_eq!(said(&m, "the server takes the login"), 1);
    // Entrar no dice que lo que falla (el destinatario, por ejemplo) esté arreglado, ni al reiniciar.
    w.put("aaaa000000000002", true);
    w.set("send", Some("smtp=550 status=5.1.1 data=0 curl=55"));
    w.run_for(&mut m, 2 * 60 * MIN);
    let (mut m, told_again) = w.mailer();
    w.run_for(&mut m, 2 * 60 * MIN);
    assert!(told.try_recv().is_err() && told_again.try_recv().is_err());
    w.set("send", None);
    w.run_for(&mut m, 31 * MIN);
    assert_eq!(
        told_again.try_iter().collect::<Vec<_>>(),
        ["Email works again."]
    );
}

#[test]
fn the_network_back_sends_what_waited_and_the_too_old_is_given_up() {
    let w = World::new("mail-net");
    let (mut m, _told) = w.mailer();
    w.run_for(&mut m, MIN);
    w.set("send", Some(NO_NET));
    w.put("aaaa000000000001", true);
    w.run_for(&mut m, 7 * 60 * MIN);
    w.put("aaaa000000000002", true);
    w.run_for(&mut m, 10 * MIN);
    w.set("send", None);
    w.run_for(&mut m, 6 * MIN); // la espera, hasta 5 min
    // El de hace 7 h ya no es urgente (Urg-1), y va detrás.
    let sent = w.subjects();
    assert_eq!(
        sent[sent.len() - 2..],
        [
            "[CCF] alarms · URGENT · BTC 1m touch_up · aaaa000000000002",
            "[CCF] alarms · BTC 1m touch_up · aaaa000000000001",
        ]
    );
    w.set("send", Some(NO_NET));
    w.put("aaaa000000000003", true);
    w.run_for(&mut m, MAX_AGE_S * 1000 + 10 * MIN);
    assert!(w.marked("aaaa000000000003.mailgaveup"));
    let before = w.mails().len();
    w.set("send", None);
    w.run_for(&mut m, 10 * MIN);
    assert_eq!(w.mails().len(), before);
}

#[test]
fn a_message_the_server_refuses_does_not_hold_the_others() {
    for (name, answer) in [("mail-refused", REFUSED), ("mail-cut", CUT)] {
        let w = World::new(name);
        let (mut m, told) = w.mailer();
        w.set("send", Some(answer));
        w.set("only", Some("aaaa000000000001"));
        w.put("aaaa000000000001", true);
        w.put("aaaa000000000002", false);
        w.run_for(&mut m, 10_000);
        assert!(w.marked("aaaa000000000002.mailed"));
        w.run_for(&mut m, 45 * MIN);
        assert!(w.marked("aaaa000000000001.mailgaveup"));
        assert_eq!(said(&m, "aaaa000000000001: gave up"), 1);
        let tries = w.mails().len() - 1;
        assert!((4..=6).contains(&tries), "{tries}"); // 0, 1, 3, 7, 15 y 31 min
        assert!(told.try_recv().is_err());
        // Todos cuentan para el límite, también los que no aceptó: el servidor los tuvo.
        assert_eq!(m.state.sent.len(), tries + 1);
    }
}

#[test]
fn one_the_server_puts_off_waits_alone_and_is_never_given_up_before_its_age() {
    // Hallazgo 2 de la revisión del correo: un 451 a uno paraba a los demás hasta perderlos.
    let w = World::new("mail-later");
    let (mut m, told) = w.mailer();
    w.set("send", Some(LATER));
    w.set("only", Some("aaaa000000000001"));
    w.put("aaaa000000000001", true);
    for i in 2..6 {
        w.clock.advance(1_000);
        w.put(&format!("aaaa00000000000{i}"), false);
    }
    w.run_for(&mut m, 10_000);
    assert!((2..6).all(|i| w.marked(&format!("aaaa00000000000{i}.mailed"))));
    w.run_for(&mut m, 6 * 60 * MIN);
    w.put("bbbb000000000001", true);
    w.run_for(&mut m, 10_000);
    assert!(w.marked("bbbb000000000001.mailed"));
    assert!(!w.marked("aaaa000000000001.mailgaveup"));
    // Uno solo atascado no se dice en el chat, por mucho que dure y aunque salgan otros; en el
    // journal, que es lo que enseña `status`, una vez.
    for i in 1..6 {
        w.run_for(&mut m, 2 * 60 * MIN);
        w.put(&format!("cccc00000000000{i}"), false);
    }
    w.run_for(&mut m, MIN);
    assert_eq!(said(&m, "1 stuck, the last one: the server puts this"), 1);
    assert_eq!(said(&m, "stuck"), 1);
    w.set("send", None);
    w.run_for(&mut m, 2 * 60 * MIN);
    assert!(w.marked("aaaa000000000001.mailed") && said(&m, "0 stuck") == 1);
    assert!(told.try_recv().is_err());
}

/// Deja diez avisos que el servidor no acepta con `answer`, y corre 24 h.
fn ten_stuck<'a>(w: &'a World, answer: &str) -> (Fake<'a>, Receiver<String>) {
    let (mut m, told) = w.mailer();
    w.set("send", Some(answer));
    for i in 0..10 {
        w.put(&format!("aaaa00000000000{i}"), i % 2 == 0);
    }
    w.run_for(&mut m, MIN);
    (m, told)
}

#[test]
fn what_the_server_does_not_take_is_not_insisted_on() {
    for (name, answer) in [
        ("mail-ten-later", LATER),
        ("mail-ten-refused", REFUSED),
        ("mail-ten-cut", CUT),
    ] {
        let w = World::new(name);
        let (mut m, told) = ten_stuck(&w, answer);
        w.run_for(&mut m, DAY_MS + HOUR_MS);
        let tries = w.calls("send");
        assert!((10..250).contains(&tries), "{name}: {tries}");
        let same = w.subjects();
        let most = same.iter().map(|s| same.iter().filter(|t| *t == s).count());
        let most = most.max().unwrap();
        // Uno cortado pudo llegar: el mismo, como mucho 7 veces.
        assert!(answer == LATER || most <= 7, "{name}: {most}");
        assert!((0..10).all(|i| w.marked(&format!("aaaa00000000000{i}.mailgaveup"))));
        // Tres o más, y más de una hora: se dice una vez. Los que se abandonan a los 30 min no llegan.
        let notices: Vec<String> = told.try_iter().collect();
        assert_eq!(notices.len(), usize::from(answer == LATER), "{notices:?}");
        assert!(notices.iter().all(|n| n.contains("1 h: 10 alerts stuck")));
        // El canal iba bien: nada de eso cuenta como un fallo suyo.
        assert_eq!(said(&m, "not working"), 0);
    }
}

#[test]
fn a_good_new_one_goes_out_at_once_with_ten_stuck_and_the_chat_is_not_filled() {
    let w = World::new("mail-ten-good");
    w.set("only", Some("aaaa00000000000"));
    // El falso mira el mensaje, que va en base64: solo el id de Message-ID va tal cual.
    let (mut m, told) = ten_stuck(&w, LATER);
    for i in 0..10 {
        w.run_for(&mut m, 2 * 60 * MIN);
        let id = format!("bbbb00000000000{i}");
        w.put(&id, i % 2 == 0);
        w.run_for(&mut m, 5 * MIN - 1);
        assert!(w.marked(&format!("{id}.mailed")));
    }
    // Se dijo una vez que no iba, y mientras sigan diez atascados uno bueno no es "works again".
    assert_eq!(told.try_iter().count(), 1);
    w.set("send", None);
    w.run_for(&mut m, 2 * 60 * MIN);
    assert_eq!(told.try_iter().collect::<Vec<_>>(), ["Email works again."]);
}

#[test]
fn a_summary_cut_before_the_answer_is_not_sent_again() {
    let w = World::new("mail-summary-cut");
    let mut m = after(&w, URGENT_LIMIT);
    w.put("aaaa000000000001", true);
    w.set("send", Some(CUT));
    w.run_for(&mut m, 5 * 60 * MIN);
    assert_eq!(w.mails().len(), 1);
    assert!(w.marked("aaaa000000000001.mailgaveup"));
}

/// Un canal que ya mandó `n` correos en las últimas 24 h, y lleva un minuto en marcha.
fn after<'a>(w: &'a World, n: usize) -> Fake<'a> {
    let sent = vec![w.clock.now.get(); n];
    let since = json!({"alarms": w.clock.now.get()});
    let state = json!({"v": 1, "since": since, "sent": sent, "told": false});
    w.spool().save_email_state(&state).unwrap();
    let (mut m, _) = w.mailer();
    w.run_for(&mut m, MIN);
    m
}

#[test]
fn close_to_the_daily_limit_the_quiet_ones_go_in_one_email_per_hour() {
    let w = World::new("mail-400");
    let mut m = after(&w, QUIET_LIMIT);
    assert_eq!(said(&m, "400 sent in 24 h: close to the daily limit"), 1);
    for i in 0..3 {
        w.put(&format!("aaaa00000000000{i}"), false);
    }
    w.put("bbbb000000000001", true);
    w.run_for(&mut m, 50 * MIN);
    assert_eq!(w.subjects().len(), 1); // el urgente, uno a uno
    w.put("aaaa000000000009", false);
    w.run_for(&mut m, 20 * MIN);
    assert_eq!(
        w.subjects()[1..],
        [
            "[CCF] alarms · 4 alerts not mailed one by one, close to the daily sending limit: see \
          Telegram"
        ]
    );
    assert!(w.marked("aaaa000000000001.mailed"));
    // Al día siguiente vuelve lo normal, y se dice.
    w.run_for(&mut m, DAY_MS);
    w.put("aaaa00000000000a", false);
    w.run_for(&mut m, MIN);
    assert_eq!(w.subjects().len(), 3);
    assert_eq!(said(&m, "one email per alert again"), 1);
}

#[test]
fn at_the_daily_limit_the_urgent_ones_too_and_nothing_passes_the_hard_one() {
    let w = World::new("mail-480");
    let mut m = after(&w, URGENT_LIMIT - 1);
    for i in 0..3 {
        w.put(&format!("bbbb00000000000{i}"), true);
    }
    w.run_for(&mut m, 30 * MIN);
    assert_eq!(w.subjects().len(), 1);
    w.run_for(&mut m, 40 * MIN);
    assert!(
        w.subjects()[1].starts_with("[CCF] alarms · URGENT · 2 alerts (2 urgent) not mailed"),
        "{:?}",
        w.subjects()
    );
    let w = World::new("mail-495");
    let mut m = after(&w, HARD_LIMIT);
    w.put("bbbb000000000001", true);
    w.run_for(&mut m, 5 * 60 * MIN);
    assert_eq!((w.subjects().len(), m.waiting.len()), (0, 1));
}

#[test]
fn a_flood_never_passes_the_limit_and_the_count_survives_a_restart() {
    // Una alarma `while` de 1m durante 30 h, reiniciando cada pocas horas.
    let w = World::new("mail-flood");
    let mut times: Vec<u64> = Vec::new();
    let (mut m, _told) = w.mailer();
    for i in 0..1_800 {
        if i % 400 == 399 {
            m = w.mailer().0;
        }
        w.put(&format!("a{i}"), i % 2 == 0);
        let before = w.calls("send");
        while m.cycle() {}
        w.clock.advance(MIN);
        times.extend(vec![w.clock.now.get(); w.calls("send") - before]);
    }
    let most = times
        .iter()
        .map(|t| {
            times
                .iter()
                .filter(|u| (*t..t + DAY_MS).contains(u))
                .count()
        })
        .max();
    assert!(
        most.is_some_and(|n| (QUIET_LIMIT..=HARD_LIMIT).contains(&n)),
        "{most:?}"
    );
    // Nada se queda sin decir: cada aviso, en su correo o en un resumen.
    w.run_for(&mut m, 2 * HOUR_MS);
    let mailed = (0..1_800).filter(|i| w.marked(&format!("a{i}.mailed")));
    assert_eq!(mailed.count() + m.waiting.len(), 1_800);
}

#[test]
fn a_flood_the_server_does_not_take_stops_at_the_limit_too() {
    // Una alarma `while` de 1m durante 10 h, y ningún aviso aceptado.
    for (name, answer) in [
        ("mail-flood-later", LATER),
        ("mail-flood-refused", REFUSED),
        ("mail-flood-cut", CUT),
    ] {
        let w = World::new(name);
        let (mut m, _told) = w.mailer();
        w.set("send", Some(answer));
        for i in 0..600 {
            w.put(&format!("a{i}"), i % 2 == 0);
            while m.cycle() {}
            w.clock.advance(MIN);
        }
        let tries = w.calls("send");
        assert!(
            (QUIET_LIMIT..=HARD_LIMIT).contains(&tries),
            "{name}: {tries}"
        );
    }
}

#[test]
fn a_mark_that_cannot_be_written_does_not_send_it_again() {
    let w = World::new("mail-marks");
    let (mut m, _told) = w.mailer();
    fs::create_dir_all(w.file("spool/state")).unwrap();
    w.set("spool/state/alarms", Some("a file where the folder goes"));
    w.put("aaaa000000000001", true);
    w.run_for(&mut m, MIN);
    // Ni se pudo mirar si ya salió: no se manda, y se dice una vez.
    assert_eq!((w.mails().len(), said(&m, "cannot read it")), (0, 1));
    w.set("spool/state/alarms", None);
    w.run_for(&mut m, 10_000);
    fs::remove_dir_all(w.file("spool/state/alarms")).unwrap();
    w.set("spool/state/alarms", Some("again"));
    m.mark(("alarms".into(), "x".into()), "mailed", 7, String::new());
    w.run_for(&mut m, 10_000);
    assert_eq!((w.mails().len(), said(&m, "marks: cannot write")), (1, 1));
    w.set("spool/state/alarms", None);
    w.run_for(&mut m, 10_000);
    assert!(w.marked("x.mailed") && said(&m, "marks: works again") == 1);
}

#[test]
fn an_unknown_state_file_starts_from_now() {
    let w = World::new("mail-state");
    w.put("aaaa000000000001", true);
    w.clock.advance(MIN);
    fs::create_dir_all(w.file("spool/state")).unwrap();
    for junk in [
        "{",
        "[]",
        r#"{"since": {"alarms": "x"}, "sent": 3, "told": 1}"#,
    ] {
        w.set("spool/state/email.json", Some(junk));
        let (mut m, _told) = w.mailer();
        w.run_for(&mut m, 10_000);
        assert_eq!((w.mails().len(), m.state.told), (0, false), "{junk}");
    }
    // El reloj, corregido un día hacia atrás: lo nuevo sale igual (y lo escrito «mañana», que ya no
    // se sabe si es de antes de encenderlo, también).
    w.clock.now.set(T0 - DAY_MS);
    let (mut m, _told) = w.mailer();
    w.put("aaaa000000000002", true);
    w.run_for(&mut m, 10_000);
    assert!(w.marked("aaaa000000000002.mailed"));
}

#[test]
fn turned_on_with_the_clock_ahead_it_goes_on_once_the_clock_is_right() {
    // Hallazgo 3 de la revisión del correo: `since` quedaba en el futuro, y nada salía.
    let w = World::new("mail-ahead");
    w.clock.now.set(T0 + HOUR_MS);
    let (mut m, _told) = w.mailer();
    w.run_for(&mut m, MIN);
    w.clock.now.set(T0);
    w.run_for(&mut m, 10_000);
    for i in 0..3 {
        w.put(&format!("aaaa00000000000{i}"), true);
        // Escrito antes de mirar, como de verdad: no en el mismo milisegundo.
        w.clock.advance(1_000);
        w.run_for(&mut m, MIN);
    }
    assert_eq!(w.mails().len(), 3);
    assert_eq!(said(&m, "the clock was ahead"), 1);
    // Y al reiniciar ya no queda nada en el futuro.
    let (mut m, _told) = w.mailer();
    assert!(m.state.since["alarms"] < w.clock.now.get());
    w.put("aaaa000000000009", true);
    w.clock.advance(1_000);
    w.run_for(&mut m, MIN);
    assert_eq!((w.mails().len(), said(&m, "the clock was ahead")), (4, 0));
}

#[test]
fn a_message_given_up_long_ago_does_not_make_a_short_cut_look_long() {
    // Hallazgo 4: un rechazo, 10 h sin avisos y un corte de segundos daban un aviso falso en el chat.
    let w = World::new("mail-false");
    let (mut m, told) = w.mailer();
    w.set("send", Some(REFUSED));
    w.put("aaaa000000000001", true);
    w.run_for(&mut m, 10 * 60 * MIN);
    assert!(w.marked("aaaa000000000001.mailgaveup"));
    w.set("send", Some(NO_NET));
    w.put("aaaa000000000002", true);
    w.run_for(&mut m, 3_000);
    w.set("send", None);
    w.run_for(&mut m, MIN);
    assert!(w.marked("aaaa000000000002.mailed"));
    assert!(told.try_recv().is_err());
}

#[test]
fn an_error_inside_the_thread_stays_there() {
    assert!(guarded(|| ()));
    assert!(!guarded(|| panic!("on purpose, in a test")));
}

#[test]
fn an_email_that_hangs_does_not_delay_telegram_and_the_other_way() {
    // Con hilos y relojes de verdad: el script de correo se cuelga, y Telegram entrega al momento.
    for (name, slow, quick) in [
        ("mail-hang", "email.sh", "telegram.sh"),
        ("telegram-hang", "telegram.sh", "email.sh"),
    ] {
        let w = World::new(name);
        w.clock.now.set(SystemClock::new().now_ms());
        let d = w.dir.path().display().to_string();
        script(
            w.dir.path(),
            quick,
            &format!(
                "cat > /dev/null; echo >> '{d}/quick'
                 echo '{{\"ok\":true,\"result\":[]}}smtp=250 status=- data=1 curl=0' \
                   | if [ {quick} = email.sh ]; then sed 's/.*}}//'; else sed 's/}}.*/}}/'; fi"
            ),
        );
        script(w.dir.path(), slow, "exec sleep 4");
        let routes = format!(
            r#"{{"v": 1, "spool": "{d}/spool", "telegram": {{"script": "{d}/telegram.sh",
                "user_id": 7, "chats": {{"alarms": -5}}}},
                "routes": {{"alarms": {{"urgent": "alarms", "quiet": "alarms"}}}}}}"#
        );
        let email = Email {
            script: w.file("email.sh"),
            sources: ["alarms".to_string()].into(),
        };
        let (tell, _told) = channel();
        let mut mailer = Mailer::new(email, w.spool(), MAX_AGE_S, SystemClock::new(), tell);
        let mut notifier = Notifier::new(parse(routes.as_bytes()).unwrap(), SystemClock::new());
        thread::sleep(Duration::from_millis(20));
        w.clock.now.set(SystemClock::new().now_ms());
        w.put("aaaa000000000001", true);
        let start = Instant::now();
        thread::scope(|s| {
            let mail = s.spawn(move || {
                mailer.cycle(); // entra en la cuenta
                mailer.cycle();
                start.elapsed()
            });
            let telegram = s.spawn(move || {
                notifier.cycle();
                start.elapsed()
            });
            let (mail, telegram) = (mail.join().unwrap(), telegram.join().unwrap());
            let (slow_took, quick_took) = if slow == "email.sh" {
                (mail, telegram)
            } else {
                (telegram, mail)
            };
            assert!(
                quick_took < Duration::from_secs(2),
                "{name}: {quick_took:?}"
            );
            assert!(slow_took >= Duration::from_secs(4), "{name}: {slow_took:?}");
        });
        assert!(w.file("quick").exists());
    }
}
