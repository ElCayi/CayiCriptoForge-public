//! El contrato con la ingesta del PC (docs/datos.md, "Lo de north"): qué se puede sellar.
//!
//! Lo que se sella no se borra nunca, y el PC toma por manipulación (un incidente, y bloquea) lo que
//! un grabador honrado no manda. Así que aquí se exige, antes de escribir, lo mismo que comprueba él:
//! `recorded.check_file` y `crosscheck.lost_reason` de las velas, y `extras` de lo demás. Un cambio
//! allí se copia aquí; `tests/test_cayi_recorder.py` pasa a los dos las mismas respuestas malas.

use serde_json::{Map, Value};

use crate::clock::{HOUR_MS, human};
use crate::json;
use crate::run::printable;

pub const COIN: &str = "BTC";
const MAX_NUMBER_CHARS: usize = 32;
const MAX_TRADES: u64 = 1_000_000_000_000;
/// Las velas que caben en una respuesta de la API, la abierta incluida.
pub const API_ROWS: i64 = 5000;
/// Lo que la API puede tardar en recortar su ventana (`recorded.API_LAG`).
const API_LAG_MS: i64 = 8 * 3_600_000;
const MAX_ROWS: usize = 10_000;
const MAX_FUNDING_ROWS: usize = 5_000;
/// Lo que una vela tarda en ser definitiva tras cerrar (`crosscheck.SETTLE`).
const SETTLE_MS: i64 = 15 * 60_000;
/// Lo más que puede pasar de `<fin>` a la respuesta (`crosscheck.REQUEST_DELAY`).
pub const REQUEST_DELAY_MS: i64 = 21 * 60_000;
/// El primer pago de funding de Hyperliquid es del 2023-05-12, 00:00.
pub const FUNDING_SINCE_MS: i64 = 1_683_849_600_000;
/// Hasta el 2023-06-08, 00:00, se pagaba cada 8 h; desde entonces, cada hora.
const FUNDING_HOURLY_MS: i64 = 1_686_182_400_000;
const FUNDING_AT_FIRST_MS: i64 = 8 * HOUR_MS;
/// La primera vela que da Hyperliquid, del 2020-08-19. Solo la de 1d cabe aún en la ventana de la API.
const CANDLES_SINCE_MS: i64 = 1_597_795_200_000;

pub struct Interval {
    pub name: &'static str,
    pub step_ms: i64,
    /// Velas que se vuelven a pedir antes de la última grabada: la que estaba abierta y las que
    /// Hyperliquid aún puede corregir.
    pub overlap: i64,
}

const fn interval(name: &'static str, minutes: i64, overlap: i64) -> Interval {
    Interval {
        name,
        step_ms: minutes * 60_000,
        overlap,
    }
}

/// Los siete, en el orden en que se piden: primero los que antes salen de la ventana de la API.
pub const INTERVALS: [Interval; 7] = [
    interval("1m", 1, 60),
    interval("5m", 5, 60),
    interval("15m", 15, 60),
    interval("30m", 30, 6),
    interval("1h", 60, 6),
    interval("4h", 240, 6),
    interval("1d", 1440, 6),
];

/// Comprueba que `body` es una respuesta de velas de `interval` pedida hasta `end_ms`, no vacía, y
/// devuelve la apertura (ms Unix) de cada una, en orden.
pub fn candles(body: &[u8], interval: &Interval, end_ms: i64) -> Result<Vec<i64>, String> {
    let step = interval.step_ms;
    let mut previous = end_ms - API_ROWS * step - API_LAG_MS - 1;
    let mut opens: Vec<i64> = Vec::new();
    json::each(body, |item| {
        if opens.len() == MAX_ROWS {
            return Err(format!("more than {MAX_ROWS} candles"));
        }
        let open = item
            .as_object()
            .filter(|c| possible_candle(c, interval))
            .and_then(|c| c["t"].as_i64())
            .filter(|t| previous < *t && *t <= end_ms && t % step == 0);
        let Some(open) = open else {
            return Err(format!(
                "not a possible {COIN} {} candle, in order, in a response up to {} UTC: {}",
                interval.name,
                human(end_ms),
                shown(&item)
            ));
        };
        previous = open;
        opens.push(open);
        Ok(())
    })
    .map_err(|e| said(e, body))?;
    if opens.is_empty() {
        return Err("an empty list of candles".into());
    }
    Ok(opens)
}

fn possible_candle(c: &Map<String, Value>, interval: &Interval) -> bool {
    let Some(open) = c.get("t").and_then(Value::as_i64) else {
        return false;
    };
    let close = open.checked_add(interval.step_ms - 1);
    let texts: Option<Vec<&str>> = ["o", "h", "l", "c", "v"]
        .iter()
        .map(|key| c.get(*key)?.as_str().filter(|text| is_number(text)))
        .collect();
    let Some([o, h, l, close_price, _]) = texts.as_deref() else {
        return false;
    };
    c.get("T").is_none_or(|t| t.as_i64() == close)
        && c.get("s").and_then(Value::as_str) == Some(COIN)
        && c.get("i").and_then(Value::as_str) == Some(interval.name)
        && c.get("n")
            .is_none_or(|n| n.as_u64().is_some_and(|n| n <= MAX_TRADES))
        && l.bytes().any(|b| (b'1'..=b'9').contains(&b))
        && [o, close_price].iter().all(|p| !less(p, l) && !less(h, p))
}

/// Dice si `text` es un decimal sin signo como los de la API: `50123.0`.
fn is_number(text: &str) -> bool {
    let all_digits = |t: &str| !t.is_empty() && t.bytes().all(|b| b.is_ascii_digit());
    let (whole, fraction) = text.split_once('.').unwrap_or((text, "0"));
    text.len() <= MAX_NUMBER_CHARS && all_digits(whole) && all_digits(fraction)
}

/// Dice si `a` < `b`, dos decimales de `is_number`, exactamente: sin pasar por coma flotante.
fn less(a: &str, b: &str) -> bool {
    fn parts(text: &str) -> (usize, &str, &str) {
        let (whole, fraction) = text.split_once('.').unwrap_or((text, ""));
        let whole = whole.trim_start_matches('0');
        // Con el mismo número de cifras, el orden de los textos es el de los números.
        (whole.len(), whole, fraction.trim_end_matches('0'))
    }
    parts(a) < parts(b)
}

/// Dice si `text` es una tasa: un decimal, con signo si es negativo.
fn is_rate(value: Option<&Value>) -> bool {
    value.and_then(Value::as_str).is_some_and(|text| {
        text.len() <= MAX_NUMBER_CHARS && is_number(text.strip_prefix('-').unwrap_or(text))
    })
}

/// Lo último que se grabó de un intervalo.
pub struct Previous {
    pub end_ms: i64,
    pub opens: Vec<i64>,
}

/// Comprueba que la respuesta nueva vuelve a traer lo que el archivo anterior grabó recién cerrado.
///
/// El PC lo exige: esas velas aún podían corregirse, y si el archivo siguiente no las trae, lo toma
/// por un servidor que esquiva el cuadre. Solo excusa a uno que empieza donde la ventana entera de la
/// API, tras un apagón más largo que ella (`crosscheck.lost_reason`). Por eso no sellar aquí no
/// pierde nada: la API aún tiene esas velas, y cuando deje de tenerlas, ya valdrá.
pub fn rerecords(
    previous: &Previous,
    opens: &[i64],
    interval: &Interval,
    end_ms: i64,
) -> Result<(), String> {
    let step = interval.step_ms;
    let window = window(interval, end_ms);
    let first = opens[0];
    for &t in &previous.opens {
        let closed_ago = previous.end_ms - (t + step);
        let fresh = (0..SETTLE_MS).contains(&closed_ago);
        if fresh && opens.binary_search(&t).is_err() && !(t < first && first <= window) {
            return Err(format!(
                "the response lacks the candle opening {} UTC, just closed when last recorded",
                human(t)
            ));
        }
    }
    Ok(())
}

/// Dónde empieza la ventana de la API en una respuesta hasta `end_ms`, si llega lo más tarde que vale.
fn window(interval: &Interval, end_ms: i64) -> i64 {
    let step = interval.step_ms;
    (end_ms + REQUEST_DELAY_MS).div_euclid(step) * step - (API_ROWS - 1) * step
}

/// La primera vela que tiene que traer la respuesta a una petición desde `start_ms` hasta `end_ms`.
pub fn first_expected(interval: &Interval, start_ms: i64, end_ms: i64) -> i64 {
    let step = interval.step_ms;
    let start = (start_ms + step - 1).div_euclid(step) * step;
    start.max(window(interval, end_ms)).max(CANDLES_SINCE_MS)
}

/// La última vela que tiene que traer una respuesta hasta `end_ms`: la abierta hace diez minutos o más.
/// Las de después pueden no estar aún.
pub fn last_expected(interval: &Interval, end_ms: i64) -> i64 {
    let step = interval.step_ms;
    (end_ms - 10 * 60_000).div_euclid(step) * step
}

/// Cuenta las velas que faltan de la que abre en `first` a la que abre en `last`: ni vienen en la
/// respuesta (`opens`) ni las grabó ya cerradas el archivo anterior, que esta vuelve a pedir en parte.
pub fn missing(
    opens: &[i64],
    previous: Option<&Previous>,
    interval: &Interval,
    first: i64,
    last: i64,
) -> i64 {
    let step = interval.step_ms;
    let recorded = |t: &i64| {
        previous.is_some_and(|p| t + step <= p.end_ms && p.opens.binary_search(t).is_ok())
    };
    let gone = (first..=last)
        .step_by(usize::try_from(step).expect("minutes"))
        .filter(|t| opens.binary_search(t).is_err() && !recorded(t));
    i64::try_from(gone.count()).unwrap_or(i64::MAX)
}

/// Comprueba que `body` es una página de `fundingHistory` de BTC pedida hasta `end_ms` y devuelve la
/// hora (ms Unix) de cada pago, en orden. Vacía si la API no dio ninguno: eso no se sella.
pub fn funding(body: &[u8], end_ms: i64) -> Result<Vec<i64>, String> {
    let mut previous = FUNDING_SINCE_MS - 1;
    let mut times: Vec<i64> = Vec::new();
    json::each(body, |item| {
        if times.len() == MAX_FUNDING_ROWS {
            return Err(format!("more than {MAX_FUNDING_ROWS} payments"));
        }
        let time = item
            .as_object()
            .filter(|p| {
                p.get("coin").and_then(Value::as_str) == Some(COIN)
                    && is_rate(p.get("fundingRate"))
                    && is_rate(p.get("premium"))
            })
            .and_then(|p| p.get("time")?.as_i64())
            .filter(|t| previous < *t && *t <= end_ms);
        let Some(time) = time else {
            return Err(format!(
                "not a possible {COIN} funding payment, in order, up to {} UTC: {}",
                human(end_ms),
                shown(&item)
            ));
        };
        previous = time;
        times.push(time);
        Ok(())
    })
    .map_err(|e| said(e, body))?;
    Ok(times)
}

/// Los pagos que faltan entre `last`, el último grabado, y el final de una página, si son dos seguidos
/// o más: cuántos, y tras cuál. Uno suelto falta de verdad tres veces en toda la historia.
pub fn unpaid(last: Option<i64>, times: &[i64]) -> Option<(i64, i64)> {
    let hour = |t: i64| (t + HOUR_MS / 2).div_euclid(HOUR_MS) * HOUR_MS; // alguno llegó 24 min tarde
    let mut previous = last.unwrap_or(FUNDING_SINCE_MS - FUNDING_AT_FIRST_MS);
    let mut found: Option<(i64, i64)> = None;
    for &t in times.iter().filter(|t| last.is_none_or(|last| **t > last)) {
        let every = if hour(previous) < FUNDING_HOURLY_MS {
            FUNDING_AT_FIRST_MS
        } else {
            HOUR_MS
        };
        let count = (hour(t) - hour(previous)) / every - 1;
        if count >= 2 {
            let (before, after) = found.unwrap_or((0, previous));
            found = Some((before + count, after));
        }
        previous = t;
    }
    found
}

/// Comprueba que `body` es la respuesta de `meta`, con BTC una sola vez.
pub fn meta(body: &[u8]) -> Result<(), String> {
    let meta: Value = serde_json::from_slice(body).map_err(|e| said(format!("{e}"), body))?;
    if !meta["marginTables"].is_array() {
        return Err(said(
            "not a meta response with its marginTables".into(),
            body,
        ));
    }
    let markets = meta["universe"]
        .as_array()
        .filter(|universe| universe.iter().all(Value::is_object))
        .ok_or("its universe is not a list of markets")?;
    let btc: Vec<&Value> = markets.iter().filter(|m| m["name"] == COIN).collect();
    let [btc] = btc.as_slice() else {
        return Err(format!("{} markets called {COIN}", btc.len()));
    };
    if !["szDecimals", "maxLeverage"]
        .iter()
        .all(|key| btc[*key].as_u64().is_some_and(|n| n > 0))
    {
        return Err(format!("not possible rules for {COIN}: {}", shown(btc)));
    }
    Ok(())
}

/// Saca de la respuesta de `userFees` lo que se graba, `{"feeSchedule": …}`, y lo comprueba.
///
/// Lo demás es de la cuenta, o cambia cada día (`dailyUserVlm`). Las claves salen ordenadas; las
/// tasas, tal cual, porque la API las da como texto.
pub fn fees(body: &[u8]) -> Result<Vec<u8>, String> {
    let mut answer: Value = serde_json::from_slice(body).map_err(|e| said(format!("{e}"), body))?;
    let schedule = answer
        .get_mut("feeSchedule")
        .map(Value::take)
        .filter(|schedule| schedule["tiers"].is_object())
        .ok_or("no feeSchedule with its tiers")?;
    if !["cross", "add"]
        .iter()
        .all(|key| is_rate(schedule.get(key)))
    {
        return Err("its feeSchedule has no taker (cross) or maker (add) rate".into());
    }
    let kept = Map::from_iter([("feeSchedule".to_string(), schedule)]);
    Ok(Value::Object(kept).to_string().into_bytes())
}

fn shown(value: &Value) -> String {
    printable(value.to_string().as_bytes(), 200)
}

fn said(why: String, body: &[u8]) -> String {
    format!("{why}; the response starts with {:?}", printable(body, 80))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const MIN: i64 = 60_000;
    const END: i64 = 1_794_420_000_000; // 2026-11-11 18:00:00 UTC

    fn minute() -> &'static Interval {
        &INTERVALS[0]
    }

    fn candle(t: i64) -> Value {
        json!({"t": t, "T": t + MIN - 1, "s": "BTC", "i": "1m", "o": "1.0", "c": "2.0",
               "h": "3.0", "l": "0.5", "v": "0.1", "n": 3})
    }

    fn with(changes: Value) -> Value {
        let mut c = candle(END - MIN);
        for (key, value) in changes.as_object().unwrap() {
            c[key] = value.clone();
        }
        c
    }

    fn check(rows: Value) -> Result<Vec<i64>, String> {
        candles(rows.to_string().as_bytes(), minute(), END)
    }

    #[test]
    fn takes_candles_as_the_api_gives_them() {
        assert_eq!(
            check(json!([candle(END - MIN), candle(END)])).unwrap(),
            [END - MIN, END]
        );
        // Un hueco entre dos, claves de más, sin `n` ni `T`, precios iguales y volumen cero: valen.
        let mut bare = with(json!({"o": "007", "h": "7.00", "l": "7", "c": "7.0", "v": "0.0"}));
        bare.as_object_mut().unwrap().remove("n");
        bare.as_object_mut().unwrap().remove("T");
        assert!(check(json!([candle(END - 9 * MIN), bare])).is_ok());
        assert!(check(json!([with(json!({"new": {"a": [1]}}))])).is_ok());
    }

    #[test]
    fn refuses_what_the_pc_would_refuse() {
        for (why, rows) in [
            ("empty", json!([])),
            ("not a list", json!({"error": "x"})),
            ("not an object", json!([1])),
            ("another coin", json!([with(json!({"s": "ETH"}))])),
            ("another interval", json!([with(json!({"i": "5m"}))])),
            ("opens after its end", json!([candle(END + MIN)])),
            (
                "out of its grid",
                json!([with(json!({"t": END - 1, "T": null}))]),
            ),
            ("another close", json!([with(json!({"T": END}))])),
            ("a null close", json!([with(json!({"T": null}))])),
            ("a decimal time", json!([with(json!({"t": 1.5}))])),
            ("a text time", json!([with(json!({"t": "1"}))])),
            ("repeated", json!([candle(END), candle(END)])),
            ("backwards", json!([candle(END), candle(END - MIN)])),
            ("before the window", json!([candle(END - 5481 * MIN)])),
            ("a number price", json!([with(json!({"o": 1.0}))])),
            ("no price", json!([with(json!({"o": null}))])),
            ("zero", json!([with(json!({"l": "0.00"}))])),
            ("negative", json!([with(json!({"l": "-1"}))])),
            ("exponent", json!([with(json!({"h": "1e9"}))])),
            ("half a number", json!([with(json!({"h": "3."}))])),
            ("long", json!([with(json!({"h": "3".repeat(33)}))])),
            ("low above", json!([with(json!({"l": "1.01"}))])),
            ("high below", json!([with(json!({"h": "1.99"}))])),
            ("negative volume", json!([with(json!({"v": "-0.1"}))])),
            ("negative trades", json!([with(json!({"n": -1}))])),
            ("decimal trades", json!([with(json!({"n": 1.0}))])),
            (
                "too many trades",
                json!([with(json!({"n": 1_000_000_000_001_u64}))]),
            ),
        ] {
            assert!(check(rows).is_err(), "{why}");
        }
        assert!(check(json!([candle(END - 5480 * MIN)])).is_ok()); // justo en la ventana
        let err = candles(b"<html>\x1b[31m busy", minute(), END).unwrap_err();
        assert!(err.ends_with(r#"starts with "<html> [31m busy""#), "{err}");
    }

    #[test]
    fn numbers_are_compared_exactly() {
        for (a, b) in [
            ("9", "10"),
            ("0.5", "0.51"),
            ("0.09", "0.1"),
            ("49999.99999999999999999999", "50000"),
            ("1.10", "01.2"),
        ] {
            assert!(less(a, b) && !less(b, a), "{a} < {b}");
        }
        for (a, b) in [("1.0", "1"), ("0.50", "00.5"), ("0", "0.0")] {
            assert!(!less(a, b) && !less(b, a), "{a} = {b}");
        }
    }

    #[test]
    fn what_was_just_closed_has_to_come_again() {
        let since =
            |first: i64, last: i64| -> Vec<i64> { (first..=last).step_by(60_000).collect() };
        let previous = Previous {
            end_ms: END,
            opens: since(END - 60 * MIN, END),
        };
        let next = END + 15 * MIN;
        let check = |opens: &[i64]| rerecords(&previous, opens, minute(), next);
        assert!(check(&since(END - 60 * MIN, next)).is_ok());
        // Las recién cerradas empiezan 15 min antes: la que cerró justo entonces ya es definitiva.
        assert!(check(&since(END - 15 * MIN, next)).is_ok());
        assert!(check(&since(END - 14 * MIN, next)).is_err());
        let mut holed = since(END - 60 * MIN, next);
        holed.retain(|t| *t != END - MIN);
        assert!(check(&holed).unwrap_err().contains("2026-11-11 17:59"));
        // La abierta entonces no estaba cerrada: el PC no la exige.
        holed = since(END - 60 * MIN, next);
        holed.retain(|t| *t != END);
        assert!(check(&holed).is_ok());

        // Tras un apagón más largo que la ventana, la ventana entera vale, y un trozo de ella no.
        let next = END + 6000 * MIN;
        let window = next - 4999 * MIN;
        assert!(rerecords(&previous, &since(window, next), minute(), next).is_ok());
        assert!(rerecords(&previous, &since(window + 22 * MIN, next), minute(), next).is_err());
    }

    #[test]
    fn two_payments_in_a_row_that_do_not_come_are_counted() {
        let h = HOUR_MS;
        let pays = |hours: &[i64]| hours.iter().map(|n| END + n * h + 48).collect::<Vec<_>>();
        let last = Some(END + 48);
        for (hours, want) in [
            (&[1, 2, 3][..], None),
            (&[-1, 0, 1, 2], None), // con su solape
            (&[2, 3, 5], None),     // de uno en uno, como en la historia de verdad
            (&[3, 4], Some((2, END + 48))),
            (&[1, 10, 11, 14], Some((8 + 2, END + h + 48))),
            (&[], None),
        ] {
            assert_eq!(unpaid(last, &pays(hours)), want, "{hours:?}");
        }
        // Uno que llega 24 min tarde no son dos.
        assert_eq!(unpaid(last, &[END + 2 * h + 24 * MIN, END + 4 * h]), None);
        // La historia: cada 8 h hasta el 2023-06-08, y cada hora desde entonces.
        let start = FUNDING_SINCE_MS;
        let mut all: Vec<i64> = (start..FUNDING_HOURLY_MS).step_by(28_800_000).collect();
        all.extend((0..500).map(|n| FUNDING_HOURLY_MS + n * h));
        assert_eq!(unpaid(None, &all), None);
        assert_eq!(unpaid(None, &all[3..]), Some((3, start - 8 * h)));
        all.drain(10..12);
        assert_eq!(unpaid(None, &all), Some((2, start + 9 * 8 * h)));
    }

    #[test]
    fn counts_the_candles_that_do_not_come() {
        let since =
            |first: i64, last: i64| -> Vec<i64> { (first..=last).step_by(60_000).collect() };
        let start = END - 75 * MIN;
        let first = first_expected(minute(), start, END);
        assert_eq!(first, start);
        let count =
            |opens: &[i64]| missing(opens, None, minute(), first, last_expected(minute(), END));
        assert_eq!(count(&since(start, END)), 0);
        assert_eq!(count(&since(start, END - MIN)), 0); // la abierta puede tardar
        assert_eq!(count(&since(start + 2 * MIN, END)), 2);
        assert_eq!(count(&since(start, END - 40 * MIN)), 30);
        let mut holed = since(start, END);
        holed.remove(20);
        assert_eq!(count(&holed), 1);
        // Lo que ya grabó cerrado el anterior no falta; lo que grabó abierto, sí.
        let previous = Previous {
            end_ms: start + 5 * MIN + 1000,
            opens: since(start, start + 5 * MIN),
        };
        let holed = since(start + 8 * MIN, END);
        let last = last_expected(minute(), END);
        assert_eq!(missing(&holed, Some(&previous), minute(), first, last), 3);

        // La ventana entera: 5000 con la abierta, y lo que puede tardar la respuesta.
        let whole = first_expected(minute(), 0, END);
        let from_whole =
            |opens: &[i64]| missing(opens, None, minute(), whole, last_expected(minute(), END));
        assert_eq!(whole, END + REQUEST_DELAY_MS - 4999 * MIN);
        assert_eq!(from_whole(&since(END - 4999 * MIN, END)), 0);
        assert_eq!(from_whole(&since(whole, END)), 0);
        assert_eq!(from_whole(&since(END - 99 * MIN, END)), 4879);
        // El 1d, justo tras medianoche: la vela de hoy puede no estar.
        let day = &INTERVALS[6];
        let midnight = END - 18 * 60 * MIN;
        // Su historia entera cabe en la ventana: empieza donde empieza Hyperliquid.
        assert_eq!(human(first_expected(day, 0, END)), "2020-08-19 00:00");
        let opens: Vec<i64> = (1..=6).rev().map(|d| midnight - d * day.step_ms).collect();
        let days = |end| missing(&opens, None, day, opens[0], last_expected(day, end));
        assert_eq!(days(midnight + 5 * MIN), 0);
        assert_eq!(days(midnight + 15 * MIN), 1);
    }

    #[test]
    fn a_page_of_funding() {
        let pay =
            |t: i64| json!({"coin": "BTC", "fundingRate": "-0.00061", "premium": "0.0", "time": t});
        let check = |rows: Value| funding(rows.to_string().as_bytes(), END);
        let hour = 60 * MIN;
        assert_eq!(
            check(json!([pay(END - hour), pay(END)])).unwrap(),
            [END - hour, END]
        );
        assert_eq!(check(json!([])).unwrap(), Vec::<i64>::new());
        assert!(check(json!([pay(FUNDING_SINCE_MS)])).is_ok());
        for (why, rows) in [
            ("not a list", json!({"error": "busy"})),
            ("backwards", json!([pay(END), pay(END - hour)])),
            ("repeated", json!([pay(END), pay(END)])),
            ("after its end", json!([pay(END + 1)])),
            ("before the first", json!([pay(FUNDING_SINCE_MS - 1)])),
            (
                "another coin",
                json!([{"coin": "ETH", "fundingRate": "0", "premium": "0", "time": END}]),
            ),
            (
                "a number",
                json!([{"coin": "BTC", "fundingRate": 0.1, "premium": "0", "time": END}]),
            ),
            (
                "no premium",
                json!([{"coin": "BTC", "fundingRate": "0", "time": END}]),
            ),
            (
                "long",
                json!([{"coin": "BTC", "fundingRate": "0", "premium": "1".repeat(40), "time": END}]),
            ),
        ] {
            assert!(check(rows).is_err(), "{why}");
        }
    }

    #[test]
    fn the_rules_of_btc() {
        let btc = json!({"szDecimals": 5, "name": "BTC", "maxLeverage": 40});
        let eth = json!({"szDecimals": 4, "name": "ETH", "maxLeverage": 25});
        let check = |m: Value| meta(m.to_string().as_bytes());
        assert!(check(json!({"universe": [btc, eth], "marginTables": []})).is_ok());
        for (why, m) in [
            ("a list", json!([1])),
            ("no tables", json!({"universe": [btc]})),
            ("no universe", json!({"marginTables": []})),
            (
                "not markets",
                json!({"universe": [btc, 1], "marginTables": []}),
            ),
            ("no BTC", json!({"universe": [eth], "marginTables": []})),
            (
                "two BTC",
                json!({"universe": [btc, btc], "marginTables": []}),
            ),
            (
                "not rules",
                json!({"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": "40"}],
                       "marginTables": []}),
            ),
        ] {
            assert!(check(m).is_err(), "{why}");
        }
        assert!(meta(b"<html>").is_err());
    }

    #[test]
    fn only_the_fee_table_is_kept() {
        let schedule = json!({"cross": "0.00045", "add": "-0.00001", "tiers": {"vip": []}});
        let answer = json!({"dailyUserVlm": [1], "feeSchedule": schedule, "userAddRate": "0.0"});
        let kept = fees(answer.to_string().as_bytes()).unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&kept).unwrap(),
            json!({"feeSchedule": schedule})
        );
        for (why, answer) in [
            ("the table alone", schedule.clone()),
            (
                "no tiers",
                json!({"feeSchedule": {"cross": "0.1", "add": "0.1"}}),
            ),
            (
                "no maker",
                json!({"feeSchedule": {"cross": "0.1", "tiers": {}}}),
            ),
            (
                "null",
                json!({"feeSchedule": {"cross": "0.1", "add": null, "tiers": {}}}),
            ),
            ("a list", json!([1])),
            ("nothing", json!({"feeSchedule": null})),
        ] {
            assert!(fees(answer.to_string().as_bytes()).is_err(), "{why}");
        }
    }
}
