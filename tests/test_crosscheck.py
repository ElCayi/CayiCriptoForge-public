"""El cuadre de lo grabado con las velas oficiales: lo que cuadra pasa, lo verosímil y falso no."""

from decimal import Decimal

import pandas as pd
import pytest

from cayiforge.data import crosscheck, ledger, recorded
from cayiforge.data.bars import INTERVALS
from cayiforge.data.recorded import Suspicious

MIN = 60_000
HOUR = 60 * MIN
T0 = int(pd.Timestamp("2026-11-01", tz="UTC").timestamp() * 1000)  # un lunes a las 00:00
NOW = pd.Timestamp(T0 + 3 * 24 * HOUR, unit="ms", tz="UTC")  # tres días después
PULLED = NOW + pd.Timedelta("1h")  # cuando el PC lo trae y lo cuadra


def minute(i: int) -> dict:
    """La vela de 1m número `i` desde T0, con números que cambian de una a otra."""
    o, c = 100 + i % 7, 100 + (i + 3) % 7
    return {"t": T0 + i * MIN, "T": T0 + (i + 1) * MIN - 1, "s": "BTC", "i": "1m",
            "o": f"{o}.0", "h": f"{max(o, c) + 1}.5", "l": f"{min(o, c) - 1}.5", "c": f"{c}.0",
            "v": f"{Decimal(i % 97 + 1) / 100000:.5f}", "n": i % 13 + 1}  # fmt: skip


def official(minutes: list[dict], interval: str) -> list[dict]:
    """Las velas oficiales de `interval` que salen de `minutes`, calculadas aparte del módulo."""
    span = crosscheck.step_ms(interval)
    spans: dict[int, list[dict]] = {}
    for m in minutes:
        spans.setdefault(m["t"] // span * span, []).append(m)
    return [
        {"t": t, "T": t + span - 1, "s": "BTC", "i": interval, "o": ms[0]["o"],
         "h": str(max(Decimal(m["h"]) for m in ms)), "l": str(min(Decimal(m["l"]) for m in ms)),
         "c": ms[-1]["c"], "v": str(sum(Decimal(m["v"]) for m in ms)),
         "n": sum(m["n"] for m in ms)}
        for t, ms in sorted(spans.items())
    ]  # fmt: skip


MINUTES = [minute(i) for i in range(3 * 24 * 60)]  # tres días enteros, hasta NOW
OFFICIAL = {o: official(MINUTES, o) for o in crosscheck.OFFICIAL}
DAY = 24 * 60


def only(*intervals: str) -> dict[str, list[dict]]:
    """Las velas oficiales de solo esos intervalos, como si la API no tuviera más."""
    return {o: OFFICIAL[o] for o in intervals}


def as_recorded(
    candles: list[dict], fetched_ms: int | None = None
) -> dict[int, tuple[recorded.Candle, int]]:
    """Las velas como las deja `recorded.read_tar`: grabadas en `fetched_ms` (por defecto, NOW)."""
    fetched = fetched_ms or int(NOW.timestamp() * 1000)
    return {c["t"]: (recorded.candle_of(c), fetched) for c in candles}


def fake(i: int, **changes: object) -> list[dict]:
    """MINUTES con la vela `i` cambiada."""
    candles = [dict(m) for m in MINUTES]
    candles[i].update(changes)
    return candles


def check(candles: list[dict], official: dict[str, list[dict]]) -> crosscheck.Coverage:
    return crosscheck.verify({"1m": as_recorded(candles)}, official, PULLED)["1m"]


def test_what_adds_up_passes_and_says_how_much_was_checked() -> None:
    cov = check(MINUTES, OFFICIAL)
    assert cov.closed == len(MINUTES)
    # Las del último cuarto de hora están recién cerradas al grabarlas: se podrán otro día.
    assert cov.verified == {"1m": len(MINUTES) - 15}
    assert (cov.fresh, cov.incomplete, cov.no_official) == (15, 0, 0)
    # Las cuadradas, cada una con el `fin` del archivo del que sale: lo que puede usar la ingesta.
    assert cov.sources == {m["t"]: int(NOW.timestamp() * 1000) for m in MINUTES[:-15]}


def test_a_plausible_but_false_candle_is_caught_one_to_one() -> None:
    more = f"{Decimal(MINUTES[600]['v']) + Decimal('0.00001'):.5f}"  # una centésima de milésima
    with pytest.raises(Suspicious, match="1m span opening 2026-11-01 10:00"):
        check(fake(600, v=more), OFFICIAL)


@pytest.mark.parametrize(
    "level, field, value",
    [("5m", "v", "0.5"), ("15m", "h", "110.5"), ("30m", "l", "90.5"), ("1h", "n", 99),
     ("4h", "o", "99.0"), ("1d", "c", "99.0")],
)  # fmt: skip
def test_beyond_the_1m_window_it_adds_them_up(level: str, field: str, value: object) -> None:
    # La vela cambiada abre o cierra su tramo, o es su extremo: el agregado cambia.
    i = 0 if field == "o" else DAY - 1 if field == "c" else 61
    assert list(check(MINUTES, only(level)).verified) == [level]
    with pytest.raises(Suspicious, match=f"1m candles for the {level} span"):
        check(fake(i, **{field: value}), only(level))


def test_the_finest_official_interval_that_covers_a_span_is_used() -> None:
    # La API ya no tiene los 1h del primer día: esas horas se cuadran con 4h.
    cov = check(MINUTES, {"1h": OFFICIAL["1h"][24:], "4h": OFFICIAL["4h"]})
    assert cov.verified == {"4h": DAY, "1h": 2 * DAY - 60}


def test_inside_a_span_only_its_totals_are_seen() -> None:
    # El límite: un cierre intermedio cambiado, sin tocar extremos ni totales, no se ve en 1h.
    hidden = fake(61, c=MINUTES[61]["o"])
    assert check(hidden, only("1h")).verified["1h"] > 0
    with pytest.raises(Suspicious):  # pero sí con las de 1m, mientras la API las tenga
        check(hidden, OFFICIAL)


def test_a_gap_in_the_recordings_leaves_its_span_unchecked() -> None:
    gappy = MINUTES[:100] + MINUTES[101:]  # falta el minuto 100: la hora 01:00 está incompleta
    cov = check(gappy, only("1h", "4h", "1d"))
    assert cov.incomplete == 59  # sus compañeras de hora (y de 4h y de día)
    assert cov.fresh == 60  # la última hora, que aún no es definitiva
    assert cov.verified == {"1h": len(gappy) - 59 - 60}


def test_no_official_candle_is_said() -> None:
    cov = check(MINUTES, {"1h": []})
    assert cov.no_official == len(MINUTES) - 15 and not cov.verified


def test_recorded_hours_are_compared_one_to_one() -> None:
    hours = [dict(c, i="1h") for c in OFFICIAL["1h"]]
    cov = crosscheck.verify({"1h": as_recorded(hours)}, OFFICIAL, NOW)["1h"]
    assert cov.verified == {"1h": len(hours) - 1}  # la última cerró justo en NOW
    hours[5] = {**hours[5], "c": str(Decimal(hours[5]["c"]) + 1)}
    with pytest.raises(Suspicious, match="1h candles for the 1h span"):
        crosscheck.verify({"1h": as_recorded(hours)}, OFFICIAL, NOW)


def test_only_the_newest_recording_may_hold_just_closed_candles() -> None:
    # B2-a: lo recién cerrado al grabarlo se regraba en el siguiente archivo (el solape). Si un
    # archivo más viejo es el único que lo tiene, nunca llegaría a cuadrarse: es un incidente.
    older = int(NOW.timestamp() * 1000) - DAY * MIN
    first = as_recorded(MINUTES[: 2 * DAY], older)  # su último cuarto de hora, fresco
    honest = first | as_recorded(MINUTES[2 * DAY - 60 :])  # el siguiente lo regraba
    assert crosscheck.verify({"1m": honest}, OFFICIAL, PULLED)["1m"].fresh == 15
    evasive = first | as_recorded(MINUTES[2 * DAY + 60 :])  # el siguiente se lo salta
    with pytest.raises(Suspicious, match="only just closed when recorded"):
        crosscheck.verify({"1m": evasive}, OFFICIAL, PULLED)


OUTAGE_END = 5200  # el minuto, desde T0, en que el servidor vuelve a grabar tras el apagón
WHOLE = OUTAGE_END - (recorded.API_ROWS - 1)  # donde empieza entonces la ventana de la API
LOST = {T0 + i * MIN for i in range(85, 100)}  # recién cerradas en el archivo de antes


Recordings = tuple[dict[int, tuple[recorded.Candle, int]], dict[str, dict[int, int | None]]]


def recordings(*files: tuple[int, list[int] | None]) -> Recordings:
    """Archivos de 1m: por cada uno, el minuto de su última vela y sus minutos (None: ignorado).

    Minutos desde T0; la última vela de cada archivo, abierta medio minuto.

    :returns: las velas como `recorded.Pull.candles` y `recorded.Pull.starts` de 1m.
    """
    versions: dict[int, tuple[recorded.Candle, int]] = {}
    starts: dict[int, int | None] = {}
    for last, minutes in files:
        fin = T0 + last * MIN + MIN // 2
        starts[fin] = None if minutes is None else T0 + minutes[0] * MIN
        versions |= as_recorded([minute(i) for i in minutes or []], fin)
    return versions, {"1m": starts}


BEFORE = (100, list(range(101)))  # el archivo de antes: no le da tiempo a cuadrar 85 a 99


def after_outage(first: int, end: int = OUTAGE_END, missing: tuple[int, ...] = ()) -> Recordings:
    """`BEFORE` y, tras un apagón, otro archivo de `first` a `end`, sin los minutos `missing`."""
    return recordings(BEFORE, (end, [i for i in range(first, end + 1) if i not in missing]))


def fin_name(last: int) -> str:
    """El nombre del archivo de 1m de `recordings` cuya última vela abre en el minuto `last`."""
    return ledger.file_name("1m", T0 + last * MIN + MIN // 2)


def outage_official(*levels: str) -> dict[str, list[dict]]:
    """Las velas oficiales de `levels` hasta el final del segundo archivo de `after_outage`."""
    minutes = [minute(i) for i in range(OUTAGE_END + 1)]
    return {o: official(minutes, o) for o in levels}


AFTER_OUTAGE = pd.Timestamp(T0 + (OUTAGE_END + 60) * MIN, unit="ms", tz="UTC")


def test_an_outage_longer_than_the_api_window_is_innocent_and_its_candles_unused() -> None:
    # TM-1: el servidor se apagó más que la ventana de la API (en 1m, ~3,5 días). El archivo de
    # después trae la ventana entera, que ya no llega a lo recién cerrado del de antes: ningún
    # grabador honrado podía volver a grabarlo. Como el 2026-12-07, vela a vela.
    versions, starts = after_outage(WHOLE)
    cov = crosscheck.verify({"1m": versions}, outage_official("1m"), AFTER_OUTAGE, None, starts)
    cov = cov["1m"]
    assert (cov.outage, cov.fresh) == (15, 15)  # las del final del segundo, frescas
    assert not LOST & cov.sources.keys()  # aunque la oficial las tenga, no se usan
    assert T0 + 84 * MIN in cov.sources
    # La línea del pull nombra el apagón: cuáles, y el archivo con que volvió.
    assert str(cov).endswith(
        "; 15 just closed when recorded and never recorded again: 15 from 2026-11-01 01:25 to "
        "2026-11-01 01:39 UTC, gone from the API's window when the server recorded again (an "
        f"outage: {fin_name(OUTAGE_END)} starts at 2026-11-01 03:21 UTC)"
    )
    # Si la 1m oficial ya no las tiene, su tramo queda incompleto para siempre: no se usa nada
    # de él, tampoco las que sí se habían cuadrado al grabarse (75 a 84).
    cov = crosscheck.verify({"1m": versions}, outage_official("15m"), AFTER_OUTAGE, None, starts)
    cov = cov["1m"]
    assert not set(range(T0 + 75 * MIN, T0 + 100 * MIN, MIN)) & cov.sources.keys()
    assert T0 + 74 * MIN in cov.sources
    # 75 a 84, y 201 a 209 (su tramo empieza antes del archivo); frescas, las 15 del final y las
    # 10 cuadrables de su tramo.
    assert (cov.incomplete, cov.fresh, cov.outage) == (10 + 9, 15 + 10, 15)
    # Sin saber dónde empieza cada archivo, sigue siendo un incidente.
    with pytest.raises(Suspicious, match="01:25 UTC was only just closed when recorded"):
        crosscheck.verify({"1m": versions}, outage_official("1m"), AFTER_OUTAGE)


@pytest.mark.parametrize(
    "first, end",
    [
        (WHOLE, OUTAGE_END - 100),  # empieza como tras el apagón, pero acaba antes: no es entera
        (101, 300),  # empieza justo después y trae poco: un hueco fingido
    ],
)
def test_a_next_file_that_starts_late_without_the_whole_window_is_an_incident(
    first: int, end: int
) -> None:
    versions, starts = after_outage(first, end)
    now = pd.Timestamp(T0 + (end + 60) * MIN, unit="ms", tz="UTC")
    with pytest.raises(Suspicious, match="only just closed when recorded, yet no newer"):
        crosscheck.verify({"1m": versions}, outage_official("1m"), now, None, starts)


def test_only_the_next_file_can_excuse_the_candles() -> None:
    # Uno corto que empieza después y no las trae, y luego otro con la ventana entera: el corto
    # pudo traerlas, así que es un incidente aunque el último sí fuera un apagón.
    short = (400, list(range(150, 401)))
    whole = (5400, list(range(5400 - (recorded.API_ROWS - 1), 5401)))
    versions, starts = recordings(BEFORE, short, whole)
    now = pd.Timestamp(T0 + 5460 * MIN, unit="ms", tz="UTC")
    with pytest.raises(Suspicious, match="01:25 UTC was only just closed when recorded"):
        crosscheck.verify({"1m": versions}, outage_official("1m"), now, None, starts)


def test_a_whole_window_starting_among_the_fresh_ones_loses_only_those_before() -> None:
    versions, starts = after_outage(92, 92 + recorded.API_ROWS - 1)
    now = pd.Timestamp(T0 + (92 + recorded.API_ROWS + 60) * MIN, unit="ms", tz="UTC")
    cov = crosscheck.verify({"1m": versions}, outage_official("1m"), now, None, starts)["1m"]
    assert cov.outage == 7 and "7 from 2026-11-01 01:25 to 2026-11-01 01:31 UTC" in str(cov)
    assert {T0 + 91 * MIN, T0 + 92 * MIN} & cov.sources.keys() == {T0 + 92 * MIN}


def test_candles_only_an_ignored_file_would_have_recorded_again_are_lost_not_an_incident() -> None:
    # I1: el único archivo que regrababa lo recién cerrado del de antes se ignoró al desbloquear
    # (lo decide una persona). Sin esto, cada pull siguiente sería un incidente sin salida.
    after = (540, list(range(480, 541)))
    versions, starts = recordings(BEFORE, (300, None), after)
    now = pd.Timestamp(T0 + 600 * MIN, unit="ms", tz="UTC")
    cov = crosscheck.verify({"1m": versions}, outage_official("1m"), now, None, starts)["1m"]
    assert cov.outage == 15 and not LOST & cov.sources.keys()
    assert (
        "15 from 2026-11-01 01:25 to 2026-11-01 01:39 UTC, which only "
        f"{fin_name(300)} would have recorded again, and it was ignored"
    ) in str(cov)
    # Si el ignorado no es el siguiente, no excusa nada: el siguiente pudo traerlas.
    versions, starts = recordings(BEFORE, (300, list(range(200, 301))), (540, None))
    with pytest.raises(Suspicious, match="01:25 UTC was only just closed when recorded"):
        crosscheck.verify({"1m": versions}, outage_official("1m"), now, None, starts)


def test_a_whole_window_that_should_hold_the_candle_and_does_not_is_an_incident() -> None:
    # El siguiente archivo empieza antes de la vela 90 (el solape) y trae la ventana entera,
    # pero le falta: pudo grabarla y no lo hizo.
    versions, starts = after_outage(60, 60 + recorded.API_ROWS - 1, missing=(90,))
    now = pd.Timestamp(T0 + (60 + recorded.API_ROWS + 60) * MIN, unit="ms", tz="UTC")
    with pytest.raises(Suspicious, match="01:30 UTC was only just closed when recorded"):
        crosscheck.verify({"1m": versions}, outage_official("1m"), now, None, starts)


def test_the_whole_window_ends_exactly_at_its_edge() -> None:
    # Entera: `API_ROWS` velas contando la abierta en su `fin`, y la ventana pudo correrse hasta
    # `REQUEST_DELAY` antes de que la API respondiera (con el fin a medio minuto, 21 velas).
    slack = int(crosscheck.REQUEST_DELAY / pd.Timedelta("1min"))
    versions, starts = after_outage(WHOLE + slack)
    cov = crosscheck.verify({"1m": versions}, outage_official("1m"), AFTER_OUTAGE, None, starts)
    assert cov["1m"].outage == 15
    versions, starts = after_outage(WHOLE + slack + 1)
    with pytest.raises(Suspicious, match="only just closed when recorded"):
        crosscheck.verify({"1m": versions}, outage_official("1m"), AFTER_OUTAGE, None, starts)


def test_a_recording_from_the_future_closes_nothing_early() -> None:
    # B2-d: con un `fin` 9 min en el futuro, lo cerrado según él pero no hace SETTLE según el PC
    # ni se cuenta ni se cuadra.
    future = int((NOW + pd.Timedelta("9min")).timestamp() * 1000)
    cov = crosscheck.verify({"1m": as_recorded(MINUTES, future)}, OFFICIAL, NOW)["1m"]
    assert cov.closed == len(MINUTES) - 15
    assert max(cov.sources) + MIN <= int((NOW - crosscheck.SETTLE).timestamp() * 1000)


def test_no_recorded_candle_can_meet_the_odd_official_day() -> None:
    # El 1d oficial del 2025-04-20 solo cubre de 08:00 a 24:00: nada grabado y agregado cuadraría
    # con él. El suelo de lo grabado deja fuera ese día en todos los intervalos que se graban.
    day = int(pd.Timestamp("2025-04-20", tz="UTC").timestamp() * 1000)
    floor_ms = int(recorded.RECORDING_SINCE.timestamp() * 1000)
    for name in recorded.RECORDED_INTERVALS:
        reach = int(recorded.window(INTERVALS[name]) / pd.Timedelta("1ms"))
        assert floor_ms - reach > day + DAY * MIN


def changed_official(level: str, i: int, **changes: object) -> dict[str, list[dict]]:
    """Las velas oficiales de `level` con la número `i` cambiada (Hyperliquid la ha corregido)."""
    candles = [dict(c) for c in OFFICIAL[level]]
    candles[i].update(changes)
    return {level: candles}


def test_a_pinned_span_hyperliquid_changed_is_a_note_not_an_incident() -> None:
    # aj3: ya cuadradas en un pull aceptado, del mismo archivo sin cambiar. La oficial ya no da lo
    # mismo: Hyperliquid la ha cambiado, y vale la versión cuadrada entonces.
    pinned = {"1m": {m["t"] for m in MINUTES[60:120]}}
    truth = changed_official("1h", 1, v="0.5")
    cov = crosscheck.verify({"1m": as_recorded(MINUTES)}, truth, PULLED, pinned)["1m"]
    assert cov.changed == 60
    (change,) = cov.changes
    assert "the official 1h candle opening 2026-11-01 01:00 UTC no longer adds up" in change
    assert "is now 104.0/107.5/99.5/103.0 V0.5 n425" in change  # y qué cambió
    assert change.endswith("the version first checked is the one used.")  # M2: no la de ahora
    assert not any(t in cov.sources for t in pinned["1m"])  # nada se cuadra de nuevo
    assert cov.verified == {"1h": len(MINUTES) - 60 - 60}  # la última hora, fresca
    assert "60 checked before, and no longer adding up to their official candle" in str(cov)


def test_a_span_with_one_candle_not_pinned_is_still_an_incident() -> None:
    # Las fijadas no tapan una vela sin cuadrar del mismo tramo.
    pinned = {"1m": {m["t"] for m in MINUTES[60:120]} - {MINUTES[119]["t"]}}
    with pytest.raises(Suspicious, match="1m candles for the 1h span opening 2026-11-01 01:00"):
        crosscheck.verify(
            {"1m": as_recorded(MINUTES)}, changed_official("1h", 1, v="0.5"), PULLED, pinned
        )


def test_an_incident_names_only_the_files_of_the_candles_not_pinned() -> None:
    # I1 (revisor-grabador-2): una vela fijada no es la causa de que el tramo no cuadre; su
    # archivo se dice aparte y no es de los que se pueden ignorar.
    pinned = {"1m": {m["t"] for m in MINUTES[60:119]}}
    later = int(NOW.timestamp() * 1000) + 30 * MIN
    versions = as_recorded(MINUTES[:119]) | as_recorded(MINUTES[119:], later)
    with pytest.raises(crosscheck.Mismatch) as caught:
        crosscheck.verify({"1m": versions}, changed_official("1h", 1, v="0.5"), PULLED, pinned)
    first, second = (ledger.file_name("1m", t) for t in (int(NOW.timestamp() * 1000), later))
    assert caught.value.files == {second: [MINUTES[119]["t"]]}
    assert f"(from {second}; checked before: {first})" in str(caught.value)


def test_an_incident_shows_every_span_that_does_not_add_up() -> None:
    # Para decidir qué ignorar hay que verlos todos, no solo el primero; también de otro intervalo.
    later = int(NOW.timestamp() * 1000) + 30 * MIN
    minutes = as_recorded(fake(600, v="0.5")) | as_recorded(fake(1500, v="0.5")[1500:], later)
    hours = [dict(c, i="1h") for c in OFFICIAL["1h"]]
    hours[5] = {**hours[5], "c": "99.0"}
    with pytest.raises(crosscheck.Mismatch) as caught:
        crosscheck.verify({"1m": minutes, "1h": as_recorded(hours)}, OFFICIAL, PULLED)
    reason = str(caught.value)
    assert reason.startswith("3 spans do not add up:")
    for span in ("1m span opening 2026-11-01 10:00", "1m span opening 2026-11-02 01:00",
                 "1h span opening 2026-11-01 05:00"):  # fmt: skip
        assert span in reason
    first, second = (ledger.file_name("1m", t) for t in (int(NOW.timestamp() * 1000), later))
    hour_file = ledger.file_name("1h", int(NOW.timestamp() * 1000))
    assert caught.value.files == {
        first: [MINUTES[600]["t"]],
        second: [MINUTES[1500]["t"]],
        hour_file: [hours[5]["t"]],
    }
    assert reason.endswith(f"come from {hour_file}, {first}, {second}")


def test_a_pinned_span_that_still_adds_up_is_checked_as_ever() -> None:
    pinned = {"1m": {m["t"] for m in MINUTES}}
    cov = crosscheck.verify({"1m": as_recorded(MINUTES)}, only("1h"), PULLED, pinned)["1m"]
    assert cov.changed == 0 and cov.verified == {"1h": len(MINUTES) - 60}


def real(when: str, ohlc: str, v: str, n: int, interval: str = "1m") -> dict:
    """Una vela de verdad de Hyperliquid, como la da `candleSnapshot`."""
    t = int(pd.Timestamp(when, tz="UTC").timestamp() * 1000)
    o, h, low, c = ohlc.split("/")
    step = crosscheck.step_ms(interval)
    return {"t": t, "T": t + step - 1, "s": "BTC", "i": interval,
            "o": o, "h": h, "l": low, "c": c, "v": v, "n": n}  # fmt: skip


# Los dos tramos en que el primer minuto no tuvo operaciones (incidente del --pull del
# 2026-11-16): su 1m viene plana al cierre anterior, pero la 5m abre con la primera operación.
# Cada uno: la 1m anterior, las cinco del tramo, la 5m anterior y la del tramo.
QUIET_SPANS = {
    "2026-11-12 10:45": (
        [real("2026-11-12 10:44", "73474.0/73474.0/73474.0/73474.0", "0.0", 0),
         real("2026-11-12 10:45", "73474.0/73474.0/73474.0/73474.0", "0.0", 0),
         real("2026-11-12 10:46", "73473.0/73473.0/73470.0/73470.0", "0.69417", 6),
         real("2026-11-12 10:47", "73467.0/73474.0/73457.0/73457.0", "23.24102", 210),
         real("2026-11-12 10:48", "73456.0/73456.0/73450.0/73451.0", "12.22784", 94),
         real("2026-11-12 10:49", "73451.0/73451.0/73446.0/73447.0", "7.43056", 68)],
        [real("2026-11-12 10:40", "73499.0/73511.0/73465.0/73474.0", "6.24407", 265, "5m"),
         real("2026-11-12 10:45", "73473.0/73474.0/73446.0/73447.0", "43.59359", 378, "5m")],
    ),
    "2026-11-14 08:35": (
        [real("2026-11-14 08:34", "67107.0/67107.0/67077.0/67097.0", "17.72185", 165),
         real("2026-11-14 08:35", "67097.0/67097.0/67097.0/67097.0", "0.0", 0),
         real("2026-11-14 08:36", "67098.0/67098.0/67091.0/67091.0", "2.01433", 13),
         real("2026-11-14 08:37", "67091.0/67091.0/67091.0/67091.0", "0.0", 0),
         real("2026-11-14 08:38", "67091.0/67091.0/67036.0/67050.0", "41.8008", 393),
         real("2026-11-14 08:39", "67049.0/67058.0/67013.0/67021.0", "63.45551", 500)],
        [real("2026-11-14 08:30", "67203.0/67223.0/67068.0/67097.0", "96.85839", 1058, "5m"),
         real("2026-11-14 08:35", "67098.0/67098.0/67013.0/67021.0", "107.27064", 906, "5m")],
    ),
}  # fmt: skip
QUIET_PULL = pd.Timestamp("2026-11-16 00:40", tz="UTC")


def check_quiet(minutes: list[dict], fives: list[dict]) -> crosscheck.Coverage:
    """Cuadra esas 1m con esas 5m, grabadas y traídas el 2026-11-16 00:40."""
    versions = as_recorded(minutes, int(QUIET_PULL.timestamp() * 1000))
    return crosscheck.verify({"1m": versions}, {"5m": fives}, QUIET_PULL)["1m"]


@pytest.mark.parametrize("span", QUIET_SPANS)
def test_a_quiet_first_minute_adds_up_as_hyperliquid_aggregates(span: str) -> None:
    # Sus vacías del principio no aportan apertura, máximo ni mínimo: abre la primera operación.
    minutes, fives = QUIET_SPANS[span]
    cov = check_quiet(minutes, fives)
    assert cov.verified == {"5m": 5}
    assert cov.incomplete == 1  # la anterior, sin el resto de su tramo


def changed(candles: list[dict], i: int, **changes: object) -> list[dict]:
    """`candles` con la número `i` cambiada."""
    return [dict(c, **changes) if k == i else c for k, c in enumerate(candles)]


@pytest.mark.parametrize(
    "changes",
    [{1: {"o": "67099.0", "h": "67099.0", "l": "67099.0", "c": "67099.0"}},  # a otro precio
     {1: {"h": "67098.0"}},  # no plana
     # Una operación o algo de volumen en el primer minuto, quitados del segundo: las sumas del
     # tramo no cambian, así que solo lo ve la condición de vacía.
     {1: {"n": 1}, 2: {"n": 12}},
     {1: {"v": "0.00001"}, 2: {"v": "2.01432"}}],
)  # fmt: skip
def test_a_quiet_first_minute_that_hyperliquid_would_not_give_is_an_incident(
    changes: dict[int, dict[str, object]],
) -> None:
    minutes, fives = QUIET_SPANS["2026-11-14 08:35"]
    for i, change in changes.items():
        minutes = changed(minutes, i, **change)
    with pytest.raises(crosscheck.Mismatch, match="5m span opening 2026-11-14 08:35"):
        check_quiet(minutes, fives)


def test_a_quiet_first_minute_is_tied_to_the_previous_official_close() -> None:
    minutes, fives = QUIET_SPANS["2026-11-14 08:35"]
    # La 1m anterior grabada no hace falta: lo que ata la vacía es la 5m oficial anterior.
    assert check_quiet(minutes[1:], fives).verified == {"5m": 5}
    with pytest.raises(crosscheck.Mismatch):  # sin ella, no hay a qué atarla
        check_quiet(minutes, fives[1:])
    # Una anterior falsa a juego con la vacía tampoco: su cierre no es el oficial.
    fake_flat = {p: "67099.0" for p in "ohlc"}
    with pytest.raises(crosscheck.Mismatch):
        check_quiet(changed(changed(minutes, 0, c="67099.0"), 1, **fake_flat), fives)


def test_a_span_with_no_trades_at_all_adds_up_as_ever() -> None:
    quiet = recorded.candle_of(QUIET_SPANS["2026-11-14 08:35"][0][1])
    flat = Decimal("67097.0")
    assert crosscheck.aggregate([quiet, quiet], with_trades=True, flat=flat) == (
        flat, flat, flat, flat, Decimal("0.0"), 0
    )  # fmt: skip
