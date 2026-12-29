//! Las pasadas enteras, con la API y el reloj simulados y el gzip de verdad.

use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::fmt::Write;
use std::fs;
use std::path::Path;

use serde_json::{Value, json};

use super::*;
use crate::api::{Answer, Failure, Post};
use crate::testutil::{FakeClock, TempDir, files, open};

const MIN: i64 = 60_000;
const NOW: i64 = 1_794_420_000_000; // 2026-11-11 18:00:00 UTC
const NAME: &str = "20261111T180000Z.json.gz";
const PASS: i64 = 15 * MIN;

/// Una API que da las velas y los pagos que le toca a la hora del reloj, y apunta lo que le piden.
struct FakeApi<'a> {
    clock: &'a FakeClock,
    /// Lo que contesta la próxima vez a cada cosa (un intervalo o el tipo de petición) en vez de lo suyo.
    instead: RefCell<HashMap<String, VecDeque<Result<Answer, Failure>>>>,
    asked: RefCell<Vec<Value>>,
    /// El último pago que tiene.
    paid_ms: Option<i64>,
}

impl<'a> FakeApi<'a> {
    fn new(clock: &'a FakeClock) -> Self {
        FakeApi {
            clock,
            instead: RefCell::default(),
            asked: RefCell::default(),
            paid_ms: None,
        }
    }

    fn answer(&self, what: &str, answer: Result<Answer, Failure>) {
        self.instead
            .borrow_mut()
            .entry(what.into())
            .or_default()
            .push_back(answer);
    }

    /// Lo pedido hasta ahora de `what`, y lo olvida todo.
    fn take(&self, what: &str) -> Vec<Value> {
        self.asked
            .take()
            .into_iter()
            .filter(|p| about(p) == what)
            .collect()
    }
}

/// De qué es una petición: su intervalo, o su tipo.
fn about(payload: &Value) -> &str {
    payload["req"]["interval"]
        .as_str()
        .unwrap_or_else(|| payload["type"].as_str().unwrap())
}

impl Post for FakeApi<'_> {
    fn post(&self, payload: &str) -> Result<Answer, Failure> {
        let payload: Value = serde_json::from_str(payload).unwrap();
        self.asked.borrow_mut().push(payload.clone());
        self.clock.advance(200);
        let what = about(&payload);
        if let Some(answer) = self
            .instead
            .borrow_mut()
            .get_mut(what)
            .and_then(VecDeque::pop_front)
        {
            return answer;
        }
        ok(match payload["type"].as_str().unwrap() {
            "candleSnapshot" => {
                let req = &payload["req"];
                assert_eq!(req["coin"], "BTC");
                let (start, end) = (
                    req["startTime"].as_i64().unwrap(),
                    req["endTime"].as_i64().unwrap(),
                );
                let step = INTERVALS.iter().find(|i| i.name == what).unwrap().step_ms;
                let window = end / step * step - (API_ROWS - 1) * step;
                rows(what, step, start.max(window), end)
            }
            "fundingHistory" => {
                let start = payload["startTime"].as_i64().unwrap();
                let end = payload["endTime"]
                    .as_i64()
                    .unwrap()
                    .min(self.paid_ms.unwrap_or(i64::MAX));
                payments(start, end)
            }
            "meta" => META.into(),
            "userFees" => FEES.into(),
            other => panic!("asked for {other}"),
        })
    }
}

const META: &str =
    r#"{"universe":[{"szDecimals":5,"name":"BTC","maxLeverage":40}],"marginTables":[]}"#;
const FEES: &str =
    r#"{"dailyUserVlm":[],"feeSchedule":{"cross":"0.00045","add":"0.00015","tiers":{}}}"#;

fn ok(body: String) -> Result<Answer, Failure> {
    status(200, &body)
}

fn status(status: u16, body: &str) -> Result<Answer, Failure> {
    Ok(Answer {
        status,
        date: String::new(),
        body: body.into(),
    })
}

/// Las velas de un intervalo que abren entre `first` y `last`, como las da la API.
fn rows(name: &str, step: i64, first: i64, last: i64) -> String {
    let mut text = String::from("[");
    for t in ((first + step - 1).div_euclid(step) * step..=last).step_by(step as usize) {
        let price = 50_000 + t / MIN % 1000;
        write!(
            text,
            r#"{{"t":{t},"T":{},"s":"BTC","i":"{name}","o":"{price}.0","c":"{}.0","h":"{}.0","l":"{}.0","v":"1.5","n":7}},"#,
            t + step - 1, price + 1, price + 2, price - 1,
        )
        .unwrap();
    }
    text.truncate(text.len().max(2) - 1);
    text + "]"
}

/// Una página de pagos: el primero, a las 00:00 del 2023-05-12, y uno cada hora.
fn payments(start: i64, end: i64) -> String {
    let mut page = Vec::new();
    let mut hour = (start - 48 + HOUR_MS - 1).div_euclid(HOUR_MS) * HOUR_MS;
    while hour + 48 <= end && page.len() < 500 {
        page.push(json!({"coin": "BTC", "fundingRate": "0.0000125", "premium": "-0.0001", "time": hour + 48}));
        hour += HOUR_MS;
    }
    Value::from(page).to_string()
}

/// Hace una pasada y devuelve lo que fue mal, todo junto.
fn pass(dir: &Path, clock: &FakeClock, api: &FakeApi) -> Vec<String> {
    let Outcome { failed, lost, .. } = report(dir, clock, api);
    [lost, failed].concat()
}

/// Hace una pasada y devuelve lo de los dos checks junto.
fn report(dir: &Path, clock: &FakeClock, api: &FakeApi) -> Outcome {
    full_report(dir, clock, api).together()
}

/// Hace una pasada.
fn full_report(dir: &Path, clock: &FakeClock, api: &FakeApi) -> Report {
    let store = open(dir);
    let api = Api::new(api, &clock, store.weights());
    Pass {
        store: &store,
        api,
        clock: &clock,
    }
    .run()
}

/// Una respuesta de velas sin las que abren entre `from` y `to`.
fn holed(body: &str, from: i64, to: i64) -> String {
    let mut rows: Vec<Value> = serde_json::from_str(body).unwrap();
    rows.retain(|c| !(from..to).contains(&c["t"].as_i64().unwrap()));
    Value::from(rows).to_string()
}

/// Deja el funding, las reglas y las comisiones grabados, para mirar solo las velas.
fn seed(dir: &Path) {
    let store = open(dir);
    let end_s = NOW / 1000 - 1;
    store
        .seal(
            "funding",
            end_s,
            payments(NOW - HOUR_MS, NOW - 1).as_bytes(),
        )
        .unwrap();
    store.seal("meta", end_s, META.as_bytes()).unwrap();
    store.seal("fees", end_s, FEES.as_bytes()).unwrap();
}

fn sealed(dir: &Path, name: &str) -> Vec<u8> {
    let store = open(dir);
    let (folder, file) = name.rsplit_once('/').unwrap();
    let end_s = crate::clock::parse_stamp(file.strip_suffix(".json.gz").unwrap()).unwrap();
    store.read(folder, end_s).unwrap()
}

fn candle_files(dir: &Path) -> Vec<String> {
    files(dir)
        .into_iter()
        .filter(|f| f.starts_with("candles/"))
        .collect()
}

/// El contenido de todo lo sellado, por su nombre.
fn contents(dir: &Path) -> BTreeMap<String, Vec<u8>> {
    files(dir)
        .into_iter()
        .map(|f| (f.clone(), fs::read(dir.join(f)).unwrap()))
        .collect()
}

#[test]
fn records_every_interval_as_the_api_sent_it() {
    let (dir, clock) = (TempDir::new("all"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    let asked = api.asked.take();
    let names: Vec<&str> = asked.iter().take(7).map(about).collect();
    assert_eq!(names, ["1m", "5m", "15m", "30m", "1h", "4h", "1d"]);
    for (payload, interval) in asked.iter().zip(&INTERVALS) {
        let end = payload["req"]["endTime"].as_i64().unwrap();
        let req = json!({"coin": "BTC", "interval": interval.name, "startTime": 0, "endTime": end});
        assert_eq!(*payload, json!({"type": "candleSnapshot", "req": req}));
        let name = format!("candles/{}/{}.json.gz", interval.name, stamp(end / 1000));
        let step = interval.step_ms;
        let window = end / step * step - 4999 * step;
        assert_eq!(
            sealed(dir.path(), &name),
            rows(interval.name, step, window, end).as_bytes()
        );
    }
    assert_eq!(candle_files(dir.path()).len(), 7);
}

#[test]
fn the_next_pass_asks_from_the_last_recorded_candle_with_overlap() {
    let (dir, clock) = (TempDir::new("next"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    pass(dir.path(), &clock, &api);
    api.asked.take();
    clock.now.set(NOW + PASS);
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    for (payload, interval) in api.asked.take().iter().zip(&INTERVALS) {
        let step = interval.step_ms;
        let overlap = if step <= PASS { 60 } else { 6 };
        assert_eq!(
            payload["req"]["startTime"],
            NOW / step * step - overlap * step
        );
    }
    assert_eq!(candle_files(dir.path()).len(), 14);
}

#[test]
fn never_overwrites() {
    let (dir, clock) = (TempDir::new("twice"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    pass(dir.path(), &clock, &api);
    clock.now.set(NOW + PASS);
    pass(dir.path(), &clock, &api);
    let before = contents(dir.path());
    clock.now.set(NOW + PASS); // los mismos segundos: los mismos nombres
    let problems = pass(dir.path(), &clock, &api);
    assert_eq!(problems.len(), 7);
    assert!(
        problems.iter().all(|p| p.contains("never overwritten")),
        "{problems:?}"
    );
    assert_eq!(contents(dir.path()), before);
}

#[test]
fn an_unreadable_last_file_asks_for_the_whole_window() {
    let future = rows("5m", 5 * MIN, NOW + 60 * MIN, NOW + 90 * MIN);
    for (interval, bad) in [("15m", "not candles"), ("5m", future.as_str())] {
        let (dir, clock) = (TempDir::new("unreadable"), FakeClock::at(NOW));
        seed(dir.path());
        let api = FakeApi::new(&clock);
        pass(dir.path(), &clock, &api);
        api.asked.take();
        let folder = format!("candles/{interval}");
        open(dir.path())
            .seal(&folder, NOW / 1000 + 30, bad.as_bytes())
            .unwrap();
        clock.now.set(NOW + PASS);
        assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
        for payload in api.asked.take() {
            let whole = payload["req"]["startTime"] == 0;
            assert_eq!(whole, about(&payload) == interval, "{payload}");
        }
    }
}

#[test]
fn a_file_from_the_future_does_not_count() {
    let (dir, clock) = (TempDir::new("future"), FakeClock::at(NOW));
    seed(dir.path());
    let store = open(dir.path());
    for folder in ["candles/1m", "funding", "meta"] {
        store.seal(folder, 32_472_144_000, b"[]").unwrap(); // 2999
    }
    drop(store);
    let api = FakeApi::new(&clock);
    pass(dir.path(), &clock, &api);
    api.asked.take();
    clock.now.set(NOW + 24 * HOUR_MS);
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    let asked = api.asked.take();
    assert!(asked[0]["req"]["startTime"].as_i64().unwrap() > 0);
    assert_eq!(asked.iter().filter(|p| about(p) == "meta").count(), 1);
}

#[test]
fn a_failing_interval_does_not_stop_the_others() {
    let (dir, clock) = (TempDir::new("one-fails"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    api.answer("5m", status(400, "")); // una petición mala no se repite
    assert_eq!(
        pass(dir.path(), &clock, &api),
        ["5m: NOT RECORDED: HTTP 400"]
    );
    assert_eq!(api.take("5m").len(), 1);
    let names = candle_files(dir.path());
    assert_eq!(names.len(), 6);
    assert!(
        !names.iter().any(|f| f.starts_with("candles/5m/")),
        "{names:?}"
    );
}

#[test]
fn what_is_not_what_was_asked_for_is_not_sealed() {
    let (dir, clock) = (TempDir::new("bad"), FakeClock::at(NOW));
    let api = FakeApi::new(&clock);
    let candle = rows("30m", 30 * MIN, NOW, NOW);
    for (what, body) in [
        ("1m", "<html>"),
        ("5m", "[]"),
        ("15m", r#"{"error":"x"}"#),
        ("30m", &candle.replace("BTC", "ETH")),
        ("1h", &rows("1h", HOUR_MS, NOW + HOUR_MS, NOW + HOUR_MS)),
        ("4h", &rows("1h", HOUR_MS, NOW - HOUR_MS, NOW)),
        (
            "1d",
            &rows("1d", 24 * HOUR_MS, NOW - 48 * HOUR_MS, NOW)[1..],
        ),
        ("fundingHistory", "[]"),
        ("meta", r#"{"universe":[]}"#),
        ("userFees", r#"{"cross":"0.1","add":"0.1","tiers":{}}"#),
    ] {
        api.answer(what, ok(body.into()));
    }
    let problems = pass(dir.path(), &clock, &api);
    assert_eq!(problems.len(), 10, "{problems:?}");
    assert!(
        problems.iter().all(|p| p.contains("NOT RECORDED")),
        "{problems:?}"
    );
    assert_eq!(files(dir.path()), Vec::<String>::new());
}

#[test]
fn stops_starting_things_after_the_deadline() {
    let (dir, clock) = (TempDir::new("late"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    // Cada intervalo agota sus tres intentos, a 30 s cada uno más las esperas: 150 s.
    for interval in &INTERVALS {
        for _ in 0..3 {
            api.answer(interval.name, Err(Failure::Passing("timed out".into())));
        }
    }
    struct Slow<'a>(FakeApi<'a>);
    impl Post for Slow<'_> {
        fn post(&self, payload: &str) -> Result<Answer, Failure> {
            self.0.clock.advance(29_800);
            self.0.post(payload)
        }
    }
    let slow = Slow(api);
    let store = open(dir.path());
    let clock_ref = &clock;
    let api = Api::new(&slow, &clock_ref, store.weights());
    let problems = Pass {
        store: &store,
        api,
        clock: &clock_ref,
    }
    .run()
    .together()
    .failed;
    assert_eq!(problems.len(), 8); // a las 18:00 toca también el funding
    assert!(problems[3].contains("3 attempts failed"), "{problems:?}");
    assert_eq!(problems[5], format!("4h: NOT RECORDED: {OUT_OF_TIME}"));
    assert_eq!(problems[6], format!("1d: NOT RECORDED: {OUT_OF_TIME}"));
    assert_eq!(problems[7], format!("funding: NOT RECORDED: {OUT_OF_TIME}"));
    assert!(clock.mono.get() < 14 * 60_000, "{}", clock.mono.get()); // cabe en los 15 min
}

#[test]
fn what_was_just_closed_and_does_not_come_again_is_not_sealed() {
    let (dir, clock) = (TempDir::new("rerecord"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    pass(dir.path(), &clock, &api);
    clock.now.set(NOW + PASS);
    // La API contesta sin las de antes: sellarlo sería un incidente en el PC.
    api.answer("1m", ok(rows("1m", MIN, NOW, NOW + PASS)));
    let problems = pass(dir.path(), &clock, &api);
    assert_eq!(problems.len(), 1);
    assert!(
        problems[0].starts_with("1m: NOT RECORDED: the response lacks the candle"),
        "{problems:?}"
    );
    // La siguiente las pide otra vez, y no se ha perdido nada.
    clock.now.set(NOW + 2 * PASS);
    api.asked.take();
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    assert_eq!(api.take("1m")[0]["req"]["startTime"], NOW - 60 * MIN);
}

#[test]
fn a_hole_is_asked_for_again_before_sealing_and_said_if_it_stays() {
    let (dir, clock) = (TempDir::new("hole"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    pass(dir.path(), &clock, &api);
    let whole = |to: i64| rows("1m", MIN, NOW - 60 * MIN, to);
    let hole = |to: i64, size: i64| ok(holed(&whole(to), NOW + 2 * MIN, NOW + (2 + size) * MIN));
    let quiet = Vec::<String>::new();

    // Media respuesta suelta: a la segunda viene entera, y solo se sella esa.
    clock.now.set(NOW + PASS);
    api.asked.take();
    api.answer("1m", hole(NOW + PASS, 2));
    assert_eq!(pass(dir.path(), &clock, &api), quiet);
    let asked = api.take("1m");
    let ends: Vec<i64> = asked
        .iter()
        .map(|p| p["req"]["endTime"].as_i64().unwrap() - NOW - PASS)
        .collect();
    assert_eq!((ends[0], ends.len()), (0, 2));
    assert!((10_000..11_000).contains(&ends[1]), "{ends:?}");
    assert_eq!(candle_files(dir.path()).len(), 14);

    // Si sigue faltando, se sella la que menos le falte y se dice: nadie las pedirá ya.
    let later = NOW + 5 * 60 * MIN; // el solape de 1 h ya no llega al hueco
    clock.now.set(later);
    let start = NOW + PASS - 60 * MIN;
    let gap = |size: i64| {
        let from = NOW + 60 * MIN;
        ok(holed(
            &rows("1m", MIN, start, later),
            from,
            from + size * MIN,
        ))
    };
    api.answer("1m", gap(120));
    api.answer("1m", gap(150));
    let Outcome { failed, lost, .. } = report(dir.path(), &clock, &api);
    assert_eq!(failed, quiet);
    let said = "1m: recorded, but the API did not give 120 of the candles asked for, asked twice";
    assert_eq!(lost, [said]);
    assert_eq!(candle_files(dir.path()).len(), 21);
    assert_eq!(open(dir.path()).untold(Check::Candles), [said]);
    // La siguiente va bien, y no las trae.
    clock.now.set(later + PASS);
    api.asked.take();
    assert_eq!(pass(dir.path(), &clock, &api), quiet);
    let asked = api.take("1m");
    assert_eq!(asked.len(), 1);
    assert!(asked[0]["req"]["startTime"].as_i64().unwrap() > NOW + 180 * MIN);
}

#[test]
fn an_api_that_lags_is_not_a_loss() {
    let clock = FakeClock::at(NOW);
    let (dir, api) = (TempDir::new("lag"), FakeApi::new(&clock));
    seed(dir.path());
    pass(dir.path(), &clock, &api);
    // En cada pasada, 1m llega solo hasta hace `lag` minutos; devuelve lo que se avisa.
    let tell = |n: i64, lag: i64| {
        let now = NOW + n * PASS;
        clock.now.set(now);
        for _ in 0..2 {
            let rows = rows("1m", MIN, NOW - 60 * MIN, now - lag * MIN);
            api.answer("1m", ok(rows));
        }
        let report = full_report(dir.path(), &clock, &api);
        api.instead.take();
        assert!(report.candles.lost.is_empty(), "{:?}", report.candles.lost);
        report.to_tell_each(&open(dir.path()))[0].clone()
    };
    // Suelto, nada; y con la siguiente ya están todas.
    assert_eq!(tell(1, 14), None);
    assert_eq!(tell(2, 0), FINE);
    // Dos seguidas, como cualquier otro fallo que puede pasar.
    assert_eq!(tell(3, 14), None);
    assert_eq!(
        tell(4, 14),
        Some(vec![
            "1m: recorded, but without 4 candles that the next pass will ask for again".into()
        ])
    );
    assert_eq!(tell(5, 0), FINE);
}

#[test]
fn a_hole_is_lost_when_no_pass_will_ask_for_it_and_not_before() {
    // Dos velas que la API no da nunca: mientras caen en el solape, puede que lleguen.
    let clock = FakeClock::at(NOW);
    let (dir, api) = (TempDir::new("until-lost"), FakeApi::new(&clock));
    seed(dir.path());
    pass(dir.path(), &clock, &api);
    let (from, to) = (NOW + 2 * MIN, NOW + 4 * MIN);
    let mut story = Vec::new();
    for n in 1..=6 {
        let now = NOW + n * PASS;
        clock.now.set(now);
        for _ in 0..2 {
            api.answer(
                "1m",
                ok(holed(&rows("1m", MIN, now - 75 * MIN, now), from, to)),
            );
        }
        let Outcome { failed, lost, .. } = report(dir.path(), &clock, &api);
        api.instead.take();
        story.push((failed.len(), lost.len()));
    }
    // A los 75 min abre ya antes de lo que pedirá la siguiente: perdidas, y dicho una vez.
    assert_eq!(story, [(1, 0), (1, 0), (1, 0), (1, 0), (0, 1), (0, 0)]);
}

#[test]
fn what_was_lost_is_told_even_if_the_pass_ends_badly() {
    // La página del hueco queda sellada, y la siguiente falla: la sonda r2 del revisor B.
    let clock = FakeClock::at(NOW);
    let mut passes = Passes::new("bad-end", &clock);
    passes.next(&[]);
    let page = payments(NOW + 20 * HOUR_MS, NOW + 21 * HOUR_MS);
    for _ in 0..2 {
        passes.api.answer("fundingHistory", ok(page.clone()));
    }
    passes.api.answer("fundingHistory", status(400, ""));
    let [candles, extras] = passes.next(&[]);
    let extras = extras.unwrap();
    assert_eq!((candles, extras.len()), (FINE, 2));
    let lost = "funding: recorded, but the API did not give 19 payments";
    assert!(extras[0].starts_with(lost), "{extras:?}");
    assert_eq!(extras[1], "funding: NOT RECORDED: HTTP 400");
    // Sin haberlo dicho, lo dice la siguiente aunque vaya bien.
    let [_, extras] = passes.next(&[]);
    assert!(only(extras.as_ref(), lost), "{extras:?}");
}

#[test]
fn if_asking_again_fails_nothing_is_sealed_and_nothing_is_lost() {
    let (dir, clock) = (TempDir::new("again-fails"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    pass(dir.path(), &clock, &api);
    clock.now.set(NOW + PASS);
    let all = rows("1m", MIN, NOW - 60 * MIN, NOW + PASS);
    api.answer("1m", ok(holed(&all, NOW + 2 * MIN, NOW + 4 * MIN)));
    api.answer("1m", status(400, ""));
    let Outcome { failed, lost, .. } = report(dir.path(), &clock, &api);
    assert_eq!(failed, ["1m: NOT RECORDED: HTTP 400"]);
    assert_eq!((lost.len(), candle_files(dir.path()).len()), (0, 13));
    // La siguiente las pide otra vez.
    clock.now.set(NOW + 2 * PASS);
    api.asked.take();
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    assert_eq!(api.take("1m")[0]["req"]["startTime"], NOW - 60 * MIN);
}

#[test]
fn what_may_pass_is_told_the_second_time_and_what_is_lost_the_first() {
    let (dir, clock) = (TempDir::new("tell"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    let n = std::cell::Cell::new(0);
    // Una pasada en la que 1m falla como diga `how`; devuelve lo que se avisa.
    let tell = |how: &str| {
        n.set(n.get() + if how == "hole" { 20 } else { 1 }); // con un hueco, tras 5 h parado
        clock.now.set(NOW + n.get() * PASS);
        for _ in 0..3 {
            match how {
                "429" => api.answer("1m", status(429, "")),
                "cut" => api.answer("1m", Err(Failure::Passing("reset".into()))),
                _ => {}
            }
        }
        if how == "hole" {
            let now = clock.now.get();
            let rows = rows("1m", MIN, now - 7 * 60 * MIN, now);
            for _ in 0..2 {
                api.answer("1m", ok(holed(&rows, now - 120 * MIN, now - 117 * MIN)));
            }
        }
        let report = full_report(dir.path(), &clock, &api);
        api.instead.take();
        report.to_tell_one(&open(dir.path()))
    };
    let fine = Some(vec![]);
    assert_eq!(tell(""), fine);
    // Sueltos: ni bien ni mal.
    for how in ["429", "cut"] {
        assert_eq!(tell(how), None);
        assert_eq!(tell(""), fine);
    }
    // Dos seguidos, sean cuales sean.
    assert_eq!(tell("429"), None);
    let told = tell("cut").unwrap();
    assert!(told.len() == 1 && told[0].contains("3 attempts failed"));
    assert_eq!(tell(""), fine);
    // Un hueco, a la primera; y si el aviso no llegó, también tras una pasada buena.
    let hole = tell("hole").unwrap();
    assert!(
        hole.len() == 1 && hole[0].contains("did not give 3 of"),
        "{hole:?}"
    );
    assert_eq!(tell(""), Some(hole.clone()));
    // Un hueco no hace que el siguiente 429 sea el segundo.
    let both = tell("429").unwrap();
    assert_eq!((both.len(), &both[0]), (2, &hole[0]));
    open(dir.path()).told(Check::Candles);
    assert_eq!(tell(""), fine);
}

/// Pasadas seguidas, y lo que se le dice a cada check.
struct Passes<'a> {
    dir: TempDir,
    clock: &'a FakeClock,
    api: FakeApi<'a>,
    n: i64,
}

impl<'a> Passes<'a> {
    fn new(name: &str, clock: &'a FakeClock) -> Self {
        let dir = TempDir::new(name);
        seed(dir.path());
        Passes {
            dir,
            clock,
            api: FakeApi::new(clock),
            n: 0,
        }
    }

    /// Hace la siguiente; `bad` es lo que contesta mal la API, y a qué.
    fn report(&mut self, bad: &[(&str, &str)]) -> Report {
        // Un día entre una y otra: así toca siempre pedirlo todo.
        self.clock.now.set(NOW + self.n * 24 * HOUR_MS);
        self.n += 1;
        for (what, body) in bad {
            self.api.answer(what, ok((*body).into()));
        }
        let report = full_report(self.dir.path(), self.clock, &self.api);
        self.api.instead.take();
        report
    }

    fn next(&mut self, bad: &[(&str, &str)]) -> [Option<Vec<String>>; 2] {
        self.report(bad).to_tell_each(&open(self.dir.path()))
    }

    /// La siguiente, si solo hay un check.
    fn next_to_one(&mut self, bad: &[(&str, &str)]) -> Option<Vec<String>> {
        self.report(bad).to_tell_one(&open(self.dir.path()))
    }
}

const FINE: Option<Vec<String>> = Some(Vec::new());

/// Dice si el único problema de `told` empieza por `what`.
fn only(told: Option<&Vec<String>>, what: &str) -> bool {
    matches!(told.map(Vec::as_slice), Some([one]) if one.starts_with(what))
}

#[test]
fn a_lasting_failure_of_the_extras_does_not_hide_the_candles() {
    // La sonda p5 del revisor B: `userFees` cambia de forma y, sin que se arregle, falla 1m.
    let clock = FakeClock::at(NOW);
    let mut passes = Passes::new("p5", &clock);
    let fees = (
        "userFees",
        r#"{"feeSchedule":{"taker":"0.00045","tiers":{}}}"#,
    );
    assert_eq!(passes.next(&[]), [FINE, FINE]);
    assert_eq!(passes.next(&[fees]), [FINE, None]);
    for _ in 0..2 {
        let [candles, extras] = passes.next(&[fees]);
        assert_eq!(candles, FINE);
        assert!(only(extras.as_ref(), "fees: NOT RECORDED"), "{extras:?}");
    }
    // Su cuenta es suya: la primera mala de las velas sigue siendo la primera.
    let [candles, extras] = passes.next(&[fees, ("1m", "[]")]);
    assert_eq!(candles, None);
    assert!(only(extras.as_ref(), "fees: "), "{extras:?}");
    let [candles, extras] = passes.next(&[fees, ("1m", "[]")]);
    assert!(only(candles.as_ref(), "1m: NOT RECORDED"), "{candles:?}");
    assert!(only(extras.as_ref(), "fees: "), "{extras:?}");
}

#[test]
fn a_failure_of_the_candles_is_not_one_of_the_extras() {
    let clock = FakeClock::at(NOW);
    let mut passes = Passes::new("candles-only", &clock);
    assert_eq!(passes.next(&[("4h", "[]")]), [None, FINE]);
    let [candles, extras] = passes.next(&[("4h", "[]")]);
    assert!(only(candles.as_ref(), "4h: NOT RECORDED"), "{candles:?}");
    assert_eq!(extras, FINE);
    // Una mala de cada uno no son dos seguidas de nadie.
    assert_eq!(passes.next(&[]), [FINE, FINE]);
    assert_eq!(passes.next(&[("4h", "[]")]), [None, FINE]);
    assert_eq!(passes.next(&[("meta", "{}")]), [FINE, None]);
}

#[test]
fn what_is_lost_goes_to_its_own_check_until_told() {
    let clock = FakeClock::at(NOW);
    let mut passes = Passes::new("lost-of-each", &clock);
    passes.next(&[]);
    // Las dos páginas, sin los pagos de casi un día.
    let day = payments(NOW + 23 * HOUR_MS, NOW + 24 * HOUR_MS);
    let page = ("fundingHistory", day.as_str());
    let [candles, extras] = passes.next(&[page, page]);
    assert_eq!(candles, FINE);
    assert!(
        only(extras.as_ref(), "funding: recorded, but"),
        "{extras:?}"
    );
    // Mientras no le llegue, se le repite; al de las velas, nunca.
    assert_eq!(passes.next(&[]), [FINE, extras.clone()]);
    let store = open(passes.dir.path());
    store.told(Check::Candles);
    drop(store);
    assert_eq!(passes.next(&[]), [FINE, extras.clone()]);
    // Y si se queda sin URL, se lo dice al otro.
    let report = Report::default();
    assert_eq!(report.to_tell_one(&open(passes.dir.path())), extras);
    open(passes.dir.path()).told(Check::Extras);
    assert_eq!(passes.next(&[]), [FINE, FINE]);
}

#[test]
fn with_only_one_check_it_hears_everything_as_before() {
    let clock = FakeClock::at(NOW);
    let mut passes = Passes::new("one-check", &clock);
    assert_eq!(passes.next_to_one(&[]), FINE);
    // Una sola cuenta: una mala de cada parte son dos seguidas.
    assert_eq!(passes.next_to_one(&[("meta", "{}")]), None);
    let told = passes.next_to_one(&[("1m", "[]")]);
    assert!(only(told.as_ref(), "1m: NOT RECORDED"), "{told:?}");
    let told = passes.next_to_one(&[("1m", "[]"), ("meta", "{}")]).unwrap();
    assert_eq!(told.len(), 2);
    assert!(told[0].starts_with("1m: ") && told[1].starts_with("meta: "));
}

#[test]
fn what_is_wrong_with_the_whole_pass_is_told_to_both() {
    // Sin nada que pedir del funding ni de las reglas, su parte no se entera sola.
    let dir = TempDir::new("whole");
    let clock = FakeClock::at(NOW + 5000); // con el pago de las 18:00 ya hecho
    seed(dir.path());
    let api = FakeApi::new(&clock);
    assert!(!full_report(dir.path(), &clock, &api).is_bad());
    let mut n = 0;
    let mut told = |wrong: bool| {
        n += 1;
        clock.now.set(NOW + n * MIN);
        for interval in &INTERVALS {
            let date = if wrong {
                "Wed, 11 Nov 2026 17:00:00 GMT"
            } else {
                ""
            };
            let answer = Answer {
                status: 200,
                date: date.into(),
                body: b"[]".to_vec(),
            };
            if wrong {
                api.answer(interval.name, Ok(answer));
            }
        }
        api.asked.take();
        let report = full_report(dir.path(), &clock, &api);
        let extras = |p: &Value| ["fundingHistory", "meta", "userFees"].contains(&about(p));
        assert!(!api.asked.take().iter().any(extras));
        report.to_tell_each(&open(dir.path()))
    };
    assert_eq!(told(true), [None, None]);
    let [candles, extras] = told(true);
    let candles = candles.unwrap();
    assert_eq!(candles.len(), 7);
    assert!(candles[0].starts_with("1m: NOT RECORDED: the local clock is +"));
    assert!(
        only(extras.as_ref(), "the whole pass: the local clock is +"),
        "{extras:?}"
    );
    assert_eq!(told(false), [FINE, FINE]);

    // Si las dos partes lo ven, ninguna lo repite.
    clock.now.set(NOW + 24 * HOUR_MS);
    let names = INTERVALS.iter().map(|i| i.name);
    for what in names.chain(["fundingHistory", "meta", "userFees"]) {
        let date = "Wed, 11 Nov 2026 17:00:00 GMT".into();
        let (status, body) = (200, b"[]".to_vec());
        api.answer(what, Ok(Answer { status, date, body }));
    }
    let Report { candles, extras } = full_report(dir.path(), &clock, &api);
    assert_eq!((candles.failed.len(), extras.failed.len()), (7, 3));
    assert_eq!((candles.whole.len(), extras.whole.len()), (1, 1));
    let report = Report { candles, extras };
    open(dir.path()).failed_again(Check::Extras, true);
    let [_, extras] = report.to_tell_each(&open(dir.path()));
    let extras = extras.unwrap();
    assert!(
        extras.len() == 3 && extras.iter().all(|e| !e.starts_with("the whole pass")),
        "{extras:?}"
    );
}

#[test]
fn a_whole_window_cut_short_is_said() {
    let (dir, clock) = (TempDir::new("cut"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    let day = 24 * HOUR_MS;
    // El 1d, desde donde empieza Hyperliquid, y no los 5000 días que cabrían: no le falta nada.
    let since = 1_597_795_200_000;
    api.answer("1d", ok(rows("1d", day, since, NOW)));
    for _ in 0..2 {
        api.answer("1m", ok(rows("1m", MIN, NOW - 99 * MIN, NOW)));
        api.answer(
            "4h",
            ok(rows("4h", 4 * HOUR_MS, NOW - 4990 * 4 * HOUR_MS, NOW)),
        );
    }
    let Outcome { failed, lost, .. } = report(dir.path(), &clock, &api);
    assert_eq!(failed, Vec::<String>::new());
    let said = |what: &str, n: i64| {
        format!(
            "{what}: recorded, but the API did not give {n} of the candles asked for, asked twice"
        )
    };
    // En 1m, sin contar las 21 que pueden salir de la ventana mientras contesta.
    assert_eq!(lost, [said("1m", 4999 - 99 - 21), said("4h", 10)]);

    let dir = TempDir::new("cut-1d");
    seed(dir.path());
    for _ in 0..2 {
        api.answer("1d", ok(rows("1d", day, since + 30 * day, NOW)));
    }
    assert_eq!(pass(dir.path(), &clock, &api), [said("1d", 30)]);
}

#[test]
fn after_an_outage_longer_than_the_window_it_says_what_is_gone() {
    let (dir, clock) = (TempDir::new("outage"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    pass(dir.path(), &clock, &api);
    clock.now.set(NOW + 6000 * MIN); // 1m ya no llega a lo último grabado
    api.asked.take();
    let Outcome { failed, lost, .. } = report(dir.path(), &clock, &api);
    assert_eq!(failed, Vec::<String>::new());
    assert_eq!(
        lost,
        [
            "1m: recorded, but 1000 candles since 2026-11-11 18:00 UTC are older than what the API \
             keeps"
        ]
    );
    assert_eq!(api.take("1m").len(), 1); // pedirlas otra vez no las trae
    assert_eq!(candle_files(dir.path()).len(), 14);
}

#[test]
fn payments_that_do_not_come_are_asked_for_again_and_said() {
    let (dir, clock) = (TempDir::new("unpaid"), FakeClock::at(NOW));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    pass(dir.path(), &clock, &api);
    // Diez horas después, una página sin los pagos de en medio.
    let page = |now: i64, gone: &[i64]| {
        let all: Vec<Value> = serde_json::from_str(&payments(NOW - 2 * HOUR_MS, now)).unwrap();
        let kept = all.into_iter().filter(|p| {
            let hour = (p["time"].as_i64().unwrap() - NOW) / HOUR_MS;
            !gone.contains(&hour)
        });
        ok(Value::from(kept.collect::<Vec<_>>()).to_string())
    };
    let ten = NOW + 10 * HOUR_MS + 5000;
    clock.now.set(ten);
    api.asked.take();
    api.answer("fundingHistory", page(ten, &[3, 4, 5]));
    api.answer("fundingHistory", page(ten, &[3, 4, 7]));
    let Outcome { failed, lost, .. } = report(dir.path(), &clock, &api);
    assert_eq!(failed, Vec::<String>::new());
    assert_eq!(
        lost,
        ["funding: recorded, but the API did not give 2 payments after 2026-11-11 20:00 UTC"]
    );
    assert_eq!(api.take("fundingHistory").len(), 2);
    // Si a la segunda vienen, o si falta uno suelto, nada que decir.
    let more = ten + 10 * HOUR_MS;
    clock.now.set(more);
    api.answer("fundingHistory", page(more, &[13, 14, 15]));
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    let last = more + 10 * HOUR_MS;
    clock.now.set(last);
    api.asked.take();
    api.answer("fundingHistory", page(last, &[23]));
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    assert_eq!(api.take("fundingHistory").len(), 1);
}

#[test]
fn the_first_time_records_the_whole_funding_and_goes_on_where_it_was_cut() {
    let (dir, clock) = (TempDir::new("history"), FakeClock::at(NOW));
    let mut api = FakeApi::new(&clock);
    // La primera pasada se corta a mitad de la historia: la quinta página no llega.
    for start in [0, 500, 1000, 1500] {
        let from = contract::FUNDING_SINCE_MS + start * HOUR_MS;
        api.answer("fundingHistory", ok(payments(from, NOW)));
    }
    api.answer("fundingHistory", status(400, ""));
    assert_eq!(
        pass(dir.path(), &clock, &api),
        ["funding: NOT RECORDED: HTTP 400"]
    );
    let funding = |dir: &Path| -> Vec<String> {
        files(dir)
            .into_iter()
            .filter(|f| f.starts_with("funding/"))
            .collect()
    };
    assert_eq!(funding(dir.path()).len(), 4);

    let started = clock.now.get();
    api.asked.take();
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    let first = &api.take("fundingHistory")[0];
    let last_hour = contract::FUNDING_SINCE_MS + 1999 * HOUR_MS;
    assert_eq!(first["startTime"], last_hour + 48 - 2 * HOUR_MS);
    // Todos los pagos, desde el primero, y ninguna página vacía ni sin nada nuevo.
    let mut times: Vec<i64> = Vec::new();
    for name in funding(dir.path()) {
        let page = contract::funding(&sealed(dir.path(), &name), NOW + 60 * MIN).unwrap();
        assert!(page.last() > times.last(), "{name}");
        times.extend(page);
    }
    times.sort();
    times.dedup();
    let all: Vec<i64> = (contract::FUNDING_SINCE_MS..=NOW)
        .step_by(3_600_000)
        .map(|t| t + 48)
        .collect();
    assert_eq!(times, all);
    // Unos 3400 de peso a menos de 600 por minuto: sin prisa, pero cabe en una pasada.
    let took = clock.now.get() - started;
    assert!((4 * MIN..12 * MIN).contains(&took), "{took}");

    // Y sin tiempo para acabar, sigue en la siguiente sin darlo por malo.
    let dir = TempDir::new("history-late");
    api = FakeApi::new(&clock);
    let store = open(dir.path());
    let clock_ref = &clock;
    let mut short = Pass {
        store: &store,
        api: Api::new(&api, &clock_ref, store.weights()),
        clock: &clock_ref,
    };
    clock.mono.set(clock.mono.get() + 10 * 60_000);
    let summary = short.funding(&mut Outcome::default()).unwrap().unwrap();
    assert!(
        summary.contains("to be continued in the next pass"),
        "{summary}"
    );
    assert!(funding(dir.path()).len() > 10);
}

#[test]
fn the_funding_of_each_hour_once() {
    let (dir, clock) = (TempDir::new("hourly"), FakeClock::at(NOW - 1000));
    seed(dir.path());
    let mut api = FakeApi::new(&clock);
    let ran = |at: i64, api: &FakeApi| {
        clock.now.set(at);
        let before = files(dir.path()).len();
        let problems = pass(dir.path(), &clock, api);
        let asked: Vec<i64> = api
            .take("fundingHistory")
            .iter()
            .map(|p| p["startTime"].as_i64().unwrap())
            .collect();
        // Los siete de velas, y lo de más.
        (problems, asked, files(dir.path()).len() - before - 7)
    };
    let quiet = Vec::<String>::new();
    // A las 18:00:05, con el pago de las 18:00: el último grabado es el de las 17:00.
    let paid = NOW + 48;
    let five = NOW + 5_000;
    assert_eq!(
        ran(five, &api),
        (quiet.clone(), vec![paid - 3 * HOUR_MS], 1)
    );
    for later in [15, 30, 45] {
        assert_eq!(ran(five + later * MIN, &api), (quiet.clone(), vec![], 0));
    }
    // A las 19:00 el pago aún no ha llegado: nada nuevo, nada que sellar, y no es malo.
    api.paid_ms = Some(paid);
    assert_eq!(
        ran(five + 60 * MIN, &api),
        (quiet.clone(), vec![paid - 2 * HOUR_MS], 0)
    );
    api.paid_ms = None;
    assert_eq!(
        ran(five + 75 * MIN, &api),
        (quiet, vec![paid - 2 * HOUR_MS], 1)
    );
    // Si no llega en tres horas, sí.
    api.paid_ms = Some(paid + HOUR_MS);
    let (problems, _, sealed) = ran(five + 4 * 60 * MIN + 5 * MIN, &api);
    assert_eq!(sealed, 0);
    assert!(
        problems[0].contains("no new payments; the last one is 2026-11-11 19:00 UTC"),
        "{problems:?}"
    );
}

#[test]
fn a_broken_funding_file_does_not_bring_the_whole_history_back() {
    let (dir, clock) = (TempDir::new("broken"), FakeClock::at(NOW - 500));
    seed(dir.path());
    let store = open(dir.path());
    store.seal("funding", NOW / 1000, b"[{\"coin\"").unwrap();
    drop(store);
    clock.now.set(NOW + 5000);
    let api = FakeApi::new(&clock);
    assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
    assert_eq!(
        api.take("fundingHistory")[0]["startTime"],
        NOW + 48 - 3 * HOUR_MS
    );
}

#[test]
fn rules_and_fees_once_a_day() {
    let (dir, clock) = (TempDir::new("daily"), FakeClock::at(NOW));
    let store = open(dir.path());
    store
        .seal(
            "funding",
            NOW / 1000 - 1,
            payments(NOW - HOUR_MS, NOW).as_bytes(),
        )
        .unwrap();
    drop(store);
    let api = FakeApi::new(&clock);
    let day = 24 * HOUR_MS;
    let mut asked = Vec::new();
    for at in [
        NOW,
        NOW + PASS,
        NOW / day * day + day - 60 * MIN,
        NOW / day * day + day + 5000,
    ] {
        clock.now.set(at);
        pass(dir.path(), &clock, &api);
        let seen = api.asked.take();
        asked.push(
            seen.iter()
                .filter(|p| ["meta", "userFees"].contains(&about(p)))
                .count(),
        );
        if at == NOW {
            let fees = seen.iter().find(|p| about(p) == "userFees").unwrap();
            assert_eq!(fees["user"], format!("0x{:040}", 0));
        }
    }
    assert_eq!(asked, [2, 0, 0, 2]);
    let name = |kind: &str| {
        files(dir.path())
            .into_iter()
            .filter(|f| f.starts_with(kind))
            .collect::<Vec<_>>()
    };
    assert_eq!((name("meta/").len(), name("fees/").len()), (2, 2));
    assert_eq!(sealed(dir.path(), &name("meta/")[0]), META.as_bytes());
    assert_eq!(
        String::from_utf8(sealed(dir.path(), &name("fees/")[0])).unwrap(),
        r#"{"feeSchedule":{"add":"0.00015","cross":"0.00045","tiers":{}}}"#
    );
}

/// Una semana de pasadas en este proceso; imprime la memoria tras el primer día y al final.
///
/// La lanza `a_week_of_passes_uses_flat_memory`, en un proceso aparte: los demás tests corren a la
/// vez en este.
#[test]
#[ignore = "launched by a_week_of_passes_uses_flat_memory"]
fn week_child() {
    let (dir, clock) = (TempDir::in_memory("week"), FakeClock::at(NOW + 5000));
    seed(dir.path());
    let api = FakeApi::new(&clock);
    let anon = || {
        let status = fs::read_to_string("/proc/self/status").unwrap();
        let line = status.lines().find(|l| l.starts_with("RssAnon:")).unwrap();
        line.split_whitespace()
            .nth(1)
            .unwrap()
            .parse::<i64>()
            .unwrap()
    };
    let passes = 7 * 24 * 4;
    for n in 0..passes {
        clock.now.set(NOW + 5000 + n * PASS);
        assert_eq!(pass(dir.path(), &clock, &api), Vec::<String>::new());
        api.asked.take();
        if n == 95 {
            println!("day {}", anon());
        }
    }
    println!("week {}", anon());
    // Y lo grabado: siete por pasada, un pago por hora y reglas y comisiones cada día.
    let names = files(dir.path());
    let count = |kind: &str| names.iter().filter(|f| f.starts_with(kind)).count() as i64;
    assert_eq!(count("candles/"), 7 * passes);
    assert_eq!(count("funding/"), 7 * 24 + 1);
    assert_eq!((count("meta/"), count("fees/")), (8, 8));
    assert!(names.contains(&format!("fees/{}", NAME.replace("180000", "175959"))));
}

#[test]
fn a_week_of_passes_uses_flat_memory() {
    let exe = std::env::current_exe().unwrap();
    let args = [
        "--exact",
        "candles::tests::week_child",
        "--ignored",
        "--nocapture",
    ];
    let limit = std::time::Duration::from_secs(600);
    let out = crate::run::run_ok(exe.to_str().unwrap(), &args, b"", 1 << 24, limit).unwrap();
    let out = String::from_utf8(out).unwrap();
    let kb = |what: &str| -> i64 {
        out.lines()
            .find_map(|l| l.strip_prefix(what))
            .unwrap()
            .trim()
            .parse()
            .unwrap()
    };
    let (day, week) = (kb("day "), kb("week "));
    // Directo a stderr, y no con eprintln!: así la cifra queda en el log aunque el test pase.
    let _ = std::io::Write::write_all(
        &mut std::io::stderr(),
        format!(
            "RssAnon after a day {day} kB, after a week {week} kB
"
        )
        .as_bytes(),
    );
    assert!(week <= day + 512, "RssAnon grew from {day} to {week} kB");
}
