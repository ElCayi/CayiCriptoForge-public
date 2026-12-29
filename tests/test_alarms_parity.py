"""Comparar el vivo con el Lab (`cayiforge.alarms.parity`, la orden `parity`).

El estado del vivo sale de ciclos de verdad (`live.run`) sobre velas de juguete, como en
test_alarms_live; el catálogo, de las mismas velas, en una carpeta temporal. Cada causa se provoca
a propósito. Ningún test toca la red, el registro, `alarm-runs/` ni el catálogo de verdad.
"""

import gzip
import hashlib
import json
import os
import pickle
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

import pandas as pd
import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.alarms import config, live, parity, pulled, replay
from cayiforge.alarms.__main__ import main
from cayiforge.alarms.alert import Alert
from cayiforge.backtest import trials
from test_alarms_lab import watched
from test_alarms_live import (
    PERCENT_B,
    PRICE,
    T0,
    alarm,
    close_ms,
    cycle,
    fin,
    lab_bars,
    live_toml,
    row,
    rows,
    save,
    walk,
)

MIN = 60_000
LAST = 59  # la última vela que ve el vivo; el catálogo llega hasta la 69
CANDLES = rows(0, 69, closes=walk(70, seed=12))
START, END = close_ms(30), close_ms(LAST + 1)  # el tramo: las velas que evaluó el vivo
FAILED_BREAK = PRICE.replace("}", ', mode = "failed_break", within = 3 }')


class World(NamedTuple):
    """Una copia del estado del vivo, su catálogo y sus configs."""

    state: Path
    catalog: Path
    configs: Path


def build(
    folder: Path,
    names: Iterable[str] = ("touch", "pb", "fb"),
    ks: Iterable[int] = range(30, LAST + 1),
    response: Callable[[int, list[dict]], list[dict]] = lambda _, r: r,
) -> World:
    """Hace un ciclo del vivo por minuto en `ks` y escribe el catálogo con todas las velas.

    Curl pide desde lo que dice `want/`; `response` puede cambiar lo que devuelve en el ciclo `k`.
    """
    bodies = {"touch": PRICE, "pb": PERCENT_B, "fb": FAILED_BREAK}
    configs, state = folder / "configs", folder / "state"
    configs.mkdir(parents=True)
    state.mkdir()
    toml = live_toml(configs, *((alarm(configs, n, bodies[n]), False) for n in names))
    first = live.load_live(toml)[0].spec
    for k in ks:
        want = live.want_path(state, first)
        start = int(want.read_text()) if want.exists() else T0
        closed = [c for c in CANDLES[: k + 1] if c["t"] >= start]
        save(state, fin(k), [*response(k, closed), row(k + 1, 100500.0)])
        cycle(state, toml, fin(k))
    catalog = folder / "catalog"
    ParquetDataCatalog(str(catalog)).write_data(lab_bars(CANDLES))
    return World(state, catalog, configs)


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> World:
    """Tres alarmas (toque, %B y falso rompimiento) en vivo de la vela 30 a la 59, sin caídas."""
    return build(tmp_path_factory.mktemp("parity"))


@pytest.fixture
def world(base: World, tmp_path: Path) -> World:
    """Una copia de `base` para un test, que puede tocarla."""
    copies = [tmp_path / p.name for p in base]
    for src, dst in zip(base, copies, strict=True):
        shutil.copytree(src, dst)
    return World(*copies)


def compare(w: World, start: int = START, end: int = END) -> parity.Parity:
    """Compara `w` en el tramo [start, end) (ms)."""
    return parity.compare(
        w.state,
        pd.Timestamp(start, unit="ms", tz="UTC"),
        pd.Timestamp(end, unit="ms", tz="UTC"),
        w.catalog,
        w.configs,
    )


def cli(w: World, capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, str, str]:
    """Lanza la orden `parity` en este proceso: el código de salida, stdout y stderr."""
    utc = [pd.Timestamp(t, unit="ms", tz="UTC").isoformat() for t in (START, END)]
    args = ["parity", "--state", str(w.state), "--start", utc[0], "--end", utc[1],
            "--catalog", str(w.catalog), "--configs", str(w.configs), *extra]  # fmt: skip
    try:
        main(args)
        code = 0
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    out = capsys.readouterr()
    return code, out.out, out.err


def envelopes(w: World) -> dict[str, dict]:
    """Los sobres de aviso de la bandeja, por id."""
    folder = w.state / "outbox" / live.SOURCE
    found = {p.stem: json.loads(p.read_text()) for p in folder.glob("*.json")}
    return {i: e for i, e in found.items() if e["data"]["kind"] == "alert"}


def north(w: World, env: dict, **changes: object) -> str:
    """Deja en la bandeja otro sobre como `env`, con `changes` en su aviso (y su id nuevo)."""
    data = {k: v for k, v in env["data"].items() if k not in ("fresh", "muted", "id")}
    alert = Alert(**{**data, **changes})
    new = {**env, "id": alert.id, "data": {**env["data"], **alert.to_dict()}}
    (w.state / "outbox" / live.SOURCE / f"{alert.id}.json").write_text(live.canonical(new) + "\n")
    return alert.id


def differences(done: parity.Parity) -> list[parity.Difference]:
    """Todas las diferencias, de todas las alarmas."""
    return [d for a in done.alarms for d in a.differences]


def tree(*roots: Path) -> dict[str, tuple[int, int, str]]:
    """Cada archivo bajo `roots`, con su tamaño, su mtime y su sha256."""
    out = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                st = path.stat()
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                out[str(path)] = (st.st_size, st.st_mtime_ns, digest)
    return out


# --- Todo igual -----------------------------------------------------------------------------


def test_the_same_alerts_exit_zero(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    done = compare(world)
    assert [a.name for a in done.alarms] == ["fb", "pb", "touch"]
    assert all(a.equal and not a.differences and a.not_compared is None for a in done.alarms)
    assert sum(a.equal for a in done.alarms) == len(envelopes(world))
    assert done.ok() and not done.warnings
    code, out, _ = cli(world, capsys)
    assert code == 0
    records = [json.loads(line) for line in out.splitlines()]
    assert [r["type"] for r in records] == [
        "versions", "coverage", "alarm", "alarm", "alarm", "result"
    ]  # fmt: skip
    assert all(r["v"] == parity.PARITY_V == 1 for r in records)
    assert records[0] == {"v": 1, "type": "versions", "instrument": "BTC-USD-PERP.HYPERLIQUID",
                          "bar": "1m", "bars": 40, "changed": 0}  # fmt: skip
    assert records[1] == {"v": 1, "type": "coverage", "instrument": "BTC-USD-PERP.HYPERLIQUID",
                          "bar": "1m", "have": 30, "expected": 30, "behind_from": None}  # fmt: skip
    assert records[-1]["catalog_behind"] == 0
    assert records[-1]["ok"] is True and set(records[-1]["causes"]) == set(parity.CAUSES)
    assert out.splitlines()[0] == live.canonical(records[0])  # JSON canónico, una línea


def test_the_text_says_each_difference_with_madrid_and_utc(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    env = next(e for e in envelopes(world).values() if e["data"]["rule"] == "touch_up")
    forged = north(world, env, rule="touch_down")
    code, out, _ = cli(world, capsys, "--text")
    assert code == 1
    lines = out.splitlines()
    assert lines[0].startswith(
        "parity of bars closing from 2026-12-10 13:31 to 2026-12-10 14:01 UTC"
    )
    (diff,) = [line for line in lines if line.startswith("  ")]
    when = pd.Timestamp(env["data"]["bar_close"], unit="ms", tz="UTC")
    madrid = when.tz_convert("Europe/Madrid")
    assert diff.split("\t") == [
        "  only live", "unexplained", f"{madrid:%Y-%m-%d %H:%M} Madrid",
        f"{when:%Y-%m-%d %H:%M} UTC", "touch_down", forged,
    ]  # fmt: skip
    assert any(line.startswith("touch (alarm ") and "1 only live (1 unexplained)" in line
               for line in lines)  # fmt: skip
    assert lines[-1] == "result: 1 difference (1 unexplained): FAIL: 1 unexplained"


# --- Cada causa ------------------------------------------------------------------------------


def test_another_engine_is_a_version_difference(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    # Un aviso que el Lab no da, firmado por otro motor: la versión lo explica.
    env = next(e for e in envelopes(world).values() if e["data"]["rule"] == "touch_up")
    north(world, env, rule="touch_down", engine_sha256="0" * 64)
    (diff,) = differences(compare(world))
    assert (diff.side, diff.cause) == ("live", "version")
    assert diff.detail == f"live engine 00000000, here {config.loaded_engine_sha256()[:8]}"
    assert cli(world, capsys)[0] == 0


def test_a_lab_alert_under_another_engine_is_a_version_difference(world: World) -> None:
    # El vivo no dio un aviso, y `engines/` dice que en esa vela corría otro motor.
    alerts = sorted(envelopes(world).values(), key=lambda e: e["data"]["bar_close"])
    gone = alerts[5]
    (world.state / "outbox" / live.SOURCE / f"{gone['id']}.json").unlink()
    (world.state / "live" / "engines" / ("0" * 64)).write_text(
        f"{gone['data']['bar_close'] - MIN}\n"
    )
    (diff,) = differences(compare(world))
    assert (diff.side, diff.cause, diff.alert.id) == ("lab", "version", gone["id"])


def test_an_engine_far_away_explains_nothing(world: World) -> None:
    # Un motor que corrió mucho antes (y otro sobre suyo, de otra alarma) no disculpa un aviso
    # que el vivo no dio cuando ya corría este motor (sonda P3 de la revisión).
    alerts = sorted(envelopes(world).values(), key=lambda e: e["data"]["bar_close"])
    gone = alerts[0]
    north(world, gone, bar_close=close_ms(2), engine_sha256="e" * 64, alarm="old",
          alarm_sha256="f" * 64)  # fmt: skip
    (world.state / "live" / "engines" / ("e" * 64)).write_text(f"{close_ms(2)}\n")
    (world.state / "outbox" / live.SOURCE / f"{gone['id']}.json").unlink()
    (diff,) = differences(compare(world))
    assert (diff.side, diff.cause, diff.alert.id) == ("lab", "unexplained", gone["id"])


def test_a_bar_the_live_saw_before_its_correction(tmp_path: Path) -> None:
    # En el ciclo de la vela 40 llega sin la mecha, y desde el siguiente, corregida: el vivo la
    # evaluó sin ella. La última versión de `seen/` es la del catálogo, pero no la que evaluó.
    touched = [a.bar_close for a in lab_alerts(tmp_path / "lab") if a.rule == "touch_up"]
    k = next(k for k in range(35, LAST - 5) if close_ms(k) in touched)

    def calm(i: int, closed: list[dict]) -> list[dict]:
        return [*closed[:-1], like(k, k - 1)] if i == k else closed

    w = build(tmp_path / "w", names=("touch",), response=calm)
    found = differences(compare(w))
    assert found and {d.cause for d in found} == {"corrected"}
    assert ("lab", "touch_up", close_ms(k)) in {(d.side, d.alert.rule, d.alert.bar_close)
                                                for d in found}  # fmt: skip
    assert f"bar closing {pd.Timestamp(close_ms(k), unit='ms', tz='UTC'):%Y-%m-%d %H:%M}" in (
        found[0].detail
    )


def like(k: int, j: int) -> dict:
    """La vela `k` con los precios de la `j`: sin la mecha, si la `j` no la tenía."""
    return {**CANDLES[j], "t": CANDLES[k]["t"], "T": CANDLES[k]["T"]}


def lab_alerts(folder: Path) -> list[Alert]:
    """Los avisos del Lab sobre todas las velas, para `touch` sola."""
    folder.mkdir()
    spec = config.load(folder / alarm(folder, "touch"))
    return replay.replay([spec], lab_bars(CANDLES))


def test_a_bar_changed_in_seen_is_a_corrected_bar(world: World) -> None:
    # Una vela que suena, distinta en la respuesta que la trajo: el Lab da lo que el vivo no vio.
    env = next(e for e in envelopes(world).values() if e["data"]["rule"] == "touch_up")
    (world.state / "outbox" / live.SOURCE / f"{env['id']}.json").unlink()
    close = env["data"]["bar_close"]
    seen = world.state / "seen" / "BTC-USD-PERP.HYPERLIQUID" / "1m" / "20261210"
    name = pd.Timestamp(close + 5_000, unit="ms", tz="UTC").strftime("%Y%m%dT%H%M%SZ")
    path = seen / f"{name}.json.gz"
    k = (close - T0) // 60_000 - 1
    candles = json.loads(gzip.decompress(path.read_bytes()))
    save(world.state, close + 5_000, [like(k, k - 1) if c["t"] == CANDLES[k]["t"] else c
                                      for c in candles])  # fmt: skip
    (diff,) = differences(compare(world))
    assert (diff.side, diff.cause, diff.alert.id) == ("lab", "corrected", env["id"])


def test_a_bar_missing_in_the_catalog_is_a_catalog_gap(world: World) -> None:
    # Sin la vela de un toque en el catálogo, el Lab no lo da, y quizá cambie lo que la necesita.
    env = next(e for e in envelopes(world).values() if e["data"]["rule"] == "touch_up")
    close = env["data"]["bar_close"]
    shutil.rmtree(world.catalog)
    kept = [c for c in CANDLES if c["t"] + 60_000 != close]
    ParquetDataCatalog(str(world.catalog)).write_data(lab_bars(kept))
    found = differences(compare(world))
    assert {d.cause for d in found} == {"catalog_gap"}
    (diff,) = [d for d in found if d.alert.id == env["id"]]
    assert diff.side == "live"
    when = pd.Timestamp(close, unit="ms", tz="UTC")
    assert diff.detail == (
        f"the catalog lacks 1 bar it needs (the latest closing {when:%Y-%m-%d %H:%M} UTC)"
    )


def test_bars_the_live_missed_are_live_down(tmp_path: Path) -> None:
    # De la vela 40 vuelve en la 59 con velas solo desde la 50: faltan de la 41 a la 49.
    def short(k: int, closed: list[dict]) -> list[dict]:
        return [c for c in closed if c["t"] >= CANDLES[50]["t"]] if k == LAST else closed

    w = build(tmp_path, ks=[*range(30, 41), LAST], response=short)
    (gap,) = [e for e in json_envelopes(w) if e["data"]["kind"] == "missed"]
    assert (gap["data"]["first"], gap["data"]["last"]) == (close_ms(41), close_ms(49))
    found = differences(compare(w))
    assert any(d.side == "lab" and close_ms(41) <= d.alert.bar_close <= close_ms(49)
               for d in found)  # fmt: skip
    assert found and {d.cause for d in found} == {"live_down"}
    assert compare(w).ok()


def json_envelopes(w: World) -> list[dict]:
    """Todos los sobres de la bandeja."""
    return [json.loads(p.read_text()) for p in (w.state / "outbox" / live.SOURCE).glob("*.json")]


def test_after_the_cursor_is_live_down(world: World) -> None:
    # El catálogo llega a la vela 69 y el vivo, a la 59: lo de después aún no lo evaluó.
    found = differences(compare(world, end=close_ms(70)))
    assert found and {(d.side, d.cause) for d in found} == {("lab", "live_down")}
    assert all(d.alert.bar_close > close_ms(LAST) for d in found)
    assert found[0].detail == (
        "after the live's cursor (2026-12-10 14:00 UTC) and its last response in seen/"
    )


# --- Lo que es un fallo ----------------------------------------------------------------------


def test_an_alert_nobody_can_explain_fails(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    env = next(e for e in envelopes(world).values() if e["data"]["rule"] == "touch_up")
    forged = north(world, env, rule="touch_down")
    (diff,) = differences(compare(world))
    assert (diff.side, diff.cause, diff.alert.id, diff.detail) == (
        "live",
        "unexplained",
        forged,
        "",
    )
    code, out, _ = cli(world, capsys)
    assert code == 1
    records = [json.loads(line) for line in out.splitlines()]
    (record,) = [r for r in records if r["type"] == "difference"]
    assert record == {
        "v": 1, "type": "difference", "alarm": "touch", "alarm_sha256": env["data"]["alarm_sha256"],
        "side": "live", "cause": "unexplained", "id": forged, "rule": "touch_down",
        "bar_close": env["data"]["bar_close"], "detail": "",
    }  # fmt: skip
    assert records[-1]["ok"] is False and records[-1]["causes"]["unexplained"] == 1


def test_an_alarm_without_its_config_is_not_compared(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.configs / "pb.toml").unlink()
    done = compare(world)
    (pb,) = [a for a in done.alarms if a.name == "pb"]
    assert pb.not_compared is not None and "no config in" in pb.not_compared
    assert not done.ok()
    assert cli(world, capsys)[0] == 1


def test_an_unreadable_envelope_fails(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    (world.state / "outbox" / live.SOURCE / "0123456789abcdef.json").write_text("{")
    done = compare(world)
    assert [p for p, _ in done.unreadable] == [
        str(world.state / "outbox" / live.SOURCE / "0123456789abcdef.json")
    ]
    assert not done.ok() and cli(world, capsys)[0] == 1


class Bomb:
    """Un objeto que, al abrirse con pickle, crea el archivo `path`."""

    def __init__(self, path: Path) -> None:
        """Guarda qué archivo delataría que se abrió."""
        self.path = path

    def __reduce__(self) -> tuple:
        """Lo que ejecutaría pickle al abrirlo."""
        return (Path.touch, (self.path,))


@pytest.mark.parametrize("protocol", [0, 5])
def test_nothing_of_the_copy_is_opened_as_pickle(
    world: World, tmp_path: Path, protocol: int
) -> None:
    # La copia la manda el servidor (2026-12-26): `engines/` y lo demás son enteros en texto,
    # y un pickle plantado en cualquiera de ellos es un archivo ilegible, no código.
    pwned = tmp_path / "pwned"
    bomb = pickle.dumps(Bomb(pwned), protocol=protocol)
    pickle.loads(bomb)  # la bomba funciona
    assert pwned.exists()
    pwned.unlink()
    live_dir = world.state / "live"
    planted = [live_dir / d / ("f" * 64) for d in ("engines", "cursor", "since")]
    planted.append(world.state / "outbox" / live.SOURCE / "0123456789abcdef.json")
    for path in planted:
        path.write_bytes(bomb)
    day = world.state / "seen" / "BTC-USD-PERP.HYPERLIQUID" / "1m" / "20261210"
    candles = sorted(day.glob("*.json.gz"))[0]
    candles.write_bytes(gzip.compress(bomb))
    done = compare(world)
    assert not pwned.exists()
    assert {p for p, _ in done.unreadable} == {str(p) for p in planted}
    assert any(candles.name in w for w in done.warnings)
    assert not done.ok()


def test_what_pull_state_brings_compares_like_the_state(world: World, tmp_path: Path) -> None:
    # Lo que deja de verdad un vivo pasa entero por la comprobación de la copia (`pulled`).
    tar = tmp_path / "copy.tar"
    asked = ["seen", "outbox/alarms", "live/cursor", "live/since", "live/engines", "live/active"]
    subprocess.run(["tar", "-c", "-f", str(tar), "-C", str(world.state), *asked], check=True)
    pulled.unpack(tar, tmp_path / "copy")
    copied = world._replace(state=tmp_path / "copy")
    assert parity.records(compare(copied)) == parity.records(compare(world))


def test_a_json_nested_without_end_is_unreadable_not_a_crash(world: World) -> None:
    path = world.state / "outbox" / live.SOURCE / "0123456789abcdef.json"
    path.write_text("[" * 200_000)
    assert [p for p, _ in compare(world).unreadable] == [str(path)]


def test_a_test_envelope_is_not_an_alarm(world: World) -> None:
    # `deploy-alarms.sh test` deja un sobre de prueba en la bandeja, con `kind` "test", que se
    # queda hasta la poda de 90 días: ni es un aviso ni algo ilegible.
    before = compare(world)
    name = "test1765000000"
    text = f"test {name}: the alarms reach this chat"
    envelope = {"v": 1, "id": name, "source": "alarms", "urgent": False, "text": text,
                "data": {"kind": "test"}}  # fmt: skip
    (world.state / "outbox" / live.SOURCE / f"{name}.json").write_text(json.dumps(envelope))
    after = compare(world)
    assert after.unreadable == before.unreadable == []
    assert after.ok() == before.ok()


# --- Solo lee --------------------------------------------------------------------------------


def test_parity_never_writes(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    registry = Path(os.environ[trials.ENV])
    before = tree(*world)
    compare(world)  # una primera vez, que cargue lo que tenga que cargar
    with watched() as seen:
        compare(world, end=close_ms(70))
        cli(world, capsys, "--text")
    assert seen == []
    assert tree(*world) == before
    assert not registry.exists() and not (registry.parent / "alarm-runs").exists()


def test_the_cli_in_a_process(world: World) -> None:
    command = [sys.executable, "-m", "cayiforge.alarms", "parity", "--state", str(world.state),
               "--start", "2026-12-10T13:31", "--end", "2026-12-10T14:01", "--catalog",
               str(world.catalog), "--configs", str(world.configs), "--text"]  # fmt: skip
    env = {k: v for k, v in os.environ.items() if k != "CREDENTIALS_DIRECTORY"}
    out = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines()[-1] == "result: 0 differences: OK"


# --- Lo que encontró la revisión de la ronda 4 ----------------------------------------------


def by_alarm(w: World, name: str) -> list[dict]:
    """Los sobres de aviso de la alarma `name`, por vela."""
    found = [e for e in envelopes(w).values() if e["data"]["alarm"] == name]
    return sorted(found, key=lambda e: e["data"]["bar_close"])


def drop(w: World, *envs: dict) -> None:
    """Borra de la bandeja esos sobres: el vivo no dio esos avisos."""
    for env in envs:
        (w.state / "outbox" / live.SOURCE / f"{env['id']}.json").unlink()


def gap(w: World, alarms: Iterable[str], *holes: tuple[int, int]) -> None:
    """Deja en la bandeja un sobre `missed` de esas alarmas con esos huecos."""
    data = {"kind": "missed", "fresh": False, "instrument": "BTC-USD-PERP.HYPERLIQUID",
            "bar": "1m", "alarms": sorted(alarms), "missing": 1, "first": holes[0][0],
            "last": holes[-1][1], "holes": [list(h) for h in holes]}  # fmt: skip
    env = live.envelope("0123456789abcdef", False, "Missed", data, holes[-1][1])
    (w.state / "outbox" / live.SOURCE / "0123456789abcdef.json").write_text(live.canonical(env))


def test_a_correction_that_changes_nothing_explains_nothing(base: World, tmp_path: Path) -> None:
    # La vela anterior a un toque llegó una vez con el mínimo 0,1 más bajo, que no cambia ningún
    # aviso; el vivo no dio el toque (un fallo). No es "corrected" (sonda P1 de la revisión).
    victim = by_alarm(base, "touch")[2]
    k = (victim["data"]["bar_close"] - T0) // MIN - 1

    def lower(i: int, closed: list[dict]) -> list[dict]:
        if i != k - 1:
            return closed
        return [*closed[:-1], {**closed[-1], "l": f"{float(closed[-1]['l']) - 0.1:.1f}"}]

    w = build(tmp_path, names=("touch",), response=lower)
    assert {e["id"] for e in by_alarm(w, "touch")} == {e["id"] for e in by_alarm(base, "touch")}
    drop(w, victim)
    done = compare(w)
    (diff,) = differences(done)
    assert (diff.side, diff.cause, diff.alert.id) == ("lab", "unexplained", victim["id"])
    assert [(v.bars, v.changed) for v in done.versions] == [(32, 1)]
    assert "the live saw 1 of 32 bars in more than one version" in "\n".join(parity.text(done))


def test_a_live_alert_the_seen_bars_do_not_give_is_unexplained(world: World) -> None:
    # Un aviso del vivo que sus velas no dan: aunque la vela esté en `seen/` con otra versión.
    env = by_alarm(world, "touch")[0]
    close = env["data"]["bar_close"]
    forged = north(world, env, rule="touch_down")
    path = world.state / "seen" / "BTC-USD-PERP.HYPERLIQUID" / "1m" / "20261210"
    later = path / pd.Timestamp(close + 30_000, unit="ms", tz="UTC").strftime(
        "%Y%m%dT%H%M%SZ.json.gz"
    )
    k = (close - T0) // MIN - 1
    later.write_bytes(gzip.compress(json.dumps([like(k, k - 1), CANDLES[k + 1]]).encode()))
    (diff,) = differences(compare(world))
    assert (diff.side, diff.cause, diff.alert.id) == ("live", "unexplained", forged)


def test_a_stuck_cursor_is_not_watched_unless_the_alarm_was_removed(world: World) -> None:
    # `touch` dejó de avanzar en la vela 40 con `seen/` hasta la 59 (sonda P4 de la revisión).
    touch = by_alarm(world, "touch")
    sha = touch[0]["data"]["alarm_sha256"]
    (world.state / "live" / "cursor" / sha).write_text(f"{close_ms(40)}\n")
    # Las de la vela 59 llegaron en la última respuesta: esas pueden ser de una copia a medias.
    later = [e for e in touch if close_ms(40) < e["data"]["bar_close"] < close_ms(LAST)]
    assert later
    drop(world, *later)
    done = compare(world)
    assert {(d.side, d.cause) for d in differences(done)} == {("lab", "not_watched")}
    assert not done.ok() and parity.text(done)[-1].endswith(f"FAIL: {len(later)} not watched")
    # Si se quitó de live.toml, no estaba activa: no es un fallo.
    active = (world.state / "live" / "active").read_text().split()
    (world.state / "live" / "active").write_text("".join(f"{a}\n" for a in active if a != sha))
    done = compare(world)
    assert {d.cause for d in differences(done)} == {"inactive"} and done.ok()


def test_a_cursor_stuck_before_the_range_is_still_compared(world: World) -> None:
    # Sonda N1: el cursor de `touch` se atascó en la vela 40 y la paridad es de la 45 en adelante;
    # sigue en `active`, así que se compara y lo que no dio es un fallo.
    touch = by_alarm(world, "touch")
    sha = touch[0]["data"]["alarm_sha256"]
    (world.state / "live" / "cursor" / sha).write_text(f"{close_ms(40)}\n")
    drop(world, *[e for e in touch if e["data"]["bar_close"] > close_ms(40)])
    done = compare(world, close_ms(45))
    assert "touch" in [a.name for a in done.alarms]
    assert "not_watched" in {d.cause for d in differences(done)} and not done.ok()


def test_a_gap_between_two_watches_is_inactive_and_the_rest_is_not(world: World) -> None:
    # Sonda N3: `touch` se quitó tras la vela 45 y volvió en la 50. Lo de entre medias no lo
    # vigiló; un aviso que falta de antes (la 41) sí es un fallo, aunque su vuelta sea posterior.
    touch = by_alarm(world, "touch")
    sha = touch[0]["data"]["alarm_sha256"]
    since = world.state / "live" / "since" / sha
    (first,) = live.read_since(since)
    since.write_text(f"on {first.first}\noff {close_ms(45)}\non {close_ms(50)}\n")
    between = [e for e in touch if close_ms(45) < e["data"]["bar_close"] < close_ms(50)]
    before = [e for e in touch if e["data"]["bar_close"] <= close_ms(45)]
    assert between and before
    drop(world, *between, before[0])
    causes = {d.alert.id: d.cause for d in differences(compare(world))}
    assert causes == {**{e["id"]: "inactive" for e in between}, before[0]["id"]: "unexplained"}


def test_before_since_the_alarm_was_not_active(world: World) -> None:
    touch = by_alarm(world, "touch")
    sha = touch[0]["data"]["alarm_sha256"]
    (world.state / "live" / "since" / sha).write_text(f"{close_ms(45)}\n")
    drop(world, *[e for e in touch if e["data"]["bar_close"] < close_ms(45)])
    found = differences(compare(world))
    assert found and {(d.side, d.cause) for d in found} == {("lab", "inactive")}
    assert (
        found[0].detail == "the live watched this alarm from the bar closing 2026-12-10 13:46 UTC"
    )


def test_a_copy_without_cursors_is_an_error(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.rmtree(world.state / "live" / "cursor")
    with pytest.raises(ValueError, match="no live/cursor/ folder"):
        compare(world)
    assert cli(world, capsys)[0] == 1


def test_a_missed_explains_only_its_alarms_and_a_live_alert_only_by_its_warmup(
    world: World,
) -> None:
    touch, pb = by_alarm(world, "touch"), by_alarm(world, "pb")
    victim = touch[1]
    close = victim["data"]["bar_close"]
    drop(world, victim)
    gap(world, [pb[0]["data"]["alarm_sha256"]], (close, close))  # el hueco de otra alarma
    (diff,) = differences(compare(world))
    assert diff.cause == "unexplained"
    gap(world, [victim["data"]["alarm_sha256"]], (close, close))
    (diff,) = differences(compare(world))
    assert diff.cause == "live_down"
    # Uno que solo dio el vivo: su propia vela en un hueco no lo explica (si sonó, la tuvo).
    forged = north(world, touch[0], rule="touch_down")
    own = touch[0]["data"]["bar_close"]
    gap(world, [victim["data"]["alarm_sha256"]], (own, own))
    found = {d.alert.id: d.cause for d in differences(compare(world))}
    assert found[forged] == "unexplained"
    gap(world, [victim["data"]["alarm_sha256"]], (own - MIN, own - MIN))
    found = {d.alert.id: d.cause for d in differences(compare(world))}
    assert found[forged] == "live_down"


def test_nothing_compared_fails(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    # Las tres siguen en `active`, pero el catálogo no tiene velas del tramo: no hay con qué.
    done = compare(world, close_ms(200), close_ms(210))
    assert len(done.alarms) == 3 and not done.ok()
    assert {a.not_compared for a in done.alarms} == {
        "the catalog has no BTC-USD-PERP.HYPERLIQUID 1m bar in the range"
    }
    # Sin ninguna activa, ni avisos ni cursores en el tramo: nada que comparar.
    (world.state / "live" / "active").write_text("")
    done = compare(world, close_ms(200), close_ms(210))
    assert done.alarms == [] and not done.ok()
    utc = [pd.Timestamp(close_ms(t), unit="ms", tz="UTC").isoformat() for t in (200, 210)]
    args = ["parity", "--state", str(world.state), "--start", utc[0], "--end", utc[1],
            "--catalog", str(world.catalog), "--configs", str(world.configs), "--text"]  # fmt: skip
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 1
    assert capsys.readouterr().out.splitlines()[-1] == (
        "result: 0 differences: FAIL: nothing compared"
    )


def test_warnings_are_records_and_bad_names_are_skipped(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.state / "live" / "active").unlink()
    day = world.state / "seen" / "BTC-USD-PERP.HYPERLIQUID" / "1m" / "20261210"
    (day / "20261340T250000Z.json.gz").write_bytes(b"x")
    code, out, err = cli(world, capsys)
    records = [json.loads(line) for line in out.splitlines()]
    warnings = [r["text"] for r in records if r["type"] == "warning"]
    assert any("no active file" in w for w in warnings)
    assert any("20261340T250000Z.json.gz" in w and "not a possible time" in w for w in warnings)
    assert all(f"warning: {w}" in err for w in warnings)
    assert code == 0 and records[-1]["ok"] is True


def test_a_changed_config_says_how_to_compare_it(world: World) -> None:
    path = world.configs / "pb.toml"
    path.write_text(path.read_text().replace("length = 10", "length = 12"))
    (pb,) = [a for a in compare(world).alarms if a.name == "pb"]
    assert pb.not_compared is not None
    assert "if its code changed, run parity from a checkout from then" in pb.not_compared


def short_catalog(w: World, last: int) -> None:
    """Deja en el catálogo de `w` solo las velas hasta la `last`."""
    shutil.rmtree(w.catalog)
    ParquetDataCatalog(str(w.catalog)).write_data(lab_bars(CANDLES[: last + 1]))


@pytest.mark.parametrize("last", [45, 30], ids=["half", "one-bar"])
def test_a_catalog_that_does_not_reach_the_end_fails_and_says_so(
    world: World, capsys: pytest.CaptureFixture[str], last: int
) -> None:
    # Sondas N4 y N6 del revisor 3: el catálogo a medias daba "0 differences: OK" de un tramo que
    # no se comparó (la paridad de ayer, antes de traer lo último del grabador).
    short_catalog(world, last)
    done = compare(world)
    have = last - 29
    assert done.coverage == [
        parity.Coverage("BTC-USD-PERP.HYPERLIQUID", "1m", have, 30, close_ms(last + 1))
    ]
    assert not done.ok()
    code, out, _ = cli(world, capsys, "--text")
    lines = out.splitlines()
    assert code == 1
    assert (
        f"BTC-USD-PERP.HYPERLIQUID 1m: the catalog has {have} of 30 bars in the range; it lacks "
        f"the last ones, from {parity.utc(close_ms(last + 1))}: bring it up to date"
    ) in lines
    assert lines[-1].endswith("1 catalog behind")


def test_a_hole_in_the_middle_of_the_catalog_is_said_and_tolerated(world: World) -> None:
    kept = [c for i, c in enumerate(CANDLES) if i != 40]
    shutil.rmtree(world.catalog)
    ParquetDataCatalog(str(world.catalog)).write_data(lab_bars(kept))
    done = compare(world)
    assert done.coverage[0].have == 29 and done.coverage[0].behind_from is None
    assert "the catalog has 29 of 30 bars in the range" in "\n".join(parity.text(done))
    assert done.behind() == 0
