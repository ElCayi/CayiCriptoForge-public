"""Una foto de las posiciones de BTC reales en Hyperliquid, para contrastar los apalancamientos.

El modelo supone 10x, 25x, 50x y 100x a partes iguales. En Hyperliquid las posiciones son
públicas cuenta por cuenta, con su precio de liquidación, así que se puede medir a qué distancia
de la entrada se liquidan de verdad. Solo endpoints públicos de lectura, desde el PC, una vez:

1. El ranking de la web (`stats-data.hyperliquid.xyz/Mainnet/leaderboard`, sin documentar; unos
   38 MB): la única lista de cuentas que hay. Se eligen las `TOP` de más dinero y, para no ver solo
   ballenas, `RANDOM` al azar del resto (semilla fija).
2. `clearinghouseState` de cada una (peso 2 de 1200 por minuto e IP), a la mitad del límite.

Sesgos, declarados: solo se ven las posiciones **vivas** (las de mucho apalancamiento mueren
antes, así que la foto infravalora las distancias cortas frente a cuando se abrieron) y solo las
cuentas del ranking (ordenado por dinero: las cuentas pequeñas y muy apalancadas quedan fuera de
las `TOP`). En cross, el precio de liquidación depende de toda la cuenta: es una distancia
efectiva, no un apalancamiento. Y es Hyperliquid, no Binance: se supone que se parecen.

Guarda en `data/raw/liqmap/hyperliquid/` las posiciones de BTC (comprimidas) y un resumen.

    uv run --frozen python -m cayiforge.liqmap.hlsnapshot [--top 1500] [--random 500]
"""

import argparse
import gzip
import json
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from cayiforge.data import hyperliquid
from cayiforge.liqmap.model import Params

LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
TOP, RANDOM, SEED = 1500, 500, 20261123
PAUSE_S = 0.2  # 300 consultas de peso 2 por minuto: la mitad del límite de 1200 por IP
EDGES = (0.0, 0.01, 0.025, 0.05, 0.10, 0.25, 1e9)  # distancias de la entrada a la liquidación


def model_distances(p: Params) -> list[tuple[float, float]]:
    """Distancia relativa de la entrada a la liquidación de los largos del modelo, con su peso."""
    return [
        ((1 - (1 - 1 / lev) / (1 - p.mmr)), w)
        for lev, w in zip(p.leverages, p.weights, strict=True)
    ]


def btc_positions(state: dict) -> list[dict]:
    """Saca las posiciones de BTC de una respuesta de `clearinghouseState`."""
    out = []
    for item in state.get("assetPositions", []):
        pos = item.get("position", {})
        if pos.get("coin") != "BTC":
            continue
        out.append(
            {
                "szi": float(pos["szi"]),
                "entry": float(pos["entryPx"]),
                "liq": float(pos["liquidationPx"]) if pos.get("liquidationPx") else None,
                "value": float(pos["positionValue"]),
                "leverage_type": pos.get("leverage", {}).get("type"),
                "leverage": float(pos.get("leverage", {}).get("value", "nan")),
            }
        )
    return out


def histogram(positions: list[dict]) -> dict[str, object]:
    """Reparto del valor de las posiciones por distancia de la entrada a la liquidación."""
    with_liq = [p for p in positions if p["liq"] is not None and p["entry"] > 0]
    total = sum(p["value"] for p in positions) or 1.0
    d = np.array([abs(p["liq"] - p["entry"]) / p["entry"] for p in with_liq])
    v = np.array([p["value"] for p in with_liq])
    shares = {}
    for lo, hi in zip(EDGES[:-1], EDGES[1:], strict=True):
        label = f"{lo:.1%}-{hi:.1%}" if hi < 1e8 else f">{lo:.0%}"
        shares[label] = float(v[(d >= lo) & (d < hi)].sum() / total) if len(d) else 0.0
    shares["no liquidation price"] = float(
        sum(p["value"] for p in positions if p["liq"] is None) / total
    )
    order = np.argsort(d)
    median = float(d[order][np.searchsorted(np.cumsum(v[order]), v.sum() / 2)]) if len(d) else None
    return {"value_share_by_distance": shares, "value_weighted_median_distance": median}


def main() -> None:
    """Hace la foto, la guarda y imprime el contraste con el modelo."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--raw", type=Path, default=Path("data/raw/liqmap"))
    parser.add_argument("--top", type=int, default=TOP)
    parser.add_argument("--random", type=int, default=RANDOM)
    args = parser.parse_args()
    started = datetime.now(UTC)
    req = urllib.request.Request(LEADERBOARD_URL, headers={"User-Agent": "research-client"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        rows = json.loads(resp.read())["leaderboardRows"]
    ranked = sorted(rows, key=lambda r: float(r["accountValue"]), reverse=True)
    rng = np.random.default_rng(SEED)
    rest = ranked[args.top :]
    sample = [
        rest[i] for i in rng.choice(len(rest), size=min(args.random, len(rest)), replace=False)
    ]
    chosen = [("top", r) for r in ranked[: args.top]] + [("random", r) for r in sample]
    positions, failed = [], 0
    for n, (group, row) in enumerate(chosen):
        if n % 250 == 0:
            print(f"{n}/{len(chosen)} accounts queried", file=sys.stderr, flush=True)
        try:
            state = json.loads(
                hyperliquid.info_bytes({"type": "clearinghouseState", "user": row["ethAddress"]})
            )
        except OSError:
            failed += 1
            continue
        for pos in btc_positions(state):
            pos.update(
                group=group,
                address=row["ethAddress"],
                account_value=float(state.get("marginSummary", {}).get("accountValue", "nan")),
            )
            positions.append(pos)
        time.sleep(PAUSE_S)
    mids: dict[str, str] = json.loads(hyperliquid.info_bytes({"type": "allMids"}))
    mark = float(mids["BTC"])
    out_dir = args.raw / "hyperliquid"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = started.strftime("%Y%m%dT%H%MZ")
    (out_dir / f"btc-positions-{stamp}.json.gz").write_bytes(
        gzip.compress(json.dumps(positions).encode())
    )
    summary: dict[str, object] = {
        "taken_at": started.isoformat(timespec="seconds"),
        "leaderboard_accounts": len(rows),
        "queried": {"top": args.top, "random": len(sample), "failed": failed},
        "btc_mid": mark,
        "btc_positions": len(positions),
        "btc_value_usd": sum(p["value"] for p in positions),
        "cross_share_of_value": sum(p["value"] for p in positions if p["leverage_type"] == "cross")
        / (sum(p["value"] for p in positions) or 1.0),
        "all": histogram(positions),
        "top": histogram([p for p in positions if p["group"] == "top"]),
        "random": histogram([p for p in positions if p["group"] == "random"]),
        "model_long_distances": model_distances(Params()),
    }
    (out_dir / f"btc-summary-{stamp}.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
