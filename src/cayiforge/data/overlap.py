"""Compara lo que graban a la vez SOUTH y north, y dice si north graba lo mismo.

    uv run python -m cayiforge.data.overlap [--days 7] [--all]

Solo lee lo que ya trajo cada `--pull` (`servers.py`): ni se conecta a nada ni escribe. Acaba en una
línea: `READY` (sale con 0), o `NOT YET` y lo que falta (sale con 1). De ella depende apagar SOUTH,
que no tiene vuelta: **ante la duda, `NOT YET`**. Y `READY` no basta para apagarlo: los demás pasos,
en docs/caducidades.md ("Antes de jubilar SOUTH").

**Qué horas.** Las últimas 168 (7 días) en que SOUTH grabó el mark entero, y todas las de en medio:
una hora sin SOUTH no compara nada.

**El mark.** Los dos escriben las mismas líneas, pero cada uno con su hora de llegada, así que se
emparejan por lo que dicen y en orden, sin mirar la hora. Nunca son idénticos del todo: dos
conexiones sanas ven alguna foto distinta (medido entre SOUTH y el PC el 2026-12-11: de 0 a 5
mensajes por hora y lado, el 0,15 % como mucho). Se mira, en total y hora a hora:

- la cobertura de north, rehecha con las horas de llegada: la que apunta el grabador vale de más si
  su reloj salta hacia atrás (docs/servidor.md, "El grabador del mark");
- lo que solo tiene uno mientras el otro grababa: lo que north pierde, y lo que repite o inventa;
- lo que llega tarde a north, que es lo que se vería si algo de su servidor frenara al grabador.

**Las velas.** De 1m, 5m y 15m, todas las que SOUTH tiene que haber grabado ya cerradas y asentadas:
una que falte en cualquiera de los dos, o en los dos, se dice. Las de los otros intervalos solo las
graba north: que no falte ninguna. El funding, las reglas y las comisiones, que estén y al día. Si
son las de verdad lo dice el cuadre de cada `--pull` (`crosscheck.py`).
"""

import argparse
import gzip
import json
import sys
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

import pandas as pd

from cayiforge.data.bars import INTERVALS
from cayiforge.data.crosscheck import SETTLE
from cayiforge.data.quarantine import BLOCKED
from cayiforge.data.recorded import MARK_FORMAT, MARK_NAME, Candle, candle_of, end_time
from cayiforge.data.servers import NORTH, SOUTH

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
# Como el grabador: entre dos precios a más de esto, el mark no estaba seguido.
MAX_GAP_MS = 5_000
# La regla de Cayi para el mark (docs/servidor.md, "La regla del 99 %").
MIN_COVERAGE = 0.99
# Lo que puede tener uno solo en una hora mientras graban los dos: el 0,5 % de los 3600 que manda
# el canal, más del triple de lo peor medido entre dos conexiones sanas. Hora a hora, porque en
# 7 días el total taparía casi una hora entera.
MAX_ONLY = 18
# Con las horas de llegada de los dos más separadas, el reloj de uno va mal (lo medido, 0,1 s).
MAX_OFFSET_MS = 1_000
# Los que pueden llegar a north más de 1 s más tarde que a SOUTH, quitada la diferencia normal, en
# total; en una hora, `MAX_ONLY`. Medido entre conexiones sanas, 2 de 30 000. Una pasada de velas
# que frenara al mark 3 s daría el 0,3 %.
MAX_LATE = 0.001
# Lo comparado tiene que ser de ahora: si no, falta traer lo último.
MAX_AGE = pd.Timedelta("6h")
# Hasta cuándo se buscan horas buenas de SOUTH: tantas veces las pedidas.
LOOK_BACK = 4
# SOUTH graba las velas cada 4 h, más hasta 10 min de azar y lo que tarda.
SOUTH_EVERY = pd.Timedelta("4h30min")
# Lo atrasado que puede estar lo último de cada carpeta de north respecto a su último mark.
FRESH = {**{f"candles/{name}": pd.Timedelta("1h") for name in INTERVALS},
         "funding": pd.Timedelta("2h"), "meta": pd.Timedelta("26h"),
         "fees": pd.Timedelta("26h")}  # fmt: skip


@dataclass
class Prices:
    """Los precios del mark que grabó un servidor, en el orden en que los escribió."""

    times: list[int] = field(default_factory=list)  # horas de llegada, en ms
    texts: list[str] = field(default_factory=list)  # la línea entera, sin su hora
    marks: list[str] = field(default_factory=list)
    unreadable: int = 0  # líneas que no se entienden
    jumps: list[int] = field(default_factory=list)  # a qué horas (ms) el reloj saltó hacia atrás

    def add(self, line: bytes) -> None:
        """Añade una línea grabada, si es de precios. Nadie la ha mirado antes: no se fía."""
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            self.unreadable += 1
            return
        if isinstance(row, dict) and "ev" in row:
            return
        if not (isinstance(row, dict) and type(t := row.pop("t", None)) is int and "mark" in row):
            self.unreadable += 1
            return
        if self.times and t < self.times[-1] - MAX_OFFSET_MS:
            self.jumps.append(t)
        self.times.append(t)
        self.texts.append(json.dumps(row, sort_keys=True))
        self.marks.append(str(row["mark"]))

    def by_hour(self) -> dict[int, list[int]]:
        """Los índices de los precios de cada hora de llegada (en ms, en punto), en su orden."""
        found: dict[int, list[int]] = {}
        for i, t in enumerate(self.times):
            found.setdefault(t // HOUR_MS * HOUR_MS, []).append(i)
        return found


def read_prices(archive: Path, start: int, end: int) -> Prices:
    """Lee los precios de las horas selladas de `archive` que tocan [start, end], en ms."""
    prices = Prices()
    for path in sorted((archive / "marks").glob("*.jsonl.gz")):
        span = mark_file_span(path)
        if span is None or span[1] < start or span[0] > end:
            continue
        with gzip.open(path) as f:
            for line in f:
                prices.add(line)
    return prices


def mark_file_span(path: Path) -> tuple[int, int] | None:
    """La primera y la última hora (ms) de una hora sellada, por su nombre; None si no es una."""
    match = MARK_NAME.fullmatch(f"marks/{path.name}")
    if match is None:
        return None
    first, last = (
        ms(pd.to_datetime(match[key], format=MARK_FORMAT, utc=True)) for key in ("first", "last")
    )
    return first, last


def ms(time: pd.Timestamp) -> int:
    """Milisegundos desde 1970."""
    return time.value // 1_000_000


def common_span(archives: Iterable[Path]) -> tuple[int, int] | None:
    """El tramo (ms) del que todos los archivos tienen horas del mark; None si no hay ninguno."""
    spans = [[s for p in (a / "marks").glob("*.jsonl.gz") if (s := mark_file_span(p))]
             for a in archives]  # fmt: skip
    if not all(spans):
        return None
    start, end = max(min(s)[0] for s in spans), min(max(e for _, e in s) for s in spans)
    return (start, end) if start < end else None


@dataclass
class Side:
    """Una hora del mark, en un servidor."""

    covered_ms: int = 0
    messages: int = 0
    only: int = 0  # mensajes que solo tiene él, con el otro grabando
    only_marks: int = 0  # de esos, los de un mark que el otro no vio en esos segundos


@dataclass
class Hour:
    """Una hora del mark, comparada."""

    start: int  # ms
    south: Side = field(default_factory=Side)
    north: Side = field(default_factory=Side)
    same: int = 0
    offsets: list[int] = field(default_factory=list)  # hora de north menos la de SOUTH, en ms
    # Cuántos constan en north más de 1 s tarde, o antes de tiempo (su reloj, atrasado
    # tras una parada), quitada la diferencia normal.
    off: int = 0

    def is_whole(self) -> bool:
        """Dice si SOUTH grabó la hora entera: si no, no hay con qué comparar."""
        return self.south.covered_ms >= MIN_COVERAGE * HOUR_MS

    def is_same(self) -> bool:
        """Dice si lo que grabó cada uno mientras grababan los dos es lo mismo, y a su hora."""
        return max(self.south.only, self.north.only, self.off) <= MAX_ONLY


def compare_marks(south: Prices, north: Prices, start: int, end: int) -> list[Hour]:
    """Compara hora a hora los precios que llegaron en [start, end), dos horas en punto en ms."""
    hours = {h: Hour(h) for h in range(start, end, HOUR_MS)}
    for prices, side in ((south, "south"), (north, "north")):
        for t in prices.times:
            if start <= t < end:
                getattr(hours[t // HOUR_MS * HOUR_MS], side).messages += 1
        for a, b in stretches(prices.times):
            for h in range(max(a, start) // HOUR_MS * HOUR_MS, min(b, end), HOUR_MS):
                seen = min(b, h + HOUR_MS) - max(a, h)
                getattr(hours[h], side).covered_ms += max(seen, 0)
    # Hora a hora, con un margen en los bordes: un mensaje puede haber llegado a cada uno en una
    # hora distinta. Lo ya emparejado no se vuelve a mirar.
    south_by_hour, north_by_hour = south.by_hour(), north.by_hour()
    paired_south: set[int] = set()
    paired_north: set[int] = set()
    for h, hour in hours.items():
        a = south_by_hour.get(h, [])
        near = (i for x in (h - HOUR_MS, h, h + HOUR_MS) for i in north_by_hour.get(x, []))
        b = sorted(i for i in near if i not in paired_north
                   and h - MAX_GAP_MS <= north.times[i] < h + HOUR_MS + MAX_GAP_MS)  # fmt: skip
        matcher = SequenceMatcher(
            None, [south.texts[i] for i in a], [north.texts[i] for i in b], autojunk=False
        )
        for i, j, size in matcher.get_matching_blocks():
            hour.same += size
            for x, y in zip(a[i : i + size], b[j : j + size], strict=True):
                paired_south.add(x)
                paired_north.add(y)
                hour.offsets.append(north.times[y] - south.times[x])
    usual = median([offset for hour in hours.values() for offset in hour.offsets])
    for hour in hours.values():
        hour.off = sum(abs(offset - usual) > MAX_OFFSET_MS for offset in hour.offsets)
    for side, mine, other, paired in (("south", south, north, paired_south),
                                      ("north", north, south, paired_north)):  # fmt: skip
        tracked = list(stretches(other.times))
        begins = [s for s, _ in tracked]
        by_time = sorted(zip(other.times, other.marks, strict=True))
        for i, t in enumerate(mine.times):
            if i in paired or not start <= t < end:
                continue
            k = bisect_left(begins, t + 1) - 1
            if k < 0 or t > tracked[k][1]:
                continue  # el otro no grababa: ya cuenta en su cobertura
            found: Side = getattr(hours[t // HOUR_MS * HOUR_MS], side)
            found.only += 1
            low, high = (bisect_left(by_time, (t + d, "")) for d in (-MAX_GAP_MS, MAX_GAP_MS))
            found.only_marks += mine.marks[i] not in {mark for _, mark in by_time[low:high]}
    return list(hours.values())


def median(values: list[int]) -> int:
    """La mediana, sin promediar; 0 si no hay ninguno."""
    return sorted(values)[len(values) // 2] if values else 0


def stretches(times: list[int]) -> Iterable[tuple[int, int]]:
    """Los tramos seguidos: de un precio a otro sin huecos de más de `MAX_GAP_MS`."""
    if not times:
        return
    ordered = sorted(times)
    first = previous = ordered[0]
    for t in ordered[1:]:
        if t - previous > MAX_GAP_MS:
            yield first, previous
            first = t
        previous = t
    yield first, previous


@dataclass
class Candles:
    """Las velas de un intervalo que tienen que tener los dos."""

    same: int = 0
    different: list[int] = field(default_factory=list)  # aperturas, en ms
    missing_in_north: list[int] = field(default_factory=list)
    missing_in_south: list[int] = field(default_factory=list)
    missing_in_both: list[int] = field(default_factory=list)


def compare_candles(south: Path, north: Path, name: str, start: int, end: int) -> Candles:
    """Compara las velas de `name` que abren desde `start` y estaban asentadas en `end`, en ms."""
    a, b = (settled(archive, name, start) for archive in (south, north))
    result = Candles()
    for t in expected(name, start, end):
        if t in a and t in b:
            if a[t] == b[t]:
                result.same += 1
            else:
                result.different.append(t)
        elif t in a:
            result.missing_in_north.append(t)
        elif t in b:
            result.missing_in_south.append(t)
        else:
            result.missing_in_both.append(t)
    return result


def expected(name: str, start: int, end: int) -> range:
    """Las aperturas (ms) de las velas de `name` desde `start` que en `end` ya estaban asentadas."""
    step = ms_of(INTERVALS[name].delta)
    return range(-(-start // step) * step, end - step - ms_of(SETTLE) + 1, step)


def ms_of(delta: pd.Timedelta) -> int:
    """Una duración en milisegundos."""
    return int(delta / pd.Timedelta("1ms"))


def settled(archive: Path, name: str, start: int) -> dict[int, Candle]:
    """La última versión de cada vela de `name` desde `start` ya cerrada y asentada al grabarla."""
    step, settle = ms_of(INTERVALS[name].delta), ms_of(SETTLE)
    found: dict[int, Candle] = {}
    for path in sorted((archive / "candles" / name).glob("*.json.gz")):
        end = ms(end_time(path))
        if end < start:
            continue
        for raw in json.loads(gzip.decompress(path.read_bytes())):
            if raw["t"] >= start and raw["t"] + step + settle <= end:
                found[raw["t"]] = candle_of(raw)
    return found


def newest_end(folder: Path) -> pd.Timestamp | None:
    """El `<fin>` del último archivo de una carpeta; None si no hay ninguno."""
    names = sorted(p.name for p in folder.glob("*.json.gz"))
    return end_time(names[-1]) if names else None


def say(time: int) -> str:
    """Una hora en ms, para leer."""
    return f"{pd.Timestamp(time, unit='ms'):%Y-%m-%d %H:%M}"


def report(root: Path, wanted: int, every: bool, now: pd.Timestamp) -> tuple[list[str], str]:
    """Compara y enseña todo.

    :param wanted: cuántas horas hacen falta con SOUTH grabando el mark entero.
    :param every: enseña también las horas en que todo es igual.
    :returns: lo que falta para fiarse de north, y lo comparado, en una frase para la última línea.
    """
    south, north = SOUTH.archive(root), NORTH.archive(root)
    lacks = [f"{server.name} is blocked after an incident ({server.archive(root) / BLOCKED})"
             for server in (SOUTH, NORTH) if (server.archive(root) / BLOCKED).exists()]  # fmt: skip
    span = common_span((south, north))
    whole = (-(-span[0] // HOUR_MS) * HOUR_MS, span[1] // HOUR_MS * HOUR_MS) if span else (0, 0)
    if whole[0] >= whole[1]:
        pull = "scripts/record-hyperliquid.sh --pull, and again with --server north"
        return [*lacks, f"they have no whole hour of the mark in common on this PC ({pull})"], ""
    end = whole[1]
    margin = 2 * MAX_GAP_MS
    earliest = max(whole[0], end - LOOK_BACK * wanted * HOUR_MS)
    a, b = (read_prices(x, earliest - margin, end + margin) for x in (south, north))
    hours = compare_marks(a, b, earliest, end)
    good = [h.start for h in hours if h.is_whole()][-wanted:]
    if len(good) < wanted:
        lacks.append(f"{wanted - len(good)} h more with both recording: there are {len(good)} of"
                     f" {wanted} in which SOUTH recorded the whole mark")  # fmt: skip
    else:
        hours = [h for h in hours if h.start >= good[0]]
    start = hours[0].start
    print(f"compared: {len(hours)} h, from {say(start)} to {say(end)} UTC; in {len(good)} of them"
          " SOUTH recorded the whole mark")  # fmt: skip
    if now - pd.Timestamp(end, unit="ms", tz="UTC") > MAX_AGE:
        lacks.append(f"what they recorded since {say(end)} UTC: pull from both and compare again")
    lacks += report_marks(hours, a, b, every)
    until = end - ms_of(SOUTH_EVERY)
    for name in SOUTH.intervals:
        lacks += report_candles(name, compare_candles(south, north, name, start, until))
    lacks += report_only_north(north, start, end)
    missed = sum(HOUR_MS - h.north.covered_ms for h in hours) // 60_000
    said = f"{len(good)} h with both recording; in all, north missed {missed} min of the mark"
    return lacks, said


def report_marks(hours: list[Hour], south: Prices, north: Prices, every: bool) -> list[str]:
    """Enseña la tabla del mark, ya comparado, y devuelve lo que no está bien."""
    print("\nTHE MARK, by hour (coverage; messages; only in that one while the other recorded; more"
          " than 1 s late or early at north)")  # fmt: skip
    print(f"{'hour (UTC)':17} {'SOUTH':>7} {'north':>7} {'SOUTH':>6} {'north':>6} {'same':>6}"
          f" {'only I':>7} {'only f':>7} {'off':>5}")  # fmt: skip
    quiet = 0
    for h in hours:
        good = h.is_whole() and h.is_same() and h.north.covered_ms >= MIN_COVERAGE * HOUR_MS
        if good and not every:
            quiet += 1
        else:
            print(f"{say(h.start):17} {share(h.south.covered_ms, HOUR_MS):>7}"
                  f" {share(h.north.covered_ms, HOUR_MS):>7} {h.south.messages:6}"
                  f" {h.north.messages:6} {h.same:6} {h.south.only:7} {h.north.only:7}"
                  f" {h.off:5}")  # fmt: skip
    if quiet:
        print(f"{quiet} h not shown: covered by both, and the same in both (--all shows them)")
    total = HOUR_MS * len(hours)
    covered = {side: sum(getattr(h, side).covered_ms for h in hours) for side in ("south", "north")}
    only = {side: sum(getattr(h, side).only for h in hours) for side in ("south", "north")}
    marks = {side: sum(getattr(h, side).only_marks for h in hours) for side in ("south", "north")}
    same, off = sum(h.same for h in hours), sum(h.off for h in hours)
    usual = median([offset for h in hours for offset in h.offsets])
    print(f"in all: coverage {share(covered['south'], total)} SOUTH,"
          f" {share(covered['north'], total)} north; {same} messages the same; {only['south']}"
          f" only in SOUTH ({marks['south']} with a mark that north did not see) and"
          f" {only['north']} only in north ({marks['north']})")  # fmt: skip
    print(f"arrival at north minus arrival at SOUTH: {usual} ms (the median); {off} more than 1 s"
          " later or earlier than that")  # fmt: skip
    lacks = []
    # También si a SOUTH le faltó lo mismo (Hyperliquid caído): que lo vea quien vaya a apagarlo.
    if covered["north"] < MIN_COVERAGE * total:
        lacks.append(f"the mark: north covered {share(covered['north'], total)}, less than"
                     f" {MIN_COVERAGE:.0%} (SOUTH, {share(covered['south'], total)})")  # fmt: skip
    for what, wrong in (
        ("north lacks messages of SOUTH", [h for h in hours if h.south.only > MAX_ONLY]),
        ("SOUTH lacks messages of north", [h for h in hours if h.north.only > MAX_ONLY]),
        ("messages late or early at north", [h for h in hours if h.off > MAX_ONLY]),
    ):
        if wrong:
            lacks.append(f"the mark, {what} in some hours: {some([h.start for h in wrong])}")
    if off > MAX_LATE * same:
        lacks.append(f"the mark: {off} messages are more than 1 s late or early at north"
                     f" ({share(off, same)}): held back, or a wrong clock")  # fmt: skip
    if abs(usual) > MAX_OFFSET_MS:
        lacks.append(f"the clocks: the same price is {usual} ms apart: one of them is wrong")
    for name, prices in (("SOUTH", south), ("north", north)):
        jumps = [t for t in prices.jumps if t >= hours[0].start]
        if jumps or prices.unreadable:
            lacks.append(f"the mark of {name}: its clock went back {len(jumps)} times, and"
                         f" {prices.unreadable} lines cannot be read")  # fmt: skip
    return lacks


def share(part: int, total: int) -> str:
    """Un porcentaje, sin redondear nunca hacia arriba: un 98,999 no se lee como 99."""
    return f"{int(10_000 * part / total) / 100:.2f}%" if total else "-"


def some(times: list[int]) -> str:
    """Cuántas horas (en ms) hay, y cuáles son las tres primeras."""
    first = ", ".join(say(t) for t in times[:3])
    return f"{len(times)} ({first}{', …' if len(times) > 3 else ''})"


def report_candles(name: str, found: Candles) -> list[str]:
    """Cuenta las velas comparadas de un intervalo y devuelve lo que falla."""
    wrong = {"different": found.different, "missing in north": found.missing_in_north,
             "missing in SOUTH": found.missing_in_south,
             "missing in both": found.missing_in_both}  # fmt: skip
    counts = ", ".join(f"{len(times)} {what}" for what, times in wrong.items())
    print(f"\ncandles {name}: {found.same} the same, {counts}")
    lacks = [f"candles of {name}, {what}: {some(times)}" for what, times in wrong.items() if times]
    if not found.same:
        lacks.append(f"candles of {name}: there are none to compare")
    return lacks


def report_only_north(north: Path, start: int, end: int) -> list[str]:
    """Mira que lo que graba north está entero y al día en `end` (ms); devuelve lo que falta."""
    lacks = []
    for folder, limit in FRESH.items():
        newest = newest_end(north / folder)
        # Contra el mark, que siempre sigue: contra las demás carpetas, si paran todas a la vez
        # ninguna parece atrasada.
        if newest is None:
            lacks.append(f"{folder}: north has recorded nothing")
        elif end - ms(newest) > ms_of(limit):
            lacks.append(f"{folder}: the last one of north is from {newest:%Y-%m-%d %H:%M} UTC")
    for name in NORTH.intervals:
        if name not in SOUTH.intervals:
            there = settled(north, name, start)
            wanted = expected(name, start, end - ms_of(FRESH[f"candles/{name}"]))
            if missing := [t for t in wanted if t not in there]:
                lacks.append(f"candles of {name}, missing in north: {some(missing)}")
    whole_days = range(-(-start // DAY_MS) * DAY_MS, end - DAY_MS + 1, DAY_MS)
    for folder in ("meta", "fees"):  # una foto al día, que la API no vuelve a dar
        there = {path.name[:8] for path in (north / folder).glob("*.json.gz")}
        if missing := [d for d in whole_days if f"{say(d)[:10]}".replace("-", "") not in there]:
            lacks.append(f"{folder}, days without one: {some(missing)}")
    if not lacks:
        print("\nonly in north (30m, 1h, 4h, 1d, funding, rules, fees): whole, and up to date")
    return lacks


def main(argv: list[str] | None = None) -> int:
    """Lanza la comparación; 0 si north graba lo mismo que SOUTH; 1 si no, o no se sabe."""
    parser = argparse.ArgumentParser(description="Compara lo grabado por SOUTH y por north.")
    parser.add_argument("--days", type=int, default=7, help="días en común que hacen falta")
    parser.add_argument("--all", action="store_true", help="enseña también las horas iguales")
    parser.add_argument("--root", type=Path, default=Path("data/raw/hyperliquid"),
                        help="el archivo del PC")  # fmt: skip
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days: at least 1")
    lacks, said = report(args.root, args.days * 24, args.all, pd.Timestamp.now(tz="UTC"))
    if lacks:
        print("\nNOT YET: do not turn SOUTH off. What is missing:")
        for lack in lacks:
            print(f"  - {lack}")
        return 1
    print(f"\nREADY: north records the same as SOUTH ({said}). This does not turn SOUTH off yet:"
          ' the steps before that, in docs/caducidades.md, "Antes de jubilar SOUTH"')  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
