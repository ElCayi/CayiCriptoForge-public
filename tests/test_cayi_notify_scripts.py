"""Los scripts de destino de cayi-notify: el token y la URL nunca salen de donde deben.

Cada test pone un `curl` falso delante en el PATH. Guarda su argv, su entorno, lo que le llegó
por stdin y por `--config`, y busca el secreto en el argv y el entorno de **todos** los procesos
que puede leer mientras corre (el bash del script y su sustitución de proceso incluidos).
"""

import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "server" / "cayi-notify" / "scripts"

FAKE_CURL = """\
import json, os, sys
from pathlib import Path

log = Path(os.environ["FAKE_CURL_LOG"])
args = sys.argv[1:]
config = args[args.index("--config") + 1] if "--config" in args else None
config_text = Path(config).read_text() if config else ""
url = config_text.split('"')[1] if config_text.count('"') == 2 else ""
# El secreto sale de lo que llegó por --config: el token de la URL de Telegram o la ruta del check.
secret = url.split("/bot")[1].split("/")[0] if "/bot" in url else url.rsplit("/", 1)[-1]
hits, parent = [], []
for proc in Path("/proc").iterdir():
    if not proc.name.isdigit():
        continue
    for what in ("cmdline", "environ"):
        try:
            data = (proc / what).read_bytes()
        except OSError:
            continue
        if proc.name == str(os.getppid()) and what == "cmdline":
            parent.append(data.decode(errors="replace"))
        if secret and secret.encode() in data:
            hits.append(f"{proc.name}/{what}")
record = {"argv": args, "env": dict(os.environ), "config": config_text,
          "stdin": sys.stdin.read() if "--data-binary" in args else "", "hits": hits,
          "parent": parent, "searched": bool(secret)}
log.write_text(json.dumps(record))
if os.environ.get("FAKE_CURL_MODE") == "fail":
    print(f"curl: (7) Failed to connect to {url} after 3 ms: Could not connect", file=sys.stderr)
    print(f"* connect to {url}\\n* closing", file=sys.stderr)
    sys.exit(7)
print('{"ok":true,"result":[]}')
"""


def _setup(tmp_path: Path, name: str, secret: str) -> dict[str, str]:
    """Prepara el curl falso y la credencial `name` con `secret`; devuelve el entorno del script."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(f"#!{sys.executable}\n{FAKE_CURL}")
    curl.chmod(curl.stat().st_mode | stat.S_IXUSR)
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / name).write_text(secret + "\n")
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CREDENTIALS_DIRECTORY": str(creds),
        "FAKE_CURL_LOG": str(tmp_path / "curl.json"),
    }


def _run(
    script: str, args: list[str], env: dict[str, str], body: str = "", mode: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPTS / script), *args],
        input=body,
        capture_output=True,
        text=True,
        env={**env, "FAKE_CURL_MODE": mode},
        check=False,
    )


def _curl(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "curl.json").read_text())


def _token() -> str:
    return f"{secrets.randbelow(10**9) + 10**8}:{secrets.token_urlsafe(26)}"


def _assert_nowhere(
    secret: str, result: subprocess.CompletedProcess[str], curl: dict[str, Any]
) -> None:
    assert secret not in result.stdout
    assert secret not in result.stderr
    assert not any(secret in a for a in curl["argv"])
    assert not any(secret in v for v in curl["env"].values())
    assert curl["searched"] and curl["hits"] == []
    # La búsqueda en /proc sí miró al proceso que lanzó curl: el bash del script.
    assert any("bash" in p for p in curl["parent"])


def _assert_curl_is_safe(curl: dict[str, Any]) -> None:
    """Los argumentos que protegen el secreto: sin .curlrc, solo https y nada que lo enseñe."""
    argv = curl["argv"]
    assert argv[0] == "-q"  # solo vale como primero
    assert argv[argv.index("--proto") + 1] == "=https"
    for forbidden in ("-v", "--verbose", "-L", "--location", "-k", "--insecure", "--trace"):
        assert forbidden not in argv
    assert not any(a.startswith(("-w", "--write-out", "--trace")) for a in argv)


@pytest.mark.parametrize("method", ["sendMessage", "getUpdates", "answerCallbackQuery"])
def test_the_token_reaches_curl_only_through_its_config(tmp_path: Path, method: str) -> None:
    token = _token()
    env = _setup(tmp_path, "telegram-token", token)
    body = '{"chat_id":-5,"text":"BTC 1m touch_up · ab12"}'
    result = _run("telegram.sh", [method], env, body)
    assert result.returncode == 0, result.stderr
    assert result.stdout == '{"ok":true,"result":[]}\n'
    assert result.stderr == ""
    curl = _curl(tmp_path)
    assert curl["config"] == f'url = "https://api.telegram.org/bot{token}/{method}"\n'
    assert curl["stdin"] == body
    _assert_curl_is_safe(curl)
    _assert_nowhere(token, result, curl)


def test_a_curl_error_with_the_url_is_scrubbed(tmp_path: Path) -> None:
    token = _token()
    env = _setup(tmp_path, "telegram-token", token)
    result = _run("telegram.sh", ["sendMessage"], env, "{}", mode="fail")
    assert result.returncode == 7
    assert "curl: (7) Failed to connect to" in result.stderr
    assert "bot<token>/sendMessage" in result.stderr
    _assert_nowhere(token, result, _curl(tmp_path))


@pytest.mark.parametrize(
    "token",
    [
        '123:abc" -o /tmp/x "',
        "123456789:short",
        "123456789:" + "a" * 30 + "\nurl = https://evil.example",
        "",
    ],
)
def test_a_token_that_does_not_look_like_one_is_refused_unseen(tmp_path: Path, token: str) -> None:
    env = _setup(tmp_path, "telegram-token", token)
    result = _run("telegram.sh", ["sendMessage"], env, "{}")
    assert result.returncode == 2
    assert "does not look like a bot token" in result.stderr
    assert not (tmp_path / "curl.json").exists()
    if token:
        assert token not in result.stderr


def test_an_unknown_method_or_no_credential_stops_before_curl(tmp_path: Path) -> None:
    env = _setup(tmp_path, "telegram-token", _token())
    assert _run("telegram.sh", ["deleteWebhook"], env).returncode == 2
    assert _run("telegram.sh", [], env).returncode == 2
    no_creds = {k: v for k, v in env.items() if k != "CREDENTIALS_DIRECTORY"}
    result = _run("telegram.sh", ["getUpdates"], no_creds)
    assert result.returncode == 2
    assert "telegram-token" in result.stderr
    assert not (tmp_path / "curl.json").exists()


def test_the_healthcheck_url_reaches_curl_only_through_its_config(tmp_path: Path) -> None:
    url = f"https://hc-ping.com/{secrets.token_hex(16)}"
    env = _setup(tmp_path, "healthcheck-url", url)
    result = _run("healthcheck.sh", [], env)
    assert result.returncode == 0, result.stderr
    curl = _curl(tmp_path)
    assert curl["config"] == f'url = "{url}"\n'
    _assert_curl_is_safe(curl)
    _assert_nowhere(url, result, curl)
    failed = _run("healthcheck.sh", [], env, mode="fail")
    assert failed.returncode == 7
    assert "<url>" in failed.stderr
    _assert_nowhere(url, failed, _curl(tmp_path))
    assert url.rsplit("/", 1)[1] not in failed.stderr


@pytest.mark.parametrize(
    "url", ["http://hc-ping.com/abc", 'https://hc-ping.com/a"b', "https://hc-ping.com/", "x"]
)
def test_a_healthcheck_url_that_is_not_https_is_refused(tmp_path: Path, url: str) -> None:
    env = _setup(tmp_path, "healthcheck-url", url)
    result = _run("healthcheck.sh", [], env)
    assert result.returncode == 2
    assert not (tmp_path / "curl.json").exists()


def _bot_token(last: str = "") -> str:
    """Un token inventado con la forma de los de BotFather: `<id>:AA` y 33 caracteres más."""
    rest = secrets.token_urlsafe(32)[:33]
    return f"{secrets.randbelow(10**9) + 10**8}:AA{rest[: 33 - len(last)]}{last}"


def _leaks(tmp_path: Path, name: str, text: str) -> int:
    """Pasa gitleaks, con las reglas del repo, por un archivo con `text`; su código de salida."""
    folder = tmp_path / name
    folder.mkdir()
    (folder / "note.md").write_text(text)
    cmd = ["gitleaks", "dir", "--config", str(ROOT / ".gitleaks.toml"), "--no-banner",
           "--log-level", "error", str(folder)]  # fmt: skip
    return subprocess.run(cmd, capture_output=True, check=False).returncode


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="needs gitleaks (check.sh)")
def test_gitleaks_sees_the_bot_token_and_the_ping_url_wherever_they_are(tmp_path: Path) -> None:
    # Generados aquí: escritos tal cual, el gitleaks de check.sh los vería en este archivo.
    token, ends_in_dash = _bot_token(), _bot_token("-")
    uuid = "-".join(secrets.token_hex(n) for n in (4, 2, 2, 2, 6))
    leaks = {
        "alone": f"{token}\n",
        "alone-dash": f"the token is {ends_in_dash} here\n",
        "assigned": f'token = "{token}"\n',
        "in-the-url": f"curl https://api.telegram.org/bot{token}/getUpdates\n",
        "ping-uuid": f"curl https://hc-ping.com/{uuid}\n",
        "ping-slug": f"curl https://hc-ping.com/{secrets.token_urlsafe(16)[:22]}/cayi-notify\n",
        "ping-upper": f"curl https://HC-PING.COM/{uuid}\n",  # menor 14 del revisor 3
    }
    for name, text in leaks.items():
        assert _leaks(tmp_path, name, text) == 1, name
    # Lo que no es un secreto: las recetas con su hueco y el uuid falso de los tests.
    fine = (
        "https://api.telegram.org/bot<token>/getUpdates and bot%s/%s\n"
        "https://hc-ping.com/<uuid> and https://hc-ping.com/0f5c2a6e-1b2c-4d3e-8f90-123456789abc\n"
    )
    assert _leaks(tmp_path, "fine", fine) == 0
