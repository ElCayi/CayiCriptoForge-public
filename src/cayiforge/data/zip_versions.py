"""Las dos versiones de un zip republicado: dónde se baja aparte la nueva y cómo se leen.

Se comparan por marca de tiempo (los trades, por `id`), nunca por posición: la única
republicación real medida (los `metrics` de liqmap) trae las mismas marcas desordenadas.
"""

import io
from pathlib import Path

import pandas as pd

from cayiforge.data import binance, witness
from cayiforge.data.catalog import fsync
from cayiforge.data.corrections import Run


def kind_of(key: str) -> str:
    """Qué es un zip de la ingesta: "1m", "witness" (1h o 1d), "trades" o "funding"."""
    if "/fundingRate/" in key:
        return "funding"
    if "/trades/" in key:
        return "trades"
    return "1m" if "/1m/" in key else "witness"


def day_of(key: str) -> pd.Timestamp:
    """El día de un zip diario (`…-2025-01-14.zip`)."""
    return pd.Timestamp(key.removesuffix(".zip")[-10:], tz="UTC")


def witness_interval(key: str) -> str:
    """El intervalo ("1h" o "1d") de un zip mensual del testigo."""
    return next(i for i in witness.FREQS if f"/{i}/" in key)


def staged_path(raw_dir: Path, key: str) -> Path:
    """Donde se baja aparte la versión nueva de un zip republicado."""
    return raw_dir / "republished" / key


def aside_path(raw_dir: Path, folder: str, key: str, sha: str, now: pd.Timestamp) -> Path:
    """Donde se aparta una versión de un zip: `<raw>/<folder>/<AAAAMMDDTHHMMSSZ>-<sha8>/<clave>`.

    Una carpeta por momento y versión, para que dos versiones del mismo zip apartadas el mismo
    día no caigan en el mismo sitio: la vieja es la única prueba de lo que había, y Binance ya no
    la sirve (B2 del revisor, tanda 2).

    :param folder: "superseded" (la vieja de lo aceptado) o "rejected" (la nueva rechazada).
    :param sha: el sha256 de la versión que se aparta.
    """
    return raw_dir / folder / f"{now:%Y%m%dT%H%M%SZ}-{sha[:8]}" / key


def rename_new(src: Path, dst: Path) -> None:
    """Renombra `src` a `dst`, que no puede existir: nunca pisa una versión apartada.

    Comprobar y luego renombrar basta: solo aparta zips la ingesta, o `resolve`, de uno en uno.

    :raises FileExistsError: si `dst` ya existe.
    """
    if dst.exists():
        raise FileExistsError(f"{dst} already exists; not overwriting it with {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)


def pin_text(change: binance.Republication, path: Path) -> bytes:
    """La huella de la versión nueva, como un .CHECKSUM de Binance (`<sha256>  <nombre>`)."""
    return f"{change.published}  {path.name}\n".encode()


def swap_in(raw_dir: Path, key: str, published: str, keep: Path) -> None:
    """Pone en su sitio la versión nueva de `key` (bajada aparte) y aparta la vieja a `keep`.

    Sirve también para retomar una aceptación cortada a medias: cada paso mira si ya se dio. La
    versión nueva sigue en `republished/` mientras no ha llegado a su sitio; hasta entonces, lo
    que esté en el sitio del zip es la vieja. Una huella que ya es la nueva no se aparta.

    :param published: el sha256 de la versión nueva.
    :param keep: donde va la vieja (`aside_path`), con su huella al lado.
    """
    old, old_pin = raw_dir / key, binance.pin_path(raw_dir, key)
    new = staged_path(raw_dir, key)
    if new.exists():
        if old.exists():
            rename_new(old, keep)
        if old_pin.exists() and binance.sha256_of(old_pin.read_text()) != published:
            rename_new(old_pin, keep.with_name(old_pin.name))
        old.parent.mkdir(parents=True, exist_ok=True)
        binance.write_atomically(old_pin, f"{published}  {old.name}\n".encode())
        rename_new(new, old)
    new.with_name(new.name + ".CHECKSUM").unlink(missing_ok=True)
    for folder in {old.parent, keep.parent, new.parent}:
        if folder.exists():
            fsync(folder)


def download_new(change: binance.Republication, run: Run) -> bytes:
    """Baja aparte, con su huella, la versión nueva de un zip republicado, sin tocar el viejo.

    Si ya estaba bajada (una ingesta anterior que paró) y da el sha256 publicado, la reutiliza.
    Unos trades cuentan para los topes de trades de la ingesta; todo, para el del disco.

    :raises CapReached: si no cabe en los topes.
    :raises ValueError: si la descarga no da el sha256 publicado.
    """
    path = staged_path(run.raw_dir, change.key)
    if path.exists():
        data = path.read_bytes()
        try:
            binance.verify(data, change.published)
            return data
        except ValueError:
            pass
    size = binance.size_of(change.key)
    if kind_of(change.key) == "trades":
        run.charge_trades(change.key, size)
    else:
        run.check_disk(size)
    data = binance.download(change.key)
    try:
        binance.verify(data, change.published)
    except ValueError as e:
        raise ValueError(f"{change.key}, its new version: {e}") from e
    path.parent.mkdir(parents=True, exist_ok=True)
    binance.write_atomically(path.with_name(path.name + ".CHECKSUM"), pin_text(change, path))
    binance.write_atomically(path, data)
    return data


def same_content(kind: str, key: str, old: bytes, new: bytes) -> bool:
    """Dice si dos versiones de un zip traen lo mismo, fila a fila por su marca o su `id`."""
    if kind == "trades":
        return trades_table(old).equals(trades_table(new))
    if kind == "funding":
        return funding_table(old).equals(funding_table(new))
    step = (
        binance.ONE_MINUTE if kind == "1m" else pd.Timedelta(witness.FREQS[witness_interval(key)])
    )
    return klines(old, step).equals(klines(new, step))


def klines(data: bytes, step: pd.Timedelta) -> pd.DataFrame:
    """Las velas de un zip, ordenadas por su apertura (`binance.parse_klines`)."""
    return binance.parse_klines(data, step).sort_index()


def trades_table(data: bytes) -> pd.DataFrame:
    """Las operaciones de un zip de trades, como texto, indexadas y ordenadas por `id`."""
    _, text = binance.zipped_csv(data)
    df = pd.read_csv(
        io.StringIO(text),
        header=0 if binance.has_header(text) else None,
        names=binance.TRADE_COLUMNS,
        dtype=str,
    )
    df.index = df.pop("id").astype("int64")
    return df.sort_index()


def funding_table(data: bytes) -> pd.DataFrame:
    """Los pagos de un zip de funding, como texto, indexados y ordenados por su hora (ms)."""
    name, text = binance.zipped_csv(data)
    df = pd.read_csv(io.StringIO(text), dtype=str)
    if list(df.columns) != ["calc_time", "funding_interval_hours", "last_funding_rate"]:
        raise ValueError(f"{name!r}: unexpected columns {list(df.columns)}")
    df.index = df.pop("calc_time").astype("int64")
    return df.sort_index()


def changed_days(before: pd.DataFrame, after: pd.DataFrame) -> list[pd.Timestamp]:
    """Los días con algún minuto distinto, que falta o que sobra entre dos versiones de velas."""
    index = before.index.union(after.index)
    a, b = before.reindex(index), after.reindex(index)
    differ = ~((a == b) | (a.isna() & b.isna())).all(axis=1)
    return sorted({pd.Timestamp(t).normalize() for t in index[differ.to_numpy()]})
