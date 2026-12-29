"""El informe mensual de lo que hizo sola la ingesta de Binance, rehecho de su registro.

    uv run python -m cayiforge.data.report --month AAAA-MM [--raw data/raw] [--state DIR]
        [--out DIR]

Lee `<raw>/binance-events.jsonl` (`corrections.EVENTS`) y escribe
`informes/binance-AAAA-MM.md`: corto y en llano,
para leerlo de un vistazo. Se puede rehacer cuando se quiera: el registro solo crece. Lo que el
registro no tenga de `binance-state/republications.txt` (en git: lo republicado, aceptado y
rechazado) sale aparte, así que el informe sobrevive a perder `data/raw`.
"""

import argparse
from collections import Counter
from pathlib import Path

import pandas as pd

from cayiforge.data import binance, binance_state, corrections, ledger

REPORTS = Path("informes")
# Lo que dice el informe de cada clase de apunte. Las que no salen solas en una sección
# (`republished`, `pinned`, `written`…) se cuentan en "Lo demás".
WHAT = {
    "accepted": "aceptado",
    "rejected": "rechazado",
    "rebuilt": "día rehecho",
    "exception-dropped": "excepción quitada",
    "exception-added": "excepción añadida",
    "moved-away": "apartado de data/raw",
    "stop": "parada",
}
SILENT = {"republished", "pinned", "written", "writing", "accepting"}
MONTHS_ES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
    "octubre", "noviembre", "diciembre",
]  # fmt: skip


def of_month(events: list[dict], month: str) -> list[dict]:
    """Los apuntes de `month` ("AAAA-MM"), por su hora."""
    return [e for e in events if str(e.get("time", ""))[:7] == month]


def only_in_git(events: list[dict], seen: set[binance_state.Seen]) -> list[dict]:
    """Lo de `republications.txt` que el registro no tiene, como apuntes suyos.

    :param events: los apuntes del registro.
    """
    logged = {(e.get("kind"), e.get("key"), e.get("published")) for e in events}
    return [
        {
            "time": s.time,
            "kind": s.kind,
            "symbol": next((p for p in binance.SYMBOLS if f"/{p}/" in s.key), ""),
            "key": s.key,
            "published": s.sha,
            "git": True,
        }
        for s in sorted(seen)
        if (s.kind, s.key, s.sha) not in logged
    ]


def build(events: list[dict], month: str) -> str:
    """Compone el informe de `month` con los apuntes del registro (y los de `only_in_git`)."""
    period = pd.Period(month, "M")
    title = f"# Binance, {MONTHS_ES[period.month - 1]} de {period.year}"
    if not events:
        return f"{title}\n\nNinguna ingesta de Binance apuntó nada este mes.\n"
    kinds = Counter(e["kind"] for e in events)
    lines = [title, ""]
    written = kinds["written"]
    stops = [e for e in events if e["kind"] == "stop"]
    lines.append(
        f"Escribió el catálogo de un par {written} veces y paró {len(stops)}. "
        + (
            "No hizo falta nada de ti."
            if not stops
            else "Lo que paró tiene su expediente: abajo, con su ruta."
        )
    )
    alone = ("accepted", "rejected", "rebuilt", "exception-dropped")
    git = [e for e in events if e.get("git")]
    events = [e for e in events if not e.get("git")]
    sections = [
        ("Lo que resolvió sola", [e for e in events if e["kind"] in alone and not by_hand(e)]),
        ("Lo que se hizo a mano", [e for e in events if by_hand(e)]),
        (
            "Solo en binance-state/republications.txt (el registro de data/raw no lo tiene)",
            [e for e in git if e["kind"] != "republished"],
        ),
        ("Lo que paró", [e for e in events if e["kind"] == "stop"]),
        (
            "Apuntes que este informe no conoce",
            [e for e in events if e["kind"] not in {*WHAT, *SILENT}],
        ),
    ]
    for heading, chosen in sections:
        if not chosen:
            continue
        lines += ["", f"## {heading}", ""]
        lines += [describe(e) for e in chosen]
    pinned = sum(len(e.get("keys", [])) for e in events if e["kind"] == "pinned")
    republished = {
        (e["key"], e["published"]) for e in [*events, *git] if e["kind"] == "republished"
    }
    lines += [
        "",
        "## Lo demás",
        "",
        f"- Zips nuevos fijados en `binance-state/pins.txt`: {pinned}.",
        f"- Zips que Binance republicó (distintos): {len(republished)}.",
    ]
    return "\n".join(lines) + "\n"


def by_hand(event: dict) -> bool:
    """Dice si un apunte es de `resolve` (una persona), no de la ingesta.

    Los de antes de `by` (2026-11-27) decían "by hand" en el porqué, o eran de una clase que
    solo usa `resolve`.
    """
    return (
        event.get("by") == "hand"
        or event.get("why") == "by hand"
        or event["kind"] in ("exception-added", "moved-away")
    )


def describe(event: dict) -> str:
    """Una línea del informe por apunte.

    Lo que copia del registro (porqués, resúmenes de Binance, claves), aplanado en una línea
    (`corrections.one_line`): no puede abrir otra sección ni un bloque de código.
    """
    flat = corrections.one_line
    when = flat(str(event["time"])[:16].replace("T", " "))
    what = WHAT.get(event["kind"], f"`{flat(event['kind'])}`")
    text = event.get("why") or event.get("summary", "")
    dossier = f" Expediente: `{flat(event['dossier'])}`." if event.get("dossier") else ""
    candle = " ".join(map(str, event.get("candle") or []))
    subject = candle or event.get("day") or event.get("key") or ""
    said = flat(f"{subject} {text}")
    symbol = flat(event.get("symbol", ""))
    return f"- {when}, {symbol}, {what}: {said}.{dossier}".replace("  ", " ")


def main() -> None:
    """Escribe el informe del mes pedido y dice dónde."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--month", required=True, help="AAAA-MM")
    parser.add_argument("--raw", type=Path, default=Path("data/raw"))
    parser.add_argument("--state", type=Path, default=binance_state.STATE_DIR)
    parser.add_argument("--out", type=Path, default=REPORTS)
    args = parser.parse_args()
    month = f"{pd.Period(args.month, 'M'):%Y-%m}"
    events = ledger.read(args.raw / corrections.EVENTS)
    seen_path = args.state / binance_state.REPUBLICATIONS
    seen = binance_state.load_seen(seen_path) if seen_path.exists() else set()
    text = build(of_month([*events, *only_in_git(events, seen)], month), month)
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"binance-{month}.md"
    path.write_text(text)
    print(path)


if __name__ == "__main__":
    main()
