//! Llama a un script de destino: lo que tiene que mandar va por stdin, la respuesta sale por
//! stdout. Todo lo que sale a internet lo hace el script (con curl); aquí no hay red.

use std::io::{Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

/// Lo más que se lee de la respuesta de un script (un `getUpdates` de 100 mensajes cabe).
pub const MAX_STDOUT: usize = 4 << 20;
/// Lo que se guarda de su stderr para el journal.
const MAX_STDERR: usize = 2048;
/// Lo que espera a un script; curl lleva su propio `--max-time`, más corto.
pub const TIMEOUT: Duration = Duration::from_secs(45);
/// Lo único del entorno que hereda un script: ni tokens ni URLs, que lee él de sus credenciales.
const KEEP_ENV: [&str; 3] = ["PATH", "CREDENTIALS_DIRECTORY", "LANG"];

/// Ejecuta `script args…` con `stdin` y devuelve su stdout si sale con 0.
///
/// Si falla, el error lleva el código de salida y lo que dijo por stderr (el script ya lo
/// filtra: nunca el token ni la URL), recortado y sin caracteres de control.
pub fn run(
    script: &Path,
    args: &[&str],
    stdin: &[u8],
    timeout: Duration,
) -> Result<Vec<u8>, String> {
    let mut command = Command::new(script);
    command
        .args(args)
        .env_clear()
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for key in KEEP_ENV {
        if let Some(value) = std::env::var_os(key) {
            command.env(key, value);
        }
    }
    let mut child = command
        .spawn()
        .map_err(|e| format!("cannot start {}: {e}", script.display()))?;
    let mut out = child.stdout.take().expect("piped");
    let mut err = child.stderr.take().expect("piped");
    // Se leen aparte para que un script que escribe mucho no se quede esperando a que lo lea. Por
    // un canal, no con join: un proceso que el script deja detrás con la salida abierta haría
    // esperar para siempre al join.
    let (out_tx, out_rx) = mpsc::channel();
    let (err_tx, err_rx) = mpsc::channel();
    thread::spawn(move || out_tx.send(read_capped(&mut out, MAX_STDOUT + 1)));
    thread::spawn(move || err_tx.send(read_capped(&mut err, MAX_STDERR)));
    let mut input = child.stdin.take().expect("piped");
    // Un script que no lee su entrada la cierra: el error de escritura no importa, manda la salida.
    let _ = input.write_all(stdin);
    drop(input);
    let start = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if start.elapsed() < timeout => thread::sleep(Duration::from_millis(10)),
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                // Los hilos de lectura acaban solos cuando se cierra el último extremo.
                return Err(format!("{} timed out after {timeout:?}", name(script)));
            }
            Err(e) => return Err(format!("cannot wait for {}: {e}", name(script))),
        }
    };
    let left = || {
        timeout
            .saturating_sub(start.elapsed())
            .max(Duration::from_millis(100))
    };
    let Ok(stdout) = out_rx.recv_timeout(left()) else {
        return Err(format!(
            "{} left something running with its output open",
            name(script)
        ));
    };
    let stderr = printable(&err_rx.recv_timeout(left()).unwrap_or_default());
    if !status.success() {
        return Err(format!("{} failed ({status}): {stderr}", name(script)));
    }
    if stdout.len() > MAX_STDOUT {
        return Err(format!(
            "{} answered more than {MAX_STDOUT} bytes",
            name(script)
        ));
    }
    Ok(stdout)
}

/// Lee hasta `cap` bytes y descarta el resto, sin dejar de leer hasta que se cierra.
fn read_capped(from: &mut impl Read, cap: usize) -> Vec<u8> {
    let mut kept = Vec::new();
    let mut buf = [0u8; 8192];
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

/// Deja `bytes` en una línea legible para el journal: sin controles, sin saltos, recortada.
pub fn printable(bytes: &[u8]) -> String {
    let text = String::from_utf8_lossy(bytes);
    let line: String = text
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    let line = line.split_whitespace().collect::<Vec<_>>().join(" ");
    line.chars().take(300).collect()
}

fn name(script: &Path) -> String {
    script.file_name().map_or_else(
        || script.display().to_string(),
        |n| n.to_string_lossy().into(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::{TempDir, script};

    #[test]
    fn stdin_goes_in_and_stdout_comes_back() {
        let dir = TempDir::new("run-echo");
        let echo = script(dir.path(), "echo.sh", "printf '%s:' \"$1\"; cat");
        assert_eq!(
            run(&echo, &["sendMessage"], b"{\"a\":1}", TIMEOUT).unwrap(),
            b"sendMessage:{\"a\":1}"
        );
    }

    #[test]
    fn a_failure_says_its_code_and_a_clean_stderr() {
        let dir = TempDir::new("run-fail");
        let fail = script(
            dir.path(),
            "fail.sh",
            "printf 'curl: (6)\\033[31m no host\\n' >&2; exit 6",
        );
        let err = run(&fail, &[], b"", TIMEOUT).unwrap_err();
        assert!(
            err.starts_with("fail.sh failed (exit status: 6): curl: (6) [31m no host"),
            "{err}"
        );
    }

    #[test]
    fn a_script_that_hangs_is_killed() {
        let dir = TempDir::new("run-hang");
        let hang = script(dir.path(), "hang.sh", "exec sleep 30");
        let start = Instant::now();
        let err = run(&hang, &[], b"", Duration::from_millis(300)).unwrap_err();
        assert!(err.contains("timed out"), "{err}");
        assert!(start.elapsed() < Duration::from_secs(5));
    }

    #[test]
    fn a_script_that_leaves_its_output_open_does_not_hang_the_cycle() {
        let dir = TempDir::new("run-bg");
        let bg = script(dir.path(), "bg.sh", "sleep 3 & echo started");
        let start = Instant::now();
        let err = run(&bg, &[], b"", Duration::from_millis(500)).unwrap_err();
        assert!(err.contains("left something running"), "{err}");
        assert!(start.elapsed() < Duration::from_secs(5));
    }

    #[test]
    fn an_endless_answer_is_refused_without_blocking() {
        let dir = TempDir::new("run-big");
        let big = script(dir.path(), "big.sh", "head -c 6000000 /dev/zero");
        assert!(
            run(&big, &[], b"", TIMEOUT)
                .unwrap_err()
                .contains("more than")
        );
    }

    #[test]
    fn the_script_does_not_inherit_the_environment() {
        let dir = TempDir::new("run-env");
        let env = script(
            dir.path(),
            "env.sh",
            "printf '%s|%s' \"${CAYI_SECRET_TEST-unset}\" \"${PATH:+path}\"",
        );
        // SAFETY: set_var es unsafe porque otro hilo podría leer el entorno a la vez. Los tests
        // corren en paralelo y sí lo leen (var_os en `run`), pero solo con la biblioteca
        // estándar, que serializa lecturas y escrituras con su candado; nada lo lee por debajo
        // (libc, getenv) en este proceso.
        unsafe { std::env::set_var("CAYI_SECRET_TEST", "leak") };
        let out = run(&env, &[], b"", TIMEOUT).unwrap();
        assert_eq!(out, b"unset|path");
    }
}
