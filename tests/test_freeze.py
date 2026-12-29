"""Congelar la configuración elegida: qué escribe, el commit y cuándo se niega."""

import ast
import dataclasses
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import OrderEvent, OrderFilled, OrderRejected
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import Order
from nautilus_trader.persistence.catalog import ParquetDataCatalog

import trials_demo
from cayiforge import strategies
from cayiforge.backtest import __main__ as cli
from cayiforge.backtest import (
    attempts,
    band,
    chain,
    config,
    freeze,
    hl_rules,
    judge,
    margin,
    metric_help,
    runner,
    simulator,
    store,
    sweep,
    timestamp,
    trials,
)
from cayiforge.backtest.exchange_rules import tolerance_price
from cayiforge.data.bars import INTERVALS, candles_to_bars
from test_attempts import judged, sha256_of, started, windows_over
from test_backtest import INST, T0, exact, make_catalog, run_config
from test_judge import launch as launch_in
from test_judge import result as result_in
from test_margin import GRID_PATHS
from test_timestamp import LocalTsa, snapshot

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("openssl") is None, reason="sin git u openssl"
)


@pytest.fixture(scope="session")
def local_tsa(tmp_path_factory: pytest.TempPathFactory) -> LocalTsa:
    """Una TSA de prueba para toda la sesión: crear sus claves cuesta más que sellar."""
    return LocalTsa(tmp_path_factory.mktemp("tsa"))


@pytest.fixture(autouse=True)
def stamps_locally(local_tsa: LocalTsa, monkeypatch: pytest.MonkeyPatch) -> None:
    """Las dos TSA responden con la de prueba, sin red, y sus sellos se verifican con su raíz.

    `freeze` no congela sin sello. Para que falle una TSA, cada test inyecta su `post`.
    """
    monkeypatch.setattr(timestamp, "post_query", local_tsa.post)
    monkeypatch.setattr(timestamp, "ROOTS", local_tsa.roots)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Un repo de git vacío y limpio, en la rama main, donde congelar, sin la config del usuario."""
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
    path = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    # También en su config: `freeze` llama a git sin las GIT_* heredadas (`freeze.git`).
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        subprocess.run(["git", "-C", str(path), "config", key, value], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "--allow-empty", "-m", "init"],
                   check=True)  # fmt: skip
    trials_demo.snapshot(path, trials.location())  # aún vacío: el principio de cualquier registro
    return path


# Dónde empieza el tramo de `slow` en el catálogo: diez días antes que el de `rising`, que
# empieza en T0, para que las dos pruebas de la familia quepan en el mismo catálogo.
SLOW_T0 = T0 - pd.Timedelta(days=10)


def with_defaults(
    path: Path, closes: list[float], start: pd.Timestamp = T0, wiggle: float = 0.0
) -> config.RunConfig:
    """Un Hold en 1h con los supuestos del simulador por defecto, los únicos que se congelan.

    El catálogo lleva, además de las horarias, barras de 1m que van en línea recta de la apertura
    al cierre de cada hora: la ejecución por defecto es en 1m. Si `path` ya tiene un catálogo, le
    añade este tramo, que empieza en `start`: `freeze` exige que todas las pruebas de la familia
    salgan del mismo catálogo (`family_catalog`).

    :param wiggle: lo que se aparta de esa recta: `wiggle` por debajo a los 15 minutos de cada hora
        y por encima a los 45. Negativo, al revés.
    """
    catalog = make_catalog(path, closes, start=start)
    hours = np.arange(len(closes) + 1) * 60
    minutes = np.arange(1, len(closes) * 60 + 1)
    minute_closes = np.interp(minutes, hours, [closes[0], *closes])
    minute_closes += wiggle * np.interp(minutes % 60, [0, 15, 45, 60], [0, -1, 1, 0])
    opens = np.concatenate([[closes[0]], minute_closes[:-1]])
    candles = pd.DataFrame(
        {"open": opens, "high": np.maximum(opens, minute_closes),
         "low": np.minimum(opens, minute_closes), "close": minute_closes, "volume": 1000.0},
        index=pd.date_range(start, periods=len(minute_closes), freq="1min"),
    )  # fmt: skip
    ParquetDataCatalog(catalog).write_data(candles_to_bars(candles, INST, INTERVALS["1m"]))
    cfg = run_config(catalog, leverage=1, exposure=1)
    data = dataclasses.replace(cfg.data, start=f"{start:%Y-%m-%d}", execution_bar="1m")
    return dataclasses.replace(cfg, data=data, venue=config.Venue())


def costless(cfg: config.RunConfig) -> config.RunConfig:
    """La misma prueba con comisiones y slippage a 0: su versión optimista."""
    rules = dataclasses.replace(cfg.rules, taker_fee=0.0, maker_fee=0.0)
    venue = dataclasses.replace(cfg.venue, slippage_bps=0.0)
    return dataclasses.replace(cfg, rules=rules, venue=venue)


def rising(path: Path, wiggle: float = 0.0) -> config.RunConfig:
    """Cinco días de un precio que sube con ruido: su PSR pasa de 0,95.

    Su DSR también, junto con `slow` (M = 2); sola no se congela: hacen falta dos Sharpes.
    """
    noise = np.random.default_rng(3).normal(0, 20, 24 * 5)
    return with_defaults(path, list(10_000.0 + np.arange(24 * 5) * 5 + noise), wiggle=wiggle)


def slow(path: Path) -> config.RunConfig:
    """Otra prueba de la familia, que sube más despacio y con la quinta parte de exposición.

    Sobre sus propios cinco días, anteriores a los de `rising` (SLOW_T0): con el mismo `path`,
    las dos corren sobre el mismo catálogo, cada una en su tramo. Pide `end`, para no seguir por
    el de `rising`.
    """
    noise = np.random.default_rng(5).normal(0, 20, 24 * 5)
    cfg = with_defaults(path, list(10_000.0 + np.arange(24 * 5) + noise), SLOW_T0)
    return dataclasses.replace(
        cfg,
        data=dataclasses.replace(cfg.data, end=f"{SLOW_T0 + pd.Timedelta(days=6):%Y-%m-%d}"),
        strategy=dataclasses.replace(cfg.strategy, params={"exposure": 0.2}),
    )


def freeze_in(repo: Path, run_id: str, name: str, post: timestamp.Request | None = None) -> Path:
    """Congela en `repo` con el registro de los tests (el de conftest) y el catálogo de su run.

    No con el registro común ni con el catálogo de los datos de verdad. Sin `post`, sellan las dos
    TSA con la de prueba (`stamps_locally`).
    """
    launch = [e for e in trials.read().events if e["event"] == "launch" and e["run_id"] == run_id]
    catalog = launch[0]["config"]["data"]["catalog"] if launch else config.Data.catalog
    return freeze.freeze(run_id, name, repo, trials.location(), catalog, post)


def launched_demos() -> freeze.Demos:
    """Reúne lo lanzado en las familias de demostración del registro, como lo mira `freeze`."""
    return demos_of(trials.read().events)


def demos_of(events: list[dict], runs: Path | None = None, repo: Path = store.REPO) -> freeze.Demos:
    """Reúne lo lanzado en las demos de `events`, con los runs de `runs` y los commits de `repo`.

    Sin `runs`, uno vacío junto al registro de los tests: nunca runs/ de verdad.
    """
    return freeze.demo_launches(
        events, runs=runs or trials.location() / "runs", repo=repo, registry=trials.location()
    )


def git_log(repo: Path) -> list[str]:
    """Devuelve los mensajes de los commits de `repo`, del último al primero."""
    out = subprocess.run(["git", "-C", str(repo), "log", "--format=%s"], capture_output=True,
                         text=True, check=True)  # fmt: skip
    return out.stdout.splitlines()


def test_freeze_writes_the_requested_rules_and_commits(tmp_path: Path, repo: Path) -> None:
    other = runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    path = freeze_in(repo, r.run_id, "rise")

    frozen = json.loads(path.read_text())
    # Su id: la hora de congelar en UTC, su nombre y 4 hex (trials.new_id), dentro y en el archivo.
    rise = frozen["id"]
    assert re.fullmatch(r"[0-9]{8}-[0-9]{6}-rise-[0-9a-f]{4}", rise) and frozen["name"] == "rise"
    assert path == repo / "configs" / "frozen" / f"{rise}.json"
    assert rise.startswith(f"{pd.Timestamp(frozen['frozen_at']):%Y%m%d-%H%M%S}-")
    # La config pedida, no la resuelta: start como se pidió, no la primera barra.
    assert frozen["config"]["data"]["start"] == "2026-01-01"
    # Con las reglas de Hyperliquid con que se simuló: sus valores en la config (con ellos
    # simulan su banda y su incubación) y la fila entera aparte, como la apuntó su resultado.
    today = hl_rules.current()
    assert frozen["config"]["rules"] == hl_rules.values(today) and frozen["rules"] == today
    assert list(frozen).index("rules") == list(frozen).index("config") + 1
    assert r.config.data.start != "2026-01-01"
    assert frozen["run_id"] == r.run_id and frozen["family"]["m"] == 2
    assert frozen["trial"]["dsr"] >= 0.95
    shown = judge.dsr_text(frozen["trial"]["dsr"])
    assert git_log(repo)[0] == f"congela {rise}: test, DSR {shown} con M = 2"
    events = trials.read().events
    assert events[-1]["event"] == "freeze" and events[-1]["file"] == f"configs/frozen/{rise}.json"
    assert (events[-1]["id"], events[-1]["name"]) == (rise, "rise")
    assert events[-1]["sha256"] == timestamp.sha256(path.read_bytes())
    assert frozen["registry_head"] == events[-1]["prev"]  # lo que había al congelar
    assert frozen["registry"] == "trials"  # relativo al repo: va a git
    # Con el mismo nombre, dice ya que está congelado (y no que elija otro nombre).
    with pytest.raises(SystemExit, match=f"{r.run_id} is already frozen as rise"):
        freeze_in(repo, r.run_id, "rise")
    # Con otro run, el nombre está cogido: el id no se repite, y el nombre, entre las que hay,
    # tampoco.
    taken = f"configs/frozen/{rise}.json is already called rise, which freezes {r.run_id}: choose"
    with pytest.raises(SystemExit, match=re.escape(taken)):
        freeze_in(repo, other.run_id, "rise")
    # Con otro nombre tampoco: una prueba se congela una sola vez.
    once = f"already frozen as rise (configs/frozen/{rise}.json)"
    with pytest.raises(SystemExit, match=re.escape(once)):
        freeze_in(repo, r.run_id, "rise-again")
    assert len(git_log(repo)) == 2
    # Ni quitándole a mano la trial_key, que es con lo que se la reconoce: la cola se niega.
    frozen.pop("trial_key")
    path.write_text(json.dumps(frozen))
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "a mano"], check=True)
    with pytest.raises(SystemExit, match=f"{rise}.json has no trial_key"):
        freeze_in(repo, r.run_id, "rise-again")


def test_freeze_refuses_an_id_that_already_exists(repo: Path) -> None:
    # No debería pasar nunca (la hora y 4 hex al azar), pero se comprueba: como archivo, como
    # sello o como evento `freeze`.
    path = repo / freeze.FROZEN / "20261130-120000-rise-ab12.json"
    assert freeze.id_taken(path, repo, trials.read()) is None
    trials.append({"event": "freeze", "id": path.stem, "name": "rise"})
    assert freeze.id_taken(path, repo, trials.read()) == (
        "the new id 20261130-120000-rise-ab12 already exists (a freeze event in the registry), so "
        "nothing frozen: freeze again, which gives another id"
    )
    path.parent.mkdir(parents=True)
    timestamp.stamp_path(path, "sectigo").write_bytes(b"")
    assert f"({freeze.FROZEN}/{path.stem}.sectigo.tsr, a freeze event" in str(
        freeze.id_taken(path, repo, trials.read())
    )


def test_freeze_refuses_a_repeated_id_before_asking_for_stamps(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # El mismo caso, por `freeze` entero: se fuerza el id de `trials.new_id` (revisor de Fn-1,
    # m-1, P1a). Revertida a mano, su evento queda y su archivo no.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    forced = "20261130-120000-rise-ab12"
    monkeypatch.setattr(trials, "new_id", lambda name, started, suffix=None: forced)
    assert freeze_in(repo, r.run_id, "rise").stem == forced
    git(repo, "revert", "--no-edit", "HEAD")
    head, events = git(repo, "rev-parse", "HEAD"), trials.read().events

    def no_stamps(*args: object, **kwargs: object) -> None:
        raise AssertionError("stamps requested")

    monkeypatch.setattr(timestamp, "request", no_stamps)
    with pytest.raises(SystemExit) as refused:
        freeze_in(repo, r.run_id, "rise")
    assert refused.value.code == (
        f"the new id {forced} already exists (a freeze event in the registry), so nothing "
        "frozen: freeze again, which gives another id"
    )
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == ""
    assert trials.read().events == events


def test_freeze_refuses_a_dirty_tree(tmp_path: Path, repo: Path) -> None:
    r = runner.run(rising(tmp_path / "catalog"))
    (repo / "x.py").write_text("")
    with pytest.raises(SystemExit, match="the tree has changes"):
        freeze_in(repo, r.run_id, "rise")


def test_freeze_refuses_another_simulator_or_strategy(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = runner.run(rising(tmp_path / "catalog"))
    with monkeypatch.context() as m:
        m.setattr(trials, "simulator_sha256", lambda: "other")
        with pytest.raises(SystemExit, match="computed with another simulator"):
            freeze_in(repo, r.run_id, "rise")
    with monkeypatch.context() as m:
        m.setattr(trials, "strategy_sha256", lambda _: "other")
        with pytest.raises(SystemExit, match="the strategy code changed"):
            freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]


def test_freeze_refuses_a_low_dsr_an_old_result_and_a_liquidation(
    tmp_path: Path, repo: Path
) -> None:
    runner.run(slow(tmp_path / "catalog"))
    falling = with_defaults(tmp_path / "catalog", [10_000.0 - i for i in range(72)])
    with pytest.raises(SystemExit, match="below the 0.95 bar"):
        freeze_in(repo, runner.run(falling).run_id, "fall")
    cfg = rising(tmp_path / "b")
    old, new = runner.run(cfg), runner.run(cfg)  # la misma prueba, repetida
    with pytest.raises(SystemExit, match=f"{new.run_id} is a later result of the same trial"):
        freeze_in(repo, old.run_id, "rise")
    closes = [10_000.0, 9_500.0, 9_200.0, 9_100.0, 9_500.0]
    liquidated = runner.run(run_config(make_catalog(tmp_path / "c", closes), 11, exact(10)))
    with pytest.raises(SystemExit, match="ended liquidated"):
        freeze_in(repo, liquidated.run_id, "liq")
    with pytest.raises(SystemExit, match="is not in the registry"):
        freeze_in(repo, "nope", "x")
    for name in ("../../x", "Rise", "a/b", ".hidden", ""):
        with pytest.raises(SystemExit, match="a name is lowercase letters"):
            freeze_in(repo, "nope", name)
    assert git_log(repo) == ["init"]


def test_freeze_refuses_a_broken_chain(tmp_path: Path, repo: Path) -> None:
    other = runner.run(
        run_config(make_catalog(tmp_path / "a", [10_000.0 - i for i in range(72)]), 1, 1)
    )
    r = runner.run(rising(tmp_path / "b"))
    log = trials.location() / trials.LOG
    lines = log.read_text().splitlines()
    # Borrar otra prueba de la familia bajaría M: la cadena lo destapa.
    kept = [x for x in lines if json.loads(x)["run_id"] != other.run_id]
    log.write_text("\n".join(kept) + "\n")
    with pytest.raises(SystemExit, match="is not intact"):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]


def test_freeze_refuses_a_registry_that_lost_its_tail(tmp_path: Path, repo: Path) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    rise = freeze_in(repo, r.run_id, "rise").stem
    log = trials.location() / trials.LOG
    lines = log.read_text().splitlines()
    log.write_text("\n".join(lines[:2]) + "\n")  # una copia vieja: la cadena sigue intacta
    assert trials.read().problems == []
    match = f"does not reach configs/frozen/{rise}.json, frozen with it: it was truncated"
    with pytest.raises(SystemExit, match=match):
        freeze_in(repo, r.run_id, "again")
    log.unlink()  # `git clean -X` en el principal
    with pytest.raises(SystemExit, match=match):
        freeze_in(repo, r.run_id, "again")
    log.write_text("\n".join(lines) + "\n")
    # Completo, la cola pasa: solo la frena que ya está congelada.
    with pytest.raises(SystemExit, match="already frozen as rise"):
        freeze_in(repo, r.run_id, "again")


def test_before_the_first_freeze_the_snapshot_is_the_anchor(tmp_path: Path, repo: Path) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    log = trials.location() / trials.LOG
    lines = log.read_text().splitlines()
    trials_demo.snapshot(repo, trials.location())
    log.write_text("\n".join(lines[:2]) + "\n")  # sin la otra prueba: la cadena sigue intacta
    assert trials.read().problems == []
    with pytest.raises(SystemExit, match="does not start with its snapshot refs/heads/registro"):
        freeze_in(repo, r.run_id, "rise")
    log.write_text("\n".join(lines) + "\n")
    # Sin ninguna foto, tampoco: es el único ancla hasta la primera congelada.
    subprocess.run(["git", "-C", str(repo), "update-ref", "-d", freeze.SNAPSHOTS[0]], check=True)
    with pytest.raises(SystemExit, match="there is no snapshot of the registry"):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]


def test_freeze_refuses_returns_whose_launch_was_cut_after_the_snapshot(
    tmp_path: Path, repo: Path
) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    trials_demo.snapshot(repo, trials.location())
    log = trials.location() / trials.LOG
    kept = log.read_bytes()
    third = slow(tmp_path / "c")
    runner.run(
        dataclasses.replace(
            third, strategy=dataclasses.replace(third.strategy, params={"exposure": 0.5})
        )
    )
    log.write_bytes(kept)  # sin la tercera prueba: la foto no lo ve, el registro empieza por ella
    match = "has no launch in .*lost its tail"
    with pytest.raises(SystemExit, match=match):
        freeze_in(repo, r.run_id, "rise")
    checks = freeze.registry_checks(repo, trials.read(), trials.location())
    assert [c.code for c in checks if not c.passed] == ["returns"]  # lo que enseña el panel
    assert git_log(repo) == ["init"]


def test_the_snapshot_check_follows_the_branch_and_its_remote(tmp_path: Path, repo: Path) -> None:
    root = tmp_path / "trials"
    for n in range(3):
        trials.append({"event": "x", "n": n}, root)
    log = root / trials.LOG
    lines = log.read_bytes().splitlines(keepends=True)
    update_ref = ["git", "-C", str(repo), "update-ref"]
    local, remote = freeze.SNAPSHOTS
    subprocess.run([*update_ref, "-d", local], check=True)  # la vacía del fixture
    assert "no snapshot" in (freeze.not_grown(repo, root) or "")
    trials_demo.snapshot(repo, root)
    trials.append({"event": "x", "n": 3}, root)
    assert freeze.not_grown(repo, root) is None  # solo creció
    # Un clon nuevo: solo la del remoto, y también ancla.
    subprocess.run([*update_ref, remote, local], check=True)
    subprocess.run([*update_ref, "-d", local], check=True)
    log.write_bytes(b"".join(lines[:2]))
    assert f"its snapshot {remote}" in (freeze.not_grown(repo, root) or "")
    # Con las dos, tiene que salir de ambas: aquí la local es del registro de ahora, más corto.
    trials_demo.snapshot(repo, root)
    assert f"its snapshot {remote}" in (freeze.not_grown(repo, root) or "")
    log.write_bytes(b"".join(lines) + b"new\n")
    assert freeze.not_grown(repo, root) is None  # creció desde las dos
    log.write_bytes(lines[0].replace(b'"n": 0', b'"n": 9') + b"".join(lines[1:]))  # editada
    assert f"its snapshot {local}" in (freeze.not_grown(repo, root) or "")


def test_freeze_refuses_another_registry_a_lane_worktree_or_branch(
    tmp_path: Path, repo: Path
) -> None:
    r = runner.run(rising(tmp_path / "catalog"))
    with pytest.raises(SystemExit, match="freeze only judges with the common one"):
        freeze.freeze(r.run_id, "rise", repo)  # CAYIFORGE_TRIALS apunta al de los tests
    lane = tmp_path / "lane"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "lane", str(lane)],
                   check=True)  # fmt: skip
    with pytest.raises(SystemExit, match="only in the main worktree"):
        freeze_in(lane, r.run_id, "rise")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "other"], check=True)
    with pytest.raises(SystemExit, match="only on the main branch, not on 'other'"):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]


def test_freeze_refuses_a_run_repeated_from_its_config_json(tmp_path: Path, repo: Path) -> None:
    resolved = runner.run(rising(tmp_path / "catalog")).config
    saved = tmp_path / "config.json"  # como runs/<run_id>/config.json: los parámetros resueltos
    saved.write_text(json.dumps(resolved.to_dict()))
    again = sweep.run_one(saved, tmp_path / "runs")
    with pytest.raises(SystemExit, match="run it again from its TOML"):
        freeze_in(repo, again.name, "rise")
    assert git_log(repo) == ["init"]


def test_a_failed_commit_leaves_the_tree_clean(tmp_path: Path, repo: Path) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho no >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(SystemExit, match="git commit failed, nothing frozen: no"):
        freeze_in(repo, r.run_id, "rise")
    assert list((repo / freeze.FROZEN).glob("*")) == []
    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True,
                            text=True, check=True)  # fmt: skip
    assert status.stdout == "" and git_log(repo) == ["init"]
    assert [e["event"] for e in trials.read().events if e["event"] == "freeze"] == []
    hook.unlink()
    assert freeze_in(repo, r.run_id, "rise").exists()  # y se puede volver a intentar


def test_freeze_refuses_a_strategy_outside_git(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = Path(runner.__file__).parents[1] / "strategies" / "hold.py"
    code = repo / "src" / "outside_git.py"  # en el repo, pero sin seguimiento
    code.parent.mkdir()
    code.write_text(hold.read_text())
    (repo / ".git" / "info" / "exclude").write_text("src/\n")  # para que el árbol siga limpio
    # Como si estuviera en cayiforge/strategies/ de otro checkout, sin tocar el de este.
    monkeypatch.setattr(strategies, "__path__", [*strategies.__path__, str(code.parent)])
    monkeypatch.delitem(sys.modules, "cayiforge.strategies.outside_git", raising=False)
    cfg = rising(tmp_path / "catalog")
    cfg = dataclasses.replace(
        cfg,
        strategy=dataclasses.replace(cfg.strategy, path="cayiforge.strategies.outside_git:Hold"),
    )
    r = runner.run(cfg)
    with pytest.raises(SystemExit, match="is outside the repo"):
        freeze_in(repo, r.run_id, "rise")  # el código que corre es el de otro checkout
    monkeypatch.setattr(store, "REPO", repo)
    with pytest.raises(SystemExit, match="is not in git"):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]


def test_freeze_refuses_a_strategy_outside_the_strategies_package_without_importing_it(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = Path(runner.__file__).parents[1] / "strategies" / "hold.py"
    package = tmp_path / "pkgs" / "loud"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(f"open({str(tmp_path / 'imported')!r}, 'w').close()\n")
    (package / "hold.py").write_text(hold.read_text())
    monkeypatch.syspath_prepend(str(package.parent))
    cfg = rising(tmp_path / "catalog")
    loud = dataclasses.replace(cfg.strategy, path="loud.hold:Hold")
    cfg = dataclasses.replace(cfg, strategy=loud)
    r = runner.run(cfg)  # el runner sí la importa
    (tmp_path / "imported").unlink()
    monkeypatch.delitem(sys.modules, "loud")
    monkeypatch.delitem(sys.modules, "loud.hold")
    with pytest.raises(SystemExit, match="loud.hold:Hold is not in cayiforge.strategies"):
        freeze_in(repo, r.run_id, "rise")
    assert freeze.strategy_now("loud.hold:Hold").sha256 is None
    assert not (tmp_path / "imported").exists()  # ni freeze ni el panel ejecutan su __init__
    assert git_log(repo) == ["init"]


def test_freeze_refuses_other_assumptions_than_the_defaults(tmp_path: Path, repo: Path) -> None:
    runner.run(slow(tmp_path / "catalog"))
    cfg = rising(tmp_path / "catalog")
    pessimistic = runner.run(cfg)
    # La misma prueba, con comisiones y slippage a 0: sustituye a la pesimista, pero no se congela.
    optimistic = runner.run(costless(cfg))
    with pytest.raises(SystemExit, match=f"{optimistic.run_id} is a later result"):
        freeze_in(repo, pessimistic.run_id, "rise")
    with pytest.raises(SystemExit, match="venue.slippage_bps = 0.0 \\(default 1.5\\)"):
        freeze_in(repo, optimistic.run_id, "rise")
    coarse = runner.run(
        dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, execution_bar="1h"))
    )
    with pytest.raises(SystemExit, match="data.execution_bar = '1h' \\(default '1m'\\)"):
        freeze_in(repo, coarse.run_id, "rise")
    assert freeze_in(
        repo, runner.run(cfg).run_id, "rise"
    ).exists()  # repetida con los de por defecto


def test_the_bar_of_the_family_comes_from_default_assumptions(tmp_path: Path, repo: Path) -> None:
    # Au-9-c: la otra prueba, la que con la candidata fija el listón, cuenta con
    # su último resultado; con otros supuestos, no se congela.
    best, low = rising(tmp_path / "catalog"), slow(tmp_path / "catalog")
    r = runner.run(best)
    runner.run(low)

    def family_check() -> freeze.Check:
        log = trials.read()
        judged = judge.families(log)
        trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
        catalog = Path(best.data.catalog)
        checks = freeze.trial_checks(
            trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
        )
        return next(c for c in checks if c.code == "family_assumptions")

    assert family_check().passed  # todo con los de por defecto
    optimistic = runner.run(costless(low))
    refused = family_check()
    assert not refused.passed
    assert refused.text.startswith(
        f"the result that counts of 1 other trial of family test was simulated with other "
        f"assumptions than the defaults ({optimistic.run_id}: venue.slippage_bps = 0.0 (default "
        "1.5))"
    )
    assert "Run it again with the defaults, on the same days (the start as" in refused.text
    assert "only then is it the same trial, and adds nothing to N. Otherwise" in refused.text
    assert "the old result still counts, so the family stays unable to freeze" in refused.text
    with pytest.raises(SystemExit, match=re.escape(refused.text)):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]
    # Repetida con los de por defecto, el resultado que cuenta vuelve a serlo: historia mixta,
    # solo con el aviso de la familia.
    runner.run(low)
    assert family_check().passed
    (family,) = judge.families(trials.read()).values()
    assert any("under different simulator assumptions" in w for w in family.warnings)
    assert freeze_in(repo, r.run_id, "rise").exists()


def test_the_family_check_says_how_many_other_trials_set_the_bar() -> None:
    # Dos pruebas más con otros supuestos: nombra la primera y cuenta la otra como prueba, no
    # como supuesto (M-4).
    def trial(key: str, **venue: float) -> judge.Trial:
        cfg = {"venue": dataclasses.asdict(config.Venue()) | venue,
               "data": dataclasses.asdict(config.Data(instrument="", bar=""))}  # fmt: skip
        return judge.Trial(key, "f", launch={"config": cfg}, result={"run_id": f"run-{key}"})

    best = trial("a")
    others = [trial("b", slippage_bps=0.0, market_buffer_bps=0.0), trial("c", slippage_bps=0.0)]
    family = judge.Family("f", [best, *others], m_all=3, var=1e-4, sr0=0.0, effective_n=None)
    text = freeze.family_assumptions(best, family, freeze.family_changes(family))
    assert text is not None and text.startswith(
        "the result that counts of 2 other trials of family f was simulated with other "
        "assumptions than the defaults (run-b: venue.slippage_bps = 0.0 (default 1.5); "
        "venue.market_buffer_bps = 0.0 (default 50.0)), and 1 more trial, and the bar comes from "
        "them. Run them again with the defaults, on the same days"
    )
    assert "only then are they the same trials, and add nothing to N. Otherwise" in text


TODAY = hl_rules.values(hl_rules.current())


def ruled(key: str, **rules: float | str | None) -> judge.Trial:
    """Una prueba de la familia `f` cuyo resultado apuntó las reglas de hoy con esos cambios."""
    row = {"since": None, "source": None, "measured": None} | TODAY | rules
    return judge.Trial(
        key, "f", launch={"config": {}}, result={"run_id": f"run-{key}", "rules": row}
    )


def past_row(since: str, **changes: float) -> dict:
    """Una fila de la tabla de reglas de antes de la de hoy: la de hoy con esos cambios."""
    return hl_rules.current() | {"since": since} | changes


# Una tabla con tres cambios de Hyperliquid antes del de hoy: una comisión más alta, un
# apalancamiento máximo más bajo y una comisión más baja.
PAST = (
    ("2024-01-01", {"taker_fee": 0.0005}),
    ("2024-06-01", {"max_leverage": 20.0, "maintenance_margin": 0.025}),
    ("2024-09-01", {"taker_fee": 0.0004}),
)


def test_the_family_counts_with_rules_as_hard_as_todays_and_not_with_cheaper_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fam-1 = b: cuando Hyperliquid cambia una regla, las pruebas simuladas con
    # reglas iguales o más duras que las de hoy, de alguna fila de la tabla, siguen fijando el
    # listón; las más baratas, las que no se pueden comparar y las escritas a mano se repiten.
    table = [*(past_row(since, **changes) for since, changes in PAST), hl_rules.current()]
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: table)
    best = ruled("a")
    harder = [ruled("b", **PAST[0][1]), ruled("c", **PAST[1][1])]
    family = judge.Family("f", [best, *harder], m_all=3, var=1e-4, sr0=0.0, effective_n=None)
    cheaper = freeze.cheaper_rules(family)
    assert cheaper.trials == {} and cheaper.today == hl_rules.current()
    assert freeze.family_rules(best, family, cheaper) is None
    assert freeze.candidate_rules(best, cheaper) is None
    others = [
        ruled("d", **PAST[2][1]),  # la de una fila más barata
        ruled("e", taker_fee=0.0005, maker_fee=0.0001),  # mixto: sube una y baja otra
        ruled("g", size_increment="0.0001"),  # otro lote: no tiene orden
        # Más dura que la de hoy, pero de ninguna fila: un `[rules]` escrito a mano. Fam-1 no la
        # cubre: con ella, el listón saldría de una comisión inventada (revisor de la tanda B,
        # M-1, sonda P10).
        ruled("h", taker_fee=0.0045),
    ]
    family = judge.Family("f", [best, *harder, *others], m_all=7, var=1e-4, sr0=0.0,
                          effective_n=None)  # fmt: skip
    cheaper = freeze.cheaper_rules(family)
    assert list(cheaper.trials) == ["d", "e", "g", "h"]
    assert cheaper.trials["d"] == ["rules.taker_fee = 0.0004 (today 0.00045)"]
    assert cheaper.trials["h"] == ["rules.taker_fee = 0.0045 (today 0.00045)", freeze.UNLISTED]
    text = freeze.family_rules(best, family, cheaper)
    assert text is not None and text.startswith(
        "the result that counts of 4 other trials of family f was simulated with Hyperliquid "
        "rules cheaper than today's or of no row of hl_rules.toml (run-d: rules.taker_fee = "
        "0.0004 (today 0.00045)), and 3 more trials, and the bar comes from them. Run them "
        "again with today's rules, from the TOML of each (without a [rules] section) and not "
        "from runs/<run_id>/config.json, which carries the rules each ran with; on the same days"
    )
    assert "only then are they the same trials, and add nothing to N. Otherwise" in text
    assert "so the family stays unable to freeze. Then freeze again" in text
    # A la propia candidata la mira `candidate_rules`, no la de la familia.
    one = judge.Family("f", [best, others[0]], m_all=2, var=1e-4, sr0=0.0, effective_n=None)
    alone = freeze.cheaper_rules(one)
    assert freeze.family_rules(others[0], one, alone) is None
    said = freeze.family_rules(best, one, alone)
    assert said is not None and "1 other trial of family f" in said and "Run it again" in said
    # Con la tabla ya leída, no se vuelve a leer; y otras de hoy cambian quién es más barata:
    # con el taker de hoy más alto, lo son las que ayer eran iguales.
    risen = hl_rules.current() | {"since": "2026-12-01", "taker_fee": 0.0005}
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: [])
    assert list(freeze.cheaper_rules(family, [*table, risen]).trials) == [
        "a", "c", "d", "e", "g", "h"
    ]  # fmt: skip


def test_a_trial_from_before_the_rules_table_counts_with_the_rules_of_its_launch() -> None:
    # Un resultado viejo no apuntó `rules`: valen las que traía su lanzamiento, dentro de `venue`.
    def old(key: str, **venue: float) -> judge.Trial:
        cfg = {"venue": dataclasses.asdict(config.Venue()) | TODAY | venue}
        return judge.Trial(key, "f", launch={"config": cfg}, result={"run_id": f"run-{key}"})

    family = judge.Family("f", [old("a"), old("b"), old("c", taker_fee=0.0)], m_all=3, var=1e-4,
                          sr0=0.0, effective_n=None)  # fmt: skip
    assert list(freeze.cheaper_rules(family).trials) == ["c"]
    # Sin ellas en ningún sitio, no se sabe: como más baratas, lo pesimista.
    unknown = judge.Trial("u", "f", launch={"config": {}}, result={"run_id": "run-u"})
    lost = judge.Family("f", [unknown], m_all=1, var=0.0, sr0=0.0, effective_n=None)
    assert freeze.cheaper_rules(lost).trials["u"][0] == "rules.taker_fee = None (today 0.00045)"


def test_the_candidate_is_always_frozen_with_the_rules_of_today(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Cand-1 = a: también si las suyas eran más duras (Hyperliquid bajó una
    # comisión). Repetirla es la misma prueba.
    def launched(trial: judge.Trial) -> judge.Trial:
        data = {"start": "2026-01-01", "end": "2026-02-01"}
        return dataclasses.replace(trial, launch={"config": {"data": data}, "source": "x.toml"})

    table = [*(past_row(since, **changes) for since, changes in PAST), hl_rules.current()]
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: table)
    harder, cheap = launched(ruled("h", **PAST[0][1])), launched(ruled("c", **PAST[2][1]))
    hand = launched(ruled("x", taker_fee=0.0045))
    family = judge.Family("f", [harder, cheap, hand], m_all=3, var=1e-4, sr0=0.0,
                          effective_n=None)  # fmt: skip
    cheaper = freeze.cheaper_rules(family)
    said = freeze.candidate_rules(harder, cheaper)
    assert said is not None and said.startswith(
        "run-h was simulated with other Hyperliquid rules than today's: rules.taker_fee = 0.0005 "
        "(today 0.00045). Run it again with today's rules, from its TOML (without a [rules] "
        "section) and not from runs/<run_id>/config.json, which carries the rules it ran with, "
        "and freeze that run. It is the same trial, and adds nothing to N, only with the same "
        "trial_key"
    )
    assert said.endswith("N goes up and this result still counts")
    said = freeze.candidate_rules(cheap, cheaper)
    assert said is not None and "rules.taker_fee = 0.0004 (today 0.00045)" in said
    assert said.endswith(
        "this result still counts, with its cheaper rules, so its family stays unable to freeze"
    )
    said = freeze.candidate_rules(hand, cheaper)
    assert said is not None and "rules.taker_fee = 0.0045 (today 0.00045)" in said
    assert said.endswith(
        "this result still counts, with its rules of no row of hl_rules.toml, so its family "
        "stays unable to freeze"
    )


def test_harder_rules_written_by_hand_do_not_lower_the_bar(tmp_path: Path) -> None:
    # Sonda P10 del revisor de la tanda B (M-1): la mejor prueba de la familia, repetida con una
    # comisión escrita a mano diez veces la de hoy, saca un Sharpe mucho peor y, como es la misma
    # prueba, sustituye al suyo: el listón baja y el DSR de la candidata sube de 0,39 a 0,82. Con
    # Fam-1 = b sola contaba como "más dura". No es de ninguna fila: hay que repetirla.
    root = tmp_path / "registry"
    root.mkdir()
    for key, sr in {"k0": 0.08, "k1": 0.20, "k2": 0.02, "k3": 0.03, "k4": 0.01}.items():
        launch_in(root, f"r-{key}", "grid", levels=int(key[1]) + 10)
        result_in(root, f"r-{key}", key, sr)

    def judged_now() -> tuple[judge.Family, judge.Trial]:
        (family,) = judge.families(trials.read(root), root).values()
        return family, next(t for t in family.trials if t.key == "k0")

    family, candidate = judged_now()
    assert freeze.family_rules(candidate, family, freeze.cheaper_rules(family)) is None
    # El resultado apunta la fila de hoy (`since`), pero no lo es: cuenta lo que valen las
    # reglas frente a la tabla, no lo que apuntó.
    launch_in(root, "r-k1-hard", "grid", levels=11)
    result_in(root, "r-k1-hard", "k1", 0.04, taker_fee=0.0045)
    family, candidate = judged_now()
    said = freeze.family_rules(candidate, family, freeze.cheaper_rules(family))
    assert said is not None and said.startswith(
        "the result that counts of 1 other trial of family grid was simulated with Hyperliquid "
        "rules cheaper than today's or of no row of hl_rules.toml (r-k1-hard: rules.taker_fee "
        "= 0.0045 (today 0.00045); no row of hl_rules.toml)"
    )
    assert [w for w in family.warnings if "Hyperliquid" in w] == [
        "Hyperliquid rules of no row of hl_rules.toml in 1 of 5 trials: to freeze, run them "
        "again with today's"
    ]


def test_a_rules_table_that_cannot_be_read_freezes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(path: Path | None = None) -> list[dict]:
        raise ValueError("row 1: taker_fee = 0.045 is not a fraction")

    best = ruled("a")
    family = judge.Family("f", [best, ruled("b")], m_all=2, var=1e-4, sr0=0.0, effective_n=None)
    monkeypatch.setattr(hl_rules, "rows", broken)
    cheaper = freeze.cheaper_rules(family)
    why = (
        "the Hyperliquid rules of today cannot be read: row 1: taker_fee = 0.045 is not a fraction"
    )
    assert freeze.candidate_rules(best, cheaper) == why
    assert freeze.family_rules(best, family, cheaper) == why


def test_freeze_follows_the_rules_of_hyperliquid_as_they_change(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    best, low = rising(tmp_path / "catalog"), slow(tmp_path / "catalog")
    r = runner.run(best)
    runner.run(low)

    def checks(run_id: str) -> dict[str, freeze.Check]:
        return checks_of(run_id, Path(best.data.catalog))

    def warnings() -> list[str]:
        (family,) = judge.families(trials.read()).values()
        return [w for w in family.warnings if "Hyperliquid" in w]

    assert checks(r.run_id)["rules"].passed and checks(r.run_id)["family_rules"].passed
    assert warnings() == []
    # La otra prueba, repetida con una comisión más barata escrita a mano: no deja congelar.
    cheap = dataclasses.replace(low, rules=dataclasses.replace(low.rules, taker_fee=0.0))
    optimistic = runner.run(cheap)
    refused = checks(r.run_id)["family_rules"]
    assert not refused.passed and checks(r.run_id)["rules"].passed
    assert refused.text.startswith(
        "the result that counts of 1 other trial of family test was simulated with Hyperliquid "
        f"rules cheaper than today's or of no row of hl_rules.toml ({optimistic.run_id}: "
        "rules.taker_fee = 0.0 (today 0.00045); no row of hl_rules.toml)"
    )
    with pytest.raises(SystemExit, match=re.escape(refused.text)):
        freeze_in(repo, r.run_id, "rise")
    assert warnings() == [
        "Hyperliquid rules of no row of hl_rules.toml in 1 of 2 trials: to freeze, run them "
        "again with today's"
    ]
    # Ella misma tampoco se congela: no son las de hoy.
    with pytest.raises(SystemExit, match="was simulated with other Hyperliquid rules than today's"):
        freeze_in(repo, optimistic.run_id, "slow")
    # Con una más dura escrita a mano, tampoco (revisor de la tanda B, M-1): Fam-1 = b es para
    # los cambios oficiales de Hyperliquid, y con una comisión inventada el listón bajaría.
    hard = dataclasses.replace(low, rules=dataclasses.replace(low.rules, taker_fee=0.001))
    pessimistic = runner.run(hard)
    refused = checks(r.run_id)["family_rules"]
    assert not refused.passed
    assert f"({pessimistic.run_id}: rules.taker_fee = 0.001 (today 0.00045); no row" in (
        refused.text
    )
    # Si es la de una fila de antes de una bajada (Hyperliquid la bajó a la de hoy), cuenta, con
    # su aviso.
    today = hl_rules.current()
    before = today | {"since": "2024-01-01", "taker_fee": 0.001}
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: [before, today])
    assert checks(r.run_id)["family_rules"].passed
    assert warnings() == [
        "Hyperliquid rules harder than today's in 1 of 2 trials: the bar comes from them too"
    ]
    assert not checks(pessimistic.run_id)["rules"].passed  # Cand-1 = a
    # Hyperliquid sube la comisión (una fila nueva en la tabla): lo simulado con la fila
    # anterior es ahora más barato. La candidata se repite, y la familia con ella.
    risen = today | {"since": "2026-12-01", "taker_fee": 0.0006}
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: [before, today, risen])
    found = checks(r.run_id)
    assert (
        not found["rules"].passed
        and "rules.taker_fee = 0.00045 (today 0.0006)" in found["rules"].text
    )
    assert found["family_rules"].passed  # la otra, con 0.001, sigue siendo más dura
    again = runner.run(rising(tmp_path / "catalog"))  # la misma config, hoy: toma la fila nueva
    results = {e["run_id"]: e for e in trials.read().events if e["event"] == "result"}
    assert results[again.run_id]["trial_key"] == results[r.run_id]["trial_key"]  # no suma a M
    assert results[again.run_id]["rules"] == risen
    found = checks(again.run_id)
    assert found["rules"].passed and found["family_rules"].passed
    assert freeze_in(repo, again.run_id, "rise").exists()


def test_a_lower_fee_asks_only_the_candidate_to_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fam-1 = b: una bajada de comisión no bloquea la familia; la candidata sí se repite.
    best, low = rising(tmp_path / "catalog"), slow(tmp_path / "catalog")
    r = runner.run(best)
    runner.run(low)
    today = hl_rules.current()
    lower = today | {"since": "2026-12-01", "taker_fee": 0.0004}
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: [today, lower])
    found = checks_of(r.run_id, Path(best.data.catalog))
    assert not found["rules"].passed and found["family_rules"].passed
    assert found["rules"].text.endswith("N goes up and this result still counts")
    (family,) = judge.families(trials.read()).values()
    assert (
        "Hyperliquid rules harder than today's in 2 of 2 trials: the bar comes from them too"
        in (family.warnings)
    )


def test_the_trials_on_another_catalog_are_looked_up_once_per_family() -> None:
    # La vista los mira una vez por familia (`off_catalog_trials`) y no en cada fila (m3 del
    # revisor de registro-b): con ellos, cada prueba da el mismo motivo que mirándolos ella.
    def trial(key: str, catalog: str | None) -> judge.Trial:
        launch = {} if catalog is None else {"catalog_path": catalog}
        return judge.Trial(key, "f", launch, {"run_id": f"run-{key}"})

    trials_ = [trial("a", "/real"), trial("b", "/toy"), trial("c", "/toy"), trial("d", None)]
    family = judge.Family("f", trials_, m_all=4, var=0.0, sr0=0.0, effective_n=None)
    off = freeze.off_catalog_trials(family, "/real")
    assert off == {"b": ("run-b", "/toy"), "c": ("run-c", "/toy"), "d": ("run-d", None)}
    said = {t.key: freeze.family_catalog(t, family, "/real", off) or "" for t in trials_}
    assert said == {t.key: freeze.family_catalog(t, family, "/real") or "" for t in trials_}
    head = "the result that counts of {} of family f was simulated on another catalog than the "
    assert said["a"].startswith(head.format("3 other trials") + "real one (run-b: '/toy'), and 2")
    assert said["b"].startswith(head.format("2 other trials") + "real one (run-c: '/toy'), and 1")
    assert said["d"].startswith(head.format("2 other trials") + "real one (run-b: '/toy'), and 1")
    alone = judge.Family("f", [trials_[0], trial("b", "/real")], 2, 0.0, 0.0, None)
    assert freeze.off_catalog_trials(alone, "/real") == {}
    assert freeze.family_catalog(trials_[0], alone, "/real", {}) is None


def test_the_bar_of_the_family_comes_from_the_real_catalog(tmp_path: Path, repo: Path) -> None:
    # Reg-1 (Cayi, 2026-11-27, "b"): el catálogo no entra en la `trial_key`, así que relanzar
    # sobre uno de juguete la otra prueba, la que con la candidata fija el listón, sustituye su
    # resultado. `freeze` exige el de verdad a toda la familia, no solo a la candidata.
    real, toy = tmp_path / "catalog", tmp_path / "toy"
    best, low = rising(real), slow(real)
    r = runner.run(best)
    runner.run(low)
    shutil.copytree(real, toy)

    def on_toy(cfg: config.RunConfig) -> config.RunConfig:
        return dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, catalog=str(toy)))

    def failed() -> list[str]:
        return [code for code, c in checks_of(r.run_id, real).items() if not c.passed]

    assert failed() == []  # las dos, sobre el de verdad
    played = runner.run(on_toy(low))  # la misma prueba: su último resultado gana
    assert failed() == ["family_catalog"]
    refused = checks_of(r.run_id, real)["family_catalog"].text
    assert refused.startswith(
        "the result that counts of 1 other trial of family test was simulated on another "
        f"catalog than the real one ({played.run_id}: '{toy}'), and the bar comes from it. Run "
        f"it again on '{real}', on the same days (the start as requested and the end where"
    )
    # La salida, con su matiz: solo con el mismo código y, en un grid, el mismo rango resuelto.
    assert (
        "with the same strategy code and, in a grid, the same resolved range: only then is it "
        "the same trial, and adds nothing to N. Otherwise (another strategy code, a grid whose "
        "range resolves differently on the real data, an open end on a catalog that has grown) "
        "each is a new trial: N goes up and the result on the other catalog counts for good, so "
        "the family stays unable to freeze. Then freeze again"
    ) in refused
    with pytest.raises(SystemExit, match=re.escape(refused)):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]
    # Repetida sobre el de verdad tal cual, es la misma prueba: M no sube y vuelve a pasar.
    runner.run(low)
    assert failed() == [] and judge.families(trials.read())["test"].m == 2
    # Pero otra prueba sobre el de juguete (aquí, otros días) no se quita repitiendo con otros
    # días distintos: esa repetición es una prueba nueva, y la de juguete cuenta para siempre.
    other_days = dataclasses.replace(low, data=dataclasses.replace(low.data, end="2025-12-26"))
    stuck = runner.run(on_toy(other_days))
    runner.run(dataclasses.replace(low, data=dataclasses.replace(low.data, end="2025-12-25")))
    assert judge.families(trials.read())["test"].m == 4
    assert failed() == ["family_catalog"]
    assert f"({stuck.run_id}: '{toy}')" in checks_of(r.run_id, real)["family_catalog"].text
    # Hasta que se repite como la misma prueba: los mismos días, sobre el de verdad.
    runner.run(other_days)
    assert failed() == [] and judge.families(trials.read())["test"].m == 4
    assert freeze_in(repo, r.run_id, "rise").exists()


def test_freeze_warns_of_other_trials_with_another_simulator_or_no_count_of_limits(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Reg-1: el simulador y las límites sin llenar de las demás pruebas no
    # bloquean. Son avisos de la familia, que `freeze` imprime y guarda en la congelada.
    low = runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    (result,) = [
        e for e in trials.read().events if e["event"] == "result" and e["run_id"] == low.run_id
    ]
    # Otro resultado de la otra prueba, que pasa a ser el que cuenta: de un simulador anterior y
    # de antes de contar las límites.
    older = {k: v for k, v in result.items() if k not in ("v", "at", "prev", "limits_skipped")}
    trials.append(older | {"simulator_sha256": "old"})
    capsys.readouterr()
    frozen = json.loads(freeze_in(repo, r.run_id, "rise").read_text())
    warnings = [
        "result of another simulator than the current one in 1 of 2 trials: the bar comes from "
        "them too",
        "no count of crossed limits left unfilled in 1 of 2 trials (limits_skipped, newer than "
        "their results): the bar comes from them too",
    ]
    err = capsys.readouterr().err
    for warning in warnings:
        assert warning in frozen["warnings"] and f"warning: {warning}\n" in err


def test_the_catalog_check_of_the_family_counts_the_other_trials() -> None:
    # Nombra la primera y cuenta las demás; un lanzamiento que no dice su catálogo (de antes de
    # apuntarlo) tampoco pasa, como en la comprobación de la candidata. La candidata no entra:
    # la suya es `catalog`.
    def trial(key: str, catalog: str | None) -> judge.Trial:
        launch = {} if catalog is None else {"catalog_path": catalog}
        return judge.Trial(key, "f", launch=launch, result={"run_id": f"run-{key}"})

    best = trial("a", "/toy")
    others = [trial("b", "/real"), trial("c", "/toy"), trial("d", None), trial("e", "/x")]
    family = judge.Family("f", [best, *others], m_all=5, var=1e-4, sr0=0.0, effective_n=None)
    text = freeze.family_catalog(best, family, "/real")
    assert text is not None and text.startswith(
        "the result that counts of 3 other trials of family f was simulated on another catalog "
        "than the real one (run-c: '/toy'), and 2 more trials, and the bar comes from them. Run "
        "them again on '/real', on the same days"
    )
    assert "only then are they the same trials, and add nothing to N. Otherwise" in text
    family.trials = [best, others[0]]
    assert freeze.family_catalog(best, family, "/real") is None


def checks_of(
    run_id: str,
    catalog: Path,
    simulator: str | None = None,
    runs: Path | None = None,
    repo: Path = store.REPO,
) -> dict[str, freeze.Check]:
    """Devuelve las comprobaciones de `freeze` del run `run_id`, por su código.

    :param runs: y `repo`, de dónde derivar la clave sin el código de un resultado sin ella.
    """
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, run_id, trials.location(), judged)
    simulator = simulator or trials.simulator_sha256()
    demos = demos_of(log.events, runs, repo)  # como `freeze`: de todos los lanzamientos
    found = freeze.trial_checks(trial, family, judged, catalog, simulator, {}, demos=demos)
    return {c.code: c for c in found}


def test_every_refusal_that_asks_for_a_rerun_says_when_it_is_the_same_trial(
    tmp_path: Path,
) -> None:
    # R-1 (a): "the same trial, it does not add to N" era verdad solo con la
    # misma trial_key. Cada mensaje dice ahora qué fijar para que lo sea, y qué pasa si no.
    cfg = rising(tmp_path / "catalog")  # pide start y deja end abierto
    free = dataclasses.replace(cfg.rules, taker_fee=0.0)
    saved = tmp_path / "config.json"
    saved.write_text(json.dumps(dataclasses.replace(cfg, rules=free).to_dict()))
    r = sweep.run_one(saved, tmp_path / "runs").name
    (result,) = [e for e in trials.read().events if e["event"] == "result"]
    end = result["window"]["end"]
    # Se lanzó desde un .json: el `start` pedido es el de su TOML (m-5, abajo).
    start = "the start that its TOML requests, or start = '2026-01-01' if it sets none"
    same = (
        "It is the same trial, and adds nothing to N, only with the same trial_key: the same "
        f"days ({start}, and end = '{end}', where it ended), strategy "
        "code, resolved parameters and account. Otherwise it is a new trial: N goes up and "
    )
    checks = checks_of(r, tmp_path / "other", "old")
    failed = {code for code, c in checks.items() if not c.passed}
    assert failed == {"source", "catalog", "rules", "simulator", "sharpes"}
    for code in ("source", "simulator"):
        assert checks[code].text.endswith(same + "this result still counts"), code
    # Sobre otro catálogo o con reglas escritas a mano (o con otros supuestos, abajo), además, la
    # vieja deja a la familia sin poder congelar.
    assert checks["catalog"].text.endswith(
        same + "this result still counts, on its other catalog, so its family stays unable to "
        "freeze"
    )
    assert checks["rules"].text.endswith(
        same + "this result still counts, with its rules of no row of hl_rules.toml, so its "
        "family stays unable to freeze"
    )
    assert not any("does not add to N" in c.text for c in checks.values())

    def old_result(**changes: object) -> dict[str, freeze.Check]:
        """Las comprobaciones con el resultado sin unas claves, o con otras (uno más antiguo)."""
        log = trials.read()
        judged = judge.families(log)
        trial, family = freeze.candidate(log, r, trials.location(), judged)
        result = {k: v for k, v in trial.result.items() if changes.get(k, 0) is not None}
        result |= {k: v for k, v in changes.items() if v is not None}
        launch = trial.launch
        if "start" in changes:  # lo pedido, no el resultado
            data = {**launch["config"]["data"], "start": result.pop("start") or None}
            launch = {**launch, "config": {**launch["config"], "data": data}}
        old = dataclasses.replace(trial, result=result, launch=launch)
        simulator = trials.simulator_sha256()
        found = freeze.trial_checks(
            old, family, judged, tmp_path / "catalog", simulator, {}, demos=launched_demos()
        )
        return {c.code: c for c in found}

    # Los resultados de antes de una cifra piden repetir, con la misma condición.
    older = old_result(limits_skipped=None, orders_margin_rejected=None)
    for code in ("limits", "margin"):
        assert older[code].text.endswith(": run it again. " + same + "this result still counts")
    # Sin `start` en el .json, el que corrió; y un resultado sin su ventana manda al config.json.
    toml = "the start that its TOML requests, or start"
    began = result["window"]["start"]
    assert f"the same days ({toml} = '{began}' if it sets none, and end = '{end}', where" in (
        old_result(start="")["rules"].text
    )
    assert (
        f"the same days ({toml} = '2026-01-01' if it sets none, and end where it ended "
        "(runs/<run_id>/config.json))"
    ) in old_result(window=None)["rules"].text


def test_a_run_repeated_from_a_config_json_is_sent_to_the_start_of_its_toml(
    tmp_path: Path,
) -> None:
    # m-5 del revisor del paso del registro: el config.json de un run trae el `start` ya
    # resuelto (su primera barra), así que el `start` "pedido" de quien se lanza desde él no es
    # el del TOML al que el mensaje manda volver.
    cfg = rising(tmp_path / "catalog")
    cfg = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, start="2026-01-01T00:30"))
    asked = tmp_path / "asked.json"  # hace de TOML: la config tal como se pide
    asked.write_text(json.dumps(cfg.to_dict()))
    first = sweep.run_one(asked, tmp_path / "runs")
    again = sweep.run_one(first / "config.json", tmp_path / "runs").name
    launch = next(e for e in trials.read().events if e.get("run_id") == again)
    began = "2026-01-01T01:00:00+00:00"  # la primera barra: el `start` pedido no está alineado
    assert launch["source"].endswith("config.json") and launch["config"]["data"]["start"] == began
    text = checks_of(again, tmp_path / "catalog")["source"].text
    assert "as requested" not in text
    assert f"(the start that its TOML requests, or start = '{began}' if it sets none, and " in text


def test_a_rerun_is_the_same_trial_only_on_the_same_days(tmp_path: Path) -> None:
    # R-1 (a), la sonda del revisor de Au-9-c (I-1): con `end` sin fijar y el catálogo crecido,
    # repetir "con los de por defecto" es otra prueba, M sube y la familia sigue bloqueada.
    # Pidiendo los días que dice el mensaje, es la misma: M no sube y se desbloquea.
    path = tmp_path / "catalog"
    noise = np.random.default_rng(3).normal(0, 20, 24 * 6)
    closes = list(10_000.0 + np.arange(24 * 6) * 5 + noise)
    cfg = with_defaults(path, closes[: 24 * 5])
    assert (cfg.data.start, cfg.data.end) == ("2026-01-01", None)
    optimistic = runner.run(costless(cfg))
    text = checks_of(optimistic.run_id, path)["assumptions"].text
    end = optimistic.config.data.end
    assert f"(start = '2026-01-01', as requested, and end = '{end}', where it ended)" in text

    def m() -> int:
        (family,) = judge.families(trials.read()).values()
        return family.m

    assert m() == 1
    shutil.rmtree(path)
    with_defaults(path, closes)  # el catálogo crece un día
    grown = runner.run(cfg)  # "run it again with the defaults", tal cual
    assert m() == 2 and grown.config.data.end != end  # otra prueba: M sube
    blocked = checks_of(grown.run_id, path)
    assert blocked["assumptions"].passed and not blocked["family_assumptions"].passed
    assert optimistic.run_id in blocked["family_assumptions"].text  # la vieja sigue contando
    # Con los días del mensaje: la misma prueba que la optimista, que deja de contar con sus
    # supuestos.
    fixed = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, end=end))
    again = runner.run(fixed)
    results = {e["run_id"]: e for e in trials.read().events if e["event"] == "result"}
    assert results[again.run_id]["trial_key"] == results[optimistic.run_id]["trial_key"]
    assert m() == 2
    assert checks_of(grown.run_id, path)["family_assumptions"].passed


def test_the_advised_start_is_the_requested_one_because_a_grid_takes_its_range_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # m-6 del revisor del paso del registro: por qué el mensaje aconseja el `start` pedido y no
    # la primera barra que corrió. Un grid saca su rango de los días previos al `start` pedido:
    # con un hueco justo ahí, la primera barra llega 6 horas después, y pedir esa movería la
    # ventana de la que sale el rango.
    up, down = (10_000.0, 10_100.0, 10_000.0, 10_100.0), (10_100.0, 10_100.0, 10_000.0, 10_000.0)
    rows = [up if hour % 2 == 0 else down for hour in range(47)]  # cierran hasta el día 2, 23:00
    rows[24] = (10_000.0, 10_100.0, 9_500.0, 10_100.0)  # el mínimo del día previo, a la 01:00
    catalog = make_catalog(tmp_path / "catalog", [row[3] for row in rows], ohlc=rows)
    later = pd.DataFrame(
        {"open": 10_050.0, "high": 10_100.0, "low": 10_000.0, "close": 10_050.0, "volume": 1000.0},
        index=pd.date_range(T0 + pd.Timedelta(hours=53), periods=24, freq="1h"),
    )  # tras el hueco: la primera cierra el día 3 a las 06:00
    ParquetDataCatalog(catalog).write_data(candles_to_bars(later, INST, INTERVALS["1h"]))
    code = Path(runner.__file__).parents[1] / "strategies" / "grid_neutral.py"
    (tmp_path / "grid_after_a_gap.py").write_text(code.read_text())  # su hash, al lanzarla
    monkeypatch.syspath_prepend(str(tmp_path))
    cfg = run_config(catalog, 3, 1)
    params = {"levels": 5, "range_days": 1, "stop_k": 100.0}
    grid = config.Strategy("grid_after_a_gap:GridNeutral", params)
    data = dataclasses.replace(cfg.data, start="2026-01-03", end="2026-01-04")
    cfg = dataclasses.replace(cfg, strategy=grid, data=data)

    def key(run: runner.Result) -> str:
        return next(e["trial_key"] for e in trials.read().events if e.get("run_id") == run.run_id
                    and e["event"] == "result")  # fmt: skip

    first = runner.run(cfg)
    began, end = first.config.data.start, first.config.data.end
    assert began == "2026-01-03T06:00:00+00:00" and first.config.strategy.params["lower"] == 9_500.0
    text = checks_of(first.run_id, Path(catalog), "old")["simulator"].text
    assert f"(start = '2026-01-03', as requested, and end = '{end}', where it ended)" in text
    # Con los días del mensaje, la misma prueba. Con la primera barra que corrió, el grid ya no
    # arranca: le faltan las horas del hueco, las últimas de su día previo (revisor de Inc-9 e
    # Inc-7, m-1). Antes arrancaba con otro rango, sin el mínimo del día previo: otra prueba.
    advised = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, end=end))
    assert key(runner.run(advised)) == key(first)
    with pytest.raises(runner.MissingData, match="bars stop at 2026-01-02 23:00") as missing:
        runner.run(dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, start=began)))
    assert missing.value.before_start


def test_freeze_counts_the_trials_in_progress(tmp_path: Path, repo: Path) -> None:
    best = runner.run(rising(tmp_path / "catalog"))
    runner.run(slow(tmp_path / "catalog"))
    (family,) = judge.families(trials.read()).values()
    dsr = family.trials[0].dsr
    assert family.m == 2 and dsr is not None and dsr >= 0.95  # sin nada en curso, pasaría
    # Un run en marcha y dos combinaciones de un barrido sin lanzar: M = 5 y ya no pasa.
    trials.record_launch(best.config, "running")
    trials.append({"event": "sweep", "sweep_id": "s", "family": "test", "planned": ["x", "y"]})
    with pytest.raises(
        SystemExit, match=r"with M = 5 \(2 trials \+ 3 in progress\): below the 0.95"
    ):
        freeze_in(repo, best.run_id, "rise")
    assert git_log(repo) == ["init"]


def test_freeze_refuses_a_run_on_another_catalog(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    refused = f"simulated on the catalog '{tmp_path}/catalog', not on '{repo}/data/catalog'"
    with pytest.raises(SystemExit, match=re.escape(refused)):
        freeze.freeze(r.run_id, "rise", repo, trials.location())
    # El mismo texto que el de los datos de verdad, pero relativo a otro directorio de trabajo.
    monkeypatch.chdir(tmp_path)
    cfg = rising(tmp_path / "data" / "catalog")
    data = dataclasses.replace(cfg.data, catalog="data/catalog")
    r = runner.run(dataclasses.replace(cfg, data=data))
    refused = f"simulated on the catalog '{tmp_path}/data/catalog', not on '{repo}/data/catalog'"
    with pytest.raises(SystemExit, match=re.escape(refused)):
        freeze.freeze(r.run_id, "rise", repo, trials.location())
    assert git_log(repo) == ["init"]


def test_the_dsr_freeze_shows_never_contradicts_its_verdict(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Un DSR de 0.9496 se leía "DSR 0.950 with M = 2: below the 0.95 bar". Se enseña truncado.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    monkeypatch.setattr(freeze, "dsr_with_pending", lambda trial, family: 0.9496)
    refused = checks_of(r.run_id, tmp_path / "catalog")["dsr"]
    assert not refused.passed
    assert refused.text == "DSR 0.949 with M = 2: below the 0.95 bar to incubate"
    with pytest.raises(SystemExit, match=re.escape(refused.text)):
        freeze_in(repo, r.run_id, "rise")
    # Y uno que pasa por poco no se lee por encima de lo que es, tampoco en el commit.
    monkeypatch.setattr(freeze, "dsr_with_pending", lambda trial, family: 0.9996)
    passed = checks_of(r.run_id, tmp_path / "catalog")["dsr"]
    assert passed.passed and passed.text == "DSR 0.999 with M = 2 at freeze ≥ 0.95"
    rise = freeze_in(repo, r.run_id, "rise").stem
    assert git_log(repo)[0] == f"congela {rise}: test, DSR 0.999 con M = 2"


def test_freeze_needs_two_trials_with_a_sharpe(tmp_path: Path, repo: Path) -> None:
    r = runner.run(rising(tmp_path / "catalog"))
    # Sola en su familia, la varianza entre pruebas es 0 y el DSR es el PSR, sin deflactar.
    with pytest.raises(SystemExit, match="only 1 trials of family test with a Sharpe"):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]
    runner.run(slow(tmp_path / "catalog"))
    assert freeze_in(repo, r.run_id, "rise").exists()


def test_a_trial_tried_in_several_families_freezes_only_in_the_one_with_the_highest_m(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def in_family(cfg: config.RunConfig, family: str, exposure: float) -> config.RunConfig:
        strategy = dataclasses.replace(cfg.strategy, params={"exposure": exposure})
        return dataclasses.replace(cfg, family=family, strategy=strategy)

    best, low = rising(tmp_path / "catalog"), slow(tmp_path / "catalog")
    r = runner.run(best)
    runner.run(low)
    # La misma prueba, una vez, en otra familia (un TOML copiado sin cambiar la etiqueta): su M
    # empezaría de cero.
    again = runner.run(dataclasses.replace(best, family="other"))
    refused = "also tried in family 'test', with M = 2 (here 1): freeze it there"
    with pytest.raises(SystemExit, match=re.escape(refused)):
        freeze_in(repo, again.run_id, "other")
    # Con la misma M, en la de más varianza entre pruebas: aquí, una vecina de la mejor baja V.
    tie = runner.run(dataclasses.replace(best, family="tie"))
    runner.run(in_family(best, "tie", 0.9))
    refused = "also tried in family 'test', with M = 2 (here 2) and a higher variance across trials"
    with pytest.raises(SystemExit, match=re.escape(refused)):
        freeze_in(repo, tie.run_id, "tie")
    # En la suya, la de M más alta, el despiste no la bloquea.
    assert freeze_in(repo, r.run_id, "rise").exists()
    # Un clon con pruebas nuevas sí se congela, con el aviso a la vista y en el archivo.
    clone = runner.run(in_family(best, "clone", 0.9))
    runner.run(in_family(low, "clone", 0.3))
    capsys.readouterr()
    frozen = json.loads(freeze_in(repo, clone.run_id, "clone").read_text())
    warning = "started with the same strategy code as family 'test'"
    assert warning in frozen["warnings"] and f"warning: {warning}" in capsys.readouterr().err


@pytest.fixture
def any_demo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deja lanzar cualquier config en una familia de demostración.

    Qué se puede lanzar en una lo prueba test_trials.py (Pd-5); estos tests miran qué pasa después
    con sus pruebas, y usan las de juguete de este archivo.
    """
    monkeypatch.setattr(trials, "check_demo_launch", lambda *_: None)


@pytest.mark.usefixtures("any_demo")
def test_a_demo_family_is_never_frozen(tmp_path: Path, repo: Path) -> None:
    def demo(cfg: config.RunConfig) -> config.RunConfig:
        return dataclasses.replace(cfg, family="panel-demo")

    runner.run(demo(slow(tmp_path / "catalog")))
    r = runner.run(demo(rising(tmp_path / "catalog")))
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    catalog = Path(r.config.data.catalog)
    checks = freeze.trial_checks(
        trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
    )
    # Pasa todo lo demás, también el DSR: solo la frena ser de demostración.
    assert [c.code for c in checks if not c.passed] == ["demo"]
    with pytest.raises(SystemExit, match="family panel-demo is a demonstration family"):
        freeze_in(repo, r.run_id, "demo")
    assert git_log(repo) == ["init"]


@pytest.mark.usefixtures("any_demo")
def test_a_trial_of_a_demo_is_not_frozen_in_any_family(tmp_path: Path, repo: Path) -> None:
    # Pd-4 = a: copiar el TOML de una demo con otra `family` no la hace
    # congelable, tenga la copia la M que tenga. Antes, con la misma M o más, se congelaba sin
    # ningún aviso.
    low, best = slow(tmp_path / "catalog"), rising(tmp_path / "catalog")
    for cfg in (low, best):
        runner.run(dataclasses.replace(cfg, family="panel-demo"))
    refused = re.escape(
        "the same trial is also a trial of the demonstration family 'panel-demo': its parameters "
        "were chosen by looking at the data, so it is never frozen, in any family"
    )

    def m() -> tuple[int, int]:
        judged = judge.families(trials.read())
        return judged["real"].m, judged["panel-demo"].m

    again = runner.run(dataclasses.replace(best, family="real"))
    assert m() == (1, 2)  # con menos M que la demo
    with pytest.raises(SystemExit, match=refused):
        freeze_in(repo, again.run_id, "real")
    runner.run(dataclasses.replace(low, family="real"))
    assert m() == (2, 2)  # la copia exacta: la misma M y la misma varianza
    with pytest.raises(SystemExit, match=refused):
        freeze_in(repo, again.run_id, "real")
    own = dataclasses.replace(low, strategy=config.Strategy(low.strategy.path, {"exposure": 0.5}))
    mine = runner.run(dataclasses.replace(own, family="real"))
    assert m() == (3, 2)  # y con más M que la demo
    with pytest.raises(SystemExit, match=refused):
        freeze_in(repo, again.run_id, "real")
    assert git_log(repo) == ["init"]

    def failed(run_id: str) -> list[str]:
        log = trials.read()
        judged = judge.families(log)
        trial, family = freeze.candidate(log, run_id, trials.location(), judged)
        catalog = Path(trial.launch["config"]["data"]["catalog"])
        checks = freeze.trial_checks(
            trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
        )
        return [c.code for c in checks if not c.passed]

    # Es lo único que la frena, y a una prueba propia de esa familia no la frena.
    assert failed(again.run_id) == ["family"]
    assert "family" not in failed(mine.run_id)


@pytest.mark.usefixtures("any_demo")
def test_the_config_of_a_demo_is_not_frozen_after_its_strategy_is_edited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # I-1 del revisor del paso del registro: la `trial_key` lleva el hash del código, así que la
    # copia de una demo dejaba de reconocerse en cuanto alguien editaba la estrategia. Ahora la
    # reconoce la clave sin el código (M-1) y, para un lanzamiento sin resultado, la misma config
    # pedida, con el código que sea.
    hold = Path(runner.__file__).parents[1] / "strategies" / "hold.py"
    module = tmp_path / "hold_of_a_demo.py"
    module.write_text(hold.read_text())
    monkeypatch.syspath_prepend(str(tmp_path))
    catalog = tmp_path / "catalog"
    cfg = rising(catalog)
    cfg = dataclasses.replace(
        cfg, strategy=dataclasses.replace(cfg.strategy, path="hold_of_a_demo:Hold")
    )

    def launched(family: str, cfg: config.RunConfig = cfg) -> str:
        return runner.run(dataclasses.replace(cfg, family=family, name=f"in-{family}")).run_id

    def key(run_id: str) -> str:
        return next(e["trial_key"] for e in trials.read().events if e.get("run_id") == run_id
                    and e["event"] == "result")  # fmt: skip

    demo = launched("panel-demo")
    copy = launched("real")  # con el mismo código, es la misma prueba
    check = checks_of(copy, catalog)["family"]
    assert key(copy) == key(demo) and not check.passed
    assert "the same trial is also a trial of the demonstration family 'panel-demo'" in check.text
    # Alguien edita la estrategia, y un proceso nuevo relanza la copia: ya es otra `trial_key`.
    module.write_text(module.read_text() + "\nEDITED = 1\n")
    monkeypatch.delitem(sys.modules, "hold_of_a_demo")
    monkeypatch.delitem(trials.LOADED_STRATEGIES, "hold_of_a_demo")
    later = launched("later")
    check = checks_of(later, catalog)["family"]
    assert key(later) != key(demo) and not check.passed
    assert check.text == (
        "the same trial was run in the demonstration family 'panel-demo' (the same resolved "
        "parameters, days and account, whatever the strategy code was then): its parameters were "
        "chosen by looking at the data, so it is never frozen, in any family"
    )
    # Una config distinta de verdad (otro parámetro) pasa.
    half = config.Strategy(cfg.strategy.path, {"exposure": 0.5})
    other = dataclasses.replace(cfg, strategy=half)
    mine = launched("later", other)
    assert checks_of(mine, catalog)["family"].passed
    # Hasta que una demo la lanza, aunque ese lanzamiento no llegue a dar resultado: `freeze` y
    # la vista miran todos los lanzamientos del registro.
    trials.record_launch(dataclasses.replace(other, family="panel-demo"), "died-with-no-result")
    assert checks_of(mine, catalog)["family"].text == (
        "the same config was launched in the demonstration family 'panel-demo' (the same "
        "strategy, parameters, instrument, bar, start, end and account, whatever the strategy "
        "code was then): its parameters were chosen by looking at the data, so it is never "
        "frozen, in any family"
    )
    # Y quien llama se los tiene que pasar (m-4 del revisor-b del paso del registro): sin ellos
    # se miraban solo las pruebas de `judged`, que no trae ese lanzamiento, y esta pasaba.
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, mine, trials.location(), judged)
    without = (trial, family, judged, catalog, "", {})  # sin `demos`, a propósito
    with pytest.raises(TypeError, match="demos"):
        freeze.trial_checks(*without)  # pyright: ignore[reportCallIssue]


def test_a_demo_launch_that_no_longer_reads_is_compared_without_its_account(
    tmp_path: Path,
) -> None:
    # m-5 del revisor-b del paso del registro: si `config.from_dict` deja de leer el lanzamiento
    # de una demo (un campo quitado de config.py sin apuntarlo en RETIRED), su cuenta ya no es
    # como la de hoy, y la copia dejaba de reconocerse sin aviso. Se compara sin la cuenta.
    catalog = tmp_path / "catalog"
    cfg = rising(catalog)
    copy = runner.run(dataclasses.replace(cfg, family="real")).run_id
    half = dataclasses.replace(cfg, strategy=config.Strategy(cfg.strategy.path, {"exposure": 0.5}))
    mine = runner.run(dataclasses.replace(half, family="real")).run_id
    assert checks_of(copy, catalog)["family"].passed
    launch = next(e for e in trials.read().events if e.get("run_id") == copy)
    assert launch["event"] == "launch"
    old = launch["config"] | {"family": "panel-demo"}
    old["account"] = old["account"] | {"gone": 1}  # un campo que config.py ya no tiene
    with pytest.raises(TypeError, match="gone"):
        config.from_dict(old)
    kept = {k: v for k, v in launch.items() if k not in ("v", "at", "prev")}
    trials.append(kept | {"run_id": "an-old-demo", "family": "panel-demo", "config": old})
    check = checks_of(copy, catalog)["family"]
    assert not check.passed
    assert check.text == (
        "the same config was launched in the demonstration family 'panel-demo' (the same "
        "strategy, parameters, instrument, bar, start and end; that launch no longer reads as a "
        "config, so its account is not compared, whatever the strategy code was then): its "
        "parameters were chosen by looking at the data, so it is never frozen, in any family"
    )
    # Una config distinta de verdad (otro parámetro) sigue pasando.
    assert checks_of(mine, catalog)["family"].passed


# Por qué vía reconoce `elsewhere` la copia de una demo, por el principio de su mensaje.
WAYS = {
    "the same trial is also a trial of the demonstration family": "trial_key",
    "the same trial was run in the demonstration family": "codeless_key",
    "the same config was launched in the demonstration family": "config",
}


def without_the_key(cfg: object, strategy_hash: str | None) -> str:
    """Hace de `trials.codeless_key_now` como antes de la clave sin el código: no la da."""
    raise ValueError("recorded before the key")


def saved_as_of_then(run: runner.Result, module: Path, root: Path) -> tuple[Path, Path]:
    """Guarda el run `run` y commitea `module` (su estrategia) en un repo, como antes de la clave.

    En `root`: un repo con `src/<módulo>.py` en un commit, y `runs/<run_id>/` con su
    config.json y un run.json que apunta ese commit, limpio.

    :returns: el directorio de los runs y el repo.
    """
    repo, runs = root / "repo", root / "runs"
    (repo / "src").mkdir(parents=True)
    shutil.copy(module, repo / "src" / module.name)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "then"], check=True)  # fmt: skip
    commit = store.git("rev-parse", "HEAD", repo=repo)
    (runs / run.run_id).mkdir(parents=True)
    (runs / run.run_id / "config.json").write_text(json.dumps(run.config.to_dict()))
    (runs / run.run_id / "run.json").write_text(
        json.dumps({"run_id": run.run_id, "git": {"commit": commit, "dirty": False}})
    )
    return runs, repo


@pytest.mark.parametrize("demo", ["with its key", "recorded before it"])
@pytest.mark.usefixtures("any_demo")
def test_the_key_without_the_code_on_the_table_of_m1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, demo: str
) -> None:
    # La tabla de M-1 del revisor-b del paso del registro, medida con el grid de verdad (una
    # copia de su módulo, para poder editarlo) en un catálogo de juguete: qué copias de una demo
    # en otra familia reconoce cada vía, con el mismo código y con la estrategia editada. Antes,
    # con la estrategia editada, pasaban las de `budget`, `leverage` y `start`, y sin `stop_k`
    # pasaba siempre. Con la clave sin el código y sus valores por defecto,
    # ninguna; y con una demo apuntada antes de la clave, como las del registro, tampoco: se
    # deriva de su run y del código de entonces (Dk = c).
    grid = Path(strategies.__file__).parent / "grid_neutral.py"
    # Un módulo por caso: el del otro sigue importado, y con el mismo nombre no se recargaría.
    name = "grid_of_a_demo" if demo == "with its key" else "grid_of_an_old_demo"
    module = tmp_path / f"{name}.py"
    module.write_text(grid.read_text())
    monkeypatch.syspath_prepend(str(tmp_path))
    closes = list(10_000.0 + 300.0 * np.sin(np.arange(24 * 5) * 2 * np.pi / 24))
    catalog = make_catalog(tmp_path / "catalog", closes)
    base = run_config(catalog, 3, 1)  # 10 000 USDC a 3x
    params: dict[str, float] = {"levels": 5, "range_days": 2, "stop_k": 1.0}

    def launched(family: str, start: str = "2026-01-04", **changes: float | None) -> str:
        asked = {k: v for k, v in (params | changes).items() if v is not None}
        cfg = dataclasses.replace(
            base, name=family, family=family,
            data=dataclasses.replace(base.data, start=start, end="2026-01-05"),
            strategy=config.Strategy(f"{name}:GridNeutral", asked),
        )  # fmt: skip
        return runner.run(cfg).run_id

    copies: dict[str, dict] = {
        "exact": {},
        "start in another notation": {"start": "2026-01-04T00:00:00+00:00"},
        "budget equal to the capital": {"budget": 10_000.0},
        "the account leverage in params": {"leverage": 3.0},
        "start 30 min earlier, in the same first bar": {"start": "2026-01-03T23:30:00Z"},
        "without stop_k (its default)": {"stop_k": None},
    }

    runs: Path | None = None
    repo = store.REPO

    def ways(prefix: str) -> dict[str, str]:
        found = {}
        for i, (copy, changes) in enumerate(copies.items()):
            run_id = launched(f"{prefix}-{i}", **changes)
            check = checks_of(run_id, Path(catalog), runs=runs, repo=repo)["family"]
            found[copy] = (
                "passes"
                if check.passed
                else next(way for start, way in WAYS.items() if check.text.startswith(start))
            )
        return found

    if demo == "with its key":
        launched("panel-demo")
    else:
        with monkeypatch.context() as m:
            m.setattr(trials, "codeless_key_now", without_the_key)
            asked = dataclasses.replace(
                base, name="panel-demo", family="panel-demo",
                data=dataclasses.replace(base.data, start="2026-01-04", end="2026-01-05"),
                strategy=config.Strategy(f"{name}:GridNeutral", params),
            )  # fmt: skip
            old = runner.run(asked)
        (result,) = [e for e in trials.read().events if e.get("run_id") == old.run_id
                     and e["event"] == "result"]  # fmt: skip
        assert result["codeless_key"] is None
        runs, repo = saved_as_of_then(old, module, tmp_path / "then")
        assert demos_of(trials.read().events, runs, repo).derived == {
            old.run_id: trials.codeless_key_now(old.config, result["strategy_sha256"])
        }  # la derivada es la que apuntaría hoy un run con el mismo código
    same = ways("same")
    module.write_text(module.read_text() + "\nEDITED = 1\n")
    monkeypatch.delitem(sys.modules, name)
    monkeypatch.delitem(trials.LOADED_STRATEGIES, name)
    edited = ways("edited")
    assert {c: (same[c], edited[c]) for c in copies} == {
        "exact": ("trial_key", "codeless_key"),
        "start in another notation": ("trial_key", "codeless_key"),
        "budget equal to the capital": ("trial_key", "codeless_key"),
        "the account leverage in params": ("trial_key", "codeless_key"),
        "start 30 min earlier, in the same first bar": ("trial_key", "codeless_key"),
        # Pasaba hasta Dk = a: los parámetros resueltos no traen los valores
        # por defecto de la clase de config que el grid no resuelve, y la clave ya los lleva.
        "without stop_k (its default)": ("codeless_key", "codeless_key"),
    }


def test_a_result_without_the_key_without_the_code_is_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Apuntado antes de la clave sin el código, y sin poder derivarla (su run no está guardado):
    # si una demo lanzó su misma estrategia, no se puede saber si copia una escrita de otra
    # forma, así que se repite (es la misma prueba si sale la misma `trial_key`). Si ninguna la
    # lanzó, no puede ser copia de ninguna: las de sma-cross del registro (revisor de la ronda
    # del sello, M-1).
    with monkeypatch.context() as m:
        m.setattr(trials, "codeless_key_now", without_the_key)
        r = runner.run(rising(tmp_path / "catalog"))
    log = trials.read()
    judged = judge.families(log)
    old, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    assert old.result["codeless_key"] is None
    assert freeze.elsewhere(judged, old, family, launched_demos()) is None

    def demo_of(strategy: str, result: bool = False) -> freeze.Demos:
        """Lo que reúne `demo_launches` de un lanzamiento de `strategy` en una demo.

        Con otros parámetros: la config pedida no es la de la candidata. Con `result`, también
        un resultado suyo sin la clave, cuyo run no está guardado, con sus rentabilidades (sin
        ellas se negaría por eso, Dk-3).
        """
        asked = {**old.launch["config"], "strategy": {"path": strategy, "params": {"x": 1}}}
        launch = {"event": "launch", "run_id": "d", "family": "panel-demo", "config": asked}
        ok = {"event": "result", "run_id": "d", "status": "ok", "trial_key": "k",
              "returns": "returns/d.parquet"}  # fmt: skip
        if result:  # sin lanzamiento en el registro: antes de otro run, `orphan_returns` pararía
            daily = pd.Series([0.01], index=pd.DatetimeIndex(["2020-01-01"], tz="UTC"))
            daily.rename("return").rename_axis("date").to_frame().to_parquet(
                trials.location() / "returns" / "d.parquet"
            )
        return demos_of([*log.events, launch, *([ok] if result else [])])

    path = old.launch["config"]["strategy"]["path"]
    assert freeze.elsewhere(judged, old, family, demo_of("elsewhere:Other")) is None
    refused = freeze.elsewhere(judged, old, family, demo_of(path))
    assert refused is not None and refused.startswith(
        f"the result of {r.run_id} has no key without the strategy code (it was recorded before "
        f"it) and it cannot be derived (its run is not in {trials.location() / 'runs'}), and the "
        "demonstration family 'panel-demo' launched its strategy, so a copy of one of its trials "
        "written another way could not be recognised: run it again."
    )
    # Y al revés: una demo de su estrategia sin la clave ni forma de derivarla. Su copia escrita
    # de otra forma no se reconocería, así que se niega, también con la clave en la candidata.
    fresh = runner.run(rising(tmp_path / "catalog"))
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, fresh.run_id, trials.location(), judged)
    assert trial.result["codeless_key"] is not None
    assert freeze.elsewhere(judged, trial, family, demo_of("elsewhere:Other", True)) is None
    assert freeze.elsewhere(judged, trial, family, demo_of(path, True)) == (
        "the result of d in the demonstration family 'panel-demo' has no key without the "
        f"strategy code and it cannot be derived (its run is not in {trials.location() / 'runs'}), "
        "and it ran this strategy, so a copy of it written another way could not be recognised: "
        "launch that demo again (its config is in configs/demo/) and freeze again"
    )


@pytest.mark.usefixtures("any_demo")
def test_a_config_that_simulates_the_same_as_a_demo_is_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dk-2 = 2: las tres vías de antes miran lo pedido. Una config escrita de
    # otra forma (otra `trial_key`, otra clave sin el código y otro `tried`) que simula
    # exactamente lo mismo que la demo se reconoce por sus rentabilidades: un stop que nunca
    # salta, o el rango que la demo resolvió, fijo, con otro `range_days`, que el grid ya no mira
    # (lo que el revisor del paso 0 dejó en "Lo que no cubre", M-4).
    # El grid de verdad, en una copia: el suyo ya está importado, y sin su hash no da resultado.
    grid = Path(strategies.__file__).parent / "grid_neutral.py"
    (tmp_path / "grid_of_a_copied_demo.py").write_text(grid.read_text())
    monkeypatch.syspath_prepend(str(tmp_path))
    closes = list(10_000.0 + 300.0 * np.sin(np.arange(24 * 5) * 2 * np.pi / 24))
    catalog = make_catalog(tmp_path / "catalog", closes)
    base = run_config(catalog, 3, 1)

    def launched(family: str, **changes: float) -> runner.Result:
        cfg = dataclasses.replace(
            base, name=family, family=family,
            data=dataclasses.replace(base.data, start="2026-01-04", end="2026-01-05"),
            strategy=config.Strategy(
                "grid_of_a_copied_demo:GridNeutral",
                {"levels": 5, "range_days": 2, "stop_k": 1.0} | changes,
            ),
        )  # fmt: skip
        return runner.run(cfg)

    def result(run_id: str) -> dict:
        return next(e for e in trials.read().events if e.get("run_id") == run_id
                    and e["event"] == "result")  # fmt: skip

    def launch(run_id: str) -> dict:
        return next(e for e in trials.read().events if e.get("run_id") == run_id)

    demo = launched("panel-demo")
    resolved = demo.config.strategy.params
    copies = {
        "a stop that never triggers": {"stop_k": 50.0},
        "its range, fixed, and another range_days": {
            "lower": resolved["lower"], "upper": resolved["upper"], "range_days": 7
        },
    }  # fmt: skip
    a = result(demo.run_id)
    mine = pd.read_parquet(trials.location() / a["returns"])["return"]
    assert a["status"] == "ok" and mine.ne(0).any()  # operó
    for i, changes in enumerate(copies.values()):
        copy = launched(f"real-{i}", **changes).run_id
        b = result(copy)
        assert b["status"] == "ok"
        assert a["trial_key"] != b["trial_key"] and a["codeless_key"] != b["codeless_key"]
        assert trials.tried(launch(demo.run_id)["config"]) != trials.tried(launch(copy)["config"])
        assert mine.equals(pd.read_parquet(trials.location() / b["returns"])["return"])
        check = checks_of(copy, Path(catalog))["family"]
        assert not check.passed
        assert check.text == (
            f"the result of {copy} has the same daily returns as {demo.run_id} in the "
            "demonstration family 'panel-demo' (the same days and the same values, to the last "
            "bit: whatever its config says, it simulates the same): its parameters were chosen "
            "by looking at the data, so it is never frozen, in any family"
        )


@pytest.mark.usefixtures("any_demo")
def test_without_the_returns_that_the_judgement_reads_it_is_not_frozen(
    tmp_path: Path, repo: Path
) -> None:
    # Dk-3 (revisor de Dk-2, M-1): borrando el parquet de la candidata
    # o el de una demo, la copia de una demo por sus rentabilidades se congelaba.
    root = trials.location() / "returns"
    r = runner.run(rising(tmp_path / "catalog"))
    low = slow(tmp_path / "catalog")
    first = runner.run(low)
    runner.run(low)  # la misma prueba: sustituye a `first`

    def failed() -> list[str]:
        checks = freeze.registry_checks(repo, trials.read(), trials.location())
        return [c.code for c in checks if not c.passed]

    def aside(run_id: str) -> Path:
        """Aparta el parquet de `run_id` y devuelve dónde quedó."""
        return (root / f"{run_id}.parquet").rename(tmp_path / f"{run_id}.parquet")

    # El de un resultado ya sustituido fuera de las demos no lo lee nadie: no bloquea.
    aside(first.run_id)
    assert failed() == []
    # El de la última de una prueba, sí: se restaura de la foto o se repite.
    kept = aside(r.run_id)
    assert failed() == ["returns_kept"]
    with pytest.raises(SystemExit, match=re.escape(f"{root / r.run_id}.parquet is missing")):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]
    kept.rename(root / f"{r.run_id}.parquet")
    # Y el de cualquier resultado de una demo, también uno sustituido: la vía los compara todos.
    half = dataclasses.replace(low, family="panel-demo", strategy=config.Strategy(
        low.strategy.path, {"exposure": 0.5}))  # fmt: skip
    old_demo = runner.run(half)
    runner.run(half)
    assert failed() == []
    kept = aside(old_demo.run_id)
    assert failed() == ["returns_kept"]
    # Si aun así falta (la vista lo enseña, pero juzga cada prueba), la vía se niega, para toda
    # candidata: la serie no sabe de estrategias.
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    assert freeze.elsewhere(judged, trial, family, launched_demos()) == (
        f"the returns of {old_demo.run_id} in the demonstration family 'panel-demo' are missing "
        f"or cannot be read ({root / old_demo.run_id}.parquet is not there), so a copy of it by "
        "its daily returns could not be recognised: restore them from the last "
        'snapshot (docs/backtest.md, "Restaurar desde la foto") or ask Cayi'
    )
    kept.rename(root / f"{old_demo.run_id}.parquet")
    assert freeze.elsewhere(judged, trial, family, launched_demos()) is None
    aside(r.run_id)
    refused = freeze.elsewhere(judged, trial, family, launched_demos())
    assert refused is not None and refused.startswith(
        f"the returns of {r.run_id} are missing or cannot be read ({root / r.run_id}.parquet is "
        "not there), so they cannot be compared with those of the demonstration families"
    )


@pytest.mark.parametrize(
    "shape",
    ["without a time zone", "dates in a column", "no return column", "empty file", "not parquet"],
)
def test_returns_in_another_shape_are_not_read(tmp_path: Path, shape: str) -> None:
    # m-2 del revisor de Dk-2: sin zona, la misma hora de pared daba la huella de UTC; con las
    # fechas en una columna, dos series de fechas distintas coincidían; lo demás era una traza en
    # `freeze` y un 500 en la vista. Ahora no se lee, y cuenta como que falta (Dk-3).
    days = pd.date_range("2024-11-01", periods=3, freq="1D", tz="UTC")
    daily = pd.Series([0.01, -0.02, 0.0], index=days).rename("return").rename_axis("date")
    path = tmp_path / "returns" / "x.parquet"
    path.parent.mkdir()
    daily.to_frame().to_parquet(path)
    result = {"run_id": "x", "returns": "returns/x.parquet"}
    assert freeze.returns_print(tmp_path, result) is not None  # la forma de `write_returns`
    if shape == "without a time zone":
        daily.tz_localize(None).to_frame().to_parquet(path)
    elif shape == "dates in a column":
        daily.to_frame().reset_index().to_parquet(path)
    elif shape == "no return column":
        daily.rename("r").to_frame().to_parquet(path)
    else:
        path.write_bytes(b"" if shape == "empty file" else b"not parquet")
    with pytest.raises(ValueError, match=re.escape(str(path))):
        freeze.returns_print(tmp_path, result)


def test_only_the_same_days_and_values_without_zeros_are_a_copy(tmp_path: Path) -> None:
    # Los dos cuidados de Dk-2: una serie todo ceros no es coincidencia (i), y solo la igualdad
    # exacta lo es (ii): un bit de menos en un valor, un día de más o de menos con operaciones,
    # o las mismas cifras en otras fechas, no. Los días a cero de las puntas no cuentan
    # (Dk-4 = b; revisor de Dk-2, M-2): la demo en una ventana más larga, sin
    # operar en lo añadido, es la misma serie.
    r = runner.run(rising(tmp_path / "catalog"))
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    mine = trials.location() / trial.result["returns"]
    daily = pd.read_parquet(mine)["return"]
    assert daily.ne(0).all() and len(daily) > 2

    def save(series: pd.Series, path: Path) -> None:
        """Guarda `series` como `trials.write_returns`, que no escribe desde un test."""
        series.rename("return").rename_axis("date").to_frame().to_parquet(path)

    def demo(series: pd.Series, config: dict | None = None) -> freeze.Demos:
        """Lo que reúne `demo_launches` de una demo con otra config y la serie `series`.

        Con su clave sin el código, para que no cuente como demo sin ella (`Demos.blind`).
        """
        asked = config or {
            **trial.launch["config"],
            "strategy": {"path": trial.launch["config"]["strategy"]["path"],
                         "params": {"exposure": 0.7}},
        }  # fmt: skip
        launch = {"event": "launch", "run_id": "d", "family": "panel-demo", "config": asked}
        ok = {"event": "result", "run_id": "d", "status": "ok", "trial_key": "k",
              "codeless_key": "c", "returns": "returns/d.parquet"}  # fmt: skip
        save(series, trials.location() / "returns" / "d.parquet")
        return demos_of([*log.events, launch, ok])

    copied = (
        f"the result of {r.run_id} has the same daily returns as d in the demonstration family "
        "'panel-demo'"
    )
    found = freeze.elsewhere(judged, trial, family, demo(daily))
    assert found is not None and found.startswith(copied)
    # m-5: con dos resultados de la demo con la misma serie, nombra el más reciente.
    events = list(log.events)
    for run in ("20261101-000000-panel-demo-b", "20261201-000000-panel-demo-a"):
        save(daily, trials.location() / "returns" / f"{run}.parquet")
        events += [
            {"event": "launch", "run_id": run, "family": "panel-demo",
             "config": trial.launch["config"] | {"strategy": {"path": "x:Y", "params": {}}}},
            {"event": "result", "run_id": run, "status": "ok", "trial_key": run,
             "codeless_key": run, "returns": f"returns/{run}.parquet"},
        ]  # fmt: skip
    found = freeze.elsewhere(judged, trial, family, demos_of(events))
    assert found is not None and "as 20261201-000000-panel-demo-a in" in found
    for run in ("20261101-000000-panel-demo-b", "20261201-000000-panel-demo-a"):
        (trials.location() / "returns" / f"{run}.parquet").unlink()
    last_bit = daily.copy()
    last_bit.iloc[-1] = np.nextafter(last_bit.iloc[-1], np.inf)
    day = pd.Timedelta(days=1)

    def around(series: pd.Series, before: list[float], after: list[float]) -> pd.Series:
        """Pone `before` en los días antes de `series` y `after` en los de después."""
        start, end = series.index[0], series.index[-1]
        return pd.concat([
            pd.Series(before, index=[start - day * (len(before) - i) for i in range(len(before))]),
            series,
            pd.Series(after, index=[end + day * (i + 1) for i in range(len(after))]),
        ])  # fmt: skip

    shifted = daily.set_axis(daily.index + day)  # m-1: las mismas cifras, un día después
    for other in (last_bit, around(daily, [], [0.01]), daily.iloc[:-1], daily.iloc[1:], shifted):
        assert freeze.elsewhere(judged, trial, family, demo(other)) is None
    # M-2: `end` un día después, con un cero de más, o `start` antes sin operar: la misma.
    for other in (around(daily, [], [0.0]), around(daily, [0.0, 0.0], [0.0, np.nan])):
        found = freeze.elsewhere(judged, trial, family, demo(other))
        assert found is not None and found.startswith(copied)
    # El 0 con signo y el NaN son el mismo número, escritos como se escriban.
    signed = daily.copy()
    signed.iloc[1:3] = [0.0, np.nan]
    save(signed, mine)
    negative = signed.copy()
    negative.iloc[1] = -0.0
    assert freeze.elsewhere(judged, trial, family, demo(negative)) is not None
    # m-4: un NaN no es una operación, así que ceros y NaN tampoco tienen huella.
    save(pd.Series([0.0, np.nan, 0.0], index=daily.index[:3]), mine)
    assert freeze.returns_print(trials.location(), trial.result) is None
    # Todo ceros, en las dos: no es coincidencia, ni con las mismas fechas.
    zeros = pd.Series(0.0, index=daily.index)
    save(zeros, mine)
    assert freeze.returns_print(trials.location(), trial.result) is None
    assert freeze.elsewhere(judged, trial, family, demo(zeros)) is None
    # Y nunca aprueba: con la misma config pedida que la demo, se niega por esa vía igual.
    same = freeze.elsewhere(judged, trial, family, demo(zeros, trial.launch["config"]))
    assert same is not None and same.startswith("the same config was launched")


def test_the_checks_list_every_reason_not_to_freeze(tmp_path: Path) -> None:
    cfg = rising(tmp_path / "catalog")
    coarse = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, execution_bar="1h"))
    r = runner.run(coarse)
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    catalog = Path(cfg.data.catalog)
    # Sola en su familia y con otros supuestos: dos motivos, y freeze diría solo el primero.
    checks = freeze.trial_checks(
        trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
    )
    failed = [c.code for c in checks if not c.passed]
    assert failed == ["assumptions", "sharpes"]
    assert [c.code for c in checks][:3] == ["demo", "status", "source"]
    other = freeze.trial_checks(
        trial, family, judged, tmp_path / "other", "old", {}, demos=launched_demos()
    )
    assert [c.code for c in other if not c.passed] == [
        "catalog", "assumptions", "simulator", "sharpes"
    ]  # fmt: skip
    passed = next(c for c in checks if c.code == "dsr")
    assert (
        passed.passed and passed.text.startswith("DSR ") and "with M = 1 at freeze" in passed.text
    )
    assert [c.code for c in freeze.registry_checks(tmp_path, log, trials.location())] == [
        "chain", "snapshot", "tail", "returns", "returns_kept"
    ]  # fmt: skip


@pytest.mark.parametrize(
    "skipped, reason",
    [
        (0, None),
        (2, "left 2 crossed limit orders unfilled (limits_skipped): the simulator should fill"),
        (None, "does not say how many"),
    ],
)
def test_freeze_refuses_skipped_limits_or_a_result_without_the_count(
    tmp_path: Path, skipped: int | None, reason: str | None
) -> None:
    r = runner.run(rising(tmp_path / "catalog"))
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    assert trial.result["limits_skipped"] == 0  # el runner lo apunta en el registro
    result = {k: v for k, v in trial.result.items() if k != "limits_skipped"}
    if skipped is not None:
        result["limits_skipped"] = skipped
    trial = dataclasses.replace(trial, result=result)
    catalog = Path(r.config.data.catalog)
    checks = freeze.trial_checks(
        trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
    )
    (limits,) = [c for c in checks if c.code == "limits"]
    assert limits.passed == (reason is None)
    assert reason is None or reason in limits.text


@pytest.mark.parametrize(
    "reason, refused",
    [
        (None, None),  # no se paró
        ("out of range", None),  # el stop de un grid que sale de su rango: su regla
        ("order rejected: x", "stopped trading before the end of its data (order rejected: x): a"),
        ("order denied: Insufficient margin to place order.", "a problem, not its own rule"),
        ("close not filled", "stopped trading before the end of its data (close not filled)"),
        ("something new", "a problem, not its own rule"),  # uno sin clasificar también bloquea
        ("ABSENT", "does not say whether its strategy stopped (stop_reason, newer than the"),
    ],
)
def test_freeze_refuses_a_run_whose_strategy_stopped_for_a_problem(
    tmp_path: Path, reason: str | None, refused: str | None
) -> None:
    # (b) de "Lo que no cubre": un run cuya estrategia se paró por un rechazo o una denegación que
    # no es de margen, o la SmaCross por `close not filled`, quedaba `ok` y congelable. El motivo
    # lo apunta ahora cada resultado, y solo pasa el que es la regla de la estrategia.
    r = runner.run(rising(tmp_path / "catalog"))
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    assert trial.result["stop_reason"] is None  # el runner lo apunta: esta Hold no se paró
    result = {k: v for k, v in trial.result.items() if k != "stop_reason"}
    if reason != "ABSENT":
        result["stop_reason"] = reason
    trial = dataclasses.replace(trial, result=result)
    catalog = Path(r.config.data.catalog)
    checks = freeze.trial_checks(
        trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
    )
    (stopped,) = [c for c in checks if c.code == "stopped"]
    assert stopped.passed == (refused is None)
    assert refused is None or refused in stopped.text
    if reason == "ABSENT":  # hay que repetirlo, y dice cuándo es la misma prueba
        assert "run it again. It is the same trial, and adds nothing to N, only" in stopped.text


def test_a_grid_that_stops_by_its_own_rule_records_it_and_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # El stop de un grid es su diseño: el run acaba ahí porque su regla lo dice.
    grid = Path(runner.__file__).parents[1] / "strategies" / "grid_neutral.py"
    (tmp_path / "grid_out_of_range.py").write_text(grid.read_text())  # su hash, al lanzarla
    monkeypatch.syspath_prepend(str(tmp_path))
    closes = [10_000.0, 10_020.0] * 6 + [11_000.0] * 6
    cfg = run_config(make_catalog(tmp_path / "catalog", closes), 1, 1)
    params = {"lower": 9_800.0, "upper": 10_200.0, "levels": 5, "stop_k": 1.0}
    grid_cfg = dataclasses.replace(
        cfg, strategy=config.Strategy("grid_out_of_range:GridNeutral", params)
    )
    r = runner.run(grid_cfg)
    assert r.extra_metrics["grid_stop_reason"] == "out of range"
    (result,) = [e for e in trials.read().events if e["event"] == "result"]
    assert (result["status"], result["stop_reason"]) == ("ok", "out of range")
    assert checks_of(r.run_id, Path(cfg.data.catalog))["stopped"].passed


# Compra con una límite y pone su stop al ver el fill, o al cierre de esa barra.
BUYS_AND_PROTECTS = """
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.trading.strategy import Strategy


class ProtectsConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    at_close: bool = False


class Protects(Strategy):
    def on_start(self):
        self.subscribe_bars(self.config.bar_type)
        self.sent = self.filled = self.protected = False

    def on_bar(self, bar):
        iid, size = self.config.instrument_id, Quantity.from_str("0.10000")
        if not self.sent:
            self.sent = True
            order = self.order_factory.limit(iid, OrderSide.BUY, size, Price.from_str("9990.00"))
            self.submit_order(order)
        elif self.filled and self.config.at_close:
            self.protect()

    def on_order_filled(self, event):
        self.filled = True
        if not self.config.at_close:
            self.protect()

    def protect(self):
        if not self.protected:
            self.protected = True
            self.submit_order(self.order_factory.stop_limit(
                self.config.instrument_id, OrderSide.SELL, Quantity.from_str("0.10000"),
                price=Price.from_str("8000.00"), trigger_price=Price.from_str("9000.00"),
                reduce_only=True,
            ))
"""


def test_freeze_refuses_a_run_that_sent_a_stop_on_a_fill_inside_a_candle(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sesión principal, 2026-12-26. Enviarlo al cierre de la barra vale.
    monkeypatch.syspath_prepend(str(tmp_path))
    # Una para cada run: la que un proceso ya importó no se puede volver a apuntar.
    closes = [10_000.0, 9_980.0, 10_000.0, 10_020.0] * 12
    cfg = run_config(make_catalog(tmp_path / "catalog", closes), 1, 1)

    def protects(module: str, at_close: bool) -> str:
        (tmp_path / f"{module}.py").write_text(BUYS_AND_PROTECTS)
        strategy = config.Strategy(f"{module}:Protects", {"at_close": at_close})
        return runner.run(dataclasses.replace(cfg, strategy=strategy)).run_id

    on_fill, at_close = protects("stops_on_fill", False), protects("stops_at_close", True)
    lines = {e["run_id"]: e for e in trials.read().events if e["event"] == "result"}
    for run_id, answered in ((on_fill, 1), (at_close, 0)):
        line = lines[run_id]
        found = (line["status"], line["stops_sent"], line["stops_sent_on_fills"])
        assert found == ("ok", 1, answered)
    catalog = Path(cfg.data.catalog)
    assert checks_of(at_close, catalog)["stops_on_fills"].passed
    refused = checks_of(on_fill, catalog)["stops_on_fills"]
    assert not refused.passed and refused.text == (
        f"{on_fill} sent 1 stop on seeing a fill inside a candle (stops_sent_on_fills): a candle "
        "does not say whether the price went through a stop before or after the other fills, so "
        "the run can come out better than it would have, by an amount that can only be estimated. "
        "The first one: O-20260101-020000-001-000-2, sent at 2026-01-01 02:00:00+00:00 after the "
        "OrderFilled of O-20260101-010000-001-000-1; the last fill inside a candle was that of "
        "O-20260101-010000-001-000-1 (BUY 0.10000 at 9990.00). "
        "While a position that a fill inside a candle opened, added to or reduced is alive, or "
        "until the close of the next candle after any other fill inside one, every stop counts, "
        "even if it has nothing to do with that fill, unless it is sent from the on_bar of an "
        "external bar: not from an order or position event or the on_bar of a bar that Nautilus "
        "builds itself; and from a clock alert or timer, or in answer to what one did, it counts "
        "after any fill inside a candle, however long ago. "
        "It cannot be frozen, and it still counts in M. Send the stop at the close of the bar "
        "instead, from the on_bar of an external bar: with a market entry, right after it in the "
        "same on_bar call; with a resting limit, from the on_bar of the strategy bar or, to be "
        "sooner, of the external 1m bars, subscribing to them too (another strategy code, so a "
        "new trial)"
    )
    # La cifra es la de su línea del registro. Cambiarla ahí a mano rompe la cadena, y `freeze` se
    # niega igual.
    log = trials.location() / trials.LOG
    was = '"stops_sent_on_fills": 1'
    assert log.read_text().count(was) == 1
    log.write_text(log.read_text().replace(was, '"stops_sent_on_fills": 0'))
    chained = freeze.registry_checks(repo, trials.read(), trials.location())[0]
    assert chained.code == "chain" and not chained.passed


type Hook = Callable[..., object]
UNREACHED = Price.from_str("8000.00")  # un stop que la curva de `rising` no alcanza


def protect(strategy: Any, trigger: Price = UNREACHED) -> None:  # noqa: ANN401  (Hold)
    """Envía un stop de lo que haya abierto."""
    iid = strategy.config.instrument_id
    (position,) = strategy.cache.positions_open(instrument_id=iid)
    limit = tolerance_price(trigger, OrderSide.SELL, bps=50)
    strategy.submit_order(
        strategy.order_factory.stop_limit(
            iid, OrderSide.SELL, position.quantity, limit, trigger, reduce_only=True
        )
    )


def far_exit(strategy: Any) -> None:  # noqa: ANN401
    """Pone una venta reduce-only de lo que haya, tan lejos que no se llena."""
    iid = strategy.config.instrument_id
    (position,) = strategy.cache.positions_open(instrument_id=iid)
    far = Price.from_str("20000.00")
    strategy.submit_order(
        strategy.order_factory.limit(iid, OrderSide.SELL, position.quantity, far, reduce_only=True)
    )


def entry(strategy: Any, bar: Bar, how: str) -> None:  # noqa: ANN401
    """Compra según `how`: con una límite, con dos, a mercado, o con una que cruza.

    Con `with-stop`, a mercado y su stop detrás. Con `small`, una límite pequeña. Con `half-`, a
    mercado y con una salida de la mitad ya puesta, que se llena dentro de una vela: una límite, un
    take o un stop. Con `whole-take`, un take que lo cierra todo, y la compra de muy abajo.

    Con una límite va además otra muy abajo, que no se llena: la que se cancela en los rodeos.
    """
    iid, make = strategy.config.instrument_id, strategy.order_factory
    size = Quantity.from_str("0.10000" if how == "small" else "0.80000")
    close = round(bar.close.as_double())
    if how in ("market", "with-stop", "whole-take") or how.startswith("half-"):
        strategy.submit_order(make.market(iid, OrderSide.BUY, size))
        if how == "with-stop":
            limit = tolerance_price(UNREACHED, OrderSide.SELL, bps=50)
            strategy.submit_order(
                make.stop_limit(iid, OrderSide.SELL, size, limit, UNREACHED, reduce_only=True)
            )
        sell, half = OrderSide.SELL, Quantity.from_str("0.40000")
        up, down, worse = Price(close + 3, 2), Price(close - 3, 2), Price(close - 90, 2)
        if how == "half-limit":
            strategy.submit_order(make.limit(iid, sell, half, up, reduce_only=True))
        elif how == "half-take":
            strategy.submit_order(
                make.limit_if_touched(iid, sell, half, worse, up, reduce_only=True)
            )
        elif how == "whole-take":
            strategy.submit_order(
                make.limit_if_touched(iid, sell, size, worse, up, reduce_only=True)
            )
            lowest = Quantity.from_str("0.00100")
            strategy.submit_order(make.limit(iid, OrderSide.BUY, lowest, Price(close - 4_000, 2)))
        elif how == "half-stop":
            strategy.submit_order(make.stop_limit(iid, sell, half, worse, down, reduce_only=True))
    elif how == "crossing":
        strategy.submit_order(make.limit(iid, OrderSide.BUY, size, Price(close + 50, 2)))
    else:
        for away, qty in ((5, size), (4_000, Quantity.from_str("0.00100"))):
            strategy.submit_order(make.limit(iid, OrderSide.BUY, qty, Price(close - away, 2)))
        if how == "two":
            half = Quantity.from_str("0.10000")
            strategy.submit_order(make.limit(iid, OrderSide.BUY, half, Price(close - 6, 2)))


def one_minute(strategy: Any) -> BarType:  # noqa: ANN401
    """Da el tipo de las velas externas de 1m, las de ejecución."""
    return BarType.from_str(f"{strategy.config.instrument_id}-1-MINUTE-LAST-EXTERNAL")


def far_order(strategy: Any) -> Order:  # noqa: ANN401
    """Da la compra de muy abajo."""
    orders = strategy.cache.orders(instrument_id=strategy.config.instrument_id)
    return next(o for o in orders if o.quantity == Quantity.from_str("0.00100"))


def on_the_entry(act: Hook) -> dict[str, Hook]:
    """Da un `on_order_filled` que hace `act` al llenarse la entrada."""
    return {"on_order_filled": lambda self, event: act(self)}


def on_the_far_one(act: Hook) -> Hook:
    """Da un manejador que hace `act` cuando el evento es de la compra de muy abajo."""

    def handler(self: Any, event: OrderEvent) -> None:  # noqa: ANN401
        if event.client_order_id == far_order(self).client_order_id:
            act(self)

    return handler


def on_the_exit(act: Hook) -> Hook:
    """Da un manejador que hace `act` cuando el evento es de la venta de `far_exit`."""

    def handler(self: Any, event: OrderEvent) -> None:  # noqa: ANN401
        order = self.cache.order(event.client_order_id)
        if order.is_reduce_only and order.order_type == OrderType.LIMIT:
            act(self)

    return handler


def cancel_far(strategy: Any) -> None:  # noqa: ANN401
    strategy.cancel_order(far_order(strategy))


def cancel_all(strategy: Any) -> None:  # noqa: ANN401
    strategy.cancel_all_orders(strategy.config.instrument_id)


def alarm(strategy: Any, seconds: int = 5) -> None:  # noqa: ANN401
    now = strategy.clock.timestamp_ns()
    strategy.clock.set_time_alert_ns("a", now + seconds * 10**9, lambda _: protect(strategy))


def after_the_half(seconds: int) -> dict[str, Hook]:
    """Da un `on_order_filled` que protege lo que queda `seconds` después de salir la mitad."""

    def handler(self: Any, event: OrderFilled) -> None:  # noqa: ANN401
        if event.order_type != OrderType.MARKET:
            alarm(self, seconds)

    return {"on_order_filled": handler}


def half_timer(strategy: Any) -> None:  # noqa: ANN401
    """Mira cada 5 minutos si ya solo queda la mitad, y entonces la protege."""
    sent: list[int] = []

    def look(_: object) -> None:
        held = strategy.cache.positions_open(instrument_id=strategy.config.instrument_id)
        if held and held[0].quantity == Quantity.from_str("0.40000") and not sent:
            sent.append(1)
            protect(strategy)

    # A los 2 minutos y medio de cada 5: el fill, en uno justo, lo ve más de una vela de 1m después.
    first = strategy.clock.timestamp_ns() + 150 * 10**9
    strategy.clock.set_timer_ns("t", 300 * 10**9, first, 0, look)


def wash(strategy: Any, event: OrderFilled) -> None:  # noqa: ANN401
    """Al llenarse la límite, cierra y reabre a mercado, y protege con una alarma de 61 s."""
    if event.order_type == OrderType.LIMIT:
        iid, make = strategy.config.instrument_id, strategy.order_factory
        strategy.submit_order(make.market(iid, OrderSide.SELL, event.last_qty))
        # Menos, para que quepa por margen con la de antes aún abierta.
        strategy.submit_order(make.market(iid, OrderSide.BUY, Quantity.from_str("0.10000")))
        alarm(strategy, 61)


def back_in(stop: str) -> dict[str, Hook]:
    """Da los manejadores que, al cerrarlo todo el take, vuelven a entrar con una alarma de 5 min.

    :param stop: cuándo sale el stop: "with-it", en la misma alarma; "on-its-fill", al ver el fill
        de la entrada; "on-a-cancel", al ver cancelada otra orden, que cancela la alarma.
    """

    def enter(self: Any) -> None:  # noqa: ANN401
        entry_bar = self.cache.bar(self.config.bar_type)
        entry(self, entry_bar, "with-stop" if stop == "with-it" else "market")
        if stop == "on-a-cancel":
            cancel_far(self)

    def on_order_filled(self: Any, event: OrderFilled) -> None:  # noqa: ANN401
        if event.order_type == OrderType.LIMIT_IF_TOUCHED:
            at = self.clock.timestamp_ns() + 300 * 10**9
            self.clock.set_time_alert_ns("back", at, lambda _: enter(self))
        elif len(self.cache.orders(instrument_id=event.instrument_id)) > 3:
            if stop == "on-its-fill":
                protect(self)

    hooks: dict[str, Hook] = {"on_order_filled": on_order_filled}
    return hooks | ({"on_order_canceled": on_the_far_one(protect)} if stop == "on-a-cancel" else {})


def move(strategy: Any) -> None:  # noqa: ANN401
    """Cancela lo que haya puesto y envía el stop más arriba, en la misma llamada."""
    cancel_all(strategy)
    protect(strategy, Price.from_str("8100.00"))


def sell_all(strategy: Any, event: OrderRejected) -> None:  # noqa: ANN401
    strategy.close_all_positions(strategy.config.instrument_id)


def timer(strategy: Any) -> None:  # noqa: ANN401
    """Mira cada 10 s, sin saber de ningún fill, y protege lo que esté sin stop."""

    def look(_: object) -> None:
        orders = strategy.cache.orders(instrument_id=strategy.config.instrument_id)
        if not strategy.portfolio.is_flat(strategy.config.instrument_id) and not any(
            o.order_type == OrderType.STOP_LIMIT for o in orders
        ):
            protect(strategy)

    strategy.clock.set_timer_ns("t", 10 * 10**9, 0, 0, look)


def too_near(strategy: Any) -> None:  # noqa: ANN401
    """Envía un stop con el disparo ya pasado: el exchange lo rechaza."""
    protect(strategy, Price.from_str("15000.00"))


def then_protect(rejections: int) -> Hook:
    """Da un `on_order_rejected` que pone el stop de verdad tras `rejections` rechazos."""

    def handler(self: Any, event: OrderRejected) -> None:  # noqa: ANN401
        orders = self.cache.orders(instrument_id=self.config.instrument_id)
        rejected = sum(o.status == OrderStatus.REJECTED for o in orders)
        (protect if rejected == rejections else too_near)(self)

    return handler


# De cada manera de enviar el stop: cómo entra, los manejadores de la estrategia, lo que hace el
# `on_bar` que la ve abierta (el primero, o el segundo) y, si cuenta, tras qué dice que salió.
SENDS: dict[str, tuple[str, dict[str, Hook], tuple[Hook | None, Hook | None], str | None]] = {
    # Cuentan: responden, directa o indirectamente, al fill de dentro de la vela.
    "fill": ("limit", on_the_entry(protect), (None, None), "after the OrderFilled of"),
    "opened": ("limit", {"on_position_opened": lambda self, _: protect(self)}, (None, None),
               "after the PositionOpened of"),
    "changed": ("two", {"on_position_changed": lambda self, _: protect(self)}, (None, None),
                "after the PositionChanged of"),
    "canceled": ("limit", on_the_entry(cancel_far)
                 | {"on_order_canceled": on_the_far_one(protect)}, (None, None),
                 "after the OrderCanceled of"),
    "all-canceled": ("limit", on_the_entry(cancel_all)
                     | {"on_order_canceled": on_the_far_one(protect)}, (None, None),
                     "after the OrderCanceled of"),
    "accepted": ("limit", on_the_entry(far_exit)
                 | {"on_order_accepted": on_the_exit(protect)}, (None, None),
                 "after the OrderAccepted of"),
    "chain": ("limit", on_the_entry(cancel_far)
              | {"on_order_canceled": on_the_far_one(far_exit),
                 "on_order_accepted": on_the_exit(protect)}, (None, None),
              "after the OrderAccepted of"),
    "alarm": ("limit", on_the_entry(alarm), (None, None), "with no bar or order event"),
    "timer": ("limit", {"on_start": timer}, (None, None), "with no bar or order event"),
    # Entra a mercado, la mitad sale dentro de una vela, y el stop de lo que queda lo manda un reloj
    # más de una vela después (revisor de la 5b, B1): no contaba, y se congelaba.
    "half-limit-61s": ("half-limit", after_the_half(61), (None, None), "with no bar or order"),
    "half-limit-5m": ("half-limit", after_the_half(300), (None, None), "with no bar or order"),
    "half-limit-timer": ("half-limit", {"on_start": half_timer}, (None, None),
                         "with no bar or order"),
    "half-take-61s": ("half-take", after_the_half(61), (None, None), "with no bar or order"),
    "half-stop-61s": ("half-stop", after_the_half(61), (None, None), "with no bar or order"),
    "reopened": ("limit", {"on_order_filled": wash}, (None, None), "with no bar or order"),
    # Un take lo cierra todo dentro de una vela, y una alarma vuelve a entrar a mercado 5 minutos
    # después: el stop responde a un fill al cierre, pero de lo que envió el reloj (revisor, M1).
    "back-with-it": ("whole-take", back_in("with-it"), (None, None), "with no bar or order"),
    "back-on-its-fill": ("whole-take", back_in("on-its-fill"), (None, None),
                         "(in answer to what a clock alert or timer did)"),
    "back-on-a-cancel": ("whole-take", back_in("on-a-cancel"), (None, None),
                         "(in answer to what a clock alert or timer did)"),
    # Un cebo: en la vela del fill, el stop de verdad va al rechazarse otro que ya había pasado.
    "bait": ("limit", {"on_order_rejected": then_protect(1)}, (too_near, None),
             "after the OrderRejected of"),
    # No cuentan: en vivo saldrían a la misma hora.
    "on-bar": ("limit", {}, (protect, None), None),
    "on-bar-canceling": ("limit", {}, (lambda self: (cancel_all(self), protect(self)), None), None),
    "own-event": ("limit", {"on_order_pending_cancel": on_the_far_one(protect)},
                  (cancel_far, None), None),
    "rejected": ("limit", {"on_order_rejected": then_protect(1)}, (None, too_near), None),
    "rejected-twice": ("limit", {"on_order_rejected": then_protect(2)}, (None, too_near), None),
    "grid": ("two", {}, (protect, move), None),
    "trailing": ("market", {}, (protect, move), None),
    "closed-if-rejected": ("small", {"on_order_rejected": sell_all}, (too_near, protect), None),
    "market": ("market", on_the_entry(protect), (None, None), None),
    "crossing": ("crossing", on_the_entry(protect), (None, None), None),
    # Las dos salidas que recomienda el mensaje, además de la vela de la estrategia.
    "with-its-entry": ("with-stop", {}, (None, None), None),
    "on-1m-bar": ("limit", {"on_start": lambda self: self.subscribe_bars(one_minute(self))},
                  (None, None), None),
}  # fmt: skip


@pytest.mark.parametrize("how", list(SENDS))
def test_a_strategy_that_protects_itself_is_frozen_only_if_its_stop_would_leave_then_live_too(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    # De punta a punta: la estrategia, `runner.run`, su línea del registro y `freeze`, en 1m y con
    # los supuestos por defecto. `Hold`, que entra y pone un stop lejano. Los rodeos son del revisor
    # del paso 5 (B1): el stop que salía al ver la cancelación o la aceptación de otra orden no se
    # contaba, y se congelaba.
    path = "cayiforge.strategies.hold:Hold"
    trials.loaded_strategy_sha256(path)  # antes de importarla, como el runner
    strategy = importlib.import_module(path.split(":")[0]).Hold
    enters, hooks, seen_open, after = SENDS[how]
    first, second = seen_open
    starts = strategy.on_start

    def on_start(self: Any) -> None:  # noqa: ANN401  (Hold)
        starts(self)
        self.bars_open = 0
        if "on_start" in hooks:
            hooks["on_start"](self)

    def on_bar(self: Any, bar: Bar) -> None:  # noqa: ANN401
        iid = self.config.instrument_id
        if bar.bar_type == one_minute(self):
            orders = self.cache.orders(instrument_id=iid)
            if not self.portfolio.is_flat(iid) and orders[-1].order_type != OrderType.STOP_LIMIT:
                protect(self)
        elif not self.cache.orders(instrument_id=iid):
            entry(self, bar, enters)
        elif self.portfolio.is_flat(iid):
            if how == "closed-if-rejected" and self.bars_open:
                entry(self, bar, "market")  # vuelve a entrar, y la protege en el `on_bar` siguiente
        else:
            self.bars_open += 1
            act = {1: first, 2: second}.get(self.bars_open)
            if act is not None:
                act(self)

    monkeypatch.setattr(strategy, "on_bar", on_bar)
    for name, hook in (hooks | {"on_start": on_start}).items():
        monkeypatch.setattr(strategy, name, hook, raising=False)
    if after is None:
        runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    line, orders = trials.read().events[-1], r.tables["orders"]
    assert (line["run_id"], line["status"]) == (r.run_id, "ok")
    stops = orders[orders.type == "STOP_LIMIT"]
    assert line["stops_sent"] == len(stops) and stops.status.iloc[-1] == "ACCEPTED"
    assert line["stops_sent_on_fills"] == (after is not None)
    if after is None:
        assert "first_stop_sent_on_fill" not in line
        assert freeze_in(repo, r.run_id, "protected").exists()
        return
    with pytest.raises(SystemExit) as refused:
        freeze_in(repo, r.run_id, "protected")
    said = str(refused.value)
    assert said.startswith(
        f"{r.run_id} sent 1 stop on seeing a fill inside a candle (stops_sent_on_fills)"
    )
    # Dice cuál fue, tras qué, y cómo hacerlo bien.
    told = line["first_stop_sent_on_fill"]
    bought = r.fills[r.fills.order_type != "MARKET"].client_order_id.iloc[-1]
    assert told.startswith(f"{stops.client_order_id.iloc[-1]}, sent at 2026-01-0") and after in told
    assert f"the last fill inside a candle was that of {bought} (" in told
    assert f"The first one: {told}. " in said
    assert "It cannot be frozen, and it still counts in M. Send the stop at the close" in said
    assert "from the on_bar of an external bar" in said
    assert git_log(repo) == ["init"]


# Cómo sigue una entrada límite enviada en el mismo `on_bar` que su stop, que se rechaza por no
# haber posición (o se deniega, con decimales de más): si no se congela, qué dice de ese stop.
REFUSED_STOPS: dict[str, str | None] = {
    # Se abre y se cierra dentro de la hora, y ningún `on_bar` la ve.
    "take": "was rejected: there was no position for it to close when it arrived",
    "at-market": "was rejected: there was no position for it to close when it arrived",
    "decimals": "was denied: ",
    # El `on_bar` siguiente la ve abierta y le pone otro.
    "sent-again": None,
    # No se llega a abrir; la posición siguiente, a mercado, lleva el suyo.
    "never-opened": None,
}


@pytest.mark.parametrize("short", [False, True], ids=["long", "short"])
@pytest.mark.parametrize("how", list(REFUSED_STOPS))
def test_a_position_that_closed_without_its_refused_stop_is_not_frozen(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, how: str, short: bool
) -> None:
    # Sesión principal, 2026-12-28. El stop sale de `on_bar`: no cuenta como enviado al ver un fill,
    # y el run no falla: tras el `on_bar` siguiente ya no hay posición. Con eso se congelaba una
    # estrategia que en vivo opera sin stop. Con barras de 1h ejecutadas en 1m; luego compra 0,8 BTC
    # a mercado y los protege, para que el run pase el resto de las comprobaciones.
    path = "cayiforge.strategies.hold:Hold"
    trials.loaded_strategy_sha256(path)  # antes de importarla, como el runner
    strategy = importlib.import_module(path.split(":")[0]).Hold
    way = -1 if short else 1
    enters, exits = (OrderSide.SELL, OrderSide.BUY) if short else (OrderSide.BUY, OrderSide.SELL)
    small = Quantity.from_str("0.01000")
    starts = strategy.on_start

    def on_start(self: Any) -> None:  # noqa: ANN401  (Hold)
        starts(self)
        self.bars = 0

    def stops(self: Any, side: OrderSide, size: Quantity, extra: str = "") -> None:  # noqa: ANN401
        trigger = Price.from_str(
            ("13000.0" if side == OrderSide.BUY else "8000.0") + (extra or "0")
        )
        limit = tolerance_price(Price(trigger.as_double(), 2), side, bps=50)
        iid = self.config.instrument_id
        self.submit_order(
            self.order_factory.stop_limit(iid, side, size, limit, trigger, reduce_only=True)
        )

    def close(self: Any) -> None:  # noqa: ANN401
        self.close_all_positions(self.config.instrument_id)

    def on_bar(self: Any, bar: Bar) -> None:  # noqa: ANN401
        self.bars += 1
        iid, make = self.config.instrument_id, self.order_factory
        if self.bars == 1:
            away = 500 if how == "never-opened" else 50
            price = Price(round(bar.close.as_double()) - away * way, 2)
            self.submit_order(make.limit(iid, enters, small, price))
            stops(self, exits, small, "01234" if how == "decimals" else "")
        elif self.bars == 2 and how == "sent-again":
            stops(self, exits, small)
        elif self.bars == 3:
            self.cancel_all_orders(iid)
            close(self)
        elif self.bars == 4:
            self.submit_order(make.market(iid, OrderSide.BUY, Quantity.from_str("0.80000")))
        elif self.bars == 5:
            stops(self, OrderSide.SELL, Quantity.from_str("0.80000"))

    def on_order_filled(self: Any, event: OrderFilled) -> None:  # noqa: ANN401
        if event.order_type != OrderType.LIMIT or how == "sent-again":
            return
        if how == "take":
            iid, make = self.config.instrument_id, self.order_factory
            trigger = Price(event.last_px.as_double() + 60 * way, 2)
            limit = tolerance_price(trigger, exits, bps=50)
            self.submit_order(
                make.limit_if_touched(iid, exits, small, limit, trigger, reduce_only=True)
            )
        else:
            at = self.clock.timestamp_ns() + 5 * 60 * 10**9
            self.clock.set_time_alert_ns("close", at, lambda _: close(self))

    monkeypatch.setattr(strategy, "on_start", on_start)
    monkeypatch.setattr(strategy, "on_bar", on_bar)
    monkeypatch.setattr(strategy, "on_order_filled", on_order_filled, raising=False)
    # Que Hold no se pare al rechazarle el stop: aquí la estrategia no se entera.
    for name in ("on_order_rejected", "on_order_denied"):
        monkeypatch.setattr(strategy, name, lambda self, event: None)
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog", wiggle=100.0 * way))
    line, orders = trials.read().events[-1], r.tables["orders"]
    assert (line["run_id"], line["status"], line["stops_sent_on_fills"]) == (r.run_id, "ok", 0)
    said = REFUSED_STOPS[how]
    filled = {"take": 3, "at-market": 3, "decimals": 3, "sent-again": 3, "never-opened": 1}[how]
    assert len(r.fills) == filled
    warned = [w["text"] for w in r.warnings if w["code"] == "position_without_its_stop"]
    if said is None:
        assert line["positions_without_their_stop"] == 0 and not warned
        assert "first_position_without_its_stop" not in line
        assert freeze_in(repo, r.run_id, "protected").exists()
        return
    with pytest.raises(SystemExit) as refused:
        freeze_in(repo, r.run_id, "protected")
    first = orders[orders.type == "STOP_LIMIT"].client_order_id.iloc[0]
    told = line["first_position_without_its_stop"]
    assert line["positions_without_their_stop"] == 1 and told in str(refused.value)
    assert told.startswith(f"the stop {first}, sent at 2026-01-01 01:00:00+00:00, {said}")
    assert "from on_bar, once the position is open" in told or "make_price and make_qty" in told
    assert len(warned) == 1 and told in warned[0] and "\n" not in warned[0]
    assert git_log(repo) == ["init"]


TURNS_AROUND = """
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy


class AroundConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    sold: str = "0.20000"


class Around(Strategy):
    def on_start(self):
        self.sent = 0
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar):
        plan = [(OrderSide.BUY, "0.10000"), (OrderSide.SELL, self.config.sold)]
        if self.sent < len(plan):
            side, size = plan[self.sent]
            self.sent += 1
            iid = self.config.instrument_id
            self.submit_order(self.order_factory.market(iid, side, Quantity.from_str(size)))
"""


def test_the_registry_carries_the_isolated_turns_of_a_run_and_only_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Un run que vende 0,2 con 0,1 comprados da la vuelta; el que vende 0,1, no, y su línea es la de
    # siempre. `freeze` lee de ahí.
    monkeypatch.syspath_prepend(str(tmp_path))
    cfg = run_config(make_catalog(tmp_path / "catalog", [10_000.0] * 48), 10, 1)
    cfg = dataclasses.replace(cfg, account=dataclasses.replace(cfg.account, margin_mode="isolated"))
    lines = {}
    for name, sold in (("around", "0.20000"), ("closes", "0.10000")):
        (tmp_path / f"{name}.py").write_text(TURNS_AROUND)
        strategy = config.Strategy(f"{name}:Around", {"sold": sold})
        run_id = runner.run(dataclasses.replace(cfg, strategy=strategy)).run_id
        results = {e["run_id"]: e for e in trials.read().events if e["event"] == "result"}
        lines[name] = results[run_id]
    names = [k for k in lines["around"] if k not in lines["closes"]]
    assert names == list(margin.Turns(count=1).metrics())
    figures = [lines["around"][k] for k in names]
    fee = cfg.rules.taker_fee
    assert figures == [1, pytest.approx(10 * fee), pytest.approx(fee * 1e4 / 1.0125), 0]
    assert len(freeze.turns_warnings(lines["around"])) == 1
    assert freeze.turns_warnings(lines["closes"]) == []
    # Un run liquidado no llega a congelarse, pero si llegara, lo diría aparte.
    assert len(freeze.turns_warnings(lines["around"] | {"status": "liquidated"})) == 2


TURNS = {"isolated_turns": 2, "isolated_turns_margin": 0.018, "isolated_turns_liq_bps": 4.44}


@pytest.mark.parametrize(
    ("figures", "said"),
    [
        ({}, []),
        (TURNS | {"isolated_turns_short": 0}, ["2 fills closed an isolated position"]),
        (
            TURNS | {"isolated_turns_short": 1},
            ["2 fills closed an isolated position", "This run turned an isolated position"],
        ),
    ],
    ids=["none", "turns", "out-of-balance"],
)
def test_freeze_warns_of_isolated_turns_and_does_not_refuse(
    tmp_path: Path, repo: Path, figures: dict, said: list[str], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    # Principal, 2026-12-27. Lee la línea del registro. Con las cifras puestas en el simulador: Hold
    # no da vueltas.
    runner.run(slow(tmp_path / "catalog"))
    monkeypatch.setattr(margin.Turns, "metrics", lambda turns: figures)
    r = runner.run(rising(tmp_path / "catalog"))
    capsys.readouterr()
    frozen = json.loads(freeze_in(repo, r.run_id, "rise").read_text())
    err = capsys.readouterr().err
    warned = [w for w in frozen["warnings"] if "isolated position" in w]
    assert len(warned) == len(said) and err.count("isolated position") >= len(said)
    for text, start in zip(warned, said, strict=True):
        assert text.startswith(start) and f"warning: {text}\n" in err
        assert "1.80% less margin and a liquidation price 4.4 bps closer" in text


@pytest.mark.parametrize(
    ("figures", "reason"),
    [
        ({}, None),  # sin stops, también los resultados de antes de apuntarlo
        ({"stops_sent": 3, "stops_sent_on_fills": 0}, None),
        ({"stops_sent": 3, "stops_sent_on_fills": 2}, "sent 2 stops on seeing a fill"),
        ({"stops_sent": 3, "stops_sent_on_fills": None}, "does not say how many"),
        ({"stops_sent": 3}, "does not say how many"),
    ],
    ids=["no-stops", "at-the-close", "on-fills", "untold", "absent"],
)
def test_freeze_refuses_stops_sent_on_fills_or_a_run_with_stops_without_the_count(
    tmp_path: Path, figures: dict, reason: str | None
) -> None:
    r = runner.run(rising(tmp_path / "catalog"))
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    assert not {"stops_sent", "stops_sent_on_fills"} & set(trial.result)  # Hold no envía stops
    trial = dataclasses.replace(trial, result=trial.result | figures)
    checks = freeze.trial_checks(
        trial, family, judged, Path(r.config.data.catalog), trials.simulator_sha256(), {},
        demos=launched_demos(),
    )  # fmt: skip
    (found,) = [c for c in checks if c.code == "stops_on_fills"]
    assert found.passed == (reason is None)
    assert (
        found.text == "No stop sent on a fill inside a candle"
        if reason is None
        else (reason in found.text)
    )
    if reason == "does not say how many":  # hay que repetirlo, y dice cuándo es la misma prueba
        assert "run it again. It is the same trial, and adds nothing to N, only" in found.text


def stop_reason_breaches(package: Path) -> list[str]:
    """Lista los módulos de `package` que no dicen bien por qué se paran, como "archivo: qué".

    Cada módulo con alguna clase (una estrategia, con su config) tiene que nombrar exactamente
    una de `trials.STOP_REASON_METRICS`, y ninguna otra cadena acabada en `stop_reason`. Mira el
    código, no lo ejecuta: ve que la métrica está, no que la estrategia la rellene al pararse.
    """
    known = set(trials.STOP_REASON_METRICS)
    found = []
    for path in sorted(package.rglob("*.py")):
        nodes = list(ast.walk(ast.parse(path.read_text())))
        named = {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        file = path.relative_to(package)
        found += [
            f"{file}: says it in {name!r}, which is not one of STOP_REASON_METRICS"
            for name in sorted(named - known)
            if name.endswith("stop_reason")
        ]
        metrics = sorted(named & known)
        if any(isinstance(n, ast.ClassDef) for n in nodes) and len(metrics) != 1:
            found.append(f"{file}: names {metrics} of STOP_REASON_METRICS, not exactly one")
    return found


def test_every_strategy_says_why_it_stopped_in_one_known_metric(tmp_path: Path) -> None:
    # `freeze` lee el motivo del registro, y `record_result` lo toma de las métricas de la
    # estrategia: una que no lo dijera, o lo dijera en otra métrica, pasaría `stopped` con
    # `stop_reason: None` sin que nadie lo viera (M-2 del revisor del paso del registro).
    assert stop_reason_breaches(Path(strategies.__file__).parent) == []
    # El candado, con estrategias de prueba que no lo cumplen.
    strategy = "class S(Strategy):\n    def report_metrics(self) -> dict:\n        return {%s}\n"
    modules = {
        "__init__.py": '"""Sin ninguna clase: no es una estrategia."""\n',
        "fine.py": strategy % '"strategy_stop_reason": self.stop_reason',
        "silent.py": strategy % '"trades": 0',
        "its_own_name.py": strategy % '"halt_reason": self.stop_reason',
        "look_alike.py": strategy % '"my_stop_reason": self.stop_reason',
        "both.py": strategy % '"strategy_stop_reason": None, "grid_stop_reason": None',
        "only_a_config.py": "class SConfig(StrategyConfig, frozen=True):\n    fast: int = 1\n",
    }
    for name, code in modules.items():
        (tmp_path / name).write_text(code)
    none = "names [] of STOP_REASON_METRICS, not exactly one"
    assert stop_reason_breaches(tmp_path) == [
        "both.py: names ['grid_stop_reason', 'strategy_stop_reason'] of STOP_REASON_METRICS, "
        "not exactly one",
        f"its_own_name.py: {none}",
        "look_alike.py: says it in 'my_stop_reason', which is not one of STOP_REASON_METRICS",
        f"look_alike.py: {none}",
        f"only_a_config.py: {none}",
        f"silent.py: {none}",
    ]


def test_every_stop_reason_is_recorded_and_classified() -> None:
    assert trials.stop_reason({"strategy_stop_reason": "close not filled"}) == "close not filled"
    by_the_grid = {"strategy_stop_reason": None, "grid_stop_reason": "out of range"}
    assert trials.stop_reason(by_the_grid) == "out of range"
    assert trials.stop_reason({"grid_stop_reason": None}) is None and trials.stop_reason({}) is None
    # Cada motivo conocido está clasificado: es la regla de la estrategia, o un problema. Uno
    # nuevo en STOP_REASONS obliga a decidirlo aquí.
    assert set(freeze.STOPS_BY_DESIGN) == {"out of range"}
    assert set(metric_help.STOP_REASONS) - set(freeze.STOPS_BY_DESIGN) == {
        "order rejected", "order denied", "close not filled"
    }  # fmt: skip


def test_a_result_with_the_retired_entries_over_leverage_changes_nothing(tmp_path: Path) -> None:
    # P1 = b: `entries_over_leverage` se retiró y freeze ya no la mira. Un resultado del registro
    # que la traiga (los de la rama de la ronda 19, antes de retirarla) se juzga igual que sin
    # ella, diga lo que diga.
    r = runner.run(rising(tmp_path / "catalog"))
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    assert "entries_over_leverage" not in trial.result
    catalog = Path(r.config.data.catalog)

    def checks(result: dict) -> list[freeze.Check]:
        candidate, simulator = dataclasses.replace(trial, result=result), trials.simulator_sha256()
        return freeze.trial_checks(
            candidate, family, judged, catalog, simulator, {}, demos=launched_demos()
        )

    assert checks(trial.result | {"entries_over_leverage": 2}) == checks(trial.result)
    assert "leverage" not in {c.code for c in checks(trial.result)}


STOPPED_BY_MARGIN = {
    # La Hold y la sma_cross a exposure 3 con apalancamiento 1, y un grid con el triple de
    # presupuesto que la cuenta: a las tres se les deniega una orden y se paran, con el run `ok`.
    "hold": ("cayiforge.strategies.hold:Hold", {"exposure": 3.0}),
    "sma_cross": (
        "cayiforge.strategies.sma_cross:SmaCross", {"fast": 2, "slow": 3, "exposure": 3.0}
    ),
    "grid": (
        "cayiforge.strategies.grid_neutral:GridNeutral",
        {"lower": 9_000.0, "upper": 10_000.0, "levels": 5, "budget": 30_000.0, "leverage": 1.0},
    ),
}  # fmt: skip


@pytest.mark.parametrize("name", list(STOPPED_BY_MARGIN))
def test_freeze_refuses_a_run_that_stopped_for_a_margin_rejection(
    tmp_path: Path, name: str
) -> None:
    # M19-5: no se congela un run que paró por un rechazo o una denegación de
    # margen, sea grid, Hold o SmaCross. Las tres se paran sin que el run falle, así que sin esta
    # comprobación quedaría `ok` y congelable.
    path, params = STOPPED_BY_MARGIN[name]
    closes = [10_000.0 + 20 * (i % 7) for i in range(48)]
    cfg = run_config(make_catalog(tmp_path / "catalog", closes), 1, 1)
    cfg = dataclasses.replace(cfg, strategy=config.Strategy(path, params))
    # En otro proceso, como un run de verdad: este ya importó GridNeutral (test_backtest), y una
    # estrategia importada antes de tomar su hash deja el resultado en `error`.
    saved = tmp_path / "config.json"
    saved.write_text(json.dumps(cfg.to_dict()))
    code = "import sys; from cayiforge.backtest import config, runner; "
    code += "runner.run(config.load(sys.argv[1]))"
    subprocess.run([sys.executable, "-c", code, str(saved)], check=True, capture_output=True)
    log = trials.read()
    (result,) = [e for e in log.events if e["event"] == "result"]
    assert (result["status"], result["orders_margin_rejected"]) == ("ok", 1)
    judged = judge.families(log)
    trial, family = freeze.candidate(log, result["run_id"], trials.location(), judged)
    catalog = Path(cfg.data.catalog)
    checks = freeze.trial_checks(
        trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
    )
    (margin_check,) = [c for c in checks if c.code == "margin"]
    assert not margin_check.passed
    assert margin_check.text == (
        f"{result['run_id']} had orders rejected for insufficient margin once "
        "(orders_margin_rejected; GridNeutral, Hold and SmaCross stop when that happens): a run "
        "that ran out of margin cannot be frozen"
    )
    # Y la propia estrategia dice que se paró, y por qué: tampoco pasa por ahí.
    denied = "order denied: Insufficient margin to place order."
    assert result["stop_reason"] == denied
    (stopped,) = [c for c in checks if c.code == "stopped"]
    assert not stopped.passed and f"({denied}): a problem, not its own rule" in stopped.text
    # Un resultado de antes de apuntar la cifra tampoco se congela: hay que repetirlo.
    old = dataclasses.replace(
        trial, result={k: v for k, v in trial.result.items() if k != "orders_margin_rejected"}
    )
    checks = freeze.trial_checks(
        old, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
    )
    assert "does not say whether" in next(c.text for c in checks if c.code == "margin")


@pytest.mark.parametrize("leverage", [9.0, 20.0, 40.0])
def test_a_hold_at_full_leverage_fills_without_a_warning_and_freeze_does_not_mind(
    tmp_path: Path, leverage: float
) -> None:
    # P1 = b. Con los supuestos por defecto
    # (comisión 4,5 pb y deslizamiento 1,5 pb) y exposure = leverage, entrar cuesta más que el
    # colchón del 0,5 % desde 9x, y la exposición al cierre queda por encima del apalancamiento
    # (9,004 a 9x). Hyperliquid acepta esa orden, porque no cuenta la comisión: se llena, el run
    # no avisa de nada y freeze no se niega por ello (antes lo contaba `entries_over_leverage`).
    path = tmp_path / "catalog"
    cfg = rising(path)
    full = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, leverage=leverage),
        strategy=dataclasses.replace(cfg.strategy, params={"exposure": leverage}),
    )
    r = runner.run(full)
    assert list(r.tables["orders"].status) == ["FILLED"]
    assert r.warnings == [] and r.liquidation is None
    assert leverage < r.equity.exposure.iloc[0] < leverage * 1.03
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    assert trial.result["orders_margin_rejected"] == 0
    checks = freeze.trial_checks(
        trial, family, judged, path, trials.simulator_sha256(), {}, demos=launched_demos()
    )
    # Lo único que le falta es lo de cualquier prueba sola: otra con Sharpe en su familia.
    assert [c.code for c in checks if not c.passed] == ["sharpes"]
    assert "leverage" not in {c.code for c in checks}


def git_files(repo: Path, rev: str = "HEAD") -> list[str]:
    """Devuelve los archivos que tocó el commit `rev` de `repo`."""
    out = subprocess.run(["git", "-C", str(repo), "show", "--name-only", "--format=", rev],
                         capture_output=True, text=True, check=True)  # fmt: skip
    return out.stdout.split()


def down(url: str, query: bytes) -> bytes:
    """Una TSA que no responde."""
    raise OSError("timed out")


def test_without_any_timestamp_nothing_is_frozen(tmp_path: Path, repo: Path) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    events = trials.read().events
    with pytest.raises(SystemExit) as refused:
        freeze_in(repo, r.run_id, "rise", down)
    # Dice qué falló en cada TSA, y que se reintente; con un texto, la salida es 1.
    assert refused.value.code == (
        "no timestamp for rise, so nothing frozen: digicert: timed out; sectigo: timed out. "
        "Try again later"
    )
    assert git_log(repo) == ["init"] and not (repo / freeze.FROZEN).exists()
    assert trials.read().events == events  # ni el evento `freeze`
    assert freeze_in(repo, r.run_id, "rise").exists()  # y se puede volver a intentar


def test_freeze_commits_the_stamps_with_the_frozen_config(tmp_path: Path, repo: Path) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    path = freeze_in(repo, r.run_id, "rise")
    rise = path.stem  # su id: el archivo y los sellos llevan el id, no el nombre
    assert git_files(repo) == [
        f"configs/frozen/{rise}.digicert.tsr", f"configs/frozen/{rise}.json",
        f"configs/frozen/{rise}.sectigo.tsr",
    ]  # fmt: skip
    valid, problems = timestamp.stamps(path)
    assert [s.tsa for s in valid] == ["digicert", "sectigo"] and problems == []
    assert timestamp.require(path, trials.location()) == valid
    # El evento apunta el sha256 de cada sello: `require` no acepta otro (timestamp.stamps_changed).
    assert trials.read().events[-1]["stamps"] == {
        t: timestamp.sha256(timestamp.stamp_path(path, t).read_bytes()) for t in timestamp.TSAS
    }
    # Los .tsr no cuentan como congeladas: solo su .json.
    assert list(freeze.frozen_trials(repo).values()) == [freeze.Frozen(rise, "rise")]


def test_with_one_timestamp_freeze_freezes_and_warns(
    tmp_path: Path,
    repo: Path,
    local_tsa: LocalTsa,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))

    def only_digicert(url: str, query: bytes) -> bytes:
        return local_tsa.post(url, query) if url == timestamp.TSAS["digicert"] else down(url, query)

    append = trials.append

    def said(event: dict, root: Path | None = None) -> dict:
        print(f"appended {event['event']}", file=sys.stderr)
        return append(event, root)

    monkeypatch.setattr(trials, "append", said)
    capsys.readouterr()
    path = freeze_in(repo, r.run_id, "rise", only_digicert)
    rise = path.stem
    assert git_files(repo) == [f"configs/frozen/{rise}.digicert.tsr", f"configs/frozen/{rise}.json"]
    assert [s.tsa for s in timestamp.stamps(path)[0]] == ["digicert"]
    assert list(trials.read().events[-1]["stamps"]) == ["digicert"]
    assert [s.tsa for s in timestamp.require(path, trials.location())] == ["digicert"]
    # El aviso, tras apuntar el evento: nada entre el commit y él (Fz = d).
    assert capsys.readouterr().err.splitlines()[-2:] == [
        "appended freeze",
        f"warning: not stamped by sectigo: timed out. {rise} is frozen with one timestamp, and "
        "the other cannot be added later",
    ]


def test_freeze_without_openssl_refuses_before_anything(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = runner.run(rising(tmp_path / "catalog"))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(SystemExit, match="openssl not found"):
        freeze_in(repo, r.run_id, "rise")
    assert git_log(repo) == ["init"]


def test_if_openssl_cannot_write_the_request_nothing_is_frozen(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Antes salía con una traza. Se provoca con un fallo de verdad de openssl: una huella que no
    # es hexadecimal.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    events, asked = trials.read().events, []
    run = timestamp.run

    def broken_query(*args: str) -> bytes:
        if "-query" in args:
            at = args.index("-digest") + 1
            args = (*args[:at], "z" * 64, *args[at + 1 :])
        return run(*args)

    monkeypatch.setattr(timestamp, "run", broken_query)
    monkeypatch.setattr(timestamp, "post_query", lambda url, query: asked.append(url) or b"")
    with pytest.raises(SystemExit) as refused:
        freeze_in(repo, r.run_id, "rise")
    assert refused.value.code == (
        "openssl could not write the timestamp request (illegal hex digit), so no TSA was asked "
        "and nothing was stamped: check the openssl in the PATH (it comes with `nix develop`)"
    )
    assert asked == [] and git_log(repo) == ["init"] and not (repo / freeze.FROZEN).exists()
    assert trials.read().events == events


@pytest.mark.parametrize("committed", [True, False], ids=["after-commit", "before-commit"])
def test_an_interrupted_commit_never_removes_what_git_has(
    repo: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    # Mejora Continua, run 35: un Ctrl-C justo al acabar `git commit` borraba del árbol los
    # archivos que ese commit acababa de guardar. Antes del commit, sí se quitan: el siguiente
    # intento diría que el árbol tiene cambios.
    git = freeze.git
    head = git("rev-parse", "HEAD", repo=repo)

    def interrupted(*args: str, repo: Path) -> str:
        if args[0] == "commit":
            if committed:
                git(*args, repo=repo)
            raise KeyboardInterrupt
        return git(*args, repo=repo)

    monkeypatch.setattr(freeze, "git", interrupted)
    path = repo / freeze.FROZEN / "x.json"
    stamp = timestamp.stamp_path(path, "digicert")
    with pytest.raises(KeyboardInterrupt):
        freeze.commit_files(repo, {path: b"{}", stamp: b"stamp"}, "congela x", head)
    if committed:
        assert git_log(repo) == ["congela x", "init"]
        assert path.read_bytes() == b"{}" and stamp.read_bytes() == b"stamp"
    else:
        assert git_log(repo) == ["init"] and not path.exists() and not stamp.exists()
    assert git("status", "--porcelain", repo=repo) == ""


@pytest.mark.parametrize("case", ["moved", "unreadable", "committed"])
def test_a_failed_commit_after_head_moved_says_what_is_left_and_what_to_do(
    repo: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Revisor de la ronda del sello, m-2: si HEAD se movió entre medias o no se puede leer, los
    # archivos no se borran (podrían estar en un commit), y el mensaje ya no dice "nothing
    # frozen": dice qué queda añadido y qué hacer.
    git = freeze.git
    head = git("rev-parse", "HEAD", repo=repo)
    broken: list[bool] = []
    other = repo / "other"

    def failing(*args: str, repo: Path) -> str:
        if args[0] == "commit":
            if case == "committed":
                git(*args, repo=repo)  # git falla después de hacer el commit
            elif case == "moved":
                other.write_text("x")
                git("add", "other", repo=repo)
                git("commit", "-q", "-m", "other", "--", "other", repo=repo)  # otro proceso
            broken.append(True)
            raise subprocess.CalledProcessError(1, ["git", *args], stderr="error: boom\n")
        if args[0] == "rev-parse" and broken and case == "unreadable":
            raise subprocess.CalledProcessError(128, ["git", *args], stderr="fatal: x")
        return git(*args, repo=repo)

    monkeypatch.setattr(freeze, "git", failing)
    path = repo / freeze.FROZEN / "x.json"
    stamp = timestamp.stamp_path(path, "digicert")
    with pytest.raises(SystemExit) as refused:
        freeze.commit_files(repo, {path: b"{}", stamp: b"stamp"}, "congela x", head)
    files = f"{freeze.FROZEN}/x.json {freeze.FROZEN}/x.digicert.tsr"
    assert path.read_bytes() == b"{}" and stamp.read_bytes() == b"stamp"
    if case == "committed":
        assert refused.value.code == (
            f"git commit failed (error: boom), but HEAD moved meanwhile and already has {files} "
            "as written: it is probably this freeze, committed without its freeze event in the "
            "registry. Run `python -m cayiforge.backtest freeze --recover x`: it checks that the "
            "commit is this freeze alone, reverts it and freezes again"
        )
        assert git("status", "--porcelain", repo=repo) == ""
        return
    why = "HEAD moved meanwhile" if case == "moved" else "HEAD could not be read afterwards"
    assert refused.value.code == (
        f"git commit failed (error: boom), and {why}, so {files} were left written and added "
        "(deleting them could lose a commit). Look at `git log`: if the last commit is not this "
        f"freeze, run `git rm --cached -- {files}` and delete them"
    )
    assert sorted(git("status", "--porcelain", repo=repo).splitlines()) == [
        f"A  {freeze.FROZEN}/x.digicert.tsr",
        f"A  {freeze.FROZEN}/x.json",
    ]


def test_head_moving_while_stamping_freezes_nothing(
    tmp_path: Path, repo: Path, local_tsa: LocalTsa
) -> None:
    # Revisor del paso 1, M-1: otro commit en main mientras se esperaba a la TSA dejaba una
    # congelada cuyo commit no se sienta sobre el que apunta, que la incubación rechaza siempre.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    events = trials.read().events

    def post(url: str, query: bytes) -> bytes:
        if git_log(repo)[0] == "init":  # otro proceso commitea mientras se sella
            git(repo, "commit", "-q", "--allow-empty", "-m", "otro proceso")
        return local_tsa.post(url, query)

    with pytest.raises(SystemExit, match=r"HEAD moved while stamping \([0-9a-f]{12} to "):
        freeze_in(repo, r.run_id, "rise", post)
    assert git_log(repo) == ["otro proceso", "init"] and not (repo / freeze.FROZEN).exists()
    assert trials.read().events == events
    assert len(timestamp.require(freeze_in(repo, r.run_id, "rise"), trials.location())) == 2


def test_a_run_recorded_while_stamping_does_not_stop_the_incubation(
    tmp_path: Path, repo: Path, local_tsa: LocalTsa
) -> None:
    # Lo legítimo de M-2 (revisor del paso 1): el panel o un carril lanzan un backtest mientras
    # `freeze` espera a la TSA. Su launch y su result quedan entre la cabeza que apunta la
    # congelada y su evento, con fecha de segundos alrededor del sello (que va en segundos
    # enteros): la incubación la acepta.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    ran: list[str] = []

    def post(url: str, query: bytes) -> bytes:
        if not ran:
            ran.append(runner.run(slow(tmp_path / "catalog")).run_id)
        return local_tsa.post(url, query)

    path = freeze_in(repo, r.run_id, "rise", post)
    log = trials.read()
    start = log.hashes.index(json.loads(path.read_text())["registry_head"]) + 1
    between = [(e["event"], e.get("run_id")) for e in log.events[start:]]
    assert between == [("launch", ran[0]), ("result", ran[0]), ("freeze", r.run_id)]
    stamped = max(s.time for s in timestamp.stamps(path)[0])
    gaps = [pd.Timestamp(e["at"]) - stamped for e in log.events[start:]]
    assert max(gaps) < pd.Timedelta(seconds=30) < timestamp.LATE
    assert len(timestamp.require(path, trials.location())) == 2


@pytest.mark.parametrize("case", ["late-event", "clock-ahead"])
def test_a_freeze_its_incubation_would_refuse_by_its_dates_freezes_nothing(
    tmp_path: Path, repo: Path, local_tsa: LocalTsa, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Con un evento apuntado mientras sella con fecha de más de `timestamp.LATE` tras el sello, o
    # con este reloj así de adelantado, la incubación la rechazaría siempre (`backdated`): se
    # niega antes de escribir nada.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    events = trials.read().events
    noted: list[bool] = []

    def post(url: str, query: bytes) -> bytes:
        if case == "late-event" and not noted:
            at = pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=1)
            trials.append({"event": "note", "at": at.isoformat()})
            noted.append(True)
        return local_tsa.post(url, query)

    if case == "clock-ahead":
        monkeypatch.setattr(timestamp, "LATE", pd.Timedelta(minutes=-10))  # el reloj, 10 min antes
        refused = r"the clock of this machine \(.*\) is more than -10 minutes after the latest"
    else:
        refused = r"line \d+ of the registry, recorded while stamping, is dated .* more than 10 "
    with pytest.raises(SystemExit, match=refused) as caught:
        freeze_in(repo, r.run_id, "rise", post)
    assert "so its incubation would refuse it (`timestamp.backdated`): nothing frozen" in str(
        caught.value.code
    )
    assert git_log(repo) == ["init"] and not (repo / freeze.FROZEN).exists()
    assert [e["event"] for e in trials.read().events[len(events) :]] == ["note"] * len(noted)


def test_a_freeze_its_incubation_would_refuse_is_said_loud(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    # La ventana que queda: otro commit entre el de `freeze` y leer HEAD para su evento. Ya está
    # congelada y con su evento; lo dice al acabar, no al arrancar la incubación.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    commit_files = freeze.commit_files

    def then_another(repo: Path, files: dict[Path, bytes], message: str, parent: str) -> None:
        commit_files(repo, files, message, parent)
        git(repo, "commit", "-q", "--allow-empty", "-m", "otro proceso")

    monkeypatch.setattr(freeze, "commit_files", then_another)
    capsys.readouterr()
    path = freeze_in(repo, r.run_id, "rise")
    said = capsys.readouterr().err.splitlines()[-1]
    assert said.startswith(
        f"ERROR: {path.stem} is frozen, with its event, but its incubation would refuse it: the "
        f"commit of the freeze of {path.stem} ("
    )
    assert trials.read().events[-1]["event"] == "freeze"


def test_the_cli_freezes_a_run_with_a_name(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(freeze, "freeze", lambda *args: calls.append(args) or Path("f.json"))
    # Y después, su banda (Inc-8 = a, la forma (ii); tests/test_incubate.py).
    monkeypatch.setattr(cli, "band_after", lambda frozen: calls.append((frozen,)))
    monkeypatch.setattr(sys, "argv", ["cli", "freeze", "r1", "--name", "x"])
    cli.main()
    assert calls == [("r1", "x"), (Path("f.json"),)]
    # Ya no hay `freeze stamp`: el sello va con la congelada, o no se congela.
    for wrong in (["freeze", "r1"], ["freeze", "stamp", "x"]):
        monkeypatch.setattr(sys, "argv", ["cli", *wrong])
        with pytest.raises(SystemExit):
            cli.main()
    assert calls == [("r1", "x"), (Path("f.json"),)]


def test_the_cli_recovers_an_orphan(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Con `python -m cayiforge.backtest freeze` desde Cli-1: su __main__.py ya no está en el hash
    # del simulador, y añadirle una opción no lo mueve.
    calls: list[str] = []
    monkeypatch.setattr(freeze, "recover", lambda name: calls.append(name) or Path("f.json"))
    monkeypatch.setattr(freeze, "freeze", lambda *args: calls.append("freeze") or "")
    monkeypatch.setattr(cli, "band_after", lambda frozen: calls.append(f"band of {frozen}"))
    cli.main(["freeze", "--recover", "x"])
    assert calls == ["x", "band of f.json"]
    assert timestamp.RECOVER == "python -m cayiforge.backtest freeze --recover"
    # O un run con su nombre, o --recover; nunca las dos, ni ninguna.
    for wrong, said in [
        ([], "one of the arguments run_id --recover is required"),
        (["r1"], "the following arguments are required: --name"),
        (["--recover"], "argument --recover: expected one argument"),
        (["--name", "x"], "one of the arguments run_id --recover is required"),
        (["--recover", "x", "--name", "y"], "argument --name: not allowed with argument --recover"),
        (["r1", "--recover", "x"], "argument --recover: not allowed with argument run_id"),
    ]:
        with pytest.raises(SystemExit) as refused:
            cli.main(["freeze", *wrong])
        err = capsys.readouterr().err
        assert refused.value.code == 2 and said in err
        assert err.startswith(  # las dos vías (revisor de Cli-1, m-3)
            "usage: python -m cayiforge.backtest freeze run_id --name NAME\n"
            "       python -m cayiforge.backtest freeze --recover ID\n"
        )
    assert calls == ["x", "band of f.json"]
    assert not simulator.is_simulator(Path(cli.__file__).relative_to(store.REPO).as_posix())


def test_the_old_recover_command_fails_and_says_the_new_one(tmp_path: Path) -> None:
    # Hasta Cli-1 era `python -m cayiforge.backtest.freeze --recover`: copiado de un mensaje viejo,
    # no puede salir con 0 sin hacer nada, ni hacer nada más que decir el nuevo.
    old = subprocess.run(
        [sys.executable, "-m", "cayiforge.backtest.freeze", "--recover", "x"],
        cwd=tmp_path,
        env=os.environ | {trials.ENV: str(tmp_path / "trials")},
        capture_output=True,
        text=True,
    )
    assert old.returncode != 0 and old.stdout == ""
    assert old.stderr == "moved: run `python -m cayiforge.backtest freeze --recover <id>`\n"
    assert timestamp.RECOVER in old.stderr
    assert list(tmp_path.iterdir()) == []  # ni registro ni nada


def test_the_cli_says_how_to_go_on_after_a_ctrl_c_and_exits_with_130(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Revisor-b del paso 0, m-5: lo último que se ve es cómo seguir, sin traceback encima.
    def cut(name: str, note: str | None) -> None:
        exc = KeyboardInterrupt()
        if note:
            exc.add_note(note)
        raise exc

    for note, said in [
        ("rise was reverted (abc), but …", "rise was reverted (abc), but …"),
        (None, "--recover x was interrupted before reverting anything: nothing reverted"),
    ]:
        monkeypatch.setattr(freeze, "recover", lambda name, note=note: cut(name, note))
        with pytest.raises(SystemExit) as exited:
            cli.main(["freeze", "--recover", "x"])
        assert exited.value.code == 130 and capsys.readouterr().err == f"{said}\n"


def test_a_revert_cut_short_is_undone(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Un Ctrl-C a medias del `git revert` (con los borrados preparados y sin commit): lo deshace
    # y lo dice en la nota que enseña la línea de comandos (revisor-b del paso 0, m-5 y M-B).
    _, path = orphan_in(tmp_path, repo, monkeypatch)
    head, real = git(repo, "rev-parse", "HEAD"), freeze.git

    def cut(*args: str, repo: Path) -> str:
        if args[0] == "revert" and "--abort" not in args:
            real("revert", "--no-commit", head, repo=repo)
            raise KeyboardInterrupt
        return real(*args, repo=repo)

    with monkeypatch.context() as m:
        m.setattr(freeze, "git", cut)
        with pytest.raises(KeyboardInterrupt) as interrupted:
            recover_in(repo, path.stem)
    assert interrupted.value.__notes__ == [
        f"git revert {head[:12]} was cut short (KeyboardInterrupt): nothing reverted, tree restored"
    ]
    assert git(repo, "rev-parse", "HEAD") == head and path.exists()
    assert git(repo, "status", "--porcelain") == ""


def git(repo: Path, *args: str) -> str:
    """Ejecuta git en `repo` y devuelve su salida."""
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                         check=True)  # fmt: skip
    return out.stdout.strip()


def orphan_in(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, also: str | None = None
) -> tuple[str, Path]:
    """Congela `rising` en `repo` cortando `freeze` entre su commit y su evento: una huérfana.

    Como un Ctrl-C justo al apuntar el evento (Mejora Continua, run 35).

    :param also: otro archivo, vacío, que entra en el mismo commit.
    :returns: su run y su archivo.
    """
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    append, commit_files = trials.append, freeze.commit_files

    def cut(event: dict, root: Path | None = None) -> dict:
        if event["event"] == "freeze":
            raise KeyboardInterrupt
        return append(event, root)

    def with_also(repo: Path, files: dict[Path, bytes], message: str, parent: str) -> None:
        commit_files(repo, files | ({repo / also: b""} if also else {}), message, parent)

    with monkeypatch.context() as m:
        m.setattr(trials, "append", cut)
        m.setattr(freeze, "commit_files", with_also)
        with pytest.raises(KeyboardInterrupt):
            freeze_in(repo, r.run_id, "rise")
    (path,) = (repo / freeze.FROZEN).glob("*.json")
    assert git_log(repo)[0].startswith(f"congela {path.stem}: ")
    assert timestamp.id_freezes(path.stem, trials.read()) == []
    return r.run_id, path


def recover_in(repo: Path, target: str, post: timestamp.Request | None = None) -> Path:
    """Recupera la huérfana `target` de `repo`, con el registro de los tests y el catálogo del run.

    :param target: lo que se le pasa a `--recover`: su id o su nombre.
    """
    launch = [e for e in trials.read().events if e["event"] == "launch"]
    return freeze.recover(target, repo, trials.location(),
                          launch[-1]["config"]["data"]["catalog"], post)  # fmt: skip


def test_an_orphan_is_named_and_recovered_with_new_stamps_and_a_later_start(
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Cayi, Fz = d: "esto debería hacerlo el programa solo sin IA". La huérfana: en git, sin su
    # evento `freeze`. Volver a congelar y `require` ya no dicen "already frozen" ni "restore it
    # from git", que despistan: dicen el comando que la recupera.
    run_id, path = orphan_in(tmp_path, repo, monkeypatch)
    old, old_stamps = path.read_bytes(), timestamp.stamps(path)[0]
    old_tsr = {t: timestamp.stamp_path(path, t).read_bytes() for t in timestamp.TSAS}
    advice = timestamp.orphan(path)
    assert f"Run `python -m cayiforge.backtest freeze --recover {path.stem}`" in advice
    with pytest.raises(SystemExit, match=re.escape(advice)):
        freeze_in(repo, run_id, "rise")
    with pytest.raises(SystemExit, match=re.escape(advice)):
        timestamp.require(path, trials.location())
    # Si `freeze` ya se negaría con su run, ni revierte: lo comprueba antes, sin contar la huérfana.
    orphaned, head = git_log(repo)[0], git(repo, "rev-parse", "HEAD")
    with monkeypatch.context() as m:
        m.setattr(trials, "simulator_sha256", lambda: "other")
        with pytest.raises(SystemExit, match="was computed with another simulator"):
            recover_in(repo, path.stem)
    assert git(repo, "rev-parse", "HEAD") == head

    events = trials.read().events
    capsys.readouterr()
    again = recover_in(repo, "rise")  # con su nombre: es la única huérfana que lo lleva
    said = capsys.readouterr().out
    assert git_log(repo)[1:4] == [f'Revert "{orphaned}"', orphaned, "init"]
    assert git_log(repo)[0].startswith(f"congela {again.stem}: ")
    assert git(repo, "status", "--porcelain") == ""
    # La misma prueba con el mismo nombre y un id nuevo, y otra hora de
    # congelar: otro sha256, sellos nuevos.
    assert again != path and not path.exists()
    assert re.fullmatch(r"[0-9]{8}-[0-9]{6}-rise-[0-9a-f]{4}", again.stem)
    frozen = json.loads(again.read_text())
    assert (frozen["run_id"], frozen["id"], frozen["name"]) == (run_id, again.stem, "rise")
    assert again.read_bytes() != old
    assert all(timestamp.stamp_path(again, t).read_bytes() != old_tsr[t] for t in old_tsr)
    (event,) = trials.read().events[len(events) :]
    assert event["event"] == "freeze" and event["sha256"] == timestamp.sha256(again.read_bytes())
    assert (event["id"], event["name"]) == (again.stem, "rise")
    new_stamps = timestamp.require(again, trials.location())
    assert [s.tsa for s in new_stamps] == [s.tsa for s in old_stamps]
    assert all(n.time >= o.time for n, o in zip(new_stamps, old_stamps, strict=True))
    bar = frozen["config"]["data"]["bar"]
    first = timestamp.first_bar(new_stamps, bar)
    assert first >= timestamp.first_bar(old_stamps, bar)
    # Al acabar lo dice (revisor del paso 0, m-7).
    reverted = git(repo, "rev-parse", "HEAD~1")[:12]
    assert said == (
        f"reverted {reverted}, frozen again as {freeze.FROZEN}/{again.stem}.json, first bar "
        f"closes {first:%Y-%m-%d %H:%M} UTC\n"
    )
    # Con su evento apuntado ya no es una huérfana: se niega, y no revierte nada.
    head = git(repo, "rev-parse", "HEAD")
    refused = f"the registry has the freeze of {again.stem}: it is not an orphan"
    with pytest.raises(SystemExit, match=refused):
        recover_in(repo, again.stem)
    # Y la vieja, ya revertida, dice dónde está su run.
    with pytest.raises(SystemExit) as gone:
        recover_in(repo, path.stem)
    assert str(gone.value.code).endswith(
        f"there is nothing to recover. Its run is frozen again as {freeze.FROZEN}/{again.name}"
    )
    assert git(repo, "rev-parse", "HEAD") == head


def test_recover_takes_the_id_or_the_name_of_a_single_orphan(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Cayi, 2026-11-30: el id entero, o el nombre si una sola huérfana lo lleva; con varias se
    # niega y las lista con su id. Sin prefijos.
    _, path = orphan_in(tmp_path, repo, monkeypatch)
    head = git(repo, "rev-parse", "HEAD")
    frozen = json.loads(path.read_text())
    twin = path.with_name("20261130-120000-rise-ab12.json")
    other = {"id": twin.stem, "trial_key": "other-key", "run_id": "20260101-000000-other-0000"}
    twin.write_text(json.dumps(frozen | other))  # de otra prueba, a mano
    git(repo, "add", str(twin))
    git(repo, "commit", "-qm", "otra huérfana a mano")
    with pytest.raises(SystemExit) as two:
        recover_in(repo, "rise")
    assert two.value.code == (
        f"2 orphans are named rise ({twin.stem}, {path.stem}), and only one can keep the name: "
        "revert the others by hand (`git revert` of their commit) and freeze their runs with "
        "another name, then recover that one with `python -m cayiforge.backtest freeze "
        "--recover <id>`. Nothing reverted"
    )
    # Ni con el id de una: `freeze` se negaría por el nombre tras revertirla, así que no revierte
    # (revisor de Fn-1, M-1, P3; `name_taken`: Cayi, Fn-2 = a).
    moved = git(repo, "rev-parse", "HEAD")
    with pytest.raises(SystemExit) as named:
        recover_in(repo, path.stem)
    assert str(named.value.code).startswith(
        f"freezing it again would be refused: {twin.name} has no freeze event in the registry"
    )
    assert str(named.value.code).endswith("; nothing reverted")
    assert git(repo, "rev-parse", "HEAD") == moved and git(repo, "status", "--porcelain") == ""
    for prefix in ("rise-ab12", twin.stem[:15]):  # sin prefijos: un nombre que nadie lleva
        with pytest.raises(SystemExit, match=f"no orphan is named {prefix} in configs/frozen: "):
            recover_in(repo, prefix)
    assert git(repo, "rev-parse", "HEAD") != head  # solo el commit a mano
    git(repo, "reset", "-q", "--keep", head)
    # Con su evento, la del nombre ya no es una huérfana: lo dice.
    trials.append({"event": "freeze", "id": path.stem, "name": "rise"})
    with pytest.raises(SystemExit) as none:
        recover_in(repo, "rise")
    assert none.value.code == (
        f"no orphan is named rise in configs/frozen ({path.stem} has its freeze event): nothing "
        "to recover. A `--recover` cut after reverting gives its id, which is also in the "
        'subject of its revert commit (`git log`: Revert "congela <id>: …"): run it with that id'
    )
    with pytest.raises(SystemExit, match="is neither the id nor the name of a frozen config"):
        recover_in(repo, "../rise")
    assert git(repo, "rev-parse", "HEAD") == head


def test_an_orphan_whose_file_is_not_an_id_gets_no_command(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de Fn-1, m-4, P6: `freeze` siempre escribe `<id>.json`. Una hecha a mano con otro
    # nombre de archivo no da un comando que luego falla, y `--recover` (aquí por su nombre) se
    # niega sin revertir.
    _, path = orphan_in(tmp_path, repo, monkeypatch)
    git(repo, "revert", "--no-edit", "HEAD")
    frozen = json.loads(git(repo, "show", f"HEAD~1:{freeze.FROZEN}/{path.name}"))
    legacy = repo / freeze.FROZEN / "legacy.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps(frozen | {"commit": git(repo, "rev-parse", "HEAD")}))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a mano, sin id en el nombre del archivo")
    said = timestamp.orphan(legacy)
    assert "--recover" not in said and "its file name is not an id" in said
    head = git(repo, "rev-parse", "HEAD")
    with pytest.raises(SystemExit) as refused:
        recover_in(repo, "rise")
    assert refused.value.code == f"{said}; nothing reverted"
    assert git(repo, "rev-parse", "HEAD") == head and legacy.exists()


def test_a_name_cannot_look_like_an_id(repo: Path) -> None:
    with pytest.raises(SystemExit, match="looks like an id"):
        freeze_in(repo, "nope", "20261130-120000-rise")
    freeze.check_name("2026-rise")  # solo con la forma entera de un id
    assert git_log(repo) == ["init"]


def test_a_ctrl_c_after_freezing_it_again_says_it_is_done(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de Cli-1, m-2: un Ctrl-C al leer su primera barra, con todo ya hecho, no puede
    # acabar en el "nothing reverted" de la línea de comandos.
    _, path = orphan_in(tmp_path, repo, monkeypatch)
    events = trials.read().events

    def cut(*_: object) -> pd.Timestamp:
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(timestamp, "first_bar", cut)
        with pytest.raises(KeyboardInterrupt) as interrupted:
            recover_in(repo, path.stem)
    reverted = git(repo, "rev-parse", "HEAD~1")[:12]
    (again,) = (repo / freeze.FROZEN).glob("*.json")
    assert interrupted.value.__notes__ == [
        f"reverted {reverted}, frozen again as {freeze.FROZEN}/{again.name}, with its event; "
        "first bar unknown"
    ]
    (event,) = trials.read().events[len(events) :]
    assert event["event"] == "freeze" and event["sha256"] == timestamp.sha256(again.read_bytes())
    assert git(repo, "status", "--porcelain") == ""


def test_a_refused_freeze_after_the_revert_says_how_to_freeze_it(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sin ningún sello, `freeze` no congela. La huérfana ya está revertida (nunca incubaría), y el
    # mensaje lo dice, con el comando para congelarla cuando vuelvan las TSA.
    run_id, path = orphan_in(tmp_path, repo, monkeypatch)
    orphaned = git_log(repo)[0]
    with pytest.raises(SystemExit) as refused:
        recover_in(repo, path.stem, down)
    assert refused.value.code == (
        f"{path.stem} was reverted ({git(repo, 'rev-parse', 'HEAD')[:12]}), but freezing it again "
        "was refused: no timestamp for rise, so nothing frozen: digicert: timed out; sectigo: "
        "timed out. Try again later. Once that is fixed, freeze it with `python -m "
        f"cayiforge.backtest freeze {run_id} --name rise`"
    )
    assert git_log(repo)[:2] == [f'Revert "{orphaned}"', orphaned] and not path.exists()
    assert git(repo, "status", "--porcelain") == ""
    again = freeze_in(repo, run_id, "rise")
    assert again != path and json.loads(again.read_text())["name"] == "rise"


@pytest.mark.parametrize("cut", ["before-its-commit", "before-its-event"])
def test_a_recover_cut_short_after_the_revert_says_how_to_go_on(
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cut: str,
) -> None:
    # Revisor del paso 0, M-1: un Ctrl-C (o un fallo que no es una negativa) en el `freeze` de
    # `recover` dejaba la huérfana revertida, sin camino del programa. Ahora dice cuál, y lo
    # vuelve a decir el siguiente `recover`.
    run_id, path = orphan_in(tmp_path, repo, monkeypatch)
    orphan = git(repo, "rev-parse", "HEAD")
    capsys.readouterr()
    append = trials.append

    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    def no_event(event: dict, root: Path | None = None) -> dict:
        if event["event"] == "freeze":
            raise KeyboardInterrupt
        return append(event, root)

    with monkeypatch.context() as m:
        if cut == "before-its-commit":
            m.setattr(timestamp, "request", interrupt)
        else:
            m.setattr(trials, "append", no_event)
        with pytest.raises(KeyboardInterrupt) as interrupted:
            recover_in(repo, path.stem)
    err = interrupted.value.__notes__
    assert len(err) == 1 and git(repo, "status", "--porcelain") == ""
    command = f"`python -m cayiforge.backtest freeze {run_id} --name rise`"
    if cut == "before-its-event":
        # `freeze` llegó a commitear: otra huérfana, con otro id, que `recover` recupera.
        reverted = git(repo, "rev-parse", "HEAD~1")[:12]
        (again,) = (repo / freeze.FROZEN).glob("*.json")
        assert again != path
        assert err[-1] == (
            f"{path.stem} was reverted ({reverted}) and frozen again as {again.stem}, but "
            "freezing it again was cut short (KeyboardInterrupt). Run `python -m "
            f"cayiforge.backtest freeze --recover {again.stem}`: it recovers it if its freeze "
            "event was not recorded, and refuses if it was"
        )
        # Relanzado con el id viejo, dice dónde está la nueva y que también es huérfana (revisor
        # de Fn-1, m-2, P4b).
        with pytest.raises(SystemExit) as old:
            recover_in(repo, path.stem)
        assert old.value.code == (
            f"{freeze.FROZEN}/{path.name} does not exist: there is nothing to recover. Its run is "
            f"frozen again as {freeze.FROZEN}/{again.name}, which has no freeze event either: run "
            f"`python -m cayiforge.backtest freeze --recover {again.stem}`"
        )
        last = recover_in(repo, again.stem)
        assert len(timestamp.id_freezes(last.stem, trials.read())) == 1
        assert json.loads(last.read_text())["name"] == "rise"
        return
    reverted = git(repo, "rev-parse", "HEAD")
    assert err[-1] == (
        f"{path.stem} was reverted ({reverted[:12]}), but freezing it again was cut short "
        f"(KeyboardInterrupt). Once that is fixed, freeze it with {command}"
    )
    assert not path.exists()
    # Lanzar `recover` otra vez da el mismo comando, sin revertir nada más.
    with pytest.raises(SystemExit) as again:
        recover_in(repo, path.stem)
    nothing = f"{freeze.FROZEN}/{path.name} does not exist: there is nothing to recover"
    assert again.value.code == (
        f"{nothing}. Its last commit ({reverted[:12]}) reverts the one that added it "
        f"({orphan[:12]}), and the registry has no freeze event of {path.stem}: freeze it with "
        f"{command}"
    )
    assert git(repo, "rev-parse", "HEAD") == reverted
    refrozen = freeze_in(repo, run_id, "rise")
    # Ya congelado otra vez, lo dice en vez del comando.
    with pytest.raises(SystemExit) as found:
        recover_in(repo, path.stem)
    where = f"{freeze.FROZEN}/{refrozen.name}"
    assert found.value.code == f"{nothing}. Its run is frozen again as {where}"
    # Con un evento de su run, y sin su congelada, ya no se sabe qué pasó: sin comando.
    git(repo, "revert", "--no-edit", "HEAD")
    with pytest.raises(SystemExit) as plain:
        recover_in(repo, path.stem)
    assert plain.value.code == nothing


def test_an_earlier_freeze_of_the_same_run_does_not_hide_the_command(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de Fn-1, m-3, P5: A, sana, revertida a mano; su run congelado otra vez y cortado
    # antes del evento (B, huérfana); `--recover` de B cortado antes de commitear. El evento de A
    # es anterior al commit de B: no es "se congeló otra vez", y el comando sale.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    freeze_in(repo, r.run_id, "rise")
    git(repo, "revert", "--no-edit", "HEAD")
    append = trials.append

    def no_event(event: dict, root: Path | None = None) -> dict:
        if event["event"] == "freeze":
            raise KeyboardInterrupt
        return append(event, root)

    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(trials, "append", no_event)
        with pytest.raises(KeyboardInterrupt):
            freeze_in(repo, r.run_id, "rise")
    (b,) = (repo / freeze.FROZEN).glob("*.json")
    orphan = git(repo, "rev-parse", "HEAD")
    with monkeypatch.context() as m:
        m.setattr(timestamp, "request", interrupt)
        with pytest.raises(KeyboardInterrupt):
            recover_in(repo, b.stem)
    with pytest.raises(SystemExit) as again:
        recover_in(repo, b.stem)
    assert again.value.code == (
        f"{freeze.FROZEN}/{b.name} does not exist: there is nothing to recover. Its last commit "
        f"({git(repo, 'rev-parse', 'HEAD')[:12]}) reverts the one that added it ({orphan[:12]}), "
        f"and the registry has no freeze event of {b.stem}: freeze it with `python -m "
        f"cayiforge.backtest freeze {r.run_id} --name rise`"
    )


def test_a_recover_cut_while_reading_its_revert_says_how_to_go_on(
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Revisor-b del paso 0, m-4: un Ctrl-C al leer el commit del revert, ya revertida, también
    # dice cómo seguir (sin el commit, que no llegó a leer).
    run_id, path = orphan_in(tmp_path, repo, monkeypatch)
    real, reverted = freeze.git, []

    def cut(*args: str, repo: Path) -> str:
        if reverted and args == ("rev-parse", "HEAD"):  # el primero tras el revert
            raise KeyboardInterrupt
        out = real(*args, repo=repo)
        if args[0] == "revert":
            reverted.append(out)
        return out

    capsys.readouterr()
    with monkeypatch.context() as m:
        m.setattr(freeze, "git", cut)
        with pytest.raises(KeyboardInterrupt) as interrupted:
            recover_in(repo, path.stem)
    assert interrupted.value.__notes__ == [
        f"{path.stem} was reverted, but freezing it again was cut short (KeyboardInterrupt). "
        "Once that is fixed, freeze it with `python -m cayiforge.backtest freeze "
        f"{run_id} --name rise`"
    ]
    assert git_log(repo)[0].startswith(f'Revert "congela {path.stem}: ')


def test_a_recover_cut_before_freeze_commits_is_not_taken_for_a_new_orphan(
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Revisor-b del paso 0, m-3: que su .json exista no dice que `freeze` commiteara. Cortado con
    # el archivo escrito y sin commit, no manda a `--recover` (que diría "does not exist" tras
    # quitarlo): da el comando de `freeze` y dice que antes hay que quitarlo.
    run_id, path = orphan_in(tmp_path, repo, monkeypatch)
    content = path.read_bytes()

    def written_and_cut(*args: object, **kwargs: object) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        raise KeyboardInterrupt

    capsys.readouterr()
    with monkeypatch.context() as m:
        m.setattr(freeze, "freeze", written_and_cut)
        with pytest.raises(KeyboardInterrupt) as interrupted:
            recover_in(repo, path.stem)
    reverted = git(repo, "rev-parse", "HEAD")[:12]
    assert interrupted.value.__notes__ == [
        f"{path.stem} was reverted ({reverted}), but freezing it again was cut short "
        f"(KeyboardInterrupt). Once that is fixed, freeze it with `python -m cayiforge.backtest "
        f"freeze {run_id} --name rise` ({freeze.FROZEN}/{path.name} is still in the tree, not "
        "committed: look at `git status` and delete it first)"
    ]


def test_the_registry_refusal_names_an_inherited_git_dir(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor-b del paso 0, m-6: con un GIT_DIR ajeno, el registro sale de otro repo, y el
    # mensaje no puede culpar solo a CAYIFORGE_TRIALS.
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    with pytest.raises(SystemExit) as plain:
        freeze.check_where(repo, None)
    assert f"({trials.ENV}): freeze only judges" in str(plain.value.code)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    with pytest.raises(SystemExit) as refused:
        freeze.check_where(repo, None)
    assert (
        f"({trials.ENV}; GIT_DIR={other / '.git'} is set, so git looks at that repo: unset it): "
        "freeze only judges with the common one"
    ) in str(refused.value.code)


def test_only_a_real_revert_of_the_orphan_gets_the_freeze_command(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor-b del paso 0, m-2: el mensaje "This reverts commit" se escribe a mano. Hace falta
    # además que el commit borre el .json y que lo de antes sea lo que añadió el revertido.
    run_id, path = orphan_in(tmp_path, repo, monkeypatch)
    rel, orphan = f"{freeze.FROZEN}/{path.name}", git(repo, "rev-parse", "HEAD")
    nothing = f"{rel} does not exist: there is nothing to recover"
    path.write_text(path.read_text().replace(run_id, "20260101-000000-other-0000"))
    git(repo, "commit", "-qam", "a mano")
    git(repo, "rm", "-q", "-r", str(freeze.FROZEN))
    git(repo, "commit", "-qm", f'Revert "congela {path.stem}"\n\nThis reverts commit {orphan}.')
    with pytest.raises(SystemExit) as edited:
        recover_in(repo, path.stem)
    assert edited.value.code == nothing
    # Revert, Reapply y Revert: el último revierte el Reapply, que es el que la añadió.
    git(repo, "checkout", "-q", "-B", "main", orphan)
    git(repo, "revert", "--no-edit", "HEAD")
    git(repo, "revert", "--no-edit", "HEAD")
    reapply = git(repo, "rev-parse", "HEAD")
    git(repo, "revert", "--no-edit", "HEAD")
    assert git_log(repo)[1].startswith(f'Reapply "congela {path.stem}: ')
    with pytest.raises(SystemExit) as again:
        recover_in(repo, path.stem)
    assert again.value.code == (
        f"{nothing}. Its last commit ({git(repo, 'rev-parse', 'HEAD')[:12]}) reverts the one "
        f"that added it ({reapply[:12]}), and the registry has no freeze event of {path.stem}: "
        f"freeze it with `python -m cayiforge.backtest freeze {run_id} --name rise`"
    )


def test_recover_and_freeze_ignore_the_git_variables_they_inherit(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del paso 0, m-4: lanzados desde un hook, heredan su GIT_DIR, su GIT_INDEX_FILE y
    # su GIT_AUTHOR_DATE. Con ellos, git miraría, revertiría y commitearía en otro repo.
    run_id, path = orphan_in(tmp_path, repo, monkeypatch)
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", "-b", "main", str(other)], check=True)
    git(other, "commit", "-q", "--allow-empty", "-m", "other")
    before = git(other, "rev-parse", "HEAD")
    with monkeypatch.context() as m:
        m.setenv("GIT_DIR", str(other / ".git"))
        m.setenv("GIT_WORK_TREE", str(other))
        m.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
        m.setenv("GIT_AUTHOR_DATE", "2001-01-01T00:00:00+00:00")
        again = recover_in(repo, path.stem)
    assert git(other, "rev-parse", "HEAD") == before and git(other, "status", "--porcelain") == ""
    log = git_log(repo)
    assert log[0].startswith(f"congela {again.stem}: ")
    assert log[1].startswith(f'Revert "congela {path.stem}: ')
    assert git(repo, "log", "-1", "--format=%ad", "--date=format:%Y") != "2001"
    assert git(repo, "status", "--porcelain") == ""
    assert json.loads(again.read_text())["run_id"] == run_id


def test_a_revert_that_cannot_commit_leaves_the_tree_as_it_was(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor-b del paso 0, M-B: con una firma que falla, `git revert` deja los borrados
    # preparados y sin REVERT_HEAD. Commitearlos dejaría la huérfana revertida sin congelar.
    _, path = orphan_in(tmp_path, repo, monkeypatch)
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "config", "commit.gpgsign", "true")
    git(repo, "config", "gpg.program", "/bin/false")
    with pytest.raises(SystemExit) as failed:
        recover_in(repo, path.stem)
    assert str(failed.value.code).startswith(f"git revert {head[:12]} failed (")
    assert str(failed.value.code).endswith("): nothing reverted, tree restored")
    assert git(repo, "rev-parse", "HEAD") == head and path.exists()
    assert git(repo, "status", "--porcelain") == ""
    git(repo, "config", "--unset", "commit.gpgsign")
    # Sin identidad, se niega antes de revertir, y `freeze` antes de pedir los sellos.
    git(repo, "config", "user.useConfigOnly", "true")
    git(repo, "config", "--unset", "user.name")
    git(repo, "config", "--unset", "user.email")
    with pytest.raises(SystemExit, match=r"git has no identity .*, nothing reverted$"):
        recover_in(repo, path.stem)
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == ""

    def no_stamps(*args: object, **kwargs: object) -> None:
        raise AssertionError("stamps requested")

    git(repo, "rm", "-q", "-r", str(freeze.FROZEN))
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fuera")
    monkeypatch.setattr(timestamp, "request", no_stamps)
    run_id = json.loads(git(repo, "show", f"{head}:{freeze.FROZEN}/{path.name}"))["run_id"]
    with pytest.raises(SystemExit, match=r"git has no identity .*, nothing frozen$"):
        freeze_in(repo, run_id, "other")


@pytest.mark.parametrize(
    "case", ["edited", "dirty", "not-in-head", "with-other-files", "re-added", "touched-later"]
)
def test_recover_refuses_what_is_not_an_orphan_and_reverts_nothing(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # En cualquier caso ambiguo se niega y dice por qué: revertir podría deshacer
    # lo que no es suyo.
    refused = ""
    if case == "edited":
        # El retoque: con su evento, y otro sha256. Lo que vale es lo de git.
        runner.run(slow(tmp_path / "catalog"))
        run_id = runner.run(rising(tmp_path / "catalog")).run_id
        path = freeze_in(repo, run_id, "rise")
        path.write_text(path.read_text().replace('"registry": "trials"', '"registry":  "trials"'))
        git(repo, "commit", "-qam", "a mano")
        retouched = (
            f"{path.name} is not what `freeze` wrote: the registry has a freeze of {path.stem} "
            "with another sha256 (edited after freezing). Restore it from git"
        )
        for refuse in (lambda: freeze_in(repo, run_id, "rise"),
                       lambda: timestamp.require(path, trials.location())):  # fmt: skip
            with pytest.raises(SystemExit, match=re.escape(retouched)):
                refuse()
        refused = f"{retouched}; it is not an orphan, nothing reverted"
    else:
        also = "other.py" if case == "with-other-files" else None
        _, path = orphan_in(tmp_path, repo, monkeypatch, also)
    rel = f"{freeze.FROZEN}/{path.name}"
    if case == "dirty":
        (repo / "x.py").write_text("")
        refused = "the tree has changes: commit them before recovering, nothing reverted"
    elif case == "not-in-head":
        # Fuera de git, pero en el árbol: HEAD no tiene el commit que la congeló.
        git(repo, "rm", "-q", "--cached", "-r", str(freeze.FROZEN))
        (repo / ".git" / "info" / "exclude").write_text(f"{freeze.FROZEN}/\n")
        git(repo, "commit", "-qm", "fuera de git")
        refused = f"HEAD does not contain the commit that added {rel}: nothing reverted"
    elif case == "with-other-files":
        # Sobre el commit que apunta, pero con algo más: revertirlo lo desharía también.
        refused = f"{git(repo, 'rev-parse', 'HEAD')[:12]}) also changes other.py: it is not its"
    elif case == "re-added":
        # Quitada y añadida otra vez en otro commit (otro proceso commiteó el índice con ella).
        added = git_files(repo)
        git(repo, "rm", "-q", "--cached", "-r", str(freeze.FROZEN))
        git(repo, "commit", "-qm", "fuera")
        git(repo, "add", *added)
        git(repo, "commit", "-qm", "otro proceso")
        refused = "does not sit right on the commit it records"
    elif case == "touched-later":
        timestamp.stamp_path(path, "sectigo").unlink()
        git(repo, "commit", "-qam", "sin un sello")
        refused = f"later commits touch {path.stem} ("
    assert refused, case
    head = git(repo, "rev-parse", "HEAD")
    with pytest.raises(SystemExit, match=re.escape(refused)):
        recover_in(repo, path.stem)
    assert git(repo, "rev-parse", "HEAD") == head and path.exists()


def test_the_frozen_file_carries_the_rules_of_its_incubation(tmp_path: Path, repo: Path) -> None:
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    # 1h no tiene duración propia: la de por defecto, y lo dice.
    rules = json.loads(freeze_in(repo, r.run_id, "rise").read_text())["incubation"]
    assert (rules["days"], rules["days_from"]) == (182, "default")
    # La banda, con los datos y el simulador de la propia congelada, y el percentil pesimista: el
    # que suspende más, y el que abre más revisiones.
    assert rules["reference"] == {
        "from": "catalog_start", "every_days": 7, "days": 182,
        "instrument": r.config.data.instrument, "catalog": "data/catalog",
        "simulator_sha256": trials.simulator_sha256(),
        "percentile_method": {
            "total_return_p5": "higher", "drawdown_depth_p95": "lower", "total_return_p95": "lower"
        },
    }  # fmt: skip
    assert rules["instrument"] == "BTC-USD-PERP.HYPERLIQUID" != r.config.data.instrument
    # Una cola, y solo el drawdown suspende antes de tiempo.
    assert [(f["metric"], f["early"]) for f in rules["fail"]] == [
        ("total_return", False), ("max_drawdown", True)
    ]  # fmt: skip
    assert rules["review"] == [{"metric": "total_return", "above_percentile": 95}]
    # Ver-1 = a: manda el veredicto con las reglas de Hyperliquid selladas; las
    # cifras con las de hoy, secundarias. Sellado: no se elige después de ver cuál sale bien.
    assert rules["verdicts"] == {"primary": "sealed_rules", "secondary": "current_rules"}
    # La regla de huecos va sellada con el resto: 2 % de los minutos de 182 días, 5241.6, y manda
    # el entero de abajo. Cada minuto, una sola clase, por el origen de su vela en el catálogo.
    assert rules["gaps"] == {
        "unit": "1m", "instrument": "BTC-USD-PERP.HYPERLIQUID", "counted_over": "calendar",
        "minutes_opening_in": "[start, start + days)",
        "classified_by": "catalog_bar_source",
        "classes": {
            "missing": "gap", "reconstructed": "gap", "official": "clean", "recorded": "clean"
        },
        "otherwise": "gap",  # lo que no cabe en ninguna (revisor del paso 2 de la incubación, m-3)
        "max_share": 0.02, "max_gap_minutes": 5241,
        "above_max": "void", "early": False, "void_never_passes": True, "fail_outranks_void": True,
    }  # fmt: skip


def test_freeze_says_when_the_rules_it_seals_were_last_measured(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Med-1 = a: al congelar, solo un aviso con la fecha de `measured` de la
    # fila en vigor. La congelada ata 182 días a esas reglas.
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    capsys.readouterr()
    assert freeze_in(repo, r.run_id, "rise").exists()
    today = hl_rules.current()
    assert (
        f"warning: the Hyperliquid rules in force (since {today['since']}) were last measured on "
        f"{today['measured']}, "
    ) in capsys.readouterr().err
    at = pd.Timestamp("2026-12-17 23:59", tz="UTC")
    row = today | {"since": "2025-05-05", "measured": "2026-12-10"}
    assert freeze.measured(row, at).startswith(
        "the Hyperliquid rules in force (since 2025-05-05) were last measured on 2026-12-10, 7 "
        "days ago: its incubation is sealed with them"
    )
    assert ", 1 day ago: " in freeze.measured(row | {"measured": "2026-12-16"}, at)
    assert ", today: " in freeze.measured(row | {"measured": "2026-12-17"}, at)
    # Uno futuro no lo deja la tabla; si llegara, no diría "today" (revisor de la tanda B, m-3).
    assert ", in the future: " in freeze.measured(row | {"measured": "2026-12-18"}, at)


def test_the_gap_limit_is_whole_minutes_rounded_down() -> None:
    # Con enteros: 7 días son 201.6 minutos de tope, y 1 día, 28.8. El tope que manda nunca es un
    # flotante (`max_share`, informativa, sí).
    for days, limit in [(182, 5241), (7, 201), (1, 28), (50, 1440)]:
        rule = freeze.gap_rule(days)
        assert rule["max_gap_minutes"] == limit and type(rule["max_gap_minutes"]) is int, days
    rules = freeze.incubation({"bar": "4h", "instrument": "x"}, "sim")
    assert rules["gaps"] == freeze.gap_rule(rules["days"])


def test_the_decided_incubations() -> None:
    # Días de calendario, iguales en todo intervalo: la temporalidad no entra en la prueba.
    for bar in ("15m", "4h"):
        rules = freeze.incubation({"bar": bar, "instrument": "BTCUSDT-PERP.BINANCE"}, "sim")
        assert (rules["days"], rules["days_from"]) == (182, "decided")


def test_freeze_refuses_a_family_with_a_failed_simulation_not_repeated(tmp_path: Path) -> None:
    r = runner.run(rising(tmp_path / "catalog"))
    log = trials.read()
    judged = judge.families(log)
    trial, family = freeze.candidate(log, r.run_id, trials.location(), judged)
    catalog = Path(r.config.data.catalog)

    def failures() -> freeze.Check:
        checks = freeze.trial_checks(
            trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
        )
        return next(c for c in checks if c.code == "failures")

    assert failures().passed
    family.unrepeated = ["20261121-000000-x-err", "20261121-000001-x-err"]
    failed = failures()
    assert not failed.passed
    assert failed.text.startswith("20261121-000000-x-err and 1 more of family test failed")
    # Dice cómo se desbloquea: relanzar esa config, aunque la estrategia haya cambiado.
    assert "launch the same config again in this family" in failed.text
    assert "with whatever strategy code" in failed.text
    # Y que compara los días que corrió, no los pedidos, y qué hacer si el catálogo ha crecido,
    # sin jerga interna.
    assert "a result on the same days clears it" in failed.text
    assert "on the catalog of the failure or on the real one" in failed.text
    assert "not the requested start and end, which are not compared" in failed.text
    assert "set start and end to that window" in failed.text
    assert "recorded without its window clears with the same trial (" in failed.text
    assert "or with the config exactly as requested if it requests both start" in failed.text
    assert "recorded without its phase" in failed.text
    assert "Err-" not in failed.text


def test_freeze_refuses_a_run_with_limits_canceled_for_margin(tmp_path: Path) -> None:
    # 19b-1 = a: un run con límites canceladas por margen al llenarse no se
    # congela, como con los rechazos, hasta medir en testnet qué margen cuenta Hyperliquid al
    # llenar. El grid por defecto en cross a 2x que baja por su rango tiene una (test_margin.py).
    cfg = run_config(make_catalog(tmp_path / "catalog", GRID_PATHS["fall"]), 2, 1)
    params = {"lower": 9_000.0, "upper": 11_000.0, "levels": 20}
    cfg = dataclasses.replace(
        cfg, strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params)
    )
    # En otro proceso, como un run de verdad (test_freeze_refuses_a_run_that_stopped_for_a_margin…).
    saved = tmp_path / "config.json"
    saved.write_text(json.dumps(cfg.to_dict()))
    code = "import sys; from cayiforge.backtest import config, runner; "
    code += "runner.run(config.load(sys.argv[1]))"
    subprocess.run([sys.executable, "-c", code, str(saved)], check=True, capture_output=True)
    log = trials.read()
    (result,) = [e for e in log.events if e["event"] == "result"]
    assert (result["status"], result["orders_margin_canceled"]) == ("ok", 1)
    judged = judge.families(log)
    trial, family = freeze.candidate(log, result["run_id"], trials.location(), judged)
    catalog = Path(cfg.data.catalog)

    def canceled_check(trial: judge.Trial) -> freeze.Check:
        checks = freeze.trial_checks(
            trial, family, judged, catalog, trials.simulator_sha256(), {}, demos=launched_demos()
        )
        (found,) = [c for c in checks if c.code == "margin_canceled"]
        return found

    found = canceled_check(trial)
    assert not found.passed
    assert found.text == (
        f"{result['run_id']} had 1 limit order canceled for insufficient margin when it went "
        "to fill (orders_margin_canceled): the margin Hyperliquid counts at that moment is not "
        "measured yet, so it cannot be frozen until it is measured on testnet (docs/live.md)"
    )
    # En plural, concuerda.
    two = trial.result | {"orders_margin_canceled": 2}
    found = canceled_check(dataclasses.replace(trial, result=two))
    assert not found.passed
    assert "had 2 limit orders canceled for insufficient margin when they went" in found.text
    # Un resultado de antes de apuntar la cifra tampoco: hay que repetirlo.
    older = {k: v for k, v in trial.result.items() if k != "orders_margin_canceled"}
    found = canceled_check(dataclasses.replace(trial, result=older))
    assert not found.passed and "does not say whether limits were canceled" in found.text
    # Y sin ninguna, pasa.
    found = canceled_check(dataclasses.replace(trial, result=older | {"orders_margin_canceled": 0}))
    assert found.passed and found.text == "No order canceled for margin"


def first_and_event(tmp_path: Path, repo: Path) -> tuple[runner.Result, Path, dict]:
    """Congela la prueba de `rising` como "rise": su run, su .json y su evento `freeze`."""
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    path = freeze_in(repo, r.run_id, "rise")
    return r, path, trials.read().events[-1]


def test_a_trial_with_no_verdict_by_gaps_is_frozen_again_with_its_attempt_sealed(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inc-10 = a': tras un `void` (un fallo del grabador, no de la estrategia) la misma prueba se
    # congela otra vez, con otro id y otro nombre, y lleva sellado el intento sin veredicto.
    windows_over(monkeypatch)  # el reloj es el de verdad, y la ventana acaba dentro de 186 días
    root = trials.location()
    r, first, event = first_and_event(tmp_path, repo)
    sealed = json.loads(first.read_text())
    assert sealed["previous_attempts"] == [] and sealed["incubation_head"] is None
    assert list(sealed)[-3:] == ["incubation_head", "previous_attempts", "incubation"]
    # Arrancada y sin veredicto, sigue congelada: una sola vez.
    start = started(event, checks=1, days=182)
    with pytest.raises(SystemExit, match="this trial is already frozen as rise"):
        freeze_in(repo, r.run_id, "rise-2")
    # Sin veredicto por huecos, ya no cuenta como "ya congelada"; pero sin su veredicto en una foto
    # del registro no hay ancla, y se niega diciendo qué hacer.
    verdict = judged(event, start)
    loose = (
        f"rise ({first.stem}) ended with no verdict (void), but line 4 of {root / chain.LOG} is "
        "in no snapshot of the registry yet: take a snapshot (scripts/snapshot-registry.sh), "
        "and freeze again"
    )
    with pytest.raises(SystemExit, match=re.escape(loose)):
        freeze_in(repo, r.run_id, "rise-2")
    snapshot(repo, root)
    # La que quedó sin veredicto se queda en el árbol con su nombre: la nueva lleva otro (Fn-2 = a).
    taken = (
        f"{r.run_id} is already frozen as rise ({freeze.FROZEN}/{first.stem}.json): a trial is "
        "frozen only once, or again under another name if gaps left its incubation with no "
        "verdict (void)"
    )
    with pytest.raises(SystemExit, match=re.escape(taken)):
        freeze_in(repo, r.run_id, "rise")
    assert len(git_log(repo)) == 2
    second = freeze_in(repo, r.run_id, "rise-2")
    assert first.exists() and second.stem != first.stem and len(git_log(repo)) == 3
    again = json.loads(second.read_text())
    assert again["trial_key"] == sealed["trial_key"] and again["run_id"] == r.run_id
    assert again["incubation_head"] == sha256_of(verdict)
    (attempt,) = again["previous_attempts"]
    assert attempt == {
        "id": first.stem,
        "name": "rise",
        "run_id": r.run_id,
        "frozen_sha256": event["sha256"],
        "freeze_commit": event["commit"],
        "frozen_at": event["at"],
        "ended": "void",
        "start": start["start"],
        "end": start["end"],
        "verdict_at": verdict["at"],
        "verdict_line_sha256": sha256_of(verdict),
        "total_return": -0.1203,
        "max_drawdown": -0.2101,
        "status": "ok",
        "minutes": 182 * 1440,
        "gap_minutes": 5245,
        "max_gap_minutes": 5241,
        "gap_minutes_unexecuted": 40,
        "thresholds": verdict["thresholds"],
        "reasons": verdict["reasons"],
    }
    # Su incubación la acepta: lo sellado es lo que dicen el registro y la cadena.
    assert freeze.incubation_refuses(second, root, repo) is None
    assert "its incubation starts at" in str(freeze.incubation_next(second, root))
    # La nueva sí está congelada: una tercera se niega mientras no tenga su propio `void`.
    with pytest.raises(SystemExit, match="this trial is already frozen as rise-2"):
        freeze_in(repo, r.run_id, "rise-3")
    # El segundo intento, sin veredicto también: el tercero lleva los dos.
    later = trials.read().events[-1]
    judged(later, started(later, days=182), run=verdict["run"] | {"total_return": 0.041})
    snapshot(repo, root)
    third = json.loads(freeze_in(repo, r.run_id, "rise-3").read_text())
    assert [a["id"] for a in third["previous_attempts"]] == [first.stem, second.stem]
    assert third["previous_attempts"][0] == attempt


def test_a_frozen_config_that_never_started_is_frozen_again_and_says_so(
    tmp_path: Path, repo: Path
) -> None:
    # §6.1 = b: antes del `start`, revertir y congelar otra vez sigue dejando (el plazo de la
    # banda pasado, p. ej.), pero el intento que no arrancó queda sellado en la nueva, con su
    # fecha y los días que pasaron.
    root = trials.location()
    r, first, event = first_and_event(tmp_path, repo)
    git(repo, "revert", "--no-edit", "HEAD")
    second = freeze_in(repo, r.run_id, "rise")  # el nombre vuelve a estar libre
    again = json.loads(second.read_text())
    (attempt,) = again["previous_attempts"]
    idle = attempt.pop("idle_days")
    assert attempt == {
        "id": first.stem,
        "name": "rise",
        "run_id": r.run_id,
        "frozen_sha256": event["sha256"],
        "freeze_commit": event["commit"],
        "frozen_at": event["at"],
        "ended": "not_started",
    }
    between = pd.Timestamp(again["frozen_at"]) - pd.Timestamp(event["at"])
    assert idle == round(between / pd.Timedelta(days=1), 2) and 0 <= idle < 0.01
    assert again["incubation_head"] is None
    assert freeze.incubation_refuses(second, root, repo) is None
    # Si el primero llega a arrancar después (repuesto a mano), la nueva ya no incuba: serían
    # dos incubaciones del mismo experimento.
    started(event, days=182)
    refused = str(freeze.incubation_refuses(second, root, repo))
    assert refused.startswith(
        f"ERROR: {second.stem} is frozen, with its event, but its incubation would refuse it: "
        f"the previous attempts sealed in {second.stem} no longer hold: already incubated as "
        f"rise ({first.stem}): it started on"
    )
    assert freeze.incubation_next(second, root) is None


@pytest.mark.parametrize("outcome", ["fail", "pass", "review", None])
def test_a_trial_that_saw_its_incubation_is_not_frozen_again(
    tmp_path: Path, repo: Path, outcome: str | None
) -> None:
    # M-2 del revisor del paso 4: revertir y volver a congelar tras un suspenso (o a mitad, con
    # mala pinta) era otra tirada. Ahora la historia sale del registro y de la cadena, no del
    # árbol: revertida y todo, se niega.
    r, first, event = first_and_event(tmp_path, repo)
    start = started(event, days=182)
    if outcome:
        judged(event, start, outcome)
    snapshot(repo, trials.location())
    git(repo, "revert", "--no-edit", "HEAD")
    begun = f"{pd.Timestamp(start['start']):%Y-%m-%d}"
    how = f"{outcome} on" if outcome else f"it started on {begun} and has no verdict"
    refused = f"already incubated as rise ({first.stem}): {how}"
    with pytest.raises(SystemExit, match=re.escape(refused)) as caught:
        freeze_in(repo, r.run_id, "rise")
    assert str(caught.value).endswith(
        "A trial that saw its incubation is frozen again only if gaps left it with no verdict "
        "(void)"
    )
    assert len(git_log(repo)) == 3 and trials.read().events[-1] == event


def test_freeze_refuses_while_the_chain_of_the_incubations_does_not_hold(
    tmp_path: Path, repo: Path
) -> None:
    # Sin ancla no se sabe cómo acabó nada, y la banda de la nueva tampoco podría apuntarse.
    log = trials.location() / chain.LOG
    runner.run(slow(tmp_path / "catalog"))
    r = runner.run(rising(tmp_path / "catalog"))
    band.append({"event": "start", "frozen_id": "another"}, trials.location())
    snapshot(repo, trials.location())
    whole = log.read_bytes()
    for content in (b"", whole + b"not json\n"):
        log.write_bytes(content)
        with pytest.raises(SystemExit, match="it cannot be known how the earlier freezes of a"):
            freeze_in(repo, r.run_id, "rise")
    log.write_bytes(whole)
    frozen = json.loads(freeze_in(repo, r.run_id, "rise").read_text())
    assert frozen["incubation_head"] == chain.read(trials.location()).head
    assert frozen["previous_attempts"] == []


def test_the_check_of_the_attempts_says_how_each_one_ended(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows_over(monkeypatch)  # el reloj es el de verdad, y la ventana acaba dentro de 186 días
    r, first, event = first_and_event(tmp_path, repo)
    log = trials.read()
    key = event["trial_key"]

    def checked() -> freeze.Check:
        found = attempts.history(key, log.events, trials.location(), repo)
        return freeze.incubated(found, pd.Timestamp.now(tz="UTC"))

    another = attempts.history("another", log.events, trials.location(), repo)
    assert freeze.incubated(another, pd.Timestamp.now(tz="UTC")) == (
        freeze.Check("incubated", True, "Not incubated before")
    )
    assert checked() == freeze.Check(
        "incubated",
        True,
        "Frozen once (rise, never started): freezing it again is its 2nd attempt, sealed inside "
        "the new one",
    )
    start = started(event, days=182)
    refused = checked()
    assert (refused.code, refused.passed) == ("incubated", False)
    assert refused.text.startswith(f"already incubated as rise ({first.stem}): it started on")
    judged(event, start)
    snapshot(repo, trials.location())
    assert checked() == freeze.Check(
        "incubated",
        True,
        "Frozen once (rise, no verdict (void) at -12.03%): freezing it again is its 2nd attempt, "
        "sealed inside the new one",
    )
    # Una sin veredicto que sigue en el árbol no cuenta como "ya congelada".
    assert freeze.frozen_trials(repo) == {key: freeze.Frozen(first.stem, "rise")}
    assert freeze.frozen_trials(repo, skip={first.stem}) == {}


def test_freeze_says_the_papers_in_its_m_and_never_takes_one(tmp_path: Path) -> None:
    # Cayi, Pap-2 = b: los papeles suben la M de la familia (y su DSR baja), y `freeze` lo dice;
    # nunca son candidatos: no tienen `result` (Pf-2 = a).
    registry = tmp_path / "trials"
    for i in range(2):
        trials.append(
            {"event": "launch", "run_id": f"r{i}", "family": "g", "strategy_sha256": "s",
             "config": {"data": {"bar": "4h"}, "strategy": {"params": {}}},
             "requested_sha256": f"q{i}", "sweep_id": None},
            registry,
        )  # fmt: skip
    trials.append(
        {"event": "launch", "run_id": "paper-1", "family": "g", "strategy_sha256": "s",
         "config": {"data": {"bar": "1m"}, "strategy": {"params": {}}},
         "requested_sha256": "p", "sweep_id": None, "paper": {"days": 30}},
        registry,
    )  # fmt: skip
    log = trials.read(registry)
    judged = judge.families(log, registry)
    family = judged["g"]
    assert family.papers == ["paper-1"] and family.m == 1 and family.m_with_pending == 3
    with pytest.raises(SystemExit, match="paper-1 is a paper: a paper is never frozen"):
        freeze.candidate(log, "paper-1", registry, judged)
    with pytest.raises(SystemExit, match="nope is not in the registry"):
        freeze.candidate(log, "nope", registry, judged)
