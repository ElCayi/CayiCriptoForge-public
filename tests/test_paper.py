"""El bot de papel (backtest/paper.py), con un catálogo de juguete de Hyperliquid."""

import dataclasses
import fcntl
import hashlib
import importlib
import json
import math
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import IO, Any, cast

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq
import pytest
from nautilus_trader.model.data import Bar, FundingRateUpdate
from nautilus_trader.model.enums import OrderSide, OrderType
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

import paper_child
from cayiforge.backtest import __main__ as cli
from cayiforge.backtest import config, grid_pnl, hl_rules, incubate, judge, paper, runner, trials
from cayiforge.data import catalog as writes
from cayiforge.data.bars import INTERVALS, bar_type, candles_to_bars, resample
from test_backtest import GRID, as_first_imported
from test_incubate import HL, payments, wavy

SECOND = pd.Timedelta(seconds=1)
MINUTE = pd.Timedelta(minutes=1)
HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
# La hora del lanzamiento de casi todos: a media vela de 1m. Su primera barra cierra en START.
LAUNCHED = pd.Timestamp("2026-12-18 10:07:30", tz="UTC")
START = pd.Timestamp("2026-12-18 10:09", tz="UTC")
# En 1h, lanzado a la misma hora: su primera barra cierra a las 12:00. Con sus intervalos.
HOURLY, LADDER = pd.Timestamp("2026-12-18 12:00", tz="UTC"), ("5m", "15m", "30m", "1h")
Prices = Callable[[pd.Timestamp], float]


class Toy:
    """Un catálogo de juguete con el instrumento de Hyperliquid, y una config de grid sobre él."""

    def __init__(self, tmp: Path) -> None:
        self.dir = tmp
        self.catalog = tmp / "data" / "catalog"
        ParquetDataCatalog(str(self.catalog)).write_data([HL])
        self.toml = self.config()

    def config(
        self,
        name: str = "paper-grid",
        family: str = "grid-paper",
        extra: str = "",
        bar: str = "1m",
        **params: object,
    ) -> Path:
        """Escribe una config de grid en `bar` sobre el catálogo de juguete y devuelve su ruta.

        `extra`, líneas de más al final (otra sección); `params`, los del grid que cambian.
        """
        grid = {"levels": 5, "range_days": 1, "stop_k": 100.0} | params
        written = ", ".join(f"{k} = {json.dumps(v)}" for k, v in grid.items())
        path = self.dir / f"{name}.toml"
        path.write_text(
            f'name = "{name}"\nfamily = "{family}"\n'
            f'[data]\ninstrument = "BTCUSDT-PERP.BINANCE"\nbar = "{bar}"\n'
            f'catalog = "{self.catalog}"\n'
            '[account]\ncapital = 1000.0\nleverage = 3.0\nmargin_mode = "isolated"\n'
            f'[strategy]\npath = "{GRID}"\nparams = {{ {written} }}\n{extra}'
        )
        return path

    def start(self, toml: Path | None = None, days: int = 2, now: pd.Timestamp = LAUNCHED) -> str:
        """Lanza un papel de `toml` (la config de siempre, si no) y devuelve su id."""
        return paper.start(toml or self.toml, days, now, self.dir).paper_id

    def pull(
        self,
        frm: pd.Timestamp,
        to: pd.Timestamp,
        price: Prices | None = None,
        coarse: tuple[str, ...] = (),
        funding: bool = True,
        wick: float = 0.0,
    ) -> None:
        """Trae al catálogo las velas de 1m que abren en `[frm, to)` y el funding de cada hora.

        Y las de los intervalos de `coarse`, agregadas de ellas (`frm` y `to`, en sus límites).
        Como la ingesta: lo nuevo sustituye a lo que había a la misma hora (`upsert`).

        :param wick: lo que cada vela de 1m pasa de su apertura y su cierre, por arriba y por abajo.
        """
        price = price or wavy(START)
        opens = pd.date_range(frm, to, freq="1min", inclusive="left")
        o = [price(t) for t in opens]
        c = [price(t + MINUTE) for t in opens]
        candles = pd.DataFrame(
            {"open": o, "high": map(max, o, c), "low": map(min, o, c), "close": c}, index=opens
        ).assign(volume=1000.0)
        candles = candles.assign(high=candles.high + wick, low=candles.low - wick)
        catalog = ParquetDataCatalog(str(self.catalog))
        bars = candles_to_bars(candles, HL, INTERVALS["1m"])
        writes.upsert(catalog, Bar, str(bar_type(HL, INTERVALS["1m"])), bars)
        for name in coarse:
            agg = candles_to_bars(resample(candles, INTERVALS[name]), HL, INTERVALS[name])
            writes.upsert(catalog, Bar, str(bar_type(HL, INTERVALS[name])), agg)
        if funding:
            writes.upsert(catalog, FundingRateUpdate, HL.id.value, payments(frm, to, 0.0001))

    def update(self, paper_id: str, now: pd.Timestamp) -> paper.Outcome:
        """Una pasada del papel `paper_id` a la hora `now`."""
        return paper.update(paper_id, now, self.dir)


@pytest.fixture
def toy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Toy:
    """El catálogo de juguete, que hace de catálogo de verdad."""
    made = Toy(tmp_path)
    monkeypatch.setattr(trials, "real_catalog", lambda repo=None: str(made.catalog.resolve()))
    # La memoria de la máquina no decide un test (los que la miran la fijan): de sobra, también en
    # los hijos de `--all`, que heredan el entorno (revisor de la parte 2, m-10).
    monkeypatch.setenv(paper.MEMORY, "100000")
    # Lo que ya está en el catálogo al lanzar: hasta las 10:00, con los intervalos del 1h.
    made.pull(START - 2 * DAY, LAUNCHED.floor("1h"), coarse=LADDER)
    as_first_imported(GRID)
    return made


def launches() -> list[dict]:
    """Los lanzamientos del registro de pruebas desviado."""
    return [e for e in trials.read().events if e["event"] == "launch"]


def status_of(paper_id: str) -> dict:
    """El `status.json` de un papel."""
    return json.loads((paper.location() / paper_id / paper.STATUS).read_text())


def test_a_paper_starts_after_its_launch_and_counts_in_its_family(toy: Toy) -> None:
    started = paper.start(toy.toml, 30, LAUNCHED, toy.dir)
    (launch,) = launches()
    assert launch == started.launch and launch["run_id"] == started.paper_id
    data = launch["config"]["data"]
    # La vela de 10:07 abrió antes del lanzamiento: la primera es la que cierra a las 10:09.
    assert data["start"] == "2026-12-18T10:09:00+00:00"
    assert data["end"] == "2027-01-17T10:09:00+00:00"
    assert data["instrument"] == paper.INSTRUMENT and data["execution_bar"] == "1m"
    assert launch["paper"] == {
        "days": 30,
        "simulator_sha256": trials.loaded_simulator_sha256(),
    }
    assert launch["family"] == "grid-paper" and launch["source"] == str(toy.toml)
    # Las reglas de hoy, escritas en su config: las de toda su vida.
    assert set(launch["config"]["rules"]) == set(hl_rules.VALUES)
    assert not trials.rule_changes(launch["config"])
    # Cuenta en la M de su familia desde que se lanza, como papel y no como prueba en curso
    # (Pap-2 = b).
    family = judge.families(trials.read())["grid-paper"]
    assert family.papers == [started.paper_id] and family.m == 1 and not family.without_result
    lines = "\n".join(started.lines)
    assert paper.NOT_EVIDENCE in lines and "IT COUNTS IN FAMILY 'grid-paper'" in lines
    status = status_of(started.paper_id)
    assert status["state"] == paper.WAITING and status["pass"] is None
    assert status["paper"] == paper.NOT_EVIDENCE and status["days"] == 30
    assert status["simulator_changes"] == 0
    assert status["start"] == data["start"] and status["end"] == data["end"]


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"family": "panel-demo"}, "is a demonstration family"),
        ({"family": "Grid"}, "a family name is lowercase"),
        ({"extra": "[venue]\nslippage_bps = 0.0\n"}, "other assumptions than the defaults"),
        ({"extra": "[rules]\ntaker_fee = 0.0\n"}, "other Hyperliquid rules than today's"),
    ],
)
def test_it_refuses_what_freeze_refuses(toy: Toy, change: dict, says: str) -> None:
    toml = toy.config(**change)
    with pytest.raises(paper.Refused, match=says):
        toy.start(toml)
    assert not launches()


def test_it_refuses_another_catalog_another_strategy_a_json_and_its_days(toy: Toy) -> None:
    other = toy.dir / "other"
    toml = toy.config().read_text().replace(str(toy.catalog), str(other))
    elsewhere = toy.dir / "elsewhere.toml"
    elsewhere.write_text(toml)
    with pytest.raises(paper.Refused, match="is not the real one"):
        toy.start(elsewhere)
    outside = toy.dir / "outside.toml"
    outside.write_text(toy.config().read_text().replace(GRID, "elsewhere.grid:Grid"))
    with pytest.raises(paper.Refused, match="is not in cayiforge.strategies"):
        toy.start(outside)
    as_json = toy.dir / "config.json"
    as_json.write_text("{}")
    with pytest.raises(paper.Refused, match="not from the config.json of a run"):
        toy.start(as_json)
    for days in (0, paper.MAX_DAYS + 1):
        with pytest.raises(paper.Refused, match="a whole number of days from 1 to 182"):
            toy.start(days=days)
    assert not launches()


def test_the_same_config_runs_in_paper_once_at_a_time(toy: Toy) -> None:
    first = toy.start()
    # Con otro nombre, otra familia o lanzada otro día, es la misma config.
    renamed = toy.config(name="renamed", family="grid-other")
    with pytest.raises(paper.Refused, match=f"already runs in paper as {first}"):
        toy.start(renamed, now=LAUNCHED + DAY)
    other = toy.start(toy.config(name="five", levels=6))
    assert other != first
    # Acabada su ventana, ya no corre: se puede lanzar otra vez.
    again = toy.start(now=LAUNCHED + 3 * DAY)
    assert [e["run_id"] for e in launches()] == [first, other, again]


def test_a_frozen_config_does_not_go_to_paper(toy: Toy) -> None:
    frozen = toy.dir / trials.FROZEN
    frozen.mkdir(parents=True)
    # La pedida de la congelada, la de su TOML: con su instrumento de Binance y sin el `budget`,
    # que el papel escribe a mano (revisor del papel, m-2: escrita de otra forma, es ella).
    asked = config.load(toy.config(name="frozen")).to_dict()
    (frozen / "20261201-000000-grid-abcd.json").write_text(json.dumps({"config": asked}))
    toy.toml.write_text(toy.toml.read_text().replace("levels = 5", "levels = 5, budget = 1000.0"))
    with pytest.raises(paper.Refused, match="config of the frozen 20261201-000000-grid-abcd"):
        toy.start()
    assert toy.start(toy.config(levels=6))


def test_it_says_the_family_of_the_research_of_its_strategy(toy: Toy) -> None:
    research = {"strategy": {"path": GRID, "params": {}}, "data": {}}
    for n in range(3):
        trials.append({"event": "launch", "run_id": f"r{n}", "family": "grid-4h",
                       "config": research, "strategy_sha256": None})  # fmt: skip
    trials.append({"event": "launch", "run_id": "d", "family": "panel-demo", "config": research,
                   "strategy_sha256": None})  # fmt: skip
    started = paper.start(toy.toml, 2, LAUNCHED, toy.dir)
    said = "\n".join(started.lines)
    assert f"{GRID} is researched in family 'grid-4h' (3 launches), not in 'grid-paper'" in said
    in_it = paper.start(toy.config(name="there", family="grid-4h", levels=6), 2, LAUNCHED, toy.dir)
    assert "is researched in family" not in "\n".join(in_it.lines)


def test_it_runs_only_in_the_main_worktree(toy: Toy) -> None:
    with pytest.raises(paper.Refused, match="papers run only in the main worktree"):
        paper.start(toy.toml, 2, LAUNCHED, paper.store.REPO / "src")


def test_the_cli_starts_a_paper_and_refuses_other_forms(
    toy: Toy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(paper, "only_main", lambda repo: None)
    monkeypatch.setattr(paper, "clock", lambda: LAUNCHED)
    cli.main(["paper", "start", str(toy.toml), "--days", "3"])
    (launch,) = launches()
    assert launch["paper"]["days"] == 3
    assert paper.NOT_EVIDENCE in capsys.readouterr().out
    with pytest.raises(SystemExit, match="paper start refused: the same config already runs"):
        cli.main(["paper", "start", str(toy.toml)])
    for wrong in (["paper", "start"], ["paper", "begin", "x"], ["paper", "start", "a", "b"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(wrong)
        assert exc.value.code == 2


def test_a_pass_simulates_it_from_its_start_and_keeps_what_was_open(toy: Toy) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + 3 * HOUR)
    went = toy.update(paper_id, START + 3 * HOUR + 20 * MINUTE)
    assert went.wrote and went.state == paper.RUNNING
    assert went.lines[0] == paper.NOT_EVIDENCE
    status = status_of(paper_id)
    run = status["pass"]
    # Las velas de 1m cierran hasta `START` + 3 h: la última del run es esa.
    assert run["name"] == "20261218-130900" and run["upto"] == "2026-12-18T13:09:00+00:00"
    assert status["passes"] == [run["name"]] and not run["final"]
    assert status["reach"]["1m"]["last"] == "2026-12-18T13:09:00+00:00"
    view = paper.location() / paper_id / paper.PASSES / run["name"]
    for table in ("config.json", "run.json", "metrics.json", "equity.parquet", "fills.parquet"):
        assert (view / table).is_file()
    # Es el run de su config en el modo de incubación, con la foto antes del cierre de `on_stop`.
    launch = launches()[0]
    asked = config.from_dict(launch["config"])  # su `end` está por llegar: el run, hasta `upto`
    again = runner.simulate(runner.prepare(asked, incubation=True), "again", START, snapshot=True)
    assert again.snapshot is not None
    assert run["equity"] == again.snapshot.equity and run["price"] == again.snapshot.price
    assert run["orders"] == [dataclasses.asdict(o) for o in again.snapshot.orders]
    assert run["position"] == (
        dataclasses.asdict(again.snapshot.position) if again.snapshot.position else None
    )
    assert run["orders"]
    # Lo que cerró el fin de datos, en papel, sigue abierto: sus lotes son la posición.
    position, lots = run["position"], run["end_of_data"]
    held = 0.0 if position is None else position["qty"] * (1 if position["side"] == "LONG" else -1)
    assert sum((1 if x["side"] == "long" else -1) * x["quantity"] for x in lots) == pytest.approx(
        held
    )
    assert all(x["mark"] == run["price"] for x in lots)
    assert run["stops"]["buy"] < run["price"] < run["stops"]["sell"]
    if run["projected_liq_buy"] is not None:
        assert run["projected_liq_buy"] < run["price"]
    assert status["state"] == paper.RUNNING and status["reason"] is None
    # No es una prueba: el registro sigue con su lanzamiento, sin resultado.
    assert [e["event"] for e in trials.read().events] == ["launch"]
    (line,) = (paper.location() / paper_id / paper.PASSES_LOG).read_text().splitlines()
    assert json.loads(line)["pass"] == run["name"]


def test_without_a_new_candle_it_does_nothing_and_it_keeps_three_passes(toy: Toy) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    assert toy.update(paper_id, START + HOUR).wrote
    status = (paper.location() / paper_id / paper.STATUS).read_bytes()
    went = toy.update(paper_id, START + 2 * HOUR)
    assert not went.wrote and went.lines == ["no new 1m candle since 2026-12-18T11:09:00+00:00"]
    assert (paper.location() / paper_id / paper.STATUS).read_bytes() == status
    for hours in range(2, 6):
        toy.pull(START + (hours - 1) * HOUR, START + hours * HOUR)
        assert toy.update(paper_id, START + hours * HOUR).wrote
    names = [f"20261218-{h}0900" for h in (13, 14, 15)]
    assert status_of(paper_id)["passes"] == names
    assert sorted(p.name for p in (paper.location() / paper_id / paper.PASSES).iterdir()) == names
    reads = sorted(p.stem for p in (paper.location() / paper_id / paper.READS).iterdir())
    assert reads == names
    assert len((paper.location() / paper_id / paper.PASSES_LOG).read_text().splitlines()) == 5


def test_it_waits_for_its_first_bar(toy: Toy) -> None:
    paper_id = toy.start()
    # Sin la última vela de antes de `start`, el grid no tiene su rango; con ella, sin ninguna
    # después, no tiene nada que simular.
    for upto, says in ((2, "nothing recorded up to its start yet"), (1, "nothing recorded after")):
        toy.pull(START - 2 * DAY, START - upto * MINUTE)
        went = toy.update(paper_id, START + upto * MINUTE)
        assert went.state == paper.WAITING and not went.wrote
        status = status_of(paper_id)
        assert status["state"] == paper.WAITING and status["pass"] is None
        assert status["reason"].startswith(says) and went.lines == [status["reason"]]
    toy.pull(START - MINUTE, START + 30 * MINUTE)
    assert toy.update(paper_id, START + 40 * MINUTE).state == paper.RUNNING


def changed_strategy(monkeypatch: pytest.MonkeyPatch, sha256: str = "0" * 64) -> None:
    """La estrategia del papel, cambiada para este proceso (como si se hubiera editado)."""
    monkeypatch.setitem(trials.LOADED_STRATEGIES, GRID.split(":")[0], sha256)


def test_a_strategy_still_changed_at_the_next_pass_kills_it_and_keeps_its_last_pass(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Cayi, Pap-7 = b: la primera llamada con el cambio se niega y lo apunta; la siguiente, si
    # sigue, lo mata.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    changed_strategy(monkeypatch)
    toy.pull(START + HOUR, START + 2 * HOUR)
    with pytest.raises(paper.Refused, match="changed since its launch .*this pass is refused"):
        toy.update(paper_id, START + 2 * HOUR)
    refused = passed(paper_id)[-1]
    assert refused["mark"] == paper.STRATEGY_REFUSED and refused["strategy_sha256"] == "0" * 64
    status = status_of(paper_id)
    assert status["state"] == paper.RUNNING
    assert any("this pass is refused" in w for w in status["warnings"])
    assert [e["event"] for e in trials.read().events] == ["launch"]
    went = toy.update(paper_id, START + 2 * HOUR + 15 * MINUTE)
    assert went.state == paper.DEAD and not went.wrote
    stop = trials.read().events[-1]
    assert stop["event"] == paper.STOP and stop["reason"] == paper.STRATEGY_CHANGED
    assert stop["text"].endswith("and it was still so after its refusal")
    # Pasa a las 12:24: la vela que cierra entonces entra.
    assert stop["end"] == (START + 2 * HOUR + 16 * MINUTE).isoformat()
    status = status_of(paper_id)
    assert status["state"] == paper.DEAD and status["passes"] == ["20261218-110900"]
    assert status["pass"]["name"] == "20261218-110900" and status["end"] == stop["end"]
    assert (paper.location() / paper_id / paper.PASSES / "20261218-110900").is_dir()
    # Muerto, no hace nada más.
    again = toy.update(paper_id, START + 3 * HOUR)
    assert again.state == paper.DEAD and "nothing more to do" in again.lines[0]
    assert [e["event"] for e in trials.read().events] == ["launch", paper.STOP]


def test_a_strategy_change_reverted_before_the_next_pass_goes_on_as_if_nothing(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    real = trials.LOADED_STRATEGIES[GRID.split(":")[0]]
    changed_strategy(monkeypatch)
    toy.pull(START + HOUR, START + 2 * HOUR)
    with pytest.raises(paper.Refused, match="this pass is refused"):
        toy.update(paper_id, START + 2 * HOUR)
    changed_strategy(monkeypatch, real)
    went = toy.update(paper_id, START + 2 * HOUR)
    assert went.wrote and went.state == paper.RUNNING
    status = status_of(paper_id)
    assert not any("this pass is refused" in w for w in status["warnings"])
    # Y la guarda sigue comparando: la llamada negada no es una pasada.
    assert status["pass"]["past"]["against"] == "20261218-110900"
    # Otra vez cambiada más tarde: la primera vez, otra vez solo se niega.
    changed_strategy(monkeypatch)
    toy.pull(START + 2 * HOUR, START + 3 * HOUR)
    with pytest.raises(paper.Refused, match="this pass is refused"):
        toy.update(paper_id, START + 3 * HOUR)
    assert [e["event"] for e in trials.read().events] == ["launch"]


@pytest.mark.parametrize("bar", ["1m", "1h"])
def test_a_reverted_change_does_not_arm_the_death_of_a_later_one(
    toy: Toy, monkeypatch: pytest.MonkeyPatch, bar: str
) -> None:
    # Revisor de la parte 2, M-1 (sus A1 y A2): tras revertir, las llamadas sin nada que pasar (sin
    # vela de 1m nueva; en 1h, sin barra nueva) también dejan dicho que ya no está cambiada.
    if bar == "1m":
        paper_id, at = toy.start(), START + HOUR
        toy.pull(START - 2 * DAY, at)
    else:
        paper_id, at = toy.start(toy.config(name="h", bar="1h"), days=7), HOURLY + HOUR
        toy.pull(START - 2 * DAY, at, coarse=LADDER)
    assert toy.update(paper_id, at).wrote
    real = trials.LOADED_STRATEGIES[GRID.split(":")[0]]
    changed_strategy(monkeypatch)
    with pytest.raises(paper.Refused, match="this pass is refused"):
        toy.update(paper_id, at + 15 * MINUTE)
    changed_strategy(monkeypatch, real)
    for n in (1, 2):
        if bar == "1h":  # velas nuevas, pero ninguna barra de 1h
            toy.pull(at + (n - 1) * 15 * MINUTE, at + n * 15 * MINUTE)
        went = toy.update(paper_id, at + (n + 1) * 15 * MINUTE)
        assert not went.wrote and went.lines[0].startswith(f"no new {bar} ")
        status = status_of(paper_id)
        assert not any("this pass is refused" in w for w in status["warnings"])
        # Apuntado una sola vez.
        assert [x["mark"] for x in passed(paper_id) if "mark" in x] == [
            paper.STRATEGY_REFUSED,
            paper.STRATEGY_RESTORED,
        ]
    # Otra edición de un momento, más tarde: la primera vez, solo se niega; la segunda, muere.
    changed_strategy(monkeypatch, "1" * 64)
    with pytest.raises(paper.Refused, match="this pass is refused"):
        toy.update(paper_id, at + 50 * MINUTE)
    assert [e["event"] for e in trials.read().events] == ["launch"]
    assert toy.update(paper_id, at + 55 * MINUTE).state == paper.DEAD


def test_a_strategy_change_keeps_the_end_of_a_paper_stopped_by_hand(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la parte 2, m-1 (su A3): ni la negativa ni la muerte cambian su `end`.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    paper.stop(paper_id, "enough", START + 2 * HOUR, toy.dir)
    end = status_of(paper_id)["end"]
    assert end == (START + 2 * HOUR + MINUTE).isoformat()
    changed_strategy(monkeypatch)
    with pytest.raises(paper.Refused, match="this pass is refused"):
        toy.update(paper_id, START + 2 * HOUR + MINUTE)
    status = status_of(paper_id)
    assert (status["end"], status["state"]) == (end, paper.STOPPED)
    assert toy.update(paper_id, START + 3 * HOUR).state == paper.DEAD
    assert status_of(paper_id)["end"] == trials.read().events[-1]["end"] == end


def test_a_paper_stopped_after_a_refusal_ends_without_its_warning(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Parado tras la negativa y con la pasada que ya llega a su `end`: no hay otra que lo mate.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    changed_strategy(monkeypatch)
    with pytest.raises(paper.Refused, match="this pass is refused"):
        toy.update(paper_id, START + HOUR + 10 * SECOND)
    paper.stop(paper_id, "enough", START + HOUR + 20 * SECOND, toy.dir)
    assert "reaches its end" in toy.update(paper_id, START + HOUR + 30 * SECOND).lines[0]
    status = status_of(paper_id)
    assert status["state"] == paper.STOPPED and status["warnings"] == []


def test_a_change_of_the_simulator_alone_is_recalculated_and_said(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Cayi, Pap-5 = b: ni muere ni se niega; recalcula con el de hoy, lo apunta y lo dice, y la
    # guarda no compara a través del cambio.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    assert status_of(paper_id)["simulator_changes"] == 0
    for n, (sha, hours) in enumerate((("1" * 64, 2), ("1" * 64, 3), ("2" * 64, 4)), start=1):
        monkeypatch.setattr(trials, "loaded_simulator_sha256", lambda sha=sha: sha)
        monkeypatch.setattr(trials, "simulator_sha256", lambda repo=None, sha=sha: sha)
        toy.pull(START + (hours - 1) * HOUR, START + hours * HOUR)
        went = toy.update(paper_id, START + hours * HOUR)
        assert went.wrote and went.state == paper.RUNNING
        status = status_of(paper_id)
        times = 1 if n < 3 else 2
        assert status["simulator_changes"] == times
        assert (
            f"simulator changed since launch ({times} times): each pass runs with today's"
            in (status["warnings"])
        )
        past = status["pass"]["past"]
        if n == 2:  # con el mismo simulador que la anterior, compara
            assert past["compared"] and not past["moved"]
        else:
            assert past == {
                "compared": False,
                "why": "another code than its previous pass (simulator_sha256): not compared",
            }
        assert passed(paper_id)[-1]["code"]["simulator_sha256"] == sha
    assert [e["event"] for e in trials.read().events] == ["launch"]


def test_all_passes_the_live_papers_one_by_one(
    toy: Toy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(paper, "only_main", lambda repo: None)
    monkeypatch.setattr(paper.os, "nice", lambda n: 0)
    first = toy.start()
    second = toy.start(toy.config(name="six", levels=6))
    toy.pull(START - 2 * DAY, START + HOUR)
    went = paper.update_all(START + HOUR, toy.dir, fresh=False)
    assert went == [(first, None), (second, None)]
    # Uno que revienta no para a los demás.
    real = paper.update

    def broken(paper_id: str, now: pd.Timestamp, repo: Path) -> paper.Outcome:
        if paper_id == first:
            raise RuntimeError("boom")
        return real(paper_id, now, repo)

    monkeypatch.setattr(paper, "update", broken)
    toy.pull(START + HOUR, START + 2 * HOUR)
    (one, two) = paper.update_all(START + 2 * HOUR, toy.dir, fresh=False)
    assert one == (first, f"{incubate.CRASHED}: RuntimeError: boom")
    assert two == (second, None)


def git_says_main_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main: Path) -> None:
    """Pone delante en el PATH un `git` que da `main` como worktree principal (P16 del revisor).

    Lo demás lo pasa al de verdad. Lo heredan los hijos: así un test da lo mismo en main que en
    el worktree de un carril.
    """
    real = shutil.which("git")
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "git").write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == worktree && "$2" == list ]]; then\n'
        f'  echo "worktree {main}"; exit 0\nfi\n'
        f'exec {real} "$@"\n'
    )
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}:{os.environ['PATH']}")


@pytest.mark.parametrize("checkout", ["main", "lane"])
def test_all_from_the_cli_runs_each_paper_without_the_patches_of_its_parent(
    toy: Toy,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    checkout: str,
) -> None:
    # Revisor B-1: igual en el worktree principal que en un carril. Los hijos no ven el `update`
    # roto ni el `only_main` del padre; sí la hora, que les pasa él (`clock`).
    git_says_main_is(tmp_path, monkeypatch, paper.store.REPO if checkout == "main" else tmp_path)
    monkeypatch.setattr(paper.os, "nice", lambda n: 0)
    monkeypatch.setattr(paper, "only_main", lambda repo: None)
    first, second = toy.start(), toy.start(toy.config(name="six", levels=6))
    toy.pull(START - 2 * DAY, START + HOUR)

    def broken(paper_id: str, now: pd.Timestamp, repo: Path) -> paper.Outcome:
        raise RuntimeError("boom")

    monkeypatch.setattr(paper, "update", broken)
    # La hora la lee cada hijo (revisor del cierre, m-c5): por el entorno, que hereda.
    monkeypatch.setenv(paper.NOW, (START + HOUR).isoformat())
    said = ""
    try:
        said = cli.main(["paper", "--all"]) or ""
    except SystemExit as exc:
        said = str(exc)
    out = capsys.readouterr().out
    assert f"== {first}" in out and f"== {second}" in out and "boom" not in out + said
    if checkout == "main":
        assert "2 papers passed" in out
        for p in (first, second):
            assert status_of(p)["pass"]["upto"] == (START + HOUR).isoformat()
    else:
        assert out.count("refused: papers run only in the main worktree") == 2
        assert said.startswith("some papers did not pass")


def test_the_cli_passes_one_paper(
    toy: Toy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(paper, "only_main", lambda repo: None)
    # Revisor B-2: la línea de comandos lee la hora de `clock`; con la del reloj, el papel de
    # juguete caducaría.
    monkeypatch.setattr(paper, "clock", lambda: START + HOUR)
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    cli.main(["paper", paper_id])
    assert f"{paper_id}: running" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="paper nope refused: no paper nope"):
        cli.main(["paper", "nope"])
    for wrong in (
        ["paper"],
        ["paper", "a", "b"],
        ["paper", "--all", "a"],
        ["paper", "a", "--days", "3"],
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(wrong)
        assert exc.value.code == 2


@pytest.mark.parametrize("mode", ["isolated", "cross"])
def test_the_projected_liquidation_is_the_full_grid_one_of_the_simulator(mode: str) -> None:
    # Sin posición ni comisiones, llenar las compras abiertas es llenar un lado de la rejilla:
    # la cota que ya da el runner al lanzarla (`full_side_liquidation`).
    cfg = config.from_dict(
        {
            "name": "x",
            "family": "x",
            "data": {"instrument": paper.INSTRUMENT, "bar": "1m"},
            "strategy": {"path": GRID},
            "account": {"capital": 1000.0, "leverage": 3.0, "margin_mode": mode},
        }
    )
    cfg = dataclasses.replace(cfg, rules=dataclasses.replace(cfg.rules, maker_fee=0.0))
    prices = [99.0, 98.0, 97.0, 96.0]
    orders = tuple(runner.OpenOrder("BUY", p, 10.0) for p in sorted(prices))
    snap = runner.Snapshot(START, 100.0, 1000.0, 1000.0, None, orders)
    expected = runner.full_side_liquidation(cfg, prices, 10.0)
    assert 0 < expected < min(prices)
    assert paper.projected(cfg, snap, "BUY") == pytest.approx(expected)
    assert paper.projected(cfg, snap, "SELL") is None


@pytest.mark.parametrize("mode", ["isolated", "cross"])
def test_the_projected_liquidation_does_not_count_stops_nor_takes(mode: str) -> None:
    # Un corto con su stop (compra, por encima) y su take (compra, por debajo), y las compras del
    # grid: llenas las compras, solo cuentan las del grid.
    cfg = config.from_dict(
        {
            "name": "x",
            "family": "x",
            "data": {"instrument": paper.INSTRUMENT, "bar": "1m"},
            "strategy": {"path": GRID},
            "account": {"capital": 1000.0, "leverage": 3.0, "margin_mode": mode},
        }
    )
    short = runner.OpenPosition("SHORT", 5.0, 100.0, 170.0, 130.0)
    grid = tuple(runner.OpenOrder("BUY", p, 10.0) for p in (97.0, 98.0))
    stop = runner.OpenOrder("BUY", 115.0, 20.0, "STOP_LIMIT", 104.0, True)
    take = runner.OpenOrder("BUY", 99.0, 20.0, "LIMIT_IF_TOUCHED", 95.0, True)

    def buys(*orders: runner.OpenOrder) -> float | None:
        snap = runner.Snapshot(START, 100.0, 1000.0, 1000.0, short, orders)
        return paper.projected(cfg, snap, "BUY")

    alone = buys(*grid)
    assert alone is not None and buys(*grid, stop, take) == alone
    # Una límite reduce-only, solo por lo que reduce cuando le toca: la de 20 a 99 cierra los 5 del
    # corto y no abre nada más. Es lo mismo que una de 5.
    big, exact = (
        runner.OpenOrder("BUY", 99.0, q, reduce_only=ro) for q, ro in ((20.0, True), (5.0, False))
    )
    assert buys(*grid, big) == pytest.approx(buys(*grid, exact)) != pytest.approx(alone)
    assert buys(big) is None  # sola, deja la posición plana


def passed(paper_id: str) -> list[dict]:
    """Las líneas de `passes.jsonl` de un papel, sin una cortada al escribirla."""
    return paper.read_lines(paper.location() / paper_id)


def test_the_next_pass_redoes_the_past_of_the_previous_one(toy: Toy) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    assert status_of(paper_id)["pass"]["past"] == {"compared": False, "why": "its first pass"}
    toy.pull(START + HOUR, START + 2 * HOUR)
    toy.update(paper_id, START + 2 * HOUR)
    past = status_of(paper_id)["pass"]["past"]
    assert past == {"compared": True, "moved": False, "against": "20261218-110900",
                    "past_restated": 0}  # fmt: skip
    first, second = passed(paper_id)
    assert first["upto"] == "2026-12-18T11:09:00+00:00" and first["kept"] and second["kept"]
    assert first["code"] == second["code"] and first["data_sha256"] != second["data_sha256"]


def test_a_look_ahead_put_in_on_purpose_kills_it(toy: Toy, monkeypatch: pytest.MonkeyPatch) -> None:
    # El grid saca el techo de su rango también de lo que llega después de `start`: con más
    # datos, su pasado cambia, con el mismo código (en disco) y los mismos datos de antes.
    module = importlib.import_module(GRID.split(":")[0])
    real = module.resolve_params
    minutes = str(bar_type(HL, INTERVALS["1m"]))

    def peeking(params: dict, cfg: config.RunConfig, catalog: ParquetDataCatalog) -> dict:
        resolved = real(params, cfg, catalog)
        later = catalog.bars(bar_types=[minutes], start=pd.Timestamp(str(cfg.data.start)))
        top = max(b.high.as_double() for b in later) if later else resolved["upper"]
        return resolved | {"upper": max(resolved["upper"], top)}

    monkeypatch.setattr(module, "resolve_params", peeking)
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    toy.pull(START + HOUR, START + 2 * HOUR, lambda t: wavy(START)(t) + 600.0)
    went = toy.update(paper_id, START + 2 * HOUR)
    assert went.state == paper.DEAD and not went.wrote
    stop = trials.read().events[-1]
    assert stop["event"] == paper.STOP and stop["reason"] == paper.PAST_MOVED
    assert stop["text"].startswith(
        "the past moved with the same code and data: at 2026-12-18T11:09:00+00:00, its run "
        "is not the one of pass 20261218-110900 ("
    )
    status = status_of(paper_id)
    assert status["state"] == paper.DEAD and status["reason"] == stop["text"]
    assert status["passes"] == ["20261218-110900"]
    moved = passed(paper_id)[-1]
    assert not moved["kept"] and moved["past"]["moved"] and moved["past"]["past_restated"] > 0
    assert not (paper.location() / paper_id / paper.PASSES / moved["pass"]).exists()
    # Guardada aparte, para compararla (revisor del papel, m-10).
    assert moved["saved"] == f"moved/{moved['pass']}" and stop["text"].endswith(
        f"(this pass: {moved['saved']})"
    )
    assert (paper.location() / paper_id / moved["saved"] / "fills.parquet").is_file()


def test_a_revised_candle_is_told_and_does_not_stop_it(toy: Toy) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    # La ingesta trae otra versión de la vela que abre a las 10:38, y la hora siguiente.
    toy.pull(START + 29 * MINUTE, START + 30 * MINUTE, lambda t: 10_400.0)
    toy.pull(START + HOUR, START + 2 * HOUR)
    went = toy.update(paper_id, START + 2 * HOUR)
    assert went.wrote and went.state == paper.RUNNING
    run = status_of(paper_id)["pass"]
    past = run["past"]
    assert past["compared"] and not past["moved"] and past["data_revised"] == 1
    assert not past["instrument_revised"] and isinstance(past["past_restated"], int)
    assert "data revised: 1 candles before 20261218-110900" in run["warnings"]
    if past["past_restated"]:
        assert f"past restated: {past['past_restated']} fills changed" in run["warnings"]
    assert [e["event"] for e in trials.read().events] == ["launch"]


def test_another_code_is_not_compared_and_it_says_so(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    real = paper.pass_code
    monkeypatch.setattr(paper, "pass_code", lambda sha: real(sha) | {"paper_sha256": "0" * 64})
    toy.pull(START + HOUR, START + 2 * HOUR)
    assert toy.update(paper_id, START + 2 * HOUR).state == paper.RUNNING
    run = status_of(paper_id)["pass"]
    why = "another code than its previous pass (paper_sha256): not compared"
    assert run["past"] == {"compared": False, "why": why}
    assert f"the past is not checked: {why}" in run["warnings"]


def test_a_row_digest_follows_every_value_of_its_row() -> None:
    price = pa.array([b"a" * 16, b"b" * 16, b"c" * 16], pa.binary(16))
    table = pa.table({"close": price, "ts": pa.array([1, 2, 3], pa.uint64()),
                      "rate": pa.array([b"1", b"2", b"3"])})  # fmt: skip
    base = paper.row_digests(table)
    assert len(set(base.tolist())) == 3
    for column, values in (
        ("close", pa.array([b"a" * 16, b"x" * 16, b"c" * 16], pa.binary(16))),
        ("ts", pa.array([1, 9, 3], pa.uint64())),
        ("rate", pa.array([b"1", b"9", b"3"])),
        ("ts", pa.array([1, None, 3], pa.uint64())),
    ):
        changed = paper.row_digests(table.set_column(table.schema.get_field_index(column),
                                                     column, values))  # fmt: skip
        assert (changed != base).tolist() == [False, True, False]


def series_table(hours: list[int]) -> pa.Table:
    """Una serie de juguete con las clases de columna del catálogo, una fila por hora."""
    n = len(hours)
    prices = [None if i % 11 == 5 else i.to_bytes(16, "little") for i in range(n)]
    return pa.table(
        {
            "close": pa.array(prices, pa.binary(16)),
            "rate": pa.array([str(i % 7).encode() for i in range(n)], pa.binary()),
            "ts_init": pa.array(hours, pa.uint64()),
        }
    )


@pytest.mark.parametrize("size", [1, 7, 10, 64, 1000])
def test_the_digests_by_batches_are_those_of_the_whole_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    # Revisor del cierre, M-1. 100 filas en 3 archivos, desordenadas, con horas repetidas entre
    # archivos y dentro de uno, y las 10 últimas por encima del corte; con row groups más pequeños
    # y más grandes que la tanda, y tandas que dividen las filas y que no.
    hours = [(i * 37) % 90 for i in range(90)] + [100 + i for i in range(10)]
    hours[3], hours[4], hours[60] = 50, 50, 50
    table = series_table(hours)
    ends = [0, 33, 34, 100]
    files = [tmp_path / f"{i}.parquet" for i in range(3)]
    for file, a, b in zip(files, ends, ends[1:], strict=False):
        pq.write_table(table.slice(a, b - a), file, row_group_size=20)
    seen: list[int] = []
    real = paper.row_digests

    def counted(part: pa.Table) -> np.ndarray:
        seen.append(part.num_rows)
        return real(part)

    monkeypatch.setattr(paper, "row_digests", counted)
    monkeypatch.setattr(paper, "BATCH_ROWS", size)
    ts, digest = paper.series_digests(files, "ts_init", 99)
    whole = table.filter(pc.field("ts_init") <= 99).sort_by("ts_init")  # el cálculo de una vez
    assert ts.dtype == np.int64 and digest.dtype == np.uint64
    assert ts.tolist() == whole["ts_init"].to_pylist()
    assert digest.tolist() == real(whole).tolist()
    assert sum(seen) == 90 and max(seen) == min(size, 20)
    # Una serie sin filas hasta el corte, y un archivo sin ninguna.
    pq.write_table(table.slice(0, 0), tmp_path / "empty.parquet")
    for none, cut in ((files, -1), ([tmp_path / "empty.parquet"], 99)):
        ts, digest = paper.series_digests(none, "ts_init", cut)
        assert (len(ts), ts.dtype, len(digest), digest.dtype) == (0, np.int64, 0, np.uint64)


def test_a_series_longer_than_a_batch_has_the_digests_of_the_whole(tmp_path: Path) -> None:
    n = 2 * paper.BATCH_ROWS + 123  # con la tanda de verdad: dos enteras y una incompleta
    table = series_table(list(range(n)))
    pq.write_table(table, tmp_path / "a.parquet")
    ts, digest = paper.series_digests([tmp_path / "a.parquet"], "ts_init", n)
    assert ts.tolist() == list(range(n))
    assert (digest == paper.row_digests(table)).all()


def test_the_digests_of_a_pass_are_those_of_its_whole_series(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `digests` y `data_sha256` enteros, con las barras y los pagos que escribe Nautilus.
    toy.pull(START - 2 * DAY, START + HOUR)
    cfg = config.from_dict(config.load(toy.toml).to_dict())
    cfg = paper.forced(cfg, START, START + DAY)
    cut = (START + HOUR).value

    def at_once(files: list[Path], column: str, cut: int) -> tuple[np.ndarray, np.ndarray]:
        table = ds.dataset(files, format="parquet").to_table(filter=pc.field(column) <= cut)
        table = table.sort_by(column)
        return table.column(column).to_numpy().astype("int64"), paper.row_digests(table)

    monkeypatch.setattr(paper, "BATCH_ROWS", 700)
    batched = paper.digests(toy.catalog, cfg, cut)
    monkeypatch.setattr(paper, "series_digests", at_once)
    whole = paper.digests(toy.catalog, cfg, cut)
    assert batched.series.nunique() == 2 and len(batched) > 2 * 700
    pd.testing.assert_frame_equal(batched, whole)
    sha = data_sha256_before(whole.astype({"series": str}), {}, cut)
    assert paper.data_sha256(batched, {}, cut) == sha
    # Y lo que vuelve de `reads/`, también de un catálogo sin ninguna serie.
    for reads in (batched, paper.digests(toy.dir / "none", cfg, cut)):
        reads.to_parquet(toy.dir / "reads.parquet", index=False)
        assert paper.revised(toy.dir / "reads.parquet", reads, cut) == 0


def data_sha256_before(reads: pd.DataFrame, instrument: dict, upto: int) -> str:
    """`paper.data_sha256` como era antes de recorrer la tabla serie a serie, con `series` texto."""
    part = reads[reads.ts <= upto]
    h = hashlib.sha256(trials.canonical(instrument).encode())
    for name, rows in part.groupby("series", sort=True):
        rows = rows.sort_values("ts", kind="stable")
        h.update(str(name).encode() + b"\0")
        h.update(rows.ts.to_numpy("int64").tobytes())
        h.update(rows.digest.to_numpy("uint64").tobytes())
    return h.hexdigest()


def revised_before(old: pd.DataFrame, reads: pd.DataFrame, upto: int) -> int:
    """`paper.revised` como era antes de comparar serie a serie, con `series` texto."""
    old, new = old[old.ts <= upto], reads[reads.ts <= upto]
    both = old.merge(new, on=["series", "ts"], suffixes=("_old", "_new"))
    differ = int((both.digest_old != both.digest_new).sum())
    return differ + (len(old) - len(both)) + (len(new) - len(both))


def prints_of(rng: np.random.Generator, names: list[str]) -> pd.DataFrame:
    """Una tabla de huellas al azar, desordenada y con horas repetidas; `series`, texto."""
    n = int(rng.integers(0, 60)) if names else 0
    return pd.DataFrame(
        {
            "series": pd.Series([names[i] for i in rng.integers(0, len(names) or 1, n)], dtype=str),
            "ts": rng.integers(0, 40, n),
            "digest": rng.integers(0, 3, n).astype("uint64") + np.uint64(2**63),
        }
    )


def test_the_prints_as_categories_give_the_same_sha_and_the_same_count(tmp_path: Path) -> None:
    # Cada tabla, con `series` en texto (una guardada antes), en categoría, y con las categorías en
    # otro orden y una de más: siempre lo que daba el cálculo de antes, con las dos en texto.
    rng = np.random.default_rng(12)
    names = ["bar/B", "bar/A", "funding/C", "bar/A-15"]
    saved = tmp_path / "x.parquet"

    def written(table: pd.DataFrame) -> list[pd.DataFrame]:
        other = pd.CategoricalDtype([*rng.permutation(names), "none"])
        return [table, *(table.astype({"series": kind}) for kind in ("category", other))]

    seen = set()
    for _ in range(60):
        old = prints_of(rng, list(rng.permutation(names)[: rng.integers(0, 5)]))
        new = prints_of(rng, list(rng.permutation(names)[: rng.integers(0, 5)]))
        if rng.integers(2):  # casi la misma: unas huellas revisadas y una serie de menos
            new = old.assign(digest=old.digest + (rng.random(len(old)) < 0.1).astype("uint64"))
            new = new[new.series != "bar/A"]
        for upto in (-1, 20, 99):
            sha = data_sha256_before(new, {"id": "x"}, upto)
            assert {paper.data_sha256(t, {"id": "x"}, upto) for t in written(new)} == {sha}
            count = revised_before(old, new, upto)
            seen.add(count)
            for was in written(old):
                was.to_parquet(saved, index=False)
                assert {paper.revised(saved, t, upto) for t in written(new)} == {count}
    assert 0 in seen and len(seen) > 10
    assert paper.revised(tmp_path / "gone.parquet", prints_of(rng, names), 99) is None


def test_a_stopped_paper_ends_at_the_last_bar_before_the_stop_without_a_result(toy: Toy) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    went = paper.stop(paper_id, "the grid is too tight", START + 90 * MINUTE + 20 * SECOND, toy.dir)
    assert went.state == paper.STOPPED and not went.wrote
    stop = trials.read().events[-1]
    # Las velas que cerraron hasta las 11:39:20: la última, la de las 11:39; `end`, excluido.
    assert stop == stop | {
        "event": paper.STOP,
        "run_id": paper_id,
        "reason": paper.BY_HAND,
        "text": "the grid is too tight",
        "end": "2026-12-18T11:40:00+00:00",
    }
    status = status_of(paper_id)
    assert status["state"] == paper.STOPPED and status["reason"] == "the grid is too tight"
    assert status["end"] == stop["end"] and status["planned_end"] == "2026-12-20T10:09:00+00:00"
    # Las pasadas que siguen lo llevan hasta su `end`, y ahí acaba.
    toy.pull(START + HOUR, START + 3 * HOUR)
    last = toy.update(paper_id, START + 3 * HOUR)
    assert last.wrote and last.state == paper.STOPPED
    run = status_of(paper_id)["pass"]
    assert run["upto"] == "2026-12-18T11:39:00+00:00" and run["final"]
    assert "reaches its end" in toy.update(paper_id, START + 4 * HOUR).lines[0]
    # Sin `result` (Pf-2 = a): parado, sigue contando en la M de su familia como papel.
    assert [e["event"] for e in trials.read().events] == ["launch", paper.STOP]
    assert judge.families(trials.read())["grid-paper"].papers == [paper_id]
    # Ya no corre: la misma config se puede lanzar otra vez.
    assert toy.start(now=START + 3 * HOUR)


def test_a_paper_finishes_alone_at_its_end(toy: Toy) -> None:
    paper_id = toy.start(days=1)
    end = START + DAY
    toy.pull(START - 2 * DAY, end + HOUR)
    went = toy.update(paper_id, end + HOUR)
    assert went.state == paper.FINISHED
    status = status_of(paper_id)
    assert status["pass"]["final"] and status["pass"]["upto"] == (end - MINUTE).isoformat()
    assert status["reason"] == f"its last pass reaches the end of its window, {end}"
    assert paper.update_all(end + 2 * HOUR, toy.dir, fresh=False) == []


def test_stop_refuses_without_a_reason_twice_or_after_its_end(toy: Toy) -> None:
    paper_id = toy.start()
    with pytest.raises(paper.Refused, match="say why it stops"):
        paper.stop(paper_id, "  ", LAUNCHED, toy.dir)
    with pytest.raises(paper.Refused, match="no paper nope"):
        paper.stop("nope", "why", LAUNCHED, toy.dir)
    with pytest.raises(paper.Refused, match="its window already ended at 2026-12-20"):
        paper.stop(paper_id, "late", START + 3 * DAY, toy.dir)
    # Antes de su primera barra: no tiene nada que simular.
    paper.stop(paper_id, "changed my mind", LAUNCHED + 10 * SECOND, toy.dir)
    assert trials.read().events[-1]["end"] == START.isoformat()
    with pytest.raises(paper.Refused, match="it already stopped at .*: changed my mind"):
        paper.stop(paper_id, "again", LAUNCHED + MINUTE, toy.dir)
    toy.pull(START - 2 * DAY, START + HOUR)
    went = toy.update(paper_id, START + HOUR)
    assert went.state == paper.STOPPED and "nothing to simulate" in went.lines[0]
    # Nunca tendrá ninguna pasada: --all no gasta un proceso en él (revisor del papel, m-6).
    assert paper.update_all(START + 2 * HOUR, toy.dir, fresh=False) == []


def test_the_cli_stops_a_paper(
    toy: Toy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(paper, "only_main", lambda repo: None)
    monkeypatch.setattr(paper, "clock", lambda: START + HOUR)
    paper_id = toy.start()
    cli.main(["paper", "stop", paper_id, "--reason", "enough"])
    assert "stopped: enough" in capsys.readouterr().out
    with pytest.raises(SystemExit, match=f"paper stop {paper_id} refused: it already stopped"):
        cli.main(["paper", "stop", paper_id, "--reason", "again"])
    for wrong in (["paper", "stop", paper_id], ["paper", paper_id, "--reason", "x"],
                  ["paper", "stop"], ["paper", "--all", "--reason", "x"]):  # fmt: skip
        with pytest.raises(SystemExit) as exc:
            cli.main(wrong)
        assert exc.value.code == 2


def test_all_passes_each_paper_in_a_new_process(toy: Toy) -> None:
    # Sin los parches de este proceso: el hijo carga el código y toma los hashes él mismo.
    first, second = toy.start(), toy.start(toy.config(name="six", levels=6))
    toy.pull(START - 2 * DAY, START + HOUR)
    said: list[str] = []
    went = paper.update_all(START + HOUR, toy.dir, said.append)
    assert went == [(first, None), (second, None)]
    assert all(status_of(p)["pass"]["upto"] == (START + HOUR).isoformat() for p in (first, second))
    assert said[0].startswith(f"== {first}\n{paper.NOT_EVIDENCE}")


def test_a_stop_after_its_last_bar_was_passed_ends_it_without_simulating_it_again(
    toy: Toy,
) -> None:
    # Revisor del papel, M-1 (su P1, en 1h): la barra de las 13:00 se pasa a las 13:16 y se para a
    # las 13:30; su `end` es 14:00, así que esa pasada ya llega a él.
    paper_id = toy.start(toy.config(bar="1h"))
    toy.pull(HOURLY - 2 * DAY, HOURLY + HOUR, coarse=LADDER)
    assert toy.update(paper_id, HOURLY + HOUR + 16 * MINUTE).wrote
    paper.stop(paper_id, "enough", HOURLY + 90 * MINUTE, toy.dir)
    toy.pull(HOURLY + HOUR, HOURLY + 3 * HOUR, coarse=LADDER)
    for n in range(2):
        went = toy.update(paper_id, HOURLY + 3 * HOUR + n * MINUTE)
        assert not went.wrote and went.lines == ["its last pass reaches its end "
                                                 "(2026-12-18T13:00:00+00:00): done"]  # fmt: skip
    status = status_of(paper_id)
    assert status["pass"]["final"] and status["state"] == paper.STOPPED
    assert status["end"] == "2026-12-18T14:00:00+00:00"
    passes = paper.location() / paper_id / paper.PASSES
    assert sorted(p.name for p in passes.iterdir()) == ["20261218-130000"]
    assert paper.update_all(HOURLY + 4 * HOUR, toy.dir, fresh=False) == []
    # Su línea dice `final: false` y no se reescribe: otra lo marca, una vez (revisor del cierre,
    # m-c6).
    (line, mark) = passed(paper_id)
    assert not line["final"] and line["kept"]
    assert mark == mark | {"pass": "20261218-130000", "mark": "final", "final": True,
                           "end": "2026-12-18T14:00:00+00:00"}  # fmt: skip


@pytest.mark.parametrize("cut", ["saving", "before its line", "before its status"])
def test_a_pass_cut_halfway_is_done_again_without_rewriting_a_kept_one(
    toy: Toy, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    # Revisor del papel, M-5 (sus P5 y P5b): lo que deja a medias no atasca la siguiente.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    passes = paper.location() / paper_id / paper.PASSES
    real_save, real_append, real_status = paper.store.save, paper.append_pass, paper.write_status

    def saving(runs: Path, *args: object, **kwargs: object) -> Path:
        (runs / ".20261218-110900.partial").mkdir(parents=True)
        raise KeyboardInterrupt

    def killed(*args: object) -> None:
        raise KeyboardInterrupt

    if cut == "saving":
        monkeypatch.setattr(paper.store, "save", saving)
    elif cut == "before its line":
        monkeypatch.setattr(paper, "append_pass", killed)
    else:
        monkeypatch.setattr(paper, "write_status", killed)
    with pytest.raises(KeyboardInterrupt):
        toy.update(paper_id, START + HOUR)
    # Guardada y apuntada, o guardada entera sin su línea (revisor del cierre, m-c2): no se
    # reescribe.
    kept = (passes / "20261218-110900").is_dir() and cut != "saving"
    run = passes / "20261218-110900" / "run.json"
    made = run.stat().st_mtime_ns if kept else None
    monkeypatch.setattr(paper.store, "save", real_save)
    monkeypatch.setattr(paper, "append_pass", real_append)
    monkeypatch.setattr(paper, "write_status", real_status)
    went = toy.update(paper_id, START + HOUR)
    assert went.state == paper.RUNNING
    assert sorted(p.name for p in passes.iterdir()) == ["20261218-110900"]
    assert status_of(paper_id)["pass"]["name"] == "20261218-110900"
    assert [x["pass"] for x in passed(paper_id)] == ["20261218-110900"]
    if kept:
        assert run.stat().st_mtime_ns == made
    # Nunca comparada consigo misma (revisor del cierre, m-c3): sin otra antes, la primera.
    assert status_of(paper_id)["pass"]["past"] == {"compared": False, "why": "its first pass"}


def test_a_complete_pass_without_its_line_nor_its_status_is_adopted(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del cierre, m-c2 (su C2b): dos fallos a la vez, la línea cortada y `status.json`
    # perdido. La carpeta entera es la misma pasada: se adopta, no se borra ni se reescribe.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    toy.pull(START + HOUR, START + 2 * HOUR)
    toy.update(paper_id, START + 2 * HOUR)
    folder = paper.location() / paper_id
    log = folder / paper.PASSES_LOG
    first, second = log.read_text().splitlines()
    log.write_text(f"{first}\n{second[:40]}")
    (folder / paper.STATUS).unlink()
    run = folder / paper.PASSES / "20261218-120900" / "run.json"
    made = run.stat().st_mtime_ns
    assert toy.update(paper_id, START + 2 * HOUR).state == paper.RUNNING
    assert run.stat().st_mtime_ns == made
    assert [x["pass"] for x in passed_kept(paper_id)] == ["20261218-110900", "20261218-120900"]
    assert status_of(paper_id)["pass"]["past"]["against"] == "20261218-110900"
    # Una que no es la misma (otra curva) no se adopta: se borra y se guarda de nuevo.
    equity = run.parent / "equity.parquet"
    table = pd.read_parquet(equity)
    good = float(table["equity"].iloc[0])
    table["equity"] = table["equity"] + 1.0
    log.write_text(first + "\n")
    table.to_parquet(equity, index=False)
    (folder / paper.STATUS).unlink()
    toy.update(paper_id, START + 2 * HOUR)
    assert float(pd.read_parquet(equity)["equity"].iloc[0]) == good


def passed_kept(paper_id: str) -> list[dict]:
    """Las líneas de `passes.jsonl` de las pasadas guardadas de un papel."""
    return [x for x in passed(paper_id) if x.get("kept")]


def test_a_paper_dead_before_its_first_bar_gets_its_status(toy: Toy) -> None:
    # Revisor del cierre, m-c4 (su C6): muerto ahí y sin `status.json`, --all lo sigue listando
    # hasta escribirlo; parado a mano ahí, no.
    paper_id = toy.start()
    trials.append({"event": paper.STOP, "run_id": paper_id, "reason": paper.STRATEGY_CHANGED,
                   "text": "the code changed", "end": START.isoformat()})  # fmt: skip
    (paper.location() / paper_id / paper.STATUS).unlink()
    assert paper.update_all(START + HOUR, toy.dir, fresh=False) == [(paper_id, None)]
    assert status_of(paper_id)["state"] == paper.DEAD
    assert paper.update_all(START + 2 * HOUR, toy.dir, fresh=False) == []


def test_a_fixed_clock_is_only_for_the_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(paper.NOW, START.isoformat())
    assert paper.clock() == START
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    with pytest.raises(RuntimeError, match="only the tests may fix the clock"):
        paper.clock()


def test_a_death_cut_before_its_status_is_written_on_the_next_call(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del papel, m-4 (su P11).
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    changed_strategy(monkeypatch)
    toy.pull(START + HOUR, START + 2 * HOUR)
    with pytest.raises(paper.Refused, match="this pass is refused"):  # Pap-7 = b: la primera
        toy.update(paper_id, START + 2 * HOUR)
    real = paper.write_status

    def killed(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(paper, "write_status", killed)
    with pytest.raises(KeyboardInterrupt):
        toy.update(paper_id, START + 2 * HOUR)
    monkeypatch.setattr(paper, "write_status", real)
    assert status_of(paper_id)["state"] == paper.RUNNING
    assert toy.update(paper_id, START + 3 * HOUR).state == paper.DEAD
    status = status_of(paper_id)
    assert status["state"] == paper.DEAD and status["reason"] == trials.read().events[-1]["text"]
    assert paper.update_all(START + 4 * HOUR, toy.dir, fresh=False) == []


def test_finished_comes_from_its_last_pass_and_not_from_the_clock(toy: Toy) -> None:
    # Revisor del papel, M-2 (sus P2b y P2). Con el reloj pasado de `end` y sin sus datos, sigue
    # corriendo, y dice por qué.
    minute = toy.start(days=1)
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(minute, START + HOUR)
    toy.pull(START + HOUR, START + 2 * HOUR)
    went = toy.update(minute, START + DAY + HOUR)
    status = status_of(minute)
    assert went.state == status["state"] == paper.RUNNING and not status["pass"]["final"]
    assert status["reason"] == (
        f"its window ended at {START + DAY}, and its last pass reaches "
        f"{(START + 2 * HOUR).isoformat()}: waiting for the data up to its end"
    )
    # En 1h la última barra cierra una hora antes de `end`: con ella, acabado, aunque el reloj no
    # haya llegado.
    hourly = toy.start(toy.config(name="hourly", bar="1h"), days=1)
    end = HOURLY + DAY
    toy.pull(HOURLY - 2 * DAY, end - HOUR, coarse=LADDER)
    went = toy.update(hourly, end - 30 * MINUTE)
    status = status_of(hourly)
    assert went.state == status["state"] == paper.FINISHED and status["pass"]["final"]
    assert status["pass"]["upto"] == (end - HOUR).isoformat()
    # Nació final: la llamada siguiente no la marca (revisor del papel, n-1).
    assert "reaches its end" in toy.update(hourly, end + HOUR).lines[0]
    assert not any("mark" in x for x in passed(hourly))


@pytest.mark.parametrize(
    ("params", "says"),
    [
        ({"levels": 1}, "the strategy rejects its parameters: .*levels: at least 3"),
        ({"levels": 4000}, "the strategy rejects its parameters"),
        ({"stop_k": -1.0}, "the strategy rejects its parameters: .*stop_k cannot be negative"),
        ({"range_days": 5}, "the strategy cannot start: .*5 days"),
    ],
)
def test_a_grid_that_could_never_run_is_not_launched(toy: Toy, params: dict, says: str) -> None:
    # Revisor del papel, M-3 (su P3): validado también con la ventana corrida a la última barra
    # del catálogo, donde a su rango no le falta nada.
    with pytest.raises(paper.Refused, match=says):
        toy.start(toy.config(**params))
    assert not launches() and not paper.location().exists()


def test_it_refuses_a_start_whose_first_bar_is_already_in_the_catalog(toy: Toy) -> None:
    with pytest.raises(paper.Refused, match="is the clock of this PC right"):
        toy.start(now=LAUNCHED - 3 * HOUR)
    assert not launches()


@pytest.mark.parametrize("written", ["catalog with a trailing slash", "budget = capital"])
def test_the_same_config_written_another_way_is_the_same(toy: Toy, written: str) -> None:
    # Revisor del papel, m-2 (su P9).
    first = toy.start()
    text = toy.toml.read_text()
    if written == "budget = capital":
        text = text.replace("levels = 5", "levels = 5, budget = 1000.0")
    else:
        text = text.replace(f'"{toy.catalog}"', f'"{toy.catalog}/"')
    variant = toy.dir / "variant.toml"
    variant.write_text(text)
    with pytest.raises(paper.Refused, match=f"already runs in paper as {first}"):
        toy.start(variant, now=LAUNCHED + MINUTE)


def test_a_name_that_makes_no_id_is_refused(toy: Toy) -> None:
    # Revisor del papel, m-3 (su P8): con barras, su carpeta saldría de `paper/`.
    escaped = toy.dir / "escaped.toml"
    escaped.write_text(toy.toml.read_text().replace('name = "paper-grid"', 'name = "../../x"'))
    with pytest.raises(paper.Refused, match="which is not one"):
        toy.start(escaped)
    assert not launches() and not paper.location().exists()


def test_a_run_that_cannot_be_prepared_says_why_in_its_status(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)

    def rejects(*args: object, **kwargs: object) -> None:
        raise ValueError("crossed candles")

    monkeypatch.setattr(paper.runner, "prepare", rejects)
    with pytest.raises(paper.Refused, match="its run cannot be prepared: ValueError: crossed"):
        toy.update(paper_id, START + HOUR)
    assert (
        status_of(paper_id)["reason"] == "its run cannot be prepared: ValueError: crossed candles"
    )


def test_a_busy_catalog_is_a_refusal_that_names_the_paper(toy: Toy) -> None:
    # Revisor del papel, m-1 (su P4): no un fallo del programa.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    with open(toy.catalog / ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(paper.Refused, match=f"paper {paper_id} did not pass, nothing written"):
            toy.update(paper_id, START + HOUR)
        ((_, said),) = paper.update_all(START + HOUR, toy.dir, fresh=False)
    assert said is not None and said.startswith(f"refused: paper {paper_id} did not pass")
    assert toy.update(paper_id, START + HOUR).wrote


def test_a_child_of_all_that_dies_suddenly_does_not_stop_the_others(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del papel, m-5 (su P7): su pool se rompe; el siguiente tiene el suyo.
    first, second = toy.start(), toy.start(toy.config(name="six", levels=6))
    toy.pull(START - 2 * DAY, START + HOUR)
    monkeypatch.setenv(paper_child.DIES, first)
    monkeypatch.setattr(paper, "one", paper_child.dies_for_one)
    (dead, alive) = paper.update_all(START + HOUR, toy.dir)
    assert dead[0] == first and str(dead[1]).startswith("crashed: its process died")
    assert alive == (second, None)


def test_a_pass_reads_the_catalog_it_was_launched_with(
    toy: Toy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del papel, m-7 (su P20): un catálogo relativo, y la pasada desde otro directorio.
    monkeypatch.chdir(toy.dir)
    relative = toy.dir / "relative.toml"
    relative.write_text(toy.toml.read_text().replace(f'"{toy.catalog}"', '"data/catalog"'))
    paper_id = toy.start(relative)
    toy.pull(START - 2 * DAY, START + HOUR)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    went = toy.update(paper_id, START + HOUR)
    assert went.wrote and status_of(paper_id)["pass"]["upto"] == (START + HOUR).isoformat()


def test_it_warns_when_the_funding_is_behind_its_bars(toy: Toy) -> None:
    # Revisor del papel, m-11: un --pull cortado deja el 1m delante y el funding detrás.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.pull(START + HOUR, START + 3 * HOUR, funding=False)
    toy.update(paper_id, START + 3 * HOUR)
    assert (
        "the funding of Hyperliquid reaches 2026-12-18 11:00:00.048000+00:00, behind its bars "
        "(up to 2026-12-18 13:09:00+00:00): this pass is without the payments after it"
    ) in status_of(paper_id)["pass"]["warnings"]


def test_the_proxy_funding_is_left_out_when_the_run_does_not_read_it(toy: Toy) -> None:
    # Revisor del papel, m-12: el funding de Hyperliquid empieza antes de `start`.
    proxy = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
    rows = [
        FundingRateUpdate(
            instrument_id=proxy, rate=Decimal("0.0001"), interval=480, ts_event=t, ts_init=t
        )
        for t in pd.date_range(START - DAY, START, freq="8h").as_unit("ns").asi8
    ]
    ParquetDataCatalog(str(toy.catalog)).write_data(rows)
    cfg = config.from_dict(config.load(toy.toml).to_dict())
    cfg = paper.forced(cfg, START, START + DAY)
    series = set(paper.digests(toy.catalog, cfg, (START + HOUR).value).series)
    assert "funding_rate_update/BTC-USD-PERP.HYPERLIQUID" in series
    assert "funding_rate_update/BTCUSDT-PERP.BINANCE" not in series
    early = paper.forced(cfg, START - 3 * DAY, START)
    assert "funding_rate_update/BTCUSDT-PERP.BINANCE" in set(
        paper.digests(toy.catalog, early, (START + HOUR).value).series
    )


def test_a_status_or_a_line_cut_by_a_power_cut_does_not_jam_it(toy: Toy) -> None:
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    folder = paper.location() / paper_id
    (folder / paper.STATUS).write_text('{"state": "runn')
    with open(folder / paper.PASSES_LOG, "a") as f:
        f.write('{"pass": "20261218-1')
    toy.pull(START + HOUR, START + 2 * HOUR)
    assert toy.update(paper_id, START + 2 * HOUR).wrote
    lines = (folder / paper.PASSES_LOG).read_text().splitlines()
    assert (
        lines[1] == '{"pass": "20261218-1 (cut)'
        and json.loads(lines[2])["pass"] == "20261218-120900"
    )
    # La guarda sigue comparando con la última guardada.
    assert status_of(paper_id)["pass"]["past"]["against"] == "20261218-110900"


def test_a_damaged_line_of_the_log_is_said_and_not_taken_for_a_first_pass(toy: Toy) -> None:
    # Revisor 2d, m-1: la última, entera y con su salto pero con un byte dañado, no es un corte.
    said = f"1 line of {paper.PASSES_LOG} cannot be read (a power cut, or a damaged file): skipped"
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    assert said not in status_of(paper_id)["warnings"]
    log = paper.location() / paper_id / paper.PASSES_LOG
    log.write_bytes(log.read_bytes().replace(b":", b"\xff", 1))
    for hours in (2, 3):  # la primera la cierra con la marca; después se sigue diciendo
        toy.pull(START + (hours - 1) * HOUR, START + hours * HOUR)
        assert toy.update(paper_id, START + hours * HOUR).wrote
        status = status_of(paper_id)
        assert status["warnings"].count(said) == 1
        told = "the past is not checked: no earlier pass can be read in passes.jsonl"
        assert (told in status["pass"]["warnings"]) == (hours == 2)


def test_a_call_reads_its_passes_log_once(toy: Toy, monkeypatch: pytest.MonkeyPatch) -> None:
    # Revisor de la parte 2, m-7: a 182 días son 26 MiB, y una pasada lo leía entero cuatro veces.
    paper_id = toy.start()
    real = cast(Callable[..., IO[Any]], open)
    reads: list[str] = []

    def counted(file: object, mode: str = "r", *args: object, **kwargs: object) -> IO[Any]:
        # Para añadir (`append_pass`) no lo lee entero: mira solo su última línea.
        if Path(str(file)).name == paper.PASSES_LOG and "a" not in mode:
            reads.append(mode)
        return real(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counted)
    monkeypatch.setattr("io.open", counted)  # el de `Path.open` y `Path.read_text`
    for hours in (1, 2, 3):
        toy.pull(START + (hours - 1) * HOUR if hours > 1 else START - 2 * DAY,
                 START + hours * HOUR)  # fmt: skip
        reads.clear()
        assert toy.update(paper_id, START + hours * HOUR).wrote
        assert len(reads) == (1 if hours > 1 else 0)  # en la primera aún no existe
    reads.clear()
    assert not toy.update(paper_id, START + 4 * HOUR).wrote  # sin vela nueva: también una
    assert len(reads) == 1


def test_a_broken_line_in_the_middle_is_refused_without_a_new_candle(toy: Toy) -> None:
    # Por esto se lee entero aunque no haya vela nueva, y no solo su final.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    log = paper.location() / paper_id / paper.PASSES_LOG
    good = log.read_text()
    log.write_text(f"{good}{{broken}}\n{good}")
    with pytest.raises(paper.Refused, match="line 2 is not JSON"):
        toy.update(paper_id, START + HOUR)
    log.write_text(f"{good}{{broken}}\n")  # la última, aunque parezca entera, se perdona
    assert not toy.update(paper_id, START + HOUR).wrote


LOGGED = [
    {"pass": n, "kept": True, "code": {"simulator_sha256": n}, "past": {"said": "añadida — sí"}}
    for n in ("a", "b", "c", "d")
]


def logged(*lines: dict) -> bytes:
    """Unas líneas de `passes.jsonl`, como las escribe `append_pass`."""
    return b"".join(json.dumps(x, ensure_ascii=False).encode() + b"\n" for x in lines)


def test_a_last_line_cut_at_any_byte_never_jams_the_paper(tmp_path: Path) -> None:
    # Revisor del cierre, m-1: cortada tras una `}` interior, la siguiente línea la dejaba a
    # mitad y el papel se negaba para siempre.
    a, b, c, d = LOGGED
    log = tmp_path / paper.PASSES_LOG
    whole = logged(b)
    for cut in range(len(whole) + 1):
        good = [a, b] if cut >= len(whole) - 1 else [a]  # le falta solo su salto: se conserva
        log.write_bytes(logged(a) + whole[:cut])
        assert paper.read_lines(tmp_path) == good
        for n, line in enumerate((c, d), start=1):  # dos pasadas detrás
            paper.append_pass(tmp_path, line)
            assert paper.read_lines(tmp_path) == [*good, *(c, d)[:n]]
        assert log.read_bytes().count(paper.CUT) == (0 < cut < len(whole) - 1)
    # Otro corte mientras se cierra la cortada y se escribe detrás, en cada byte de lo escrito.
    begun = logged(a) + whole[: whole.index(b"}") + 1]
    log.write_bytes(begun)
    paper.append_pass(tmp_path, c)
    written = log.read_bytes()
    for cut in range(len(begun), len(written) + 1):
        log.write_bytes(written[:cut])
        good = [a, c] if cut >= len(written) - 1 else [a]
        assert paper.read_lines(tmp_path) == good
        for n in (1, 2):
            paper.append_pass(tmp_path, d)
            assert paper.read_lines(tmp_path) == [*good, *[d] * n]


@pytest.mark.parametrize(
    "broken",
    [b'{"pass": "b"', b'{"pass": "b", "code": {"x": 1}', b"{broken}", b"(cut)", b"", b"[1]",
     b'{"pass": "b"} (cut) ', '{"pass": "ñ'.encode()[:-1]],
)  # fmt: skip
def test_a_broken_line_in_the_middle_without_the_mark_is_refused(
    tmp_path: Path, broken: bytes
) -> None:
    # Acabe o no en `}`: una rota que no cerró `append_pass` es un archivo estropeado.
    lines = [logged(x) for x in LOGGED]
    log = tmp_path / paper.PASSES_LOG
    for at in range(len(lines)):
        log.write_bytes(b"".join([*lines[:at], broken + b"\n", *lines[at:]]))
        with pytest.raises(paper.Refused, match=f"line {at + 1} is not JSON"):
            paper.read_log(tmp_path)
    # La última se perdona, también con su salto, y la siguiente la cierra con la marca.
    log.write_bytes(b"".join([*lines, broken + b"\n"]))
    assert paper.read_lines(tmp_path) == LOGGED
    paper.append_pass(tmp_path, LOGGED[0])
    assert log.read_bytes() == b"".join([*lines, broken + paper.CUT, lines[0]])
    assert paper.read_lines(tmp_path) == [*LOGGED, LOGGED[0]]


@pytest.mark.parametrize(
    "broken", [b'{"pass": "b"}}', b'{"pass": "b"', '{"pass": "ñ'.encode()[:-1]]
)
def test_the_recipe_for_a_broken_line_in_the_middle_works(tmp_path: Path, broken: bytes) -> None:
    # La de docs/backtest.md, "Papel", con el número de línea que da la negativa.
    lines = [logged(x) for x in LOGGED]
    log = tmp_path / paper.PASSES_LOG
    log.write_bytes(b"".join([*lines[:2], broken + b"\n", *lines[2:]]))
    with pytest.raises(paper.Refused, match="line 3 is not JSON"):
        paper.read_log(tmp_path)
    subprocess.run(["sed", "-i", "3s/$/ (cut)/", str(log)], check=True)
    assert log.read_bytes() == b"".join([*lines[:2], broken + paper.CUT, *lines[2:]])
    assert (paper.read_lines(tmp_path), paper.read_log(tmp_path).cut) == (LOGGED, 1)


def test_the_last_line_is_found_whatever_its_length(tmp_path: Path) -> None:
    log = tmp_path / paper.PASSES_LOG  # se lee desde el final, por trozos de 64 KiB
    for size in (10, 2**16 - 1, 2**16, 2**16 + 1, 200_000):
        cut = b'{"pass": "' + b"x" * (size - 10)
        log.write_bytes(logged(LOGGED[0]) + cut)
        paper.append_pass(tmp_path, LOGGED[1])
        assert log.read_bytes() == logged(LOGGED[0]) + cut + paper.CUT + logged(LOGGED[1])


def test_the_line_to_compare_with_is_the_last_one_of_another_pass(tmp_path: Path) -> None:
    def log_of(*names: str) -> paper.Log:
        lines = [json.dumps({"pass": n, "kept": True, "n": i}) for i, n in enumerate(names)]
        moved = json.dumps({"pass": "moved", "kept": False})
        (tmp_path / paper.PASSES_LOG).write_text("\n".join([*lines, moved]) + "\n")
        return paper.read_log(tmp_path)

    assert paper.read_log(tmp_path) == paper.Log()
    for names, name, expected in (
        (("a",), "a", None),
        (("a",), "b", 0),
        (("a", "b", "c"), "d", 2),
        (("a", "b", "c"), "c", 1),
        (("a", "b", "b"), "b", 0),
        (("a", "b", "a"), "a", 1),
        (("a", "b", "c"), "a", 2),  # una de antes: contra la última
    ):
        line = log_of(*names).before(name)
        assert (None if line is None else line["n"]) == expected


def test_the_code_of_a_pass_has_its_python_and_machine() -> None:
    code = paper.pass_code("0" * 64)
    assert code["python"] == platform.python_version()
    assert code["machine"] == f"{sys.platform}-{platform.machine()}"


def test_a_look_ahead_of_one_bar_is_caught_by_the_photo(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Cayi, Pap-6 = b (revisor del papel, M-4, su P6): el motor ve en cada barra los precios de
    # la siguiente. Los fills y la curva de antes del corte no cambian; la foto del motor en el
    # corte, sí: con el salto que viene, el grid se para en la última barra de la anterior. Solo
    # porque el salto llega justo tras el corte: el límite, en el test siguiente.
    real = runner.strategy_bars

    def peeking(*args: object) -> list[Bar]:
        bars = real(*args)  # pyright: ignore[reportArgumentType]  (los de `strategy_bars`)
        ahead = [*bars[1:], bars[-1]]
        return [
            Bar(b.bar_type, a.open, a.high, a.low, a.close, a.volume, b.ts_event, b.ts_init)
            for b, a in zip(bars, ahead, strict=True)
        ]

    monkeypatch.setattr(runner, "strategy_bars", peeking)
    paper_id = toy.start(toy.config(name="tight", stop_k=1.0))
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    assert status_of(paper_id)["pass"]["orders"]  # en su corte, el grid tenía órdenes
    toy.pull(START + HOUR, START + 2 * HOUR, lambda t: wavy(START)(t) + 600.0)
    went = toy.update(paper_id, START + 2 * HOUR)
    assert went.state == paper.DEAD
    stop = trials.read().events[-1]
    assert stop["reason"] == paper.PAST_MOVED
    assert "the engine at its cut is not the photo of pass 20261218-110900 (" in stop["text"]
    moved = passed(paper_id)[-1]["past"]
    assert moved["moved"] and moved["past_restated"] == 0 and moved["photo_seen"]["orders"] == []


@pytest.mark.parametrize(("bar", "slope"), [("1m", 25.0), ("1h", 40.0)])
def test_many_passes_in_a_row_never_move(toy: Toy, bar: str, slope: float) -> None:
    # La versión corta de la sonda de falso rojo de Pap-6 = b (docs/backtest.md, "La sonda de falso
    # rojo"): una onda con tendencia, que va llenando el grid, y una pasada tras cada tramo.
    begin, step = (START, 7 * MINUTE) if bar == "1m" else (HOURLY, HOUR)
    coarse = () if bar == "1m" else LADDER

    def price(t: pd.Timestamp) -> float:
        return round(wavy(begin)(t) + slope * max(0.0, (t - begin) / HOUR), 1)

    paper_id = toy.start(toy.config(name="probe", bar=bar, levels=20), days=7)
    toy.pull(begin - 2 * DAY, begin, price, coarse=coarse)
    n = 10  # en 1m, 70 min: con un pago de funding en medio
    for i in range(n):
        toy.pull(begin + i * step, begin + (i + 1) * step, price, coarse=coarse)
        went = toy.update(paper_id, begin + (i + 1) * step + MINUTE)
        assert went.wrote and went.state == paper.RUNNING, went.lines
    pasts = [x["past"] for x in passed_kept(paper_id)]
    assert len(pasts) == n and pasts[0] == {"compared": False, "why": "its first pass"}
    assert all(p["compared"] and not p["moved"] and "photo" not in p for p in pasts[1:])
    # Y había algo que comparar: fills y órdenes abiertas.
    run = status_of(paper_id)["pass"]
    view = paper.location() / paper_id / paper.PASSES / run["name"]
    assert run["orders"] and len(pd.read_parquet(view / "fills.parquet"))


def with_stops(monkeypatch: pytest.MonkeyPatch, then_close: bool) -> None:
    """El grid envía, al ver llenarse cada nivel, un stop a 8 USD para toda la posición.

    Mayor que ella: el motor lo recorta al llenarlo. Con `then_close`, antes otro de medio nivel a 6
    USD, y al ver saltar uno, cierra lo que quede a mercado.
    """
    grid = importlib.import_module(GRID.split(":")[0]).GridNeutral
    real = grid.on_order_filled

    def on_order_filled(self: Any, event: OrderFilled) -> None:  # noqa: ANN401  (el grid)
        real(self, event)
        if event.order_type == OrderType.STOP_LIMIT and then_close:
            self.close_all_positions(self.config.instrument_id)
        if event.order_type != OrderType.LIMIT:
            return
        side = -1 if event.order_side == OrderSide.BUY else 1
        half = self.instrument.make_qty(event.last_qty.as_double() / 2)
        stops = [(6, half)] if then_close else []
        for away, qty in [*stops, (8, Quantity.from_str("5.00000"))]:
            trigger = event.last_px.as_double() + away * side
            self.submit_order(
                self.order_factory.stop_limit(
                    self.config.instrument_id,
                    OrderSide.BUY if side > 0 else OrderSide.SELL,
                    qty,
                    price=Price(round(trigger * (1 + 0.1 * side)), 1),
                    trigger_price=Price(trigger, 1),
                    reduce_only=True,
                )
            )

    monkeypatch.setattr(grid, "on_order_filled", on_order_filled)


@pytest.mark.parametrize("then_close", [False, True], ids=["stops", "stops-and-close"])
def test_many_passes_of_a_grid_with_stops_never_move(
    toy: Toy, monkeypatch: pytest.MonkeyPatch, then_close: bool
) -> None:
    # Una pasada por minuto, para cortar en la vela misma en que un stop se llena recortado, salta
    # nada más enviarlo o recibe su respuesta: con la cantidad final, o con la respuesta ya hecha,
    # la foto no cuadraba y el papel moría sin que nada se hubiera movido.
    with_stops(monkeypatch, then_close)

    def price(t: pd.Timestamp) -> float:
        return round(wavy(START)(t) + 6 * math.sin((t - START) / MINUTE * 1.7), 1)

    paper_id = toy.start(toy.config(name="stops", levels=40), days=7)
    toy.pull(START - 2 * DAY, START, price, wick=12.0)
    n = 14
    for i in range(n):
        toy.pull(START + i * MINUTE, START + (i + 1) * MINUTE, price, wick=12.0)
        went = toy.update(paper_id, START + (i + 1) * MINUTE + SECOND)
        assert went.wrote and went.state == paper.RUNNING, went.lines
    lines = passed_kept(paper_id)
    pasts = [x["past"] for x in lines]
    assert len(pasts) == n and all(p["compared"] and not p["moved"] for p in pasts[1:])
    # Y pasó lo que tenía que pasar: stops recortados, y los que esperaban en alguna foto.
    status = status_of(paper_id)["pass"]
    view = paper.location() / paper_id / paper.PASSES / status["name"]
    orders = pd.read_parquet(view / "orders.parquet")
    cut = orders[(orders.submitted_qty == 5.0) & (orders.status == "FILLED")]
    assert len(cut) >= 3 and (cut.quantity < 5.0).all()
    waiting = [o for x in lines for o in x["photo"]["orders"]]
    assert any(len(o) == 4 for o in waiting)
    assert any(o[1] is None for o in waiting) == then_close  # el cierre, enviado y sin llegar
    # Lo que se enseña: sus cifras y sus avisos, y el reparto del grid, que cuadra.
    # La primera posición sin su stop solo sale si hay alguna, y aquí todas lo tuvieron.
    always = set(incubate.STOP_CONTEXT) - {"first_position_without_its_stop"}
    assert set(status["stop_orders"]) == always
    assert status["stop_orders"]["positions_without_their_stop"] == 0
    assert status["stop_orders"]["stops_sent_on_fills"] >= len(cut)
    split = grid_pnl.read(view)
    assert split is not None and split.check == "ok"
    assert grid_pnl.STOP_LOSS in set(split.lots["exit"])


def test_a_paper_says_which_position_never_had_its_stop(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Un stop de cada lado sin tener posición, una barra después de poner los niveles: se rechazan
    # los dos, y el grid opera sin ellos. En la misma barra que los niveles, el run fallaría.
    grid = importlib.import_module(GRID.split(":")[0]).GridNeutral
    start, real = grid.on_start, grid.on_bar

    def on_start(self: Any) -> None:  # noqa: ANN401  (el grid)
        self.bars = 0
        start(self)

    def on_bar(self: Any, bar: Bar) -> None:  # noqa: ANN401  (el grid)
        real(self, bar)
        self.bars += 1
        if self.bars != 2:
            return
        iid, qty = self.config.instrument_id, Quantity.from_str("0.01000")
        assert self.portfolio.is_flat(iid)
        for side, trigger, limit in (
            (OrderSide.SELL, "5000.0", "4975.0"),
            (OrderSide.BUY, "20000.0", "20100.0"),
        ):
            self.submit_order(
                self.order_factory.stop_limit(iid, side, qty, price=Price.from_str(limit),
                                              trigger_price=Price.from_str(trigger),
                                              reduce_only=True)
            )  # fmt: skip

    monkeypatch.setattr(grid, "on_start", on_start)
    monkeypatch.setattr(grid, "on_bar", on_bar)
    monkeypatch.setattr(grid, "on_order_rejected", lambda self, event: None, raising=False)
    price = wavy(START)
    paper_id = toy.start(toy.config(name="naked", levels=40), days=7)
    toy.pull(START - 2 * DAY, START + HOUR, price, wick=12.0)
    went = toy.update(paper_id, START + HOUR + SECOND)
    assert went.wrote and went.state == paper.RUNNING, went.lines
    did = status_of(paper_id)["pass"]["stop_orders"]
    assert did["stops_rejected"] == 2 and 1 <= did["positions_without_their_stop"] <= 2
    told = did["first_position_without_its_stop"]
    assert told.startswith("the stop ") and "there was no position for it to close" in told


def strategy_peeks(monkeypatch: pytest.MonkeyPatch) -> None:
    """El grid decide en cada barra con el cierre de la siguiente; el motor ve las de verdad."""
    grid = importlib.import_module(GRID.split(":")[0]).GridNeutral
    real_bars, real_on_bar = runner.strategy_bars, grid.on_bar
    ahead: dict[int, Bar] = {}

    def recording(*args: object) -> list[Bar]:
        bars = real_bars(*args)  # pyright: ignore[reportArgumentType]  (los de `strategy_bars`)
        ahead.clear()
        ahead.update({b.ts_init: a for b, a in zip(bars, bars[1:], strict=False)})
        return bars

    def on_bar(self: object, b: Bar) -> None:
        if (a := ahead.get(b.ts_init)) is not None:
            high, low = max(b.high, a.close), min(b.low, a.close)
            b = Bar(b.bar_type, b.open, high, low, a.close, b.volume, b.ts_event, b.ts_init)
        real_on_bar(self, b)

    monkeypatch.setattr(runner, "strategy_bars", recording)
    monkeypatch.setattr(grid, "on_bar", on_bar)


@pytest.mark.parametrize(
    ("after", "peeks"), [(0, True), (1, True), (20, True), (59, True), (1, False)]
)
def test_the_photo_misses_a_look_ahead_of_one_bar_away_from_the_cuts(
    toy: Toy, monkeypatch: pytest.MonkeyPatch, after: int, peeks: bool
) -> None:
    # El límite de Pap-6 = b, declarado (Cayi, 2026-12-26; revisor de la parte 2, M-2, su D2; en
    # docs/backtest.md, "Lo que no cubre"): el grid para una barra antes del salto que lo saca de
    # su rango. Con el salto justo tras el corte, su efecto cae en la barra de la foto y el papel
    # muere; `after` barras después, cae entre dos cortes: las dos pasadas lo llevan igual.
    if peeks:
        strategy_peeks(monkeypatch)
    jump = START + HOUR + after * MINUTE  # la vela que abre aquí cierra 600 más arriba
    paper_id = toy.start(toy.config(name="tight", stop_k=1.0))
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    states = []
    for h in (2, 3):
        prices: Prices = lambda t: wavy(START)(t) + (600.0 if t > jump else 0.0)  # noqa: E731
        toy.pull(START + (h - 1) * HOUR, START + h * HOUR, prices)
        states.append(toy.update(paper_id, START + h * HOUR).state)
        if states[-1] == paper.DEAD:
            break
    if after == 0:
        assert states == [paper.DEAD]
        assert "is not the photo of pass 20261218-110900" in trials.read().events[-1]["text"]
        return
    assert states == [paper.RUNNING, paper.RUNNING]
    past = status_of(paper_id)["pass"]["past"]
    assert past["compared"] and not past["moved"]
    # Y sí miraba: se paró en el cierre de antes del salto; el honrado, en el del salto.
    name = status_of(paper_id)["pass"]["name"]
    run = paper.location() / paper_id / paper.PASSES / name / "metrics.json"
    stopped = pd.Timestamp(json.loads(run.read_text())["grid_stop_ts"])
    assert stopped == (jump if peeks else jump + MINUTE)


def test_a_first_fill_after_the_cut_of_a_pass_without_fills_is_not_a_red(toy: Toy) -> None:
    # La sonda de falso rojo de Pap-6 b (2026-12-19): el pasado vacío de un run sin ningún fill
    # (guardado sin columnas) y el de uno con fills solo después del corte son el mismo.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + 5 * MINUTE)
    toy.update(paper_id, START + 5 * MINUTE)
    assert not len(pd.read_parquet(paper.location() / paper_id / paper.PASSES /
                                   "20261218-101400" / "fills.parquet"))  # fmt: skip
    toy.pull(START + 5 * MINUTE, START + 2 * HOUR)
    went = toy.update(paper_id, START + 2 * HOUR)
    assert went.state == paper.RUNNING
    past = status_of(paper_id)["pass"]["past"]
    assert past["compared"] and not past["moved"]
    assert len(pd.read_parquet(paper.location() / paper_id / paper.PASSES /
                               "20261218-120900" / "fills.parquet"))  # fmt: skip


def test_a_pass_is_refused_without_enough_memory_writing_nothing(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Añadido 2 del coordinador: una negativa, antes de simular, sin escribir nada.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    folder = paper.location() / paper_id

    def written() -> dict[Path, bytes]:  # sin el candado, un archivo vacío que deja toda llamada
        return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file() and p.name != ".lock"}

    before = written()
    monkeypatch.setenv(paper.MEMORY, str(paper.MIN_AVAILABLE_MIB - 1))
    with pytest.raises(paper.Refused, match=f"only {paper.MIN_AVAILABLE_MIB - 1} MiB of memory"):
        toy.update(paper_id, START + HOUR)
    assert written() == before
    monkeypatch.setenv(paper.MEMORY, str(paper.MIN_AVAILABLE_MIB))
    assert toy.update(paper_id, START + HOUR).wrote
    # Sin poder leerla (otro sistema), no se niega por ella.
    monkeypatch.setattr(paper, "memory_rooms", list)
    toy.pull(START + HOUR, START + 2 * HOUR)
    assert toy.update(paper_id, START + 2 * HOUR).wrote


def test_a_child_of_all_takes_the_memory_that_its_test_fixes(
    toy: Toy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la parte 2, m-10: los hijos no ven los parches de su padre; el entorno, sí. Si
    # miraran la memoria de verdad, esta máquina tendría que estar en 7 MiB.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    monkeypatch.setenv(paper.MEMORY, "7")
    ((one, said),) = paper.update_all(START + HOUR, toy.dir)
    assert one == paper_id and said is not None and said.startswith("refused: only 7 MiB")


def test_a_fixed_memory_is_only_for_the_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(paper.MEMORY, "7")
    ((free, needed),) = ((r.free, r.needed) for r in paper.memory_rooms())
    assert (free, needed) == (7, paper.MIN_AVAILABLE_MIB)
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    with pytest.raises(RuntimeError, match="only the tests may fix the memory"):
        paper.memory_rooms()


def test_the_memory_is_read_from_this_machine() -> None:
    assert all(r.free >= 0 for r in paper.memory_rooms())


MIB = 2**20


def fake_memory(root: Path, own: str = "0::/system.slice/paper.service") -> tuple[Path, Path]:
    """Un /proc y un /sys/fs/cgroup de mentira: 3000 MiB en la máquina, sin ningún techo."""
    proc, cgroups = root / "proc", root / "cgroup"
    (proc / "self").mkdir(parents=True)
    (proc / "meminfo").write_text(f"MemTotal: {4000 * 1024} kB\nMemAvailable: {3000 * 1024} kB\n")
    (proc / "self" / "cgroup").write_text(f"{own}\n")
    ceiling(cgroups / "system.slice", None, 900)
    ceiling(cgroups / "system.slice" / "paper.service", None, 400)
    return proc, cgroups


def ceiling(
    level: Path, top: int | None, used: int, cache: int = 0, high: int | None = None
) -> None:
    """Escribe los archivos de memoria de un cgroup, en MiB: techos (None, sin él), uso y caché."""
    level.mkdir(parents=True, exist_ok=True)
    for file, limit in (("memory.max", top), ("memory.high", high)):
        (level / file).write_text("max\n" if limit is None else f"{limit * MIB}\n")
    (level / "memory.current").write_text(f"{used * MIB}\n")
    (level / "memory.stat").write_text(f"anon {used * MIB}\ninactive_file {cache * MIB}\n")


def least_free(proc: Path, cgroups: Path) -> int | None:
    """Lo menos que deja algún límite de memoria, en MiB; None si no se lee ninguno."""
    return min((r.free for r in paper.memory_rooms(proc, cgroups)), default=None)


def test_the_memory_respects_the_ceilings_of_its_cgroup(tmp_path: Path) -> None:
    proc, cgroups = fake_memory(tmp_path)
    unit = cgroups / "system.slice" / "paper.service"
    assert least_free(proc, cgroups) == 3000  # `max`: sin techo, la de la máquina
    ceiling(unit, 1536, 400)
    assert least_free(proc, cgroups) == 1136  # el suyo
    ceiling(cgroups / "system.slice", 1500, 900)
    assert least_free(proc, cgroups) == 600  # el de su padre, más estrecho
    ceiling(cgroups / "system.slice", None, 900)
    # La caché de archivos se puede soltar: recién leído el catálogo, no cuenta como ocupada.
    ceiling(unit, 1536, 1500, cache=1100)
    assert least_free(proc, cgroups) == 1136
    ceiling(unit, 1536, 1600)  # por encima de su techo: nada, no un número negativo
    assert least_free(proc, cgroups) == 0
    ceiling(unit, 8000, 400)  # un techo más ancho que lo que hay: manda la máquina
    assert least_free(proc, cgroups) == 3000


def test_a_level_of_the_cgroup_that_cannot_be_read_is_left_out(tmp_path: Path) -> None:
    proc, cgroups = fake_memory(tmp_path)
    unit = cgroups / "system.slice" / "paper.service"
    ceiling(cgroups / "system.slice", 2000, 900)
    ceiling(unit, 1536, 400)
    (unit / "memory.stat").unlink()
    (unit / "memory.stat").mkdir()  # ilegible, también para root
    assert least_free(proc, cgroups) == 1100  # queda el del padre
    (cgroups / "system.slice" / "memory.max").write_text("?\n")
    assert least_free(proc, cgroups) == 3000
    # Fuera de su espacio de nombres (así se ve en un sandbox) o en cgroup v1: como sin cgroup.
    ceiling(cgroups, 100, 50)  # el de la raíz sería de otro
    for own in ("0::/../run-1.scope", "5:memory:/system.slice/paper.service"):
        (proc / "self" / "cgroup").write_text(f"{own}\n")
        assert least_free(proc, cgroups) == 3000
    # Sin meminfo queda el techo que se lea; sin nada, None.
    (proc / "self" / "cgroup").write_text("0::/\n")
    (proc / "meminfo").unlink()
    assert least_free(proc, cgroups) == 50
    assert least_free(tmp_path / "none", tmp_path / "none") is None


# Los techos de su unidad en north, y lo que ya lleva una pasada de 182 días en 1m cuando mira la
# guarda (medido, docs/backtest.md, "Papel"): 373 MiB de RSS, más lo que leyó de caché. Los techos,
# los que se proponen: se fijan en la instalación, con la unidad de verdad.
NORTH_MAX, NORTH_HIGH, AT_THE_LOOK, READ = 1450, 1380, 373, 50


def test_the_ceiling_of_a_cgroup_is_the_lower_of_its_two_limits(tmp_path: Path) -> None:
    for top, high, expected in (
        (None, None, None),
        (1350, None, (1350 * MIB, "memory.max")),
        (None, 1280, (1280 * MIB, "memory.high")),
        (1350, 1280, (1280 * MIB, "memory.high")),
        (1200, 1280, (1200 * MIB, "memory.max")),
        (1280, 1280, (1280 * MIB, "memory.max")),
    ):
        ceiling(tmp_path, top, 0, high=high)
        assert paper.cgroup_ceiling(tmp_path) == expected
    (tmp_path / "memory.high").unlink()  # el que no se lee no tapa al otro
    assert paper.cgroup_ceiling(tmp_path) == (1280 * MIB, "memory.max")


def test_a_pass_that_fits_in_its_unit_of_north_is_not_refused(
    toy: Toy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, cgroups = fake_memory(tmp_path / "fake")
    unit = cgroups / "system.slice" / "paper.service"
    ceiling(unit, NORTH_MAX, AT_THE_LOOK + READ, cache=READ, high=NORTH_HIGH)
    monkeypatch.delenv(paper.MEMORY)
    real = paper.memory_rooms
    monkeypatch.setattr(paper, "memory_rooms", lambda: real(proc, cgroups))
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    assert toy.update(paper_id, START + HOUR).wrote


@pytest.mark.parametrize(
    ("limit", "says"),
    [
        (
            "machine",
            r"only 1399 MiB of memory available in this machine \(MemAvailable\), and a pass "
            "needs 1400",
        ),
        (
            "high",
            r"only 929 MiB of memory left under the memory.high \(1380 MiB\) of its cgroup "
            "/system.slice/paper.service, and a pass needs 930",
        ),
        (
            "max",
            r"only 827 MiB of memory left under the memory.max \(1200 MiB\) of its cgroup "
            "/system.slice/paper.service, and a pass needs 930",
        ),
        (
            "parent",
            r"only 600 MiB of memory left under the memory.high \(1500 MiB\) of its cgroup "
            "/system.slice, and a pass needs 930",
        ),
    ],
)
def test_a_refusal_for_memory_names_its_limit(
    toy: Toy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, says: str
) -> None:
    proc, cgroups = fake_memory(tmp_path / "fake")
    unit = cgroups / "system.slice" / "paper.service"
    ceiling(unit, NORTH_MAX, AT_THE_LOOK, high=NORTH_HIGH)
    if limit == "machine":
        (proc / "meminfo").write_text(f"MemAvailable: {1399 * 1024} kB\n")
    elif limit == "high":  # la pasada, con un proceso de más en la unidad
        ceiling(unit, NORTH_MAX, 451, high=NORTH_HIGH)
    elif limit == "max":
        ceiling(unit, 1200, AT_THE_LOOK)
    else:  # manda el que más corto se queda
        ceiling(unit, NORTH_MAX, 451, high=NORTH_HIGH)
        ceiling(cgroups / "system.slice", None, 900, high=1500)
    monkeypatch.delenv(paper.MEMORY)
    real = paper.memory_rooms
    monkeypatch.setattr(paper, "memory_rooms", lambda: real(proc, cgroups))
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    with pytest.raises(paper.Refused, match=says):
        toy.update(paper_id, START + HOUR)
    assert not (paper.location() / paper_id / paper.PASSES).exists()


def test_a_folder_with_another_table_is_not_adopted(toy: Toy) -> None:
    # Revisor del papel, n-2: la adopción compara también las demás tablas.
    paper_id = toy.start()
    toy.pull(START - 2 * DAY, START + HOUR)
    toy.update(paper_id, START + HOUR)
    folder = paper.location() / paper_id
    run = folder / paper.PASSES / "20261218-110900"
    trades = pd.read_parquet(run / "trades.parquet")
    (folder / paper.PASSES_LOG).write_text("")
    (folder / paper.STATUS).unlink()
    trades.iloc[:0].to_parquet(run / "trades.parquet", index=False)
    toy.update(paper_id, START + HOUR)
    assert len(pd.read_parquet(run / "trades.parquet")) == len(trades) > 0
