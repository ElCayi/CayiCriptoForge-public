"""El grabador de velas en Rust (server/cayi-recorder), con el binario de Nix de punta a punta.

Lo que graba pasa por `hl-send.sh` y por la ingesta del PC, que es quien lo juzga. Lo de cada pieza,
y las pasadas de una semana, en los tests del propio crate, que corre `nix build`.
"""

import fcntl
import gzip
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.data import crosscheck, extras, recorded, servers
from cayiforge.data.bars import INTERVALS
from pull_fakes import MIN, ROOT, Pc, gz, step_of
from recorder_fakes import (
    CHECK_URL,
    EXTRAS_URL,
    HOUR,
    META,
    SCHEDULE,
    Api,
    Recorder,
    build,
    candles_on_server,
    now_ms,
    pull_clean,
)
from smtp_fake import processes_with

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("nix", "curl", "openssl")),
    reason="needs nix, curl and openssl",
)
SERIES = [*(f"candles/{i}" for i in INTERVALS), "funding", "meta", "fees"]


@pytest.fixture(scope="session")
def binary() -> Path:
    return build()


@pytest.fixture
def pc(tmp_path: Path) -> Pc:
    """El PC; su `state` es la carpeta del servidor, donde graba el binario."""
    return Pc(tmp_path)


@pytest.fixture
def api(tmp_path: Path) -> Iterator[Api]:
    api = Api(tmp_path)
    yield api
    api.close()


@pytest.fixture
def recorder(binary: Path, tmp_path: Path, pc: Pc, api: Api) -> Recorder:
    # Si la hora cambia entre dos pasadas toca otra vez el funding, y las cuentas serían otras.
    left_s = 3600 - time.time() % 3600
    if left_s < 25:
        time.sleep(left_s)
    return Recorder(binary, tmp_path, pc.state, api)


def in_pc(pc: Pc) -> dict[str, bytes]:
    """Lo grabado que ya está en el PC, por su nombre."""
    north = pc.archive / "north"
    return {str(p.relative_to(north)): p.read_bytes() for p in north.rglob("*.json.gz")}


def test_what_it_records_enters_the_pc_without_a_single_warning(
    recorder: Recorder, pc: Pc, api: Api
) -> None:
    recorded_before(pc, api)
    for _ in range(3):
        done = recorder.run()
        assert (done.returncode, done.stderr) == (0, ""), done.stderr
    sealed = recorder.sealed()
    kinds = [name.rsplit("/", 1)[0] for name in sealed]
    # El funding, 1200 horas en tres páginas; él, las reglas y las comisiones, solo la primera vez.
    counts = {kind: kinds.count(kind) for kind in SERIES}
    assert counts == {**dict.fromkeys(SERIES, 4), "meta": 1, "fees": 1}
    line = pull_clean(pc, api.market)
    assert in_pc(pc) == sealed
    assert {name.split("/")[1] for name in line["verified"]} == set(INTERVALS)

    before = set(sealed)
    for _ in range(2):
        assert recorder.run().returncode == 0
    line = pull_clean(pc, api.market)
    new = recorder.sealed().keys() - before
    assert len(new) == 14 and {name for name, _, _ in line["added"]} == new
    assert recorder.leftovers() == set()
    # Todo, tal cual lo dio la API.
    name = next(n for n in sealed if n.startswith("meta/"))
    assert json.loads(gzip.decompress(sealed[name])) == META
    name = next(n for n in sealed if n.startswith("fees/"))
    assert json.loads(gzip.decompress(sealed[name])) == {"feeSchedule": SCHEDULE}


def test_it_goes_on_from_what_an_older_pass_recorded(recorder: Recorder, pc: Pc, api: Api) -> None:
    # Una pasada de hace dos días y pico, ya traída al PC: hoy toca pedir de todo.
    then = now_ms() // 1000 * 1000 - 50 * HOUR
    stamp = f"{pd.Timestamp(then, unit='ms', tz='UTC'):{recorded.END_FORMAT}}"
    for i in INTERVALS:
        rows = api.market.candles(i, then - 80 * step_of(i), then, then)
        pc.on_server(f"candles/{i}/{stamp}.json.gz", gz(rows))
    paid = api.market.funding(then - 5 * HOUR, then)
    pc.on_server(f"funding/{stamp}.json.gz", gz(paid))
    pc.on_server(f"meta/{stamp}.json.gz", gz(META))
    pc.on_server(f"fees/{stamp}.json.gz", gz({"feeSchedule": SCHEDULE}))
    api.rows = 4000
    old = recorder.sealed()
    done = recorder.run()
    assert (done.returncode, done.stderr) == (0, ""), done.stderr
    starts = {r["req"]["interval"]: r["req"]["startTime"] for r in api.requests if "req" in r}
    for i in INTERVALS:
        overlap = 60 if i in ("1m", "5m", "15m") else 6
        assert starts[i] == then // step_of(i) * step_of(i) - overlap * step_of(i)
    (asked,) = (r for r in api.requests if r["type"] == "fundingHistory")
    assert asked["startTime"] == paid[-1]["time"] - 2 * HOUR
    sealed = recorder.sealed()
    assert len(sealed) == 20 and sealed.items() >= old.items()
    pull_clean(pc, api.market)
    assert in_pc(pc) == sealed


def test_it_checks_with_the_limits_of_the_pc() -> None:
    text = (ROOT / "server" / "cayi-recorder" / "src" / "contract.rs").read_text()
    found = re.findall(r"^(?:pub )?const (\w+): \w+ = ([\d_ *]+);", text, re.MULTILINE)
    rust = {name: eval(value) for name, value in found}  # noqa: S307 (solo cifras y `*`)
    assert rust == {
        "MAX_NUMBER_CHARS": recorded.MAX_NUMBER_CHARS,
        "MAX_TRADES": recorded.MAX_TRADES,
        "API_ROWS": recorded.API_ROWS,
        "API_LAG_MS": recorded.API_LAG / pd.Timedelta("1ms"),
        "MAX_ROWS": recorded.MAX_ROWS,
        "MAX_FUNDING_ROWS": extras.MAX_FUNDING_ROWS,
        "SETTLE_MS": crosscheck.SETTLE / pd.Timedelta("1ms"),
        "REQUEST_DELAY_MS": crosscheck.REQUEST_DELAY / pd.Timedelta("1ms"),
        "FUNDING_SINCE_MS": extras.FUNDING_SINCE_MS,
        # Estos dos no son límites del PC, sino la historia de Hyperliquid (docs/datos.md).
        "FUNDING_HOURLY_MS": pd.Timestamp("2023-06-08").value // 10**6,
        "CANDLES_SINCE_MS": pd.Timestamp("2020-08-19").value // 10**6,
    }
    steps = re.findall(r'^    interval\("(\w+)", (\d+), \d+\),$', text, re.MULTILINE)
    assert [(name, int(minutes) * MIN) for name, minutes in steps] == [
        (name, step_of(name)) for name in servers.NORTH.intervals
    ]
    text = (ROOT / "server" / "cayi-recorder" / "src" / "store.rs").read_text()
    assert f"MAX_FILE_BYTES: usize = {recorded.MAX_FILE_BYTES:_};" in text
    assert f"MAX_RESPONSE_BYTES: usize = {recorded.MAX_JSON_BYTES:_};" in text


def recorded_before(pc: Pc, api: Api) -> dict[str, bytes]:
    """Deja en el servidor lo de una pasada anterior; lo devuelve por su nombre.

    Las velas, de hace un cuarto de hora. Sin ellas, la pasada pide ventanas enteras, que la API
    falsa no tiene, y cuentan enteras en el peso de su minuto. Y el primer pago de funding de los
    que tiene: sin él lo pediría desde 2023.
    """
    then = now_ms() // 1000 * 1000 - 15 * MIN
    stamp = f"{pd.Timestamp(then, unit='ms', tz='UTC'):{recorded.END_FORMAT}}"
    funding = gz(api.market.funding(api.paid_from, api.paid_from + HOUR))
    pc.on_server(f"funding/{stamp}.json.gz", funding)
    return candles_on_server(pc, api.market, then) | {f"funding/{stamp}.json.gz": funding}


def bad_responses(now: int) -> list[dict[str, bytes]]:
    """Respuestas que el PC rechaza, por lo que las pide el grabador: cada grupo, una pasada."""
    minute = now // MIN * MIN

    def candle(i: str = "1m", **changes: object) -> dict:
        step = step_of(i)
        t = now // step * step
        return {"t": t, "T": t + step - 1, "s": "BTC", "i": i, "o": "1.0", "c": "2.0", "h": "3.0",
                "l": "0.5", "v": "0.1", "n": 3} | changes  # fmt: skip

    pay = {"coin": "BTC", "fundingRate": "0.0000125", "premium": "0.0", "time": now // HOUR * HOUR}
    ahead = minute + 10 * MIN
    groups: list[dict[str, object]] = [
        {
            "1m": b"<html>", "5m": [], "15m": {"error": "x"}, "30m": [candle("1h")],
            "1h": [candle("1h", s="ETH")], "4h": [candle("4h", l="0.0")],
            "1d": [candle("1d"), candle("1d")],
            "fundingHistory": [], "meta": [META], "userFees": SCHEDULE,
        },
        {
            "1m": [candle(t=ahead, T=ahead + MIN - 1)], "5m": [candle("5m", o="0.4")],
            "15m": [candle("15m", c="3.1")], "30m": [candle("30m", v=0.1)],
            "1h": [candle("1h", n=-1)], "4h": [candle("4h", T=1)], "1d": [candle("1d", h="1e9")],
            "fundingHistory": [pay, pay], "meta": META | {"universe": []},
            "userFees": {"feeSchedule": SCHEDULE | {"add": 0.1}},
        },
        {
            "1m": [candle(t=minute - 9 * 24 * HOUR, T=minute - 9 * 24 * HOUR + MIN - 1)],
            "5m": json.dumps([candle("5m")]).encode()[:-1], "15m": b"[" * 1_000_000,
            "30m": [candle("30m", t=1.5)], "1h": [1], "4h": [candle("4h", v="1" * 33)],
            "1d": b'[{"\xff": 1}]',
            "fundingHistory": [pay | {"coin": "ETH"}], "meta": b"{}",
            "userFees": {"feeSchedule": {"cross": "0.1", "add": "0.1"}},
        },
        {
            "fundingHistory": [pay | {"time": now + 3 * HOUR}],
            "meta": META | {"universe": META["universe"] * 2}, "userFees": b"null",
        },
        {"fundingHistory": [pay | {"premium": None}], "meta": META | {"marginTables": None}},
        {"fundingHistory": {"error": "busy"}, "meta": b"[" * 100_000},
    ]  # fmt: skip
    return [
        {what: r if isinstance(r, bytes) else json.dumps(r).encode() for what, r in group.items()}
        for group in groups
    ]


@pytest.mark.parametrize("group", range(6))
def test_what_the_pc_refuses_is_never_sealed(
    recorder: Recorder, pc: Pc, api: Api, group: int
) -> None:
    before = recorded_before(pc, api)
    api.instead = bad_responses(now_ms())[group]
    done = recorder.run()
    assert done.returncode == 1
    sealed = {name.split("/")[-2] for name in recorder.sealed().keys() - before.keys()}
    end = pd.Timestamp.now(tz="UTC").floor("s")
    for what, body in api.instead.items():
        folder = {"fundingHistory": "funding", "userFees": "fees"}.get(what, what)
        assert folder not in sealed and f"{folder}: NOT RECORDED: " in done.stderr
        # Y es verdad que el PC no lo aceptaría.
        name, data = f"{folder}/x.json.gz", gzip.compress(body)
        if folder in INTERVALS:
            with pytest.raises(recorded.Suspicious):
                recorded.check_file(data, name, INTERVALS[folder], end, end)
        else:
            assert extras.check_extra(folder, data, name, end) is not None
    assert len(sealed) == 10 - len(api.instead)  # lo demás, sí
    assert recorder.leftovers() == set()


def test_killed_anywhere_it_loses_nothing(recorder: Recorder, pc: Pc, api: Api) -> None:
    # Cada programa que lanza (stat, curl y gzip) mata al binario la enésima vez: las impares, antes
    # de hacer lo suyo, y las pares, después. Son todos los puntos entre pedir y sellar en los que
    # espera a otro; los de dentro, entre dos llamadas al sistema, se miraron a mano con strace.
    count, at = pc.tmp / "count", pc.tmp / "at"
    for tool in ("curl", "gzip", "stat"):
        real = shutil.which(tool)
        if tool == "curl":  # el que lleva a la API falsa
            real = str((api.bin / tool).rename(api.bin / "real-curl"))
        kill = f"(($(< {count}) == $(< {at}))) && kill -9 $PPID"
        lines = [
            f"n=$(($(< {count}) + 1)); echo $n > {count}",
            f"if ((n % 2)); then {kill}; fi",
            f'{real} "$@"; status=$?',
            f"if ((n % 2 == 0)); then {kill}; fi",
            "exit $status",
        ]
        api.tool(tool, "\n".join(lines))
    # Lo del grabador del mark, en la misma carpeta, no es suyo: ni lo sella ni lo limpia.
    others = {recorder.state / "marks-tmp" / name: b"mark\n" for name in ("x.jsonl", "x.gz.part")}
    (recorder.state / "marks-tmp").mkdir()
    for path, data in others.items():
        path.write_bytes(data)
    kept = recorded_before(pc, api)
    killed = 0
    for n in range(1, 200):
        count.write_text("0")
        at.write_text(str(n))
        done = recorder.run()
        sealed = recorder.sealed()
        assert sealed.items() >= kept.items()  # nada sellado cambia ni se va
        for name in sealed.keys() - kept.keys():
            check_as_the_pc(name, sealed[name])
        kept = sealed
        if done.returncode == 0:
            break
        assert done.returncode == -signal.SIGKILL, done.stderr
        killed += 1
    assert killed > 30 and recorder.leftovers() == set()
    assert {path: path.read_bytes() for path in (recorder.state / "marks-tmp").iterdir()} == others
    pull_clean(pc, api.market)
    assert in_pc(pc) == kept


def check_as_the_pc(name: str, data: bytes) -> None:
    """Pasa a un archivo sellado las comprobaciones de la ingesta."""
    folder, end = name.split("/")[-2], recorded.end_time(name)
    if folder in INTERVALS:
        recorded.check_file(data, name, INTERVALS[folder], end, end)
    else:
        assert extras.check_extra(folder, data, name, end) is None


def test_a_hole_is_told_at_once_and_until_it_is_heard(recorder: Recorder, pc: Pc, api: Api) -> None:
    (recorder.credentials / "healthcheck-url").write_text(CHECK_URL)
    path = CHECK_URL.removeprefix("https://hc-ping.com")
    # Diez horas parado. Al volver, y las dos veces que se piden, faltan dos horas de en medio.
    then = now_ms() // 1000 * 1000 - 10 * HOUR
    candles_on_server(pc, api.market, then)
    stamp = f"{pd.Timestamp(then, unit='ms', tz='UTC'):{recorded.END_FORMAT}}"
    pc.on_server(f"funding/{stamp}.json.gz", gz(api.market.funding(then - 5 * HOUR, then)))
    api.rows, now = 4000, now_ms()
    rows = api.market.candles("1m", then // MIN * MIN - 60 * MIN, now, now)  # con su solape
    hole = [c for c in rows if not now - 6 * HOUR < c["t"] < now - 4 * HOUR]
    lost = len(rows) - len(hole)
    api.instead = {"1m": json.dumps(hole).encode()}
    api.ping_status = 503  # y el aviso no llega
    done = recorder.run()
    said = f"1m: recorded, but the API did not give {lost} of the candles asked for, asked twice"
    assert done.returncode == 1 and said in done.stderr
    assert [r["req"]["interval"] for r in api.requests if "req" in r].count("1m") == 2
    # La siguiente va bien, y nadie vuelve a pedir esas velas: tiene que decirlo ella.
    api.instead, api.ping_status = {}, 200
    later = recorder.run()
    assert (later.returncode, later.stderr) == (0, "")
    assert recorder.run().returncode == 0
    assert api.pings == [(f"{path}/fail", said)] * 2 + [(path, "ok")]
    got = {c["t"] for name, data in recorder.sealed().items() if name.startswith("candles/1m/")
           for c in json.loads(gzip.decompress(data))}  # fmt: skip
    assert len({c["t"] for c in rows} - got) == lost
    pull_clean(pc, api.market)

    # La receta del README las recupera, y el PC la admite como una pasada más.
    readme = (ROOT / "server" / "cayi-recorder" / "README.md").read_text()
    (recipe,) = re.findall(r"```bash\n(D=.*?)```", readme, re.DOTALL)
    recipe = recipe.replace("D=/var/lib/hl-recorder", f"D={shlex.quote(str(recorder.state))}")
    api.rows = recorded.API_ROWS

    def follow() -> subprocess.CompletedProcess[str]:
        time.sleep(1)  # otro segundo, otro nombre
        cmd = ["bash", "-c", recipe]
        return subprocess.run(cmd, env=recorder.env, capture_output=True, text=True, check=False)

    # Con una respuesta corta no pone nada.
    now, before = now_ms(), recorder.sealed()
    short = api.market.candles("1m", now - 4980 * MIN, now, now)
    api.instead = {"1m": json.dumps(short).encode()}
    assert follow().stdout == f"{len(short)} candles\n" and recorder.sealed() == before
    api.instead = {}
    by_hand = follow()
    assert re.fullmatch(r"5000 candles\nsealed \d{8}T\d{6}Z\.json\.gz\n", by_hand.stdout), by_hand
    assert recorder.run().returncode == 0
    got = {c["t"] for name, data in recorder.sealed().items() if name.startswith("candles/1m/")
           for c in json.loads(gzip.decompress(data))}  # fmt: skip
    assert {c["t"] for c in rows} <= got
    pull_clean(pc, api.market)


@pytest.mark.parametrize("what", ["1m", "fundingHistory"])
@pytest.mark.parametrize("sealed", [False, True])
def test_killed_around_sealing_a_hole_it_tells_only_what_is_lost(
    recorder: Recorder, pc: Pc, api: Api, what: str, sealed: bool
) -> None:
    (recorder.credentials / "healthcheck-url").write_text(CHECK_URL)
    path = CHECK_URL.removeprefix("https://hc-ping.com")
    then = now_ms() // 1000 * 1000 - 10 * HOUR
    candles_on_server(pc, api.market, then)
    stamp = f"{pd.Timestamp(then, unit='ms', tz='UTC'):{recorded.END_FORMAT}}"
    pc.on_server(f"funding/{stamp}.json.gz", gz(api.market.funding(then - 5 * HOUR, then)))
    api.rows, now = 4000, now_ms()
    candles = api.market.candles("1m", then // MIN * MIN - 60 * MIN, now, now)
    paid = api.market.funding(then - 2 * HOUR, now)
    rows = {
        "1m": [c for c in candles if not now - 6 * HOUR < c["t"] < now - 4 * HOUR],
        "fundingHistory": paid[:3] + paid[-1:],
    }
    api.instead = {what: json.dumps(rows[what]).encode()}
    # En cuanto está apuntado, lo mata lo primero que lance: el gzip con el que iba a sellarlo o, si
    # ya lo ha sellado, el curl siguiente.
    tool, lost = "curl" if sealed else "gzip", "lost" if what == "1m" else "lost-extras"
    real = shutil.which(tool)
    if sealed:
        real = str((api.bin / tool).rename(api.bin / "real-curl"))
    lost_path = shlex.quote(str(recorder.state / "tmp" / lost))
    api.tool(tool, f'[[ -s {lost_path} ]] && kill -9 $PPID\nexec {real} "$@"')
    assert recorder.run().returncode == -signal.SIGKILL
    folder = "candles/1m/" if what == "1m" else "funding/"
    assert len([n for n in recorder.sealed() if n.startswith(folder)]) == 1 + sealed
    assert (recorder.state / "tmp" / lost).stat().st_size > 0 and api.pings == []
    # La siguiente va bien. Si no llegó a sellarse trae lo que faltaba, y no hay nada que decir.
    api.instead = {}
    api.tool(tool, f'exec {real} "$@"')
    done = recorder.run()
    assert (done.returncode, done.stderr) == (0, "")
    ((where, why),) = api.pings
    if sealed:
        name = "1m" if what == "1m" else "funding"
        assert where == f"{path}/fail" and why.startswith(f"{name}: recorded, but the API did not")
    else:
        assert (where, why) == (path, "ok")
    pull_clean(pc, api.market)


def test_with_any_umask_the_pc_can_fetch_it(recorder: Recorder, pc: Pc, api: Api) -> None:
    # Las carpetas que falten las crea él: aquí, las de 1m, `meta`, `fees` y `tmp`.
    recorded_before(pc, api)
    shutil.rmtree(recorder.state / "candles" / "1m")
    before = os.umask(0o077)
    try:
        assert recorder.run().returncode == 1  # la API falsa no tiene la ventana entera
    finally:
        os.umask(before)
    modes = {
        p: p.stat().st_mode & 0o777 for p in recorder.state.rglob("*") if p.parent.name != "tmp"
    }
    assert {modes[p] for p in modes if p.is_dir()} == {0o755}
    assert {modes[p] for p in modes if p.is_file()} == {0o644}


def test_tells_healthchecks_how_it_went_and_nobody_the_url(
    recorder: Recorder, pc: Pc, api: Api
) -> None:
    recorded_before(pc, api)
    (recorder.credentials / "healthcheck-url").write_text(f"{CHECK_URL}\n")
    path = CHECK_URL.removeprefix("https://hc-ping.com")
    seen: list[str] = []
    api.on_ping = lambda: seen.extend(processes_with([path]))
    done = recorder.run()
    assert done.returncode == 0 and api.pings == [(path, "ok")]
    api.instead = {"5m": b"[]", "meta": b'"\\'}
    # Una pasada mala suelta no dice nada; la segunda seguida, `/fail`.
    alone = recorder.run()
    assert alone.returncode == 1 and len(api.pings) == 1
    assert "healthcheck: no ping" in alone.stdout
    failed = recorder.run()
    assert failed.returncode == 1 and api.pings[1][0] == f"{path}/fail"
    assert api.pings[1][1].startswith("5m: NOT RECORDED: an empty list")
    # Un aviso que no llega no cambia cómo fue la grabación, y su error no enseña la URL.
    api.instead, api.ping_status = {}, 404
    unheard = recorder.run()
    assert unheard.returncode == 0 and "healthcheck: ping failed: curl failed" in unheard.stderr
    assert len(api.pings) == 3 and seen == []
    # Y tras una buena, la cuenta empieza otra vez.
    api.instead = {"5m": b"[]"}
    assert recorder.run().returncode == 1 and len(api.pings) == 3
    said = "".join(d.stdout + d.stderr for d in (done, alone, failed, unheard))
    assert path[1:] not in said + api.argv.read_text()


def test_what_is_not_urgent_has_its_own_check(recorder: Recorder, pc: Pc, api: Api) -> None:
    recorded_before(pc, api)
    (recorder.credentials / "healthcheck-url").write_text(CHECK_URL)
    extras_url = recorder.credentials / "healthcheck-url-extras"
    extras_url.write_text(EXTRAS_URL)
    candles, extras = (url.removeprefix("https://hc-ping.com") for url in (CHECK_URL, EXTRAS_URL))
    seen: list[str] = []
    api.on_ping = lambda: seen.extend(processes_with([candles, extras]))

    def told() -> list[tuple[str, str]]:
        """Hace una pasada y devuelve los avisos: la ruta, y de qué va."""
        api.pings.clear()
        done = recorder.run()
        said.append(done.stdout + done.stderr)
        return [(path, why.partition(":")[0]) for path, why in api.pings]

    said: list[str] = []
    # Hyperliquid cambia la forma de `userFees`, y sin que nadie lo arregle falla 1m: se nota.
    api.instead = {"userFees": b'{"feeSchedule": {"taker": "0.00045", "tiers": {}}}'}
    assert told() == [(candles, "ok")]
    assert told() == [(candles, "ok"), (f"{extras}/fail", "fees")]
    api.instead["1m"] = b"[]"
    assert told() == [(f"{extras}/fail", "fees")]
    assert told() == [(f"{candles}/fail", "1m"), (f"{extras}/fail", "fees")]
    api.instead = {}
    assert told() == [(candles, "ok"), (extras, "ok")]
    assert not any("goes to the one of the candles" in text for text in said)
    # El disco es de todos, aunque de lo que no corre prisa ya no tocara pedir nada.
    api.tool("stat", "echo 40000 4096")
    assert told() == []
    assert told() == [(f"{candles}/fail", "1m"), (f"{extras}/fail", "the whole pass")]
    (api.bin / "stat").unlink()
    # Sin su URL, o con una que no vale o es la otra, nada se calla: va todo al de las velas.
    for url in ("", "https://elsewhere.example/a", CHECK_URL):
        extras_url.write_text(url)
        assert told() == [(candles, "ok")]
        assert said[-1].count("everything goes to the one of the candles") == 1
    # Y al revés: sin la de las velas, o con una mal pegada, lo suyo llega al otro.
    extras_url.write_text(EXTRAS_URL)
    for url in ("", "https://elsewhere.example/a"):
        (recorder.credentials / "healthcheck-url").write_text(url)
        assert told() == [(extras, "ok")]
        assert said[-1].count("everything goes to the other") == 1
        api.instead = {"1m": b"[]"}
        assert told() == []
        assert told() == [(f"{extras}/fail", "1m")]
        api.instead = {}
    (recorder.credentials / "healthcheck-url").write_text(CHECK_URL)
    # También que la carpeta no sirva, que es de los dos.
    api.pings.clear()
    assert recorder.run("candles", "--dir", str(pc.tmp / "missing")).returncode == 2
    assert [path for path, _ in api.pings] == [f"{candles}/fail", f"{extras}/fail"]
    assert seen == []
    assert not any(url[1:] in "".join(said) + api.argv.read_text() for url in (candles, extras))


def test_without_a_good_url_it_records_and_pings_nobody(
    recorder: Recorder, pc: Pc, api: Api
) -> None:
    recorded_before(pc, api)
    done = recorder.run()
    assert done.returncode == 0 and "healthcheck: no URL, no ping" in done.stdout
    secret = "https://elsewhere.example/0f5c2a6e"
    (recorder.credentials / "healthcheck-url").write_text(secret)
    done = recorder.run()
    assert done.returncode == 0 and "is not an hc-ping.com URL" in done.stderr
    assert secret not in done.stderr and api.pings == []


def test_one_pass_at_a_time(recorder: Recorder, pc: Pc, api: Api) -> None:
    recorded_before(pc, api)
    (recorder.credentials / "healthcheck-url").write_text(CHECK_URL)
    assert recorder.run().returncode == 0
    before, asked = recorder.sealed(), len(api.requests)
    with open(recorder.state / "tmp" / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = recorder.run()
    # Sale sin pedir nada ni avisar: ya avisará la que está en marcha.
    assert done.returncode == 3 and "another pass is recording" in done.stderr
    assert (len(api.requests), len(api.pings), recorder.sealed()) == (asked, 1, before)


def test_does_not_write_on_an_almost_full_disk(recorder: Recorder, api: Api) -> None:
    api.tool("stat", "echo 40000 4096")
    done = recorder.run()
    assert done.returncode == 1 and recorder.sealed() == {} and api.requests == []
    assert "1m: NOT RECORDED: only 163840000 bytes free, below 200000000" in done.stderr


@pytest.mark.parametrize("skew_s", [-3600, 120])
def test_does_not_record_with_a_wrong_clock(
    recorder: Recorder, pc: Pc, api: Api, skew_s: int
) -> None:
    before = recorded_before(pc, api)
    api.skew_s = skew_s
    done = recorder.run()
    assert done.returncode == 1 and recorder.sealed() == before
    assert done.stderr.count("s off the API's Date") == len(SERIES)


def test_needs_its_folder_and_says_how_it_is_used(
    recorder: Recorder, api: Api, tmp_path: Path
) -> None:
    (recorder.credentials / "healthcheck-url").write_text(CHECK_URL)
    missing = tmp_path / "missing"
    done = recorder.run("candles", "--dir", str(missing))
    assert done.returncode == 2 and "cannot record in" in done.stderr and not missing.exists()
    assert [path.rsplit("/", 1)[1] for path, _ in api.pings] == ["fail"]
    recorder.state.chmod(0o555)  # sin tmp/ y sin permiso para crearla
    try:
        assert recorder.run().returncode == 2
    finally:
        recorder.state.chmod(0o755)
    for args in (["candles"], ["mark"], ["candles", "--dir"], ["--dir", str(recorder.state)]):
        done = recorder.run(*args)
        assert done.returncode == 2 and "usage: cayi-recorder" in done.stderr
    assert api.requests == [] and len(api.pings) == 2


PEAK = """
import resource, subprocess, sys
done = subprocess.run(sys.argv[1:], stdout=subprocess.DEVNULL)
print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
"""


def peak_kb(recorder: Recorder) -> tuple[int, str]:
    """Hace una pasada y devuelve el pico de memoria del mayor de sus procesos y su stderr.

    La lanza un Python recién abierto: un hijo de este hereda en su cuenta el pico de pytest.
    """
    cmd = [sys.executable, "-I", "-c", PEAK, recorder.binary, "candles", "--dir", recorder.state]
    done = subprocess.run(cmd, env=recorder.env, capture_output=True, text=True, check=True)
    return int(done.stdout), done.stderr


def test_the_worst_answer_does_not_fill_its_memory(recorder: Recorder, pc: Pc, api: Api) -> None:
    recorded_before(pc, api)
    # La unidad tendrá 64 MB para el binario y el programa que lance.
    now = now_ms()
    most = recorded.MAX_JSON_BYTES
    # La mayor que admite: velas buenas, con una clave de más hasta los ocho megas.
    rows = [
        c | {"x": os.urandom(640).hex()}
        for c in api.market.candles("1m", now - 4990 * MIN, now, now)
    ]
    big = json.dumps(rows).encode()
    assert 0.8 * most < len(big) <= most
    api.instead = {
        "1m": big,
        "5m": b"[" + b'{"a":0},' * (most // 8 - 1) + b"0]",  # como `Value`, unos 600 MB
        "15m": b"0" * (most + 1),
        "meta": b'{"a":[' + b'{"a":0},' * 30_000 + b"0]}",  # lo mismo, hasta su tope
        "userFees": b"[" + b'{"a":0},' * (most // 8 - 1) + b"0]",
    }
    peak, said = peak_kb(recorder)
    print(f"peak {peak} kB")
    assert "15m: NOT RECORDED: response larger than 8000000 bytes" in said
    assert "fees: NOT RECORDED: the response is" in said and "1m: NOT" not in said, said
    assert peak < 40_000, f"{peak} kB"


def test_a_year_of_files_does_not_use_more_memory(recorder: Recorder, pc: Pc, api: Api) -> None:
    recorded_before(pc, api)
    api.rows = recorded.API_ROWS
    folder = recorder.state / "candles" / "1m"
    for path in folder.iterdir():
        path.unlink()
    first = pd.Timestamp("2025-12-01", tz="UTC")
    for n in range(35_000):
        (folder / f"{first + n * pd.Timedelta('15min'):{recorded.END_FORMAT}}.json.gz").touch()
    peak, said = peak_kb(recorder)
    print(f"peak {peak} kB")
    assert "1m: asking for the whole window" in said  # el último, vacío, no se entiende
    assert "NOT RECORDED" not in said and peak < 25_000, f"{peak} kB"
