"""Arranca el panel con la `main` de `python -m cayiforge.panel`, contra un Healthchecks.io falso.

    SMOKE_BADGE_STATE=<archivo> python scripts/smoke_panel.py [--root DIR] [--shelves-root DIR]
        [--trials DIR]

Solo para scripts/smoke.sh --trials-demo. El falso escucha en 127.0.0.1, en un puerto libre, y en
cada petición responde según el archivo SMOKE_BADGE_STATE: `up`, `down`, `zero` (una etiqueta sin
checks) o, con otra cosa, un 404. La URL de la variable es falsa pero con la forma de una de verdad,
así que pasa la misma validación (panel/health.py). El panel no guarda la respuesta (`ttl` 0), para
que smoke.mjs vea cada cambio al momento. Nada del paquete importa este archivo.
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cayiforge.panel import health
from cayiforge.panel.__main__ import main as panel_main

BADGES = {
    "up": {"status": "up", "total": 2, "grace": 0, "down": 0},
    "down": {"status": "down", "total": 2, "grace": 0, "down": 1},
    "zero": {"status": "up", "total": 0, "grace": 0, "down": 0},
}


def main() -> None:
    """Levanta el Healthchecks.io falso y sirve el panel contra él hasta que lo paren."""
    state = Path(os.environ["SMOKE_BADGE_STATE"])

    class Badge(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            badge = BADGES.get(state.read_text().strip())
            body = json.dumps(badge).encode() if badge else b""
            self.send_response(200 if badge else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Badge)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    os.environ[health.ENV] = f"{origin}/badge/smoke-fake-key/abcdefgh-2/smoke.json"
    panel_main(badge_origin=origin, badge_ttl=0)


if __name__ == "__main__":
    main()
