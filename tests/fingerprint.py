"""La huella de un run entero: todas sus tablas y sus métricas, celda a celda.

Los runs de referencia fijan los fills y nueve cifras; un cambio del simulador que dice "mismo
resultado" tiene que demostrar más. Aquí se resume cada tabla del run (fills, curva, operaciones,
funding, órdenes y las de la estrategia), su liquidación, sus métricas y sus avisos en un hash por
tabla, y se compara con lo fijado en `fixtures/run_fingerprints.json`. La comprueban
test_reference_runs.py (las tres referencias), test_grid.py (las 45 combinaciones del oráculo) y
test_fingerprint.py (lo que a esos les falta: liquidaciones, `marginCanceled` y velas gruesas).

Se compara lo que lista `compared` en ese archivo: las columnas y las métricas que había al
fijarla. Una nueva no la mueve (salvo las de `OPTIONAL`, en los runs que las traen); quitar una, o
cambiar una celda, sí. Las tablas van exactas; las métricas, a 12 cifras significativas, porque
numpy puede sumar en otro orden en otra CPU.

Para rehacerla, solo en un commit que dice "cambia resultados: qué y por qué" (docs/backtest.md,
"El hash del simulador"):

    CAYIFORGE_REWRITE_FINGERPRINTS=1 uv run pytest -m '' \
        tests/test_reference_runs.py tests/test_grid.py tests/test_fingerprint.py \
        -k 'fingerprint or do_not_move or across_the_sweep'

Tarda unos seis minutos y necesita el catálogo. Cada test rehecho sale como saltado, no como pasado:
no comprobó nada. Si el run trae columnas o métricas que `compared` no lista, se niega hasta que se
añadan a mano. Sin la variable, la misma orden comprueba las 84 (check.sh, todas menos las 39 del
oráculo marcadas `oracle`).
"""

import hashlib
import json
import os
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.backtest import metrics, runner

FILE = Path(__file__).parent / "fixtures" / "run_fingerprints.json"
REWRITE = "CAYIFORGE_REWRITE_FINGERPRINTS"
# Lo que solo traen algunos runs: entra en la huella de los que lo tienen, y no mueve las demás.
OPTIONAL = {
    "metrics": [
        "isolated_turns",
        "isolated_turns_margin",
        "isolated_turns_liq_bps",
        "isolated_turns_short",
    ],
    "orders": ["submitted_qty", "trigger_price", "reduce_only"],
}


def load() -> dict[str, dict]:
    """Lee lo fijado: `compared` (los nombres que se comparan) y `runs` (la huella de cada uno)."""
    return json.loads(FILE.read_text())


def tables(r: runner.Result) -> dict[str, pd.DataFrame]:
    """Reúne lo que se compara de un run en tablas; lo que no lo es, en una de una sola fila."""
    computed = metrics.compute(
        r.equity, r.trades, r.funding, r.config.account.capital, r.config.account.leverage,
        r.liquidation,
    )  # fmt: skip
    measured = {
        name: float(f"{value:.12g}") if isinstance(value, float) else value
        for name, value in (computed | r.extra_metrics).items()
    }
    return {
        "fills": r.fills,
        "equity": r.equity,
        "trades": r.trades,
        "funding": r.funding,
        **r.tables,
        "liquidation": pd.DataFrame([r.liquidation] if r.liquidation else []),
        "metrics": pd.DataFrame([measured]),
        "warnings": pd.DataFrame(r.warnings, columns=["code", "text"]),
    }


def of(r: runner.Result, compared: dict[str, list[str]]) -> dict[str, str]:
    """Calcula la huella de un run: por tabla, sus filas y el hash de las columnas de `compared`.

    Con `data`, la huella de los datos leídos: si es lo que cambia, cambió el dato (una ingesta), no
    el simulador. Una tabla o una columna que no están no se saltan: cuentan como ausentes.
    """
    got, out = tables(r), {"data": r.data_read_sha256[:16]}
    for name, columns in compared.items():
        table = got.get(name)
        if table is None:
            out[name] = "absent"
            continue
        digest = hashlib.sha256()
        for column in [*columns, *(c for c in OPTIONAL.get(name, []) if c in table)]:
            cells = table[column].to_csv(index=False) if column in table else "absent"
            digest.update(f"{column}\n{cells}\n".encode())
        out[name] = f"{len(table)} rows {digest.hexdigest()[:16]}"
    return out


def unlisted(r: runner.Result, compared: dict[str, list[str]]) -> dict[str, list[str]]:
    """Da las columnas y métricas del run que `compared` no lista, por tabla."""
    known = {n: compared.get(n, []) + OPTIONAL.get(n, []) for n in {*compared, *OPTIONAL}}
    new = {n: [str(c) for c in t if c not in known.get(n, [])] for n, t in tables(r).items()}
    return {name: columns for name, columns in new.items() if columns}


def check(case: str, r: runner.Result) -> None:
    """Comprueba que el run `r` da la huella fijada para `case`; con `REWRITE`, la fija."""
    fixed = load()
    got = of(r, fixed["compared"])
    if os.environ.get(REWRITE):
        assert not (new := unlisted(r, fixed["compared"])), f"add to `compared` in {FILE}: {new}"
        fixed["runs"][case] = got
        fixed["runs"] = dict(sorted(fixed["runs"].items()))
        FILE.write_text(dumps(fixed))
        pytest.skip(f"huella de {case} rehecha, sin comprobar")
    assert case in fixed["runs"], f"no fingerprint for {case}: see tests/fingerprint.py"
    assert got == fixed["runs"][case]


def dumps(fixed: dict[str, dict]) -> str:
    """Escribe lo fijado con una línea por tabla de `compared` y por run: el diff dice cuáles."""
    parts = [
        f'  "{key}": {{\n'
        + ",\n".join(f"    {json.dumps(k)}: {json.dumps(v)}" for k, v in fixed[key].items())
        + "\n  }"
        for key in ("compared", "runs")
    ]
    return "{\n" + ",\n".join(parts) + "\n}\n"
