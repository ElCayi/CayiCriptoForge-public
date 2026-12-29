"""El guion que tienen que grabar igual los dos grabadores del mark, y lo que sale del de Python.

`server/cayi-recorder/src/mark/golden.json` lleva el guion y las horas selladas. El de Python lo
repite aquí, con el reloj y la conexión simulados (`test_hl_mark_recorder.py` compara), y el de
Rust, en los tests de su crate. Para rehacerlo, si cambia el guion:

    uv run python tests/mark_golden.py
"""

import gzip
import hashlib
import json
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server" / "hl-recorder"))

import hl_mark_recorder as mark  # noqa: E402

GOLDEN = ROOT / "server" / "cayi-recorder" / "src" / "mark" / "golden.json"


def stream_message(n: int) -> bytes:
    """El precio número `n` de un tramo: cambia cada tres, y a veces falta algún campo."""
    ctx = {
        "funding": "0.0000125", "openInterest": f"{37000 + n}.5", "oraclePx": f"{64949 + n % 7}.0",
        "markPx": f"{64900 + n // 3 % 50}.{n % 10 // 3}", "premium": f"-0.0004{n % 100}",
        "midPx": None if n % 17 == 0 else f"{64922 + n % 5}.5",
        "impactPxs": None if n % 23 == 0 else ["64922.0", f"{64923 + n % 5}.0", "x"],
    }  # fmt: skip
    return json.dumps({"channel": "activeAssetCtx", "data": {"coin": "BTC", "ctx": ctx}}).encode()


class Stage:
    """El reloj simulado y el guion: lo que llega, cuándo, y qué contesta cada `exchangeStatus`."""

    def __init__(self, scenario: dict) -> None:
        """Pone el reloj en su principio."""
        self.start = scenario["start"]
        self.mono, self.jumped = 0, 0
        self.clocks = list(scenario["clocks"])
        self.steps = []
        for at, kind, *rest in scenario["steps"]:
            if kind == "stream":
                until, every = rest
                times = range(at, until, every)
                self.steps += [(t, [["text", stream_message(n)]]) for n, t in enumerate(times)]
            elif kind == "jump":
                self.steps.append((at, rest[0]))
            else:
                self.steps.append((at, rest[0]))
        self.answers: list[tuple[int, dict]] = []
        self.recorder: mark.Recorder | None = None

    def wall(self) -> int:
        """La hora de pared, en ms."""
        return self.start + self.mono + self.jumped

    def sleep(self, seconds: Fraction) -> None:
        """Avanza el reloj; lo que llegaba entretanto, sin conexión, se pierde."""
        self.mono += round(seconds * 1000)
        while self.steps and self.steps[0][0] <= self.mono:
            self.steps.pop(0)

    def clock(self) -> None:
        """Contesta a una comprobación: su línea, `delay` ms después de la respuesta."""
        check = self.clocks.pop(0)
        if isinstance(check, str):
            self.answers.append((self.mono, {"t": self.wall(), "ev": "clock", "error": check}))
            return
        skew, rtt, delay = check
        line = {"t": self.wall() + rtt, "ev": "clock", "skew_ms": skew, "rtt_ms": rtt}
        self.answers.append((self.mono + rtt + delay, line))

    # Lo que mira el grabador de su cola de respuestas.
    def empty(self) -> bool:
        """Dice si no hay ninguna respuesta que ya haya llegado."""
        return not self.answers or self.answers[0][0] > self.mono

    def get(self) -> dict:
        """La siguiente respuesta."""
        return self.answers.pop(0)[1]


class Link(mark.Connection):
    """Una conexión que da lo del guion."""

    def __init__(self, stage: Stage) -> None:
        """Empieza sin nada pendiente."""
        self.stage = stage
        self.parser = mark.FrameParser()
        self.pending, self.failure = [], None
        self.sock = self  # `receive` lee de aquí

    def send_text(self, obj: object) -> None:
        """No hay nadie al otro lado."""

    def close(self) -> None:
        """Nada que cerrar."""

    def recv(self, _: int) -> bytes:
        """Lo siguiente del guion si llega antes de un segundo; si no, el segundo pasa."""
        stage = self.stage
        if not stage.steps or stage.steps[0][0] > stage.mono + 1000:
            stage.mono += 1000
            raise TimeoutError
        at, what = stage.steps.pop(0)
        stage.mono = max(stage.mono, at)
        if not stage.steps:
            assert stage.recorder is not None
            stage.recorder.stopping = True
        if isinstance(what, int):
            stage.jumped += what
            raise TimeoutError
        frames = b""
        for kind, body in what:
            data = body if isinstance(body, bytes) else str(body).encode()
            opcode = mark.TEXT
            if kind == "close":
                opcode, data = mark.CLOSE, int(body).to_bytes(2, "big")
            size = [len(data)] if len(data) < 126 else [126, *len(data).to_bytes(2, "big")]
            frames += bytes([0x80 | opcode, *size]) + data
        return frames


def python_files(scenario: dict) -> list[list]:
    """Graba el guion con el de Python; de cada hora, su nombre, sus líneas, su sha1 y la última."""
    stage = Stage(scenario)
    real = {name: getattr(mark.time, name) for name in ("time", "monotonic", "sleep")}
    others = mark.in_background, mark.os.getpid
    with tempfile.TemporaryDirectory() as tmp:
        recorder = mark.Recorder(Path(tmp), lambda: Link(stage), dict)
        stage.recorder = recorder
        recorder.results = stage  # type: ignore[assignment]
        # Fracciones, y no floats: los 10 s de silencio justos tienen que ser 10 s.
        mark.time.time = lambda: Fraction(stage.wall(), 1000)
        mark.time.monotonic = lambda: Fraction(stage.mono, 1000)
        mark.time.sleep = stage.sleep
        mark.in_background = lambda job: (
            stage.clock() if "results" in job.__code__.co_names else None
        )
        mark.os.getpid = lambda: 0
        try:
            recorder.run()
        finally:
            for name, function in real.items():
                setattr(mark.time, name, function)
            mark.in_background, mark.os.getpid = others
        files = []
        for path in sorted((Path(tmp) / "marks").iterdir()):
            text = gzip.decompress(path.read_bytes())
            lines = text.splitlines()
            files.append(
                [path.name, len(lines), hashlib.sha1(text).hexdigest(), lines[-1].decode()]
            )
    return files


if __name__ == "__main__":
    golden = json.loads(GOLDEN.read_text())
    golden["files"] = python_files(golden)
    GOLDEN.write_text(json.dumps(golden, indent=1, ensure_ascii=False) + "\n")
