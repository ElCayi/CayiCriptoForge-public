"""La caja largo/corto del panel (barra-diseno.md §2; Pos-1 = a, Pos-2 = a): sus números.

Sin tercer cálculo: la cantidad, el margen, la liquidación, los costes y el mayor apalancamiento
seguro salen de `panel/trade.py`, que llama a `backtest/margin.py` (las mismas cuentas que el
simulador, sin tocar su hash). Con las reglas de Hyperliquid en vigor hoy (`config.current_rules`,
la fila de `hl_rules.toml`) y la `Venue` del simulador (deslizamiento). En cualquier instrumento,
también en un gráfico de Binance: es donde irá el bot. El funding estimado es la media de los 168
pagos horarios (7 días) del grabado de Hyperliquid hasta el último, con su fecha, y "old" si ese
tiene más de un día; sin pagos en los últimos 7 días no se inventa: se dice. Si el margen no cabe
en la cuenta (lo que comprueba `margin.fits`), se dice y con qué apalancamiento cabría: la cantidad
no se recorta, sigue siendo la del riesgo.
"""

import json
import math
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.dataset as ds
from fastapi import HTTPException

from cayiforge.backtest import config, hl_rules, margin
from cayiforge.panel import trade

# La ventana de la media del funding (también cuánto puede tener el último pago para darla) y desde
# cuándo es vieja.
FUNDING_DAYS = 7
FUNDING_WINDOW = pd.Timedelta(days=FUNDING_DAYS)
FUNDING_OLD = pd.Timedelta(hours=24)
# De fábrica en la caja (el dibujo puede traer otros): cuenta, riesgo y apalancamiento.
ACCOUNT = 1000.0
RISK_PERCENT = 1.0
LEVERAGE = 10


def significant(price: float, digits: int = 5) -> float:
    """`price` a `digits` cifras significativas, como acepta Hyperliquid los precios de BTC.

    A 97 307, de 1 en 1; a 100 170, de 10 en 10. Sin decimales de más por la coma flotante.
    """
    if price <= 0 or not math.isfinite(price):
        return price
    exponent = math.floor(math.log10(price)) - digits + 1
    step = 10.0**exponent
    return round(round(price / step) * step, max(0, -exponent))


@dataclass(frozen=True)
class Asked:
    """Lo que se pide: la caja como la dibuja la persona."""

    instrument: str
    side: str  # "long" o "short"
    entry: float
    stop: float
    target: float
    leverage: int = LEVERAGE
    account: float = ACCOUNT
    risk: float = RISK_PERCENT  # % de la cuenta
    entry_type: str = "market"  # o "limit"


def problem(a: Asked, max_leverage: float) -> str | None:
    """Por qué no se puede calcular `a` (422), o None."""
    if a.side not in ("long", "short"):
        return "side is 'long' or 'short'"
    if a.entry_type not in ("market", "limit"):
        return "entry_type is 'market' or 'limit'"
    for name in ("entry", "stop", "target", "account"):
        value = getattr(a, name)
        if not math.isfinite(value) or value <= 0:
            return f"{name} must be a positive number"
    if not math.isfinite(a.risk) or not 0 < a.risk <= 100:
        return "risk is a percent of the account, more than 0 and at most 100"
    if not 1 <= a.leverage <= max_leverage:
        return f"leverage is a whole number from 1 to {max_leverage:g} (Hyperliquid's maximum)"
    long = a.side == "long"
    if (a.stop >= a.entry) if long else (a.stop <= a.entry):
        return f"the stop of a {a.side} goes {'below' if long else 'above'} the entry"
    if (a.target <= a.entry) if long else (a.target >= a.entry):
        return f"the target of a {a.side} goes {'above' if long else 'below'} the entry"
    return None


def funding(catalog: Path, now: pd.Timestamp, venue: config.Venue) -> dict[str, Any]:
    """La media horaria del funding grabado de Hyperliquid: sus 168 pagos hasta el último.

    `rate` es la media por hora (fracción; positiva: los largos pagan), con su ventana (`from`,
    `to`: las horas del primer y del último pago), cuántos pagos (`payments`, 168 si no falta
    ninguno) y si el último tiene más de 24 h (`old`). Cada pago cuenta en su hora: el `ts_event`
    lleva unos ms de más. Sin pagos en los últimos 7 días, `rate` es None y `note` lo dice.
    """
    files = sorted(
        (catalog / "data" / "funding_rate_update" / venue.funding_instrument).glob("*.parquet")
    )
    nothing = {"rate": None, "from": None, "to": None, "payments": 0, "old": False}
    if not files:
        return {**nothing, "note": "funding: no data"}
    table = ds.dataset(files, format="parquet").to_table(columns=["rate", "ts_event"])
    hours = pd.to_datetime(table.column("ts_event").to_numpy().astype("int64"), utc=True).floor("h")
    last = hours.max()
    if now - last >= FUNDING_WINDOW:
        note = f"funding: no data since {last.strftime('%Y-%m-%d %H:%M')} UTC"
        return {**nothing, "to": iso(last), "note": note}
    keep = hours > last - FUNDING_WINDOW
    # La tasa va como JSON de un decimal en texto (el `rate` de Nautilus, un Decimal).
    values = [
        float(json.loads(bytes(r)))
        for r, k in zip(table.column("rate").to_pylist(), keep, strict=True)
        if k
    ]
    return {
        "rate": sum(values) / len(values),
        "from": iso(hours[keep].min()),
        "to": iso(last),
        "payments": len(values),
        "old": now - last > FUNDING_OLD,
        "note": None,
    }


def iso(t: pd.Timestamp) -> str:
    """Un instante en ISO UTC, a la hora."""
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def box(a: Asked, catalog: Path, now: pd.Timestamp) -> dict[str, Any]:
    """Los números de la caja `a` (la ruta /api/position): exactamente los de su ficha.

    :raises HTTPException: 422 si no se puede calcular (`problem`), o si el riesgo no llega a un
        lote.
    """
    rules = config.current_rules()
    row = hl_rules.current()
    venue = config.Venue()
    why = problem(a, rules.max_leverage)
    if why:
        raise HTTPException(422, why)
    side = 1 if a.side == "long" else -1
    entry, stop, target = (significant(x) for x in (a.entry, a.stop, a.target))
    # Los precios que se operan son los redondeados: un stop pegado a la entrada puede caer en ella.
    why = problem(replace(a, entry=entry, stop=stop, target=target), rules.max_leverage)
    if why:
        raise HTTPException(
            422, f"{why} once rounded to 5 significant figures, as Hyperliquid takes it"
        )
    t = trade.Trade(side, entry, stop, target, market_entry=a.entry_type == "market")
    costs = trade.Costs(rules.taker_fee, rules.maker_fee, venue.slippage_bps)
    lot = float(rules.size_increment)
    risk = a.account * a.risk / 100
    qty = trade.risk_qty(t, risk, costs, lot)
    if qty <= 0:
        raise HTTPException(422, f"a risk of {risk:g} does not reach one lot ({lot:g} BTC)")
    notional = qty * entry
    initial = margin.initial_margin(qty, entry, a.leverage)
    liq = trade.liquidation(t, qty, a.leverage, costs, rules.maintenance_margin)
    at_target = trade.outcome(t, qty, target, costs)
    at_stop = trade.outcome(t, qty, stop, costs)
    beyond = not trade.stop_first(t, liq)
    safe = trade.max_safe_leverage(t, qty, costs, rules.maintenance_margin, rules.max_leverage)
    buffer = venue.market_buffer_bps
    fits_from = trade.min_fitting_leverage(t, qty, a.account, buffer, rules.max_leverage)
    fund = funding(catalog, now, venue)
    per_day = None if fund["rate"] is None else -side * notional * fund["rate"] * 24
    instrument_note = (
        None
        if a.instrument == venue.funding_instrument
        else f"Computed with Hyperliquid's rules and funding, where we trade, not {a.instrument}'s"
    )
    return {
        "instrument": a.instrument,
        "side": a.side,
        "entry_type": a.entry_type,
        "prices": {"entry": entry, "stop": stop, "target": target},
        "leverage": a.leverage,
        "account": a.account,
        "risk_percent": a.risk,
        "risk": risk,
        "qty": qty,
        "position": notional,
        "margin": initial,
        # Lo que comprueba el simulador al enviarla (a mercado, con el colchón de envío) y si cabe.
        "margin_needed": margin.initial_margin(qty, trade.check_price(t, buffer), a.leverage),
        "margin_exceeds_account": not trade.margin_fits(t, qty, a.account, a.leverage, buffer),
        "fits_from_leverage": fits_from,
        "max_fitting_qty": trade.fitting_qty(t, qty, a.account, a.leverage, buffer, lot),
        "liquidation": {"price": liq, "percent": (liq / entry - 1) * 100},
        "at_target": at_target._asdict(),
        "at_stop": at_stop._asdict(),
        "rr": {
            "net": None if beyond else at_target.net / -at_stop.net,
            "gross": at_target.gross / -at_stop.gross,
        },
        "stop_beyond_liquidation": beyond,
        # Lo que se pierde si liquida: todo el margen aislado, con lo que costó entrar.
        "liquidation_loss": -initial if beyond else None,
        "max_safe_leverage": safe,
        "funding": {**fund, "per_day": per_day, "days": FUNDING_DAYS},
        "rules": {
            "since": str(row["since"]),
            "source": row["source"],
            "measured": str(row["measured"]),
            **hl_rules.values(row),
            "slippage_bps": venue.slippage_bps,
            "market_buffer_bps": buffer,
        },
        "rules_note": f"Hyperliquid rules from {row['since']}",
        "instrument_note": instrument_note,
    }
