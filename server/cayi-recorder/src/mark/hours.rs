//! La cobertura: qué parte de cada hora tuvo el mark seguido, y con qué reloj.

use std::collections::BTreeMap;

use serde_json::Value;

use super::line::{Line, What};
use crate::clock::{HOUR_MS, stamp};

/// Un tramo entre dos mensajes de la misma conexión cuenta si llegan a menos de esto. Lo mismo
/// aplicará el PC (docs/servidor.md).
pub const MAX_GAP_MS: i64 = 5000;
/// Con el reloj más desviado que esto, nada cuenta.
pub const CLOCK_TOLERANCE_MS: i64 = 1000;
/// Una comprobación buena vale esto: dos fallidas seguidas, y la cobertura deja de contar.
const CLOCK_VALID_MS: i64 = 1_500_000;

/// Lleva la cuenta hora a hora, con las líneas en el orden en que se escribieron.
///
/// Las horas son las de llegada. Un tramo que cruza la hora se reparte. Cuenta también cuántas veces
/// cambió el mark: un canal que repitiera el mismo valor pasaría por cubierto.
#[derive(Default)]
pub struct Hours {
    prev: Option<i64>,
    /// Cuándo fue la última comprobación del reloj que respondió, y si fue buena.
    clock: Option<(i64, bool)>,
    last_mark: Option<String>,
    stats: BTreeMap<i64, Stats>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Stats {
    covered_ms: i64,
    messages: u64,
    mark_changes: u64,
    max_gap_ms: i64,
    disconnects: u64,
    clock_max_skew_ms: Option<i64>,
    clock_max_rtt_ms: Option<i64>,
    clock_errors: u64,
}

impl Hours {
    pub fn feed(&mut self, line: &Line) {
        let t = line.t;
        let stats = self.stats.entry(t.div_euclid(HOUR_MS)).or_default();
        match &line.what {
            What::Price(mark) => {
                stats.messages += 1;
                if self.last_mark.is_some() && *mark != self.last_mark {
                    stats.mark_changes += 1;
                }
                self.last_mark.clone_from(mark);
                if let Some(prev) = self.prev {
                    let gap = t - prev;
                    stats.max_gap_ms = stats.max_gap_ms.max(gap);
                    if (0..=MAX_GAP_MS).contains(&gap) && self.clock_is_good(t) {
                        self.cover(prev, t);
                    }
                }
                self.prev = Some(t);
            }
            What::Clock(Some((skew, rtt))) => {
                self.clock = Some((t, skew.abs() <= CLOCK_TOLERANCE_MS));
                stats.clock_max_skew_ms = Some(max_abs(stats.clock_max_skew_ms, *skew));
                stats.clock_max_rtt_ms = Some(max_abs(stats.clock_max_rtt_ms, *rtt));
            }
            What::Clock(None) => stats.clock_errors += 1,
            What::Break(disconnect) => {
                stats.disconnects += u64::from(*disconnect);
                self.prev = None;
            }
            What::Other => {}
        }
    }

    /// Dice si en `t` el reloj está comprobado: bien, y hace poco.
    pub fn clock_is_good(&self, t: i64) -> bool {
        self.clock
            .is_some_and(|(at, good)| good && t - at <= CLOCK_VALID_MS)
    }

    /// Suma el tramo de `from` a `to` a las horas que toca.
    fn cover(&mut self, mut from: i64, to: i64) {
        while from < to {
            let hour = from.div_euclid(HOUR_MS);
            let end = to.min((hour + 1) * HOUR_MS);
            self.stats.entry(hour).or_default().covered_ms += end - from;
            from = end;
        }
    }

    /// Cierra la cuenta de `hour` (horas desde 1970): la devuelve y la olvida, con las anteriores.
    pub fn close(&mut self, hour: i64) -> Stats {
        let stats = self.stats.remove(&hour).unwrap_or_default();
        self.stats.retain(|h, _| *h > hour);
        stats
    }
}

impl Stats {
    /// La parte de la hora que está cubierta, con cuatro decimales.
    pub fn coverage(&self) -> f64 {
        #[expect(
            clippy::cast_precision_loss,
            reason = "una hora son 3,6 millones de ms"
        )]
        let exact = self.covered_ms as f64 / HOUR_MS as f64;
        format!("{exact:.4}").parse().unwrap_or(0.0)
    }

    /// La línea `hour`, que va al final del archivo de su hora.
    pub fn line(&self, hour: i64, t: i64) -> Line {
        let fields = [
            ("hour", hour_name(hour).into()),
            ("coverage", self.coverage().into()),
            ("messages", self.messages.into()),
            ("mark_changes", self.mark_changes.into()),
            ("max_gap_ms", self.max_gap_ms.into()),
            ("disconnects", self.disconnects.into()),
            ("clock_max_skew_ms", Value::from(self.clock_max_skew_ms)),
            ("clock_max_rtt_ms", Value::from(self.clock_max_rtt_ms)),
            ("clock_errors", self.clock_errors.into()),
        ];
        Line::event(t, "hour", &fields)
    }

    /// Lo mismo, para el journal y para el aviso.
    pub fn describe(&self, hour: i64) -> String {
        let ms = |n: Option<i64>| n.map_or("unknown".into(), |n| format!("{n} ms"));
        format!(
            "hour {}: coverage {:.2}%, {} messages, {} mark changes, max gap {}.{} s, \
             {} disconnects, clock skew {}, rtt {}, {} clock errors",
            hour_name(hour),
            self.coverage() * 100.0,
            self.messages,
            self.mark_changes,
            self.max_gap_ms / 1000,
            self.max_gap_ms % 1000 / 100,
            self.disconnects,
            ms(self.clock_max_skew_ms),
            ms(self.clock_max_rtt_ms),
            self.clock_errors
        )
    }
}

/// El nombre de una hora: `2026-11-15T18`.
fn hour_name(hour: i64) -> String {
    let s = stamp(hour * 3600);
    format!("{}-{}-{}", &s[..4], &s[4..6], &s[6..11])
}

/// El mayor en valor absoluto: el desvío puede ser negativo.
fn max_abs(old: Option<i64>, new: i64) -> i64 {
    old.filter(|old| new.abs() <= old.abs()).unwrap_or(new)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mark::tests::{H0, H0_MS, price};

    fn clock(t: i64, skew: i64) -> Line {
        Line::clock(t, Ok((skew, 300)))
    }

    /// Precios de `from` a `to`, cada `every` ms.
    fn stream(from: i64, to: i64, every: usize) -> impl Iterator<Item = Line> {
        (from..to).step_by(every).map(|t| price(t, "1"))
    }

    fn stats(lines: impl IntoIterator<Item = Line>) -> Stats {
        let mut hours = Hours::default();
        lines.into_iter().for_each(|line| hours.feed(&line));
        hours.close(H0)
    }

    #[test]
    fn a_full_hour_of_messages_is_covered() {
        let ten = 600_000;
        let lines = (-1..6).flat_map(|n| {
            let from = H0_MS + n * ten;
            std::iter::once(clock(from, 50)).chain(stream(from, from + ten, 1000))
        });
        let stats = stats(lines.chain(stream(H0_MS + HOUR_MS, H0_MS + HOUR_MS + 1000, 1000)));
        assert_eq!((stats.coverage(), stats.messages), (1.0, 3600));
        assert_eq!(
            stats.line(H0, 7).text,
            "{\"t\":7,\"ev\":\"hour\",\"hour\":\"2026-11-15T18\",\"coverage\":1.0,\
             \"messages\":3600,\"mark_changes\":0,\"max_gap_ms\":1000,\"disconnects\":0,\
             \"clock_max_skew_ms\":50,\"clock_max_rtt_ms\":300,\"clock_errors\":0}\n"
        );
        assert_eq!(
            stats.describe(H0),
            "hour 2026-11-15T18: coverage 100.00%, 3600 messages, 0 mark changes, max gap 1.0 s, \
             0 disconnects, clock skew 50 ms, rtt 300 ms, 0 clock errors"
        );
    }

    #[test]
    fn gaps_breaks_and_a_bad_or_stale_clock_are_not_covered() {
        let at = |s: i64| H0_MS + s * 1000;
        let half = at(1800);
        let mut lines = vec![clock(at(0), 0)];
        lines.extend(stream(at(0), at(600), 1000)); // 10 min
        lines.extend(stream(at(606), at(1200), 6000)); // 10 min con huecos de 6 s
        lines.push(Line::event(at(1200), "disconnect", &[]));
        lines.extend(stream(at(1200) + 500, half, 1000)); // 10 min, tras el corte
        lines.push(clock(half, 1500));
        lines.extend(stream(half, at(2400), 1000)); // con el reloj desviado
        lines.push(clock(at(2400), 0));
        lines.extend(stream(at(2400), at(3600), 1000));
        let stats = stats(lines);
        // 599 s del primer tramo; del tercero, hasta que caduca el reloj de H0 (a los 25 min), 299 s;
        // nada con el reloj desviado, y los 20 min del final, más el segundo que los une a él.
        assert_eq!(stats.covered_ms, (599 + 299 + 1200) * 1000);
        assert_eq!(stats.coverage(), 0.5828);
        assert_eq!((stats.max_gap_ms, stats.disconnects), (7000, 1));
        assert_eq!(stats.clock_max_skew_ms, Some(1500));
    }

    #[test]
    fn counts_how_often_the_mark_changed() {
        let marks = ["1", "1", "2", "2", "2", "3", "1"];
        let lines = (0..)
            .zip(marks)
            .map(|(i, mark)| price(H0_MS + 1000 * i, mark));
        assert_eq!(stats(lines).mark_changes, 3);
    }

    #[test]
    fn a_stretch_across_the_hour_counts_for_both() {
        let mut hours = Hours::default();
        for line in [
            clock(H0_MS - 9000, 50),
            price(H0_MS - 1500, "1"),
            price(H0_MS + 2500, "1"),
        ] {
            hours.feed(&line);
        }
        assert_eq!(hours.stats[&(H0 - 1)].covered_ms, 1500);
        assert_eq!(hours.stats[&H0].covered_ms, 2500);
        // Cerrar una olvida las de antes: no se acumulan.
        hours.close(H0);
        assert!(hours.stats.is_empty());
    }

    #[test]
    fn a_failed_check_is_counted_and_the_last_good_one_still_holds() {
        let lines = [
            clock(H0_MS, -80),
            Line::clock(H0_MS + 1, Err("no route".into())),
            price(H0_MS + 2, "1"),
            price(H0_MS + 1002, "1"),
        ];
        let stats = stats(lines);
        assert_eq!((stats.clock_errors, stats.covered_ms), (1, 1000));
        assert_eq!(stats.clock_max_skew_ms, Some(-80));
    }
}
