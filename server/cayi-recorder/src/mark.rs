//! La orden `mark`: graba sin parar el mark, el oráculo y los demás precios de BTC según los publica
//! Hyperliquid por websocket. No hay otra fuente gratuita: lo que no se graba en su momento no existe.
//!
//! Aquí está el bucle: conecta, se suscribe, escribe una línea por mensaje, sella cada hora y
//! reconecta. Lo que tarda va en otros hilos (`system`, `tls`), y la hora de llegada la pone el que lee,
//! así que ni sellar ni escribir la retrasan. Escribe lo mismo que `hl_mark_recorder.py`
//! (docs/servidor.md, "El grabador del mark"), y `golden.json` lo ata.

pub mod files;
mod hours;
mod line;
pub mod system;
mod tls;
mod ws;

use serde_json::Value;

use crate::clock::{HOUR_MS, Moment};
use crate::run::printable;
use crate::store::MIN_FREE_BYTES;
use files::Files;
use hours::{CLOCK_TOLERANCE_MS, Hours, MAX_GAP_MS};
use line::{Line, Message, What, why};
use ws::{Parser, Received};

const HOST: &str = "api.hyperliquid.xyz";
const PATH: &str = "/ws";
const SUBSCRIBE: &str =
    r#"{"method": "subscribe", "subscription": {"type": "activeAssetCtx", "coin": "BTC"}}"#;
const APP_PING: &str = r#"{"method": "ping"}"#;

/// Cada cuánto se atiende lo demás (systemd, el fin de la hora, el reloj) aunque no llegue nada.
const TICK_MS: u64 = 1000;
/// Abrir la conexión (DNS, TCP, TLS y saludo): esto por IPv4 y, si no contesta, otro tanto por IPv6.
/// openssl prueba las direcciones en orden y sin plazo: una que no responde taparía a las demás.
const CONNECT_MS: u64 = 10_000;
const FAMILIES: [&str; 2] = ["-4", "-6"];
/// El canal manda cada segundo (el mayor hueco medido, 2,16 s): tanto silencio es una conexión muerta.
const SILENCE_MS: u64 = 10_000;
/// Hyperliquid cierra la conexión si el cliente no le manda nada en 60 s.
const APP_PING_MS: u64 = 30_000;
/// Esperas entre conexiones, en s; Hyperliquid admite 30 nuevas por minuto y por IP.
const BACKOFF_S: [u64; 6] = [2, 4, 8, 16, 32, 60];
/// Una conexión que duró esto vuelve a la primera espera.
const LONG_LIVED_MS: u64 = 60_000;
const CLOCK_EVERY_MS: u64 = 600_000;
const ROOM_EVERY_MS: u64 = 60_000;
/// La unidad pide uno cada 60 s como mucho.
const WATCHDOG_EVERY_MS: u64 = 10_000;
/// Cada cuánto se avisa de que todo va bien, si en ese rato no ha faltado nada.
const PING_EVERY_MS: u64 = 300_000;
/// Una hora con menos que esto manda `/fail`.
const MIN_COVERAGE: f64 = 0.90;
/// Una hora normal ocupa unos 650 kB: mucho más es un servidor que manda de más.
const MAX_HOUR_BYTES: u64 = 32_000_000;
/// Lo que puede decir el servidor en el journal en cada conexión; en el archivo va todo.
const MAX_SAID: u32 = 20;

/// Algo que llega del servidor, con la hora en que llegó.
#[derive(Debug)]
pub enum Arrival {
    Bytes(Moment, Vec<u8>),
    /// Se cortó, y por qué. No llega nada más.
    End(Moment, String),
}

/// Una conexión abierta: bytes en los dos sentidos.
pub trait Link {
    /// Espera lo siguiente que llegue, como mucho `TICK_MS`.
    fn receive(&mut self) -> Option<Arrival>;
    /// Manda `bytes`; falla si no los aceptan enseguida.
    fn send(&mut self, bytes: &[u8]) -> Result<(), String>;
    /// La cierra y devuelve lo que tenga que decir quien la llevaba, para el journal.
    fn close(&mut self) -> String;
}

/// La respuesta a un encargo hecho en otro hilo.
pub enum Answer {
    /// La línea `clock`.
    Clock(Line),
    /// Los bytes libres del disco.
    Room(Result<u64, String>),
}

/// Todo lo que el bucle no hace él mismo. Nada de aquí lo hace esperar, salvo `sleep`.
pub trait World {
    fn now(&self) -> Moment;
    fn sleep(&self, ms: u64);
    /// Si han pedido parar (SIGTERM).
    fn stopping(&self) -> bool;
    /// Empieza a conectar con `HOST` por la familia dada (`FAMILIES`).
    fn dial(&self, family: &str) -> Result<Box<dyn Link>, String>;
    fn ask_clock(&self);
    fn ask_room(&self);
    /// La siguiente respuesta que haya llegado a lo pedido.
    fn answer(&self) -> Option<Answer>;
    /// Avisa a Healthchecks: de que todo va bien, o de lo que no.
    fn ping(&self, problems: Vec<String>);
    /// Le dice algo a systemd (`READY=1`…).
    fn notify(&self, state: &str);
    fn log(&self, text: &str);
}

/// No se puede escribir en el disco: hay que salir, y que systemd vuelva a empezar.
#[derive(Debug)]
pub struct Broken(pub String);

pub struct Recorder<'a> {
    world: &'a dyn World,
    files: Files,
    hours: Hours,
    /// La hora de lo que se está atendiendo: la de llegada de lo último, o la de ahora si no hay nada
    /// esperando. Si el bucle se atrasa, lo que apunta lleva la hora en que pasó.
    now: Moment,
    next_clock: u64,
    next_room: u64,
    next_watchdog: u64,
    /// Lo que queda libre, si es demasiado poco.
    low_room: Option<u64>,
    /// Por qué no se escriben precios ahora, si no se escriben.
    paused: Option<Paused>,
    steady: Steady,
    /// Si lo último que intentó sellar no salió, o no se podrá: entonces nada va bien, aunque grabe.
    unsealed: bool,
    /// La hora en que grabó por primera vez en su vida: empieza a medias, y eso no es un fallo.
    first_hour: Option<i64>,
    /// Lo dicho por el servidor en esta conexión.
    said: u32,
}

#[derive(Clone, Copy, PartialEq)]
enum Paused {
    Disk,
    Size,
}

/// Desde cuándo llegan precios sin huecos de más de `SILENCE_MS`, y el último aviso de que todo va bien.
#[derive(Default)]
struct Steady {
    since: u64,
    last: Option<u64>,
    pinged: u64,
}

impl Steady {
    fn price(&mut self, now: u64) {
        if !self.is_on(now) {
            self.since = now;
        }
        self.last = Some(now);
    }

    fn is_on(&self, now: u64) -> bool {
        self.last
            .is_some_and(|last| now - last.min(now) <= SILENCE_MS)
    }

    /// Dice si toca avisar: han pasado 5 min desde el último aviso y también sin huecos.
    fn is_due(&self, now: u64) -> bool {
        self.is_on(now) && now >= self.since.max(self.pinged) + PING_EVERY_MS
    }
}

/// Una conexión con el websocket ya abierto.
struct Session {
    link: Box<dyn Link>,
    parser: Parser,
    /// Lo que llegó pegado a la respuesta del saludo.
    rest: Vec<u8>,
    last_price: u64,
    last_ping: u64,
}

impl Session {
    fn send(&mut self, opcode: u8, payload: &[u8]) -> Result<(), String> {
        let frame = ws::client_frame(opcode, payload).map_err(|e| format!("OSError: {e}"))?;
        self.link.send(&frame)
    }
}

impl<'a> Recorder<'a> {
    pub fn new(world: &'a dyn World, files: Files) -> Self {
        let now = world.now();
        Recorder {
            world,
            files,
            hours: Hours::default(),
            now,
            next_clock: now.mono_ms,
            next_room: now.mono_ms,
            next_watchdog: now.mono_ms,
            low_room: None,
            paused: None,
            steady: Steady::default(),
            unsealed: false,
            first_hour: None,
            said: 0,
        }
    }

    /// Graba hasta que pidan parar; entonces sella lo pendiente. `code` es la versión instalada.
    pub fn run(&mut self, code: &str) -> Result<(), Broken> {
        let mut problems = self.seal_leftovers();
        problems.extend(self.files.check_link().err());
        self.now = self.world.now();
        self.unsealed = !problems.is_empty();
        if self.unsealed {
            // Se graba igual, en marks-tmp/: lo que no se puede sellar hoy se sella cuando se arregle.
            self.world
                .log(&format!("cannot seal: {}", problems.join("; ")));
            self.fail(problems);
        }
        if self.files.only_this_hour(self.now.wall_ms) {
            self.first_hour = Some(self.now.wall_ms.div_euclid(HOUR_MS));
        }
        let earlier = self
            .files
            .sealed_in_hour(self.now.wall_ms, |line| self.hours.feed(line));
        if let Err(e) = earlier {
            self.world
                .log(&format!("this hour's coverage starts from less: {e}"));
        }
        let pid = std::process::id();
        self.event("start", &[("code", code.into()), ("pid", pid.into())])?;
        self.world.notify("READY=1");
        let mut attempt = 0;
        while !self.world.stopping() {
            self.tick()?;
            if self.connect_and_record()? {
                attempt = 0;
            }
            self.wait(BACKOFF_S[attempt.min(BACKOFF_S.len() - 1)] * 1000)?;
            attempt += 1;
        }
        self.world.notify("STOPPING=1");
        self.event("stop", &[])?;
        let sealed = self.files.seal().map_err(Broken)?;
        let sealed = sealed.as_deref().unwrap_or("nothing");
        self.world.log(&format!("stopped; sealed {sealed}"));
        Ok(())
    }

    /// Espera `ms` sin dejar de atender lo demás, o hasta que pidan parar.
    fn wait(&mut self, ms: u64) -> Result<(), Broken> {
        self.now = self.world.now();
        let end = self.now.mono_ms + ms;
        while !self.world.stopping() && self.now.mono_ms < end {
            self.tick()?;
            self.world.sleep(TICK_MS.min(end - self.now.mono_ms));
            self.now = self.world.now();
        }
        Ok(())
    }

    /// Lo que se hace cada segundo, llegue algo o no: systemd, el reloj, el disco, el fin de la hora
    /// y el aviso.
    fn tick(&mut self) -> Result<(), Broken> {
        let now = self.now.mono_ms;
        if now >= self.next_watchdog {
            self.next_watchdog = now + WATCHDOG_EVERY_MS;
            self.world.notify("WATCHDOG=1");
        }
        while let Some(answer) = self.world.answer() {
            match answer {
                Answer::Clock(line) => {
                    let good = matches!(line.what, What::Clock(Some((skew, _)))
                        if skew.abs() <= CLOCK_TOLERANCE_MS);
                    if !good {
                        self.world.log(&format!("clock: {}", line.text.trim_end()));
                    }
                    self.record(&line)?;
                }
                Answer::Room(Ok(free)) => {
                    self.low_room = Some(free).filter(|free| *free < MIN_FREE_BYTES);
                    self.check_limits()?;
                }
                // Sin saberlo se sigue grabando: no hay otra copia de esto.
                Answer::Room(Err(e)) => self.world.log(&format!("free space unknown: {e}")),
            }
        }
        if now >= self.next_clock {
            self.next_clock = now + CLOCK_EVERY_MS;
            self.world.ask_clock();
        }
        if now >= self.next_room {
            self.next_room = now + ROOM_EVERY_MS;
            self.world.ask_room();
        }
        // Un tramo que cruza la hora cuenta para las dos: se espera a ver si llega a tiempo el
        // siguiente precio (`record`) antes de cerrarla.
        let over = |hour: i64| self.now.wall_ms >= (hour + 1) * HOUR_MS + MAX_GAP_MS;
        if self.files.hour().is_some_and(over) {
            self.close_hour(self.now.wall_ms)?;
        }
        if self.steady.is_due(now) && !self.unsealed && self.hours.clock_is_good(self.now.wall_ms) {
            self.steady.pinged = now;
            self.world.ping(Vec::new());
        }
        Ok(())
    }

    /// Escribe una línea, cerrando antes la hora en curso si es de otra.
    ///
    /// Cuenta antes de cerrar: el tramo que cruza la frontera también es de esa hora. Se cierra también
    /// si la hora va hacia atrás (el reloj saltó): si no, un archivo acumularía horas y horas. Una
    /// `clock` nunca la cierra: llega de otro hilo, con la hora de su respuesta, y en el cambio de hora
    /// la partiría en dos.
    fn record(&mut self, line: &Line) -> Result<(), Broken> {
        self.hours.feed(line);
        let other = |hour: i64| hour != line.t.div_euclid(HOUR_MS);
        if self.files.hour().is_some_and(other) && !matches!(line.what, What::Clock(_)) {
            self.close_hour(line.t)?;
        }
        self.files.append(line).map_err(Broken)?;
        if self.files.size() > MAX_HOUR_BYTES && self.paused.is_none() {
            self.check_limits()?;
        }
        Ok(())
    }

    /// Escribe una línea de evento, con la hora de lo que se está atendiendo, y la enseña.
    fn event(&mut self, ev: &str, fields: &[(&str, Value)]) -> Result<(), Broken> {
        let mut said = ev.to_string();
        for (name, value) in fields {
            let value = value.as_str().map_or(value.to_string(), Into::into);
            said += &format!(" {name}={}", printable(value.as_bytes(), 300));
        }
        self.world.log(&said);
        self.record(&Line::event(self.now.wall_ms, ev, fields))
    }

    /// Lo mismo, de algo que manda el servidor: en pausa no se escribe, y en el journal, hasta un tope.
    fn said(&mut self, ev: &str, text: Option<&str>) -> Result<(), Broken> {
        if self.paused.is_some() {
            return Ok(());
        }
        let fields: Vec<_> = text.map(|text| ("why", why(text))).into_iter().collect();
        self.said += 1;
        if self.said < MAX_SAID {
            return self.event(ev, &fields);
        }
        if self.said == MAX_SAID {
            let log = "the server says more in this connection: only in the file";
            self.world.log(log);
        }
        self.record(&Line::event(self.now.wall_ms, ev, &fields))
    }

    /// Apunta la cobertura de la hora en curso, la sella y, si algo fue mal, avisa.
    fn close_hour(&mut self, now_ms: i64) -> Result<(), Broken> {
        let Some(hour) = self.files.hour() else {
            return Ok(());
        };
        let stats = self.hours.close(hour);
        self.files
            .append(&stats.line(hour, now_ms))
            .map_err(Broken)?;
        let said = stats.describe(hour);
        let mut problems = Vec::new();
        if stats.coverage() < MIN_COVERAGE && self.first_hour != Some(hour) {
            problems.push(said.clone());
        }
        let unsealed = match self.files.seal() {
            Ok(sealed) => {
                let sealed = sealed.as_deref().unwrap_or("nothing");
                self.world.log(&format!("{said}; sealed {sealed}"));
                self.seal_leftovers()
            }
            Err(e) => {
                self.world.log(&format!("{said}; {e}"));
                vec![e]
            }
        };
        self.unsealed = !unsealed.is_empty();
        problems.extend(unsealed);
        if !problems.is_empty() {
            self.fail(problems);
        }
        // El archivo nuevo empieza vacío: si estaba parado por el tamaño, sigue ya.
        self.check_limits()
    }

    /// Avisa de lo que va mal. El siguiente aviso bueno, como pronto, a los 5 min: si no, taparía este.
    fn fail(&mut self, problems: Vec<String>) {
        self.steady.pinged = self.now.mono_ms;
        self.world.ping(problems);
    }

    /// Sella lo que quedara de antes y devuelve lo que no se pudo.
    fn seal_leftovers(&self) -> Vec<String> {
        let mut problems = Vec::new();
        for sealed in self.files.seal_leftovers() {
            match sealed {
                Ok(name) => self.world.log(&format!("sealed what was left: {name}")),
                Err(e) => {
                    self.world.log(&e);
                    problems.push(e);
                }
            }
        }
        problems
    }

    /// Deja de escribir precios con el disco casi lleno o la hora desmesurada, y lo anota; o sigue.
    fn check_limits(&mut self) -> Result<(), Broken> {
        let size = self.files.size();
        let (reason, said) = if let Some(free) = self.low_room {
            let said = format!("only {free} bytes free, below {MIN_FREE_BYTES}");
            (Some(Paused::Disk), said)
        } else if size > MAX_HOUR_BYTES {
            let said = format!("this hour already takes {size} bytes");
            (Some(Paused::Size), said)
        } else {
            (None, String::new())
        };
        if reason == self.paused {
            return Ok(());
        }
        self.paused = reason;
        match reason {
            Some(_) => self.event("paused", &[("why", said.into())]),
            None => self.event("resumed", &[]),
        }
    }

    /// Abre una conexión y graba con ella hasta que caiga; dice si duró `LONG_LIVED_MS`.
    fn connect_and_record(&mut self) -> Result<bool, Broken> {
        let mut session = match self.open()? {
            Ok(session) => session,
            Err(e) => {
                let e = why(&format!("connect failed: {e}"));
                self.event("disconnect", &[("why", e)])?;
                return Ok(false);
            }
        };
        let started = self.now.mono_ms;
        self.event("connect", &[])?;
        self.said = 0;
        let ended = self.session(&mut session)?;
        if ended == STOPPING {
            let _ = session.send(ws::CLOSE, &1000u16.to_be_bytes());
        }
        self.close(session.link.as_mut());
        self.event("disconnect", &[("why", why(&ended))])?;
        Ok(self.now.mono_ms - started >= LONG_LIVED_MS)
    }

    fn close(&self, link: &mut dyn Link) {
        let said = link.close();
        if !said.is_empty() {
            self.world.log(&format!("openssl: {said}"));
        }
    }

    /// Abre el websocket, probando IPv4 y después IPv6.
    fn open(&mut self) -> Result<Result<Session, String>, Broken> {
        let mut error = String::new();
        for family in FAMILIES {
            let mut link = match self.world.dial(family) {
                Ok(link) => link,
                Err(e) => return Ok(Err(e)),
            };
            match self.handshake(link.as_mut())? {
                Ok(rest) => {
                    return Ok(Ok(Session {
                        link,
                        parser: Parser::default(),
                        rest,
                        last_price: self.now.mono_ms,
                        last_ping: self.now.mono_ms,
                    }));
                }
                Err(Refused { why, answered }) => {
                    self.close(link.as_mut());
                    // La primera dice más: lo normal es que no haya IPv6.
                    if error.is_empty() || answered {
                        error = why;
                    }
                    if answered || self.world.stopping() {
                        break;
                    }
                }
            }
        }
        Ok(Err(error))
    }

    /// Hace el saludo por `link`; devuelve los bytes que llegaran detrás de la respuesta.
    fn handshake(&mut self, link: &mut dyn Link) -> Result<Result<Vec<u8>, Refused>, Broken> {
        self.now = self.world.now();
        let deadline = self.now.mono_ms + CONNECT_MS;
        let mut answer = Vec::new();
        let refused = |why: String, answer: &[u8]| {
            let answered = !answer.is_empty();
            Ok(Err(Refused { why, answered }))
        };
        let sent = ws::new_key()
            .map_err(|e| format!("OSError: {e}"))
            .and_then(|key| {
                link.send(ws::handshake_request(HOST, PATH, &key).as_bytes())?;
                Ok(key)
            });
        let key = match sent {
            Ok(key) => key,
            Err(e) => return refused(e, &answer),
        };
        loop {
            self.tick()?;
            match self.receive(link) {
                Some(Arrival::Bytes(_, bytes)) => {
                    answer.extend(bytes);
                    match ws::handshake_answer(&answer, &key) {
                        Ok(Some(end)) => return Ok(Ok(answer.split_off(end))),
                        Ok(None) => {}
                        Err(e) => return refused(e, &answer),
                    }
                }
                Some(Arrival::End(_, why)) => return refused(why, &answer),
                None => {}
            }
            if self.world.stopping() {
                return refused(STOPPING.into(), &answer);
            }
            if self.now.mono_ms >= deadline {
                let why = format!("TimeoutError: no websocket in {} s", CONNECT_MS / 1000);
                return refused(why, &answer);
            }
        }
    }

    /// Lo siguiente que llega; pone `now` en la hora en que llegó.
    fn receive(&mut self, link: &mut dyn Link) -> Option<Arrival> {
        let got = link.receive();
        self.now = match &got {
            Some(Arrival::Bytes(at, _) | Arrival::End(at, _)) => *at,
            None => self.world.now(),
        };
        got
    }

    /// Se suscribe y graba hasta que la conexión caiga o pidan parar; devuelve por qué acabó.
    fn session(&mut self, session: &mut Session) -> Result<String, Broken> {
        if let Err(e) = session.send(ws::TEXT, SUBSCRIBE.as_bytes()) {
            return Ok(e);
        }
        let rest = std::mem::take(&mut session.rest);
        if let Some(why) = self.bytes(session, &rest)? {
            return Ok(why);
        }
        loop {
            if self.world.stopping() {
                return Ok(STOPPING.into());
            }
            self.tick()?;
            let ended = match self.receive(session.link.as_mut()) {
                Some(Arrival::Bytes(_, bytes)) => self.bytes(session, &bytes)?,
                Some(Arrival::End(_, why)) => Some(why),
                None => None,
            };
            if let Some(why) = ended {
                // Al parar, systemd puede haber parado también a openssl.
                let stopping = self.world.stopping();
                return Ok(if stopping { STOPPING.into() } else { why });
            }
            let now = self.now.mono_ms;
            if now >= session.last_price + SILENCE_MS + 1 {
                let s = SILENCE_MS / 1000;
                return Ok(format!("TimeoutError: no BTC activeAssetCtx for {s} s"));
            }
            if now >= session.last_ping + APP_PING_MS {
                session.last_ping = now;
                if let Err(e) = session.send(ws::TEXT, APP_PING.as_bytes()) {
                    return Ok(e);
                }
            }
        }
    }

    /// Atiende unos bytes que han llegado; si con ellos acaba la conexión, dice por qué.
    fn bytes(&mut self, session: &mut Session, bytes: &[u8]) -> Result<Option<String>, Broken> {
        let mut messages = Vec::new();
        let parsed = session.parser.feed(bytes, &mut messages);
        let mut pong = None;
        for message in messages {
            match message {
                Received::Text(text) => {
                    if self.message(&text)? {
                        session.last_price = self.now.mono_ms;
                    }
                }
                Received::Ping(payload) => pong = Some(payload),
                Received::Pong => {}
                Received::Binary => {
                    let why = "ProtocolError: binary message; only text is expected";
                    return Ok(Some(why.into()));
                }
                Received::Close(code) => {
                    let code = code.map_or("None".into(), |code| code.to_string());
                    let why = format!("Closed: close frame from the server (code {code})");
                    return Ok(Some(why));
                }
            }
        }
        if let Err(e) = parsed {
            return Ok(Some(e));
        }
        // Solo al último, como permite el RFC 6455: mil pings no son mil escrituras.
        let sent = pong.map_or(Ok(()), |payload| session.send(ws::PONG, &payload));
        Ok(sent.err())
    }

    /// Escribe lo que toque de un mensaje de texto; dice si traía precios.
    fn message(&mut self, text: &[u8]) -> Result<bool, Broken> {
        match line::message(text, self.now.wall_ms) {
            Ok(Message::Prices(line)) => {
                if self.paused.is_none() {
                    self.record(&line)?;
                    self.steady.price(self.now.mono_ms);
                }
                return Ok(true);
            }
            Ok(Message::Subscribed) => self.said("subscribed", None)?,
            Ok(Message::Error(error)) => self.said("error", Some(&error))?,
            Ok(Message::Other) => {}
            Err(why) => self.said("bad", Some(&why))?,
        }
        Ok(false)
    }
}

/// Por qué no se abrió una conexión, y si llegó a contestar el servidor.
struct Refused {
    why: String,
    answered: bool,
}

const STOPPING: &str = "stopping";

#[cfg(test)]
pub mod tests;
