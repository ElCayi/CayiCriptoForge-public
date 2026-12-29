"""Los scripts de las alarmas en el servidor (server/cayi-alarms), en lo que se prueba sin root.

`fetch.sh` con un curl falso en el PATH: qué pide (y que un `want/` malicioso no cambia más que
el `startTime`), dónde y cómo guarda lo que el vivo lee, el ping de Healthchecks sin la URL en
ningún argumento y la poda. `record-cycle.sh`, la línea que lee `fetch.sh`. Y la limpieza de `uv
export` para el venv (scripts/alarms_requirements.py). Lo que necesita systemd y root (unidades,
usuarios, permisos) se probó en un contenedor de Debian 13 (docs/servidor.md, "Las alarmas").
"""

import gzip
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pandas as pd
import pytest

import alarms_requirements
from alarms_host import checkout
from cayiforge.alarms import live
from cayiforge.data import recorded
from cayiforge.data.bars import INTERVALS

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server" / "cayi-alarms"
FETCH = SERVER / "fetch.sh"
INSTRUMENT = "BTC-USD-PERP.HYPERLIQUID"
STEP_4H = 4 * 3_600_000
URL = "https://hc.example/0f5e1a6c-secret-uuid"

# Un curl falso: apunta en una línea JSON lo que recibe (también lo que lee de su --config) y, si
# la URL es la de Hyperliquid, deja la respuesta de $FAKE_RESPONSE (o, en la petición n-ésima de
# la pasada, la de $FAKE_RESPONSE.n si existe) y una cabecera con el Date.
FAKE_CURL = """\
import json, os, sys, time
args = sys.argv[1:]
seen = {"argv": args, "env": dict(os.environ)}
out = hdr = None
i = 0
while i < len(args):
    a = args[i]
    if a in ("--output", "--dump-header", "--data-raw", "--config"):
        value = args[i + 1]
        if a == "--output": out = value
        if a == "--dump-header": hdr = value
        if a == "--data-raw": seen["data"] = value
        if a == "--config": seen["config"] = open(value).read()
        i += 2
        continue
    if a.startswith("https://"): seen["url"] = a
    i += 1
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(seen) + "\\n")
if "hyperliquid" in seen.get("url", ""):
    with open(os.environ["FAKE_LOG"]) as f:
        n = sum("hyperliquid" in json.loads(line).get("url", "") for line in f)
    response = os.environ["FAKE_RESPONSE"]
    if os.path.exists(f"{response}.{n}"):
        response = f"{response}.{n}"
    with open(response, "rb") as src, open(out, "wb") as dst:
        dst.write(src.read())
    skew = float(os.environ.get("FAKE_SKEW", "0"))
    date = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + skew))
    with open(hdr, "w") as h:
        h.write(f"HTTP/1.1 200 OK\\r\\nDate: {date}\\r\\n\\r\\n")
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


def candles(last_open: int, count: int = 10, step: int = STEP_4H, bar: str = "4h") -> list[dict]:
    """Construye `count` velas como las da la API, la última abierta en `last_open` (ms)."""
    return [
        {
            "t": t,
            "T": t + step - 1,
            "s": "BTC",
            "i": bar,
            "o": "48000.0",
            "c": "48010.0",
            "h": "48100.0",
            "l": "47900.0",
            "v": "12.5",
            "n": 40,
        }  # fmt: skip
        for t in range(last_open - (count - 1) * step, last_open + 1, step)
    ]


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """Un PATH con el curl falso delante, el registro de llamadas y una respuesta de 4h."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(f"#!{sys.executable}\n{FAKE_CURL}")
    curl.chmod(0o755)
    response = tmp_path / "response.json"
    boundary = time.time_ns() // 1_000_000 // STEP_4H * STEP_4H
    response.write_text(json.dumps(candles(boundary)))
    state = tmp_path / "state"
    (state / "seen").mkdir(parents=True)
    (state / "live" / "want").mkdir(parents=True)
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_LOG": str(tmp_path / "calls.jsonl"),
        "FAKE_RESPONSE": str(response),
        "STATE": str(state),
        "LANG": "C.UTF-8",
    }


def fetch(env: dict[str, str], **extra: str) -> tuple[subprocess.CompletedProcess, list[dict]]:
    """Lanza fetch.sh y devuelve su resultado y las llamadas a curl."""
    result = subprocess.run(["bash", str(FETCH), env["STATE"]], env={**env, **extra},
                            capture_output=True, text=True, check=False)  # fmt: skip
    log = Path(env["FAKE_LOG"])
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    log.unlink(missing_ok=True)
    return result, calls


def api_calls(calls: list[dict]) -> list[dict]:
    """Las peticiones a Hyperliquid, con su cuerpo leído."""
    return [{**c, "req": json.loads(c["data"])["req"]} for c in calls if "hyperliquid" in c["url"]]


def floor_4h() -> int:
    """Lo más viejo que cabe en una respuesta de 4h pedida ahora."""
    return (time.time_ns() // 1_000_000 // STEP_4H - (recorded.API_ROWS - 1)) * STEP_4H


def want(env: dict[str, str], text: str, bar: str = "4h") -> Path:
    """Escribe lo que el vivo pide para el par de `bar`."""
    path = Path(env["STATE"]) / "live" / "want" / f"{INSTRUMENT}-{bar}"
    path.write_text(text)
    return path


def test_a_pair_nobody_watches_is_not_asked_for(env: dict[str, str]) -> None:
    result, calls = fetch(env)
    assert result.returncode == 0, result.stderr
    assert calls == []


def test_it_asks_from_want_and_saves_what_the_live_reads(env: dict[str, str]) -> None:
    start = (time.time_ns() // 1_000_000 // STEP_4H - 20) * STEP_4H
    want(env, f"{start}\n")
    result, calls = fetch(env)
    assert result.returncode == 0, result.stderr
    [call] = api_calls(calls)
    assert call["url"] == "https://api.hyperliquid.xyz/info"
    assert call["req"]["coin"] == "BTC" and call["req"]["interval"] == "4h"
    assert call["req"]["startTime"] == start
    end = call["req"]["endTime"]
    assert abs(end - time.time() * 1000) < 10_000 and end % 1000 == 0
    # Reintenta dentro del minuto y nunca lee un .curlrc.
    assert call["argv"][0] == "-q" and "--retry" in call["argv"]
    # Donde lo busca el vivo, y pasa la misma comprobación que al leerlo.
    when = pd.Timestamp(end, unit="ms", tz="UTC")
    folder = Path(env["STATE"]) / "seen" / INSTRUMENT / "4h"
    saved = folder / f"{when:%Y%m%d}" / f"{when:%Y%m%dT%H%M%SZ}.json.gz"
    assert json.loads(gzip.decompress(saved.read_bytes())) == json.loads(
        Path(env["FAKE_RESPONSE"]).read_text()
    )
    [response] = list(live.responses(folder, INTERVALS["4h"], now_ms=end + 1000))
    assert response.problem is None and len(response.closed) == 9
    # Ya tiene la vela que abre en la última frontera: hasta la siguiente, no vuelve a pedir.
    _, again = fetch(env)
    assert api_calls(again) == []


def test_it_asks_again_until_the_next_candle_arrives(env: dict[str, str]) -> None:
    # En 4h, si la respuesta aún no trae la vela que abrió en la última frontera, la vela anterior
    # no consta como cerrada: pide otra vez al minuto siguiente.
    boundary = time.time_ns() // 1_000_000 // STEP_4H * STEP_4H
    Path(env["FAKE_RESPONSE"]).write_text(json.dumps(candles(boundary - STEP_4H)))
    want(env, f"{boundary - 20 * STEP_4H}\n")
    assert len(api_calls(fetch(env)[1])) == 1
    assert len(api_calls(fetch(env)[1])) == 1


@pytest.mark.parametrize(
    "text",
    [
        "abc",
        "1e9",
        "-14400000",
        "$(touch pwned)",
        "9" * 20,
        "",
        "12 34",
        "{start}x",
        "{future}",
        "{unaligned}",
    ],
)
def test_a_bad_want_only_asks_for_the_whole_window(env: dict[str, str], text: str) -> None:
    boundary = time.time_ns() // 1_000_000 // STEP_4H * STEP_4H
    want(env, text.format(start=boundary - 20 * STEP_4H, future=boundary + 10 * STEP_4H,
                          unaligned=boundary - 20 * STEP_4H + 1))  # fmt: skip
    result, calls = fetch(env)
    [call] = api_calls(calls)
    assert call["req"]["startTime"] == floor_4h()
    assert "asking for the whole window" in result.stderr
    assert not (Path(env["STATE"]).parent / "pwned").exists() and not Path("pwned").exists()


def test_a_start_older_than_the_window_asks_for_the_window_and_then_before_it(
    env: dict[str, str],
) -> None:
    # El vivo estuvo parado: no es un error. La segunda petición acaba donde empieza la primera
    # respuesta y llega, como mucho, a otra respuesta entera más atrás (diseño §2). En 1m, que es
    # donde cuenta: en 30m y más, lo de antes de la ventana tiene más de 90 días y se poda.
    step, got = 60_000, Path(env["STATE"]) / "seen" / ".fetch" / f"got-{INSTRUMENT}-1m"
    now = time.time_ns() // 1_000_000 // step * step
    floor = now - (recorded.API_ROWS - 1) * step
    first_open = floor + 3 * step  # lo que de verdad trae la primera
    first_body = candles(now + step, count=(now - first_open) // step + 2, step=step, bar="1m")
    Path(env["FAKE_RESPONSE"]).write_text(json.dumps(first_body))
    older = candles(first_open, count=40, step=step, bar="1m")
    Path(env["FAKE_RESPONSE"] + ".2").write_text(json.dumps(older))
    want(env, f"{floor - 100 * step}", bar="1m")
    result, calls = fetch(env)
    assert result.returncode == 0, result.stderr
    first, second = (c["req"] for c in api_calls(calls))
    assert first["startTime"] in (floor, floor + step)  # si cambió el minuto entre medias
    assert (second["startTime"], second["endTime"]) == (floor - 100 * step, first_open)
    assert "whole window" not in result.stderr
    # Las dos, en seen/, donde el vivo las lee: la segunda con <fin> en su última apertura.
    when = pd.Timestamp(first_open, unit="ms", tz="UTC")
    name = f"{when:%Y%m%d}/{when:%Y%m%dT%H%M%SZ}.json.gz"
    saved = Path(env["STATE"]) / "seen" / INSTRUMENT / "1m" / name
    assert json.loads(gzip.decompress(saved.read_bytes())) == older
    assert len(live.check_seen_file(saved, INTERVALS["1m"], first_open)) == 40
    # Con el mismo want/, no se repite; más atrás de dos respuestas, no se pide.
    got.unlink(missing_ok=True)
    _, calls = fetch(env)
    assert len(api_calls(calls)) == 1
    want(env, f"{floor - 9000 * step}", bar="1m")
    got.unlink(missing_ok=True)
    _, calls = fetch(env)
    oldest = api_calls(calls)[1]["req"]["startTime"]
    assert oldest in (floor - recorded.API_ROWS * step, floor + step - recorded.API_ROWS * step)


def test_want_is_never_followed_nor_shown(env: dict[str, str], tmp_path: Path) -> None:
    # Un vivo comprometido no puede hacer que fetch.sh lea (y enseñe) otra cosa, como la
    # credencial de su unidad.
    secret = tmp_path / "credential"
    secret.write_text(URL)
    path = Path(env["STATE"]) / "live" / "want" / f"{INSTRUMENT}-4h"
    path.symlink_to(secret)
    result, calls = fetch(env)
    assert api_calls(calls)[0]["req"]["startTime"] == floor_4h()
    assert "secret-uuid" not in result.stderr + result.stdout
    path.unlink()
    path.mkdir()
    # Sin la marca de la vela ya recibida, para que vuelva a pedir.
    (Path(env["STATE"]) / "seen" / ".fetch" / f"got-{INSTRUMENT}-4h").unlink()
    result, calls = fetch(env)
    assert api_calls(calls)[0]["req"]["startTime"] == floor_4h()


@pytest.mark.parametrize(
    ("body", "extra", "why"),
    [
        ('{"error": "bad"}', {}, "not a list of candles"),
        ("[]", {}, "not a list of candles"),
        (None, {"FAKE_SKEW": "120"}, "off the API's Date"),
        (None, {"FAKE_EXIT": "22"}, "the request failed"),
    ],
)
def test_what_is_not_saved(env: dict[str, str], body: str | None, extra: dict, why: str) -> None:
    if body is not None:
        Path(env["FAKE_RESPONSE"]).write_text(body)
    want(env, f"{floor_4h()}")
    result, _ = fetch(env, **extra)
    assert result.returncode == 0  # el vivo corre igual, y sin velas nuevas se dirá ciego
    assert why in result.stderr
    assert not list((Path(env["STATE"]) / "seen" / INSTRUMENT).rglob("*.json.gz"))
    assert not any((Path(env["STATE"]) / "seen" / ".fetch" / "tmp").iterdir())


def credentials(tmp_path: Path, url: str = URL) -> str:
    """Una carpeta de credenciales como la de systemd, con la URL del check."""
    folder = tmp_path / "credentials"
    folder.mkdir(exist_ok=True)
    (folder / "healthcheck-url").write_text(url + "\n")
    return str(folder)


@pytest.mark.parametrize(
    ("line", "suffix"),
    [
        ("{now} success exited 0 104857600", ""),
        ("{now} exit-code exited 3 104857600", "/fail"),  # ciclo ciego
        ("{now} oom-kill killed KILL 524288000", "/fail"),
        ("{old} success exited 0 1", "/fail"),  # el vivo dejó de correr
        ("{now} success exited 0 1\n$(touch pwned)", "/fail"),
        ("garbage", "/fail"),
    ],
)
def test_it_pings_with_the_last_live_cycle(
    env: dict[str, str], tmp_path: Path, line: str, suffix: str
) -> None:
    now = int(time.time())
    (Path(env["STATE"]) / "live" / "last-cycle").write_text(
        line.format(now=now - 40, old=now - 400) + "\n"
    )
    creds = credentials(tmp_path)
    if suffix:
        # Una pasada mala suelta no hace ping (el grupo no parpadea de noche): /fail, a la quinta.
        for k in range(1, 5):
            result, calls = fetch(env, CREDENTIALS_DIRECTORY=creds)
            assert [c for c in calls if "config" in c] == []
            assert f"{k} of 5 bad passes in a row" in result.stderr
    result, calls = fetch(env, CREDENTIALS_DIRECTORY=creds)
    [ping] = [c for c in calls if "config" in c]
    assert ping["config"] == f'url = "{URL}{suffix}"\n'
    assert ("(5 bad passes in a row)" in ping["data"]) == bool(suffix)
    if suffix:
        assert ping["data"].startswith(("last live cycle: ", "last-cycle is not readable"))
    # La URL nunca va en un argumento ni en el entorno de curl, ni sale en el journal.
    for call in calls:
        assert "secret-uuid" not in " ".join(call["argv"])
        assert "secret-uuid" not in json.dumps(call["env"])
    assert "secret-uuid" not in result.stderr + result.stdout
    assert ping["argv"][0] == "-q" and "--proto" in ping["argv"]
    assert not Path("pwned").exists()


def test_a_good_pass_starts_the_count_again(env: dict[str, str], tmp_path: Path) -> None:
    state, creds, now = Path(env["STATE"]), credentials(tmp_path), int(time.time())
    for _ in range(4):
        (state / "live" / "last-cycle").write_text(f"{now} exit-code exited 3 1\n")
        fetch(env, CREDENTIALS_DIRECTORY=creds)
    (state / "live" / "last-cycle").write_text(f"{now} success exited 0 1\n")
    _, calls = fetch(env, CREDENTIALS_DIRECTORY=creds)
    assert [c["config"] for c in calls] == [f'url = "{URL}"\n']
    (state / "live" / "last-cycle").write_text(f"{now} exit-code exited 3 1\n")
    _, calls = fetch(env, CREDENTIALS_DIRECTORY=creds)
    assert calls == []


@pytest.mark.parametrize("why", ["no last-cycle", "no url", "empty url"])
def test_no_ping(env: dict[str, str], tmp_path: Path, why: str) -> None:
    now = int(time.time())
    extra = {}
    if why != "no last-cycle":
        (Path(env["STATE"]) / "live" / "last-cycle").write_text(f"{now} success exited 0 1\n")
    if why == "empty url":
        extra["CREDENTIALS_DIRECTORY"] = credentials(tmp_path, "")
    elif why == "no last-cycle":
        extra["CREDENTIALS_DIRECTORY"] = credentials(tmp_path)
    _, calls = fetch(env, **extra)
    assert calls == []


def test_record_cycle_writes_what_fetch_reads(env: dict[str, str], tmp_path: Path) -> None:
    state = Path(env["STATE"])
    result = subprocess.run(
        ["bash", str(SERVER / "record-cycle.sh"), str(state)],
        env={**env, "SERVICE_RESULT": "exit-code", "EXIT_CODE": "exited", "EXIT_STATUS": "3"},
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    line = (state / "live" / "last-cycle").read_text()
    assert re.fullmatch(r"\d+ exit-code exited 3 \d+ \d+ 0\n", line)
    assert oct((state / "live" / "last-cycle").stat().st_mode & 0o777) == "0o640"
    (state / "seen" / ".fetch").mkdir(parents=True, exist_ok=True)
    (state / "seen" / ".fetch" / "bad-cycles").write_text("4\n")  # cuatro pasadas malas ya
    _, calls = fetch(env, CREDENTIALS_DIRECTORY=credentials(tmp_path))
    assert [c["config"] for c in calls] == [f'url = "{URL}/fail"\n']
    # Lo que no tiene la forma esperada no pasa tal cual.
    odd = {**env, "SERVICE_RESULT": "x y", "EXIT_STATUS": "$(id)"}
    subprocess.run(["bash", str(SERVER / "record-cycle.sh"), str(state)], env=odd, check=True)
    line = (state / "live" / "last-cycle").read_text()
    assert re.fullmatch(r"\d+ unknown unknown unknown \d+ \d+ 0\n", line)


def test_it_prunes_days_older_than_ninety(env: dict[str, str]) -> None:
    folder = Path(env["STATE"]) / "seen" / INSTRUMENT / "1m"
    now = pd.Timestamp.now(tz="UTC")
    old, new = (folder / f"{now - pd.Timedelta(days=d):%Y%m%d}" for d in (92, 88))
    for day in (old, new):
        day.mkdir(parents=True)
        (day / "x.json.gz").write_bytes(b"")
    stray = folder / "notes"
    stray.mkdir()
    result, _ = fetch(env)
    assert result.returncode == 0, result.stderr
    assert not old.exists() and new.exists() and stray.exists()


def found(pattern: str, text: str) -> str:
    """Devuelve el primer grupo de `pattern` en `text`, que tiene que estar."""
    match = re.search(pattern, text, re.M)
    assert match is not None, pattern
    return match[1]


def test_fetch_knows_what_the_live_knows() -> None:
    # Los pares, la ventana y la poda de fetch.sh son los del vivo.
    text = FETCH.read_text()
    steps = dict(re.findall(r"\[(\w+)\]=(\d+)", found(r"step_ms=\(([^)]*)\)", text)))
    assert {bar: int(ms) for bar, ms in steps.items()} == {
        name: live.step_ms(interval) for name, interval in INTERVALS.items()
    }
    assert found(r"for bar in ([\w ]+); do", text).split() == list(INTERVALS)
    assert found(r"^instrument=(\S+)", text) in live.PRECISIONS
    assert list(live.PRECISIONS) == [INSTRUMENT]
    assert int(found(r"^api_rows=(\d+)", text)) == recorded.API_ROWS
    assert int(found(r"^keep_days=(\d+)", text)) == live.KEEP_DAYS


EXPORT = """\
# This file was autogenerated by uv via the following command:
#    uv export --frozen --no-default-groups --no-emit-project --format requirements-txt
click==8.5.0 \\
    --hash=sha256:{a} \\
    --hash=sha256:{b}
    # via nautilus-trader
colorama==0.4.6 ; sys_platform == 'win32' \\
    --hash=sha256:{a}
    # via tqdm
Typing_Extensions==4.15.0 ; python_full_version < '3.14' \\
    --hash=sha256:{b}
uvloop==0.22.1 ; sys_platform != 'win32' \\
    --hash=sha256:{a}
""".format(a="a" * 64, b="b" * 64)


def test_alarms_requirements_keeps_what_the_server_installs() -> None:
    requirements, manifest = alarms_requirements.clean(EXPORT, "0.1.0")
    assert manifest.splitlines()[1:] == [
        "click==8.5.0",
        "Typing_Extensions==4.15.0",
        "uvloop==0.22.1",
        "cayiforge==0.1.0",
    ]
    assert "colorama" not in requirements and ";" not in requirements
    assert requirements.count("--hash=sha256:") == 4
    assert f"click==8.5.0 \\\n    --hash=sha256:{'a' * 64} \\\n    --hash=sha256:{'b' * 64}\n" in (
        requirements
    )


@pytest.mark.parametrize(
    "line",
    [
        "-e .",
        f"pkg @ https://example.com/pkg.whl \\\n    --hash=sha256:{'a' * 64}",
        "nohash==1.0",
        f"pkg>=1.0 \\\n    --hash=sha256:{'a' * 64}",
        f"pkg[extra]==1.0 \\\n    --hash=sha256:{'a' * 64}",
        f"cayiforge==0.1.0 \\\n    --hash=sha256:{'a' * 64}",
    ],
)
def test_alarms_requirements_refuses_anything_else(line: str) -> None:
    with pytest.raises(ValueError):
        alarms_requirements.clean(line + "\n", "0.1.0")


# --- Lo que la primera instalación comprueba del host (checks.sh) ------------------------------

CHECKS = SERVER / "checks.sh"


def checks(script: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Carga checks.sh en un bash y corre `script` con él."""
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail; source "{CHECKS}"; {script}'],
        env={**os.environ, **env}, capture_output=True, text=True, check=False,
    )  # fmt: skip


def fake_sshd(
    tmp_path: Path, oom: str = "-1000", unit_min: str = "33554432", slice_min: str = "33554432"
) -> tuple[Path, Path]:
    """Un /proc y un /sys/fs/cgroup de juguete con el sshd de pid 77 y su cadena de cgroups."""
    proc, cgroups = tmp_path / "proc", tmp_path / "cgroup"
    (proc / "77").mkdir(parents=True)
    (proc / "77" / "oom_score_adj").write_text(f"{oom}\n")
    (proc / "77" / "cgroup").write_text("0::/system.slice/ssh.service\n")
    (cgroups / "system.slice" / "ssh.service").mkdir(parents=True)
    (cgroups / "system.slice" / "ssh.service" / "memory.min").write_text(f"{unit_min}\n")
    (cgroups / "system.slice" / "memory.min").write_text(f"{slice_min}\n")
    return proc, cgroups


@pytest.mark.parametrize(
    ("pid", "oom", "unit_min", "slice_min", "wrong"),
    [
        ("77", "-1000", "33554432", "33554432", None),
        ("77", "-900", "33554432", "67108864", None),
        ("77", "0", "33554432", "33554432", "sshd pid 77 has oom_score_adj 0"),
        ("77", "-899", "33554432", "33554432", "sshd pid 77 has oom_score_adj -899"),
        ("77", "-1000", "0", "33554432", "memory.min of /system.slice/ssh.service is 0"),
        ("77", "-1000", "33554432", "0", "memory.min of /system.slice is 0"),
        ("0", "-1000", "33554432", "33554432", "ssh.service is not running"),
    ],
    ids=["applied", "applied-900", "oom", "oom-899", "unit-min", "slice-min", "not-running"],
)
def test_the_sshd_reserve_is_read_for_real_and_said(
    tmp_path: Path, pid: str, oom: str, unit_min: str, slice_min: str, wrong: str | None
) -> None:
    # Hallazgo 4 del revisor 4: la reserva solo protege con el mismo memory.min en sus padres
    # (system.slice), y OpenSSH se pone a -1000: vale <= -900, y se dice el valor.
    proc, cgroups = fake_sshd(tmp_path, oom, unit_min, slice_min)
    result = checks(f'sshd_reserve {pid} "{proc}" "{cgroups}"')
    if wrong is None:
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            f"sshd reserve: applied (memory.min /system.slice/ssh.service {unit_min}, "
            f"/system.slice {slice_min}; oom_score_adj {oom} for sshd pid 77)\n"
        )
    else:
        assert result.returncode == 1
        assert result.stdout.startswith("sshd reserve: NOT applied (")
        assert wrong in result.stdout


@pytest.mark.parametrize(
    ("line", "state"),
    [
        ("credentials: healthcheck-url (empty), telegram-token (present)", "present"),
        ("credentials: telegram-token (empty)", "empty"),
        ("credentials: none (no CREDENTIALS_DIRECTORY)", "missing"),
        ("credentials: my-telegram-token (present)", "missing"),
        ("", "missing"),
    ],
)
def test_credential_state_reads_the_line(line: str, state: str) -> None:
    result = checks(f'credential_state "{line}" telegram-token')
    assert result.stdout == f"{state}\n", result.stderr


@pytest.mark.parametrize(
    ("content", "state"), [("https://hc.example/x", "present"), ("", "empty"), (None, "missing")]
)
def test_fetch_says_whether_it_sees_its_credential(
    env: dict[str, str], tmp_path: Path, content: str | None, state: str
) -> None:
    # install.sh lee así, de la última línea de fetch.sh, que LoadCredential= funciona.
    folder = tmp_path / "creds"
    folder.mkdir()
    if content is not None:
        (folder / "healthcheck-url").write_text(content)
    result, _ = fetch(env, CREDENTIALS_DIRECTORY=str(folder))
    last = result.stderr.splitlines()[-1]
    assert re.fullmatch(r"fetch: done in \d+ s; credentials: .*", last), last
    assert "hc.example" not in result.stderr
    assert checks(f'credential_state "{last}" healthcheck-url').stdout == f"{state}\n"


@pytest.mark.parametrize("seen", ["present", "readable", "empty", "nothing"])
def test_notify_credentials_says_ok_only_with_the_token_and_nobody_else(
    tmp_path: Path, seen: str
) -> None:
    # Lo pide el principal: el repartidor ve su token por LoadCredential= y nadie más lo lee.
    line = {
        "present": "cayi-notify: credentials: healthcheck-url (empty), telegram-token (present)",
        "readable": "cayi-notify: credentials: telegram-token (present)",
        "empty": "cayi-notify: credentials: telegram-token (empty)",
        "nothing": "cayi-notify: delivering from /etc/cayi-notify/routes.json",
    }[seen]
    copy = tmp_path / "telegram-token"  # la copia que deja systemd
    copy.write_text("123:not-a-real-token\n")
    # Sin root ni systemd: el journal y "¿puede leerlo este usuario?", de juguete.
    who = "cayi-alarms" if seen == "readable" else "nobody"
    script = (
        f"notify_copy={copy}; "
        f"notify_journal() {{ echo 'cayi-notify: started'; echo '{line}'; }}; "
        f"can_read() {{ [[ $1 == {who} || $2 == /etc/passwd ]]; }}; "
        "notify_credentials 1 cayi-alarms cayi-alarms-fetch"
    )
    result = checks(script)
    assert "not-a-real-token" not in result.stdout + result.stderr
    if seen == "present":
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("ok: LoadCredential= works: cayi-notify sees its bot token")
        assert "cayi-alarms cayi-alarms-fetch cannot read it" in result.stdout
    elif seen == "readable":
        assert result.returncode == 1
        assert f"cayi-notify credentials: cayi-alarms can read {copy}" in result.stderr
    else:
        assert result.returncode == 1
        assert "cayi-notify credentials: NOT working" in result.stderr


def test_install_and_admin_use_the_checks() -> None:
    # Las salidas de arriba son las que enseñan install.sh y admin.sh (docs/servidor.md, "Qué
    # mirar en la salida de la primera instalación").
    install = (SERVER / "install.sh").read_text()
    admin = (SERVER / "admin.sh").read_text()
    installed = found(r"^scripts=\(([^)]*)\)", install).split()
    assert {"checks.sh", "jails.sh", "jail-probe.sh"} <= set(installed)
    assert 'source "$code/checks.sh"' in install and 'source "$code/jails.sh"' in install
    assert 'sshd_reserve "$(systemctl show -p MainPID --value ssh.service)"' in install
    assert 'sshd_reserve "$(systemctl show -p MainPID --value ssh.service)"' in admin
    assert 'credential_state "$fetch_done" healthcheck-url' in install
    assert 'notify_credentials "$notify_since"' in install
    assert 'source "$base/current/checks.sh"' in admin and 'notify_credentials "$since"' in admin


# --- pull-state: la copia del vivo para parity ---------------------------------------------

DEPLOY = ROOT / "scripts" / "deploy-alarms.sh"
SHA = "ab" * 32

# Un ssh falso: apunta sus argumentos y corre el comando remoto aquí, con /var/lib/cayi-alarms
# cambiado por $FAKE_SERVER; o manda $FAKE_TAR, lo que mandaría un servidor comprometido.
FAKE_SSH = """\
import json, os, subprocess, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if "FAKE_TAR" in os.environ:
    sys.stdout.buffer.write(open(os.environ["FAKE_TAR"], "rb").read())
    sys.exit(0)
command = sys.argv[-1].replace("/var/lib/cayi-alarms", os.environ["FAKE_SERVER"])
sys.exit(subprocess.run(["bash", "-c", command]).returncode)
"""


def fake_server(tmp_path: Path) -> Path:
    """Un /var/lib/cayi-alarms de juguete, con lo del vivo y lo que no debe salir."""
    server = tmp_path / "server"
    for folder, name, text in [
        ("seen/BTC-USD-PERP.HYPERLIQUID/1m/20261216", "20261216T120000Z.json.gz", "gz"),
        ("seen/.fetch", "bad-cycles", "1\n"),
        ("outbox/alarms", "a1.json", "{}"),
        ("outbox/incubation", "i1.json", "{}"),
        ("live/cursor", SHA, "1\n"),
        ("live/since", SHA, "on 1\n"),
        ("live/engines", SHA, "1\n"),
        ("live/want", "x", "1\n"),
        ("state/alarms", "a1.acked", "1\n"),
        ("live", "active", "sha\n"),
        ("live", "last-cycle", "1 success exited 0\n"),
    ]:
        (server / folder).mkdir(parents=True, exist_ok=True)
        (server / folder / name).write_text(text)
    return server


HOST = "north-root"  # el alias del root del VPS en ssh/config


def pull_state(tmp_path: Path, into: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    """Lanza `deploy-alarms.sh pull-state <into>` con el ssh falso."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "ssh").write_text(f"#!{sys.executable}\n{FAKE_SSH}")
    (bin_dir / "ssh").chmod(0o755)
    # El uv del repo de juguete: el python de este entorno.
    (bin_dir / "uv").write_text(
        "#!/usr/bin/env bash\nwhile [[ $1 != python ]]; do shift; done\nshift\n"
        f'exec "{sys.executable}" "$@"\n'
    )
    (bin_dir / "uv").chmod(0o755)
    repo = tmp_path / "repo"
    script = repo / "scripts" / DEPLOY.name
    if not repo.exists():
        checkout(repo, DEPLOY.name, HOST, HOST.removesuffix("-root"))
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_SSH_LOG": str(tmp_path / "ssh.jsonl"),
        "FAKE_SERVER": str(fake_server(tmp_path)),
        "CAYI_ALARMS_ROOT_HOST": HOST,
        **extra,
    }
    return subprocess.run(["bash", str(script), "pull-state", str(into)], env=env,
                          capture_output=True, text=True, check=False)  # fmt: skip


def test_pull_state_brings_only_what_parity_reads(tmp_path: Path) -> None:
    into = tmp_path / "copy"
    result = pull_state(tmp_path, into)
    assert result.returncode == 0, result.stderr
    got = sorted(str(p.relative_to(into)) for p in into.rglob("*") if p.is_file())
    assert got == [
        "live/active",
        f"live/cursor/{SHA}",
        f"live/engines/{SHA}",
        f"live/since/{SHA}",
        "outbox/alarms/a1.json",
        "seen/BTC-USD-PERP.HYPERLIQUID/1m/20261216/20261216T120000Z.json.gz",
    ]
    # El tar entero, junto a la copia y en solo lectura; ningún temporal.
    assert sorted(p.name for p in tmp_path.glob("copy*")) == ["copy", "copy.tar"]
    assert (tmp_path / "copy.tar").stat().st_mode & 0o777 == 0o400
    # Una sola conexión, como ops, y lo que corre allí solo lee.
    [call] = [json.loads(line) for line in (tmp_path / "ssh.jsonl").read_text().splitlines()]
    command = call[-1]
    assert call[:3] == ["-F", "ssh/config", HOST.removesuffix("-root")]
    assert (
        "tar -c --format=ustar -f - --exclude=seen/.fetch" in command and "runuser" not in command
    )
    assert '[ "$(id -u)" = 0 ]' in command  # con un alias de root, se niega
    for never in ("/etc", "state/", "rm ", "mv ", ">>"):
        assert never not in command, never
    assert re.search(r">(?!&2)", command) is None  # nada a un archivo; solo el aviso, a stderr
    assert "parity --state" in result.stdout


def test_pull_state_writes_nothing_a_compromised_server_sends(tmp_path: Path) -> None:
    # De punta a punta con un tar malicioso; cada forma, en tests/test_alarms_pulled.py.
    evil = tmp_path / "evil.tar"
    with tarfile.open(evil, "w") as tar:
        info = tarfile.TarInfo(f"live/cursor/{SHA}")
        info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(info)
    result = pull_state(tmp_path, tmp_path / "copy", FAKE_TAR=str(evil))
    assert result.returncode == 6
    assert "POSSIBLE TAMPERING ON THE SERVER, nothing written" in result.stderr
    assert "Compare it with" not in result.stdout
    assert not (tmp_path / "copy").exists()
    assert (tmp_path / "copy.tar").read_bytes() == evil.read_bytes()  # la prueba se queda
    # Con la prueba ahí, no la pisa.
    again = pull_state(tmp_path, tmp_path / "copy")
    assert again.returncode == 2 and "copy.tar is already there" in again.stderr


def test_pull_state_wants_an_empty_folder(tmp_path: Path) -> None:
    into = tmp_path / "copy"
    into.mkdir()
    (into / "old").write_text("x")
    result = pull_state(tmp_path, into)
    assert result.returncode == 2
    assert "not an empty folder" in result.stderr
    assert not (tmp_path / "ssh.jsonl").exists()


# --- install: lo que llega al servidor es de root ------------------------------------------------

# Los que construyen, de juguete: dejan un archivo donde lo dejarían los de verdad.
FAKE_BUILD = {
    "uv": """
last=${*: -1}
case "$1" in
  export) echo "# none" > "$last" ;;
  build) echo wheel > "$5/cayiforge-0.1.0-py3-none-any.whl" ;;
  run) echo "# none" > "$8/requirements.txt"; echo cayiforge==0.1.0 > "$8/manifest.txt" ;;
esac
""",
    "nix": 'mkdir -p "$TOY/nix/bin"; echo x > "$TOY/nix/bin/cayi-notify"; echo "$TOY/nix"',
    # El servidor: guarda lo que llega y corre allí la orden, que lanza el install.sh del commit.
    "ssh": 'cat > "$TOY/sent.tar"; bash -c "${*: -1}" < "$TOY/sent.tar"',
}


def test_what_install_sends_belongs_to_root_and_cannot_take_the_folder(tmp_path: Path) -> None:
    # H1: el tar llevaba el uid de quien lo hace (1000, el de ops en el servidor) y una entrada
    # `./`, y root lo extraía sobre su propio temporal: ops pasaba a ser su dueño y cambiaba lo que
    # root iba a ejecutar.
    script = checkout(tmp_path / "repo", DEPLOY.name, HOST)
    repo = script.parents[1]
    for name in ("server/cayi-alarms/install.sh", "server/cayi-notify/scripts/telegram.sh"):
        (repo / name).parent.mkdir(parents=True)
        (repo / name).write_text(
            'echo "src $(stat -c %a "$2") above $(stat -c %a "$2/..") $(ls -A "$2/..")"\n'
        )
    (repo / "configs/alarms").mkdir(parents=True)
    (repo / "configs/alarms/live.toml").write_text("# none\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in FAKE_BUILD.items():
        (bin_dir / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "TOY": str(tmp_path),
           "GIT_CONFIG_GLOBAL": "/dev/null", "CAYI_ALARMS_ROOT_HOST": HOST}  # fmt: skip
    git = ["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x@example.com"]
    for order in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"],
                  ["update-ref", "refs/remotes/origin/main", "HEAD"]):  # fmt: skip
        subprocess.run([*git, *order], env=env, check=True)
    result = subprocess.run(["bash", str(script), "install"], env=env, input="y\n", text=True,
                            capture_output=True, check=False)  # fmt: skip
    assert result.returncode == 0, result.stderr
    with tarfile.open(tmp_path / "sent.tar") as tar:
        members = tar.getmembers()
    assert any(m.name.endswith("install.sh") for m in members)
    assert {(m.uid, m.gid, m.uname, m.gname) for m in members} == {(0, 0, "root", "root")}
    # Y aunque el tar trajera otra cosa: el temporal de mktemp no lo toca, y los dueños no valen.
    assert re.search(r"^src 7\d\d above 700 x$", result.stdout, re.M), result.stdout
    code = DEPLOY.read_text()
    shared = (ROOT / "scripts/project-ssh.sh").read_text()
    assert "tar -x --no-same-owner --no-same-permissions" in shared
    assert code.count('"$remote_unpack bash ') == 3
    assert re.search(r"\$d/(?!x)", code) is None  # todo, desde la subcarpeta


# --- Por dónde se entra: ssh/config y ssh/known_hosts, los del repo ----------------------------

ALIASES = ("north", "north-root", "south-cayi", "south-cayi-root")


def ready(script: Path, alias: str) -> tuple[int, str]:
    """Lanza `project_ssh_ready <alias>` del repo donde está `script`."""
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; project_ssh_ready "$2"', "_",
         str(script.parent / "project-ssh.sh"), alias],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    return result.returncode, result.stderr


@pytest.mark.parametrize("alias", ALIASES)
def test_a_server_of_the_repo_without_its_ip_or_key_is_refused(alias: str) -> None:
    # Con los archivos de verdad: mientras tengan un hueco, se niega; cuando Cayi los rellene, vale.
    config = (ROOT / "ssh/config").read_text()
    keys = (ROOT / "ssh/known_hosts").read_text()
    server = alias.removesuffix("-root")
    gap_ip = f"HostName FALTA-LA-IP-DE-{server.removesuffix('-cayi').upper()}" in config
    gap_key = re.search(rf"^{server} ssh-ed25519 AAAA", keys, re.M) is None
    code, err = ready(ROOT / "scripts/project-ssh.sh", alias)
    assert code == (1 if gap_ip or gap_key else 0)
    assert ("its IP in ssh/config" in err) == gap_ip
    assert (f"'{server} ssh-ed25519 AAAA…'" in err) == gap_key


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        ("HostName 192.0.2.7", "HostName FALTA-LA-IP", "its IP in ssh/config"),
        ("HostName 192.0.2.7", "HostName north.example.com", "its IP in ssh/config"),
        ("  HostKeyAlias key-north-root\n", "", "is not one of the servers"),
        ("Host north-root", "Host other", "is not one of the servers"),
        ("key-north-root ssh-ed25519", "# key-north-root ssh-ed25519", "its host key"),
        ("key-north-root ssh-ed25519 AAAA", "key-north-root ssh-ed25519 ", "its host key"),
        ("key-north-root ssh-ed25519", "key-north ssh-ed25519", "its host key"),
    ],
)
@pytest.mark.parametrize("name", ["deploy-alarms.sh", "deploy-hl-recorder.sh"])
def test_the_scripts_refuse_before_any_ssh_or_question(
    tmp_path: Path, name: str, old: str, new: str, why: str
) -> None:
    script = checkout(tmp_path / "repo", name, "north-root")
    for path in (tmp_path / "repo/ssh").iterdir():
        path.write_text(path.read_text().replace(old, new))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ssh").write_text(f"#!/usr/bin/env bash\ntouch {tmp_path}/connected\n")
    (bin_dir / "ssh").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "CAYI_ALARMS_ROOT_HOST": "north-root",
           "HL_RECORDER_ROOT_HOST": "north-root"}  # fmt: skip
    args = ["healthcheck", "alarms"] if name == "deploy-alarms.sh" else ["healthcheck"]
    result = subprocess.run(["bash", str(script), *args], env=env, input="", text=True,
                            capture_output=True, check=False)  # fmt: skip
    assert result.returncode == 1
    assert why in result.stderr
    assert not (tmp_path / "connected").exists()


def test_the_ssh_config_accepts_only_pinned_servers_and_lends_nothing() -> None:
    # Sin lanzar ssh: qué dice el archivo y en qué orden, que manda el primer valor.
    lines = [
        line.strip()
        for line in (ROOT / "ssh/config").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    first = lines[1 : lines.index("Host north north-root")]
    assert lines[0] == "Host *"
    for wanted in ("StrictHostKeyChecking yes", "UserKnownHostsFile ssh/known_hosts",
                   "GlobalKnownHostsFile /dev/null", "KnownHostsCommand none", "ControlMaster no",
                   "ForwardAgent no", "ForwardX11 no", "ClearAllForwardings yes",
                   "UpdateHostKeys no",
                   # M7: un servidor que deja de contestar no deja la orden esperando.
                   "ServerAliveInterval 15", "ServerAliveCountMax 4"):  # fmt: skip
        assert wanted in first
    # Lo de cada uno, al final y en un `Host *`: dentro de otro bloque solo valdría para él.
    assert lines[-2:] == ["Host *", "Include ~/.ssh/config"]
    hosts = [w for line in lines if line.startswith("Host ") for w in line.split()[1:]]
    assert set(hosts) == {"*", *ALIASES}
    for name in ("deploy-alarms.sh", "deploy-hl-recorder.sh", "deploy-host.sh"):
        text = (ROOT / "scripts" / name).read_text()
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        assert re.search(r"(^|[|;&(]\s*)ssh\s", code, re.M) is None, name
        assert "project_ssh " in code


EVIL = b"\x1b]0;planted\x07\x1b[2J\x1b]52;c;aG9sYQ==\x07ok: \xc2\x9b2J\x9b2J\xe2\x80\xae\r"
EVIL += b" all \tgood: ma\xc3\xb1ana\n"
EVIL += b"\xe2\x82"  # y un carácter cortado al final, que no se pierde callado (N2)


@pytest.mark.parametrize("code", [0, 3])
@pytest.mark.parametrize("order", ["project_ssh", "project_ssh_raw"])
def test_nothing_from_the_server_reaches_the_terminal_raw(
    tmp_path: Path, order: str, code: int
) -> None:
    # H4: un servidor comprometido, o un servicio por su journal, escribía en la terminal lo que
    # quería: borrar un FAIL, pintar un "ok:", cambiar el portapapeles (OSC 52).
    script = checkout(tmp_path / "repo", DEPLOY.name, "north")
    (tmp_path / "evil").write_bytes(EVIL)
    ssh = tmp_path / "bin/ssh"
    ssh.parent.mkdir()
    ssh.write_text(
        f'#!/usr/bin/env bash\nread -r typed\necho "got $typed"\n'
        f'cat "{tmp_path}/evil"\ncat "{tmp_path}/evil" >&2\nexit {code}\n'
    )
    ssh.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", f'set -euo pipefail; source "$1"; {order} north status', "_",
         str(script.parent / "project-ssh.sh")],
        env={**os.environ, "PATH": f"{ssh.parent}:{os.environ['PATH']}", "LC_ALL": "C"},
        input=b"this\n", capture_output=True, check=False,
    )  # fmt: skip
    assert result.returncode == code
    clean = "?]0;planted??[2J?]52;c;aG9sYQ==?ok: ?2J\ufffd2J?? all \tgood: mañana\n\ufffd".encode()
    # Antes de conectar, a quién y que toca la llave: el aviso de ssh se pierde en el filtro (N1).
    assert result.stderr == b"deploy: connecting to north: touch the key when it blinks\n" + clean
    # Lo que no va a la terminal (el tar de pull-state) llega tal cual.
    assert result.stdout == b"got this\n" + (clean if order == "project_ssh" else EVIL)


def test_it_says_who_enters_and_to_touch_the_key(tmp_path: Path) -> None:
    ssh = tmp_path / "bin/ssh"
    ssh.parent.mkdir()
    ssh.write_text("#!/usr/bin/env bash\necho in >&2\n")
    ssh.chmod(0o755)
    script = checkout(tmp_path / "repo", DEPLOY.name, "north", HOST)
    config = script.parents[1] / "ssh/config"
    config.write_text(config.read_text() + f"Host {HOST}\n  User root\nHost north\n  User ops\n")
    for alias, user in ((HOST, "root"), ("north", "ops")):
        result = subprocess.run(
            ["bash", "-c", 'source "$1"; project_ssh "$2" true', "_",
             str(script.parent / "project-ssh.sh"), alias],
            env={**os.environ, "PATH": f"{ssh.parent}:{os.environ['PATH']}"},
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        said = f"deploy: connecting to {alias} as {user}: touch the key when it blinks\nin\n"
        assert result.stderr == said


def test_only_pull_state_takes_the_output_raw() -> None:
    raw = [
        line.strip()
        for name in ("deploy-alarms.sh", "deploy-hl-recorder.sh", "deploy-host.sh")
        for line in (ROOT / "scripts" / name).read_text().splitlines()
        if "project_ssh_raw" in line
    ]
    assert len(raw) == 1 and raw[0].endswith('| head -c $((max_tar_bytes + 1)) > "$tar"')


# --- El servidor, siempre dicho: sin valor por defecto -------------------------------------


def deploy(tmp_path: Path, *args: str, host_env: str | None) -> tuple[int, str, list[list[str]]]:
    """Lanza `deploy-alarms.sh status` con un ssh falso que solo apunta sus argumentos."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "ssh.log"
    (bin_dir / "ssh").write_text(
        f'#!/usr/bin/env bash\n[[ "$1 $2" == "-F ssh/config" ]] || exit 99\n'
        f'printf "%s\\n" "$3" >> "{log}"\n'
    )
    (bin_dir / "ssh").chmod(0o755)
    known = ("env-cayi", "arg-cayi", "h")
    script = checkout(tmp_path / "repo", DEPLOY.name, *known, *(f"{a}-root" for a in known))
    env = {k: v for k, v in os.environ.items() if k != "CAYI_ALARMS_ROOT_HOST"}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    if host_env is not None:
        env["CAYI_ALARMS_ROOT_HOST"] = host_env
    result = subprocess.run(["bash", str(script), *args], env=env, capture_output=True,
                            text=True, check=False)  # fmt: skip
    hosts = log.read_text().splitlines() if log.exists() else []
    return result.returncode, result.stderr, [hosts]


@pytest.mark.parametrize(
    ("args", "host_env", "host"),
    [
        (["check"], "env-cayi-root", "env-cayi-root"),
        (["--host", "arg-cayi-root", "check"], None, "arg-cayi-root"),
        (["check", "--host=arg-cayi-root"], None, "arg-cayi-root"),
        (["--host", "arg-cayi-root", "check"], "env-cayi-root", "arg-cayi-root"),
        # Lo que solo mira entra como ops, el mismo alias sin -root.
        (["status"], "env-cayi-root", "env-cayi"),
        (["status", "--root"], "env-cayi-root", "env-cayi-root"),
    ],
    ids=["env", "arg", "arg-after", "arg-wins", "ops", "status-root"],
)
def test_the_host_comes_from_the_argument_or_the_variable(
    tmp_path: Path, args: list[str], host_env: str | None, host: str
) -> None:
    code, err, [hosts] = deploy(tmp_path, *args, host_env=host_env)
    assert code == 0, err
    assert hosts == [host]


@pytest.mark.parametrize("args", [["status"], ["install"], ["pull-state", "x"], ["uninstall"]])
@pytest.mark.parametrize("host_env", [None, ""])
def test_without_a_host_it_refuses_before_any_ssh(
    tmp_path: Path, args: list[str], host_env: str | None
) -> None:
    # Antes, sin nada, iba a un servidor fijo; ahora hay que decirlo, y lo dice antes de construir
    # o de conectar.
    code, err, [hosts] = deploy(tmp_path, *args, host_env=host_env)
    assert code == 2
    assert "--host <alias> or CAYI_ALARMS_ROOT_HOST=<alias>" in err
    assert hosts == []


@pytest.mark.parametrize("order", [["status"], ["pull-state", "x"]])
def test_ops_orders_need_to_know_the_alias_of_ops(tmp_path: Path, order: list[str]) -> None:
    code, err, [hosts] = deploy(tmp_path, "--host", "h", *order, host_env=None)
    assert code == 2 and "does not end in -root" in err
    assert hosts == []


@pytest.mark.parametrize("host", ["-oProxyCommand=x", "a b", "--host"])
def test_a_host_must_look_like_an_alias(tmp_path: Path, host: str) -> None:
    code, _, [hosts] = deploy(tmp_path, "--host", host, "status", host_env=None)
    assert code == 2
    assert hosts == []


# --- Que Telegram acepta el token y el chat (restart_notify y deploy-alarms.sh test) ---------


@pytest.mark.parametrize(
    ("lines", "ok", "said"),
    [
        (["delivering from /etc/cayi-notify/routes.json", "first cycle done"], True, "ok: "),
        (["Telegram asks to wait 3 s", "first cycle done"], True, "ok: "),
        (["getUpdates: Telegram error 401: Unauthorized", "first cycle done"], False, "401"),
        (
            ["Telegram: getUpdates: curl: (6) Could not resolve host", "first cycle done"],
            False,
            "Could not resolve",
        ),
        (
            [
                "chat -5: Telegram refuses the bot or the chat, nothing is given up meanwhile: 403",
                "first cycle done",
            ],
            False,
            "chat -5",
        ),
        (["delivering from /etc/cayi-notify/routes.json"], False, "no first cycle in 3 s"),
    ],
    ids=["ok", "429", "token", "network", "chat", "no-cycle"],
)
def test_restarting_the_dispatcher_says_whether_telegram_takes_it(
    lines: list[str], ok: bool, said: str
) -> None:
    # Hallazgo 5 del revisor 4: tras `telegram-token` o `routes`, el "ok" solo miraba que la
    # credencial estaba. Ahora espera a su primer ciclo, que ya pregunta a Telegram.
    journal = "; ".join(f"echo 'cayi-notify: {line}'" for line in lines)
    result = checks(f"notify_journal() {{ {journal}; }}; sleep() {{ :; }}; notify_first_cycle 1 3")
    assert (result.returncode == 0) == ok, result.stderr
    assert said in (result.stdout if ok else result.stderr)


def test_admin_waits_for_the_first_cycle_and_has_a_test_order(tmp_path: Path) -> None:
    admin = (SERVER / "admin.sh").read_text()
    restart = admin[
        admin.index("restart_notify() {") : admin.index("\n}\n", admin.index("restart_notify() {"))
    ]
    assert 'notify_first_cycle "$since"' in restart and "sleep 3" not in restart
    assert "\n  test)\n" in admin and '"kind\\":\\"test\\"' in admin
    code, err, [hosts] = deploy(tmp_path, "--host", "h", "test", host_env=None)
    assert code == 0, err
    assert hosts == ["h"]


def email_credentials(tmp_path: Path, answers: list[str]) -> tuple[int, str, str]:
    """Contesta a `deploy-alarms.sh email-credentials`; su código, lo que dijo y lo que mandó."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    sent = tmp_path / "sent"
    (bin_dir / "ssh").write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{sent}.argv"\ncat > "{sent}"\n'
    )
    (bin_dir / "ssh").chmod(0o755)
    script = checkout(tmp_path / "repo", DEPLOY.name, "h-root")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    result = subprocess.run(["bash", str(script), "--host", "h-root", "email-credentials"], env=env,
                            input="".join(f"{a}\n" for a in answers), capture_output=True,
                            text=True, check=False)  # fmt: skip
    if sent.exists():
        argv = Path(f"{sent}.argv").read_text()
        assert not any(a in argv for a in answers if len(a) > 1)
        assert argv.endswith("admin.sh email-credentials\n")
    said = result.stdout + result.stderr
    return result.returncode, said, sent.read_text() if sent.exists() else ""


@pytest.mark.parametrize("space", [" ", "\u00a0", ""])
def test_the_mail_account_travels_by_stdin_and_a_gmail_password_loses_its_spaces(
    tmp_path: Path, space: str
) -> None:
    password = space.join(("abcd", "efgh", "ijkl", "mnop"))
    answers = ["", "me@example.com", password, "", "you@example.com", "y"]
    code, said, sent = email_credentials(tmp_path, answers)
    assert code == 0, said
    assert sent == (
        "server=smtp.gmail.com:465\nuser=me@example.com\npassword=abcdefghijklmnop\n"
        "from=me@example.com\nto=you@example.com\n"
    )
    assert "abcd" not in said


@pytest.mark.parametrize(
    ("answers", "why"),
    [
        (["", "me@example.com", "My usual one 1", "", "you@example.com"], "is 16 letters"),
        (["mail", "me@example.com", "x", "", "you@example.com"], "the server is host:port"),
        (["mail:465", "me", "x", "", "you@example.com"], "one address each"),
        (["mail:465", "me@example.com", "x", "", "a@example.com, b@example.com"], "one address"),
        (["mail:465", "me@example.com", "", "", "you@example.com"], "cannot be empty"),
    ],
)
def test_a_wrong_mail_account_does_not_reach_the_server(
    tmp_path: Path, answers: list[str], why: str
) -> None:
    code, said, sent = email_credentials(tmp_path, [*answers, "y"])
    assert (code, sent) == (2, "") and why in said and "nothing changed" in said
    assert "My usual" not in said


def test_another_provider_keeps_its_password_as_it_is(tmp_path: Path) -> None:
    answers = ["mail.example.com:587", "me", 'a "b" \\ c=d', "me@example.com",
               "you@example.com", "y"]  # fmt: skip
    code, said, sent = email_credentials(tmp_path, answers)
    assert code == 0, said
    assert 'password=a "b" \\ c=d\n' in sent


# --- Nada del venv corre al arrancar Python (el .pth como root) ------------------------------


def fake_dist(site: Path, name: str, files: list[str]) -> None:
    """Una distribución instalada de juguete en `site`, con sus archivos (y en RECORD)."""
    info = site / f"{name}-1.0.dist-info"
    info.mkdir(parents=True)
    for f in files:  # importlib.metadata no cuenta los que no están
        (site / f).parent.mkdir(parents=True, exist_ok=True)
        (site / f).write_text("")
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
    (info / "RECORD").write_text("".join(f"{f},,\n" for f in [*files, f"{info.name}/RECORD"]))


def test_startup_hooks_finds_what_python_runs_when_it_starts(tmp_path: Path) -> None:
    # Hallazgo 1 del revisor 4: un `.pth` o un sitecustomize de una rueda correría como root, con
    # red, cada vez que install.sh arrancase el python del venv. En el PC, antes del toque.
    site = tmp_path / "site"
    fake_dist(site, "good", ["good/__init__.py", "good/data.pth.txt"])
    fake_dist(site, "bad-pth", ["bad_pth.pth", "bad_pth/__init__.py"])
    fake_dist(site, "Bad_Custom", ["sitecustomize/__init__.py"])
    fake_dist(site, "bad-user", ["usercustomize.py"])
    hooks = alarms_requirements.startup_hooks(
        ["good", "bad-pth", "bad-custom", "bad_user"], path=[str(site)]
    )
    assert hooks == [
        "bad-custom: sitecustomize/__init__.py",
        "bad-pth: bad_pth.pth",
        "bad-user: usercustomize.py",
    ]
    assert alarms_requirements.startup_hooks(["good"], path=[str(site)]) == []
    with pytest.raises(ValueError, match="not installed here"):
        alarms_requirements.startup_hooks(["good", "missing"], path=[str(site)])


def test_no_dependency_of_the_alarms_runs_code_when_python_starts() -> None:
    # Lo mismo con lo de verdad: lo que instalaría hoy el servidor, mirado en este entorno de uv.
    export = subprocess.run(
        ["uv", "export", "--frozen", "--no-default-groups", "--no-emit-project",
         "--format", "requirements-txt", "--quiet"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    _, manifest = alarms_requirements.clean(export, "0.1.0")
    names = alarms_requirements.names(manifest)
    assert "cayiforge" not in names and len(names) > 10
    assert alarms_requirements.startup_hooks(names) == []


def test_alarms_requirements_refuses_a_dependency_with_a_pth(tmp_path: Path) -> None:
    site = tmp_path / "site"
    fake_dist(site, "click", ["click/__init__.py", "click-init.pth"])
    export = tmp_path / "export.txt"
    export.write_text(f"click==1.0 \\\n    --hash=sha256:{'a' * 64}\n")
    out = tmp_path / "out"
    out.mkdir()
    result = subprocess.run(
        [sys.executable, "-c", "import sys, alarms_requirements; "
         f"sys.path.insert(0, {str(site)!r}); sys.exit(alarms_requirements.main())",
         str(export), str(out), "--cayiforge", "0.1.0"],
        cwd=ROOT / "scripts", capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert result.returncode == 1
    assert "click: click-init.pth" in result.stderr
    assert not (out / "requirements.txt").exists()


def venv_like(tmp_path: Path) -> Path:
    """Un venv de juguete como el de Debian, con pip dentro."""
    venv = tmp_path / "venv"
    site = venv / "lib" / "python3.13" / "site-packages"
    for d in ("pip/_internal", "pip-25.1.1.dist-info", "numpy"):
        (site / d).mkdir(parents=True)
        (site / d / "x.py").write_text("")
    (venv / "bin").mkdir()
    for name in ("python", "pip", "pip3", "pip3.13", "activate"):
        (venv / "bin" / name).write_text("")
    return venv


@pytest.mark.parametrize(
    "hook",
    [
        None,
        "lib/python3.13/site-packages/evil.pth",
        "lib/python3.13/site-packages/sitecustomize.py",
        "lib/python3.13/site-packages/usercustomize/__init__.py",
        "lib/python3.13/site-packages/numpy/deep.pth",
    ],
)
def test_install_removes_pip_without_python_and_refuses_startup_hooks(
    tmp_path: Path, hook: str | None
) -> None:
    venv = venv_like(tmp_path)
    if hook is not None:
        (venv / hook).parent.mkdir(parents=True, exist_ok=True)
        (venv / hook).write_text("import os\n")
    result = checks(f'remove_pip "{venv}" && startup_hooks "{venv}"')
    left = sorted(str(p.relative_to(venv)) for p in venv.rglob("*") if "pip" in p.name)
    assert left == []
    assert (venv / "lib/python3.13/site-packages/numpy/x.py").exists()
    assert (venv / "bin/python").exists()
    if hook is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1
        # Un paquete sitecustomize o usercustomize sale por su carpeta.
        assert "runs when it starts" in result.stderr
        assert hook.removesuffix("/__init__.py") in result.stderr


def test_install_starts_the_venv_python_only_once_and_empty() -> None:
    # Tras el único `pip install`, nadie arranca el python del venv como root: pip se borra a mano
    # y la guarda va antes de conmutar.
    install = (SERVER / "install.sh").read_text()
    assert install.count('"$new/venv/bin/python"') == 1
    assert "pip uninstall" not in install and "cp -al" not in install
    assert install.index('remove_pip "$new/venv"') < install.index('startup_hooks "$new/venv"')
    assert install.index('startup_hooks "$base/$commit/venv"') < install.index("== 3. Switch")


# --- Esperar de verdad al ciclo en marcha --------------------------------------------------


@pytest.mark.parametrize(
    ("answers", "ok"),
    [
        (["inactive inactive"], True),
        (
            [
                "activating inactive",
                "inactive activating",
                "deactivating inactive",
                "inactive inactive",
            ],
            True,
        ),
        (["activating inactive"] * 10, False),
    ],
    ids=["idle", "waits", "times-out"],
)
def test_wait_idle_waits_while_a_oneshot_is_activating(
    tmp_path: Path, answers: list[str], ok: bool
) -> None:
    # Hallazgo 3 del revisor 4: un oneshot que corre está `activating`, e `is-active` sale con 3:
    # el bucle de antes salía a la primera. Un systemctl falso que contesta como el de verdad
    # (cuenta en un archivo: lo llaman dentro de $(...)).
    count = tmp_path / "n"
    count.write_text("0")
    replies = " ".join(f"'{a}'" for a in answers)
    script = (
        f"replies=({replies}); "
        "systemctl() { "
        "  [[ $1 == show && $2 == -p && $3 == ActiveState && $4 == --value ]] || return 9; "
        f'  local n; n=$(<"{count}"); echo $((n + 1)) > "{count}"; '
        '  local r=${replies[n]:-${replies[-1]}}; tr " " "\\n" <<< "$r"; '
        "}; "
        "sleep() { :; }; "
        f'wait_idle 5 && s=0 || s=$?; echo "status $s after $(<"{count}")"'
    )
    result = checks(script)
    if ok:
        assert result.stdout == f"status 0 after {len(answers)}\n", result.stderr
    else:
        assert result.stdout == "status 1 after 6\n"
        assert "a live cycle is still running after 5 s: activating inactive" in result.stderr


@pytest.mark.parametrize(
    ("line", "outcome"),
    [
        ("{end} success exited 0 104857600 0 {start}", "success 0 104857600 0"),
        ("{end} exit-code exited 3 104857600 0 {start}", "exit-code 3 104857600 0"),
        # Acabó después de conmutar, pero había empezado antes: el ciclo viejo, no vale.
        ("{end} success exited 0 104857600 0 {before}", "not-run - 0 0"),
        # Una línea de antes (sin hora de arranque), o nada.
        ("{end} success exited 0 104857600 0", "not-run - 0 0"),
        ("", "not-run - 0 0"),
    ],
    ids=["ok", "blind", "old-cycle", "no-start", "none"],
)
def test_the_test_cycle_must_have_started_after_the_switch(line: str, outcome: str) -> None:
    since = 1_765_000_000
    text = line.format(end=since + 9, start=since + 1, before=since - 20)
    result = checks(f'cycle_outcome "{text}" {since}')
    assert result.stdout == f"{outcome}\n", result.stderr


def test_record_cycle_notes_when_the_cycle_started(env: dict[str, str]) -> None:
    state = Path(env["STATE"])
    record = ["bash", str(SERVER / "record-cycle.sh")]
    subprocess.run([*record, "--start", str(state)], env=env, check=True)
    started = int((state / "live" / ".cycle-start").read_text())
    assert abs(started - time.time()) < 5
    stop = {**env, "SERVICE_RESULT": "success", "EXIT_CODE": "exited", "EXIT_STATUS": "0"}
    subprocess.run([*record, str(state)], env=stop, check=True)
    assert (state / "live" / "last-cycle").read_text().split()[-1] == str(started)
    assert not (state / "live" / ".cycle-start").exists()
    # El ExecStartPre de la unidad lo llama así, y el fetch lee la línea larga.
    unit = (SERVER / "cayi-alarms.service").read_text()
    assert (
        "ExecStartPre=/opt/cayi-alarms/current/record-cycle.sh --start /var/lib/cayi-alarms" in unit
    )


def test_install_admin_and_uninstall_wait_on_the_active_state() -> None:
    install = (SERVER / "install.sh").read_text()
    admin = (SERVER / "admin.sh").read_text()
    uninstall = (SERVER / "uninstall.sh").read_text()
    deploy = DEPLOY.read_text()
    for text in (install, admin, uninstall):
        assert "is-active --quiet cayi-alarms.service" not in text
        assert "wait_idle 330" in text
    assert install.index("wait_idle 330") < install.index('ln -sfn "$commit" "$base/.current-new"')
    configs = admin[admin.index("\n  configs)\n") : admin.index("\n  rearm)\n")]
    assert configs.index("systemctl stop cayi-alarms.timer") < configs.index("wait_idle 330")
    # Que el timer vuelve por donde sea que salga, en tests/test_cayi_alarms_root.py.
    assert configs.index("trap 'configs_back; exit 1' EXIT") < configs.index("systemctl stop")
    assert "cycle_outcome" in install and "cycle_outcome" in configs
    assert 'source "$(dirname "${BASH_SOURCE[0]}")/checks.sh"' in uninstall
    assert "server/cayi-alarms/uninstall.sh \\\n      server/cayi-alarms/checks.sh" in deploy


# --- fetch.sh, cuando no puede guardar --------------------------------------------------------


def got_mark(env: dict[str, str]) -> Path:
    """La marca de que el par de 4h ya tiene la vela de la última frontera."""
    return Path(env["STATE"]) / "seen" / ".fetch" / f"got-{INSTRUMENT}-4h"


def saved_4h(env: dict[str, str]) -> list[Path]:
    """Las respuestas de 4h que hay en seen/."""
    return sorted((Path(env["STATE"]) / "seen" / INSTRUMENT / "4h").rglob("*.json.gz"))


def test_a_response_it_cannot_link_is_not_counted(env: dict[str, str]) -> None:
    # Sonda F1 del revisor 4: `ln` no puede (la carpeta del día no deja escribir). Antes decía
    # "was already there", marcaba got-<par> y no volvía a pedir hasta la frontera siguiente.
    want(env, f"{floor_4h() + 100 * STEP_4H}")
    now = pd.Timestamp.now(tz="UTC")
    day = Path(env["STATE"]) / "seen" / INSTRUMENT / "4h" / f"{now:%Y%m%d}"
    day.mkdir(parents=True)
    day.chmod(0o555)
    try:
        result, calls = fetch(env)
        assert result.returncode == 0
        assert "cannot link" in result.stderr and "was already there" not in result.stderr
        assert not got_mark(env).exists()
        assert len(api_calls(calls)) == 1
        _, calls = fetch(env)
        assert len(api_calls(calls)) == 1  # la pasada siguiente vuelve a pedir
    finally:
        day.chmod(0o755)
    result, _ = fetch(env)
    assert "saved 4h/" in result.stderr and got_mark(env).exists()


def test_a_response_it_cannot_compress_is_not_saved(env: dict[str, str], tmp_path: Path) -> None:
    # Sonda F2: gzip falla a medias (el disco lleno). Antes enlazaba en seen/ un .gz cortado para
    # siempre y marcaba got-<par>.
    gzip_bin = Path(env["PATH"].split(":")[0]) / "gzip"
    gzip_bin.write_text("#!/usr/bin/env bash\nhead -c 120\nexit 1\n")
    gzip_bin.chmod(0o755)
    want(env, f"{floor_4h() + 100 * STEP_4H}")
    result, _ = fetch(env)
    assert "cannot write the response in seen/" in result.stderr
    assert saved_4h(env) == [] and not got_mark(env).exists()
    assert not any((Path(env["STATE"]) / "seen" / ".fetch" / "tmp").iterdir())
    gzip_bin.unlink()
    result, _ = fetch(env)
    [saved] = saved_4h(env)
    assert json.loads(gzip.decompress(saved.read_bytes()))
    assert got_mark(env).exists()


def test_without_a_date_it_says_so_once(env: dict[str, str], tmp_path: Path) -> None:
    # Detalle 11: sin Date (o con otra forma) la comprobación del reloj se saltaba sin decirlo.
    curl = Path(env["PATH"].split(":")[0]) / "curl"
    curl.write_text(curl.read_text().replace("Date: {date}", "X-No-Date: {date}"))
    want(env, f"{floor_4h() + 100 * STEP_4H}")
    result, _ = fetch(env)
    assert result.stderr.count("has no Date") == 1
    got_mark(env).unlink()
    result, _ = fetch(env)
    assert "has no Date" not in result.stderr
    curl.write_text(curl.read_text().replace("X-No-Date: {date}", "Date: {date}"))
    got_mark(env).unlink()
    result, _ = fetch(env)
    assert "have a Date again" in result.stderr


def test_a_count_of_bad_passes_it_cannot_write_is_said(env: dict[str, str], tmp_path: Path) -> None:
    # Detalle 11: con el disco lleno la cuenta se quedaba en 1, sin /fail y sin decir nada.
    (Path(env["STATE"]) / "live" / "last-cycle").write_text(
        f"{int(time.time())} exit-code exited 3 1\n"
    )
    (Path(env["STATE"]) / "seen" / ".fetch" / "bad-cycles.new").mkdir(parents=True)
    result, _ = fetch(env, CREDENTIALS_DIRECTORY=credentials(tmp_path))
    assert "cannot write the count of bad passes" in result.stderr


@pytest.mark.parametrize(("tar_status", "code"), [(1, 0), (2, 1)])
def test_pull_state_takes_tars_1_and_says_it(tmp_path: Path, tar_status: int, code: int) -> None:
    # Menor 8 del revisor 4: con el vivo escribiendo, GNU tar sale con 1 ("file changed as we read
    # it") aunque la copia esté entera, y pull-state moría ahí sin decir nada.
    into = tmp_path / "copy"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_tar = subprocess.run(["bash", "-c", "command -v tar"], capture_output=True, text=True,
                              check=True).stdout.strip()  # fmt: skip
    # El tar del "servidor" sale con tar_status tras escribir el archivo; el PC ya no usa tar.
    (bin_dir / "tar").write_text(f'#!/usr/bin/env bash\n"{real_tar}" "$@"\nexit {tar_status}\n')
    (bin_dir / "tar").chmod(0o755)
    result = pull_state(tmp_path, into)
    assert result.returncode == code, result.stderr
    if tar_status != 1:
        assert "could not pull the state (exit 2)" in result.stderr
        assert not list(tmp_path.glob("copy*"))
    else:
        assert "changed while it read them" in result.stderr
        assert (into / "live" / "cursor" / SHA).exists()


def test_every_unit_keeps_its_memory_ceiling_out_of_swap() -> None:
    units = sorted(SERVER.glob("*.service"))
    assert len(units) == 4
    for unit in units:
        lines = unit.read_text().splitlines()
        assert "MemorySwapMax=0" in lines, unit.name
        assert any(line.startswith("MemoryMax=") for line in lines), unit.name
