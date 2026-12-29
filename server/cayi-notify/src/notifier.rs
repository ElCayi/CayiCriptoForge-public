//! El repartidor: cada ciclo mira la bandeja, entrega lo nuevo, repite los urgentes que nadie ha
//! confirmado y lee los "Got it". No sabe nada de alarmas: solo de sobres, rutas y marcas.
//!
//! Al menos una vez: la marca se escribe después de entregar, así que si el proceso muere entre
//! las dos el sobre se entrega otra vez (su texto ya lleva el id corto). Un sobre solo queda
//! hecho cuando Telegram contesta `ok: true`.
//!
//! Cuando algo falla:
//! - Un fallo del camino (el script falla o tarda, la respuesta no es JSON, un 5xx) es de todos:
//!   una sola espera, que vuelve a cero en cuanto cualquier llamada a Telegram va bien (el
//!   `getUpdates` de cada ciclo con algo pendiente sirve de sonda).
//! - Un "no" de Telegram a un mensaje (un 4xx que no es 429) es de ese sobre: se reintenta con
//!   espera durante 30 min y luego se abandona, con el motivo dentro de `.gaveup`. Un "no" al bot
//!   o al chat (el token, el bot fuera del grupo, el chat que cambió de id) no abandona nada: lo
//!   de ese chat espera hasta que se arregle (R3-4 = b).
//! - Una marca que no se puede escribir vale igual en memoria y se reintenta cada ciclo: el ritmo,
//!   el tope y el "Got it" siguen funcionando.
//! - Un 429 es de todos: se espera lo que pide Telegram; si pasa de un minuto con algo
//!   pendiente, cuenta como un fallo.
//! - Mientras algo de esto pase, no hay ping: Healthchecks avisa por el otro camino.

use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::time::{Duration, Instant};

use crate::routes::{Routes, valid_id};
use crate::run::{self, TIMEOUT};
use crate::spool::{Envelope, MAX_TEXT, Marks, Offset, ReadError, Spool, clip};
use crate::telegram::{self, Reply};

/// Un urgente suena si su primer envío llega con hasta 6 h de retraso desde su `ts` (Urg-1); más
/// tarde, sale sin sonido. La misma constante que `live.URGENT_MAX_DELAY` del vivo (un test de
/// pytest lo comprueba).
pub const URGENT_MAX_DELAY: u64 = 6 * 3_600_000;
/// Un `ts` puede ir hasta 5 min por delante del reloj del servidor (que puede ir atrasado); más,
/// no se cree: un sobre no puede ser más nuevo que su archivo.
pub const TS_AHEAD_MS: u64 = 5 * 60_000;
/// La cabecera del aviso de un urgente sin confirmar que, al volver el repartidor, ya pasaba de
/// las 6 h (R3-5).
const TOO_LATE_HEADER: &str = "Not confirmed before cayi-notify stopped, and now more than 6 h \
                               late: it no longer rings.";
/// Un urgente se repite cada 2 min hasta que se confirma…
pub const REPEAT_MS: u64 = 2 * 60_000;
/// …con 15 envíos como mucho, a lo largo de 30 min; después, `.gaveup`. Un sobre que Telegram
/// rechaza se abandona también a los 30 min de su primer rechazo.
pub const MAX_SENDS: usize = 15;
pub const WINDOW_MS: u64 = 30 * 60_000;
/// Telegram admite un mensaje por segundo en cada chat (y 20 por minuto en un grupo: lo que pase
/// de ahí lo frena su 429).
pub const CHAT_GAP_MS: u64 = 1_000;
/// Sin nada pendiente, `getUpdates` cada 30 s basta: mantiene el ping y vacía la cola.
pub const IDLE_POLL_MS: u64 = 30_000;
/// Healthchecks, como mucho una vez por minuto.
pub const PING_GAP_MS: u64 = 60_000;
/// Un 429 que hace esperar más que esto con algo pendiente es un fallo: sin ping mientras dure.
const LONG_PAUSE_MS: u64 = 60_000;
/// La espera tras un fallo empieza en 2 s y se dobla hasta 5 min.
const FIRST_RETRY_MS: u64 = 2_000;
const MAX_RETRY_MS: u64 = 5 * 60_000;
/// Las marcas de un sobre que ya no está se borran al arrancar y una vez al día.
const PRUNE_EVERY_MS: u64 = 24 * 3_600_000;
/// Tras una semana sin actualizaciones, Telegram elige al azar el siguiente `update_id`: un
/// offset de más de 6 días no se usa.
const OFFSET_TRUST_MS: u64 = 6 * 24 * 3_600_000;
const UPDATES_LIMIT: u32 = 100;

/// Un sobre: su `source` y su id.
pub type Key = (String, String);

/// La hora y la espera, inyectables para los tests.
pub trait Clock {
    /// La hora de pared, en ms desde 1970: para lo que se escribe y la edad de un sobre.
    fn now_ms(&self) -> u64;
    /// Un reloj monótono, en ms: para las esperas, el ritmo de los urgentes y el ping, que así no
    /// saltan si alguien corrige la hora.
    fn mono_ms(&self) -> u64;
    fn sleep_ms(&self, ms: u64);
}

/// El reloj del sistema.
pub struct SystemClock {
    start: Instant,
}

impl SystemClock {
    pub fn new() -> Self {
        SystemClock {
            start: Instant::now(),
        }
    }
}

impl Clock for SystemClock {
    fn now_ms(&self) -> u64 {
        let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH);
        now.map_or(0, |d| u64::try_from(d.as_millis()).unwrap_or(u64::MAX))
    }

    fn mono_ms(&self) -> u64 {
        u64::try_from(self.start.elapsed().as_millis()).unwrap_or(u64::MAX)
    }

    fn sleep_ms(&self, ms: u64) {
        std::thread::sleep(Duration::from_millis(ms));
    }
}

/// Fallos seguidos: cuántos van y cuándo (reloj monótono) se puede volver a intentar.
#[derive(Debug, Clone, Copy, Default)]
pub struct Retry {
    failures: u32,
    next_ms: u64,
}

impl Retry {
    pub fn ready(&self, mono: u64) -> bool {
        mono >= self.next_ms
    }

    pub fn failed(&mut self, mono: u64) {
        self.failed_within(mono, FIRST_RETRY_MS, MAX_RETRY_MS);
    }

    /// Lo mismo, con otra espera: empieza en `first` ms y se dobla hasta `max`.
    pub fn failed_within(&mut self, mono: u64, first: u64, max: u64) {
        self.failures = self.failures.saturating_add(1);
        let wait = first.saturating_mul(1 << self.failures.min(20).saturating_sub(1));
        self.next_ms = mono.saturating_add(wait.min(max));
    }
}

/// Un urgente que suena: su primera y su última entrega, en el reloj monótono (con signo: las
/// de antes de arrancar quedan por debajo de cero), y cuántas van.
#[derive(Debug, Clone, Copy)]
struct Repeat {
    first: i64,
    last: i64,
    sends: usize,
}

impl Repeat {
    /// El ritmo de un urgente que sonaba cuando el repartidor se paró (R3-5): su ventana y su
    /// cuenta empiezan de cero, y el siguiente envío, a los 2 min del último apuntado en `.sent`
    /// (hora de pared, pasada al reloj monótono; una hora del futuro, porque el reloj se corrigió
    /// hacia atrás, cuenta como ahora).
    fn restart(sends: &[u64], now: u64, mono: u64) -> Self {
        let last = sends.last().copied().unwrap_or(now);
        let m = mono as i64;
        Repeat {
            first: m,
            last: m - now.saturating_sub(last).min(i64::MAX as u64 / 4) as i64,
            sends: 0,
        }
    }
}

/// Telegram dijo que no a un sobre: desde cuándo (monótono), la espera y su último motivo.
#[derive(Debug, Clone)]
struct Refusal {
    first: u64,
    retry: Retry,
    why: String,
    migrate_to: Option<i64>,
}

impl Refusal {
    /// El motivo, con el id nuevo del chat si Telegram lo dio (un grupo que pasó a supergrupo).
    fn reason(&self) -> String {
        match self.migrate_to {
            Some(chat) => format!(
                "{}; the chat is now {chat}: change it in routes.json",
                self.why
            ),
            None => self.why.clone(),
        }
    }
}

/// Las marcas que no se pudieron escribir: valen igual, y se reintentan cada ciclo.
#[derive(Debug, Default)]
struct Unsaved {
    sends: Vec<u64>,
    acked: Option<u64>,
    gaveup: Option<(u64, String)>,
}

impl Unsaved {
    fn marks(&self) -> Marks {
        Marks {
            sends: self.sends.clone(),
            acked: self.acked.is_some(),
            gaveup: self.gaveup.is_some(),
        }
    }
}

#[derive(Debug, Clone, Copy)]
enum Mark {
    Acked,
    GaveUp,
}

impl Mark {
    fn name(self) -> &'static str {
        match self {
            Mark::Acked => "acked",
            Mark::GaveUp => "gaveup",
        }
    }
}

/// A qué se refiere una pulsación de "Got it".
enum Target {
    Pending(String, String),
    Acked,
    GaveUp,
    Nothing,
}

/// Qué pasó con un `sendMessage`.
enum Posted {
    /// Telegram lo aceptó.
    Sent,
    /// Para luego: el camino falla, Telegram pide esperar o no quiere al bot o al chat.
    Later,
    /// Telegram dijo que no a este mensaje: el motivo y, si lo dio, el id nuevo del chat.
    Refused(String, Option<i64>),
}

/// Qué quedó de un sobre tras un ciclo.
enum Step {
    /// Hecho, o nada que hacer con él en este ciclo.
    Done,
    /// Tiene algo que mandar a este chat (ahora o luego).
    Waiting(i64),
}

/// El journal: cada línea a stderr. Un problema que dura se dice al empezar y al acabar, no en
/// cada ciclo de 2 s.
#[derive(Debug, Default)]
pub struct Journal {
    failing: HashSet<String>,
    said: HashSet<String>,
    #[cfg(test)]
    pub lines: Vec<String>,
}

impl Journal {
    pub fn say(&mut self, line: &str) {
        log(line);
        #[cfg(test)]
        self.lines.push(line.to_string());
    }

    /// Dice que `what` falla, solo si no lo estaba diciendo ya.
    pub fn fail(&mut self, what: &str, why: &str) {
        if self.failing.insert(what.to_string()) {
            self.say(&format!("{what}: {why}"));
        }
    }

    /// Dice que `what` vuelve a ir bien, si fallaba.
    pub fn ok(&mut self, what: &str) {
        if self.failing.remove(what) {
            self.say(&format!("{what}: works again"));
        }
    }

    /// Dice `line` una sola vez mientras corra el proceso.
    pub fn once(&mut self, line: &str) {
        if self.said.insert(line.to_string()) {
            self.say(line);
        }
    }
}

/// El repartidor de una bandeja.
pub struct Notifier<C: Clock> {
    routes: Routes,
    spool: Spool,
    clock: C,
    /// Los sobres que ya no se miran: entregados sin repetición, confirmados, abandonados,
    /// mudos, malos o sin ruta. Se olvidan cuando su productor los poda.
    done: HashSet<Key>,
    urgents: HashMap<Key, Repeat>,
    /// Por `(source, group)`, lo más reciente (su hora y su id) que ha salido con sonido (Urg-2).
    rang: HashMap<Key, (u64, String)>,
    refusals: HashMap<Key, Refusal>,
    unsaved: HashMap<Key, Unsaved>,
    offset: Option<Offset>,
    offset_unsaved: bool,
    /// Los fallos del camino a Telegram: una espera para todos.
    transport: Retry,
    /// Telegram pidió esperar (429), en el reloj monótono.
    paused_until: u64,
    updates_paused_until: u64,
    updates_ok: bool,
    updates_since_ping: bool,
    updates_limit: u32,
    last_poll: Option<u64>,
    last_send: HashMap<i64, u64>,
    /// Los chats cuyo último `sendMessage` falló.
    failing_chats: HashSet<i64>,
    /// Los chats que Telegram no acepta (el bot o el chat): su espera hasta volver a probar.
    chat_refused: HashMap<i64, Retry>,
    /// Los chats con algo que mandar en este ciclo.
    busy_chats: HashSet<i64>,
    /// Por chat, los sobres de este ciclo demasiado viejos para entregarlos.
    stale: BTreeMap<i64, Vec<Key>>,
    /// Por chat, los urgentes de este ciclo que no suenan por uno más reciente de su grupo: su
    /// hora, su sobre, su texto y su grupo.
    folded: BTreeMap<i64, Vec<(u64, Key, String, String)>>,
    /// Lo que otro canal pide decir en Telegram, sin sonido (`tell`).
    notices: VecDeque<String>,
    pending: usize,
    /// En este ciclo no se pudo listar una bandeja o leer un sobre o sus marcas.
    blind: bool,
    last_ping: Option<u64>,
    last_prune: Option<u64>,
    /// Un sobre llevaba algo con forma de dirección (Priv-1): sin ping hasta reiniciar.
    address_seen: bool,
    journal: Journal,
    #[cfg(test)]
    pub die_after_send: bool,
    #[cfg(test)]
    pub die_between_marks: bool,
}

impl<C: Clock> Notifier<C> {
    pub fn new(routes: Routes, clock: C) -> Self {
        let spool = Spool::new(&routes.spool);
        let offset = spool.offset();
        Notifier {
            routes,
            spool,
            clock,
            done: HashSet::new(),
            urgents: HashMap::new(),
            rang: HashMap::new(),
            refusals: HashMap::new(),
            unsaved: HashMap::new(),
            offset,
            offset_unsaved: false,
            transport: Retry::default(),
            paused_until: 0,
            updates_paused_until: 0,
            updates_ok: false,
            updates_since_ping: false,
            updates_limit: UPDATES_LIMIT,
            last_poll: None,
            last_send: HashMap::new(),
            failing_chats: HashSet::new(),
            chat_refused: HashMap::new(),
            busy_chats: HashSet::new(),
            stale: BTreeMap::new(),
            folded: BTreeMap::new(),
            notices: VecDeque::new(),
            pending: 0,
            blind: false,
            last_ping: None,
            last_prune: None,
            address_seen: false,
            journal: Journal::default(),
            #[cfg(test)]
            die_after_send: false,
            #[cfg(test)]
            die_between_marks: false,
        }
    }

    #[cfg(test)]
    pub fn spool(&self) -> &Spool {
        &self.spool
    }

    /// Comprueba lo que hace falta para arrancar: poder escribir en `state/<source>/` de cada
    /// `source`. Sin eso, un urgente no podría apuntar sus envíos ni su "Got it".
    pub fn preflight(&self) -> Result<(), String> {
        for source in self.routes.sources.keys() {
            if let Err(e) = self.spool.writable(source) {
                let dir = self.spool.state().join(source);
                return Err(format!("cannot write in {}: {e}", dir.display()));
            }
        }
        Ok(())
    }

    /// Espera `ms` con el reloj del repartidor.
    pub fn pause(&self, ms: u64) {
        self.clock.sleep_ms(ms);
    }

    /// Un ciclo: poda si toca, reintenta las marcas pendientes, lee los "Got it", entrega y
    /// repite lo que toca y, si todo va bien, avisa a Healthchecks.
    pub fn cycle(&mut self) {
        let mono = self.clock.mono_ms();
        if self
            .last_prune
            .is_none_or(|t| mono >= t.saturating_add(PRUNE_EVERY_MS))
        {
            self.last_prune = Some(mono);
            self.prune();
        }
        self.flush();
        let idle = self
            .last_poll
            .is_none_or(|t| mono >= t.saturating_add(IDLE_POLL_MS));
        if (self.pending > 0 || idle) && mono >= self.updates_paused_until {
            self.last_poll = Some(mono);
            self.poll_updates();
        }
        self.deliver_all();
        self.tell_stale();
        self.tell_notices();
        self.ping();
    }

    /// Pide decir `text` en el chat, sin sonido, cuando Telegram lo admita: así avisa el correo de
    /// que no funciona (`mailer`).
    pub fn tell(&mut self, text: String) {
        self.notices.push_back(text);
    }

    /// Borra las marcas de los sobres que ya no están: `state/` es solo del repartidor.
    fn prune(&mut self) {
        let sources: Vec<String> = self.routes.sources.keys().cloned().collect();
        for source in sources {
            match self.spool.prune_marks(&source) {
                Ok(0) => {}
                Ok(n) => self.journal.say(&format!(
                    "{source}: pruned {n} marks of envelopes that are gone"
                )),
                Err(e) => self
                    .journal
                    .say(&format!("{source}: cannot prune its marks: {e}")),
            }
        }
    }

    /// Llama a un método de Telegram con su script y lleva la cuenta de los fallos del camino.
    fn call(&mut self, method: &str, body: &[u8]) -> Reply {
        let script = self.routes.telegram.script.clone();
        let answer = match run::run(&script, &[method], body, TIMEOUT) {
            Ok(out) => telegram::reply(&out),
            Err(why) => Reply::Broken(why),
        };
        let mono = self.clock.mono_ms();
        if let Reply::Broken(why) = &answer {
            self.transport.failed(mono);
            self.journal.fail("Telegram", &format!("{method}: {why}"));
        } else {
            self.transport = Retry::default();
            self.journal.ok("Telegram");
        }
        answer
    }

    /// Dice si se puede mandar ya a `chat`: el camino, un 429 y un "no" de Telegram a ese chat.
    fn can_send(&self, chat: i64, mono: u64) -> bool {
        self.transport.ready(mono)
            && mono >= self.paused_until
            && self.chat_refused.get(&chat).is_none_or(|r| r.ready(mono))
    }

    /// Pide a Telegram las pulsaciones nuevas, marca `.acked` las que valen y contesta a todas.
    fn poll_updates(&mut self) {
        let now = self.clock.now_ms();
        let trusted = self.offset.filter(|o| {
            o.last_update_ms
                .is_some_and(|t| now.saturating_sub(t) <= OFFSET_TRUST_MS)
        });
        let body = telegram::get_updates(trusted.map(|o| o.next), self.updates_limit);
        let result = match self.call("getUpdates", &body) {
            Reply::Ok(result) => result,
            Reply::RetryAfter(secs) => {
                let mono = self.clock.mono_ms();
                self.updates_paused_until = mono.saturating_add(secs.saturating_mul(1000));
                return;
            }
            Reply::Refused { why, .. } => {
                self.updates_ok = false;
                self.journal.fail("getUpdates", &why);
                return;
            }
            Reply::Broken(_) => {
                // Una respuesta que no se puede leer no avanza el offset: se pide de una en una
                // hasta que pase.
                self.updates_ok = false;
                self.updates_limit = 1;
                return;
            }
        };
        self.updates_ok = true;
        self.updates_since_ping = true;
        self.updates_limit = UPDATES_LIMIT;
        self.journal.ok("getUpdates");
        let (next, presses) = telegram::presses(&result, self.routes.telegram.user_id);
        for press in presses {
            self.answer(&press);
        }
        // Con actualizaciones, su siguiente id vale aunque sea menor que el guardado: Telegram
        // pudo empezar de nuevo tras una semana sin ninguna.
        if let Some(next) = next {
            self.offset = Some(Offset {
                next,
                last_update_ms: Some(now),
            });
            self.offset_unsaved = true;
            self.save_offset();
        }
    }

    /// Atiende una pulsación de Cayi y le contesta siempre, para que el botón deje de girar.
    fn answer(&mut self, press: &telegram::Press) {
        let text = match self.target(press) {
            Target::Pending(source, id) => {
                self.set_mark(&source, &id, Mark::Acked, "");
                self.journal.say(&format!("{source}/{id}: acknowledged"));
                "OK"
            }
            Target::Acked => "Already confirmed",
            Target::GaveUp => "Too late",
            Target::Nothing => "Nothing pending",
        };
        let body = telegram::answer_callback(&press.query_id, text);
        if let Reply::Refused { why, .. } = self.call("answerCallbackQuery", &body) {
            self.journal.say(&format!("answerCallbackQuery: {why}"));
        }
    }

    /// Dice a qué sobre se refiere una pulsación: un urgente ya entregado, pulsado en el chat al
    /// que va lo urgente de su `source`, y si sigue pendiente.
    fn target(&self, press: &telegram::Press) -> Target {
        let Some((source, id)) = press.data.split_once('/') else {
            return Target::Nothing;
        };
        if !self.routes.sources.contains_key(source) || !valid_id(id) {
            return Target::Nothing;
        }
        if self.routes.chat(source, true) != Some(press.chat_id) {
            return Target::Nothing;
        }
        let (Ok(envelope), Ok(marks)) = (self.spool.read(source, id), self.marks(source, id))
        else {
            return Target::Nothing;
        };
        if !envelope.urgent || envelope.muted || marks.sends.is_empty() {
            Target::Nothing
        } else if marks.acked {
            Target::Acked
        } else if marks.gaveup {
            Target::GaveUp
        } else {
            Target::Pending(source.to_string(), id.to_string())
        }
    }

    /// Lo apuntado de un sobre: lo del disco más lo que no se pudo escribir.
    fn marks(&self, source: &str, id: &str) -> std::io::Result<Marks> {
        let mut marks = self.spool.marks(source, id)?;
        if let Some(unsaved) = self.unsaved.get(&(source.to_string(), id.to_string())) {
            marks.merge(&unsaved.marks());
        }
        Ok(marks)
    }

    /// Escribe `.acked` o `.gaveup`; si no se puede, vale igual en memoria y se reintenta.
    fn set_mark(&mut self, source: &str, id: &str, mark: Mark, why: &str) {
        let now = self.clock.now_ms();
        if let Err(e) = self.spool.set(source, id, mark.name(), now, why) {
            let what = format!("cannot write {source}/{id}.{}: {e}", mark.name());
            self.journal.fail("state/", &what);
            let unsaved = self
                .unsaved
                .entry((source.to_string(), id.to_string()))
                .or_default();
            match mark {
                Mark::Acked => unsaved.acked = Some(now),
                Mark::GaveUp => unsaved.gaveup = Some((now, why.to_string())),
            }
        }
    }

    /// Apunta una entrega en `.sent` (y en el ritmo de un urgente); si no se puede escribir,
    /// vale igual en memoria y se reintenta.
    fn record_send(&mut self, source: &str, id: &str, ringing: bool) {
        let now = self.clock.now_ms();
        let mono = self.clock.mono_ms() as i64;
        let key = (source.to_string(), id.to_string());
        if ringing {
            let repeat = self.urgents.entry(key.clone()).or_insert(Repeat {
                first: mono,
                last: mono,
                sends: 0,
            });
            repeat.last = mono;
            repeat.sends += 1;
        }
        let read = self.marks(source, id);
        let readable = read.is_ok();
        let mut sends = match read {
            Ok(marks) => marks.sends,
            Err(_) => self
                .unsaved
                .get(&key)
                .map_or_else(Vec::new, |u| u.sends.clone()),
        };
        sends.push(now);
        sends.sort_unstable();
        // Sin poder leer lo de antes, escribirlo lo borraría: queda en memoria hasta poder.
        let saved = if readable {
            self.spool.save_sends(source, id, &sends)
        } else {
            Err(std::io::Error::other("cannot read its marks"))
        };
        if let Err(e) = saved {
            self.journal
                .fail("state/", &format!("cannot write {source}/{id}.sent: {e}"));
            self.unsaved.entry(key).or_default().sends = sends;
        }
    }

    /// Reintenta escribir lo que quedó en memoria: marcas y offset.
    fn flush(&mut self) {
        let keys: Vec<Key> = self.unsaved.keys().cloned().collect();
        for key in keys {
            let (source, id) = &key;
            let unsaved = &self.unsaved[&key];
            let written = (|| {
                if !unsaved.sends.is_empty() {
                    let mut marks = self.spool.marks(source, id)?;
                    marks.merge(&unsaved.marks());
                    self.spool.save_sends(source, id, &marks.sends)?;
                }
                if let Some(at) = unsaved.acked {
                    self.spool.set(source, id, "acked", at, "")?;
                }
                if let Some((at, why)) = &unsaved.gaveup {
                    self.spool.set(source, id, "gaveup", *at, why)?;
                }
                Ok::<(), std::io::Error>(())
            })();
            if written.is_ok() {
                self.unsaved.remove(&key);
            }
        }
        if self.offset_unsaved {
            self.save_offset();
        }
        if self.unsaved.is_empty() && !self.offset_unsaved {
            self.journal.ok("state/");
        }
    }

    fn save_offset(&mut self) {
        let Some(offset) = self.offset else {
            return;
        };
        match self.spool.save_offset(offset) {
            Ok(()) => self.offset_unsaved = false,
            Err(e) => self
                .journal
                .fail("state/", &format!("cannot save the getUpdates offset: {e}")),
        }
    }

    /// Recorre cada `source` con ruta, del sobre más viejo al más nuevo.
    fn deliver_all(&mut self) {
        self.blind = false;
        self.busy_chats.clear();
        self.stale.clear();
        let mut pending = 0;
        let sources: Vec<String> = self.routes.sources.keys().cloned().collect();
        for source in sources {
            let known: HashSet<String> = self
                .done
                .iter()
                .filter(|(s, _)| *s == source)
                .map(|(_, id)| id.clone())
                .collect();
            let what = format!("the {source} outbox");
            let listing = match self.spool.list(&source, &known) {
                Ok(listing) => {
                    self.journal.ok(&what);
                    listing
                }
                Err(e) => {
                    self.blind = true;
                    self.journal.fail(&what, &format!("cannot list it: {e}"));
                    continue;
                }
            };
            // Sin la carpeta no se sabe qué hay: no se olvida nada (una restauración a medias).
            if listing.missing {
                continue;
            }
            for name in &listing.odd {
                self.journal.once(&format!(
                    "{source}/{name}: not delivered, not an envelope \
                     (a regular file <id>.json, id of 1 to 39 [A-Za-z0-9_-])"
                ));
            }
            // Lo que su productor ya podó se olvida.
            let present: HashSet<String> = listing
                .known
                .iter()
                .cloned()
                .chain(listing.new.iter().map(|(id, _)| id.clone()))
                .collect();
            let gone = |(s, id): &Key| *s == source && !present.contains(id);
            self.done.retain(|k| !gone(k));
            self.urgents.retain(|k, _| !gone(k));
            self.refusals.retain(|k, _| !gone(k));
            self.unsaved.retain(|k, _| !gone(k));
            // Dos pasadas, para no tener todos los sobres en memoria a la vez (90 días de una
            // alarma `while` de 1m son 130 000 sobres silenciados). La primera lee cada uno y
            // solo guarda, de un urgente que puede sonar, su grupo, su hora y su id; uno
            // silenciado queda hecho ahí, con solo su id. La segunda vuelve a leer los demás.
            let now = self.clock.now_ms();
            let mut newest: HashMap<String, (u64, String)> = HashMap::new();
            let mut rest: Vec<(String, u64)> = Vec::new();
            for (id, mtime) in listing.new {
                match self.spool.read(&source, &id) {
                    Ok(envelope) if envelope.muted => {
                        self.step(&source, &id, mtime, Ok(envelope), false);
                    }
                    Ok(envelope) => {
                        note_newest(&mut newest, &envelope, &id, mtime, now);
                        rest.push((id, mtime));
                    }
                    Err(_) => rest.push((id, mtime)),
                }
            }
            for (id, mtime) in rest {
                let envelope = self.spool.read(&source, &id);
                // Urg-2: hay otro urgente de su grupo más reciente que ya sonó o que aún suena.
                let newer = envelope.as_ref().is_ok_and(|e| {
                    let Some(group) = &e.group else {
                        return false;
                    };
                    let me = (envelope_time(e, mtime, now).0, id.clone());
                    let rang = self.rang.get(&(source.clone(), group.clone()));
                    newest.get(group).is_some_and(|n| *n > me) || rang.is_some_and(|r| *r > me)
                });
                match self.step(&source, &id, mtime, envelope, newer) {
                    Step::Waiting(chat) => {
                        pending += 1;
                        self.busy_chats.insert(chat);
                    }
                    Step::Done => {}
                }
            }
        }
        self.pending = pending;
        self.tell_folded();
    }

    /// Decide qué hacer con un sobre (escrito a la hora `mtime`, en ms) y lo hace. `newer`: hay
    /// otro urgente de su mismo grupo más reciente, que ya sonó o que está pendiente (Urg-2).
    fn step(
        &mut self,
        source: &str,
        id: &str,
        mtime: u64,
        read: Result<Envelope, ReadError>,
        newer: bool,
    ) -> Step {
        let key = (source.to_string(), id.to_string());
        let envelope = match read {
            Ok(envelope) => {
                self.journal.ok(&format!("{source}/{id}"));
                envelope
            }
            Err(ReadError::Bad(why)) => {
                // El productor nunca reescribe un sobre (`link()`): no se vuelve a mirar.
                self.journal.say(&format!(
                    "{source}/{id}: not delivered, bad envelope: {why}"
                ));
                self.done.insert(key);
                return Step::Done;
            }
            Err(ReadError::Address(_))
                if self.marks(source, id).is_ok_and(|m| m.gaveup || m.acked) =>
            {
                // Ya se dijo (antes de reiniciar, que es como se da por visto).
                self.done.insert(key);
                return Step::Done;
            }
            Err(ReadError::Address(start)) => {
                // Priv-1: nunca sale, y el ping calla hasta que alguien lo vea y reinicie.
                self.journal.say(&format!(
                    "{source}/{id}: ERROR, not sent: it carries something shaped like a wallet \
                     address ({start}…); fix its producer and restart cayi-notify, that has \
                     stopped the healthcheck ping until then"
                ));
                self.address_seen = true;
                self.give_up(
                    &key,
                    &format!("it carries something shaped like a wallet address ({start}…)"),
                );
                return Step::Done;
            }
            Err(ReadError::Io(why)) => {
                self.blind = true;
                self.journal
                    .fail(&format!("{source}/{id}"), &format!("cannot read it: {why}"));
                return Step::Done;
            }
            Err(ReadError::Gone) => return Step::Done,
        };
        if envelope.muted {
            self.done.insert(key);
            return Step::Done;
        }
        let Some(chat) = self.routes.chat(source, envelope.urgent) else {
            // Las rutas solo cambian al reiniciar: no se vuelve a mirar.
            let kind = if envelope.urgent { "urgent" } else { "quiet" };
            self.journal.say(&format!(
                "{source}/{id}: not delivered, no route for {kind} {source}"
            ));
            self.done.insert(key);
            return Step::Done;
        };
        let marks = match self.marks(source, id) {
            Ok(marks) => {
                self.journal.ok(&format!("{source}/{id} marks"));
                marks
            }
            Err(e) => {
                self.blind = true;
                self.journal.fail(
                    &format!("{source}/{id} marks"),
                    &format!("cannot read them: {e}"),
                );
                return Step::Waiting(chat);
            }
        };
        let now = self.clock.now_ms();
        let mono = self.clock.mono_ms();
        let (at, note) = envelope_time(&envelope, mtime, now);
        let first = marks.sends.first().copied();
        // Suena solo un urgente con hasta URGENT_MAX_DELAY de retraso en su primer envío (Urg-1).
        // Una primera entrega "del futuro" (el reloj se corrigió hacia atrás) cuenta como ahora.
        let first_send = first.unwrap_or(now).min(now);
        let ringing = envelope.urgent && first_send.saturating_sub(at) <= URGENT_MAX_DELAY;
        // Lo que ya salió con sonido calla a los anteriores de su grupo, se haya confirmado,
        // abandonado o siga sonando (Urg-2); tras arrancar, sale de las marcas.
        if let (true, Some(_), Some(group)) = (ringing, first, &envelope.group) {
            self.note_rang(source, group, at, id);
        }
        if marks.acked || marks.gaveup {
            self.forget(&key);
            self.done.insert(key);
            return Step::Done;
        }
        // Un `ts` mal formado ya lo dice su `ignored`, con lo mismo: una línea, no dos.
        let said = |why: &String| why.starts_with("\"ts\"");
        if let Some(note) = note.filter(|_| !envelope.ignored.iter().any(said)) {
            self.journal.once(&format!("{source}/{id}: {note}"));
        }
        for why in &envelope.ignored {
            self.journal.once(&format!("{source}/{id}: {why}"));
        }
        if first.is_some() && !ringing {
            self.forget(&key);
            self.done.insert(key);
            return Step::Done;
        }
        let max_age = self.routes.max_age_s.saturating_mul(1000);
        if first.is_none() && now.saturating_sub(at) > max_age {
            // Se abandona al decirlo en el chat (`tell_stale`): si no sale, se vuelve a contar.
            self.stale.entry(chat).or_default().push(key);
            return Step::Waiting(chat);
        }
        if ringing && first.is_some() {
            let repeat = match self.urgents.get(&key) {
                Some(repeat) => *repeat,
                // Sonaba cuando el repartidor se paró (R3-5): dentro de las 6 h de Urg-1 vuelve a
                // sonar, con su ventana de 30 min desde cero; pasadas, se dice sin sonido.
                None if now.saturating_sub(at) > URGENT_MAX_DELAY => {
                    return self.tell_too_late(&key, chat, &envelope.text);
                }
                None => {
                    let repeat = Repeat::restart(&marks.sends, now, mono);
                    self.urgents.insert(key.clone(), repeat);
                    repeat
                }
            };
            let m = mono as i64;
            if m < repeat.last.saturating_add(REPEAT_MS as i64) {
                return Step::Waiting(chat);
            }
            if repeat.sends >= MAX_SENDS || m >= repeat.first.saturating_add(WINDOW_MS as i64) {
                self.give_up(&key, &format!("no Got it after {} sends", repeat.sends));
                return Step::Done;
            }
        }
        if let Some(refusal) = self.refusals.get(&key) {
            if mono >= refusal.first.saturating_add(WINDOW_MS) {
                let why = format!("Telegram refused it for 30 min: {}", refusal.reason());
                self.give_up(&key, &why);
                return Step::Done;
            }
            if !refusal.retry.ready(mono) {
                return Step::Waiting(chat);
            }
        }
        if ringing && first.is_none() && newer {
            // Urg-2: no suena; si lo más reciente de su grupo ya sonó, va en el mensaje de los
            // anteriores, sin sonido, al final del ciclo; si aún no, espera.
            if let Some(group) = envelope.group {
                self.folded
                    .entry(chat)
                    .or_default()
                    .push((at, key, envelope.text, group));
            }
            return Step::Waiting(chat);
        }
        if !self.can_send(chat, mono) {
            return Step::Waiting(chat);
        }
        let delivered = self.send(source, &envelope, chat, ringing, at);
        if delivered && !ringing {
            self.done.insert(key);
            return Step::Done;
        }
        Step::Waiting(chat)
    }

    /// Apunta que un urgente de `group` salió con sonido, si es lo más reciente que ha sonado.
    fn note_rang(&mut self, source: &str, group: &str, at: u64, id: &str) {
        let candidate = (at, id.to_string());
        let best = self
            .rang
            .entry((source.to_string(), group.to_string()))
            .or_insert_with(|| candidate.clone());
        if candidate > *best {
            *best = candidate;
        }
    }

    /// Abandona un sobre: `.gaveup` con el motivo dentro y una línea en el journal.
    fn give_up(&mut self, key: &Key, why: &str) {
        let (source, id) = key;
        self.set_mark(source, id, Mark::GaveUp, why);
        self.journal.say(&format!("{source}/{id}: gave up: {why}"));
        self.forget(key);
        self.done.insert(key.clone());
    }

    fn forget(&mut self, key: &Key) {
        self.urgents.remove(key);
        self.refusals.remove(key);
    }

    /// Espera lo que falte para respetar 1 mensaje por segundo en `chat`.
    fn wait_for_chat(&self, chat: i64) {
        if let Some(last) = self.last_send.get(&chat) {
            let ready = last.saturating_add(CHAT_GAP_MS);
            let mono = self.clock.mono_ms();
            if mono < ready {
                self.clock.sleep_ms(ready - mono);
            }
        }
    }

    /// Manda un mensaje a `chat` y lleva la cuenta de lo que contestó Telegram: un 429 para a
    /// todos; un "no" al bot o al chat para a ese chat, sin abandonar nada (R3-4 = b), hasta que
    /// un envío vuelva a ir bien.
    fn post(&mut self, chat: i64, body: &[u8]) -> Posted {
        self.wait_for_chat(chat);
        let answer = self.call("sendMessage", body);
        let mono = self.clock.mono_ms();
        self.last_send.insert(chat, mono);
        let what = format!("chat {chat}");
        match answer {
            Reply::Ok(_) => {
                self.failing_chats.remove(&chat);
                self.chat_refused.remove(&chat);
                self.journal.ok(&what);
                Posted::Sent
            }
            Reply::RetryAfter(secs) => {
                self.paused_until = mono.saturating_add(secs.saturating_mul(1000));
                self.journal.say(&format!("Telegram asks to wait {secs} s"));
                Posted::Later
            }
            // Ya lo dijo `call`, una vez por caída.
            Reply::Broken(_) => {
                self.failing_chats.insert(chat);
                Posted::Later
            }
            Reply::Refused {
                why,
                migrate_to,
                chat: true,
            } => {
                self.failing_chats.insert(chat);
                self.chat_refused.entry(chat).or_default().failed(mono);
                let refusal = Refusal {
                    first: mono,
                    retry: Retry::default(),
                    why,
                    migrate_to,
                };
                self.journal.fail(
                    &what,
                    &format!(
                        "Telegram refuses the bot or the chat, nothing is given up meanwhile: {}",
                        refusal.reason()
                    ),
                );
                Posted::Later
            }
            Reply::Refused {
                why, migrate_to, ..
            } => {
                self.failing_chats.insert(chat);
                Posted::Refused(why, migrate_to)
            }
        }
    }

    /// Apunta que Telegram dijo que no a un sobre: se reintenta con espera y, a los 30 min de su
    /// primer rechazo, se abandona (en `step`).
    fn refused(&mut self, key: &Key, why: String, migrate_to: Option<i64>) {
        let mono = self.clock.mono_ms();
        let refusal = self.refusals.entry(key.clone()).or_insert_with(|| Refusal {
            first: mono,
            retry: Retry::default(),
            why: String::new(),
            migrate_to: None,
        });
        refusal.retry.failed(mono);
        refusal.why = why;
        refusal.migrate_to = migrate_to;
        let reason = refusal.reason();
        self.journal.say(&format!(
            "{}/{}: not sent, Telegram refused it: {reason}",
            key.0, key.1
        ));
    }

    /// Manda un sobre a su chat y, si Telegram lo acepta, apunta la entrega. Dice si se entregó.
    fn send(
        &mut self,
        source: &str,
        envelope: &Envelope,
        chat: i64,
        ringing: bool,
        at: u64,
    ) -> bool {
        let key = (source.to_string(), envelope.id.clone());
        let ack = ringing.then(|| format!("{source}/{}", envelope.id));
        let body = telegram::send_message(chat, &envelope.text, ringing, ack.as_deref());
        match self.post(chat, &body) {
            Posted::Sent => {}
            Posted::Later => return false,
            Posted::Refused(why, migrate_to) => {
                self.refused(&key, why, migrate_to);
                return false;
            }
        }
        self.refusals.remove(&key);
        #[cfg(test)]
        if self.die_after_send {
            return false; // como si el proceso muriera antes de apuntarlo
        }
        if let (true, Some(group)) = (ringing, &envelope.group) {
            self.note_rang(source, group, at, &envelope.id);
        }
        let nth = self.urgents.get(&key).map_or(0, |r| r.sends) + 1;
        self.record_send(source, &envelope.id, ringing);
        let what = if ringing {
            format!("urgent, send {nth}/{MAX_SENDS}")
        } else if envelope.urgent {
            "urgent but late: no sound, no button".into()
        } else {
            "quiet".into()
        };
        self.journal
            .say(&format!("{source}/{}: sent ({what})", envelope.id));
        true
    }

    /// Un urgente que sonaba sin confirmar cuando el repartidor se paró, y ya con más de 6 h de
    /// retraso (R3-5): no vuelve a sonar; se dice en el chat, sin sonido, y se abandona.
    fn tell_too_late(&mut self, key: &Key, chat: i64, text: &str) -> Step {
        if !self.can_send(chat, self.clock.mono_ms()) {
            return Step::Waiting(chat);
        }
        let notice = clip(&format!("{TOO_LATE_HEADER}\n{text}"));
        let why = "no Got it before cayi-notify stopped, and more than 6 h late";
        match self.post(chat, &telegram::send_message(chat, &notice, false, None)) {
            Posted::Sent => {
                self.give_up(key, &format!("{why}: told without sound"));
                self.record_send(&key.0, &key.1, false);
                Step::Done
            }
            Posted::Later => Step::Waiting(chat),
            Posted::Refused(refused, _) => {
                self.give_up(
                    key,
                    &format!("{why}; Telegram refused the notice: {refused}"),
                );
                Step::Done
            }
        }
    }

    /// Manda en cada chat, en un solo mensaje sin sonido, los urgentes que no suenan porque uno
    /// más reciente de su grupo ya sonó (Urg-2). Entregados, quedan con `.gaveup` y `.sent` (no
    /// se repiten). Los que esperan a uno más reciente que aún no ha sonado, siguen esperando.
    fn tell_folded(&mut self) {
        let folded = std::mem::take(&mut self.folded);
        for (chat, items) in folded {
            let mut items: Vec<(u64, Key, String)> = items
                .into_iter()
                .filter(|(at, key, _, group)| {
                    let rang = self.rang.get(&(key.0.clone(), group.clone()));
                    rang.is_some_and(|r| *r > (*at, key.1.clone()))
                })
                .map(|(at, key, text, _)| (at, key, text))
                .collect();
            if items.is_empty() || !self.can_send(chat, self.clock.mono_ms()) {
                continue;
            }
            items.sort_by(|a, b| (b.0, &b.1).cmp(&(a.0, &a.1)));
            let texts: Vec<&str> = items.iter().map(|(_, _, t)| t.as_str()).collect();
            let text = folded_text(&texts);
            match self.post(chat, &telegram::send_message(chat, &text, false, None)) {
                Posted::Sent => {
                    let why = "sent without sound with the earlier urgent alerts of its group";
                    for (_, key, _) in &items {
                        // `.gaveup` antes que `.sent`: si muere entre las dos, no suena.
                        self.give_up(key, why);
                        #[cfg(test)]
                        if self.die_between_marks {
                            return; // como si el proceso muriera entre las dos marcas
                        }
                        self.record_send(&key.0, &key.1, false);
                    }
                }
                Posted::Later => {}
                // Con la política de siempre: cada uno espera y, a los 30 min, se abandona.
                Posted::Refused(why, migrate_to) => {
                    for (_, key, _) in &items {
                        self.refused(key, why.clone(), migrate_to);
                    }
                }
            }
        }
    }

    /// Dice en cada chat, con un mensaje sin sonido, cuántos sobres eran demasiado viejos, y
    /// entonces los abandona. Si no sale, en el ciclo siguiente se vuelven a contar (también
    /// tras reiniciar).
    fn tell_stale(&mut self) {
        let stale = std::mem::take(&mut self.stale);
        for (chat, keys) in stale {
            self.busy_chats.insert(chat);
            if !self.can_send(chat, self.clock.mono_ms()) {
                continue;
            }
            let text = stale_text(keys.len(), self.routes.max_age_s);
            let why = format!("older than {} s, not delivered", self.routes.max_age_s);
            match self.post(chat, &telegram::send_message(chat, &text, false, None)) {
                Posted::Sent => {
                    self.journal.say(&format!("told chat {chat}: {text}"));
                    for key in &keys {
                        self.give_up(key, &why);
                    }
                }
                Posted::Later => {}
                // Un "no" a nuestro propio texto no cambiará: se abandonan con los dos motivos.
                Posted::Refused(refused, _) => {
                    self.journal
                        .say(&format!("cannot tell chat {chat} \"{text}\": {refused}"));
                    for key in &keys {
                        self.give_up(
                            key,
                            &format!("{why}; Telegram refused the notice: {refused}"),
                        );
                    }
                }
            }
        }
    }

    /// Manda lo que pidió otro canal (`tell`), sin sonido, al chat de lo que no es urgente del
    /// primer `source` que tenga. Solo en un ciclo sin nada pendiente y sin esperar el segundo
    /// entre mensajes: no puede retrasar un aviso.
    fn tell_notices(&mut self) {
        if self.pending > 0 {
            return;
        }
        while let Some(text) = self.notices.front().cloned() {
            let mut sources = self.routes.sources.keys();
            let Some(chat) = sources.find_map(|s| self.routes.chat(s, false)) else {
                self.notices.clear();
                return;
            };
            let mono = self.clock.mono_ms();
            let last = self.last_send.get(&chat);
            let soon = last.is_some_and(|t| mono < t.saturating_add(CHAT_GAP_MS));
            if soon || !self.can_send(chat, mono) {
                return;
            }
            match self.post(
                chat,
                &telegram::send_message(chat, &clip(&text), false, None),
            ) {
                Posted::Sent => self.journal.say(&format!("told chat {chat}: {text}")),
                Posted::Later => return,
                Posted::Refused(why, _) => self
                    .journal
                    .say(&format!("cannot tell chat {chat} \"{text}\": {why}")),
            }
            self.notices.pop_front();
        }
    }

    /// Dice si todo va bien: Telegram acepta `getUpdates`, el último `sendMessage` de cada chat
    /// con algo que mandar fue bien, no hay nada pendiente con Telegram pidiendo esperar más de
    /// un minuto (un 429 largo), las bandejas se pueden leer y `state/` se puede escribir.
    fn healthy(&self, mono: u64) -> bool {
        let long_pause = self.pending > 0 && self.paused_until > mono.saturating_add(LONG_PAUSE_MS);
        self.updates_ok
            && !long_pause
            && self.updates_since_ping
            && !self.blind
            && self.unsaved.is_empty()
            && !self.offset_unsaved
            && self.busy_chats.is_disjoint(&self.failing_chats)
            && !self.address_seen
    }

    /// Avisa a Healthchecks, como mucho una vez por minuto y solo si todo va bien: mide "vivo y
    /// entregando", nunca "Cayi confirmó".
    fn ping(&mut self) {
        let Some(script) = self.routes.healthcheck.clone() else {
            return;
        };
        let mono = self.clock.mono_ms();
        let soon = self
            .last_ping
            .is_some_and(|t| mono < t.saturating_add(PING_GAP_MS));
        if !self.healthy(mono) || soon {
            return;
        }
        self.last_ping = Some(mono);
        match run::run(&script, &[], b"", TIMEOUT) {
            Ok(_) => {
                self.updates_since_ping = false;
                self.journal.ok("healthcheck");
            }
            Err(why) => self.journal.fail("healthcheck", &why),
        }
    }
}

/// La hora de un sobre (ms): su `ts`, si no pasa de ahora más `TS_AHEAD_MS`; si no, su mtime, sin
/// pasar de ahora. Con lo que hay que decir en el journal, si algo. Así un `ts` del futuro (en ns,
/// o mal puesto) no hace fresco para siempre un sobre viejo ni calla a los de su grupo.
pub fn envelope_time(e: &Envelope, mtime: u64, now: u64) -> (u64, Option<&'static str>) {
    match e.ts {
        Some(ts) if ts <= now.saturating_add(TS_AHEAD_MS) => (ts, None),
        Some(_) => (
            mtime.min(now),
            Some("its \"ts\" is in the future, so its age comes from its mtime"),
        ),
        None => (
            mtime.min(now),
            Some("no \"ts\", its age comes from its mtime"),
        ),
    }
}

/// Apunta en `newest`, por grupo, el urgente pendiente más reciente que aún suena (su hora y su
/// id), si este lo es. Solo guarda eso del sobre.
fn note_newest(
    newest: &mut HashMap<String, (u64, String)>,
    e: &Envelope,
    id: &str,
    mtime: u64,
    now: u64,
) {
    let at = envelope_time(e, mtime, now).0;
    if !e.urgent || e.muted || now.saturating_sub(at) > URGENT_MAX_DELAY {
        return;
    }
    if let Some(group) = &e.group {
        let candidate = (at, id.to_string());
        match newest.get_mut(group) {
            Some(best) if candidate > *best => *best = candidate,
            Some(_) => {}
            None => {
                newest.insert(group.clone(), candidate);
            }
        }
    }
}

/// El mensaje de los urgentes que no sonaron por uno más reciente de su grupo: una cabecera y uno
/// por línea, de lo más reciente a lo más viejo, hasta `MAX_TEXT`; lo que no cabe, lo más viejo,
/// se cuenta al final (como el resumen del vivo, Resumen-1).
fn folded_text(texts: &[&str]) -> String {
    let n = texts.len();
    let plural = if n == 1 { "" } else { "s" };
    let mut lines = vec![format!("{n} earlier urgent alert{plural}, no sound:")];
    let mut size = lines[0].encode_utf16().count();
    for (k, text) in texts.iter().enumerate() {
        let after = n - k - 1;
        let tail = if after > 0 {
            format!("\n… and {after} older").encode_utf16().count()
        } else {
            0
        };
        let need = 1 + text.encode_utf16().count() + tail;
        if size + need > MAX_TEXT {
            lines.push(format!("… and {} older", n - k));
            break;
        }
        lines.push((*text).to_string());
        size += 1 + text.encode_utf16().count();
    }
    lines.join("\n")
}

/// El mensaje que dice cuántos sobres eran más viejos que `max_age_s` (en horas si son
/// horas justas).
fn stale_text(n: usize, max_age_s: u64) -> String {
    let age = if max_age_s.is_multiple_of(3600) {
        format!("{} h", max_age_s / 3600)
    } else {
        format!("{max_age_s} s")
    };
    let plural = if n == 1 { "" } else { "s" };
    format!("{n} envelope{plural} older than {age} not delivered")
}

pub fn log(line: &str) {
    eprintln!("cayi-notify: {line}");
}

#[cfg(test)]
mod tests;
