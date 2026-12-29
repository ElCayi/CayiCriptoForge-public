//! Lanza un programa de Debian (curl, gzip, stat) con lo que tiene que leer por stdin y devuelve lo
//! que dijo. Ni red ni compresión propias: todo lo que no es comprobar datos lo hace un hijo.

use std::io::{Read, Write};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::thread;
use std::time::{Duration, Instant};

/// Lo que se guarda del stderr de un programa.
pub const MAX_STDERR: usize = 16 * 1024;

pub struct Output {
    /// El código de salida, o None si lo mató una señal.
    pub code: Option<i32>,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

/// Ejecuta `program args…` con `stdin` y espera a que acabe, como mucho `timeout`.
///
/// `program` se busca en el PATH, lo único que hereda del entorno. Que salga con error no es un
/// fallo de `run`: lo dice `Output::code`. Sí lo es no poder lanzarlo, que no acabe a tiempo (lo
/// mata) o que escriba más de `max_stdout` bytes.
pub fn run(
    program: &str,
    args: &[&str],
    stdin: &[u8],
    max_stdout: usize,
    timeout: Duration,
) -> Result<Output, String> {
    let mut child = spawn(program, args, Stdio::piped(), Stdio::piped())?;
    let mut input = child.stdin.take().expect("piped");
    let mut out = child.stdout.take().expect("piped");
    let mut err = child.stderr.take().expect("piped");
    // Cada tubo, en su hilo: con 8 MB de entrada, un hijo que aún no lee bloquearía la escritura, y
    // uno que ya escribe esperaría a que lo lean. Al matarlo se cierran los tres.
    thread::scope(|scope| {
        scope.spawn(move || {
            // Un hijo que no lee toda su entrada la cierra: manda su código de salida.
            let _ = input.write_all(stdin);
        });
        let stdout = scope.spawn(move || read_capped(&mut out, max_stdout + 1));
        let stderr = scope.spawn(move || read_capped(&mut err, MAX_STDERR));
        let status = finish(&mut child, program, timeout);
        let stdout = stdout.join().unwrap_or_default();
        let stderr = stderr.join().unwrap_or_default();
        let code = status?.code();
        if stdout.len() > max_stdout {
            return Err(format!("{program} answered more than {max_stdout} bytes"));
        }
        Ok(Output {
            code,
            stdout,
            stderr,
        })
    })
}

/// Lanza `program args…` con esa entrada y esa salida, y su stderr por un tubo.
///
/// `program` se busca en el PATH, lo único que hereda del entorno.
pub fn spawn(program: &str, args: &[&str], stdin: Stdio, stdout: Stdio) -> Result<Child, String> {
    let mut command = Command::new(program);
    command
        .args(args)
        .env_clear()
        .env("LC_ALL", "C")
        .stdin(stdin)
        .stdout(stdout)
        .stderr(Stdio::piped());
    if let Some(path) = std::env::var_os("PATH") {
        command.env("PATH", path);
    }
    command
        .spawn()
        .map_err(|e| format!("cannot start {program}: {e}"))
}

/// Espera a que `child` acabe, como mucho `timeout`; si no, lo mata y lo dice.
pub fn finish(child: &mut Child, program: &str, timeout: Duration) -> Result<ExitStatus, String> {
    let start = Instant::now();
    let mut nap = Duration::from_millis(1);
    let error = loop {
        match child.try_wait() {
            Ok(Some(status)) => return Ok(status),
            Ok(None) if start.elapsed() < timeout => thread::sleep(nap),
            Ok(None) => break format!("{program} timed out after {timeout:?}"),
            Err(e) => break format!("cannot wait for {program}: {e}"),
        }
        nap = (nap * 2).min(Duration::from_millis(20));
    };
    let _ = child.kill();
    let _ = child.wait();
    Err(error)
}

/// Como `run`, para un programa que tiene que salir con 0: devuelve su stdout.
pub fn run_ok(
    program: &str,
    args: &[&str],
    stdin: &[u8],
    max_stdout: usize,
    timeout: Duration,
) -> Result<Vec<u8>, String> {
    let output = run(program, args, stdin, max_stdout, timeout)?;
    if output.code == Some(0) {
        return Ok(output.stdout);
    }
    let how = output
        .code
        .map_or("killed by a signal".into(), |code| format!("exit {code}"));
    Err(format!(
        "{program} failed ({how}): {}",
        printable(&output.stderr, 300)
    ))
}

/// Lee hasta `cap` bytes y descarta el resto, sin dejar de leer hasta que se cierra.
pub fn read_capped(from: &mut impl Read, cap: usize) -> Vec<u8> {
    let mut kept = Vec::new();
    let mut buf = [0u8; 16 * 1024];
    loop {
        match from.read(&mut buf) {
            Ok(0) | Err(_) => return kept,
            Ok(n) => {
                let room = cap.saturating_sub(kept.len());
                kept.extend_from_slice(&buf[..n.min(room)]);
            }
        }
    }
}

/// Deja `bytes` en una línea legible para el journal, de hasta `max` caracteres y sin controles.
pub fn printable(bytes: &[u8], max: usize) -> String {
    // De un texto enorme solo se mira el principio.
    let text = String::from_utf8_lossy(&bytes[..bytes.len().min(max * 4)]);
    let line: String = text
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    let line = line.split_whitespace().collect::<Vec<_>>().join(" ");
    line.chars().take(max).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    const LONG: Duration = Duration::from_secs(20);

    #[test]
    fn stdin_goes_in_and_everything_comes_back() {
        let out = run("sh", &["-c", "cat; echo oops >&2; exit 3"], b"in", 10, LONG).unwrap();
        assert_eq!(
            (out.code, out.stdout.as_slice(), out.stderr.as_slice()),
            (Some(3), b"in".as_slice(), b"oops\n".as_slice())
        );
    }

    #[test]
    fn eight_megabytes_go_through_both_ways() {
        let big = vec![b'x'; 8_000_000];
        assert_eq!(run_ok("cat", &[], &big, big.len(), LONG).unwrap(), big);
    }

    #[test]
    fn what_does_not_read_its_input_or_never_ends_does_not_hang_us() {
        let big = vec![b'x'; 8_000_000];
        assert_eq!(run_ok("true", &[], &big, 0, LONG).unwrap(), b"");
        let start = Instant::now();
        let err = run("sleep", &["30"], &big, 0, Duration::from_millis(200))
            .err()
            .unwrap();
        assert!(err.contains("timed out"), "{err}");
        assert!(start.elapsed() < Duration::from_secs(10));
    }

    #[test]
    fn a_failure_or_too_much_output_is_said() {
        let err = run_ok(
            "sh",
            &["-c", "printf 'no\\033[31m room\\n' >&2; exit 1"],
            b"",
            0,
            LONG,
        );
        assert_eq!(err.unwrap_err(), "sh failed (exit 1): no [31m room");
        let err = run_ok("sh", &["-c", "kill -9 $$"], b"", 0, LONG).unwrap_err();
        assert!(err.contains("killed by a signal"), "{err}");
        let err = run_ok("head", &["-c", "3000", "/dev/zero"], b"", 2999, LONG).unwrap_err();
        assert!(err.contains("more than 2999 bytes"), "{err}");
        let err = run_ok("no-such-program", &[], b"", 0, LONG).unwrap_err();
        assert!(err.contains("cannot start no-such-program"), "{err}");
    }

    #[test]
    fn a_child_only_gets_the_path() {
        let env = run_ok("env", &[], b"", 10_000, LONG).unwrap();
        let env = String::from_utf8(env).unwrap();
        let names: Vec<&str> = env.lines().filter_map(|l| l.split('=').next()).collect();
        assert!(
            names.iter().all(|n| ["PATH", "LC_ALL"].contains(n)),
            "{names:?}"
        );
    }
}
