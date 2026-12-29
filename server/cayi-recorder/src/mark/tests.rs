//! El bucle entero, con el reloj, la conexión y los encargos simulados, y el gzip de verdad.

use std::cell::{Cell, RefCell};
use std::collections::VecDeque;
use std::fs;
use std::iter::Peekable;
use std::path::Path;
use std::rc::Rc;

use serde_json::{Value, json};

use super::files::tests::{open, sealed};
use super::ws::tests::{answer, server_frame};
use super::*;
use crate::clock::Clock;
use crate::testutil::{FakeClock, TempDir, files};

/// 2026-11-15 18:00:00 UTC, en horas desde 1970 y en ms.
pub const H0: i64 = 498_546;
pub const H0_MS: i64 = H0 * HOUR_MS;
pub const CTX: &str = r#"{"funding":"0.0000125","openInterest":"37400.5223","prevDayPx":"65886.0",
"dayNtlVlm":"7848199335.29","premium":"-0.0004003141","oraclePx":"64949.0","markPx":"64923.0",
"midPx":"64922.5","impactPxs":["64922.0","64923.0"],"dayBaseVlm":"121704.79"}"#;

/// Un mensaje de precios con este `ctx`.
pub fn prices(ctx: &Value) -> Vec<u8> {
    json!({"channel": "activeAssetCtx", "data": {"coin": "BTC", "ctx": ctx}})
        .to_string()
        .into_bytes()
}

/// Una línea de precios, con solo su mark.
pub fn price(t: i64, mark: &str) -> Line {
    let text = format!("{{\"t\":{t},\"mark\":\"{mark}\"}}\n");
    Line::read(text.as_bytes()).unwrap()
}

/// Lo que pasa en un momento del guion, en ms desde el principio.
enum Step {
    /// Llegan estos bytes.
    Bytes(Vec<u8>),
    /// Se corta la conexión.
    Cut,
    /// El reloj de pared salta estos ms.
    Jump(i64),
    /// Alguien hace algo en el servidor.
    Do(Box<dyn FnOnce()>),
    /// Nada: solo alarga el guion.
    Nothing,
}

type Script = Box<dyn Iterator<Item = (u64, Step)>>;

/// Lo que contesta la siguiente comprobación del reloj, y cuánto después de su hora.
type Check = (Result<(i64, i64), String>, u64);

/// Todo lo de fuera, simulado. Pide parar al acabar el guion.
struct Stage {
    clock: FakeClock,
    script: RefCell<Peekable<Script>>,
    stop: Cell<bool>,
    /// Lo que hace cada conexión nueva; sin nada, contesta bien.
    dials: RefCell<VecDeque<Dial>>,
    checks: RefCell<VecDeque<Check>>,
    free: RefCell<Result<u64, String>>,
    /// Lo que tarda en sellar cada hora, en ms.
    sealing: Cell<u64>,
    answers: RefCell<VecDeque<(u64, Answer)>>,
    // Lo que ha hecho el grabador, con su hora.
    dials_made: Cell<u32>,
    dialed: RefCell<Vec<(u64, String)>>,
    sent: RefCell<Vec<(u64, u8, String)>>,
    pings: RefCell<Vec<(u64, Vec<String>)>>,
    notified: RefCell<Vec<(u64, String)>>,
    logged: RefCell<Vec<String>>,
    /// Guarda solo lo último de cada cosa: para medir la memoria del grabador y no la de aquí.
    forgetful: Cell<bool>,
}

#[derive(Clone, Copy, PartialEq)]
enum Dial {
    Good,
    /// No contesta nunca.
    Silent,
    /// openssl sale sin conectar.
    Dead,
    /// Contesta otra cosa.
    NotFound,
    /// Se conecta y no acepta nada más.
    Stuck,
}

impl Stage {
    fn new(
        start: i64,
        script: impl IntoIterator<Item = (u64, Step), IntoIter: 'static>,
    ) -> Rc<Self> {
        let script: Script = Box::new(script.into_iter());
        Rc::new(Stage {
            clock: FakeClock::at(start),
            script: RefCell::new(script.peekable()),
            stop: Cell::new(false),
            dials: RefCell::default(),
            checks: RefCell::default(),
            free: RefCell::new(Ok(10_000_000_000)),
            sealing: Cell::new(0),
            answers: RefCell::default(),
            dials_made: Cell::new(0),
            dialed: RefCell::default(),
            sent: RefCell::default(),
            pings: RefCell::default(),
            notified: RefCell::default(),
            logged: RefCell::default(),
            forgetful: Cell::new(false),
        })
    }

    fn note<T>(&self, list: &RefCell<Vec<T>>, item: T) {
        let mut list = list.borrow_mut();
        if self.forgetful.get() {
            list.clear();
        }
        list.push(item);
    }

    fn mono(&self) -> u64 {
        self.clock.mono.get()
    }

    /// El siguiente paso, si llega antes de `until`.
    fn step(&self, until: u64) -> Option<(u64, Step)> {
        let mut script = self.script.borrow_mut();
        let step = script.next_if(|(at, _)| *at <= until);
        self.stop.set(script.peek().is_none());
        step
    }

    fn record(self: &Rc<Self>, root: &Path) -> Result<(), Broken> {
        Recorder::new(self, open(root)).run("test")
    }

    /// Las pings, sin sus motivos: cuándo, y si fue `/fail`.
    fn pinged(&self) -> Vec<(u64, bool)> {
        let pings = self.pings.borrow();
        pings
            .iter()
            .map(|(at, why)| (*at, !why.is_empty()))
            .collect()
    }
}

impl World for Rc<Stage> {
    fn now(&self) -> Moment {
        let clock = &&self.clock;
        Moment {
            wall_ms: clock.now_ms(),
            mono_ms: clock.mono_ms(),
        }
    }

    fn sleep(&self, ms: u64) {
        self.clock.advance(ms);
        // Lo que llegaba entretanto, sin conexión, se pierde.
        while self.step(self.mono()).is_some() {}
    }

    fn stopping(&self) -> bool {
        self.stop.get()
    }

    fn dial(&self, family: &str) -> Result<Box<dyn Link>, String> {
        self.dials_made.set(self.dials_made.get() + 1);
        self.note(&self.dialed, (self.mono(), family.into()));
        let how = self.dials.borrow_mut().pop_front().unwrap_or(Dial::Good);
        Ok(Box::new(FakeLink {
            stage: Rc::clone(self),
            how,
            answer: None,
        }))
    }

    fn ask_clock(&self) {
        let next = self.checks.borrow_mut().pop_front();
        let (check, delay) = next.unwrap_or((Ok((50, 300)), 0));
        let rtt = check.as_ref().map_or(0, |(_, rtt)| *rtt);
        let line = Line::clock(self.clock.now.get() + rtt, check);
        let at = self.mono() + rtt.unsigned_abs() + delay;
        self.answers
            .borrow_mut()
            .push_back((at, Answer::Clock(line)));
    }

    fn ask_room(&self) {
        let free = self.free.borrow().clone();
        let answer = (self.mono(), Answer::Room(free));
        self.answers.borrow_mut().push_front(answer);
    }

    fn answer(&self) -> Option<Answer> {
        let mut answers = self.answers.borrow_mut();
        let ready = answers.front().is_some_and(|(at, _)| *at <= self.mono());
        if ready {
            answers.pop_front().map(|(_, a)| a)
        } else {
            None
        }
    }

    fn ping(&self, problems: Vec<String>) {
        self.note(&self.pings, (self.mono(), problems));
    }

    fn notify(&self, state: &str) {
        self.note(&self.notified, (self.mono(), state.into()));
    }

    fn log(&self, text: &str) {
        assert!(!text.contains(char::is_control), "{text:?}");
        if text.contains("; sealed ") && text.starts_with("hour ") {
            self.clock.advance(self.sealing.get()); // lo dice al acabar
        }
        self.note(&self.logged, text.into());
    }
}

struct FakeLink {
    stage: Rc<Stage>,
    how: Dial,
    /// La respuesta al saludo, antes de recogerla.
    answer: Option<Vec<u8>>,
}

impl Link for FakeLink {
    fn receive(&mut self) -> Option<Arrival> {
        let now = World::now(&self.stage);
        match (self.how, self.answer.take()) {
            (Dial::Good | Dial::Stuck | Dial::NotFound, Some(answer)) => {
                return Some(Arrival::Bytes(now, answer));
            }
            (Dial::Dead, _) => return Some(Arrival::End(now, "Closed: x".into())),
            _ => {}
        }
        let step = self.stage.step(now.mono_ms + TICK_MS);
        let until = step.as_ref().map_or(now.mono_ms + TICK_MS, |(at, _)| *at);
        self.stage.clock.advance(until.saturating_sub(now.mono_ms));
        let now = World::now(&self.stage);
        // Lo que esperaba a que lo atendieran lleva la hora en que llegó.
        let late = now.mono_ms - until.min(now.mono_ms);
        let came = Moment {
            wall_ms: now.wall_ms - i64::try_from(late).unwrap(),
            mono_ms: now.mono_ms - late,
        };
        match step?.1 {
            Step::Bytes(bytes) if self.how != Dial::Silent => Some(Arrival::Bytes(came, bytes)),
            Step::Cut => Some(Arrival::End(came, "Closed: cut".into())),
            Step::Jump(ms) => {
                self.stage.clock.now.set(now.wall_ms + ms);
                None
            }
            Step::Do(what) => {
                what();
                None
            }
            Step::Bytes(_) | Step::Nothing => None,
        }
    }

    fn send(&mut self, bytes: &[u8]) -> Result<(), String> {
        let at = self.stage.mono();
        if let Some(request) = bytes.strip_prefix(b"GET /ws HTTP/1.1\r\n") {
            let request = std::str::from_utf8(request).unwrap();
            let key = request.split("Sec-WebSocket-Key: ").nth(1).unwrap();
            let key = key.split("\r\n").next().unwrap();
            let good = answer(key);
            self.answer = Some(match self.how {
                Dial::NotFound => b"HTTP/1.1 404 Not Found\r\n\r\n".to_vec(),
                _ => good.into_bytes(),
            });
            return Ok(());
        }
        if self.how == Dial::Stuck {
            self.stage.clock.advance(5000);
            return Err("TimeoutError: openssl takes nothing in 5s".into());
        }
        // De menos de 126 bytes, y enmascarada.
        let (mask, body) = bytes[2..].split_at(4);
        assert_eq!(usize::from(bytes[1]), 0x80 | body.len());
        let clear = body.iter().zip(mask.iter().cycle()).map(|(b, m)| b ^ m);
        let text = String::from_utf8_lossy(&clear.collect::<Vec<_>>()).into_owned();
        let sent = (at, bytes[0] & 0x0f, text);
        self.stage.note(&self.stage.sent, sent);
        Ok(())
    }

    fn close(&mut self) -> String {
        String::new()
    }
}

fn text(payload: &[u8]) -> Step {
    Step::Bytes(server_frame(ws::TEXT, payload, true))
}

/// Precios de `from` a `to`, cada segundo.
fn stream(from: u64, to: u64) -> impl Iterator<Item = (u64, Step)> {
    let ctx: Value = serde_json::from_str(CTX).unwrap();
    let message = prices(&ctx);
    (from..to).step_by(1000).map(move |at| (at, text(&message)))
}

/// De lo sellado, los eventos y los marks, en orden.
fn events(root: &Path) -> Vec<String> {
    let text: String = sealed(root).into_iter().map(|(_, text)| text).collect();
    let lines = text
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap());
    lines
        .map(|line| match line.get("ev") {
            Some(ev) => ev.as_str().unwrap().to_string(),
            None => "price".to_string(),
        })
        .collect()
}

/// Los mismos, sin los precios ni el reloj, que llega cuando quiere.
fn story(root: &Path) -> Vec<String> {
    let mut events = events(root);
    events.retain(|ev| ev != "price" && ev != "clock");
    events
}

#[test]
fn records_the_same_as_the_python_one() {
    // golden.json lleva el guion y lo que sella el de Python; tests/mark_golden.py cuenta cómo sale.
    let golden: Value = serde_json::from_str(include_str!("golden.json")).unwrap();
    let int = |v: &Value| v.as_u64().unwrap();
    let mut steps = Vec::new();
    for step in golden["steps"].as_array().unwrap() {
        let at = int(&step[0]);
        match step[1].as_str().unwrap() {
            "stream" => {
                let times = (at..int(&step[2])).step_by(usize::try_from(int(&step[3])).unwrap());
                steps.extend((0..).zip(times).map(|(n, t)| (t, text(&stream_message(n)))));
            }
            "jump" => steps.push((at, Step::Jump(step[2].as_i64().unwrap()))),
            _ => {
                let mut bytes = Vec::new();
                for frame in step[2].as_array().unwrap() {
                    let body = frame[1].as_str().unwrap();
                    bytes.extend(match frame[0].as_str().unwrap() {
                        "close" => {
                            let code: u16 = body.parse().unwrap();
                            server_frame(ws::CLOSE, &code.to_be_bytes(), true)
                        }
                        _ => server_frame(ws::TEXT, body.as_bytes(), true),
                    });
                }
                steps.push((at, Step::Bytes(bytes)));
            }
        }
    }
    let stage = Stage::new(golden["start"].as_i64().unwrap(), steps);
    for check in golden["clocks"].as_array().unwrap() {
        stage.checks.borrow_mut().push_back(match check.as_str() {
            Some(error) => (Err(error.into()), 0),
            None => {
                let [skew, rtt, delay] = [0, 1, 2].map(|i| check[i].as_i64().unwrap());
                (Ok((skew, rtt)), delay.unsigned_abs())
            }
        });
    }
    let dir = TempDir::new("golden");
    Recorder::new(&stage, open(dir.path()))
        .run("hl-recorder")
        .unwrap();
    let pid = format!("\"pid\":{}}}", std::process::id());
    let files: Vec<Value> = sealed(dir.path())
        .into_iter()
        .map(|(name, text)| {
            let text = text.replace(&pid, "\"pid\":0}");
            let sha1: String = ws::sha1(text.as_bytes())
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect();
            json!([name, text.lines().count(), sha1, text.lines().last()])
        })
        .collect();
    assert_eq!(Value::from(files), golden["files"]);
}

/// Como `stream_message` de tests/mark_golden.py.
fn stream_message(n: u64) -> Vec<u8> {
    let unless = |every: u64, value: Value| {
        if n.is_multiple_of(every) {
            Value::Null
        } else {
            value
        }
    };
    prices(&json!({
        "funding": "0.0000125",
        "openInterest": format!("{}.5", 37000 + n),
        "oraclePx": format!("{}.0", 64949 + n % 7),
        "markPx": format!("{}.{}", 64900 + n / 3 % 50, n % 10 / 3),
        "premium": format!("-0.0004{}", n % 100),
        "midPx": unless(17, format!("{}.5", 64922 + n % 5).into()),
        "impactPxs": unless(23, json!(["64922.0", format!("{}.0", 64923 + n % 5), "x"])),
    }))
}

#[test]
fn seals_what_a_dead_one_left_and_its_own_on_the_way_out() {
    let dir = TempDir::new("run");
    drop(open(dir.path()));
    fs::write(
        dir.path().join("marks-tmp/old.jsonl"),
        "{\"t\":1}\n{\"t\":2,\"ev\"",
    )
    .unwrap();
    let stage = Stage::new(H0_MS, stream(500, 3000));
    stage.record(dir.path()).unwrap();
    let all = sealed(dir.path());
    assert_eq!((all.len(), all[0].1.as_str()), (2, "{\"t\":1}\n"));
    assert_eq!(
        story(dir.path()),
        ["start", "connect", "disconnect", "stop"]
    );
    assert_eq!(files(dir.path()).len(), 3); // y el candado
    let sent = stage.sent.borrow();
    assert_eq!((sent[0].1, sent[0].2.as_str()), (ws::TEXT, SUBSCRIBE));
    assert_eq!(sent.last().unwrap().1, ws::CLOSE);
    let notified: Vec<_> = stage
        .notified
        .borrow()
        .iter()
        .map(|(_, s)| s.clone())
        .collect();
    assert_eq!(notified, ["READY=1", "WATCHDOG=1", "STOPPING=1"]);
    assert_eq!(
        stage.logged.borrow()[0],
        "sealed what was left: 19700101T000000.001Z_19700101T000000.001Z.jsonl.gz"
    );
}

#[test]
fn another_run_in_the_same_hour_adds_to_its_coverage() {
    let dir = TempDir::new("again");
    let mut parts = Vec::new();
    for (from, to) in [(0, 1800), (1802, 3610)] {
        let stage = Stage::new(
            H0_MS + from * 1000,
            stream(500, (to - from).unsigned_abs() * 1000),
        );
        stage.record(dir.path()).unwrap();
        parts.push(stage);
    }
    let all = sealed(dir.path());
    assert_eq!(all.len(), 3);
    let hour: Value = serde_json::from_str(all[1].1.lines().last().unwrap()).unwrap();
    assert_eq!(hour["messages"], 3598);
    assert!(hour["coverage"].as_f64().unwrap() > 0.99, "{hour}");
    // Ninguna mala: la primera acabó a medias y la segunda cuenta las dos partes.
    assert!(
        parts
            .iter()
            .all(|s| s.pinged().iter().all(|(_, fail)| !fail))
    );
}

#[test]
fn pings_every_five_minutes_without_a_gap_and_says_fail_for_a_bad_hour() {
    let dir = TempDir::new("pings");
    drop(open(dir.path()));
    fs::write(dir.path().join("marks/x.jsonl.gz"), "").unwrap(); // no es la primera vez que graba
    let script = stream(500, 610_000) // dos pings
        .chain(stream(625_000, 700_000)) // un hueco de más de 10 s: la cuenta empieza otra vez
        .chain(stream(709_000, 1_000_000)) // uno de menos no la para
        .chain(stream(2_000_000, 4_000_000));
    let stage = Stage::new(H0_MS, script);
    stage.record(dir.path()).unwrap();
    // Tras el corte largo reconecta a ratos: el primer precio llega con él.
    let pinged = stage.pinged();
    let good: Vec<u64> = pinged
        .iter()
        .filter(|(_, f)| !f)
        .map(|(at, _)| at / 1000)
        .collect();
    assert_eq!(good[..3], [300, 600, 925]);
    let first = good[3];
    assert!((2300..2370).contains(&first), "{good:?}");
    // Tras el `/fail` de la hora, el bueno tarda 5 min: si no, lo taparía.
    let after = [1, 2, 3, 4].map(|n| first + n * 300);
    assert_eq!(good[4..], [&after[..], &[3900]].concat());
    let pings = stage.pings.borrow();
    let fails: Vec<_> = pings.iter().filter(|(_, why)| !why.is_empty()).collect();
    assert_eq!(fails.len(), 1);
    assert_eq!(fails[0].0 / 1000, 3600);
    assert!(
        fails[0].1[0].starts_with("hour 2026-11-15T18: coverage "),
        "{fails:?}"
    );
}

#[test]
fn does_not_ping_with_an_unchecked_clock_nor_fail_in_its_first_hour() {
    let dir = TempDir::new("unchecked");
    let stage = Stage::new(H0_MS + 1_800_000, stream(500, 2_000_000));
    let bad = [
        Err("no route".into()),
        Ok((5000, 100)),
        Ok((10, 100)),
        Ok((10, 100)),
    ];
    stage
        .checks
        .borrow_mut()
        .extend(bad.map(|check| (check, 0)));
    stage.record(dir.path()).unwrap();
    let pinged = stage.pinged();
    assert_eq!(pinged[0].0 / 1000, 1201); // en cuanto hay una buena
    assert!(pinged.iter().all(|(_, fail)| !fail), "{pinged:?}");
}

#[test]
fn a_restart_in_its_first_hour_does_not_fail_and_the_next_bad_one_does() {
    let dir = TempDir::new("first-hour");
    let one = Stage::new(H0_MS + 1_800_000, stream(500, 60_000));
    one.record(dir.path()).unwrap();
    assert!(one.pinged().is_empty());
    // Vuelve en la misma hora; de la siguiente falta la mitad.
    let script = stream(500, 3_500_000).chain([(5_400_000, Step::Nothing)]);
    let two = Stage::new(H0_MS + 1_870_000, script);
    two.record(dir.path()).unwrap();
    let pings = two.pings.borrow();
    let fails: Vec<_> = pings.iter().filter(|(_, why)| !why.is_empty()).collect();
    assert_eq!(fails.len(), 1, "{fails:?}");
    assert!(fails[0].1[0].starts_with("hour 2026-11-15T19: coverage "));
    // Con algo de otra hora, reiniciar no lo calla.
    let three = Stage::new(H0_MS + 3 * HOUR_MS + 1_800_000, stream(500, 1_810_000));
    three.record(dir.path()).unwrap();
    let pings = three.pings.borrow();
    let last = &pings.last().unwrap().1;
    assert!(last[0].starts_with("hour 2026-11-15T21: coverage "));
}

#[test]
fn nothing_is_fine_until_what_could_not_be_sealed_is() {
    let dir = TempDir::new("stuck");
    let [marks, aside] = ["marks", "aside"].map(|name| dir.path().join(name));
    let (from, to) = (marks.clone(), aside.clone());
    let breaks = move || {
        fs::rename(&from, &to).unwrap();
        std::os::unix::fs::symlink("/proc", &from).unwrap(); // ahí no se puede enlazar
    };
    let fixes = move || {
        fs::remove_file(&marks).unwrap();
        fs::rename(&aside, &marks).unwrap();
    };
    let script = stream(500, 950_000)
        .chain([(950_100, Step::Do(Box::new(breaks)))])
        .chain(stream(950_500, 2_000_000))
        .chain([(2_000_100, Step::Do(Box::new(fixes)))])
        .chain(stream(2_000_500, 5_000_000));
    let stage = Stage::new(H0_MS - 1_000_000, script);
    stage.record(dir.path()).unwrap();
    let pinged: Vec<_> = stage
        .pinged()
        .iter()
        .map(|(at, fail)| (at / 1000, *fail))
        .collect();
    // Graba sin un hueco, pero hasta que sella la hora siguiente, y con ella la atascada, calla.
    let want = [
        (300, false),
        (600, false),
        (900, false),
        (1000, true),
        (4600, false),
        (4900, false),
    ];
    assert_eq!(pinged, want);
    assert_eq!(sealed(dir.path()).len(), 3);
}

#[test]
fn what_waits_while_it_seals_keeps_its_time() {
    let dir = TempDir::new("late");
    let stage = Stage::new(H0_MS - 60_000, stream(500, 120_000));
    stage.sealing.set(15_000); // más que el silencio que da una conexión por muerta
    stage.record(dir.path()).unwrap();
    let all = sealed(dir.path());
    assert_eq!(all.len(), 2);
    let times: Vec<i64> = all
        .iter()
        .flat_map(|(_, text)| text.lines())
        .map(|line| serde_json::from_str::<Value>(line).unwrap())
        .filter(|line| line.get("ev").is_none())
        .map(|line| line["t"].as_i64().unwrap() - (H0_MS - 60_000))
        .collect();
    let want: Vec<i64> = (0..120).map(|n| n * 1000 + 500).collect();
    assert_eq!(times, want);
    assert_eq!(stage.dialed.borrow().len(), 1);
}

#[test]
fn only_a_price_says_that_the_connection_is_alive() {
    // Conteste lo que conteste el servidor: sin precios, a los 10 s, otra conexión.
    for other in [
        server_frame(ws::TEXT, br#"{"channel":"pong"}"#, true),
        server_frame(ws::TEXT, br#"{"channel":"error","data":"x"}"#, true),
        server_frame(ws::TEXT, br#"{"channel":"subscriptionResponse"}"#, true),
        server_frame(ws::TEXT, br#"{"channel":"activeAssetCtx"}"#, true),
        server_frame(ws::TEXT, b"x", true),
        server_frame(9, b"", true),
        server_frame(ws::PONG, b"", true),
    ] {
        let dir = TempDir::new("alive");
        let others = (5500..20_000).step_by(1000);
        let others = others.map(move |at| (at, Step::Bytes(other.clone())));
        let stage = Stage::new(H0_MS, stream(500, 5000).chain(others));
        stage.record(dir.path()).unwrap();
        // El último precio llega a los 4,5 s; con la espera de 2 s, la siguiente conexión.
        let dialed: Vec<_> = stage.dialed.borrow().iter().map(|(at, _)| *at).collect();
        assert_eq!(dialed, [0, 17_500]);
        let text: String = sealed(dir.path()).into_iter().map(|(_, t)| t).collect();
        assert!(text.contains("no BTC activeAssetCtx for 10 s"), "{text}");
    }
}

#[test]
fn a_connection_that_cannot_be_opened_is_tried_the_other_way_and_again() {
    let dir = TempDir::new("dial");
    let stage = Stage::new(H0_MS, stream(40_500, 45_000));
    stage.dials.borrow_mut().extend([
        Dial::Silent, // 10 s
        Dial::Dead,
        Dial::NotFound, // si contesta, no hace falta la otra
        Dial::Dead,
        Dial::Dead,
    ]);
    stage.record(dir.path()).unwrap();
    let dialed: Vec<_> = stage
        .dialed
        .borrow()
        .iter()
        .map(|(at, f)| (at / 1000, f.clone()))
        .collect();
    let want = [
        (0, "-4"),
        (10, "-6"),
        (12, "-4"),
        (16, "-4"),
        (16, "-6"),
        (24, "-4"),
        (50, "-4"),
    ];
    let want: Vec<_> = want.iter().map(|(at, f)| (*at, f.to_string())).collect();
    // La sexta abre, pero sin un precio en 10 s; los siguientes ya no llegan: acaba el guion.
    assert_eq!(dialed[..6], want[..6]);
    let all: String = sealed(dir.path()).into_iter().map(|(_, t)| t).collect();
    for why in [
        "connect failed: TimeoutError: no websocket in 10 s",
        "connect failed: ProtocolError: expected 101, got 'HTTP/1.1 404 Not Found'",
        "connect failed: Closed: x",
        "TimeoutError: no BTC activeAssetCtx for 10 s",
    ] {
        assert!(all.contains(&format!("\"why\":\"{why}\"")), "{why}: {all}");
    }
    // Y mientras tanto systemd sabe que está vivo.
    let alive: Vec<_> = stage
        .notified
        .borrow()
        .iter()
        .filter(|(_, s)| s == "WATCHDOG=1")
        .map(|(at, _)| *at)
        .collect();
    assert!(alive.windows(2).all(|w| w[1] - w[0] <= 12_000), "{alive:?}");
}

#[test]
fn a_server_that_goes_away_or_takes_nothing_is_left_at_once() {
    let dir = TempDir::new("gone");
    let script = stream(500, 5000)
        .chain([(5100, Step::Cut)])
        .chain(stream(8000, 90_000));
    let stage = Stage::new(H0_MS, script);
    stage.dials.borrow_mut().extend([Dial::Good, Dial::Stuck]);
    stage.record(dir.path()).unwrap();
    let dialed: Vec<_> = stage.dialed.borrow().iter().map(|(at, _)| *at).collect();
    assert_eq!(dialed, [0, 7100, 16_100]); // 2 s, y tras los 5 s de atasco, 4 más
    // Un ping de la aplicación cada 30 s.
    let sent = stage.sent.borrow();
    let pings: Vec<_> = sent
        .iter()
        .filter(|(_, _, t)| t == APP_PING)
        .map(|(at, ..)| at / 1000)
        .collect();
    assert_eq!(pings, [47, 77]);
}

#[test]
fn only_the_last_ping_of_many_is_answered() {
    let dir = TempDir::new("pong");
    let mut flood = server_frame(9, b"first", true).repeat(4000);
    flood.extend(server_frame(9, b"last", true));
    let stage = Stage::new(H0_MS, [(500, Step::Bytes(flood)), (900, Step::Nothing)]);
    stage.record(dir.path()).unwrap();
    let sent = stage.sent.borrow();
    let pongs: Vec<_> = sent.iter().filter(|(_, op, _)| *op == ws::PONG).collect();
    assert_eq!(pongs, [&(500, ws::PONG, "last".to_string())]);
}

#[test]
fn an_almost_full_disk_stops_the_prices_until_there_is_room() {
    let dir = TempDir::new("disk");
    let stage = Stage::new(H0_MS, stream(500, 200_000));
    *stage.free.borrow_mut() = Ok(199_999_999);
    let mut recorder = Recorder::new(&stage, open(dir.path()));
    recorder.check_limits().unwrap(); // aún no se sabe
    recorder.low_room = Some(5);
    recorder.check_limits().unwrap();
    assert!(recorder.paused == Some(Paused::Disk));
    let ctx: Value = serde_json::from_str(CTX).unwrap();
    assert!(recorder.message(&prices(&ctx)).unwrap()); // la conexión sigue viva
    for noise in [
        r#"{"channel":"error"}"#,
        r#"{"channel":"subscriptionResponse"}"#,
        "x",
    ] {
        recorder.message(noise.as_bytes()).unwrap(); // ni esto se escribe
    }
    assert!(!recorder.steady.is_on(0)); // y no cuenta para el aviso
    recorder.low_room = None;
    recorder.check_limits().unwrap();
    recorder.message(&prices(&ctx)).unwrap();
    recorder.files.seal().unwrap();
    assert_eq!(events(dir.path()), ["paused", "resumed", "price"]);
    drop(recorder);
    // Y en marcha: se sabe a la primera vuelta y se sigue diciendo solo una vez.
    let other = TempDir::new("disk-on");
    stage.record(other.path()).unwrap();
    assert_eq!(
        story(other.path()),
        ["start", "paused", "connect", "disconnect", "stop"]
    );
    assert!(
        stage
            .logged
            .borrow()
            .iter()
            .any(|l| l.contains("only 199999999 bytes free"))
    );
    // Sin poder saberlo, graba.
    let third = TempDir::new("disk-unknown");
    let stage = Stage::new(H0_MS, stream(500, 3000));
    *stage.free.borrow_mut() = Err("no stat".into());
    stage.record(third.path()).unwrap();
    assert_eq!(
        events(third.path())
            .iter()
            .filter(|e| *e == "price")
            .count(),
        3
    );
}

#[test]
fn a_flood_stops_at_the_limit_of_the_hour_and_says_little() {
    let dir = TempDir::in_memory("flood");
    // Unos 100 MB de mensajes que no se entienden, con algún precio, y luego solo precios.
    let bad = format!(
        r#"{{"channel":"activeAssetCtx","x":"{}"}}"#,
        r"\\".repeat(75)
    );
    let ctx: Value = serde_json::from_str(CTX).unwrap();
    let mut noise = server_frame(ws::TEXT, bad.as_bytes(), true).repeat(5000);
    noise.extend(server_frame(ws::TEXT, &prices(&ctx), true));
    let script = (1..60)
        .map(move |n| (n * 1000, Step::Bytes(noise.clone())))
        .chain(stream(60_500, 80_000));
    let stage = Stage::new(H0_MS - 65_000, script);
    stage.record(dir.path()).unwrap();
    let all = sealed(dir.path());
    assert_eq!(all.len(), 2);
    let size = all[0].1.len() as u64;
    assert!(
        (MAX_HOUR_BYTES..MAX_HOUR_BYTES + 3000).contains(&size),
        "{size}"
    );
    let story = story(dir.path());
    assert_eq!(story.iter().filter(|e| *e == "paused").count(), 1);
    // En cuanto cambia la hora, otra vez.
    assert!(
        all[1].1.lines().count() > 10 && all[1].1.contains("resumed"),
        "{}",
        all[1].1
    );
    assert!(stage.logged.borrow().len() < 60);
}

#[test]
fn what_cannot_be_sealed_is_said_and_recording_goes_on() {
    let dir = TempDir::new("unsealed");
    drop(open(dir.path()));
    let marks = dir.path().join("marks");
    fs::remove_dir(&marks).unwrap();
    std::os::unix::fs::symlink("/proc", &marks).unwrap(); // ahí no se puede enlazar
    fs::write(
        dir.path().join("marks-tmp/20261115T165959.000Z.7.jsonl"),
        "{\"t\":1}\n",
    )
    .unwrap();
    let stage = Stage::new(H0_MS - 700_000, stream(500, 1_400_000));
    let Err(Broken(e)) = stage.record(dir.path()) else {
        panic!("sealed into /proc")
    };
    assert!(e.contains("cannot link"), "{e}");
    let pings = stage.pings.borrow();
    // Al arrancar y al acabar la hora, y ninguno bueno, aunque grabe bien más de 10 min antes de la
    // hora (lo que falló al arrancar) y otros tantos después (lo que falló al sellarla).
    assert_eq!(pings.len(), 2);
    assert!(
        pings
            .iter()
            .all(|(_, why)| why.iter().any(|w| w.contains("cannot link"))),
        "{pings:?}"
    );
    fs::remove_file(&marks).unwrap();
    // Al arreglarlo sale todo.
    let stage = Stage::new(H0_MS + 700_000, stream(500, 2000));
    stage.record(dir.path()).unwrap();
    assert_eq!(
        events(dir.path()).iter().filter(|e| *e == "price").count(),
        1400 + 2 + 1 // y la que dejó el muerto
    );
}

#[test]
fn a_disk_that_does_not_write_ends_it() {
    let dir = TempDir::new("nowrite");
    let stage = Stage::new(H0_MS, stream(500, 5000));
    let mut recorder = Recorder::new(&stage, open(dir.path()));
    fs::remove_dir_all(dir.path().join("marks-tmp")).unwrap();
    let Err(Broken(e)) = recorder.run("test") else {
        panic!("it wrote nowhere")
    };
    assert!(e.contains("cannot create"), "{e}");
}

/// Lo que ocupa este proceso (kB), sus descriptores y sus hijos.
fn usage() -> (i64, usize, usize) {
    let status = fs::read_to_string("/proc/self/status").unwrap();
    let line = status.lines().find(|l| l.starts_with("RssAnon:")).unwrap();
    let kb = line.split_whitespace().nth(1).unwrap().parse().unwrap();
    let mut children = 0;
    for task in fs::read_dir("/proc/self/task").unwrap() {
        let path = task.unwrap().path().join("children");
        children += fs::read_to_string(path)
            .unwrap_or_default()
            .split_whitespace()
            .count();
    }
    (kb, fs::read_dir("/proc/self/fd").unwrap().count(), children)
}

/// Una semana de precios, con un corte cada 20 min, y miles de conexiones con un hijo de verdad.
///
/// La lanza `a_week_and_thousands_of_connections_use_flat_memory`, en un proceso aparte: los demás
/// tests corren a la vez en este.
#[test]
#[ignore = "launched by a_week_and_thousands_of_connections_use_flat_memory"]
fn week_child() {
    const DAY: u64 = 24 * 3_600_000;
    let dir = TempDir::in_memory("mark-week");
    let days = Rc::new(RefCell::new(Vec::new()));
    let seen = Rc::clone(&days);
    let ctx: Value = serde_json::from_str(CTX).unwrap();
    let message = prices(&ctx);
    let script = (0..7 * DAY / 1000).map(move |n| {
        if n % 86_400 == 86_399 {
            seen.borrow_mut().push(usage());
        }
        let step = if n % 1200 == 1199 {
            Step::Cut
        } else {
            text(&message)
        };
        (n * 1000 + 500, step)
    });
    let stage = Stage::new(H0_MS, script);
    stage.forgetful.set(true);
    stage.record(dir.path()).unwrap();
    assert_eq!(sealed(dir.path()).len(), 7 * 24);
    let days = days.borrow();
    println!("day {}", days[0].0);
    println!("week {}", days[6].0);
    assert!(stage.dials_made.get() > 500);

    let clock = crate::clock::SystemClock::new();
    let connect = || {
        let mut link = tls::Tls::open("cat", &[], clock).unwrap();
        link.send(b"hello").unwrap();
        while link.receive().is_none() {}
        link.close();
    };
    connect();
    let before = usage();
    (0..3000).for_each(|_| connect());
    let after = usage();
    println!("before {}", before.0);
    println!("after {}", after.0);
    assert_eq!((after.1, after.2), (before.1, before.2)); // ni descriptores ni procesos
    assert_eq!(after.2, 0);
}

#[test]
fn a_week_and_thousands_of_connections_use_flat_memory() {
    let exe = std::env::current_exe().unwrap();
    let name = "mark::tests::week_child";
    let args = ["--exact", name, "--ignored", "--nocapture"];
    let limit = std::time::Duration::from_secs(600);
    let out = crate::run::run_ok(exe.to_str().unwrap(), &args, b"", 1 << 24, limit).unwrap();
    let out = String::from_utf8(out).unwrap();
    let kb = |what: &str| -> i64 {
        let found = out.lines().find_map(|l| l.strip_prefix(what));
        found.unwrap().trim().parse().unwrap()
    };
    let (day, week, before, after) = (kb("day "), kb("week "), kb("before "), kb("after "));
    // Directo a stderr, y no con eprintln!: así la cifra queda en el log aunque el test pase.
    let said = format!(
        "mark, RssAnon: after a day {day} kB, after a week {week} kB; \
         before 3000 connections {before} kB, after {after} kB\n"
    );
    let _ = std::io::Write::write_all(&mut std::io::stderr(), said.as_bytes());
    assert!(week <= day + 512 && after <= before + 512, "{said}");
}
