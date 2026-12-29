"""secretspec.toml: el contrato de secretos de este PC, en lista cerrada y nunca con los del bot."""

import subprocess
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BADGE = "CAYIFORGE_HEALTHCHECKS_BADGE"


def contract() -> dict[str, Any]:
    """Devuelve secretspec.toml, tal cual."""
    return tomllib.loads((ROOT / "secretspec.toml").read_text())


def test_the_contract_is_a_closed_list() -> None:
    # Añadir un secreto, un perfil o un campo obliga a pasar por aquí, y por la regla de custodia de
    # abajo. Fuera quedan `extends` (trae los secretos de otro toml), `default` en un secreto (un
    # valor en el repo), `providers` (el proveedor es de cada máquina) y la política de agentes.
    manifest = contract()
    assert set(manifest) == {"project", "profiles"}
    assert set(manifest["project"]) == {"name", "revision"}
    assert set(manifest["profiles"]) == {"default"}
    assert set(manifest["profiles"]["default"]) == {BADGE}
    assert set(manifest["profiles"]["default"][BADGE]) == {"description", "required"}


def test_the_badge_is_optional() -> None:
    # Sin él, quien envuelva el panel con `secretspec run` arranca igual.
    assert contract()["profiles"]["default"][BADGE]["required"] is False


def test_no_hyperliquid_secret_is_declared() -> None:
    # Custodia: las claves de Hyperliquid viven solo en el servidor del bot (docs/live.md), y
    # `secretspec check` invitaría a pegar aquí cualquier secreto declarado que falte. La lista
    # cerrada ya lo impide; esto dice por qué no se abre para ellas, se llamen como se llamen.
    names = [name for secrets in contract()["profiles"].values() for name in secrets]
    assert names
    assert not [name for name in names if name.upper().startswith("HYPERLIQUID_")]


def test_there_is_only_one_contract() -> None:
    # Otro secretspec.toml (uno para el bot en server/, p. ej.) escaparía a la lista cerrada. Se
    # mira lo que git no ignora, esté añadido o no: ni .venv ni web/node_modules.
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found = [name for name in listed.split("\0") if Path(name).name == "secretspec.toml"]
    assert found == ["secretspec.toml"]


def test_the_env_local_template_is_gone() -> None:
    # El contrato es secretspec.toml: con dos listas, una acabaría mintiendo. Tampoco con otro
    # nombre (`.env.example`); la del bot, server/bot.env.example, es de otra máquina.
    assert not sorted(path.name for path in ROOT.glob(".env*.example"))
