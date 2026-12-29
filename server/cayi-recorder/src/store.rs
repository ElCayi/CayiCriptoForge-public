//! La carpeta de lo grabado: leer lo último y sellar lo nuevo, sin reescribir ni borrar nada.

use std::cell::RefCell;
use std::fs::{self, File, OpenOptions};
use std::io::{self, ErrorKind, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::time::Duration;

use crate::clock::{parse_stamp, stamp};
use crate::ping::Check;
use crate::run::run_ok;

/// Por debajo de esto no se escribe: el disco es de todo el servidor.
pub const MIN_FREE_BYTES: u64 = 200_000_000;
/// Lo que admite el PC de un archivo, comprimido y sin comprimir (`recorded.MAX_FILE_BYTES`,
/// `MAX_JSON_BYTES`).
const MAX_FILE_BYTES: usize = 5_000_000;
pub const MAX_RESPONSE_BYTES: usize = 8_000_000;
const CHILD_TIMEOUT: Duration = Duration::from_secs(30);
const SUFFIX: &str = ".json.gz";
/// Lo de la propia carpeta de temporales que dura de una pasada a otra.
const LOCK: &str = "lock";
const WEIGHTS: &str = "weights";
/// Los de cada check, si su pasada anterior fue mala y lo perdido que aún no se le ha dicho.
const FAILED: [&str; 2] = ["failed", "failed-extras"];
const LOST: [&str; 2] = ["lost", "lost-extras"];

pub struct Store {
    root: PathBuf,
    tmp: PathBuf,
    /// Lo último que dijo `check_room`, si no hay sitio: afecta a la pasada entera.
    pub no_room: RefCell<Option<String>>,
    /// El candado de "una pasada a la vez": se suelta al cerrarlo.
    _lock: File,
}

pub enum OpenError {
    /// Otra pasada está grabando.
    Busy,
    Unusable(String),
}

/// Echa el candado de `tmp`, una carpeta de `root`, que ya tiene que existir; crea `tmp` si falta.
pub fn lock(root: &Path, tmp: &Path) -> Result<File, OpenError> {
    let unusable = |e| cannot_record(root, &e);
    if !root.is_dir() {
        return Err(unusable(ErrorKind::NotADirectory.into()));
    }
    ensure_dir(tmp).map_err(unusable)?;
    let lock = File::create(tmp.join(LOCK)).map_err(unusable)?;
    match lock.try_lock() {
        Ok(()) => Ok(lock),
        Err(fs::TryLockError::WouldBlock) => Err(OpenError::Busy),
        Err(fs::TryLockError::Error(e)) => Err(unusable(e)),
    }
}

fn cannot_record(root: &Path, e: &io::Error) -> OpenError {
    OpenError::Unusable(format!("cannot record in {}: {e}", root.display()))
}

/// Lo que queda libre en el disco de `folder`, en bytes.
pub fn free_bytes(folder: &Path) -> Result<u64, String> {
    let folder = folder.to_str().ok_or("its folder is not UTF-8")?;
    let args = ["-f", "-c", "%a %S", "--", folder];
    let said = run_ok("stat", &args, b"", 100, CHILD_TIMEOUT)?;
    let said = String::from_utf8_lossy(&said);
    let numbers: Option<Vec<u64>> = said.split_whitespace().map(|n| n.parse().ok()).collect();
    let Some([blocks, size]) = numbers.as_deref() else {
        return Err(format!("stat does not say the free space: {said:?}"));
    };
    Ok(blocks.saturating_mul(*size))
}

impl Store {
    /// Abre la carpeta `root`, que ya tiene que existir, y echa el candado.
    ///
    /// Vacía `tmp/` de lo que dejara una pasada cortada: si llegó a sellarse, ya está enlazado.
    pub fn open(root: &Path) -> Result<Self, OpenError> {
        let tmp = root.join("tmp");
        let lock = lock(root, &tmp)?;
        let unusable = |e| cannot_record(root, &e);
        for entry in fs::read_dir(&tmp).map_err(unusable)? {
            let entry = entry.map_err(unusable)?;
            if ![LOCK, WEIGHTS]
                .iter()
                .chain(&FAILED)
                .chain(&LOST)
                .any(|kept| entry.file_name() == *kept)
            {
                // Uno que no se deje borrar no impide grabar: los nombres nuevos son otros.
                let _ = fs::remove_file(entry.path());
            }
        }
        Ok(Store {
            root: root.to_path_buf(),
            tmp,
            no_room: RefCell::default(),
            _lock: lock,
        })
    }

    /// Dónde apunta `api::Weights` lo pedido en el último minuto.
    pub fn weights(&self) -> PathBuf {
        self.tmp.join(WEIGHTS)
    }

    /// Apunta si esta pasada fue mala para `check` y dice si también lo fue la anterior.
    ///
    /// Si no se puede apuntar, la siguiente no lo sabrá; pero sin ninguna buena tampoco hay pings, y
    /// eso ya avisa.
    pub fn failed_again(&self, check: Check, failed: bool) -> bool {
        let path = self.tmp.join(FAILED[check as usize]);
        if failed {
            let before = path.exists();
            let _ = File::create(&path);
            before
        } else {
            let _ = fs::remove_file(&path);
            false
        }
    }

    /// Como `seal`, de algo a lo que le falta `lost`, que no se volverá a pedir: queda apuntado hasta que
    /// se avise a `check`, aunque la pasada muera.
    ///
    /// Se apunta antes de sellar, con el archivo del que es. Si no llega a sellarse no se ha perdido
    /// nada, porque la siguiente lo pide otra vez: por eso `untold` mira si el archivo está.
    pub fn seal_without(
        &self,
        check: Check,
        lost: &str,
        folder: &str,
        end_s: i64,
        body: &[u8],
    ) -> Result<usize, String> {
        let target = self.path(folder, end_s);
        if !target.exists() {
            let name = target.strip_prefix(&self.root).expect("inside root");
            let line = format!("{} {lost}\n", name.display());
            let path = self.tmp.join(LOST[check as usize]);
            let file = OpenOptions::new().create(true).append(true).open(path);
            // Si no se puede, queda el aviso de esta pasada.
            if let Err(e) = file
                .and_then(|mut file| {
                    file.write_all(line.as_bytes())
                        .and_then(|()| file.sync_all())
                })
                .and_then(|()| fsync(&self.tmp))
            {
                eprintln!("cannot remember what was lost: {e}");
            }
        }
        self.seal(folder, end_s, body)
    }

    /// Lo perdido que aún no se ha avisado a `check`, por orden.
    pub fn untold(&self, check: Check) -> Vec<String> {
        let path = self.tmp.join(LOST[check as usize]);
        let text = fs::read_to_string(path).unwrap_or_default();
        text.lines()
            .filter_map(|line| line.split_once(' '))
            .filter(|(name, _)| self.root.join(name).exists())
            .map(|(_, lost)| lost.into())
            .collect()
    }

    /// Olvida lo apuntado para `check`: ya se ha avisado.
    pub fn told(&self, check: Check) {
        let _ = fs::remove_file(self.tmp.join(LOST[check as usize]));
    }

    /// Falla si queda poco disco, o si no se puede saber.
    pub fn check_room(&self) -> Result<(), String> {
        let room = free_bytes(&self.root).and_then(|free| {
            if free < MIN_FREE_BYTES {
                return Err(format!("only {free} bytes free, below {MIN_FREE_BYTES}"));
            }
            Ok(())
        });
        room.inspect_err(|e| *self.no_room.borrow_mut() = Some(e.clone()))
    }

    /// El `<fin>` (s Unix) más nuevo de `folder` que no pasa de `up_to_s`.
    ///
    /// Los de después no pueden ser de una pasada buena: con el reloj mal no se graba. Los demás
    /// nombres no cuentan. No guarda la lista, que crece 96 archivos al día.
    pub fn newest(&self, folder: &str, up_to_s: i64) -> Result<Option<i64>, String> {
        let path = self.root.join(folder);
        let cannot = |e: io::Error| format!("cannot list {}: {e}", path.display());
        let entries = match fs::read_dir(&path) {
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
            entries => entries.map_err(cannot)?,
        };
        let mut newest = None;
        for entry in entries {
            let name = entry.map_err(cannot)?.file_name();
            let end = name
                .to_str()
                .and_then(|name| parse_stamp(name.strip_suffix(SUFFIX)?));
            newest = newest.max(end.filter(|end| *end <= up_to_s));
        }
        Ok(newest)
    }

    /// Lee la respuesta sellada en `folder` con ese `<fin>`, ya descomprimida.
    pub fn read(&self, folder: &str, end_s: i64) -> Result<Vec<u8>, String> {
        let path = self.path(folder, end_s);
        let cannot = |e: io::Error| format!("cannot read {}: {e}", path.display());
        if fs::metadata(&path).map_err(cannot)?.len() > MAX_FILE_BYTES as u64 {
            return Err(format!("{} is too big", path.display()));
        }
        gunzip(&fs::read(&path).map_err(cannot)?)
            .map_err(|e| format!("cannot read {}: {e}", path.display()))
    }

    /// Sella `body` como `folder/<end_s>.json.gz`; devuelve cuántos bytes ocupa.
    ///
    /// Lo escribe en `tmp/`, del mismo sistema de archivos, lo lleva a disco, comprueba que se lee
    /// de vuelta igual y lo enlaza en su sitio. `link()` falla si ya existe (un rename lo pisaría),
    /// así que el archivo aparece entero o no aparece, y nunca cambia otro. Lo que falle no deja nada.
    pub fn seal(&self, folder: &str, end_s: i64, body: &[u8]) -> Result<usize, String> {
        let target = self.path(folder, end_s);
        let parent = target.parent().expect("inside root");
        ensure_dir(parent).map_err(|e| format!("cannot create {}: {e}", parent.display()))?;
        let tmp = self.tmp.join(format!(
            "{}-{}{SUFFIX}",
            folder.replace('/', "-"),
            stamp(end_s)
        ));
        let sealed = write_and_link(body, &tmp, &target);
        // Tras enlazarlo sobra; y si algo falló, que no quede.
        let _ = fs::remove_file(&tmp);
        let size = sealed?;
        fsync(parent).map_err(|e| format!("cannot sync {}: {e}", parent.display()))?;
        Ok(size)
    }

    fn path(&self, folder: &str, end_s: i64) -> PathBuf {
        self.root
            .join(folder)
            .join(format!("{}{SUFFIX}", stamp(end_s)))
    }
}

fn write_and_link(body: &[u8], tmp: &Path, target: &Path) -> Result<usize, String> {
    let gz = run_ok("gzip", &["-n", "-c"], body, MAX_FILE_BYTES, CHILD_TIMEOUT)?;
    let cannot = |e: io::Error| format!("cannot write {}: {e}", tmp.display());
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o644)
        .open(tmp)
        .map_err(cannot)?;
    // Legible por todos sea cual sea el umask: ops lo lee para traerlo al PC.
    file.set_permissions(fs::Permissions::from_mode(0o644))
        .and_then(|()| file.write_all(&gz))
        .and_then(|()| file.sync_all())
        .map_err(cannot)?;
    link_if_same(body, tmp, target)?;
    Ok(gz.len())
}

/// Enlaza `tmp` en `target` si lo que hay en el disco se lee de vuelta como `body`.
fn link_if_same(body: &[u8], tmp: &Path, target: &Path) -> Result<(), String> {
    let cannot = |e: io::Error| format!("cannot read back {}: {e}", tmp.display());
    if gunzip(&fs::read(tmp).map_err(cannot)?)? != body {
        return Err(format!("{} does not read back the same", tmp.display()));
    }
    fs::hard_link(tmp, target).map_err(|e| match e.kind() {
        ErrorKind::AlreadyExists => {
            format!(
                "{} already exists; it is never overwritten",
                target.display()
            )
        }
        _ => format!("cannot link {}: {e}", target.display()),
    })
}

fn gunzip(gz: &[u8]) -> Result<Vec<u8>, String> {
    run_ok("gzip", &["-d", "-c"], gz, MAX_RESPONSE_BYTES, CHILD_TIMEOUT)
}

/// Crea `path` (y lo que falte por encima) si no está, legible por todos, y lo lleva a disco.
pub fn ensure_dir(path: &Path) -> io::Result<()> {
    if path.is_dir() {
        return Ok(());
    }
    let parent = path.parent().unwrap_or(Path::new("/"));
    if !parent.is_dir() {
        // Solo dentro de la carpeta de lo grabado (`candles/`): esa la crea la instalación.
        let above = parent.parent().unwrap_or(Path::new("/"));
        create_dir(parent)?;
        fsync(above)?;
    }
    create_dir(path)?;
    fsync(parent)
}

/// Crea una carpeta en la que ops pueda entrar sea cual sea el umask: con una sola cerrada,
/// `hl-send.sh` no manda nada.
fn create_dir(path: &Path) -> io::Result<()> {
    fs::create_dir(path)?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o755))
}

/// Lleva a disco las entradas de una carpeta: sin esto, un enlace nuevo no aguanta un apagón.
pub fn fsync(folder: &Path) -> io::Result<()> {
    File::open(folder)?.sync_all()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::{TempDir, files, open};

    const END: i64 = 1_794_420_000; // 2026-11-11 18:00:00 UTC
    const NAME: &str = "candles/1m/20261111T180000Z.json.gz";

    #[test]
    fn seals_the_answer_byte_by_byte_readable_by_all() {
        let dir = TempDir::new("seal");
        let store = open(dir.path());
        let body = b"[{\"t\": 1}]\n";
        let size = store.seal("candles/1m", END, body).unwrap();
        let path = dir.path().join(NAME);
        let meta = fs::metadata(&path).unwrap();
        assert_eq!(
            (meta.len(), meta.permissions().mode() & 0o777),
            (size as u64, 0o644)
        );
        assert_eq!(&fs::read(&path).unwrap()[4..8], [0; 4]); // sin hora: los mismos bytes siempre
        for folder in ["candles", "candles/1m", "tmp"] {
            let mode = fs::metadata(dir.path().join(folder)).unwrap().permissions();
            assert_eq!(mode.mode() & 0o777, 0o755, "{folder}");
        }
        assert_eq!(store.read("candles/1m", END).unwrap(), body);
        assert_eq!(files(dir.path()), [NAME]);
    }

    #[test]
    #[ignore = "launched by with_any_umask_ops_can_read_it"]
    fn umask_child() {
        let dir = TempDir::new("umask");
        open(dir.path()).seal("candles/1m", END, b"[1]").unwrap();
        ensure_dir(&dir.path().join("marks")).unwrap();
        let mode = |name: &str| {
            let meta = fs::metadata(dir.path().join(name)).unwrap();
            meta.permissions().mode() & 0o777
        };
        for folder in ["candles", "candles/1m", "tmp", "marks"] {
            assert_eq!(mode(folder), 0o755, "{folder}");
        }
        assert_eq!(mode(NAME), 0o644);
    }

    #[test]
    fn with_any_umask_ops_can_read_it() {
        let exe = std::env::current_exe().unwrap();
        let child = "umask 077 && umask && exec \"$0\" --exact store::tests::umask_child --ignored";
        let args = ["-c", child, exe.to_str().unwrap()];
        let said = run_ok("sh", &args, b"", 1 << 20, CHILD_TIMEOUT).unwrap();
        let said = String::from_utf8(said).unwrap();
        assert!(
            said.starts_with("0077") && said.contains("1 passed"),
            "{said}"
        );
    }

    #[test]
    fn what_does_not_read_back_the_same_is_not_linked() {
        // Lo que se comprueba es lo que quedó en el disco, no lo que se mandó escribir.
        let dir = TempDir::new("readback");
        drop(open(dir.path()));
        let (tmp, target) = (dir.path().join("tmp/x"), dir.path().join("x.json.gz"));
        let gz = run_ok("gzip", &["-n", "-c"], b"[1]", 1000, CHILD_TIMEOUT).unwrap();
        for bad in [&gz[..gz.len() - 1], b"", b"not gzip"] {
            fs::write(&tmp, bad).unwrap();
            assert!(link_if_same(b"[1]", &tmp, &target).is_err());
        }
        fs::write(&tmp, &gz).unwrap();
        let err = link_if_same(b"[2]", &tmp, &target).unwrap_err();
        assert!(err.contains("does not read back the same"), "{err}");
        assert!(!target.exists());
        link_if_same(b"[1]", &tmp, &target).unwrap();
        assert!(target.exists());
    }

    #[test]
    fn what_was_lost_is_remembered_until_told() {
        let dir = TempDir::new("lost");
        let store = open(dir.path());
        let [candles, extras] = [Check::Candles, Check::Extras];
        assert!(store.untold(candles).is_empty());
        store.told(candles);
        let lose = |check, lost, folder, end| store.seal_without(check, lost, folder, end, b"[1]");
        lose(candles, "1m: a", "candles/1m", END).unwrap();
        lose(extras, "funding: c", "funding", END).unwrap();
        lose(candles, "5m: b", "candles/5m", END).unwrap();
        // Un nombre que ya estaba: no se sella, así que no se ha perdido nada.
        lose(candles, "5m: d", "candles/5m", END).unwrap_err();
        drop(store);
        let store = open(dir.path()); // otra pasada
        assert_eq!(store.untold(candles), ["1m: a", "5m: b"]);
        store.told(candles);
        assert!(store.untold(candles).is_empty());
        assert_eq!(store.untold(extras), ["funding: c"]); // cada uno, lo suyo
        // Se apunta antes de sellar: aunque no se pueda, ya está escrito.
        fs::write(dir.path().join("meta"), "").unwrap();
        let sealed = store.seal_without(candles, "meta: e", "meta", END, b"[1]");
        let written = fs::read_to_string(dir.path().join("tmp/lost")).unwrap();
        assert!(
            sealed.is_err() && written.ends_with(" meta: e\n"),
            "{written}"
        );
        assert!(store.untold(candles).is_empty());
        // Lo apuntado de algo que no llegó a sellarse no se ha perdido.
        fs::remove_file(dir.path().join(format!("funding/{}{SUFFIX}", stamp(END)))).unwrap();
        assert!(store.untold(extras).is_empty());
    }

    #[test]
    fn never_overwrites_nor_leaves_anything_behind() {
        let dir = TempDir::new("again");
        let store = open(dir.path());
        store.seal("candles/1m", END, b"[1]").unwrap();
        let err = store.seal("candles/1m", END, b"[2]").unwrap_err();
        assert!(err.contains("never overwritten"), "{err}");
        assert_eq!(store.read("candles/1m", END).unwrap(), b"[1]");
        assert_eq!(files(dir.path()), [NAME]);
        // Sin poder enlazar (la carpeta de destino es un archivo), tampoco queda nada.
        fs::write(dir.path().join("meta"), "").unwrap();
        assert!(store.seal("meta", END, b"{}").is_err());
        assert_eq!(files(dir.path()), [NAME, "meta"]);
    }

    #[test]
    fn the_newest_is_by_name_and_ignores_the_rest() {
        let dir = TempDir::new("newest");
        let store = open(dir.path());
        assert_eq!(store.newest("funding", END).unwrap(), None);
        for end in [END - 7200, END, END - 3600, END + 7200] {
            store.seal("funding", end, b"[]").unwrap();
        }
        for name in ["x", "20261111T175959Z.json", "20261131T180000Z.json.gz"] {
            fs::write(dir.path().join("funding").join(name), "").unwrap();
        }
        assert_eq!(store.newest("funding", END + 60).unwrap(), Some(END));
        assert_eq!(store.newest("funding", END - 1).unwrap(), Some(END - 3600));
        assert_eq!(store.newest("funding", END - 9999).unwrap(), None);
    }

    #[test]
    fn what_cannot_be_read_is_said() {
        let dir = TempDir::new("read");
        let store = open(dir.path());
        store.seal("funding", END, b"[1,2,3]").unwrap();
        let path = store.path("funding", END);
        let whole = fs::read(&path).unwrap();
        for bad in [&whole[..whole.len() - 3], b"not gzip", b""] {
            fs::write(&path, bad).unwrap();
            assert!(store.read("funding", END).is_err());
        }
        assert!(store.read("funding", END + 1).is_err());
    }

    #[test]
    fn a_killed_pass_leaves_nothing_and_two_do_not_run_at_once() {
        let dir = TempDir::new("open");
        fs::create_dir(dir.path().join("tmp")).unwrap();
        let [failed, others] = FAILED;
        for name in [
            "candles-1m-20261111T180000Z.json.gz",
            WEIGHTS,
            failed,
            others,
        ] {
            fs::write(dir.path().join("tmp").join(name), "half").unwrap();
        }
        let store = open(dir.path());
        assert!(
            !dir.path()
                .join("tmp/candles-1m-20261111T180000Z.json.gz")
                .exists()
        );
        assert!(store.weights().exists());
        assert!(store.failed_again(Check::Candles, true));
        assert!(store.failed_again(Check::Extras, true));
        assert!(matches!(Store::open(dir.path()), Err(OpenError::Busy)));
        drop(store);
        open(dir.path());
    }

    #[test]
    fn remembers_if_the_pass_before_failed() {
        let dir = TempDir::new("failed");
        let again: Vec<bool> = [true, true, false, true, true, true]
            .map(|failed| {
                // El otro check va por su cuenta, y siempre al revés.
                let store = open(dir.path());
                store.failed_again(Check::Extras, !failed);
                store.failed_again(Check::Candles, failed)
            })
            .to_vec();
        assert_eq!(again, [false, true, false, false, true, true]);
    }

    #[test]
    fn the_folder_has_to_be_there() {
        let dir = TempDir::new("missing");
        fs::write(dir.path().join("file"), "").unwrap();
        for name in ["file", "missing", "a/b/c"] {
            let opened = Store::open(&dir.path().join(name));
            assert!(matches!(opened, Err(OpenError::Unusable(_))), "{name}");
        }
    }

    #[test]
    fn there_is_room_here() {
        let dir = TempDir::new("room");
        open(dir.path()).check_room().unwrap();
    }
}
