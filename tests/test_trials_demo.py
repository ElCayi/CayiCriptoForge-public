"""scripts/trials_demo.py: la demo da los cuatro estados de la vista, y fuera de todo checkout."""

import json
import re
import subprocess
from pathlib import Path

import pytest

import trials_demo
from cayiforge.backtest import freeze, store, timestamp, trials
from cayiforge.panel import trialsview


def test_the_demo_shows_can_wait_and_cannot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "demo"
    monkeypatch.setenv(trials.ENV, str(root / "trials"))
    trials_demo.write(root)
    found = trialsview.view(root)
    status = {f["name"]: f["status"]["code"] for f in found["families"]}
    assert status == {
        "grid-neutral": "can", "sma-cross": "cannot", "grid-long": "wait", "sma-fast": "frozen",
        "paper-only": "cannot",
    }  # fmt: skip
    assert sum(len(f["trials"]) for f in found["families"]) == 23
    assert [f["name"] for f in found["frozen"]] == ["gn-l20-r20", "sma-fast-5-20"]
    assert all(f["dsr_today"] is not None for f in found["frozen"])
    # La sana es un segundo intento (Inc-10): lleva sellado uno anterior, sin veredicto por huecos,
    # y la vista enseña su frase; la huérfana, ninguna.
    sealed = {f["name"]: (len(f["previous_attempts"]), f["attempts_text"]) for f in found["frozen"]}
    assert sealed == {
        "gn-l20-r20": (
            1,
            "2nd attempt · the 1st ended with no verdict (void) at -12.03% (2026-11-09)",
        ),
        "sma-fast-5-20": (0, None),
    }
    # Una sana, con su evento `freeze`, y una huérfana con el comando que la recupera: el smoke
    # --trials-demo comprueba las dos (revisor-b del paso 0, M-A).
    # Cada una con su id: la fecha de congelar, su nombre y 4 hex (trials.new_id), el de su archivo.
    ids = {f["name"]: f["id"] for f in found["frozen"]}
    at = {"gn-l20-r20": "20261112-160500", "sma-fast-5-20": "20261113-153000"}
    for f in found["frozen"]:
        assert re.fullmatch(rf"{at[f['name']]}-{f['name']}-[0-9a-f]{{4}}", f["id"])
        assert f["file"] == f"{freeze.FROZEN}/{f['id']}.json"
    orphan = ids["sma-fast-5-20"]
    orphans = {f["name"]: (f["orphan"], f["recover"]) for f in found["frozen"]}
    assert orphans == {
        "gn-l20-r20": (False, None),
        "sma-fast-5-20": (True, f"cd {root} && uv run --frozen {timestamp.RECOVER} {orphan}"),
    }
    by_name = {f["name"]: f for f in found["families"]}
    # Los papeles cuentan en M sin ser pruebas ni estar en curso (Pap-2 = b): la mitad de la M de
    # sma-cross, toda la de paper-only y ninguno en las demás.
    counted = {n: (f["m"], len(f["trials"]), len(f["papers"])) for n, f in by_name.items()}
    assert counted == {
        "grid-neutral": (13, 13, 0), "sma-cross": (6, 3, 3), "grid-long": (5, 5, 0),
        "sma-fast": (2, 2, 0), "paper-only": (2, 0, 2),
    }  # fmt: skip
    alone = by_name["paper-only"]
    assert alone["status"]["text"] == "No trials with a result"
    assert alone["without_result"] == [] and alone["best"] is None
    assert [p["bar"] for p in alone["papers"]] == ["4h", "15m"]
    # grid-neutral se puede congelar con una prueba de un simulador anterior: solo avisa (Reg-1).
    assert by_name["grid-neutral"]["warnings"] == [
        "result of another simulator than the current one in 1 of 13 trials: the bar comes from "
        "them too"
    ]
    # En sma-cross, una prueba sobre un catálogo de juguete bloquea a las demás.
    cross = by_name["sma-cross"]
    top = next(t for t in cross["trials"] if t["run_id"] == cross["best"])
    assert "family_catalog" in [c["code"] for c in top["checks"] if not c["passed"]]
    # La congelada de grid-neutral no es la mejor (no pasa el listón del DSR), pero no vio su
    # incubación: su evento `freeze` no tiene `start`, así que `incubated` dice que no arrancó.
    neutral = by_name["grid-neutral"]
    kept = next(t for t in neutral["trials"] if t["frozen"])
    assert [c["code"] for c in kept["checks"] if not c["passed"]] == ["once", "dsr"]
    assert kept["frozen"]["name"] == "gn-l20-r20"
    (said,) = [c["text"] for c in kept["checks"] if c["code"] == "incubated"]
    assert said.startswith("Frozen once (gn-l20-r20, never started): "), said
    # La congelada de sma-fast solo falla por estar ya congelada.
    fast = next(f for f in found["families"] if f["name"] == "sma-fast")
    top = next(t for t in fast["trials"] if t["run_id"] == fast["best"])
    assert [c["code"] for c in top["checks"] if not c["passed"]] == ["once"]
    # Con su nombre y su id: el panel enseña el nombre en grande y el id en gris.
    assert top["frozen"] == {"id": orphan, "name": "sma-fast-5-20"}
    assert fast["status"] == {"code": "frozen", "text": "Frozen as sma-fast-5-20"}
    assert (root / "runs").resolve() == (store.main_worktree(store.REPO) / "runs").resolve()
    # Cada congelada lleva sus reglas de incubación, con la de huecos (Hu-2: 2 % de 182 días).
    for name in ("gn-l20-r20", "sma-fast-5-20"):
        rules = json.loads((root / freeze.FROZEN / f"{ids[name]}.json").read_text())["incubation"]
        assert rules["gaps"]["max_gap_minutes"] == 5241, name


def test_the_demo_refuses_a_checkout_or_a_directory_with_something(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="inside"):
        trials_demo.check_target(store.main_worktree(store.REPO) / "demo")
    with pytest.raises(SystemExit, match="inside"):
        trials_demo.check_target(store.REPO / "tmp" / "demo")
    (tmp_path / "x").touch()
    with pytest.raises(SystemExit, match="not empty"):
        trials_demo.check_target(tmp_path)


def test_the_snapshot_ignores_an_inherited_git_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other, demo = tmp_path / "other", tmp_path / "demo"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))  # lo que exporta git a un hook
    trials.append({"event": "x"}, demo / "trials")
    trials_demo.snapshot(demo, demo / "trials")
    monkeypatch.delenv("GIT_DIR")
    branch = ["git", "rev-parse", "-q", "--verify", "registro"]
    assert subprocess.run(branch, cwd=other, capture_output=True).returncode == 1
    assert subprocess.run(branch, cwd=demo, capture_output=True).returncode == 0
