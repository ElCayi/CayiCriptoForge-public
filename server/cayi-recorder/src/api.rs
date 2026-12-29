//! La API pública de Hyperliquid: cada petición la hace `curl`, con sus reintentos, el reloj
//! comprobado con su `Date` y sin pasar del peso por minuto.

use std::collections::VecDeque;
use std::fs;
use std::path::PathBuf;
use std::time::Duration;

use crate::clock::{Clock, parse_http_date};
use crate::contract::REQUEST_DELAY_MS;
use crate::run::{Output, printable, run};
use crate::store::MAX_RESPONSE_BYTES;

const INFO_URL: &str = "https://api.hyperliquid.xyz/info";
const ATTEMPTS: u64 = 3;
/// Lo que se espera tras cada intento fallido, por su número: 20 y 40 s.
const RETRY_WAIT_MS: u64 = 20_000;
/// El límite es de 1200 de peso por minuto y por IP. El servidor la comparte con las alarmas, que
/// piden cada minuto: la mitad es suya.
const MAX_WEIGHT_PER_MINUTE: u32 = 600;
const MINUTE_MS: i64 = 60_000;
/// Pasado esto desde el principio no se empieza ni se repite ninguna petición. La última tarda 30 s
/// como mucho, así que una pasada cabe en los 15 min que hay hasta la siguiente.
const DEADLINE_MS: u64 = 12 * 60_000;
/// El `<fin>` de cada archivo es la hora de este servidor, y con ella decide el PC qué velas
/// estaban cerradas: con el reloj más desviado que esto, no se graba.
const MAX_CLOCK_SKEW_MS: i64 = 60_000;
/// Marca la línea que curl escribe al final de su stderr, con lo que no es el cuerpo.
const MARK: &str = "cayi-recorder ";

pub struct Answer {
    pub status: u16,
    /// Su cabecera `Date`; vacía si no la trae.
    pub date: String,
    pub body: Vec<u8>,
}

pub enum Failure {
    /// De la red o del momento: puede ir bien si se repite.
    Passing(String),
    Lasting(String),
}

pub trait Post {
    fn post(&self, payload: &str) -> Result<Answer, Failure>;
}

/// La de verdad, con los topes de cada respuesta: bytes y segundos.
pub struct Curl {
    pub max_bytes: usize,
    pub max_time_s: u32,
}

/// Lo que cabe en un archivo de lo grabado, y lo que tarda la mayor de las ventanas.
pub const RECORDED: Curl = Curl {
    max_bytes: MAX_RESPONSE_BYTES,
    max_time_s: 30,
};

impl Post for Curl {
    fn post(&self, payload: &str) -> Result<Answer, Failure> {
        let (max, time) = (self.max_bytes.to_string(), self.max_time_s.to_string());
        let write_out = format!("%{{stderr}}\n{MARK}%{{http_code}} %header{{date}}\n");
        // -q, siempre el primero: curl no lee ningún .curlrc. Sin -L: una redirección no es una
        // respuesta de la API.
        #[rustfmt::skip]
        let args = [
            "-q", "--silent", "--show-error", "--proto", "=https", "--tlsv1.2",
            "--connect-timeout", "10", "--max-time", &time, "--max-filesize", &max,
            "--header", "Content-Type: application/json", "--data-binary", "@-",
            "--write-out", &write_out, INFO_URL,
        ];
        // Por si su --max-time no lo para.
        let timeout = Duration::from_secs(u64::from(self.max_time_s) + 5);
        let output = run("curl", &args, payload.as_bytes(), self.max_bytes, timeout)
            .map_err(Failure::Passing)?;
        read_answer(output, self.max_bytes)
    }
}

/// Lee lo que dejó curl: el cuerpo en stdout y, en su stderr, los errores y la línea de `MARK`.
fn read_answer(output: Output, max_bytes: usize) -> Result<Answer, Failure> {
    let said = String::from_utf8_lossy(&output.stderr);
    if output.code != Some(0) {
        let errors: Vec<&str> = said.lines().filter(|l| !l.starts_with(MARK)).collect();
        let error = printable(errors.join(" ").as_bytes(), 200);
        // El 63: la respuesta pasa de --max-filesize, y repetirla no la hace más pequeña.
        return Err(if output.code == Some(63) {
            Failure::Lasting(format!("response larger than {max_bytes} bytes"))
        } else {
            Failure::Passing(if error.is_empty() {
                "curl failed".into()
            } else {
                error
            })
        });
    }
    let line = said.lines().find_map(|line| line.strip_prefix(MARK));
    let (status, date) = line.and_then(|l| l.split_once(' ')).unwrap_or_default();
    let Ok(status) = status.parse() else {
        return Err(Failure::Passing("curl does not say the HTTP status".into()));
    };
    Ok(Answer {
        status,
        date: date.trim().to_string(),
        body: output.stdout,
    })
}

/// El peso pedido en el último minuto, también por la pasada anterior si se cortó.
struct Weights {
    path: PathBuf,
    asked: VecDeque<(i64, u32)>, // cuándo (ms Unix) y cuánto
}

impl Weights {
    fn load(path: PathBuf, now_ms: i64) -> Self {
        let text = fs::read_to_string(&path).unwrap_or_default();
        let read = |line: &str| {
            let (at, weight) = line.split_once(' ')?;
            Some((at.parse().ok()?, weight.parse().ok()?))
        };
        let mut weights = Weights {
            path,
            asked: text.lines().filter_map(read).collect(),
        };
        weights.forget(now_ms);
        weights
    }

    /// Olvida lo de hace más de un minuto, y lo del futuro si el reloj ha dado un salto atrás.
    fn forget(&mut self, now_ms: i64) {
        self.asked
            .retain(|(at, _)| (0..=MINUTE_MS).contains(&(now_ms - at)));
    }

    /// Cuánto hay que esperar (ms) para pedir `weight` sin llegar al tope.
    fn wait_ms(&mut self, now_ms: i64, weight: u32) -> u64 {
        self.forget(now_ms);
        let mut left: u32 = self.asked.iter().map(|(_, w)| w).sum();
        for &(at, w) in &self.asked {
            if left + weight < MAX_WEIGHT_PER_MINUTE {
                return 0;
            }
            left -= w;
            if left + weight < MAX_WEIGHT_PER_MINUTE {
                return u64::try_from(at + MINUTE_MS + 1 - now_ms).unwrap_or(0);
            }
        }
        0
    }

    /// Lo apunta en el disco antes de pedirlo: si la pasada muere a medias, la siguiente lo cuenta.
    fn add(&mut self, now_ms: i64, weight: u32) {
        self.asked.push_back((now_ms, weight));
        self.save();
    }

    fn save(&self) {
        let lines: String = self
            .asked
            .iter()
            .map(|(at, w)| format!("{at} {w}\n"))
            .collect();
        // Sin él solo se pierde la cuenta entre dos pasadas; con el disco lleno ya falla lo demás.
        let new = self.path.with_extension("new");
        let _ = fs::write(&new, lines).and_then(|()| fs::rename(&new, &self.path));
    }
}

/// Las peticiones de una pasada.
pub struct Api<'a> {
    post: &'a dyn Post,
    clock: &'a dyn Clock,
    deadline_ms: u64, // del reloj monótono
    weights: Weights,
    /// Todo el peso pedido, para el journal.
    pub spent: u32,
    /// Si alguna respuesta vino sin un `Date` que se entienda.
    pub unchecked_clock: bool,
    /// Lo último que se dijo del reloj, si va mal: afecta a la pasada entera.
    pub wrong_clock: Option<String>,
}

/// No queda tiempo en esta pasada para otra petición.
pub const OUT_OF_TIME: &str = "out of time in this pass";

impl<'a> Api<'a> {
    pub fn new(post: &'a dyn Post, clock: &'a dyn Clock, weights: PathBuf) -> Self {
        Api {
            post,
            clock,
            deadline_ms: clock.mono_ms() + DEADLINE_MS,
            weights: Weights::load(weights, clock.now_ms()),
            spent: 0,
            unchecked_clock: false,
            wrong_clock: None,
        }
    }

    /// Espera a que quepa una petición de `weight` y devuelve la hora (s Unix): su `<fin>`.
    pub fn turn(&mut self, weight: u32) -> Result<i64, String> {
        let wait = self.weights.wait_ms(self.clock.now_ms(), weight);
        self.sleep(wait)?;
        Ok(self.clock.now_ms().div_euclid(1000))
    }

    /// Espera `ms`, si con ello no se acaba el tiempo de la pasada.
    fn sleep(&self, ms: u64) -> Result<(), String> {
        if self.clock.mono_ms() + ms > self.deadline_ms {
            return Err(OUT_OF_TIME.into());
        }
        self.clock.sleep_ms(ms);
        Ok(())
    }

    /// Pide `payload`, que pesa como mucho `weight`, y devuelve el cuerpo de la respuesta.
    ///
    /// Con hasta tres intentos si falla la red, el servidor (5xx) o da 429; otro código no se
    /// repite. No vale una respuesta con el reloj desviado, ni una de más de 21 min después de
    /// `end_s`, el `<fin>` que llevará.
    pub fn ask(&mut self, payload: &str, weight: u32, end_s: i64) -> Result<Vec<u8>, String> {
        let mut error = String::new();
        for attempt in 1..=ATTEMPTS {
            if attempt > 1 {
                self.sleep(RETRY_WAIT_MS * (attempt - 1))
                    .and_then(|()| self.turn(weight).map(|_| ()))
                    .map_err(|e| format!("{error}; {e}"))?;
            }
            self.weights.add(self.clock.now_ms(), weight);
            self.spent += weight;
            match self.post.post(payload) {
                Ok(answer) if answer.status == 200 => {
                    self.check_clock(&answer.date, end_s)?;
                    return Ok(answer.body);
                }
                Ok(answer) => {
                    error = format!("HTTP {}", answer.status);
                    if answer.status != 429 && answer.status < 500 {
                        return Err(error);
                    }
                }
                Err(Failure::Passing(e)) => error = e,
                Err(Failure::Lasting(e)) => return Err(e),
            }
            eprintln!("  attempt {attempt} of {ATTEMPTS} failed: {error}");
        }
        Err(format!(
            "{ATTEMPTS} attempts failed, the last with: {error}"
        ))
    }

    /// Corrige lo que pesó la última respuesta: lo apuntado antes de pedirla era un máximo.
    pub fn weighed(&mut self, weight: u32) {
        if let Some((_, last)) = self.weights.asked.back_mut() {
            self.spent = self.spent - *last + weight;
            *last = weight;
            self.weights.save();
        }
    }

    fn check_clock(&mut self, date: &str, end_s: i64) -> Result<(), String> {
        let now_ms = self.clock.now_ms();
        let answered_ms = if let Some(server_s) = parse_http_date(date) {
            let skew = now_ms.div_euclid(1000) - server_s;
            if skew.abs() * 1000 > MAX_CLOCK_SKEW_MS {
                let e = format!(
                    "the local clock is {skew:+} s off the API's Date ({}); not recording",
                    printable(date.as_bytes(), 40)
                );
                self.wrong_clock = Some(e.clone());
                return Err(e);
            }
            server_s * 1000
        } else {
            self.unchecked_clock = true;
            now_ms
        };
        let late_ms = answered_ms - end_s * 1000;
        if !(-MAX_CLOCK_SKEW_MS..=REQUEST_DELAY_MS).contains(&late_ms) {
            return Err(format!(
                "answered {} s after the time it was asked for",
                late_ms / 1000
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::{FakeClock, TempDir};
    use std::cell::RefCell;

    const NOW: i64 = 1_794_420_000_000; // 2026-11-11 18:00:00 UTC
    const DATE: &str = "Wed, 11 Nov 2026 18:00:00 GMT";

    /// Contesta lo que se le ha dejado preparado, en orden; después, siempre un 200.
    struct Fake<'a> {
        clock: &'a FakeClock,
        answers: RefCell<VecDeque<Result<Answer, Failure>>>,
        asked: RefCell<Vec<i64>>, // cuándo
        takes_ms: u64,
    }

    impl<'a> Fake<'a> {
        fn new(clock: &'a FakeClock, answers: Vec<Result<Answer, Failure>>) -> Self {
            Fake {
                clock,
                answers: RefCell::new(answers.into()),
                asked: RefCell::default(),
                takes_ms: 0,
            }
        }
    }

    impl Post for Fake<'_> {
        fn post(&self, _: &str) -> Result<Answer, Failure> {
            self.asked.borrow_mut().push(self.clock.now.get());
            self.clock.advance(self.takes_ms);
            let next = self.answers.borrow_mut().pop_front();
            next.unwrap_or_else(|| status(200, ""))
        }
    }

    fn status(status: u16, date: &str) -> Result<Answer, Failure> {
        Ok(Answer {
            status,
            date: date.into(),
            body: b"[1]".to_vec(),
        })
    }

    #[test]
    fn passing_errors_are_retried_with_a_wait() {
        let passing = || Err(Failure::Passing("timed out".into()));
        for first in [status(429, ""), status(502, ""), passing()] {
            let (dir, clock) = (TempDir::new("retry"), FakeClock::at(NOW));
            let fake = Fake::new(&clock, vec![first, passing()]);
            let clock_ref = &clock;
            let mut api = Api::new(&fake, &clock_ref, dir.path().join("weights"));
            assert_eq!(api.ask("{}", 20, NOW / 1000).unwrap(), b"[1]");
            assert_eq!(*fake.asked.borrow(), [NOW, NOW + 20_000, NOW + 60_000]);
            assert_eq!(api.spent, 60); // cada intento pesa
        }
    }

    #[test]
    fn gives_up_after_the_last_attempt_or_at_once() {
        let (dir, clock) = (TempDir::new("give-up"), FakeClock::at(NOW));
        let clock_ref = &clock;
        for (answers, asked, said) in [
            (
                vec![status(503, ""), status(503, ""), status(500, "")],
                3,
                "3 attempts failed, the last with: HTTP 500",
            ),
            (vec![status(422, "")], 1, "HTTP 422"),
            (vec![status(302, "")], 1, "HTTP 302"),
            (vec![Err(Failure::Lasting("too big".into()))], 1, "too big"),
        ] {
            let fake = Fake::new(&clock, answers);
            let mut api = Api::new(&fake, &clock_ref, dir.path().join("weights"));
            assert_eq!(api.ask("{}", 1, clock.now.get() / 1000).unwrap_err(), said);
            assert_eq!(fake.asked.borrow().len(), asked);
        }
    }

    #[test]
    fn nothing_is_asked_past_the_deadline() {
        let (dir, clock) = (TempDir::new("deadline"), FakeClock::at(NOW));
        let clock_ref = &clock;
        let fake = Fake::new(&clock, (0..9).map(|_| status(503, "")).collect());
        let mut api = Api::new(&fake, &clock_ref, dir.path().join("weights"));
        clock.advance(DEADLINE_MS - 25_000);
        let err = api.ask("{}", 1, clock.now.get() / 1000).unwrap_err();
        assert_eq!(err, format!("HTTP 503; {OUT_OF_TIME}")); // cabían 20 s, no 40
        clock.advance(6_000);
        assert_eq!(api.turn(1).unwrap_err(), OUT_OF_TIME);
    }

    #[test]
    fn does_not_record_with_a_wrong_clock() {
        for (skew_s, records) in [
            (0, true),
            (60, true),
            (-60, true),
            (61, false),
            (-61, false),
            (-3600, false),
        ] {
            let (dir, clock) = (TempDir::new("clock"), FakeClock::at(NOW + skew_s * 1000));
            let clock_ref = &clock;
            let fake = Fake::new(&clock, vec![status(200, DATE)]);
            let mut api = Api::new(&fake, &clock_ref, dir.path().join("weights"));
            let answer = api.ask("{}", 1, NOW / 1000 + skew_s);
            assert_eq!(answer.is_ok(), records, "{skew_s}");
            assert!(records || answer.unwrap_err().contains("clock is"));
            assert!(!api.unchecked_clock);
        }
    }

    #[test]
    fn without_a_date_it_records_and_says_so() {
        for date in ["", "not a date"] {
            let (dir, clock) = (TempDir::new("no-date"), FakeClock::at(NOW));
            let clock_ref = &clock;
            let fake = Fake::new(&clock, vec![status(200, date)]);
            let mut api = Api::new(&fake, &clock_ref, dir.path().join("weights"));
            assert!(api.ask("{}", 1, NOW / 1000).is_ok());
            assert!(api.unchecked_clock);
        }
    }

    #[test]
    fn a_late_answer_is_not_of_its_time() {
        let (dir, clock) = (TempDir::new("late"), FakeClock::at(NOW));
        let clock_ref = &clock;
        let fake = Fake::new(
            &clock,
            vec![status(200, DATE), status(200, DATE), status(200, "")],
        );
        let mut api = Api::new(&fake, &clock_ref, dir.path().join("weights"));
        assert!(api.ask("{}", 1, NOW / 1000 - 21 * 60).is_ok());
        let late = NOW / 1000 - 21 * 60 - 1;
        assert!(api.ask("{}", 1, late).unwrap_err().contains("1261 s after"));
        assert!(api.ask("{}", 1, late).is_err()); // sin Date, con este reloj
    }

    #[test]
    fn never_reaches_the_weight_of_a_minute() {
        let (dir, clock) = (TempDir::new("weight"), FakeClock::at(NOW));
        let clock_ref = &clock;
        let mut fake = Fake::new(&clock, vec![]);
        fake.takes_ms = 300;
        let mut asked: Vec<(i64, u32)> = Vec::new();
        // Tres pasadas seguidas, como si las dos primeras murieran: la cuenta sigue en el disco.
        for _ in 0..3 {
            let mut api = Api::new(&fake, &clock_ref, dir.path().join("weights"));
            for weight in [104, 45, 104, 20, 104, 45, 104, 104, 104, 45] {
                let end_s = api.turn(weight).unwrap();
                asked.push((clock.now.get(), weight));
                api.ask("{}", weight, end_s).unwrap();
            }
        }
        for &(at, _) in &asked {
            let window = asked
                .iter()
                .filter(|(t, _)| (at..=at + MINUTE_MS).contains(t));
            let weight: u32 = window.map(|(_, w)| w).sum();
            assert!(weight < MAX_WEIGHT_PER_MINUTE, "{weight} from {at}");
        }
        // Y sin esperar de más: 2337 de peso caben en algo más de tres minutos.
        let took = clock.now.get() - NOW;
        assert!((3 * MINUTE_MS..5 * MINUTE_MS).contains(&took), "{took}");
    }

    #[test]
    fn what_it_weighed_replaces_the_most_it_could() {
        let (dir, clock) = (TempDir::new("weighed"), FakeClock::at(NOW));
        let clock_ref = &clock;
        let path = dir.path().join("weights");
        fs::write(
            &path,
            format!(
                "{} 7\nhalf a li\n{} 9\n{} 5",
                NOW - 60_001,
                NOW + 1,
                NOW - 1
            ),
        )
        .unwrap();
        let fake = Fake::new(&clock, vec![]);
        let mut api = Api::new(&fake, &clock_ref, path.clone());
        api.ask("{}", 104, NOW / 1000).unwrap();
        api.weighed(22);
        assert_eq!(api.spent, 22);
        let kept = fs::read_to_string(&path).unwrap();
        assert_eq!(kept, format!("{} 5\n{NOW} 22\n", NOW - 1));
    }

    #[test]
    fn reads_what_curl_leaves() {
        let read = |code: Option<i32>, stderr: &str| {
            read_answer(
                Output {
                    code,
                    stdout: b"[]".to_vec(),
                    stderr: stderr.into(),
                },
                8_000_000,
            )
        };
        let answer = read(
            Some(0),
            "\ncayi-recorder 200 Wed, 11 Nov 2026 18:00:00 GMT\n",
        );
        let answer = answer.unwrap_or_else(|_| panic!("refused"));
        assert_eq!((answer.status, answer.date.as_str()), (200, DATE));
        let answer = read(Some(0), "\ncayi-recorder 502 \n").unwrap_or_else(|_| panic!("refused"));
        assert_eq!((answer.status, answer.date.as_str()), (502, ""));
        for (code, stderr, lasting, said) in [
            (
                Some(6),
                "curl: (6) no host\n\ncayi-recorder 000 \n",
                false,
                "curl: (6) no host",
            ),
            (Some(18), "", false, "curl failed"),
            (None, "", false, "curl failed"),
            (
                Some(63),
                "curl: (63) too big\n\ncayi-recorder 200 \n",
                true,
                "response larger than 8000000 bytes",
            ),
            (Some(0), "", false, "curl does not say the HTTP status"),
        ] {
            match read(code, stderr) {
                Err(Failure::Lasting(e)) => assert!(lasting && e == said, "{e}"),
                Err(Failure::Passing(e)) => assert!(!lasting && e == said, "{e}"),
                Ok(_) => panic!("{code:?} taken as good"),
            }
        }
    }
}
