"""Línea de comandos del backtest.

python -m cayiforge.backtest run configs/backtest/sma_cross_btcusdt_1h.toml
python -m cayiforge.backtest run runs/<run_id>/config.json     # repite una ejecución
python -m cayiforge.backtest run <config> --family grid        # si la config no trae familia
python -m cayiforge.backtest list [--name sma]
python -m cayiforge.backtest compare <run_id> <run_id>...      # basta con prefijos
python -m cayiforge.backtest index                              # reconstruye runs/index.parquet
python -m cayiforge.backtest report <run_id>                    # runs/<run_id>/report.html
python -m cayiforge.backtest sweep configs/sweeps/<x>.toml [--jobs 2]   # todas las combinaciones
python -m cayiforge.backtest trials [--family grid]             # pruebas, DSR y listón
python -m cayiforge.backtest freeze <run_id> --name <nombre>    # congela, sella, y su banda
python -m cayiforge.backtest freeze --recover <id>              # recupera una huérfana, y su banda
python -m cayiforge.backtest incubate <id>                      # incuba y juzga una congelada
python -m cayiforge.backtest incubate --all                     # las que no tienen veredicto
                                                                # (en una terminal: toca la llave)
python -m cayiforge.backtest incubate <id> --retire "<motivo>"  # la retira, para siempre
python -m cayiforge.backtest paper start <toml> [--days 30]     # lanza un papel (no es evidencia)
python -m cayiforge.backtest paper <id>                         # una pasada del papel
python -m cayiforge.backtest paper --all                        # de cada papel vivo, con nice
python -m cayiforge.backtest paper stop <id> --reason "<motivo>"  # lo para (se apunta)

Los runs van a `runs/` del worktree principal, común a todos (store.runs_location), salvo con
`--runs-dir`.

Este archivo está fuera del hash del simulador (simulator.SIMULATOR): solo interpreta la línea de
comandos, llama y escribe. Lo que mueve un resultado va en un módulo del hash (`run`, en
sweep.run_one).
"""

import argparse
import sys
from pathlib import Path

import pandas as pd

from cayiforge.backtest import freeze, judge, report, store, sweep, trials

LIST_COLUMNS = [
    "run_id", "instrument", "bar", "leverage", "total_return", "cagr", "max_drawdown", "sharpe",
    "trades", "liquidated",
]  # fmt: skip


def main(argv: list[str] | None = None) -> None:
    """Interpreta la línea de comandos (`argv`, o la del proceso) y ejecuta el subcomando pedido."""
    p = argparse.ArgumentParser(prog="python -m cayiforge.backtest")
    p.add_argument("--runs-dir", type=Path, help="default: runs/ of the main worktree")
    sub = p.add_subparsers(dest="cmd", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("config", type=Path)
    run_parser.add_argument("--family", help="for configs without one (older versions)")
    sub.add_parser("list").add_argument("--name", default="")
    sub.add_parser("compare").add_argument("run_ids", nargs="+")
    sub.add_parser("index")
    sub.add_parser("report").add_argument("run_id")
    sweep_parser = sub.add_parser("sweep")
    sweep_parser.add_argument("file", type=Path)
    sweep_parser.add_argument("--jobs", type=positive, default=1)
    sub.add_parser("trials").add_argument("--family")
    # Las dos vías, una por línea: argparse sola pintaría "[--recover ID] [--name NAME] [run_id]".
    two_ways = "%(prog)s run_id --name NAME\n       %(prog)s --recover ID"
    freeze_parser = sub.add_parser("freeze", usage=two_ways)
    what = freeze_parser.add_mutually_exclusive_group(required=True)
    what.add_argument("run_id", nargs="?")
    what.add_argument(
        "--recover",
        metavar="ID",
        help="a frozen config left without its event: its id, or its name if one orphan has it",
    )
    freeze_parser.add_argument("--name", help="required with run_id")
    incubate_parser = sub.add_parser("incubate")
    which = incubate_parser.add_mutually_exclusive_group(required=True)
    which.add_argument("id", nargs="?", help="the id of a frozen config")
    which.add_argument(
        "--all", action="store_true", help="every frozen config without a verdict, one by one"
    )
    incubate_parser.add_argument(
        "--retire",
        metavar="REASON",
        help="retire this frozen config for good, with its reason: nothing more is written of it",
    )
    # Sus formas, una por línea, como `freeze`.
    paper_ways = (
        "%(prog)s start TOML [--days N]\n       %(prog)s ID\n       %(prog)s --all\n"
        "       %(prog)s stop ID --reason REASON"
    )
    paper_parser = sub.add_parser("paper", usage=paper_ways)
    paper_parser.add_argument("what", nargs="*", metavar="start TOML | ID | stop ID")
    paper_parser.add_argument(
        "--all", action="store_true", help="a pass of every live paper, one after another"
    )
    paper_parser.add_argument(
        "--days",
        type=positive,
        help="with start: how many days it runs (30 by default, 182 at most)",
    )
    paper_parser.add_argument("--reason", help="with stop: why it stops (it is recorded)")
    args = p.parse_args(argv)
    if args.cmd == "freeze":
        one_way(freeze_parser, args.recover, args.name)
    if args.cmd == "incubate" and args.retire is not None and args.all:
        incubate_parser.error("argument --retire: not allowed with argument --all")
    if args.cmd == "paper":
        paper_way(paper_parser, args)
    args.runs_dir = args.runs_dir or store.runs_location()
    pd.set_option("display.width", 200)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.max_rows", 200)

    if args.cmd == "run":
        run_dir = sweep.run_one(args.config, args.runs_dir, args.family)
        print(run_dir)
        print(show(store.load_index(args.runs_dir), [run_dir.name]))
        if error := recorded_errors([run_dir]).get(run_dir):
            raise SystemExit(f"error: {error}")
    elif args.cmd == "list":
        index = store.load_index(args.runs_dir)
        index = index[index.name.str.contains(args.name)] if len(index) else index
        print(index[LIST_COLUMNS].to_string(index=False) if len(index) else "no runs")
    elif args.cmd == "compare":
        print(show(store.load_index(args.runs_dir), args.run_ids))
    elif args.cmd == "index":
        print(f"{len(store.rebuild_index(args.runs_dir))} runs indexed")
    elif args.cmd == "report":
        (run_id,) = pick(store.load_index(args.runs_dir), [args.run_id]).run_id
        print(report.write(args.runs_dir / run_id))
    elif args.cmd == "sweep":
        swept = sweep.run(args.file, args.runs_dir, args.jobs)
        print("\n".join(str(d) for d in swept.runs))
        print(show_trials(swept.family))
        failed = swept.failed + list(recorded_errors(swept.runs).values())
        if failed:
            raise SystemExit("failed:\n" + "\n".join(failed))
    elif args.cmd == "trials":
        print(show_trials(args.family))
    elif args.cmd == "freeze" and args.recover is not None:
        band_after(recover(args.recover))
    elif args.cmd == "freeze":
        frozen = freeze.freeze(args.run_id, args.name)
        print(frozen)
        band_after(frozen)
    elif args.cmd == "incubate":
        # Aquí y no arriba: arrastra la cuenta de huecos, y con ella la ingesta (revisor del paso
        # 2 de la incubación, m-4); los demás subcomandos no la cargan.
        from cayiforge.backtest import incubate

        if args.retire is not None:
            print(incubate.retire_command(args.id, args.retire))
        else:
            print(incubate.all_command() if args.all else incubate.command(args.id))
    elif args.cmd == "paper":
        # Aquí y no arriba, como `incubate`: arrastra el runner.
        from cayiforge.backtest import paper

        if args.all:
            print(paper.all_command())
        elif args.what[0] == "start":
            print(paper.start_command(Path(args.what[1]), args.days or paper.DEFAULT_DAYS))
        elif args.what[0] == "stop":
            print(paper.stop_command(args.what[1], args.reason))
        else:
            print(paper.command(args.what[0]))


def recorded_errors(run_dirs: list[Path]) -> dict[Path, str]:
    """Dice, de los runs de `run_dirs`, cuáles no apuntó el registro como resultado, y por qué.

    Un run que falla al preparar, simular o guardar sale con su excepción. Pero el que simuló y
    se guardó puede quedar apuntado como `error` (fase `record`, `trials.record_result`: el código
    cambió durante el run, o no se sabe qué estrategia cargó el proceso), y `sweep.run_one` y
    `sweep.run` lo dan como un run más: sin esto, `run` y `sweep` saldrían con 0 con un resultado
    que no cuenta.

    :returns: por cada run sin resultado, el mensaje entero: qué run, el motivo y dónde quedó.
    """
    last: dict[str | None, dict] = {}
    for e in trials.read().events:  # una sola lectura, también en un barrido grande
        if e.get("event") == "result":
            last[e.get("run_id")] = e
    errors: dict[Path, str] = {}
    for run_dir in run_dirs:
        result = last.get(run_dir.name)
        if result is None:
            why = "it has no result there"
        elif result.get("status") == "error":
            why = result.get("error") or "status error, without a reason"
        else:
            continue
        errors[run_dir] = (
            f"the registry did not record {run_dir.name} as a result: {why}. "
            f"Its run is kept in {run_dir}"
        )
    return errors


def one_way(parser: argparse.ArgumentParser, recover: str | None, name: str | None) -> None:
    """Exige a `freeze` o un run con su `--name`, o `--recover`, como un error de argparse.

    argparse solo sabe que run_id y --recover se excluyen; --name va con el primero.
    """
    if recover is None and name is None:
        parser.error("the following arguments are required: --name")
    if recover is not None and name is not None:
        parser.error("argument --name: not allowed with argument --recover")


def paper_way(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Exige a `paper` una de sus formas, como un error de argparse.

    `start TOML [--days N]`, un id, `--all` o `stop ID --reason REASON`; `--days`, solo con
    `start`, y `--reason`, solo con `stop` y obligatorio.
    """
    what = args.what
    verb = what[0] if what and what[0] in ("start", "stop") else None
    if args.all and what:
        parser.error("argument --all: not allowed with anything else")
    if not args.all and not what:
        parser.error("expected start TOML, an ID, --all or stop ID")
    if verb is not None and len(what) != 2:
        parser.error(f"expected {verb} and one argument, not {' '.join(what)!r}")
    if verb is None and len(what) > 1:
        parser.error(f"expected one ID, not {' '.join(what)!r}")
    if args.days is not None and verb != "start":
        parser.error("argument --days: only with start")
    if (args.reason is not None) != (verb == "stop"):
        parser.error("argument --reason: required with stop, and only with it")


def band_after(frozen: Path) -> None:
    """Calcula la banda de la congelada `frozen` recién escrita, en la misma orden que la congela.

    Inc-8 (Cayi, 2026-12-06: "a", la forma (ii)): así no depende de que nadie se acuerde de lanzar
    `incubate` a tiempo. Antes, el texto de `freeze.incubation_next`, como red: si se corta, la
    congelada ya está hecha y `incubate` la reanuda. Si la incubación la rechazaría, nada: `freeze`
    ya lo dijo. Solo la banda (`incubate.band_now`), no el `incubate` entero.
    """
    said = freeze.incubation_next(frozen, trials.location())
    if said is None:
        return
    print(said, flush=True)
    # Aquí y no arriba, como en `incubate`: arrastra la cuenta de huecos y la ingesta.
    from cayiforge.backtest import incubate

    print(incubate.band_command(frozen.stem))


def recover(target: str) -> Path:
    """Recupera la huérfana `target` (freeze.recover); con Ctrl-C, sale con 130 sin traceback.

    `target` es su id o, si solo una huérfana lo tiene, su nombre. Lo último que se ve es cómo
    seguir: las notas de la excepción, o que no se revirtió nada.

    :returns: la congelada escrita.
    """
    try:
        return freeze.recover(target)  # lo dice al acabar
    except KeyboardInterrupt as exc:
        # Revisor-b del paso 0, m-5. Sin nota, el Ctrl-C llegó antes del revert.
        notes = getattr(exc, "__notes__", None) or [
            f"--recover {target} was interrupted before reverting anything: nothing reverted"
        ]
        print("\n".join(notes), file=sys.stderr)
        raise SystemExit(130) from None


def positive(text: str) -> int:
    """Lee un entero mayor que 0 de la línea de comandos (`--jobs`)."""
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError(f"{n} is not a positive number")
    return n


def show_trials(family: str | None) -> str:
    """Escribe el juicio de las pruebas de una familia, o de todas, y lo que no cuadre."""
    registry = trials.read()
    judged = judge.families(registry)
    if family is not None and family not in judged:
        raise SystemExit(f"no family {family!r}; there are: {', '.join(judged) or 'none'}")
    shown = [judged[family]] if family is not None else list(judged.values())
    text = [f"registry {trials.location()}"]
    text += [f"warning: {p}" for p in registry.problems]
    text += [judge.render(f) for f in shown] or ["no trials yet"]
    return "\n\n".join(text)


def show(index: pd.DataFrame, prefixes: list[str]) -> str:
    """Pone las ejecuciones lado a lado, una métrica por fila.

    Las métricas que no tiene ninguna se omiten, y las que falten a alguna (de una versión
    anterior que no las calculaba) salen como "—".

    :raises SystemExit: si un prefijo no identifica exactamente una ejecución.
    """
    table = pick(index, prefixes).set_index("run_id").T.dropna(how="all")
    return table.fillna("—").to_string()


def pick(index: pd.DataFrame, prefixes: list[str]) -> pd.DataFrame:
    """Selecciona las filas del índice que identifican los prefijos, en su orden.

    :raises SystemExit: si un prefijo no identifica exactamente una ejecución.
    """
    picked = []
    for prefix in prefixes:
        match = index[index.run_id.str.startswith(prefix)]
        if len(match) != 1:
            raise SystemExit(f"{prefix!r} matches {len(match)} runs")
        picked.append(match.iloc[0])
    return pd.DataFrame(picked)


if __name__ == "__main__":
    main()
