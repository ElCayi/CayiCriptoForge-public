"""Línea de órdenes de las alarmas: repetirlas en el catálogo y contar lo probado (docs/alarmas.md).

python -m cayiforge.alarms replay configs/alarms/btc-46500.toml --start 2026-12-07 --end 2026-12-09
python -m cayiforge.alarms replay <config> <config>... --start … --end …   # mismo instrumento y bar
python -m cayiforge.alarms replay <config> --start … --end … --text        # para leerlo a ojo
python -m cayiforge.alarms trials                                          # cuántas se han probado
python -m cayiforge.alarms live --state <dir> --config <live.toml> [--manifest <f>]   # un ciclo
python -m cayiforge.alarms prune --state <dir> [--skip-seen]                   # poda el estado
python -m cayiforge.alarms parity --state <copia> --start … --end … [--text]    # vivo frente al Lab

`replay` imprime un aviso por línea (JSONL) en la salida estándar o, con `--text`, una línea por
aviso para leerla a ojo (hora UTC del cierre, alarma, regla, cierre y `values`, separados por
tabuladores); y en la de errores, el resumen (cuántos avisos hay por regla), dónde quedó y el
ritmo de cada alarma. Las fechas, ISO en UTC (sin zona, se toman como UTC): las velas que cierran
de `--start` (incluida) a `--end` (excluida). Cada repetición queda apuntada en el registro de
pruebas como `alarm_replay` (`lab.record_replay`), sin contar como prueba de trading (Al-x).

`live` hace un ciclo del vivo y sale (`live.run`, docs/alarmas.md, "En vivo"): deja los sobres en
la bandeja y, en la salida de errores, una línea con lo que hizo y la última vela de cada par, y
los archivos de `seen/` que no pudo usar. Sale con 0 si vio, con 1 si no arrancó y con
`live.BLIND_EXIT` (3) si algún par está ciego: así la unidad no avisa a Healthchecks de que va
bien. No apunta nada en el registro: el vivo no busca sobre los datos. `prune` poda la carpeta de
estado (`live.prune`); con `--skip-seen`, todo menos `seen/`, que en el servidor poda quien la
escribe.

`parity` compara los avisos de una copia del estado del vivo con los del Lab (`parity.compare`,
docs/alarmas.md, "Comparar el vivo con el Lab"). Como `replay`: por defecto, un registro JSON por
línea en la salida estándar, para la página Alerts; con `--text`, líneas para leer a ojo. En la de
errores, lo que no pudo leer. Sale con 1 si queda alguna diferencia sin explicación, o algo sin
comparar o ilegible. No escribe nada, tampoco en el registro: solo compara.

Este archivo queda fuera de los dos hashes (`config.ENGINE`): solo interpreta la línea de
órdenes, llama y escribe.
"""

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

import pandas as pd

from cayiforge.alarms import config, lab, live, parity, replay
from cayiforge.backtest import trials


def main(argv: list[str] | None = None) -> None:
    """Interpreta la línea de órdenes (`argv`, o la del proceso): repite o cuenta lo probado.

    Todo en una función: un test exige que este archivo no defina nada más, para que no pueda
    decidir dónde suena una alarma.
    """
    try:  # antes de nada: el proceso que repite alarmas no tiene claves
        replay.refuse_keys()
    except (RuntimeError, OSError) as exc:  # OSError: $CREDENTIALS_DIRECTORY sin permiso
        sys.exit(f"error: {exc}")
    parser = argparse.ArgumentParser(prog="python -m cayiforge.alarms")
    commands = parser.add_subparsers(dest="cmd", required=True)
    replay_parser = commands.add_parser(
        "replay", help="where the alarms would have sounded, as JSONL"
    )
    replay_parser.add_argument("configs", type=Path, nargs="+", metavar="config")
    replay_parser.add_argument("--start", required=True, help="ISO date or datetime, UTC; included")
    replay_parser.add_argument("--end", required=True, help="ISO date or datetime, UTC; excluded")
    replay_parser.add_argument("--catalog", default="data/catalog", type=Path)
    replay_parser.add_argument(
        "--text", action="store_true", help="one tab-separated line per alert, to read by eye"
    )
    commands.add_parser("trials", help="how many configs of each alarm have been tried")
    live_parser = commands.add_parser("live", help="one cycle of the live alarms, then exit")
    live_parser.add_argument("--state", required=True, type=Path, help="the state folder")
    live_parser.add_argument("--config", required=True, type=Path, help="live.toml")
    live_parser.add_argument(
        "--manifest", type=Path, help="every installed version, one 'name==version' per line"
    )
    prune_parser = commands.add_parser("prune", help="delete what is older than 90 days")
    prune_parser.add_argument("--state", required=True, type=Path, help="the state folder")
    prune_parser.add_argument(
        "--skip-seen", action="store_true", help="leave seen/ to whoever writes it"
    )
    parity_parser = commands.add_parser(
        "parity", help="the alerts of a copy of the live state against the Lab's"
    )
    parity_parser.add_argument("--state", required=True, type=Path, help="a copy of the state")
    parity_parser.add_argument("--start", required=True, help="ISO date or datetime, UTC; included")
    parity_parser.add_argument("--end", required=True, help="ISO date or datetime, UTC; excluded")
    parity_parser.add_argument(
        "--catalog", default="data/catalog", type=Path, help="the catalog to replay on"
    )
    parity_parser.add_argument(
        "--configs", default="configs/alarms", type=Path, help="where to find each alarm's TOML"
    )
    parity_parser.add_argument("--text", action="store_true", help="lines to read by eye")
    args = parser.parse_args(argv)
    if args.cmd == "parity":
        try:
            start, end = replay.utc(args.start), replay.utc(args.end)
        except ValueError as exc:
            parser.error(str(exc))
        try:
            found = parity.compare(args.state, start, end, args.catalog, args.configs)
        except (RuntimeError, ValueError, OSError, ImportError) as exc:
            sys.exit(f"error: {exc}")
        for line in found.warnings:
            print(f"warning: {line}", file=sys.stderr)
        if args.text:
            print("\n".join(parity.text(found)))
        else:
            print("\n".join(live.canonical(r) for r in parity.records(found)))
        if not found.ok():
            sys.exit(1)
        return
    if args.cmd == "live":
        try:
            done = live.run(args.state, args.config, args.manifest)
        except (RuntimeError, ValueError, OSError, ImportError) as exc:
            sys.exit(f"error: {exc}")
        for line in done.skipped:
            print(f"warning: skipped {line}", file=sys.stderr)
        for line in done.blind:
            print(f"blind: {line}", file=sys.stderr)
        print(f"live cycle: {done.text()}", file=sys.stderr)
        if done.blind:
            sys.exit(live.BLIND_EXIT)
        return
    if args.cmd == "prune":
        try:
            gone = live.run_prune(args.state, seen=not args.skip_seen)
        except (RuntimeError, ValueError, OSError) as exc:
            sys.exit(f"error: {exc}")
        print(f"pruned {lab.plural(gone, 'file')} in {args.state}", file=sys.stderr)
        return
    if args.cmd == "trials":
        # Como `python -m cayiforge.backtest trials`: lo que no cuadra en la cadena, antes del
        # contador, y la orden falla, porque el contador puede salir corto.
        try:
            root = trials.location()
            if not (root / trials.LOG).exists():
                sys.exit(
                    f"error: no trials registry in {root / trials.LOG}: restore it from its "
                    'snapshot (docs/backtest.md, "Restaurar desde la foto")'
                )
            registry = trials.read(root)
            counted, warnings = lab.tried_text(root)
        except (RuntimeError, OSError) as exc:
            sys.exit(f"error: {exc}")
        for problem in registry.problems:
            print(f"warning: {problem}", file=sys.stderr, flush=True)
        print("\n".join(counted), flush=True)
        for line in warnings:
            print(line, file=sys.stderr)
        if registry.problems:
            sys.exit(
                "error: the registry chain is broken (the first warnings): the counter may be short"
            )
        return
    try:
        alarms = [config.load(path) for path in args.configs]
        start, end = replay.utc(args.start), replay.utc(args.end)
        if start >= end:
            raise ValueError(f"--start ({start}) must be before --end ({end})")
    except (ValueError, OSError, ImportError) as exc:
        parser.error(str(exc))
    began = time.perf_counter()
    try:
        recorded = lab.record_replay(alarms, start, end, args.catalog)
    except lab.NoBars as exc:
        sys.exit(str(exc))
    except (ValueError, ImportError) as exc:
        parser.error(str(exc))
    # El registro falta o perdió la cola, el código cambió en disco mientras repetía, o no se
    # pudo guardar la salida.
    except (RuntimeError, OSError) as exc:
        sys.exit(f"error: {exc}")
    done = recorded.replayed
    for alert in done.alerts:
        if not args.text:
            print(alert.to_json())
            continue
        when = pd.Timestamp(alert.bar_close, unit="ms", tz="UTC").strftime("%Y-%m-%d %H:%M")
        values = (f"{k}={'null' if v is None else v}" for k, v in alert.values.items())
        print("\t".join([when, alert.alarm, alert.rule, str(alert.close), *values]))
    first = alarms[0]
    rules = Counter(a.rule for a in done.alerts)
    by_rule = ", ".join(f"{n} {rule}" for rule, n in sorted(rules.items()))
    # Las velas pedidas que faltan: las mismas que cuenta el ritmo (`lab.missing_outside`).
    missing = recorded.rhythm["missing_bars"]
    holes = f", {lab.plural(missing, 'bar')} missing in the catalog" if missing else ""
    print(
        f"{lab.plural(len(done.alerts), 'alert')}{f' ({by_rule})' if by_rule else ''} on "
        f"{lab.plural(done.bars, f'{first.instrument} {first.bar} bar')} from {start} to {end}"
        f"{holes} ({time.perf_counter() - began:.2f} s)",
        file=sys.stderr,
    )
    if done.unwarmed:
        unwarmed = "bar" if done.unwarmed == 1 else f"{done.unwarmed} bars"
        print(
            f"warning: the catalog starts too late for the warmup: the first {unwarmed} of the "
            "range could not sound as with more history",
            file=sys.stderr,
        )
    if done.gaps:
        where = ", ".join(
            f"{lab.plural(g.missing, 'bar')} before {g.before:%Y-%m-%d %H:%M}" for g in done.gaps
        )
        print(
            f"warning: the catalog has gaps in the range or its warmup (missing: {where}): "
            "the live alarm counts bars the same way, but asks the API for them, without the "
            "recorder's gaps; what sounds right after a gap is not what it would have seen",
            file=sys.stderr,
        )
    print(f"recorded as {recorded.replay_id}, output in {recorded.directory}", file=sys.stderr)
    if (dirty := recorded.line["git"]["dirty"]) is not False:
        tree = "the tree has uncommitted changes" if dirty else "git could not read the tree"
        print(
            f"warning: {tree}: the event keeps the resolved params and the hashes of the code, "
            "but not the code, so this replay may not be repeatable from a commit",
            file=sys.stderr,
        )
    print("\n".join(lab.rhythm_text(recorded.rhythm)), file=sys.stderr)


if __name__ == "__main__":
    main()
