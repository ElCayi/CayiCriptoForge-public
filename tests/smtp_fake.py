"""Un servidor SMTP falso con TLS, en 127.0.0.1, para probar email.sh con un curl de verdad.

`mode` dice qué contesta mal (los nombres, en `Server._data` y `_answer`); con `starttls`, la
conexión empieza en claro. Mientras le llega el mensaje, busca los `secrets` en el argv y el
entorno de todos los procesos que puede leer: el script, su curl y sus sustituciones de proceso.
"""

import base64
import socket
import ssl
import subprocess
import threading
from contextlib import suppress
from io import BufferedRWPair
from pathlib import Path

LIMIT = "550 5.4.5 Daily user sending limit exceeded. For more, you@example.com"


def certificate(folder: Path) -> tuple[Path, Path]:
    """Crea con openssl un certificado autofirmado para `localhost`; devuelve cert y clave."""
    cert, key = folder / "cert.pem", folder / "key.pem"
    cmd = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
           "-out", str(cert), "-days", "2", "-subj", "/CN=localhost",
           "-addext", "subjectAltName=DNS:localhost"]  # fmt: skip
    subprocess.run(cmd, check=True, capture_output=True)
    return cert, key


def processes_with(secrets: list[str]) -> list[str]:
    """Busca `secrets` en el argv y el entorno de cada proceso; dice dónde, y no cuál."""
    hits = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        for what in ("cmdline", "environ"):
            with suppress(OSError):
                data = (proc / what).read_bytes()
                hits += [f"{proc.name}/{what}" for s in secrets if s.encode() in data]
    return hits


class Server:
    """El servidor: atiende las conexiones en hilos y apunta lo que le llega."""

    def __init__(self, folder: Path, mode: str = "ok", starttls: bool = True) -> None:
        """Escucha en un puerto libre (`port`), con un certificado que deja en `folder`."""
        self.cert, key = certificate(folder)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(self.cert, key)
        self.mode, self.starttls = mode, starttls
        self.secrets: list[str] = []
        self.hits: list[str] = []
        self.curls: list[list[str]] = []
        self.commands: list[str] = []
        self.logins: list[str] = []
        self.messages: list[bytes] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        """Deja de escuchar."""
        self.listener.close()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with suppress(OSError), connection:
            if not self.starttls:
                connection = self.context.wrap_socket(connection, server_side=True)
            self._talk(connection)

    def _talk(self, connection: socket.socket) -> None:
        stream = connection.makefile("rwb")
        self._say(stream, "421 4.7.0 busy" if self.mode == "greeting" else "220 fake ESMTP")
        while line := stream.readline():
            command = line.decode(errors="replace").strip()
            self.commands.append(command)
            word = command.split(" ")[0].upper()
            if word == "STARTTLS":
                self._say(stream, "220 go")
                connection = self.context.wrap_socket(connection, server_side=True)
                stream = connection.makefile("rwb")
            elif word == "AUTH":
                self._say(stream, "334 ")
                self.logins.append(base64.b64decode(stream.readline()).decode())
                self._answer(stream, "login", "535-5.7.8 Not accepted: you@example.com\r\n"
                             "535 5.7.8 bad", "235 2.7.0 Accepted")  # fmt: skip
            elif word == "DATA":
                if not self._data(stream):
                    return
            elif word == "EHLO":
                secure = isinstance(connection, ssl.SSLSocket) or self.mode == "no-tls"
                offer = "" if secure else "250-STARTTLS\r\n"
                self._say(stream, f"250-fake at your service\r\n{offer}250 AUTH PLAIN LOGIN")
            elif word == "MAIL":
                self._answer(stream, "limit-at-mail", LIMIT, "250 2.1.0 OK")
            elif word == "RCPT":
                no = "550-5.1.1 you@example.com does not exist\r\n550 5.1.1 bye"
                self._answer(stream, "recipient", no, "250 2.1.5 OK")
            elif word == "QUIT":
                self._say(stream, "221 2.0.0 bye")
                return
            else:
                self._say(stream, "250 2.0.0 OK")

    def _data(self, stream: BufferedRWPair) -> bool:
        """Recibe el mensaje y contesta; False si corta la conexión."""
        self._say(stream, "354 Go ahead")
        lines = []
        while (line := stream.readline()) not in (b".\r\n", b""):
            lines.append(line)
        self.hits += processes_with(self.secrets)
        for proc in Path("/proc").iterdir():
            with suppress(OSError):
                argv = (proc / "cmdline").read_bytes().decode(errors="replace").split("\0")
                if "--dump-header" in argv and "smtp" in " ".join(argv):
                    self.curls.append(argv[1:-1] if argv[0].endswith("curl") else argv)
        self.messages.append(b"".join(lines))
        if self.mode == "cut":
            return False
        answers = {
            "limit": LIMIT,
            "message": "550-5.7.1 unsolicited: you@example.com\r\n550 5.7.1 bye",
            "later": "451 4.3.0 try later",
        }
        self._say(stream, answers.get(self.mode, "250 2.0.0 OK"))
        return True

    def _answer(self, stream: BufferedRWPair, mode: str, no: str, yes: str) -> None:
        self._say(stream, no if self.mode == mode else yes)

    def _say(self, stream: BufferedRWPair, text: str) -> None:
        stream.write(f"{text}\r\n".encode())
        stream.flush()
