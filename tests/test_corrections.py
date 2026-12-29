"""Tests sin red de lo que la ingesta de Binance resuelve sola: republicados, testigo y topes."""

import hashlib
import io
import json
import urllib.request
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from binance_fakes import (
    DAYS,
    FUNDING,
    FUNDING_TIMES,
    MONTHLY_1D,
    MONTHLY_1H,
    MONTHLY_1M,
    RATES,
    SYMBOL,
    World,
    funding_zip,
    klines_zip,
    like_binance,
    set_aside,
    trades_key,
    trades_zip,
    zipped,
)
from cayiforge.data import (
    binance,
    binance_state,
    corrections,
    discrepancies,
    ingest,
    ledger,
    republished,
    zip_versions,
)

NOW = pd.Timestamp("2026-11-27 10:00", tz="UTC")
MINUTE = pd.Timestamp("2025-01-14 05:07", tz="UTC")  # el minuto que estropean los tests


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    return World(monkeypatch, tmp_path)


def ingest_once(
    world: World,
    tmp_path: Path,
    limits: corrections.Limits | None = None,
    now: pd.Timestamp = NOW,
) -> str | None:
    """Una ingesta de BTCUSDT, como la de `main` (guarda `binance-state/` al acabar)."""
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    run = corrections.Run(world.raw, now, limits or corrections.Limits())
    return ingest.ingest_binance_or_stop(catalog, SYMBOL, world.raw, world.state, run)


def reloaded(world: World) -> binance_state.State:
    return binance_state.State.load(world.state.dir)


def cut(candles: pd.DataFrame, minute: pd.Timestamp = MINUTE, volume: float = 0.5) -> pd.DataFrame:
    """Las velas con un minuto al que le falta volumen, como los 11 días de la tanda 1."""
    out = candles.copy()
    out.loc[out.index == minute, "volume"] -= volume
    return out


def publish_1m(world: World, candles: pd.DataFrame, with_witness: bool = True) -> None:
    world.put(MONTHLY_1M, klines_zip(candles, binance.ONE_MINUTE))
    if with_witness:
        world.publish_witness(candles)


def written_volume(tmp_path: Path, minute: pd.Timestamp = MINUTE) -> float:
    """El volumen de la vela de 1m de `minute` en el catálogo."""
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    bars = catalog.bars(bar_types=[f"{SYMBOL}-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL"])
    close = (minute + pd.Timedelta("1min")).value
    return float(next(b.volume for b in bars if b.ts_event == close))


def test_the_first_ingest_pins_what_it_reads(world: World, tmp_path: Path) -> None:
    assert ingest_once(world, tmp_path) is None
    assert set(reloaded(world).pins.shas) == {MONTHLY_1M, MONTHLY_1H, MONTHLY_1D, FUNDING}


def test_a_republished_zip_with_the_same_rows_reordered_is_accepted(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ingest_once(world, tmp_path) is None
    old = (world.raw / MONTHLY_1M).read_bytes()
    order = list(range(len(world.candles)))[::-1]
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, order))
    assert ingest_once(world, tmp_path) is None
    assert "accepted the republished" in capsys.readouterr().out
    assert set_aside(world.raw, "superseded", MONTHLY_1M) == [old]
    assert (world.raw / MONTHLY_1M).read_bytes() == world.files[MONTHLY_1M]
    assert reloaded(world).pins.shas[MONTHLY_1M] == world.sha(MONTHLY_1M)
    assert not (world.raw / "republished" / MONTHLY_1M).exists()
    assert ingest_once(world, tmp_path) is None  # ya no es una republicación


def test_two_acceptances_of_one_zip_on_the_same_day_keep_both_older_versions(
    world: World, tmp_path: Path
) -> None:
    # B2 del revisor: la segunda caía encima de la primera y el original desaparecía.
    assert ingest_once(world, tmp_path) is None
    original = (world.raw / MONTHLY_1M).read_bytes()
    n = len(world.candles)
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, list(range(n))[::-1]))
    assert ingest_once(world, tmp_path) is None
    middle = world.files[MONTHLY_1M]
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, [1, 0, *range(2, n)]))
    assert ingest_once(world, tmp_path, now=NOW + pd.Timedelta("2h")) is None
    assert sorted(set_aside(world.raw, "superseded", MONTHLY_1M)) == sorted([original, middle])
    assert (world.raw / MONTHLY_1M).read_bytes() == world.files[MONTHLY_1M]


def test_a_version_is_never_set_aside_over_another(world: World, tmp_path: Path) -> None:
    assert ingest_once(world, tmp_path) is None
    order = list(range(len(world.candles)))[::-1]
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, order))
    old = (world.raw / MONTHLY_1M).read_bytes()
    taken = zip_versions.aside_path(
        world.raw, "superseded", MONTHLY_1M, reloaded(world).pins.shas[MONTHLY_1M], NOW
    )
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b"something already there")
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "already exists; not overwriting it" in warning
    assert taken.read_bytes() == b"something already there"
    assert (world.raw / MONTHLY_1M).read_bytes() == old


def test_a_correction_confirmed_by_the_trades_is_accepted_with_its_witness(
    world: World, tmp_path: Path
) -> None:
    # Lo de los 11 días: el mensual y el 1h y el 1d, con un minuto cortado; Binance los corrige.
    publish_1m(world, cut(world.candles))
    assert ingest_once(world, tmp_path) is None
    assert written_volume(tmp_path) == world.candles.volume[MINUTE] - 0.5
    publish_1m(world, world.candles)
    assert ingest_once(world, tmp_path) is None
    assert written_volume(tmp_path) == world.candles.volume[MINUTE]
    state = reloaded(world)
    for key in (MONTHLY_1M, MONTHLY_1H, MONTHLY_1D):
        assert state.pins.shas[key] == world.sha(key)
        assert len(set_aside(world.raw, "superseded", key)) == 1
    # Para comprobarlo bajó los trades del día que cambia, y los fija.
    assert trades_key(DAYS[1]) in state.pins.shas and trades_key(DAYS[0]) not in state.pins.shas


def test_the_1m_alone_corrected_stops_at_the_witness(world: World, tmp_path: Path) -> None:
    # Binance corrige el 1m pero no su 1h ni su 1d: se acepta el 1m (lo confirman los trades), y
    # el testigo, que ahora no cuadra y no lo arreglan los trades, para el par (E-1 = a).
    publish_1m(world, cut(world.candles))
    assert ingest_once(world, tmp_path) is None
    publish_1m(world, world.candles, with_witness=False)
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "the witness does not agree on 2025-01-14 and its trades do not fix it" in warning
    assert "it still gives 1d 2025-01-14 00:00 volume +0.500; 1h 2025-01-14 05:00 volume" in warning
    assert reloaded(world).pins.shas[MONTHLY_1M] == world.sha(MONTHLY_1M)


def test_a_republished_1m_the_trades_contradict_is_rejected_and_stays_rejected(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ingest_once(world, tmp_path) is None
    old = (world.raw / MONTHLY_1M).read_bytes()
    publish_1m(world, cut(world.candles), with_witness=False)
    assert ingest_once(world, tmp_path) is None
    assert "rejected the republished" in capsys.readouterr().out
    assert (world.raw / MONTHLY_1M).read_bytes() == old
    assert set_aside(world.raw, "rejected", MONTHLY_1M) == [world.files[MONTHLY_1M]]
    state = reloaded(world)
    assert state.rejected == {(MONTHLY_1M, world.sha(MONTHLY_1M))}
    assert (state.dir / "rejected.txt").read_text() == f"{world.sha(MONTHLY_1M)}  {MONTHLY_1M}\n"
    assert ingest_once(world, tmp_path) is None
    assert "still publishes the rejected" in capsys.readouterr().out


def test_a_republished_1m_neither_version_of_which_matches_stops(
    world: World, tmp_path: Path
) -> None:
    publish_1m(world, cut(world.candles))
    assert ingest_once(world, tmp_path) is None
    old = (world.raw / MONTHLY_1M).read_bytes()
    publish_1m(world, cut(world.candles, volume=0.25), with_witness=False)
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "Binance republished " + MONTHLY_1M + " and neither the stored one" in warning
    assert "1 days change: 2025-01-14" in warning
    assert "the stored one matches their trades in 0, the new one in 0" in warning
    assert (world.raw / MONTHLY_1M).read_bytes() == old
    assert (world.raw / "republished" / MONTHLY_1M).read_bytes() == world.files[MONTHLY_1M]
    assert reloaded(world).pins.shas[MONTHLY_1M] == binance.sha256_of(
        binance.pin_path(world.raw, MONTHLY_1M).read_text()
    )


def test_republished_funding_the_api_confirms_is_accepted(world: World, tmp_path: Path) -> None:
    assert ingest_once(world, tmp_path) is None
    rates = [*RATES[:2], "-0.00004000", *RATES[3:]]
    world.put(FUNDING, funding_zip(rates))
    world.api[2] = (FUNDING_TIMES[2], Decimal("-0.00004000"))
    assert ingest_once(world, tmp_path) is None
    assert reloaded(world).pins.shas[FUNDING] == world.sha(FUNDING)


@pytest.mark.parametrize(
    ("zip_data", "api_rate", "error"),
    [
        (funding_zip([*RATES[:2], "-0.00004000", *RATES[3:]]), None, "rate -0.00004000 in the zip"),
        (funding_zip(RATES[:5], FUNDING_TIMES[:5]), None, "lacks 1 payments the stored one has"),
        (funding_zip(RATES, interval="4"), None, "interval 4 h in the zip"),
    ],
)
def test_republished_funding_the_api_does_not_confirm_stops(
    world: World, tmp_path: Path, zip_data: bytes, api_rate: str | None, error: str
) -> None:
    assert ingest_once(world, tmp_path) is None
    world.put(FUNDING, zip_data)
    warning = ingest_once(world, tmp_path)
    assert warning is not None and f"Binance republished {FUNDING} and" in warning
    assert error in warning


def test_republished_funding_with_no_payment_in_the_api_stops(world: World, tmp_path: Path) -> None:
    # D2 del revisor: un zip vacío y una API vacía "coincidían" (0 pagos).
    assert ingest_once(world, tmp_path) is None
    world.put(FUNDING, funding_zip([], []))
    world.api = []
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "Binance's API gave no payment in 2025-01" in warning
    assert reloaded(world).pins.shas[FUNDING] != world.sha(FUNDING)


def test_republished_funding_that_loses_a_payment_stops_even_if_the_api_lacks_it(
    world: World, tmp_path: Path
) -> None:
    assert ingest_once(world, tmp_path) is None
    world.put(FUNDING, funding_zip(RATES[:5], FUNDING_TIMES[:5]))
    world.api = world.api[:5]
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "the new one lacks 1 payments the stored one has" in warning


def test_republished_funding_with_a_payment_the_api_lacks_stops(
    world: World, tmp_path: Path
) -> None:
    assert ingest_once(world, tmp_path) is None
    world.put(FUNDING, funding_zip([*RATES[:2], "-0.00004000", *RATES[3:]]))
    world.api = [*world.api[:2], *world.api[3:]]
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "6 payments in the zip and 5 in the API" in warning


def test_a_funding_rate_that_is_not_a_number_stops_the_pair_not_the_ingest(
    world: World, tmp_path: Path
) -> None:
    # D3 del revisor: decimal.InvalidOperation no es un ValueError y tumbaba la ingesta entera.
    assert ingest_once(world, tmp_path) is None
    world.put(FUNDING, funding_zip([*RATES[:2], "abc", *RATES[3:]]))
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "rate abc in the zip" in warning


@pytest.mark.parametrize(
    "row", [{}, {"fundingRate": None}, {"fundingRate": "x"}, {"fundingRate": 1}]
)
def test_an_api_payment_without_a_rate_is_refused(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, object]
) -> None:
    answer = [{"symbol": SYMBOL, "fundingTime": FUNDING_TIMES[0], **row}]

    class Response(io.BytesIO):
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_: object) -> None:
            pass

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_, **__: Response(json.dumps(answer).encode())
    )
    with pytest.raises(ValueError, match="the API gave a payment without a rate"):
        republished.funding_from_api(SYMBOL, DAYS[0], DAYS[1])


def test_trades_needed_to_check_a_1m_that_only_left_their_pin_stop_the_pair(
    world: World, tmp_path: Path
) -> None:
    # D3 del revisor: binance.Republished, al bajar unos trades fijados y borrados de data/raw que
    # Binance ha republicado, tumbaba la ingesta entera.
    publish_1m(world, cut(world.candles))
    assert ingest_once(world, tmp_path) is None
    publish_1m(world, world.candles)
    assert ingest_once(world, tmp_path) is None  # acepta, y fija los trades del día 14
    key = trades_key(DAYS[1])
    for path in (world.raw / key, binance.pin_path(world.raw, key)):
        path.unlink()  # para hacer sitio, como permite datos.md
    extra = (99_999_999, "1001.0", "0.001", int(MINUTE.value // 10**6) + 9)
    world.put(key, trades_zip([*world.trades[DAYS[1]], extra]))
    publish_1m(world, cut(world.candles), with_witness=False)
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert f"Binance republished {key}, and only its pin is left" in warning


def test_trades_needed_for_a_new_discrepancy_that_only_left_their_pin_stop_the_pair(
    world: World, tmp_path: Path
) -> None:
    key = trades_key(DAYS[1])
    world.state.pins.add(key, "a" * 64)  # fijados en el repo, ya no en data/raw
    publish_1m(world, cut(world.candles), with_witness=False)
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert f"Binance republished {key}, and only its pin is left" in warning
    assert reloaded(world).repairs == {}


def with_trades_repaired(world: World) -> None:
    """Rehace el 2025-01-14 con sus trades, como los 11 días (así sus trades se leen siempre)."""
    world.state.add_repair(SYMBOL, "2025-01-14", binance_state.Repair("trades", "de prueba"))


def test_republished_trades_that_add_one_stop_at_the_safeguard(
    world: World, tmp_path: Path
) -> None:
    # Una operación más cambia el volumen de su hora y su día: el testigo saldría peor.
    with_trades_repaired(world)
    assert ingest_once(world, tmp_path) is None
    day = DAYS[1]
    more = [*world.trades[day], (99_999_999, "1001.0", "0.001", int(MINUTE.value // 10**6) + 9)]
    world.put(trades_key(day), trades_zip(more))
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "the witness of that day gets worse" in warning
    assert "1h opening 2025-01-14 05:00: before agrees, with it volume +0.001" in warning
    assert reloaded(world).pins.shas[trades_key(day)] != world.sha(trades_key(day))


def test_republished_trades_that_lose_one_stop(world: World, tmp_path: Path) -> None:
    with_trades_repaired(world)
    assert ingest_once(world, tmp_path) is None
    day = DAYS[1]
    world.put(trades_key(day), trades_zip(world.trades[day][1:]))
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "it does not just add trades to the stored one" in warning
    assert "1,440 trades stored, 1,439 in the new one" in warning


def test_republished_trades_that_only_add_pass_if_the_witness_does_not_move(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # La salvaguarda, sustituida: el resto del camino de unos trades que se aceptan.
    with_trades_repaired(world)
    assert ingest_once(world, tmp_path) is None
    day = DAYS[1]
    extra = (99_999_999, "1001.0", "1", int(MINUTE.value // 10**6) + 9)
    world.put(trades_key(day), trades_zip([*world.trades[day], extra]))
    monkeypatch.setattr("cayiforge.data.republished.safeguard", lambda *_: True)
    monkeypatch.setattr(binance, "check_repair", lambda *_: 0)
    warning = ingest_once(world, tmp_path)
    assert reloaded(world).pins.shas[trades_key(day)] == world.sha(trades_key(day))
    assert warning is not None
    assert "the day is already rebuilt from its daily trades file" in warning


def test_a_republished_1h_that_fixes_an_exception_drops_it(world: World, tmp_path: Path) -> None:
    hour = pd.Timestamp("2025-01-14 05:00", tz="UTC")
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == hour, "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    key = (SYMBOL, "1h", "2025-01-14 05:00")
    world.state.add_exception(key, binance_state.KnownException({"volume": "+1.000"}, "de prueba"))
    assert ingest_once(world, tmp_path) is None
    world.publish_witness(world.candles)
    assert ingest_once(world, tmp_path) is None
    assert reloaded(world).exceptions == {}


def test_a_republished_witness_that_hides_a_pending_difference_needs_its_trades(
    world: World, tmp_path: Path
) -> None:
    # D1 del revisor (su sonda p03, caso E; Cayi, C-3 = b): el 1m trae un minuto cortado, un tope
    # impide mirar sus trades, y Binance regenera el 1h y el 1d desde ese mismo 1m malo.
    publish_1m(world, cut(world.candles), with_witness=False)
    assert ingest_once(world, tmp_path, corrections.Limits(trades_days=0)) is not None
    world.publish_witness(cut(world.candles))
    world.asked.clear()
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "a difference of the witness on 2025-01-14 disappears, but that day's trades" in warning
    assert trades_key(DAYS[1]) in world.asked
    state = reloaded(world)
    assert state.pins.shas[MONTHLY_1H] != world.sha(MONTHLY_1H) and state.repairs == {}
    assert not (tmp_path / "catalog" / "data").exists()


def test_a_republished_1h_that_fixes_a_pending_difference_passes_if_the_trades_agree(
    world: World, tmp_path: Path
) -> None:
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == pd.Timestamp("2025-01-14 05:00", tz="UTC"), "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    assert ingest_once(world, tmp_path) is not None  # los trades no lo arreglan: para
    world.publish_witness(world.candles)
    assert ingest_once(world, tmp_path) is None
    assert reloaded(world).pins.shas[MONTHLY_1H] == world.sha(MONTHLY_1H)


def test_a_republished_1h_that_disagrees_more_stops(world: World, tmp_path: Path) -> None:
    assert ingest_once(world, tmp_path) is None
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == pd.Timestamp("2025-01-14 05:00", tz="UTC"), "close"] += 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "with it the witness of 2025-01 finds 1 new or changed differences" in warning
    assert "1h opening 2025-01-14 05:00: the 1m minus the new one gives close -1.00" in warning


def test_a_republished_1h_that_loses_a_candle_stops(world: World, tmp_path: Path) -> None:
    assert ingest_once(world, tmp_path) is None
    world.put(
        MONTHLY_1H, klines_zip(like_binance(world.candles, "1h").iloc[1:], pd.Timedelta("1h"))
    )
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "the new one lacks 1 candles the stored one has" in warning


def test_a_new_version_that_does_not_match_its_checksum_stops(world: World, tmp_path: Path) -> None:
    assert ingest_once(world, tmp_path) is None
    publish_1m(world, cut(world.candles), with_witness=False)
    world.files[MONTHLY_1M] = b"not what the CHECKSUM says"
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "its new version could not be downloaded" in warning
    assert not (world.raw / "republished" / MONTHLY_1M).exists()


def test_a_new_discrepancy_its_trades_fix_becomes_a_rebuilt_day(
    world: World, tmp_path: Path
) -> None:
    # Lo de los 11 días, solo: el mensual trae un minuto cortado y el 1h y el 1d de Binance, no.
    publish_1m(world, cut(world.candles), with_witness=False)
    assert ingest_once(world, tmp_path) is None
    assert written_volume(tmp_path) == world.candles.volume[MINUTE]
    repair = reloaded(world).repairs[SYMBOL]["2025-01-14"]
    assert repair.source == "trades"
    assert repair.why == (
        "el testigo encontró 1d 2025-01-14 00:00 volume -0.500; 1h 2025-01-14 05:00 volume -0.500, "
        "y sus trades lo arreglan (1 minutos cambian); lo añadió la ingesta el 2026-11-27"
    )
    assert trades_key(DAYS[1]) in reloaded(world).pins.shas
    assert ingest_once(world, tmp_path) is None  # ya es un día rehecho


def test_a_discrepancy_its_trades_do_not_fix_stops(world: World, tmp_path: Path) -> None:
    # El 1h de Binance mal y el 1m bien: los trades no lo arreglan, y no se apunta solo como
    # excepción (E-1 = a).
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == pd.Timestamp("2025-01-14 05:00", tz="UTC"), "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "the witness does not agree on 2025-01-14 and its trades do not fix it" in warning
    assert "the 1m minus Binance's: 1h 2025-01-14 05:00 volume +1.000" in warning
    assert "rebuilt from its trades, it still gives 1h 2025-01-14 05:00 volume +1.000" in warning
    state = reloaded(world)
    assert state.repairs == {} and state.exceptions == {}
    assert not (tmp_path / "catalog" / "data").exists()


def test_a_witness_problem_that_is_not_a_new_difference_stops_untouched(
    world: World, tmp_path: Path
) -> None:
    # Una excepción que ya no se da no es una diferencia nueva: no hay trades que mirar.
    key = (SYMBOL, "1h", "2025-01-14 05:00")
    world.state.add_exception(key, binance_state.KnownException({"volume": "+1.000"}, "de prueba"))
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "the witness does not agree, and not just by new" in warning
    assert trades_key(DAYS[1]) not in world.asked


def note_republished(world: World, n: int, when: pd.Timestamp) -> None:
    """Apunta en el registro `n` republicados de otros zips, como ingestas anteriores."""
    run = corrections.Run(world.raw, when)
    for i in range(n):
        run.log("republished", SYMBOL, key=f"data/x/{i}.zip", pinned="a" * 64, published="b" * 64)


@pytest.mark.parametrize(
    ("earlier", "days_ago", "stops"), [(10, 6, True), (9, 6, False), (10, 8, False)]
)
def test_more_than_ten_republished_in_seven_days_stop_before_downloading(
    world: World, tmp_path: Path, earlier: int, days_ago: int, stops: bool
) -> None:
    assert ingest_once(world, tmp_path) is None
    note_republished(world, earlier, NOW - pd.Timedelta(days=days_ago))
    order = list(range(len(world.candles)))[::-1]
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, order))
    world.asked.clear()
    warning = ingest_once(world, tmp_path)
    if stops:
        assert warning is not None
        assert "Binance republished 11 zips in the last 7 days, more than 10" in warning
        assert MONTHLY_1M not in world.asked
    else:
        assert warning is None
    events = ledger.read(world.raw / corrections.EVENTS)
    assert [e["key"] for e in events if e["kind"] == "republished"][-1] == MONTHLY_1M


def two_days_cut(world: World) -> None:
    """Publica el 1m con un minuto cortado en cada uno de los dos días (y su 1h y su 1d)."""
    publish_1m(world, cut(cut(world.candles), MINUTE - pd.Timedelta("1D")))


def test_the_trades_cap_leaves_the_rest_for_the_next_ingest(world: World, tmp_path: Path) -> None:
    two_days_cut(world)
    assert ingest_once(world, tmp_path) is None
    publish_1m(world, world.candles)
    one_day = corrections.Limits(trades_days=1)
    warning = ingest_once(world, tmp_path, one_day)
    assert warning is not None
    assert "checking it is left for the next ingest: downloading " in warning
    assert "1 of the 2 days that change were checked; their trades stay" in warning
    assert (world.raw / trades_key(DAYS[0])).exists()
    assert not (world.raw / trades_key(DAYS[1])).exists()
    assert ingest_once(world, tmp_path, one_day) is None  # el primer día ya no se baja
    assert reloaded(world).pins.shas[MONTHLY_1M] == world.sha(MONTHLY_1M)


def test_the_trades_cap_counts_megabytes_too(world: World, tmp_path: Path) -> None:
    publish_1m(world, cut(world.candles), with_witness=False)
    warning = ingest_once(world, tmp_path, corrections.Limits(trades_bytes=1_000))
    assert warning is not None and "would pass this ingest's cap of 10 days and 0 MB" in warning
    assert "left for the next ingest" in warning
    assert reloaded(world).repairs == {}


def test_under_the_disk_floor_nothing_is_downloaded(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(corrections, "free_bytes", lambda _: 5_000_000_000)
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert (
        "nothing was downloaded: the disk would be left with 5.0 GB free, under the 10 GB"
        in warning
    )
    assert world.asked == []


class Killed(BaseException):
    """Un corte (un apagado, un SIGKILL): no lo recoge ningún `except`."""


def killed_ingest(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    name: str,
    nth: int = 1,
    before: bool = False,
) -> None:
    """Una ingesta que muere en la llamada `nth` a `target.name`, antes o después de ella.

    Sin el guardado del `finally` (`ingest.save_state`), que un corte de verdad tampoco hace.
    """
    real = getattr(target, name)
    calls = []

    def dying(*args: object, **kwargs: object) -> object:
        calls.append(1)
        if before and len(calls) == nth:
            raise Killed
        out = real(*args, **kwargs)
        if not before and len(calls) == nth:
            raise Killed
        return out

    with monkeypatch.context() as m:
        m.setattr(target, name, dying)
        m.setattr(ingest, "save_state", lambda *_: None)
        with pytest.raises(Killed):
            ingest_once(world, tmp_path)


def reordered(world: World) -> bytes:
    """Republica el 1m con las mismas filas en otro orden (se acepta solo) y da el guardado."""
    old = (world.raw / MONTHLY_1M).read_bytes()
    order = list(range(len(world.candles)))[::-1]
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, order))
    return old


def test_a_cut_right_after_accepting_loses_nothing(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B1 del revisor (su sonda p01): el repo se quedaba con la huella vieja y el expediente
    # mandaba apartar la versión nueva, la única que quedaba en data/raw.
    assert ingest_once(world, tmp_path) is None
    old = reordered(world)
    killed_ingest(world, tmp_path, monkeypatch, republished, "accept")
    assert reloaded(world).pins.shas[MONTHLY_1M] == world.sha(MONTHLY_1M)
    world.state = reloaded(world)
    assert ingest_once(world, tmp_path) is None
    assert set_aside(world.raw, "superseded", MONTHLY_1M) == [old]
    assert (world.raw / MONTHLY_1M).read_bytes() == world.files[MONTHLY_1M]


@pytest.mark.parametrize(
    ("target", "name", "nth", "before"),
    [
        (zip_versions, "rename_new", 1, True),  # nada movido aún
        (zip_versions, "rename_new", 2, True),  # la vieja apartada, su huella no
        (zip_versions, "rename_new", 3, True),  # la huella nueva escrita, el zip nuevo no
        (republished, "swap_in", 1, False),  # los archivos, sí; binance-state/, no
    ],
)
def test_an_acceptance_cut_halfway_is_finished_by_the_next_ingest(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: object,
    name: str,
    nth: int,
    before: bool,
) -> None:
    assert ingest_once(world, tmp_path) is None
    old = reordered(world)
    killed_ingest(world, tmp_path, monkeypatch, target, name, nth, before)
    world.state = reloaded(world)
    assert world.state.pins.shas[MONTHLY_1M] != world.sha(MONTHLY_1M)
    capsys.readouterr()
    assert ingest_once(world, tmp_path) is None
    assert f"finished accepting {MONTHLY_1M}" in capsys.readouterr().out
    assert reloaded(world).pins.shas[MONTHLY_1M] == world.sha(MONTHLY_1M)
    assert set_aside(world.raw, "superseded", MONTHLY_1M) == [old]
    assert (world.raw / MONTHLY_1M).read_bytes() == world.files[MONTHLY_1M]
    assert not (world.raw / "republished" / MONTHLY_1M).exists()
    kinds = [e["kind"] for e in ledger.read(world.raw / corrections.EVENTS)]
    assert kinds.count("accepting") == 1 and kinds.count("accepted") == 1


def test_a_binance_state_gone_back_without_a_commit_gets_its_acceptance_again(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # D8 del revisor: un `git checkout` de binance-state/ sin commit tras una aceptación.
    assert ingest_once(world, tmp_path) is None
    pins = (world.state.dir / "pins.txt").read_text()
    old = reordered(world)
    assert ingest_once(world, tmp_path) is None
    (world.state.dir / "pins.txt").write_text(pins)
    world.state = reloaded(world)
    assert ingest_once(world, tmp_path) is None
    assert f"finished accepting {MONTHLY_1M}" in capsys.readouterr().out
    assert reloaded(world).pins.shas[MONTHLY_1M] == world.sha(MONTHLY_1M)
    assert set_aside(world.raw, "superseded", MONTHLY_1M) == [old]


def test_an_acceptance_that_cannot_be_finished_stops_without_moving_anything(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ingest_once(world, tmp_path) is None
    reordered(world)
    killed_ingest(world, tmp_path, monkeypatch, republished, "swap_in")
    for path in (world.raw / "superseded").rglob("*.zip"):
        path.unlink()  # la vieja se ha perdido: ya no se puede comprobar
    world.state = reloaded(world)
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "started accepting a new version of " + MONTHLY_1M in warning
    dossier = Path(warning.rsplit("dossier: ", 1)[1].strip()).read_text()
    assert "Clase: `unfinished`" in dossier and "move-away" not in dossier
    assert (world.raw / MONTHLY_1M).read_bytes() == world.files[MONTHLY_1M]


def test_a_cut_while_writing_the_catalog_is_told_until_it_is_written_whole(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B1, su sonda p12: el corte llega con el 1m ya escrito y el 1h aún viejo.
    publish_1m(world, cut(world.candles))
    assert ingest_once(world, tmp_path) is None
    publish_1m(world, world.candles)
    killed_ingest(world, tmp_path, monkeypatch, ingest, "replace_series", nth=2, before=True)
    world.state = reloaded(world)
    with monkeypatch.context() as m:
        m.setattr(corrections, "free_bytes", lambda _: 5_000_000_000)
        warning = ingest_once(world, tmp_path)
    assert warning is not None and "may be half-written there" in warning
    assert ingest_once(world, tmp_path) is None
    assert written_volume(tmp_path) == world.candles.volume[MINUTE]
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    hour = catalog.bars(bar_types=[f"{SYMBOL}-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"])
    close = pd.Timestamp("2025-01-14 06:00", tz="UTC").value
    expected = world.candles.volume["2025-01-14 05:00":"2025-01-14 05:59"].sum()
    assert float(next(b.volume for b in hour if b.ts_event == close)) == pytest.approx(expected)


# D9 del revisor: una prueba por regla de aceptar que no probaba nadie (sus mutantes sobrevivían).


def test_a_1m_whose_versions_each_match_a_different_day_stops(world: World, tmp_path: Path) -> None:
    # M1 (aceptar si cuadra algún día) y M19 (rechazar si cuadraba alguno): ni una ni otra.
    other = MINUTE - pd.Timedelta("1D")
    publish_1m(world, cut(world.candles, other))  # guardado: bien el 14, mal el 13
    assert ingest_once(world, tmp_path) is None
    publish_1m(world, cut(world.candles), with_witness=False)  # nuevo: bien el 13, mal el 14
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "neither the stored one nor the new one" in warning
    assert "the stored one matches their trades in 1, the new one in 1" in warning
    assert reloaded(world).rejected == set()


def test_a_republished_1h_that_changes_a_pending_difference_stops(
    world: World, tmp_path: Path
) -> None:
    # M3: una diferencia que cambia de valor (no solo una nueva) también para.
    hour = pd.Timestamp("2025-01-14 05:00", tz="UTC")
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == hour, "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    assert ingest_once(world, tmp_path) is not None
    wrong.loc[wrong.index == hour, "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "with it the witness of 2025-01 finds 1 new or changed differences" in warning
    assert reloaded(world).pins.shas[MONTHLY_1H] != world.sha(MONTHLY_1H)


def test_republished_trades_that_make_an_exception_vanish_stop(
    world: World, tmp_path: Path
) -> None:
    # M2: la salvaguarda también para si una excepción de ese día deja de darse.
    with_trades_repaired(world)
    hour, day = pd.Timestamp("2025-01-14 05:00", tz="UTC"), DAYS[1]
    for key, freq, when in ((MONTHLY_1H, "1h", hour), (MONTHLY_1D, "1D", day)):
        wrong = like_binance(world.candles, freq)
        wrong.loc[wrong.index == when, "volume"] += 1  # Binance da 1.000 de más
        world.put(key, klines_zip(wrong, pd.Timedelta(freq)))
        interval = "1h" if freq == "1h" else "1d"
        exception = binance_state.KnownException({"volume": "-1.000"}, "de prueba")
        world.state.add_exception((SYMBOL, interval, f"{when:%Y-%m-%d %H:%M}"), exception)
    assert ingest_once(world, tmp_path) is None
    extra = (99_999_999, "1001.0", "1.000", int(MINUTE.value // 10**6) + 9)
    world.put(trades_key(day), trades_zip([*world.trades[day], extra]))
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "an exception changes" in warning
    assert reloaded(world).pins.shas[trades_key(day)] != world.sha(trades_key(day))


def test_republished_trades_that_change_one_with_the_same_id_stop(
    world: World, tmp_path: Path
) -> None:
    # M4: "solo añade" mira también las operaciones de antes que cambian con el mismo `id`.
    with_trades_repaired(world)
    assert ingest_once(world, tmp_path) is None
    day = DAYS[1]
    first_id, _, qty, ms = world.trades[day][0]
    world.put(trades_key(day), trades_zip([(first_id, "999.9", qty, ms), *world.trades[day][1:]]))
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "it does not just add trades to the stored one" in warning
    assert f"1 changed (e.g. id [{first_id}])" in warning


def test_republished_funding_the_api_may_have_cut_stops(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M7: con 1000 filas la API pudo cortar la respuesta.
    assert ingest_once(world, tmp_path) is None
    world.put(FUNDING, funding_zip([*RATES[:2], "-0.00004000", *RATES[3:]]))
    rows = [(FUNDING_TIMES[0] + i, Decimal(0)) for i in range(republished.API_LIMIT)]
    monkeypatch.setattr(republished, "funding_from_api", lambda *_: rows)
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "Binance's API gave 1000 rows, maybe cut" in warning


def test_trades_found_republished_while_checking_a_1m_stop(world: World, tmp_path: Path) -> None:
    # M9: los trades que se leen para comprobar el 1m pueden ser otros republicados.
    publish_1m(world, cut(world.candles))
    assert ingest_once(world, tmp_path) is None
    publish_1m(world, world.candles)
    assert ingest_once(world, tmp_path) is None  # fija los trades del 14
    day = DAYS[1]
    extra = (99_999_999, "1001.0", "0.001", int(MINUTE.value // 10**6) + 9)
    world.put(trades_key(day), trades_zip([*world.trades[day], extra]))
    publish_1m(world, cut(world.candles), with_witness=False)
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert f"Binance republished {trades_key(day)} and it was found while checking" in warning


def test_the_old_version_is_set_aside_with_its_own_pin(world: World, tmp_path: Path) -> None:
    # M17: la huella vieja se aparta junto al zip viejo, no se pisa.
    assert ingest_once(world, tmp_path) is None
    old_pin = binance.pin_path(world.raw, MONTHLY_1M).read_text()
    reordered(world)
    assert ingest_once(world, tmp_path) is None
    (kept,) = (world.raw / "superseded").glob(f"*/{MONTHLY_1M}.CHECKSUM")
    assert kept.read_text() == old_pin


def test_the_disk_floor_counts_the_trades_to_download(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M18: el suelo de disco se mira también antes de bajar unos trades para comprobar.
    monkeypatch.setattr(corrections, "free_bytes", lambda _: corrections.Limits().free_bytes + 10)
    publish_1m(world, cut(world.candles), with_witness=False)
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "the disk would be left with" in warning
    assert trades_key(DAYS[1]) not in world.asked and reloaded(world).repairs == {}


def test_a_new_difference_next_to_a_vanished_exception_stops_without_trades(
    world: World, tmp_path: Path
) -> None:
    # M10: si hay algo que no es una diferencia nueva, no se bajan trades para las nuevas.
    key = (SYMBOL, "1h", "2025-01-13 03:00")
    world.state.add_exception(key, binance_state.KnownException({"volume": "+1.000"}, "de prueba"))
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == pd.Timestamp("2025-01-14 05:00", tz="UTC"), "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "the witness does not agree, and not just by new" in warning
    assert not any("/trades/" in k for k in world.asked)


def test_the_last_witness_check_stops_what_the_settling_let_through(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M11: el juicio final del testigo, solo (sin `settle_discrepancies`, que lo tapaba).
    monkeypatch.setattr(discrepancies, "settle_discrepancies", lambda *_: corrections.Outcome())
    publish_1m(world, cut(world.candles), with_witness=False)
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "does not agree with Binance's own 1h and 1d" in warning
    assert not (tmp_path / "catalog" / "data").exists()


def test_trades_with_less_volume_than_the_1m_do_not_rebuild_a_day(
    world: World, tmp_path: Path
) -> None:
    # M22: `check_repair` (solo pueden añadir) también al rehacer un día por una diferencia nueva.
    publish_1m(world, cut(world.candles, volume=-0.5), with_witness=False)  # 0.500 de más
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "its trades do not rebuild it" in warning
    assert "less volume than the monthly one" in warning
    assert reloaded(world).repairs == {}


def test_a_1m_with_the_same_values_in_another_type_is_accepted_without_trades(
    world: World, tmp_path: Path
) -> None:
    # m1 del revisor: con 0 días que cambian se aceptaba "con los trades de 0 días".
    assert ingest_once(world, tmp_path) is None
    text = binance.zipped_csv(world.files[MONTHLY_1M])[1].replace(".000,", ",")
    world.put(MONTHLY_1M, zipped("klines.csv", text))
    warning = ingest_once(world, tmp_path)
    assert warning is None and not any("/trades/" in k for k in world.asked)
    (event,) = [e for e in ledger.read(world.raw / corrections.EVENTS) if e["kind"] == "accepted"]
    assert event["why"] == "the same values as the stored one, by timestamp"


def test_a_republished_1h_with_candles_of_another_month_stops(world: World, tmp_path: Path) -> None:
    # m3 del revisor: solo se juzga su mes; las de otro no las miraba nadie.
    assert ingest_once(world, tmp_path) is None
    hours = like_binance(world.candles, "1h")
    extra = hours.iloc[:3].copy()
    extra.index = pd.DatetimeIndex(extra.index) - pd.Timedelta(days=40)
    world.put(MONTHLY_1H, klines_zip(pd.concat([extra, hours]), pd.Timedelta("1h")))
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "the new one has 3 candles outside 2025-01" in warning


def test_a_new_difference_on_a_day_rebuilt_from_its_daily_klines_stops_plainly(
    world: World, tmp_path: Path
) -> None:
    # m10 del revisor: acababa en add_repair -> "already in", como un fallo al leer.
    day = DAYS[1]
    daily = binance.DAILY_KEYS["klines"].format(symbol=SYMBOL, day=f"{day:%Y-%m-%d}")
    publish_1m(world, cut(world.candles), with_witness=False)
    candles = cut(world.candles)
    on_day = candles[(candles.index >= day) & (candles.index < day + pd.Timedelta("1D"))]
    world.put(daily, klines_zip(on_day, binance.ONE_MINUTE))
    world.state.add_repair(SYMBOL, f"{day:%Y-%m-%d}", binance_state.Repair("klines", "de prueba"))
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "the day is already rebuilt from its daily klines file" in warning
    assert "failed before writing anything" not in warning


def test_the_republished_cap_counts_from_the_repo_when_the_log_is_lost(
    world: World, tmp_path: Path
) -> None:
    # C-4 = b: perder binance-events.jsonl ya no pone la cuenta del tope a cero.
    assert ingest_once(world, tmp_path) is None
    for i in range(10):
        world.state.note("republished", f"data/x/{i}.zip", "b" * 64, NOW - pd.Timedelta(days=6))
    world.state.save()
    (world.raw / corrections.EVENTS).unlink()
    reordered(world)
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    assert "Binance republished 11 zips in the last 7 days, more than 10" in warning


def test_what_is_republished_accepted_and_rejected_is_kept_in_the_repo(
    world: World, tmp_path: Path
) -> None:
    assert ingest_once(world, tmp_path) is None
    reordered(world)
    assert ingest_once(world, tmp_path) is None
    accepted = world.sha(MONTHLY_1M)
    publish_1m(world, cut(world.candles), with_witness=False)
    assert ingest_once(world, tmp_path, now=NOW + pd.Timedelta("1h")) is None  # lo rechaza
    rejected = world.sha(MONTHLY_1M)
    t0, t1 = NOW.isoformat(), (NOW + pd.Timedelta("1h")).isoformat()
    assert (world.state.dir / "republications.txt").read_text() == (
        f"{t0}  accepted  {accepted}  {MONTHLY_1M}\n"
        f"{t0}  republished  {accepted}  {MONTHLY_1M}\n"
        f"{t1}  rejected  {rejected}  {MONTHLY_1M}\n"
        f"{t1}  republished  {rejected}  {MONTHLY_1M}\n"
    )


def test_rename_new_never_overwrites(tmp_path: Path) -> None:
    # B2: la única guarda de rejected/ (en superseded/, put_in_place mira antes).
    src, dst = tmp_path / "new.zip", tmp_path / "kept" / "old.zip"
    src.write_bytes(b"new")
    dst.parent.mkdir()
    dst.write_bytes(b"old")
    with pytest.raises(FileExistsError, match="not overwriting"):
        zip_versions.rename_new(src, dst)
    assert dst.read_bytes() == b"old" and src.read_bytes() == b"new"


def with_exception_fixed_by_a_new_1h(world: World, tmp_path: Path) -> binance_state.CandleKey:
    """Una excepción del testigo que el 1h que publica Binance a continuación ya no da."""
    world.state.add_repair(SYMBOL, "2025-01-14", binance_state.Repair("trades", "de prueba"))
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == pd.Timestamp("2025-01-14 05:00", tz="UTC"), "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    key = (SYMBOL, "1h", "2025-01-14 05:00")
    world.state.add_exception(key, binance_state.KnownException({"volume": "+1.000"}, "de prueba"))
    world.state.save()
    assert ingest_once(world, tmp_path) is None
    world.put(MONTHLY_1H, klines_zip(like_binance(world.candles, "1h"), pd.Timedelta("1h")))
    return key


@pytest.mark.parametrize(
    ("target", "name"),
    [
        (binance_state, "write_json"),  # exceptions.json, aún no; pins.txt, tampoco
        (binance_state.Pins, "save"),  # todo lo demás guardado; pins.txt, aún no
    ],
)
def test_a_cut_while_saving_the_state_keeps_the_dropped_exceptions(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    name: str,
) -> None:
    # D-3 del revisor-b (su sonda q01): con pins.txt guardado el primero, la siguiente ingesta
    # veía la huella nueva, no quitaba la excepción y paraba pidiendo un drop-exception a mano.
    key = with_exception_fixed_by_a_new_1h(world, tmp_path)
    killed_ingest(world, tmp_path, monkeypatch, target, name, before=True)
    world.state = reloaded(world)
    assert world.state.pins.shas[MONTHLY_1H] != world.sha(MONTHLY_1H)  # pins.txt, el último
    assert ingest_once(world, tmp_path, now=NOW + pd.Timedelta("1h")) is None
    assert reloaded(world).exceptions == {} and key not in reloaded(world).exceptions
    assert reloaded(world).pins.shas[MONTHLY_1H] == world.sha(MONTHLY_1H)
    kinds = [e["kind"] for e in ledger.read(world.raw / corrections.EVENTS)]
    assert kinds.count("accepting") == 1 and kinds.count("accepted") == 1
    if name == "write_json":
        assert kinds.count("exception-dropped") == 1


def test_a_cut_after_saving_the_state_only_logs_what_was_missing(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = with_exception_fixed_by_a_new_1h(world, tmp_path)
    killed_ingest(world, tmp_path, monkeypatch, binance_state.Pins, "save")
    world.state = reloaded(world)
    assert key not in world.state.exceptions
    assert ingest_once(world, tmp_path, now=NOW + pd.Timedelta("1h")) is None
    lines = (world.state.dir / "republications.txt").read_text().splitlines()
    assert [x.split()[1] for x in lines].count("accepted") == 1  # no lo apunta dos veces


def forged_acceptance(world: World, tmp_path: Path, **change: object) -> tuple[bytes, dict]:
    """Un 1h que Binance no publica, puesto a mano en data/raw con su huella y un apunte inventado.

    :returns: el 1h inventado y el apunte, que `change` modifica.
    """
    assert ingest_once(world, tmp_path) is None
    old = (world.raw / MONTHLY_1H).read_bytes()
    forged = like_binance(world.candles, "1h")
    forged.loc[forged.index == pd.Timestamp("2025-01-14 05:00", tz="UTC"), "volume"] += 7
    data = klines_zip(forged, pd.Timedelta("1h"))
    sha = hashlib.sha256(data).hexdigest()
    (world.raw / MONTHLY_1H).write_bytes(data)
    binance.pin_path(world.raw, MONTHLY_1H).write_text(f"{sha}  x.zip\n")
    old_sha = hashlib.sha256(old).hexdigest()
    keep = zip_versions.aside_path(world.raw, "superseded", MONTHLY_1H, old_sha, NOW)
    keep.parent.mkdir(parents=True)
    keep.write_bytes(old)
    entry = {
        "time": NOW.isoformat(), "kind": "accepting", "symbol": SYMBOL, "key": MONTHLY_1H,
        "pinned": old_sha, "published": sha, "why": "inventado", "superseded": str(keep),
        "kept": True, "drops": [],
    }  # fmt: skip
    entry.update(change)
    entry = {k: v for k, v in entry.items() if v is not None}
    elsewhere = Path(str(entry.get("superseded", keep)))
    if not elsewhere.exists():  # la vieja, donde dice el apunte (fuera de data/raw, p. ej.)
        elsewhere.parent.mkdir(parents=True, exist_ok=True)
        elsewhere.write_bytes(old)
    ledger.append(world.raw / corrections.EVENTS, entry)
    return data, entry


@pytest.mark.parametrize(
    "change",
    [
        {"superseded": "OUTSIDE"},  # la vieja fuera de data/raw
        {"kept": False},  # "no quedaba la vieja", y está
        {"key": "data/../../x.zip"},
        {"pinned": "not a sha256"},
        {"drops": [{"a": 1}]},
        {"superseded": None},  # le falta un campo: era un KeyError que tumbaba la ingesta
    ],
)
def test_an_acceptance_entry_the_ingest_did_not_write_finishes_nothing(
    world: World, tmp_path: Path, change: dict
) -> None:
    # D-4 del revisor-b (su sonda q02): el registro vive en data/raw, sin copia ni integridad.
    if change.get("superseded") == "OUTSIDE":
        change = {"superseded": str(tmp_path / "fuera" / "x.zip")}
    data, entry = forged_acceptance(world, tmp_path, **change)
    pinned = world.state.pins.shas[MONTHLY_1H]
    notes, stops = republished.finish_interrupted(
        SYMBOL, world.state, corrections.Run(world.raw, NOW)
    )
    assert notes == [] and [s.kind for s in stops] == ["unfinished"]
    assert world.state.pins.shas[MONTHLY_1H] == pinned
    assert (world.raw / MONTHLY_1H).read_bytes() == data
    warning = ingest_once(world, tmp_path, now=NOW + pd.Timedelta("1h"))
    assert warning is not None and "dossier: " in warning  # para con su expediente
    assert reloaded(world).pins.shas[MONTHLY_1H] == pinned


def test_an_acceptance_with_no_old_copy_needs_at_least_its_pin(
    world: World, tmp_path: Path
) -> None:
    # D-4: `kept: false` terminaba la aceptación sin que la vieja estuviera en ninguna parte.
    _, entry = forged_acceptance(world, tmp_path, kept=False)
    Path(entry["superseded"]).unlink()
    pinned = world.state.pins.shas[MONTHLY_1H]
    run = corrections.Run(world.raw, NOW)
    notes, stops = republished.finish_interrupted(SYMBOL, world.state, run)
    assert notes == [] and [s.kind for s in stops] == ["unfinished"]
    # Con la huella vieja apartada a su lado (como la deja swap_in), sí se termina.
    keep = Path(entry["superseded"])
    keep.with_name(keep.name + ".CHECKSUM").write_text(f"{pinned}  x.zip\n")
    notes, stops = republished.finish_interrupted(SYMBOL, world.state, run)
    assert stops == [] and len(notes) == 1
    assert world.state.pins.shas[MONTHLY_1H] == entry["published"]


def test_only_a_later_hand_entry_about_that_version_undoes_an_acceptance() -> None:
    t = NOW.isoformat()
    accepted = {"time": t, "kind": "accepted", "symbol": SYMBOL, "key": "k.zip", "published": "b"}
    other = {"time": t, "kind": "rejected", "symbol": SYMBOL, "key": "k.zip", "published": "c",
             "by": "hand"}  # fmt: skip
    mine = {**other, "published": "b"}
    moved = {"time": t, "kind": "moved-away", "symbol": SYMBOL, "key": "k.zip", "by": "hand"}
    by_ingest = {**mine, "by": None}
    assert republished.acceptances([accepted, other, by_ingest], SYMBOL)[1] == {}
    assert republished.acceptances([accepted, mine], SYMBOL)[1] == {"k.zip": mine}
    assert republished.acceptances([accepted, moved], SYMBOL)[1] == {"k.zip": moved}
    assert republished.acceptances([mine, accepted], SYMBOL)[1] == {}  # antes no cuenta
