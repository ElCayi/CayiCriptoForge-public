"""email.sh, el destino de correo de cayi-notify, con un curl de verdad y un SMTP falso.

Ni la contraseña ni las direcciones salen del script más que hacia el servidor: ni en su salida,
ni en el argv o el entorno de ningún proceso. Y cada forma de fallar da la línea que espera el
repartidor (`reply`, en server/cayi-notify/src/email.rs).
"""

import os
import secrets
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

import smtp_fake

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "server" / "cayi-notify" / "scripts" / "email.sh"
MESSAGE = b"Subject: =?UTF-8?B?aG9sYQ==?=\r\n\r\naG9sYQ==\r\n.dot\r\n"

pytestmark = pytest.mark.skipif(
    shutil.which("curl") is None or shutil.which("openssl") is None, reason="needs curl, openssl"
)


@pytest.fixture
def account() -> dict[str, str]:
    """Una cuenta inventada, con los caracteres que romperían una línea de configuración."""
    return {
        "user": f"user-{secrets.token_hex(6)}@example.com",
        "password": f'p"\\ ={secrets.token_hex(8)}=',
        "from": f"from-{secrets.token_hex(6)}@example.com",
        "to": f"to-{secrets.token_hex(6)}@example.com",
    }


@pytest.fixture
def servers() -> Iterator[list[smtp_fake.Server]]:
    """Los servidores que abra un test: se cierran al acabar."""
    opened: list[smtp_fake.Server] = []
    yield opened
    for server in opened:
        server.close()


def run(
    folder: Path, how: str, credential: str, cert: Path | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Lanza el script con `credential` y con lo que le deja el repartidor en el entorno."""
    creds = folder / "creds"
    creds.mkdir(exist_ok=True)
    (creds / "email").write_text(credential)
    env = {"PATH": os.environ["PATH"], "CREDENTIALS_DIRECTORY": str(creds)}
    if cert:
        env["CURL_CA_BUNDLE"] = str(cert)
    return subprocess.run(
        ["bash", str(SCRIPT), how], input=MESSAGE, capture_output=True, env=env, check=False
    )


def credential(server: str, account: dict[str, str]) -> str:
    """Escribe la credencial como la deja admin.sh."""
    return f"server={server}\n" + "".join(f"{k}={v}\n" for k, v in account.items())


def talk(
    folder: Path, servers: list[smtp_fake.Server], account: dict[str, str], how: str = "send",
    mode: str = "ok", trusted: bool = True,
) -> tuple[smtp_fake.Server, str]:  # fmt: skip
    """Lanza el script contra un servidor en `mode`; comprueba que no enseña nada."""
    server = smtp_fake.Server(folder, mode)
    servers.append(server)
    server.secrets = list(account.values())
    cert = server.cert if trusted else None
    result = run(folder, how, credential(f"localhost:{server.port}", account), cert)
    assert result.returncode == 0 and result.stderr == b""
    assert not any(s.encode() in result.stdout for s in (*account.values(), "example.com"))
    return server, result.stdout.decode()


def test_the_message_arrives_and_nothing_private_is_seen_on_the_way(
    tmp_path: Path, servers: list[smtp_fake.Server], account: dict[str, str]
) -> None:
    server, said = talk(tmp_path, servers, account)
    assert said == "smtp=250 status=2.0.0 data=1 curl=0\n"
    head = f"From: {account['from']}\r\nTo: {account['to']}\r\n".encode()
    # Una línea que empieza por punto viaja con dos (RFC 5321): el servidor quita uno.
    assert server.messages == [head + MESSAGE.replace(b"\n.dot", b"\n..dot")]
    assert server.logins == [f"\0{account['user']}\0{account['password']}"]
    assert f"MAIL FROM:<{account['from']}>" in server.commands
    assert f"RCPT TO:<{account['to']}>" in server.commands
    # Saluda con un nombre fijo: el de la máquina acabaría en las cabeceras del correo.
    assert {c for c in server.commands if c.startswith("EHLO")} == {"EHLO cayi-notify"}
    assert server.hits == []
    argv = server.curls[0]
    assert argv[argv.index("-q") - 1].endswith("curl") or argv[0] == "-q"
    assert argv[argv.index("--proto") + 1] == "=smtp,smtps" and "--ssl-reqd" in argv
    shown = ("-v", "--verbose", "--trace", "--trace-ascii", "-k", "--insecure", "-w", "--write-out")
    assert not set(shown) & set(argv)


def test_the_search_would_see_a_secret_in_an_argument() -> None:
    secret = secrets.token_hex(12)
    with subprocess.Popen(["bash", "-c", "read -r _", secret], stdin=subprocess.PIPE) as process:
        assert smtp_fake.processes_with([secret]) == [f"{process.pid}/cmdline"]
        process.communicate(b"\n")


def test_check_logs_in_and_sends_nothing(
    tmp_path: Path, servers: list[smtp_fake.Server], account: dict[str, str]
) -> None:
    server, said = talk(tmp_path, servers, account, "check")
    assert said == "smtp=250 status=2.0.0 data=0 curl=0\n"
    assert server.logins and server.messages == []
    assert not any(c.startswith(("MAIL", "RCPT", "DATA")) for c in server.commands)
    _, said = talk(tmp_path, servers, account, "check", "login")
    assert said == "smtp=535 status=5.7.8 data=0 curl=67\n"


@pytest.mark.parametrize(
    ("mode", "said"),
    [
        ("login", "smtp=535 status=5.7.8 data=0 curl=67"),
        ("recipient", "smtp=550 status=5.1.1 data=0 curl=55"),
        ("limit-at-mail", "smtp=550 status=5.4.5 data=0 curl=55"),
        ("limit", "smtp=550 status=5.4.5 data=1 curl=8"),
        ("message", "smtp=550 status=5.7.1 data=1 curl=8"),
        ("later", "smtp=451 status=4.3.0 data=1 curl=8"),
        ("cut", "smtp=354 status=- data=1 curl=56"),
        ("greeting", "smtp=421 status=4.7.0 data=0 curl=8"),
    ],
)
def test_each_failure_says_its_codes_and_nothing_else(
    tmp_path: Path, servers: list[smtp_fake.Server], account: dict[str, str], mode: str, said: str
) -> None:
    server, line = talk(tmp_path, servers, account, mode=mode)
    assert line == f"{said}\n"
    assert server.hits == []


def test_without_tls_or_with_a_certificate_of_another_nothing_private_is_sent(
    tmp_path: Path, servers: list[smtp_fake.Server], account: dict[str, str]
) -> None:
    plain, said = talk(tmp_path, servers, account, mode="no-tls")
    assert said == "smtp=250 status=- data=0 curl=64\n"
    other, said = talk(tmp_path, servers, account, trusted=False)
    assert said.endswith(" data=0 curl=60\n")
    for server in (plain, other):
        assert server.logins == server.messages == []


@pytest.mark.parametrize(
    ("line", "wrong"),
    [
        ("server=smtp.example.com", "server= is not host:port"),
        ('server=x"\nurl = "http://evil.example:1', "a line that is not"),
        ("user=a:b", "user= is not a user name"),
        ("password=", "password= is empty"),
        ("password=contraseña", "password= is empty or not plain ASCII"),
        ("from=x y@example.com", "from= is not an address"),
        ("to=you@example.com, other@example.com", "to= is not an address"),
        ("bcc=other@example.com", "a line that is not"),
    ],
)
def test_a_bad_account_is_refused_without_showing_it(
    tmp_path: Path, account: dict[str, str], line: str, wrong: str
) -> None:
    good = credential("127.0.0.1:9", account)
    result = run(tmp_path, "send", good + line + "\n")
    assert result.returncode == 2 and result.stdout == b""
    said = result.stderr.decode()
    assert wrong in said and len(said.splitlines()) == 1
    assert not any(s in said for s in (*account.values(), "evil", "other@", "contraseña"))


def test_format_only_looks_at_the_account(tmp_path: Path, account: dict[str, str]) -> None:
    # Lo que usa admin.sh antes de ponerla: a un puerto donde no escucha nadie.
    result = run(tmp_path, "format", credential("127.0.0.1:9", account))
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    result = run(tmp_path, "format", credential("127.0.0.1", account))
    assert result.returncode == 2 and b"server= is not host:port" in result.stderr


def test_the_jail_probe_knows_a_mail_server_by_its_tls(
    tmp_path: Path, servers: list[smtp_fake.Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sin credenciales: que conteste por SMTP con TLS, aunque sea para decir que no.
    probe = ROOT / "server" / "cayi-alarms" / "jail-probe.sh"
    for mode, said in (("ok", "reached"), ("no-tls", "no-answer(curl:64)")):
        server = smtp_fake.Server(tmp_path, mode)
        servers.append(server)
        monkeypatch.setenv("CURL_CA_BUNDLE", str(server.cert))
        what = f"smtp:localhost:{server.port}"
        out = subprocess.run(["bash", str(probe), what], capture_output=True, text=True, check=True)
        assert out.stdout == f"probe {what} {said}\nprobe done\n"
        assert server.logins == []
    monkeypatch.delenv("CURL_CA_BUNDLE")
    out = subprocess.run(["bash", str(probe), what], capture_output=True, text=True, check=True)
    assert "no-answer" in out.stdout


def test_no_credential_or_an_unknown_order_stops_there(tmp_path: Path) -> None:
    result = run(tmp_path, "send", "")  # vacía: el correo, sin poner
    assert result.returncode == 2 and b"server= is not host:port" in result.stderr
    result = run(tmp_path, "verify", "")
    assert result.returncode == 2 and b"unknown order" in result.stderr
