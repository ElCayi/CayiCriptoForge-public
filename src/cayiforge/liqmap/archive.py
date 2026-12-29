"""Archiva las fuentes gratuitas del mapa de liquidaciones en `data/raw/liqmap/`.

De data.binance.vision, cada zip con su .CHECKSUM (sha256) comprobado, como `data/binance.py`:
- los `metrics` diarios (interés abierto cada 5 min) de BTCUSDT (USDⓈ-M, desde 2020-09-01) y de
  BTCUSD_PERP (COIN-M, desde 2021-07-08);
- las `liquidationSnapshot` diarias de BTCUSD_PERP (2023-06-25 a 2024-10-14; las de USDⓈ-M ya
  no existen, binance-public-data#337);
- el mark price de 1m (`markPriceKlines`) de BTCUSDT desde 2020-08 y de BTCUSD_PERP de 2022-12 a
  2024-10 (lo que necesitan el modelo y su validación), mensual y, para el mes en curso, diario.

De Tardis, sin clave de API, el archivo gratuito del día 1 de cada mes con las liquidaciones de
BTCUSDT (`binance-futures/liquidations`). Tardis no publica sumas: el sha256 se apunta al bajarlo
en `tardis/manifest.jsonl` y se comprueba cada vez que se lee. Sus términos no dejan meter sus
datos en git ni en el simulador; aquí solo validan la maqueta.

Un archivo ya archivado que sigue cuadrando con su suma guardada no se vuelve a pedir (con
`--recheck`, se piden de nuevo los CHECKSUM de Binance, como hace la ingesta). La suma guardada es
su huella fija (`binance.fetch`): si Binance ha republicado un zip (publica otro CHECKSUM), no se
baja ni se pisa, se queda el guardado y el resumen dice cuántos (`skipped: republished`).
En noviembre de 2026 lo hace en masa con los `metrics` de BTCUSDT (docs/liquidaciones.md).

    uv run --frozen python -m cayiforge.liqmap.archive [--raw data/raw/liqmap] [--recheck]
"""

import argparse
import hashlib
import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from cayiforge.data import binance

RAW = Path("data/raw/liqmap")
TARDIS_URL = "https://datasets.tardis.dev/v1/binance-futures/liquidations/{y}/{m}/01/BTCUSDT.csv.gz"
# El primer día 1 con liquidaciones en Tardis; antes, archivo vacío (Mejora Continua, run 28).
TARDIS_FIRST = pd.Period("2019-11", "M")
REPUBLISHED = "skipped: republished"  # Binance publica otro CHECKSUM; se queda el guardado
WORKERS = 8  # descargas a la vez: data.binance.vision es una CDN, y así son minutos, no media hora


@dataclass(frozen=True)
class Daily:
    """Una serie diaria de data.binance.vision: `prefix` + `{day}.zip`, desde `first`."""

    name: str
    prefix: str
    first: str
    last: str | None = None  # None: hasta lo último publicado


DAILY = [
    Daily(
        "metrics BTCUSDT",
        "data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-",
        "2020-09-01",
    ),
    Daily(
        "metrics BTCUSD_PERP",
        "data/futures/cm/daily/metrics/BTCUSD_PERP/BTCUSD_PERP-metrics-",
        "2021-07-08",
    ),
    Daily(
        "liquidationSnapshot BTCUSD_PERP",
        "data/futures/cm/daily/liquidationSnapshot/BTCUSD_PERP/BTCUSD_PERP-liquidationSnapshot-",
        "2023-06-25",
        "2024-10-14",
    ),
]


@dataclass(frozen=True)
class Mark:
    """El mark de 1m de un símbolo: mensuales de `first` a `last` y diarios tras el último."""

    symbol: str
    market: str  # "um" o "cm"
    first: str  # mes, AAAA-MM
    last: str | None  # mes; None: hasta lo último, con los diarios del mes en curso

    def monthly_prefix(self) -> str:
        """El prefijo de los zips mensuales."""
        return f"data/futures/{self.market}/monthly/markPriceKlines/{self.symbol}/1m/"

    def daily_prefix(self, month: str) -> str:
        """El prefijo de los zips diarios de `month` (AAAA-MM)."""
        return (
            f"data/futures/{self.market}/daily/markPriceKlines/{self.symbol}/1m/"
            f"{self.symbol}-1m-{month}"
        )


MARKS = [
    # Un mes antes del primer metrics, para la primera entrada del modelo.
    Mark("BTCUSDT", "um", "2020-08", None),
    # Seis meses de arranque del modelo de COIN-M antes de su primera liquidación archivada.
    Mark("BTCUSD_PERP", "cm", "2022-12", "2024-10"),
]


def daily_keys(series: Daily) -> list[str]:
    """Lista los zips publicados de una serie diaria, año a año (S3 corta en 1000 claves)."""
    years = range(int(series.first[:4]), datetime.now(UTC).year + 1)
    keys = [k for y in years for k in binance.list_keys(f"{series.prefix}{y}-")]
    day = len(series.prefix)
    return [
        k
        for k in keys
        if k[day : day + 10] >= series.first
        and (series.last is None or k[day : day + 10] <= series.last)
    ]


def mark_keys(mark: Mark) -> list[str]:
    """Lista los zips del mark de 1m de `mark`, mensuales y diarios tras el último mensual."""
    monthly = [
        k
        for k in binance.list_keys(mark.monthly_prefix())
        if mark.first <= binance.month_of(k).strftime("%Y-%m") <= (mark.last or "9999-99")
    ]
    if mark.last is not None:
        return monthly
    after = binance.month_of(monthly[-1]) + 1
    daily = [
        k for m in (after, after + 1) for k in binance.list_keys(mark.daily_prefix(f"{m:%Y-%m}"))
    ]
    return monthly + daily


def read_verified(path: Path) -> bytes:
    """Lee un zip archivado de Binance, comprobado contra el .CHECKSUM guardado a su lado.

    :raises ValueError: si no coincide (el archivo se ha estropeado o lo ha tocado alguien).
    :raises FileNotFoundError: si falta el zip o su CHECKSUM.
    """
    data = path.read_bytes()
    try:
        binance.verify(data, path.with_name(path.name + ".CHECKSUM").read_text())
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from e
    return data


def archive_binance(key: str, raw: Path, recheck: bool) -> str:
    """Archiva un zip de Binance si falta o no cuadra; con `recheck`, contra el CHECKSUM de hoy.

    Un zip que Binance lista sin su .CHECKSUM no se archiva: no hay con qué comprobarlo. Uno que
    Binance ha republicado no se toca (`binance.fetch`).

    :returns: "kept", "downloaded" o "skipped: …" con el motivo: un HTTP de error, o
        `REPUBLISHED` (y, si la copia guardada ya no cuadra con su huella o no está, que lo dice).
    """
    path = raw / key
    if not recheck:
        try:
            read_verified(path)
            return "kept"
        except (FileNotFoundError, ValueError):
            pass
    existed = path.exists()
    before = path.read_bytes() if existed else b""
    try:
        data = binance.fetch(key, raw)
    except urllib.error.HTTPError as e:
        return f"skipped: HTTP {e.code} for {str(e.filename).rsplit('/', 1)[-1]}"
    except binance.Republished:
        try:
            read_verified(path)
        except (FileNotFoundError, ValueError):
            return f"{REPUBLISHED}, and the stored copy is damaged or gone: {path.name}"
        return REPUBLISHED
    return "kept" if existed and data == before else "downloaded"


def tardis_months(today: pd.Timestamp) -> list[pd.Period]:
    """Los meses cuyo día 1 ya ha pasado, desde el primero con liquidaciones en Tardis."""
    last = pd.Period(today, "M") if today.day > 1 else pd.Period(today, "M") - 1
    return list(pd.period_range(TARDIS_FIRST, last, freq="M"))


def tardis_path(raw: Path, month: pd.Period) -> Path:
    """Dónde se guarda el día 1 de `month`."""
    return raw / "tardis" / f"BTCUSDT-liquidations-{month:%Y-%m}-01.csv.gz"


def read_manifest(raw: Path) -> dict[str, dict[str, object]]:
    """Lee `tardis/manifest.jsonl`: por nombre de archivo, su url, tamaño y sha256."""
    path = raw / "tardis" / "manifest.jsonl"
    if not path.exists():
        return {}
    entries = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return {str(e["file"]): e for e in entries}


def read_tardis(raw: Path, month: pd.Period) -> bytes:
    """Lee el día 1 de `month` de Tardis, comprobado contra el sha256 del manifiesto.

    :raises ValueError: si no está en el manifiesto o no coincide.
    """
    path = tardis_path(raw, month)
    entry = read_manifest(raw).get(path.name)
    if entry is None:
        raise ValueError(f"{path.name} is not in the Tardis manifest")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError(f"{path}: sha256 does not match the manifest")
    return data


def archive_tardis(raw: Path, month: pd.Period, manifest: dict[str, dict[str, object]]) -> str:
    """Baja el día 1 de `month` si no está ya archivado y cuadrando con el manifiesto.

    Nunca sobrescribe un archivo apuntado: si el guardado no cuadra, para.

    :returns: "kept", "downloaded" o "unavailable (HTTP n)".
    :raises ValueError: si el archivo guardado no cuadra con su sha256.
    """
    path = tardis_path(raw, month)
    if path.name in manifest:
        read_tardis(raw, month)
        return "kept"
    url = TARDIS_URL.format(y=month.year, m=f"{month.month:02d}")
    try:
        with urllib.request.urlopen(url) as resp:
            data = resp.read()
    except urllib.error.HTTPError as e:
        return f"unavailable (HTTP {e.code})"
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    part.rename(path)
    entry = {
        "file": path.name,
        "url": url,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    with (raw / "tardis" / "manifest.jsonl").open("a") as f:
        f.write(json.dumps(entry) + "\n")
    manifest[path.name] = entry
    return "downloaded"


def summarize(name: str, keys: Iterable[str], results: Iterable[str], raw: Path) -> str:
    """Una línea por serie: cuántos archivos, cuántos nuevos, primero, último y tamaño."""
    pairs = list(zip(keys, results, strict=True))
    kept = [k for k, r in pairs if not r.startswith("skipped") or r == REPUBLISHED]
    size = sum((raw / k).stat().st_size for k in kept)
    new = [r for _, r in pairs].count("downloaded")
    span = f"{Path(kept[0]).name} .. {Path(kept[-1]).name}" if kept else "none"
    lines = [f"{name}: {len(kept)} files ({new} new), {span}, {size / 1e6:.1f} MB"]
    republished = [k for k, r in pairs if r == REPUBLISHED]
    if republished:
        lines.append(
            f"  {len(republished)} republished by Binance, the stored copy kept: "
            f"{Path(republished[0]).name} .. {Path(republished[-1]).name}"
        )
    lines += [f"  {r}" for _, r in pairs if r.startswith("skipped") and r != REPUBLISHED]
    return "\n".join(lines)


def main() -> None:
    """Archiva todo lo que falta e imprime un resumen por serie."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--raw", type=Path, default=RAW)
    parser.add_argument("--recheck", action="store_true", help="pedir de nuevo los CHECKSUM")
    args = parser.parse_args()
    socket.setdefaulttimeout(60)  # urllib no tiene tiempo límite por defecto: una descarga colgada
    raw: Path = args.raw
    series = [(d.name, daily_keys(d)) for d in DAILY]
    series += [(f"mark 1m {m.symbol}", mark_keys(m)) for m in MARKS]
    with ThreadPoolExecutor(WORKERS) as pool:
        for name, keys in series:
            results = list(pool.map(lambda k: archive_binance(k, raw, args.recheck), keys))
            print(summarize(name, keys, results, raw))
    manifest = read_manifest(raw)
    months = tardis_months(pd.Timestamp.now(tz="UTC"))
    results = [archive_tardis(raw, m, manifest) for m in months]
    missing = [f"{m}: {r}" for m, r in zip(months, results, strict=True) if r.startswith("unav")]
    got = [m for m, r in zip(months, results, strict=True) if not r.startswith("unav")]
    size = sum(tardis_path(raw, m).stat().st_size for m in got)
    print(
        f"Tardis liquidations BTCUSDT (day 1): {len(got)} files "
        f"({results.count('downloaded')} new), {size / 1e6:.1f} MB"
    )
    for line in missing:
        print(f"  not available: {line}")


if __name__ == "__main__":
    main()
