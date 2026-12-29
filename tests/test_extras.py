"""Lo que north graba además de velas y mark: la forma de cada respuesta (extras)."""

import gzip
import json

import pandas as pd
import pytest

from cayiforge.data import extras, recorded

END = pd.Timestamp("2026-12-26 06:00", tz="UTC")
HOUR = 3_600_000
LAST = int(END.timestamp() * 1000) + 48  # el pago de las 06:00 llega unos ms después

# Recortadas de las respuestas reales del 2026-12-26 (sondas/api_probe.sh del carril).
FUNDING = [
    {"coin": "BTC", "fundingRate": "-0.00061", "premium": "-0.00091", "time": LAST - HOUR},
    {"coin": "BTC", "fundingRate": "0.0000125", "premium": "0.0", "time": LAST},
]  # fmt: skip
BTC = {"szDecimals": 5, "name": "BTC", "maxLeverage": 40, "marginTableId": 56}
ETH = {"szDecimals": 4, "name": "ETH", "maxLeverage": 25, "marginTableId": 55}
TABLE = [56, {"description": "", "marginTiers": [{"lowerBound": "0.0", "maxLeverage": 40}]}]
META = {"universe": [BTC, ETH], "marginTables": [TABLE], "collateralToken": 0}
SCHEDULE = {
    "cross": "0.00045",
    "add": "0.00015",
    "tiers": {"vip": [], "mm": [{"makerFractionCutoff": "0.005", "add": "-0.00001"}]},
}
FEES = {"feeSchedule": SCHEDULE}


def check(kind: str, content: object) -> str | None:
    data = gzip.compress(json.dumps(content).encode())
    return extras.check_extra(kind, data, f"{kind}/20261226T060000Z.json.gz", END)


@pytest.mark.parametrize(
    "kind, content", [("funding", FUNDING), ("meta", META), ("fees", FEES)]
)  # fmt: skip
def test_takes_what_the_api_gives(kind: str, content: object) -> None:
    assert check(kind, content) is None


@pytest.mark.parametrize(
    "kind, content, why",
    [
        ("funding", [], "empty"),
        ("funding", {"error": "busy"}, "not a list"),
        ("funding", FUNDING * 3000, "too long"),
        ("funding", FUNDING[::-1], "in order"),
        ("funding", FUNDING + FUNDING[-1:], "in order"),
        ("funding", [FUNDING[0] | {"coin": "ETH"}], "not a possible BTC"),
        ("funding", [FUNDING[0] | {"time": LAST + HOUR}], "not a possible BTC"),
        ("funding", [FUNDING[0] | {"time": 1_600_000_000_000}], "not a possible BTC"),
        ("funding", [FUNDING[0] | {"fundingRate": 0.0001}], "not a possible BTC"),
        ("funding", [FUNDING[0] | {"premium": "1" * 40}], "not a possible BTC"),
        ("meta", [META], "not a meta response"),
        ("meta", META | {"universe": [ETH]}, "0 markets called BTC"),
        ("meta", META | {"universe": [BTC, BTC]}, "2 markets called BTC"),
        ("meta", META | {"universe": [BTC | {"maxLeverage": "40"}]}, "not possible rules"),
        ("meta", {"universe": [BTC]}, "marginTables"),
        ("fees", SCHEDULE, "no feeSchedule"),
        ("fees", {"feeSchedule": {"cross": "0.00045", "add": "0.00015"}}, "tiers"),
        ("fees", {"feeSchedule": SCHEDULE | {"add": None}}, "no taker (cross) or maker"),
    ],
)
def test_says_what_is_not_the_expected_shape(kind: str, content: object, why: str) -> None:
    # Sin acusar a nadie: puede ser un cambio de Hyperliquid.
    assert why in (check(kind, content) or "")


@pytest.mark.parametrize("text", [b"{", b"[" * 1_000_000, b"\xff"], ids=["cut", "deep", "bytes"])
def test_says_what_is_not_json(text: bytes) -> None:
    for kind in ("funding", "meta", "fees"):
        said = extras.check_extra(
            kind, gzip.compress(text), f"{kind}/20261226T060000Z.json.gz", END
        )
        assert "not a JSON response" in (said or "")


WHOLE = gzip.compress(json.dumps(META).encode())


@pytest.mark.parametrize(
    "data", [b"not gzip", WHOLE[:-6], WHOLE[:20] + b"\0\0\0\0" + WHOLE[24:],
             gzip.compress(b" " * (recorded.MAX_JSON_BYTES + 1))],
    ids=["not gzip", "cut", "damaged", "gzip bomb"],
)  # fmt: skip
def test_refuses_what_is_not_a_whole_gzip_or_too_big(data: bytes) -> None:
    for kind in ("funding", "meta", "fees"):
        with pytest.raises(recorded.Suspicious):
            extras.check_extra(kind, data, f"{kind}/20261226T060000Z.json.gz", END)
