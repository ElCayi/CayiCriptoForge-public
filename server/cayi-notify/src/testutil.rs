//! Ayudas de los tests: carpetas temporales, scripts falsos y un reloj que se mueve a mano.

use std::cell::Cell;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};

use crate::notifier::Clock;

/// Una carpeta propia de un test, que se borra al acabar.
pub struct TempDir(PathBuf);

impl TempDir {
    pub fn new(name: &str) -> Self {
        static N: AtomicU32 = AtomicU32::new(0);
        let n = N.fetch_add(1, Ordering::Relaxed);
        let path =
            std::env::temp_dir().join(format!("cayi-notify-{}-{n}-{name}", std::process::id()));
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

/// Escribe un script de `/bin/sh` ejecutable con `body` y devuelve su ruta.
pub fn script(dir: &Path, name: &str, body: &str) -> PathBuf {
    let path = dir.join(name);
    fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
    path
}

/// Un reloj que solo avanza cuando se le dice o cuando alguien espera. `now` es la hora de
/// pared y `mono` el reloj monótono: avanzan juntos, salvo que un test mueva solo la pared.
#[derive(Default)]
pub struct FakeClock {
    pub now: Cell<u64>,
    pub mono: Cell<u64>,
    pub slept: Cell<u64>,
}

impl FakeClock {
    pub fn at(ms: u64) -> Self {
        FakeClock {
            now: Cell::new(ms),
            mono: Cell::new(0),
            slept: Cell::new(0),
        }
    }

    pub fn advance(&self, ms: u64) {
        self.now.set(self.now.get() + ms);
        self.mono.set(self.mono.get() + ms);
    }
}

impl Clock for &FakeClock {
    fn now_ms(&self) -> u64 {
        self.now.get()
    }

    fn mono_ms(&self) -> u64 {
        self.mono.get()
    }

    fn sleep_ms(&self, ms: u64) {
        self.advance(ms);
        self.slept.set(self.slept.get() + ms);
    }
}
