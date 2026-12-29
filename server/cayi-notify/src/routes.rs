//! `routes.json`: dónde está la bandeja, qué scripts llevan cada cosa fuera y a qué chat va cada
//! `source`, según sea urgente o no.
//!
//! ```json
//! {
//!   "v": 1,
//!   "spool": "/var/lib/cayi-alarms",
//!   "telegram": {
//!     "script": "/usr/local/lib/cayi-notify/telegram.sh",
//!     "user_id": 123456789,
//!     "chats": {"alarms": 123456789}
//!   },
//!   "healthcheck": "/usr/local/lib/cayi-notify/healthcheck.sh",
//!   "routes": {
//!     "alarms": {"urgent": "alarms", "quiet": "alarms"},
//!     "incubation": {"urgent": "alarms", "quiet": null}
//!   }
//! }
//! ```
//!
//! Una clave que no se conoce es un error: una errata no debe dejar una ruta sin efecto. Una
//! clave más, opcional: `max_age_s`, en segundos (un sobre más viejo no se entrega); sin ella,
//! `MAX_AGE_S`. No puede bajar de las 6 h de `URGENT_MAX_DELAY`.
//!
//! El correo, si se quiere: `"email": "<ruta de email.sh>"` arriba y `"email": true` en la ruta de
//! cada `source` que vaya (false si falta). Se lee aparte (`parse_email`): un error ahí deja sin
//! correo, nunca sin Telegram.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

use serde_json::{Map, Value};

use crate::notifier::URGENT_MAX_DELAY;

/// Por defecto, un sobre más viejo que esto (s) no se entrega (así perder `state/` no reenvía 90
/// días). Es el único sitio donde está.
pub const MAX_AGE_S: u64 = 86_400;

/// Lo que dice `routes.json`, ya comprobado.
#[derive(Debug, Clone)]
pub struct Routes {
    /// La carpeta con `outbox/<source>/` (de los productores) y `state/<source>/` (nuestra).
    pub spool: PathBuf,
    pub telegram: Telegram,
    /// El script que avisa a Healthchecks; sin él, no hay ping.
    pub healthcheck: Option<PathBuf>,
    /// Por `source`, el nombre del chat de lo urgente y el de lo que no lo es.
    pub sources: BTreeMap<String, Route>,
    pub max_age_s: u64,
}

/// El bot: su script, el usuario que puede pulsar "Got it" y los chats por nombre.
#[derive(Debug, Clone)]
pub struct Telegram {
    pub script: PathBuf,
    pub user_id: i64,
    pub chats: BTreeMap<String, i64>,
}

/// A qué chat (por nombre) va un sobre de un `source`; `None`: no se entrega.
#[derive(Debug, Clone, Default)]
pub struct Route {
    pub urgent: Option<String>,
    pub quiet: Option<String>,
}

/// El canal de correo: su script y los `source` que van también por él.
#[derive(Debug, Clone, PartialEq)]
pub struct Email {
    pub script: PathBuf,
    pub sources: BTreeSet<String>,
}

impl Routes {
    /// Devuelve el id del chat al que va un sobre de `source`, o `None` si no tiene ruta.
    pub fn chat(&self, source: &str, urgent: bool) -> Option<i64> {
        let route = self.sources.get(source)?;
        let name = if urgent { &route.urgent } else { &route.quiet };
        name.as_ref()
            .and_then(|n| self.telegram.chats.get(n).copied())
    }

    /// Los `source` con ruta para lo urgente o para lo que no lo es, pero no para los dos: lo
    /// de la otra clase no se entregará (y un urgente no cae a la ruta normal).
    pub fn half_routes(&self) -> Vec<String> {
        self.sources
            .iter()
            .filter(|(_, r)| r.urgent.is_some() != r.quiet.is_some())
            .map(|(source, r)| {
                let missing = if r.urgent.is_none() {
                    "urgent"
                } else {
                    "quiet"
                };
                format!("{source} has no route for {missing} envelopes: they will not be delivered")
            })
            .collect()
    }
}

/// Un `source` válido: corto y sin nada que pueda salir de su carpeta.
pub fn valid_source(s: &str) -> bool {
    let b = s.as_bytes();
    (1..=24).contains(&b.len())
        && b[0].is_ascii_lowercase()
        && b.iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-' || *c == b'_')
}

/// Un id de sobre válido. Con el `source`, cabe en los 64 bytes del `callback_data` de Telegram.
pub fn valid_id(s: &str) -> bool {
    let b = s.as_bytes();
    (1..=39).contains(&b.len())
        && b.iter()
            .all(|c| c.is_ascii_alphanumeric() || *c == b'-' || *c == b'_')
}

/// Lee y comprueba `routes.json`: las rutas y, aparte, el correo (`parse_email`).
#[allow(clippy::type_complexity)]
pub fn load(path: &Path) -> Result<(Routes, Result<Option<Email>, String>), String> {
    let text = std::fs::read(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let named = |e: String| format!("{}: {e}", path.display());
    let routes = parse(&text).map_err(named)?;
    Ok((routes, parse_email(&text).map_err(named)))
}

/// Lee lo del correo de un `routes.json` que ya pasó `parse`; `None` si ningún `source` va.
pub fn parse_email(text: &[u8]) -> Result<Option<Email>, String> {
    let root: Value = serde_json::from_slice(text).map_err(|e| format!("not JSON: {e}"))?;
    let mut sources = BTreeSet::new();
    let routes = root.get("routes").and_then(Value::as_object);
    for (source, route) in routes.into_iter().flatten() {
        match route.get("email") {
            None | Some(Value::Null | Value::Bool(false)) => {}
            Some(Value::Bool(true)) => {
                sources.insert(source.clone());
            }
            Some(_) => return Err(format!("routes.{source}.email must be true or false")),
        }
    }
    let script = match root.get("email") {
        None | Some(Value::Null) if sources.is_empty() => return Ok(None),
        None | Some(Value::Null) => {
            return Err(
                "a route has \"email\": true, but \"email\" (its script) is missing".into(),
            );
        }
        some => absolute(some, "email")?,
    };
    Ok((!sources.is_empty()).then_some(Email { script, sources }))
}

/// Comprueba el texto de `routes.json`.
pub fn parse(text: &[u8]) -> Result<Routes, String> {
    let root: Value = serde_json::from_slice(text).map_err(|e| format!("not JSON: {e}"))?;
    let root = object(
        &root,
        "the file",
        &[
            "v",
            "spool",
            "telegram",
            "healthcheck",
            "email",
            "max_age_s",
            "routes",
        ],
    )?;
    if root.get("v").and_then(Value::as_u64) != Some(1) {
        return Err("\"v\" must be 1".into());
    }
    let spool = absolute(root.get("spool"), "spool")?;
    let tg = object(
        field(root, "telegram")?,
        "telegram",
        &["script", "user_id", "chats"],
    )?;
    let user_id = field(tg, "user_id")?
        .as_i64()
        .ok_or("telegram.user_id must be an integer")?;
    let mut chats = BTreeMap::new();
    for (name, id) in object(field(tg, "chats")?, "telegram.chats", &[])? {
        let id = id
            .as_i64()
            .ok_or(format!("telegram.chats.{name} must be an integer"))?;
        chats.insert(name.clone(), id);
    }
    let telegram = Telegram {
        script: absolute(tg.get("script"), "telegram.script")?,
        user_id,
        chats,
    };
    let healthcheck = match root.get("healthcheck") {
        None | Some(Value::Null) => None,
        some => Some(absolute(some, "healthcheck")?),
    };
    let seconds = |key: &str, default: u64| -> Result<u64, String> {
        match root.get(key) {
            None => Ok(default),
            Some(v) => v
                .as_u64()
                .filter(|s| (1..=365 * 86_400).contains(s))
                .ok_or(format!("{key} must be a number of seconds, 1 to a year")),
        }
    };
    let max_age_s = seconds("max_age_s", MAX_AGE_S)?;
    // Lo que no se entrega tampoco suena: por debajo de 6 h, esta clave anularía Urg-1.
    let urgent_s = URGENT_MAX_DELAY / 1000;
    if max_age_s < urgent_s {
        return Err(format!(
            "max_age_s must be at least {urgent_s} (6 h): an urgent envelope rings up to 6 h \
             late (Urg-1), and one older than max_age_s is not delivered at all"
        ));
    }
    let mut sources = BTreeMap::new();
    for (source, route) in object(field(root, "routes")?, "routes", &[])? {
        if !valid_source(source) {
            return Err(format!("routes: {source:?} is not a valid source name"));
        }
        let route = object(
            route,
            &format!("routes.{source}"),
            &["urgent", "quiet", "email"],
        )?;
        let pick = |key: &str| -> Result<Option<String>, String> {
            match route.get(key) {
                None | Some(Value::Null) => Ok(None),
                Some(Value::String(name)) if telegram.chats.contains_key(name) => {
                    Ok(Some(name.clone()))
                }
                Some(other) => Err(format!(
                    "routes.{source}.{key}: {other} is not in telegram.chats"
                )),
            }
        };
        sources.insert(
            source.clone(),
            Route {
                urgent: pick("urgent")?,
                quiet: pick("quiet")?,
            },
        );
    }
    Ok(Routes {
        spool,
        telegram,
        healthcheck,
        sources,
        max_age_s,
    })
}

fn object<'a>(v: &'a Value, what: &str, keys: &[&str]) -> Result<&'a Map<String, Value>, String> {
    let map = v.as_object().ok_or(format!("{what} must be an object"))?;
    let unknown = |k: &&String| !keys.is_empty() && !keys.contains(&k.as_str());
    if let Some(k) = map.keys().find(unknown) {
        return Err(format!("{what}: unknown key {k:?}"));
    }
    Ok(map)
}

fn field<'a>(map: &'a Map<String, Value>, key: &str) -> Result<&'a Value, String> {
    map.get(key).ok_or(format!("missing \"{key}\""))
}

fn absolute(v: Option<&Value>, what: &str) -> Result<PathBuf, String> {
    match v.and_then(Value::as_str) {
        Some(p) if p.starts_with('/') => Ok(PathBuf::from(p)),
        _ => Err(format!("{what} must be an absolute path")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const GOOD: &str = r#"{"v": 1, "spool": "/var/lib/x",
        "telegram": {"script": "/s/telegram.sh", "user_id": 7, "chats": {"alarms": -100}},
        "healthcheck": "/s/hc.sh",
        "routes": {"alarms": {"urgent": "alarms", "quiet": "alarms"}, "incubation": {"urgent": "alarms"}}}"#;

    #[test]
    fn a_good_file_gives_each_source_its_chat() {
        let routes = parse(GOOD.as_bytes()).unwrap();
        assert_eq!(routes.chat("alarms", true), Some(-100));
        assert_eq!(routes.chat("alarms", false), Some(-100));
        assert_eq!(routes.chat("incubation", true), Some(-100));
        assert_eq!(routes.chat("incubation", false), None);
        assert_eq!(routes.chat("news", true), None);
        assert_eq!(routes.telegram.user_id, 7);
        assert_eq!(routes.healthcheck, Some(PathBuf::from("/s/hc.sh")));
        assert_eq!(routes.max_age_s, MAX_AGE_S);
        let aged = GOOD.replace("\"v\": 1,", "\"v\": 1, \"max_age_s\": 172800,");
        assert_eq!(parse(aged.as_bytes()).unwrap().max_age_s, 172_800);
        let six_hours = GOOD.replace("\"v\": 1,", "\"v\": 1, \"max_age_s\": 21600,");
        assert_eq!(parse(six_hours.as_bytes()).unwrap().max_age_s, 21_600);
    }

    #[test]
    fn email_is_read_apart_and_a_mistake_there_leaves_telegram_alone() {
        assert_eq!(parse_email(GOOD.as_bytes()), Ok(None)); // el routes.json de antes del correo
        let script = GOOD.replace("\"v\": 1,", "\"v\": 1, \"email\": \"/s/email.sh\",");
        assert_eq!(parse_email(script.as_bytes()), Ok(None));
        let on = |s: &str, v: &str| {
            s.replace(
                "\"quiet\": \"alarms\"}",
                &format!("\"quiet\": \"alarms\", \"email\": {v}}}"),
            )
        };
        let email = Email {
            script: PathBuf::from("/s/email.sh"),
            sources: BTreeSet::from(["alarms".to_string()]),
        };
        assert_eq!(parse_email(on(&script, "true").as_bytes()), Ok(Some(email)));
        assert_eq!(parse_email(on(&script, "false").as_bytes()), Ok(None));
        for (bad, needle) in [
            (on(&script, "\"yes\""), "true or false"),
            (on(GOOD, "true"), "its script"),
            (
                on(&script.replace("/s/email.sh", "email.sh"), "true"),
                "absolute",
            ),
        ] {
            assert!(parse_email(bad.as_bytes()).unwrap_err().contains(needle));
            assert_eq!(
                parse(bad.as_bytes()).unwrap().chat("alarms", true),
                Some(-100)
            );
        }
    }

    #[test]
    fn a_source_with_only_one_route_is_said() {
        let routes = parse(GOOD.as_bytes()).unwrap();
        assert_eq!(
            routes.half_routes(),
            ["incubation has no route for quiet envelopes: they will not be delivered"]
        );
    }

    #[test]
    fn mistakes_are_refused() {
        let cases = [
            (GOOD.replace("\"v\": 1", "\"v\": 2"), "\"v\""),
            (
                GOOD.replace("\"quiet\": \"alarms\"", "\"quite\": \"alarms\""),
                "unknown key",
            ),
            (
                GOOD.replace(
                    "\"urgent\": \"alarms\", \"quiet\"",
                    "\"urgent\": \"other\", \"quiet\"",
                ),
                "not in",
            ),
            (GOOD.replace("/s/telegram.sh", "telegram.sh"), "absolute"),
            (
                GOOD.replace("\"user_id\": 7", "\"user_id\": \"7\""),
                "user_id",
            ),
            (
                GOOD.replace("\"alarms\": {\"urgent\"", "\"../x\": {\"urgent\""),
                "source name",
            ),
            (GOOD.replace("\"spool\"", "\"spol\""), "unknown key"),
            (
                GOOD.replace("\"v\": 1,", "\"v\": 1, \"max_age_s\": 0,"),
                "max_age_s",
            ),
            (
                GOOD.replace("\"v\": 1,", "\"v\": 1, \"max_age_s\": \"ten\","),
                "max_age_s",
            ),
            // Hallazgo 3 del revisor 3, sonda U5: por debajo de 6 h anularía Urg-1.
            (
                GOOD.replace("\"v\": 1,", "\"v\": 1, \"max_age_s\": 3600,"),
                "at least 21600 (6 h)",
            ),
            (
                GOOD.replace("\"v\": 1,", "\"v\": 1, \"max_age_s\": 21599,"),
                "Urg-1",
            ),
            (
                GOOD.replace("\"v\": 1,", "\"v\": 1, \"urgent_max_age_s\": 60,"),
                "unknown key",
            ),
        ];
        for (text, needle) in cases {
            let err = parse(text.as_bytes()).unwrap_err();
            assert!(err.contains(needle), "{err} should mention {needle}");
        }
    }

    #[test]
    fn names_that_could_leave_their_folder_are_not_valid() {
        for bad in ["", "..", "a/b", "A", "1a", "a.b", &"a".repeat(25)] {
            assert!(!valid_source(bad), "{bad}");
        }
        for bad in ["", "..", "a/b", "a.json", "a b", &"a".repeat(40)] {
            assert!(!valid_id(bad), "{bad}");
        }
        assert!(valid_source("alarms") && valid_id("0123456789abcdef"));
    }
}
