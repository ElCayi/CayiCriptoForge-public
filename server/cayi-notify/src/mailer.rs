//! El canal de correo: un correo por cada aviso, una vez, en su propio hilo.
//!
//! No comparte nada con Telegram: lee la bandeja por su cuenta, tiene sus marcas (`.mailed`,
//! `.mailgaveup`), sus esperas y su estado (`state/email.json`). Lo único que sale de aquí hacia
//! el otro hilo es una frase para el chat cuando el correo lleva más de una hora sin funcionar, y
//! otra al volver.
//!
//! El asunto y el cuerpo salen solo de `text_pub` (docs/live.md, Priv-1): un sobre sin él no va al
//! correo. Al menos una vez, como Telegram: la marca se escribe después de mandarlo, y uno
//! repetido lleva el mismo `Message-ID`.

use std::collections::{BTreeMap, HashSet};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::mpsc::Sender;
use std::thread;
use std::time::{Duration, SystemTime};

use serde_json::{Value, json};

use crate::POLL_MS;
use crate::email::{self, Mail, Reply};
use crate::notifier::{
    Clock, Journal, Key, Retry, SystemClock, URGENT_MAX_DELAY, WINDOW_MS, envelope_time, log,
};
use crate::routes::Email;
use crate::run::{self, TIMEOUT};
use crate::spool::{ReadError, Spool};

const HOUR_MS: u64 = 3_600_000;
const DAY_MS: u64 = 24 * HOUR_MS;
/// El límite de Gmail es de unos 500 correos en 24 h, y pasarse bloquea la cuenta. Desde 400, lo
/// que no es urgente va en un correo-resumen por hora; desde 480, lo urgente también; y con 495
/// no sale ni el resumen.
const QUIET_LIMIT: usize = 400;
const URGENT_LIMIT: usize = 480;
const HARD_LIMIT: usize = 495;
/// Tras un "no" que no pasa solo (la cuenta, el límite del proveedor), la espera de todo el canal
/// empieza en 1 min y se dobla hasta 30 min: insistir con una contraseña mala bloquea la cuenta.
const SLOW_RETRY_MS: (u64, u64) = (60_000, 30 * 60_000);
/// La de un mensaje que el servidor no acepta, que espera él solo: hasta 2 h.
const MESSAGE_RETRY_MS: (u64, u64) = (60_000, 2 * HOUR_MS);
/// Se dice en Telegram que el correo no funciona si lleva esto sin aceptar ninguno y, todo ese rato,
/// falla el canal o hay al menos `STUCK` mensajes atascados. Con menos, solo en el journal.
const TELL_AFTER_MS: u64 = HOUR_MS;
const STUCK: usize = 3;
/// Dos sobres pueden dejar la misma hora en la carpeta (la del núcleo avanza a saltos de unos ms):
/// se vuelve a listar hasta que lleva esto sin cambiar.
const SETTLE_MS: u64 = 2_000;

/// Lo que se dice en Telegram si el hilo se rompe.
const BROKE: &str = "Email stopped by an internal error; it tries again every 5 min (journal of \
                     cayi-notify). The alerts keep coming here.";

/// Lo que tiene que sobrevivir a un reinicio (`state/email.json`).
#[derive(Debug, Clone, Default, PartialEq)]
struct State {
    /// Por `source`, desde cuándo (ms) va al correo: lo escrito antes no se manda.
    since: BTreeMap<String, u64>,
    /// La hora (ms) de cada correo de las últimas 24 h que el proveedor pudo contar.
    sent: Vec<u64>,
    /// Se dijo en Telegram que no funciona, y aún no que ha vuelto.
    told: bool,
}

impl State {
    /// Lee el estado; lo que falte o no se entienda empieza de cero (y con `since` a cero no se
    /// manda nada de antes: `Mailer::new` pone la hora de ahora).
    fn read(spool: &Spool, now: u64) -> State {
        let v = spool.email_state().unwrap_or(Value::Null);
        let since = v.get("since").and_then(Value::as_object);
        let sent = v.get("sent").and_then(Value::as_array);
        let mut state = State {
            since: since
                .into_iter()
                .flatten()
                .filter_map(|(source, at)| Some((source.clone(), at.as_u64()?)))
                .collect(),
            sent: sent
                .into_iter()
                .flatten()
                .filter_map(Value::as_u64)
                .collect(),
            told: v.get("told").and_then(Value::as_bool).unwrap_or(false),
        };
        state.not_after(now);
        state
    }

    /// Trae a `now` las horas del futuro (el reloj iba adelantado y se corrigió), una vez y no en
    /// cada mirada: si `since` fuera siempre "ahora", todo sobre sería ya de antes. Dice si cambió
    /// algún `since`.
    fn not_after(&mut self, now: u64) -> bool {
        for t in &mut self.sent {
            *t = (*t).min(now);
        }
        let mut changed = false;
        for since in self.since.values_mut().filter(|t| **t > now) {
            *since = now;
            changed = true;
        }
        changed
    }

    fn json(&self) -> Value {
        json!({"v": 1, "since": self.since, "sent": self.sent, "told": self.told})
    }
}

/// Un aviso que tiene que salir por correo.
#[derive(Debug)]
struct Waiting {
    key: Key,
    mtime: u64,
    urgent: bool,
    /// La hora del hecho (ms), como la mide Telegram (`envelope_time`).
    at: u64,
    /// Va en el próximo resumen, por el límite diario: desde cuándo espera (monótono).
    held: Option<u64>,
    /// El servidor no aceptó este mensaje, o no se pudo leer.
    failed: Option<Failed>,
}

/// Un mensaje que no sale: cuándo se intentó por última vez, desde cuándo el servidor le dice que no
/// o corta sin contestar (monótonos; con un "luego" no cuenta), y su espera.
#[derive(Debug, Clone, Copy, Default)]
struct Failed {
    last: u64,
    doomed: Option<u64>,
    retry: Retry,
}

/// Cómo se vio por última vez una carpeta de la bandeja.
#[derive(Debug)]
struct Seen {
    changed: SystemTime,
    first: u64,
    settled: bool,
}

/// Lo siguiente que se manda.
enum Next {
    One(usize),
    /// El resumen de lo que espera de un `source`.
    Summary(String),
}

/// El canal de correo de una bandeja.
pub struct Mailer<C: Clock> {
    email: Email,
    spool: Spool,
    max_age_ms: u64,
    clock: C,
    tell: Sender<String>,
    state: State,
    state_unsaved: bool,
    seen: BTreeMap<String, Seen>,
    /// De lo reciente, lo que ya no se mira: mandado, abandonado, mudo, malo o sin `text_pub`.
    done: HashSet<Key>,
    waiting: Vec<Waiting>,
    /// Las marcas que no se pudieron escribir: valen igual, y se reintentan cada ciclo.
    unmarked: BTreeMap<Key, (&'static str, u64, String)>,
    /// Ya se entró en la cuenta desde que arrancó: hasta entonces, no se manda nada.
    logged_in: bool,
    retry: Retry,
    /// Por qué falla el canal; vacío, no falla.
    why: String,
    /// Por qué no salió el último mensaje que el servidor no aceptó, y cuántos atascados se dijeron.
    stuck_why: String,
    stuck: usize,
    /// Desde cuándo (monótono) va mal sin que se acepte ninguno, y si se aceptó uno en este ciclo.
    bad_since: Option<u64>,
    accepted: bool,
    /// 0, un correo por aviso; 1, lo que no es urgente al resumen; 2, todo al resumen.
    level: usize,
    journal: Journal,
}

impl<C: Clock> Mailer<C> {
    pub fn new(email: Email, spool: Spool, max_age_s: u64, clock: C, tell: Sender<String>) -> Self {
        let now = clock.now_ms();
        let mut state = State::read(&spool, now);
        // Un `source` nuevo empieza ahora: lo que ya estaba en la bandeja no se manda.
        state
            .since
            .retain(|source, _| email.sources.contains(source));
        for source in &email.sources {
            state.since.entry(source.clone()).or_insert(now);
        }
        let mut mailer = Mailer {
            email,
            spool,
            max_age_ms: max_age_s.saturating_mul(1000),
            clock,
            tell,
            state,
            state_unsaved: true,
            seen: BTreeMap::new(),
            done: HashSet::new(),
            waiting: Vec::new(),
            unmarked: BTreeMap::new(),
            logged_in: false,
            retry: Retry::default(),
            why: String::new(),
            stuck_why: String::new(),
            stuck: 0,
            bad_since: None,
            accepted: false,
            level: 0,
            journal: Journal::default(),
        };
        let sources: Vec<&str> = mailer.email.sources.iter().map(String::as_str).collect();
        let line = format!("email: on for {}", sources.join(", "));
        mailer.journal.say(&line);
        mailer.save_state();
        mailer
    }

    /// Un ciclo: mira la bandeja y manda, como mucho, un correo. Dice si salió: entonces se puede
    /// seguir sin esperar (y mirando otra vez, que un urgente nuevo va antes que lo demás).
    pub fn cycle(&mut self) -> bool {
        self.flush();
        if self.state.not_after(self.clock.now_ms()) {
            self.journal
                .say("email: the clock was ahead when email was turned on: it goes on from now");
            self.save_state();
        }
        self.scan();
        self.expire();
        let sent = self.advance();
        self.judge();
        sent
    }

    /// Lo que toca en este ciclo: entrar en la cuenta o mandar un correo. Dice si se puede seguir.
    fn advance(&mut self) -> bool {
        if !self.retry.ready(self.clock.mono_ms()) {
            return false;
        }
        if !self.logged_in {
            return self.log_in();
        }
        match self.next() {
            Some(Next::One(i)) => self.send_one(i),
            Some(Next::Summary(source)) => self.send_summary(&source),
            None => false,
        }
    }

    /// Espera al ciclo siguiente.
    fn pause(&self) {
        self.clock.sleep_ms(POLL_MS);
    }

    fn save_state(&mut self) {
        match self.spool.save_email_state(&self.state.json()) {
            Ok(()) => {
                self.state_unsaved = false;
                self.journal.ok("email: state/email.json");
            }
            Err(e) => {
                self.state_unsaved = true;
                self.journal
                    .fail("email: state/email.json", &format!("cannot write it: {e}"));
            }
        }
    }

    /// Reintenta escribir lo que quedó en memoria.
    fn flush(&mut self) {
        if self.state_unsaved {
            self.save_state();
        }
        let unmarked = std::mem::take(&mut self.unmarked);
        for (key, (kind, at, why)) in unmarked {
            self.mark(key, kind, at, why);
        }
    }

    /// Escribe `.mailed` o `.mailgaveup`; si no se puede, vale igual en memoria.
    fn mark(&mut self, key: Key, kind: &'static str, at: u64, why: String) {
        match self.spool.set(&key.0, &key.1, kind, at, &why) {
            Ok(()) if self.unmarked.is_empty() => self.journal.ok("email: marks"),
            Ok(()) => {}
            Err(e) => {
                self.journal
                    .fail("email: marks", &format!("cannot write them: {e}"));
                self.unmarked.insert(key, (kind, at, why));
            }
        }
    }

    /// Quita un aviso de los que esperan y apunta en qué quedó.
    fn finish(&mut self, i: usize, kind: &'static str, why: &str) {
        let key = self.waiting.remove(i).key;
        self.done.insert(key.clone());
        self.mark(key, kind, self.clock.now_ms(), why.to_string());
    }

    /// Busca avisos nuevos en la bandeja de cada `source`, si su carpeta cambió. Solo mira los
    /// escritos en las últimas `max_age_s` y desde que se encendió el correo.
    fn scan(&mut self) {
        let sources: Vec<String> = self.email.sources.iter().cloned().collect();
        for source in sources {
            let what = format!("email: the {source} outbox");
            let mono = self.clock.mono_ms();
            let changed = match self.spool.outbox_changed(&source) {
                Ok(Some(changed)) => changed,
                Ok(None) => continue,
                Err(e) => {
                    self.journal.fail(&what, &format!("cannot look at it: {e}"));
                    continue;
                }
            };
            let first = match self.seen.get(&source) {
                Some(seen) if seen.changed == changed && seen.settled => continue,
                Some(seen) if seen.changed == changed => seen.first,
                _ => mono,
            };
            let now = self.clock.now_ms();
            let since = self.state.since.get(&source).copied().unwrap_or(now);
            let from = since.max(now.saturating_sub(self.max_age_ms));
            let settled = match self.spool.recent(&source, from) {
                Ok(recent) => {
                    self.journal.ok(&what);
                    self.look(&source, recent) && mono >= first.saturating_add(SETTLE_MS)
                }
                Err(e) => {
                    self.journal.fail(&what, &format!("cannot list it: {e}"));
                    false
                }
            };
            let seen = Seen {
                changed,
                first,
                settled,
            };
            self.seen.insert(source, seen);
        }
    }

    /// Mira los sobres recientes de un `source` y se queda con los que van al correo. Dice si los
    /// pudo leer todos.
    fn look(&mut self, source: &str, recent: Vec<(String, u64)>) -> bool {
        let present: HashSet<&str> = recent.iter().map(|(id, _)| id.as_str()).collect();
        self.done
            .retain(|(s, id)| s != source || present.contains(id.as_str()));
        let known: HashSet<String> = self
            .waiting
            .iter()
            .map(|w| &w.key)
            .chain(&self.done)
            .filter(|(s, _)| s == source)
            .map(|(_, id)| id.clone())
            .collect();
        let mut all = true;
        for (id, mtime) in recent {
            if known.contains(&id) {
                continue;
            }
            let what = format!("email: {source}/{id}");
            match self.wanted(source, &id, mtime) {
                Ok(Some(waiting)) => {
                    self.journal.ok(&what);
                    self.waiting.push(waiting);
                }
                Ok(None) => {
                    self.journal.ok(&what);
                    self.done.insert((source.to_string(), id));
                }
                Err(why) => {
                    all = false;
                    self.journal.fail(&what, &format!("cannot read it: {why}"));
                }
            }
        }
        all
    }

    /// Lee un sobre y dice si va al correo. Uno malo o con algo con forma de dirección (Priv-1), no:
    /// eso ya lo dice el hilo de Telegram.
    fn wanted(&mut self, source: &str, id: &str, mtime: u64) -> Result<Option<Waiting>, String> {
        let ended = |kind| self.spool.has(source, id, kind).map_err(|e| e.to_string());
        if ended("mailed")? || ended("mailgaveup")? {
            return Ok(None);
        }
        let (envelope, whole) = match self.spool.read_whole(source, id) {
            Ok(read) => read,
            Err(ReadError::Io(why)) => return Err(why),
            Err(_) => return Ok(None),
        };
        if envelope.muted {
            return Ok(None);
        }
        match email::text_pub(&whole) {
            Ok(Some(_)) => {}
            Ok(None) => {
                self.journal.once(&format!(
                    "email: an envelope of {source} has no \"text_pub\": without it, none is mailed \
                     (said once)"
                ));
                return Ok(None);
            }
            Err(why) => {
                self.journal
                    .say(&format!("email: {source}/{id}: not mailed: {why}"));
                return Ok(None);
            }
        }
        Ok(Some(Waiting {
            key: (source.to_string(), id.to_string()),
            mtime,
            urgent: envelope.urgent,
            at: envelope_time(&envelope, mtime, self.clock.now_ms()).0,
            held: None,
            failed: None,
        }))
    }

    /// Abandona lo que ya es demasiado viejo (`max_age_s`), como Telegram.
    fn expire(&mut self) {
        let now = self.clock.now_ms();
        let mut gone = 0;
        let mut i = 0;
        while i < self.waiting.len() {
            if now.saturating_sub(self.waiting[i].at) > self.max_age_ms {
                self.finish(i, "mailgaveup", "too old to mail");
                gone += 1;
            } else {
                i += 1;
            }
        }
        if gone > 0 {
            self.journal
                .say(&format!("email: {gone} too old to mail, given up"));
        }
    }

    /// Lo urgente, como en Telegram, deja de serlo si llega con más de 6 h de retraso (Urg-1).
    fn urgent(&self, w: &Waiting) -> bool {
        w.urgent && self.clock.now_ms().saturating_sub(w.at) <= URGENT_MAX_DELAY
    }

    /// Cuántos correos lleva en las últimas 24 h.
    fn sent_today(&mut self) -> usize {
        let from = self.clock.now_ms().saturating_sub(DAY_MS);
        self.state.sent.retain(|t| *t > from);
        self.state.sent.len()
    }

    /// Decide lo siguiente que se manda: lo urgente, lo demás (lo más viejo antes) o, si toca, el
    /// resumen de lo que retiene el límite diario. Uno que ya falló va detrás de todo lo que aún no
    /// se ha intentado, y entre los que fallaron, el que lleva más sin probarse: así uno atascado
    /// nunca adelanta a un aviso nuevo.
    fn next(&mut self) -> Option<Next> {
        let sent = self.sent_today();
        let level = usize::from(sent >= QUIET_LIMIT) + usize::from(sent >= URGENT_LIMIT);
        if level != self.level {
            self.level = level;
            let what = [
                "one email per alert again",
                "close to the daily limit: what is not urgent goes in one email per hour",
                "at the daily limit: the urgent alerts, too, go in one email per hour",
            ][level];
            self.journal
                .say(&format!("email: {sent} sent in 24 h: {what}"));
        }
        let mono = self.clock.mono_ms();
        for i in 0..self.waiting.len() {
            let hold = level == 2 || (level == 1 && !self.urgent(&self.waiting[i]));
            if hold && self.waiting[i].held.is_none() {
                self.waiting[i].held = Some(mono);
            }
        }
        let ready = |w: &Waiting| w.failed.is_none_or(|f| f.retry.ready(mono));
        let one = (0..self.waiting.len())
            .filter(|i| self.waiting[*i].held.is_none() && ready(&self.waiting[*i]))
            .min_by_key(|i| {
                let w = &self.waiting[*i];
                (w.failed.map(|f| f.last), !self.urgent(w), w.mtime, &w.key)
            });
        if let Some(i) = one {
            return Some(Next::One(i));
        }
        let due = |w: &&Waiting| w.held.is_some_and(|t| mono >= t.saturating_add(HOUR_MS));
        let held = self.waiting.iter().find(due)?;
        (sent < HARD_LIMIT).then(|| Next::Summary(held.key.0.clone()))
    }

    /// Entra en la cuenta sin mandar nada: al arrancar, para decir si vale.
    fn log_in(&mut self) -> bool {
        match self.call("check", b"") {
            Reply::Ok => {
                self.logged_in = true;
                self.channel_works();
                self.journal.say("email: the server takes the login");
                true
            }
            other => {
                self.fails(other);
                false
            }
        }
    }

    fn call(&self, how: &str, message: &[u8]) -> Reply {
        match run::run(&self.email.script, &[how], message, TIMEOUT) {
            Ok(out) => email::reply(&out),
            Err(why) => Reply::Broken(why),
        }
    }

    /// Manda un mensaje y lo cuenta para el límite diario si el proveedor llegó a tenerlo, también si
    /// no lo aceptó: sin contarlos, una avalancha que no acepta serían miles de intentos al día.
    fn post(&mut self, message: &[u8]) -> Reply {
        let reply = self.call("send", message);
        if matches!(
            reply,
            Reply::Ok | Reply::Unknown(_) | Reply::Later(_) | Reply::Refused(_)
        ) {
            self.state.sent.push(self.clock.now_ms());
            self.save_state();
        }
        match reply {
            Reply::Ok => {
                if !self.why.is_empty() {
                    self.journal.say("email: works again");
                }
                self.channel_works();
                self.accepted = true;
            }
            // Llegó a darle el mensaje: el canal va, y lo que falla es ese.
            Reply::Later(_) | Reply::Refused(_) | Reply::Unknown(_) => self.channel_works(),
            _ => {}
        }
        reply
    }

    fn send_one(&mut self, i: usize) -> bool {
        let (source, id) = self.waiting[i].key.clone();
        let whole = match self.spool.read_whole(&source, &id) {
            Ok((_, whole)) => whole,
            Err(ReadError::Io(why)) => {
                self.journal.fail(
                    &format!("email: {source}/{id}"),
                    &format!("cannot read it: {why}"),
                );
                self.put_off(i);
                return false;
            }
            Err(_) => {
                self.waiting.remove(i); // lo podó su productor
                return true;
            }
        };
        let text = email::text_pub(&whole).ok().flatten().unwrap_or_default();
        let message = Mail {
            source: &source,
            id: &id,
            urgent: self.urgent(&self.waiting[i]),
            text: &text,
            now_ms: self.clock.now_ms(),
        }
        .write();
        match self.post(&message) {
            Reply::Ok => {
                self.finish(i, "mailed", "");
                self.journal.say(&format!("email: {source}/{id}: sent"));
                true
            }
            Reply::Later(why) => {
                self.not_taken(i, why, false);
                true
            }
            Reply::Refused(why) | Reply::Unknown(why) => {
                self.not_taken(i, why, true);
                true
            }
            other => {
                self.fails(other);
                false
            }
        }
    }

    /// El servidor no aceptó este mensaje, que ya tenía: espera él solo, y los demás siguen. Si le
    /// dice que no, o corta sin contestar (`doomed`: puede haber llegado, y repetirlo llena el
    /// buzón), se abandona a los 30 min; un "luego" espera hasta `max_age_s`.
    fn not_taken(&mut self, i: usize, why: String, doomed: bool) {
        let (source, id) = self.waiting[i].key.clone();
        self.journal
            .say(&format!("email: {source}/{id}: not sent: {why}"));
        self.put_off(i);
        let mono = self.clock.mono_ms();
        if let (true, Some(failed)) = (doomed, &mut self.waiting[i].failed) {
            let since = *failed.doomed.get_or_insert(mono);
            if mono >= since.saturating_add(WINDOW_MS) {
                self.finish(i, "mailgaveup", &why);
                self.journal
                    .say(&format!("email: {source}/{id}: gave up: {why}"));
            }
        }
        self.stuck_why = why;
    }

    /// Hace esperar a un mensaje, sin tocar a los demás.
    fn put_off(&mut self, i: usize) {
        let mono = self.clock.mono_ms();
        let failed = self.waiting[i].failed.get_or_insert_default();
        failed.last = mono;
        failed
            .retry
            .failed_within(mono, MESSAGE_RETRY_MS.0, MESSAGE_RETRY_MS.1);
    }

    /// Manda, en un solo correo, cuántos avisos de `source` retiene el límite diario.
    fn send_summary(&mut self, source: &str) -> bool {
        let held = |w: &Waiting| w.held.is_some() && w.key.0 == source;
        let n = self.waiting.iter().filter(|w| held(w)).count();
        let urgent = self.waiting.iter().filter(|w| held(w) && self.urgent(w));
        let urgent = urgent.count();
        let Some(first) = self.waiting.iter().find(|w| held(w)) else {
            return false;
        };
        let id = format!("summary-{}-{n}", first.key.1);
        let plural = if n == 1 { "" } else { "s" };
        let ringing = match urgent {
            0 => String::new(),
            _ => format!(" ({urgent} urgent)"),
        };
        let text = format!(
            "{n} alert{plural}{ringing} not mailed one by one, close to the daily sending limit: \
             see Telegram"
        );
        let message = Mail {
            source,
            id: &id,
            urgent: urgent > 0,
            text: &text,
            now_ms: self.clock.now_ms(),
        }
        .write();
        match self.post(&message) {
            Reply::Ok => {
                while let Some(i) = self.waiting.iter().position(held) {
                    self.finish(i, "mailed", &format!("in a summary of {n}"));
                }
                self.journal
                    .say(&format!("email: {source}: sent a summary of {n}"));
                true
            }
            // Pudo llegar, y lo que dice ya está en Telegram: no se repite.
            Reply::Unknown(why) => {
                while let Some(i) = self.waiting.iter().position(held) {
                    self.finish(i, "mailgaveup", &format!("in a summary of {n}: {why}"));
                }
                self.journal
                    .say(&format!("email: {source}: gave up a summary of {n}: {why}"));
                false
            }
            Reply::Later(why) | Reply::Refused(why) => {
                self.journal
                    .say(&format!("email: {source}: the summary was not sent: {why}"));
                let mono = self.clock.mono_ms();
                for w in self.waiting.iter_mut().filter(|w| held(w)) {
                    w.held = Some(mono); // otra vez en una hora
                }
                false
            }
            other => {
                self.fails(other);
                false
            }
        }
    }

    /// Un fallo de todo el canal: no se abandona nada, y se espera.
    fn fails(&mut self, reply: Reply) {
        let mono = self.clock.mono_ms();
        let why = match reply {
            Reply::Account(why) | Reply::Limit(why) => {
                self.retry
                    .failed_within(mono, SLOW_RETRY_MS.0, SLOW_RETRY_MS.1);
                why
            }
            Reply::Broken(why) | Reply::Later(why) | Reply::Refused(why) | Reply::Unknown(why) => {
                self.retry.failed(mono);
                why
            }
            Reply::Ok => return,
        };
        // Un fallo que dura se dice una vez; si cambia, otra.
        if why != self.why {
            self.journal.say(&format!("email: not working: {why}"));
            self.why = why;
        }
    }

    fn channel_works(&mut self) {
        self.retry = Retry::default();
        self.why.clear();
    }

    /// Al acabar el ciclo, dice en el journal cuántos hay atascados, si cambió, y en Telegram, una vez,
    /// si el correo lleva más de una hora sin funcionar; y otra, tras uno aceptado, si ha vuelto.
    fn judge(&mut self) {
        let stuck = self.waiting.iter().filter(|w| w.failed.is_some()).count();
        if stuck != self.stuck {
            self.stuck = stuck;
            let why = match stuck {
                0 => String::new(),
                _ => format!(", the last one: {}", self.stuck_why),
            };
            self.journal.say(&format!("email: {stuck} stuck{why}"));
        }
        // Sin nada que mandar no se sabe si el canal sigue mal: no cuenta.
        let channel = !self.why.is_empty() && !(self.logged_in && self.waiting.is_empty());
        let bad = channel || stuck >= STUCK;
        let accepted = std::mem::take(&mut self.accepted);
        if accepted || !bad {
            self.bad_since = None;
        }
        let told = self.state.told;
        if bad {
            let mono = self.clock.mono_ms();
            let since = *self.bad_since.get_or_insert(mono);
            if !told && mono.saturating_sub(since) >= TELL_AFTER_MS {
                self.state.told = true;
                let why = if channel {
                    self.why.clone()
                } else {
                    format!("{stuck} alerts stuck, the last one: {}", self.stuck_why)
                };
                let _ = self.tell.send(format!(
                    "Email has not worked for over 1 h: {why}. The alerts keep coming here."
                ));
            }
        } else if accepted && told {
            self.state.told = false;
            let _ = self.tell.send("Email works again.".into());
        }
        if self.state.told != told {
            self.save_state();
        }
    }
}

/// Arranca el canal en su hilo, y vuelve en el acto. Si no se puede, lo dice y Telegram sigue solo.
pub fn start(email: Email, spool: Spool, max_age_s: u64, tell: Sender<String>) {
    let work = move || {
        let mut told = false;
        loop {
            let (email, spool, tell_again) = (email.clone(), spool.clone(), tell.clone());
            let ended = guarded(|| {
                let clock = SystemClock::new();
                let mut mailer = Mailer::new(email, spool, max_age_s, clock, tell_again);
                loop {
                    if !mailer.cycle() {
                        mailer.pause();
                    }
                }
            });
            // En Telegram, una vez; en el journal, todas.
            if !ended && !std::mem::replace(&mut told, true) {
                let _ = tell.send(BROKE.into());
            }
            thread::sleep(Duration::from_secs(300));
        }
    };
    if let Err(e) = thread::Builder::new().name("email".into()).spawn(work) {
        log(&format!("email: cannot start its thread: {e}"));
    }
}

// Con `abort`, un `panic!` aquí acabaría también con Telegram.
#[cfg(panic = "abort")]
compile_error!("the email thread needs panic = \"unwind\"");

/// Corre `work`; dice si acabó bien, sin romperse por un error interno.
fn guarded(work: impl FnOnce()) -> bool {
    let ended = catch_unwind(AssertUnwindSafe(work)).is_ok();
    if !ended {
        log("email: stopped by an internal error (above); it starts again in 5 min");
    }
    ended
}

/// Sin correo: lo dice en el journal y, si antes lo había, olvida desde cuándo, para que al volver
/// a encenderlo no salga lo de mientras. Los mandados en 24 h siguen contando.
pub fn off(spool: &Spool, why: &str) {
    log(&format!("email: off: {why}"));
    let mut state = State::read(spool, u64::MAX);
    if state.since.is_empty() && !state.told {
        return;
    }
    state.since.clear();
    state.told = false;
    if let Err(e) = spool.save_email_state(&state.json()) {
        log(&format!("email: cannot write state/email.json: {e}"));
    }
}

#[cfg(test)]
mod tests;
