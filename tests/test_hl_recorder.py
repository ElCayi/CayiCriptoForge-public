"""El grabador del servidor (server/hl-recorder) con un HTTP falso: formato, atomicidad, errores."""

import ast
import gzip
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import NoReturn

import pytest

import hl_recorder as rec

NOW_S = 1_794_420_000  # 2026-11-11 18:00:00 UTC
NAME = "20261111T180000Z.json.gz"


def candle(interval: str, t: int) -> dict:
    """Una vela como las da `candleSnapshot`."""
    ms = rec.INTERVALS[interval] * 60_000
    return {"t": t, "T": t + ms - 1, "s": "BTC", "i": interval, "o": "1.0", "c": "2.0",
            "h": "3.0", "l": "0.5", "v": "0.1", "n": 3}  # fmt: skip


class FakeApi:
    """Responde a `candleSnapshot` con dos velas por intervalo y anota cada petición."""

    def __init__(self) -> None:
        self.payloads: list[dict] = []
        self.bodies: dict[str, bytes] = {}

    def __call__(self, payload: dict) -> bytes:
        self.payloads.append(payload)
        req = payload["req"]
        interval, end = req["interval"], req["endTime"]
        ms = rec.INTERVALS[interval] * 60_000
        last = end // ms * ms
        body = json.dumps([candle(interval, last - ms), candle(interval, last)]).encode()
        self.bodies[interval] = body
        return body


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rec, "PAUSE_S", 0)
    monkeypatch.setattr(rec, "RETRY_WAIT_S", 0)


def stored(root: Path, interval: str) -> list[Path]:
    return sorted((root / "candles" / interval).iterdir())


def test_records_every_interval_as_the_api_sent_it(tmp_path: Path) -> None:
    api = FakeApi()
    assert rec.record(tmp_path, NOW_S, api) == 0
    assert [p["req"]["interval"] for p in api.payloads] == list(rec.INTERVALS)
    for p in api.payloads:
        assert p == {
            "type": "candleSnapshot",
            "req": {"coin": "BTC", "interval": p["req"]["interval"], "startTime": 0,
                    "endTime": NOW_S * 1000},
        }  # fmt: skip
    for interval in rec.INTERVALS:
        (path,) = stored(tmp_path, interval)
        assert path.name == NAME
        assert gzip.decompress(path.read_bytes()) == api.bodies[interval]  # byte a byte
        assert path.stat().st_mode & 0o777 == 0o644  # ops tiene que poder leerlo
    assert list((tmp_path / "tmp").iterdir()) == []


def test_next_run_asks_from_the_last_recorded_candle_with_overlap(tmp_path: Path) -> None:
    rec.record(tmp_path, NOW_S, FakeApi())
    api = FakeApi()
    assert rec.record(tmp_path, NOW_S + 4 * 3600, api) == 0
    for p in api.payloads:
        interval = p["req"]["interval"]
        ms = rec.INTERVALS[interval] * 60_000
        last_open = NOW_S * 1000 // ms * ms
        assert p["req"]["startTime"] == last_open - rec.OVERLAP_CANDLES * ms
        assert len(stored(tmp_path, interval)) == 2


def test_never_overwrites(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rec.record(tmp_path, NOW_S, FakeApi())
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.json.gz")}
    assert rec.record(tmp_path, NOW_S, FakeApi()) == 1  # mismo segundo: mismo nombre
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.json.gz")} == before
    assert "never overwritten" in capsys.readouterr().err
    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_crash_before_linking_leaves_nothing_half_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def power_cut(src: Path, dst: Path) -> NoReturn:
        raise OSError("power cut")

    monkeypatch.setattr(rec.os, "link", power_cut)
    assert rec.record(tmp_path, NOW_S, FakeApi()) == 1
    assert list(tmp_path.rglob("*.json.gz")) == []
    assert list((tmp_path / "tmp").iterdir()) == []


def test_leftovers_of_a_killed_run_are_cleared(tmp_path: Path) -> None:
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / f"1m-{NAME}").write_bytes(b"half")
    assert rec.record(tmp_path, NOW_S, FakeApi()) == 0
    assert list((tmp_path / "tmp").iterdir()) == []


def test_an_unreadable_last_file_asks_for_the_whole_window(tmp_path: Path) -> None:
    rec.record(tmp_path, NOW_S, FakeApi())
    (tmp_path / "candles" / "15m" / "29991231T000000Z.json.gz").write_bytes(b"not gzip")
    api = FakeApi()
    rec.record(tmp_path, NOW_S + 3600, api)
    starts = {p["req"]["interval"]: p["req"]["startTime"] for p in api.payloads}
    assert starts["15m"] == 0
    assert starts["1m"] > 0


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(rec.INFO_URL, code, "nope", Message(), None)


def failing_once(error: Exception) -> Callable[[dict], bytes]:
    """Un HTTP falso que falla con `error` la primera vez de cada intervalo y luego responde."""
    api = FakeApi()
    seen: set[str] = set()

    def post(payload: dict) -> bytes:
        interval = payload["req"]["interval"]
        if interval not in seen:
            seen.add(interval)
            raise error
        return api(payload)

    return post


@pytest.mark.parametrize("error", [http_error(429), http_error(502), TimeoutError("timed out")])
def test_transient_errors_are_retried(tmp_path: Path, error: Exception) -> None:
    assert rec.record(tmp_path, NOW_S, failing_once(error)) == 0
    assert len(list(tmp_path.rglob("*.json.gz"))) == len(rec.INTERVALS)


def test_a_failing_interval_does_not_stop_the_others(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeApi()
    calls: list[str] = []

    def post(payload: dict) -> bytes:
        calls.append(payload["req"]["interval"])
        if payload["req"]["interval"] == "5m":
            raise http_error(400)  # una petición mala no se reintenta
        return api(payload)

    assert rec.record(tmp_path, NOW_S, post) == 1
    assert calls.count("5m") == 1
    assert not (tmp_path / "candles" / "5m").exists() or stored(tmp_path, "5m") == []
    assert len(list(tmp_path.rglob("*.json.gz"))) == len(rec.INTERVALS) - 1
    assert "5m: NOT RECORDED: HTTP 400" in capsys.readouterr().err


def test_stops_starting_intervals_after_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = iter(range(0, 10_000, 300))  # cada lectura, 5 minutos más tarde
    monkeypatch.setattr(rec.time, "monotonic", lambda: next(clock))
    api = FakeApi()
    assert rec.record(tmp_path, NOW_S, api) == 1
    # Arranque en 0; los intervalos empiezan en 300, 600 y 900 s: el tercero ya pasa de 720.
    assert [p["req"]["interval"] for p in api.payloads] == ["1m", "5m"]
    assert "15m: NOT RECORDED: out of time" in capsys.readouterr().err


def test_gives_up_after_the_last_attempt(tmp_path: Path) -> None:
    calls: list[dict] = []

    def post(payload: dict) -> NoReturn:
        calls.append(payload)
        raise TimeoutError("timed out")

    assert rec.record(tmp_path, NOW_S, post) == 1
    assert len(calls) == rec.ATTEMPTS * len(rec.INTERVALS)
    assert list(tmp_path.rglob("*.json.gz")) == []


def test_a_last_candle_in_the_future_does_not_push_the_start_past_the_end(tmp_path: Path) -> None:
    future = (NOW_S + 86_400) * 1000
    (tmp_path / "candles" / "15m").mkdir(parents=True)
    gz = gzip.compress(json.dumps([candle("15m", future)]).encode())
    (tmp_path / "candles" / "15m" / "20261111T170000Z.json.gz").write_bytes(gz)
    api = FakeApi()
    assert rec.record(tmp_path, NOW_S, api) == 0
    (req,) = (p["req"] for p in api.payloads if p["req"]["interval"] == "15m")
    assert req["startTime"] == NOW_S * 1000 - rec.OVERLAP_CANDLES * 900_000


@pytest.mark.parametrize(
    "body",
    [
        b"<html>",
        b"[]",
        b'{"error": "x"}',
        json.dumps([{**candle("1m", 0), "s": "ETH"}]).encode(),
        json.dumps([candle("1m", (NOW_S + 60) * 1000)]).encode(),
    ],
    ids=["not json", "empty", "not a list", "other coin", "opens after endTime"],
)
def test_what_is_not_candles_is_not_saved(tmp_path: Path, body: bytes) -> None:
    assert rec.record(tmp_path, NOW_S, lambda payload: body) == 1
    assert list(tmp_path.rglob("*.json.gz")) == []


def test_does_not_write_on_an_almost_full_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = rec.shutil.disk_usage(tmp_path)
    monkeypatch.setattr(rec.shutil, "disk_usage", lambda p: usage._replace(free=1000))
    assert rec.record(tmp_path, NOW_S, FakeApi()) == 1
    assert list(tmp_path.rglob("*.json.gz")) == []


class FakeResponse:
    """Lo mínimo de la respuesta de urlopen que usa `post`."""

    def __init__(self, body: bytes, date: str | None = None) -> None:
        self.body = body
        self.headers = Message()
        if date:
            self.headers["Date"] = date

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def read(self, n: int) -> bytes:
        return self.body[:n]


def test_post_has_a_timeout_and_a_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[float] = []

    def urlopen(req: object, timeout: float) -> FakeResponse:
        timeouts.append(timeout)
        return FakeResponse(b"x" * (rec.MAX_RESPONSE_BYTES + 1))

    monkeypatch.setattr(rec.urllib.request, "urlopen", urlopen)
    with pytest.raises(rec.RecordError, match="larger than"):
        rec.post({})
    assert timeouts == [rec.TIMEOUT_S]  # sin él, una conexión colgada no acaba nunca


@pytest.mark.parametrize(
    "skew_s, records", [(0, True), (59, True), (-59, True), (61, False), (-3600, False)]
)
def test_does_not_record_with_a_wrong_clock(
    monkeypatch: pytest.MonkeyPatch, skew_s: int, records: bool
) -> None:
    date = "Wed, 11 Nov 2026 18:00:00 GMT"  # NOW_S en la API
    monkeypatch.setattr(rec.time, "time", lambda: NOW_S + skew_s)
    monkeypatch.setattr(
        rec.urllib.request, "urlopen", lambda req, timeout: FakeResponse(b"[]", date)
    )
    if records:
        assert rec.post({}) == b"[]"
    else:
        with pytest.raises(rec.RecordError, match="clock"):
            rec.post({})


@pytest.mark.parametrize("date", [None, "not a date"])
def test_without_a_usable_date_it_records(date: str | None) -> None:
    rec.check_clock(date, NOW_S)


def test_main_needs_a_writable_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    monkeypatch.setattr(sys, "argv", ["hl_recorder.py"])
    assert rec.main() == 2
    monkeypatch.setattr(sys, "argv", ["hl_recorder.py", "--dir", str(tmp_path / "missing")])
    assert rec.main() == 2


def test_uses_only_the_standard_library() -> None:
    # Corre con el Python del servidor, sin uv ni cayiforge: nada de dependencias.
    tree = ast.parse(Path(rec.__file__).read_text())
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert {m.split(".")[0] for m in imported} <= sys.stdlib_module_names


URL = "https://hc-ping.com/0f5c2a6e-1b2c-4d3e-8f90-123456789abc"


class FakePing:
    """Anota cada aviso a Healthchecks.io: URL, método y cuerpo; falla con `error` si lo hay."""

    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[tuple[str, str | None, bytes]] = []
        self.error = error

    def __call__(self, req: urllib.request.Request, timeout: float) -> FakeResponse:
        assert timeout == rec.PING_TIMEOUT_S
        if self.error:
            raise self.error
        assert isinstance(req.data, bytes)
        self.sent.append((req.full_url, req.get_method(), req.data))
        return FakeResponse(b"OK")


@pytest.mark.parametrize("status, target", [(0, URL), (1, f"{URL}/fail"), (2, f"{URL}/fail")])
def test_pings_healthchecks_with_how_it_ended(
    monkeypatch: pytest.MonkeyPatch, status: int, target: str
) -> None:
    fake = FakePing()
    monkeypatch.setattr(rec.urllib.request, "urlopen", fake)
    rec.ping(URL, status)
    assert fake.sent == [(target, "POST", f"exit status {status}\n".encode())]


@pytest.mark.parametrize(
    "url", [None, "", "https://evil.example/0f5c", "http://hc-ping.com/abc", f"{URL}?x=1"]
)
def test_pings_only_an_hc_ping_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], url: str | None
) -> None:
    fake = FakePing()
    monkeypatch.setattr(rec.urllib.request, "urlopen", fake)
    rec.ping(url, 0)
    assert fake.sent == []
    if url:
        assert url not in capsys.readouterr().err  # un secreto ligero: nunca al journal


@pytest.mark.parametrize("error", [TimeoutError("timed out"), RuntimeError("anything")])
def test_a_failed_ping_never_fails_the_recording(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    monkeypatch.setattr(rec.urllib.request, "urlopen", FakePing(error))
    monkeypatch.setattr(rec, "run", lambda: 0)
    monkeypatch.setenv(rec.HEALTHCHECK_ENV, URL)
    assert rec.main() == 0
    err = capsys.readouterr().err
    assert "healthcheck: ping failed" in err
    assert URL not in err


def test_main_pings_fail_when_recording_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakePing()
    monkeypatch.setattr(rec.urllib.request, "urlopen", fake)
    monkeypatch.setattr(rec, "run", lambda: 1)
    monkeypatch.setenv(rec.HEALTHCHECK_ENV, URL)
    assert rec.main() == 1
    assert [url for url, _, _ in fake.sent] == [f"{URL}/fail"]
