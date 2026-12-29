"""La página Data del panel: qué hay en el catálogo (panel/catalogview.py y /api/data).

Siempre sobre un catálogo de juguete en un directorio temporal: nunca el `data/` real.
"""

from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from nautilus_trader.model.data import FundingRateUpdate
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import binance
from cayiforge.data.bars import INTERVALS, bar_type, candles_to_bars, resample
from cayiforge.panel import catalogview
from cayiforge.panel.api import create_app

T0 = pd.Timestamp("2026-01-01", tz="UTC")
NOW = pd.Timestamp("2026-01-03 12:00", tz="UTC")


def hyperliquid() -> CryptoPerpetual:
    """El perpetuo de Hyperliquid, como lo guarda la ingesta (el de BTCUSDC con otro id)."""
    spec = CryptoPerpetual.to_dict(binance.instrument("BTCUSDC"))
    return CryptoPerpetual.from_dict(spec | {"id": "BTC-USD-PERP.HYPERLIQUID", "raw_symbol": "BTC"})


def toy_catalog(path: Path) -> None:
    """Escribe en `path` un catálogo con dos instrumentos.

    Binance, con 1m y 1h de 6 h y su funding de 8 en 8 horas; Hyperliquid, con 1m de 3 minutos (la
    última cierra a las 00:03) y sin funding.
    """
    catalog = ParquetDataCatalog(str(path))
    usdt = binance.instrument("BTCUSDT")
    hl = hyperliquid()
    catalog.write_data([usdt, hl])
    opens = pd.date_range(T0, periods=6 * 60, freq="1min")
    candles = pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0}, index=opens
    )
    catalog.write_data(candles_to_bars(candles, usdt, INTERVALS["1m"]))
    catalog.write_data(candles_to_bars(resample(candles, INTERVALS["1h"]), usdt, INTERVALS["1h"]))
    catalog.write_data(candles_to_bars(candles.iloc[:3], hl, INTERVALS["1m"]))
    paid = [T0 + pd.Timedelta(hours=h) for h in (0, 8, 16)]
    catalog.write_data(
        [
            FundingRateUpdate(
                instrument_id=usdt.id,
                rate=Decimal("0.0001"),
                interval=8 * 60,
                ts_event=t.value,
                ts_init=t.value,
            )
            for t in paid
        ]
    )


def test_tells_each_instrument_with_its_timeframes_and_funding(tmp_path: Path) -> None:
    toy_catalog(tmp_path / "catalog")
    view = catalogview.view(tmp_path / "catalog", NOW)
    assert view["error"] is None
    assert view["read_at"] == "2026-01-03T12:00:00Z"
    by_id = {i["id"]: i for i in view["instruments"]}
    assert list(by_id) == ["BTC-USD-PERP.HYPERLIQUID", "BTCUSDT-PERP.BINANCE"]
    # De la apertura de la primera vela al cierre de la última: 00:00 a 06:00, en 1m y en 1h.
    assert by_id["BTCUSDT-PERP.BINANCE"]["timeframes"] == [
        {"tf": "1m", "first": "2026-01-01T00:00:00Z", "last": "2026-01-01T06:00:00Z"},
        {"tf": "1h", "first": "2026-01-01T00:00:00Z", "last": "2026-01-01T06:00:00Z"},
    ]
    assert by_id["BTCUSDT-PERP.BINANCE"]["funding"] == {
        "first": "2026-01-01T00:00:00Z",
        "last": "2026-01-01T16:00:00Z",
    }
    assert by_id["BTC-USD-PERP.HYPERLIQUID"] == {
        "id": "BTC-USD-PERP.HYPERLIQUID",
        "timeframes": [
            {"tf": "1m", "first": "2026-01-01T00:00:00Z", "last": "2026-01-01T00:03:00Z"}
        ],
        "funding": None,
        "problems": [],
    }
    assert by_id["BTCUSDT-PERP.BINANCE"]["problems"] == []
    assert view["hyperliquid_1m_last"] == "2026-01-01T00:03:00Z"


def test_without_a_catalog_it_says_so(tmp_path: Path) -> None:
    view = catalogview.view(tmp_path / "nothing", NOW)
    assert view["instruments"] == []
    assert view["hyperliquid_1m_last"] is None
    assert view["error"] == "There is no catalog at data/catalog"
    assert not (tmp_path / "nothing").exists()  # y no lo crea


def series_folder(catalog: Path, instrument: str, tf: str) -> Path:
    """La carpeta de las velas de `instrument` en el marco `tf`, en el catálogo `catalog`."""
    return catalog / "data" / "bar" / str(bar_type(instrument, INTERVALS[tf]))


def test_a_file_it_cannot_read_is_told_and_the_rest_is_shown(tmp_path: Path) -> None:
    # Como en una ventana del catálogo, a medias de una escritura, o una copia hecha a mano: un
    # nombre que no es el de Nautilus. Solo esa serie se pierde, y lo dice (revisor-24, M4).
    catalog = tmp_path / "catalog"
    toy_catalog(catalog)
    (series_folder(catalog, "BTCUSDT-PERP.BINANCE", "1h") / "backup_old.parquet").write_bytes(b"")
    view = catalogview.view(catalog, NOW)
    assert view["error"] is None
    by_id = {i["id"]: i for i in view["instruments"]}
    usdt = by_id["BTCUSDT-PERP.BINANCE"]
    assert [t["tf"] for t in usdt["timeframes"]] == ["1m"]
    assert usdt["funding"] == {"first": "2026-01-01T00:00:00Z", "last": "2026-01-01T16:00:00Z"}
    [problem] = usdt["problems"]
    assert problem["series"] == "1h"
    assert problem["text"].startswith("Could not read it now: ValueError: ")
    assert by_id["BTC-USD-PERP.HYPERLIQUID"]["problems"] == []
    assert view["hyperliquid_1m_last"] == "2026-01-01T00:03:00Z"


def test_a_series_halfway_through_a_rewrite_says_so(tmp_path: Path) -> None:
    # data/catalog.py: el .new confirmado junto a los viejos y, luego, solo él, hasta renombrarlo.
    # Nautilus no lo lee: el tramo sale con el rango viejo o falta, y la página lo dice (M5).
    catalog = tmp_path / "catalog"
    toy_catalog(catalog)
    folder = series_folder(catalog, "BTCUSDT-PERP.BINANCE", "1h")
    (old,) = folder.glob("*.parquet")
    new = old.with_name(old.name + ".new")
    new.write_bytes(old.read_bytes())
    pending = {"series": "1h", "text": "A write is pending: read it again with ↻"}
    both = catalogview.view(catalog, NOW)
    usdt = {i["id"]: i for i in both["instruments"]}["BTCUSDT-PERP.BINANCE"]
    assert [t["tf"] for t in usdt["timeframes"]] == ["1m", "1h"]
    assert usdt["problems"] == [pending]
    old.unlink()
    alone = catalogview.view(catalog, NOW)
    usdt = {i["id"]: i for i in alone["instruments"]}["BTCUSDT-PERP.BINANCE"]
    assert [t["tf"] for t in usdt["timeframes"]] == ["1m"]
    assert usdt["problems"] == [pending]
    assert alone["error"] is None


def test_a_funding_halfway_through_a_rewrite_says_so(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog"
    toy_catalog(catalog)
    folder = catalog / "data" / "funding_rate_update" / "BTCUSDT-PERP.BINANCE"
    (old,) = folder.glob("*.parquet")
    old.rename(old.with_name(old.name + ".new"))
    usdt = {i["id"]: i for i in catalogview.view(catalog, NOW)["instruments"]}[
        "BTCUSDT-PERP.BINANCE"
    ]
    assert usdt["funding"] is None
    assert usdt["problems"] == [
        {"series": "funding", "text": "A write is pending: read it again with ↻"}
    ]


def test_reading_it_writes_nothing_and_takes_no_lock(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog"
    toy_catalog(catalog)
    before = sorted((p.relative_to(catalog), p.stat().st_mtime_ns) for p in catalog.rglob("*"))
    catalogview.view(catalog, NOW)
    after = sorted((p.relative_to(catalog), p.stat().st_mtime_ns) for p in catalog.rglob("*"))
    assert after == before
    assert not (catalog / ".lock").exists()


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    """El panel sobre `tmp_path`, con el catálogo de juguete en data/catalog."""
    toy_catalog(tmp_path / "data" / "catalog")
    return TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")


def test_api_data_serves_it_with_the_security_headers(client: TestClient) -> None:
    response = client.get("/api/data")
    assert response.status_code == 200
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    body = response.json()
    assert body["error"] is None
    assert [i["id"] for i in body["instruments"]] == [
        "BTC-USD-PERP.HYPERLIQUID",
        "BTCUSDT-PERP.BINANCE",
    ]
    assert body["hyperliquid_1m_last"] == "2026-01-01T00:03:00Z"


def test_api_data_without_a_catalog_is_not_a_500(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    response = client.get("/api/data")
    assert response.status_code == 200
    assert response.json()["error"] == "There is no catalog at data/catalog"
