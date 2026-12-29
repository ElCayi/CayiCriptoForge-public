"""La vista de pruebas del panel (/api/trials): dice lo mismo que `trials` y que `freeze`."""

import dataclasses
import hashlib
import json
import shutil
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import trials_demo
from cayiforge.backtest import (
    attempts,
    freeze,
    judge,
    metric_help,
    runner,
    selection,
    store,
    sweep,
    trials,
)
from cayiforge.panel import trialsview
from cayiforge.panel.api import create_app
from test_attempts import judged, started, windows_over
from test_freeze import rising, slow
from test_timestamp import git, snapshot

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="sin git")


def get(root: Path) -> dict:
    """Pide /api/trials a un panel sobre `root`."""
    client = TestClient(create_app(root), base_url="http://127.0.0.1:5173")
    response = client.get("/api/trials")
    assert response.status_code == 200
    return response.json()


def test_without_a_registry_it_says_so_and_does_not_create_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(trials.ENV, str(tmp_path / "trials"))
    found = get(tmp_path)
    assert found["registry"]["exists"] is False and found["families"] == []
    assert found["m_all"] == 0 and found["frozen"] == []
    assert not (tmp_path / "trials").exists()


def test_the_panel_shows_the_registry_it_is_given(tmp_path: Path) -> None:
    demo = tmp_path / "demo"
    trials.append({"event": "x"}, demo)
    client = TestClient(create_app(tmp_path, registry=demo), base_url="http://127.0.0.1:5173")
    found = client.get("/api/trials").json()
    assert found["registry"]["path"] == str(demo) and found["registry"]["exists"]
    assert get(tmp_path)["registry"]["path"] == str(trials.location())  # sin él, el común


def test_a_family_that_can_freeze_then_waits_for_its_trials_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trials_demo.snapshot(tmp_path, trials.location())  # sin foto, nada se congela
    # Las dos, sobre el catálogo de verdad del panel (root/data/catalog).
    best = runner.run(rising(tmp_path / "data" / "catalog"))
    other = runner.run(slow(tmp_path / "data" / "catalog"))
    # Los supuestos de cada prueba se miran una vez por familia, no en cada fila por cada otra
    # prueba: eso crecería con el cuadrado de las pruebas (M-1).
    looked: list[dict] = []
    changes = trials.assumption_changes

    def counted(config: dict) -> list[str]:
        looked.append(config)
        return changes(config)

    monkeypatch.setattr(trials, "assumption_changes", counted)
    found = get(tmp_path)
    assert len(looked) == 2  # una por prueba de la familia
    assert found["registry"]["exists"] and found["registry"]["problems"] == []
    assert found["bar"] == selection.DSR_THRESHOLD and found["m_all"] == 2
    (family,) = found["families"]
    assert (family["name"], family["m"], family["m_at_freeze"]) == ("test", 2, 2)
    assert family["status"] == {"code": "can", "text": "Can freeze"}
    assert family["best"] == best.run_id
    rows = {r["run_id"]: r for r in family["trials"]}
    top = rows[best.run_id]
    assert top["freezable"] and all(c["passed"] for c in top["checks"])
    assert [c["code"] for c in top["checks"]][:3] == ["chain", "snapshot", "tail"]
    name = top["command"].split("--name ")[1]
    assert f"freeze {best.run_id} --name" in top["command"] and freeze.NAME.fullmatch(name)
    assert top["command"].startswith(f"cd {tmp_path} && uv run --frozen python -m")
    # La otra no se congela, y lo dice: su DSR no llega. Sin comando que copiar.
    low = rows[other.run_id]
    failed = [c for c in low["checks"] if not c["passed"]]
    assert [c["code"] for c in failed] == ["dsr"] and low["command"] is None
    assert "below the 0.95 bar" in failed[0]["text"]
    # Las mismas cifras que `trials`.
    (judged,) = judge.families(trials.read()).values()
    by_run = {t.result["run_id"]: t for t in judged.trials}
    assert top["dsr"] == pytest.approx(by_run[best.run_id].dsr)
    assert top["break_n_text"] == judge.break_text(by_run[best.run_id])
    assert family["var_annual"] == pytest.approx(judged.var * judge.ANNUAL**2)
    curve = top["curve"]
    assert curve["n"][0] == 1 and curve["n"][-1] == 1000 and len(curve["n"]) > 50
    at_m = curve["dsr"][curve["n"].index(2)]
    assert at_m == pytest.approx(top["dsr"])

    # Un run en marcha y dos combinaciones sin lanzar: M de congelar 5, y ya no pasa.
    trials.record_launch(best.config, "running")
    trials.append({"event": "sweep", "sweep_id": "s", "family": "test", "planned": ["x", "y"]})
    (family,) = get(tmp_path)["families"]
    assert (family["m"], family["m_at_freeze"], family["planned"]) == (2, 5, 2)
    assert [r["run_id"] for r in family["without_result"]] == ["running"]
    assert family["without_result"][0]["launched_at"] is not None
    assert family["status"] == {"code": "wait", "text": "Wait: trials in progress"}
    top = next(r for r in family["trials"] if r["run_id"] == best.run_id)
    assert top["dsr_at_freeze"] < selection.DSR_THRESHOLD <= top["dsr"]
    (dsr,) = [c for c in top["checks"] if not c["passed"]]
    assert dsr["code"] == "dsr" and "with M = 5 (2 trials + 3 in progress)" in dsr["text"]


def test_the_papers_of_a_family_count_in_its_m_apart_from_its_trials(tmp_path: Path) -> None:
    # Cayi, Pap-2 = b (revisor del papel, parte 2, M-3, su E1): cuentan desde su lanzamiento, y la
    # vista los dice en `papers`, no como pruebas ni como "without result".
    cfg = rising(tmp_path / "data" / "catalog")
    mark = {"days": 30, "simulator_sha256": trials.loaded_simulator_sha256()}
    trials.record_launch(cfg, "paper-1", paper=mark)
    found = get(tmp_path)
    (family,) = found["families"]  # una familia solo con un papel
    assert (family["m"], family["m_at_freeze"], family["m_all"], found["m_all"]) == (1, 1, 1, 1)
    (shown,) = family["papers"]
    assert shown["run_id"] == "paper-1" and pd.Timestamp(shown["launched_at"]).tzinfo is not None
    assert family["trials"] == [] and family["without_result"] == [] and family["best"] is None
    assert family["strategies"] == [] and family["bars"] == []
    # Qué corre lo dice el papel, con la misma forma que las pruebas (corrector 2b).
    assert (shown["strategy"], shown["bar"]) == (cfg.strategy.path, cfg.data.bar)
    assert family["status"] == {"code": "cannot", "text": "No trials with a result"}
    # Con una prueba al lado y otro papel de la misma config: cada papel suma uno.
    best = runner.run(cfg)
    trials.record_launch(cfg, "paper-2", paper=mark)
    (family,) = get(tmp_path)["families"]
    assert (family["m"], family["m_at_freeze"], family["m_all"]) == (3, 3, 3)
    assert [p["run_id"] for p in family["papers"]] == ["paper-1", "paper-2"]
    assert [t["run_id"] for t in family["trials"]] == [best.run_id]
    assert {p["strategy"] for p in family["papers"]} == set(family["strategies"])
    assert {p["bar"] for p in family["papers"]} == {t["bar"] for t in family["trials"]}
    assert family["without_result"] == []


def test_frozen_configs_with_their_dsr_at_freeze_and_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # El registro común del panel (root/trials): solo con él se marca una huérfana (m-1).
    monkeypatch.setenv(trials.ENV, str(tmp_path / "trials"))
    trials_demo.snapshot(tmp_path, trials.location())  # sin foto, nada se congela
    best = runner.run(rising(tmp_path / "data" / "catalog"))
    runner.run(slow(tmp_path / "data" / "catalog"))
    log = trials.read()
    key = next(e["trial_key"] for e in log.events if e.get("run_id") == best.run_id and
               e["event"] == "result")  # fmt: skip
    frozen = tmp_path / "configs" / "frozen"
    frozen.mkdir(parents=True)
    rise_id = "20261113-100000-rise-a1b2"  # su id: el nombre de su archivo (trials.new_id)
    record = {
        "id": rise_id, "name": "rise", "frozen_at": "2026-11-13T10:00:00+00:00",
        "run_id": best.run_id,
        "trial_key": key, "config": best.config.to_dict(), "registry_head": log.head,
        "family": {"name": "test", "m_with_pending": 2}, "trial": {"dsr": 0.997},
    }  # fmt: skip
    (frozen / f"{rise_id}.json").write_text(json.dumps(record))
    (frozen / "broken.json").write_text("{")
    found = get(tmp_path)
    rise, broken = found["frozen"]  # por el nombre del archivo: el id empieza por la fecha
    # La que no se lee, sin nombre: su id, el de su archivo.
    assert (broken["id"], "name" in broken) == ("broken", False)
    assert "JSONDecodeError" in broken["error"]
    assert rise["id"] == rise_id and rise["file"] == f"configs/frozen/{rise_id}.json"
    assert (rise["name"], rise["dsr_at_freeze"], rise["m_at_freeze"], rise["m_today"]) == (
        "rise", 0.997, 2, 2
    )  # fmt: skip
    # Sin evento `freeze`, pero con una congelada que no se lee, las comprobaciones del registro
    # fallan: no se sabe si es una huérfana (revisor-b del paso 0, m-1). La que no se lee no lo
    # dice: no se sabe qué es.
    assert found["registry"]["common"] is True
    assert (rise["orphan"], rise["recover"]) == (None, None)
    assert rise["unsure"] == "the registry checks fail (tail)"
    assert "orphan" not in broken
    (family,) = found["families"]
    top = next(r for r in family["trials"] if r["run_id"] == best.run_id)
    assert rise["dsr_today"] == pytest.approx(top["dsr_at_freeze"])
    assert top["frozen"] == {"id": rise_id, "name": "rise"}
    # Ya congelada, no se ofrece congelarla otra vez: freeze se negaría.
    (once,) = [c for c in top["checks"] if not c["passed"] and c["code"] != "tail"]
    assert once["code"] == "once" and "already frozen as rise" in once["text"]
    assert not top["freezable"] and top["command"] is None
    # Una congelada que no se lee: no se sabe si al registro le falta la cola, y nada se congela.
    tail = next(c for c in found["registry"]["checks"] if c["code"] == "tail")
    assert not tail["passed"] and "broken.json cannot be read" in tail["text"]
    assert family["status"]["code"] != "can"
    (frozen / "broken.json").unlink()
    # Ya sí: escrita a mano, sin evento `freeze`, una huérfana con el comando que la recupera
    # (revisor del paso 0, m-5).
    (rise,) = get(tmp_path)["frozen"]
    assert (rise["orphan"], rise["unsure"]) == (True, None) and rise["recover"] == (
        f"cd {tmp_path} && uv run --frozen python -m cayiforge.backtest freeze --recover {rise_id}"
    )
    # Un evento `freeze` con su nombre y otro id es de otra congelada: sigue huérfana.
    trials.append({"event": "freeze", "id": "20261112-100000-rise-c3d4", "name": "rise"})
    (rise,) = get(tmp_path)["frozen"]
    assert (rise["orphan"], rise["unsure"]) == (True, None)
    # Con otro registro (el --trials del panel), no se sabe: le puede faltar el evento a él.
    other = tmp_path / "other"
    shutil.copytree(tmp_path / "trials", other)
    client = TestClient(create_app(tmp_path, registry=other), base_url="http://127.0.0.1:5173")
    (elsewhere,) = client.get("/api/trials").json()["frozen"]
    assert (elsewhere["orphan"], elsewhere["recover"]) == (None, None)
    assert elsewhere["unsure"] == "this is not the common registry"
    # Sin trial_key, `once` no la vería: tampoco se congela nada.
    keyless = {k: v for k, v in record.items() if k != "trial_key"}
    (frozen / f"{rise_id}.json").write_text(json.dumps(keyless))
    found = get(tmp_path)
    tail = next(c for c in found["registry"]["checks"] if c["code"] == "tail")
    assert not tail["passed"] and f"{rise_id}.json has no trial_key" in tail["text"]
    assert not any(t["freezable"] for t in found["families"][0]["trials"])
    (frozen / f"{rise_id}.json").write_text(json.dumps(record))
    # Su mejor prueba, ya congelada, y ninguna otra que se pueda congelar: ni fallo ni candidata a
    # arreglar, la juzga su incubación.
    (family,) = get(tmp_path)["families"]
    assert family["status"] == {"code": "frozen", "text": "Frozen as rise"}
    assert family["best"] == best.run_id
    (frozen / f"{rise_id}.json").write_text(json.dumps(record | {"trial_key": "another"}))
    assert get(tmp_path)["families"][0]["status"]["code"] == "can"
    # Un registro que no llega a la cabeza de una congelada: la cola falta, y nada se congela.
    # (De otra prueba: con la suya, la familia saldría Frozen, que lo taparía.)
    record["registry_head"] = "lost"
    (frozen / f"{rise_id}.json").write_text(json.dumps(record | {"trial_key": "another"}))
    found = get(tmp_path)
    tail = next(c for c in found["registry"]["checks"] if c["code"] == "tail")
    assert not tail["passed"] and f"does not reach configs/frozen/{rise_id}.json" in tail["text"]
    assert found["families"][0]["status"]["code"] == "cannot"
    # Con un evento `freeze` de su id ya no es una huérfana (si su sha256 no casa, es un retoque:
    # lo dice `require`, no la vista).
    trials.append({"event": "freeze", "id": rise_id, "name": "rise", "sha256": "x"})
    (rise,) = get(tmp_path)["frozen"]
    assert (rise["orphan"], rise["recover"], rise["unsure"]) == (False, None, None)


def test_an_orphan_whose_file_is_not_an_id_has_no_recover_command(tmp_path: Path) -> None:
    # Revisor de Fn-1, m-4: `--recover legacy` se negaría (no es un id ni el nombre de una).
    assert trialsview.recover(tmp_path, "legacy") is None
    assert trialsview.no_recover(tmp_path, "legacy") == (
        "its file name is not an id, so freeze did not write it: look at git log and revert its "
        "commit by hand"
    )
    frozen_id = "20261130-120000-rise-ab12"
    assert trialsview.no_recover(tmp_path, frozen_id) is None
    assert str(trialsview.recover(tmp_path, frozen_id)).endswith(f" --recover {frozen_id}")


def test_a_trial_on_another_catalog_blocks_its_whole_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reg-1: el listón sale de todas las pruebas de la familia, así que una
    # sola sobre un catálogo que no es el de verdad deja a la familia sin poder congelar. La
    # vista lo dice en la fila de cada prueba, con las mismas comprobaciones que `freeze`.
    trials_demo.snapshot(tmp_path, trials.location())  # sin foto, nada se congela
    best = runner.run(rising(tmp_path / "data" / "catalog"))
    runner.run(slow(tmp_path / "data" / "catalog"))
    assert get(tmp_path)["families"][0]["status"]["code"] == "can"
    toy = slow(tmp_path / "toy")
    played = runner.run(
        dataclasses.replace(
            toy, strategy=dataclasses.replace(toy.strategy, params={"exposure": 0.5})
        )
    )
    # Las pruebas sobre otro catálogo, una vez por familia y no por fila (m3).
    looked: list[str] = []
    off_catalog = freeze.off_catalog_trials

    def counted(family: judge.Family, real: str) -> dict[str, tuple[str, str | None]]:
        looked.append(family.name)
        return off_catalog(family, real)

    monkeypatch.setattr(freeze, "off_catalog_trials", counted)
    (family,) = get(tmp_path)["families"]
    assert looked == ["test"] and len(family["trials"]) == 3
    assert family["status"] == {"code": "cannot", "text": "Cannot freeze"}
    rows = {r["run_id"]: r for r in family["trials"]}
    (blocked,) = [c for c in rows[best.run_id]["checks"] if not c["passed"]]
    assert blocked["code"] == "family_catalog" and rows[best.run_id]["command"] is None
    assert f"({played.run_id}: '{tmp_path}/toy')" in blocked["text"]
    # Y la de juguete, por su propio catálogo.
    own = [c["code"] for c in rows[played.run_id]["checks"] if not c["passed"]]
    assert "catalog" in own and "family_catalog" not in own


def test_a_trial_without_the_codeless_key_is_refused_only_if_a_demo_ran_its_strategy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la ronda del sello, M-1: una prueba apuntada antes de la clave sin el código no
    # puede ser copia de una demo que lanzó otra estrategia (las de sma-cross), así que la vista
    # no la pone en rojo por eso. Como `freeze`, que mira lo mismo.
    trials_demo.snapshot(tmp_path, trials.location())  # sin foto, nada se congela

    def before_the_key(cfg: object, strategy_hash: str | None) -> str:
        raise ValueError("recorded before the key")

    monkeypatch.setattr(trials, "codeless_key_now", before_the_key)  # sin ella en el resultado
    best = runner.run(rising(tmp_path / "data" / "catalog"))
    runner.run(slow(tmp_path / "data" / "catalog"))
    (family,) = get(tmp_path)["families"]
    assert family["status"]["code"] == "can"
    # Una demo lanza su misma estrategia, con otros parámetros.
    monkeypatch.setattr(trials, "check_demo_launch", lambda *_: None)
    demo = dataclasses.replace(
        best.config,
        family="panel-demo",
        strategy=dataclasses.replace(best.config.strategy, params={"exposure": 0.3}),
    )
    trials.record_launch(demo, "demo")
    family = next(f for f in get(tmp_path)["families"] if f["name"] == "test")
    top = next(r for r in family["trials"] if r["run_id"] == best.run_id)
    (refused,) = [c for c in top["checks"] if not c["passed"]]
    assert refused["code"] == "family"
    assert "and the demonstration family 'panel-demo' launched its strategy" in refused["text"]


def test_the_view_names_the_demo_whose_daily_returns_a_trial_repeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dk-2 = 2: la vista dice lo mismo que `freeze` de una prueba con las mismas rentabilidades
    # que una demo de otra config: que no se congela, y con qué demo y qué run coincide.
    trials_demo.snapshot(tmp_path, trials.location())  # sin foto, nada se congela
    best = runner.run(rising(tmp_path / "data" / "catalog"))
    runner.run(slow(tmp_path / "data" / "catalog"))
    (family,) = get(tmp_path)["families"]
    assert family["status"]["code"] == "can"
    monkeypatch.setattr(trials, "check_demo_launch", lambda *_: None)
    other = dataclasses.replace(best.config.strategy, params={"exposure": 0.3})
    trials.record_launch(dataclasses.replace(best.config, family="panel-demo", strategy=other), "d")
    shutil.copy(trials.location() / "returns" / f"{best.run_id}.parquet",
                trials.location() / "returns" / "d.parquet")  # fmt: skip
    mine = next(e for e in trials.read().events if e.get("run_id") == best.run_id
                and e["event"] == "result")  # fmt: skip
    kept = {k: v for k, v in mine.items() if k not in ("v", "at", "prev")}
    trials.append(kept | {"run_id": "d", "trial_key": "k", "codeless_key": "c",
                          "returns": "returns/d.parquet"})  # fmt: skip
    family = next(f for f in get(tmp_path)["families"] if f["name"] == "test")
    assert family["status"]["code"] == "cannot"
    top = next(r for r in family["trials"] if r["run_id"] == best.run_id)
    (refused,) = [c for c in top["checks"] if not c["passed"]]
    assert refused["code"] == "family"
    assert refused["text"].startswith(
        f"the result of {best.run_id} has the same daily returns as d in the demonstration "
        "family 'panel-demo'"
    )


def test_the_view_says_which_returns_are_missing(tmp_path: Path) -> None:
    # Dk-3: la línea de `returns_kept` en la vista, con el archivo que falta.
    trials_demo.snapshot(tmp_path, trials.location())
    best = runner.run(rising(tmp_path / "data" / "catalog"))
    lost = trials.location() / "returns" / f"{best.run_id}.parquet"
    lost.unlink()
    found = get(tmp_path)
    kept = next(c for c in found["registry"]["checks"] if c["code"] == "returns_kept")
    assert not kept["passed"] and kept["text"].startswith(f"{lost} is missing")
    (family,) = found["families"]
    assert family["status"]["code"] == "cannot"


def test_a_trial_without_its_saved_run_counts_and_the_view_says_so(tmp_path: Path) -> None:
    # `runner.run` sin `keep` (un script suelto, los tests) apunta la prueba sin guardar el run:
    # cuenta en M igual, que es lo pesimista, y la vista dice que su run no está. Por `run` y
    # `sweep` el run se guarda antes de apuntar el resultado.
    loose = runner.run(rising(tmp_path / "data" / "catalog"))
    saved = sweep.execute(slow(tmp_path / "data" / "catalog"), tmp_path / "runs")
    (family,) = get(tmp_path)["families"]
    rows = {r["run_id"]: r for r in family["trials"]}
    assert family["m"] == 2
    assert (rows[loose.run_id]["run_exists"], rows[saved.name]["run_exists"]) == (False, True)


def test_every_check_has_its_help(tmp_path: Path) -> None:
    trials_demo.snapshot(tmp_path, trials.location())  # sin foto, nada se congela
    runner.run(rising(tmp_path / "data" / "catalog"))
    (family,) = get(tmp_path)["families"]
    codes = {c["code"] for c in family["trials"][0]["checks"]}
    assert codes - set(metric_help.TRIALS) == set() and len(codes) == 29
    assert "incubated" in codes and "attempts" in metric_help.TRIALS
    assert family["status"]["code"] in metric_help.TRIALS


def test_the_curve_carries_its_marks_and_does_not_widen_for_a_far_break() -> None:
    # M = 23, 26 en curso y la ruptura en 37: tres N que la rejilla log se salta.
    result = {"sr": 0.1, "t": 2000, "skew": -1.0, "kurtosis": 9.0}
    trial = judge.Trial("k", "f", launch={}, result=result, break_n=37)
    others = [judge.Trial(str(i), "f", launch={}, result=result) for i in range(22)]
    family = judge.Family("f", [trial, *others], m_all=23, var=1e-4, sr0=0.0, effective_n=None)
    family.planned = 3
    curve = trialsview.curve(trial, family)
    assert curve is not None
    steps = trialsview.CURVE_STEPS
    assert not {23, 26, 37} & {round(10 ** (k / steps)) for k in range(3 * steps + 1)}
    for n in (23, 26, 37):
        at = curve["dsr"][curve["n"].index(n)]
        assert at == pytest.approx(selection.dsr(0.1, 2000, -1.0, 9.0, n, 1e-4))
    assert curve["n"] == sorted(curve["n"]) and curve["n"][-1] == 1000
    # Una ruptura lejana se dice en texto: la curva no pasa de 10·M (como poco, 1000).
    trial.break_n = 10**9
    far = trialsview.curve(trial, family)
    assert far is not None and far["n"][-1] == 1000 and 10**9 not in far["n"]


def test_the_candidate_is_one_that_only_waits_before_one_blocked_by_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def row(run_id: str, dsr: float, at_freeze: float, failed: list[str]) -> dict:
        codes = ["once", "catalog", "dsr"]
        checks = [{"code": c, "passed": c not in failed, "text": ""} for c in codes]
        return {"run_id": run_id, "dsr": dsr, "dsr_at_freeze": at_freeze, "checks": checks,
                "freezable": not failed,
                "frozen": {"id": "20261113-100000-f1-ab12", "name": "f1"} if "once" in failed
                else None}  # fmt: skip

    blocked = row("blocked", 0.99, 0.94, ["catalog", "dsr"])
    waiting = row("waiting", 0.97, 0.90, ["dsr"])
    launch = {"config": {"strategy": {"path": "x:X"}, "data": {"bar": "4h"}}}
    trials_ = [judge.Trial(k, "f", launch=launch, result={}) for k in ("blocked", "waiting")]
    family = judge.Family("f", trials_, m_all=2, var=1e-4, sr0=0.0, effective_n=None)
    family.planned = 3
    rows = {"blocked": blocked, "waiting": waiting}
    monkeypatch.setattr(trialsview, "trial_view", lambda t, f, c, a, o, r: rows[t.key])
    monkeypatch.setattr(freeze, "family_changes", lambda f: {})  # sus launch no traen venue
    monkeypatch.setattr(freeze, "off_catalog_trials", lambda f, r: {})  # ni su result, run_id
    monkeypatch.setattr(freeze, "cheaper_rules", lambda f: None)  # ni reglas de Hyperliquid
    context = trialsview.Context(
        Path(), {}, [], Path(), "", {}, {}, {},
        freeze.demo_launches([], runs=Path(), repo=Path(), registry=Path()),
        {}, attempts.History((), (), None),
    )  # fmt: skip
    # La bloqueada tiene más DSR al congelar, pero la candidata es la que solo espera.
    found = trialsview.family_view(family, context)
    assert found["best"] == "waiting" and found["status"]["code"] == "wait"
    assert not trialsview.waits(blocked, family)
    assert trialsview.status(family, blocked)["code"] == "cannot"
    # Una congelada con más DSR no tapa a la que espera, ni a una bloqueada en una familia sin
    # nada en curso: entonces manda ella, y la familia sale Frozen.
    frozen = row("frozen", 0.999, 0.99, ["once"])
    rows["frozen"] = frozen
    family.trials.append(judge.Trial("frozen", "f", launch=launch, result={}))
    assert trialsview.family_view(family, context)["best"] == "waiting"
    family.planned = 0
    found = trialsview.family_view(family, context)
    assert found["best"] == "frozen"
    assert found["status"] == {"code": "frozen", "text": "Frozen as f1"}
    rows["blocked"] = row("blocked", 0.99, 0.99, [])  # otra que sí se puede congelar: manda
    assert trialsview.family_view(family, context)["status"]["code"] == "can"
    family.planned = 0  # sin pruebas en curso, esperar no arregla nada
    assert not trialsview.waits(waiting, family)


def committed(root: Path, record: dict) -> dict:
    """Commitea en `root` la congelada `record` y apunta su evento `freeze`, que devuelve."""
    content = json.dumps(record).encode()
    path = root / freeze.FROZEN / f"{record['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    git(root, "add", "--", str(path.relative_to(root)))
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "congela")
    return trials.append(
        {
            "event": "freeze",
            "id": record["id"],
            "name": record["name"],
            "run_id": record["run_id"],
            "trial_key": record["trial_key"],
            "sha256": hashlib.sha256(content).hexdigest(),
            "commit": git(root, "rev-parse", "HEAD"),
        }
    )


def test_a_trial_with_no_verdict_by_gaps_is_a_candidate_again_and_its_new_freeze_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inc-10 = a': la vista dice lo mismo que `freeze`. Con el intento anterior sin veredicto
    # por huecos, la prueba vuelve a ser candidata, con otro nombre en su comando; y la congelada
    # nueva enseña la frase de lo que lleva sellado.
    monkeypatch.setenv(trials.ENV, str(tmp_path / "trials"))
    windows_over(monkeypatch)  # el panel mira con el reloj de verdad, antes del final de la ventana
    root = trials.location()
    trials_demo.snapshot(tmp_path, root)  # sin foto, nada se congela
    best = runner.run(rising(tmp_path / "data" / "catalog"))
    runner.run(slow(tmp_path / "data" / "catalog"))
    log = trials.read()
    key = next(e["trial_key"] for e in log.events if e.get("run_id") == best.run_id and
               e["event"] == "result")  # fmt: skip
    first_id = "20261113-100000-rise-a1b2"
    record = {
        "id": first_id, "name": "rise", "frozen_at": "2026-11-13T10:00:00+00:00",
        "run_id": best.run_id, "trial_key": key, "config": best.config.to_dict(),
        "registry_head": log.head, "family": {"name": "test", "m_with_pending": 2},
        "trial": {"dsr": 0.997}, "incubation": {"days": 2, "gaps": {"max_gap_minutes": 57}},
    }  # fmt: skip
    event = committed(tmp_path, record)

    def top() -> dict:
        (family,) = get(tmp_path)["families"]
        return next(r for r in family["trials"] if r["run_id"] == best.run_id)

    def failed(row: dict) -> list[str]:
        return [c["code"] for c in row["checks"] if not c["passed"]]

    def incubated(row: dict) -> str:
        return next(c["text"] for c in row["checks"] if c["code"] == "incubated")

    # Congelada y sin arrancar: ya congelada, y lo que dice de sus intentos.
    row = top()
    assert failed(row) == ["once"] and row["frozen"] == {"id": first_id, "name": "rise"}
    assert incubated(row).startswith("Frozen once (rise, never started): freezing it again")
    # Arrancada: ya vio su incubación.
    start = started(event)
    row = top()
    assert failed(row) == ["once", "incubated"] and not row["freezable"]
    assert incubated(row).startswith(f"already incubated as rise ({first_id}): it started on")
    # Sin veredicto por huecos, y con su `void` en una foto: otra vez candidata, con otro nombre.
    verdict = judged(event, start)
    assert failed(top()) == ["incubated"] and "take a snapshot" in incubated(top())
    snapshot(tmp_path, root)
    row = top()
    assert failed(row) == [] and row["freezable"] and row["frozen"] is None
    assert incubated(row) == (
        "Frozen once (rise, no verdict (void) at -12.03%): freezing it again is its 2nd attempt, "
        "sealed inside the new one"
    )
    assert row["command"].endswith(f"freeze {best.run_id} --name test-{key[:6]}-2")
    (family,) = get(tmp_path)["families"]
    assert family["status"] == {"code": "can", "text": "Can freeze"}
    # La que quedó sin veredicto sigue en la lista, sin frase: era un primer intento.
    (rise,) = get(tmp_path)["frozen"]
    assert (rise["id"], rise["previous_attempts"], rise["attempts_text"]) == (first_id, [], None)
    # El segundo intento, con el primero sellado dentro: su frase, la de `attempts.told`.
    earlier = attempts.history(key, trials.read().events, root, tmp_path)
    second_id = "20270710-100000-rise-2-c3d4"
    at = "2027-07-10T10:00:00+00:00"
    sealed = earlier.sealed(pd.Timestamp(at))
    again = record | {
        "id": second_id, "name": "rise-2", "frozen_at": at,
        "incubation_head": earlier.head, "previous_attempts": sealed,
    }  # fmt: skip
    committed(tmp_path, again)
    rise, rise_2 = get(tmp_path)["frozen"]
    day = f"{pd.Timestamp(verdict['at']):%Y-%m-%d}"
    assert rise["attempts_text"] is None and rise_2["previous_attempts"] == sealed
    assert rise_2["attempts_text"] == (
        f"2nd attempt · the 1st ended with no verdict (void) at -12.03% ({day})"
    )
    # Y la prueba vuelve a estar congelada: como la nueva.
    row = top()
    assert failed(row) == ["once"] and row["frozen"] == {"id": second_id, "name": "rise-2"}
    # Unos intentos sellados que no se leen: la congelada sale como ilegible, no rompe la vista.
    broken = tmp_path / freeze.FROZEN / f"{second_id}.json"
    broken.write_text(json.dumps(again | {"previous_attempts": [{"ended": "void"}]}))
    assert "KeyError" in get(tmp_path)["frozen"][1]["error"]


def test_the_command_is_only_offered_with_what_any_shell_pastes_as_is(tmp_path: Path) -> None:
    run_id = "20261113-140000-grid-neutral-4h-s01"
    command = trialsview.command(tmp_path, run_id, "Fam ily", "abcdef123")
    assert command == (
        f"cd {tmp_path} && uv run --frozen python -m cayiforge.backtest freeze {run_id}"
        " --name fam-ily-abcdef"
    )
    # Un segundo intento (Inc-10) propone otro nombre: la que quedó sin veredicto sigue en el
    # árbol con el suyo.
    again = trialsview.command(tmp_path, run_id, "Fam ily", "abcdef123", 2)
    assert again is not None and again.endswith(f"freeze {run_id} --name fam-ily-abcdef-2")
    # En fish, \' escapa dentro de comillas simples: entrecomillar como POSIX no lo protegería.
    for bad in ["run$(x)", "20261113-140000-a\\'b'; echo INJECTED #", "20261113-140000-a b"]:
        assert trialsview.command(tmp_path, bad, "f", "k") is None
    odd = tmp_path / "with space; rm"
    odd.mkdir()
    assert trialsview.command(odd, run_id, "f", "k") is None


def test_it_warns_when_the_panel_runs_other_code_than_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(trials.ENV, str(tmp_path / "trials"))
    monkeypatch.setattr(store, "REPO", tmp_path)  # sin git, su propio principal
    assert get(tmp_path)["checkout"] is None
    lane = tmp_path / "lane"
    lane.mkdir()
    monkeypatch.setattr(store, "REPO", lane)
    assert get(tmp_path)["checkout"] == str(lane)
