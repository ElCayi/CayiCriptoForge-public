"""Lo común a todos los tests."""

import os
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest

from cayiforge.backtest import timestamp, trials
from cayiforge.data import corrections
from cayiforge.panel import health


def offline(url: str, query: bytes) -> bytes:
    """Sustituye la petición de sellos a las TSA: los tests no salen a la red (la inyectan)."""
    raise OSError(f"no network in the tests ({url})")


BINANCE_HOSTS = (
    "https://data.binance.vision",
    "https://s3-ap-northeast-1.amazonaws.com",
    "https://fapi.binance.com",
)


def without_binance(urlopen: Callable[..., object]) -> Callable[..., object]:
    """Envuelve `urlopen` para que nada pida a Binance: falla el test que olvide inyectarlo."""

    def guarded(url: object, *args: object, **kwargs: object) -> object:
        if str(getattr(url, "full_url", url)).startswith(BINANCE_HOSTS):
            raise OSError(f"no network to Binance in the tests ({url})")
        return urlopen(url, *args, **kwargs)

    return guarded


def guard(m: pytest.MonkeyPatch, trials_dir: Path) -> None:
    """Pone con `m` todas las guardas de los tests; una nueva va aquí y llega a todos.

    - El registro de pruebas, desviado a `trials_dir`: los tests no cuentan como pruebas.
    - Git sin lo heredado: un GIT_DIR (un hook lo exporta) ni la config global y del sistema. Con
      GIT_DIR, el git de un test iría al repo de quien lo lanzó, aunque corra en un temporal (la
      rama `registro` de verdad, p. ej.); con la config global, sus hooks y su firma de commits.
    - Sin red para los sellos de tiempo, ni hacia Binance (data.binance.vision, su listado y su
      API): la ingesta de Binance se prueba con lo publicado inyectado.
    - Un disco con sitio de sobra para el suelo de la ingesta de Binance (`corrections.Limits`):
      el del PC puede tener menos de 10 GB libres, y el test no tiene que fallar por eso.
    - Sin el badge de Healthchecks.io del entorno: los tests no lo piden (lo inyectan).
    - Sin terminal para la pregunta a GitHub de la incubación (`timestamp.pushed`): aunque pytest
      se lance desde una (`-s`), ningún test llega a la red ni hace parpadear la llave; los que
      preguntan pasan su remoto de juguete.

    La usa el fixture de cada test y los de módulo que lanzan runs (test_panel_events), a los que
    no llega un fixture por test.
    """
    m.setenv(trials.ENV, str(trials_dir))
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        m.delenv(name)
    m.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    m.setenv("GIT_CONFIG_NOSYSTEM", "1")
    m.setattr(timestamp, "post_query", offline)
    m.setattr(urllib.request, "urlopen", without_binance(urllib.request.urlopen))
    m.setattr(corrections, "free_bytes", lambda _: 10**15)
    m.delenv(health.ENV, raising=False)
    m.setattr(timestamp, "at_terminal", lambda: False)


@pytest.fixture(autouse=True)
def guarded(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pone las guardas de `guard` en cada test.

    Cada test, con su registro en una carpeta propia: lo de al lado del registro (`alarm-runs/`
    de las alarmas, `runs/`) tampoco se comparte entre tests.
    """
    guard(monkeypatch, tmp_path_factory.mktemp("registry") / "trials")


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Avisa en una línea, antes del resumen, si se saltaron referencias por no haber catálogo.

    Sin ellos, un commit "mismo resultado" queda sin demostrar, y un skip entre cientos de tests
    no lo ve nadie (revisor, ronda 16, M-6).
    """
    skipped = [
        r for r in terminalreporter.stats.get("skipped", [])
        if r.nodeid.startswith("tests/test_reference_runs.py")
    ]  # fmt: skip
    if skipped:
        terminalreporter.write_line(
            f"REFERENCE RUNS SKIPPED ({len(skipped)}, no local catalog): "
            "a 'same result' commit is not proven here",
            yellow=True,
            bold=True,
        )
