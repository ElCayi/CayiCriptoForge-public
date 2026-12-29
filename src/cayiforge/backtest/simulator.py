"""Qué archivos son del simulador: los que mueven el resultado de un backtest.

Lo usan el registro de pruebas, para el hash del simulador con que se calculó cada resultado
(trials.py), y el panel, para avisar cuando los cambios sin commitear de un run lo tocaban
(panel/provenance.py).
"""

# Lo que mueve el resultado de un backtest: todo el paquete salvo lo que se sabe
# que no, para que un módulo nuevo empiece avisando en vez de pasar callado. Dentro quedan también
# los __init__.py y store.py, que decide qué se guarda del run. Fuera:
# - backtest/__main__.py (desde Cli-1): solo interpreta la línea de comandos; lo que mueve un
#   resultado va en un módulo del hash (el subcomando `run`, en sweep.run_one). Así un subcomando
#   nuevo no mueve el hash.
# - panel/: solo lee y enseña los runs.
# - backtest/report.py y backtest/metric_help.py: enseñan y describen lo calculado.
# - backtest/trials.py, judge.py y freeze.py: apuntan cada run en el registro de pruebas, lo
#   juzgan y congelan la elegida; selection.py, que también calcula el PSR de cada run, sí queda
#   dentro. Y timestamp.py y tsa_roots/, que sellan la congelada.
# - backtest/grid_pnl.py: reparte el resultado de un grid en Grid profit e Inventory PnL al leer
#   el run, con lo que ya guarda; el backtest no lo carga, así que vale para los runs antiguos.
# - backtest/hold_ref.py: la referencia de hold de un run, calculada al leerlo con lo que lee
#   del catálogo; el backtest no la carga.
# - backtest/gaps.py: cuenta los huecos de una incubación con la regla sellada en la congelada,
#   leyendo el catálogo y los registros de lo reconstruido y lo grabado; el backtest no lo carga
#   y no mueve ningún resultado. Dentro, cada commit suyo invalidaría las candidatas a `freeze`.
# - backtest/band.py: la banda de referencia de una congelada, sus ventanas relanzadas con el
#   runner (que sí está dentro) y apuntadas en su propia cadena; el backtest no lo carga, y su
#   código va en cada banda (`band_sha256`). Dentro, también invalidaría las candidatas.
# - backtest/verdict.py: el juez de la incubación, puro: compara las cifras de una incubación con
#   su banda según las reglas selladas; no simula nada, y su código va en cada evento.
# - backtest/incubate.py: el comando `incubate`, que relanza la congelada con el runner (que sí
#   está dentro), cuenta sus huecos y apunta lo que dice el juez en la cadena de la incubación;
#   el backtest no lo carga, y su código va en cada evento.
# - backtest/paper.py: el bot de papel, que relanza una config con el runner (que sí está dentro)
#   desde su lanzamiento hasta la última vela y guarda cada pasada aparte; el backtest no lo carga,
#   y su código va en cada pasada (`passes.jsonl`).
# - backtest/chain.py: lee la cadena de la incubación (sus nombres, su cotejo con las fotos del
#   registro, cómo va una banda) para `band`, `incubate`, `freeze` y el panel, sin importar
#   `trials` ni el runner; ningún backtest lo carga (test_provenance.py lo comprueba).
# - backtest/attempts.py: los intentos anteriores de una prueba (cada vez que se congeló y cómo
#   acabó su incubación), leídos del registro y de esa cadena para `freeze`, `incubate` y el
#   panel; puro como chain.py, y tampoco lo carga ningún backtest.
# - backtest/hl_rules.toml y hl_rules.py: las reglas oficiales de Hyperliquid con fecha y su
#   lector (Cayi, N-7 = a: una regla que cambia se apunta y la incubación sigue). El backtest sí
#   carga el lector (config.py pide a `hl_rules.current` la fila de cada run), pero lo que elige
#   va escrito valor a valor en la config del run y en su resultado (`rules`): un cambio en la
#   tabla o en el lector se ve por su valor, como uno en los datos, y Fam-1 = b lo juzga.
#   Dentro, una fila nueva pararía todas las incubaciones y dejaría sin congelar las candidatas.
# - backtest/simulator.py, este: solo dice qué archivos cuentan.
# - data/ingest.py, binance.py, witness.py, binance_state.py, corrections.py, republished.py,
#   discrepancies.py, zip_versions.py, resolve.py, report.py, hyperliquid.py y catalog.py:
#   descargan, comprueban y escriben el catálogo, o informan de ello; el resultado guarda la
#   huella de lo que leyó de él (`data_read_sha256`), así que un cambio en los datos ya se ve por
#   su valor (data/bars.py sí queda dentro: el runner lee las barras con él).
# - data/recorded.py, delta.py, extras.py, servers.py, ledger.py, quarantine.py y crosscheck.py:
#   traen, cuadran y apuntan lo que graban los servidores antes de que entre en el catálogo, igual
#   que ingest.py. Ni el backtest ni las estrategias los importan; dentro, cada commit del
#   grabador invalidaría las candidatas a `freeze`. Tampoco overlap.py, que compara lo que graban
#   dos servidores a la vez.
# - data/chd.py y reconstruct.py: rellenan los minutos que le faltan al 1m de Hyperliquid con los
#   trades de CryptoHFTData, y solo escriben el catálogo, como ingest.py.
# - liqmap/: la maqueta del mapa de liquidaciones (docs/liquidaciones.md), investigación aparte que
#   ni el backtest ni las estrategias importan.
# - indicators.py: los indicadores del panel en Python, para las alarmas. Ningún backtest ni
#   estrategia lo carga hoy; el día que una estrategia lo importe, entra en el hash.
# - alarms/: las alarmas y su repetición sobre las velas, que no son pruebas de trading (Al-x) y
#   que ningún backtest carga. Si un backtest o una estrategia llega a cargar indicators.py o
#   alarms/, test_alarms.py falla y dice que se quiten de aquí.
# Un test (test_provenance.py) avisa si entra en el hash un módulo que el backtest no carga.
# Y uv.lock: de él, solo `nombre==versión` y el origen de las dependencias de ejecución (pandas,
# numpy… no van en run.json), sin las del panel ni las de desarrollo (trials.runtime_lock):
# parchear starlette o subir ruff no cambia un backtest. El aviso del panel (provenance.py) sí
# mira el archivo entero.
# pyproject.toml no: cambia también por la config de ruff o pytest y daría avisos falsos; si cambia
# una dependencia, cambia uv.lock. Las configs (.toml) tampoco: el run guarda su config resuelta.
# Una ruta acabada en / abarca todo lo que hay debajo; una con ! delante saca lo que una anterior
# metía. Gana la última que coincide, como en .gitignore.
SIMULATOR = (
    "src/cayiforge/",
    "!src/cayiforge/panel/",
    "!src/cayiforge/backtest/__main__.py",
    "!src/cayiforge/backtest/report.py",
    "!src/cayiforge/backtest/metric_help.py",
    "!src/cayiforge/backtest/trials.py",
    "!src/cayiforge/backtest/judge.py",
    "!src/cayiforge/backtest/freeze.py",
    "!src/cayiforge/backtest/timestamp.py",
    "!src/cayiforge/backtest/tsa_roots/",
    "!src/cayiforge/backtest/simulator.py",
    "!src/cayiforge/backtest/grid_pnl.py",
    "!src/cayiforge/backtest/hold_ref.py",
    "!src/cayiforge/backtest/gaps.py",
    "!src/cayiforge/backtest/band.py",
    "!src/cayiforge/backtest/verdict.py",
    "!src/cayiforge/backtest/incubate.py",
    "!src/cayiforge/backtest/paper.py",
    "!src/cayiforge/backtest/chain.py",
    "!src/cayiforge/backtest/attempts.py",
    "!src/cayiforge/backtest/hl_rules.toml",
    "!src/cayiforge/backtest/hl_rules.py",
    "!src/cayiforge/data/ingest.py",
    "!src/cayiforge/data/binance.py",
    "!src/cayiforge/data/witness.py",
    "!src/cayiforge/data/binance_state.py",
    "!src/cayiforge/data/corrections.py",
    "!src/cayiforge/data/republished.py",
    "!src/cayiforge/data/discrepancies.py",
    "!src/cayiforge/data/zip_versions.py",
    "!src/cayiforge/data/report.py",
    "!src/cayiforge/data/resolve.py",
    "!src/cayiforge/data/hyperliquid.py",
    "!src/cayiforge/data/catalog.py",
    "!src/cayiforge/data/recorded.py",
    "!src/cayiforge/data/delta.py",
    "!src/cayiforge/data/extras.py",
    "!src/cayiforge/data/servers.py",
    "!src/cayiforge/data/ledger.py",
    "!src/cayiforge/data/quarantine.py",
    "!src/cayiforge/data/crosscheck.py",
    "!src/cayiforge/data/overlap.py",
    "!src/cayiforge/data/chd.py",
    "!src/cayiforge/data/reconstruct.py",
    "!src/cayiforge/liqmap/",
    "!src/cayiforge/indicators.py",
    "!src/cayiforge/alarms/",
    "uv.lock",
)


def is_simulator(path: str) -> bool:
    """Dice si el archivo `path` (relativo a la raíz del repo) es del simulador (SIMULATOR)."""
    inside = False
    for rule in SIMULATOR:
        prefix = rule.removeprefix("!")
        if path == prefix or (prefix.endswith("/") and path.startswith(prefix)):
            inside = not rule.startswith("!")
    return inside
