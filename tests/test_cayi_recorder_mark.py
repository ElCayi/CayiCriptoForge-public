"""El grabador del mark en Rust (`cayi-recorder mark`): el binario de Nix y un openssl de verdad.

Contra un servidor falso con TLS y, en `test_records_the_same…`, a la vez que el de Python: nadie
debe notar cuál de los dos escribió una hora. Lo que depende de que pase el tiempo (las horas, la
cobertura, los avisos), en los tests del crate, con el reloj simulado; ahí también, el guion que ata
los dos al byte (`golden.json`).
"""

import gzip
import json
import os
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from mark_fakes import (
    CLOSE,
    HOST,
    PING,
    PONG,
    SUBSCRIBED,
    TEXT,
    Runner,
    Step,
    Venue,
    certificate,
    comm,
    frame,
    price,
    real,
    steady,
    wait_for,
)
from pull_fakes import Pc
from recorder_fakes import CHECK_URL, Market, build, candles_on_server, now_ms, pull_clean
from smtp_fake import processes_with

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("nix", "curl", "openssl")),
    reason="needs nix, curl and openssl",
)


@pytest.fixture(scope="session")
def binary() -> Path:
    return build()


@pytest.fixture(autouse=True)
def nothing_left_running() -> Iterator[None]:
    """Un test que falla no deja un grabador en marcha para siempre."""
    yield
    Runner.kill_all()


def alike(lines: list[dict]) -> list[dict]:
    """Lo grabado, sin las horas de llegada ni lo propio de cada proceso."""
    same = []
    for line in lines:
        line = {k: v for k, v in line.items() if k not in ("t", "code", "pid")}
        why = line.get("why", "")
        if why.startswith("JSONDecodeError") or line.get("ev") == "bad":
            line["why"] = why.partition(": ")[0].replace("UnicodeDecodeError", "JSONDecodeError")
        # Un corte sin despedida lo cuenta el TLS de cada uno a su manera.
        if "EOF occurred" in why or "without a close frame" in why:
            line["why"] = "cut"
        if line.get("ev") != "clock":  # llega de otro hilo, en cualquier punto
            same.append(line)
    return same


def odd(coin: str, ctx: dict) -> bytes:
    """Un mensaje de precios que no es como los de siempre."""
    message = {"channel": "activeAssetCtx", "data": {"coin": coin, "ctx": ctx}}
    return frame(TEXT, json.dumps(message).encode())


# Una conexión con de todo, y tres más que acaban cada una a su manera.
SCRIPTS: list[list[Step]] = [
    [
        SUBSCRIBED, 0.1, price(0), 0.1, price(1) + price(2) + price(3), 0.1,
        # Una trama partida en tres, y dos a medias a la vez.
        price(4)[:1], 0.1, price(4)[1:100], 0.1, price(4)[100:] + price(5)[:2], 0.1, price(5)[2:],
        # Un mensaje en fragmentos con un ping en medio.
        frame(TEXT, price(6)[4:200], fin=False) + frame(PING, b"in the middle"), 0.1,
        frame(0, price(6)[200:], fin=True), 0.1,
        frame(PING, b""), 0.1, frame(PONG, b"unasked"), 0.1,
        frame(TEXT, b"not json"), frame(TEXT, b'"\xff"'), frame(TEXT, b"[1, 2]"),
        frame(TEXT, b'{"channel":"error","data":"Bad \\n thing \xc3\xa9"}'),
        odd("ETH", {}), odd("BTC", {"markPx": 1.5}), odd("BTC", {"markPx": "\xe9"}),
        frame(TEXT, b"x" * 60_000), 0.1,
        price(7) + price(8) + frame(CLOSE, b"\x03\xe9bye"),
    ],
    [SUBSCRIBED, price(9), 0.1, "bye"],
    [SUBSCRIBED, price(10), 0.1, price(11) + b"\xc1\x01x"],
    [SUBSCRIBED, price(12), 0.1, "cut"],
    [SUBSCRIBED, price(13), 0.1, price(14)],  # y se calla
]  # fmt: skip


def test_records_the_same_as_the_python_one_at_the_same_time(binary: Path, tmp_path: Path) -> None:
    left_s = 3600 - time.time() % 3600
    if left_s < 60:  # el cambio de hora parte los archivos, y cada uno cuenta su cobertura
        time.sleep(left_s)
    venues = [Venue(tmp_path, *SCRIPTS), Venue(tmp_path, *SCRIPTS)]
    rust = Runner(tmp_path / "rust", venues[0], binary).start()
    python = Runner(tmp_path / "python", venues[1], None).start()
    # Cinco conexiones, con sus esperas (2, 4, 8 y 16 s), y el silencio de la última.
    for runner in (rust, python):
        wait_for(lambda r=runner: b"no BTC activeAssetCtx" in r.writing(), timeout=90)
        assert runner.stop() == 0
    got = alike(rust.lines())
    assert got == alike(python.lines())
    prices = [line["mark"] for line in got if "mark" in line]
    marks = [f"{64923 + n}.5" for n in range(15)]
    assert prices == [*marks[:7], "\xe9", *marks[7:]]
    kinds = [line["ev"] for line in got if "ev" in line]
    assert kinds.count("bad") == 5 and kinds.count("disconnect") == 5
    # Los dos se suscriben igual y contestan a los mismos pings.
    said = [[(op, json.loads(body) if op == TEXT else body) for _, op, body in v.got if op != CLOSE]
            for v in venues]  # fmt: skip
    assert said[0] == said[1] and (PONG, b"in the middle") in said[0]
    # Y el reloj, aparte.
    for runner in (rust, python):
        clocks = [line for line in runner.lines() if line.get("ev") == "clock"]
        assert clocks and all(list(c) == ["t", "ev", "skew_ms", "rtt_ms"] for c in clocks)
        assert all(abs(c["skew_ms"]) < 1000 for c in clocks)
        assert runner.left() == set()


@pytest.mark.parametrize(
    "bad",
    [
        ("expired", "-not_before", "20200101000000Z", "-not_after", "20210101000000Z"),
        ("self-signed", "-self"),
        ("other-name",),
    ],
    ids=lambda bad: bad[0],
)
def test_a_bad_certificate_records_nothing(
    binary: Path, tmp_path: Path, bad: tuple[str, ...]
) -> None:
    certificate(tmp_path)  # la CA
    host = "evil.example" if bad[0] == "other-name" else HOST
    venue = Venue(tmp_path, steady(), cert=certificate(tmp_path, *bad, host=host))
    runner = Runner(tmp_path / "rust", venue, binary).start()
    wait_for(lambda: runner.said().count("connect failed") >= 2)
    assert runner.stop() == 0
    kinds = [line.get("ev", "price") for line in runner.lines()]
    assert set(kinds) == {"start", "clock", "disconnect", "stop"}
    assert venue.got == [] and venue.connections == 0  # ni el saludo llega
    said = {"expired": "expired", "self-signed": "self-signed", "other-name": "hostname mismatch"}
    assert said[bad[0]] in runner.said()


def test_openssl_gets_our_bytes_as_they_are_and_goes_when_we_go(
    binary: Path, tmp_path: Path
) -> None:
    venue = Venue(tmp_path, steady())
    runner = Runner(tmp_path / "rust", venue, binary).start()
    wait_for(lambda: runner.writing().count(b"mark") > 3)
    runner.stop()
    asked = next(a for a in runner.argv.read_text().splitlines() if a.startswith("s_client"))
    for option in ("-quiet", "-nocommands", "-verify_return_error", "-no_ign_eof"):
        assert option in asked.split()
    for option in ("-verify_hostname", "-servername"):
        assert f"{option} {HOST}" in asked
    # Las mismas opciones, con las letras que s_client entiende como órdenes y todos los bytes.
    parts = [b"Q\n", b"\nQ\n", b"R\n", b"K\n", b"k\n", b"B\n", b"\r\nQ\r\n", b"{q}\n", b"Q"]
    parts.append(bytes(range(256)) * 100)
    listener = socket.create_server(("127.0.0.1", 0))
    to = f"127.0.0.1:{listener.getsockname()[1]}"
    cmd = [real("openssl"), *asked.split(), "-connect", to, "-CAfile", str(venue.ca)]
    ours, theirs = socket.socketpair()
    child = subprocess.Popen(
        cmd, stdin=theirs.fileno(), stdout=theirs.fileno(), stderr=subprocess.DEVNULL
    )
    theirs.close()
    with ours, venue.context.wrap_socket(listener.accept()[0], server_side=True) as tls:
        for part in parts:  # cada una sola: así es como las entendería
            ours.sendall(part)
            got = b""
            while len(got) < len(part):
                got += tls.recv(65536)
            assert got == part and child.poll() is None
        ours.close()  # nos matan: se va solo
        assert child.wait(5) == 0


def test_an_openssl_that_hangs_or_dies_costs_seconds(binary: Path, tmp_path: Path) -> None:
    venue = Venue(tmp_path, steady())
    runner = Runner(tmp_path / "rust", venue, binary).start()
    wait_for(lambda: runner.writing().count(b"mark") > 3)
    (first,) = runner.children()
    os.kill(first, signal.SIGKILL)
    wait_for(lambda: venue.connections == 2, timeout=5)
    wait_for(lambda: comm(first) == "")  # ni un zombi
    before = runner.writing().count(b"mark")
    wait_for(lambda: runner.writing().count(b"mark") > before + 3)
    (second,) = runner.children()
    os.kill(second, signal.SIGSTOP)  # vivo, y sin hacer nada
    wait_for(lambda: venue.connections == 3, timeout=20)
    wait_for(lambda: comm(second) == "")
    assert len(runner.children()) == 1
    assert runner.stop() == 0
    whys = [line["why"] for line in runner.lines() if line.get("ev") == "disconnect"]
    assert whys == [
        "Closed: connection closed without a close frame",
        "TimeoutError: no BTC activeAssetCtx for 10 s",
        "stopping",
    ]
    prices = [line["t"] for line in runner.lines() if "mark" in line]
    gaps = sorted(b - a for a, b in zip(prices, prices[1:], strict=False))
    assert gaps[-1] < 16_000 and gaps[-2] < 4000 and gaps[-3] < 1000


def test_a_kill_costs_a_line_and_leaves_no_openssl(binary: Path, tmp_path: Path) -> None:
    venue = Venue(tmp_path, steady(every=0.01))
    runner = Runner(tmp_path / "rust", venue, binary)
    marks: list[int] = []
    for n in range(3):
        runner.start()
        # Al arrancar sella lo del anterior: después, todo lo que hay es suyo.
        wait_for(lambda n=n: runner.said().count("subscribed") > n)
        wait_for(lambda: runner.writing().count(b"mark") > 100)
        (child,) = runner.children()
        runner.stop(signal.SIGKILL)
        wait_for(lambda c=child: comm(c) == "", timeout=3)
        written = runner.writing()
        whole = written[: written.rindex(b"\n") + 1].splitlines()
        assert len(written.splitlines()) - len(whole) <= 1
        marks.append(len(whole))
    sealed = runner.seal()  # el último, a mano, como hará la desinstalación
    assert sealed.returncode == 0 and sealed.stdout.startswith("sealed ")
    assert len(runner.sealed()) == 3 and len(runner.lines()) == sum(marks)
    assert runner.left() == set()


def test_killed_anywhere_while_sealing_it_loses_nothing(binary: Path, tmp_path: Path) -> None:
    # Cada gzip mata al binario, antes o después de hacer lo suyo. Los puntos de dentro, entre dos
    # llamadas al sistema, se miraron a mano con strace.
    venue = Venue(tmp_path, steady(every=0.01))
    runner = Runner(tmp_path / "rust", venue, binary).start()
    wait_for(lambda: runner.writing().count(b"mark") > 100)
    runner.stop(signal.SIGKILL)
    whole = runner.writing()
    whole = whole[: whole.rindex(b"\n") + 1]
    count, at = tmp_path / "count", tmp_path / "at"
    kill = f"if (($(< {count}) == $(< {at}))); then kill -9 $PPID; exit; fi"
    runner.tool("gzip", f"echo $(($(< {count}) + 1)) > {count}\n{kill}\n{real('gzip')} \"$@\"\n"
                f"s=$?; echo $(($(< {count}) + 1)) > {count}\n{kill}\nexit $s")  # fmt: skip
    for n in range(1, 5):  # gzip corre dos veces: comprime y comprueba
        count.write_text("0")
        at.write_text(str(n))
        assert runner.seal().returncode == -signal.SIGKILL
        assert runner.writing().startswith(whole)
    at.write_text("5")
    count.write_text("0")
    assert runner.seal().returncode == 0 and runner.left() == set()
    (data,) = runner.sealed().values()
    assert gzip.decompress(data) == whole


def test_tells_systemd_and_stops_at_once(binary: Path, tmp_path: Path) -> None:
    venue = Venue(tmp_path, [SUBSCRIBED, price(0), 0.1, "deaf"])
    runner = Runner(tmp_path / "rust", venue, binary)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as systemd:
        systemd.bind(str(tmp_path / "notify"))
        systemd.settimeout(15)
        runner.env["NOTIFY_SOCKET"] = str(tmp_path / "notify")
        runner.start()
        assert [systemd.recv(100) for _ in range(3)] == [b"READY=1", b"WATCHDOG=1", b"WATCHDOG=1"]
        # Con todo parado (un SIGSTOP), systemd deja de oírlo: lo relanzaría.
        assert runner.process is not None
        runner.process.send_signal(signal.SIGSTOP)
        with pytest.raises(TimeoutError):
            systemd.recv(100)
        runner.process.send_signal(signal.SIGCONT)
        start = time.monotonic()
        assert runner.stop() == 0 and time.monotonic() - start < 3
        while systemd.recv(100) != b"STOPPING=1":
            pass
    assert runner.lines()[-1]["ev"] == "stop"


def test_stops_while_it_is_connecting(binary: Path, tmp_path: Path) -> None:
    venue = Venue(tmp_path, steady())
    runner = Runner(tmp_path / "rust", venue, binary)
    runner.tool("openssl", "exec sleep 60")
    runner.start()
    wait_for(lambda: runner.children("sleep"))
    (child,) = runner.children("sleep")
    start = time.monotonic()
    assert runner.stop() == 0 and time.monotonic() - start < 3
    assert comm(child) == ""


def test_what_it_seals_enters_the_pc_without_a_warning(binary: Path, tmp_path: Path) -> None:
    (tmp_path / "pc").mkdir()
    pc, market = Pc(tmp_path / "pc"), Market()
    candles_on_server(pc, market, now_ms())
    runner = Runner(tmp_path / "rust", Venue(tmp_path, steady()), binary)
    before = os.umask(0o077)  # ops lo lee sea cual sea el de la unidad
    try:
        runner.start()
    finally:
        os.umask(before)
    wait_for(lambda: runner.writing().count(b"mark") > 3)
    runner.stop()
    (sealed,) = (runner.state / "marks").iterdir()
    assert [p.stat().st_mode & 0o777 for p in (sealed.parent, sealed)] == [0o755, 0o644]
    marks = {f"marks/{name}": data for name, data in runner.sealed().items()}
    for name, data in marks.items():
        pc.on_server(name, data)
    line = pull_clean(pc, market)
    north = pc.archive / "north" / "marks"
    assert {f"marks/{p.name}": p.read_bytes() for p in north.iterdir()} == marks
    assert marks.keys() <= {name for name, _, _ in line["added"]}


def test_says_fail_and_nobody_sees_the_url(binary: Path, tmp_path: Path) -> None:
    venue = Venue(tmp_path, steady())
    runner = Runner(tmp_path / "rust", venue, binary)
    (runner.credentials / "healthcheck-url").write_text(f"{CHECK_URL}\n")
    (runner.state / "marks").mkdir(mode=0o555)  # no podrá sellar: se sabe al arrancar
    path = CHECK_URL.removeprefix("https://hc-ping.com")
    runner.start()
    try:
        wait_for(lambda: venue.posts)
        assert processes_with([path]) == []
        wait_for(lambda: runner.writing().count(b"mark") > 3)  # y graba igual
        assert runner.stop() == 1 and len(runner.left()) == 1
    finally:
        (runner.state / "marks").chmod(0o755)
    ((where, why),) = venue.posts
    assert where == f"{path}/fail" and why.startswith("cannot link from marks-tmp/")
    assert path[1:] not in runner.said() + runner.argv.read_text()
    assert runner.seal().returncode == 0 and len(runner.sealed()) == 1  # arreglado, sale


@pytest.mark.slow  # 5 min y medio: lo que tarda el primer aviso bueno
def test_no_good_ping_while_something_is_unsealed(binary: Path, tmp_path: Path) -> None:
    left_s = 3600 - time.time() % 3600
    if left_s < 400:  # el cambio de hora traería otros avisos
        time.sleep(left_s + 1)
    runners = {}
    for name in ("fine", "stuck"):
        folder = tmp_path / name
        folder.mkdir()
        runner = Runner(folder / "rust", Venue(folder, steady(every=1.0)), binary)
        (runner.credentials / "healthcheck-url").write_text(f"{CHECK_URL}\n")
        (runner.state / "marks").mkdir()
        (runner.state / "marks-tmp").mkdir()
        now = now_ms()  # lo que dejó uno muerto hace un momento
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(now // 1000))
        (runner.state / "marks-tmp" / f"{stamp}.000Z.7.jsonl").write_text(f'{{"t":{now}}}\n')
        runners[name] = runner
    marks = runners["stuck"].state / "marks"
    marks.chmod(0o555)
    try:
        for runner in runners.values():
            runner.start()
        wait_for(lambda: runners["fine"].venue.posts, timeout=330)
        time.sleep(10)
        path = CHECK_URL.removeprefix("https://hc-ping.com")
        assert runners["fine"].venue.posts == [(path, "ok")]
        # El otro ha grabado lo mismo, y no ha dicho que va bien.
        ((where, why),) = runners["stuck"].venue.posts
        assert where == f"{path}/fail" and "cannot seal" in why
        assert runners["stuck"].writing().count(b"mark") > 300
        assert runners["fine"].stop() == 0 and runners["stuck"].stop() == 1
    finally:
        marks.chmod(0o755)
    assert runners["stuck"].seal().returncode == 0 and len(runners["stuck"].sealed()) == 2


def test_one_at_a_time_in_a_folder_that_exists(binary: Path, tmp_path: Path) -> None:
    runner = Runner(tmp_path / "rust", Venue(tmp_path, steady()), binary).start()
    wait_for(lambda: runner.writing())
    other = runner.seal()
    assert other.returncode == 3 and "another one is recording the mark" in other.stderr
    assert runner.stop() == 0
    runner.state = tmp_path / "missing"
    missing = runner.seal()
    assert missing.returncode == 2 and "cannot record in" in missing.stderr
    assert not runner.state.exists()


PEAK = """
import resource, subprocess, sys
code = subprocess.run(sys.argv[1:], stdout=subprocess.DEVNULL).returncode
print(code, resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
"""


def test_the_biggest_hour_is_sealed_in_little_memory(binary: Path, tmp_path: Path) -> None:
    # 32 MB es el tope de una hora. El primero de Python la sellaba de una vez y caía en bucle.
    runner = Runner(tmp_path / "rust", Venue(tmp_path, steady()), binary)
    tmp = runner.state / "marks-tmp"
    tmp.mkdir()
    line = '{"t":%d,"mark":"64923.0","oracle":"64949.0","mid":"64922.5","premium":"-0.0004",'
    line += '"funding":"0.0000125","impact":["64922.0","64923.0"]}\n'
    with open(tmp / "big.jsonl", "w") as f:
        for n in range(225_000):
            f.write(line % (1_794_765_600_000 + n))
        assert f.tell() > 32_000_000
        f.write("\0" * 10_000_000)  # lo que deja un apagón
    cmd = [shutil.which("python3") or "python3", "-I", "-c", PEAK, *runner.command("--seal")]
    start = time.monotonic()
    done = subprocess.run(cmd, env=runner.env, capture_output=True, text=True, check=True)
    code, peak = map(int, done.stdout.split())
    print(f"peak {peak} kB in {time.monotonic() - start:.1f} s")
    assert code == 0 and len(runner.lines()) == 225_000
    assert peak < 20_000, f"{peak} kB"


def test_a_server_that_never_stops_does_not_fill_its_memory(binary: Path, tmp_path: Path) -> None:
    # Los mensajes más grandes que admite, de lo que más ocupa al leerlo, tan deprisa como pueda.
    bomb = frame(TEXT, b"[" + b'{"a":0},' * 8190 + b"0]")
    garbage = frame(TEXT, b"x" * 100) * 500
    venue = Venue(tmp_path, [SUBSCRIBED, *([bomb, garbage, price(0)] * 3000)])
    runner = Runner(tmp_path / "rust", venue, binary).start()
    wait_for(lambda: b'"ev":"paused"' in runner.writing()[-2000:], timeout=60)
    status = Path(f"/proc/{runner.pid}/status").read_text()
    peak = int(status.split("VmHWM:")[1].split()[0])
    print(f"peak {peak} kB")
    assert runner.stop() == 0 and peak < 24_000, f"{peak} kB"
    size = sum(len(gzip.decompress(data)) for data in runner.sealed().values())
    assert 32_000_000 < size < 32_010_000
    assert len(runner.said().splitlines()) < 40
