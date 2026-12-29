//! El aviso a Healthchecks.io de cómo acabó la pasada. Si deja de recibirlo, o recibe un `/fail`,
//! Healthchecks avisa a Cayi.
//!
//! No usa `healthcheck.sh` de cayi-notify, que solo sabe decir "bien". La URL es una credencial de la
//! unidad: quien la tiene puede fingir que todo va bien, así que llega a curl por
//! su entrada, nunca por argv ni por el entorno, y no sale en ningún error.

use std::path::Path;
use std::time::Duration;

use crate::run::{printable, run_ok};

const HOST: &str = "https://hc-ping.com/";
const MAX_REASON: usize = 2000;

/// A quién se avisa en `candles`: que falle lo que no corre prisa no puede tapar que fallen las velas,
/// porque Healthchecks solo manda un correo cuando un check cambia de estado.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Check {
    Candles,
    /// El de `meta`, `fees` y `funding`.
    Extras,
}

/// La credencial del check de la unidad: el de las velas, o el del mark.
pub const CREDENTIAL: &str = "healthcheck-url";
/// La de `Check::Extras`.
pub const EXTRAS_CREDENTIAL: &str = "healthcheck-url-extras";

/// La URL de un check, leída de la carpeta de credenciales.
pub enum Url {
    /// No hay credencial, o está vacía: se graba igual, sin avisar.
    None,
    /// Hay algo que no es la URL de un check.
    Bad,
    Good(String),
}

pub fn url(credentials: Option<&Path>, name: &str) -> Url {
    let text = credentials.and_then(|dir| std::fs::read_to_string(dir.join(name)).ok());
    let text = text.as_deref().map_or("", str::trim_end);
    if text.is_empty() {
        return Url::None;
    }
    // Solo hc-ping.com y nada que pueda cambiar la configuración de curl.
    let good = text.strip_prefix(HOST).is_some_and(|path| {
        !path.is_empty()
            && path
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_/".contains(&b))
    });
    if good {
        Url::Good(text.to_string())
    } else {
        Url::Bad
    }
}

/// Avisa a `url`: de que todo fue bien si `problems` está vacío, y si no a `/fail`, con ellos.
pub fn ping(url: &str, problems: &[String]) -> Result<(), String> {
    #[rustfmt::skip]
    let args = [
        "-q", "--silent", "--show-error", "--fail", "--proto", "=https", "--tlsv1.2",
        "--max-time", "10", "--output", "/dev/null", "--config", "-",
    ];
    let timeout = Duration::from_secs(15);
    run_ok("curl", &args, config(url, problems).as_bytes(), 0, timeout)
        .map(|_| ())
        .map_err(|e| {
            let secret = url.strip_prefix(HOST).unwrap_or(url);
            format!("ping failed: {}", e.replace(secret, "<check>"))
        })
}

fn config(url: &str, problems: &[String]) -> String {
    let (suffix, reason) = if problems.is_empty() {
        ("", "ok".to_string())
    } else {
        (
            "/fail",
            printable(problems.join("; ").as_bytes(), MAX_REASON),
        )
    };
    let reason = reason.replace('\\', "\\\\").replace('"', "\\\"");
    format!("url = \"{url}{suffix}\"\ndata-raw = \"{reason}\"\n")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::TempDir;

    #[test]
    fn only_the_url_of_a_check_will_do() {
        let dir = TempDir::new("url");
        let url = |dir: Option<&Path>| url(dir, CREDENTIAL);
        assert!(matches!(url(None), Url::None));
        assert!(matches!(url(Some(dir.path())), Url::None));
        let read = |text: &str| {
            std::fs::write(dir.path().join("healthcheck-url"), text).unwrap();
            url(Some(dir.path()))
        };
        assert!(matches!(read("\n"), Url::None));
        for good in ["https://hc-ping.com/a-1", "https://hc-ping.com/key_1/slug"] {
            assert!(matches!(read(&format!("{good}\n")), Url::Good(url) if url == good));
        }
        for bad in [
            "https://evil.example/a",
            "http://hc-ping.com/a",
            "https://hc-ping.com/",
            "https://hc-ping.com/a?x=1",
            "https://hc-ping.com/a\"\noutput = \"/x",
            "https://hc-ping.com.evil.example/a",
        ] {
            assert!(matches!(read(bad), Url::Bad), "{bad}");
        }
    }

    #[test]
    fn says_how_it_went() {
        let url = "https://hc-ping.com/a";
        assert_eq!(
            config(url, &[]),
            "url = \"https://hc-ping.com/a\"\ndata-raw = \"ok\"\n"
        );
        let problems = [
            "1m: got \"\\x\"\nurl = \"y\"".to_string(),
            "5m: HTTP 500".to_string(),
        ];
        assert_eq!(
            config(url, &problems),
            "url = \"https://hc-ping.com/a/fail\"\n\
             data-raw = \"1m: got \\\"\\\\x\\\" url = \\\"y\\\"; 5m: HTTP 500\"\n"
        );
        let long = config(url, &["x".repeat(9999)]);
        assert!(long.len() < MAX_REASON + 100);
    }
}
