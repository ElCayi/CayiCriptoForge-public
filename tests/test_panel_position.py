"""La caja largo/corto (panel/position.py, panel/trade.py y GET /api/position): sus números."""

import ast
import json
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from cayiforge.backtest import config, margin
from cayiforge.backtest.simulator import is_simulator
from cayiforge.panel import position, trade
from cayiforge.panel.api import create_app

NOW = pd.Timestamp("2026-12-12T20:30:00Z")
HL = "BTC-USD-PERP.HYPERLIQUID"
LONG: dict[str, str | float] = dict(
    instrument=HL, side="long", entry=97307, stop=96334, target=99253
)
SHORT: dict[str, str | float] = {**LONG, "side": "short", "entry": 97250, "stop": 100170}
SHORT |= {"target": 94330, "leverage": 25}


def write_funding(
    catalog: Path, rate: float, last: pd.Timestamp, hours: int = 24 * 8, ms: int = 0
) -> None:
    """Pagos horarios de funding de Hyperliquid hasta `last`, todos a `rate`, como los graba.

    `ms`: lo que lleva de más cada `ts_event` (el grabado real llega unos ms tras la hora).
    """
    folder = catalog / "data" / "funding_rate_update" / HL
    folder.mkdir(parents=True)
    late = pd.Timedelta(milliseconds=ms)
    ts = [int((last - pd.Timedelta(hours=h) + late).value) for h in range(hours)][::-1]
    table = pa.table(
        {
            "rate": pa.array([json.dumps(str(rate)).encode()] * hours, pa.binary()),
            "ts_event": pa.array(ts, pa.uint64()),
        }
    )
    pq.write_table(table, folder / "part.parquet")


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    """Un catálogo con 8 días de funding a 0,0013 %/h hasta las 20:00 UTC (la maqueta)."""
    path = tmp_path / "data" / "catalog"
    write_funding(path, 0.000013, pd.Timestamp("2026-12-12T20:00:00Z"))
    return path


def box(catalog: Path, **asked: object) -> dict:
    """Los números de la caja pedida."""
    # Cada campo de `Asked` tiene su tipo y aquí llegan todos como `object`.
    return position.box(position.Asked(**asked), catalog, NOW)  # pyright: ignore[reportArgumentType]


def test_the_long_example_of_the_design(catalog: Path) -> None:
    """El largo 10x de caja-largo.png: 0,00918 BTC, margen 89,33, liquidación 88 744,0."""
    b = box(catalog, **LONG)
    assert b["qty"] == 0.00918
    assert round(b["position"], 2) == 893.28 and round(b["margin"], 2) == 89.33
    assert round(b["liquidation"]["price"], 1) == 88744.0
    assert round(b["liquidation"]["percent"], 2) == -8.80
    assert round(b["at_target"]["net"], 2) == 16.78 and round(b["at_target"]["gross"], 2) == 17.86
    assert round(b["at_stop"]["net"], 2) == -10.00 and round(b["at_stop"]["gross"], 2) == -8.93
    assert round(b["rr"]["net"], 2) == 1.68 and round(b["rr"]["gross"], 2) == 2.00
    assert round(b["funding"]["per_day"], 2) == -0.28
    assert b["funding"]["to"] == "2026-12-12T20:00:00Z"
    assert not b["stop_beyond_liquidation"] and b["liquidation_loss"] is None


def test_the_short_example_and_its_red_case(catalog: Path) -> None:
    """El corto 25x con el stop al +3 %: liquida antes (99 834), y 22x lo arregla."""
    b = box(catalog, **SHORT)
    assert b["qty"] == 0.00329
    assert round(b["liquidation"]["price"]) == 99834
    assert round(b["liquidation"]["percent"], 2) == 2.66
    assert b["stop_beyond_liquidation"]
    assert b["rr"]["net"] is None
    assert round(b["liquidation_loss"], 2) == -12.80
    assert b["max_safe_leverage"] == 22
    assert not box(catalog, **{**SHORT, "leverage": 22})["stop_beyond_liquidation"]


def test_the_quantity_is_the_largest_lot_whose_net_loss_fits_the_risk(catalog: Path) -> None:
    """Sobre la pérdida neta (comisiones y deslizamiento), no la bruta, y al lote, hacia abajo."""
    b = box(catalog, **LONG)
    lot = float(config.current_rules().size_increment)
    assert -b["at_stop"]["net"] <= b["risk"]
    bigger = box(catalog, **LONG, risk=1.0 * (b["qty"] + lot) / b["qty"])
    assert bigger["qty"] >= b["qty"]
    # Con la bruta cabría más: la neta es la que manda.
    assert (b["qty"] + lot) * abs(97307 - 96334) < b["risk"]


def test_a_limit_entry_is_cheaper_than_a_market_one(catalog: Path) -> None:
    market = box(catalog, **LONG)
    limit = box(catalog, **LONG, entry_type="limit")
    assert limit["at_stop"]["costs"] < market["at_stop"]["costs"]
    assert limit["rr"]["net"] > market["rr"]["net"]
    assert limit["rr"]["gross"] == market["rr"]["gross"]


def test_prices_go_at_five_significant_figures(catalog: Path) -> None:
    b = box(catalog, **{**LONG, "entry": 97307.4, "stop": 96334.2, "target": 100173.0})
    assert b["prices"] == {"entry": 97307.0, "stop": 96334.0, "target": 100170.0}
    assert position.significant(0.012345678) == 0.012346


def test_funding_without_data_is_said_not_invented(tmp_path: Path) -> None:
    empty = box(tmp_path, **LONG)["funding"]
    assert empty["per_day"] is None and empty["note"] == "funding: no data"
    gone = tmp_path / "gone"
    write_funding(gone, 0.00001, pd.Timestamp("2026-12-05T20:00:00Z"))
    stale = box(gone, **LONG)["funding"]
    assert stale["per_day"] is None and stale["payments"] == 0
    assert stale["note"] == "funding: no data since 2026-12-05 20:00 UTC"


def test_funding_older_than_a_day_is_given_with_its_date_and_old(tmp_path: Path) -> None:
    """Pagos de hace 30 h: la media sale, con la fecha del último y "old" (r29, M7 = b)."""
    write_funding(tmp_path, 0.00001, pd.Timestamp("2026-12-11T14:00:00Z"))
    f = box(tmp_path, **LONG)["funding"]
    assert f["rate"] == pytest.approx(0.00001) and f["per_day"] is not None
    assert f["old"] and f["to"] == "2026-12-11T14:00:00Z" and f["note"] is None


def test_the_funding_window_is_168_hourly_payments_despite_the_ms(tmp_path: Path) -> None:
    """El `ts_event` llega unos ms tras la hora: la ventana sigue siendo de 168 pagos, no 169."""
    write_funding(tmp_path, 0.000013, pd.Timestamp("2026-12-12T20:00:00Z"), ms=437)
    f = box(tmp_path, **LONG)["funding"]
    assert f["payments"] == 168 and not f["old"]
    assert (f["from"], f["to"]) == ("2026-12-05T21:00:00Z", "2026-12-12T20:00:00Z")
    short = tmp_path / "short"
    write_funding(short, 0.000013, pd.Timestamp("2026-12-12T20:00:00Z"), hours=100)
    assert box(short, **LONG)["funding"]["payments"] == 100


def test_the_rules_are_hyperliquid_s_of_today_on_any_instrument(catalog: Path) -> None:
    hl = box(catalog, **LONG)
    binance = box(catalog, **{**LONG, "instrument": "BTCUSDT-PERP.BINANCE"})
    assert hl["rules"] == binance["rules"]
    assert hl["rules_note"].startswith("Hyperliquid rules from ")
    assert hl["instrument_note"] is None
    assert "Hyperliquid" in binance["instrument_note"]
    assert {k: hl["rules"][k] for k in ("taker_fee", "max_leverage")} == {
        "taker_fee": config.current_rules().taker_fee,
        "max_leverage": config.current_rules().max_leverage,
    }


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"entry": 97307.4, "stop": 97307.2}, "below the entry once rounded to 5 significant"),
        ({"entry": 97307.4, "target": 97307.45}, "above the entry once rounded to 5 significant"),
        (
            {"side": "short", "entry": 97307.2, "stop": 97307.4, "target": 90000},
            "the stop of a short goes above the entry once rounded",
        ),
        ({"stop": 98000}, "the stop of a long goes below the entry"),
        ({"target": 96000}, "the target of a long goes above the entry"),
        ({"risk": 0}, "risk is a percent"),
        ({"leverage": 41}, "leverage is a whole number from 1 to 40"),
        ({"side": "up"}, "side is 'long' or 'short'"),
        ({"entry_type": "stop"}, "entry_type is"),
        ({"account": 0.01}, "does not reach one lot"),
    ],
)
def test_what_cannot_be_computed_is_a_422(
    tmp_path: Path, change: dict[str, str | float], says: str
) -> None:
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    r = client.get("/api/position", params={**LONG, **change})
    assert r.status_code == 422 and says in r.json()["detail"]


def test_the_route_gives_the_numbers_of_the_box(tmp_path: Path) -> None:
    write_funding(tmp_path / "data" / "catalog", 0.000013, pd.Timestamp.now(tz="UTC").floor("h"))
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    r = client.get("/api/position", params=LONG)
    assert r.status_code == 200
    got = r.json()
    assert got["qty"] == 0.00918 and round(got["funding"]["per_day"], 2) == -0.28


def test_a_margin_that_does_not_fit_the_account_is_said_and_the_qty_stays(catalog: Path) -> None:
    """1 000 USDC, el stop al 0,1 % y 1x: 4 553 de margen. Se dice, y con cuántos x cabría (I5)."""
    tight = {**LONG, "stop": 97210, "target": 97600}
    b = box(catalog, **tight, leverage=1)
    assert b["margin_exceeds_account"]
    assert b["qty"] == box(catalog, **tight)["qty"] == 0.04679  # la del riesgo, sin recortar
    needed = margin.initial_margin(0.04679, margin.market_price(97307), 1)
    assert b["margin_needed"] == pytest.approx(needed) and round(needed) == 4576
    assert b["fits_from_leverage"] == 5
    assert b["max_fitting_qty"] == 0.01022
    ok = box(catalog, **tight, leverage=5)
    assert not ok["margin_exceeds_account"] and ok["max_fitting_qty"] == ok["qty"]
    assert not box(catalog, **LONG)["margin_exceeds_account"]


# panel/trade.py frente a backtest/margin.py: cada función, en el mismo caso, igual a lo que da el
# simulador con sus propias funciones (nada de calcos: trade.py las llama, no las copia).
COSTS = trade.Costs(taker_fee=0.00045, maker_fee=0.00015, slippage_bps=1.5)
LONG_TRADE = trade.Trade(1, 97307, 96334, 99253)
SHORT_TRADE = trade.Trade(-1, 97250, 100170, 94330)
MAINT = 0.0125
# Lo que cuesta entrar a mercado, por unidad de nocional: taker y deslizamiento (`venue.py`).
MARKET = 0.00045 + 0.00015


def sim_position(t: trade.Trade, qty: float, leverage: float, entry_rate: float) -> margin.Position:
    """La posición que deja en el simulador abrir `qty` a la entrada, con su coste de entrar."""
    paid = qty * t.entry * entry_rate
    return margin.fill(margin.Position(), t.side * qty, t.entry, leverage, costs=paid)


def test_opened_is_margin_fill_with_the_cost_of_entering() -> None:
    assert trade.opened(LONG_TRADE, 0.00918, 10, COSTS) == sim_position(
        LONG_TRADE, 0.00918, 10, MARKET
    )
    limit = trade.Trade(1, 97307, 96334, 99253, market_entry=False)
    assert trade.opened(limit, 0.00918, 10, COSTS) == sim_position(limit, 0.00918, 10, 0.00015)


def test_the_box_margin_is_the_initial_margin_and_the_isolated_one_pays_the_entry(
    catalog: Path,
) -> None:
    """La ficha enseña el margen que se pone (`initial_margin`); el aislado, sin lo de entrar."""
    b = box(catalog, **LONG)
    bare = margin.fill(margin.Position(), b["qty"], 97307, 10)
    assert b["margin"] == pytest.approx(margin.initial_margin(b["qty"], 97307, 10))
    assert b["margin"] == pytest.approx(bare.isolated_margin)
    entering = b["qty"] * 97307 * MARKET
    assert sim_position(LONG_TRADE, b["qty"], 10, MARKET).isolated_margin == pytest.approx(
        b["margin"] - entering
    )


@pytest.mark.parametrize(
    ("t", "qty", "lev"), [(LONG_TRADE, 0.00918, 10), (SHORT_TRADE, 0.00329, 25)]
)
def test_the_liquidation_is_margin_call_price_of_what_fill_leaves(
    t: trade.Trade, qty: float, lev: float
) -> None:
    pos = sim_position(t, qty, lev, MARKET)
    expected = margin.margin_call_price(pos.isolated_margin, pos.qty, pos.avg_px, MAINT)
    assert trade.liquidation(t, qty, lev, COSTS, MAINT) == expected
    assert trade.liquidation(LONG_TRADE, 0.00918, 10, COSTS, MAINT) == pytest.approx(88743.984)


def test_the_gross_outcome_is_margin_equity_and_the_net_one_pays_both_fills() -> None:
    pos = sim_position(LONG_TRADE, 0.00918, 10, MARKET)
    for price in (LONG_TRADE.stop, LONG_TRADE.target):
        net, gross, paid = trade.outcome(LONG_TRADE, 0.00918, price, COSTS)
        assert gross == pytest.approx(margin.equity(0.0, pos, price))
        bare = margin.fill(margin.Position(), 0.00918, LONG_TRADE.entry, 10)
        entering = bare.isolated_margin - pos.isolated_margin
        assert paid == pytest.approx(entering + 0.00918 * price * MARKET)
        assert net == pytest.approx(gross - paid)


def test_the_quantity_is_the_largest_lot_whose_net_loss_at_the_stop_fits() -> None:
    qty = trade.risk_qty(LONG_TRADE, 10, COSTS, 0.00001)
    assert qty == 0.00918

    def loss(q: float) -> float:
        """La pérdida neta al stop, con las cuentas del simulador."""
        pos = sim_position(LONG_TRADE, q, 10, MARKET)
        return -margin.equity(0.0, pos, LONG_TRADE.stop) + q * (
            LONG_TRADE.entry * MARKET + LONG_TRADE.stop * MARKET
        )

    assert loss(qty) <= 10 < loss(qty + 0.00001)
    assert trade.risk_qty(LONG_TRADE, 0.0, COSTS, 0.00001) == 0.0


def test_the_largest_whole_leverage_with_the_stop_before_margin_call_price() -> None:
    assert trade.max_safe_leverage(SHORT_TRADE, 0.00329, COSTS, MAINT, 40) == 22
    for lev, first in ((22, True), (23, False)):
        pos = sim_position(SHORT_TRADE, 0.00329, lev, MARKET)
        liq = margin.margin_call_price(pos.isolated_margin, pos.qty, pos.avg_px, MAINT)
        assert (SHORT_TRADE.stop < liq) is first
        assert trade.stop_first(SHORT_TRADE, liq) is first
    # Un stop pegado a la entrada lo aguanta todo.
    assert trade.max_safe_leverage(trade.Trade(1, 100, 99.9, 101), 1, COSTS, MAINT, 40) == 40


def unreached_in_margin(root: Path) -> tuple[set[str], set[str]]:
    """Lo de primer nivel de `backtest/margin.py` en `root` que el simulador alcanza y lo que no.

    Lo usa otro módulo del hash (`margin.x`, con el nombre o el alias con que lo importe, o
    `from … margin import x`) o una función de margin.py que sí se usa. Cuentan las funciones, las
    clases y los nombres asignados, también con anotación (`X: float = 1.0`).
    """
    here = root / "src" / "cayiforge" / "backtest" / "margin.py"
    tree = ast.parse(here.read_text())
    defs: dict[str, ast.stmt] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.ClassDef):
            defs[node.name] = node
        elif isinstance(node, ast.Assign):
            defs |= {t.id: node for t in node.targets if isinstance(t, ast.Name)}
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defs[node.target.id] = node
    used: set[str] = set()
    for path in (root / "src" / "cayiforge").rglob("*.py"):
        if path == here or not is_simulator(path.relative_to(root).as_posix()):
            continue
        tree = ast.parse(path.read_text())
        # Los nombres con que este módulo llama a margin.py: `margin` o su alias.
        names = {"margin"}
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                names |= {
                    a.asname for a in n.names if a.name.endswith("backtest.margin") and a.asname
                }
            elif isinstance(n, ast.ImportFrom):
                module = n.module or ""
                if module.endswith("backtest.margin") or (n.level and module == "margin"):
                    used |= {a.name for a in n.names}
                elif module.endswith("backtest") or (n.level and not module):
                    names |= {a.asname or a.name for a in n.names if a.name == "margin"}
        for n in ast.walk(tree):
            if (
                isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name)
                and n.value.id in names
            ):
                used.add(n.attr)
    reached, todo = set(), [name for name in defs if name in used]
    while todo:
        name = todo.pop()
        if name not in reached:
            reached.add(name)
            inner = {n.id for n in ast.walk(defs[name]) if isinstance(n, ast.Name)}
            todo += [n for n in inner if n in defs]
    return reached, set(defs) - reached


def test_margin_py_holds_only_what_the_simulator_uses() -> None:
    """Lo que está en el hash del simulador y él no usa cambia `simulator_sha256` sin mover nada.

    Cada nombre de primer nivel de `backtest/margin.py` lo usa otro módulo del hash, o una función
    de margin.py que sí se usa. Lo que solo necesite el panel (la caja) va en `panel/`, fuera del
    hash, y llama a margin.py. Más robusto que fijar el hash: no se rompe con un cambio de verdad
    del simulador, y sí con cualquier cosa nueva en margin.py que el simulador no llame.
    """
    reached, unreached = unreached_in_margin(Path(__file__).resolve().parents[1])
    assert "fill" in reached and "margin_call_price" in reached
    assert unreached == set()
    assert not is_simulator("src/cayiforge/panel/trade.py")
    assert not is_simulator("src/cayiforge/panel/position.py")


def fake_tree(root: Path, margin_py: str, venue_py: str) -> Path:
    """Un árbol mínimo con `backtest/margin.py` y `backtest/venue.py` (que está en el hash)."""
    folder = root / "src" / "cayiforge" / "backtest"
    folder.mkdir(parents=True)
    (folder / "margin.py").write_text(margin_py)
    (folder / "venue.py").write_text(venue_py)
    return root


MARGIN_PY = "X: float = 1.0\nY = 2\n\ndef fill():\n    return Y\n\ndef other():\n    pass\n"


@pytest.mark.parametrize(
    ("venue_py", "unreached"),
    [
        ("from cayiforge.backtest import margin\nmargin.fill()\n", {"X", "other"}),
        ("from cayiforge.backtest import margin as m\nm.fill()\nm.X\n", {"other"}),
        ("import cayiforge.backtest.margin as mm\nmm.other()\nmm.fill()\n", {"X"}),
        ("from .margin import fill, X\nfill()\n", {"other"}),
        ("from . import margin as m2\nm2.fill()\n", {"X", "other"}),
    ],
)
def test_the_guard_sees_annotated_names_and_import_aliases(
    tmp_path: Path, venue_py: str, unreached: set[str]
) -> None:
    """Un `X: float = …` que nadie usa cuenta; `margin as m` no da un falso rojo (r29, M10)."""
    assert unreached_in_margin(fake_tree(tmp_path, MARGIN_PY, venue_py))[1] == unreached


def test_margin_fits_is_margin_fits_at_the_price_the_simulator_checks() -> None:
    """A mercado, la entrada y su colchón de envío (`venue.for_margin`); con límite, la entrada."""
    limit = trade.Trade(1, 97307, 96334, 99253, market_entry=False)
    assert trade.check_price(LONG_TRADE, 50) == margin.market_price(97307, 50)
    assert trade.check_price(limit, 50) == 97307
    for t in (LONG_TRADE, SHORT_TRADE, limit):
        for qty, account, lev in ((0.01, 1000, 1), (0.01, 1000, 2), (0.0102, 1000, 1)):
            order = margin.Order(t.side * qty, trade.check_price(t, 50), market=t.market_entry)
            sim = margin.fits(order, [], account, margin.Position(), t.entry, lev, isolated=True)
            assert trade.margin_fits(t, qty, account, lev, 50) is sim


def test_fitting_qty_is_margin_fitting_at_the_lot() -> None:
    price = margin.market_price(97307, 50)
    room = margin.fitting(0.04679, price, 1000, margin.Position(), 1, True)
    assert trade.fitting_qty(LONG_TRADE, 0.04679, 1000, 1, 50, 0.00001) == 0.01022
    assert 0.01022 <= room < 0.01023
    assert trade.fitting_qty(LONG_TRADE, 0.001, 1000, 1, 50, 0.00001) == 0.001


def test_the_smallest_whole_leverage_that_fits_is_the_first_margin_fits() -> None:
    lev = trade.min_fitting_leverage(LONG_TRADE, 0.04679, 1000, 50, 40)
    assert lev == 5
    assert trade.margin_fits(LONG_TRADE, 0.04679, 1000, 5, 50)
    assert not trade.margin_fits(LONG_TRADE, 0.04679, 1000, 4, 50)
    assert trade.min_fitting_leverage(LONG_TRADE, 100, 1000, 50, 40) == 0
