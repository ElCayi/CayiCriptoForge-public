//! `cayi-recorder`: graba en el servidor lo que Hyperliquid deja de dar con el tiempo. README.md, al
//! lado, cuenta qué hace, qué cumple y cómo se prueba.

mod api;
mod candles;
mod clock;
mod contract;
mod json;
mod mark;
mod ping;
mod run;
mod store;
#[cfg(test)]
mod testutil;

use std::path::Path;
use std::process::ExitCode;

use api::{Api, RECORDED};
use candles::Pass;
use clock::{Clock, SystemClock};
use mark::files::Files;
use mark::system::System;
use mark::{Broken, Recorder};
use ping::Check;
use store::{OpenError, Store};

const USAGE: &str = "usage: cayi-recorder candles --dir DIR | mark --dir DIR [--seal] | --version
  candles   one pass: record in DIR the BTC candles, funding, rules and fees of Hyperliquid
  mark      until stopped: record in DIR the BTC mark and oracle as Hyperliquid publishes them
            --seal: only seal what a stopped one left behind, and exit
exit: 0 all recorded; 1 something was not; 2 DIR or the arguments are no good; 3 another one is on";

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    match args.as_slice() {
        ["--version"] => {
            println!("cayi-recorder {}", env!("CARGO_PKG_VERSION"));
            ExitCode::SUCCESS
        }
        ["candles", "--dir", dir] => ExitCode::from(candles(Path::new(dir))),
        ["mark", "--dir", dir] => ExitCode::from(mark(Path::new(dir), false)),
        ["mark", "--dir", dir, "--seal"] => ExitCode::from(mark(Path::new(dir), true)),
        _ => {
            eprintln!("{USAGE}");
            ExitCode::from(2)
        }
    }
}

const BAD_URL: &str = "healthcheck: its credential is not an hc-ping.com URL; no ping";

/// La URL del check que da la credencial `name` de la unidad que lanza esto.
fn healthcheck(name: &str) -> ping::Url {
    let credentials = std::env::var_os("CREDENTIALS_DIRECTORY");
    ping::url(credentials.as_deref().map(Path::new), name)
}

/// Graba el mark en `dir` hasta que lo paren o, con `only_seal`, solo sella lo que quedó a medias;
/// devuelve el código de salida.
fn mark(dir: &Path, only_seal: bool) -> u8 {
    let files = match Files::open(dir) {
        Ok(files) => files,
        Err(OpenError::Busy) => {
            eprintln!("another one is recording the mark in {}", dir.display());
            return 3;
        }
        Err(OpenError::Unusable(e)) => {
            eprintln!("{e}");
            return 2;
        }
    };
    if only_seal {
        // Por tandas, hasta que no quede nada que se deje sellar.
        loop {
            let (mut some, mut code) = (false, 0);
            for sealed in files.seal_leftovers() {
                match sealed {
                    Ok(name) => {
                        println!("sealed {name}");
                        some = true;
                    }
                    Err(e) => {
                        eprintln!("{e}");
                        code = 1;
                    }
                }
            }
            if !some {
                return code;
            }
        }
    }
    let url = match healthcheck(ping::CREDENTIAL) {
        ping::Url::Good(url) => Some(url),
        ping::Url::None => {
            println!("healthcheck: no URL, no pings");
            None
        }
        ping::Url::Bad => {
            eprintln!("{BAD_URL}");
            None
        }
    };
    let world = System::new(dir.to_path_buf(), url);
    // La carpeta en la que está instalado, que lleva el commit por nombre.
    let exe = std::env::current_exe().unwrap_or_default();
    let code = exe.parent().and_then(Path::file_name).unwrap_or_default();
    match Recorder::new(&world, files).run(&code.to_string_lossy()) {
        Ok(()) => 0,
        Err(Broken(e)) => {
            eprintln!("{e}");
            1
        }
    }
}

/// Hace una pasada en `dir` y avisa a Healthchecks de cómo fue; devuelve el código de salida.
fn candles(dir: &Path) -> u8 {
    let clock = SystemClock::new();
    let store = match Store::open(dir) {
        Ok(store) => store,
        // Ni bien ni mal: ya avisará la que está grabando.
        Err(OpenError::Busy) => {
            eprintln!("another pass is recording in {}", dir.display());
            return 3;
        }
        Err(OpenError::Unusable(e)) => {
            eprintln!("{e}");
            let (url, extras) = checks();
            let problems = Some(vec![e]);
            tell("healthcheck", &url, problems.as_deref());
            if let Some(extras) = extras {
                tell(EXTRAS, &extras, problems.as_deref());
            }
            return 2;
        }
    };
    let api = Api::new(&RECORDED, &clock, store.weights());
    let mut pass = Pass {
        store: &store,
        api,
        clock: &clock,
    };
    let report = pass.run();
    println!(
        "done in {} s, API weight {}",
        clock.mono_ms() / 1000,
        pass.api.spent
    );
    let code = u8::from(report.is_bad());
    // Un aviso que falla no cambia cómo fue la grabación.
    let (url, extras) = checks();
    if let Some(extras) = extras {
        let [candles, others] = report.to_tell_each(&store);
        if tell("healthcheck", &url, candles.as_deref()) {
            store.told(Check::Candles);
        }
        if tell(EXTRAS, &extras, others.as_deref()) {
            store.told(Check::Extras);
        }
    } else if tell("healthcheck", &url, report.to_tell_one(&store).as_deref()) {
        store.told(Check::Candles);
        store.told(Check::Extras);
    }
    code
}

/// Cómo se llama en el journal el check de `meta`, `fees` y `funding`.
const EXTRAS: &str = "healthcheck of meta, fees and funding";

/// El check de las velas y, si lo hay, el de `meta`, `fees` y `funding`.
///
/// Con una sola URL buena, sea la que sea, no se calla nada: va todo a ella. Tampoco vale que sean la
/// misma: el "bien" de uno taparía el `/fail` del otro.
fn checks() -> (ping::Url, Option<ping::Url>) {
    let url = healthcheck(ping::CREDENTIAL);
    let why = match (healthcheck(ping::EXTRAS_CREDENTIAL), &url) {
        (ping::Url::Good(extras), ping::Url::Good(candles)) if extras == *candles => {
            "is the one of the candles"
        }
        (extras @ ping::Url::Good(_), ping::Url::Good(_)) => return (url, Some(extras)),
        (extras @ ping::Url::Good(_), _) => {
            eprintln!(
                "healthcheck of the candles: no hc-ping.com URL; everything goes to the other"
            );
            return (extras, None);
        }
        (ping::Url::Bad, _) => "has no hc-ping.com URL",
        (ping::Url::None, _) => "has no URL",
    };
    println!("{EXTRAS}: it {why}; everything goes to the one of the candles");
    (url, None)
}

/// Le dice a un check cómo fue (`Outcome::to_tell`); devuelve si ya no hay que repetírselo.
fn tell(name: &str, url: &ping::Url, problems: Option<&[String]>) -> bool {
    match (url, problems) {
        (ping::Url::None, _) => {
            println!("{name}: no URL, no ping");
            true
        }
        (ping::Url::Bad, _) => {
            eprintln!("{BAD_URL}");
            false
        }
        (ping::Url::Good(_), None) => {
            println!("{name}: no ping; what may pass says /fail from the second time in a row");
            false
        }
        (ping::Url::Good(url), Some(problems)) => match ping::ping(url, problems) {
            Ok(()) => {
                println!("{name}: pinged");
                true
            }
            Err(e) => {
                eprintln!("{name}: {e}");
                false
            }
        },
    }
}
