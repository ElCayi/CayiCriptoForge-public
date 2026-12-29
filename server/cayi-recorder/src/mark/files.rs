//! Los archivos: la hora en curso en `marks-tmp/`, una línea por escritura, y su sellado en `marks/`,
//! comprimida, con `link` y sin pisar nada.
//!
//! Lo que hay en `marks-tmp/` no existe en ningún otro sitio: solo se borra cuando está sellado. Si no
//! se puede sellar, ahí se queda y se vuelve a intentar.

use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, BufWriter, ErrorKind, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Stdio};
use std::time::{Duration, Instant};

use super::line::Line;
use crate::clock::{HOUR_MS, stamp};
use crate::run::{MAX_STDERR, finish, printable, read_capped, spawn};
use crate::store::{OpenError, ensure_dir, fsync, lock};

const TEMPORARY: &str = ".jsonl";
const PART: &str = ".gz.part";
const SEALED: &str = ".jsonl.gz";
/// Sellar una hora normal son centésimas, y una de 32 MB, un segundo o dos. Lo que pase de esto se
/// deja para otra vez: lejos de los 60 s de systemd.
const SEAL_TIMEOUT: Duration = Duration::from_secs(20);
/// Pasado esto no se empieza a sellar otro resto: van detrás de la hora recién cerrada.
const LEFTOVERS_TIMEOUT: Duration = Duration::from_secs(10);
/// Lo que se espera a que gzip lea o escriba algo.
const STALL_TIMEOUT: Duration = Duration::from_secs(5);
/// La línea más larga que se escribe no llega a 4 kB; tras un apagón puede haber una de megas de ceros.
const MAX_LINE_BYTES: usize = 8192;

pub struct Files {
    marks: PathBuf,
    tmp: PathBuf,
    current: Option<Current>,
    /// Un solo grabador a la vez: se suelta al cerrarlo.
    _lock: File,
}

/// El archivo de la hora en curso.
struct Current {
    file: File,
    path: PathBuf,
    hour: i64,
    size: u64,
}

impl Files {
    /// Abre `root`, que ya tiene que existir, y echa el candado de `marks-tmp/`.
    pub fn open(root: &Path) -> Result<Self, OpenError> {
        let tmp = root.join("marks-tmp");
        let lock = lock(root, &tmp)?;
        let marks = root.join("marks");
        ensure_dir(&marks)
            .map_err(|e| OpenError::Unusable(format!("cannot create {}: {e}", marks.display())))?;
        Ok(Files {
            marks,
            tmp,
            current: None,
            _lock: lock,
        })
    }

    /// Dice por qué no se podrá sellar, si es que no: sin permiso en `marks/`, o en otro montaje.
    ///
    /// Así se sabe al instalarlo y no al acabar la primera hora.
    pub fn check_link(&self) -> Result<(), String> {
        let (from, to) = (self.tmp.join("probe"), self.marks.join(".probe"));
        let _ = fs::remove_file(&to);
        let linked = File::create(&from).and_then(|_| fs::hard_link(&from, &to));
        let _ = fs::remove_file(&from);
        let _ = fs::remove_file(&to);
        linked.map_err(|e| {
            format!(
                "cannot link from marks-tmp/ into {}: {e}",
                self.marks.display()
            )
        })
    }

    /// La hora del archivo en curso (horas desde 1970); None si no hay ninguno.
    pub fn hour(&self) -> Option<i64> {
        self.current.as_ref().map(|c| c.hour)
    }

    /// Lo que ocupa el archivo en curso.
    pub fn size(&self) -> u64 {
        self.current.as_ref().map_or(0, |c| c.size)
    }

    /// Escribe `line` en el archivo en curso; si no hay, abre el de su hora.
    ///
    /// Una sola escritura por línea y sin búfer: si lo matan, se pierde como mucho la que escribía.
    pub fn append(&mut self, line: &Line) -> Result<(), String> {
        if self.current.is_none() {
            let name = format!("{}.{}{TEMPORARY}", stamp_ms(line.t), std::process::id());
            let path = self.tmp.join(name);
            let file =
                create(&path).map_err(|e| format!("cannot create {}: {e}", path.display()))?;
            self.current = Some(Current {
                file,
                path,
                hour: line.t.div_euclid(HOUR_MS),
                size: 0,
            });
        }
        let current = self.current.as_mut().expect("just opened");
        current
            .file
            .write_all(line.text.as_bytes())
            .map_err(|e| format!("cannot write {}: {e}", current.path.display()))?;
        current.size += line.text.len() as u64;
        Ok(())
    }

    /// Cierra el archivo en curso y lo sella; devuelve su nombre, o None si no había nada.
    pub fn seal(&mut self) -> Result<Option<String>, String> {
        match self.current.take() {
            Some(current) => self.seal_file(&current.path),
            None => Ok(None),
        }
    }

    /// Sella lo que quedó en `marks-tmp/`, de un proceso cortado o de un intento que falló.
    ///
    /// Que uno falle no impide los demás. Pasado un rato, deja el resto para la próxima vez, y lo dice.
    pub fn seal_leftovers(&self) -> Vec<Result<String, String>> {
        self.seal_leftovers_in(LEFTOVERS_TIMEOUT)
    }

    fn seal_leftovers_in(&self, limit: Duration) -> Vec<Result<String, String>> {
        let start = Instant::now();
        let now = self.current.as_ref().map(|c| &c.path);
        let names = match names(&self.tmp) {
            Ok(names) => names,
            Err(e) => return vec![Err(e)],
        };
        let mut done = Vec::new();
        for name in names {
            let path = self.tmp.join(&name);
            if name.ends_with(PART) {
                let _ = fs::remove_file(&path); // a medio comprimir: su original sigue aquí
            } else if name.ends_with(TEMPORARY) && Some(&path) != now {
                if start.elapsed() >= limit {
                    done.push(Err(format!(
                        "no time left to seal {name}: it stays for later"
                    )));
                    break;
                }
                done.extend(self.seal_file(&path).transpose());
            }
        }
        done
    }

    /// Comprime `tmp` en `marks/<primera>_<última>.jsonl.gz` y lo borra; devuelve su nombre.
    ///
    /// Solo con las líneas que se entienden; sin ninguna, lo borra y devuelve None. Va línea a línea:
    /// la memoria no crece con la hora. Si el nombre ya existe con el mismo contenido (un sellado
    /// cortado tras enlazar), vale ese; si con otro, añade `-2`, `-3`…
    fn seal_file(&self, tmp: &Path) -> Result<Option<String>, String> {
        let part = PathBuf::from(format!("{}{PART}", tmp.display()));
        let sealed = compress(tmp, &part).and_then(|span| match span {
            Some((first, last)) => {
                let name = format!("{}_{}", stamp_ms(first), stamp_ms(last));
                self.link(&part, &name).map(Some)
            }
            None => Ok(None),
        });
        let _ = fs::remove_file(&part);
        let name = sealed.map_err(|e| format!("cannot seal {}: {e}", tmp.display()))?;
        fs::remove_file(tmp)
            .and_then(|()| fsync(&self.tmp))
            .map_err(|e| format!("cannot remove {}, already sealed: {e}", tmp.display()))?;
        Ok(name)
    }

    fn link(&self, part: &Path, base: &str) -> Result<String, String> {
        for n in 1.. {
            let name = match n {
                1 => format!("{base}{SEALED}"),
                n => format!("{base}-{n}{SEALED}"),
            };
            let target = self.marks.join(&name);
            let cannot = |e: io::Error| format!("cannot link {}: {e}", target.display());
            match fs::hard_link(part, &target) {
                Ok(()) => {}
                Err(e) if e.kind() == ErrorKind::AlreadyExists => {
                    if !same(part, &target).map_err(cannot)? {
                        continue;
                    }
                }
                Err(e) => return Err(cannot(e)),
            }
            // Sin esto, el enlace no aguanta un apagón, y su original se borra enseguida.
            fsync(&self.marks).map_err(cannot)?;
            return Ok(name);
        }
        unreachable!("the names never end")
    }

    /// Dice si todo lo grabado hasta ahora, sellado o no, es de la hora de `t`: si no hay nada, también.
    ///
    /// Basta un archivo de otra hora, aunque sea posterior (el reloj pudo saltar), para decir que no; y
    /// también no poder mirar.
    pub fn only_this_hour(&self, t: i64) -> bool {
        let hour = hour_prefix(t);
        let mut all = Vec::new();
        for (folder, end) in [(&self.marks, SEALED), (&self.tmp, TEMPORARY)] {
            let Ok(names) = names(folder) else {
                return false;
            };
            all.extend(names.into_iter().filter(|name| name.ends_with(end)));
        }
        all.iter().all(|name| name.starts_with(&hour))
    }

    /// Da a `each` lo ya sellado de la hora de `t`, línea a línea: lo que grabaron en ella otros
    /// procesos, hasta un reinicio.
    pub fn sealed_in_hour(&self, t: i64, mut each: impl FnMut(&Line)) -> Result<(), String> {
        let hour = &hour_prefix(t);
        for name in names(&self.marks)? {
            if name.starts_with(hour) && name.ends_with(SEALED) {
                gunzip(&self.marks.join(&name), &mut each)
                    .map_err(|e| format!("cannot read {name}: {e}"))?;
            }
        }
        Ok(())
    }
}

/// Con lo que empiezan los nombres de los archivos de la hora de `t`: `20261115T15`.
fn hour_prefix(t: i64) -> String {
    stamp_ms(t)[.."20261115T15".len()].into()
}

/// La hora `ms` (ms Unix) como en los nombres: `20261115T150000.123Z`.
fn stamp_ms(ms: i64) -> String {
    let s = stamp(ms.div_euclid(1000));
    format!("{}.{:03}Z", s.trim_end_matches('Z'), ms.rem_euclid(1000))
}

/// Los nombres de `folder`, en orden.
fn names(folder: &Path) -> Result<Vec<String>, String> {
    let cannot = |e: io::Error| format!("cannot list {}: {e}", folder.display());
    let mut names = Vec::new();
    for entry in fs::read_dir(folder).map_err(cannot)? {
        names.extend(entry.map_err(cannot)?.file_name().into_string());
    }
    names.sort();
    Ok(names)
}

/// Un archivo nuevo, legible por todos sea cual sea el umask: ops lo lee para traerlo al PC.
fn create(path: &Path) -> io::Result<File> {
    let file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o644)
        .open(path)?;
    file.set_permissions(fs::Permissions::from_mode(0o644))?;
    Ok(file)
}

/// Comprime en `part` las líneas de `tmp` que se entienden; devuelve la `t` de la primera y la de la
/// última, o None si no hay ninguna.
fn compress(tmp: &Path, part: &Path) -> Result<Option<(i64, i64)>, String> {
    let start = Instant::now();
    let said = |e: io::Error| e.to_string();
    let _ = fs::remove_file(part);
    let mut lines = Lines::new(File::open(tmp).map_err(said)?);
    let out = create(part).map_err(said)?;
    let (ours, theirs) = UnixStream::pair().map_err(said)?;
    ours.set_write_timeout(Some(STALL_TIMEOUT)).map_err(said)?;
    let input = Stdio::from(OwnedFd::from(theirs));
    let output = Stdio::from(out.try_clone().map_err(said)?);
    // -n: sin nombre ni hora, así que lo mismo da siempre los mismos bytes (`same`).
    let mut gzip = spawn("gzip", &["-n", "-c"], input, output)?;
    let mut span: Option<(i64, i64)> = None;
    let feed = || -> Result<(), String> {
        let mut to = BufWriter::with_capacity(64 * 1024, ours);
        while let Some(line) = lines.next().map_err(said)? {
            to.write_all(line.text.as_bytes())
                .map_err(|e| format!("cannot write to gzip: {e}"))?;
            span = Some((span.map_or(line.t, |(first, _)| first), line.t));
            if start.elapsed() > SEAL_TIMEOUT {
                return Err(format!("it takes more than {SEAL_TIMEOUT:?}"));
            }
        }
        to.flush().map_err(|e| format!("cannot write to gzip: {e}"))
    };
    let fed = feed();
    // Con su entrada cerrada, gzip acaba; si no pudimos dársela entera, lo que diga explica por qué.
    success(&mut gzip).map_err(|e| match &fed {
        Err(fed) => format!("{fed} ({e})"),
        Ok(()) => e,
    })?;
    fed?;
    out.sync_all().map_err(said)?;
    if span.is_some() {
        // La única copia se borra después de esto: que lo escrito se lea de vuelta entero.
        let input = Stdio::from(File::open(part).map_err(said)?);
        success(&mut spawn("gzip", &["-t"], input, Stdio::null())?)?;
    }
    Ok(span)
}

/// Espera a que un gzip acabe bien.
fn success(gzip: &mut Child) -> Result<(), String> {
    let status = finish(gzip, "gzip", STALL_TIMEOUT)?;
    if status.success() {
        return Ok(());
    }
    let mut stderr = gzip.stderr.take().expect("piped");
    let said = printable(&read_capped(&mut stderr, MAX_STDERR), 200);
    Err(format!("gzip failed ({status}): {said}"))
}

/// Da a `each` las líneas de un archivo sellado.
fn gunzip(path: &Path, each: &mut impl FnMut(&Line)) -> Result<(), String> {
    let said = |e: io::Error| e.to_string();
    let (ours, theirs) = UnixStream::pair().map_err(said)?;
    ours.set_read_timeout(Some(STALL_TIMEOUT)).map_err(said)?;
    let input = Stdio::from(File::open(path).map_err(said)?);
    let output = Stdio::from(OwnedFd::from(theirs));
    let mut gzip = spawn("gzip", &["-d", "-c"], input, output)?;
    let mut lines = Lines::new(ours);
    let read = loop {
        match lines.next() {
            Ok(Some(line)) => each(&line),
            Ok(None) => break Ok(()),
            Err(e) => break Err(said(e)),
        }
    };
    drop(lines);
    success(&mut gzip).and(read)
}

/// Las líneas de un archivo que se entienden, de una en una.
struct Lines<R: Read> {
    from: BufReader<R>,
    raw: Vec<u8>,
}

impl<R: Read> Lines<R> {
    fn new(from: R) -> Self {
        Lines {
            from: BufReader::with_capacity(64 * 1024, from),
            raw: Vec::new(),
        }
    }

    /// La siguiente; None al acabar. Se salta las que no se entienden: la última, si el proceso murió
    /// escribiéndola, no tiene salto.
    fn next(&mut self) -> io::Result<Option<Line>> {
        let mut cut = false; // si lo que sigue es el resto de una línea demasiado larga
        loop {
            self.raw.clear();
            let mut some = (&mut self.from).take(MAX_LINE_BYTES as u64);
            if some.read_until(b'\n', &mut self.raw)? == 0 {
                return Ok(None);
            }
            let line = Line::read(&self.raw).filter(|_| !cut);
            cut = !self.raw.ends_with(b"\n");
            if line.is_some() {
                return Ok(line);
            }
        }
    }
}

/// Dice si dos archivos son iguales, sin tenerlos enteros en memoria.
fn same(a: &Path, b: &Path) -> io::Result<bool> {
    let (a, b) = (File::open(a)?, File::open(b)?);
    if a.metadata()?.len() != b.metadata()?.len() {
        return Ok(false);
    }
    let (mut a, mut b) = (BufReader::new(a), BufReader::new(b));
    loop {
        let (x, y) = (a.fill_buf()?, b.fill_buf()?);
        let n = x.len().min(y.len());
        if n == 0 || x[..n] != y[..n] {
            return Ok(x.len() == y.len());
        }
        a.consume(n);
        b.consume(n);
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use crate::mark::tests::{H0_MS, price};
    use crate::run::run_ok;
    use crate::testutil::TempDir;

    /// Abre la carpeta que un test acaba de cerrar (`testutil::open` cuenta por qué a veces espera).
    pub fn open(root: &Path) -> Files {
        for _ in 0..1000 {
            match Files::open(root) {
                Ok(files) => return files,
                Err(OpenError::Busy) => std::thread::sleep(Duration::from_millis(5)),
                Err(OpenError::Unusable(e)) => panic!("{e}"),
            }
        }
        panic!("{} stays locked", root.display());
    }

    /// Lo sellado, por orden: el nombre y el texto de cada archivo.
    pub fn sealed(root: &Path) -> Vec<(String, String)> {
        let marks = root.join("marks");
        let read = |name: String| {
            let gz = fs::read(marks.join(&name)).unwrap();
            let limit = Duration::from_secs(20);
            let text = run_ok("gzip", &["-dc"], &gz, 1 << 26, limit).unwrap();
            (name, String::from_utf8(text).unwrap())
        };
        names(&marks).unwrap().into_iter().map(read).collect()
    }

    fn left(root: &Path) -> Vec<String> {
        let mut names = names(&root.join("marks-tmp")).unwrap();
        names.retain(|name| name != "lock");
        names
    }

    fn leave(root: &Path, name: &str, content: impl AsRef<[u8]>) {
        fs::write(root.join("marks-tmp").join(name), content).unwrap();
    }

    #[test]
    fn seals_without_the_broken_last_line() {
        let dir = TempDir::new("broken");
        let files = open(dir.path());
        let zeros = "\0".repeat(3 * MAX_LINE_BYTES + 5);
        let good = [
            "{\"t\":1794765600123,\"ev\":\"start\"}\n",
            "{\"t\":1794765601000,\"mark\":\"1\"}\n",
        ];
        let [first, last] = good;
        let long = format!("{}{first}", " ".repeat(MAX_LINE_BYTES)); // el final parece una buena
        leave(
            dir.path(),
            "x.jsonl",
            format!("{first}not json\n{long}{last}{zeros}\n{{\"t\":17947"),
        );
        let name = "20261115T180000.123Z_20261115T180001.000Z.jsonl.gz";
        assert_eq!(files.seal_leftovers(), [Ok(name.to_string())]);
        assert_eq!(sealed(dir.path()), [(name.to_string(), good.concat())]);
        let mode = fs::metadata(files.marks.join(name)).unwrap().permissions();
        assert_eq!(mode.mode() & 0o777, 0o644); // ops tiene que poder leerlo
        assert!(left(dir.path()).is_empty());
    }

    #[test]
    fn sealing_never_overwrites() {
        let dir = TempDir::new("same");
        let files = open(dir.path());
        let mut names = Vec::new();
        for content in [
            "{\"t\":1}\n",
            "{\"t\":1}\n",
            "{\"t\":1,\"x\":2}\n",
            "{\"t\":1,\"x\":2}\n",
        ] {
            leave(dir.path(), "a.jsonl", content);
            names.extend(files.seal_leftovers().into_iter().map(Result::unwrap));
        }
        // El segundo es el mismo contenido (un sellado cortado tras enlazar): no se duplica.
        let first = "19700101T000000.001Z_19700101T000000.001Z";
        let (one, two) = (format!("{first}.jsonl.gz"), format!("{first}-2.jsonl.gz"));
        assert!(names.iter().eq([&one, &one, &two, &two]), "{names:?}");
        let texts = sealed(dir.path());
        assert_eq!(
            texts,
            [
                (two, "{\"t\":1,\"x\":2}\n".into()),
                (one, "{\"t\":1}\n".into())
            ]
        );
    }

    #[test]
    fn leftovers_are_sealed_and_half_compressed_ones_dropped() {
        let dir = TempDir::new("leftovers");
        let files = open(dir.path());
        for (name, content) in [
            ("a.jsonl", "{\"t\":1}\n"),
            ("a.jsonl.gz.part", "half"),
            ("empty.jsonl", ""),
            ("half.jsonl", "{\"t\": 1"),
        ] {
            leave(dir.path(), name, content);
        }
        assert_eq!(files.seal_leftovers().len(), 1); // de los vacíos no hay nada que decir
        assert_eq!(sealed(dir.path()).len(), 1);
        assert!(left(dir.path()).is_empty());
    }

    #[test]
    fn what_there_was_no_time_to_seal_is_said_and_goes_later() {
        let dir = TempDir::new("no-time");
        let files = open(dir.path());
        for name in ["a.jsonl", "b.jsonl"] {
            leave(dir.path(), name, "{\"t\":1}\n");
        }
        let said = files.seal_leftovers_in(Duration::ZERO);
        assert_eq!(
            said,
            [Err(
                "no time left to seal a.jsonl: it stays for later".to_string()
            )]
        );
        assert_eq!(left(dir.path()), ["a.jsonl", "b.jsonl"]);
        assert!(files.seal_leftovers().iter().all(Result::is_ok));
        assert!(left(dir.path()).is_empty());
    }

    #[test]
    fn what_cannot_be_sealed_stays_and_goes_later() {
        let dir = TempDir::new("stays");
        let mut files = open(dir.path());
        assert_eq!(files.check_link(), Ok(()));
        let marks = dir.path().join("marks");
        fs::remove_dir(&marks).unwrap();
        fs::write(&marks, "").unwrap(); // enlazar ahí no se puede
        assert!(files.check_link().unwrap_err().contains("cannot link"));
        files.append(&price(H0_MS, "1")).unwrap();
        assert!(files.seal().unwrap_err().contains("cannot link"));
        assert_eq!(left(dir.path()).len(), 1);
        // La hora siguiente se escribe igual, y la que está en curso no se toca.
        files.append(&price(H0_MS + HOUR_MS, "2")).unwrap();
        assert_eq!(files.seal_leftovers().len(), 1);
        assert_eq!(left(dir.path()).len(), 2);
        fs::remove_file(&marks).unwrap();
        fs::create_dir(&marks).unwrap();
        assert!(files.seal_leftovers()[0].is_ok());
        assert_eq!(left(dir.path()).len(), 1);
        assert!(files.seal().unwrap().is_some());
        assert_eq!(sealed(dir.path()).len(), 2);
        assert!(!marks.join(".probe").exists() && left(dir.path()).is_empty());
    }

    #[test]
    fn reads_back_what_was_sealed_in_an_hour() {
        let dir = TempDir::new("hour");
        let mut files = open(dir.path());
        for t in [H0_MS - 1, H0_MS, H0_MS + 5, H0_MS + HOUR_MS] {
            files.append(&price(t, "1")).unwrap();
            files.seal().unwrap();
        }
        let mut seen = Vec::new();
        let each = |line: &Line| seen.push(line.t);
        files.sealed_in_hour(H0_MS + 9, each).unwrap();
        assert_eq!(seen, [H0_MS, H0_MS + 5]);
        fs::write(files.marks.join("20261115T18x.jsonl.gz"), "not gzip").unwrap();
        assert!(files.sealed_in_hour(H0_MS, |_| ()).is_err());
    }

    #[test]
    fn knows_if_it_has_recorded_in_another_hour() {
        // Lo contrario calla una hora mala: solo dice que sí si no hay nada de otra.
        let dir = TempDir::new("first");
        let mut files = open(dir.path());
        assert!(files.only_this_hour(H0_MS));
        files.append(&price(H0_MS + 5, "1")).unwrap();
        files.seal().unwrap();
        leave(dir.path(), "20261115T185959.999Z.7.jsonl", "");
        assert!(files.only_this_hour(H0_MS + 9));
        // Ni la anterior ni la siguiente, con lo de esta delante.
        assert!(!files.only_this_hour(H0_MS - 1) && !files.only_this_hour(H0_MS + HOUR_MS));
        // Basta uno, también sin sellar, y también si es de después.
        for name in [
            "20261115T175959.999Z.7.jsonl",
            "20270101T000000.000Z.7.jsonl",
        ] {
            leave(dir.path(), name, "");
            assert!(!files.only_this_hour(H0_MS), "{name}");
            fs::remove_file(files.tmp.join(name)).unwrap();
        }
        assert!(files.only_this_hour(H0_MS));
        fs::remove_dir_all(&files.marks).unwrap(); // sin poder mirar, tampoco
        assert!(!files.only_this_hour(H0_MS));
    }

    #[test]
    fn one_recorder_at_a_time_in_a_folder_that_exists() {
        let dir = TempDir::new("lock");
        let files = open(dir.path());
        assert!(matches!(Files::open(dir.path()), Err(OpenError::Busy)));
        // El de las velas va por su cuenta, y no toca esta carpeta.
        leave(dir.path(), "a.jsonl", "{\"t\":1}\n");
        drop(crate::testutil::open(dir.path()));
        assert_eq!(left(dir.path()), ["a.jsonl"]);
        drop(files);
        open(dir.path());
        let missing = Files::open(&dir.path().join("missing"));
        assert!(matches!(missing, Err(OpenError::Unusable(_))));
    }
}
