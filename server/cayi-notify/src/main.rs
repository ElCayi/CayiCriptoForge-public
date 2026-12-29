//! `cayi-notify`: el repartidor de avisos. Lee la bandeja de sobres que dejan los productores
//! (las alarmas, la incubación) y los lleva a Telegram, y al correo si se quiere, con scripts de
//! curl; él no tiene red.
//! README.md, al lado, cuenta qué hace, sus archivos y cómo se construye.

mod check;
mod email;
mod mailer;
mod notifier;
mod routes;
mod run;
mod spool;
mod telegram;
#[cfg(test)]
mod testutil;

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::mpsc;

use notifier::{Notifier, SystemClock, log};

const DEFAULT_ROUTES: &str = "/etc/cayi-notify/routes.json";
/// Cada cuánto se mira la bandeja: sondeo, sin inotify.
pub const POLL_MS: u64 = 2_000;
const USAGE: &str = "usage: cayi-notify run|once|check [--routes PATH] | --version
  run     deliver forever, looking at the outbox every 2 s
  once    one cycle of Telegram, without email, then exit
  check   validate routes.json, the scripts and the spool folders, and exit";

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let (command, routes_path) = match args.as_slice() {
        [flag] if flag == "--version" => {
            println!("cayi-notify {}", env!("CARGO_PKG_VERSION"));
            return ExitCode::SUCCESS;
        }
        [command] => (command.as_str(), PathBuf::from(DEFAULT_ROUTES)),
        [command, flag, path] if flag == "--routes" => (command.as_str(), PathBuf::from(path)),
        _ => {
            eprintln!("{USAGE}");
            return ExitCode::from(2);
        }
    };
    if !matches!(command, "run" | "once" | "check") {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    }
    let (routes, email) = match routes::load(&routes_path) {
        Ok(loaded) => loaded,
        Err(e) => {
            log(&e);
            return ExitCode::FAILURE;
        }
    };
    if command == "check" {
        let mut report = check::check(&routes);
        report.problems.extend(check::check_email(&email).problems);
        for note in &report.notes {
            println!("{}: note: {note}", routes_path.display());
        }
        for problem in &report.problems {
            log(problem);
        }
        if !report.problems.is_empty() {
            return ExitCode::FAILURE;
        }
        let sources: Vec<&str> = routes.sources.keys().map(String::as_str).collect();
        println!(
            "{}: OK, sources {}",
            routes_path.display(),
            sources.join(", ")
        );
        return ExitCode::SUCCESS;
    }
    let spool = spool::Spool::new(&routes.spool);
    // Se guarda hasta salir: soltarlo dejaría entrar a otro repartidor.
    let _lock = match spool.lock() {
        Ok(lock) => lock,
        Err(e) => {
            log(&e);
            return ExitCode::FAILURE;
        }
    };
    let max_age_s = routes.max_age_s;
    let mut notifier = Notifier::new(routes, SystemClock::new());
    if let Err(e) = notifier.preflight() {
        log(&e);
        return ExitCode::FAILURE;
    }
    if command == "once" {
        notifier.cycle();
        return ExitCode::SUCCESS;
    }
    let credentials = std::env::var_os("CREDENTIALS_DIRECTORY");
    let credentials = credentials.as_deref().map(std::path::Path::new);
    log(&check::credentials(credentials));
    log(&format!("delivering from {}", routes_path.display()));
    // El correo, en su propio hilo: de aquí allá no va nada, y de allá solo llegan frases para el
    // chat. Un correo que falla o se cuelga no espera ni hace esperar a Telegram.
    let (tell, told) = mpsc::channel();
    match email {
        Ok(Some(email)) if check::has_email(credentials) => {
            mailer::start(email, spool.clone(), max_age_s, tell);
        }
        email => {
            let why = match email {
                Ok(Some(_)) => "no account (its credential is empty or missing)".into(),
                Ok(None) => "no source has \"email\": true in routes.json".into(),
                Err(why) => why,
            };
            mailer::off(&spool, &why);
        }
    }
    // El primer ciclo ya pregunta a Telegram (getUpdates): lo que falle, lo dijo antes de esta
    // línea. La espera la instalación para saber si Telegram acepta el token (admin.sh).
    notifier.cycle();
    log("first cycle done");
    loop {
        notifier.pause(POLL_MS);
        while let Ok(text) = told.try_recv() {
            notifier.tell(text);
        }
        notifier.cycle();
    }
}
