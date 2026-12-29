//! La hora: el reloj (uno falso en los tests), el `<fin>` de los nombres y el `Date` de HTTP.

use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub const HOUR_MS: i64 = 3_600_000;
const DAY_S: i64 = 86_400;
const MONTHS: [&str; 12] = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

pub trait Clock {
    /// La hora de pared, en ms Unix.
    fn now_ms(&self) -> i64;
    /// Un reloj que solo avanza, en ms: para los plazos.
    fn mono_ms(&self) -> u64;
    fn sleep_ms(&self, ms: u64);
}

/// Un instante, en los dos relojes: el de pared (ms Unix) y el que solo avanza (ms).
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Moment {
    pub wall_ms: i64,
    pub mono_ms: u64,
}

#[derive(Clone, Copy)]
pub struct SystemClock(Instant);

impl SystemClock {
    pub fn new() -> Self {
        SystemClock(Instant::now())
    }

    pub fn moment(&self) -> Moment {
        Moment {
            wall_ms: self.now_ms(),
            mono_ms: self.mono_ms(),
        }
    }
}

impl Clock for SystemClock {
    fn now_ms(&self) -> i64 {
        let since = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default();
        i64::try_from(since.as_millis()).unwrap_or(i64::MAX)
    }

    fn mono_ms(&self) -> u64 {
        u64::try_from(self.0.elapsed().as_millis()).unwrap_or(u64::MAX)
    }

    fn sleep_ms(&self, ms: u64) {
        std::thread::sleep(Duration::from_millis(ms));
    }
}

/// Escribe `s` (s Unix, UTC) como el `<fin>` de un archivo: `AAAAMMDDTHHMMSSZ`.
pub fn stamp(s: i64) -> String {
    let (y, m, d) = civil(s.div_euclid(DAY_S));
    let t = s.rem_euclid(DAY_S);
    format!(
        "{y:04}{m:02}{d:02}T{:02}{:02}{:02}Z",
        t / 3600,
        t / 60 % 60,
        t % 60
    )
}

/// Lee un `<fin>` (`AAAAMMDDTHHMMSSZ`) en s Unix; None si no es exactamente una hora posible.
pub fn parse_stamp(text: &str) -> Option<i64> {
    let b = text.as_bytes();
    if b.len() != 16 || b[8] != b'T' || b[15] != b'Z' {
        return None;
    }
    let n = |from: usize, to: usize| digits(&text.as_bytes()[from..to]);
    let day = days(n(0, 4)?, n(4, 6)?, n(6, 8)?);
    let s = day * DAY_S + n(9, 11)? * 3600 + n(11, 13)? * 60 + n(13, 15)?;
    // De vuelta: un 31 de febrero o las 25:00 darían otro texto.
    (stamp(s) == text).then_some(s)
}

/// Escribe `ms` (ms Unix) como lo lee una persona en el journal, en UTC: `AAAA-MM-DD HH:MM`.
pub fn human(ms: i64) -> String {
    let s = stamp(ms.div_euclid(1000));
    format!(
        "{}-{}-{} {}:{}",
        &s[..4],
        &s[4..6],
        &s[6..8],
        &s[9..11],
        &s[11..13]
    )
}

/// Lee un `Date` de HTTP (`Sun, 27 Dec 2026 03:36:00 GMT`) en s Unix; None si no tiene esa forma.
pub fn parse_http_date(text: &str) -> Option<i64> {
    let parts: Vec<&str> = text.split(' ').collect();
    let [_, day, month, year, time, "GMT"] = parts.as_slice() else {
        return None;
    };
    let month = MONTHS.iter().position(|m| m == month)? + 1;
    let hms: Vec<&str> = time.split(':').collect();
    let [h, m, s] = hms.as_slice() else {
        return None;
    };
    // Un segundo intercalar (:60) no vale la pena: sin Date se graba igual.
    parse_stamp(&format!("{year}{month:02}{day}T{h}{m}{s}Z"))
}

fn digits(text: &[u8]) -> Option<i64> {
    text.iter().try_fold(0, |n, c| {
        c.is_ascii_digit().then(|| n * 10 + i64::from(c - b'0'))
    })
}

/// Los días desde 1970-01-01 de una fecha del calendario gregoriano.
///
/// El algoritmo es `days_from_civil`, de Howard Hinnant ("chrono-Compatible Low-Level Date
/// Algorithms"): cuenta los años desde marzo, para que el día bisiesto caiga al final.
fn days(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let doy = (153 * ((m + 9) % 12) + 2) / 5 + d - 1;
    era * 146_097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719_468
}

/// La inversa de `days`: año, mes y día.
fn civil(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (
        yoe + era * 400 + i64::from(m <= 2),
        m,
        doy - (153 * mp + 2) / 5 + 1,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_stamp_goes_and_comes_back() {
        assert_eq!(stamp(1_794_420_000), "20261111T180000Z");
        assert_eq!(parse_stamp("20261111T180000Z"), Some(1_794_420_000));
        assert_eq!(human(1_794_420_000_000), "2026-11-11 18:00");
        // Cada día de 1999 a 2101, con sus bisiestos (2000 lo es y 2100 no).
        for day in 10_592..48_212 {
            let s = day * DAY_S + 86_399;
            assert_eq!(parse_stamp(&stamp(s)), Some(s));
        }
        assert_eq!(stamp(951_782_400), "20000229T000000Z");
        assert_eq!(stamp(4_107_542_400), "21000301T000000Z");
    }

    #[test]
    fn what_is_not_a_time_is_refused() {
        for text in [
            "",
            "20261111T180000",
            "20261131T180000Z",
            "20260229T000000Z",
            "20261111T240000Z",
            "20261111T186000Z",
            "2026111 T180000Z",
            "+0261111T180000Z",
            "२०२६",
        ] {
            assert_eq!(parse_stamp(text), None, "{text}");
        }
    }

    #[test]
    fn reads_the_date_of_http() {
        assert_eq!(
            parse_http_date("Wed, 11 Nov 2026 18:00:00 GMT"),
            Some(1_794_420_000)
        );
        for text in [
            "",
            "not a date",
            "Wed, 11 Nov 2026 18:00:00 CET",
            "Wed, 31 Nov 2026 18:00:00 GMT",
            "Wed, 11 nov 2026 18:00:00 GMT",
        ] {
            assert_eq!(parse_http_date(text), None, "{text}");
        }
    }
}
