"""Tests sin red del archivo de las fuentes del mapa de liquidaciones (`liqmap.archive`)."""

import gzip
import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.data import binance
from cayiforge.liqmap import archive


def write_binance(path: Path, data: bytes, checksum_of: bytes | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    digest = hashlib.sha256(checksum_of if checksum_of is not None else data).hexdigest()
    path.with_name(path.name + ".CHECKSUM").write_text(f"{digest}  {path.name}\n")


def test_read_verified_checks_the_stored_checksum(tmp_path: Path) -> None:
    good = tmp_path / "a.zip"
    write_binance(good, b"abc")
    assert archive.read_verified(good) == b"abc"
    bad = tmp_path / "b.zip"
    write_binance(bad, b"abc", checksum_of=b"abd")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        archive.read_verified(bad)


def test_archive_binance_keeps_a_file_that_still_matches(tmp_path: Path) -> None:
    key = "data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2021-05-19.zip"
    write_binance(tmp_path / key, b"abc")
    # Sin red: si intentara descargar, fallaría.
    assert archive.archive_binance(key, tmp_path, recheck=False) == "kept"


METRICS = "data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2024-05-{day}.zip"


@pytest.mark.parametrize("damaged", [False, True])
def test_archive_binance_skips_a_republished_zip_and_the_summary_counts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged: bool
) -> None:
    keys = [METRICS.format(day=d) for d in ("12", "13", "14")]
    for key in keys:
        write_binance(tmp_path / key, b"the stored one")
    if damaged:
        (tmp_path / keys[1]).write_bytes(b"the stored on")
    new = hashlib.sha256(b"the new one").hexdigest()

    def download(key: str) -> bytes:
        if key == keys[2] + ".CHECKSUM":  # el último, igual que se guardó
            return (tmp_path / key).read_bytes()
        assert key.endswith(".CHECKSUM"), "a republished zip is never downloaded"
        return f"{new}  x.zip\n".encode()

    monkeypatch.setattr(binance, "download", download)
    results = [archive.archive_binance(k, tmp_path, recheck=True) for k in keys]
    assert all((tmp_path / k).read_bytes().startswith(b"the stored on") for k in keys)
    summary = archive.summarize("metrics BTCUSDT", keys, results, tmp_path)
    if not damaged:
        assert results == [archive.REPUBLISHED, archive.REPUBLISHED, "kept"]
        assert summary.splitlines()[1] == (
            "  2 republished by Binance, the stored copy kept: BTCUSDT-metrics-2024-05-12.zip .. "
            "BTCUSDT-metrics-2024-05-13.zip"
        )
        assert summary.startswith("metrics BTCUSDT: 3 files (0 new)")
    else:
        assert results[1] == (
            f"{archive.REPUBLISHED}, and the stored copy is damaged or gone: "
            "BTCUSDT-metrics-2024-05-13.zip"
        )
        assert summary.startswith("metrics BTCUSDT: 2 files (0 new)")
        assert summary.splitlines()[-1] == f"  {results[1]}"


def test_read_tardis_checks_the_manifest(tmp_path: Path) -> None:
    # Con una fila inventada (test_liqmap_sources.py).
    month = pd.Period("2020-10", "M")
    path = archive.tardis_path(tmp_path, month)
    path.parent.mkdir(parents=True)
    csv = (
        "exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
        "binance-futures,BTCUSDT,1601510400500000,1601510400512000,,buy,10000.50,0.03\n"
    )
    data = gzip.compress(csv.encode())
    path.write_bytes(data)
    entry = {"file": path.name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    (path.parent / "manifest.jsonl").write_text(json.dumps(entry) + "\n")
    assert archive.read_tardis(tmp_path, month) == data
    path.write_bytes(gzip.compress(csv.replace("0.03", "0.04").encode()))
    with pytest.raises(ValueError, match="does not match the manifest"):
        archive.read_tardis(tmp_path, month)


def test_tardis_months_start_in_2019_11_and_skip_today_before_day_one() -> None:
    months = archive.tardis_months(pd.Timestamp("2026-11-23", tz="UTC"))
    assert months[0] == pd.Period("2019-11", "M") and months[-1] == pd.Period("2026-11", "M")
    on_first = archive.tardis_months(pd.Timestamp("2026-11-01", tz="UTC"))
    assert on_first[-1] == pd.Period("2026-10", "M")
