//! Ayudas de los tests: carpetas temporales y un reloj que se mueve a mano.

use std::cell::Cell;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};

use crate::clock::Clock;
use crate::store::{OpenError, Store};

/// Una carpeta propia de un test, que se borra al acabar.
pub struct TempDir(PathBuf);

impl TempDir {
    pub fn new(name: &str) -> Self {
        Self::under(&std::env::temp_dir(), name)
    }

    /// En memoria, si se puede: para un test que sella miles de archivos, cada uno con su fsync.
    pub fn in_memory(name: &str) -> Self {
        let shm = Path::new("/dev/shm");
        if shm.is_dir() {
            Self::under(shm, name)
        } else {
            Self::new(name)
        }
    }

    fn under(base: &Path, name: &str) -> Self {
        static N: AtomicU32 = AtomicU32::new(0);
        let n = N.fetch_add(1, Ordering::Relaxed);
        let path = base.join(format!("cayi-recorder-{}-{n}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).unwrap();
        TempDir(path)
    }

    pub fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Abre la carpeta de lo grabado, que un test acaba de cerrar.
///
/// Los tests corren en hilos: un hijo que otro lanza a la vez hereda el candado durante un instante,
/// hasta que hace exec, así que "ocupada" puede durar unos milisegundos. El binario, con un solo hilo
/// que abre y lanza, no tiene ese caso.
pub fn open(dir: &Path) -> Store {
    for _ in 0..1000 {
        match Store::open(dir) {
            Ok(store) => return store,
            Err(OpenError::Busy) => std::thread::sleep(std::time::Duration::from_millis(5)),
            Err(OpenError::Unusable(e)) => panic!("{e}"),
        }
    }
    panic!("{} stays locked", dir.display());
}

/// Los archivos que hay en `root`, en orden, sin los que el grabador deja siempre en `tmp/`.
pub fn files(root: &Path) -> Vec<String> {
    let mut found = Vec::new();
    let mut folders = vec![root.to_path_buf()];
    while let Some(folder) = folders.pop() {
        for entry in fs::read_dir(folder).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                folders.push(path);
                continue;
            }
            let name = path.strip_prefix(root).unwrap().to_str().unwrap();
            if ![
                "tmp/lock",
                "tmp/weights",
                "tmp/failed",
                "tmp/lost",
                "tmp/failed-extras",
                "tmp/lost-extras",
            ]
            .contains(&name)
            {
                found.push(name.to_string());
            }
        }
    }
    found.sort();
    found
}

/// Un reloj que solo avanza cuando se le dice o cuando alguien espera. La hora de pared y el
/// reloj monótono avanzan juntos, salvo que un test mueva solo la pared.
pub struct FakeClock {
    pub now: Cell<i64>,
    pub mono: Cell<u64>,
}

impl FakeClock {
    pub fn at(ms: i64) -> Self {
        FakeClock {
            now: Cell::new(ms),
            mono: Cell::new(0),
        }
    }

    pub fn advance(&self, ms: u64) {
        self.now.set(self.now.get() + i64::try_from(ms).unwrap());
        self.mono.set(self.mono.get() + ms);
    }
}

impl Clock for &FakeClock {
    fn now_ms(&self) -> i64 {
        self.now.get()
    }

    fn mono_ms(&self) -> u64 {
        self.mono.get()
    }

    fn sleep_ms(&self, ms: u64) {
        self.advance(ms);
    }
}
