"""El grabador del mark (server/hl-recorder): cliente websocket, cobertura y sellado, sin red."""

import ast
import base64
import gzip
import json
import os
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

import hl_mark_recorder as mark
import hl_recorder as rec
import mark_golden

HOUR_MS = mark.HOUR_MS
H0 = 1_794_765_600_000  # 2026-11-15 18:00:00 UTC, en ms
CTX = {
    "funding": "0.0000125", "openInterest": "37400.5223", "prevDayPx": "65886.0",
    "dayNtlVlm": "7848199335.29", "premium": "-0.0004003141", "oraclePx": "64949.0",
    "markPx": "64923.0", "midPx": "64922.5", "impactPxs": ["64922.0", "64923.0"],
    "dayBaseVlm": "121704.79",
}  # fmt: skip


def server_frame(opcode: int, payload: bytes, fin: bool = True, first: int = 0) -> bytes:
    """Una trama como las de un servidor (sin máscara); `first` añade bits al primer byte."""
    b0 = (0x80 if fin else 0) | opcode | first
    n = len(payload)
    if n < 126:
        return struct.pack("!BB", b0, n) + payload
    if n < 65536:
        return struct.pack("!BBH", b0, 126, n) + payload
    return struct.pack("!BBQ", b0, 127, n) + payload


def ctx_message(ctx: dict | None = None) -> bytes:
    data = {"coin": "BTC", "ctx": CTX if ctx is None else ctx}
    return json.dumps({"channel": "activeAssetCtx", "data": data}).encode()


# --- Las tramas -------------------------------------------------------------------------------


def test_joins_fragments_and_lets_control_frames_through_between_them() -> None:
    parser = mark.FrameParser()
    data = (
        server_frame(1, b'{"a":', fin=False)
        + server_frame(9, b"hi")
        + server_frame(0, b" 1}")
        + server_frame(10, b"")
    )
    assert parser.feed(data) == [(9, b"hi"), (1, b'{"a": 1}'), (10, b"")]


def test_a_frame_fed_byte_by_byte_is_the_same() -> None:
    parser = mark.FrameParser()
    payload = b"x" * 300  # longitud de 16 bits
    out = [m for b in server_frame(1, payload) for m in parser.feed(bytes([b]))]
    assert out == [(1, payload)]


@pytest.mark.parametrize(
    "data, error",
    [
        (server_frame(1, b"x", first=0x40), "RSV"),
        (struct.pack("!BB", 0x81, 0x81) + b"mask" + b"x", "masked"),
        (server_frame(9, b"p" * 126), "control frame"),
        (server_frame(9, b"p", fin=False), "control frame"),
        (server_frame(3, b"x"), "unknown opcode"),
        (server_frame(0, b"x"), "continuation"),
        (server_frame(1, b"a", fin=False) + server_frame(1, b"b"), "new message"),
    ],
    ids=["rsv", "masked", "long control", "fragmented control", "opcode", "continuation", "nested"],
)
def test_rejects_what_the_protocol_does_not_allow(data: bytes, error: str) -> None:
    with pytest.raises(mark.ProtocolError, match=error):
        mark.FrameParser().feed(data)


@pytest.mark.parametrize("length", [mark.MAX_MESSAGE_BYTES + 1, 2**63])
def test_a_too_long_frame_is_rejected_before_its_body_arrives(length: int) -> None:
    head = struct.pack("!BBQ", 0x81, 127, length)  # solo la cabecera: el cuerpo nunca llega
    with pytest.raises(mark.ProtocolError, match="longer than"):
        mark.FrameParser().feed(head)


def test_the_size_limit_counts_the_whole_fragmented_message() -> None:
    half = b"x" * (mark.MAX_MESSAGE_BYTES // 2 + 1)
    parser = mark.FrameParser()
    parser.feed(server_frame(1, half, fin=False))
    with pytest.raises(mark.ProtocolError, match="longer than"):
        parser.feed(server_frame(0, half)[:4])


# --- El handshake -----------------------------------------------------------------------------

KEY = base64.b64encode(b"the sample nonce").decode()  # el ejemplo del RFC 6455


def answer(*extra: str, status: str = "HTTP/1.1 101 Switching Protocols") -> bytes:
    lines = [status, "Upgrade: websocket", "Connection: Upgrade", *extra]
    if not any(e.lower().startswith("sec-websocket-accept") for e in extra):
        lines.append(f"Sec-WebSocket-Accept: {mark.accept_for(KEY)}")
    return "\r\n".join(lines).encode()


def test_accepts_the_rfc_example() -> None:
    assert mark.accept_for(KEY) == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    mark.check_handshake(answer(), KEY)


@pytest.mark.parametrize(
    "head, error",
    [
        (answer(status="HTTP/1.1 200 OK"), "expected 101"),
        (answer("Sec-WebSocket-Accept: AAAA"), "Sec-WebSocket-Accept"),
        (answer("Sec-WebSocket-Extensions: permessage-deflate"), "extension"),
        (b"HTTP/1.1 101 x\r\nConnection: Upgrade", "Upgrade: websocket"),
        (answer("no colon here"), "bad header"),
    ],
    ids=["not 101", "wrong accept", "extension", "no upgrade", "bad line"],
)
def test_rejects_a_bad_handshake(head: bytes, error: str) -> None:
    with pytest.raises(mark.ProtocolError, match=error):
        mark.check_handshake(head, KEY)


def test_the_handshake_returns_the_bytes_of_the_first_frames() -> None:
    a, b = socket.socketpair()
    with a, b:
        frame = server_frame(1, b"{}")
        b.sendall(answer() + b"\r\n\r\n" + frame)
        head, rest = mark.read_handshake(a, time.monotonic() + 5)
    assert head == answer()
    assert rest == frame


def test_the_handshake_header_has_a_size_limit() -> None:
    a, b = socket.socketpair()
    with a, b:
        b.sendall(b"HTTP/1.1 101 x\r\n" + b"X: " + b"y" * mark.MAX_HEADER_BYTES)
        with pytest.raises(mark.ProtocolError, match="longer than"):
            mark.read_handshake(a, time.monotonic() + 5)


def test_a_server_that_trickles_the_handshake_is_cut_off() -> None:
    a, b = socket.socketpair()
    with a, b:
        b.sendall(b"HTTP/1.1 101 x\r\n")
        with pytest.raises(mark.ProtocolError, match="too slow"):
            mark.read_handshake(a, time.monotonic() - 1)


# --- La conexión ------------------------------------------------------------------------------


def unmask(frame: bytes) -> tuple[int, bytes]:
    """Abre una trama del cliente: comprueba que va enmascarada y devuelve (opcode, cuerpo)."""
    b0, b1 = frame[0], frame[1]
    assert b1 & 0x80
    n, mask = b1 & 0x7F, frame[2:6]
    return b0 & 0x0F, bytes(c ^ mask[i % 4] for i, c in enumerate(frame[6 : 6 + n]))


def test_answers_pings_and_hands_over_text() -> None:
    a, b = socket.socketpair()
    with a, b:
        a.settimeout(1)
        conn = mark.Connection(a, server_frame(9, b"hb"))
        b.sendall(server_frame(1, b"{}"))
        assert conn.receive() == []  # el ping, contestado
        assert unmask(b.recv(100)) == (10, b"hb")
        assert conn.receive() == [b"{}"]


def test_nothing_arriving_is_not_an_error() -> None:
    a, b = socket.socketpair()
    with a, b:
        a.settimeout(0.05)
        assert mark.Connection(a).receive() == []


@pytest.mark.parametrize(
    "data, error",
    [
        (server_frame(8, struct.pack("!H", 1001)), mark.Closed),
        (b"", mark.Closed),
        (server_frame(2, b"\x00"), mark.ProtocolError),
    ],
    ids=["close frame", "eof", "binary"],
)
def test_a_close_an_eof_or_a_binary_message_end_the_connection(
    data: bytes, error: type[Exception]
) -> None:
    a, b = socket.socketpair()
    with a:
        b.sendall(data)
        b.close()
        a.settimeout(1)
        with pytest.raises(error):
            mark.Connection(a).receive()


@pytest.mark.parametrize(
    "after, error",
    [
        (server_frame(mark.CLOSE, struct.pack("!H", 1000)), mark.Closed),
        (server_frame(1, b"x", first=0x40), mark.ProtocolError),
    ],
    ids=["close frame", "bad frame"],
)
def test_texts_before_a_close_or_a_bad_frame_are_not_lost(
    after: bytes, error: type[Exception]
) -> None:
    # En el mismo trozo llegan dos precios y luego el cierre (o basura): los precios salen, y el
    # error, en la siguiente llamada.
    a, b = socket.socketpair()
    with a, b:
        a.settimeout(1)
        b.sendall(server_frame(1, b"one") + server_frame(1, b"two") + after)
        conn = mark.Connection(a)
        assert conn.receive() == [b"one", b"two"]
        with pytest.raises(error):
            conn.receive()


class FakeTLS:
    """Un socket TLS de mentira sobre un socketpair: apunta si se cierra."""

    def __init__(self, raw: socket.socket) -> None:
        self.raw = raw
        self.closed = False

    def __getattr__(self, name: str) -> object:
        return getattr(self.raw, name)

    def close(self) -> None:
        self.closed = True
        self.raw.close()


def test_a_failed_handshake_closes_the_tls_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    # wrap_socket se queda con el descriptor del socket TCP: cerrar este ya no cierra nada.
    a, b = socket.socketpair()
    wrapped: list[FakeTLS] = []

    class Context:
        def wrap_socket(self, raw: socket.socket, server_hostname: str) -> FakeTLS:
            wrapped.append(FakeTLS(raw))
            return wrapped[-1]

    monkeypatch.setattr(mark, "connect_tcp", lambda deadline: a)
    monkeypatch.setattr(mark.ssl, "create_default_context", Context)
    with b:
        b.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        with pytest.raises(mark.ProtocolError, match="expected 101"):
            mark.open_connection()
    assert wrapped[0].closed


# --- Lo que se guarda -------------------------------------------------------------------------


def test_keeps_only_the_prices_as_text() -> None:
    line = mark.price_line(ctx_message(), 123)
    assert line == {
        "t": 123, "mark": "64923.0", "oracle": "64949.0", "mid": "64922.5",
        "premium": "-0.0004003141", "funding": "0.0000125", "impact": ["64922.0", "64923.0"],
    }  # fmt: skip


def test_the_mark_is_kept_with_all_its_digits() -> None:
    # No va redondeado a 5 cifras: medido, uno de cada nueve trae decimales (64748.2).
    line = mark.price_line(ctx_message({**CTX, "markPx": "64748.25"}), 1)
    assert line is not None and line["mark"] == "64748.25"


def test_a_missing_or_odd_field_is_null() -> None:
    ctx = {**CTX, "midPx": None, "premium": "9" * 41, "impactPxs": "x"}
    line = mark.price_line(ctx_message(ctx), 1)
    assert line is not None
    assert (line["mid"], line["premium"], line["impact"]) == (None, None, None)


@pytest.mark.parametrize(
    "payload",
    [
        ctx_message({**CTX, "markPx": 64923.0}),
        b'{"channel":"activeAssetCtx","data":{"coin":"ETH"}}',
    ],
)
def test_an_asset_ctx_without_a_btc_mark_is_bad(payload: bytes) -> None:
    with pytest.raises(ValueError):
        mark.price_line(payload, 1)


def test_other_channels_are_not_prices() -> None:
    assert mark.price_line(b'{"channel":"pong"}', 1) is None


# --- La cobertura -----------------------------------------------------------------------------


def clock(t: int, skew: int = 50) -> dict:
    return {"t": t, "ev": "clock", "skew_ms": skew, "rtt_ms": 300}


def prices(start: int, end: int, every: int = 1000, clocks: bool = False) -> list[dict]:
    """Mensajes de precios cada `every` ms y, con `clocks`, el reloj cada 10 min como el bucle."""
    lines = []
    for t in range(start, end, every):
        if clocks and (t - start) % (mark.CLOCK_EVERY_S * 1000) < every:
            lines.append(clock(t))
        lines.append({"t": t, "mark": "1"})
    return lines


def coverage(lines: list[dict], h: int = H0 // HOUR_MS) -> dict:
    hours = mark.Hours()
    for line in lines:
        hours.feed(line)
    return hours.summary(h, 0)


def test_a_full_hour_of_messages_is_covered() -> None:
    summary = coverage(prices(H0 - 1000, H0 + HOUR_MS + 1000, clocks=True))
    assert summary["coverage"] == 1.0
    assert summary["messages"] == 3600
    assert (summary["clock_max_skew_ms"], summary["clock_max_rtt_ms"]) == (50, 300)
    assert summary["hour"] == "2026-11-15T18"


def test_gaps_breaks_and_a_bad_or_stale_clock_are_not_covered() -> None:
    half = HOUR_MS // 2
    lines = [
        clock(H0),
        *prices(H0, H0 + 600_000),  # 10 min
        *prices(H0 + 606_000, H0 + 1_200_000, 6000),  # 10 min con huecos de 6 s
        {"t": H0 + 1_200_000, "ev": "disconnect"},
        *prices(H0 + 1_200_500, H0 + 1_800_000),  # 10 min, tras el corte
        clock(H0 + half, skew=1500),
        *prices(H0 + half, H0 + half + 600_000),  # reloj desviado
        clock(H0 + half + 600_000),
        *prices(H0 + half + 600_000, H0 + HOUR_MS),
    ]
    summary = coverage(lines)
    # 599 s del primer tramo; del tercero, hasta que caduca el reloj de H0 (a los 25 min), 299 s;
    # nada con el reloj desviado, y los 20 min del final, más el segundo que los une a él.
    assert summary["coverage"] == round((599 + 299 + 1200) / 3600, 4)
    assert summary["max_gap_ms"] == 7000  # de 9:59 a 10:06
    assert summary["disconnects"] == 1
    assert summary["clock_max_skew_ms"] == 1500


def test_counts_how_often_the_mark_changed() -> None:
    # Un canal que repitiera el mismo mark pasaría por cubierto: el número de cambios lo delata.
    marks = ["1", "1", "2", "2", "2", "3", "1"]
    lines = [clock(H0), *({"t": H0 + 1000 * i, "mark": m} for i, m in enumerate(marks))]
    assert coverage(lines)["mark_changes"] == 3


def test_a_stretch_across_the_hour_counts_for_both() -> None:
    hours = mark.Hours()
    for line in [clock(H0 - 9000), {"t": H0 - 1500, "mark": "1"}, {"t": H0 + 2500, "mark": "1"}]:
        hours.feed(line)
    assert hours.stats[H0 // HOUR_MS - 1]["covered_ms"] == 1500
    assert hours.stats[H0 // HOUR_MS]["covered_ms"] == 2500


# --- Los archivos -----------------------------------------------------------------------------


def test_seals_without_the_broken_last_line(tmp_path: Path) -> None:
    marks, tmp = tmp_path / "marks", tmp_path / "marks-tmp"
    marks.mkdir()
    tmp.mkdir()
    orphan = tmp / "x.jsonl"
    orphan.write_bytes(
        b'{"t":1794765600123,"ev":"start"}\nnot json\n{"t":1794765601000,"mark":"1"}\n{"t":17947'
    )
    sealed = mark.seal_file(orphan, marks)
    assert sealed is not None
    assert sealed.name == "20261115T180000.123Z_20261115T180001.000Z.jsonl.gz"
    assert gzip.decompress(sealed.read_bytes()).splitlines() == [
        b'{"t":1794765600123,"ev":"start"}',
        b'{"t":1794765601000,"mark":"1"}',
    ]
    assert sealed.stat().st_mode & 0o777 == 0o644  # ops tiene que poder leerlo
    assert list(tmp.iterdir()) == []


def test_sealing_never_overwrites(tmp_path: Path) -> None:
    marks, tmp = tmp_path / "marks", tmp_path / "marks-tmp"
    marks.mkdir()
    tmp.mkdir()
    names = []
    for content in [b'{"t":1}\n', b'{"t":1}\n', b'{"t":1,"x":2}\n']:
        (tmp / "a.jsonl").write_bytes(content)
        sealed = mark.seal_file(tmp / "a.jsonl", marks)
        assert sealed is not None
        names.append(sealed.name)
    # El segundo es el mismo contenido (un sellado cortado tras enlazar): no se duplica.
    first = "19700101T000000.001Z_19700101T000000.001Z"
    assert names == [f"{first}.jsonl.gz", f"{first}.jsonl.gz", f"{first}-2.jsonl.gz"]
    assert len(list(marks.iterdir())) == 2


# Sella la hora grande, relee lo sellado como al arrancar y dice su pico de memoria (VmHWM, en
# kB: ru_maxrss no vale, porque hereda el pico de pytest a través del fork).
HUGE_HOUR = """
import re, sys
from pathlib import Path
import hl_mark_recorder as mark
root, now_ms = Path(sys.argv[1]), int(sys.argv[2])
(sealed,) = mark.Store(root).recover()
mark.time.time = lambda: now_ms / 1000
recorder = mark.Recorder(root)
recorder.count_earlier_runs()
messages = recorder.hours.stats[now_ms // mark.HOUR_MS]["messages"]
peak = re.search(r"VmHWM:\\s+(\\d+) kB", Path("/proc/self/status").read_text())[1]
print(sealed.name, messages, peak)
"""


def test_a_huge_hour_is_sealed_and_counted_without_loading_it(tmp_path: Path) -> None:
    # I1: 32 MB es el tope de una hora (MAX_SEGMENT_BYTES). Sellarla de una vez llegaba a 335 MB
    # y, con MemoryMax=64M, el grabador caía en bucle al arrancar. En un proceso aparte, para
    # medir solo su pico.
    store = mark.Store(tmp_path)
    price = {"mark": "64923.0", "oracle": "64949.0", "mid": "64922.5", "premium": "-0.00040",
             "funding": "0.0000125", "impact": ["64922.0", "64923.0"]}  # fmt: skip
    with open(store.tmp / "big.jsonl", "wb") as f:
        t = H0
        while f.tell() < mark.MAX_SEGMENT_BYTES:
            f.writelines(
                json.dumps({"t": t + i, **price}, separators=(",", ":")).encode() + b"\n"
                for i in range(1000)
            )
            t += 1000
    result = subprocess.run(
        [sys.executable, "-c", HUGE_HOUR, str(tmp_path), str(H0 + 1000)],
        env={**os.environ, "PYTHONPATH": str(Path(mark.__file__).parent)},
        capture_output=True,
        text=True,
        check=True,
    )
    name, messages, peak_kb = result.stdout.split()
    assert name.startswith(mark.stamp(H0))
    assert int(messages) == t - H0
    assert int(peak_kb) < 40_000  # un Python con la biblioteca cargada ronda 20 MB


def test_an_empty_temporary_is_just_removed(tmp_path: Path) -> None:
    (tmp_path / "marks").mkdir()
    (tmp_path / "t.jsonl").write_bytes(b'{"t": 1')
    assert mark.seal_file(tmp_path / "t.jsonl", tmp_path / "marks") is None
    assert not (tmp_path / "t.jsonl").exists()


def test_recover_seals_orphans_and_drops_half_compressed_ones(tmp_path: Path) -> None:
    store = mark.Store(tmp_path)
    (store.tmp / "a.jsonl").write_bytes(b'{"t":1}\n')
    (store.tmp / "a.jsonl.gz.part").write_bytes(b"half")
    sealed = store.recover()
    assert [p.parent for p in sealed] == [store.marks]
    assert list(store.tmp.iterdir()) == []


def test_the_candle_recorder_leaves_the_mark_temporary_alone(tmp_path: Path) -> None:
    # B1: record() de las velas vacía su tmp/ en cada pasada; el temporal del mark, abierto a
    # mitad de hora, tiene que seguir en su sitio y seguir recibiendo líneas.
    store = mark.Store(tmp_path)
    store.append({"t": H0 + 1, "mark": "1"})

    def api(payload: dict) -> bytes:
        req = payload["req"]
        return json.dumps(
            [{"t": req["endTime"] - 60_000, "s": "BTC", "i": req["interval"]}]
        ).encode()

    assert rec.record(tmp_path, (H0 + 5000) // 1000, api) == 0
    store.append({"t": H0 + 2, "mark": "2"})
    sealed = store.seal()
    assert sealed is not None
    assert len(gzip.decompress(sealed.read_bytes()).splitlines()) == 2


# --- El grabador ------------------------------------------------------------------------------


@pytest.fixture
def synchronous(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, str]]:
    """Corre en el acto lo que iría en un hilo y anota los avisos a Healthchecks.io."""
    pings: list[tuple[str | None, str]] = []
    monkeypatch.setattr(mark, "in_background", lambda job: job())
    monkeypatch.setattr(mark, "ping", lambda url, body: pings.append((url, body)))
    return pings


@pytest.mark.parametrize("every, pinged", [(1000, True), (6000, False)])
def test_seals_each_hour_with_its_coverage_and_pings_if_it_was_good(
    tmp_path: Path, synchronous: list[tuple[str | None, str]], every: int, pinged: bool
) -> None:
    recorder = mark.Recorder(tmp_path, url="https://hc-ping.com/x")
    recorder.record(clock(H0 - 5000))
    next_hour = {"t": H0 + HOUR_MS, "mark": "1"}
    for line in [*prices(H0 - 1000, H0 + HOUR_MS, every, clocks=True), next_hour]:
        recorder.record(line)
    sealed = sorted((tmp_path / "marks").iterdir())
    assert len(sealed) == 2  # la hora anterior (solo el reloj y un mensaje) y la de H0
    lines = [json.loads(x) for x in gzip.decompress(sealed[1].read_bytes()).splitlines()]
    *recorded, summary = lines
    assert {line["t"] // HOUR_MS for line in recorded} == {H0 // HOUR_MS}  # por su llegada
    assert summary["ev"] == "hour" and summary["hour"] == "2026-11-15T18"
    assert (summary["coverage"] == 1.0) == pinged
    assert synchronous == (
        [("https://hc-ping.com/x", "2026-11-15T18 coverage 100.00%\n")] if pinged else []
    )


def test_a_clock_jumping_back_closes_the_hour_too(
    tmp_path: Path, synchronous: list[tuple[str | None, str]]
) -> None:
    # Si el reloj salta horas atrás (NTP corrigiendo un arranque adelantado), cerrar solo al
    # avanzar dejaba todas esas horas en el mismo archivo.
    recorder = mark.Recorder(tmp_path)
    back = H0 - 6 * HOUR_MS
    for t in [H0 + 10, H0 + 1010, back, back + 1000, back + HOUR_MS, back + HOUR_MS + 1000]:
        recorder.record({"t": t, "mark": "1"})
    recorder.store.seal()
    hours = [
        {json.loads(x)["t"] // HOUR_MS for x in gzip.decompress(p.read_bytes()).splitlines()
         if b'"hour"' not in x}
        for p in sorted((tmp_path / "marks").iterdir())
    ]  # fmt: skip
    assert len(hours) == 3 and all(len(h) == 1 for h in hours)


def test_a_late_clock_line_does_not_split_the_hour(
    tmp_path: Path, synchronous: list[tuple[str | None, str]]
) -> None:
    # V1: la respuesta del reloj llegó en el último segundo de la hora, pero el bucle ya había
    # escrito un precio de la siguiente. Esa clock no es un salto del reloj hacia atrás.
    recorder = mark.Recorder(tmp_path)
    end = H0 + HOUR_MS
    for line in [clock(H0), {"t": end - 500, "mark": "1"}, {"t": end + 100, "mark": "2"},
                 clock(end - 200), {"t": end + 1100, "mark": "3"}]:  # fmt: skip
        recorder.record(line)
    recorder.store.seal()
    files = sorted((tmp_path / "marks").iterdir())
    lines = [json.loads(x) for p in files for x in gzip.decompress(p.read_bytes()).splitlines()]
    assert len(files) == 2
    assert [line["hour"] for line in lines if line.get("ev") == "hour"] == ["2026-11-15T18"]


def test_an_hour_without_messages_is_closed_by_the_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synchronous: list[tuple[str | None, str]]
) -> None:
    recorder = mark.Recorder(tmp_path)
    recorder.record({"t": H0 + 10, "mark": "1"})
    for now_ms, sealed in [(H0 + HOUR_MS + 4000, 0), (H0 + HOUR_MS + mark.MAX_GAP_MS, 1)]:
        monkeypatch.setattr(mark.time, "time", lambda now_ms=now_ms: now_ms / 1000)
        recorder.next_clock = recorder.next_disk = float("inf")
        recorder.tick()
        assert len(list((tmp_path / "marks").iterdir())) == sealed


def test_a_full_disk_or_an_oversized_hour_pauses_the_prices_until_it_is_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mark.time, "time", lambda: (H0 + 500) / 1000)  # la hora de los eventos
    recorder = mark.Recorder(tmp_path)
    recorder.record({"t": H0, "mark": "1"})
    monkeypatch.setattr(mark, "MAX_SEGMENT_BYTES", 10)
    recorder.check_space()
    recorder.record({"t": H0 + 1000, "mark": "2"})  # no se escribe
    recorder.store.seal()  # el archivo siguiente empieza vacío
    recorder.check_space()
    recorder.record({"t": H0 + HOUR_MS, "mark": "3"})  # cierra la hora
    events = [
        json.loads(x).get("ev") or json.loads(x)["mark"]
        for p in sorted((tmp_path / "marks").iterdir())
        for x in gzip.decompress(p.read_bytes()).splitlines()
    ]
    assert events == ["1", "paused", "resumed", "hour"]
    assert recorder.store.path is not None and b'"mark":"3"' in recorder.store.path.read_bytes()


class FakeConnection(mark.Connection):
    """Confirma la suscripción, da `n` mensajes de precios (uno por llamada) y pide parar."""

    def __init__(self, recorder: mark.Recorder, n: int) -> None:
        self.recorder = recorder
        self.messages = [b'{"channel":"subscriptionResponse","data":{}}'] + [ctx_message()] * n
        self.sent: list[object] = []
        self.closed = False

    def send_text(self, obj: object) -> None:
        self.sent.append(obj)

    def receive(self) -> list[bytes]:
        if not self.messages:
            self.recorder.stopping = True
            return []
        return [self.messages.pop(0)]

    def close(self) -> None:
        self.closed = True


def test_runs_until_stopped_and_seals_on_the_way_out(tmp_path: Path) -> None:
    store = mark.Store(tmp_path)
    (store.tmp / "old.jsonl").write_bytes(b'{"t":1}\n{"t":2,"ev"')  # lo dejó un proceso muerto
    conns: list[FakeConnection] = []

    def connect() -> mark.Connection:
        conns.append(FakeConnection(recorder, 3))
        return conns[-1]

    recorder = mark.Recorder(tmp_path, connect, lambda: clock(mark.ms(time.time())))
    assert recorder.run() == 0
    assert conns[0].sent[0] == mark.SUBSCRIBE and conns[0].closed
    sealed = sorted((tmp_path / "marks").iterdir())
    assert len(sealed) == 2  # el huérfano y lo de ahora
    assert gzip.decompress(sealed[0].read_bytes()) == b'{"t":1}\n'
    lines = [json.loads(x) for x in gzip.decompress(sealed[1].read_bytes()).split()]
    # El reloj llega cuando acaba su hilo, en cualquier punto.
    events = [line.get("ev", "price") for line in lines if line.get("ev") != "clock"]
    assert events[:3] == ["start", "connect", "subscribed"]
    assert events[-2:] == ["disconnect", "stop"]
    assert events.count("price") == 3
    assert list(store.tmp.iterdir()) == []


def test_an_error_from_the_server_cannot_fake_journal_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    recorder = mark.Recorder(tmp_path)
    payload = json.dumps({"channel": "error", "data": "bad\nsubscribed fake"}).encode()
    recorder.note_other_message(payload)
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert 'why="bad\\nsubscribed fake"' in out


def test_tells_systemd_it_is_ready_and_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(str(tmp_path / "notify"))
    listener.settimeout(1)
    monkeypatch.setenv("NOTIFY_SOCKET", str(tmp_path / "notify"))
    with listener:
        (tmp_path / "data").mkdir()
        recorder = mark.Recorder(
            tmp_path / "data",
            lambda: FakeConnection(recorder, 0),
            lambda: clock(0),
        )
        recorder.run()
        got: set[bytes] = set()
        while True:
            try:
                got.add(listener.recv(100))
            except TimeoutError:
                break
    assert {b"READY=1", b"WATCHDOG=1", b"STOPPING=1"} <= got


def test_main_needs_a_writable_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    monkeypatch.setattr(sys, "argv", ["hl_mark_recorder.py"])
    assert mark.main() == 2
    monkeypatch.setattr(sys, "argv", ["hl_mark_recorder.py", "--dir", str(tmp_path / "missing")])
    assert mark.main() == 2


def test_seal_only_seals_what_a_stopped_run_left_and_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = mark.Store(tmp_path)
    (store.tmp / "a.jsonl").write_bytes(b'{"t":1}\n')
    monkeypatch.setattr(sys, "argv", ["hl_mark_recorder.py", "--dir", str(tmp_path), "--seal"])
    monkeypatch.setattr(mark, "Recorder", None)  # no graba: ni lo crea
    assert mark.main() == 0
    (sealed,) = store.marks.iterdir()
    assert capsys.readouterr().out == f"sealed {sealed.name}\n"
    assert list(store.tmp.iterdir()) == []


def test_uses_only_the_standard_library() -> None:
    tree = ast.parse(Path(mark.__file__).read_text())
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert {m.split(".")[0] for m in imported} <= sys.stdlib_module_names


def test_a_clock_check_that_fails_is_a_line_not_a_crash() -> None:
    def broken(payload: dict) -> bytes:
        raise OSError("no route")

    line = mark.clock_check(broken)
    assert line["ev"] == "clock" and "OSError" in line["error"]
    good: Callable[[dict], bytes] = lambda payload: json.dumps({"time": 10**12}).encode()  # noqa: E731
    assert set(mark.clock_check(good)) == {"t", "ev", "skew_ms", "rtt_ms"}


def test_the_golden_hours_are_what_this_one_records() -> None:
    # Con ellas compara lo suyo el de Rust (server/cayi-recorder).
    golden = json.loads(mark_golden.GOLDEN.read_text())
    assert mark_golden.python_files(golden) == golden["files"]
