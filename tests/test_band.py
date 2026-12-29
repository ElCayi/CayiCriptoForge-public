"""La banda de referencia de una congelada (backtest/band.py), con catálogos de juguete."""

import dataclasses
import fcntl
import hashlib
import json
import shutil
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq
import pytest
from nautilus_trader.model.data import FundingRateUpdate
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.backtest import band, chain, config, freeze, judge, metrics, runner, trials
from cayiforge.data import catalog as writes
from cayiforge.data.bars import INTERVALS, bar_type
from test_backtest import GRID, HL, INST, T0, as_first_imported, make_catalog, run_config
from test_freeze import (  # noqa: F401  (los fixtures se usan por su nombre)
    SLOW_T0,
    freeze_in,
    local_tsa,
    repo,
    stamps_locally,
    with_defaults,
)

DAYS = 2  # la ventana de las congeladas de estos tests: 182 días de 1m serían muy lentos
HOLD = "cayiforge.strategies.hold"
MEASURE = band.measure  # el de verdad, antes de que un test lo envuelva


class Cut(BaseException):
    """El corte de un apagón: no lo para nada (como KeyboardInterrupt, que pytest trata aparte)."""


def ts(text: str) -> pd.Timestamp:
    """Un instante UTC."""
    return pd.Timestamp(text, tz="UTC")


def test_the_windows_start_at_the_first_bar_every_few_days_and_only_whole_ones() -> None:
    first = ts("2020-01-01 00:15")
    # Cabe la que acaba justo en el `end` del catálogo; la siguiente, no.
    ws = band.windows(first, ts("2020-01-17 00:15"), 7, 2)
    assert [(w.start, w.end) for w in ws] == [
        (first, ts("2020-01-03 00:15")),
        (ts("2020-01-08 00:15"), ts("2020-01-10 00:15")),
        (ts("2020-01-15 00:15"), ts("2020-01-17 00:15")),
    ]
    # Con una barra menos, la tercera ya no cabe.
    assert len(band.windows(first, ts("2020-01-17 00:00"), 7, 2)) == 2
    # Ninguna cabe si el catálogo es más corto que una ventana.
    assert band.windows(first, ts("2020-01-02 00:15"), 7, 2) == []
    # La de hoy (182 días cada 7) sobre BTCUSDT en 15m: 335, la última hasta el 2026-11-24.
    real = band.windows(ts("2019-12-31 00:15"), ts("2026-11-27 00:15"), 7, 182)
    assert len(real) == 335 and real[-1].end == ts("2026-11-24 00:15")
    assert real[1].to_dict() == {
        "start": "2020-01-07T00:15:00+00:00",
        "end": "2020-07-07T00:15:00+00:00",
    }
    # Lo que no es un número entero de días, positivo, se niega (revisor del paso 3, m-6).
    for every, days in ((0, 2), (7, -1), (True, 2), (7.0, 2), (7, 2.5), ("7", 2)):
        with pytest.raises(band.Refused, match="whole numbers of days, at least one"):
            # Sin el tipo a propósito: valores escritos a mano en el bloque.
            band.windows(first, ts("2021-01-01"), every, days)  # pyright: ignore[reportArgumentType]


def toy_result(equity: list[float], first: pd.Timestamp, end: pd.Timestamp) -> runner.Result:
    """Un resultado de juguete en 1h: una fila de equity por barra desde `first`, rango hasta `end`.

    Sin simular: solo lo que leen `figures` y `daily`. `end`, el del rango usado (exclusivo).
    """
    cfg = run_config("unused", 1.0, 1.0)
    data = dataclasses.replace(cfg.data, start=first.isoformat(), end=end.isoformat())
    closes = pd.date_range(first, periods=len(equity), freq="1h")
    return runner.Result(
        run_id="toy",
        started=first,
        config=dataclasses.replace(cfg, data=data),
        equity=pd.DataFrame({"ts": closes.as_unit("ns").asi8, "equity": equity}),
        trades=pd.DataFrame(),
        fills=pd.DataFrame(),
        funding=pd.DataFrame(),
        liquidation=None,
        data=[],
        data_read_sha256="0" * 64,
        extra_metrics={},
        tables={},
        warnings=[],
    )


def test_the_daily_path_counts_each_day_as_a_window_of_that_many_days() -> None:
    # §3 del run 41: el día d, las barras con cierre en [start, start + d·24 h), con la cuenta de
    # `figures`; la posición 0 es el día 1, y el último, la cifra final exacta.
    start, capital = T0, 10_000.0
    noise = np.random.default_rng(5).normal(0, 60, 72)
    equity = list(capital + np.cumsum(noise))
    result = toy_result(equity, start, start + pd.Timedelta(days=3))
    path = band.daily(result, start, 3)
    assert set(path) == {"total_return", "max_drawdown", "drawdown"}
    assert all(len(v) == 3 for v in path.values())
    final = band.figures(result)
    assert (path["total_return"][-1], path["max_drawdown"][-1]) == (
        final["total_return"],
        final["max_drawdown"],
    )
    curve = result.equity.set_index(pd.to_datetime(result.equity.ts, utc=True)).equity
    for d in (1, 2, 3):
        part = curve.iloc[: 24 * d]  # las de cierre antes de start + d días: 24 por día
        assert path["total_return"][d - 1] == float(part.iloc[-1]) / capital - 1
        assert path["max_drawdown"][d - 1] == metrics.max_drawdown(part, capital)
        peak = max(capital, float(part.max()))
        assert path["drawdown"][d - 1] == pytest.approx(float(part.iloc[-1]) / peak - 1)
    # El drawdown del día sube y baja; el máximo solo se hace más hondo, y nunca es menos hondo
    # que el del día, tampoco por el redondeo (el día del fondo, con la cuenta de Nautilus).
    assert path["max_drawdown"] == sorted(path["max_drawdown"], reverse=True)
    assert all(m <= d for m, d in zip(path["max_drawdown"], path["drawdown"], strict=True))


def test_the_daily_path_has_only_whole_days() -> None:
    start = T0
    # El rango usado acaba a mitad del tercer día (la última barra, la de las 59 h): dos días.
    result = toy_result([10_000.0 + k for k in range(60)], start, start + pd.Timedelta(hours=60))
    assert [len(v) for v in band.daily(result, start, 3).values()] == [2, 2, 2]
    # Las barras de más allá de `days` no cuentan, aunque las haya.
    longer = toy_result([10_000.0] * 96, start, start + pd.Timedelta(days=4))
    assert [len(v) for v in band.daily(longer, start, 3).values()] == [3, 3, 3]
    # Con justo un día menos de rango, ningún día del primero.
    short = toy_result([10_000.0] * 23, start, start + pd.Timedelta(hours=23))
    assert band.daily(short, start, 3) == {"total_return": [], "max_drawdown": [], "drawdown": []}
    # Un día sin ninguna barra antes de su final (un hueco al principio de la incubación): el
    # capital, 0 en los tres; los siguientes, con las suyas.
    late = toy_result([9_000.0] * 30, start + pd.Timedelta(hours=42), start + pd.Timedelta(days=3))
    path = band.daily(late, start, 3)
    assert path["total_return"][0] == path["max_drawdown"][0] == path["drawdown"][0] == 0.0
    assert path["total_return"][1] == pytest.approx(-0.1) and path["max_drawdown"][1] < 0
    # Liquidada (la curva se para): los días de después se quedan en su cifra final.
    stopped = toy_result([10_000.0, 2_000.0], start, start + pd.Timedelta(days=2))
    path = band.daily(stopped, start, 2)
    deepest = band.figures(stopped)["max_drawdown"]
    assert path["total_return"] == [-0.8, -0.8] and path["max_drawdown"] == [deepest, deepest]


def test_day_d_of_a_real_run_is_a_window_of_d_days(tmp_path: Path) -> None:
    # Sonda P5 del revisor de la tanda A: con runs de verdad y un `start` que no cae a
    # medianoche, el día d de una ventana de 3 días es, bit a bit, una ventana de d días.
    rng = np.random.default_rng(11)
    closes = [float(c) for c in np.round(10_000 + np.cumsum(rng.normal(0, 40, 24 * 5)), 1)]
    cfg = run_config(make_catalog(tmp_path / "c", closes), leverage=3, exposure=2.0)
    start = T0 + pd.Timedelta(hours=7)

    def window(days: int) -> dict:
        data = dataclasses.replace(
            cfg.data, start=start.isoformat(), end=(start + pd.Timedelta(days=days)).isoformat()
        )
        return band.measure(dataclasses.replace(cfg, data=data), f"probe-{days}")

    whole = window(3)
    for d in (1, 2, 3):
        short = window(d)
        assert whole[band.DAYS]["total_return"][d - 1] == short["total_return"]
        assert whole[band.DAYS]["max_drawdown"][d - 1] == short["max_drawdown"]


def test_a_real_run_liquidated_midway_keeps_its_final_figures(tmp_path: Path) -> None:
    # Sonda P5b: liquidada a mitad, el último día es la cifra final, igual que `figures`.
    closes = [10_000.0] * 30 + [9_500.0, 9_200.0, 9_000.0, 9_500.0] + [9_000.0] * 38
    cfg = run_config(make_catalog(tmp_path / "c", closes), leverage=11, exposure=9.9)
    start = T0 + pd.Timedelta(hours=7)
    data = dataclasses.replace(
        cfg.data, start=start.isoformat(), end=(start + pd.Timedelta(days=2)).isoformat()
    )
    result = runner.simulate(
        band.prepare(dataclasses.replace(cfg, data=data)), "probe-liq", pd.Timestamp.now(tz="UTC")
    )
    path, final = band.daily(result, start, 2), band.figures(result)
    assert final["status"] == "liquidated"
    assert (path["total_return"][-1], path["max_drawdown"][-1]) == (
        final["total_return"],
        final["max_drawdown"],
    )


def contiguous_catalog(path: Path, days: int = 16) -> list[config.RunConfig]:
    """Un catálogo de `days` días seguidos desde SLOW_T0, de 1h y 1m, con un precio que sube.

    :returns: las dos configs de la familia, sobre el mismo catálogo: la de los seis primeros
        días con la quinta parte de exposición, y la de los seis últimos (desde T0), la que se
        congela.
    """
    noise = np.random.default_rng(3).normal(0, 20, 24 * days)
    rising = with_defaults(path, list(10_000.0 + np.arange(24 * days) * 5 + noise), SLOW_T0)
    six_days = f"{SLOW_T0 + pd.Timedelta(days=6):%Y-%m-%d}"
    early = dataclasses.replace(
        rising,
        data=dataclasses.replace(rising.data, end=six_days),
        strategy=dataclasses.replace(rising.strategy, params={"exposure": 0.2}),
    )
    return [
        early,
        dataclasses.replace(rising, data=dataclasses.replace(rising.data, start=f"{T0:%Y-%m-%d}")),
    ]


@pytest.fixture
def frozen(
    tmp_path: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Una congelada de juguete de verdad (`freeze` en un repo temporal), de ventanas de 2 días.

    Su catálogo, en `repo/data/catalog` (el `reference.catalog` que sella `freeze`), enlazado al
    de los runs. La Hold, con su hash tomado como en un proceso nuevo.
    """
    as_first_imported(f"{HOLD}:Hold")
    monkeypatch.setattr(freeze, "DEFAULT_INCUBATION_DAYS", DAYS)
    early, late = contiguous_catalog(tmp_path / "catalog")
    runner.run(early)
    chosen = runner.run(late)
    path = freeze_in(repo, chosen.run_id, "band")
    (repo / "data").mkdir()
    (repo / "data" / "catalog").symlink_to(tmp_path / "catalog")
    return path


def tree(root: Path) -> dict[str, str]:
    """Cada archivo de `root`, relativo a él, con el sha256 de sus bytes."""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def strip(line: dict) -> dict:
    """Una línea apuntada sin lo que cambia al escribirla: `v`, `at` y `prev`."""
    return {k: v for k, v in line.items() if k not in ("v", "at", "prev")}


def computed(frozen: Path, repo: Path, root: Path | None = None) -> dict:  # noqa: F811
    """`band.compute` con la cabecera de ahora como la comprometida, como hace `incubate`.

    Sin apuntarla en la cadena: aquí solo se prueba la banda.
    """
    return band.compute(frozen, repo, root, pledged=band.plan(frozen, repo, root).header)


def figures() -> dict[str, tuple[int, float]]:
    """La M y la V de cada familia del registro de pruebas."""
    return {name: (f.m, f.var) for name, f in judge.families(trials.read()).items()}


def test_the_band_of_a_frozen_from_end_to_end(
    frozen: Path,
    repo: Path,  # noqa: F811
) -> None:
    before, counted = tree(trials.location()), figures()
    line = computed(frozen, repo)

    # No son pruebas: el registro de pruebas no cambia (ni `returns/`), ni la M ni la V de
    # ninguna familia. Lo único nuevo es la línea de la banda y su camino diario (§3); en
    # `.band/` no queda nada.
    after = tree(trials.location())
    sealed = json.loads(frozen.read_text())
    days_file = f"{band.BAND_DAYS}/{sealed['id']}.json"
    new = {band.LOG, days_file}
    assert {k: v for k, v in after.items() if k not in new} == before and figures() == counted
    assert new <= set(after) and any(k.startswith("returns/") for k in before)
    # El camino diario, con su sha256 en la línea: cada día de cada ventana, y el último, su
    # cifra final exacta.
    assert line["days_sha256"] == after[days_file]
    paths = chain.band_days(sealed["id"], trials.location())
    assert paths is not None and paths["frozen_id"] == sealed["id"] and paths["days"] == DAYS
    assert [p["index"] for p in paths["windows"]] == [0, 1, 2]
    for w, p in zip(line["windows"], paths["windows"], strict=True):
        assert p["start"] == w["start"] and set(p) == {"index", "start", *band.BAND_PATHS}
        assert len(p["total_return"]) == len(p["max_drawdown"]) == DAYS
        assert (p["total_return"][-1], p["max_drawdown"][-1]) == (
            w["total_return"],
            w["max_drawdown"],
        )
        assert band.DAYS not in w
    ref = sealed["incubation"]["reference"]
    assert ref["days"] == DAYS and ref["every_days"] == 7
    # Desde el cierre de la primera barra de 1h del catálogo, cada 7 días, las que caben: la
    # tercera acaba justo en el `end` del catálogo (16 días de barras).
    first = SLOW_T0 + pd.Timedelta("1h")
    assert (line["catalog_start"], line["catalog_end"]) == (
        first.isoformat(),
        (SLOW_T0 + pd.Timedelta(days=16, hours=1)).isoformat(),
    )
    assert [w["start"] for w in line["windows"]] == [
        (first + pd.Timedelta(days=d)).isoformat() for d in (0, 7, 14)
    ]
    for w in line["windows"]:
        assert w["status"] == "ok" and w["total_return"] > 0 and w["max_drawdown"] <= 0
        assert w["used"]["start"] == w["start"] and w["used"]["end"] == w["end"]
        assert len(w["data_read_sha256"]) == 64
    assert line["frozen_id"] == sealed["id"] and line["event"] == "band"
    assert line["simulator_sha256"] == ref["simulator_sha256"] == trials.simulator_sha256()
    assert line["reference"] == ref and line["prev"] is None and line["skipped"] == []
    assert {f["path"].split("/")[1] for f in line["data"]} == {
        "bar",
        "crypto_perpetual",
        "funding_rate_update",
    }
    # En su propia cadena, que `find` lee y comprueba; sin borrador.
    read = trials.read(trials.location(), band.LOG)
    assert read.events == [line] and not read.problems
    found = band.find(frozen, repo)
    # Con el sha256 de su línea, el que llevará el veredicto.
    written = (trials.location() / band.LOG).read_bytes().rstrip(b"\n")
    assert found.event == line and found.line_sha256 == hashlib.sha256(written).hexdigest()
    assert not (trials.location() / band.DRAFTS / f"{sealed['id']}.jsonl").exists()

    # Una sola banda por congelada.
    with pytest.raises(band.Refused, match="already has its band"):
        computed(frozen, repo)
    # `find` se niega con el .json cambiado, o con una ventana sin sus cifras.
    original = frozen.read_bytes()
    frozen.write_text(frozen.read_text() + " ")
    with pytest.raises(band.Refused, match="it is of another .json"):
        band.find(frozen, repo)
    frozen.write_bytes(original)
    band.append(
        {**line, "windows": [{**line["windows"][0], "total_return": None}]}, trials.location()
    )
    with pytest.raises(band.Refused, match="has 2 bands"):
        band.find(frozen, repo)


def test_the_band_refuses_another_simulator_or_strategy_or_an_unfinished_write(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed = json.loads(frozen.read_text())
    # Otro simulador en este proceso, u otra estrategia: la congelada de verdad, sin copias (una
    # copia ya no es una congelada).
    with monkeypatch.context() as m:
        m.setattr(trials, "loaded_simulator_sha256", lambda: "0" * 64)
        with pytest.raises(band.Refused, match="is not the one of its result"):
            computed(frozen, repo)
    with monkeypatch.context() as m:
        m.setattr(trials, "simulator_sha256", lambda: "0" * 64)  # el del disco
        with pytest.raises(band.Refused, match="is not the one of its result"):
            computed(frozen, repo)
    with monkeypatch.context() as m:
        m.setitem(trials.LOADED_STRATEGIES, HOLD, "0" * 64)
        with pytest.raises(band.Refused, match="is not the frozen one"):
            computed(frozen, repo)
    # Importada sin pedir antes su hash: no se sabe qué código corre.
    monkeypatch.delitem(trials.LOADED_STRATEGIES, HOLD)
    with pytest.raises(band.Refused, match="imported before its hash was taken"):
        computed(frozen, repo)
    monkeypatch.setitem(trials.LOADED_STRATEGIES, HOLD, sealed["strategy_sha256"])
    # Una serie del catálogo a medio reescribir (el `.new` de data/catalog.py).
    funding = repo / "data" / "catalog" / "data" / "funding_rate_update" / str(HL)
    (pending,) = funding.glob("*.parquet")
    shutil.copy(pending, pending.with_name(pending.name + band.PENDING))
    with pytest.raises(band.Refused, match="a write to the catalog is unfinished"):
        computed(frozen, repo)
    assert not (trials.location() / band.LOG).exists()


def test_only_a_json_that_freeze_wrote_gets_a_band(
    tmp_path: Path,
    frozen: Path,
    repo: Path,  # noqa: F811
) -> None:
    sealed = json.loads(frozen.read_text())
    # Una copia con otros parámetros y su id (revisor del paso 3, P1b): no le quita la banda.
    copy = tmp_path / "copy.json"
    params = sealed["config"]["strategy"] | {"params": {"exposure": 0.5}}
    copy.write_text(json.dumps(sealed | {"config": sealed["config"] | {"strategy": params}}))
    with pytest.raises(band.Refused, match="is not what `freeze` wrote"):
        computed(copy, repo)
    # Hecha a mano, con un id que no está en el registro (P1): un backtest sin contar.
    made = tmp_path / "made.json"
    made.write_text(json.dumps(sealed | {"id": "20260101-000000-never-frozen-0000"}))
    with pytest.raises(band.Refused, match="has 0 freeze events"):
        computed(made, repo)
    # Con un id que no es de `new_id` (P7): iría a la ruta del borrador.
    odd = tmp_path / "odd.json"
    odd.write_text(json.dumps(sealed | {"id": "../../outside"}))
    with pytest.raises(band.Refused, match="is not the id of a frozen"):
        computed(odd, repo)
    # Dos eventos `freeze` de su id: uno lo apuntó alguien a mano.
    twice = tmp_path / "twice"
    twice.mkdir()
    events = (trials.location() / trials.LOG).read_bytes()
    (twice / trials.LOG).write_bytes(events)
    (event,) = [e for e in trials.read(twice).events if e["event"] == "freeze"]
    trials.write(
        {k: v for k, v in event.items() if k not in ("v", "at", "prev")}, twice, first=False
    )
    with pytest.raises(band.Refused, match="has 2 freeze events"):
        computed(frozen, repo, twice)
    assert not list(trials.location().parent.parent.glob("outside*"))
    assert not (twice / band.LOG).exists()
    assert not (trials.location() / band.LOG).exists()
    # La de verdad, sí.
    assert len(computed(frozen, repo)["windows"]) == 3


def registry_copy(name: str) -> Path:
    """Otro registro con lo mismo que el de los tests (su evento `freeze`), para otra banda."""
    root = trials.location() / name
    root.mkdir()
    shutil.copy(trials.location() / trials.LOG, root / trials.LOG)
    return root


def pull(catalog: Path) -> None:
    """Hace crecer el catálogo como un `--pull`: un pago de funding más, la serie reescrita."""
    last = max(
        u.ts_event
        for u in ParquetDataCatalog(str(catalog)).query(FundingRateUpdate, identifiers=[str(HL)])
    )
    nxt = last + pd.Timedelta("1h").value
    update = FundingRateUpdate(
        instrument_id=HL, rate=Decimal("0"), interval=60, ts_event=nxt, ts_init=nxt
    )
    writes.upsert(ParquetDataCatalog(str(catalog)), FundingRateUpdate, str(HL), [update])


def counting(monkeypatch: pytest.MonkeyPatch, stop_at: int | None = None) -> list[int]:
    """Cuenta qué ventanas simula `band.measure`; con `stop_at`, se corta (`Cut`) en esa."""
    seen: list[int] = []

    def measure(cfg: config.RunConfig, run_id: str) -> dict:
        k = int(run_id.rsplit("-", 1)[1])
        if k == stop_at:
            raise Cut
        seen.append(k)
        return MEASURE(cfg, run_id)

    monkeypatch.setattr(band, "measure", measure)
    return seen


def test_a_band_cut_halfway_resumes_and_after_a_pull_starts_again(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed = json.loads(frozen.read_text())
    draft = trials.location() / band.DRAFTS / f"{sealed['id']}.jsonl"
    counting(monkeypatch, stop_at=2)
    with pytest.raises(Cut):
        computed(frozen, repo)
    assert len(draft.read_bytes().splitlines()) == 3  # la cabecera y las dos primeras
    assert not (trials.location() / band.LOG).exists()
    # Reanuda: solo la que faltaba.
    seen = counting(monkeypatch)
    line = computed(frozen, repo)
    assert seen == [2] and len(line["windows"]) == 3

    # La misma banda, de cero, para comparar: reanudar da las mismas cifras.
    root = registry_copy("again")
    whole = computed(frozen, repo, root)
    assert strip(whole) == strip(line)  # todo el evento, también `used` y la huella

    # Cortada otra vez a medias, una línea a medias por el apagón: esa ventana se repite.
    root = registry_copy("cut")
    counting(monkeypatch, stop_at=2)
    with pytest.raises(Cut):
        computed(frozen, repo, root)
    cut = root / band.DRAFTS / f"{sealed['id']}.jsonl"
    with open(cut, "ab") as f:
        f.write(b'{"k": 2, "status": "o')
    lines = cut.read_bytes().splitlines()
    cut.write_bytes(b"\n".join([lines[0], lines[1], lines[2][:10], lines[3]]) + b"\n")
    seen = counting(monkeypatch)
    computed(frozen, repo, root)
    assert seen == [1, 2]

    # Cortada, y un `--pull` antes de reanudar: la huella ya no es la misma, empieza de cero.
    root = registry_copy("pulled")
    counting(monkeypatch, stop_at=2)
    with pytest.raises(Cut):
        computed(frozen, repo, root)
    pull(repo / "data" / "catalog")
    seen = counting(monkeypatch)
    pulled = computed(frozen, repo, root)
    assert seen == [0, 1, 2] and pulled["data"] != line["data"]


def test_a_pull_during_the_band_records_nothing(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed = json.loads(frozen.read_text())

    def measure(cfg: config.RunConfig, run_id: str) -> dict:
        if run_id.endswith("-1"):
            pull(repo / "data" / "catalog")
        return MEASURE(cfg, run_id)

    monkeypatch.setattr(band, "measure", measure)
    with pytest.raises(band.Refused, match="changed during the band .* from one catalog"):
        computed(frozen, repo)
    assert not (trials.location() / band.LOG).exists()
    assert not (trials.location() / band.DRAFTS / f"{sealed['id']}.jsonl").exists()


def test_a_window_that_fails_after_the_band_started_leaves_no_band(
    tmp_path: Path,
    frozen: Path,
    repo: Path,  # noqa: F811
) -> None:
    # El mismo catálogo sin las barras de los días 7 a 9: la segunda ventana no tiene ninguna, y
    # la primera sí se simula (Cayi, Inc-6 = b: un fallo después niega la banda entera).
    gapped = tmp_path / "gapped"
    shutil.copytree(repo / "data" / "catalog", gapped / "data" / "catalog", symlinks=False)
    cat = ParquetDataCatalog(str(gapped / "data" / "catalog"))
    for interval in ("1h", "1m"):
        identifier = str(bar_type(INST, INTERVALS[interval]))
        out = {
            b.ts_event
            for b in cat.bars(bar_types=[identifier])
            if SLOW_T0 + pd.Timedelta(days=6)
            <= pd.Timestamp(b.ts_event, tz="UTC")
            < SLOW_T0 + pd.Timedelta(days=10)
        }
        assert writes.remove_bars(cat, identifier, out) > 0
    started = "The band started before it, so there is no band"
    with pytest.raises(
        band.Refused, match=f"window 1 .* cannot be simulated: MissingData: no .* bars.*{started}"
    ):
        computed(frozen, gapped)
    assert not (trials.location() / band.LOG).exists()


def without_bars(source: Path, target: Path, since: float, until: float) -> Path:
    """Otro repo con el catálogo de `source` sin las barras de 1h y 1m del tramo `(since, until]`.

    En días desde SLOW_T0, por su `ts_event`.
    """
    shutil.copytree(source / "data" / "catalog", target / "data" / "catalog", symlinks=False)
    cat = ParquetDataCatalog(str(target / "data" / "catalog"))
    for interval in ("1h", "1m"):
        identifier = str(bar_type(INST, INTERVALS[interval]))
        out = {
            b.ts_event
            for b in cat.bars(bar_types=[identifier])
            if SLOW_T0 + pd.Timedelta(days=since)
            < pd.Timestamp(b.ts_event, tz="UTC")
            <= SLOW_T0 + pd.Timedelta(days=until)
        }
        assert writes.remove_bars(cat, identifier, out) > 0
    return target


@pytest.mark.parametrize(
    ("where", "since", "until"),
    [
        # La ventana 1 es [7 d + 1 h, 9 d + 1 h): sin su primer día, sin el último, o sin uno en
        # medio, alineado con las barras de 1h (revisor del paso 3, P2; el runner simula con las
        # que hay, y en medio ni su rango cambia).
        ("at its start", 6.0, 8.0),
        ("at its end", 8.5, 10.0),
        ("in its middle", 7.5, 8.5),
    ],
)
def test_a_window_with_a_hole_is_not_whole(
    where: str,
    since: float,
    until: float,
    tmp_path: Path,
    frozen: Path,
    repo: Path,  # noqa: F811
) -> None:
    gapped = without_bars(repo, tmp_path / "gapped", since, until)
    with pytest.raises(
        band.Refused, match=r"window 1 .* cannot be simulated: \d+ of the 48 1h bars.*not whole"
    ):
        computed(frozen, gapped)
    assert not (trials.location() / band.LOG).exists()


def test_a_first_window_with_a_hole_is_skipped(
    tmp_path: Path,
    frozen: Path,
    repo: Path,  # noqa: F811
) -> None:
    # La ventana 0, [1 h, 2 d + 1 h), sin su segundo día: es de las primeras, se descarta.
    gapped = without_bars(repo, tmp_path / "gapped", 1.0, 3.0)
    line = computed(frozen, gapped)
    (skipped,) = line["skipped"]
    assert "of the 48 1h bars" in skipped["error"] and len(line["windows"]) == 2
    assert band.find(frozen, gapped).event == line
    # Y `find` se niega con una ventana apuntada que no usó su rango entero.
    w1, w2 = line["windows"]
    forged = strip(line)
    short = w1["used"] | {"start": w1["end"]}
    band.append(forged | {"windows": [w1 | {"used": short}, w2]}, tmp_path / "forged")
    with pytest.raises(band.Refused, match="a window that did not use its whole range"):
        band.find(frozen, gapped, tmp_path / "forged")


def late_funding(tmp_path: Path, source: Path) -> Path:
    """Otro repo con el catálogo de `source`, sin el funding de Hyperliquid de los 3 primeros días.

    Como el de verdad: la primera ventana, sin funding ni proxy que lo cubra, no se prepara.
    """
    other = tmp_path / "late"
    shutil.copytree(source / "data" / "catalog", other / "data" / "catalog", symlinks=False)
    cat = ParquetDataCatalog(str(other / "data" / "catalog"))
    updates = cat.query(FundingRateUpdate, identifiers=[str(HL)])
    since = (SLOW_T0 + pd.Timedelta(days=3)).value
    writes.replace_series(cat, [u for u in updates if u.ts_event >= since])
    return other


def test_the_band_starts_at_the_first_window_that_can_be_simulated(
    tmp_path: Path,
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = late_funding(tmp_path, repo)
    # Cortada en la tercera: la primera, descartada, queda en el borrador y no se repite.
    counting(monkeypatch, stop_at=2)
    with pytest.raises(Cut):
        computed(frozen, other)
    seen = counting(monkeypatch)
    line = computed(frozen, other)
    assert seen == [2]
    first = SLOW_T0 + pd.Timedelta("1h")
    (skipped,) = line["skipped"]
    assert (skipped["start"], skipped["end"]) == (
        first.isoformat(),
        (first + pd.Timedelta(days=DAYS)).isoformat(),
    )
    assert skipped["error"].startswith("MissingData: no Hyperliquid funding from")
    assert set(skipped) == {"start", "end", "error"}
    assert [w["start"] for w in line["windows"]] == [
        (first + pd.Timedelta(days=d)).isoformat() for d in (7, 14)
    ]
    assert all(w["status"] == "ok" for w in line["windows"])
    assert band.find(frozen, other).event == line


def test_the_judge_can_check_that_the_skipped_windows_are_the_first_in_a_row(
    tmp_path: Path,
    frozen: Path,
    repo: Path,  # noqa: F811
) -> None:
    other = late_funding(tmp_path, repo)
    line = computed(frozen, other)
    honest = strip(line)
    w0, (w1, w2) = line["skipped"][0], line["windows"]
    forged = {
        # Descartada una de en medio, con la primera dentro: no es la regla en su orden.
        "a middle one": (
            {"skipped": [w1 | {"error": "x"}], "windows": [w1 | band.dates(w0), w2]},
            "other windows than its rule, the skipped ones first",
        ),
        # Una de la banda quitada sin decirlo.
        "one less": ({"windows": [w1]}, "other windows than its rule"),
        # Descartada sin motivo.
        "no reason": ({"skipped": [w0 | {"error": ""}]}, "a skipped window without its reason"),
        # Todas descartadas: no hay banda.
        "all": (
            {"skipped": [w0, w1 | {"error": "x"}, w2 | {"error": "x"}], "windows": []},
            "no window in the band",
        ),
    }
    band.append(honest, tmp_path / "honest")  # la misma, en otra cadena, con su camino: vale
    days = Path(band.BAND_DAYS)
    shutil.copytree(trials.location() / days, tmp_path / "honest" / days)
    assert band.find(frozen, other, tmp_path / "honest").event["skipped"] == [w0]
    for name, (change, problem) in forged.items():
        root = tmp_path / "forged" / name.replace(" ", "-")
        band.append(honest | change, root)
        with pytest.raises(band.Refused, match=problem):
            band.find(frozen, other, root)


def test_the_judge_refuses_what_it_can_see_without_recomputing(
    tmp_path: Path,
    frozen: Path,
    repo: Path,  # noqa: F811
) -> None:
    # Bandas falsificadas o mal formadas (revisor del paso 3, P4): lo que se ve sin recalcular.
    # Unas cifras cambiadas, una cola quitada bajando `catalog_end` o un motivo inventado, no.
    line = computed(frozen, repo)
    honest = strip(line)
    w0, w1, w2 = line["windows"]
    end = pd.Timestamp(line["catalog_end"])
    later = {k: (pd.Timestamp(w2[k]) + pd.Timedelta(days=7)).isoformat() for k in ("start", "end")}
    forged = {
        "a window after the end of the catalog": (
            {
                "windows": [w0, w1, w2, w2 | later | {"used": later}],
                "catalog_end": (end + pd.Timedelta(days=7)).isoformat(),
            },
            "a catalog_end after the end of the catalog of today",
        ),
        "an error status": (
            {"windows": [w0 | {"status": "error"}, w1, w2]},
            "a window neither ok nor liquidated",
        ),
        "used is anything": (
            {"windows": [w0 | {"used": {"start": "x", "end": None}}, w1, w2]},
            "a window that did not use its whole range",
        ),
        "no data_read_sha256": (
            {"windows": [{k: v for k, v in w0.items() if k != "data_read_sha256"}, w1, w2]},
            "a window without its data_read_sha256",
        ),
        "no print of the catalog": ({"data": []}, "no print of the catalog"),
        "another strategy": ({"strategy_sha256": "0" * 64}, "another strategy"),
    }
    malformed = {
        "no skipped": {k: v for k, v in honest.items() if k != "skipped"},
        "windows that are not dicts": honest | {"windows": [1, 2, 3]},
        "no catalog_end": {k: v for k, v in honest.items() if k != "catalog_end"},
        "a catalog_start that is not a date": honest | {"catalog_start": "soon"},
        "a naive catalog_end": honest | {"catalog_end": line["catalog_end"][:19]},
    }
    events = {n: (honest | change, why) for n, (change, why) in forged.items()} | {
        n: (event, "is malformed") for n, event in malformed.items()
    }
    for name, (event, problem) in events.items():
        root = tmp_path / name.replace(" ", "-")
        band.append(event, root)
        with pytest.raises(band.Refused, match=problem):
            band.find(frozen, repo, root)


def test_no_window_that_can_be_simulated_is_no_band(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def measure(cfg: config.RunConfig, run_id: str) -> dict:
        raise band.MissingData("ValueError: no bars")

    monkeypatch.setattr(band, "measure", measure)
    with pytest.raises(band.Refused, match="no window can be simulated, so there is no band"):
        computed(frozen, repo)
    assert not (trials.location() / band.LOG).exists()


def rows_in_draft(frozen: Path) -> int:
    """Las ventanas que guarda el borrador de la banda de `frozen`, sin su cabecera."""
    draft = trials.location() / band.DRAFTS / f"{json.loads(frozen.read_text())['id']}.jsonl"
    return len(draft.read_bytes().splitlines()) - 1


@pytest.mark.parametrize(
    "error",
    [
        MemoryError("arrow: out of memory"),
        OSError(5, "I/O error"),
        pa.ArrowInvalid("a broken parquet"),  # un ValueError, pero no falta de datos
        # El de una estrategia que rechaza sus parámetros en ese precio (Inc-7 = b): tampoco.
        ValueError("1e-05 BTC per level is 0.10 USDC at the lowest level"),
    ],
)
def test_only_missing_data_at_the_start_skips_a_window_and_a_retry_repeats_any_other_failure(
    error: Exception,
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Un fallo pasajero al preparar la primera ventana (revisor del paso 3, P3): no se descarta,
    # niega la banda y no queda en el borrador, así que el siguiente intento la repite.
    real = runner.prepare

    def prepare(cfg: config.RunConfig, incubation: bool = False) -> runner.Prepared:
        if cfg.data.start == first.isoformat():
            raise error
        return real(cfg, incubation)

    first = SLOW_T0 + pd.Timedelta("1h")
    monkeypatch.setattr(runner, "prepare", prepare)
    with pytest.raises(band.Refused, match=f"window 0 .* failed: {type(error).__name__}.*repeats"):
        computed(frozen, repo)
    assert rows_in_draft(frozen) == 0
    assert not (trials.location() / band.LOG).exists()
    monkeypatch.setattr(runner, "prepare", real)
    seen = counting(monkeypatch)
    line = computed(frozen, repo)
    assert seen == [0, 1, 2] and line["skipped"] == [] and len(line["windows"]) == 3


def test_a_window_lacks_data_only_by_the_type_of_the_runner(tmp_path: Path) -> None:
    # Lo que el runner lanza cuando faltan datos lleva su tipo (`runner.MissingData`), también
    # el grid sin barras antes de la primera ventana (Inc-7 = b). Un `ValueError` a secas, como el
    # de un grid que rechaza sus parámetros en ese precio, no es falta de datos; ni ningún otro
    # tipo (arriba).
    closes = [10_000.0 + 10 * hour for hour in range(71)]
    base = run_config(make_catalog(tmp_path, closes), leverage=3, exposure=1)
    grid = config.Strategy(GRID, {"levels": 13, "range_days": 1, "stop_k": 1.0})

    def window(day: int, strategy: config.Strategy = grid) -> config.RunConfig:
        start = T0 + pd.Timedelta(days=day)
        end = start + pd.Timedelta(days=1)
        data = dataclasses.replace(base.data, start=start.isoformat(), end=end.isoformat())
        return dataclasses.replace(base, data=data, strategy=strategy)

    with pytest.raises(band.MissingData, match="^MissingData: no .* bars in the 1 days before"):
        band.prepare(window(0))
    assert len(band.prepare(window(1)).bars) == 24
    poor = config.Strategy(GRID, grid.params | {"budget": 1.0})
    with pytest.raises(ValueError, match="USDC at the lowest level") as rejected:
        band.prepare(window(1, poor))
    assert type(rejected.value) is ValueError
    with pytest.raises(band.MissingData, match="^MissingData: no .* bars between") as missing:
        band.prepare(window(3))  # el catálogo acaba antes: lo dice el runner
    assert isinstance(missing.value.__cause__, runner.MissingData)


def test_a_grid_without_its_whole_range_days_skips_the_first_windows(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Inc-7 = b: un grid que saca su rango de los días previos no arranca sin
    # sus `range_days` enteros, y esas ventanas son de las del principio a las que les faltan
    # datos. Con 8 días, aquí la 0 (sin barras antes) y la 1 (con 7), como en el catálogo de
    # verdad, con 30, las 0 a 4. La congelada de juguete es una Hold: cada ventana se mide con el
    # grid en su lugar.
    grid = config.Strategy(GRID, {"levels": 5, "range_days": 8, "stop_k": 100.0})

    def measure(cfg: config.RunConfig, run_id: str) -> dict:
        return MEASURE(dataclasses.replace(cfg, strategy=grid), run_id)

    monkeypatch.setattr(band, "measure", measure)
    line = computed(frozen, repo)
    first = SLOW_T0 + pd.Timedelta("1h")
    assert [(w["start"], w["end"]) for w in line["skipped"]] == [
        ((first + pd.Timedelta(days=d)).isoformat(),
         (first + pd.Timedelta(days=d + DAYS)).isoformat())
        for d in (0, 7)
    ]  # fmt: skip
    no_bars, short = (w["error"] for w in line["skipped"])
    assert no_bars.startswith("MissingData: no ") and "bars in the 8 days before" in no_bars
    assert short.startswith("MissingData: the grid takes its range from the 8 days before")
    assert "only 7 days 00:00:00 of" in short
    (window,) = line["windows"]
    assert window["start"] == (first + pd.Timedelta(days=14)).isoformat()
    assert band.find(frozen, repo).event == line


def test_a_failure_while_simulating_the_first_windows_is_not_a_skipped_one(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Al simular, no al preparar (P3c): órdenes que el simulador no modela, p. ej. Tampoco se
    # descarta, ni tras un corte (P3b): lo hecho antes se reanuda y esa ventana se repite.
    real = runner.simulate

    def simulate(prepared: runner.Prepared, run_id: str, started: pd.Timestamp) -> runner.Result:
        if run_id.endswith("-1"):
            raise NotImplementedError("the strategy sent orders the simulator does not model")
        return real(prepared, run_id, started)

    monkeypatch.setattr(runner, "simulate", simulate)
    with pytest.raises(band.Refused, match="window 1 .* failed: NotImplementedError"):
        computed(frozen, repo)
    assert rows_in_draft(frozen) == 1  # la ventana 0, hecha; la 1, no
    monkeypatch.setattr(runner, "simulate", real)
    seen = counting(monkeypatch)
    line = computed(frozen, repo)
    assert seen == [1, 2] and line["skipped"] == [] and len(line["windows"]) == 3


def test_the_print_covers_what_a_window_reads_and_sees_a_rewritten_series(
    frozen: Path,
    repo: Path,  # noqa: F811
) -> None:
    catalog = repo / "data" / "catalog"
    cfg = runner.prepare(runner_config(frozen, catalog)).cfg
    dirs = band.series_dirs(catalog, cfg)
    hourly, minutes = (bar_type(INST, INTERVALS[b]) for b in ("1h", "1m"))
    read = runner.data_files(ParquetDataCatalog(str(catalog)), cfg, hourly, minutes)
    assert read and all(f.parent in dirs for f in read)
    before = band.catalog_print(catalog, dirs)
    assert len(before) == len(read)
    pull(catalog)  # la serie de funding, reescrita con otro nombre y otros bytes
    after = band.catalog_print(catalog, dirs)
    assert before != after and len(after) == len(before)
    # Un archivo de más en un directorio que lee, se llame como se llame, también se ve.
    (dirs[0] / "stray").write_bytes(b"x")
    assert len(band.catalog_print(catalog, dirs)) == len(after) + 1


def runner_config(frozen: Path, catalog: Path) -> config.RunConfig:
    """La config pedida de la congelada, sobre `catalog`."""
    d = json.loads(frozen.read_text())["config"]
    return config.from_dict(d | {"data": d["data"] | {"catalog": str(catalog)}})


def test_a_draft_is_reused_only_with_the_same_header_and_whole_lines(tmp_path: Path) -> None:
    draft = tmp_path / "d.jsonl"
    header = {"a": 1, "windows": [{"start": "x"}]}
    assert band.resumed(draft, header) == []
    band.keep(draft, {"k": 0, "total_return": 0.1})
    band.keep(draft, {"k": 1, "total_return": 0.2})
    assert band.resumed(draft, header) == [{"total_return": 0.1}, {"total_return": 0.2}]
    # Una línea a medias, o fuera de orden: de ahí en adelante, nada.
    with open(draft, "ab") as f:
        f.write(b'{"k": 2, "tot')
    assert len(band.resumed(draft, header)) == 2
    band.keep(draft, {"k": 5, "total_return": 0.5})
    assert len(band.resumed(draft, header)) == 2
    # Otra cabecera: de cero, y el borrador queda con la nueva.
    assert band.resumed(draft, header | {"a": 2}) == []
    assert json.loads(draft.read_bytes().splitlines()[0]) == {"header": header | {"a": 2}}
    assert len(draft.read_bytes().splitlines()) == 1


def test_the_span_of_the_catalog_is_its_first_close_and_the_end_the_runner_sets(
    tmp_path: Path,
) -> None:
    contiguous_catalog(tmp_path / "catalog", days=3)
    first, end = band.catalog_span(tmp_path / "catalog", str(INST.id), "1h")
    assert (first, end) == (SLOW_T0 + pd.Timedelta("1h"), SLOW_T0 + pd.Timedelta(days=3, hours=1))
    first, end = band.catalog_span(tmp_path / "catalog", str(INST.id), "1m")
    assert (first, end) == (
        SLOW_T0 + pd.Timedelta("1min"),
        SLOW_T0 + pd.Timedelta(days=3, minutes=1),
    )
    with pytest.raises(band.Refused, match="no .*4-HOUR.* bars"):
        band.catalog_span(tmp_path / "catalog", str(INST.id), "4h")


def span_before(catalog: Path, instrument: str, bar: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    """`band.catalog_span` como era antes de leer por tandas (2470ef50), tal cual."""
    btype = str(bar_type(instrument, INTERVALS[bar]))
    files = sorted((catalog / "data" / "bar" / btype).glob("*.parquet"))
    if not files:
        raise band.Refused(f"no {btype} bars in {catalog}: nothing to make the band with")
    ts = ds.dataset(files, format="parquet").to_table(columns=["ts_init"]).column("ts_init")
    closes = ts.to_numpy().astype("int64")
    first, end = int(closes.min()), int(closes.max()) + INTERVALS[bar].delta.value
    return pd.Timestamp(first, tz="UTC"), pd.Timestamp(end, tz="UTC")


def split(catalog: Path, bar: str, parts: int) -> None:
    """Reparte la serie `bar` de un catálogo de juguete en `parts` archivos, con sus filas."""
    (file,) = (catalog / "data" / "bar" / str(bar_type(INST, INTERVALS[bar]))).glob("*.parquet")
    table = pq.read_table(file)
    file.unlink()
    size = len(table) // parts + 1
    for part in (table.slice(k * size, size) for k in range(parts)):
        a, b = (pd.Timestamp(part["ts_init"][k].as_py()) for k in (0, len(part) - 1))
        name = "_".join(f"{t:%Y-%m-%dT%H-%M-%S}-{t.value % 10**9:09d}Z" for t in (a, b))
        pq.write_table(part, file.parent / f"{name}.parquet")


@pytest.mark.parametrize("files", [1, 3])
def test_the_band_is_the_same_byte_by_byte_as_with_the_span_of_before(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    files: int,
) -> None:
    # Los archivos enteros de la banda, y no solo su tramo. La de antes se calcula aquí, con la
    # función antigua: unos bytes guardados llevarían el hash del simulador y cambiarían con él.
    if files > 1:
        for bar in ("1h", "1m"):
            split(repo / "data" / "catalog", bar, files)
    calls: list[str] = []

    def before(catalog: Path, instrument: str, bar: str) -> tuple[pd.Timestamp, pd.Timestamp]:
        calls.append(bar)
        return span_before(catalog, instrument, bar)

    now, old = registry_copy("now"), registry_copy("old")
    line = computed(frozen, repo, now)
    assert not calls and len(line["windows"]) == 3
    with monkeypatch.context() as m:
        m.setattr(band, "catalog_span", before)
        computed(frozen, repo, old)
    assert calls

    def written(root: Path) -> dict[str, bytes]:
        found = {f.relative_to(root).as_posix(): f.read_bytes()
                 for f in root.rglob("*") if f.is_file()}  # fmt: skip
        # Lo único que no puede coincidir: la hora en que se apuntó la línea.
        at = json.loads(found[band.LOG])["at"].encode()
        assert found[band.LOG].count(at) == 1
        return found | {band.LOG: found[band.LOG].replace(at, b"<at>")}

    assert {band.LOG, f"{band.BAND_DAYS}/{line['frozen_id']}.json"} <= set(written(now))
    assert written(now) == written(old)


def test_the_span_by_batches_is_the_one_of_the_whole_series(tmp_path: Path) -> None:
    folder = tmp_path / "data" / "bar" / str(bar_type(INST, INTERVALS["1h"]))
    folder.mkdir(parents=True)
    asked = (tmp_path, str(INST.id), "1h")
    for span in (band.catalog_span, span_before):  # sin archivos, como sin la serie
        with pytest.raises(band.Refused, match="no .*1-HOUR.* bars"):
            span(*asked)
    base = T0.value

    def write(name: str, hours: list[int]) -> None:
        table = pa.table(
            {
                "close": pa.array([b"x" * 16] * len(hours), pa.binary(16)),
                "ts_init": pa.array([base + h * 3600 * 10**9 for h in hours], pa.uint64()),
            }
        )
        pq.write_table(table, folder / f"{name}.parquet", row_group_size=7)

    write("empty", [])  # archivos sin ninguna fila: el mismo fallo que antes
    for span in (band.catalog_span, span_before):
        with pytest.raises(ValueError):
            span(*asked)
    # Uno, varios que se solapan, sin orden dentro ni entre ellos, y uno vacío en medio.
    for name, hours in (("c", [5]), ("a", list(range(40, 10, -1))), ("z", [3, 90, 20])):
        write(name, hours)
        assert band.catalog_span(*asked) == span_before(*asked)
    assert band.catalog_span(*asked) == (T0 + pd.Timedelta("3h"), T0 + pd.Timedelta("91h"))


def test_a_band_reads_the_catalog_under_its_lock(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Revisor del corrector del paso 4, m-9: un `--pull` durante la banda se niega él, en vez de
    # tirar el borrador.
    catalog = repo / "data" / "catalog"
    with open(catalog / ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # una ingesta escribiendo
        with pytest.raises(band.Refused, match="an ingest or a reconstruct is writing"):
            computed(frozen, repo)
    assert not (trials.location() / band.LOG).exists()
    tried: list[str] = []

    def ingest_meanwhile(cfg: config.RunConfig, run_id: str) -> dict:
        with pytest.raises(
            SystemExit, match="or an incubate, a band or a paper pass is reading it"
        ):
            with writes.locked(ParquetDataCatalog(str(catalog))):
                pass
        tried.append(run_id)
        return MEASURE(cfg, run_id)

    monkeypatch.setattr(band, "measure", ingest_meanwhile)
    assert len(computed(frozen, repo)["windows"]) == len(tried) == 3


def test_append_refuses_after_a_torn_last_line(tmp_path: Path) -> None:
    # Un corte al escribir deja la última línea a medias (revisor del paso 3, P8): la siguiente
    # no se le pega detrás. Se repara a mano, quitando esa línea.
    band.append({"event": "band", "frozen_id": "a"}, tmp_path)
    with open(tmp_path / band.LOG, "ab") as f:
        f.write(b'{"v": 1, "event": "band", "frozen_id": "b", "windo')
    torn = (tmp_path / band.LOG).read_bytes()
    with pytest.raises(band.Refused, match="last line .* is not an event"):
        band.append({"event": "verdict", "frozen_id": "a"}, tmp_path)
    assert (tmp_path / band.LOG).read_bytes() == torn
    (tmp_path / band.LOG).write_bytes(torn[: torn.rindex(b"\n") + 1])
    band.append({"event": "verdict", "frozen_id": "a"}, tmp_path)
    assert not trials.read(tmp_path, band.LOG).problems


def test_append_refuses_after_a_whole_last_line_without_its_line_break(tmp_path: Path) -> None:
    # Revisor del corrector del paso 4, m-2 (su sonda P6): entera, pero sin su salto de línea.
    band.append({"event": "a"}, tmp_path)
    band.append({"event": "b"}, tmp_path)
    log = tmp_path / band.LOG
    log.write_bytes(log.read_bytes().removesuffix(b"\n"))
    kept = log.read_bytes()
    with pytest.raises(band.Refused, match="last line .* does not end with a line break"):
        band.append({"event": "c"}, tmp_path)
    assert log.read_bytes() == kept
    with open(log, "ab") as f:  # la reparación de docs/backtest.md
        f.write(b"\n")
    band.append({"event": "c"}, tmp_path)
    read = trials.read(tmp_path, band.LOG)
    assert not read.problems and [e["event"] for e in read.events] == ["a", "b", "c"]


def test_a_band_leaves_nothing_in_its_drafts_and_one_lock_at_a_time(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drafts = trials.location() / band.DRAFTS
    frozen_id = json.loads(frozen.read_text())["id"]
    # Un `.tmp` de un corte al reescribir el borrador, de otra vez: tampoco queda.
    counting(monkeypatch, stop_at=1)
    with pytest.raises(Cut):
        computed(frozen, repo)
    assert sorted(p.name for p in drafts.iterdir()) == [f"{frozen_id}.jsonl"]
    band.temporary(drafts / f"{frozen_id}.jsonl").write_bytes(b"{")
    # Otro proceso borra el candado entre abrirlo y tomarlo (acababa): se niega sin borrar el
    # del disco, que sería de otro.
    real = fcntl.flock

    def flock(f: object, op: int) -> None:
        if op & fcntl.LOCK_EX:
            lock = drafts / f"{frozen_id}.lock"
            lock.unlink()
            lock.write_bytes(b"")
        real(f, op)  # pyright: ignore[reportArgumentType]: `f` es el archivo que le pasa band

    with monkeypatch.context() as m:
        m.setattr(fcntl, "flock", flock)
        with pytest.raises(band.Refused, match="just ended"):
            computed(frozen, repo)
    assert (drafts / f"{frozen_id}.lock").exists()
    counting(monkeypatch)
    computed(frozen, repo)
    assert list(drafts.iterdir()) == []


def test_a_pull_between_the_print_and_the_span_records_nothing(
    frozen: Path,
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # La huella se toma antes que el rango (revisor del paso 3, m-1): un `--pull` justo después
    # de leer el rango deja la huella de antes, y al acabar se ve.
    real, pledged = band.catalog_span, band.plan(frozen, repo).header

    def span(catalog: Path, instrument: str, bar: str) -> tuple[pd.Timestamp, pd.Timestamp]:
        out = real(catalog, instrument, bar)
        monkeypatch.setattr(band, "catalog_span", real)
        pull(repo / "data" / "catalog")
        return out

    monkeypatch.setattr(band, "catalog_span", span)
    with pytest.raises(band.Refused, match="changed during the band"):
        band.compute(frozen, repo, pledged=pledged)
    assert not (trials.location() / band.LOG).exists()


def test_a_file_that_goes_away_while_printing_is_a_changed_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Un `--pull` renombra la serie entre listarla y abrirla (revisor del paso 3, m-2).
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.parquet").write_bytes(b"x")

    def gone(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("renamed by a --pull")

    monkeypatch.setattr(band, "open", gone, raising=False)
    with pytest.raises(band.Refused, match="changed during the band"):
        band.catalog_print(tmp_path, [tmp_path / "data"])
