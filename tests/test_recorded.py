"""Lo grabado en el servidor, en el PC: importar el tar sin sobrescribir y fusionarlo con la API."""

import gzip
import hashlib
import io
import json
import re
import tarfile
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog

import hl_mark_recorder
import hl_recorder
from cayiforge.data import binance, crosscheck, hyperliquid, ingest, ledger, quarantine, recorded
from cayiforge.data.bars import INTERVALS, bar_type, candles_to_bars
from cayiforge.data.catalog import upsert
from hostile_tars import HOSTILE, spoil

INST = binance.instrument("BTCUSDC")
MIN = 60_000
T0 = int(pd.Timestamp("2026-11-01", tz="UTC").timestamp() * 1000)
ONE_M = INTERVALS["1m"]


def now_ms(now: pd.Timestamp) -> int:
    return int(now.timestamp() * 1000)


def ms_of(when: str | pd.Timedelta) -> int:
    """Una fecha UTC, o una duración, en ms."""
    if isinstance(when, pd.Timedelta):
        return int(when / pd.Timedelta("1ms"))
    return int(pd.Timestamp(when, tz="UTC").timestamp() * 1000)


def raw(interval: str, opens: range, price: float = 100.0) -> list[dict]:
    """Velas como las da `candleSnapshot`, abiertas en `opens` (ms Unix)."""
    return [
        {"t": t, "T": t + ms_of(INTERVALS[interval].delta) - 1, "s": "BTC", "i": interval,
         "o": str(price), "c": str(price + 1), "h": str(price + 2), "l": str(price - 1),
         "v": "1.5", "n": 7}
        for t in opens
    ]  # fmt: skip


def server(root: Path, minutes: int, start_min: int = 0, price: float = 100.0) -> int:
    """Graba con el grabador de verdad y una API falsa con velas desde `start_min` hasta `minutes`.

    Minutos contados desde T0; la última vela de cada intervalo, aún abierta. Devuelve el
    `endTime` pedido, en s.
    """
    end_s = (T0 + minutes * MIN) // 1000

    def post(payload: dict) -> bytes:
        req = payload["req"]
        interval = req["interval"]
        step = hl_recorder.INTERVALS[interval] * MIN
        first = max(req["startTime"], T0 + start_min * MIN) // step * step
        opens = range(first, req["endTime"] + 1, step)  # la última, aún abierta
        return json.dumps(raw(interval, opens, price)).encode()

    assert hl_recorder.record(root, end_s, post) == 0
    return end_s


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hl_recorder, "PAUSE_S", 0)


@pytest.fixture(autouse=True)
def recorder_since_t0(monkeypatch: pytest.MonkeyPatch) -> None:
    """Estas grabaciones son de T0, antes del grabador real: el suelo, para ellas, es T0."""
    monkeypatch.setattr(recorded, "RECORDING_SINCE", pd.Timestamp(T0, unit="ms", tz="UTC"))


def tar_of(root: Path, tar_path: Path) -> Path:
    """Empaqueta `root/candles` como lo hace el pull: `tar -C <estado> -cf - candles`.

    En el formato de GNU tar: el de Python (PAX) añade cabeceras extendidas para los decimales de
    cada hora, que el servidor no manda nunca.
    """
    with tarfile.open(tar_path, "w", format=tarfile.GNU_FORMAT) as tar:
        tar.add(root / "candles", arcname="candles")
    return tar_path


def test_imports_what_the_server_recorded_once(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    end_s = server(srv, 60)
    server(srv, 120)
    archive = tmp_path / "archive"
    tar = tar_of(srv, tmp_path / "pull.tar")
    new, newest = recorded.import_tar(tar, archive)
    assert new == 2 * len(recorded.RECORDED_INTERVALS)
    assert newest["1m"] == pd.Timestamp(end_s + 3600, unit="s", tz="UTC")
    for path in srv.rglob("*.json.gz"):
        assert (archive / path.relative_to(srv)).read_bytes() == path.read_bytes()
    assert recorded.import_tar(tar, archive)[0] == 0  # repetirlo no copia nada


def test_a_file_that_changed_on_the_server_stops_the_import(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)
    archive = tmp_path / "archive"
    recorded.import_tar(tar_of(srv, tmp_path / "a.tar"), archive)
    (one,) = (srv / "candles" / "1m").iterdir()
    candles = json.loads(gzip.decompress(one.read_bytes()))
    candles[0]["o"] = "100.5"  # una respuesta válida, pero no la que se trajo
    one.write_bytes(gzip.compress(json.dumps(candles).encode()))
    server(srv, 120)
    with pytest.raises(recorded.Suspicious, match="files never change"):
        recorded.import_tar(tar_of(srv, tmp_path / "b.tar"), archive)
    assert len(list(archive.rglob("*.json.gz"))) == len(recorded.RECORDED_INTERVALS)  # ni lo nuevo


def member_tar(tmp_path: Path, name: str, data: bytes, kind: bytes = tarfile.REGTYPE) -> Path:
    """Un tar con una vela buena y un miembro `name` de tipo `kind`."""
    good = gzip.compress(json.dumps(raw("1m", range(T0, T0 + MIN, MIN))).encode())
    path = tmp_path / "bad.tar"
    with tarfile.open(path, "w") as tar:
        for n, d, k in [("candles/1m/20261101T000100Z.json.gz", good, tarfile.REGTYPE),
                        (name, data, kind)]:  # fmt: skip
            info = tarfile.TarInfo(n)
            info.type, info.size = k, len(d) if k == tarfile.REGTYPE else 0
            if k == tarfile.SYMTYPE:
                info.linkname = "/etc/passwd"
            tar.addfile(info, io.BytesIO(d) if k == tarfile.REGTYPE else None)
    return path


GOOD = gzip.compress(json.dumps(raw("1m", range(T0, T0 + MIN, MIN))).encode())
OTHER_FILE = "candles/1m/20261101T000200Z.json.gz"


def candles_gz(**changes: object) -> bytes:
    """Una respuesta de 1m válida para OTHER_FILE con `changes` en su primera vela."""
    rows = raw("1m", range(T0, T0 + 2 * MIN, MIN))
    rows[0].update(changes)
    return gzip.compress(json.dumps(rows).encode())


# B1: la misma vela dos veces, con otros números; el cuadre miraría una y la ingesta otra.
REPEATED = raw("1m", range(T0, T0 + MIN, MIN)) + raw("1m", range(T0, T0 + MIN, MIN), price=50.0)
OUT_OF_ORDER = raw("1m", range(T0 + MIN, T0 - 1, -MIN))


@pytest.mark.parametrize(
    "name, data, kind",
    [
        ("../evil.json.gz", GOOD, tarfile.REGTYPE),
        ("candles/1m/../../evil.json.gz", GOOD, tarfile.REGTYPE),
        ("candles/1m/20261101T000200Z.json.gz", b"", tarfile.SYMTYPE),
        ("candles/2m/20261101T000200Z.json.gz", GOOD, tarfile.REGTYPE),
        ("candles/1m/notes.txt", GOOD, tarfile.REGTYPE),
        (OTHER_FILE, b"not gzip", tarfile.REGTYPE),
        (OTHER_FILE, GOOD[:20] + b"\xff" * 8 + GOOD[28:], tarfile.REGTYPE),
        (OTHER_FILE, gzip.compress(b"[]"), tarfile.REGTYPE),
        (OTHER_FILE, gzip.compress(b"[1]"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(o="abc"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(v=None), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(s="ETH"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(i="5m"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(t=str(T0)), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(t=T0 + 3 * MIN), tarfile.REGTYPE),
        (OTHER_FILE, gzip.compress(b" " * (recorded.MAX_JSON_BYTES + 1)), tarfile.REGTYPE),
        (OTHER_FILE, gzip.compress(b"[" * 1_000_000), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(t=T0 + 30_000), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(T=T0 + 2 * MIN), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(l="0", o="0"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(l="100.5"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(h="100.5"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(v="-1"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(c="NaN"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(n=-3), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(n="7"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(h="1" * 33), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(v="1e5"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(c="١٠١"), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(o=100.0), tarfile.REGTYPE),
        (OTHER_FILE, candles_gz(n=10**13), tarfile.REGTYPE),
        (OTHER_FILE, gzip.compress(json.dumps(REPEATED).encode()), tarfile.REGTYPE),
        (OTHER_FILE, gzip.compress(json.dumps(OUT_OF_ORDER).encode()), tarfile.REGTYPE),
        ("candles/1m/20261101T000200Z.json.gz", b"", tarfile.CHRTYPE),
    ],
    ids=[
        "outside",
        "dotdot",
        "symlink",
        "unknown interval",
        "other name",
        "corrupt",
        "damaged inside",
        "empty",
        "not candles",
        "price not a number",
        "no volume",
        "ETH",
        "5m in 1m",
        "t not an int",
        "opens after its end",
        "gzip bomb",
        "deep nesting",
        "opens off its boundary",
        "T is not its last ms",
        "zero price",
        "low above open",
        "high below close",
        "negative volume",
        "NaN close",
        "negative trades",
        "trades not an int",
        "a huge number",
        "an exponent",
        "arabic digits",
        "a JSON number",
        "too many trades",
        "repeated candle",
        "out of order",
        "device",
    ],
)
def test_refuses_anything_unexpected_and_copies_nothing(
    tmp_path: Path, name: str, data: bytes, kind: bytes
) -> None:
    archive = tmp_path / "archive"
    with pytest.raises(recorded.Suspicious):  # un incidente, no un fallo inocente
        recorded.import_tar(member_tar(tmp_path, name, data, kind), archive)
    assert not archive.exists()
    assert not (tmp_path / "evil.json.gz").exists()


def test_recorded_candles_are_only_the_verified_ones_as_verified(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    end = pd.Timestamp(T0 + 30 * MIN, unit="ms", tz="UTC")
    rows = raw("1m", range(T0, T0 + 31 * MIN, MIN))  # 30 cerradas y la abierta en `end`
    first = f"candles/1m/{end:%Y%m%dT%H%M%SZ}.json.gz"
    recorded.save(gzip.compress(json.dumps(rows).encode()), archive / first)
    later = end + pd.Timedelta("10min")
    newer = raw("1m", range(T0 + 20 * MIN, T0 + 41 * MIN, MIN), price=200.0)
    second = f"candles/1m/{later:%Y%m%dT%H%M%SZ}.json.gz"
    recorded.save(gzip.compress(json.dumps(newer).encode()), archive / second)
    # Lo no cuadrado no sale, aunque esté en el archivo.
    assert recorded.candles(archive, ONE_M, {}).empty
    verified = {first: {T0 + m * MIN for m in range(25)}}
    df = recorded.candles(archive, ONE_M, verified)
    assert df.drop(columns="file").equals(hyperliquid.clean_candles(rows[:25], ONE_M, end))
    assert set(df.file) == {first}
    # Una vela cuadrada en dos archivos sale del más nuevo; cada una, de donde se cuadró.
    verified[second] = {T0 + m * MIN for m in range(20, 30)}
    df = recorded.candles(archive, ONE_M, verified)
    assert len(df) == 30 and df.index.is_unique and df.index.is_monotonic_increasing
    assert (df.open.iloc[:20] == 100).all() and (df.open.iloc[20:] == 200).all()
    assert list(df.file) == [first] * 20 + [second] * 10


def pull(tar: Path, archive: Path, now: pd.Timestamp, truth: dict[str, list[dict]]) -> None:
    """Trae `tar` como `--pull`, con `truth` como las velas oficiales."""
    with pytest.MonkeyPatch.context() as m:
        m.setattr(ingest, "official_candles", lambda now: truth)
        ingest.pull_from_server(tar, archive, now)


def filled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ParquetDataCatalog, Path, pd.Timestamp]:
    """Un catálogo con la API desde el minuto 50 y lo cuadrado de un pull, como en la ingesta.

    :returns: el catálogo, el archivo de lo grabado y la hora del pull.
    """
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)  # el servidor grabó la primera hora y, más tarde, hasta el minuto 80
    server(srv, 80)
    archive = tmp_path / "archive"
    # La API ya solo sirve desde el minuto 50 (la ventana se movió) hasta el 120.
    now = pd.Timestamp(T0 + 120 * MIN, unit="ms", tz="UTC")
    pull(
        tar_of(srv, tmp_path / "pull.tar"),
        archive,
        now,
        {"1m": raw("1m", range(T0, now_ms(now), MIN))},
    )
    api = raw("1m", range(T0 + 50 * MIN, T0 + 121 * MIN, MIN), price=300.0)

    def candles(interval: object, _until: object = None) -> pd.DataFrame:
        if interval is not ONE_M:
            return hyperliquid.clean_candles([], ONE_M, now)
        return hyperliquid.clean_candles(api, ONE_M, now)

    async def instrument() -> object:
        return INST

    monkeypatch.setattr(hyperliquid, "candles", candles)
    monkeypatch.setattr(hyperliquid, "instrument", instrument)
    monkeypatch.setattr(ingest, "ingest_hyperliquid_funding", lambda c, i: [])
    monkeypatch.setattr(ingest, "report_funding", lambda s: None)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    # Ya en el catálogo, y distinta de la grabada: la vela que abre en el minuto 9.
    minute_9 = raw("1m", range(T0 + 9 * MIN, T0 + 10 * MIN, MIN), price=999.0)
    stored = candles_to_bars(hyperliquid.clean_candles(minute_9, ONE_M, now), INST, ONE_M)
    upsert(catalog, Bar, str(bar_type(INST, ONE_M)), stored)
    return catalog, archive, now


def test_ingest_fills_gaps_with_recordings_but_never_changes_stored_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, archive, _ = filled(tmp_path, monkeypatch)
    for _ in range(2):  # repetirlo no duplica ni cambia nada
        differences = ingest.ingest_hyperliquid(catalog, archive)
        assert differences == [
            "1m: 1, e.g. the one closing 2026-11-01 00:10: catalog 999.0/1001.0/998.0/1000.0 1.500,"
            " recorded 100.0/102.0/99.0/101.0 1.500"
        ]
    bars = catalog.bars(bar_types=[str(bar_type(INST, ONE_M))])
    assert len(bars) == 120
    assert [b.ts_event for b in bars] == [(T0 + m * MIN) * 1_000_000 for m in range(1, 121)]
    assert [float(b.open) for b in bars[:50]] == [100] * 9 + [999] + [100] * 40  # rellenadas
    # Cada relleno, anotado con su archivo y el pull que lo trajo: se podrá quitar.
    (fill,) = ledger.read(archive / ledger.FILLS_LOG)
    assert fill["bar_type"] == str(bar_type(INST, ONE_M)) and fill["file"].startswith("candles/1m/")
    assert fill["closes"] == [[T0 + MIN, T0 + 9 * MIN], [T0 + 11 * MIN, T0 + 50 * MIN]]
    assert fill["pull"] == next((archive / "pulls").iterdir()).name
    assert all(float(b.open) == 300 for b in bars[50:])  # con la API, gana la API


def test_the_api_writes_only_settled_candles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M3: lo cerrado hace menos de SETTLE puede corregirse aún; se escribe en la siguiente.
    catalog, _, now = filled(tmp_path, monkeypatch)
    official = {name: [] for name in INTERVALS} | {"1m": raw("1m", range(T0, now_ms(now) + 1, MIN))}
    ingest.ingest_hyperliquid(catalog, None, official, now)
    bars = catalog.bars(bar_types=[str(bar_type(INST, ONE_M))])
    last = int((now - crosscheck.SETTLE).timestamp() * 1000)
    assert bars[-1].ts_event == last * 1_000_000


def test_a_revocation_takes_out_what_the_pulls_since_then_filled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # I3: tras un incidente, lo rellenado por pulls anteriores (quizá ya manipulados) se quita.
    catalog, archive, pulled = filled(tmp_path, monkeypatch)
    ingest.ingest_hyperliquid(catalog, archive)
    one_m = str(bar_type(INST, ONE_M))
    later = pulled + pd.Timedelta("24h")
    after = pulled + pd.Timedelta("1min")
    assert not quarantine.revoke_since(catalog, archive, after, later, lambda q: "REVOKE")
    assert "brought 0 recorded files" in capsys.readouterr().out
    answers = iter(["revoke", ""])
    assert not quarantine.revoke_since(catalog, archive, pulled, later, lambda q: next(answers))
    answers = iter(["REVOKE", "the server was compromised on the 1st"])
    assert quarantine.revoke_since(catalog, archive, pulled, later, lambda q: next(answers))
    out = capsys.readouterr().out
    assert "brought 6 recorded files; 49 catalog bars were filled in from them" in out
    bars = catalog.bars(bar_types=[one_m])
    assert [b.ts_event for b in bars] == [(T0 + m * MIN) * 1_000_000 for m in [10, *range(51, 121)]]
    assert not list((archive / "candles").rglob("*.json.gz"))
    assert len(list((archive / "revoked" / "candles").rglob("*.json.gz"))) == 6
    assert ledger.verified(archive) == {}
    assert "REVOKED by" in (archive / "incidents.log").read_text()
    # Ni la siguiente ingesta ni un pull que los traiga otra vez los vuelven a usar.
    ingest.ingest_hyperliquid(catalog, archive)
    assert len(catalog.bars(bar_types=[one_m])) == 71
    pull(tmp_path / "pull.tar", archive, later, {"1m": raw("1m", range(T0, now_ms(pulled), MIN))})
    assert not list((archive / "candles").rglob("*.json.gz"))
    assert ledger.verified(archive) == {}


def test_warns_when_the_server_stopped_recording() -> None:
    now = pd.Timestamp("2026-11-11 12:00", tz="UTC")
    newest = {name: now - pd.Timedelta("4h") for name in recorded.RECORDED_INTERVALS}
    assert recorded.stale(newest, now) == []
    newest["1m"] = now - pd.Timedelta("13h")
    del newest["15m"]
    assert recorded.stale(newest, now) == [
        "1m: last recorded 2026-11-10 23:00 UTC, 0 days 13:00:00 ago",
        "15m: never recorded",
    ]


def test_main_imports_the_tar_and_exits_4_if_the_recording_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)  # el 2026-11-01: hace más de 12 h
    tar = tar_of(srv, tmp_path / "pull.tar")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ingest, "official_candles", lambda now: {})
    monkeypatch.setattr(
        "sys.argv", ["ingest", "--source", "hyperliquid", "--recorded-tar", str(tar)]
    )
    ingested: list[Path] = []
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda c, a, *_: ingested.append(a))
    with pytest.raises(SystemExit) as exit_:
        ingest.main()
    assert exit_.value.code == 4
    assert ingested == [Path("data/raw/hyperliquid")]
    archived = (tmp_path / "data/raw/hyperliquid").rglob("*.json.gz")
    assert len(list(archived)) == len(recorded.RECORDED_INTERVALS)
    assert "WARNING: the server has stopped recording" in capsys.readouterr().err


@pytest.mark.parametrize("bad", HOSTILE.values(), ids=HOSTILE)
def test_a_tar_that_would_choke_tarfile_never_reaches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: bytes
) -> None:
    # `tarfile` guarda las cabeceras extendidas antes de dar un miembro: 2,9 MB daban 0,56 GB.
    tar = member_tar(tmp_path, OTHER_FILE, candles_gz())
    now = pd.Timestamp.now(tz="UTC")
    assert recorded.read_tar(tar, now).members
    spoil(tar, bad)

    def opened(*_: object, **__: object) -> None:
        raise AssertionError("tarfile opened it")

    monkeypatch.setattr(tarfile, "open", opened)
    with pytest.raises(recorded.Suspicious):
        recorded.read_tar(tar, now)
    with pytest.raises(recorded.Suspicious):  # tampoco al buscar en la evidencia
        recorded.member_data(tar, OTHER_FILE)


@pytest.mark.parametrize("limit", ["MAX_MEMBERS", "MAX_TAR_BYTES"])
def test_refuses_a_tar_too_big_to_be_the_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)
    tar = tar_of(srv, tmp_path / "pull.tar")
    monkeypatch.setattr(recorded, limit, 3 if limit == "MAX_MEMBERS" else 1000)
    with pytest.raises(recorded.RecordedError, match="more than"):
        recorded.import_tar(tar, tmp_path / "archive")
    assert not (tmp_path / "archive").exists()


def test_the_pc_expects_what_the_server_records() -> None:
    assert set(recorded.RECORDED_INTERVALS) == set(hl_recorder.INTERVALS)
    assert set(recorded.RECORDED_INTERVALS) <= set(INTERVALS)


@pytest.mark.parametrize(
    "name", ["candles/1m/20261101T000300Z.json.gz", "candles/1m/20261399T000000Z.json.gz"]
)
def test_refuses_ends_in_the_future_or_impossible(tmp_path: Path, name: str) -> None:
    # Con el reloj del PC así, un fin a las 00:02 cabe justo en el margen; a las 00:03, no.
    now = pd.Timestamp(T0 + 2 * MIN, unit="ms", tz="UTC") - recorded.CLOCK_MARGIN
    tar = member_tar(tmp_path, name, candles_gz())
    with pytest.raises(recorded.RecordedError, match="future|valid end"):
        recorded.import_tar(tar, tmp_path / "archive", now)
    ok = member_tar(tmp_path, OTHER_FILE, candles_gz())
    assert recorded.import_tar(ok, tmp_path / "ok", now)[0] == 2


def main_with_tar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tar: Path | None) -> list:
    """Lanza la ingesta de Hyperliquid en `tmp_path` (con `tar`, si lo hay) sin tocar la API.

    :returns: los `archive` con que se llamó a `ingest_hyperliquid` (None si sin lo grabado).
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ingest, "official_candles", lambda now: {})  # sin red: nada que cuadrar
    argv = ["ingest", "--source", "hyperliquid"]
    if tar:
        argv += ["--recorded-tar", str(tar)]
    monkeypatch.setattr("sys.argv", argv)
    calls: list = []
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda c, a, *_: calls.append(a) or [])
    ingest.main()
    return calls


def good_tar(tmp_path: Path, name: str = "good.tar") -> Path:
    srv = tmp_path / f"server-{name}"
    srv.mkdir()
    server(srv, 60)
    return tar_of(srv, tmp_path / name)


ARCHIVE = Path("data/raw/hyperliquid")


@pytest.mark.parametrize("damage", ["cut", "empty", "not a tar"])
def test_an_incomplete_pull_warns_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    tar = good_tar(tmp_path)
    data = tar.read_bytes()
    tar.write_bytes({"cut": data[: len(data) // 2], "empty": b"", "not a tar": b"<html>"}[damage])
    with pytest.raises(SystemExit) as exit_:
        main_with_tar(tmp_path, monkeypatch, tar)
    assert exit_.value.code == 5
    assert "the pull is incomplete, nothing imported" in capsys.readouterr().err
    assert not (tmp_path / ARCHIVE / "BLOCKED").exists()
    assert not (tmp_path / ARCHIVE / "candles").exists()
    (evidence,) = (tmp_path / ARCHIVE / "pulls").iterdir()  # también se guarda
    assert evidence.read_bytes() == tar.read_bytes()


def suspicious_tar(tmp_path: Path) -> Path:
    """Un tar completo y bien cerrado con un symlink dentro."""
    return member_tar(tmp_path, "candles/1m/20261101T000200Z.json.gz", b"", tarfile.SYMTYPE)


def test_a_suspicious_pull_is_evidence_blocks_and_needs_a_person_to_unblock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tar = suspicious_tar(tmp_path)
    with pytest.raises(SystemExit) as exit_:
        main_with_tar(tmp_path, monkeypatch, tar)
    assert exit_.value.code == 6
    err = capsys.readouterr().err
    assert "POSSIBLE TAMPERING ON THE SERVER" in err
    assert "link, device or other non-file" in err
    archive = tmp_path / ARCHIVE
    (evidence,) = (archive / "pulls").iterdir()
    sha = hashlib.sha256(tar.read_bytes()).hexdigest()
    assert evidence.name.endswith(f"-{sha}.tar") and str(evidence.relative_to(tmp_path)) in err
    assert evidence.stat().st_mode & 0o777 == 0o444
    assert not (archive / "candles").exists()  # nada de ese tar
    assert "BLOCKED" in (archive / "incidents.log").read_text()
    # Bloqueado: ni un tar bueno entra, y la ingesta deja fuera lo grabado.
    with pytest.raises(SystemExit) as exit_:
        main_with_tar(tmp_path, monkeypatch, good_tar(tmp_path))
    assert exit_.value.code == 6
    assert "BLOCKED: not pulling" in capsys.readouterr().err
    assert main_with_tar(tmp_path, monkeypatch, None) == [None]
    assert "the server's recordings were left out" in capsys.readouterr().err
    # Desbloquear pide la palabra y una nota, y lo anota.
    now = pd.Timestamp("2026-11-12", tz="UTC")
    answers = iter(["unblock", ""])
    assert not quarantine.unblock(archive, now, lambda q: next(answers))
    answers = iter(["UNBLOCK", ""])
    assert not quarantine.unblock(archive, now, lambda q: next(answers))
    answers = iter(["UNBLOCK", "the symlink was my test; server checked"])
    assert quarantine.unblock(archive, now, lambda q: next(answers))
    assert quarantine.blocked(archive) is None
    log = (archive / "incidents.log").read_text()
    assert "UNBLOCKED by" in log and "server checked" in log
    with pytest.raises(SystemExit) as exit_:  # entra; sale con 4 porque las velas son de T0
        main_with_tar(tmp_path, monkeypatch, good_tar(tmp_path, "again.tar"))
    assert exit_.value.code == 4
    assert (archive / "candles").exists()


def test_a_complete_tar_that_is_not_a_tar_is_suspicious(tmp_path: Path) -> None:
    tar = tmp_path / "x.tar"
    tar.write_bytes(b"<html>".ljust(512, b"x") + bytes(10240))
    with pytest.raises(recorded.Suspicious, match="not a valid tar"):
        recorded.read_tar(tar, pd.Timestamp.now(tz="UTC"))


def test_the_same_pull_is_kept_once(tmp_path: Path) -> None:
    tar = good_tar(tmp_path)
    now = pd.Timestamp("2026-11-12", tz="UTC")
    first = quarantine.store_pull(tar, tmp_path / "archive", now)
    later = quarantine.store_pull(tar, tmp_path / "archive", now + pd.Timedelta("1h"))
    assert first == later and first.name.startswith("20261112T000000Z-")
    assert first.read_bytes() == tar.read_bytes()


def test_main_notes_the_differences_at_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["ingest", "--source", "hyperliquid"])
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda c, a, *_: ["1m: 1, e.g. ..."])
    ingest.main()
    err = capsys.readouterr().err
    assert "NOTE: some candles recorded on the server differ from the catalog's" in err
    assert "1m: 1, e.g. ..." in err


def test_a_plausible_but_false_recording_is_an_incident(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)
    truth = {"1m": raw("1m", range(T0, T0 + 61 * MIN, MIN))}  # lo que da la API de verdad
    (one,) = (srv / "candles" / "1m").iterdir()
    candles = json.loads(gzip.decompress(one.read_bytes()))
    candles[10]["v"] = "1.6"  # posible y bien formada, pero no la de Hyperliquid
    one.write_bytes(gzip.compress(json.dumps(candles).encode()))
    tar = tar_of(srv, tmp_path / "pull.tar")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ingest, "official_candles", lambda now: truth)
    monkeypatch.setattr(
        "sys.argv", ["ingest", "--source", "hyperliquid", "--recorded-tar", str(tar)]
    )
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda *_: pytest.fail("ingested"))
    with pytest.raises(SystemExit) as exit_:
        ingest.main()
    assert exit_.value.code == 6
    err = capsys.readouterr().err
    assert "POSSIBLE TAMPERING" in err and "1m span opening 2026-11-01 00:10" in err
    assert (tmp_path / ARCHIVE / "BLOCKED").exists()
    assert not (tmp_path / ARCHIVE / "candles").exists()


def test_the_official_candles_are_asked_for_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)
    truth = {"1m": raw("1m", range(T0, T0 + 61 * MIN, MIN))}
    tar = tar_of(srv, tmp_path / "pull.tar")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ingest, "official_candles", lambda now: truth)
    monkeypatch.setattr(
        "sys.argv", ["ingest", "--source", "hyperliquid", "--recorded-tar", str(tar)]
    )
    passed: list = []
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda c, a, o, n: passed.append(o) or [])
    with pytest.raises(SystemExit):  # 4: lo grabado es del 2026-11-01
        ingest.main()
    assert passed == [truth]  # la ingesta usa las mismas respuestas, sin volver a pedirlas
    out = capsys.readouterr().out
    assert "1m: 60 closed: checked 45 against 1m; not checkable: 15 too fresh" in out


def test_refuses_a_name_twice_in_the_tar(tmp_path: Path) -> None:
    # Dos miembros con el mismo nombre: el cuadre vería uno y la copia sería la del otro.
    tar = member_tar(tmp_path, "candles/1m/20261101T000100Z.json.gz", candles_gz(o="100.5"))
    with pytest.raises(recorded.Suspicious, match="twice in the tar"):
        recorded.import_tar(tar, tmp_path / "archive")


@pytest.mark.parametrize(
    "name",
    [
        "candles/1m/٢٠٢٦1101T000200Z.json.gz",
        "marks/٢٠٢٦1101T000500.000Z_20261101T005959.999Z.jsonl.gz",
    ],
)
def test_refuses_the_digits_of_other_alphabets(tmp_path: Path, name: str) -> None:
    # Python las lee como la misma hora: serían otro archivo con el `fin` de uno ya fijado.
    data = MARK_GZ if name.startswith("marks/") else candles_gz()
    path = tmp_path / "x.tar"
    with tarfile.open(path, "w", format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(recorded.Suspicious, match="unexpected member"):
        recorded.read_tar(path, pd.Timestamp.now(tz="UTC"))


def gz(rows: list[dict]) -> bytes:
    """Las velas comprimidas como las guarda el grabador: sin hora, siempre los mismos bytes."""
    return gzip.compress(json.dumps(rows).encode(), mtime=0)


@pytest.mark.parametrize(
    "name, rows",
    [
        # Antes de que existiera el grabador (con el suelo real, no el de estos tests).
        ("candles/1m/20261110T235900Z.json.gz", raw("1m", range(T0, T0 + MIN, MIN))),
        # Más velas de las que caben en una respuesta (I1).
        ("candles/1m/20261118T000000Z.json.gz",
         raw("1m", range(T0, T0 + (recorded.MAX_ROWS + 1) * MIN, MIN))),
        # Una vela un intervalo más lejos de su fin de lo que llega una respuesta (I1).
        ("candles/15m/20261112T000000Z.json.gz",
         raw("15m", range(ms_of("2026-11-12") - ms_of(recorded.window(INTERVALS["15m"])) - 15 * MIN,
                          ms_of("2026-11-12"), 15 * MIN))[:1]),
        # Ronda 3: tramos viejos que solo se cuadran contra velas gruesas, con otro camino dentro.
        ("candles/15m/20261112T000000Z.json.gz",
         raw("15m", range(ms_of("2025-10-15 08:00"), ms_of("2025-10-15 12:00"), 15 * MIN))),
        # Un intervalo que ya no se graba: la API ya da su historia.
        ("candles/4h/20261112T000000Z.json.gz",
         raw("4h", range(ms_of("2026-11-01"), ms_of("2026-11-02"), 240 * MIN))),
    ],
    ids=["before the recorder", "too many", "too far back", "deep 15m", "4h"],
)  # fmt: skip
def test_refuses_what_no_response_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, rows: list[dict]
) -> None:
    monkeypatch.undo()  # el suelo real
    now = pd.Timestamp("2026-11-20", tz="UTC")
    tar = member_tar(tmp_path, name, gz(rows))
    with pytest.raises(recorded.Suspicious):
        recorded.read_tar(tar, now)


def test_takes_a_whole_window_up_to_its_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    end = pd.Timestamp("2026-11-12", tz="UTC")
    end_ms = int(end.timestamp() * 1000)
    reach = ms_of(recorded.window(INTERVALS["1m"]))
    rows = {
        "1m": raw("1m", range(end_ms - reach, end_ms, MIN)),  # la ventana entera
        "5m": raw("5m", range(end_ms - 5046 * 5 * MIN, end_ms, 5 * MIN)),  # lo medido
        "15m": raw("15m", range(end_ms - 5016 * 15 * MIN, end_ms, 15 * MIN)),
    }
    path = tmp_path / "window.tar"
    with tarfile.open(path, "w") as tar:
        for interval, candles in rows.items():
            data = gz(candles)
            info = tarfile.TarInfo(f"candles/{interval}/{end:%Y%m%dT%H%M%SZ}.json.gz")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    pull = recorded.read_tar(path, end)
    assert {i: len(v) for i, v in pull.candles.items()} == {"1m": 5480, "5m": 5046, "15m": 5016}


def test_a_pc_clock_behind_is_innocent_but_a_future_end_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # M1: con el reloj del PC 11 min atrasado, un `fin` honrado parecería futuro. Antes de mirar
    # el tar se compara con la hora de la API: es un fallo inocente, no un incidente.
    true_now = pd.Timestamp.now(tz="UTC")
    end = (true_now - pd.Timedelta("1min")).floor("min")
    end_ms = int(end.timestamp() * 1000)
    name = f"candles/1m/{end:%Y%m%dT%H%M%SZ}.json.gz"
    tar = member_tar(tmp_path, name, gz(raw("1m", range(end_ms - MIN, end_ms + 1, MIN))))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["ingest", "--source", "hyperliquid", "--recorded-tar", str(tar)]
    )
    monkeypatch.setattr(hyperliquid, "raw_candles", lambda interval, now: [])
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda *_: pytest.fail("ingested"))
    behind = true_now - pd.Timedelta("11min")
    monkeypatch.setattr(pd.Timestamp, "now", lambda tz=None: behind)
    monkeypatch.setattr(hyperliquid, "api_time", lambda: true_now)
    with pytest.raises(SystemExit) as exit_:
        ingest.main()
    assert exit_.value.code == 5
    assert "this PC's clock is -660 s off the API's" in capsys.readouterr().err
    assert not (tmp_path / ARCHIVE / "BLOCKED").exists()
    # Con el reloj del PC igual de atrasado que la API, ese `fin` sí es futuro: un incidente.
    monkeypatch.setattr(hyperliquid, "api_time", lambda: behind)
    with pytest.raises(SystemExit) as exit_:
        ingest.main()
    assert exit_.value.code == 6
    assert "ends in the future" in capsys.readouterr().err


def test_what_cannot_be_verified_is_never_used(tmp_path: Path) -> None:
    # B2-e (y la forma c de B2): sin un minuto de cada 5, ningún tramo oficial se puede cuadrar.
    # No es un incidente (un hueco del servidor es inocente), pero nada de eso entra.
    archive = tmp_path / "archive"
    end = pd.Timestamp(T0 + 300 * MIN, unit="ms", tz="UTC")
    holes = [c for c in raw("1m", range(T0, T0 + 240 * MIN, MIN)) if c["t"] // MIN % 5 != 4]
    tar = member_tar(tmp_path, f"candles/1m/{end:%Y%m%dT%H%M%SZ}.json.gz", gz(holes))
    truth = {"5m": raw("5m", range(T0, T0 + 240 * MIN, 5 * MIN))}  # la 1m ya no la tiene
    pull(tar, archive, end + pd.Timedelta("1h"), truth)
    assert recorded.candles(archive, ONE_M, ledger.verified(archive)).empty


def test_an_outage_longer_than_the_api_window_is_not_an_incident(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # TM-1: el grabador de verdad graba hasta el minuto 100 y el servidor se apaga
    # más que la ventana de la API. Al volver pide desde su última vela con el solape, pero la
    # API ya solo tiene sus 5000 últimas de cada intervalo: lo recién cerrado al grabar el primer
    # archivo (85 a 99) no lo tiene nadie. El pull se acepta, lo dice, y eso no se usa.
    srv = tmp_path / "server"
    srv.mkdir()
    back = 5200  # el minuto en que vuelve

    def api(payload: dict) -> bytes:
        req = payload["req"]
        interval = req["interval"]
        step = hl_recorder.INTERVALS[interval] * MIN
        last = req["endTime"] // step * step  # la abierta en `endTime`
        first = max(req["startTime"], T0, last - (recorded.API_ROWS - 1) * step) // step * step
        return json.dumps(raw(interval, range(first, last + 1, step))).encode()

    for minutes in (100, back):
        assert hl_recorder.record(srv, (T0 + minutes * MIN) // 1000, api) == 0
    after = file_at(back)
    assert json.loads(gzip.decompress((srv / after).read_bytes()))[0]["t"] == T0 + 201 * MIN
    archive = tmp_path / "archive"
    now = pd.Timestamp(T0 + (back + 60) * MIN, unit="ms", tz="UTC")
    pull(
        tar_of(srv, tmp_path / "pull.tar"),
        archive,
        now,
        {"1m": raw("1m", range(T0, now_ms(now), MIN))},
    )
    line = (
        "15 just closed when recorded and never recorded again: 15 from 2026-11-01 01:25 to "
        "2026-11-01 01:39 UTC, gone from the API's window when the server recorded again (an "
        f"outage: {after} starts at 2026-11-01 03:21 UTC)"
    )
    assert line in capsys.readouterr().out
    used = set(recorded.candles(archive, ONE_M, ledger.verified(archive)).index)
    lost = pd.date_range(pd.Timestamp(T0 + 85 * MIN, unit="ms", tz="UTC"), periods=15, freq="1min")
    assert not used & set(lost)
    assert pd.Timestamp(T0 + 84 * MIN, unit="ms", tz="UTC") in used
    # El siguiente pull, ya con lo cuadrado fijado, también se acepta y lo vuelve a decir igual.
    later = now + pd.Timedelta("1h")
    pull(
        tar_of(srv, tmp_path / "again.tar"),
        archive,
        later,
        {"1m": raw("1m", range(T0, now_ms(later), MIN))},
    )
    assert line in capsys.readouterr().out


def test_ignoring_the_file_that_recorded_the_fresh_ones_again_does_not_block_forever(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # I1 (revisor de TM-1): B es el único archivo que regraba lo recién cerrado de A. Hyperliquid
    # corrigió una vela de B antes del cuadre y se ignora B. Cuando el servidor graba C, lo de A ya
    # no está en el más nuevo: antes era un incidente que no se podía ignorar, en cada pull.
    srv = tmp_path / "server"
    srv.mkdir()
    archive = tmp_path / "archive"
    server(srv, 300)
    server(srv, 540)
    b = file_at(540)

    def truth(until: int) -> dict[str, list[dict]]:
        rows = raw("1m", range(T0, T0 + until * MIN, MIN))
        rows[400]["v"] = "2.5"  # corregida por Hyperliquid antes del primer cuadre
        return {"1m": rows}

    def at(minutes: int) -> pd.Timestamp:
        return pd.Timestamp(T0 + minutes * MIN, unit="ms", tz="UTC")

    with pytest.raises(SystemExit) as exit_:
        pull(tar_of(srv, tmp_path / "1.tar"), archive, at(560), truth(560))
    assert exit_.value.code == 6 and b in capsys.readouterr().err
    assert quarantine.unblock(archive, at(561), answers("IGNORE", "HL fixed 06:40"), [b])
    pull(tar_of(srv, tmp_path / "1.tar"), archive, at(562), truth(562))
    server(srv, 780)
    tar = tar_of(srv, tmp_path / "2.tar")
    pull(tar, archive, at(800), truth(800))
    out = capsys.readouterr().out
    assert f"which only {b} would have recorded again, and it was ignored" in out
    # Del ignorado, el cuadre solo sabe su `fin`: ni sus velas ni dónde empiezan.
    read = recorded.read_tar(tar, at(800), ledger.ignored(archive))
    assert read.starts["1m"][now_ms(at(540))] is None
    assert read.starts["1m"][now_ms(at(780))] == T0 + 480 * MIN


def test_the_pc_allows_for_the_recorders_slowest_request_and_no_more() -> None:
    # Lo que la ventana de la API puede correrse tras el `fin` (`crosscheck.REQUEST_DELAY`): lo
    # que systemd deja durar una ejecución y el reloj desviado. Ni más: un margen mayor vaciaría
    # la condición de ventana entera.
    unit = (Path(hl_recorder.__file__).parent / "hl-recorder.service").read_text()
    (timeout,) = re.findall(r"^TimeoutStartSec=(\S+)$", unit, re.MULTILINE)
    skew = pd.Timedelta(seconds=hl_recorder.MAX_CLOCK_SKEW_S)
    assert crosscheck.REQUEST_DELAY == pd.Timedelta(timeout) + skew


def test_the_recorders_overlap_records_the_fresh_ones_again() -> None:
    # En lo que se basa "solo en el más nuevo": el solape vuelve a pedir lo cerrado hace SETTLE.
    for minutes in hl_recorder.INTERVALS.values():
        step = pd.Timedelta(minutes=minutes)
        assert hl_recorder.OVERLAP_CANDLES * step >= crosscheck.SETTLE + step


def test_each_pull_records_what_changed_and_what_was_verified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)
    archive = tmp_path / "archive"
    now = pd.Timestamp(T0 + 120 * MIN, unit="ms", tz="UTC")
    truth = {"1m": raw("1m", range(T0, now_ms(now), MIN))}
    pull(tar_of(srv, tmp_path / "a.tar"), archive, now, truth)
    (first,) = ledger.read(archive / ledger.PULLS_LOG)
    assert first["event"] == "accepted" and first["members"] == len(first["added"]) == 3
    for name, size, sha in first["added"]:
        data = (srv / name).read_bytes()
        assert (size, sha) == (len(data), hashlib.sha256(data).hexdigest())
    (one_m,) = first["verified"]
    assert first["verified"][one_m] == [[T0, T0 + 44 * MIN]]  # el último cuarto de hora, fresco
    # El siguiente solo anota lo nuevo: el archivo nuevo, y lo que se cuadra por primera vez.
    server(srv, 90)
    pull(tar_of(srv, tmp_path / "b.tar"), archive, now, truth)
    second = ledger.read(archive / ledger.PULLS_LOG)[1]
    assert len(second["added"]) == 3 and second["removed"] == []
    assert all(not name.endswith("T010000Z.json.gz") for name in second["verified"])
    assert ledger.verified(archive)[one_m] == {T0 + m * MIN for m in range(45)}
    # M2: un archivo que el pull anterior traía y este no. Inocente tras un uninstall --purge.
    capsys.readouterr()
    (srv / one_m).unlink()
    pull(tar_of(srv, tmp_path / "c.tar"), archive, now, truth)
    assert ledger.read(archive / ledger.PULLS_LOG)[2]["removed"] == [one_m]
    assert f"the server no longer has 1 files the last pull brought, e.g. {one_m}" in (
        capsys.readouterr().err
    )
    assert (archive / one_m).exists()  # el PC guarda su copia


def test_pulls_keeps_incidents_the_last_accepted_and_the_last_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    archive = tmp_path / "archive"
    tars: list[Path] = []
    for k in range(12):
        server(srv, 60 + k)
        tars.append(tar_of(srv, tmp_path / f"{k}.tar"))
        pull(tars[-1], archive, pd.Timestamp(T0 + (120 + k) * MIN, unit="ms", tz="UTC"), {})
    # Los aceptados solo se podan al acabar un pull limpio: ni un incompleto ni un incidente
    # los tocan, aunque ya sobren.
    monkeypatch.setattr(quarantine, "KEEP_ACCEPTED", 1)
    err = ""
    for k in range(4):  # cortados, cada uno de un tamaño
        cut = tmp_path / f"cut{k}.tar"
        cut.write_bytes(tars[k].read_bytes()[: 2048 + 100 * k])
        with pytest.raises(SystemExit) as exit_:
            pull(cut, archive, pd.Timestamp(T0 + (140 + k) * MIN, unit="ms", tz="UTC"), {})
        assert exit_.value.code == 5
        err = capsys.readouterr().err
        assert ("incomplete pulls in a row" in err) == (k + 1 >= quarantine.INCOMPLETE_STREAK)
    assert "4 incomplete pulls in a row" in err
    with pytest.raises(SystemExit) as exit_:
        pull(
            suspicious_tar(tmp_path), archive, pd.Timestamp(T0 + 150 * MIN, unit="ms", tz="UTC"), {}
        )
    assert exit_.value.code == 6
    kept = sorted(p.name for p in (archive / "pulls").iterdir())
    events = {r["tar"]: r["event"] for r in ledger.read(archive / ledger.PULLS_LOG)}
    assert [events[name] for name in kept].count("accepted") == 10
    assert [events[name] for name in kept].count("incomplete") == 1
    assert [events[name] for name in kept].count("incident") == 1
    sha = hashlib.sha256((tmp_path / "cut3.tar").read_bytes()).hexdigest()
    assert any(name.endswith(f"{sha}.tar") for name in kept)  # el último incompleto
    sha = hashlib.sha256(tars[0].read_bytes()).hexdigest()
    assert not any(name.endswith(f"{sha}.tar") for name in kept)  # el aceptado más viejo, no
    assert len(ledger.read(archive / ledger.PULLS_LOG)) == 12 + 4 + 1  # el registro, entero


def test_a_pull_identical_to_an_old_one_keeps_its_tar(tmp_path: Path) -> None:
    # Un tar idéntico a uno anterior es el mismo archivo, con su hora vieja en el nombre: cuenta
    # su último pull, no esa hora, así que el del pull en curso no se poda.
    srv = tmp_path / "server"
    srv.mkdir()
    archive = tmp_path / "archive"
    at = iter(pd.Timestamp(T0 + m * MIN, unit="ms", tz="UTC") for m in range(100, 200))
    server(srv, 60)
    first = tar_of(srv, tmp_path / "first.tar")
    pull(first, archive, next(at), {})
    others: list[Path] = []
    for k in range(quarantine.KEEP_ACCEPTED - 1):
        server(srv, 61 + k)
        others.append(tar_of(srv, tmp_path / f"{k}.tar"))
        pull(others[-1], archive, next(at), {})
    pull(first, archive, next(at), {})  # el mismo tar otra vez: pasa a ser el más reciente
    server(srv, 90)
    pull(tar_of(srv, tmp_path / "last.tar"), archive, next(at), {})
    names = {p.name.split("-")[1] for p in (archive / "pulls").iterdir()}
    sha = lambda tar: hashlib.sha256(tar.read_bytes()).hexdigest() + ".tar"  # noqa: E731
    assert sha(first) in names and sha(others[0]) not in names
    assert len(names) == quarantine.KEEP_ACCEPTED


def test_only_what_the_check_needs_is_kept_of_each_candle(tmp_path: Path) -> None:
    # Ronda 3, punto 2: una clave desconocida no se rechaza (Hyperliquid podría añadir una), pero
    # no se guarda: con una de 8 MB por vela, la memoria crecía sin tope.
    rows = raw("1m", range(T0, T0 + MIN, MIN))
    rows[0]["pad"] = "x" * 1000
    tar = member_tar(tmp_path, OTHER_FILE, gz(rows))
    pull = recorded.read_tar(tar, pd.Timestamp(T0 + 10 * MIN, unit="ms", tz="UTC"))
    assert pull.candles["1m"][T0] == (
        recorded.Candle("100.0", "102.0", "99.0", "101.0", "1.5", 7),
        T0 + 2 * MIN,
    )


def test_the_accepted_pulls_before_an_incident_stay(tmp_path: Path) -> None:
    # Ronda 3, punto 3: tras desbloquear, los pulls limpios no podan los aceptados de antes del
    # incidente: son los que dicen cuándo empezó.
    srv = tmp_path / "server"
    srv.mkdir()
    archive = tmp_path / "archive"
    at = iter(pd.Timestamp(T0 + m * MIN, unit="ms", tz="UTC") for m in range(100, 200))
    shas: list[str] = []
    for k in range(12):
        server(srv, 60 + k)
        tar = tar_of(srv, tmp_path / f"a{k}.tar")
        shas.append(hashlib.sha256(tar.read_bytes()).hexdigest())
        pull(tar, archive, next(at), {})
    with pytest.raises(SystemExit):
        pull(suspicious_tar(tmp_path), archive, next(at), {})
    (archive / "BLOCKED").unlink()  # --unblock
    for k in range(12):
        server(srv, 80 + k)
        pull(tar_of(srv, tmp_path / f"b{k}.tar"), archive, next(at), {})
    kept = {p.name.split("-")[1].removesuffix(".tar") for p in (archive / "pulls").iterdir()}
    assert set(shas[2:]) <= kept and shas[1] not in kept
    assert len(kept) == 2 * quarantine.KEEP_ACCEPTED + 1


def test_a_tar_kept_but_never_recorded_is_pruned_as_incomplete(tmp_path: Path) -> None:
    # Ronda 3, punto 6: un corte entre guardar la evidencia y anotarla no la deja para siempre.
    archive = tmp_path / "archive"
    orphan = quarantine.store_pull(
        good_tar(tmp_path), archive, pd.Timestamp("2026-11-01", tz="UTC")
    )
    cut = tmp_path / "cut.tar"
    cut.write_bytes(b"x" * 100)
    with pytest.raises(SystemExit):
        pull(cut, archive, pd.Timestamp("2026-11-02", tz="UTC"), {})
    assert not orphan.exists()
    assert len(list((archive / "pulls").iterdir())) == 1


def test_a_record_cut_while_writing_does_not_break_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Ronda 3, punto 4: un corte a mitad de una línea no se pega a la siguiente ni la tumba.
    log = tmp_path / "pulls.jsonl"
    ledger.append(log, {"event": "accepted", "n": 1})
    with open(log, "a") as f:
        f.write('{"event": "acc')  # el corte
    ledger.append(log, {"event": "incident", "n": 2})
    assert ledger.read(log) == [{"event": "accepted", "n": 1}, {"event": "incident", "n": 2}]
    assert "skipped 1 unreadable lines" in capsys.readouterr().err
    ledger.read(log)
    assert capsys.readouterr().err == ""  # una vez por proceso


@pytest.mark.parametrize(
    "answer", [json.JSONDecodeError("Expecting value", "<html>", 0), {"error": "busy"}, [{"t": 1}]]
)
def test_a_bad_official_answer_is_innocent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: object
) -> None:
    # Ronda 3, punto 5: un JSON roto o un error de la API es un fallo inocente (5), no un traceback.
    def raw_candles(interval: object, now: object) -> object:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(hyperliquid, "raw_candles", raw_candles)
    monkeypatch.setattr(hyperliquid, "api_time", lambda: pd.Timestamp.now(tz="UTC"))
    with pytest.raises(recorded.Incomplete):
        ingest.official_candles(pd.Timestamp.now(tz="UTC"))


def test_without_the_apis_date_the_clock_is_not_checked_and_it_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(hyperliquid, "raw_candles", lambda interval, now: [])
    monkeypatch.setattr(hyperliquid, "api_time", lambda: None)
    assert ingest.official_candles(pd.Timestamp.now(tz="UTC")) == {
        name: [] for name in crosscheck.OFFICIAL
    }
    assert "the API sent no Date" in capsys.readouterr().err


def test_the_first_verified_version_wins(tmp_path: Path) -> None:
    # Una versión posterior de una vela ya cuadrada (quizá solo contra un tramo grueso) no
    # desplaza a la primera, que es la que rellenó el catálogo; si la primera se revoca, tampoco:
    # esas velas se pierden (as1).
    log = tmp_path / ledger.PULLS_LOG
    first, later = "candles/1m/20261101T010000Z.json.gz", "candles/1m/20261102T000000Z.json.gz"
    for name, opens in ((first, [T0, T0 + 9 * MIN]), (later, [T0 + 5 * MIN, T0 + 19 * MIN])):
        ledger.append(log, {"event": "accepted", "added": [], "removed": [],
                            "verified": {name: [opens]}})  # fmt: skip
    assert ledger.first_verified(tmp_path) == {
        first: {T0 + m * MIN for m in range(10)},
        later: {T0 + m * MIN for m in range(10, 20)},
    }
    assert ledger.verified(tmp_path)[later] == {T0 + m * MIN for m in range(5, 20)}
    ledger.append(log, {"event": "revoked", "files": [first]})
    assert ledger.first_verified(tmp_path) == {later: {T0 + m * MIN for m in range(10, 20)}}


def test_a_tar_not_named_like_the_evidence_is_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Una copia a mano en pulls/ no tumba la poda (ni, con ella, cada pull siguiente).
    archive = tmp_path / "archive"
    (archive / "pulls").mkdir(parents=True)
    impossible = f"20261399T000000Z-{'0' * 64}.tar"
    for name in ("copy-of-the-incident.tar", impossible):
        (archive / "pulls" / name).write_bytes(b"x")
    assert quarantine.prune(archive) == []
    assert len(list((archive / "pulls").iterdir())) == 2
    assert capsys.readouterr().err.count("is not named like the evidence; left alone") == 2


def pinned_archive(tmp_path: Path) -> tuple[Path, Path, pd.Timestamp, dict[str, list[dict]]]:
    """Un pull aceptado que fija los minutos 0 a 44, y la 1m oficial con la del minuto 5 cambiada.

    :returns: el servidor, el archivo del PC, la hora del pull siguiente y esas velas oficiales.
    """
    srv = tmp_path / "server"
    srv.mkdir(parents=True)
    server(srv, 60)
    archive = tmp_path / "archive"
    now = pd.Timestamp(T0 + 120 * MIN, unit="ms", tz="UTC")
    truth = {"1m": raw("1m", range(T0, now_ms(now), MIN))}
    pull(tar_of(srv, tmp_path / "a.tar"), archive, now, truth)
    changed = raw("1m", range(T0, now_ms(now), MIN))
    changed[5]["v"] = "2.5"  # Hyperliquid corrige el volumen de una vela ya cuadrada
    return srv, archive, now + pd.Timedelta("4h"), {"1m": changed}


def test_a_candle_hyperliquid_changed_after_it_was_pinned_is_a_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # aj3: el mismo archivo, sin cambiar, ya no cuadra con la oficial: no es un incidente.
    srv, archive, later, changed = pinned_archive(tmp_path)
    before = ledger.first_verified(archive)
    capsys.readouterr()
    note = "NOTE: the official 1m candle opening 2026-11-01 00:05 UTC no longer adds up"
    for k in range(2):  # y vuelve a salir en cada pull, sin bloquear
        pull(tar_of(srv, tmp_path / f"b{k}.tar"), archive, later, changed)
        err = capsys.readouterr().err
        assert note in err
        assert "V2.5 n7, but the server's 1m candles for it" in err and "add up to" in err
    assert quarantine.blocked(archive) is None
    assert [r["event"] for r in ledger.read(archive / ledger.PULLS_LOG)] == ["accepted"] * 3
    assert ledger.first_verified(archive) == before
    df = recorded.candles(archive, ONE_M, before)
    assert df.loc[pd.Timestamp(T0 + 6 * MIN, unit="ms", tz="UTC"), "volume"] == 1.5  # la fijada


def test_a_changed_candle_that_is_not_pinned_as_it_was_is_still_an_incident(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Lo que no viene tal como se fijó se cuadra como siempre, y si no cuadra, es un incidente.
    def incident(tar: Path, archive: Path, later: pd.Timestamp, truth: dict) -> str:
        with pytest.raises(SystemExit) as exit_:
            pull(tar, archive, later, truth)
        assert exit_.value.code == 6 and quarantine.blocked(archive)
        return capsys.readouterr().err

    # Un archivo nuevo con la vela de antes: un grabador honrado habría grabado la de ahora.
    srv, archive, later, changed = pinned_archive(tmp_path / "new")
    server(srv, 90)  # su solape vuelve a grabar el minuto 5
    err = incident(tar_of(srv, tmp_path / "new.tar"), archive, later, changed)
    assert "1m candles for the 1m span opening 2026-11-01 00:05" in err
    # El nombre de un archivo fijado con otro contenido, aunque cuadre con la oficial de ahora.
    srv, archive, later, changed = pinned_archive(tmp_path / "reused")
    (one,) = (srv / "candles" / "1m").iterdir()
    rows = json.loads(gzip.decompress(one.read_bytes()))
    rows[5]["v"] = "2.5"
    one.write_bytes(gz(rows))
    err = incident(tar_of(srv, tmp_path / "reused.tar"), archive, later, changed)
    assert "differs from the copy brought before" in err
    # Un archivo fijado y revocado ya no está fijado.
    srv, archive, later, changed = pinned_archive(tmp_path / "revoked")
    (name,) = ledger.verified(archive)
    ledger.record_revoked(archive, later, later, {name})
    err = incident(tar_of(srv, tmp_path / "revoked.tar"), archive, later, changed)
    assert "1m candles for the 1m span opening 2026-11-01 00:05" in err


def files_tar(tar_path: Path, files: dict[str, list[dict]]) -> Path:
    """Un tar con esos archivos grabados (nombre: sus velas)."""
    with tarfile.open(tar_path, "w") as tar:
        for name, rows in files.items():
            data = gz(rows)
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return tar_path


def file_at(minutes: int) -> str:
    """El nombre del archivo de 1m grabado `minutes` minutos después de T0."""
    return ledger.file_name("1m", T0 + minutes * MIN)


CORRECTED = pd.Timestamp(T0 + 120 * MIN, unit="ms", tz="UTC")  # cuando se trae lo corregido


def corrected_truth() -> dict[str, list[dict]]:
    """La 1m oficial con la vela del minuto 50 corregida por Hyperliquid antes del primer cuadre."""
    truth = raw("1m", range(T0, now_ms(CORRECTED), MIN))
    truth[50]["v"] = "2.5"
    return {"1m": truth}


def incident(tar: Path, archive: Path, capsys: pytest.CaptureFixture[str]) -> str:
    """Trae `tar` con la 1m corregida, que tiene que acabar en incidente; devuelve el aviso."""
    with pytest.raises(SystemExit) as exit_:
        pull(tar, archive, CORRECTED, corrected_truth())
    assert exit_.value.code == 6 and quarantine.blocked(archive)
    return capsys.readouterr().err


def answers(*texts: str) -> Callable[[str], str]:
    """Las respuestas de una persona a las preguntas, en orden."""
    it = iter(texts)
    return lambda question: next(it)


def test_a_file_hyperliquid_corrected_before_its_check_can_be_ignored_and_only_that(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # aj1: la vela del minuto 50 se corrigió después de grabarla y antes de cuadrarla. Ignorar su
    # archivo (por nombre y sha256) lo saca del cuadre y de la ingesta, y nada más.
    archive = tmp_path / "archive"
    late = file_at(80)
    tar = files_tar(tmp_path / "a.tar", {late: raw("1m", range(T0, T0 + 81 * MIN, MIN))})
    err = incident(tar, archive, capsys)
    assert "1m candles for the 1m span opening 2026-11-01 00:50" in err and late in err
    (record,) = [r for r in ledger.read(archive / ledger.PULLS_LOG) if r["event"] == "incident"]
    assert record["files"] == {late: [[T0 + 50 * MIN, T0 + 50 * MIN]]}
    # Hace falta la palabra y una nota; enseña la vela que no cuadraba.
    now = CORRECTED + pd.Timedelta("1h")
    assert not quarantine.unblock(archive, now, answers("UNBLOCK"), [late])
    assert not quarantine.unblock(archive, now, answers("IGNORE", ""), [late])
    assert ledger.ignored(archive) == set()
    capsys.readouterr()
    path = str(archive / late)  # vale la ruta entera, como la da el aviso
    assert quarantine.unblock(archive, now, answers("IGNORE", "HL fixed 00:50 later"), [path])
    out = capsys.readouterr().out
    assert "2026-11-01 00:50 UTC  100.0/102.0/99.0/101.0 V1.5 n7" in out
    sha = hashlib.sha256(gz(raw("1m", range(T0, T0 + 81 * MIN, MIN)))).hexdigest()
    assert ledger.ignored(archive) == {(late, sha)}
    assert quarantine.blocked(archive) is None
    log = (archive / "incidents.log").read_text()
    assert "IGNORED by" in log and late in log and sha in log and "HL fixed 00:50 later" in log
    # El mismo tar entra, sin ese archivo: ni se copia ni se cuadra nada de él.
    pull(tar, archive, now, corrected_truth())
    assert "1 files left out, ignored when unblocking" in capsys.readouterr().out
    assert not (archive / late).exists() and ledger.verified(archive) == {}
    # El mismo nombre con otro contenido, aunque cuadre con la oficial de ahora, es un incidente.
    rows = raw("1m", range(T0, T0 + 81 * MIN, MIN))
    rows[50]["v"] = "2.5"
    other = files_tar(tmp_path / "b.tar", {late: rows})
    with pytest.raises(SystemExit) as exit_:
        pull(other, archive, now, corrected_truth())
    assert exit_.value.code == 6
    assert "was ignored when unblocking, and now it has another content" in capsys.readouterr().err


def test_ignoring_a_file_never_lets_in_what_it_was_covering(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Bajo el archivo ignorado, uno más viejo con una vela falsa que el cuadre nunca miró (el
    # nuevo la tapaba). Al ignorar el nuevo, la vieja queda a la vista, se cuadra y no pasa.
    archive = tmp_path / "archive"
    old, late = file_at(30), file_at(80)
    fake = raw("1m", range(T0, T0 + 31 * MIN, MIN))
    fake[10]["o"] = "100.5"
    files = {old: fake, late: raw("1m", range(T0, T0 + 81 * MIN, MIN))}
    tar = files_tar(tmp_path / "a.tar", files)
    assert late in incident(tar, archive, capsys)
    now = CORRECTED + pd.Timedelta("1h")
    assert quarantine.unblock(archive, now, answers("IGNORE", "HL fixed 00:50"), [late])
    capsys.readouterr()
    err = incident(tar, archive, capsys)
    assert "1m span opening 2026-11-01 00:10" in err and f"(from {old})" in err
    assert not (archive / "candles").exists() and ledger.verified(archive) == {}


def test_only_the_files_of_a_span_that_did_not_add_up_can_be_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = tmp_path / "archive"
    late = file_at(80)
    tar = files_tar(tmp_path / "a.tar", {late: raw("1m", range(T0, T0 + 81 * MIN, MIN))})
    incident(tar, archive, capsys)
    now = CORRECTED + pd.Timedelta("1h")
    for path in (file_at(90), "candles/1m/whatever.json.gz"):  # otro archivo, o ninguno
        assert not quarantine.unblock(archive, now, answers("IGNORE", "x"), [path])
        assert "not one of the files whose candles did not add up" in capsys.readouterr().out
    # Si el PC ya tiene otro contenido con ese nombre, no fue Hyperliquid.
    recorded.save(gz(raw("1m", range(T0, T0 + MIN, MIN))), archive / late)
    assert not quarantine.unblock(archive, now, answers("IGNORE", "x"), [late])
    assert "this PC already has another content under that name" in capsys.readouterr().out
    # Un incidente que no es un tramo sin cuadrar no deja ignorar nada.
    other = tmp_path / "other"
    with pytest.raises(SystemExit):
        pull(suspicious_tar(tmp_path), other, CORRECTED, {})
    assert not quarantine.unblock(other, now, answers("IGNORE", "x"), [late])
    assert "there is nothing to ignore" in capsys.readouterr().out
    assert quarantine.blocked(archive) and quarantine.blocked(other)
    assert ledger.ignored(archive) == ledger.ignored(other) == set()


def test_ignoring_a_file_takes_out_what_it_filled_in_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, archive, pulled = filled(tmp_path, monkeypatch)
    ingest.ingest_hyperliquid(catalog, archive)
    one_m = str(bar_type(INST, ONE_M))
    before = ledger.first_verified(archive)
    (source,) = before  # el archivo más nuevo, del que salen todos los rellenos
    evidence = next((archive / "pulls").iterdir())
    later = pulled + pd.Timedelta("1h")
    # Un incidente en el que no cuadró un tramo de ese archivo, con una vela aún sin fijar (I1).
    ledger.record_failed(archive, later, evidence, "incident", "1m span", {source: [T0 + 70 * MIN]})
    quarantine.block(archive, "1m span", evidence, later)
    with pytest.raises(ValueError, match="needs the catalog"):
        quarantine.unblock(archive, later, answers("IGNORE", "x"), [source])
    assert ledger.ignored(archive) == set()  # sin el catálogo, no se anota nada
    assert quarantine.unblock(archive, later, answers("IGNORE", "x"), [source], catalog)
    bars = catalog.bars(bar_types=[one_m])
    assert [b.ts_event for b in bars] == [(T0 + m * MIN) * 1_000_000 for m in [10, *range(51, 121)]]
    after = ledger.first_verified(archive)
    assert all(after[name] <= opens for name, opens in before.items() if name in after)
    assert source not in after
    ingest.ingest_hyperliquid(catalog, archive)  # y la ingesta no lo vuelve a usar
    assert len(catalog.bars(bar_types=[one_m])) == 71


def five_minutes(rows: list[dict]) -> list[dict]:
    """Las velas de 5m oficiales que dan, agregadas, las de 1m `rows` (tramos enteros)."""
    found = []
    for k in range(0, len(rows) - len(rows) % 5, 5):
        span = rows[k : k + 5]
        found.append({
            "t": span[0]["t"], "T": span[0]["t"] + 5 * MIN - 1, "s": "BTC", "i": "5m",
            "o": span[0]["o"], "c": span[-1]["c"],
            "h": str(max(float(c["h"]) for c in span)), "l": str(min(float(c["l"]) for c in span)),
            "v": str(sum(float(c["v"]) for c in span)), "n": sum(c["n"] for c in span),
        })  # fmt: skip
    return found


def test_ignoring_the_first_file_to_check_a_candle_never_lets_in_a_later_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # B1 (revisor-grabador-2): Z cuadra vela a vela los minutos 5 a 14. Más tarde, ya fuera de
    # la ventana de 1m, Y los trae con otro camino (el volumen de dos velas cambiado) que cuadra
    # contra 5m. Un incidente que nombra Z lleva a ignorarlo: esos minutos se pierden, no pasan a Y.
    archive = tmp_path / "archive"
    honest = raw("1m", range(T0, T0 + 41 * MIN, MIN))
    fake_u = dict(honest[4], v="2.5")  # la vela que no cuadrará, sola en su tramo de 5m
    z, y, v = file_at(30), file_at(40), file_at(20)
    path = [dict(c) for c in honest[5:41]]
    path[1]["v"], path[2]["v"] = "1.0", "2.0"  # minutos 6 y 7: el tramo de 5m da lo mismo
    truth = {"1m": honest[5:], "5m": five_minutes(honest)}
    at = pd.Timestamp(T0 + 35 * MIN, unit="ms", tz="UTC")
    pull(files_tar(tmp_path / "1.tar", {z: [fake_u, *honest[5:31]]}), archive, at, truth)
    w = {T0 + m * MIN for m in range(5, 15)}
    assert ledger.first_verified(archive)[z] >= w
    later = {"1m": honest[20:], "5m": five_minutes(honest)}
    at += pd.Timedelta("1h")
    pull(files_tar(tmp_path / "2.tar", {z: [fake_u, *honest[5:31]], y: path}), archive, at, later)
    assert ledger.verified(archive)[y] >= w
    tar = files_tar(tmp_path / "3.tar", {v: honest[:4], z: [fake_u, *honest[5:31]], y: path})
    with pytest.raises(SystemExit):
        pull(tar, archive, at + pd.Timedelta("5min"), later)
    assert set(ledger.read(archive / ledger.PULLS_LOG)[-1]["files"]) == {v, z}
    capsys.readouterr()
    assert quarantine.unblock(archive, at + pd.Timedelta("6min"), answers("IGNORE", "x"), [z])
    first = ledger.first_verified(archive)
    assert all(not opens & w for opens in first.values())
    df = recorded.candles(archive, ONE_M, first)
    assert not df.index.isin([pd.Timestamp(t, unit="ms", tz="UTC") for t in w]).any()


def test_a_file_whose_candles_in_the_span_were_pinned_cannot_be_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # I1: un incidente anotado antes de distinguir las velas fijadas puede nombrar su archivo.
    _, archive, later, _ = pinned_archive(tmp_path)
    (name,) = ledger.verified(archive)
    evidence = next((archive / "pulls").iterdir())
    ledger.record_failed(archive, later, evidence, "incident", "1m span", {name: [T0 + 5 * MIN]})
    quarantine.block(archive, "1m span", evidence, later)
    capsys.readouterr()
    assert not quarantine.unblock(archive, later, answers("IGNORE", "x"), [name])
    assert "were checked in an earlier pull with this same content" in capsys.readouterr().out
    assert ledger.ignored(archive) == set() and quarantine.blocked(archive)


def test_a_plain_unblock_takes_out_what_a_cut_ignore_left_filled_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # M3: un corte entre anotar lo ignorado y quitar sus barras deja el archivo ignorado, sus
    # barras en el catálogo y lo grabado bloqueado. Un `--unblock` a secas las quita.
    catalog, archive, pulled = filled(tmp_path, monkeypatch)
    ingest.ingest_hyperliquid(catalog, archive)
    one_m = str(bar_type(INST, ONE_M))
    (source,) = ledger.first_verified(archive)
    size, sha = ledger.members(archive)[source]
    evidence = next((archive / "pulls").iterdir())
    later = pulled + pd.Timedelta("1h")
    quarantine.block(archive, "1m span", evidence, later)
    ledger.record_ignored(archive, later, source, size, sha, evidence.name, "cut")  # y se corta
    assert len(catalog.bars(bar_types=[one_m])) == 120
    with pytest.raises(ValueError, match="needs the catalog"):
        quarantine.unblock(archive, later, answers("UNBLOCK", "x"))
    capsys.readouterr()
    assert quarantine.unblock(archive, later, answers("UNBLOCK", "x"), catalog=catalog)
    assert "also takes out 49 catalog bars still filled in" in capsys.readouterr().out
    assert len(catalog.bars(bar_types=[one_m])) == 71


# --- Las horas del mark: se traen crudas, sin ingerirlas ---------------------------------------


def seal_mark(srv: Path, first_ms: int, lines: int = 3) -> Path:
    """Sella en `srv/marks` una hora del mark como el grabador de verdad, desde `first_ms`."""
    tmp = srv / "marks-tmp" / "hour.jsonl"
    for directory in (tmp.parent, srv / "marks"):
        directory.mkdir(exist_ok=True)
    rows = [{"t": first_ms + 1000 * k, "mark": "100.5", "oracle": "100.4"} for k in range(lines)]
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    sealed = hl_mark_recorder.seal_file(tmp, srv / "marks")
    assert sealed is not None
    return sealed


def tar_with_marks(srv: Path, tar_path: Path, marks: list[Path]) -> Path:
    """Empaqueta como el pull: `candles` entero, `marks/` solo y las horas del mark `marks`."""
    with tarfile.open(tar_path, "w", format=tarfile.GNU_FORMAT) as tar:
        tar.add(srv / "candles", arcname="candles")
        tar.add(srv / "marks", arcname="marks", recursive=False)
        for path in marks:
            tar.add(path, arcname=f"marks/{path.name}")
    return tar_path


def test_marks_come_raw_with_their_sha256_and_are_never_taken_as_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)
    first = seal_mark(srv, T0 + 5 * MIN)
    second = seal_mark(srv, T0 + 65 * MIN)
    archive = tmp_path / "archive"
    now = pd.Timestamp(T0 + 120 * MIN, unit="ms", tz="UTC")
    truth = {"1m": raw("1m", range(T0, now_ms(now), MIN))}
    pull(tar_with_marks(srv, tmp_path / "a.tar", [first, second]), archive, now, truth)
    for path in (first, second):
        assert (archive / "marks" / path.name).read_bytes() == path.read_bytes()
    out = capsys.readouterr().out
    assert "server recordings: 3 new files copied" in out
    assert "server marks: 2 new hour files copied" in out
    assert "2026-11-01 00:05 to 2026-11-01 01:05 UTC" in out
    (record,) = ledger.read(archive / ledger.PULLS_LOG)
    added = {name: (size, sha) for name, size, sha in record["added"]}
    data = second.read_bytes()
    assert added[f"marks/{second.name}"] == (len(data), hashlib.sha256(data).hexdigest())
    # El siguiente pull solo trae la más reciente: la otra no cuenta como quitada.
    third = seal_mark(srv, T0 + 125 * MIN)
    later = now + pd.Timedelta("1h")
    pull(tar_with_marks(srv, tmp_path / "b.tar", [second, third]), archive, later, truth)
    err = capsys.readouterr()
    assert "server marks: 1 new hour files copied" in err.out
    assert "no longer has" not in err.err
    after = ledger.read(archive / ledger.PULLS_LOG)[1]
    assert after["removed"] == [] and [name for name, _, _ in after["added"]] == [
        f"marks/{third.name}"
    ]
    assert f"marks/{first.name}" in ledger.members(archive)
    # Sin horas nuevas, lo dice: el servidor tiene marks/ y lo miró.
    pull(tar_with_marks(srv, tmp_path / "c.tar", [third]), archive, later, truth)
    assert "server marks: 0 new hour files copied" in capsys.readouterr().out
    # Sin marks/ en el tar (el grabador sin instalar), nada del mark.
    pull(tar_of(srv, tmp_path / "d.tar"), archive, later, truth)
    assert "server marks" not in capsys.readouterr().out


def test_a_mark_hour_that_changed_on_the_server_is_an_incident(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)
    hour = seal_mark(srv, T0 + 5 * MIN)
    archive = tmp_path / "archive"
    recorded.import_tar(tar_with_marks(srv, tmp_path / "a.tar", [hour]), archive)
    hour.write_bytes(gzip.compress(b'{"t":1,"mark":"1"}\n'))
    with pytest.raises(recorded.Suspicious, match="files never change"):
        recorded.import_tar(tar_with_marks(srv, tmp_path / "b.tar", [hour]), archive)


MARK_FILE = "marks/20261101T000500.000Z_20261101T005959.999Z.jsonl.gz"
MARK_GZ = gzip.compress(b'{"t":1793491500000,"mark":"100.5"}\n')


@pytest.mark.parametrize(
    "name, data, kind",
    [
        (MARK_FILE, b"", tarfile.SYMTYPE),
        (MARK_FILE, b"", tarfile.CHRTYPE),
        ("marks-tmp/20261101T000500.000Z.123.jsonl", b'{"t":1}\n', tarfile.REGTYPE),
        ("marks/20261101T000500.000Z.jsonl.gz", MARK_GZ, tarfile.REGTYPE),
        ("marks/20261101T000500Z_20261101T005959Z.jsonl.gz", MARK_GZ, tarfile.REGTYPE),
        ("marks/../evil.jsonl.gz", MARK_GZ, tarfile.REGTYPE),
        ("marks/20261399T000500.000Z_20261101T005959.999Z.jsonl.gz", MARK_GZ, tarfile.REGTYPE),
        (MARK_FILE.replace(".jsonl", "-1.jsonl"), MARK_GZ, tarfile.REGTYPE),
        (MARK_FILE, b"not gzip", tarfile.REGTYPE),
        (MARK_FILE, MARK_GZ[:-6], tarfile.REGTYPE),
        (MARK_FILE, MARK_GZ[:12] + b"\xff" * 8 + MARK_GZ[20:], tarfile.REGTYPE),
        (MARK_FILE, gzip.compress(b""), tarfile.REGTYPE),
        (MARK_FILE, gzip.compress(b'{"t":1}\n{"t":'), tarfile.REGTYPE),
        (MARK_FILE, gzip.compress(b"\n" * 2_000_001), tarfile.REGTYPE),
    ],
    ids=["symlink", "device", "the hour in course", "no last", "no ms", "dotdot", "bad date",
         "suffix -1", "not gzip", "cut gzip", "damaged gzip", "empty", "cut line", "gzip bomb"],
)  # fmt: skip
def test_refuses_any_mark_hour_the_recorder_never_seals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, data: bytes, kind: bytes
) -> None:
    monkeypatch.setattr(recorded, "MAX_MARK_BYTES", 2_000_000)
    archive = tmp_path / "archive"
    with pytest.raises(recorded.Suspicious):
        recorded.import_tar(member_tar(tmp_path, name, data, kind), archive)
    assert not archive.exists()


@pytest.mark.parametrize("suffix", ["", "-2", "-13"])
def test_takes_a_mark_hour_whatever_its_times_say(tmp_path: Path, suffix: str) -> None:
    # El grabador del mark sigue grabando con el reloj mal, y sus líneas no van en orden: ni el
    # futuro ni una última anterior a la primera son de un servidor comprometido.
    name = f"marks/20991101T000500.000Z_20261101T005959.999Z{suffix}.jsonl.gz"
    archive = tmp_path / "archive"
    assert recorded.import_tar(member_tar(tmp_path, name, MARK_GZ), archive)[0] == 2
    assert (archive / name).read_bytes() == MARK_GZ


def test_each_pull_says_if_mark_hours_it_brought_are_gone_from_the_pc(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = tmp_path / "server"
    srv.mkdir()
    server(srv, 60)
    hours = [seal_mark(srv, T0 + k * 60 * MIN) for k in range(3)]
    archive = tmp_path / "archive"
    now = pd.Timestamp(T0 + 240 * MIN, unit="ms", tz="UTC")
    truth = {"1m": raw("1m", range(T0, now_ms(now), MIN))}
    pull(tar_with_marks(srv, tmp_path / "a.tar", hours), archive, now, truth)
    assert "mark hours" not in capsys.readouterr().err
    # Una borrada que el servidor aún tiene (y le manda, porque el PC ya no la nombra), otra
    # cortada (el PC la nombra, así que no vuelve) y otra borrada que el servidor ya no tiene.
    (archive / "marks" / hours[0].name).unlink()
    (archive / "marks" / hours[1].name).write_bytes(b"cut")
    (archive / "marks" / hours[2].name).unlink()
    pull(tar_with_marks(srv, tmp_path / "b.tar", [hours[0]]), archive, now, truth)
    err = capsys.readouterr().err
    assert "1 mark hours were missing from this PC and the server sent them again (e.g. " in err
    assert "WARNING: 2 mark hours this PC brought are missing" in err
    assert f"marks/{hours[1].name}: 3 bytes, brought with" in err
    assert (archive / "marks" / hours[0].name).read_bytes() == hours[0].read_bytes()
    # Restauradas de una copia, y una apartada por una revocación, que cuenta como presente.
    (archive / "revoked" / "marks").mkdir(parents=True)
    (archive / "marks" / hours[1].name).unlink()
    (archive / "revoked" / "marks" / hours[1].name).write_bytes(hours[1].read_bytes())
    (archive / "marks" / hours[2].name).write_bytes(hours[2].read_bytes())
    pull(tar_with_marks(srv, tmp_path / "c.tar", []), archive, now, truth)
    assert "mark hours" not in capsys.readouterr().err
