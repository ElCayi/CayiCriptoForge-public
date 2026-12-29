"""La cuenta de huecos de una incubación (backtest/gaps.py), con catálogos de juguete."""

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.backtest import freeze, gaps, runner
from cayiforge.data import ledger, reconstruct, servers
from cayiforge.data.bars import INTERVALS, bar_type, candles_to_bars
from test_backtest import INST, T0, flat, incubation_run, quarters_catalog, quarters_config

BAR = str(bar_type(INST, INTERVALS["1m"]))
DAY = 1440
# El bloque que sella `freeze`, con el instrumento de prueba (el de Hyperliquid se pide a la red).
RULE: dict = freeze.gap_rule(1) | {"instrument": str(INST.id)}
LOGS = (reconstruct.LOG, ledger.PULLS_LOG, ledger.FILLS_LOG)
NOW = T0 + pd.Timedelta("2D")
FILE = "candles/1m/20260101T060000Z.json.gz"  # un archivo grabado por el servidor


def ms(minute: int) -> int:
    """La apertura, en ms, del minuto que abre `minute` minutos después de T0."""
    return (T0 + pd.Timedelta(minutes=minute)).value // 1_000_000


def minute_catalog(root: Path, opens: Iterable[int]) -> Path:
    """Crea un catálogo con velas de 1m en los minutos `opens` (desde T0) y los registros vacíos.

    :returns: el catálogo, en `root/catalog`; los registros, en `root/raw/hyperliquid`.
    """
    candles = pd.DataFrame(
        [flat(10_000.0)] * len(list(opens)),
        index=T0 + pd.to_timedelta(list(opens), unit="min"),
        columns=["open", "high", "low", "close"],
    ).assign(volume=1000.0)
    ParquetDataCatalog(str(root / "catalog")).write_data(
        candles_to_bars(candles, INST, INTERVALS["1m"])
    )
    empty_logs(root)
    return root / "catalog"


def empty_logs(root: Path) -> Path:
    """Crea vacíos los tres registros con que se clasifica; devuelve su directorio."""
    archive = root / "raw" / "hyperliquid"
    archive.mkdir(parents=True)
    for name in LOGS:
        (archive / name).touch()
    return archive


def rebuilt(root: Path, minutes: Iterable[int]) -> None:
    """Anota `minutes` como reconstruidos, igual que `reconstruct.apply`."""
    record = {
        "at": f"{NOW:{ledger.TIME_FORMAT}}",
        "event": "filled",
        "bar_type": BAR,
        "minutes": [[ms(m), 1.0, 1.0, 1.0, 1.0, 1.0, 1] for m in minutes],
    }
    ledger.append(root / "raw" / "hyperliquid" / reconstruct.LOG, record)


def filled(root: Path, minutes: Iterable[int], name: str = FILE) -> None:
    """Anota `minutes` como rellenados con lo grabado en `name`, igual que la ingesta."""
    closes = {ms(m + 1) for m in minutes}
    ledger.record_fills(root / "raw" / "hyperliquid", NOW, BAR, {name: sorted(closes)})


def count(catalog: Path, days: int = 1, until: pd.Timestamp | None = None) -> gaps.Count:
    """Cuenta desde T0 con la regla sellada de prueba."""
    return gaps.count(catalog, T0, days, RULE, until)


def test_a_window_with_every_official_bar_has_no_gaps(tmp_path: Path) -> None:
    c = count(minute_catalog(tmp_path, range(DAY)))
    assert (c.minutes, c.gaps) == (DAY, 0)
    assert c.classes == {
        "missing": 0, "reconstructed": 0, "recorded": 0, "official": DAY, "unclassified": 0,
    }  # fmt: skip


@pytest.mark.parametrize(
    "gap",
    [range(50, 70), range(60, 75)],  # 20 minutes; una barra de 15m entera, de 01:00 a 01:15
)
def test_every_minute_without_a_bar_is_a_gap(tmp_path: Path, gap: range) -> None:
    # Sobre todo el calendario: este catálogo ni siquiera tiene barras de 15m.
    c = count(minute_catalog(tmp_path, [m for m in range(DAY) if m not in gap]))
    assert (c.classes["missing"], c.gaps) == (len(gap), len(gap))
    assert c.classes["official"] == DAY - len(gap)


def test_the_window_is_the_minutes_opening_from_start_to_start_plus_days(tmp_path: Path) -> None:
    # Solo hay cuatro velas: la que cierra en `start` (abre un minuto antes), las dos de los
    # bordes de dentro y la que abre en `start + days`. Y las cuatro constan como reconstruidas.
    catalog = minute_catalog(tmp_path, [-1, 0, DAY - 1, DAY])
    assert count(catalog).classes["official"] == 2
    rebuilt(tmp_path, [-1, 0, DAY - 1, DAY])
    c = count(catalog)
    assert (c.minutes, c.classes["reconstructed"], c.classes["missing"]) == (DAY, 2, DAY - 2)
    assert c.gaps == DAY
    two_days = count(catalog, days=2)
    assert (two_days.minutes, two_days.classes["reconstructed"]) == (2 * DAY, 3)


def test_a_reconstructed_minute_is_a_gap_and_is_still_simulated(tmp_path: Path) -> None:
    # La ventana, como la de una incubación: desde el cierre de la primera barra de 15m.
    path = quarters_catalog(
        tmp_path / "catalog", [flat(10_000.0)] * 12, {m: flat(10_000.0) for m in range(180)}
    )
    empty_logs(tmp_path)
    rebuilt(tmp_path, [70])
    start, end = T0 + pd.Timedelta("15min"), T0 + pd.Timedelta("3h")
    c = gaps.count(Path(path), start, 1, RULE, until=end)
    assert (c.minutes, c.classes["reconstructed"], c.gaps) == (165, 1, 1)
    # El runner no lo distingue: su vela está en el catálogo, y no falta ningún minuto.
    cfg = quarters_config(path, ("BUY 1.00000",))
    assert incubation_run(cfg).extra_metrics["unwatched_minutes"] == 0
    assert runner.run(cfg).extra_metrics["unwatched_minutes"] == 0


@pytest.mark.parametrize("server", servers.SERVERS.values(), ids=servers.SERVERS)
def test_no_server_fills_the_catalog_before_its_fills_are_counted(
    tmp_path: Path, server: servers.Server
) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    archive = server.archive(tmp_path / "raw" / "hyperliquid")
    ledger.record_fills(archive, NOW, BAR, {FILE: [ms(71)]})
    (archive / ledger.PULLS_LOG).touch()
    seen = [count(catalog).classes["recorded"]]
    # Revocado, y cortado antes de quitar su vela del catálogo: no puede pasar por limpio.
    ledger.record_revoked(archive, NOW, NOW, {FILE})
    seen.append(count(catalog).classes["unclassified"])
    assert not server.fills_catalog or seen == [1, 1], (
        f"{server.name} has fills_catalog on (data/servers.py), but gaps.count does not read its "
        "logs: a minute it filled counts as official, and a revoked one as clean. Teach gaps.py "
        "and the chain (incubate.LOGS) to read them first"
    )


def test_a_pull_with_files_left_out_counts_the_same(tmp_path: Path) -> None:
    # `odd`, un campo más de `accepted` (los extras de north con otra forma): no cambia la cuenta.
    catalog = minute_catalog(tmp_path, range(DAY))
    archive = tmp_path / "raw" / "hyperliquid"
    filled(tmp_path, [70])
    before = count(catalog)
    evidence = tmp_path / "x.tar"
    evidence.touch()
    extra = {"meta/20260101T060000Z.json.gz": (5, "ab" * 32)}
    ledger.record_accepted(archive, NOW, evidence, {}, {}, set(), left_out=extra)
    assert ledger.odd(archive) == extra and ledger.known(archive) == {}
    after = count(catalog)
    assert (after.classes, after.gaps) == (before.classes, before.gaps)


def test_a_revoked_minute_is_missing_again(tmp_path: Path) -> None:
    # El 70 se reconstruyó y el 80 se rellenó con lo grabado; los dos se revocaron después, y
    # sus velas salieron del catálogo.
    catalog = minute_catalog(tmp_path, [m for m in range(DAY) if m not in (70, 80)])
    archive = tmp_path / "raw" / "hyperliquid"
    rebuilt(tmp_path, [70])
    filled(tmp_path, [80])
    revoked = {
        "at": f"{NOW:{ledger.TIME_FORMAT}}", "event": "revoked", "bar_type": BAR,
        "removed": [[ms(70), ms(70)]], "gone": [], "changed": [], "note": "test",
    }  # fmt: skip
    ledger.append(archive / reconstruct.LOG, revoked)
    ledger.record_unfilled(archive, NOW, BAR, FILE, {ms(81)})
    c = count(catalog)
    assert (c.classes["missing"], c.gaps) == (2, 2)
    assert (c.classes["reconstructed"], c.classes["recorded"]) == (0, 0)


def test_what_the_server_recorded_is_clean(tmp_path: Path) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    filled(tmp_path, range(100, 130))
    c = count(catalog)
    assert (c.classes["recorded"], c.classes["official"], c.gaps) == (30, DAY - 30, 0)


def test_the_sealed_block_says_which_classes_are_gaps(tmp_path: Path) -> None:
    catalog = minute_catalog(tmp_path, range(10, DAY))
    filled(tmp_path, range(100, 130))
    rebuilt(tmp_path, range(200, 205))
    assert count(catalog).gaps == 10 + 5
    harder = RULE | {"classes": RULE["classes"] | {"recorded": "gap"}}
    assert gaps.count(catalog, T0, 1, harder).gaps == 10 + 5 + 30
    softer = RULE | {"classes": RULE["classes"] | {"reconstructed": "clean"}}
    assert gaps.count(catalog, T0, 1, softer).gaps == 10
    # Una clase que el bloque no nombra no se sabe si es hueco: cuenta como hueco.
    silent = RULE | {"classes": {k: v for k, v in RULE["classes"].items() if k != "official"}}
    assert gaps.count(catalog, T0, 1, silent).gaps == DAY - 30


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ({"classified_by": "server"}, "classified_by = 'server'"),
        ({"unit": "5m"}, "unit = '5m'"),
        ({"minutes_opening_in": "(start, start + days]"}, "minutes_opening_in"),
        ({"counted_over": "strategy_bars"}, "counted_over"),
        (
            {"classes": RULE["classes"] | {"recorded_not_checkable": "gap"}},
            "recorded_not_checkable",
        ),
        ({"classes": RULE["classes"] | {"official": "fine"}}, "official = 'fine'"),
        ({"classes": None}, "no instrument or no classes"),
        # Revisor del paso 2 de la incubación, m-3: lo que no se sabe clasificar es hueco, sellado.
        ({"otherwise": "clean"}, "otherwise = 'clean'"),
        ({"otherwise": None}, "otherwise = None"),
        ({"classes": RULE["classes"] | {"unclassified": "clean"}}, "'unclassified'"),
    ],
)
def test_a_sealed_block_this_cannot_count_is_refused(
    tmp_path: Path, change: dict, refusal: str
) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    with pytest.raises(gaps.CannotCount, match=refusal):
        gaps.count(catalog, T0, 1, RULE | change)


def test_a_bar_whose_source_the_records_contradict_is_a_gap(tmp_path: Path) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    archive = tmp_path / "raw" / "hyperliquid"
    # El 300 consta como reconstruido y como rellenado con lo grabado.
    rebuilt(tmp_path, [300])
    filled(tmp_path, [300])
    # Del 400 al 409 se rellenaron con un archivo que después se revocó, y se cortó al quitarlos.
    bad = "candles/1m/20260101T070000Z.json.gz"
    filled(tmp_path, range(400, 410), bad)
    ledger.record_revoked(archive, NOW, T0, {bad})
    # Y del 500 al 504, con uno que después se ignoró.
    worse = "candles/1m/20260101T090000Z.json.gz"
    filled(tmp_path, range(500, 505), worse)
    ledger.record_ignored(archive, NOW, worse, 1, "0" * 64, "x.tar", "test")
    c = count(catalog)
    assert (c.classes["unclassified"], c.gaps) == (16, 16)
    assert sum(c.classes.values()) == c.minutes
    assert (c.classes["reconstructed"], c.classes["recorded"]) == (0, 0)
    assert c.classes["official"] == DAY - 16


@pytest.mark.parametrize("name", LOGS)
def test_without_a_record_it_refuses_and_says_which(tmp_path: Path, name: str) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    (tmp_path / "raw" / "hyperliquid" / name).unlink()
    with pytest.raises(gaps.CannotCount, match=f"cannot read .*{name}"):
        count(catalog)


@pytest.mark.parametrize("name", LOGS)
@pytest.mark.parametrize(
    "line",
    [
        '{"event": "filled", "bar_ty',  # cortada al escribirla: `ledger.read` la saltaría
        "[1, 2]",
        '{"at": "2026-01-01T00:00:00Z"}',  # sin suceso
    ],
)
def test_an_unreadable_record_is_refused(tmp_path: Path, name: str, line: str) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    rebuilt(tmp_path, [70])
    filled(tmp_path, [80])
    with open(tmp_path / "raw" / "hyperliquid" / name, "a") as f:
        f.write(line + "\n")
    with pytest.raises(gaps.CannotCount, match=f"{name}, line"):
        count(catalog)


@pytest.mark.parametrize("name", LOGS)
def test_a_record_that_is_not_text_is_refused(tmp_path: Path, name: str) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    (tmp_path / "raw" / "hyperliquid" / name).write_bytes(b"\xff\xfe\n")
    with pytest.raises(gaps.CannotCount, match=f"cannot read .*{name}"):
        count(catalog)


@pytest.mark.parametrize(
    ("name", "record"),
    [
        # Un suceso que esta cuenta no conoce podría cambiar la clase de un minuto.
        (reconstruct.LOG, {"event": "replaced", "bar_type": BAR}),
        (ledger.FILLS_LOG, {"event": "refilled", "bar_type": BAR}),
        (ledger.PULLS_LOG, {"event": "disowned_all"}),  # revisor del paso 2, m-2
        # Y uno conocido al que le falta algo.
        (reconstruct.LOG, {"event": "filled", "bar_type": BAR}),
        (reconstruct.LOG, {"event": "revoked", "bar_type": BAR, "removed": [[0, 0]]}),
        (ledger.FILLS_LOG, {"event": "filled", "bar_type": BAR, "file": "x", "closes": []}),
        (ledger.FILLS_LOG, {"event": "unfilled", "bar_type": BAR, "file": FILE}),
        (ledger.PULLS_LOG, {"event": "revoked"}),
        (ledger.PULLS_LOG, {"event": "ignored", "file": FILE}),
    ],
)
def test_a_record_with_an_event_it_cannot_read_is_refused(
    tmp_path: Path, name: str, record: dict
) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    ledger.append(tmp_path / "raw" / "hyperliquid" / name, record)
    with pytest.raises(gaps.CannotCount, match=name):
        count(catalog)


def test_it_says_what_it_read_to_classify(tmp_path: Path) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    archive = tmp_path / "raw" / "hyperliquid"
    rebuilt(tmp_path, [70])
    before = count(catalog)
    assert set(before.read) == {*LOGS, gaps.BARS}
    for name in LOGS:
        assert before.read[name] == hashlib.sha256((archive / name).read_bytes()).hexdigest()
    filled(tmp_path, [80])
    after = count(catalog)
    assert after.read[ledger.FILLS_LOG] != before.read[ledger.FILLS_LOG]
    assert after.read[reconstruct.LOG] == before.read[reconstruct.LOG]
    assert after.read[gaps.BARS] == before.read[gaps.BARS]
    # Las velas de fuera de la ventana no cambian lo leído; una menos dentro, sí.
    other = minute_catalog(tmp_path / "other", range(-5, DAY + 5))
    assert count(other).read[gaps.BARS] == before.read[gaps.BARS]
    fewer = minute_catalog(tmp_path / "fewer", range(1, DAY))
    assert count(fewer).read[gaps.BARS] != before.read[gaps.BARS]


def test_a_record_that_changes_while_counting_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    read = reconstruct.reconstructed

    def read_then_grow(archive: Path, identifier: str) -> dict[int, list]:
        found = read(archive, identifier)
        rebuilt(tmp_path, [70])  # otro proceso reconstruye mientras tanto
        return found

    monkeypatch.setattr(reconstruct, "reconstructed", read_then_grow)
    with pytest.raises(gaps.CannotCount, match=f"{reconstruct.LOG} changed while"):
        count(catalog)


def test_halfway_it_counts_only_the_minutes_already_closed(tmp_path: Path) -> None:
    catalog = minute_catalog(tmp_path, [m for m in range(600) if m not in range(50, 70)])
    c = count(catalog, until=T0 + pd.Timedelta("10h"))
    assert (c.minutes, c.classes["missing"], c.gaps) == (600, 20, 20)
    # A medio minuto, el que está abierto no cuenta; antes de empezar, ninguno; y nunca más que
    # la ventana.
    assert count(catalog, until=T0 + pd.Timedelta("10h30s")).minutes == 600
    assert count(catalog, until=T0 - pd.Timedelta("1h")).minutes == 0
    assert count(catalog, until=T0 + pd.Timedelta("3D")).minutes == DAY
    # Sin `until`, lo que aún no ha llegado falta.
    assert count(catalog).gaps == 20 + DAY - 600


def test_the_start_is_a_whole_minute(tmp_path: Path) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    with pytest.raises(ValueError, match="a whole minute"):
        gaps.count(catalog, T0 + pd.Timedelta("30s"), 1, RULE)


def test_the_records_of_another_bar_type_do_not_count(tmp_path: Path) -> None:
    catalog = minute_catalog(tmp_path, range(DAY))
    other = "BTC-USD-PERP.HYPERLIQUID-1-MINUTE-LAST-EXTERNAL"
    archive = tmp_path / "raw" / "hyperliquid"
    record = {"at": "2026-01-02T00:00:00Z", "event": "filled", "bar_type": other,
              "minutes": [[ms(70), 1.0, 1.0, 1.0, 1.0, 1.0, 1]]}  # fmt: skip
    ledger.append(archive / reconstruct.LOG, record)
    ledger.record_fills(archive, NOW, other, {FILE: [ms(81)]})
    assert count(catalog).classes["official"] == DAY
    assert json.loads((archive / ledger.FILLS_LOG).read_text())["bar_type"] == other


@pytest.mark.parametrize("name", [reconstruct.LOG, ledger.FILLS_LOG])
@pytest.mark.parametrize("bar_type", [None, 1, "missing"])
def test_a_record_that_does_not_say_its_bar_type_is_refused(
    tmp_path: Path, name: str, bar_type: object
) -> None:
    # Revisor del paso 2 de la incubación, m-2: quien lee estos registros salta el suceso de otro
    # tipo de barra, también el que no lo dice, y su minuto pasaría por oficial.
    catalog = minute_catalog(tmp_path, range(DAY))
    record: dict = {
        "at": "2026-01-02T00:00:00Z",
        "event": "filled",
        "bar_type": bar_type,
        "minutes": [[ms(70), 1.0, 1.0, 1.0, 1.0, 1.0, 1]],
        "file": FILE,
        "closes": [[ms(71), ms(71)]],
    }
    if bar_type == "missing":
        del record["bar_type"]
    rebuilt(tmp_path, [80])
    filled(tmp_path, [90])
    ledger.append(tmp_path / "raw" / "hyperliquid" / name, record)
    with pytest.raises(gaps.CannotCount, match=f"{name}, line 2: a 'filled' record without its"):
        count(catalog)


def test_it_reads_every_event_the_pulls_log_has(tmp_path: Path) -> None:
    # Revisor del paso 2 de la incubación, m-2: los cinco sucesos que escribe ledger.py, con sus
    # propias funciones. Si ledger.py añade otro, la cuenta se negará hasta conocerlo.
    catalog = minute_catalog(tmp_path, range(DAY))
    archive = tmp_path / "raw" / "hyperliquid"
    evidence = tmp_path / "pull.tar"
    evidence.write_bytes(b"tar")
    ledger.record_accepted(archive, NOW, evidence, {FILE: (3, "0" * 64)}, {})
    ledger.record_failed(archive, NOW, evidence, "incomplete", "test")
    ledger.record_failed(archive, NOW, evidence, "incident", "test")
    ledger.record_revoked(archive, NOW, T0, {"candles/1m/20260101T070000Z.json.gz"})
    ledger.record_ignored(archive, NOW, FILE, 3, "0" * 64, "pull.tar", "test")
    written = [r["event"] for r in ledger.read(archive / ledger.PULLS_LOG)]
    assert sorted(written) == sorted(gaps.EVENTS[ledger.PULLS_LOG])
    assert count(catalog).gaps == 0


def test_the_sealed_block_says_what_it_cannot_classify_is_a_gap(tmp_path: Path) -> None:
    # Revisor del paso 2 de la incubación, m-3: `unclassified`, y la clase que `classes` no nombre,
    # son hueco por el bloque (`otherwise`), no por el código. Sin esa línea, se niega.
    assert RULE["otherwise"] == "gap"
    assert gaps.understood(RULE) == RULE["classes"] | {"unclassified": "gap"}
    silent = RULE | {"classes": {k: v for k, v in RULE["classes"].items() if k != "official"}}
    assert gaps.understood(silent)["official"] == "gap"
    catalog = minute_catalog(tmp_path, range(DAY))
    without = {k: v for k, v in RULE.items() if k != "otherwise"}
    with pytest.raises(gaps.CannotCount, match="otherwise = None"):
        gaps.count(catalog, T0, 1, without)
