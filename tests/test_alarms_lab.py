"""El Lab de las alarmas: cada repetición queda guardada y apuntada, el contador y el ritmo.

Con catálogos de juguete y el registro de pruebas de los tests (conftest), nunca el común.
"""

import hashlib
import importlib
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.alarms import config, lab, replay
from cayiforge.alarms.alert import Alert
from cayiforge.alarms.config import AlarmSpec
from cayiforge.backtest import trials
from test_alarms import MINUTE_MS, cli, closes_bars, percent_b, price, toml, write

# Cierres de los minutos 1 a 8: con el tramo desde el minuto 4, suena en el 4, el 5 y el 7.
CLOSES = [99000.0, 99000.0, 99500.0, 100500.0, 99000.0, 99000.0, 100200.0, 99000.0]
START, END = replay.utc("1970-01-01T00:04"), replay.utc("1970-01-01T00:08")


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Un registro de prueba propio, con su `alarm-runs/` al lado, en `tmp_path`."""
    root = tmp_path / "trials"
    monkeypatch.setenv(trials.ENV, str(root))
    return root


def toy_catalog(tmp_path: Path, closes: list[float] = CLOSES) -> Path:
    """Escribe un catálogo de juguete con velas de 1m de `closes`, del minuto 1 en adelante."""
    catalog = tmp_path / "catalog"
    ParquetDataCatalog(str(catalog)).write_data(closes_bars(closes))
    return catalog


def alarm_events(root: Path) -> list[dict]:
    """Devuelve los `alarm_replay` del registro `root`."""
    return [e for e in trials.read(root).events if e["event"] == lab.EVENT]


def test_a_replay_is_saved_and_then_recorded(tmp_path: Path, registry: Path) -> None:
    catalog = toy_catalog(tmp_path)
    alarm = price()
    done = lab.record_replay([alarm], START, END, catalog)
    (event,) = alarm_events(registry)
    assert event == done.line
    # El id, como `trials.new_id`: la hora UTC, el nombre y 4 hex al azar.
    assert re.fullmatch(r"[0-9]{8}-[0-9]{6}-toy-[0-9a-f]{4}", done.replay_id)
    assert trials.ID.fullmatch(done.replay_id)
    assert done.directory == tmp_path / "alarm-runs" / done.replay_id
    assert set(event) == {
        "v", "at", "prev", "event", "replay_id", "git", "checkout", "catalog_path", "window",
        "data_read_sha256", "alarms", "engine_sha256", "output_sha256",
    }  # fmt: skip
    assert set(event["git"]) == {"commit", "dirty"}  # ni los nombres sin seguimiento
    # Sobre qué catálogo y desde qué checkout, como el `launch` de un backtest.
    assert event["catalog_path"] == str(catalog.resolve())
    assert event["checkout"] == str(lab.store.REPO)
    assert event["window"] == {
        "start": "1970-01-01T00:04:00+00:00", "end": "1970-01-01T00:08:00+00:00",
        "first_bar_close": 4 * MINUTE_MS, "last_bar_close": 7 * MINUTE_MS, "bars": 4,
        "unwarmed": 0, "gaps": [],
    }  # fmt: skip
    (entry,) = event["alarms"]
    assert entry == {
        "name": "toy", "path": "cayiforge.alarms.price:PriceLevel",
        "alarm_sha256": alarm.alarm_sha256,
        "code_sha256": config.loaded_sha256("cayiforge.alarms.price"),
        "codeless_sha256": lab.codeless_sha256(alarm), "params": dict(alarm.params),
        "trigger": "cross", "instrument": alarm.instrument, "bar": "1m", "urgent": False,
        "alerts": {"touch_down": 1, "touch_up": 2},
    }  # fmt: skip
    assert event["engine_sha256"] == config.loaded_engine_sha256()
    # La salida: los avisos en su línea canónica, con el sha256 apuntado, y el evento con el ritmo.
    output = (done.directory / lab.ALERTS).read_bytes()
    assert event["output_sha256"] == hashlib.sha256(output).hexdigest()
    alerts = [Alert.from_json(line) for line in output.decode().splitlines()]
    assert (
        alerts == done.replayed.alerts == replay.replay_catalog([alarm], START, END, catalog).alerts
    )
    saved = json.loads((done.directory / lab.RECORD).read_text())
    assert set(saved) == {"v", "event", "rhythm"} and saved["v"] == lab.RECORD_V == 1
    assert saved["event"] == {k: v for k, v in event.items() if k not in ("v", "at", "prev")}
    assert saved["rhythm"] == done.rhythm and "toy" in saved["rhythm"]["alarms"]
    assert sorted(p.name for p in done.directory.parent.iterdir()) == [done.replay_id]


def test_the_catalog_path_is_resolved(
    tmp_path: Path, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Lo normal es `data/catalog`, relativa y un symlink en cada worktree: se apunta la ruta real.
    catalog = toy_catalog(tmp_path)
    (tmp_path / "link").symlink_to(catalog)
    monkeypatch.chdir(tmp_path)
    done = lab.record_replay([price()], START, END, "link")
    assert done.line["catalog_path"] == str(catalog.resolve())


def test_the_data_hash_covers_what_was_read_with_its_warmup(tmp_path: Path, registry: Path) -> None:
    catalog = toy_catalog(tmp_path)
    first = lab.record_replay([price()], START, END, catalog).line
    # Otra vela fuera de lo leído (el minuto 9, tras el tramo) no cambia la huella.
    ParquetDataCatalog(str(catalog)).write_data(closes_bars([99000.0], minutes=[9]))
    again = lab.record_replay([price()], START, END, catalog).line
    assert again["data_read_sha256"] == first["data_read_sha256"]
    # Una vela distinta en el calentamiento (el minuto 2: con "cross", lee 2 antes), sí.
    other = tmp_path / "other"
    other.mkdir()
    changed = toy_catalog(other, [99000.0, 98000.0, *CLOSES[2:]])
    moved = lab.record_replay([price()], START, END, changed).line
    assert moved["data_read_sha256"] != first["data_read_sha256"]
    assert moved["output_sha256"] == first["output_sha256"]  # suena igual, con otros datos


def test_every_rule_it_can_give_is_counted_even_with_no_alerts(
    tmp_path: Path, registry: Path
) -> None:
    # Un %B sobre precios que no salen de las bandas no suena: sus dos reglas salen con 0. Y un
    # nivel con `side = "above"` solo puede dar `touch_up`: `touch_down` no sale.
    catalog = toy_catalog(tmp_path)
    quiet, above = variant(percent_b(length=3), name="pb"), price(side="above")
    done = lab.record_replay([quiet, above], START, END, catalog)
    pb, level = done.line["alarms"]
    assert pb["alerts"] == {"above_upper": 0, "below_lower": 0}
    assert level["alerts"] == {"touch_up": 2}
    assert list(done.rhythm["alarms"]["pb"]["rules"]) == ["above_upper", "below_lower"]
    assert done.rhythm["alarms"]["pb"]["rules"]["above_upper"]["alerts"] == 0
    assert list(done.rhythm["alarms"]["toy"]["rules"]) == ["touch_up"]


def test_the_gaps_are_recorded_as_the_missing_bars(tmp_path: Path, registry: Path) -> None:
    catalog = tmp_path / "catalog"
    closes = [99000.0, 99000.0, 99500.0, 100500.0, 99000.0]
    ParquetDataCatalog(str(catalog)).write_data(closes_bars(closes, minutes=[1, 2, 3, 30, 31]))
    done = lab.record_replay([price()], replay.utc("1970-01-01T00:30"),
                             replay.utc("1970-01-01T00:40"), catalog)  # fmt: skip
    # Faltan las velas que cierran del minuto 4 al 29: 26.
    assert done.line["window"]["gaps"] == [[4 * MINUTE_MS, 29 * MINUTE_MS, 26]]


AUDITED = ("open", "os.", "shutil.", "subprocess.", "socket.", "pty.", "ctypes.dlopen")
WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
READS = ("os.listdir", "os.scandir", "os.readlink", "os.getxattr", "os.listxattr",
         "socket.gethostname")  # fmt: skip
SEEN: list[list[str]] = []  # las cosas que ve el gancho mientras alguien escucha
HOOKS: list[object] = []  # un gancho no se quita: se pone una vez por proceso


def hook(event: str, args: tuple[Any, ...]) -> None:
    """Apunta, mientras alguien escucha, cualquier escritura, proceso o conexión.

    Un `open` cuenta solo si escribe; los demás `os.*`, solo los que cambian algo (leer un
    directorio o un enlace no).
    """
    if not SEEN or not event.startswith(AUDITED):
        return
    if event == "open":
        mode, flags = args[1], args[2]
        writes = (isinstance(flags, int) and flags & WRITES) or (
            isinstance(mode, str) and any(c in mode for c in "wax+")
        )
        if writes:
            SEEN[-1].append(f"open {args[0]} {mode}")
        return
    # Leer, sin cambiar nada: un directorio, un enlace o el nombre de la máquina (Nautilus lo
    # pide al crear el motor; no sale a la red).
    if event in READS:
        return
    SEEN[-1].append(event)


@contextmanager
def watched() -> Iterator[list[str]]:
    """Escucha con el gancho de auditoría lo que pasa dentro del `with` (`hook`)."""
    if hook not in HOOKS:
        sys.addaudithook(hook)
        HOOKS.append(hook)
    SEEN.append([])
    try:
        yield SEEN[-1]
    finally:
        SEEN.pop()


def test_replay_and_replay_catalog_never_write(tmp_path: Path, registry: Path) -> None:
    # Las del vivo y las del Lab: solo `record_replay` apunta. Ni archivos, ni procesos, ni red
    # (lo que haga el código en Rust de Nautilus no pasa por el gancho de Python).
    catalog = toy_catalog(tmp_path)
    bars = closes_bars(CLOSES)
    replay.replay([price()], bars)  # una primera vez, que cargue lo que tenga que cargar
    with watched() as seen:
        assert replay.replay([price()], bars)
        assert replay.replay_catalog([price()], START, END, catalog).alerts
    assert seen == []
    assert not registry.exists() and not (tmp_path / "alarm-runs").exists()
    # El gancho sí ve una escritura.
    with watched() as seen:
        (tmp_path / "x").write_text("x")
    assert seen and seen[0].startswith("open")


def test_without_a_registry_the_cli_refuses(
    tmp_path: Path, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = toy_catalog(tmp_path)
    path = write(tmp_path, "btc-100k", toml())
    argv = ["replay", str(path), "--start", "1970-01-01T00:04", "--end", "1970-01-01T00:08",
            "--catalog", str(catalog)]  # fmt: skip
    # Un registro perdido (quedan sus rentabilidades): se niega, como un backtest, sin repetir.
    (registry / "returns").mkdir(parents=True)
    (registry / "returns" / "x.parquet").write_bytes(b"")
    out = cli(*argv)
    assert out.returncode == 1 and "the registry was lost" in out.stderr
    assert out.stdout == "" and "Traceback" not in out.stderr
    assert not (registry / trials.LOG).exists() and not (tmp_path / "alarm-runs").exists()
    # Y si es el común, que nunca se empieza solo, tampoco.
    (registry / "returns" / "x.parquet").unlink()
    monkeypatch.setattr(trials, "is_common", lambda root, repo=None: True)
    main = importlib.import_module("cayiforge.alarms.__main__").main
    with pytest.raises(SystemExit, match="the common one is never started from zero"):
        main(argv)
    assert not (registry / trials.LOG).exists() and not (tmp_path / "alarm-runs").exists()


def test_each_test_has_its_own_alarm_runs() -> None:
    # Con el registro de conftest, junto a él no hay nada de otros tests: las huérfanas cuentan
    # (`tried_text`), y un `alarm-runs/` común a la sesión las mezclaría.
    assert list(lab.alarm_runs_location().parent.iterdir()) == []


def test_a_test_without_the_variable_writes_nothing(
    tmp_path: Path, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Como con `pytest --noconftest`: sin CAYIFORGE_TRIALS, `trials.location` daría el común. Aquí
    # da un temporal, para ver que no queda ni la carpeta: la guarda va antes de leer y guardar.
    catalog = toy_catalog(tmp_path)
    monkeypatch.delenv(trials.ENV)
    monkeypatch.setattr(trials, "location", lambda repo=None: registry)

    def never(*args: object, **kwargs: object) -> None:
        raise AssertionError("read or replayed before the guard")

    # Ni lee el registro, ni git, ni repite: la guarda de `save` llegaría tarde.
    monkeypatch.setattr(trials, "read_checked", never)
    monkeypatch.setattr(lab.store, "git_state", never)
    monkeypatch.setattr(lab.replay, "replay_catalog", never)
    with pytest.raises(RuntimeError, match="without CAYIFORGE_TRIALS"):
        lab.record_replay([price()], START, END, catalog)
    assert not registry.exists() and not (tmp_path / "alarm-runs").exists()
    with pytest.raises(RuntimeError, match="without CAYIFORGE_TRIALS"):
        lab.save(tmp_path / "alarm-runs", "x", "", {})
    assert not (tmp_path / "alarm-runs").exists()


def test_nothing_is_recorded_if_saving_fails(tmp_path: Path, registry: Path) -> None:
    catalog = toy_catalog(tmp_path)
    (tmp_path / "alarm-runs").write_text("not a directory")
    with pytest.raises(OSError):
        lab.record_replay([price()], START, END, catalog)
    assert alarm_events(registry) == []


def test_a_failed_save_leaves_no_folder(
    tmp_path: Path, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(path: Path, obj: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(lab.store, "write_json", full)
    with pytest.raises(OSError, match="No space left"):
        lab.record_replay([price()], START, END, toy_catalog(tmp_path))
    assert alarm_events(registry) == [] and list((tmp_path / "alarm-runs").iterdir()) == []


def test_if_recording_fails_the_folder_is_an_orphan(
    tmp_path: Path, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = toy_catalog(tmp_path)
    kept = lab.record_replay([price()], START, END, catalog)

    def broken(event: dict, root: Path | None = None) -> dict:
        raise RuntimeError("the disk went away")

    with monkeypatch.context() as patched, pytest.raises(RuntimeError, match="went away"):
        patched.setattr(trials, "append", broken)  # solo aquí: las guardas de conftest siguen
        lab.record_replay([price()], START, END, catalog)
    out = tmp_path / "alarm-runs"
    (orphan,) = [p for p in out.iterdir() if p.name != kept.replay_id]
    # La huérfana cuenta (una repetición vista es un intento), leída de su replay.json, y señalada.
    counted, warnings = lab.tried_text(registry)
    assert "in 2 replays, including 1 saved but not recorded, from " in counted[0]
    assert warnings == [
        f"warning: 1 replay in {out}/ with no alarm_replay in the registry (recording "
        "failed, or the line is gone: check the chain), counted from replay.json, which "
        f"nothing anchors: {orphan.name}"
    ]
    # Con su replay.json roto, no se sabe de qué alarma es: cuenta como "unreadable". Igual si su
    # evento no es un alarm_replay, si le falta el `v` o si es de otra carpeta: nunca resta.
    record = json.loads((orphan / lab.RECORD).read_text())
    other = trials.new_id("toy", replay.utc("2026-12-11T10:00"))
    for broken_record in [
        "{",
        json.dumps({**record, "event": {**record["event"], "event": "launch"}}),
        json.dumps({**record, "event": {k: v for k, v in record["event"].items() if k != "event"}}),
        json.dumps({k: v for k, v in record.items() if k != "v"}),
        json.dumps({**record, "event": {**record["event"], "replay_id": other}}),
    ]:
        (orphan / lab.RECORD).write_text(broken_record)
        counted, warnings = lab.tried_text(registry)
        assert "in 1 replay, from " in counted[0], broken_record
        assert counted[1] == "plus 1 unreadable replay, of no alarm (see the warnings)"
        assert (
            f"with a replay.json that cannot be read, counted as unreadable: {orphan.name}"
            in (warnings[0])
        )
    # Si la salida de una apuntada cambió, lo dice; y si falta su carpeta, una nota.
    (kept.directory / lab.ALERTS).write_text("")
    changed = lab.tried_text(registry)[1]
    assert f"with an alerts.jsonl that is not the recorded one: {kept.replay_id}" in changed[1]
    for p in kept.directory.iterdir():
        p.unlink()
    kept.directory.rmdir()
    counted, missing = lab.tried_text(registry)
    assert "in 1 replay, from " in counted[0]  # sigue contando
    assert missing[1] == (
        f"note: 1 recorded replay with no saved output in {out}/: still counted (the registry "
        "keeps the hashes); the output is not recovered, and replaying makes a new replay, to "
        f"compare by output_sha256: {kept.replay_id}"
    )


def test_a_replay_json_that_is_not_the_recorded_one_is_shown(
    tmp_path: Path, registry: Path
) -> None:
    done = lab.record_replay([price()], START, END, toy_catalog(tmp_path))
    assert lab.tried_text(registry)[1] == []  # tal cual se guardó, cuadra
    path = done.directory / lab.RECORD
    original = json.loads(path.read_text())
    edits: list[tuple[Any, ...]] = [
        ("event", "alarms", 0, "alerts", "touch_up", 99),
        ("event", "window", "bars", 1),
        ("v", 2),  # otro formato: este código no sabe leerlo
    ]
    for *keys, value in [*edits, ("v", None)]:
        edited = json.loads(json.dumps(original))
        target = edited
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value
        if value is None:
            del target[keys[-1]]
        path.write_text(json.dumps(edited))
        (warning,) = lab.tried_text(registry)[1]
        assert warning == (
            f"warning: 1 replay in {tmp_path / 'alarm-runs'}/ with a replay.json that is not the "
            f"recorded event: {done.replay_id}"
        ), keys
    path.write_text("{")
    assert len(lab.tried_text(registry)[1]) == 1


def test_a_saved_rhythm_stays_good_when_the_rhythm_changes(
    tmp_path: Path, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # El ritmo de replay.json es el que se midió al repetir, como el metrics.json de un run: no se
    # vuelve a medir. Un retoque de cómo se mide (otra noche) no marca las guardadas como cambiadas.
    done = lab.record_replay([price()], START, END, toy_catalog(tmp_path))
    monkeypatch.setattr(lab, "NIGHT_HOURS", (0, 7))
    assert lab.tried_text(registry)[1] == []
    # Y su ritmo, ni siquiera editado: no hay de dónde sacar el bueno sin volver a medir.
    path = done.directory / lab.RECORD
    edited = json.loads(path.read_text())
    edited["rhythm"]["alarms"]["toy"]["all"]["at_night"] = 999
    path.write_text(json.dumps(edited))
    assert lab.tried_text(registry)[1] == []


def test_the_note_on_missing_outputs_does_not_grow_without_end(registry: Path) -> None:
    ids = [f"20261211-10000{k}-toy-000{k}" for k in range(5)]
    for replay_id in ids:
        recorded(registry, replay_id, price())
    (note,) = lab.tried_text(registry)[1]
    assert note.startswith("note: 5 recorded replays with no saved output in ")
    assert note.endswith(f": {', '.join(ids[:3])} and 2 more")


def test_an_unfinished_save_is_not_counted_but_shown(tmp_path: Path, registry: Path) -> None:
    recorded(registry, "20261211-100000-toy-0000", price())
    (tmp_path / "alarm-runs" / ".20261211-100001-toy-0001.partial").mkdir(parents=True)
    counted, warnings = lab.tried_text(registry)
    assert "in 1 replay, from " in counted[0]
    assert warnings[0].startswith(f"warning: 1 unfinished save in {tmp_path / 'alarm-runs'}/")
    assert warnings[0].endswith(": .20261211-100001-toy-0001.partial")


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        ({"replay_id": "20261211-100000-toy-0000", "alarms": {"a": 1}}, "no list of alarms"),
        ({"replay_id": "20261211-100000-toy-0000", "alarms": [{"a": 1}]}, "an alarm without"),
        ({"alarms": []}, "its replay_id None is not like a run id"),
        ({"replay_id": "20261399-100000-toy-0000", "alarms": []}, "has no valid date"),
    ],
)
def test_a_wrong_alarm_replay_line_is_counted_as_unreadable(
    registry: Path, event: dict, reason: str
) -> None:
    recorded(registry, "20261211-090000-toy-0000", price())
    trials.append({"event": lab.EVENT, **event}, registry)
    counted, warnings = lab.tried_text(registry)
    assert "in 1 replay, from 2026-12-11 09:00 to 2026-12-11 09:00 UTC" in counted[0]
    assert counted[1] == "plus 1 unreadable replay, of no alarm (see the warnings)"
    assert warnings[0].startswith(
        f"warning: line 2 of {registry / trials.LOG} is an alarm_replay that cannot be read ("
    )
    assert reason in warnings[0] and warnings[0].endswith("): counted as unreadable")


def test_code_changed_during_the_run_records_nothing(
    tmp_path: Path, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = toy_catalog(tmp_path)
    monkeypatch.setattr(config, "code_sha256", lambda path: "0" * 64)
    with pytest.raises(RuntimeError, match="code changed during the run: engine, .*price"):
        lab.record_replay([price()], START, END, catalog)
    assert alarm_events(registry) == [] and not (tmp_path / "alarm-runs").exists()


def test_no_bars_records_nothing(tmp_path: Path, registry: Path) -> None:
    with pytest.raises(lab.NoBars, match="no 1m bars of BTC-USD-PERP.HYPERLIQUID"):
        lab.record_replay([price()], START, END, tmp_path / "none")
    assert alarm_events(registry) == [] and not (tmp_path / "alarm-runs").exists()


# --- El contador ---------------------------------------------------------------------------


def variant(alarm: AlarmSpec, **changes: object) -> AlarmSpec:
    """Copia `alarm` con `changes` (el nombre, el instrumento…), resuelta otra vez."""
    fields = {k: getattr(alarm, k) for k in ("name", "instrument", "bar", "path", "params",
                                             "trigger", "urgent")}  # fmt: skip
    return AlarmSpec(**{**fields, **changes})


def recorded(root: Path, replay_id: str, *alarms: AlarmSpec) -> None:
    """Apunta en `root` un `alarm_replay` de `alarms`, sin repetir (solo lo que cuenta `tried`)."""
    entries = [lab.alarm_entry(a, Counter()) for a in alarms]
    trials.append({"event": lab.EVENT, "replay_id": replay_id, "alarms": entries}, root)


def test_the_counter_survives_a_rename_and_another_instrument(
    registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trials.append({"event": "launch", "run_id": "r", "family": "f"}, registry)  # no es de alarmas
    alarm = price()
    a, b, c, d, e = (f"20261211-1{k}0000-toy-000{k}" for k in range(5))
    recorded(registry, a, alarm)
    recorded(registry, b, variant(alarm, name="btc-100k"))  # renombrarla: la misma config
    recorded(registry, c, variant(alarm, instrument="BTC-USDT-PERP.BINANCE"))  # otra config
    recorded(registry, d, price(level=90000.0), percent_b())
    # Un retoque del código de price.py: otra config en bruto, la misma sin el código.
    monkeypatch.setitem(config.LOADED_ALARMS, "cayiforge.alarms.price", "f" * 64)
    recorded(registry, e, price())
    found = lab.tried(trials.read(registry).events)
    assert list(found) == [
        "cayiforge.alarms.bollinger:PercentB",
        "cayiforge.alarms.price:PriceLevel",
    ]
    level = found["cayiforge.alarms.price:PriceLevel"]
    assert (len(level.configs), len(level.codeless), len(level.replays)) == (4, 3, 5)
    assert len(found["cayiforge.alarms.bollinger:PercentB"].replays) == 1
    counted, _ = lab.tried_text(registry)
    assert counted[1] == (
        "PriceLevel (cayiforge.alarms.price:PriceLevel): at least 4 configs tried (3 without "
        "counting code changes), in 5 replays, from 2026-12-11 10:00 to 2026-12-11 14:00 UTC"
    )
    assert counted[-1].startswith("at least: tuning an alarm by eye")


def test_the_cli_replays_records_and_counts(tmp_path: Path, registry: Path) -> None:
    # De punta a punta, como lo lanzaría Cayi, con el registro de prueba (la variable solo vale
    # en un proceso lanzado por un test: `trials.location`).
    catalog = toy_catalog(tmp_path)
    path = write(tmp_path, "btc-100k", toml())
    # Sin registro, lo dice y falla (no "no alarm replays").
    empty = cli("trials")
    assert empty.returncode == 1 and empty.stdout == "" and "Traceback" not in empty.stderr
    assert empty.stderr.startswith(f"error: no trials registry in {registry / trials.LOG}: ")
    out = cli("replay", str(path), "--start", "1970-01-01T00:04", "--end", "1970-01-01T00:08",
              "--catalog", str(catalog))  # fmt: skip
    assert out.returncode == 0, out.stderr
    assert len(out.stdout.splitlines()) == 3
    (event,) = alarm_events(registry)
    assert f"recorded as {event['replay_id']}, output in {tmp_path / 'alarm-runs'}" in out.stderr
    assert "rhythm over 4 min (per day" in out.stderr
    assert "  btc-100k: 3 alerts; per day median n/a, max 3; max in one hour 3;" in out.stderr
    assert "    touch_up: 2 alerts;" in out.stderr
    counted = cli("trials")
    assert counted.returncode == 0 and counted.stderr == ""
    assert counted.stdout.startswith(
        "PriceLevel (cayiforge.alarms.price:PriceLevel): at least 1 config tried (1 without "
        "counting code changes), in 1 replay, from "
    )


@pytest.mark.parametrize(
    ("dirty", "said"),
    [(True, "the tree has uncommitted changes"), (None, "git could not read the tree")],
)
def test_a_replay_from_a_dirty_tree_says_so(
    tmp_path: Path,
    registry: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dirty: bool | None,
    said: str,
) -> None:
    catalog = toy_catalog(tmp_path)
    path = write(tmp_path, "btc-100k", toml())
    main = importlib.import_module("cayiforge.alarms.__main__").main
    argv = ["replay", str(path), "--start", "1970-01-01T00:04", "--end", "1970-01-01T00:08",
            "--catalog", str(catalog)]  # fmt: skip
    monkeypatch.setattr(lab.store, "git_state", lambda: {"commit": "c", "dirty": False})
    main(argv)
    assert "warning: " not in capsys.readouterr().err
    monkeypatch.setattr(lab.store, "git_state", lambda: {"commit": "c", "dirty": dirty})
    main(argv)
    err = capsys.readouterr().err
    assert (
        f"warning: {said}: the event keeps the resolved params and the hashes of the code, " in err
    )
    assert "but not the code, so this replay may not be repeatable from a commit" in err


def test_trials_with_an_empty_registry_says_there_are_none(registry: Path) -> None:
    registry.mkdir()
    (registry / trials.LOG).write_bytes(b"")
    out = cli("trials")
    assert out.returncode == 0 and out.stderr == ""
    assert out.stdout == f"no alarm replays in {registry / trials.LOG}\n"


def test_trials_shows_a_broken_chain_and_fails(registry: Path) -> None:
    for k in range(3):
        recorded(registry, f"20261211-10000{k}-toy-000{k}", price())
    log = registry / trials.LOG
    lines = log.read_bytes().splitlines(keepends=True)
    log.write_bytes(lines[0] + lines[2])  # una línea borrada: el contador baja sin decirlo
    out = cli("trials")
    assert out.returncode == 1 and "Traceback" not in out.stderr
    assert out.stdout.startswith("PriceLevel (cayiforge.alarms.price:PriceLevel): at least 1 ")
    assert "in 2 replays" in out.stdout
    errors = out.stderr.splitlines()
    assert errors[0] == "warning: line 2 does not follow the previous one"  # antes que nada
    assert errors[-1] == (
        "error: the registry chain is broken (the first warnings): the counter may be short"
    )
    # Y con la cadena entera, sale con 0.
    log.write_bytes(lines[0])
    assert cli("trials").returncode == 0


# --- El ritmo ------------------------------------------------------------------------------


def ms(text: str) -> int:
    """Pasa una hora UTC ("2026-03-29 05:30") a ms."""
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)


@pytest.mark.parametrize(
    ("utc", "night"),
    [
        ("2026-03-28 06:30", True),  # 07:30 en invierno (CET)
        ("2026-03-28 22:30", False),  # 23:30
        ("2026-03-28 23:00", True),  # 00:00 del 29
        ("2026-03-29 05:30", True),  # 07:30, ya en verano (CEST desde la 01:00 UTC)
        ("2026-03-29 06:30", False),  # 08:30: con la hora de invierno sería de noche
        ("2026-10-24 06:00", False),  # 08:00 en verano
        ("2026-10-24 22:00", True),  # 00:00 del 25, en verano
        ("2026-10-25 06:59", True),  # 07:59, ya en invierno
        ("2026-10-25 07:00", False),  # 08:00
    ],
)
def test_the_night_is_counted_in_madrid_time_across_the_clock_change(utc: str, night: bool) -> None:
    t = ms(utc)
    assert lab.pace([t], t - MINUTE_MS, t, ZoneInfo(lab.MADRID))["at_night"] == int(night)


def test_the_pace_of_some_alerts() -> None:
    zone = ZoneInfo(lab.MADRID)
    day, hour = lab.DAY_MS, lab.HOUR_MS
    # Dos días y medio: 3 avisos el primero, 1 el segundo y 2 en el medio día del final.
    first = [hour, hour + 10 * MINUTE_MS, hour + 50 * MINUTE_MS]
    times = [*first, day + 5 * hour, 2 * day + hour, 2 * day + 2 * hour]
    p = lab.pace(times, 0, 2 * day + 12 * hour, zone)
    assert p["alerts"] == 6
    assert p["per_day_median"] == 2  # de 3 y 1: el medio día no entra
    assert p["per_day_max"] == 3
    assert p["max_in_one_hour"] == 3  # 1:00, 1:10 y 1:50
    # Del 1:50 del primer día al 5:00 del segundo.
    assert p["longest_silence"] == [hour + 50 * MINUTE_MS, day + 5 * hour]
    assert p["longest_silence_ms"] == day + 3 * hour + 10 * MINUTE_MS
    # Un aviso en el cierre justo de un bloque es de ese bloque.
    assert lab.pace([day], 0, 2 * day, zone)["per_day_max"] == 1
    assert lab.pace([day, day + 1], 0, 2 * day, zone)["per_day_median"] == 1
    # Sin avisos, el silencio es el tramo entero; sin un día entero, no hay mediana.
    quiet = lab.pace([], 0, 5 * hour, zone)
    assert (quiet["longest_silence_ms"], quiet["per_day_median"], quiet["per_day_max"]) == (
        5 * hour, None, 0
    )  # fmt: skip


def test_the_longest_silence_leaves_out_the_missing_bars() -> None:
    # Velas de los minutos 1-4 y 200-202: faltan las que cierran del 5 al 199. Ese hueco no es
    # la alarma callada.
    zone, m = ZoneInfo(lab.MADRID), MINUTE_MS
    missing = lab.missing_in([[5 * m, 199 * m, 195]], m, 0, 202 * m)
    assert missing == [(4 * m, 199 * m, 195)]
    p = lab.pace([4 * m, 200 * m], 0, 202 * m, zone, missing)
    # De 4 a 200 solo hay una vela (la 200): 1 min. El más largo es el del principio.
    assert (p["longest_silence"], p["longest_silence_ms"]) == ([0, 4 * m], 4 * m)
    assert p["longest_silence_missing_bars"] == 0
    # Con el aviso en el minuto 2, el de 2 a 200 son 3 min de velas, con 195 que faltan dentro.
    p = lab.pace([2 * m, 200 * m], 0, 202 * m, zone, missing)
    assert (p["longest_silence"], p["longest_silence_ms"]) == ([2 * m, 200 * m], 3 * m)
    assert p["longest_silence_missing_bars"] == 195
    # Un hueco del calentamiento, antes del tramo, no cuenta; uno a medias, solo lo de dentro.
    assert lab.missing_in([[2 * m, 3 * m, 2]], m, 3 * m, 10 * m) == []
    assert lab.missing_in([[2 * m, 6 * m, 5]], m, 3 * m, 10 * m) == [(3 * m, 6 * m, 3)]


def test_the_rhythm_says_how_many_bars_are_missing(tmp_path: Path, registry: Path) -> None:
    catalog = tmp_path / "catalog"
    minutes = [1, 2, 3, 4, 5, 30, 31]
    ParquetDataCatalog(str(catalog)).write_data(closes_bars([99000.0] * 7, minutes=minutes))
    done = lab.record_replay([price()], replay.utc("1970-01-01T00:04"),
                             replay.utc("1970-01-01T00:40"), catalog)  # fmt: skip
    # Faltan las que cierran del 6 al 29: 24 velas dentro del tramo (de la apertura de la 4 al
    # cierre de la 31). Sin avisos, el silencio es el tramo entero menos el hueco: 4 min. Y las
    # que cerrarían del 32 al 39, pedidas pero tras la última: 8 más, fuera del ritmo.
    assert (done.rhythm["missing_bars"], done.rhythm["missing_bars_outside"]) == (32, 8)
    quiet = done.rhythm["alarms"]["toy"]["all"]
    assert quiet["longest_silence_ms"] == 4 * MINUTE_MS
    assert quiet["longest_silence_missing_bars"] == 24
    text = lab.rhythm_text(done.rhythm)
    assert text[1].startswith(
        "  32 bars of the requested range missing in the catalog, 8 before the first bar or after "
        "the last: the silences"
    )
    assert text[2].startswith("  toy: 0 alerts;")
    assert (
        "longest silence 4 min (1970-01-01 00:03 to 1970-01-01 00:31 UTC, leaving out 24 missing "
        "bars)" in text[2]
    )


@pytest.mark.parametrize(
    ("minutes", "start", "end"),
    [
        ([1, 2, 3, 30, 31], "00:04", "00:40"),  # faltan al principio y al final
        ([1, 2, 3, 30, 31], "00:04:30", "00:40:30"),  # con horas que no caen en una vela
        ([1, 2, 3, 4, 5, 30, 31], "00:04", "00:32"),  # un hueco dentro y nada al final
        ([1, 2, 3, 4, 5, 6, 7, 8], "00:04", "00:08"),  # nada
    ],
)
def test_the_rhythm_and_the_summary_count_the_same_missing_bars(
    tmp_path: Path,
    registry: Path,
    capsys: pytest.CaptureFixture[str],
    minutes: list[int],
    start: str,
    end: str,
) -> None:
    catalog = tmp_path / "catalog"
    ParquetDataCatalog(str(catalog)).write_data(closes_bars([99000.0] * len(minutes), minutes))
    since, until = replay.utc(f"1970-01-01T{start}"), replay.utc(f"1970-01-01T{end}")
    # Las pedidas: las de 1m que cierran en [start, end), en minutos enteros.
    asked = [m for m in range(60) if since.value <= m * MINUTE_MS * 1_000_000 < until.value]
    expected = len(set(asked) - set(minutes))
    path = write(tmp_path, "btc-100k", toml())
    main = importlib.import_module("cayiforge.alarms.__main__").main
    main(["replay", str(path), "--start", since.isoformat(), "--end", until.isoformat(),
          "--catalog", str(catalog)])  # fmt: skip
    err = capsys.readouterr().err
    (event,) = alarm_events(registry)
    record = json.loads((tmp_path / "alarm-runs" / event["replay_id"] / lab.RECORD).read_text())
    assert record["rhythm"]["missing_bars"] == expected
    if expected:
        assert f", {expected} bars missing in the catalog (" in err
        assert f"  {expected} bars of the requested range missing in the catalog" in err
    else:
        assert "missing in the catalog" not in err


def test_the_summary_speaks_in_singular(
    tmp_path: Path, registry: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path, "btc-100k", toml())
    main = importlib.import_module("cayiforge.alarms.__main__").main
    main(["replay", str(path), "--start", "1970-01-01T00:04", "--end", "1970-01-01T00:05",
          "--catalog", str(toy_catalog(tmp_path))])  # fmt: skip
    assert "1 alert (1 touch_up) on 1 BTC-USD-PERP.HYPERLIQUID 1m bar from " in (
        capsys.readouterr().err
    )


def test_the_max_in_one_hour_is_over_any_hour() -> None:
    zone = ZoneInfo(lab.MADRID)
    hour = lab.HOUR_MS
    assert lab.pace([hour, 2 * hour], 0, 3 * hour, zone)["max_in_one_hour"] == 1
    assert lab.pace([hour, 2 * hour - 1], 0, 3 * hour, zone)["max_in_one_hour"] == 2


def test_without_the_madrid_time_zone_it_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(key: str) -> ZoneInfo:
        raise lab.ZoneInfoNotFoundError(key)

    monkeypatch.setattr(lab, "ZoneInfo", missing)
    with pytest.raises(RuntimeError, match="never counted in UTC"):
        lab.rhythm({"toy": price().rules}, [], 0, MINUTE_MS)


def test_the_rhythm_never_reads_a_later_bar(tmp_path: Path, registry: Path) -> None:
    # Lo que pase después del tramo no cambia el ritmo: solo usa las horas de los avisos y el
    # tramo de velas leído.
    catalog = toy_catalog(tmp_path)
    first = lab.record_replay([price()], START, END, catalog)
    ParquetDataCatalog(str(catalog)).write_data(closes_bars([150000.0, 50000.0], minutes=[9, 10]))
    again = lab.record_replay([price()], START, END, catalog)
    assert again.rhythm == first.rhythm
    assert first.rhythm["since"] == 3 * MINUTE_MS and first.rhythm["until"] == 7 * MINUTE_MS


def test_the_rhythm_text() -> None:
    times = [lab.HOUR_MS, 3 * lab.HOUR_MS]
    alerts = [toy_alert(t, "touch_up") for t in times]
    measured = lab.rhythm({"toy": price().rules}, alerts, 0, lab.DAY_MS)
    assert lab.rhythm_text(measured) == [
        "rhythm over 24.0 h (per day: 24 h blocks from the first bar; at night: 00:00-08:00 "
        "in Europe/Madrid):",
        "  toy: 2 alerts; per day median 2, max 2; max in one hour 1; longest silence 21.0 h "
        "(1970-01-01 03:00 to 1970-01-02 00:00 UTC); at night 2",
        "    touch_down: 0 alerts; per day median 0, max 0; max in one hour 0; longest silence "
        "24.0 h (1970-01-01 00:00 to 1970-01-02 00:00 UTC); at night 0",
        "    touch_up: 2 alerts; per day median 2, max 2; max in one hour 1; longest silence "
        "21.0 h (1970-01-01 03:00 to 1970-01-02 00:00 UTC); at night 2",
    ]


def toy_alert(bar_close: int, rule: str) -> Alert:
    """Un aviso de la alarma `toy` de `price()` en la vela que cierra en `bar_close` ms."""
    alarm = price()
    return Alert(
        alarm=alarm.name, alarm_sha256=alarm.alarm_sha256, engine_sha256="0" * 64, rule=rule,
        instrument=alarm.instrument, bar="1m", bar_close=bar_close, close=1.0,
        values={"level": 100000.0},
    )  # fmt: skip


def test_lab_is_outside_the_engine() -> None:
    # Retocar cómo se apunta no cambia el `engine_sha256` de los avisos.
    assert "cayiforge/alarms/lab.py" not in config.ENGINE
