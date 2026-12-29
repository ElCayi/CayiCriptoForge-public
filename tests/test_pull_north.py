"""Lo de north, de punta a punta: su archivo, su bloqueo y su `--pull`, aparte de los de SOUTH."""

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import (
    binance,
    crosscheck,
    delta,
    extras,
    hyperliquid,
    ingest,
    ledger,
    quarantine,
    recorded,
    servers,
)
from cayiforge.data.bars import INTERVALS, bar_type
from hostile_tars import HOSTILE, spoil
from pull_fakes import MIN, ROOT, SCRIPT, Pc, candles, gz, stamp, step_of

HOUR = 60 * MIN
UNBLOCK = "UNBLOCK\nit was this test\n"
BTC = {"szDecimals": 5, "name": "BTC", "maxLeverage": 40}
META = {"universe": [BTC], "marginTables": []}
FEES = {"feeSchedule": {"cross": "0.00045", "add": "0.00015", "tiers": {}}}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def mark_name(ms: int) -> str:
    """El nombre de una hora sellada del mark que empieza en `ms`."""
    first, last = stamp(ms)[:-1], stamp(ms + HOUR - 1000)[:-1]
    return f"marks/{first}.001Z_{last}.990Z.jsonl.gz"


def record(pc: Pc, end: int, minutes: int = 240) -> dict[str, bytes]:
    """Graba en el servidor una pasada de north, pedida en `end`: velas, funding, reglas y mark.

    Las velas cubren `minutes` (en los intervalos lentos, al menos seis); la última, aún abierta.

    :returns: lo grabado, por su nombre.
    """
    files = {}
    for interval in INTERVALS:
        first = end - max(minutes * MIN, 6 * step_of(interval))
        files[f"candles/{interval}/{stamp(end)}.json.gz"] = gz(candles(interval, first, end))
    paid = end // HOUR * HOUR
    rate = {"coin": "BTC", "fundingRate": "0.0000125", "premium": "-0.0001"}
    files[f"funding/{stamp(end)}.json.gz"] = gz([{**rate, "time": paid + 48}])
    files[f"meta/{stamp(end)}.json.gz"] = gz(META)
    files[f"fees/{stamp(end)}.json.gz"] = gz(FEES)
    files[mark_name(paid - HOUR)] = gzip.compress(b'{"t":1,"mark":"100"}\n', mtime=0)
    for name, data in files.items():
        pc.on_server(name, data)
    return files


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def base() -> int:
    """La hora de la primera pasada, en ms: un cuarto de hora en punto, hace unas 10 h."""
    now = pd.Timestamp.now(tz="UTC").floor("15min")
    return int(now.timestamp() * 1000) - 10 * HOUR


@pytest.fixture
def pc(tmp_path: Path, base: int) -> Pc:
    """Un north con una pasada, hace 10 h; la API da de 1m solo las dos últimas horas."""
    pc = Pc(tmp_path)
    record(pc, base)
    now = base + 10 * HOUR
    pc.official({i: now - 2 * HOUR if i == "1m" else base - 60 * 24 * HOUR for i in INTERVALS}, now)
    return pc


def pull(pc: Pc) -> subprocess.CompletedProcess[str]:
    return pc.run("--pull", "--server", "north")


def test_north_sends_only_what_the_pc_lacks_and_its_manifest_covers_all(pc: Pc, base: int) -> None:
    south = pc.archive
    north = south / "north"
    first = {str(p.relative_to(pc.state)): p.read_bytes() for p in pc.state.rglob("*.gz")}
    done = pull(pc)
    assert done.returncode == 4, done.stderr  # lleva más de 1 h sin grabar
    assert "WARNING: the server has stopped recording" in done.stderr
    # Todo, en su propio archivo: en el de SOUTH no aparece nada.
    files = pc.files()
    (tar,) = (n for n in files if n.startswith("north/pulls/"))
    assert files.keys() == {tar, "north/pulls.jsonl", *(f"north/{n}" for n in first)}
    assert all(files[f"north/{name}"] == data for name, data in first.items())
    (line,) = lines(north / "pulls.jsonl")
    assert line["event"] == "accepted" and line["members"] == len(first)
    assert line["added"] == [[n, len(d), sha(d)] for n, d in sorted(first.items())]
    assert {name.split("/")[1] for name in line["verified"]} == set(INTERVALS)
    # Y nada suyo en el catálogo: de 1m, solo lo que da la API.
    assert "north: kept and checked, but none of it goes into the catalog yet" in done.stdout
    one_m = str(bar_type(binance.instrument("BTCUSDC"), INTERVALS["1m"]))
    bars = ParquetDataCatalog(str(pc.repo / "data" / "catalog")).bars(bar_types=[one_m])
    assert min(b.ts_event for b in bars) == (base + 8 * HOUR + MIN) * 1_000_000

    # El siguiente pull: el PC dice todo lo que tiene, y solo viaja lo nuevo.
    second = record(pc, base + 9 * HOUR + 30 * MIN, 12 * 60)
    done = pull(pc)
    assert done.returncode == 0, done.stderr
    call = pc.ssh_calls()[1]
    assert (
        call["args"][:-1] == ["-F", "ssh/config", "north"]
        and set(call["stdin"].split()) == first.keys()
    )
    (new,) = {p.name for p in (north / "pulls").iterdir()} - {Path(tar).name}
    with tarfile.open(north / "pulls" / new) as sent:
        assert sent.getnames()[0] == "manifest.txt"
        assert set(sent.getnames()[1:]) == second.keys()
        manifest = sent.extractfile("manifest.txt")
        assert manifest is not None
        text = manifest.read().decode()
    everything = {**first, **second}
    assert text == "".join(
        f"{sha(d)} {len(d)} {n}\n" for n, d in sorted(everything.items())
    ) + f"end {len(everything)}\n"  # fmt: skip
    line = lines(north / "pulls.jsonl")[1]
    assert line["members"] == len(everything) and line["removed"] == []
    assert {name for name, _, _ in line["added"]} == second.keys()
    assert not (north / "fills.jsonl").exists() and not (south / "pulls.jsonl").exists()
    # Repetirlo sin nada nuevo también se acepta.
    done = pull(pc)
    assert done.returncode == 0 and "0 new files copied" in done.stdout, done.stderr


def test_what_changes_or_disappears_on_the_server_is_noticed_without_being_sent(
    pc: Pc, base: int
) -> None:
    north = pc.archive / "north"
    assert pull(pc).returncode == 4
    # Desaparece: una nota, y el PC guarda su copia. También una hora del mark.
    mark, funding = mark_name(base // HOUR * HOUR - HOUR), f"funding/{stamp(base)}.json.gz"
    record(pc, base + 9 * HOUR + 30 * MIN, 12 * 60)
    for name in (mark, funding):
        (pc.state / name).unlink()
    done = pull(pc)
    assert done.returncode == 0, done.stderr
    assert f"the server no longer has 2 files the last pull brought, e.g. {funding}" in done.stderr
    assert lines(north / "pulls.jsonl")[1]["removed"] == [funding, mark]
    assert (north / mark).exists() and (north / funding).exists()
    # La nota sale una vez, pero el PC sigue vigilando su copia, que es la única.
    (north / mark).unlink()
    done = pull(pc)
    assert done.returncode == 0 and "no longer has" not in done.stderr
    assert "1 mark hours this PC brought are missing" in done.stderr
    # Cambia uno ya traído: solo se ve en el manifiesto, y es un incidente.
    changed = f"candles/1h/{stamp(base)}.json.gz"
    pc.on_server(changed, gz(candles("1h", base - 5 * HOUR, base)))
    done = pull(pc)
    assert done.returncode == 6 and "files never change" in done.stderr
    # Las dos órdenes que se copian del aviso: sin el servidor, irían a lo de SOUTH.
    assert "record-hyperliquid.sh --unblock --server north" in done.stderr
    assert "record-hyperliquid.sh --revoke-since <date> --server north" in done.stderr
    assert (north / "BLOCKED").exists() and not (pc.archive / "BLOCKED").exists()


def test_a_file_that_comes_back_changed_after_disappearing_is_an_incident(
    pc: Pc, base: int
) -> None:
    assert pull(pc).returncode == 4
    record(pc, base + 9 * HOUR + 30 * MIN, 12 * 60)
    meta = pc.state / f"meta/{stamp(base)}.json.gz"
    meta.unlink()
    assert pull(pc).returncode == 0
    meta.write_bytes(gz(META | {"collateralToken": 0}))
    done = pull(pc)
    assert done.returncode == 6 and "files never change" in done.stderr


def test_an_altered_copy_on_this_pc_stops_without_blaming_the_server(pc: Pc, base: int) -> None:
    north = pc.archive / "north"
    assert pull(pc).returncode == 4
    record(pc, base + 9 * HOUR + 30 * MIN, 12 * 60)
    copy = north / f"candles/15m/{stamp(base)}.json.gz"
    good = copy.read_bytes()
    copy.write_bytes(gz(candles("15m", base - 4 * HOUR, base, price=50)))
    before = pc.files().keys()
    done = pull(pc)
    assert done.returncode == 9
    assert "because of this PC and not of the server" in done.stderr and str(copy.name) in (
        done.stderr
    )
    assert "TAMPERING" not in done.stderr and not (north / "BLOCKED").exists()
    line = lines(north / "pulls.jsonl")[1]
    assert line["event"] == "pc_copy"
    assert pc.files().keys() - before == {f"north/pulls/{line['tar']}"}  # nada importado
    # Apartada, el servidor la manda otra vez y tiene que ser la misma.
    copy.unlink()
    assert pull(pc).returncode == 0
    assert copy.read_bytes() == good


def test_a_copy_cut_before_being_recorded_is_taken_as_new(pc: Pc, base: int) -> None:
    # La ingesta copia los archivos y luego anota el pull: si se corta en medio, el PC dice que
    # los tiene y el servidor no los manda, pero el registro no los conoce.
    north = pc.archive / "north"
    assert pull(pc).returncode == 4
    recorded_line = (north / "pulls.jsonl").read_text()
    (north / "pulls.jsonl").unlink()
    assert pull(pc).returncode == 4
    again = json.loads((north / "pulls.jsonl").read_text())
    before = json.loads(recorded_line)
    assert again["added"] == before["added"] and again["verified"] == before["verified"]


def test_marks_ops_cannot_list_do_not_count_as_gone(pc: Pc, base: int) -> None:
    assert pull(pc).returncode == 4
    record(pc, base + 9 * HOUR + 30 * MIN, 12 * 60)
    (pc.state / "marks").chmod(0)
    try:
        done = pull(pc)
    finally:
        (pc.state / "marks").chmod(0o755)
    assert done.returncode == 7 and "ops could not list" in done.stderr
    assert "no longer has" not in done.stderr
    assert done.stderr.count("ops could not list") == 1
    line = lines(pc.archive / "north" / "pulls.jsonl")[1]
    assert line["removed"] == [] and len(line["added"]) == len(INTERVALS) + 3
    assert pull(pc).returncode == 0


def test_the_7_comes_from_what_the_manifest_says_and_not_from_ssh(pc: Pc, base: int) -> None:
    # Un servidor que lo dice en el manifiesto y sale con 0: antes se aceptaba sin código de error.
    record(pc, base + 9 * HOUR + 30 * MIN, 12 * 60)
    fake = pc.tmp / "ssh.py"
    fake.write_text(fake.read_text().replace("sys.exit(done.returncode)", "sys.exit(0)"))
    (pc.state / "marks").chmod(0)
    try:
        done = pull(pc)
    finally:
        (pc.state / "marks").chmod(0o755)
    assert done.returncode == 7 and "ops could not list" in done.stderr


def test_marks_gone_all_at_once_are_noticed(pc: Pc, base: int) -> None:
    assert pull(pc).returncode == 4
    record(pc, base + 9 * HOUR + 30 * MIN, 12 * 60)
    shutil.rmtree(pc.state / "marks")
    done = pull(pc)
    assert done.returncode == 0, done.stderr
    gone = mark_name(base // HOUR * HOUR - HOUR)
    assert f"the server no longer has 1 files the last pull brought, e.g. {gone}" in done.stderr
    assert lines(pc.archive / "north" / "pulls.jsonl")[1]["removed"] == [gone]


def test_a_copy_this_pc_cannot_read_is_not_the_servers_fault(pc: Pc, base: int) -> None:
    north = pc.archive / "north"
    assert pull(pc).returncode == 4
    copy = north / f"candles/15m/{stamp(base)}.json.gz"
    copy.chmod(0)
    for hours in (8, 9):  # cada intento, con algo nuevo: otro tar
        record(pc, base + hours * HOUR, 12 * 60)
        done = pull(pc)
        assert done.returncode == 9 and "cannot read this PC's copy of candles/15m" in done.stderr
    events = lines(north / "pulls.jsonl")
    assert [e["event"] for e in events] == ["accepted", "pc_copy", "pc_copy"]
    # No se acumulan: el aceptado y el último intento.
    kept = {p.name for p in (north / "pulls").iterdir()}
    assert kept == {events[0]["tar"], events[2]["tar"]} and len(kept) == 2
    copy.chmod(0o644)
    done = pull(pc)
    assert done.returncode in (0, 4), done.stderr


def test_a_damaged_copy_never_recorded_says_how_to_get_out(pc: Pc, base: int) -> None:
    north = pc.archive / "north"
    assert pull(pc).returncode == 4
    (north / "pulls.jsonl").unlink()  # un pull cortado entre copiar y anotar
    copy = north / f"candles/15m/{stamp(base)}.json.gz"
    good = copy.read_bytes()
    copy.write_bytes(b"half")
    done = pull(pc)
    assert done.returncode == 6 and "was never recorded (a pull cut half way)" in done.stderr
    assert "move it away, unblock and pull again" in done.stderr
    copy.unlink()  # lo que dice el aviso, y sale
    assert pc.run("--unblock", "--server", "north", answers=UNBLOCK).returncode == 0
    assert pull(pc).returncode == 4 and copy.read_bytes() == good


def test_the_script_and_the_ingest_name_the_same_servers() -> None:
    rows = re.findall(
        r"^  (\w+)\) host=(\S+) archive=(\S+) flag=", SCRIPT.read_text(), re.MULTILINE
    )
    root = Path("data/raw/hyperliquid")
    assert {name: Path(folder) for name, _, folder in rows} == {
        name: server.archive(root) for name, server in servers.SERVERS.items()
    }
    assert [host for _, host, _ in rows] == ["south-cayi", "north"]


def test_each_server_is_blocked_and_unblocked_on_its_own(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    south, north = pc.archive, pc.archive / "north"
    for archive, why in ((south, "south sent a symlink"), (north, "north sent a symlink")):
        archive.mkdir(parents=True, exist_ok=True)
        (archive / "BLOCKED").write_text(f"{why}\n")
    done = pc.run("--pull", "--server", "north")
    assert done.returncode == 6 and "north sent a symlink" in done.stderr
    assert "--unblock --server north" in done.stderr and pc.ssh_calls() == []
    done = pc.run("--unblock", "--server", "north", answers=UNBLOCK)
    assert done.returncode == 0 and "north sent a symlink" in done.stdout, done.stderr
    assert "Server north: what it recorded" in done.stdout and "to unblock north" in done.stdout
    assert not (north / "BLOCKED").exists() and (north / "incidents.log").exists()
    assert (south / "BLOCKED").exists() and not (south / "incidents.log").exists()
    done = pc.run("--pull")
    assert done.returncode == 6 and "south sent a symlink" in done.stderr
    assert "scripts/record-hyperliquid.sh --unblock\n" in done.stderr


@pytest.mark.parametrize("name", servers.SERVERS)
def test_revoking_says_whose_files_before_asking(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    archive = servers.SERVERS[name].archive(tmp_path)
    brought(archive, 30, price=100)
    asked: list[str] = []
    since = pd.Timestamp("2026-12-27", tz="UTC")
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    assert not quarantine.revoke_since(
        catalog, archive, since, NOW, lambda q: asked.append(q) or "", server=name
    )
    assert f"Server {name} ({archive}): its pulls since" in capsys.readouterr().out
    assert asked == [f"Type REVOKE to remove those bars and set the files of {name} aside: "]


@pytest.mark.parametrize(
    "args, said",
    [
        (["--pull", "--server", "../../elsewhere"], "no server is called"),
        (["--server", "north"], "--server goes after"),
        (["--server", "north", "--pull"], "--server goes after"),
        (["--pull", ".", "--server", "north"], "unexpected arguments: . --server north"),
        (["--unblock", ".", "--server", "north"], "unexpected arguments: . --server north"),
        (["--revoke-since", "2026-12-20", ".", "--server", "north"], "unexpected arguments: . --"),
        (["--pull", "--server=north"], "unexpected arguments: --server=north"),
    ],
)
def test_the_server_comes_from_the_table_and_only_with_what_uses_it(
    tmp_path: Path, args: list[str], said: str
) -> None:
    pc = Pc(tmp_path)
    done = pc.run(*args)
    assert done.returncode == 1 and said in done.stderr
    assert pc.ssh_calls() == [] and not (pc.repo / "data").exists()


def test_each_server_is_entered_with_the_ssh_of_the_repo(tmp_path: Path) -> None:
    # A los dos, con el ssh/config y la huella del repo.
    pc = Pc(tmp_path)
    pc.ssh(status=255)
    for args, ssh in (
        (["--pull"], ["-F", "ssh/config", "south-cayi"]),
        (["--pull", "--server", "north"], ["-F", "ssh/config", "north"]),
    ):
        assert pc.run(*args).returncode == 2
        assert pc.ssh_calls()[-1]["args"][:-1] == ssh
    # La variable es solo para SOUTH: a north se entra siempre por su alias, y se dice.
    pc.env["HL_RECORDER_HOST"] = "south-cayi-root"
    done = pc.run("--pull")
    assert done.returncode == 2 and "ignoring" not in done.stderr
    assert pc.ssh_calls()[-1]["args"][0] == "south-cayi-root"
    done = pc.run("--pull", "--server", "north")
    assert done.returncode == 2
    assert "ignoring HL_RECORDER_HOST=south-cayi-root, which is only for south" in done.stderr
    assert pc.ssh_calls()[-1]["args"][:-1] == ["-F", "ssh/config", "north"]
    del pc.env["HL_RECORDER_HOST"]
    known_hosts = pc.north_script.parents[1] / "ssh" / "known_hosts"
    known_hosts.write_text(f"#{known_hosts.read_text()}")  # sin su huella, ni se conecta
    done = pc.run("--pull", "--server", "north")
    assert done.returncode == 2 and "its host key in ssh/known_hosts" in done.stderr
    assert len(pc.ssh_calls()) == 4 and not pc.archive.exists()


@pytest.mark.parametrize("server", ["south", "north"])
def test_what_the_server_writes_reaches_the_terminal_clean(tmp_path: Path, server: str) -> None:
    pc = Pc(tmp_path)
    evil = b"\x1b]52;c;aG9sYQ==\x07\x1b[2Jok: \xc2\x9b2J\r\n"
    (tmp_path / "bin" / "ssh").write_text(
        f"#!/usr/bin/env bash\nprintf %b '{''.join(f'{chr(92)}x{b:02x}' for b in evil)}' >&2\n"
        "exit 255\n"
    )
    done = pc.run("--pull", "--server", server)
    assert done.returncode == 2
    assert "touch the key when it blinks\n?]52;c;aG9sYQ==??[2Jok: ?2J?\n" in done.stderr
    assert not set("\x1b\x07\r\x9b") & set(done.stderr)


def test_the_same_second_on_both_servers_is_two_different_files(tmp_path: Path, base: int) -> None:
    pc = Pc(tmp_path)
    end = base + 9 * HOUR + 30 * MIN
    pc.official({i: base - 60 * 24 * HOUR for i in INTERVALS}, base + 10 * HOUR)
    contents = []
    for hours, args in ((4, ["--pull"]), (12, ["--pull", "--server", "north"])):
        shutil.rmtree(pc.state)
        for interval in INTERVALS if "north" in args else recorded.RECORDED_INTERVALS:
            first = end - max(hours * HOUR, 6 * step_of(interval))
            pc.on_server(
                f"candles/{interval}/{stamp(end)}.json.gz", gz(candles(interval, first, end))
            )
        done = pc.run(*args)
        assert done.returncode == 0, done.stderr
        contents.append((pc.state / f"candles/1m/{stamp(end)}.json.gz").read_bytes())
    name = f"candles/1m/{stamp(end)}.json.gz"
    assert contents[0] != contents[1]
    assert [(a / name).read_bytes() for a in (pc.archive, pc.archive / "north")] == contents


# --- El catálogo, con los dos servidores rellenando (hoy north no: `servers.NORTH`)

START = int(pd.Timestamp("2026-12-27", tz="UTC").timestamp() * 1000)
ONE_M = str(bar_type(binance.instrument("BTCUSDC"), INTERVALS["1m"]))
SAME = f"candles/1m/{stamp(START + 60 * MIN)}.json.gz"


def brought(archive: Path, minutes: int, price: int) -> None:
    """Deja en `archive` el archivo `SAME`, traído y con sus primeros `minutes` cuadrados."""
    data = gz(candles("1m", START, START + 60 * MIN, price))
    recorded.save(data, archive / SAME)
    evidence = archive / "pulls" / f"{stamp(START + HOUR)}-{sha(data)}.tar"
    recorded.save(b"tar", evidence)
    opens = {START + m * MIN: START + 60 * MIN for m in range(minutes)}
    ledger.record_accepted(archive, NOW, evidence, {SAME: (len(data), sha(data))}, {"1m": opens})


@pytest.fixture
def no_api(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict]]:
    """La API de Hyperliquid, sin red y sin velas."""

    async def instrument() -> CryptoPerpetual:
        return binance.instrument("BTCUSDC")

    monkeypatch.setattr(hyperliquid, "instrument", instrument)
    monkeypatch.setattr(ingest, "ingest_hyperliquid_funding", lambda c, i: [])
    monkeypatch.setattr(ingest, "report_funding", lambda s: None)
    return {i: [] for i in INTERVALS}


def test_north_fills_only_what_south_lacks_and_revoking_one_leaves_the_other(
    tmp_path: Path, no_api: dict[str, list[dict]]
) -> None:
    south = tmp_path / "raw"
    north = south / "north"
    brought(south, 30, price=100)
    brought(north, 45, price=200)  # el mismo segundo, con otro contenido
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))

    def opens() -> list[float]:
        differences = ingest.ingest_hyperliquid(
            catalog, south, no_api, NOW, ingest.Source("north", north, True)
        )
        assert all(line.startswith("north 1m: ") for line in differences)
        return prices()

    def prices() -> list[float]:
        return [float(b.open) for b in catalog.bars(bar_types=[ONE_M])]

    def revoke(archive: Path) -> None:
        said = iter(["REVOKE", "it was this test"])
        since = pd.Timestamp("2026-12-27", tz="UTC")
        assert quarantine.revoke_since(catalog, archive, since, NOW, lambda _: next(said))

    for _ in range(2):  # repetirlo no cambia nada
        assert opens() == [100] * 30 + [200] * 15
    first, last = START + MIN, START + 45 * MIN
    closes = [[r["closes"] for r in lines(a / "fills.jsonl")] for a in (south, north)]
    assert closes == [[[[first, START + 30 * MIN]]], [[[START + 31 * MIN, last]]]]
    revoke(north)
    assert prices() == [100] * 30 and (south / SAME).exists() and not (north / SAME).exists()
    assert opens() == [100] * 30
    # Y al revés: queda lo que rellenó north, pero no rellena lo que quemó SOUTH.
    shutil.rmtree(north)
    brought(north, 45, price=200)
    assert opens() == [100] * 30 + [200] * 15
    revoke(south)
    assert prices() == [200] * 15 and (north / SAME).exists()
    assert opens() == [200] * 15


@pytest.mark.parametrize("south_aside", [True, False], ids=["south", "north"])
@pytest.mark.parametrize("how", ["revoked", "ignored"])
def test_what_one_server_set_aside_is_not_filled_by_the_other(
    tmp_path: Path,
    no_api: dict[str, list[dict]],
    capsys: pytest.CaptureFixture[str],
    how: str,
    south_aside: bool,
) -> None:
    # `ledger.BURNS`, entre servidores: la vela se pierde, no se toma de otro (Cayi: ante la duda,
    # lo más pesimista). También si el que la apartó está bloqueado.
    south = tmp_path / "raw"
    north = south / "north"
    aside, other = (south, north) if south_aside else (north, south)
    brought(aside, 30, price=100)
    brought(other, 45, price=200)
    if how == "revoked":
        ledger.record_revoked(aside, NOW, NOW, {SAME})
    else:
        data = (aside / SAME).read_bytes()
        ledger.record_ignored(aside, NOW, SAME, len(data), sha(data), "x.tar", "test")
    for fills in (True, False):
        catalog = ParquetDataCatalog(str(tmp_path / f"catalog-{fills}"))
        if south_aside:
            sources = [ingest.Source("north", north, True)]
            if not fills:
                sources.insert(0, ingest.Source("south", south, False))
            ingest.ingest_hyperliquid(catalog, south if fills else None, no_api, NOW, *sources)
        else:
            source = ingest.Source("north", north, fills)
            ingest.ingest_hyperliquid(catalog, south, no_api, NOW, source)
        bars = catalog.bars(bar_types=[ONE_M])
        assert [b.ts_event // (MIN * 1_000_000) for b in bars] == [
            START // MIN + m + 1 for m in range(30, 45)
        ]
        assert {float(b.open) for b in bars} == {200}
        first = "south" if south_aside else "north"
        said = capsys.readouterr().err
        assert "NOTE: 30 candles missing from the catalog were not filled in" in said
        assert f"the first {first} brought were revoked or ignored" in said


def test_a_lost_candle_already_in_the_catalog_is_not_said(
    tmp_path: Path, no_api: dict[str, list[dict]], capsys: pytest.CaptureFixture[str]
) -> None:
    south = tmp_path / "raw"
    north = ingest.Source("north", south / "north", True)
    brought(south, 30, price=100)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    ingest.ingest_hyperliquid(catalog, south, no_api, NOW)
    brought(north.archive, 30, price=100)
    ledger.record_revoked(north.archive, NOW, NOW, {SAME})
    ingest.ingest_hyperliquid(catalog, south, no_api, NOW, north)
    assert "not filled in" not in capsys.readouterr().err
    assert len(catalog.bars(bar_types=[ONE_M])) == 30


def test_what_north_sets_aside_counts_for_nothing_while_it_does_not_fill(tmp_path: Path) -> None:
    # De punta a punta: revocado en north, SOUTH rellena igual que si north no existiera.
    pc = Pc(tmp_path)
    brought(pc.archive, 30, price=100)
    north = pc.archive / "north"
    brought(north, 45, price=200)
    ledger.record_revoked(north, NOW, NOW, {SAME})
    pc.official({}, 0)
    done = pc.run()
    assert done.returncode == 0 and "not filled in" not in done.stderr, done.stderr
    bars = ParquetDataCatalog(str(pc.repo / "data" / "catalog")).bars(bar_types=[ONE_M])
    assert [float(b.open) for b in bars] == [100] * 30


def test_only_a_server_that_fills_and_is_not_blocked_reaches_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        ingest, "ingest_hyperliquid", lambda _, *args: calls.append((args[0], *args[3:])) or []
    )
    monkeypatch.setattr("sys.argv", ["ingest", "--source", "hyperliquid"])
    south = Path("data/raw/hyperliquid")
    archive = south / "north"
    ingest.main()  # sin nada de north, como siempre
    archive.mkdir(parents=True)
    ingest.main()
    monkeypatch.setitem(servers.SERVERS, "north", replace(servers.NORTH, fills_catalog=True))
    ingest.main()
    (archive / "BLOCKED").write_text("north sent a symlink\n")
    assert "left out" not in capsys.readouterr().err
    ingest.main()
    assert "north's recordings were left out" in capsys.readouterr().err
    (south / "BLOCKED").write_text("south sent a symlink\n")
    (archive / "BLOCKED").unlink()
    ingest.main()
    assert calls == [
        (south,),
        (south,),  # apagado, como si no existiera
        (south, ("north", archive, True)),
        (south, ("north", archive, False)),
        (None, ("south", south, False), ("north", archive, True)),
    ]


# --- hl-send.sh, a solas


def send(
    state: Path, have: str = "", max_mark: int = 500_000_000, max_tar: int = 1_000_000_000
) -> subprocess.CompletedProcess[bytes]:
    """Lanza `scripts/hl-send.sh` sobre `state` con lo que tiene el PC, `have`."""
    return subprocess.run(
        ["bash", ROOT / "scripts" / "hl-send.sh", state, str(max_mark), str(max_tar)],
        input=have.encode(), capture_output=True, check=False,
    )  # fmt: skip


def members_of(tar: bytes) -> dict[str, bytes]:
    """Los archivos de un tar, por su nombre."""
    with tarfile.open(fileobj=io.BytesIO(tar)) as opened:
        found = {}
        for member in opened:
            content = opened.extractfile(member)
            assert content is not None
            found[member.name] = content.read()
        return found


def test_the_sender_only_names_whole_sealed_files(pc: Pc, base: int, tmp_path: Path) -> None:
    sealed = {str(p.relative_to(pc.state)) for p in pc.state.rglob("*.gz")}
    ghost = f"{stamp(base + HOUR)}.json.gz"
    (pc.state / "candles" / "1m" / f"{ghost} 5\n-Tlisting").write_bytes(b"x")
    (pc.state / "candles" / "1m" / f"{ghost}\nq.json.gz").write_bytes(b"x")
    (pc.state / "funding" / "-Tlisting").write_bytes(b"x")
    (pc.state / "meta" / ghost).symlink_to("/etc/passwd")
    (pc.state / "marks" / "notes.txt").write_bytes(b"x")
    (pc.state / "listing").write_text("/etc/passwd\n")
    (pc.state / "marks-tmp").mkdir()
    (pc.state / "marks-tmp" / "20261117T110000.001Z.42.jsonl").write_bytes(b"t")
    done = send(pc.state)
    assert done.returncode == 0, done.stderr
    assert members_of(done.stdout).keys() == {*sealed, "manifest.txt"}
    assert done.stdout[257:265] == b"ustar\x0000"  # sin cabeceras extendidas
    said = done.stderr.decode()
    assert said.count("hl-send: unexpected name: ") == 5
    assert "unexpected name: funding/-Tlisting" in said


def test_the_sender_caps_the_mark_oldest_first_and_leaves_room_for_the_rest(
    pc: Pc, base: int
) -> None:
    hours = [mark_name(base // HOUR * HOUR - k * HOUR) for k in (5, 4, 3, 2)]
    for name in hours:
        pc.on_server(name, b"m" * 1000)
    rest = {n for n in members_of(send(pc.state).stdout) if not n.startswith("marks/")}

    def marks(max_mark: int = 500_000_000, max_tar: int = 1_000_000_000) -> list[str]:
        done = send(pc.state, "", max_mark, max_tar)
        assert done.returncode == 0, done.stderr
        found = members_of(done.stdout)
        assert rest <= found.keys()  # lo demás, siempre entero
        assert found["manifest.txt"].count(b"marks/") == 5
        return [n for n in found if n.startswith("marks/")]

    assert marks(max_mark=2000) == hours[:2]
    assert marks(max_mark=1) == hours[:1]  # una, al menos
    whole = len(send(pc.state).stdout)
    assert marks(max_tar=100_000 + whole - 10_240) != hours  # sin sitio para todas
    assert len(marks()) == 5


def test_the_sender_refuses_what_does_not_fit_even_without_the_mark(pc: Pc, base: int) -> None:
    # Antes salía con 0, el PC lo cortaba en el tope y lo tomaba por un incidente, siempre el mismo.
    names = [str(p.relative_to(pc.state)) for p in pc.state.rglob("*.gz")]
    candles = [n for n in names if not n.startswith("marks/")]
    blocks = sum(512 + -(-(pc.state / n).stat().st_size // 512) * 512 for n in candles)
    manifest = len(members_of(send(pc.state).stdout)["manifest.txt"])
    least = 100_000 + manifest + blocks
    done = send(pc.state, max_tar=least)
    assert done.returncode == 0 and len(done.stdout) <= least
    assert members_of(done.stdout).keys() == {"manifest.txt", *candles}
    done = send(pc.state, max_tar=least - 1)
    assert done.returncode == 2 and done.stdout == b""
    assert b"does not fit in" in done.stderr
    # Lo que el PC ya tiene no cuenta.
    assert send(pc.state, f"{candles[0]}\n", max_tar=least - 1).returncode == 0


def test_the_sender_survives_a_file_that_vanishes_while_listing(pc: Pc, tmp_path: Path) -> None:
    # Un `find` que ve un nombre que ya no está: con -ignore_readdir_race, el de verdad se lo salta.
    real, bin_dir = shutil.which("find"), tmp_path / "server-bin"
    bin_dir.mkdir()
    (bin_dir / "find").write_text(
        f'#!/usr/bin/env bash\n{real} "$@" || exit\n[[ $* == *-ignore_readdir_race* ]] || exit 1\n'
    )
    (bin_dir / "find").chmod(0o755)
    with pytest.MonkeyPatch.context() as m:
        m.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
        done = send(pc.state)
    assert done.returncode == 0, done.stderr


def test_the_sender_fails_loudly(pc: Pc, tmp_path: Path) -> None:
    # Ni 1 ni 7: con esos el PC sigue.
    assert send(tmp_path / "nowhere").returncode == 2
    (pc.state / "candles" / "1m").chmod(0)
    try:
        done = send(pc.state)
    finally:
        (pc.state / "candles" / "1m").chmod(0o755)
    assert done.returncode == 2 and done.stdout == b""


# --- El tar de north visto por el PC (delta.read), con un servidor que miente


NOW = pd.Timestamp("2026-12-30 12:00", tz="UTC")
AT = int(NOW.timestamp() * 1000)


@pytest.fixture
def north(tmp_path: Path) -> Pc:
    """Un north con tres pasadas en horas fijas."""
    pc = Pc(tmp_path)
    for end in (AT - 6 * HOUR, AT - 4 * HOUR, AT - 2 * HOUR):
        record(pc, end)
    return pc


def tar_of(files: list[tuple[str, bytes]], path: Path) -> Path:
    """Un tar con `files` en ese orden, repetidos incluidos."""
    with tarfile.open(path, "w") as tar:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def read(tar: Path, archive: Path) -> recorded.Pull:
    return delta.read(tar, NOW, archive, servers.NORTH, ledger.ignored(archive))


def manifest_of(files: dict[str, bytes]) -> bytes:
    text = "".join(f"{sha(data)} {len(data)} {name}\n" for name, data in files.items())
    return f"{text}end {len(files)}\n".encode()


Lie = Callable[[dict[str, bytes], bytes], list[tuple[str, bytes]]]


def lines_of(manifest: bytes, change: Callable[[list[str]], list[str]]) -> bytes:
    """El manifiesto con sus líneas cambiadas por `change` y su `end` al día."""
    changed = "".join(f"{line}\n" for line in change(manifest.decode().split("\n")[:-2]))
    return f"{changed}end {changed.count(chr(10))}\n".encode()


def with_line(name: str) -> Lie:
    """Un manifiesto que además nombra `name`."""
    line = f"{'0' * 64} 5 {name}"
    return lambda files, m: [
        ("manifest.txt", lines_of(m, lambda old: [*old, line])),
        *files.items(),
    ]


LIES: dict[str, tuple[Lie, str]] = {
    "no manifest": (lambda files, m: [*files.items()], "does not start with its manifest"),
    "manifest last": (
        lambda files, m: [*files.items(), ("manifest.txt", m)],
        "does not start with its manifest",
    ),
    "two manifests": (
        lambda files, m: [("manifest.txt", m), *files.items(), ("manifest.txt", m)],
        "not in its manifest",
    ),
    "cut in a line": (lambda files, m: [("manifest.txt", m[:500]), *files.items()], "is cut"),
    "cut at a line": (
        lambda files, m: [("manifest.txt", b"\n".join(m.split(b"\n")[:5]) + b"\n"), *files.items()],
        "is cut",
    ),
    "cut before its end line": (
        lambda files, m: [("manifest.txt", m[: m.index(b"end ")]), *files.items()],
        "is cut",
    ),
    "empty": (lambda files, m: [("manifest.txt", b""), *files.items()], "is cut"),
    "marks it says it cannot list": (
        lambda files, m: [("manifest.txt", m[:-1] + b" marks-unread\n"), *files.items()],
        "marks/ could not be listed",
    ),
    "a line twice": (
        lambda files, m: [("manifest.txt", lines_of(m, lambda ls: [*ls, ls[0]])), *files.items()],
        "twice in the manifest",
    ),
    "without a file of the tar": (
        lambda files, m: [("manifest.txt", lines_of(m, lambda ls: ls[1:])), *files.items()],
        "not in its manifest",
    ),
    "a file it does not send": (
        lambda files, m: [("manifest.txt", m), *list(files.items())[1:]],
        "but it did not send it",
    ),
    "a file twice": (
        lambda files, m: [("manifest.txt", m), *files.items(), next(iter(files.items()))],
        "twice in the tar",
    ),
    "another content": (
        lambda files, m: [
            ("manifest.txt", m),
            *((n, gz(FEES | {"x": 1}) if n.startswith("fees/") else d) for n, d in files.items()),
        ],
        "in the manifest",
    ),
    "a name with a line break": (
        with_line("candles/1m/20261230T063000Z.json.gz\nx"), "not a line of a manifest",
    ),
    "a name with dots": (with_line("candles/1m/../../x.json.gz"), "not a line of a manifest"),
    "a name like an option": (with_line("-Tlisting"), "not a line of a manifest"),
    "an interval it does not record": (
        with_line("candles/2h/20261230T060000Z.json.gz"), "not a line of a manifest",
    ),
    "not ascii": (with_line("candles/1m/2026123٠T060000Z.json.gz"), "not plain text"),
}  # fmt: skip


@pytest.mark.parametrize("lie", LIES)
def test_a_manifest_that_does_not_add_up_is_an_incident(
    north: Pc, tmp_path: Path, lie: str
) -> None:
    files = members_of(send(north.state).stdout)
    manifest = files.pop("manifest.txt")
    build, why = LIES[lie]
    path = tar_of(build(files, manifest), tmp_path / "lie.tar")
    with pytest.raises(recorded.Suspicious) as refused:
        read(path, tmp_path / "archive")
    assert why in str(refused.value)
    honest = tar_of([("manifest.txt", manifest), *files.items()], tmp_path / "honest.tar")
    assert read(honest, tmp_path / "archive").members.keys() == files.keys()


@pytest.mark.parametrize("bad", HOSTILE.values(), ids=HOSTILE)
def test_a_tar_that_would_choke_tarfile_never_reaches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: bytes
) -> None:
    tar = tar_of([("manifest.txt", b"end 0\n")], tmp_path / "x.tar")
    assert read(tar, tmp_path / "archive").listed == set()
    spoil(tar, bad)

    def opened(*_: object, **__: object) -> None:
        raise AssertionError("tarfile opened it")

    monkeypatch.setattr(tarfile, "open", opened)
    with pytest.raises(recorded.Suspicious):
        read(tar, tmp_path / "archive")


def test_a_manifest_with_no_end_is_not_shown_whole(north: Pc, tmp_path: Path) -> None:
    path = tar_of([("manifest.txt", b"\x1b[2J" * 100_000)], tmp_path / "x.tar")
    with pytest.raises(recorded.Suspicious, match="is cut") as refused:
        read(path, tmp_path / "archive")
    assert len(str(refused.value)) < 400 and "\x1b" not in str(refused.value)


def test_refuses_what_is_not_a_plain_file_or_not_what_north_records(
    north: Pc, tmp_path: Path
) -> None:
    files = members_of(send(north.state).stdout)
    del files["manifest.txt"]
    name = f"funding/{stamp(AT - 3 * HOUR)}.json.gz"
    path = tmp_path / "link.tar"
    with tarfile.open(path, "w") as tar:
        manifest = manifest_of({**files, name: b""})
        for n, data in {"manifest.txt": manifest, **files}.items():
            info = tarfile.TarInfo(n)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo(name)
        info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(info)
    with pytest.raises(recorded.Suspicious, match="link, device or other non-file"):
        read(path, tmp_path / "archive")
    # La forma de cada cosa, y sus horas, se miran aunque el manifiesto las respalde.
    hourly = gz(candles("1h", AT - 9 * HOUR, AT - 3 * HOUR))
    future, old = stamp(AT + 10 * MIN), stamp(ms_of(servers.NORTH.since) - MIN)
    for bad, data in (
        (name, gz([])[:-6]),
        (f"meta/{stamp(AT - 3 * HOUR)}.json.gz", b"not gzip"),
        (f"fees/{future}.json.gz", gz(FEES)),
        (f"fees/{old}.json.gz", gz(FEES)),
        (f"candles/4h/{stamp(AT - 3 * HOUR)}.json.gz", hourly),
        (mark_name(AT), b"not gzip"),
    ):  # fmt: skip
        all_files = {**files, bad: data}
        members = [("manifest.txt", manifest_of(all_files)), *all_files.items()]
        with pytest.raises(recorded.Suspicious):
            read(tar_of(members, tmp_path / "bad.tar"), tmp_path / "archive")


def test_an_extra_of_another_shape_is_left_out_and_the_rest_comes(pc: Pc, base: int) -> None:
    north = pc.archive / "north"
    funding, meta = (f"{kind}/{stamp(base)}.json.gz" for kind in ("funding", "meta"))
    pc.on_server(funding, gz([]))
    pc.on_server(meta, gz({"universe": "\x1b[2J" * 100}))
    record(pc, base + 9 * HOUR + 30 * MIN, 12 * 60)
    for _ in range(2):  # se vuelven a pedir, y se vuelve a decir
        done = pull(pc)
        assert done.returncode == 0, done.stderr
        assert "WARNING: 2 files (funding, meta or fees) do not have the expected" in done.stderr
        assert f"{funding}: not a list of funding" in done.stderr and "\x1b" not in done.stderr
        assert "each --pull will ask for them" in done.stderr
        assert "wait for the next --pull" not in done.stdout  # no son horas del mark
        assert not {f"north/{n}" for n in (funding, meta)} & pc.files().keys()
        assert funding not in pc.ssh_calls()[-1]["stdin"]
    assert not (north / "BLOCKED").exists()
    first, second = lines(north / "pulls.jsonl")
    added = {name for name, _, _ in first["added"]}
    assert added == {str(p.relative_to(pc.state)) for p in pc.state.rglob("*.gz")} - {funding, meta}
    assert (second["added"], second["removed"]) == ([], [])
    # Quedan anotados, una vez: con el mismo nombre no pueden cambiar, ni a la forma buena.
    left_out = {n: (pc.state / n).read_bytes() for n in (funding, meta)}
    assert first["odd"] == [[n, len(d), sha(d)] for n, d in left_out.items()]
    assert "odd" not in second
    pc.on_server(meta, gz(META))
    done = pull(pc)
    assert done.returncode == 6 and "files never change" in done.stderr and meta in done.stderr


def test_an_extra_left_out_comes_in_once_the_code_takes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pc, archive = Pc(tmp_path), tmp_path / "archive"
    record(pc, AT - HOUR)
    meta = f"meta/{stamp(AT - HOUR)}.json.gz"
    changed = gz({"markets": [BTC]})
    pc.on_server(meta, changed)
    accept(pc, archive, official_now(), "1")
    assert not (archive / meta).exists() and ledger.odd(archive).keys() == {meta}
    monkeypatch.setattr(extras, "meta_problem", lambda meta, end: None)
    accept(pc, archive, official_now(), "2")
    assert (archive / meta).read_bytes() == changed
    added = lines(archive / "pulls.jsonl")[1]["added"]
    assert added == [[meta, len(changed), sha(changed)]]


@pytest.mark.parametrize("name", servers.SERVERS)
def test_the_orders_it_prints_can_be_copied_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    server = servers.SERVERS[name]
    said = ingest.incident_warning("x", tmp_path / "x.tar", server)
    archive = server.archive(tmp_path / "data/raw/hyperliquid")
    archive.mkdir(parents=True)
    (archive / "BLOCKED").write_text("x\n")
    monkeypatch.chdir(tmp_path)
    argv = ["ingest", "--source", "hyperliquid", "--recorded-tar", "x.tar", "--server", name]
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit):
        ingest.main()
    said += capsys.readouterr().err
    orders = re.findall(r"record-hyperliquid\.sh (--[^(\n]*)", said)
    flag = "" if name == "south" else " --server north"
    assert [o.strip() for o in orders] == [
        f"--unblock{flag}", f"--revoke-since <date>{flag}", f"--unblock{flag}",
    ]  # fmt: skip


def ms_of(when: pd.Timestamp) -> int:
    return int(when.timestamp() * 1000)


def accept(pc: Pc, archive: Path, official: dict[str, list[dict]], name: str) -> None:
    """Trae lo de `pc` a `archive` como `--pull --server north`, con `official` como la API."""
    folders = (archive, archive / quarantine.REVOKED)
    have = [str(p.relative_to(root)) for root in folders for p in root.rglob("*.gz")]
    have = [n for n in have if not n.startswith(("pulls/", "revoked/"))]
    done = send(pc.state, "".join(f"{n}\n" for n in have))
    assert done.returncode == 0, done.stderr
    tar = pc.tmp / f"{name}.tar"
    tar.write_bytes(done.stdout)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(ingest, "official_candles", lambda now: official)
        ingest.pull_from_server(tar, archive, NOW, servers.NORTH)


def official_now(**fixed: dict[int, dict]) -> dict[str, list[dict]]:
    """Lo que da la API a las `NOW`: de 1m, la última hora; del resto, todo.

    :param fixed: por intervalo (`m5` es 5m), los cambios de alguna vela, por su apertura en ms.
    """
    rows = {
        i: candles(i, AT - HOUR if i == "1m" else AT - 60 * 24 * HOUR, AT) for i in INTERVALS
    }  # fmt: skip
    for key, changes in fixed.items():
        for c in rows[f"{key[1:]}{key[0]}"]:
            c.update(changes.get(c["t"], {}))
    return rows


def test_the_check_is_the_same_all_at_once_or_in_several_pulls(tmp_path: Path) -> None:
    pc, once, several = Pc(tmp_path), tmp_path / "once", tmp_path / "several"
    ends = [AT - k * HOUR for k in (9, 7, 5, 3, 1)]
    for k, end in enumerate(ends):
        record(pc, end)
        if k in (0, 2):
            accept(pc, several, official_now(), str(k))
    have = "".join(f"{p.relative_to(several)}\n" for p in several.rglob("*.gz"))
    tars = {}
    for archive, told in ((once, ""), (several, have)):
        tars[archive] = tmp_path / f"{archive.name}.tar"
        tars[archive].write_bytes(send(pc.state, told).stdout)
    assert tars[several].stat().st_size < tars[once].stat().st_size
    whole, parts = read(tars[once], once), read(tars[several], several)
    assert whole.sent != parts.sent
    assert (whole.members, whole.newest) == (parts.members, parts.newest)
    assert (whole.candles, whole.starts) == (parts.candles, parts.starts)
    checks = [
        crosscheck.verify(p.candles, official_now(), NOW, {}, p.starts) for p in (whole, parts)
    ]
    assert checks[0] == checks[1] and checks[0]["1m"].closed > 0


def test_a_false_candle_brought_too_fresh_to_check_is_caught_in_a_later_pull(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Lo que se pierde si solo se mira lo nuevo: la vela falsa vino en un pull anterior.
    pc, archive = Pc(tmp_path), tmp_path / "archive"
    end = AT - 5 * HOUR
    record(pc, end)
    rows = candles("5m", end - 4 * HOUR, end)
    rows[-3]["v"] = "9.5"  # cerrada hace 5 min: aún no se cuadra
    pc.on_server(f"candles/5m/{stamp(end)}.json.gz", gz(rows))
    accept(pc, archive, official_now(), "1")
    # La siguiente pasada no la vuelve a grabar: el servidor esconde el cuadre.
    record(pc, end + HOUR)
    (pc.state / f"candles/5m/{stamp(end + HOUR)}.json.gz").write_bytes(
        gz(candles("5m", end, end + HOUR))
    )
    with pytest.raises(SystemExit) as stopped:
        accept(pc, archive, official_now(), "2")
    assert stopped.value.code == 6
    assert "no newer recording has it" in capsys.readouterr().err


def test_ignoring_a_file_brought_by_an_earlier_pull(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Sin vela oficial de 4h, las grabadas se aceptan sin cuadrar. Al pull siguiente la API ya las
    # da, y una no cuadra: el archivo no viene en ese tar, y aun así se puede ignorar.
    pc, archive = Pc(tmp_path), tmp_path / "archive"
    record(pc, AT - 5 * HOUR, 48 * 60)
    old = f"candles/4h/{stamp(AT - 5 * HOUR)}.json.gz"
    accept(pc, archive, official_now() | {"4h": [], "1d": []}, "1")
    assert old not in lines(archive / "pulls.jsonl")[0]["verified"]
    record(pc, AT - 4 * HOUR)
    new = f"candles/4h/{stamp(AT - 4 * HOUR)}.json.gz"
    truth = official_now()
    first = candles("4h", AT - 53 * HOUR, AT)[0]  # solo está en el archivo viejo
    next(c for c in truth["4h"] if c["t"] == first["t"])["v"] = "9.5"
    with pytest.raises(SystemExit) as stopped:
        accept(pc, archive, truth, "2")
    assert stopped.value.code == 6
    incident = ledger.last_incident(archive)
    assert incident is not None and incident["files"].keys() == {old}
    with tarfile.open(archive / "pulls" / incident["tar"]) as tar:
        assert new in tar.getnames() and old not in tar.getnames()
    capsys.readouterr()

    def unblock() -> bool:
        said = iter(["IGNORE", "Hyperliquid changed it"])
        return quarantine.unblock(archive, NOW, lambda _: next(said), [old])

    # Con la copia del PC alterada no se sabe qué se ignoraría.
    good = (archive / old).read_bytes()
    (archive / old).write_bytes(gz(candles("4h", AT - 53 * HOUR, AT - 5 * HOUR, price=50)))
    assert not unblock()
    assert "is not the file that was brought" in capsys.readouterr().out
    (archive / old).write_bytes(good)
    assert unblock()
    assert ledger.ignored(archive) == {(old, sha(good))}
    # Y desde ahí no se miran sus velas, aunque siga en el PC y el servidor no lo mande.
    accept(pc, archive, truth, "3")
    assert "1 files left out, ignored when unblocking" in capsys.readouterr().out
    assert old not in ledger.verified(archive) and new in ledger.verified(archive)
    # Con otro contenido, es un incidente.
    pc.on_server(old, gz(candles("4h", AT - 57 * HOUR, AT - 5 * HOUR)))
    with pytest.raises(SystemExit) as stopped:
        accept(pc, archive, truth, "4")
    assert stopped.value.code == 6
