//! `cayi-notify check`: comprueba, sin mandar nada, lo que el repartidor necesita del disco.

use std::fs;
use std::io;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use crate::routes::{Email, Routes};
use crate::spool::Spool;

/// Lo que encontró `check`: notas (avisos que no impiden arrancar) y problemas.
#[derive(Debug, Default, PartialEq)]
pub struct Report {
    pub notes: Vec<String>,
    pub problems: Vec<String>,
}

/// Mira los scripts (que existan y se puedan ejecutar), cada `outbox/<source>/` (que se pueda
/// listar), cada `state/<source>/` (que se pueda escribir o, si no está, crear; sin dejar nada creado) y los `source`
/// con una ruta sí y otra no.
pub fn check(routes: &Routes) -> Report {
    let spool = Spool::new(&routes.spool);
    let mut report = Report::default();
    let mut scripts = vec![("telegram.script", &routes.telegram.script)];
    if let Some(healthcheck) = &routes.healthcheck {
        scripts.push(("healthcheck", healthcheck));
    }
    for (what, path) in scripts {
        if let Err(why) = executable(path) {
            report
                .problems
                .push(format!("{what} {}: {why}", path.display()));
        }
    }
    for source in routes.sources.keys() {
        let outbox = spool.outbox(source);
        match fs::read_dir(&outbox) {
            Ok(_) => {}
            Err(e) if e.kind() == io::ErrorKind::NotFound => report.notes.push(format!(
                "{}: not there yet (nobody has written to it)",
                outbox.display()
            )),
            Err(e) => report
                .problems
                .push(format!("{}: cannot list it: {e}", outbox.display())),
        }
        let state = spool.state().join(source);
        match spool.writable_now(source) {
            Ok(dir) if dir != state => report.notes.push(format!(
                "{}: not there yet (run creates it in {})",
                state.display(),
                dir.display()
            )),
            Ok(_) => {}
            Err(e) => report
                .problems
                .push(format!("{}: cannot write in it: {e}", state.display())),
        }
    }
    report.notes.extend(routes.half_routes());
    report
}

/// Mira el script del correo, como los demás: lo que falla (`load`, `check`), o lo que hay.
pub fn check_email(email: &Result<Option<Email>, String>) -> Report {
    let mut report = Report::default();
    match email {
        Ok(None) => {}
        Ok(Some(email)) => {
            if let Err(why) = executable(&email.script) {
                let path = email.script.display();
                report.problems.push(format!("email {path}: {why}"));
            }
        }
        Err(why) => report.problems.push(why.clone()),
    }
    report
}

/// Dice si en `dir` (`$CREDENTIALS_DIRECTORY`) hay una cuenta de correo. Vacía es "sin correo": el
/// archivo tiene que estar, o `LoadCredential=` no dejaría arrancar la unidad.
pub fn has_email(dir: Option<&Path>) -> bool {
    dir.is_some_and(|d| fs::metadata(d.join("email")).is_ok_and(|m| m.len() > 0))
}

/// La línea que dice qué credenciales ve el repartidor en `dir` (su `$CREDENTIALS_DIRECTORY`), sin
/// leer ninguna: "credentials: healthcheck-url (empty), telegram-token (present)". Con ella, la
/// instalación comprueba que `LoadCredential=` funciona en el servidor (server/cayi-alarms).
pub fn credentials(dir: Option<&Path>) -> String {
    let Some(dir) = dir else {
        return "credentials: none (no CREDENTIALS_DIRECTORY)".into();
    };
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(e) => return format!("credentials: none ({}: {e})", dir.display()),
    };
    let mut found: Vec<String> = entries
        .filter_map(Result::ok)
        .map(|entry| {
            let name = crate::run::printable(entry.file_name().as_encoded_bytes());
            let full = entry.metadata().is_ok_and(|m| m.len() > 0);
            format!("{name} ({})", if full { "present" } else { "empty" })
        })
        .collect();
    if found.is_empty() {
        return "credentials: none".into();
    }
    found.sort();
    format!("credentials: {}", found.join(", "))
}

fn executable(path: &Path) -> Result<(), String> {
    let meta = fs::metadata(path).map_err(|e| e.to_string())?;
    if !meta.is_file() || meta.permissions().mode() & 0o111 == 0 {
        return Err("not an executable file".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::routes::parse;
    use crate::testutil::{TempDir, script};

    fn routes(dir: &Path) -> Routes {
        let text = format!(
            r#"{{"v": 1, "spool": "{d}/spool",
                "telegram": {{"script": "{d}/telegram.sh", "user_id": 7, "chats": {{"alarms": -5}}}},
                "healthcheck": "{d}/healthcheck.sh",
                "routes": {{"alarms": {{"urgent": "alarms", "quiet": "alarms"}},
                            "incubation": {{"urgent": "alarms"}}}}}}"#,
            d = dir.display()
        );
        parse(text.as_bytes()).unwrap()
    }

    #[test]
    fn a_good_disk_has_only_notes() {
        let dir = TempDir::new("check-good");
        script(dir.path(), "telegram.sh", "exit 0");
        script(dir.path(), "healthcheck.sh", "exit 0");
        fs::create_dir_all(dir.path().join("spool/outbox/alarms")).unwrap();
        fs::create_dir_all(dir.path().join("spool/state/alarms")).unwrap();
        let report = check(&routes(dir.path()));
        assert_eq!(report.problems, Vec::<String>::new());
        let d = dir.path().display();
        assert_eq!(
            report.notes,
            [
                format!("{d}/spool/outbox/incubation: not there yet (nobody has written to it)"),
                format!(
                    "{d}/spool/state/incubation: not there yet (run creates it in {d}/spool/state)"
                ),
                "incubation has no route for quiet envelopes: they will not be delivered".into(),
            ]
        );
        // Menor 14 del revisor 3: lanzado con otro usuario, no deja nada a su nombre.
        assert!(!dir.path().join("spool/state/incubation").exists());
        assert_eq!(
            fs::read_dir(dir.path().join("spool/state/alarms"))
                .unwrap()
                .count(),
            0
        );
    }

    #[test]
    fn missing_scripts_and_folders_that_cannot_be_used_are_problems() {
        // Sonda T10: sin telegram.sh, `check` decía OK.
        let dir = TempDir::new("check-bad");
        fs::write(dir.path().join("healthcheck.sh"), "not executable").unwrap();
        fs::create_dir_all(dir.path().join("spool/outbox")).unwrap();
        // Archivos donde irían las carpetas: falla también para root.
        fs::write(dir.path().join("spool/outbox/alarms"), "").unwrap();
        fs::create_dir_all(dir.path().join("spool/state")).unwrap();
        fs::write(dir.path().join("spool/state/alarms"), "").unwrap();
        let problems = check(&routes(dir.path())).problems;
        let has = |needle: &str| problems.iter().any(|p| p.contains(needle));
        assert!(has("telegram.sh: No such file"), "{problems:?}");
        assert!(
            has("healthcheck.sh: not an executable file"),
            "{problems:?}"
        );
        assert!(has("outbox/alarms: cannot list it"), "{problems:?}");
        assert!(has("state/alarms: cannot write in it"), "{problems:?}");
        assert_eq!(problems.len(), 4);
    }

    #[test]
    fn an_email_script_that_is_not_there_is_a_problem() {
        let dir = TempDir::new("check-email");
        let email = |name: &str| {
            Ok(Some(Email {
                script: dir.path().join(name),
                sources: ["alarms".to_string()].into(),
            }))
        };
        script(dir.path(), "email.sh", "exit 0");
        assert_eq!(check_email(&email("email.sh")), Report::default());
        assert_eq!(check_email(&Ok(None)), Report::default());
        assert!(check_email(&email("nope.sh")).problems[0].contains("nope.sh: No such file"));
        assert_eq!(check_email(&Err("bad".into())).problems, ["bad"]);
        // Vacía o sin estar, sin correo.
        assert!(!has_email(None) && !has_email(Some(dir.path())));
        fs::write(dir.path().join("email"), "").unwrap();
        assert!(!has_email(Some(dir.path())));
        fs::write(dir.path().join("email"), "server=x\n").unwrap();
        assert!(has_email(Some(dir.path())));
    }

    #[test]
    fn the_credentials_line_says_what_is_there_without_reading_it() {
        // Lo pide el principal: la primera instalación comprueba con ella que LoadCredential=
        // funciona (el contenedor de prueba no pudo).
        let dir = TempDir::new("credentials");
        assert_eq!(credentials(Some(dir.path())), "credentials: none");
        fs::write(dir.path().join("telegram-token"), "123:secret\n").unwrap();
        fs::write(dir.path().join("healthcheck-url"), "").unwrap();
        let line = credentials(Some(dir.path()));
        assert_eq!(
            line,
            "credentials: healthcheck-url (empty), telegram-token (present)"
        );
        assert!(!line.contains("secret"));
        assert_eq!(
            credentials(None),
            "credentials: none (no CREDENTIALS_DIRECTORY)"
        );
        assert!(credentials(Some(&dir.path().join("nope"))).starts_with("credentials: none ("));
    }
}
