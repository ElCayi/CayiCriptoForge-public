//! La conexión con el servidor: TLS por `openssl s_client`, un proceso hijo con un socket por
//! entrada y salida. Un hilo no hace más que leer de él y apuntar la hora de llegada.

use std::io::{ErrorKind, Read, Write};
use std::net::Shutdown;
use std::os::fd::OwnedFd;
use std::os::unix::net::UnixStream;
use std::process::{Child, Stdio};
use std::sync::mpsc::{Receiver, RecvTimeoutError, SyncSender, sync_channel};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use super::{Arrival, Link, TICK_MS};
use crate::clock::{Moment, SystemClock};
use crate::run::{MAX_STDERR, finish, printable, read_capped, spawn};

/// Lo que se espera a que openssl acepte unos bytes. Son pocos: si no caben, está atascado.
const SEND_TIMEOUT: Duration = Duration::from_secs(5);
/// Lo que se le da para despedirse antes de matarlo.
const GRACE: Duration = Duration::from_millis(500);
const READ_BYTES: usize = 16 * 1024;
/// Lo que puede esperar a que el bucle lo procese: unos cuatro minutos de precios, o 4 MB de lo que
/// mande un servidor que no para. Lleno, se deja de leer.
const MAX_WAITING: usize = 256;

pub struct Tls {
    clock: SystemClock,
    child: Child,
    io: UnixStream,
    /// None, ya cerrada.
    running: Option<Running>,
}

struct Running {
    arrivals: Receiver<Arrival>,
    reader: JoinHandle<()>,
    errors: JoinHandle<Vec<u8>>,
}

/// Las opciones de openssl para llegar a `host` por IPv4 (`-4`) o IPv6 (`-6`).
///
/// - `-verify_return_error` y `-verify_hostname`: sin ellas sigue adelante con un certificado malo. La
///   CA es la del sistema.
/// - `-quiet`: nada suyo por la salida, que es solo del servidor.
/// - `-nocommands`: sin ella, una línea nuestra que empiece por `Q` cierra la conexión.
/// - `-no_ign_eof`, tras `-quiet`, que hace lo contrario: al cerrarse su entrada, sale. Si a este
///   proceso lo matan, no queda un openssl conectado.
pub fn openssl_args<'a>(family: &'a str, host: &'a str, target: &'a str) -> [&'a str; 15] {
    #[rustfmt::skip]
    let args = [
        "s_client", family, "-connect", target, "-servername", host, "-verify_hostname", host,
        "-verify_return_error", "-verify_quiet", "-min_protocol", "TLSv1.2",
        "-quiet", "-no_ign_eof", "-nocommands",
    ];
    args
}

impl Tls {
    /// Lanza `program args…`. No espera a que conecte: lo que se le mande antes, le llega al conectar.
    pub fn open(program: &str, args: &[&str], clock: SystemClock) -> Result<Self, String> {
        let cannot = |e: std::io::Error| format!("OSError: cannot talk to {program}: {e}");
        let (io, theirs) = UnixStream::pair().map_err(cannot)?;
        io.set_write_timeout(Some(SEND_TIMEOUT)).map_err(cannot)?;
        let input = Stdio::from(OwnedFd::from(theirs.try_clone().map_err(cannot)?));
        let from = io.try_clone().map_err(cannot)?;
        let output = Stdio::from(OwnedFd::from(theirs));
        let mut child = spawn(program, args, input, output).map_err(|e| format!("OSError: {e}"))?;
        let mut stderr = child.stderr.take().expect("piped");
        let (sender, arrivals) = sync_channel(MAX_WAITING);
        let threads = thread::Builder::new()
            .name("arrivals".into())
            .spawn(move || read(from, clock, &sender))
            .and_then(|reader| {
                let errors = thread::Builder::new()
                    .name("openssl-stderr".into())
                    .spawn(move || read_capped(&mut stderr, MAX_STDERR))?;
                Ok((reader, errors))
            });
        match threads {
            Ok((reader, errors)) => Ok(Tls {
                clock,
                child,
                io,
                running: Some(Running {
                    arrivals,
                    reader,
                    errors,
                }),
            }),
            // Sin hilos no hay conexión; al irse openssl acaba también el que hubiera arrancado.
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                Err(cannot(e))
            }
        }
    }
}

/// Lee hasta que se corta. La hora va pegada a la lectura: nada de lo que hagan los demás hilos
/// (escribir, sellar, avisar) la retrasa.
fn read(mut from: UnixStream, clock: SystemClock, to: &SyncSender<Arrival>) {
    let mut buf = [0; READ_BYTES];
    loop {
        let read = from.read(&mut buf);
        let at = clock.moment();
        let arrival = match read {
            Ok(n) if n > 0 => Arrival::Bytes(at, buf[..n].to_vec()),
            Ok(_) => Arrival::End(at, "Closed: connection closed without a close frame".into()),
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(e) => Arrival::End(at, format!("OSError: {e}")),
        };
        let last = matches!(arrival, Arrival::End(..));
        if to.send(arrival).is_err() || last {
            return;
        }
    }
}

impl Link for Tls {
    fn receive(&mut self) -> Option<Arrival> {
        let gone = |at: Moment| Arrival::End(at, "OSError: the reader stopped".into());
        let Some(running) = &self.running else {
            return Some(gone(self.clock.moment()));
        };
        let got = running
            .arrivals
            .recv_timeout(Duration::from_millis(TICK_MS));
        match got {
            Ok(arrival) => Some(arrival),
            Err(RecvTimeoutError::Timeout) => None,
            Err(RecvTimeoutError::Disconnected) => Some(gone(self.clock.moment())),
        }
    }

    fn send(&mut self, bytes: &[u8]) -> Result<(), String> {
        self.io.write_all(bytes).map_err(|e| match e.kind() {
            ErrorKind::WouldBlock | ErrorKind::TimedOut => {
                format!("TimeoutError: openssl takes nothing in {SEND_TIMEOUT:?}")
            }
            _ => format!("OSError: cannot send: {e}"),
        })
    }

    fn close(&mut self) -> String {
        let Some(running) = self.running.take() else {
            return String::new();
        };
        let _ = self.io.shutdown(Shutdown::Write);
        // Si no se va solo, `finish` lo mata; y siempre lo recoge: no queda ni un zombi.
        let _ = finish(&mut self.child, "openssl", GRACE);
        // En este orden: un lector que esperara sitio en la cola no acabaría nunca.
        drop(running.arrivals);
        let _ = self.io.shutdown(Shutdown::Both);
        let _ = running.reader.join();
        printable(&running.errors.join().unwrap_or_default(), 300)
    }
}

impl Drop for Tls {
    fn drop(&mut self) {
        self.close();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    fn open(script: &str) -> Tls {
        Tls::open("sh", &["-c", script], SystemClock::new()).unwrap()
    }

    /// Todo lo que llega hasta que se corta.
    fn drain(tls: &mut Tls) -> (Vec<u8>, String) {
        let mut all = Vec::new();
        loop {
            match tls.receive() {
                Some(Arrival::Bytes(_, bytes)) => all.extend(bytes),
                Some(Arrival::End(_, why)) => return (all, why),
                None => {}
            }
        }
    }

    #[test]
    fn what_is_sent_arrives_and_comes_back() {
        let mut tls = open("cat; echo bye >&2; printf '\\033[31mred\\n' >&2");
        let sent = vec![b'x'; 100_000];
        for part in sent.chunks(1000) {
            tls.send(part).unwrap();
        }
        let mut got = 0;
        while got < sent.len() {
            if let Some(Arrival::Bytes(_, bytes)) = tls.receive() {
                got += bytes.len();
            }
        }
        assert_eq!(tls.close(), "bye [31mred");
        assert_eq!(tls.close(), "");
    }

    #[test]
    fn its_end_is_an_arrival_after_everything_it_said() {
        let (all, why) = drain(&mut open("printf 'last words'; exit 1"));
        assert_eq!(
            (all.as_slice(), why.as_str()),
            (
                b"last words".as_slice(),
                "Closed: connection closed without a close frame"
            )
        );
    }

    #[test]
    fn the_time_is_the_one_of_arrival_even_if_nobody_is_looking() {
        let mut tls = open("printf a; sleep 0.3; printf b; exec sleep 10");
        thread::sleep(Duration::from_millis(900)); // el bucle, ocupado
        let mut times = Vec::new();
        while times.len() < 2 {
            if let Some(Arrival::Bytes(at, _)) = tls.receive() {
                times.push(at.mono_ms);
            }
        }
        let gap = times[1] - times[0];
        assert!((250..600).contains(&gap), "{gap} ms");
    }

    #[test]
    fn one_that_takes_nothing_is_said_and_killed() {
        let mut tls = open("exec sleep 60");
        let start = Instant::now();
        let mut sent = Ok(());
        while sent.is_ok() {
            sent = tls.send(&[0; 4096]);
        }
        assert!(
            sent.unwrap_err()
                .starts_with("TimeoutError: openssl takes nothing")
        );
        tls.close();
        assert!(start.elapsed() < Duration::from_secs(15));
        assert!(!std::path::Path::new(&format!("/proc/{}", tls.child.id())).exists());
    }

    #[test]
    fn a_flood_stops_at_the_queue_and_closes_at_once() {
        let mut tls = open("exec cat /dev/zero");
        thread::sleep(Duration::from_millis(500));
        let start = Instant::now();
        tls.close();
        assert!(start.elapsed() < Duration::from_secs(5));
        let err = Tls::open("no-such-program", &[], SystemClock::new());
        assert!(err.err().unwrap().contains("cannot start no-such-program"));
    }
}
