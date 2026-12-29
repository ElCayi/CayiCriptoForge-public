//! La bandeja y el estado de entrega, en la carpeta `spool` de `routes.json`.
//!
//! ```text
//! outbox/<source>/<id>.json      los sobres, uno por archivo; los escriben los productores
//! state/<source>/<id>.sent       una línea por entrega, con su hora en ms
//! state/<source>/<id>.acked      Cayi pulsó "Got it" (la hora en ms)
//! state/<source>/<id>.gaveup     no se entregará más: la hora en ms y el motivo
//! state/<source>/<id>.mailed     salió por correo (la hora en ms; con un porqué, en un resumen)
//! state/<source>/<id>.mailgaveup no saldrá por correo: la hora en ms y el motivo
//! state/email.json               lo del canal de correo (`mailer::State`)
//! state/telegram-offset          el siguiente `update_id` que se pide a Telegram y la hora (ms)
//!                                de la última actualización recibida
//! state/notify.lock              un repartidor por bandeja
//! ```
//!
//! Cada marca es un archivo propio, escrito al momento. `state/` es solo del repartidor: él
//! borra las marcas de un sobre que ya no está (`prune_marks`); los productores no lo tocan.
//! El contrato del sobre, en el README ("El sobre").

use std::collections::HashSet;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::Value;

use crate::routes::valid_id;

/// Lo más que se lee de un sobre: un aviso cabe de sobra.
const MAX_ENVELOPE: u64 = 1 << 20;
/// Lo que admite un mensaje de Telegram, en unidades UTF-16 (como cuenta Telegram).
pub const MAX_TEXT: usize = 4096;
/// Lo más largo que puede ser un `group`.
const MAX_GROUP: usize = 128;
/// Las marcas que escribe el repartidor, por su extensión.
const MARKS: [&str; 6] = [
    "sent",
    "acked",
    "gaveup",
    "sent.tmp",
    "mailed",
    "mailgaveup",
];

/// Lo que el repartidor necesita de un sobre; el resto de `data` no le importa.
#[derive(Debug, Clone, PartialEq)]
pub struct Envelope {
    pub id: String,
    pub urgent: bool,
    pub text: String,
    /// `data.muted` es un texto (`recovered`, `once`…): no se entrega nunca.
    pub muted: bool,
    /// La hora del hecho, en ms; sin ella, la edad sale del mtime.
    pub ts: Option<u64>,
    /// De qué es (para una alarma, su `alarm_sha256`): de varios urgentes pendientes del mismo
    /// grupo, solo suena el más reciente.
    pub group: Option<String>,
    /// Los campos opcionales mal formados que se ignoraron, con el porqué (se dicen una vez).
    pub ignored: Vec<String>,
}

/// Por qué no se pudo leer un sobre.
#[derive(Debug, PartialEq)]
pub enum ReadError {
    /// No cumple el contrato: no cambiará (el productor nunca reescribe un sobre).
    Bad(String),
    /// Lleva algo con forma de dirección de wallet (`0x` y 40 hex): nunca sale (Priv-1). Trae
    /// solo sus 6 primeros caracteres.
    Address(String),
    /// El disco o los permisos: puede pasar, y se vuelve a intentar.
    Io(String),
    /// Ya no está: lo podó su productor.
    Gone,
}

/// Lo apuntado de un sobre en `state/`.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Marks {
    /// La hora (ms) de cada entrega, de la primera a la última.
    pub sends: Vec<u64>,
    pub acked: bool,
    pub gaveup: bool,
}

impl Marks {
    /// Junta lo de `other` con esto: entregas sin repetir y en orden, y cualquier marca.
    pub fn merge(&mut self, other: &Marks) {
        self.sends.extend_from_slice(&other.sends);
        self.sends.sort_unstable();
        self.sends.dedup();
        self.acked |= other.acked;
        self.gaveup |= other.gaveup;
    }
}

/// Lo que hay en `outbox/<source>/`.
#[derive(Debug, Default, PartialEq)]
pub struct Listing {
    /// Los sobres que aún no se conocían, con su mtime (ms), del más viejo al más nuevo.
    pub new: Vec<(String, u64)>,
    /// Los que ya se conocían y siguen ahí (sin mirar su mtime).
    pub known: Vec<String>,
    /// Lo que no es un sobre: otro nombre, o algo que no es un archivo normal.
    pub odd: Vec<String>,
    /// La carpeta no está: no se sabe qué sobres hay, así que no se olvida nada.
    pub missing: bool,
}

/// Dónde iba la lectura de `getUpdates`.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Offset {
    /// El siguiente `update_id` que se pide.
    pub next: i64,
    /// La hora (ms) de la última actualización recibida; `None` si no se apuntó.
    pub last_update_ms: Option<u64>,
}

/// Las rutas de la bandeja de un repartidor.
#[derive(Debug, Clone)]
pub struct Spool {
    root: PathBuf,
}

impl Spool {
    pub fn new(root: &Path) -> Self {
        Spool {
            root: root.to_path_buf(),
        }
    }

    pub fn outbox(&self, source: &str) -> PathBuf {
        self.root.join("outbox").join(source)
    }

    pub fn envelope(&self, source: &str, id: &str) -> PathBuf {
        self.outbox(source).join(format!("{id}.json"))
    }

    pub fn state(&self) -> PathBuf {
        self.root.join("state")
    }

    fn marks_dir(&self, source: &str) -> PathBuf {
        self.state().join(source)
    }

    fn mark(&self, source: &str, id: &str, kind: &str) -> PathBuf {
        self.marks_dir(source).join(format!("{id}.{kind}"))
    }

    /// Lista `outbox/<source>/`: los sobres nuevos (por mtime), los de `known` que siguen y lo
    /// que no es un sobre. De los conocidos no se mira el mtime: no hace falta.
    ///
    /// Una carpeta que no existe no tiene sobres (aún no ha escrito nadie, o se está
    /// restaurando): sale `missing`.
    pub fn list(&self, source: &str, known: &HashSet<String>) -> io::Result<Listing> {
        let entries = match fs::read_dir(self.outbox(source)) {
            Ok(entries) => entries,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Ok(Listing {
                    missing: true,
                    ..Listing::default()
                });
            }
            Err(e) => return Err(e),
        };
        let mut listing = Listing::default();
        for entry in entries {
            let entry = entry?;
            let name = entry.file_name().to_string_lossy().into_owned();
            let id = name.strip_suffix(".json").filter(|id| valid_id(id));
            // file_type no sigue enlaces: un symlink o un FIFO no es un sobre.
            let regular = entry.file_type().is_ok_and(|t| t.is_file());
            let Some(id) = id.filter(|_| regular) else {
                listing.odd.push(name);
                continue;
            };
            if known.contains(id) {
                listing.known.push(id.to_string());
                continue;
            }
            let mtime = entry
                .metadata()
                .and_then(|m| m.modified())
                .map_or(0, |t| ms(t.duration_since(UNIX_EPOCH).unwrap_or_default()));
            listing.new.push((id.to_string(), mtime));
        }
        listing.new.sort_by(|a, b| (a.1, &a.0).cmp(&(b.1, &b.0)));
        Ok(listing)
    }

    /// La hora de cambio de `outbox/<source>/`, que se mueve con cada sobre nuevo; `None` si no
    /// está.
    pub fn outbox_changed(&self, source: &str) -> io::Result<Option<SystemTime>> {
        match fs::metadata(self.outbox(source)) {
            Ok(meta) => meta.modified().map(Some),
            Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(e) => Err(e),
        }
    }

    /// Los sobres de `outbox/<source>/` escritos desde la hora `from` (ms), con su mtime. No guarda
    /// nada de los demás: con 90 días de bandeja, casi todos.
    pub fn recent(&self, source: &str, from: u64) -> io::Result<Vec<(String, u64)>> {
        let mut found = Vec::new();
        for entry in fs::read_dir(self.outbox(source))? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_string_lossy();
            let Some(id) = name.strip_suffix(".json").filter(|id| valid_id(id)) else {
                continue;
            };
            // Podado mientras se lista, o de lectura imposible: lo dice quien lo lea.
            let Ok(meta) = entry.metadata() else {
                continue;
            };
            let written = meta.modified()?.duration_since(UNIX_EPOCH);
            let mtime = ms(written.unwrap_or_default());
            if meta.is_file() && mtime >= from {
                found.push((id.to_string(), mtime));
            }
        }
        Ok(found)
    }

    /// Lee y comprueba un sobre (el contrato, en el README: "El sobre"). Un texto que no cabe en
    /// un mensaje se corta.
    pub fn read(&self, source: &str, id: &str) -> Result<Envelope, ReadError> {
        parse(&self.bytes(source, id)?, source, id).map(|(envelope, _)| envelope)
    }

    /// Lo mismo, con su JSON: lo que mira el canal de correo (`text_pub`).
    pub fn read_whole(&self, source: &str, id: &str) -> Result<(Envelope, Value), ReadError> {
        parse(&self.bytes(source, id)?, source, id)
    }

    fn bytes(&self, source: &str, id: &str) -> Result<Vec<u8>, ReadError> {
        let path = self.envelope(source, id);
        let failed = |e: io::Error| match e.kind() {
            io::ErrorKind::NotFound => ReadError::Gone,
            _ => ReadError::Io(e.to_string()),
        };
        // Antes de abrir: abrir un FIFO colgaría el proceso, y un symlink llevaría a otro sitio.
        if !fs::symlink_metadata(&path).map_err(failed)?.is_file() {
            return Err(ReadError::Bad("not a regular file".into()));
        }
        let file = File::open(&path).map_err(failed)?;
        if !file.metadata().map_err(failed)?.is_file() {
            return Err(ReadError::Bad("not a regular file".into()));
        }
        let mut bytes = Vec::new();
        file.take(MAX_ENVELOPE + 1)
            .read_to_end(&mut bytes)
            .map_err(failed)?;
        Ok(bytes)
    }

    /// Lee lo apuntado de un sobre. Una línea de `.sent` sin su salto (una escritura cortada) o
    /// ilegible no cuenta; un `.sent` sin ninguna buena cuenta como una entrega a la hora de su
    /// mtime.
    pub fn marks(&self, source: &str, id: &str) -> io::Result<Marks> {
        let sent = self.mark(source, id, "sent");
        let sends = match fs::read_to_string(&sent) {
            Ok(text) => {
                let whole = text.rfind('\n').map_or("", |end| &text[..end]);
                let mut sends: Vec<u64> = whole.lines().filter_map(|l| l.parse().ok()).collect();
                if sends.is_empty() {
                    sends.push(mtime_ms(&sent)?);
                }
                sends.sort_unstable();
                sends
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => Vec::new(),
            Err(e) => return Err(e),
        };
        Ok(Marks {
            sends,
            acked: exists(&self.mark(source, id, "acked"))?,
            gaveup: exists(&self.mark(source, id, "gaveup"))?,
        })
    }

    /// Escribe `.sent` con todas las entregas, de forma atómica: nunca queda una línea a medias.
    pub fn save_sends(&self, source: &str, id: &str, sends: &[u64]) -> io::Result<()> {
        let dir = self.marks_dir(source);
        fs::create_dir_all(&dir)?;
        let text: String = sends.iter().map(|t| format!("{t}\n")).collect();
        replace(
            &self.mark(source, id, "sent.tmp"),
            &self.mark(source, id, "sent"),
            &text,
        )?;
        sync_dir(&dir)
    }

    /// Crea la marca `kind` (`acked` o `gaveup`) con la hora y, si lo hay, el motivo; si ya
    /// estaba, no la toca.
    pub fn set(
        &self,
        source: &str,
        id: &str,
        kind: &str,
        now_ms: u64,
        why: &str,
    ) -> io::Result<()> {
        let path = self.mark(source, id, kind);
        let dir = self.marks_dir(source);
        fs::create_dir_all(&dir)?;
        let mut file = match OpenOptions::new().write(true).create_new(true).open(&path) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => return Ok(()),
            Err(e) => return Err(e),
        };
        let line = if why.is_empty() {
            format!("{now_ms}\n")
        } else {
            format!("{now_ms} {why}\n")
        };
        let written = file
            .write_all(line.as_bytes())
            .and_then(|()| file.sync_all());
        if let Err(e) = written {
            // Una marca vacía o cortada valdría igual al leerla: mejor que no esté.
            let _ = fs::remove_file(&path);
            return Err(e);
        }
        sync_dir(&dir)
    }

    /// Comprueba que se puede escribir en `state/<source>/` (la crea si no está).
    pub fn writable(&self, source: &str) -> io::Result<()> {
        let dir = self.marks_dir(source);
        fs::create_dir_all(&dir)?;
        probe(&dir)
    }

    /// Lo mismo, sin crear nada que se quede: si `state/<source>/` no está, mira `state/` (o
    /// la bandeja), donde `run` la creará. Dice qué carpeta miró. Así `check`, lanzado con otro
    /// usuario, no deja una carpeta a su nombre que impida arrancar al repartidor.
    pub fn writable_now(&self, source: &str) -> io::Result<PathBuf> {
        let own = self.marks_dir(source);
        if fs::symlink_metadata(&own).is_ok_and(|m| !m.is_dir()) {
            return Err(io::Error::other("it is there, but not a folder"));
        }
        let dir = [own, self.state(), self.root.clone()]
            .into_iter()
            .find(|d| d.is_dir())
            .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "the spool is not there"))?;
        probe(&dir)?;
        Ok(dir)
    }

    /// Borra las marcas de `state/<source>/` cuyo sobre ya no está en la bandeja (lo podó su
    /// productor). Lo que no tiene nombre de marca se deja. Devuelve cuántas borró.
    ///
    /// Sin la carpeta de la bandeja no se borra nada: no hay sobres que mirar, no que se hayan
    /// ido (una copia de `state/` restaurada antes que la bandeja, un montaje que falta).
    pub fn prune_marks(&self, source: &str) -> io::Result<usize> {
        match fs::metadata(self.outbox(source)) {
            Ok(meta) if meta.is_dir() => {}
            Ok(_) => return Err(io::Error::other("the outbox is not a folder")),
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(0),
            Err(e) => return Err(e),
        }
        let entries = match fs::read_dir(self.marks_dir(source)) {
            Ok(entries) => entries,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(0),
            Err(e) => return Err(e),
        };
        let mut gone = 0;
        for entry in entries {
            let entry = entry?;
            let name = entry.file_name().to_string_lossy().into_owned();
            let Some((id, kind)) = name.split_once('.') else {
                continue;
            };
            if !valid_id(id) || !MARKS.contains(&kind) {
                continue;
            }
            match fs::symlink_metadata(self.envelope(source, id)) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => {
                    fs::remove_file(entry.path())?;
                    gone += 1;
                }
                Err(e) => return Err(e),
                Ok(_) => {}
            }
        }
        Ok(gone)
    }

    /// Lee el offset de `getUpdates`; `None` si no hay o no se entiende (se pide sin él:
    /// Telegram da lo pendiente, y las marcas impiden contar dos veces una pulsación).
    pub fn offset(&self) -> Option<Offset> {
        let text = fs::read_to_string(self.state().join("telegram-offset")).ok()?;
        let mut words = text.split_whitespace();
        let next = words.next()?.parse().ok().filter(|o: &i64| *o >= 0)?;
        let last_update_ms = words.next().and_then(|w| w.parse().ok());
        Some(Offset {
            next,
            last_update_ms,
        })
    }

    /// Guarda el offset de `getUpdates` y la hora de la última actualización, de forma atómica.
    pub fn save_offset(&self, offset: Offset) -> io::Result<()> {
        let dir = self.state();
        fs::create_dir_all(&dir)?;
        let text = match offset.last_update_ms {
            Some(last) => format!("{} {last}\n", offset.next),
            None => format!("{}\n", offset.next),
        };
        replace(
            &dir.join("telegram-offset.tmp"),
            &dir.join("telegram-offset"),
            &text,
        )?;
        sync_dir(&dir)
    }

    /// Dice si un sobre tiene la marca `kind`.
    pub fn has(&self, source: &str, id: &str, kind: &str) -> io::Result<bool> {
        exists(&self.mark(source, id, kind))
    }

    /// Lee `state/email.json`; `None` si no está o no se entiende.
    pub fn email_state(&self) -> Option<Value> {
        let bytes = fs::read(self.state().join("email.json")).ok()?;
        serde_json::from_slice(&bytes).ok()
    }

    /// Guarda `state/email.json`, de forma atómica.
    pub fn save_email_state(&self, state: &Value) -> io::Result<()> {
        let dir = self.state();
        fs::create_dir_all(&dir)?;
        let text = format!("{state}\n");
        replace(&dir.join("email.json.tmp"), &dir.join("email.json"), &text)?;
        sync_dir(&dir)
    }

    /// Toma el candado de la bandeja; falla si otro repartidor ya la tiene.
    pub fn lock(&self) -> Result<File, String> {
        let dir = self.state();
        fs::create_dir_all(&dir).map_err(|e| format!("cannot create {}: {e}", dir.display()))?;
        let path = dir.join("notify.lock");
        let file =
            File::create(&path).map_err(|e| format!("cannot open {}: {e}", path.display()))?;
        file.try_lock()
            .map_err(|_| format!("another cayi-notify holds {}", path.display()))?;
        Ok(file)
    }
}

/// Lee un sobre: que no lleve nada con forma de dirección (Priv-1) y que cumpla el contrato. Lo
/// devuelve también entero.
fn parse(bytes: &[u8], source: &str, id: &str) -> Result<(Envelope, Value), ReadError> {
    if bytes.len() as u64 > MAX_ENVELOPE {
        return Err(ReadError::Bad(format!("larger than {MAX_ENVELOPE} bytes")));
    }
    let v: Value =
        serde_json::from_slice(bytes).map_err(|e| ReadError::Bad(format!("not JSON: {e}")))?;
    if let Some(start) = address_in(&v) {
        return Err(ReadError::Address(start));
    }
    let envelope = contract(&v, source, id).map_err(ReadError::Bad)?;
    Ok((envelope, v))
}

/// Busca en todo el sobre (claves y textos, a cualquier profundidad) algo con forma de dirección
/// de wallet: `0x` y 40 hex, sin otro hex pegado detrás. Devuelve sus 6 primeros caracteres.
///
/// Un recorrido a mano, sin crate de regex. Un hash de 64 hex con `0x` no es una dirección, y
/// un id o un sha256 sin `0x`, tampoco.
pub fn address_in(v: &Value) -> Option<String> {
    let seen = |s: &str| {
        // También con sus saltos de línea: sin ellos, lo que empiece la siguiente se pegaría detrás.
        let lines: String = s.chars().filter(|c| !invisible(*c)).collect();
        address_in_text(s)
            .or_else(|| address_in_text(&only_visible(s)))
            .or_else(|| address_in_text(&lines))
    };
    match v {
        Value::String(s) => seen(s),
        Value::Array(items) => items.iter().find_map(address_in),
        Value::Object(map) => map
            .iter()
            .find_map(|(k, v)| seen(k).or_else(|| address_in(v))),
        _ => None,
    }
}

/// Un texto sin lo que no se ve: una dirección con algo invisible en medio se lee entera en Telegram,
/// que recibe el texto tal cual, y en el correo, que se lo quita.
fn only_visible(text: &str) -> String {
    let seen = |c: &char| !c.is_control() && !invisible(*c);
    text.chars().filter(seen).collect()
}

/// Los caracteres de formato de Unicode (categoría Cf) y los demás que no pintan nada: rellenos,
/// selectores de variante y etiquetas.
pub fn invisible(c: char) -> bool {
    matches!(c,
        '\u{ad}' | '\u{34f}' | '\u{600}'..='\u{605}' | '\u{61c}' | '\u{6dd}' | '\u{70f}'
        | '\u{890}'..='\u{891}' | '\u{8e2}' | '\u{115f}'..='\u{1160}' | '\u{17b4}'..='\u{17b5}'
        | '\u{180b}'..='\u{180f}' | '\u{200b}'..='\u{200f}' | '\u{202a}'..='\u{202e}'
        | '\u{2060}'..='\u{206f}' | '\u{2800}' | '\u{3164}' | '\u{fe00}'..='\u{fe0f}' | '\u{feff}'
        | '\u{ffa0}' | '\u{fff0}'..='\u{fffb}' | '\u{110bd}' | '\u{110cd}'
        | '\u{13430}'..='\u{1345f}' | '\u{1bca0}'..='\u{1bca3}' | '\u{1d173}'..='\u{1d17a}'
        | '\u{e0000}'..='\u{e0fff}')
}

fn address_in_text(text: &str) -> Option<String> {
    let b = text.as_bytes();
    let hex = |i: usize| b.get(i).is_some_and(u8::is_ascii_hexdigit);
    (0..b.len()).find_map(|i| {
        let shaped = b[i] == b'0'
            && b.get(i + 1).is_some_and(|x| x.eq_ignore_ascii_case(&b'x'))
            && (i + 2..i + 42).all(hex)
            && !hex(i + 42);
        // Todo ASCII hasta ahí: el corte cae en un límite de carácter.
        shaped.then(|| text[i..i + 6].to_string())
    })
}

/// Comprueba el contrato de un sobre: `{v: 1, id, source, urgent, text, data}`, con el id y el
/// `source` de su nombre y su carpeta, y `data.muted`, si está, un texto no vacío. Un `ts` o un
/// `group` mal formados se ignoran (y se dice): por un opcional no se pierde un aviso.
fn contract(v: &Value, source: &str, id: &str) -> Result<Envelope, String> {
    if v.get("v").and_then(Value::as_u64) != Some(1) {
        return Err("\"v\" is not 1".into());
    }
    if v.get("id").and_then(Value::as_str) != Some(id) {
        return Err("\"id\" is not its file name".into());
    }
    if v.get("source").and_then(Value::as_str) != Some(source) {
        return Err("\"source\" is not its folder".into());
    }
    let urgent = v
        .get("urgent")
        .and_then(Value::as_bool)
        .ok_or("\"urgent\" is not a bool")?;
    let text = v
        .get("text")
        .and_then(Value::as_str)
        .ok_or("\"text\" is not a string")?;
    if text.trim().is_empty() {
        return Err("\"text\" is empty".into());
    }
    let data = v
        .get("data")
        .and_then(Value::as_object)
        .ok_or("\"data\" is not an object")?;
    // Solo un motivo dice "no lo entregues": un `false` o un "" serían un error del productor, y
    // tomarlos por silencio callaría un aviso sin que nadie lo sepa.
    let muted = match data.get("muted") {
        None | Some(Value::Null) => false,
        Some(Value::String(why)) if !why.is_empty() => true,
        Some(_) => return Err("\"data.muted\" is not a non-empty string".into()),
    };
    let mut ignored = Vec::new();
    let ts = match v.get("ts") {
        None | Some(Value::Null) => None,
        Some(ts) => ts.as_u64().or_else(|| {
            ignored.push("\"ts\" is not a time in ms: its age comes from its mtime".into());
            None
        }),
    };
    let group = match v.get("group") {
        None | Some(Value::Null) => None,
        Some(Value::String(g)) if (1..=MAX_GROUP).contains(&g.len()) => Some(g.clone()),
        Some(_) => {
            ignored.push(format!(
                "\"group\" is not a text of 1 to {MAX_GROUP} bytes: it goes on its own"
            ));
            None
        }
    };
    Ok(Envelope {
        id: id.to_string(),
        urgent,
        text: clip(text),
        muted,
        ts,
        group,
        ignored,
    })
}

/// Corta `text` a `MAX_TEXT` unidades UTF-16 (un emoji son dos), con "…" al final si no cabía.
pub fn clip(text: &str) -> String {
    if text.encode_utf16().count() <= MAX_TEXT {
        return text.to_string();
    }
    let mut out = String::new();
    let mut units = 0;
    for c in text.chars() {
        units += c.len_utf16();
        if units > MAX_TEXT - 1 {
            break;
        }
        out.push(c);
    }
    out.push('…');
    out
}

/// Crea y borra un archivo en `dir`, con fsync: dice si se puede escribir ahí.
fn probe(dir: &Path) -> io::Result<()> {
    let probe = dir.join(format!(".probe.{}", std::process::id()));
    let written = File::create(&probe).and_then(|mut f| {
        f.write_all(b"probe\n")?;
        f.sync_all()
    });
    let _ = fs::remove_file(&probe);
    written
}

fn exists(path: &Path) -> io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e),
    }
}

/// Escribe `text` en `tmp` con fsync y lo lleva a `path` con un rename.
fn replace(tmp: &Path, path: &Path, text: &str) -> io::Result<()> {
    let mut file = File::create(tmp)?;
    file.write_all(text.as_bytes())?;
    file.sync_all()?;
    fs::rename(tmp, path)
}

fn ms(d: std::time::Duration) -> u64 {
    u64::try_from(d.as_millis()).unwrap_or(u64::MAX)
}

fn mtime_ms(path: &Path) -> io::Result<u64> {
    let since = fs::metadata(path)?
        .modified()?
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    Ok(ms(since))
}

fn sync_dir(dir: &Path) -> io::Result<()> {
    File::open(dir)?.sync_all()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::TempDir;

    fn put(spool: &Spool, source: &str, name: &str, text: &str) {
        fs::create_dir_all(spool.outbox(source)).unwrap();
        fs::write(spool.outbox(source).join(name), text).unwrap();
    }

    fn bad(spool: &Spool) -> String {
        match spool.read("alarms", "ab12") {
            Err(ReadError::Bad(why)) => why,
            other => panic!("expected a bad envelope, got {other:?}"),
        }
    }

    #[test]
    fn an_envelope_is_read_with_what_matters() {
        let dir = TempDir::new("read");
        let spool = Spool::new(dir.path());
        let env = r#"{"v":1,"id":"ab12","source":"alarms","urgent":true,"text":"BTC · ab12","data":{"kind":"alert"}}"#;
        put(&spool, "alarms", "ab12.json", env);
        let read = spool.read("alarms", "ab12").unwrap();
        assert_eq!(
            read,
            Envelope {
                id: "ab12".into(),
                urgent: true,
                text: "BTC · ab12".into(),
                muted: false,
                ts: None,
                group: None,
                ignored: vec![],
            }
        );
        let full = env.replace("\"v\":1,", "\"v\":1,\"ts\":1765000000000,\"group\":\"g1\",");
        put(&spool, "alarms", "ab12.json", &full);
        let read = spool.read("alarms", "ab12").unwrap();
        assert_eq!(
            (read.ts, read.group.as_deref()),
            (Some(1_765_000_000_000), Some("g1"))
        );
        let muted = env.replace(
            "\"kind\":\"alert\"",
            "\"kind\":\"alert\",\"muted\":\"once\"",
        );
        put(&spool, "alarms", "ab12.json", &muted);
        assert!(spool.read("alarms", "ab12").unwrap().muted);
        let null = env.replace("\"kind\":\"alert\"", "\"kind\":\"alert\",\"muted\":null");
        put(&spool, "alarms", "ab12.json", &null);
        assert!(!spool.read("alarms", "ab12").unwrap().muted);
    }

    #[test]
    fn a_bad_envelope_says_why() {
        let dir = TempDir::new("bad");
        let spool = Spool::new(dir.path());
        let good = r#"{"v":1,"id":"ab12","source":"alarms","urgent":false,"text":"t","data":{}}"#;
        let cases = [
            (good.replace("\"v\":1", "\"v\":2"), "\"v\""),
            (
                good.replace("\"id\":\"ab12\"", "\"id\":\"cd34\""),
                "file name",
            ),
            (
                good.replace("\"source\":\"alarms\"", "\"source\":\"news\""),
                "folder",
            ),
            (
                good.replace("\"urgent\":false", "\"urgent\":\"no\""),
                "urgent",
            ),
            (good.replace("\"text\":\"t\"", "\"text\":\" \""), "empty"),
            (good.replace("\"data\":{}", "\"data\":[]"), "data"),
            // Sonda T7: solo un motivo silencia; lo demás es un sobre malo, no un silencio.
            (good.replace("{}", "{\"muted\":false}"), "muted"),
            (good.replace("{}", "{\"muted\":\"\"}"), "muted"),
            (good.replace("{}", "{\"muted\":1}"), "muted"),
            ("[".repeat(10_000), "JSON"),
            ("{".to_string(), "JSON"),
        ];
        for (text, needle) in cases {
            put(&spool, "alarms", "ab12.json", &text);
            let err = bad(&spool);
            assert!(err.contains(needle), "{err} should mention {needle}");
        }
        put(
            &spool,
            "alarms",
            "ab12.json",
            &format!("{}{}", good, " ".repeat(1 << 20)),
        );
        assert!(bad(&spool).contains("larger"));
    }

    #[test]
    fn a_bad_ts_or_group_is_ignored_and_said_not_the_whole_envelope() {
        // Hallazgo 10 del revisor 3, sonda U8: antes tiraban el sobre entero (un urgente perdido).
        let dir = TempDir::new("ignored");
        let spool = Spool::new(dir.path());
        let good = r#"{"v":1,"id":"ab12","source":"alarms","urgent":true,"text":"t","data":{}}"#;
        let with = |extra: &str| good.replace("\"v\":1,", &format!("\"v\":1,{extra},"));
        let long = format!("\"group\":\"{}\"", "g".repeat(MAX_GROUP + 1));
        for (extra, ts, field) in [
            ("\"ts\":-1", None, "ts"),
            ("\"ts\":1.5", None, "ts"),
            ("\"ts\":\"now\"", None, "ts"),
            ("\"ts\":7,\"group\":\"\"", Some(7), "group"),
            ("\"group\":7", None, "group"),
            (long.as_str(), None, "group"),
        ] {
            put(&spool, "alarms", "ab12.json", &with(extra));
            let read = spool.read("alarms", "ab12").unwrap();
            assert_eq!((read.ts, read.group.as_deref()), (ts, None), "{extra}");
            assert_eq!(read.ignored.len(), 1, "{extra}");
            assert!(
                read.ignored[0].starts_with(&format!("\"{field}\"")),
                "{extra}"
            );
        }
    }

    #[test]
    fn something_shaped_like_a_wallet_address_never_goes_out() {
        // Priv-1: la dirección con la que opera el bot nunca sale de su máquina.
        let dir = TempDir::new("address");
        let spool = Spool::new(dir.path());
        let addr = "0xab12ab12ab12ab12ab12ab12ab12ab12ab12ab12";
        let good = r#"{"v":1,"id":"ab12","source":"alarms","urgent":true,"text":"t","data":{}}"#;
        let text = |t: &str| good.replace("\"text\":\"t\"", &format!("\"text\":\"{t}\""));
        let data = |d: &str| good.replace("\"data\":{}", &format!("\"data\":{d}"));
        let leaks = [
            (text(&format!("wallet {addr}.")), "0xab12"),
            // En `data`, anidada y en mayúsculas.
            (
                data(&format!(
                    "{{\"a\":[1,{{\"b\":\"x{}\"}}]}}",
                    addr.to_uppercase()
                )),
                "0XAB12",
            ),
            // Dentro de un texto que a su vez es JSON, y en una clave.
            (
                data(&format!("{{\"raw\":\"{{\\\"w\\\":\\\"{addr}\\\"}}\"}}")),
                "0xab12",
            ),
            (data(&format!("{{\"{addr}\":1}}")), "0xab12"),
            (text(&addr.replace("0x", "0X")), "0Xab12"),
        ];
        for (envelope, start) in leaks {
            put(&spool, "alarms", "ab12.json", &envelope);
            assert_eq!(
                spool.read("alarms", "ab12"),
                Err(ReadError::Address(start.into())),
                "{envelope}"
            );
        }
        let hash = format!("0x{}", "ab".repeat(32));
        let sha = "c".repeat(64);
        let short = &addr[..41];
        for ok in [hash.as_str(), sha.as_str(), short, "0x", "id 0x12 · 7f3a"] {
            put(&spool, "alarms", "ab12.json", &text(ok));
            assert!(spool.read("alarms", "ab12").is_ok(), "{ok}");
        }
        assert_eq!(address_in_text(&format!("é{addr}")), Some("0xab12".into()));
        // Partida, y con la línea siguiente empezando por algo que también es hex.
        let split = format!("{}\\u200b{}\\nbeef", &addr[..20], &addr[20..]);
        put(&spool, "alarms", "ab12.json", &text(&split));
        assert_eq!(
            spool.read("alarms", "ab12"),
            Err(ReadError::Address("0xab12".into()))
        );
        // Segunda mirada, A: partida por algo que no se ve, en el chat se lee entera.
        for hidden in ["\\u200b", "\\u202e", "\\u0001", "\\u2060", "\\udb40\\udc41"] {
            let split = addr.replace("ab12", &format!("a{hidden}b12"));
            let split = split.replace("0x", &format!("0{hidden}x"));
            for envelope in [
                text(&split),
                data(&format!("{{\"raw\":[\"{split}\"]}}")),
                data(&format!("{{\"{split}\":1}}")),
                good.replace("\"v\":1,", &format!("\"v\":1,\"text_pub\":\"{split}\",")),
            ] {
                put(&spool, "alarms", "ab12.json", &envelope);
                assert_eq!(
                    spool.read("alarms", "ab12"),
                    Err(ReadError::Address("0xab12".into())),
                    "{envelope}"
                );
            }
        }
    }

    #[test]
    fn a_fifo_or_a_symlink_is_not_an_envelope_and_does_not_hang() {
        let dir = TempDir::new("fifo");
        let spool = Spool::new(dir.path());
        let good = r#"{"v":1,"id":"ab12","source":"alarms","urgent":false,"text":"t","data":{}}"#;
        put(&spool, "alarms", "target", good);
        std::os::unix::fs::symlink(
            spool.outbox("alarms").join("target"),
            spool.outbox("alarms").join("ab12.json"),
        )
        .unwrap();
        assert_eq!(bad(&spool), "not a regular file");
        let made = std::process::Command::new("mkfifo")
            .arg(spool.outbox("alarms").join("cd34.json"))
            .status()
            .unwrap();
        assert!(made.success());
        // Sonda T5: abrir el FIFO colgaría el proceso; ni se intenta.
        assert_eq!(
            spool.read("alarms", "cd34"),
            Err(ReadError::Bad("not a regular file".into()))
        );
        let listing = spool.list("alarms", &HashSet::new()).unwrap();
        assert!(listing.new.is_empty());
        let mut odd = listing.odd;
        odd.sort();
        assert_eq!(odd, ["ab12.json", "cd34.json", "target"]);
    }

    #[test]
    fn a_missing_envelope_is_gone_not_bad() {
        let dir = TempDir::new("gone");
        let spool = Spool::new(dir.path());
        assert_eq!(spool.read("alarms", "ab12"), Err(ReadError::Gone));
    }

    #[test]
    fn a_long_text_is_clipped_to_what_telegram_takes() {
        let long = "é".repeat(MAX_TEXT + 10);
        let clipped = clip(&long);
        assert_eq!(clipped.chars().count(), MAX_TEXT);
        assert!(clipped.ends_with('…'));
        assert_eq!(clip("short"), "short");
        // Telegram cuenta en UTF-16: 3000 emojis son 6000 unidades, no 3000.
        let emojis = clip(&"🔔".repeat(3000));
        assert_eq!(emojis.encode_utf16().count(), MAX_TEXT - 1);
        assert!(emojis.ends_with('…'));
    }

    #[test]
    fn the_list_skips_what_is_not_an_envelope_and_does_not_look_at_what_is_known() {
        let dir = TempDir::new("list");
        let spool = Spool::new(dir.path());
        assert_eq!(
            spool.list("alarms", &HashSet::new()).unwrap(),
            Listing {
                missing: true,
                ..Listing::default()
            }
        );
        for name in [
            "a1.json",
            "b2.json",
            "c3.json.tmp",
            "..json",
            "d 4.json",
            "e5",
        ] {
            put(&spool, "alarms", name, "{}");
        }
        let known = HashSet::from(["b2".to_string()]);
        let listing = spool.list("alarms", &known).unwrap();
        assert_eq!(
            listing
                .new
                .iter()
                .map(|(id, _)| id.as_str())
                .collect::<Vec<_>>(),
            ["a1"]
        );
        assert_eq!(listing.known, ["b2"]);
        assert_eq!(listing.odd.len(), 4);
    }

    #[test]
    fn marks_are_own_files_written_when_they_happen() {
        let dir = TempDir::new("marks");
        let spool = Spool::new(dir.path());
        assert_eq!(spool.marks("alarms", "a1").unwrap(), Marks::default());
        spool.save_sends("alarms", "a1", &[1_000]).unwrap();
        spool.save_sends("alarms", "a1", &[1_000, 121_000]).unwrap();
        spool.set("alarms", "a1", "acked", 130_000, "").unwrap();
        spool.set("alarms", "a1", "acked", 999_000, "").unwrap(); // ya estaba: no se toca
        spool
            .set(
                "alarms",
                "a1",
                "gaveup",
                140_000,
                "Telegram error 400: chat not found",
            )
            .unwrap();
        let marks = spool.marks("alarms", "a1").unwrap();
        assert_eq!(
            marks,
            Marks {
                sends: vec![1_000, 121_000],
                acked: true,
                gaveup: true
            }
        );
        let state = dir.path().join("state/alarms");
        assert_eq!(
            fs::read_to_string(state.join("a1.acked")).unwrap(),
            "130000\n"
        );
        assert_eq!(
            fs::read_to_string(state.join("a1.gaveup")).unwrap(),
            "140000 Telegram error 400: chat not found\n"
        );
        assert!(!state.join("a1.sent.tmp").exists());
        // Una escritura cortada a medias (de una versión que añadía líneas) no cuenta.
        fs::write(state.join("a1.sent"), "1000\n12").unwrap();
        assert_eq!(spool.marks("alarms", "a1").unwrap().sends, vec![1_000]);
        fs::write(state.join("a1.sent"), "garbage").unwrap();
        assert_eq!(spool.marks("alarms", "a1").unwrap().sends.len(), 1);
    }

    #[test]
    fn the_offset_keeps_when_the_last_update_came_and_garbage_starts_over() {
        let dir = TempDir::new("offset");
        let spool = Spool::new(dir.path());
        assert_eq!(spool.offset(), None);
        let offset = Offset {
            next: 42,
            last_update_ms: Some(7),
        };
        spool.save_offset(offset).unwrap();
        assert_eq!(spool.offset(), Some(offset));
        fs::write(dir.path().join("state/telegram-offset"), "42\n").unwrap();
        assert_eq!(
            spool.offset(),
            Some(Offset {
                next: 42,
                last_update_ms: None
            })
        );
        fs::write(dir.path().join("state/telegram-offset"), "x").unwrap();
        assert_eq!(spool.offset(), None);
    }

    #[test]
    fn marks_without_their_envelope_are_pruned_and_nothing_else() {
        let dir = TempDir::new("prune");
        let spool = Spool::new(dir.path());
        put(&spool, "alarms", "a1.json", "{}");
        for name in [
            "a1.sent",
            "a1.acked",
            "b2.sent",
            "b2.gaveup",
            "b2.sent.tmp",
            "notes",
            "c3.x",
        ] {
            fs::create_dir_all(dir.path().join("state/alarms")).unwrap();
            fs::write(dir.path().join("state/alarms").join(name), "1\n").unwrap();
        }
        spool
            .save_offset(Offset {
                next: 1,
                last_update_ms: None,
            })
            .unwrap();
        let _lock = spool.lock().unwrap();
        assert_eq!(spool.prune_marks("alarms").unwrap(), 3);
        let mut left: Vec<String> = fs::read_dir(dir.path().join("state/alarms"))
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        left.sort();
        assert_eq!(left, ["a1.acked", "a1.sent", "c3.x", "notes"]);
        assert!(dir.path().join("state/telegram-offset").exists());
        assert!(dir.path().join("state/notify.lock").exists());
        assert_eq!(spool.prune_marks("news").unwrap(), 0);
    }

    #[test]
    fn without_the_outbox_folder_no_mark_is_pruned() {
        // Menor 7 del revisor 3, sonda PA: `state/` restaurado antes que la bandeja.
        let dir = TempDir::new("prune-missing");
        let spool = Spool::new(dir.path());
        spool.save_sends("alarms", "a1", &[1_000]).unwrap();
        spool.set("alarms", "a1", "acked", 2_000, "").unwrap();
        assert_eq!(spool.prune_marks("alarms").unwrap(), 0);
        assert!(spool.marks("alarms", "a1").unwrap().acked);
        let listing = spool.list("alarms", &HashSet::new()).unwrap();
        assert!(listing.missing && listing.new.is_empty());
        // Con la carpeta, ya sí: el sobre no está.
        fs::create_dir_all(spool.outbox("alarms")).unwrap();
        assert!(!spool.list("alarms", &HashSet::new()).unwrap().missing);
        assert_eq!(spool.prune_marks("alarms").unwrap(), 2);
    }

    #[test]
    fn writable_now_creates_nothing_that_stays() {
        // Menor 14 del revisor 3: `check` con otro usuario dejaba `state/<source>/` a su nombre.
        let dir = TempDir::new("writable-now");
        let spool = Spool::new(dir.path());
        assert_eq!(spool.writable_now("alarms").unwrap(), dir.path());
        fs::create_dir_all(spool.state()).unwrap();
        assert_eq!(spool.writable_now("alarms").unwrap(), spool.state());
        assert_eq!(fs::read_dir(spool.state()).unwrap().count(), 0);
        let missing = Spool::new(&dir.path().join("nope"));
        assert!(missing.writable_now("alarms").is_err());
    }

    #[test]
    fn writable_says_when_state_cannot_be_written() {
        let dir = TempDir::new("writable");
        let spool = Spool::new(dir.path());
        spool.writable("alarms").unwrap();
        assert_eq!(
            fs::read_dir(dir.path().join("state/alarms"))
                .unwrap()
                .count(),
            0
        );
        // Un archivo donde iría la carpeta: falla también para root.
        fs::write(dir.path().join("state/news"), "").unwrap();
        assert!(spool.writable("news").is_err());
    }

    #[test]
    fn only_one_notifier_per_spool() {
        let dir = TempDir::new("lock");
        let spool = Spool::new(dir.path());
        let held = spool.lock().unwrap();
        assert!(spool.lock().unwrap_err().contains("another"));
        drop(held);
        assert!(spool.lock().is_ok());
    }
}
