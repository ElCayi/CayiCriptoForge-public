"""El `--pull` de SOUTH de punta a punta: lo que manda, lo que guarda, lo que anota y cómo sale.

Fija cómo funciona el pull semanal el 2026-12-26, antes de que la ingesta aprenda a traer lo de
north: tiene que seguir igual hasta que SOUTH se jubile. Si algo de esto falla, lo que ha cambiado
es el pull de los datos de verdad; no se ajusta el test.
"""

import gzip
import hashlib
import json
import re
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import binance
from cayiforge.data.bars import INTERVALS, bar_type
from pull_fakes import MIN, Pc, candles, gz, stamp

REMOTE = Path(__file__).parent / "fixtures" / "south-pull-remote.txt"
SOUTH = ["-F", "ssh/config", "south-cayi"]  # con lo del repo: en el sandbox no hay ~/.ssh
HOUR = 60 * MIN
MARK = b'{"t":1,"mark":"100"}\n'
MARK_NAMES = [
    "marks/20261201T100000.001Z_20261201T105959.990Z.jsonl.gz",
    "marks/20261201T110000.001Z_20261201T115959.990Z.jsonl.gz",
]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def base() -> int:
    """El principio de lo grabado, en ms: un cuarto de hora en punto, hace unas 10 h."""
    now = pd.Timestamp.now(tz="UTC").floor("15min")
    return int(now.timestamp() * 1000) - 10 * HOUR


@pytest.fixture
def pc(tmp_path: Path, base: int) -> Pc:
    """Un servidor con dos grabaciones por intervalo (a las 4 h y a las 8 h) y dos horas del mark.

    La API ya solo da 1m desde las 8 h; de 5m y 15m, todo.
    """
    pc = Pc(tmp_path)
    record(pc, base, base + 4 * HOUR)
    record(pc, base + 3 * HOUR, base + 8 * HOUR)
    for name in MARK_NAMES:
        pc.on_server(name, gz_lines(MARK))
    pc.on_server("marks-tmp/20261201T120000.001Z.42.jsonl", MARK)  # la hora en curso: no viaja
    pc.official({"1m": base + 8 * HOUR, "5m": base, "15m": base}, base + 10 * HOUR)
    return pc


def record(pc: Pc, first: int, end: int, *intervals: str) -> None:
    """Graba en el servidor las velas desde `first`, pedidas en `end`; la última, aún abierta."""
    for interval in intervals or ("1m", "5m", "15m"):
        pc.on_server(name_of(interval, end), gz(candles(interval, first, end)))


def name_of(interval: str, end: int) -> str:
    return f"candles/{interval}/{stamp(end)}.json.gz"


def gz_lines(lines: bytes) -> bytes:
    return gzip.compress(lines, mtime=0)


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def recorded_on(pc: Pc) -> dict[str, bytes]:
    """Lo sellado en el servidor, por su ruta."""
    found = [p for d in ("candles", "marks") for p in (pc.state / d).rglob("*") if p.is_file()]
    return {str(p.relative_to(pc.state)): p.read_bytes() for p in found}


def test_the_weekly_pull_end_to_end(pc: Pc, base: int) -> None:
    done = pc.run("--pull")
    assert done.returncode == 0, done.stderr

    # Una sola conexión, a south-cayi por el ssh/ del repo, con el comando de siempre y ningún mark
    # en el PC.
    (call,) = pc.ssh_calls()
    assert call["args"] == [*SOUTH, REMOTE.read_text()]
    assert call["stdin"] == ""

    # Todo lo sellado, tal cual, más la evidencia y los dos registros. Nada más.
    sealed = recorded_on(pc)
    files = pc.files()
    (tar,) = (name for name in files if name.startswith("pulls/"))
    assert re.fullmatch(r"pulls/\d{8}T\d{6}Z-" + sha(files[tar]) + r"\.tar", tar)
    assert files.keys() == {*sealed, tar, "pulls.jsonl", "fills.jsonl"}
    assert {name: files[name] for name in sealed} == sealed

    # La línea del pull, entera: lo traído y qué velas se cuadraron de cada archivo. De las que
    # están en los dos, la del más nuevo; el último cuarto de hora de cada uno, demasiado reciente.
    (line,) = lines(pc.archive / "pulls.jsonl")
    at = line.pop("at")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", at)
    old, new = base + 4 * HOUR, base + 8 * HOUR

    def span(interval: str, first: int, end: int) -> list[list[int]]:
        step = int(INTERVALS[interval].delta / pd.Timedelta("1ms"))
        return [[first, end - 15 * MIN - step if end == new else base + 3 * HOUR - step]]

    assert line == {
        "tar": tar.removeprefix("pulls/"),
        "bytes": len(files[tar]),
        "event": "accepted",
        "members": len(sealed),
        "added": [[name, len(data), sha(data)] for name, data in sorted(sealed.items())],
        "removed": [],
        "verified": {
            name_of(interval, end): span(interval, first, end)
            for interval in ("15m", "1m", "5m")
            for first, end in ((base, old), (base + 3 * HOUR, new))
        },
    }

    # Los rellenos: solo de 1m, lo que la API ya no da.
    one_m = str(bar_type(binance.instrument("BTCUSDC"), INTERVALS["1m"]))
    fills = lines(pc.archive / "fills.jsonl")
    assert [{k: v for k, v in fill.items() if k != "at"} for fill in fills] == [
        {
            "event": "filled",
            "bar_type": one_m,
            "file": name_of("1m", end),
            "pull": tar.removeprefix("pulls/"),
            "closes": [[a + MIN, b + MIN] for a, b in span("1m", first, end)],
        }
        for first, end in ((base, old), (base + 3 * HOUR, new))
    ]
    catalog = ParquetDataCatalog(str(pc.repo / "data" / "catalog"))
    closes = [b.ts_event // 1_000_000 for b in catalog.bars(bar_types=[one_m])]
    assert closes[0] == base + MIN and new - 15 * MIN in closes and new + MIN in closes
    assert new not in closes  # sin cuadrar aún, y la API ya no la da

    # La semana siguiente: el servidor manda otra vez todas las velas y, del mark, lo que falta.
    record(pc, base + 7 * HOUR, base + 9 * HOUR)
    late = "marks/20261201T120000.001Z_20261201T125959.990Z.jsonl.gz"
    pc.on_server(late, gz_lines(MARK))
    before = pc.files()
    done = pc.run("--pull")
    assert done.returncode == 0, done.stderr
    _, call = pc.ssh_calls()
    assert call["args"] == [*SOUTH, REMOTE.read_text()]
    assert sorted(call["stdin"].split("\n")) == ["", *MARK_NAMES]
    after = pc.files()
    third = {name_of(i, base + 9 * HOUR) for i in ("1m", "5m", "15m")} | {late}
    (tar,) = (n for n in after.keys() - before.keys() if n.startswith("pulls/"))
    assert after.keys() - before.keys() == {*third, tar}
    assert all(after[name] == data for name, data in before.items() if not name.endswith("jsonl"))
    second = lines(pc.archive / "pulls.jsonl")[1]
    assert second["event"] == "accepted" and second["removed"] == []
    assert second["members"] == 9 + 1  # las velas, enteras; del mark, solo la nueva
    assert {name for name, _, _ in second["added"]} == third
    assert second["verified"].keys() == {
        name_of(i, end) for i in ("1m", "5m", "15m") for end in (base + 9 * HOUR,)
    }


def test_each_way_a_pull_ends(pc: Pc, base: int) -> None:
    # 2: ssh no conecta. No se guarda ni se ingiere nada.
    pc.ssh(status=255)
    done = pc.run("--pull")
    assert done.returncode == 2 and "could not pull the server's recordings" in done.stderr
    assert not pc.archive.exists() and not (pc.repo / "data" / "catalog").exists()

    # 5: el tar llega cortado. Queda la evidencia y su línea, y no se copia nada.
    pc.ssh(cut=3000)
    done = pc.run("--pull")
    assert done.returncode == 5 and "the pull is incomplete" in done.stderr
    (line,) = lines(pc.archive / "pulls.jsonl")
    assert line.keys() == {"at", "tar", "bytes", "event", "reason"}
    assert line["event"] == "incomplete" and line["bytes"] == 3000
    assert pc.files().keys() == {"pulls.jsonl", f"pulls/{line['tar']}"}

    # 7: ops no puede leer marks/. Las velas llegan; el mark, no.
    pc.ssh()
    (pc.state / "marks").chmod(0)
    try:
        done = pc.run("--pull")
    finally:
        (pc.state / "marks").chmod(0o755)
    assert done.returncode == 7 and "ops could not list" in done.stderr
    assert not (pc.archive / "marks").exists()
    assert lines(pc.archive / "pulls.jsonl")[1]["members"] == 6

    # 6: un archivo ya traído que cambia es un incidente: bloquea, y no se importa nada.
    changed = pc.state / name_of("1m", base + 4 * HOUR)
    good = changed.read_bytes()
    changed.write_bytes(gz(candles("1m", base, base + 4 * HOUR)[:-1]))
    before = pc.files().keys()
    done = pc.run("--pull")
    assert done.returncode == 6 and "POSSIBLE TAMPERING ON THE SERVER" in done.stderr
    line = lines(pc.archive / "pulls.jsonl")[2]
    assert line["event"] == "incident" and "files never change" in line["reason"]
    assert pc.files().keys() - before == {"BLOCKED", "incidents.log", f"pulls/{line['tar']}"}
    # Bloqueado, el siguiente ni se conecta, hasta que alguien lo desbloquea.
    connections = len(pc.ssh_calls())
    assert pc.run("--pull").returncode == 6
    assert len(pc.ssh_calls()) == connections
    done = pc.run("--unblock", answers="UNBLOCK\nit was this test\n")
    assert done.returncode == 0 and not (pc.archive / "BLOCKED").exists()
    changed.write_bytes(good)
    assert pc.run("--pull").returncode == 0


@pytest.mark.parametrize("interval", ["30m", "1h", "4h", "1d"])
def test_south_only_records_three_intervals(pc: Pc, base: int, interval: str) -> None:
    step = int(INTERVALS[interval].delta / pd.Timedelta("1ms"))
    record(pc, base - step, base + 8 * HOUR, interval)
    done = pc.run("--pull")
    assert done.returncode == 6 and f"unexpected member 'candles/{interval}/" in done.stderr


def test_a_server_that_stopped_recording_still_ingests_and_exits_4(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    end = int(pd.Timestamp.now(tz="UTC").floor("15min").timestamp() * 1000) - 13 * HOUR
    record(pc, end - 4 * HOUR, end)
    pc.official({"5m": end - 4 * HOUR}, end)
    done = pc.run("--pull")
    assert done.returncode == 4
    assert "WARNING: the server has stopped recording" in done.stderr
    assert (pc.archive / "fills.jsonl").exists()


def test_a_revocation_takes_out_what_the_pulls_filled(pc: Pc) -> None:
    assert pc.run("--pull").returncode == 0
    sealed = recorded_on(pc)
    (line,) = lines(pc.archive / "pulls.jsonl")
    done = pc.run("--revoke-since", line["at"], answers="REVOKE\nit was this test\n")
    assert done.returncode == 0, done.stderr
    files = pc.files()
    assert {name for name in files if name.startswith("revoked/")} == {
        f"revoked/{name}" for name in sealed
    }
    assert not files.keys() & sealed.keys()
    assert lines(pc.archive / "pulls.jsonl")[1]["event"] == "revoked"
    events = [fill["event"] for fill in lines(pc.archive / "fills.jsonl")]
    assert events == ["filled", "filled", "unfilled", "unfilled"]
