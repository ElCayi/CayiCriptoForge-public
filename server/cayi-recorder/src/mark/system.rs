//! Lo de fuera del bucle: los relojes, openssl, systemd, las señales y los encargos en otro hilo.

use std::io::Write;
use std::os::linux::net::SocketAddrExt;
use std::os::unix::net::{SocketAddr, UnixDatagram};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::thread;
use std::time::Duration;

use serde_json::Value;

use super::line::Line;
use super::tls::{Tls, openssl_args};
use super::{Answer, HOST, Link, World};
use crate::api::{Curl, Failure, Post};
use crate::clock::{Clock, Moment, SystemClock};
use crate::ping;
use crate::run::printable;
use crate::store::free_bytes;

/// La hora del servidor: su respuesta ocupa unas decenas de bytes.
const STATUS: Curl = Curl {
    max_bytes: 4096,
    max_time_s: 10,
};

static STOPPING: AtomicBool = AtomicBool::new(false);

pub struct System {
    clock: SystemClock,
    root: PathBuf,
    url: Option<String>,
    sender: Sender<Answer>,
    answers: Receiver<Answer>,
    systemd: Option<UnixDatagram>,
}

impl System {
    /// Desde aquí, SIGTERM y SIGINT piden parar. `url`, la del check de Healthchecks, si lo hay.
    pub fn new(root: PathBuf, url: Option<String>) -> Self {
        catch_signals();
        let (sender, answers) = channel();
        System {
            clock: SystemClock::new(),
            root,
            url,
            sender,
            answers,
            systemd: systemd(),
        }
    }

    /// Corre `job` en otro hilo, para que lo que tarde no lo espere el bucle.
    fn background(&self, job: impl FnOnce() + Send + 'static) {
        if let Err(e) = thread::Builder::new().spawn(job) {
            self.log(&format!("cannot start a thread: {e}"));
        }
    }
}

impl World for System {
    fn now(&self) -> Moment {
        self.clock.moment()
    }

    fn sleep(&self, ms: u64) {
        thread::sleep(Duration::from_millis(ms));
    }

    fn stopping(&self) -> bool {
        STOPPING.load(Ordering::Relaxed)
    }

    fn dial(&self, family: &str) -> Result<Box<dyn Link>, String> {
        let target = format!("{HOST}:443");
        let args = openssl_args(family, HOST, &target);
        Ok(Box::new(Tls::open("openssl", &args, self.clock)?))
    }

    fn ask_clock(&self) {
        let (sender, clock) = (self.sender.clone(), self.clock);
        self.background(move || {
            let _ = sender.send(Answer::Clock(clock_check(&STATUS, &clock)));
        });
    }

    fn ask_room(&self) {
        let (sender, root) = (self.sender.clone(), self.root.clone());
        self.background(move || {
            let _ = sender.send(Answer::Room(free_bytes(&root)));
        });
    }

    fn answer(&self) -> Option<Answer> {
        self.answers.try_recv().ok()
    }

    fn ping(&self, problems: Vec<String>) {
        let Some(url) = self.url.clone() else { return };
        self.background(move || {
            if let Err(e) = ping::ping(&url, &problems) {
                log(&format!("healthcheck: {e}"));
            }
        });
    }

    fn notify(&self, state: &str) {
        if let Some(Err(e)) = self.systemd.as_ref().map(|s| s.send(state.as_bytes())) {
            self.log(&format!("cannot tell systemd {state}: {e}"));
        }
    }

    fn log(&self, text: &str) {
        log(text);
    }
}

/// Una línea en el journal. Si no se puede escribir, se graba igual: `println!` entraría en pánico.
fn log(text: &str) {
    let _ = writeln!(std::io::stdout(), "{text}");
}

/// Compara el reloj local con el `time` de `exchangeStatus`: su hora menos el punto medio de la
/// petición, y lo que tardó.
fn clock_check(post: &dyn Post, clock: &dyn Clock) -> Line {
    let asked = clock.now_ms();
    let answer = post.post(r#"{"type":"exchangeStatus"}"#);
    let answered = clock.now_ms();
    let time = match answer {
        Ok(answer) if answer.status != 200 => Err(format!("HTTP {}", answer.status)),
        Ok(answer) => serde_json::from_slice::<Value>(&answer.body)
            .ok()
            .and_then(|status| status.get("time")?.as_i64())
            .ok_or_else(|| format!("no time in {:?}", printable(&answer.body, 100))),
        Err(Failure::Passing(e) | Failure::Lasting(e)) => Err(e),
    };
    let check = time.map(|time| (time - i64::midpoint(asked, answered), answered - asked));
    Line::clock(answered, check)
}

/// El socket por el que systemd escucha (`sd_notify`), si nos lanzó él con `Type=notify`.
fn systemd() -> Option<UnixDatagram> {
    let address = std::env::var("NOTIFY_SOCKET").ok()?;
    let connect = || {
        let address = match address.strip_prefix('@') {
            Some(name) => SocketAddr::from_abstract_name(name)?,
            None => SocketAddr::from_pathname(&address)?,
        };
        let socket = UnixDatagram::unbound()?;
        socket.connect_addr(&address)?;
        // Si systemd no lee, que se note en su watchdog y no aquí.
        socket.set_nonblocking(true)?;
        std::io::Result::Ok(socket)
    };
    connect()
        .inspect_err(|e| log(&format!("cannot talk to systemd: {e}")))
        .ok()
}

/// Hace que SIGTERM y SIGINT solo apunten que hay que parar: el bucle lo mira cada segundo.
fn catch_signals() {
    const SIGINT: i32 = 2;
    const SIGTERM: i32 = 15;
    unsafe extern "C" {
        fn signal(number: i32, handler: extern "C" fn(i32)) -> usize;
    }
    extern "C" fn stop(_: i32) {
        STOPPING.store(true, Ordering::Relaxed);
    }
    for number in [SIGINT, SIGTERM] {
        // SAFETY: `signal` es la de la libc que ya enlaza std, con su firma en Linux; la biblioteca
        // estándar no la expone, y no se añade una crate por ella. El manejador solo escribe un
        // atómico, de lo poco que se puede hacer dentro de una señal.
        unsafe { signal(number, stop) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::Answer;
    use crate::testutil::FakeClock;

    /// Una API que tarda `rtt` ms y contesta esto.
    struct Slow<'a>(&'a FakeClock, u64, Result<(u16, &'a str), &'a str>);

    impl Post for Slow<'_> {
        fn post(&self, payload: &str) -> Result<Answer, Failure> {
            assert_eq!(payload, r#"{"type":"exchangeStatus"}"#);
            self.0.advance(self.1);
            let (status, body) = self.2.map_err(|e| Failure::Passing(e.into()))?;
            Ok(Answer {
                status,
                date: String::new(),
                body: body.into(),
            })
        }
    }

    #[test]
    fn the_skew_is_against_the_middle_of_the_request() {
        let clock = FakeClock::at(1_000_000);
        let slow = Slow(
            &clock,
            300,
            Ok((200, r#"{"time":1000100,"specialStatuses":null}"#)),
        );
        let line = clock_check(&slow, &&clock);
        assert_eq!(
            line.text,
            "{\"t\":1000300,\"ev\":\"clock\",\"skew_ms\":-50,\"rtt_ms\":300}\n"
        );
    }

    #[test]
    fn a_check_that_fails_is_a_line() {
        let clock = FakeClock::at(5);
        for (answer, error) in [
            (Err("no route"), "no route"),
            (Ok((503, "{}")), "HTTP 503"),
            (Ok((200, r#"{"time":"1"}"#)), "no time in"),
            (Ok((200, r#"{"time":1.5}"#)), "no time in"),
            (Ok((200, "<html>\u{1b}")), "no time in"),
        ] {
            let line = clock_check(&Slow(&clock, 0, answer), &&clock);
            assert!(line.text.contains("\"error\":\"") && line.text.contains(error));
        }
    }
}
