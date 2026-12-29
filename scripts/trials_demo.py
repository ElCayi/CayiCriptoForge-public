"""Escribe un registro de pruebas de ejemplo, para probar la vista de pruebas sin el real.

    uv run --frozen python scripts/trials_demo.py <dir>

`<dir>` (nuevo o vacío, fuera de todo checkout) acaba con `runs/` y `data/` enlazados a los del
worktree principal, `trials/` con 23 pruebas inventadas en cuatro familias, tres papeles en una de
ellas (sma-cross) y dos en una quinta que no tiene nada más (paper-only), su foto en la rama
`registro` de un repo de git propio y `configs/frozen/` con dos congeladas, cada una con su id
(`<id>.json`): gn-l20-r20, con su evento `freeze`, y sma-fast-5-20, sin él (una huérfana).
gn-l20-r20 es un segundo intento: lleva sellado uno anterior, sin veredicto por huecos (Inc-10).
grid-neutral se puede congelar (una prueba con el simulador viejo, que deja su aviso en la
familia, una liquidada, otra con error, y una congelada que no es la mejor); sma-cross no (dos
Sharpes que no pasan, otra ejecución y una prueba sobre un catálogo que no es el de verdad), y la
mitad de su M son papeles; paper-only, tampoco: un papel cuenta en M y nunca se congela (Pap-2 = b);
grid-long espera a un barrido en curso; sma-fast ya tiene su mejor prueba congelada. Dos pruebas
apuntan a los runs del smoke (`1a64` y `d4e2`), que se abren en los gráficos si están en `runs/`.
Lo usa `scripts/smoke.sh --trials-demo`; a mano, el panel con `--root <dir> --trials <dir>/trials`.

Se escribe con el simulador y las estrategias de ahora: si cambian, la demo vieja deja de poder
congelarse; se vuelve a generar en otro directorio. Nunca escribe en el registro común: cada
evento va a `<dir>/trials` por ruta, y se niega si `<dir>` está dentro de un checkout.
"""

import dataclasses
import hashlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from cayiforge.backtest import config, freeze, judge, selection, store, trials
from cayiforge.backtest.paper import INSTRUMENT as PAPER_INSTRUMENT

YEAR = math.sqrt(365)
DAYS = 2496  # de 2020 a finales de 2026
CONFIGS = store.REPO / "configs" / "backtest"
DEMO_COMMIT = "0" * 40  # el commit de las congeladas de la demo: ninguno, con forma de serlo
SMOKE_RUNS = (
    "20261110-141220-grid-neutral-btcusdt-1a64",
    "20261110-132913-sma-cross-btcusdt-1h-d4e2",
)


def check_target(root: Path) -> None:
    """Se niega a escribir en `root` si está dentro de un checkout o no está vacío.

    :raises SystemExit: si es así.
    """
    target = root.resolve()
    for checkout in {store.REPO.resolve(), store.main_worktree(store.REPO).resolve()}:
        if target.is_relative_to(checkout):
            raise SystemExit(f"{root} is inside {checkout}: the demo goes outside every checkout")
    if root.exists() and any(root.iterdir()):
        raise SystemExit(f"{root} is not empty: the demo goes to a new or empty directory")


class Demo:
    """El registro de ejemplo de `root`, que se va escribiendo prueba a prueba."""

    def __init__(self, root: Path) -> None:
        self.registry = root / "trials"
        self.catalog = str((root / "data" / "catalog").resolve())
        self.simulator = trials.simulator_sha256()

    def base(self, toml: str, name: str, family: str, bar: str, **data: object) -> config.RunConfig:
        """Carga una config del repo con otro nombre, familia y barra, de 2020 a nov-2026."""
        cfg = config.load(CONFIGS / toml)
        d = dataclasses.replace(cfg.data, bar=bar, start="2020-01-01", end="2026-11-01", **data)
        return dataclasses.replace(cfg, name=name, family=family, data=d)

    def launch(
        self,
        cfg: config.RunConfig,
        run_id: str,
        sweep: str | None = None,
        toy: bool = False,
        paper: dict | None = None,
    ) -> tuple[dict, str]:
        """Apunta el lanzamiento de un run, como el runner: devuelve su config y su estrategia.

        :param toy: si corrió sobre un catálogo de juguete y no sobre el de verdad.
        :param paper: la marca de un papel, si lo es (`trials.record_launch`).
        """
        req = cfg.to_dict()
        code = trials.strategy_sha256(cfg.strategy.path)
        event = {
            "event": "launch", "run_id": run_id, "family": cfg.family, "name": cfg.name,
            "requested_sha256": trials.digest(req), "config": req, "strategy_sha256": code,
            "sweep_id": sweep, "source": "configs/sweeps/demo.toml",
            "catalog_path": f"{self.catalog}-toy" if toy else self.catalog,
            "git": None, "checkout": "demo", **({"paper": paper} if paper else {}),
        }  # fmt: skip
        trials.append(event, self.registry)
        return req, code

    def paper(self, cfg: config.RunConfig, run_id: str, params: dict) -> None:
        """Apunta un papel de 30 días, como `paper start`: sobre Hyperliquid y ejecutado en 1m.

        Solo su lanzamiento: un papel nunca tiene `result`, y su carpeta (`paper/<id>/`) no la lee
        la vista de pruebas.
        """
        data = dataclasses.replace(cfg.data, instrument=PAPER_INSTRUMENT, execution_bar="1m")
        strategy = dataclasses.replace(cfg.strategy, params=params)
        cfg = dataclasses.replace(cfg, data=data, strategy=strategy)
        self.launch(cfg, run_id, paper={"days": 30, "simulator_sha256": self.simulator})

    def add(
        self,
        cfg: config.RunConfig,
        run_id: str,
        params: dict,
        moments: tuple[float, float, float, float],
        status: str = "ok",
        simulator: str | None = None,
        sweep: str | None = None,
        toy: bool = False,
    ) -> dict:
        """Apunta un run con su resultado: Sharpe anual, asimetría, curtosis y rentabilidad.

        Las rentabilidades diarias, normales con ese Sharpe y una semilla que sale del run_id.
        :param toy: si corrió sobre un catálogo de juguete y no sobre el de verdad.
        :returns: el resultado apuntado.
        """
        sharpe, skew, kurtosis, total = moments
        cfg = dataclasses.replace(cfg, strategy=dataclasses.replace(cfg.strategy, params=params))
        req, code = self.launch(cfg, run_id, sweep, toy)
        seed = int.from_bytes(hashlib.sha256(run_id.encode()).digest()[:4])
        daily = pd.Series(
            np.random.default_rng(seed).normal(sharpe / YEAR * 0.02, 0.02, DAYS),
            index=pd.date_range("2020-01-01", periods=DAYS, tz="UTC"),
        )
        sr = sharpe / YEAR
        result = {
            "event": "result", "run_id": run_id, "status": status, "error": None,
            "trial_key": trials.trial_key(cfg, code),
            "codeless_key": trials.codeless_key_now(cfg, code),
            "strategy_sha256": code,
            "resolved_sha256": trials.digest(req), "data_read_sha256": "demo",
            "assumptions_sha256": trials.digest(trials.assumptions(req)),
            "simulator_sha256": simulator or self.simulator, "sr": sr, "sharpe": sharpe,
            "t": DAYS, "skew": skew, "kurtosis": kurtosis,
            "psr": selection.psr(sr, DAYS, skew, kurtosis), "total_return": total,
            "max_drawdown": -0.2, "limits_skipped": 0, "orders_margin_rejected": 0,
            "orders_margin_canceled": 0, "stop_reason": None,
            "returns": trials.write_returns(run_id, daily, self.registry),
        }  # fmt: skip
        return trials.append(result, self.registry)


def snapshot(repo: Path, registry: Path) -> None:
    """Hace en `repo` una foto del registro `registry`: un commit en la rama `registro`.

    Como scripts/snapshot-registry.sh, pero sin comprobar nada y solo con trials.jsonl: para la
    demo y los tests, que no tienen su registro en el worktree principal. Si `repo` no es un repo
    de git, lo crea.
    """
    # Sin lo heredado: con un GIT_DIR (un hook lo exporta), movería la rama `registro` de otro
    # repo; con la config global, firmaría los commits.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args: str, data: bytes = b"") -> str:
        identity = ["-c", "user.name=demo", "-c", "user.email=demo@invalid"]
        run = subprocess.run(["git", *identity, *args], cwd=repo, input=data, env=env,
                             capture_output=True, check=True)  # fmt: skip
        return run.stdout.decode().strip()

    if not (repo / ".git").exists():
        git("init", "-q")
    log = registry / trials.LOG
    blob = git("hash-object", "-w", "--stdin", data=log.read_bytes() if log.exists() else b"")
    folder, name = freeze.SNAPSHOT_LOG.split("/")
    tree = git("mktree", data=f"100644 blob {blob}\t{name}\n".encode())
    tree = git("mktree", data=f"040000 tree {tree}\t{folder}\n".encode())
    branch = freeze.SNAPSHOTS[0]
    parent = git("for-each-ref", "--format=%(objectname)", branch)
    commit = git("commit-tree", tree, *(["-p", parent] if parent else []), "-m", "demo")
    git("update-ref", branch, commit)


def write(root: Path) -> None:
    """Escribe la demo en `root` (ver el docstring del módulo).

    :raises SystemExit: si `root` no vale (`check_target`).
    """
    check_target(root)
    root.mkdir(parents=True, exist_ok=True)
    main = store.main_worktree(store.REPO)
    (root / "data").symlink_to(main / "data", target_is_directory=True)
    demo = Demo(root)

    gn = demo.base("grid_neutral_btcusdt.toml", "grid-neutral-btcusdt", "grid-neutral", "4h")
    grid = [
        ((40, 20), (1.97, -1.3, 11.5, 2.412)),
        ((20, 20), (1.88, -1.4, 12.1, 2.105)),
        ((40, 30), (1.61, -1.1, 9.8, 1.632)),
        ((20, 30), (1.42, -1.2, 10.4, 1.318)),
        ((10, 20), (1.30, -1.6, 13.0, 1.104)),
        ((40, 10), (1.12, -2.1, 17.2, 0.884)),
        ((10, 30), (0.98, -1.0, 8.9, 0.702)),
        ((20, 10), (0.91, -2.4, 19.5, 0.611)),
        ((40, 40), (0.74, -0.8, 7.6, 0.455)),
    ]
    results = []
    for i, ((levels, days), moments) in enumerate(grid):
        run_id = SMOKE_RUNS[0] if i == 0 else f"20261112-14{i:02d}00-grid-neutral-4h-s{i + 1:02d}"
        params = {"levels": levels, "range_days": days, "stop_k": 1.0}
        # La de 40 niveles y 30 días, con un simulador viejo: hay que repetirla.
        results.append(demo.add(gn, run_id, params, moments, simulator="old" if i == 2 else None))
    frozen, head = results[1], trials.read(demo.registry).head
    for i, ((levels, days), moments) in enumerate(
        [((10, 10), (0.52, -2.8, 22.0, 0.268)), ((20, 40), (0.41, -0.7, 6.9, 0.192)),
         ((10, 40), (0.18, -0.6, 6.1, 0.041))]
    ):  # fmt: skip
        params = {"levels": levels, "range_days": days, "stop_k": 1.0}
        demo.add(gn, f"20261112-15{i:02d}00-grid-neutral-4h-s{i + 10:02d}", params, moments)
    leveraged = dataclasses.replace(gn, account=dataclasses.replace(gn.account, leverage=10.0))
    params = {"levels": 20, "range_days": 20, "stop_k": 1.0}
    demo.add(
        leveraged, "20261112-153000-grid-neutral-4h-s13", params, (-0.62, -6.5, 61.0, -1.0),
        status="liquidated",
    )  # fmt: skip
    failed = "20261112-153100-grid-neutral-4h-err"
    demo.launch(gn, failed)
    trials.append(
        {
            "event": "result",
            "run_id": failed,
            "status": "error",
            "error": "ValueError: demo",
            "phase": trials.PREPARE,
        },
        demo.registry,
    )

    sma = demo.base(
        "sma_cross_btcusdt_1h.toml", "sma-cross-btcusdt-4h", "sma-cross", "4h", execution_bar="4h"
    )
    for i, ((fast, slow), moments) in enumerate(
        [((20, 100), (0.63, 0.4, 7.1, 0.512)), ((10, 50), (0.38, 0.3, 6.4, 0.241)),
         ((40, 200), (-0.11, 0.2, 5.8, -0.122))]
    ):  # fmt: skip
        run_id = SMOKE_RUNS[1] if i == 0 else f"20261112-16{i:02d}00-sma-cross-4h-s{i + 1:02d}"
        # La de 40 y 200, sobre un catálogo de juguete: deja a la familia sin poder congelar.
        demo.add(sma, run_id, {"fast": fast, "slow": slow}, moments, toy=i == 2)
    # Tres papeles suyos: M = 6 con 3 filas. Dos, de la misma config relanzada: cada uno suma.
    for i, (fast, slow) in enumerate([(20, 100), (20, 100), (10, 50)]):
        params = {"fast": fast, "slow": slow}
        demo.paper(sma, f"20261114-09{i:02d}00-sma-cross-btcusdt-4h-p{i + 1:03d}", params)

    gl = demo.base("grid_neutral_btcusdt.toml", "grid-long-15m", "grid-long", "15m")
    for i, ((levels, days), moments, status) in enumerate(
        [((20, 10), (2.04, -1.8, 14.2, 2.880), "ok"), ((40, 10), (1.72, -1.6, 12.7, 2.012), "ok"),
         ((20, 5), (1.18, -2.2, 18.4, 1.044), "ok"), ((10, 10), (0.95, -1.3, 10.9, 0.781), "ok"),
         ((40, 15), (-0.35, -5.9, 48.0, -1.0), "liquidated")]
    ):  # fmt: skip
        params = {"levels": levels, "range_days": days, "stop_k": 2.0}
        run_id = f"20261113-14{i:02d}00-grid-long-15m-s{i + 1:02d}"
        demo.add(gl, run_id, params, moments, status=status, sweep="sw1")
    params = {"levels": 10, "range_days": 5, "stop_k": 2.0}
    running = dataclasses.replace(gl, strategy=dataclasses.replace(gl.strategy, params=params))
    demo.launch(running, "20261113-143100-grid-long-15m-s06", sweep="sw1")
    trials.append(
        {"event": "sweep", "sweep_id": "sw1", "family": "grid-long", "planned": ["p1", "p2", "p3"]},
        demo.registry,
    )

    fast = demo.base(
        "sma_cross_btcusdt_1h.toml", "sma-fast-15m", "sma-fast", "15m", execution_bar="1m"
    )
    best = demo.add(
        fast, "20261113-150000-sma-fast-15m-s01", {"fast": 5, "slow": 20}, (2.31, 0.5, 6.8, 3.120)
    )
    params = {"fast": 10, "slow": 30}
    demo.add(fast, "20261113-150100-sma-fast-15m-s02", params, (0.2, 0.3, 6.2, 0.1))

    # La última, para que las demás sigan en su orden: una familia solo con papeles, de dos barras.
    for i, bar in enumerate(["4h", "15m"]):
        alone = demo.base("grid_neutral_btcusdt.toml", f"grid-paper-{bar}", "paper-only", bar)
        params = {"levels": 20, "range_days": 20, "stop_k": 1.0}
        demo.paper(alone, f"20261114-10{i:02d}00-grid-paper-{bar}-p{i + 4:03d}", params)

    (root / "configs" / "frozen").mkdir(parents=True)
    # gn-l20-r20 con su evento `freeze`, y sma-fast-5-20 sin él: una sana y una huérfana, que la
    # vista marca con el comando de `--recover` (revisor-b del paso 0, M-A). La sana es además un
    # segundo intento (Inc-10): lleva sellado uno anterior, sin veredicto por huecos, para que
    # la vista enseñe su frase. Solo en su .json: la demo no tiene esa incubación en ninguna cadena.
    void = {
        "id": "20260510-090000-gn-l20-r20-0a1b", "name": "gn-l20-r20-old",
        "run_id": frozen["run_id"], "frozen_sha256": "0" * 64, "freeze_commit": DEMO_COMMIT,
        "frozen_at": "2026-05-10T09:00:00+00:00", "ended": "void",
        "start": "2026-05-10T12:00:00+00:00", "end": "2026-11-08T12:00:00+00:00",
        "verdict_at": "2026-11-09T08:12:44+00:00", "verdict_line_sha256": "0" * 64,
        "total_return": -0.1203, "max_drawdown": -0.2101, "status": "ok",
        "minutes": 262080, "gap_minutes": 6100, "max_gap_minutes": 5241,
        "gap_minutes_unexecuted": 5800,
        "thresholds": {"windows": 334, "total_return_p5": -0.25, "drawdown_depth_p95": 0.4,
                       "total_return_p95": 0.6},
        "reasons": ["6100 gap minutes, above the limit of 5241: no verdict, ever"],
    }  # fmt: skip
    for name, result, cfg, m, dsr, at, at_head, event in [
        ("gn-l20-r20", frozen, gn, 9, 0.997, "2026-11-12T16:05:00+00:00", head, True),
        ("sma-fast-5-20", best, fast, 2, 0.999, "2026-11-13T15:30:00+00:00",
         trials.read(demo.registry).head, False),
    ]:  # fmt: skip
        frozen_id = trials.new_id(name, pd.Timestamp(at))
        record = {
            "id": frozen_id, "name": name, "frozen_at": at, "commit": DEMO_COMMIT,
            "run_id": result["run_id"],
            "trial_key": result["trial_key"], "config": cfg.to_dict(),
            "family": {"name": cfg.family, "m": m, "in_progress": 0, "m_with_pending": m},
            "trial": {"dsr": dsr}, "warnings": [], "registry": "trials", "registry_head": at_head,
            "incubation_head": None, "previous_attempts": [void] if event else [],
            # Las reglas de su incubación, como las escribe `freeze` (con la de huecos, `gaps`).
            "incubation": freeze.incubation(cfg.to_dict()["data"], result["simulator_sha256"]),
        }  # fmt: skip
        content = json.dumps(record, indent=2).encode()
        path = root / "configs" / "frozen" / f"{frozen_id}.json"
        path.write_bytes(content)
        if event:
            freeze_event = {
                "event": "freeze", "id": frozen_id, "name": name, "run_id": result["run_id"],
                "trial_key": result["trial_key"], "file": str(path.relative_to(root)),
                "sha256": hashlib.sha256(content).hexdigest(), "stamps": {},
                "commit": DEMO_COMMIT,
                "family_stats": record["family"], "dsr": dsr,
            }  # fmt: skip
            trials.append(freeze_event, demo.registry)
    snapshot(root, demo.registry)  # sin foto, no se congela nada (freeze.not_grown)
    # Al final: con runs al lado, el registro no empezaría (trials.not_lost).
    (root / "runs").symlink_to(main / "runs", target_is_directory=True)


def main() -> None:
    """Escribe la demo en el directorio de la línea de comandos y resume cada familia."""
    if len(sys.argv) != 2:
        raise SystemExit("usage: scripts/trials_demo.py <dir>")
    root = Path(sys.argv[1])
    write(root)
    log = trials.read(root / "trials")
    for family in judge.families(log, root / "trials").values():
        print(judge.render(family).splitlines()[0])


if __name__ == "__main__":
    main()
