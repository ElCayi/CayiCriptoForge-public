//! La orden `candles`: una pasada que graba las velas, el funding, las reglas y las comisiones, y
//! acaba. La lanza un temporizador cada 15 minutos.

use crate::api::{Api, OUT_OF_TIME};
use crate::clock::{Clock, HOUR_MS, human, stamp};
use crate::contract::{self, API_ROWS, COIN, INTERVALS, Interval, Previous};
use crate::ping::Check;
use crate::store::Store;

/// Lo que se vuelve a pedir del funding antes del último pago grabado.
const FUNDING_OVERLAP_MS: i64 = 2 * HOUR_MS;
/// Los pagos que da la API en una página de `fundingHistory`.
const FUNDING_PAGE_ROWS: i64 = 500;
/// Hyperliquid paga cada hora: sin pagos en esto, algo pasa.
const FUNDING_LATE_MS: i64 = 3 * HOUR_MS;
/// Lo que pesa cualquier petición, antes de contar sus filas.
const BASE_WEIGHT: u32 = 20;
/// `meta` ocupa unos 18 kB y `userFees`, 2. Se leen enteras en memoria, que puede ser 80 veces la suya.
const MAX_RULES_BYTES: usize = 256 * 1024;
/// Lo que se espera antes de volver a pedir una respuesta a la que le falta algo.
const ASK_AGAIN_MS: u64 = 10_000;
/// Un `<fin>` posterior a este reloj más esto no es de una pasada buena.
const FUTURE_S: i64 = 60;

pub struct Pass<'a> {
    pub store: &'a Store,
    pub api: Api<'a>,
    pub clock: &'a dyn Clock,
}

/// Cómo acabó una pasada, por lo que se avisa a cada check.
#[derive(Default)]
pub struct Report {
    pub candles: Outcome,
    /// `funding`, `meta` y `fees`.
    pub extras: Outcome,
}

/// Lo malo de una parte de la pasada.
#[derive(Debug, Default)]
pub struct Outcome {
    /// Lo que no se grabó: la siguiente lo vuelve a pedir, y suele arreglarse solo.
    pub failed: Vec<String>,
    /// Lo que falta en lo grabado y ninguna pasada volverá a pedir: hay que decirlo ya.
    pub lost: Vec<String>,
    /// De lo de `failed`, lo que no es de una serie sino de la pasada entera: el disco o el reloj.
    whole: Vec<String>,
}

/// Una respuesta de velas que se puede sellar.
struct Candles {
    end_s: i64,
    body: Vec<u8>,
    opens: Vec<i64>,
    missing: i64,
}

impl Pass<'_> {
    /// Graba todo lo que toca. Que una cosa falle no impide las demás.
    pub fn run(&mut self) -> Report {
        let mut report = Report::default();
        let Report { candles, extras } = &mut report;
        for interval in &INTERVALS {
            let result = self.candles(interval, candles);
            candles.add(interval.name, result.map(Some));
        }
        candles.whole = self.whole();
        let result = self.funding(extras);
        extras.add("funding", result);
        for kind in [Rules::Meta, Rules::Fees] {
            let result = self.rules(kind);
            extras.add(kind.folder(), result);
        }
        extras.whole = self.whole();
        if self.api.unchecked_clock {
            eprintln!(
                "some answers had no Date this can read: the clock was not checked with them"
            );
        }
        report
    }

    /// Lo que ha ido mal desde la última vez y no es de una serie sino de la pasada entera.
    fn whole(&mut self) -> Vec<String> {
        let found = [self.store.no_room.take(), self.api.wrong_clock.take()];
        found.into_iter().flatten().collect()
    }

    /// Graba las velas de `interval` desde la última grabada, con su solape.
    ///
    /// Sin nada grabado, o si lo último no se puede leer, pide la ventana entera. Si a la respuesta le
    /// faltan velas, la pide otra vez antes de sellar: con una sellada después, nadie pediría esas.
    ///
    /// Lo que aun así falte, a `outcome`: si lo volverá a pedir la siguiente, es un fallo que puede
    /// pasar; si no, está perdido.
    fn candles(&mut self, interval: &Interval, outcome: &mut Outcome) -> Result<String, String> {
        let folder = format!("candles/{}", interval.name);
        let previous = self.last_candles(&folder, interval)?;
        let step = interval.step_ms;
        let last = previous.as_ref().and_then(|p| p.opens.last()).copied();
        let start_ms = last.map_or(0, |last| (last - interval.overlap * step).max(0));
        let mut answer = self.ask_candles(interval, start_ms, previous.as_ref())?;
        if answer.missing > 0 {
            eprintln!(
                "{}: {} of the candles asked for did not come: asking again",
                interval.name, answer.missing
            );
            self.clock.sleep_ms(ASK_AGAIN_MS);
            // Si ahora falla, no se sella ninguna: la pasada siguiente las vuelve a pedir todas.
            let again = self.ask_candles(interval, start_ms, previous.as_ref())?;
            if again.missing <= answer.missing {
                answer = again;
            }
        }
        let Candles {
            end_s,
            body,
            opens,
            missing,
        } = answer;
        let end_ms = end_s * 1000;
        let first = contract::first_expected(interval, start_ms, end_ms);
        // Donde empezará a pedir la siguiente.
        let next = opens[opens.len() - 1] - interval.overlap * step;
        let until = contract::last_expected(interval, end_ms).min(next - step);
        let lost = contract::missing(&opens, previous.as_ref(), interval, first, until);
        // Tras un apagón más largo que la ventana, las que ya no están en ella.
        let gone = last.map_or(0, |last| ((first.min(opens[0]) - last) / step - 1).max(0));
        let mut said = Vec::new();
        if lost > 0 {
            said.push(format!(
                "the API did not give {lost} of the candles asked for, asked twice"
            ));
        }
        if gone > 0 {
            said.push(format!(
                "{gone} candles since {} UTC are older than what the API keeps",
                human(last.unwrap_or_default())
            ));
        }
        let said = (!said.is_empty()).then(|| said.join(", and "));
        let size = self.seal(Check::Candles, &folder, end_s, &body, said, outcome)?;
        if missing > lost {
            let still = missing - lost;
            outcome.fail(format!(
                "{}: recorded, but without {still} candles that the next pass will ask for again",
                interval.name
            ));
        }
        Ok(format!(
            "{} candles {} -> {} ({}), {size} bytes",
            opens.len(),
            human(opens[0]),
            human(opens[opens.len() - 1]),
            if start_ms == 0 {
                "the whole window"
            } else {
                "since the last recorded"
            },
        ))
    }

    /// Sella `body` en `folder`; si le falta algo que nadie volverá a pedir (`lost`), lo apunta antes de
    /// sellar y lo añade a `outcome`.
    fn seal(
        &self,
        check: Check,
        folder: &str,
        end_s: i64,
        body: &[u8],
        lost: Option<String>,
        outcome: &mut Outcome,
    ) -> Result<usize, String> {
        let Some(lost) = lost else {
            return self.store.seal(folder, end_s, body);
        };
        let what = folder.trim_start_matches("candles/");
        let lost = format!("{what}: recorded, but {lost}");
        let size = self.store.seal_without(check, &lost, folder, end_s, body)?;
        eprintln!("{lost}");
        outcome.lost.push(lost);
        Ok(size)
    }

    /// Pide las velas de `interval` desde `start_ms` y comprueba que la respuesta se puede sellar.
    fn ask_candles(
        &mut self,
        interval: &Interval,
        start_ms: i64,
        previous: Option<&Previous>,
    ) -> Result<Candles, String> {
        // Antes de esperar el turno, para saber cuánto pesa; después solo cambian unos segundos.
        let rows = ((self.clock.now_ms() - start_ms) / interval.step_ms + 2).min(API_ROWS);
        let weight = weight_of(rows, 60);
        self.store.check_room()?;
        let end_s = self.api.turn(weight)?;
        let end_ms = end_s * 1000;
        let payload = format!(
            r#"{{"type":"candleSnapshot","req":{{"coin":"{COIN}","interval":"{}","startTime":{start_ms},"endTime":{end_ms}}}}}"#,
            interval.name
        );
        let body = self.api.ask(&payload, weight, end_s)?;
        let opens = contract::candles(&body, interval, end_ms)?;
        self.api.weighed(weight_of(length(&opens), 60));
        if let Some(previous) = previous {
            contract::rerecords(previous, &opens, interval, end_ms)?;
        }
        let first = contract::first_expected(interval, start_ms, end_ms);
        Ok(Candles {
            missing: contract::missing(
                &opens,
                previous,
                interval,
                first,
                contract::last_expected(interval, end_ms),
            ),
            end_s,
            body,
            opens,
        })
    }

    /// Lee el último archivo de velas de `folder`; None si no hay o no se entiende.
    fn last_candles(&self, folder: &str, interval: &Interval) -> Result<Option<Previous>, String> {
        let Some(end_s) = self.store.newest(folder, self.latest_end())? else {
            return Ok(None);
        };
        let end_ms = end_s * 1000;
        let read = self.store.read(folder, end_s);
        match read.and_then(|body| contract::candles(&body, interval, end_ms)) {
            Ok(opens) => Ok(Some(Previous { end_ms, opens })),
            Err(e) => {
                eprintln!("{}: asking for the whole window: {e}", interval.name);
                Ok(None)
            }
        }
    }

    /// Graba los pagos de funding desde el último grabado, si aún falta el de esta hora.
    ///
    /// Página a página, cada una sellada antes de pedir la siguiente: la primera vez son unas 64, y si
    /// la pasada se corta o se queda sin tiempo, la siguiente sigue desde la última. Una página a la que
    /// le faltan pagos seguidos se pide otra vez antes de sellarla, como las velas; los que sigan
    /// faltando se dan por perdidos y van a `outcome`.
    fn funding(&mut self, outcome: &mut Outcome) -> Result<Option<String>, String> {
        let mut last = self.last_payment()?;
        let mut start_ms = last.map_or(contract::FUNDING_SINCE_MS, |t| t - FUNDING_OVERLAP_MS);
        let (mut pages, mut payments, mut size) = (0, 0, 0);
        let mut to_go = "";
        let mut asked_again = false;
        while last.is_none_or(|t| t < self.clock.now_ms() / HOUR_MS * HOUR_MS) {
            let rows = (self.clock.now_ms() - start_ms) / HOUR_MS + 2;
            let weight = weight_of(rows.min(FUNDING_PAGE_ROWS), 20);
            self.store.check_room()?;
            if pages > 0 {
                self.clock.sleep_ms(1000); // cada página lleva en su nombre el segundo en que se pide
            }
            let end_s = match self.api.turn(weight) {
                Err(e) if e == OUT_OF_TIME && pages > 0 => {
                    to_go = ", to be continued in the next pass";
                    break;
                }
                turn => turn?,
            };
            let payload = format!(
                r#"{{"type":"fundingHistory","coin":"{COIN}","startTime":{start_ms},"endTime":{}}}"#,
                end_s * 1000
            );
            let body = self.api.ask(&payload, weight, end_s)?;
            let times = contract::funding(&body, end_s * 1000)?;
            self.api.weighed(weight_of(length(&times), 20));
            // Sin pagos nuevos no se sella nada: ni un archivo vacío ni uno repetido.
            let Some(newest) = times
                .last()
                .copied()
                .filter(|t| last.is_none_or(|l| *t > l))
            else {
                break;
            };
            let unpaid = contract::unpaid(last, &times);
            if let Some((count, _)) = unpaid
                && !asked_again
            {
                eprintln!("funding: {count} payments did not come: asking again");
                asked_again = true;
                self.clock.sleep_ms(ASK_AGAIN_MS);
                continue;
            }
            let lost = unpaid.map(|(count, after)| {
                let after = human(after);
                format!("the API did not give {count} payments after {after} UTC")
            });
            size += self.seal(Check::Extras, "funding", end_s, &body, lost, outcome)?;
            pages += 1;
            payments += times.len();
            last = Some(newest);
            start_ms = newest + 1;
        }
        let late = last.is_none_or(|t| self.clock.now_ms() - t > FUNDING_LATE_MS);
        if late && to_go.is_empty() {
            let last = last.map_or("none ever".into(), |t| format!("{} UTC", human(t)));
            return Err(format!(
                "the API gives no new payments; the last one is {last}"
            ));
        }
        Ok((pages > 0).then(|| {
            format!(
                "{payments} payments in {pages} pages up to {}{to_go}, {size} bytes",
                human(last.unwrap_or_default())
            )
        }))
    }

    /// La hora del último pago grabado; None si no hay ninguno.
    ///
    /// Si el archivo más nuevo no se entiende, la da el anterior: volver a toda la historia por uno
    /// roto serían 64 páginas en cada pasada.
    fn last_payment(&self) -> Result<Option<i64>, String> {
        let mut up_to = self.latest_end();
        while let Some(end_s) = self.store.newest("funding", up_to)? {
            let read = self.store.read("funding", end_s);
            match read.and_then(|body| contract::funding(&body, end_s * 1000)) {
                Ok(times) if !times.is_empty() => return Ok(times.last().copied()),
                Ok(_) => eprintln!("funding: the one of {} is empty", stamp(end_s)),
                Err(e) => eprintln!("funding: using the one before: {e}"),
            }
            up_to = end_s - 1;
        }
        Ok(None)
    }

    /// Graba las reglas o las comisiones, si hoy (UTC) aún no se ha hecho.
    fn rules(&mut self, kind: Rules) -> Result<Option<String>, String> {
        let newest = self.store.newest(kind.folder(), self.latest_end())?;
        let today = &stamp(self.clock.now_ms() / 1000)[..8];
        if newest.is_some_and(|end_s| stamp(end_s).starts_with(today)) {
            return Ok(None);
        }
        self.store.check_room()?;
        let end_s = self.api.turn(BASE_WEIGHT)?;
        let answer = self.api.ask(&kind.payload(), BASE_WEIGHT, end_s)?;
        if answer.len() > MAX_RULES_BYTES {
            return Err(format!(
                "the response is {} bytes, more than {MAX_RULES_BYTES}",
                answer.len()
            ));
        }
        let body = match kind {
            Rules::Meta => contract::meta(&answer).map(|()| answer)?,
            Rules::Fees => contract::fees(&answer)?,
        };
        let size = self.store.seal(kind.folder(), end_s, &body)?;
        Ok(Some(format!("{size} bytes")))
    }

    /// El último `<fin>` que puede ser de una pasada buena, ahora.
    fn latest_end(&self) -> i64 {
        self.clock.now_ms() / 1000 + FUTURE_S
    }
}

/// Lo que se graba una vez al día.
#[derive(Clone, Copy)]
enum Rules {
    Meta,
    Fees,
}

impl Rules {
    fn folder(self) -> &'static str {
        match self {
            Rules::Meta => "meta",
            Rules::Fees => "fees",
        }
    }

    fn payload(self) -> String {
        match self {
            Rules::Meta => r#"{"type":"meta"}"#.into(),
            // `userFees` pide una cuenta, y la dirección de ceros da la tabla base. Se construye aquí:
            // escrita entera, gitleaks la toma por la de alguien.
            Rules::Fees => format!(r#"{{"type":"userFees","user":"0x{}"}}"#, "0".repeat(40)),
        }
    }
}

impl Outcome {
    /// Dice en el journal cómo fue `what`, y apunta el fallo si lo es. `None` es que no tocaba.
    fn add(&mut self, what: &str, result: Result<Option<String>, String>) {
        match result {
            Ok(None) => {}
            Ok(Some(summary)) => println!("{what}: {summary}"),
            Err(e) => self.fail(format!("{what}: NOT RECORDED: {e}")),
        }
    }

    /// Dice y apunta algo malo que la pasada siguiente puede arreglar.
    fn fail(&mut self, problem: String) {
        eprintln!("{problem}");
        self.failed.push(problem);
    }

    /// Lo que hay que decirle a Healthchecks: nada malo, lo malo, o `None` si es mejor callar.
    ///
    /// Un fallo suelto suele arreglarse solo en la pasada siguiente, y no merece un correo: se dice
    /// desde la segunda seguida. Lo perdido no se arregla: se dice a la primera, y en cada pasada
    /// hasta que el aviso llegue (`Store::told`).
    ///
    /// :param untold: lo perdido que aún no se ha dicho, de esta pasada o de otra.
    /// :param again: si la pasada anterior también fue mala.
    fn to_tell(self, untold: Vec<String>, again: bool) -> Option<Vec<String>> {
        let mut problems = untold;
        for lost in self.lost {
            if !problems.contains(&lost) {
                problems.push(lost); // no se pudo apuntar
            }
        }
        if problems.is_empty() && !self.failed.is_empty() && !again {
            return None;
        }
        problems.extend(self.failed);
        Some(problems)
    }

    /// Añade lo que la otra parte supo de la pasada entera, si esta no lo vio: puede que no le tocara
    /// pedir ni escribir nada.
    fn share(&mut self, whole: &[String]) {
        if self.whole.is_empty() {
            let said = whole.iter().map(|e| format!("the whole pass: {e}"));
            self.failed.extend(said);
        }
    }
}

impl Report {
    /// Si hubo algo malo.
    pub fn is_bad(&self) -> bool {
        [&self.candles, &self.extras]
            .iter()
            .any(|outcome| !outcome.failed.is_empty() || !outcome.lost.is_empty())
    }

    /// Todo junto, sin repetir lo de la pasada entera.
    pub fn together(self) -> Outcome {
        let Report { candles, extras } = self;
        Outcome {
            failed: [candles.failed, extras.failed].concat(),
            lost: [candles.lost, extras.lost].concat(),
            whole: Vec::new(),
        }
    }

    /// Lo que hay que decirle a cada check (`Outcome::to_tell`), cada uno con su cuenta.
    pub fn to_tell_each(mut self, store: &Store) -> [Option<Vec<String>>; 2] {
        self.candles.share(&self.extras.whole);
        self.extras.share(&self.candles.whole);
        let tell = |check: Check, outcome: Outcome| {
            let again = store.failed_again(check, !outcome.failed.is_empty());
            outcome.to_tell(store.untold(check), again)
        };
        [
            tell(Check::Candles, self.candles),
            tell(Check::Extras, self.extras),
        ]
    }

    /// Lo que hay que decirle al de las velas si es el único: todo, también lo que quedara por decirle
    /// al otro.
    pub fn to_tell_one(self, store: &Store) -> Option<Vec<String>> {
        let outcome = self.together();
        let again = store.failed_again(Check::Candles, !outcome.failed.is_empty());
        let untold = [Check::Candles, Check::Extras].map(|check| store.untold(check));
        outcome.to_tell(untold.concat(), again)
    }
}

/// Lo que pesa una respuesta de `rows` filas: 20 y 1 más por cada `per_weight`.
fn weight_of(rows: i64, per_weight: i64) -> u32 {
    BASE_WEIGHT + u32::try_from((rows + per_weight - 1) / per_weight).unwrap_or(0)
}

fn length(rows: &[i64]) -> i64 {
    i64::try_from(rows.len()).unwrap_or(i64::MAX)
}

#[cfg(test)]
#[path = "candles/tests.rs"]
mod tests;
