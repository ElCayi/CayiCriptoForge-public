"""Tests sin red de la huella fija de los zips de Binance (`binance.fetch`, Bn-B)."""

import hashlib
import io
import zipfile
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from binance_fakes import empty_state
from cayiforge.data import binance, binance_state, corrections, ingest, republished, witness

KEY = "data/futures/um/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01.zip"


class Response(io.BytesIO):
    """Lo que devuelve `urlopen`: el cuerpo y sus cabeceras."""

    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        super().__init__(body)
        self.headers = headers or {}

    def __enter__(self) -> "Response":
        return self


def checksum(data: bytes) -> bytes:
    """El .CHECKSUM que publica Binance para un zip con `data`."""
    return f"{hashlib.sha256(data).hexdigest()}  BTCUSDT-1m-2025-01.zip\n".encode()


class Binance:
    """Lo que publica Binance hoy, y qué se le ha pedido."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
        self.files = {KEY: data, KEY + ".CHECKSUM": checksum(data)}
        self.asked: list[str] = []
        monkeypatch.setattr(binance, "download", self.download)

    def download(self, key: str) -> bytes:
        self.asked.append(key)
        return self.files[key]

    def republish(self, data: bytes) -> None:
        self.files = {KEY: data, KEY + ".CHECKSUM": checksum(data)}


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> Binance:
    return Binance(monkeypatch, b"the first zip")


def stored(raw: Path) -> tuple[bytes, bytes]:
    """El zip guardado y su huella."""
    path = raw / KEY
    return path.read_bytes(), path.with_name(path.name + ".CHECKSUM").read_bytes()


def test_the_first_download_pins_its_checksum(tmp_path: Path, published: Binance) -> None:
    assert binance.fetch(KEY, tmp_path) == b"the first zip"
    assert stored(tmp_path) == (b"the first zip", checksum(b"the first zip"))
    assert sorted(p.name for p in (tmp_path / KEY).parent.iterdir()) == [
        "BTCUSDT-1m-2025-01.zip",
        "BTCUSDT-1m-2025-01.zip.CHECKSUM",
    ]


def test_a_pinned_zip_is_reused_without_downloading_it(tmp_path: Path, published: Binance) -> None:
    binance.fetch(KEY, tmp_path)
    published.asked.clear()
    assert binance.fetch(KEY, tmp_path) == b"the first zip"
    assert published.asked == [KEY + ".CHECKSUM"]


def test_a_download_that_does_not_match_writes_nothing(tmp_path: Path, published: Binance) -> None:
    published.files[KEY] = b"a tampered zip"
    with pytest.raises(ValueError, match="sha256 mismatch"):
        binance.fetch(KEY, tmp_path)
    assert not (tmp_path / "data").exists()


def test_a_zip_damaged_on_disk_comes_back_with_the_same_sha256(
    tmp_path: Path, published: Binance, capsys: pytest.CaptureFixture[str]
) -> None:
    binance.fetch(KEY, tmp_path)
    (tmp_path / KEY).write_bytes(b"the first zi")
    assert binance.fetch(KEY, tmp_path) == b"the first zip"
    assert stored(tmp_path) == (b"the first zip", checksum(b"the first zip"))
    assert "damaged on disk" in capsys.readouterr().err


def test_a_republished_zip_stops_without_touching_anything(
    tmp_path: Path, published: Binance
) -> None:
    binance.fetch(KEY, tmp_path)
    before = stored(tmp_path)
    published.republish(b"the second zip")
    published.asked.clear()
    with pytest.raises(binance.Republished) as caught:
        binance.fetch(KEY, tmp_path)
    assert stored(tmp_path) == before
    assert published.asked == [KEY + ".CHECKSUM"]  # el zip nuevo, ni se baja
    (change,) = caught.value.changes
    assert change == binance.Republication(
        KEY,
        hashlib.sha256(b"the first zip").hexdigest(),
        hashlib.sha256(b"the second zip").hexdigest(),
    )
    assert str(change).startswith(f"{KEY}: pinned sha256 ")


def test_with_a_list_a_republished_zip_is_noted_and_the_pinned_one_returned(
    tmp_path: Path, published: Binance
) -> None:
    binance.fetch(KEY, tmp_path)
    before = stored(tmp_path)
    published.republish(b"the second zip")
    republished: list[binance.Republication] = []
    assert binance.fetch(KEY, tmp_path, republished) == b"the first zip"
    assert [c.key for c in republished] == [KEY]
    assert stored(tmp_path) == before


def test_a_republished_zip_whose_stored_copy_is_damaged_stops(
    tmp_path: Path, published: Binance
) -> None:
    binance.fetch(KEY, tmp_path)
    (tmp_path / KEY).write_bytes(b"the first zi")
    published.republish(b"the second zip")
    with pytest.raises(ValueError, match="the stored copy: sha256 mismatch"):
        binance.fetch(KEY, tmp_path, [])
    assert (tmp_path / KEY).read_bytes() == b"the first zi"


def test_a_republished_zip_that_is_no_longer_stored_stops_even_with_a_list(
    tmp_path: Path, published: Binance
) -> None:
    binance.fetch(KEY, tmp_path)
    (tmp_path / KEY).unlink()
    published.republish(b"the second zip")
    with pytest.raises(binance.Republished):
        binance.fetch(KEY, tmp_path, [])
    assert not (tmp_path / KEY).exists()


@pytest.mark.parametrize(
    ("spoil", "error"),
    [
        ("pin", r"the pin .*BTCUSDT-1m-2025-01\.zip\.CHECKSUM does not start with a sha256: ''"),
        ("published", r"\.CHECKSUM Binance publishes today does not start with a sha256: ''"),
        ("garbage", r"publishes today does not start with a sha256: '<html><body>Service"),
    ],
)
def test_a_checksum_that_is_not_one_stops_and_says_which(
    tmp_path: Path, published: Binance, spoil: str, error: str
) -> None:
    binance.fetch(KEY, tmp_path)
    pin = tmp_path / (KEY + ".CHECKSUM")
    if spoil == "pin":  # lo que podía dejar un apagón antes del fsync
        pin.write_bytes(b"")
    else:
        text = b"" if spoil == "published" else b"<html><body>Service unavailable</body></html>"
        published.files[KEY + ".CHECKSUM"] = text
    before = sorted((p, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file())
    republished: list[binance.Republication] = []
    with pytest.raises(ValueError, match=error):
        binance.fetch(KEY, tmp_path, republished)
    assert republished == []  # nunca una republicación falsa
    assert sorted((p, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()) == before


def test_each_write_is_flushed_to_disk_before_and_after_its_rename(
    tmp_path: Path, published: Binance, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[str] = []
    monkeypatch.setattr(binance, "fsync", lambda path: synced.append(path.name))
    binance.fetch(KEY, tmp_path)
    assert synced == [
        "BTCUSDT-1m-2025-01.zip.CHECKSUM.part",
        "1m",
        "BTCUSDT-1m-2025-01.zip.part",
        "1m",
    ]


def test_every_request_has_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[float] = []

    def urlopen(url: str, timeout: float) -> Response:
        timeouts.append(timeout)
        listing = b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"/>'
        return Response(listing if "prefix=" in url else b"a zip")

    monkeypatch.setattr(binance.urllib.request, "urlopen", urlopen)
    binance.download(KEY)
    binance.list_keys("data/futures/um/monthly/klines/BTCUSDT/1m/")
    assert timeouts == [binance.TIMEOUT_S, binance.TIMEOUT_S]


@pytest.mark.parametrize(
    "key",
    ["/tmp/planted.zip", "data/../../escaped.zip", "data/futures/../../../escaped.zip", "x.zip"],
)
def test_a_key_that_leaves_the_raw_dir_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    # Las sondas absolute_key y dotdot_key del revisor: antes escribían fuera de raw_dir.
    raw = tmp_path / "raw"
    monkeypatch.setattr(binance, "download", lambda _: pytest.fail("nothing is asked"))
    with pytest.raises(ValueError, match="stays inside the raw dir"):
        binance.fetch(key, raw)
    assert list(tmp_path.iterdir()) == []


def s3_listing(*keys: str) -> bytes:
    """Un listado de S3 con `keys`."""
    contents = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in keys)
    return (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<IsTruncated>false</IsTruncated>{contents}</ListBucketResult>"
    ).encode()


@pytest.mark.parametrize(
    ("key", "error"),
    [
        ("data/futures/um/monthly/klines/BTCUSDC/1m/BTCUSDC-1m-2025-01.zip", "a key outside it"),
        ("data/futures/um/monthly/klines/BTCUSDT/1m/../../../../x.zip", "inside the raw dir"),
    ],
)
def test_a_listing_with_a_foreign_key_is_refused(
    monkeypatch: pytest.MonkeyPatch, key: str, error: str
) -> None:
    monkeypatch.setattr(
        binance.urllib.request, "urlopen", lambda *_, **__: Response(s3_listing(KEY, key))
    )
    with pytest.raises(ValueError, match=error):
        binance.list_keys("data/futures/um/monthly/klines/BTCUSDT/1m/")


def test_a_zip_too_large_unzipped_is_not_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("BTCUSDT-trades-2025-01-14.csv", "0" * 2_000)
    monkeypatch.setattr(binance, "MAX_CSV_BYTES", 1_000)
    with pytest.raises(ValueError, match="2,000 bytes unzipped, more than 1,000"):
        binance.zipped_csv(buf.getvalue())


def test_a_download_too_large_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(binance.urllib.request, "urlopen", lambda *_, **__: Response(b"x" * 11))
    monkeypatch.setattr(binance, "MAX_DOWNLOAD_BYTES", 10)
    with pytest.raises(ValueError, match="larger than 10 bytes"):
        binance.download(KEY)


@pytest.mark.parametrize(
    ("headers", "cut"),
    [({"Content-Length": "1000"}, True), ({}, False), ({"Content-Length": "100"}, False)],
)
def test_a_download_shorter_than_its_length_says_it_was_cut(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], cut: bool
) -> None:
    # Lo de probe10 del revisor: promete 1000 bytes y manda 100.
    monkeypatch.setattr(
        binance.urllib.request, "urlopen", lambda *_, **__: Response(b"x" * 100, headers)
    )
    if cut:
        with pytest.raises(binance.CutDownload, match="was cut at 100 of 1,000 bytes"):
            binance.download(KEY)
    else:
        assert binance.download(KEY) == b"x" * 100


def test_a_stored_zip_without_its_pin_is_left_alone(tmp_path: Path, published: Binance) -> None:
    path = tmp_path / KEY
    path.parent.mkdir(parents=True)
    path.write_bytes(b"the first zip")
    with pytest.raises(ValueError, match="has no pinned"):
        binance.fetch(KEY, tmp_path)
    assert list(path.parent.iterdir()) == [path]


def test_the_pin_is_written_before_the_zip(
    tmp_path: Path, published: Binance, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Si el proceso muere entre los dos, queda la huella, y con ella se comprueba el zip después;
    # al revés quedaría un zip sin huella, que fetch no acepta.
    write = binance.write_atomically

    def dies_writing_the_zip(path: Path, data: bytes) -> None:
        if path.suffix == ".zip":
            raise KeyboardInterrupt
        write(path, data)

    monkeypatch.setattr(binance, "write_atomically", dies_writing_the_zip)
    with pytest.raises(KeyboardInterrupt):
        binance.fetch(KEY, tmp_path)
    assert not (tmp_path / KEY).exists()
    assert (tmp_path / (KEY + ".CHECKSUM")).read_bytes() == checksum(b"the first zip")
    monkeypatch.setattr(binance, "write_atomically", write)
    assert binance.fetch(KEY, tmp_path) == b"the first zip"


def test_a_pin_without_its_zip_downloads_the_zip(tmp_path: Path, published: Binance) -> None:
    # Lo que deja una ejecución que muere tras escribir la huella.
    binance.fetch(KEY, tmp_path)
    (tmp_path / KEY).unlink()
    assert binance.fetch(KEY, tmp_path) == b"the first zip"
    assert stored(tmp_path) == (b"the first zip", checksum(b"the first zip"))


def note_republished(*args: object) -> None:
    """Hace de `load_1m` o `funding_updates` cuando Binance ha republicado un zip de los suyos."""
    (cache,) = [a for a in args if isinstance(a, binance.Cache)]
    cache.republished.append(binance.Republication(KEY, "a" * 64, "b" * 64))


def test_the_ingest_writes_nothing_of_a_pair_with_a_republished_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def load_1m(*args: object) -> tuple[pd.DataFrame, list[str]]:
        note_republished(*args)
        return pd.DataFrame(), []

    def funding_updates(*args: object) -> list[object]:
        note_republished(*args)
        return []

    def published(*args: object) -> dict[str, pd.DataFrame]:
        note_republished(*args)
        return {}

    def settle(symbol: str, reading: object, cache: binance.Cache, *_: object) -> object:
        settled.append(len(cache.republished))
        stop = corrections.Stop("republished", "Binance republished x and it does not match")
        return corrections.Outcome(stops=[stop], notes=["accepted another one"])

    settled: list[int] = []
    monkeypatch.setattr(binance, "available_zips", lambda _: [KEY])
    monkeypatch.setattr(binance, "load_1m", load_1m)
    monkeypatch.setattr(binance, "funding_updates", funding_updates)
    monkeypatch.setattr(witness, "published", published)
    monkeypatch.setattr(witness, "compare", lambda *_: ({}, set(), {}))
    monkeypatch.setattr(republished, "settle_republished", settle)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    warning = ingest.ingest_binance(catalog, "BTCUSDT", tmp_path / "raw", empty_state(tmp_path))
    assert settled == [3]  # lo lee todo antes de resolver
    assert warning is not None
    assert warning.startswith(
        "STOPPED: the ingest of BTCUSDT found 1 thing it cannot check on its own"
    )
    assert "Binance republished x and it does not match\n  dossier: " in warning
    assert not (tmp_path / "catalog").exists()


def test_the_ingest_stops_on_a_republished_zip_it_no_longer_keeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def load_1m(*args: object) -> tuple[pd.DataFrame, list[str]]:
        gone = binance.Republication(KEY, "a" * 64, "b" * 64, kept=False)
        raise binance.Republished([gone])

    monkeypatch.setattr(binance, "available_zips", lambda _: [KEY])
    monkeypatch.setattr(binance, "load_1m", load_1m)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    warning = ingest.ingest_binance(catalog, "BTCUSDT", tmp_path / "raw", empty_state(tmp_path))
    assert warning is not None and "republished 1 zips" in warning
    assert "This list may be short" in warning
    assert "accepting it means moving that pin away" in warning
    assert not (tmp_path / "catalog").exists()


def test_a_republished_zip_with_only_its_pin_says_so(tmp_path: Path, published: Binance) -> None:
    binance.fetch(KEY, tmp_path)
    (tmp_path / KEY).unlink()
    published.republish(b"the second zip")
    with pytest.raises(binance.Republished) as caught:
        binance.fetch(KEY, tmp_path, [])
    (change,) = caught.value.changes
    assert not change.kept
    assert str(change).endswith("(the stored zip is gone: only its pin is left)")
    warning = ingest.republished_warning("BTCUSDT", caught.value.changes, complete=False)
    assert "This list may be short" in warning
    assert "accepting it means moving that pin away" in warning
    assert "that this PC already keeps" not in warning


def test_a_stopped_pair_does_not_stop_the_others_and_ends_with_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ingested: list[str] = []

    def ingest_binance(
        catalog: ParquetDataCatalog, symbol: str, raw: Path, state: binance_state.State, *_: object
    ) -> str | None:
        ingested.append(symbol)
        return "STOPPED: the BTCUSDT one" if symbol == "BTCUSDT" else None

    monkeypatch.setattr(ingest, "ingest_binance", ingest_binance)
    hyperliquid: list[bool] = []
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda *_: hyperliquid.append(True) or [])
    monkeypatch.chdir(tmp_path)
    empty_state(tmp_path)
    monkeypatch.setattr("sys.argv", ["ingest"])
    with pytest.raises(SystemExit) as caught:
        ingest.main()
    assert caught.value.code == ingest.BINANCE_STOP
    assert ingested == ["BTCUSDT", "BTCUSDC"]
    assert hyperliquid == [True]
    assert capsys.readouterr().err.strip().endswith("STOPPED: the BTCUSDT one")


def fail_btcusdt(
    catalog: ParquetDataCatalog, symbol: str, raw: Path, state: binance_state.State, *_: object
) -> str | None:
    """Hace de `ingest_binance`: BTCUSDT revienta con un zip sin huella; BTCUSDC va bien."""
    if symbol == "BTCUSDT":
        raise ValueError("x.zip has no pinned x.zip.CHECKSUM next to it")
    return None


def test_a_download_error_stops_its_pair_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ingested: list[str] = []

    def ingest_binance(
        catalog: ParquetDataCatalog, symbol: str, raw: Path, state: binance_state.State, *_: object
    ) -> str | None:
        ingested.append(symbol)
        return fail_btcusdt(catalog, symbol, raw, state, *_)

    monkeypatch.setattr(ingest, "ingest_binance", ingest_binance)
    hyperliquid: list[bool] = []
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda *_: hyperliquid.append(True) or [])
    monkeypatch.chdir(tmp_path)
    empty_state(tmp_path)
    monkeypatch.setattr("sys.argv", ["ingest"])
    with pytest.raises(SystemExit) as caught:
        ingest.main()
    assert caught.value.code == ingest.BINANCE_STOP
    assert ingested == ["BTCUSDT", "BTCUSDC"]
    assert hyperliquid == [True]
    err = capsys.readouterr().err
    stop = "STOPPED: the ingest of BTCUSDT failed before writing anything (ValueError: x.zip has"
    assert err.count(stop) == 2
    assert err.count("Traceback (most recent call last)") == 1
    assert "BTCUSDT was not touched" in err


def test_a_stop_is_printed_even_if_hyperliquid_fails_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def ingest_hyperliquid(*_: object) -> list[str]:
        raise ConnectionError("the API is down")

    monkeypatch.setattr(ingest, "ingest_binance", fail_btcusdt)
    monkeypatch.setattr(ingest, "ingest_hyperliquid", ingest_hyperliquid)
    monkeypatch.chdir(tmp_path)
    empty_state(tmp_path)
    monkeypatch.setattr("sys.argv", ["ingest"])
    with pytest.raises(ConnectionError):
        ingest.main()
    assert "STOPPED: the ingest of BTCUSDT failed" in capsys.readouterr().err


def test_a_stale_server_wins_over_a_stopped_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # El 4 (el servidor ha dejado de grabar) es más urgente: la ventana de la API se va perdiendo.
    monkeypatch.setattr(ingest, "ingest_binance", fail_btcusdt)
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda *_: [])
    monkeypatch.setattr(ingest, "pull_from_server", lambda *_: ({}, {}, False))
    monkeypatch.setattr(ingest.recorded, "stale", lambda *_: ["1m: nothing since yesterday"])
    monkeypatch.chdir(tmp_path)
    empty_state(tmp_path)
    monkeypatch.setattr("sys.argv", ["ingest", "--recorded-tar", "pull.tar"])
    with pytest.raises(SystemExit) as caught:
        ingest.main()
    assert caught.value.code == 4
    err = capsys.readouterr().err
    assert "STOPPED: the ingest of BTCUSDT failed" in err
    assert err.rstrip().endswith("1m: nothing since yesterday")


def readable_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hace que BTCUSDT se lea y se compruebe bien, con dos días de velas y sin funding."""
    idx = pd.date_range("2025-01-14", periods=2 * 1440, freq="1min", tz="UTC", name="open_time")
    candles = pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1.0}, index=idx
    )
    monkeypatch.setattr(binance, "available_zips", lambda _: [])
    monkeypatch.setattr(binance, "load_1m", lambda *_: (candles, []))
    monkeypatch.setattr(binance, "funding_updates", lambda *_: [])
    monkeypatch.setattr(witness, "published", lambda *_: {})
    monkeypatch.setattr(witness, "compare", lambda *_: ({}, set(), {}))


def test_a_failure_while_writing_says_the_pair_is_half_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Lo que provocó el revisor: un fallo nuestro (de pandas) al escribir el 15m.
    readable_pair(monkeypatch)
    written: list[str] = []
    replace = ingest.replace_series

    def fails_at_15m(catalog: ParquetDataCatalog, series: list) -> None:
        if len(written) == 3:  # instrumento, 1m y 5m ya escritos
            raise ValueError("cannot reindex on an axis with duplicate labels")
        written.append(type(series[0]).__name__)
        replace(catalog, series)

    monkeypatch.setattr(ingest, "replace_series", fails_at_15m)
    monkeypatch.setattr(ingest, "replace_instrument", lambda c, i: fails_at_15m(c, [i]))
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    warning = ingest.ingest_binance_or_stop(
        catalog, "BTCUSDT", tmp_path / "raw", empty_state(tmp_path)
    )
    assert warning is not None
    assert warning.startswith(
        "STOPPED: the ingest of BTCUSDT failed while writing the catalog (ValueError: cannot "
        "reindex on an axis with duplicate labels; traceback above). BTCUSDT IS HALF-WRITTEN"
    )
    assert "before launching any backtest that reads BTCUSDT" in warning
    err = capsys.readouterr().err
    assert "Traceback (most recent call last)" in err and "fails_at_15m" in err


@pytest.mark.parametrize(
    "error",
    [
        zipfile.BadZipFile("File is not a zip file"),
        binance.TruncatedListing("The S3 listing of x is truncated"),
    ],
)
def test_a_zip_that_does_not_open_or_a_truncated_listing_stops_the_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def load_1m(*_: object) -> tuple[pd.DataFrame, list[str]]:
        raise error

    readable_pair(monkeypatch)
    monkeypatch.setattr(binance, "load_1m", load_1m)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    warning = ingest.ingest_binance_or_stop(
        catalog, "BTCUSDT", tmp_path / "raw", empty_state(tmp_path)
    )
    assert warning is not None
    assert warning.startswith(
        f"STOPPED: the ingest of BTCUSDT failed before writing anything ({type(error).__name__}"
    )
    assert not (tmp_path / "catalog").exists()


@pytest.mark.parametrize(
    "error", [RuntimeError("a bug"), NotImplementedError("a bug"), TypeError("a bug")]
)
def test_a_programming_error_while_reading_is_not_a_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def load_1m(*_: object) -> tuple[pd.DataFrame, list[str]]:
        raise error

    readable_pair(monkeypatch)
    monkeypatch.setattr(binance, "load_1m", load_1m)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    with pytest.raises(type(error)):
        ingest.ingest_binance_or_stop(catalog, "BTCUSDT", tmp_path / "raw", empty_state(tmp_path))
