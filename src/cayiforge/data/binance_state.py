"""Lo que la ingesta de Binance fija en el repo, en `binance-state/`, para que sobreviva al disco.

- `pins.txt`: la huella (sha256) de cada zip de Binance que usa la ingesta, una línea por zip con
  el formato de `sha256sum` (`<sha256>  <clave>`), así que se comprueba a mano desde `data/raw`
  con `sha256sum -c`. Las huellas de `data/raw` (los `.CHECKSUM` de al lado de cada zip) tienen
  que coincidir con estas: si no, la ingesta para. La ingesta añade las de cada zip nuevo (un mes
  o un día que entra) y lo dice; el cambio se ve en `git diff` y se cierra con un commit (Cayi,
  2026-11-27, A-2' = a).
- `repairs.json`: los días en que el zip mensual de velas de 1m trae velas malas y manda un
  archivo diario (`binance.repair`), con el porqué medido de cada uno (docs/datos.md, "Días
  rehechos de Binance").
- `rejected.txt`: las versiones de zips republicados que la ingesta rechazó (el viejo coincidía
  con los trades y el nuevo no), como `pins.txt`: con ellas sigue el zip guardado, sin parar.
- `exceptions.json`: las velas en que se ha medido que el 1h o el 1d de Binance se equivoca, con
  la diferencia exacta de cada campo (`witness.check`) y su porqué (docs/datos.md, "El testigo").
- `republications.txt`: cada versión republicada que la ingesta vio, aceptó o rechazó, con su
  hora (`<hora>  <qué>  <sha256>  <clave>`). De aquí sale el tope de republicados, y el informe
  mensual la usa si falta el registro de `data/raw`: los dos sobreviven a perder el disco.

Todo en archivos de texto ordenados, para que cada cambio sea una línea en el diff.
"""

import json
import subprocess
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

from cayiforge.data import binance, witness

# Relativo, como `data/catalog`: la ingesta se lanza desde la raíz del repo.
STATE_DIR = Path("binance-state")
PINS = "pins.txt"
REPAIRS = "repairs.json"
EXCEPTIONS = "exceptions.json"
REJECTED = "rejected.txt"
REPUBLICATIONS = "republications.txt"
# Lo que se apunta en `republications.txt` de una versión republicada.
SEEN = ("republished", "accepted", "rejected")


class Pins:
    """Las huellas del repo (`pins.txt`): clave del zip -> sha256.

    Lleva la cuenta de las que se añaden y de las que cambian, para decirlo al acabar (quien lo
    dice las vacía), y si hay algo sin guardar (`dirty`).
    """

    def __init__(self, path: Path, shas: dict[str, str]) -> None:
        self.path = path
        self.shas = shas
        self.added: list[str] = []
        self.replaced: list[str] = []
        self.dirty = False

    @classmethod
    def load(cls, state_dir: Path) -> "Pins":
        """Lee `pins.txt` de `state_dir`.

        :raises ValueError: si no existe (la ingesta no se lanzó desde la raíz del repo) o una
            línea no es `<sha256>  <clave>`.
        """
        path = state_dir / PINS
        return cls(path, dict(read_sha_lines(required(path))))

    def get(self, key: str) -> str | None:
        """La huella de `key`, o None si el repo aún no la tiene."""
        return self.shas.get(key)

    def add(self, key: str, sha: str) -> None:
        """Fija la huella de un zip que el repo no tenía.

        :raises ValueError: si ya tenía una (cambiarla es aceptar una republicación, no esto).
        """
        if key in self.shas:
            raise ValueError(f"{key} is already pinned in {self.path}")
        self.shas[key] = sha
        self.added.append(key)
        self.dirty = True

    def replace(self, key: str, sha: str) -> None:
        """Cambia la huella de un zip: Binance lo republicó y se aceptó la versión nueva.

        :raises ValueError: si no tenía ninguna.
        """
        if key not in self.shas:
            raise ValueError(f"{key} is not pinned in {self.path}")
        self.shas[key] = sha
        self.replaced.append(key)
        self.dirty = True

    def save(self) -> None:
        """Escribe `pins.txt` ordenado por clave, entero o nada (`binance.write_atomically`)."""
        text = "".join(f"{self.shas[k]}  {k}\n" for k in sorted(self.shas))
        binance.write_atomically(self.path, text.encode())
        self.dirty = False


def required(path: Path) -> Path:
    """Devuelve `path` si existe.

    :raises ValueError: si no, con dónde lanzar la ingesta: lo más probable es que no se lanzó
        desde la raíz del repo.
    """
    if not path.exists():
        raise ValueError(
            f"There is no {path}: run the ingest from the root of the repo, where {STATE_DIR}/ "
            "keeps what it pins (Binance's zips, the rebuilt days, the witness exceptions)"
        )
    return path


def read_sha_lines(path: Path) -> list[tuple[str, str]]:
    """Lee un archivo de líneas `<sha256>  <clave>` (`pins.txt`, `rejected.txt`).

    :raises ValueError: si una línea no lo es, o su clave no vale (`binance.check_key`).
    """
    pairs = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        sha, sep, key = line.partition("  ")
        if not sep or not binance.SHA256.fullmatch(sha):
            raise ValueError(f"{path}:{n} is not '<sha256>  <key>': {line[:80]!r}")
        binance.check_key(key)
        pairs.append((key, sha))
    return pairs


def pins_from_cache(raw_dir: Path) -> dict[str, str]:
    """Las huellas que guarda `raw_dir` junto a cada zip de `raw_dir/data`: clave -> sha256.

    Para fijarlas en el repo la primera vez (2026-11-27) desde la caché que ya había.

    :raises ValueError: si una huella no lleva zip al lado, o un zip no lleva huella.
    """
    shas = {}
    for pin in sorted((raw_dir / "data").rglob("*.zip.CHECKSUM")):
        zip_path = pin.with_name(pin.name.removesuffix(".CHECKSUM"))
        if not zip_path.exists():
            raise ValueError(f"{pin} has no zip next to it")
        key = zip_path.relative_to(raw_dir).as_posix()
        shas[key] = binance.sha256_of(pin.read_text(), f"the pin {pin}")
    unpinned = [
        p
        for p in (raw_dir / "data").rglob("*.zip")
        if not p.with_name(p.name + ".CHECKSUM").exists()
    ]
    if unpinned:
        raise ValueError(f"{len(unpinned)} zips in {raw_dir} have no pin, e.g. {unpinned[0]}")
    return shas


@dataclass(frozen=True)
class Repair:
    """Un día que se rehace con un archivo diario: `source` es "klines" o "trades"."""

    source: str
    why: str


@dataclass(frozen=True)
class KnownException:
    """Una vela en que el 1h o el 1d de Binance se equivoca: lo medido, campo a campo.

    `difference`: campo -> 1m agregado menos Binance, como texto con signo ("+28.044").
    """

    difference: dict[str, str]
    why: str


# Una vela del testigo: (par, intervalo, apertura "AAAA-MM-DD HH:MM" en UTC).
CandleKey = tuple[str, str, str]


@dataclass(frozen=True, order=True)
class Seen:
    """Una línea de `republications.txt`: qué pasó (`SEEN`) con la versión `sha` de `key`, y cuándo.

    `time`, en ISO 8601 con zona, como el registro de `data/raw`: así se ordena como texto.
    """

    time: str
    key: str
    kind: str
    sha: str


class State:
    """Todo `binance-state/`: las huellas, los días rehechos y las excepciones del testigo.

    La ingesta lo amplía (`add_repair`, `drop_exception`…) y lo guarda con `save` en cuanto
    decide algo, no al acabar el par: un corte entre medias dejaría `data/raw` con una versión y
    el repo con otra (B1 del revisor, tanda 2). `written` junta los archivos escritos hasta que
    alguien lo dice: cada cambio se cierra con un commit.
    """

    def __init__(
        self,
        state_dir: Path,
        pins: Pins,
        repairs: dict[str, dict[str, Repair]],
        exceptions: dict[CandleKey, KnownException],
        rejected: set[tuple[str, str]],
        seen: set[Seen] | None = None,
    ) -> None:
        self.dir = state_dir
        self.pins = pins
        self.repairs = repairs
        self.exceptions = exceptions
        self.rejected = rejected
        self.seen = seen if seen is not None else set()
        self.changed: set[str] = set()
        self.written: list[Path] = []

    @classmethod
    def load(cls, state_dir: Path) -> "State":
        """Lee los cinco archivos de `state_dir`.

        :raises ValueError: si falta alguno o alguna entrada no vale.
        """
        return cls(
            state_dir,
            Pins.load(state_dir),
            load_repairs(state_dir / REPAIRS),
            load_exceptions(state_dir / EXCEPTIONS),
            load_rejected(state_dir / REJECTED),
            load_seen(state_dir / REPUBLICATIONS),
        )

    def repairs_of(self, symbol: str) -> dict[str, str]:
        """Los días rehechos de `symbol`: día -> "klines" o "trades" (`binance.repair`)."""
        return {day: r.source for day, r in self.repairs.get(symbol, {}).items()}

    def witness_exceptions(self) -> dict[CandleKey, dict[str, str]]:
        """Las excepciones como las lee `witness.check`: vela -> diferencia."""
        return {key: dict(e.difference) for key, e in self.exceptions.items()}

    def add_repair(self, symbol: str, day: str, repair: Repair) -> None:
        """Añade un día rehecho.

        :raises ValueError: si ya estaba.
        """
        if day in self.repairs.get(symbol, {}):
            raise ValueError(f"{symbol} {day} is already in {self.dir / REPAIRS}")
        self.repairs.setdefault(symbol, {})[day] = repair
        self.changed.add(REPAIRS)

    def add_exception(self, key: CandleKey, exception: KnownException) -> None:
        """Añade una excepción del testigo.

        :raises ValueError: si ya había una para esa vela.
        """
        if key in self.exceptions:
            raise ValueError(f"{key} is already in {self.dir / EXCEPTIONS}")
        check_exception(key, exception.difference, self.dir / EXCEPTIONS)
        self.exceptions[key] = exception
        self.changed.add(EXCEPTIONS)

    def reject(self, key: str, sha: str) -> None:
        """Apunta que la versión `sha` de `key` se rechazó: con ella se sigue con la guardada."""
        self.rejected.add((key, sha))
        self.changed.add(REJECTED)

    def note(self, kind: str, key: str, sha: str, when: pd.Timestamp) -> None:
        """Apunta en `republications.txt` que la versión `sha` de `key` se vio, aceptó o rechazó."""
        self.seen.add(Seen(when.isoformat(), key, kind, sha))
        self.changed.add(REPUBLICATIONS)

    def republished_since(self, since: pd.Timestamp) -> set[tuple[str, str]]:
        """Las versiones republicadas (clave, sha256) vistas desde `since`."""
        return {
            (s.key, s.sha)
            for s in self.seen
            if s.kind == "republished" and pd.Timestamp(s.time) >= since
        }

    def drop_exception(self, key: CandleKey) -> KnownException:
        """Quita una excepción (Binance ha corregido esa vela) y la devuelve."""
        self.changed.add(EXCEPTIONS)
        return self.exceptions.pop(key)

    def save(self) -> list[Path]:
        """Escribe lo que ha cambiado, entero o nada cada archivo, y lo junta en `written`.

        :returns: los archivos escritos ahora.
        """
        # `pins.txt`, el último: si un corte cae entre dos archivos, "el repo tiene la huella
        # nueva" quiere decir que todo lo demás de esa aceptación ya está guardado (D-3 del
        # revisor-b, tanda 2).
        written = []
        if REJECTED in self.changed:
            text = "".join(f"{sha}  {key}\n" for key, sha in sorted(self.rejected))
            binance.write_atomically(self.dir / REJECTED, text.encode())
            written.append(self.dir / REJECTED)
        if REPUBLICATIONS in self.changed:
            text = "".join(f"{s.time}  {s.kind}  {s.sha}  {s.key}\n" for s in sorted(self.seen))
            binance.write_atomically(self.dir / REPUBLICATIONS, text.encode())
            written.append(self.dir / REPUBLICATIONS)
        if REPAIRS in self.changed:
            write_json(self.dir / REPAIRS, dump_repairs(self.repairs))
            written.append(self.dir / REPAIRS)
        if EXCEPTIONS in self.changed:
            write_json(self.dir / EXCEPTIONS, dump_exceptions(self.exceptions))
            written.append(self.dir / EXCEPTIONS)
        if self.pins.dirty:
            self.pins.save()
            written.append(self.pins.path)
        self.changed.clear()
        self.written += [path for path in written if path not in self.written]
        return written


def uncommitted(state_dir: Path) -> list[str] | None:
    """Los cambios de `state_dir` sin commit (`git status --porcelain`), o None si no se sabe.

    Un `git checkout`, `stash` o `reset --hard` los desharía: casi todo se rehace solo, pero
    conviene cerrarlos con un commit (D8 del revisor, tanda 2). None si git no está o
    `state_dir` no está en un repo.
    """
    try:
        done = subprocess.run(
            ["git", "-C", str(state_dir), "status", "--porcelain", "--", "."],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.splitlines() if done.returncode == 0 else None


def write_json(path: Path, data: object) -> None:
    """Escribe `data` en `path` como JSON legible (con sangría y en UTF-8), entero o nada."""
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    binance.write_atomically(path, text.encode())


def read_json(path: Path) -> object:
    """Lee un JSON de `binance-state/`.

    :raises ValueError: si no existe o no es JSON.
    """
    return json.loads(required(path).read_text())


def load_rejected(path: Path) -> set[tuple[str, str]]:
    """Lee `rejected.txt`: (clave, sha256) de cada versión rechazada.

    :raises ValueError: si no existe o una línea no vale.
    """
    return set(read_sha_lines(required(path)))


def load_seen(path: Path) -> set[Seen]:
    """Lee `republications.txt`.

    :raises ValueError: si no existe o una línea no es `<hora>  <qué>  <sha256>  <clave>`.
    """
    seen = set()
    for n, line in enumerate(required(path).read_text().splitlines(), 1):
        bad = ValueError(f"{path}:{n} is not '<time>  <what>  <sha256>  <key>': {line[:80]!r}")
        try:
            when, kind, sha, key = line.split("  ")
            pd.Timestamp(when).tz_convert("UTC")  # sin zona, TypeError
        except (ValueError, TypeError):
            raise bad from None
        if kind not in SEEN or not binance.SHA256.fullmatch(sha):
            raise bad
        binance.check_key(key)
        seen.add(Seen(when, key, kind, sha))
    return seen


def load_repairs(path: Path) -> dict[str, dict[str, Repair]]:
    """Lee `repairs.json`: par -> día -> `Repair`.

    :raises ValueError: si un par, un día o un archivo no valen, o falta el porqué.
    """
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not an object of pairs")
    repairs: dict[str, dict[str, Repair]] = {}
    for symbol, days in data.items():
        if symbol not in binance.SYMBOLS or not isinstance(days, dict):
            raise ValueError(f"{path}: {symbol!r} is not a Binance pair with its days")
        for day, entry in days.items():
            if (
                not isinstance(entry, dict)
                or set(entry) != {"source", "why"}
                or entry["source"] not in binance.DAILY_KEYS
                or not isinstance(entry["why"], str)
                or not entry["why"].strip()
                or pd.Timestamp(day).strftime("%Y-%m-%d") != day
            ):
                raise ValueError(f"{path}: {symbol} {day} is not {{source, why}}: {entry!r}")
            repairs.setdefault(symbol, {})[day] = Repair(entry["source"], entry["why"])
    return repairs


def dump_repairs(repairs: dict[str, dict[str, Repair]]) -> dict:
    """`repairs.json` de `repairs`, por par y por fecha."""
    return {
        symbol: {
            day: {"source": r.source, "why": r.why} for day, r in sorted(repairs[symbol].items())
        }
        for symbol in binance.SYMBOLS
        if repairs.get(symbol)
    }


def load_exceptions(path: Path) -> dict[CandleKey, KnownException]:
    """Lee `exceptions.json`: vela -> `KnownException`.

    :raises ValueError: si una entrada no tiene sus cinco campos, o una diferencia no vale.
    """
    data = read_json(path)
    if not isinstance(data, list):
        raise ValueError(f"{path} is not a list of exceptions")
    exceptions: dict[CandleKey, KnownException] = {}
    fields = {"symbol", "interval", "open", "difference", "why"}
    for entry in data:
        if not isinstance(entry, dict) or set(entry) != fields or not str(entry["why"]).strip():
            raise ValueError(f"{path}: an exception is not {sorted(fields)}: {entry!r}")
        key = (entry["symbol"], entry["interval"], entry["open"])
        check_exception(key, entry["difference"], path)
        if key in exceptions:
            raise ValueError(f"{path}: {key} appears twice")
        exceptions[key] = KnownException(dict(entry["difference"]), entry["why"])
    return exceptions


def check_exception(key: CandleKey, difference: object, path: Path) -> None:
    """Comprueba una excepción: par, intervalo y apertura que valgan, y campos con signo.

    :raises ValueError: si no.
    """
    symbol, interval, when = key
    if (
        symbol not in binance.SYMBOLS
        or interval not in witness.FREQS
        or pd.Timestamp(when).strftime("%Y-%m-%d %H:%M") != when
        or not isinstance(difference, dict)
        or not difference
        or not set(difference) <= set(witness.UNITS)
    ):
        raise ValueError(f"{path}: {key} is not a pair, interval and opening with its fields")
    for field, text in difference.items():
        try:
            value = Decimal(text)
        except (InvalidOperation, TypeError):
            raise ValueError(f"{path}: {key} {field} is not a number: {text!r}") from None
        if not str(text).startswith(("+", "-")) or not value:
            raise ValueError(f"{path}: {key} {field} is not a signed, non-zero number: {text!r}")


def dump_exceptions(exceptions: dict[CandleKey, KnownException]) -> list[dict]:
    """`exceptions.json` de `exceptions`, por par, apertura e intervalo."""
    return [
        {
            "symbol": symbol,
            "interval": interval,
            "open": when,
            "difference": exceptions[symbol, interval, when].difference,
            "why": exceptions[symbol, interval, when].why,
        }
        for symbol, interval, when in sorted(exceptions, key=lambda k: (k[0], k[2], k[1]))
    ]
