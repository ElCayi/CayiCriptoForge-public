"""Juzga las pruebas de cada familia del registro: cuántas hubo y cuánto se sostiene cada una.

Reglas (Cayi, nov-2026; el porqué, en docs/backtest.md):
- Una prueba es una `trial_key` con algún resultado `ok` o `liquidated` (la liquidada cuenta: es
  un resultado real). Repetirla no suma: vale su último resultado, que sustituye a los anteriores
  (así se corrige una prueba estropeada por un bug del simulador). Nada se anula.
- `error` y `aborted` no cuentan (no dieron un Sharpe con el que elegir), pero se enseñan.
- El listón se calcula con M, el número bruto de pruebas de la familia; N^ (por correlación) se
  enseña al lado solo cuando el paper lo da por bien condicionado.
- Al congelar, M suma además las pruebas en curso: lanzadas sin resultado y planeadas en un barrido
  sin lanzar. Ante la duda, cada una es una prueba distinta. Dejan de contar al
  repetirlas con resultado, y las sin lanzar, también cuando su barrido acaba (`in_progress`).
- Un papel (backtest/paper.py) cuenta en M desde que se lanza, aunque no llegue a ninguna pasada:
  por su `launch` con la marca `paper`, que nunca tiene `result` (Pf-2 = a).
  Nunca entra en V, en N^, en las filas ni en los mínimos de pruebas, y nunca se congela.
"""

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from cayiforge.backtest import hl_rules, metrics, selection, trials

ANNUAL = math.sqrt(metrics.DAYS_PER_YEAR)  # de Sharpe diario a anual
MIN_TRIALS = 5  # con menos, la varianza entre pruebas no vale
MIN_DAYS = 30  # con menos, el PSR es poco fiable (paper de 2012)
DSR_DECIMALS = 3  # los decimales con que se enseña un DSR (`dsr_text`)
# Las reglas de Hyperliquid con que se avisa (`bar_warnings`): la fila de hoy y la tabla; por qué
# no se leen; o None, sin mirarlas.
type Rules = tuple[dict, Sequence[dict]] | str | None


@dataclass
class Trial:
    """Una prueba, con su último resultado y lo que sale de compararla con su familia."""

    key: str
    family: str
    launch: dict  # el lanzamiento de su último resultado
    result: dict  # su último resultado
    dsr: float | None = None
    break_n: int | None = None  # el mayor N con el que seguiría pasando; None: cualquiera
    min_days: float | None = None  # días para que el DSR llegara al listón; None: ninguno basta


@dataclass
class Family:
    """Las pruebas de una familia y su listón."""

    name: str
    trials: list[Trial]
    m_all: int  # pruebas distintas de todas las familias (todo BTC perp)
    var: float  # varianza de los Sharpe diarios de sus pruebas
    sr0: float  # Sharpe diario que daría la mejor de M pruebas sin habilidad
    effective_n: float | None
    effective_n_missing: str | None = None  # por qué no hay N^, si no lo hay
    # run_id de los papeles lanzados en la familia (Pap-2 = b): cuentan en M, no en V ni en N^
    papers: list[str] = field(default_factory=list)
    # run_id de los lanzados sin ningún resultado (proceso muerto, o aún en marcha)
    without_result: list[str] = field(default_factory=list)
    planned: int = 0  # combinaciones de un barrido aún sin lanzar
    failed: int = 0  # resultados error o aborted
    # run_id de los errores que no son de preparación y no se repitieron con resultado
    # (trials.unrepeated_failures): mientras los haya, la familia no se congela (Err-2).
    unrepeated: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def m(self) -> int:
        """Número bruto de pruebas distintas de la familia, con sus papeles (Pap-2 = b)."""
        return len(self.trials) + len(self.papers)

    @property
    def m_with_pending(self) -> int:
        """M más las pruebas en curso (sin resultado o sin lanzar): la M con que se congela."""
        return self.m + len(self.without_result) + self.planned


def families(
    registry: trials.Registry,
    root: Path | None = None,
    simulator: str | None = None,
    table: Sequence[dict] | None = None,
) -> dict[str, Family]:
    """Agrupa el registro por familias y juzga cada una.

    :param root: el directorio del registro, para leer las rentabilidades de N^.
    :param simulator: el hash del simulador de ahora, para avisar de las pruebas que cuentan con
        un resultado de otro; por defecto, el que cargó este proceso.
    :param table: las filas de la tabla de reglas de Hyperliquid (`hl_rules.rows`), para avisar
        de las pruebas que cuentan con otras que las de hoy (Fam-1 = b); por defecto, se leen.
    """
    launches = {e["run_id"]: e for e in registry.events if e["event"] == "launch"}
    results = [e for e in registry.events if e["event"] == "result" and e["run_id"] in launches]
    latest: dict[tuple[str, str], dict] = {}  # (familia, trial_key): su último resultado
    # (familia, trial_key): los datos (data_identity) y supuestos del simulador de sus resultados
    data_seen: dict[tuple[str, str], set[tuple[str, str | None]]] = {}
    assumptions_seen: dict[tuple[str, str], set[str | None]] = {}
    failed: Counter[str] = Counter()
    for e in results:
        family = launches[e["run_id"]]["family"]
        if e["status"] in trials.COUNTED:
            latest[(family, e["trial_key"])] = e
            data_seen.setdefault((family, e["trial_key"]), set()).add(data_identity(e))
            assumptions = e.get("assumptions_sha256")
            assumptions_seen.setdefault((family, e["trial_key"]), set()).add(assumptions)
        else:
            failed[family] += 1
    pending, planned = in_progress(registry)
    unrepeated = trials.unrepeated_failures(registry)
    papers: dict[str, list[str]] = {}
    for e in launches.values():
        if "paper" in e:
            papers.setdefault(e["family"], []).append(e["run_id"])
    m_all = len({key for _, key in latest}) + sum(map(len, papers.values()))
    if simulator is None and latest:  # solo si hay algo que comparar: es leer todo el simulador
        simulator = trials.loaded_simulator_sha256()
    rules: Rules = None
    if latest:
        try:
            table = hl_rules.rows() if table is None else table
            rules = (hl_rules.current(table=table), table)
        except ValueError as exc:  # la tabla no vale: se dice, y las reglas quedan sin comparar
            rules = str(exc)
    out = {}
    for name in dict.fromkeys(e["family"] for e in launches.values()):  # en orden de aparición
        members = [
            Trial(key, name, launches[r["run_id"]], r)
            for (fam, key), r in latest.items()
            if fam == name
        ]
        family = judge(name, members, m_all, root, papers.get(name, []))
        family.without_result, family.planned, family.failed = (
            pending.get(name, []),
            planned[name],
            failed[name],
        )
        family.unrepeated = unrepeated.get(name, [])
        family.warnings = family_warnings(
            family, launches, data_seen, assumptions_seen, simulator, rules
        )
        out[name] = family
    return out


def in_progress(registry: trials.Registry) -> tuple[dict[str, list[str]], Counter[str]]:
    """Busca, por familia, las pruebas en curso: lanzadas sin resultado y planeadas sin lanzar.

    Las reconoce por la config pedida (`requested_sha256`), venga del barrido o run que venga:
    - un lanzamiento sin resultado deja de contar si otro posterior con la misma dio resultado;
    - una combinación planeada deja de contar al lanzarla y, si no se lanzó, cuando su barrido
      apunta que acabó (`sweep_end`, también con Ctrl-C): nadie vio su resultado.
      Un barrido matado sin apuntarlo (kill -9) las deja contando hasta lanzarlas.

    Los papeles no: nunca tienen resultado, y cuentan aparte, por su lanzamiento (`Family.papers`);
    aquí contarían dos veces.

    :returns: los run_id lanzados sin resultado y el número de combinaciones sin lanzar.
    """
    events = registry.events
    with_result = {e["run_id"] for e in events if e["event"] == "result"}
    ended = {e["sweep_id"] for e in events if e["event"] == "sweep_end"}
    launches = [(i, e) for i, e in enumerate(events) if e["event"] == "launch" and "paper" not in e]
    last_done: dict[str, int] = {}  # config pedida: posición de su último lanzamiento con resultado
    for i, e in launches:
        if e["run_id"] in with_result and e.get("requested_sha256"):
            last_done[e["requested_sha256"]] = i
    pending: dict[str, list[str]] = {}
    for i, e in launches:
        if (
            e["run_id"] not in with_result
            and last_done.get(e.get("requested_sha256") or "", -1) < i
        ):
            pending.setdefault(e["family"], []).append(e["run_id"])
    planned: Counter[str] = Counter()
    for at, sweep in enumerate(events):
        if sweep["event"] != "sweep" or sweep["sweep_id"] in ended:
            continue
        left = Counter(sweep["planned"])
        left.subtract(
            e["requested_sha256"]
            for i, e in launches
            if i > at and e.get("requested_sha256") in left
        )
        planned[sweep["family"]] += sum(n for n in left.values() if n > 0)
    return pending, planned


def judge(
    name: str,
    members: list[Trial],
    m_all: int,
    root: Path | None,
    papers: Sequence[str] = (),
) -> Family:
    """Calcula el listón de una familia (con M bruto) y el DSR de cada una de sus pruebas.

    M cuenta también sus papeles (`papers`, Pap-2 = b); V y N^ salen solo de sus pruebas.
    Deja `members` ordenadas de mayor a menor Sharpe; las que no lo tienen, al final.
    """
    srs = [t.result["sr"] for t in members if t.result["sr"] is not None]
    # Con ddof=1, algo mayor que la poblacional: ante la duda, el listón más alto.
    var = float(np.var(srs, ddof=1)) if len(srs) > 1 else 0.0
    m = max(len(members) + len(papers), 1)
    sr0 = selection.expected_max_sr(m, var)
    n_hat, n_hat_missing = effective_n(members, root)
    for t in members:
        r = t.result
        if r["sr"] is None:
            continue
        t.dsr = selection.dsr(r["sr"], r["t"], r["skew"], r["kurtosis"], m, var)
        t.break_n = selection.break_n(r["sr"], r["t"], r["skew"], r["kurtosis"], var)
        t.min_days = selection.min_track_record(r["sr"], r["skew"], r["kurtosis"], sr0)
    members.sort(key=lambda t: math.inf if t.result["sr"] is None else -t.result["sr"])
    return Family(
        name=name,
        trials=members,
        m_all=m_all,
        var=var,
        sr0=sr0,
        effective_n=n_hat,
        effective_n_missing=n_hat_missing,
        papers=list(papers),
    )


def effective_n(members: list[Trial], root: Path | None) -> tuple[float | None, str | None]:
    """Estima N^ con las rentabilidades guardadas de las pruebas (selection.effective_n).

    :returns: N^ y, si no se puede calcular con dos pruebas o más, por qué.
    """
    if len(members) < 2:
        return None, None
    base = root or trials.location()
    series = {
        t.key: pd.read_parquet(base / t.result["returns"])["return"]
        for t in members
        if (base / t.result["returns"]).exists()
    }
    if len(series) < len(members):  # sin las de todas, N^ saldría de otras pruebas
        return None, f"returns of {len(members) - len(series)} trials are missing"
    returns = pd.DataFrame(series)
    n_hat = selection.effective_n(returns)
    if n_hat is not None:
        return n_hat, None
    m, days = returns.shape[1], len(returns.dropna())
    if days < m * (m - 1) / 2:
        return None, f"{days} common days, fewer than M(M-1)/2 = {m * (m - 1) // 2}"
    return None, "a trial without volatility"


def data_identity(result: dict) -> tuple[str, str | None]:
    """Dice sobre qué datos salió un resultado: (clase de huella, huella).

    La del tramo leído (`data_read_sha256`) o, en los de antes de Ef-7a, la de los archivos
    enteros (`data_sha256`), que cambia con cada ingesta aunque el tramo no cambie. Las dos clases
    no se comparan entre sí.
    """
    if "data_read_sha256" in result:
        return "read", result["data_read_sha256"]
    return "files", result.get("data_sha256")


def family_warnings(
    family: Family,
    launches: dict[str, dict],
    data_seen: dict[tuple[str, str], set[tuple[str, str | None]]],
    assumptions_seen: dict[tuple[str, str], set[str | None]],
    simulator: str | None,
    rules: Rules = None,
) -> list[str]:
    """Avisa de lo que resta confianza al juicio de una familia.

    Con pocas pruebas solo avisa, con N^ al lado: bloquearlo obligaría a probar
    cinco cosas aunque solo se quisiera probar una idea. Y de las pruebas cuyo resultado que
    cuenta es de otro simulador que el de ahora o dejó límites atravesadas sin llenar (o no lo
    dice): `freeze` solo se lo exige a la candidata, pero el listón sale de todas (Cayi,
    2026-11-27, Reg-1: solo avisos; si bloquean se decide con el estudio de las límites). No en
    una familia de demostración, que no se congela.

    :param simulator: el hash del simulador de ahora.
    :param rules: las reglas de Hyperliquid de hoy y la tabla, o por qué no se leen
        (`bar_warnings`).
    """
    name, members = family.name, family.trials
    warnings = []
    if len(members) < MIN_TRIALS:
        n_hat = "" if family.effective_n is None else f" (N^ {family.effective_n:.1f})"
        warnings.append(
            f"only {len(members)} trials{n_hat}: the variance across trials is unreliable"
        )
    with_sharpe = sum(t.result["sr"] is not None for t in members)
    if len(members) >= 2 and with_sharpe < 2:
        warnings.append(
            f"{with_sharpe} trials with a Sharpe: the variance across trials is 0, so the DSR "
            "is not deflated"
        )
    short = [t for t in members if t.result["t"] < MIN_DAYS]
    if short:
        warnings.append(f"{len(short)} trials with fewer than {MIN_DAYS} days: unreliable PSR")
    # Más huellas que clases de huella: una de las clases dio dos valores.
    changed = [
        t for t in members
        if len(seen := data_seen[(name, t.key)]) > len({kind for kind, _ in seen})
    ]  # fmt: skip
    if changed:
        warnings.append(
            f"{len(changed)} trials gave results on different data (re-ingested?): the latest wins"
        )
    assumed = [t for t in members if len(assumptions_seen[(name, t.key)]) > 1]
    if assumed:
        warnings.append(
            f"{len(assumed)} trials gave results under different simulator assumptions (fees, "
            "slippage, execution bars...): the latest wins"
        )
    if name not in trials.DEMO_FAMILIES:
        warnings += bar_warnings(members, simulator, rules)
    clone = trials.clone_of(name, list(launches.values()))
    if clone:
        warnings.append(f"started with the same strategy code as family {clone!r}")
    return warnings


def bar_warnings(members: list[Trial], simulator: str | None, rules: Rules = None) -> list[str]:
    """Avisa de las pruebas que fijan el listón con un resultado que `freeze` no congelaría.

    Por el simulador (otro que el de ahora) o por las límites que una barra atravesó y quedaron
    sin llenar (`limits_skipped` mayor que 0, o sin la cifra, en los resultados de antes de ella).
    Y por sus reglas de Hyperliquid: las pruebas con unas más duras que las de
    hoy, de alguna fila de la tabla, cuentan, con este aviso; las de unas más baratas o de
    ninguna fila (`hl_rules.standing`), además, no dejan congelar hasta repetirlas
    (`freeze.family_rules`).

    :param simulator: el hash del simulador de ahora.
    :param rules: la fila que rige hoy y la tabla (`hl_rules.current` y `hl_rules.rows`); un
        texto, por qué no se pueden leer; None, no se miran.
    """
    total, too = f"of {len(members)} trials", "the bar comes from them too"
    stale = sum(t.result.get("simulator_sha256") != simulator for t in members)
    skipped = sum(bool(t.result.get("limits_skipped")) for t in members)
    untold = sum(t.result.get("limits_skipped") is None for t in members)
    warnings = []
    if stale:
        warnings.append(
            f"result of another simulator than the current one in {stale} {total}: {too}"
        )
    if skipped:
        warnings.append(
            f"crossed limits left unfilled in {skipped} {total} (limits_skipped): their figures "
            f"are not the exchange's, and {too}"
        )
    if untold:
        warnings.append(
            f"no count of crossed limits left unfilled in {untold} {total} (limits_skipped, "
            f"newer than their results): {too}"
        )
    if isinstance(rules, str):
        warnings.append(
            f"the Hyperliquid rules of the trials were not compared with today's: {rules}"
        )
    elif rules is not None:
        today, table = rules
        said = Counter(
            hl_rules.standing(trials.rules_of(t.result, t.launch), today, table) for t in members
        )
        if said[hl_rules.UNLISTED]:
            warnings.append(
                f"Hyperliquid rules of no row of hl_rules.toml in {said[hl_rules.UNLISTED]} "
                f"{total}: to freeze, run them again with today's"
            )
        if said[hl_rules.CHEAPER]:
            warnings.append(
                f"Hyperliquid rules cheaper than today's in {said[hl_rules.CHEAPER]} {total}: "
                "to freeze, run them again with today's"
            )
        if said[hl_rules.HARDER]:
            warnings.append(
                f"Hyperliquid rules harder than today's in {said[hl_rules.HARDER]} {total}: {too}"
            )
    return warnings


def render(family: Family) -> str:
    """Escribe el juicio de una familia: cabecera con el listón y una fila por prueba."""
    if family.effective_n is not None:
        n_hat = f"{family.effective_n:.1f}"
    elif family.effective_n_missing is None:
        n_hat = "—"
    else:
        n_hat = f"not computable ({family.effective_n_missing})"
    trials_text = f"{family.m} trials"
    if family.papers:
        trials_text = f"{family.m} ({len(family.trials)} trials + {len(family.papers)} papers)"
    head = [
        f"family {family.name}: M = {trials_text} (all BTC perp: {family.m_all}), N^ = {n_hat}",
        f"  Sharpe variance across trials {family.var * ANNUAL**2:.3f}, "
        f"SR0 {family.sr0 * ANNUAL:.2f} (annualized); "
        f"DSR >= {selection.DSR_THRESHOLD} to incubate",
    ]
    if family.without_result or family.planned:
        head.append(
            f"  in progress (or dead): {len(family.without_result)} launched without result, "
            f"{family.planned} planned in a sweep and not launched; freeze counts them: "
            f"M = {family.m_with_pending}"
        )
    if family.without_result:
        head.append(f"  without result: {', '.join(family.without_result)}")
    if family.papers:
        head.append(
            f"  papers: {', '.join(family.papers)} (they count in M from their launch; never in "
            "V nor N^, and never frozen)"
        )
    if family.failed:
        head.append(f"  error or aborted: {family.failed} (they do not count)")
    head += [f"  warning: {w}" for w in family.warnings]
    rows = [row(t) for t in family.trials]
    table = pd.DataFrame(rows).to_string(index=False) if rows else "  no trials with a result"
    return "\n".join([*head, table])


def row(t: Trial) -> dict:
    """Construye la fila de una prueba en la tabla de `trials`."""
    r, cfg = t.result, t.launch["config"]
    return {
        "trial": t.key[:8],
        "run_id": r["run_id"],
        "bar": cfg["data"]["bar"],
        "params": " ".join(f"{k}={v}" for k, v in sorted(cfg["strategy"]["params"].items())),
        "status": r["status"],
        "sharpe": fmt(r["sharpe"], ".2f"),
        "psr": fmt(r["psr"], ".3f"),
        "dsr": dsr_text(t.dsr),
        "pass": "yes" if t.dsr is not None and t.dsr >= selection.DSR_THRESHOLD else "no",
        "break_n": break_text(t),
        "min_days": min_days_text(t),
        "days": r["t"],
        "skew": fmt(r["skew"], ".2f"),
        "kurt": fmt(r["kurtosis"], ".1f"),
        "return": fmt(r["total_return"], ".2%"),
    }


def break_text(t: Trial) -> str:
    """La N de ruptura: "—" sin Sharpe, "∞" si ningún N la hunde."""
    if t.result["sr"] is None:
        return "—"
    return "∞" if t.break_n is None else str(t.break_n)


def min_days_text(t: Trial) -> str:
    """Los días que harían falta para pasar: "—" sin Sharpe, "never" si no supera SR0."""
    if t.result["sr"] is None:
        return "—"
    return "never" if t.min_days is None else str(math.ceil(t.min_days))


def dsr_text(dsr: float | None) -> str:
    """Escribe un DSR para enseñarlo: truncado hacia abajo a tres decimales; "—" si falta.

    Nunca redondeado (2026-11-27): junto al listón, un DSR de 0.9496 se leería "0.950 … below
    the 0.95 bar", y la cifra contradiría el veredicto. Truncado, lo que se lee nunca es más de
    lo que hay, cerca del listón o lejos de él: sale 0.950 o más solo si pasa. Vale mientras el
    listón no tenga más decimales que estos (un test lo fija). El panel hace lo mismo
    (`formatFloor` en web/src/format.ts).
    """
    if dsr is None:
        return "—"
    shown = float(f"{dsr:.{DSR_DECIMALS}f}")
    if shown > dsr:  # el redondeo subió: un paso atrás
        shown -= 10**-DSR_DECIMALS
    return f"{shown:.{DSR_DECIMALS}f}"


def fmt(value: float | None, spec: str) -> str:
    """Formatea un número; "—" si falta."""
    return "—" if value is None else format(value, spec)
