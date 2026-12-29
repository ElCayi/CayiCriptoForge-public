"""El vivo de las alarmas (`cayiforge.alarms.live`): un ciclo sobre lo que dejó curl en `seen/`.

Las velas son de juguete, escritas como respuestas crudas de `candleSnapshot` (gzip, como las
deja curl), y el reloj se inyecta. Ningún test toca la red, el registro ni `alarm-runs/`.
"""

import gzip
import hashlib
import importlib.metadata
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.alarms import config, live, replay
from cayiforge.alarms.alert import Alert
from cayiforge.alarms.bollinger import PercentB
from cayiforge.alarms.price import PriceLevel
from cayiforge.data.bars import INTERVALS, candles_to_bars
from cayiforge.data.hyperliquid import clean_candles

ROOT = Path(__file__).resolve().parents[1]
INSTRUMENT = "BTC-USD-PERP.HYPERLIQUID"
MIN = 60_000
# La apertura de la vela 0: 13:00 UTC, 14:00 en Madrid (en diciembre, UTC+1).
T0 = int(pd.Timestamp("2026-12-10 13:00", tz="UTC").timestamp() * 1000)
CALM, SPIKE = 99000.0, 100500.0  # una vela tranquila y una cuya mecha toca 100k
PRICE = 'path = "cayiforge.alarms.price:PriceLevel"\nparams = { level = 100000.0 }'
PERCENT_B = 'path = "cayiforge.alarms.bollinger:PercentB"\nparams = { length = 10, mult = 2.0 }'


# --- Velas de juguete, como las deja curl ---------------------------------------------------


def close_ms(k: int, step: int = MIN) -> int:
    """Devuelve el cierre (ms) de la vela `k`."""
    return T0 + (k + 1) * step


def fin(k: int, step: int = MIN) -> int:
    """Devuelve la hora (ms) de una petición hecha 5 s después del cierre de la vela `k`."""
    return close_ms(k, step) + 5_000


def row(
    k: int, high: float = CALM, close: float = CALM, low: float = CALM, bar: str = "1m"
) -> dict:
    """Construye la vela `k` como la da la API: textos, con `T` su último ms."""
    step = live.step_ms(INTERVALS[bar])
    t = T0 + k * step
    low = min(close, low)
    return {"t": t, "T": t + step - 1, "s": "BTC", "i": bar, "o": f"{close:.1f}",
            "c": f"{close:.1f}", "h": f"{max(high, close):.1f}", "l": f"{low:.1f}",
            "v": "1.5", "n": 3}  # fmt: skip


def rows(
    first: int, last: int, spikes: Iterable[int] = (), closes: Sequence[float] | None = None
) -> list[dict]:
    """Construye las velas de `first` a `last`, con mecha en `spikes` o, si se dan, esos cierres.

    Con `closes`, cada vela va de 40 por debajo a 40 por encima de su cierre.
    """
    if closes:
        return [row(k, closes[k] + 40, closes[k], closes[k] - 40) for k in range(first, last + 1)]
    spiked = set(spikes)
    return [row(k, SPIKE if k in spiked else CALM) for k in range(first, last + 1)]


def save(state: Path, end: int, candles: list[dict], bar: str = "1m") -> Path:
    """Guarda `candles` como la respuesta de una petición con `endTime` = `end` (ms), en su día."""
    when = pd.Timestamp(end, unit="ms", tz="UTC")
    path = state / "seen" / INSTRUMENT / bar / f"{when:%Y%m%d}" / f"{when:%Y%m%dT%H%M%SZ}.json.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(candles).encode()))
    return path


def snap(state: Path, last: int, first: int = 0, spikes: Iterable[int] = ()) -> int:
    """Guarda una respuesta pedida tras cerrar la vela `last`, con la abierta: una mecha a 100k.

    La abierta toca siempre el nivel: si el vivo no la descartara, sonaría.

    :returns: la hora de la petición (ms), que hace de reloj del ciclo.
    """
    save(state, fin(last), [*rows(first, last, spikes), row(last + 1, SPIKE)])
    return fin(last)


# --- Configs y lo que deja el ciclo ---------------------------------------------------------


def alarm(folder: Path, name: str, body: str = PRICE, bar: str = "1m", urgent: bool = True) -> str:
    """Escribe la config de una alarma en `folder` y devuelve su nombre de archivo."""
    text = (
        f'name = "{name}"\nurgent = {str(urgent).lower()}\n[data]\ninstrument = "{INSTRUMENT}"\n'
        f'bar = "{bar}"\n[alarm]\n{body}\n'
    )
    (folder / f"{name}.toml").write_text(text)
    return f"{name}.toml"


def live_toml(folder: Path, *entries: tuple[str, bool]) -> Path:
    """Escribe `live.toml` con las alarmas (archivo, once)."""
    text = "".join(
        f'[[alarm]]\nconfig = "{name}"\nonce = {str(once).lower()}\n' for name, once in entries
    )
    path = folder / "live.toml"
    path.write_text(text)
    return path


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Path, Path]:
    """Una carpeta de estado y un `live.toml` con `btc-100k` (urgente, 1m)."""
    state = tmp_path / "state"
    state.mkdir()
    return state, live_toml(tmp_path, (alarm(tmp_path, "btc-100k"), False))


def cycle(state: Path, toml: Path, now: int) -> live.Cycle:
    """Hace un ciclo con el reloj en `now`, sin manifiesto."""
    return live.run(state, toml, now=lambda: now, environ={})


def outbox(state: Path) -> dict[str, dict]:
    """Lee los sobres de la bandeja, por id."""
    folder = state / "outbox" / live.SOURCE
    return {p.stem: json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))}


def kind(state: Path, name: str) -> list[dict]:
    """Los sobres de la bandeja de la clase `name` (alert, summary o missed), por vela."""
    found = [e for e in outbox(state).values() if e["data"]["kind"] == name]
    return sorted(found, key=lambda e: e["data"].get("bar_close", 0))


def spec(toml: Path) -> config.AlarmSpec:
    """La primera alarma de `toml`."""
    return live.load_live(toml)[0].spec


def cursor(state: Path, toml: Path) -> int | None:
    """El cursor de la primera alarma de `toml`."""
    return live.read_int(live.cursor_path(state, spec(toml)))


class Killed(BaseException):
    """El proceso muere (un SIGKILL): ni el `try` de cada par lo para."""


def dies(*_: object) -> None:
    """Sustituye una escritura: el proceso muere justo antes."""
    raise Killed("killed")


def started(state: Path, toml: Path, last: int = 9) -> None:
    """Hace el primer ciclo (alarma nueva) tras cerrar la vela `last`, sin mechas."""
    cycle(state, toml, snap(state, last))
    assert cursor(state, toml) == close_ms(last)


# --- El ciclo normal ------------------------------------------------------------------------


def test_a_fresh_alert_is_urgent_and_moves_the_cursor(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    done = cycle(state, toml, snap(state, 10, spikes=[10]))
    (env,) = outbox(state).values()
    alert = env["data"]
    assert (done.sounding, done.recovered, done.written) == (1, 0, 1)
    assert env["v"] == 1 and env["source"] == "alarms" and env["urgent"] is True
    assert alert["kind"] == "alert" and alert["fresh"] is True and "muted" not in alert
    assert (alert["rule"], alert["bar_close"]) == ("touch_up", close_ms(10))
    assert alert["detected_at"] == fin(10)
    assert env["id"] == alert["id"] == Alert.from_json(json.dumps({
        k: v for k, v in alert.items() if k not in ("fresh",)
    }, sort_keys=True, separators=(",", ":"))).id  # fmt: skip
    # 13:11 UTC son las 14:11 en Madrid.
    assert env["text"] == f"BTC 1m touch_up 100,000 · high 100,500 · 14:11 Madrid · {env['id'][:8]}"
    assert cursor(state, toml) == close_ms(10)
    # La próxima petición: desde el cursor menos el calentamiento (2 velas) y 60 de solape.
    want = live.want_path(state, spec(toml)).read_text()
    assert want == f"{close_ms(10) - (2 + 60) * MIN}\n"


def test_the_envelope_is_one_canonical_json_line(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    cycle(state, toml, snap(state, 10, spikes=[10]))
    (path,) = (state / "outbox" / "alarms").glob("*.json")
    text = path.read_text()
    assert text == live.canonical(json.loads(text)) + "\n"
    assert not list((state / "live" / "tmp").iterdir())  # ningún temporal se queda


def test_the_open_candle_never_sounds(setup: tuple[Path, Path]) -> None:
    # Cada respuesta de `snap` trae la vela abierta con la mecha a 100k.
    state, toml = setup
    started(state, toml)
    for k in range(10, 14):
        cycle(state, toml, snap(state, k))
    assert outbox(state) == {}


def test_a_non_urgent_alarm_is_never_urgent(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(tmp_path, (alarm(tmp_path, "calm", urgent=False), False))
    started(state, toml)
    cycle(state, toml, snap(state, 10, spikes=[10]))
    (env,) = outbox(state).values()
    assert env["urgent"] is False and env["data"]["fresh"] is True


def test_a_late_quiet_alert_goes_to_the_summary(tmp_path: Path) -> None:
    # Lo que no es urgente solo suena (sin sonido, por sí solo) si es fresco.
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(tmp_path, (alarm(tmp_path, "calm", urgent=False), False))
    started(state, toml)
    save(state, fin(10), [*rows(0, 10, [10]), row(11)])
    cycle(state, toml, close_ms(10) + live.FRESH_MS + 1)  # el ciclo llega tarde
    (env,) = kind(state, "alert")
    assert env["data"]["fresh"] is False and env["data"]["muted"] == "recovered"
    assert env["urgent"] is False
    assert len(kind(state, "summary")) == 1


@pytest.mark.parametrize(("late", "rings"), [(0, True), (1, False)], ids=["6h", "6h+1ms"])
def test_an_urgent_alert_rings_up_to_six_hours_late(
    setup: tuple[Path, Path], late: int, rings: bool
) -> None:
    # Urg-1: un urgente suena con hasta URGENT_MAX_DELAY de retraso; justo en el borde, aún sí.
    state, toml = setup
    started(state, toml)
    save(state, fin(10), [*rows(0, 10, [10]), row(11)])
    done = cycle(state, toml, close_ms(10) + live.URGENT_MAX_DELAY + late)
    (env,) = kind(state, "alert")
    assert env["urgent"] is rings and env["data"]["fresh"] is False
    assert ("muted" not in env["data"]) is rings
    assert len(kind(state, "summary")) == (0 if rings else 1)
    assert (done.sounding, done.recovered) == ((1, 0) if rings else (0, 1))


def test_of_late_urgent_alerts_only_the_latest_of_each_alarm_rings(tmp_path: Path) -> None:
    # Urg-2: tres atrasados de una alarma suenan una vez (el último) y los otros van al
    # resumen; otra alarma suena por su cuenta.
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(
        tmp_path,
        (alarm(tmp_path, "btc-100k"), False),
        (alarm(tmp_path, "twin", PRICE.replace("100000.0", "100001.0")), False),
    )
    started(state, toml)
    save(state, fin(14), [*rows(0, 14, [10, 12, 14]), row(15)])
    done = cycle(state, toml, close_ms(14) + live.FRESH_MS + 1)
    alerts = kind(state, "alert")
    for name in ("btc-100k", "twin"):
        own = [a for a in alerts if a["data"]["alarm"] == name]
        assert [a["data"]["bar_close"] for a in own] == [close_ms(10), close_ms(12), close_ms(14)]
        assert [a["urgent"] for a in own] == [False, False, True]
        assert [a["data"].get("muted") for a in own] == ["recovered", "recovered", None]
    (summary,) = kind(state, "summary")
    assert len(summary["data"]["alerts"]) == 4
    assert (done.sounding, done.recovered) == (2, 4)


def test_a_fresh_alert_rings_alone_over_late_ones_of_its_alarm(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    cycle(state, toml, snap(state, 20, spikes=[10, 12, 20]))  # la 20, fresca; las otras, no
    alerts = kind(state, "alert")
    assert [a["urgent"] for a in alerts] == [False, False, True]
    assert [a["data"]["fresh"] for a in alerts] == [False, False, True]


def test_a_late_urgent_that_rings_spends_once(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(tmp_path, (alarm(tmp_path, "btc-100k"), True))
    started(state, toml)
    save(state, fin(12), [*rows(0, 12, [10, 12]), row(13)])
    cycle(state, toml, close_ms(12) + live.FRESH_MS + 1)
    alerts = kind(state, "alert")
    assert [a["urgent"] for a in alerts] == [False, True]
    marker = live.once_path(state, spec(toml)).read_text()
    assert marker.startswith(f"{close_ms(12)} {alerts[1]['id']} ")


def test_envelopes_carry_when_it_happened_and_their_group(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    now = snap(state, 40, first=20, spikes=[25, 40])
    cycle(state, toml, now)
    alerts = kind(state, "alert")
    assert [(a["ts"], a["group"]) for a in alerts] == [
        (close_ms(25), spec(toml).alarm_sha256),
        (close_ms(40), spec(toml).alarm_sha256),
    ]
    for other in (*kind(state, "summary"), *kind(state, "missed")):
        assert other["ts"] == now and "group" not in other


def test_the_notifier_uses_the_same_urgent_max_delay() -> None:
    # Una sola constante en dos lenguajes: el vivo decide qué suena y el repartidor lo vuelve a
    # mirar al entregar. Si una cambia, la otra también.
    source = Path(__file__).resolve().parents[1] / "server/cayi-notify/src/notifier.rs"
    (expr,) = re.findall(r"pub const URGENT_MAX_DELAY: u64 = ([0-9_ *]+);", source.read_text())
    assert math.prod(int(n.replace("_", "")) for n in expr.split("*")) == live.URGENT_MAX_DELAY


# --- Caídas, repeticiones y correcciones ----------------------------------------------------


def test_down_and_back_recovers_silently_with_a_summary_and_the_missed_bars(
    setup: tuple[Path, Path],
) -> None:
    # Cursor en la vela 9; vuelve tras la 40 y solo hay velas desde la 20: faltan de la 10 a la 19.
    state, toml = setup
    started(state, toml)
    done = cycle(state, toml, snap(state, 40, first=20, spikes=[25, 30, 40]))
    alerts = kind(state, "alert")
    assert [a["data"]["bar_close"] for a in alerts] == [close_ms(25), close_ms(30), close_ms(40)]
    assert [a["data"].get("muted") for a in alerts] == ["recovered", "recovered", None]
    assert [a["urgent"] for a in alerts] == [False, False, True]
    (summary,) = kind(state, "summary")
    assert summary["urgent"] is False and summary["data"]["fresh"] is False
    assert summary["data"]["alerts"] == [alerts[1]["id"], alerts[0]["id"]]  # lo más nuevo, antes
    lines = summary["text"].split("\n")
    assert lines[0] == "Recovered 2 alerts while down (no sound):"
    assert lines[1:] == [alerts[1]["text"], alerts[0]["text"]]
    assert "14:26 Madrid" in lines[2]
    (gap,) = kind(state, "missed")
    assert gap["urgent"] is False
    assert gap["data"] == {"kind": "missed", "fresh": False, "instrument": INSTRUMENT,
                           "bar": "1m", "alarms": [spec(toml).alarm_sha256], "missing": 10,
                           "first": close_ms(10), "last": close_ms(19),
                           "holes": [[close_ms(10), close_ms(19)]]}  # fmt: skip
    assert gap["text"] == "Missed 10 1m bars, 14:11-14:20 Madrid"
    assert (done.sounding, done.recovered, done.missed_bars, done.written) == (1, 2, 10, 5)
    assert cursor(state, toml) == close_ms(40)


def test_the_same_cycle_twice_leaves_nothing_new(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    now = snap(state, 40, first=20, spikes=[25, 30, 40])
    cycle(state, toml, now)
    before = outbox(state)
    again = cycle(state, toml, now)
    assert again.written == 0 and outbox(state) == before


def test_dying_between_the_envelopes_and_the_cursor_repeats_without_duplicates(
    setup: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, toml = setup
    started(state, toml)
    now = snap(state, 40, first=20, spikes=[25, 30, 40])
    with monkeypatch.context() as m:
        m.setattr(live, "write_replace", dies)
        with pytest.raises(Killed):
            cycle(state, toml, now)
    first = outbox(state)
    assert len(first) == 5 and cursor(state, toml) == close_ms(9)
    # El ciclo siguiente, un minuto después, repite lo mismo: los mismos ids, nada duplicado.
    again = cycle(state, toml, now + MIN)
    assert again.written == 0
    assert outbox(state) == first
    assert cursor(state, toml) == close_ms(40)


def test_a_candle_corrected_in_a_later_response_wins(setup: tuple[Path, Path]) -> None:
    # La vela 10 llegó tranquila en la respuesta de las 13:11; la de las 13:12 la corrige con la
    # mecha a 100k (y trae solo de la 10 en adelante: la anterior se sigue leyendo).
    state, toml = setup
    started(state, toml)
    save(state, fin(10), [*rows(0, 10), row(11)])
    save(state, fin(11), [*rows(10, 11, [10]), row(12)])
    cycle(state, toml, fin(11))
    (env,) = kind(state, "alert")
    assert env["data"]["bar_close"] == close_ms(10) and env["data"]["fresh"] is True


def test_an_older_response_does_not_undo_a_correction(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    save(state, fin(10), [*rows(5, 10, [10]), row(11)])
    save(state, fin(11), [*rows(8, 11), row(12)])  # la corrección: la 10, tranquila
    cycle(state, toml, fin(11))
    assert outbox(state) == {}


# --- Alarmas nuevas y "una vez" --------------------------------------------------------------


def test_a_new_alarm_starts_at_the_last_closed_bar(setup: tuple[Path, Path]) -> None:
    # Historia con mechas: nada viejo suena. La última vela, fresca, sí se evalúa.
    state, toml = setup
    cycle(state, toml, snap(state, 30, spikes=[5, 12, 20, 30]))
    (env,) = outbox(state).values()
    assert env["data"]["bar_close"] == close_ms(30) and env["data"]["fresh"] is True
    assert cursor(state, toml) == close_ms(30)


def test_a_new_alarm_late_evaluates_nothing(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    save(state, fin(30), [*rows(0, 30, [5, 30]), row(31)])
    cycle(state, toml, close_ms(30) + live.FRESH_MS + 1)
    assert outbox(state) == {}
    assert cursor(state, toml) == close_ms(30)


def test_a_changed_config_starts_again(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    (toml.parent / "btc-100k.toml").write_text(
        (toml.parent / "btc-100k.toml").read_text().replace("100000.0", "100400.0")
    )
    cycle(state, toml, snap(state, 30, spikes=[20]))
    assert outbox(state) == {}  # la vela 20 queda antes de su comienzo
    assert cursor(state, toml) == close_ms(30)


def test_without_any_bars_nothing_moves(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    done = cycle(state, toml, fin(10))
    assert done.written == 0 and cursor(state, toml) is None
    # Sin cursor, se pide la ventana entera que cabe en la API.
    want = int(live.want_path(state, spec(toml)).read_text())
    assert want == (fin(10) // MIN - 4999) * MIN


def test_once_sounds_once_until_rearmed(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(tmp_path, (alarm(tmp_path, "btc-100k"), True))
    started(state, toml)
    cycle(state, toml, snap(state, 10, spikes=[10]))
    marker = live.once_path(state, spec(toml))
    (first,) = kind(state, "alert")
    assert "muted" not in first["data"] and first["urgent"] is True
    assert marker.read_text() == f"{close_ms(10)} {first['id']} btc-100k\n"  # con el nombre
    done = cycle(state, toml, snap(state, 12, spikes=[10, 12]))
    second = kind(state, "alert")[1]
    assert second["data"]["muted"] == "once" and second["urgent"] is False
    assert done.muted_once == 1 and kind(state, "summary") == []
    assert live.rearm(state, spec(toml)) is True and not marker.exists()
    assert live.rearm(state, spec(toml)) is False
    cycle(state, toml, snap(state, 14, spikes=[10, 12, 14]))
    third = kind(state, "alert")[2]
    assert "muted" not in third["data"] and marker.exists()


def test_once_survives_dying_after_its_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Muere tras dejar el sobre y la marca, antes del cursor: al repetir, el aviso no se pierde
    # ni cambia (el que apagó la alarma no se silencia a sí mismo).
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(tmp_path, (alarm(tmp_path, "btc-100k"), True))
    started(state, toml)
    now = snap(state, 16, spikes=[10, 16])  # la 10, de hace 6 min: recuperada
    with monkeypatch.context() as m:
        m.setattr(live, "write_replace", dies)
        with pytest.raises(Killed):
            cycle(state, toml, now)
    first = outbox(state)
    assert cycle(state, toml, now).written == 0
    assert outbox(state) == first
    assert [a["data"].get("muted") for a in kind(state, "alert")] == ["recovered", None]


# --- Los candados del arranque --------------------------------------------------------------


def test_a_manifest_that_does_not_match_refuses(setup: tuple[Path, Path], tmp_path: Path) -> None:
    state, toml = setup
    manifest = full_manifest(tmp_path / "manifest.txt", "numpy==0.0.1", "no-such-pkg==1.0")
    with pytest.raises(RuntimeError) as exc:
        live.run(state, toml, manifest, now=lambda: fin(10), environ={})
    message = str(exc.value)
    assert "numpy (" in message and "the manifest says 0.0.1" in message
    assert "no-such-pkg (not installed" in message and "pandas" not in message
    assert not (state / "live" / "cursor").exists()
    live.run(state, toml, full_manifest(manifest), now=lambda: fin(10), environ={})
    manifest.write_text("pandas>=1\n")
    with pytest.raises(RuntimeError, match="not a 'name==version' line"):
        live.check_manifest(manifest)


def test_a_manifest_refuses_what_it_does_not_name(tmp_path: Path) -> None:
    # Un paquete que alguien añadió después al venv del servidor no pasa.
    manifest = full_manifest(tmp_path / "manifest.txt", "-pandas")
    with pytest.raises(RuntimeError, match="installed but not in the manifest: pandas"):
        live.check_manifest(manifest)
    # Los nombres se comparan como en PyPI: Typing_Extensions es typing-extensions.
    version = importlib.metadata.version("typing-extensions")
    full_manifest(manifest, f"Typing.Extensions=={version}")
    live.check_manifest(manifest)


def test_credentials_in_reach_refuse(
    setup: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, toml = setup
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    environ = {"CREDENTIALS_DIRECTORY": str(credentials)}
    live.run(state, toml, now=lambda: fin(10), environ=environ)  # vacía, vale
    (credentials / "telegram-token").write_text("not a real token")
    with pytest.raises(RuntimeError, match="credentials"):
        live.run(state, toml, now=lambda: fin(10), environ=environ)
    # Aunque el Lab llegara a admitir esa credencial, el vivo no.
    monkeypatch.setattr(replay, "ALLOWED_CREDENTIALS", frozenset({"telegram-token"}))
    with pytest.raises(RuntimeError, match="dispatcher"):
        live.refuse_credentials(environ)
    with pytest.raises(RuntimeError, match="HYPERLIQUID_PK"):
        live.refuse_credentials({"HYPERLIQUID_PK": "x"})


def test_two_cycles_at_once_refuse(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    with live.locked(state), pytest.raises(RuntimeError, match="another live cycle"):
        cycle(state, toml, fin(10))


def test_live_toml_refuses_what_it_does_not_know(tmp_path: Path) -> None:
    name = alarm(tmp_path, "btc-100k")
    bad = {
        f'[[alarm]]\nconfig = "{name}"\nurgent = true\n': "unknown alarm keys: urgent",
        f'[[alarm]]\nconfig = "{name}"\nonce = "yes"\n': "once must be true or false",
        f'[[alarm]]\nconfig = "{name}"\n[[alarm]]\nconfig = "{name}"\n': "same name",
        "[[alarm]]\nonce = true\n": "needs config",
        "alarms = []\n": "unknown keys: alarms",
    }
    for text, error in bad.items():
        (tmp_path / "live.toml").write_text(text)
        with pytest.raises(ValueError, match=error):
            live.load_live(tmp_path / "live.toml")
    copy = alarm(tmp_path, "copy")  # el mismo alarm_sha256 con otro nombre: mismo cursor
    with pytest.raises(ValueError, match="same alarm_sha256"):
        live.load_live(live_toml(tmp_path, (name, False), (copy, False)))
    binance = alarm(tmp_path, "binance")
    (tmp_path / "binance.toml").write_text(
        (tmp_path / "binance.toml").read_text().replace(INSTRUMENT, "BTCUSDT-PERP.BINANCE")
    )
    with pytest.raises(ValueError, match="only read BTC-USD-PERP.HYPERLIQUID"):
        live.load_live(live_toml(tmp_path, (binance, False)))


def test_the_example_live_toml_has_nothing_active_and_its_alarms_load(tmp_path: Path) -> None:
    example = ROOT / "configs/alarms/live.toml"
    assert live.load_live(example) == []  # no hay vivo todavía
    for path in (ROOT / "configs/alarms").glob("*.toml"):
        shutil.copy(path, tmp_path)
    uncommented = [
        line.removeprefix("# ")
        if line.startswith(("# [[alarm]]", "# config = ", "# once = "))
        else line
        for line in example.read_text().splitlines()
    ]
    (tmp_path / "live.toml").write_text("\n".join(uncommented) + "\n")
    loaded = live.load_live(tmp_path / "live.toml")
    assert sorted(a.spec.name for a in loaded) == [
        "btc-100k", "btc-46500", "btc-failed-break", "btc-percent-b"
    ]  # fmt: skip
    assert [a.once for a in loaded if a.spec.name == "btc-100k"] == [True]


def test_live_is_outside_the_engine() -> None:
    # Retocar cómo se entrega un aviso no cambia el `engine_sha256` ni, con él, los ids.
    assert "cayiforge/alarms/live.py" not in config.ENGINE
    assert config.engine_sha256() == config.loaded_engine_sha256()


# --- Lo que lee de `seen/` ------------------------------------------------------------------


def test_bad_or_future_files_are_skipped_and_said(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    folder = state / "seen" / INSTRUMENT / "1m"
    save(state, fin(10), [*rows(0, 10, [10]), row(11)])
    save(state, fin(11), [{"error": "rate limited"}])  # no es una respuesta de velas
    save(state, fin(200), [*rows(0, 200), row(201)])  # en el futuro del reloj
    (folder / "notes.txt").write_text("ignored: not a response name")
    done = cycle(state, toml, fin(11))
    assert len(done.skipped) == 2
    assert any("not a possible BTC 1m candle" in s for s in done.skipped)
    assert any("ends after now" in s for s in done.skipped)
    (env,) = kind(state, "alert")
    assert env["data"]["bar_close"] == close_ms(10)


def test_a_long_outage_gives_one_missed_with_both_dates(setup: tuple[Path, Path]) -> None:
    # El vivo estuvo parado un mes con la alarma activa: un solo "missed", sin leer todo `seen/`.
    state, toml = setup
    started(state, toml)
    month = 30 * 24 * 60
    live.cursor_path(state, spec(toml)).write_text(f"{close_ms(-month)}\n")
    cycle(state, toml, snap(state, 40))
    (gap,) = kind(state, "missed")
    assert gap["data"]["missing"] == month - 1  # del cursor a la vela 0, sin las dos puntas
    assert gap["data"]["first"] == close_ms(-month + 1) and gap["data"]["last"] == close_ms(-1)
    assert gap["text"] == "Missed 43,199 1m bars, Nov 10 14:02-Dec 10 14:00 Madrid"
    want = int(live.want_path(state, spec(toml)).read_text())
    assert want == close_ms(40) - 62 * MIN


def test_a_second_response_before_the_window_is_read_like_any_other(
    setup: tuple[Path, Path],
) -> None:
    # Tras una caída larga, fetch.sh pide una segunda respuesta que acaba donde empieza la ventana
    # (diseño §2). El vivo la lee como cualquier otra de `seen/`: lo que trae ya no falta, y lo
    # que sigue faltando sale en el "missed".
    state, toml = setup
    started(state, toml)
    month = 30 * 24 * 60
    live.cursor_path(state, spec(toml)).write_text(f"{close_ms(-month)}\n")
    save(state, T0, [*rows(-300, -1), row(0)])  # <fin> en la apertura de la 0
    cycle(state, toml, snap(state, 40))
    (gap,) = kind(state, "missed")
    assert gap["data"]["missing"] == month - 1 - 300
    assert gap["data"]["first"] == close_ms(-month + 1) and gap["data"]["last"] == close_ms(-301)


def test_missed_counts_holes_anywhere_after_the_cursor() -> None:
    candles = {T0 + k * MIN: {} for k in (0, 1, 4, 5, 9)}  # aperturas de las velas 0, 1, 4, 5, 9
    gap = live.missed(candles, close_ms(-1), close_ms(9), MIN)
    assert gap == live.Missed(5, ((close_ms(2), close_ms(3)), (close_ms(6), close_ms(8))))
    assert gap is not None and (gap.first, gap.last) == (close_ms(2), close_ms(8))
    assert live.missed(candles, close_ms(-1), close_ms(1), MIN) is None


def test_the_want_is_never_before_two_api_windows(setup: tuple[Path, Path]) -> None:
    # Tras una caída larga, fetch.sh pide una segunda respuesta que acaba donde empieza la ventana.
    state, toml = setup
    path = live.cursor_path(state, spec(toml))
    path.parent.mkdir(parents=True)
    path.write_text(f"{close_ms(-20_000)}\n")
    assert live.want_start(state, [spec(toml)], fin(10)) == (fin(10) // MIN - 9999) * MIN
    path.write_text(f"{close_ms(-6_000)}\n")  # entre las dos: desde el cursor
    assert live.want_start(state, [spec(toml)], fin(10)) == close_ms(-6_000) - 62 * MIN


def test_the_precisions_are_the_catalog_ones() -> None:
    catalog = ROOT / "data" / "catalog"
    if not (catalog / "data").is_dir():
        pytest.skip("no catalog here")
    for instrument_id, precisions in live.PRECISIONS.items():
        (found,) = ParquetDataCatalog(str(catalog)).instruments(instrument_ids=[instrument_id])
        assert (found.price_precision, found.size_precision) == precisions


# --- Paridad con el Lab ---------------------------------------------------------------------


def walk(n: int, seed: int) -> list[float]:
    """Cierres al azar (con semilla) alrededor de 100k, que lo cruzan a menudo."""
    rng = random.Random(seed)
    price, out = 99800.0, []
    for _ in range(n):
        price = min(max(price + rng.choice([-150.0, -50.0, 50.0, 150.0]), 99000.0), 101000.0)
        out.append(price)
    return out


def lab_bars(candles: list[dict]) -> list[Bar]:
    """Las velas que vería el Lab: las mismas, en barras fechadas al cierre."""
    interval = INTERVALS["1m"]
    frame = clean_candles(candles, interval, pd.Timestamp(10**13, unit="ms", tz="UTC"))
    return candles_to_bars(frame, live.instrument(INSTRUMENT), interval)


def test_the_live_ids_are_the_replay_ids(tmp_path: Path) -> None:
    # Un ciclo por minuto, de la vela 30 a la 89, con una caída de la 50 a la 64; curl pide
    # desde lo que dice `want/`. Los ids del vivo son los de `replay()` desde la vela 30.
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(
        tmp_path,
        (alarm(tmp_path, "touch"), False),
        (alarm(tmp_path, "pb", PERCENT_B), False),
        (alarm(tmp_path, "fb", PRICE.replace("}", ', mode = "failed_break", within = 3 }')), False),
    )
    every = rows(0, 89, closes=walk(90, seed=12))  # seis reglas desde la 30, y en la caída
    for k in [*range(30, 50), *range(65, 90)]:
        want = live.want_path(state, spec(toml))
        start = int(want.read_text()) if want.exists() else T0
        response = [c for c in every[: k + 1] if c["t"] >= start]
        save(state, fin(k), [*response, row(k + 1, SPIKE)])
        cycle(state, toml, fin(k))
    specs = [a.spec for a in live.load_live(toml)]
    lab = [a for a in replay.replay(specs, lab_bars(every)) if a.bar_close >= close_ms(30)]
    assert {a.rule for a in lab} == {
        "touch_up", "touch_down", "failed_break_up", "failed_break_down", "above_upper",
        "below_lower",
    }  # fmt: skip
    alerts = kind(state, "alert")
    assert {e["id"] for e in alerts} == {a.id for a in lab}
    assert any(e["data"].get("muted") == "recovered" for e in alerts)  # los de la caída
    assert kind(state, "missed") == []


# --- Los textos -----------------------------------------------------------------------------


def toy_alert(rule: str, values: Mapping[str, float | None], close: float = 46512.0) -> Alert:
    """Un aviso de juguete de `rule` en la vela que cierra a las 14:15 de Madrid."""
    return Alert(
        alarm="toy", alarm_sha256="a" * 64, engine_sha256="b" * 64, rule=rule,
        instrument=INSTRUMENT, bar="15m", bar_close=T0 + 15 * MIN, close=close, values=values,
    )  # fmt: skip


EXAMPLES = {
    "touch_up": ({"level": 46500.0, "prev_close": 46480.0, "high": 46512.0},
                 "46,500 · high 46,512"),
    "touch_down": ({"level": 46500.0, "prev_close": 46520.0, "low": 46488.5},
                   "46,500 · low 46,488.5"),
    "close_up": ({"level": 46500.0, "prev_close": 46480.0, "close": 46512.0},
                 "46,500 · close 46,512"),
    "close_down": ({"level": 46500.0, "prev_close": 46520.0, "close": 46512.0},
                   "46,500 · close 46,512"),
    "failed_break_up": ({"level": 100000.0, "extreme": 100240.0, "bars": 2.0},
                        "100,000 · high 100,240 · back after 2 bars"),
    "failed_break_down": ({"level": 100000.0, "extreme": 99760.0, "bars": 0.0},
                          "100,000 · low 99,760 · same bar"),
    "close_above": ({"level": 46500.0}, "46,500 · close 46,512"),
    "close_below": ({"level": 46500.0}, "46,500 · close 46,512"),
    "above_upper": ({"pct_b": 1.0834, "upper": 46400.0, "lower": 45100.0},
                    "46,400 · close 46,512 · %B 1.08"),
    "below_lower": ({"pct_b": -0.1234, "upper": 47900.0, "lower": 46600.0},
                    "46,600 · close 46,512 · %B -0.12"),
}  # fmt: skip


def test_every_rule_has_its_own_text() -> None:
    assert set(EXAMPLES) == {*PriceLevel.RULES, *PercentB.RULES}
    for rule, (values, detail) in EXAMPLES.items():
        alert = toy_alert(rule, values)
        assert live.rule_detail(alert) == detail
        text = live.alert_text(alert, T0)
        assert text == f"BTC 15m {rule} {detail} · 14:15 Madrid · {alert.id[:8]}"


# Una dirección de wallet: `0x` y 40 hex sin otro pegado detrás, como la busca el repartidor.
ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{40}(?![0-9a-fA-F])")


def test_nothing_the_live_writes_looks_like_a_wallet_address() -> None:
    # Priv-1: la dirección con la que opera el bot nunca sale de su máquina. El repartidor no deja
    # salir un sobre que la lleve; el vivo, además, no la escribe nunca: sus textos y sus datos
    # son reglas, precios, horas y ids (sha256 sin `0x`).
    sha = hashlib.sha256(b"an alarm").hexdigest()
    alerts = [
        toy_alert(rule, values).replace(alarm_sha256=sha, engine_sha256=sha[::-1])
        for rule, (values, _) in EXAMPLES.items()
    ]
    envelopes = [
        live.envelope(a.id, True, live.alert_text(a, T0), {**a.to_dict(), "kind": "alert"},
                      a.bar_close, group=a.alarm_sha256)
        for a in alerts
    ]  # fmt: skip
    envelopes.append(live.summary_envelope(alerts, T0))
    gap = live.Missed(312, ((T0, T0 + 311 * MIN),))
    texts = [live.missed_text(gap, "1m", T0)]
    for env in envelopes:
        assert env["text"] and not ADDRESS.search(json.dumps(env)), env["text"]
    assert not any(ADDRESS.search(t) for t in texts)
    # Y la búsqueda sí la vería.
    assert ADDRESS.search(f"x 0x{sha[:40]} y") and not ADDRESS.search(f"0x{sha}")


# Lo que un texto en "sin cifras" no lleva (docs/live.md, Priv-1): dinero, una cantidad de BTC, una
# hora con minutos o algo con forma de dirección.
NOT_FOR_PUB = {
    "money": re.compile(r"USD|EUR|[$€₿]", re.IGNORECASE),
    "an amount of BTC": re.compile(r"\d\s*(?:BTC|sats?)\b", re.IGNORECASE),
    "minutes": re.compile(r"\d:\d\d"),
    "an address": ADDRESS,
}


def unfit_for_pub(text: str) -> list[str]:
    """Dice qué lleva `text` de lo que no puede salir por correo."""
    return [what for what, pattern in NOT_FOR_PUB.items() if pattern.search(text)]


def test_the_text_for_a_mail_has_market_prices_and_no_minutes() -> None:
    for rule, (values, detail) in EXAMPLES.items():
        alert = toy_alert(rule, values)
        text = live.alert_text_pub(alert)
        assert text == f"BTC 15m {rule} {detail} · Dec 10, 14h Madrid (15m bar) · {alert.id[:8]}"
        assert unfit_for_pub(text) == []
    # Un tramo: dentro de una hora, de un día y entre días.
    for minutes, said in ((9, "14h"), (311, "14h-19h"), (2880, "14h-Dec 12, 14h")):
        gap = live.Missed(312, ((T0, T0 + minutes * MIN),))
        text = live.missed_text_pub(gap, "1m")
        assert text == f"Missed 312 1m bars, Dec 10, {said} Madrid"
        assert unfit_for_pub(text) == []
    # Y la búsqueda sí ve lo que no debe salir (el texto de Telegram lleva los minutos).
    sha = hashlib.sha256(b"an alarm").hexdigest()
    bad = ("+12.5 USDC", "$300", "size 0.013 BTC", "14:15 Madrid", f"0x{sha[:40]}")
    assert all(len(unfit_for_pub(text)) == 1 for text in bad)


def test_every_kind_of_envelope_carries_its_text_for_a_mail(setup: tuple[Path, Path]) -> None:
    # El correo sale solo de `text_pub`: sin él, el repartidor no lo manda.
    state, toml = setup
    started(state, toml)
    cycle(state, toml, snap(state, 40, first=20, spikes=[25, 30, 40]))
    assert {e["data"]["kind"] for e in outbox(state).values()} == {"alert", "summary", "missed"}
    for env in outbox(state).values():
        assert unfit_for_pub(env["text_pub"]) == [], env["text_pub"]
    alerts = kind(state, "alert")
    short = alerts[0]["id"][:8]
    assert alerts[0]["text_pub"] == (
        f"BTC 1m touch_up 100,000 · high 100,500 · Dec 10, 14h Madrid (1m bar) · {short}"
    )
    (summary,) = kind(state, "summary")
    head = "Recovered 2 alerts while down (no sound):"
    assert summary["text_pub"].split("\n") == [
        head, alerts[1]["text_pub"], alerts[0]["text_pub"]
    ]  # fmt: skip
    (gap,) = kind(state, "missed")
    assert gap["text_pub"] == "Missed 10 1m bars, Dec 10, 14h Madrid"


def test_another_day_says_the_date() -> None:
    alert = toy_alert("touch_up", EXAMPLES["touch_up"][0])
    assert "· Dec 10 14:15 Madrid ·" in live.alert_text(alert, T0 + 24 * 60 * MIN)


def test_the_summary_fits_in_a_telegram_message() -> None:
    texts = [
        f"BTC 1m touch_up 100,000 · high 100,500 · 14:{k:02} Madrid · {k:08}" for k in range(500)
    ]
    text = live.summary_text(texts)
    assert len(text) <= live.MAX_TEXT
    lines = text.split("\n")
    assert lines[0] == "Recovered 500 alerts while down (no sound):"
    shown = len(lines) - 2
    assert lines[-1] == f"… and {500 - shown} older" and lines[1:-1] == texts[:shown]
    assert live.summary_text(texts[:1]) == f"Recovered 1 alert while down (no sound):\n{texts[0]}"


# --- La poda y la línea de órdenes ----------------------------------------------------------


def full_manifest(path: Path, *changes: str) -> Path:
    """Escribe en `path` el manifiesto de lo instalado aquí, con las líneas `changes` al final.

    Una línea de `changes` con un nombre ya presente lo sustituye; `-nombre` lo quita.
    """
    found = importlib.metadata.distributions()
    lines = {live.normalized(d.name): f"{d.name}=={d.version}" for d in found}
    for change in changes:
        if change.startswith("-"):
            del lines[live.normalized(change[1:])]
        else:
            lines[live.normalized(change.split("==")[0])] = change
    path.write_text("# del uv.lock\n\n" + "\n".join(lines.values()) + "\n")
    return path


def test_prune_removes_what_is_older_than_ninety_days(setup: tuple[Path, Path]) -> None:
    state, _ = setup
    now = fin(200)
    old_seen = save(state, now - 91 * 86_400_000, [row(0)])
    new_seen = save(state, now - 89 * 86_400_000, [row(0)])
    old_env, new_env = state / "outbox/alarms/91.json", state / "outbox/alarms/89.json"
    # La bandeja de otro productor y el estado del repartidor no son suyos: no los toca.
    other = state / "outbox/incubation/91.json"
    for path, age in ((old_env, 91), (new_env, 89), (other, 91)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
        stamp = (now - age * 86_400_000) / 1000
        os.utime(path, (stamp, stamp))
    marks = state / "state/alarms"
    marks.mkdir(parents=True)
    for name in ("91.sent", "91.acked", "89.sent"):
        (marks / name).write_text("")
        os.utime(marks / name, (0, 0))
    stale_tmp = state / "live" / "tmp" / "x.123.tmp"
    stale_tmp.parent.mkdir(parents=True)
    stale_tmp.write_text("")
    two_days_ago = (now - 2 * 86_400_000) / 1000
    os.utime(stale_tmp, (two_days_ago, two_days_ago))
    kept = [state / "live" / k for k in ("cursor/a", "once/a", "want/x", "since/a", "engines/a")]
    for keep in kept:
        keep.parent.mkdir(exist_ok=True)
        keep.write_text("1\n")
        os.utime(keep, (0, 0))
    assert live.prune(state, now) == 3
    assert not old_seen.exists() and new_seen.exists() and not stale_tmp.exists()
    assert not old_seen.parent.exists()  # la carpeta de su día, vacía, también
    assert new_env.exists() and not old_env.exists() and other.exists()
    assert sorted(p.name for p in marks.iterdir()) == ["89.sent", "91.acked", "91.sent"]
    assert all(keep.exists() for keep in kept)


def test_the_cli_runs_one_cycle(setup: tuple[Path, Path], tmp_path: Path) -> None:
    # Con el reloj de verdad: velas de hace días, así que la alarma nueva no evalúa nada, y el
    # ciclo está ciego (sale con BLIND_EXIT, sin ping a Healthchecks).
    state, toml = setup
    snap(state, 10)
    manifest = full_manifest(tmp_path / "manifest.txt")
    env = {k: v for k, v in os.environ.items() if k != "CREDENTIALS_DIRECTORY"}
    command = [sys.executable, "-m", "cayiforge.alarms", "live", "--state", str(state),
               "--config", str(toml), "--manifest", str(manifest)]  # fmt: skip
    out = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert out.returncode == live.BLIND_EXIT, out.stderr
    assert "live cycle: 0 sounding alerts, 0 recovered" in out.stderr
    assert f"{INSTRUMENT} 1m last bar 2026-12-10 13:11 UTC" in out.stderr
    assert "blind:" in out.stderr and "s old" in out.stderr
    assert cursor(state, toml) == close_ms(10)
    full_manifest(manifest, "pandas==0.0.1")
    out = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert out.returncode == 1 and "error: refusing to run" in out.stderr


# --- Lo que encontró la revisión de la ronda 4 ----------------------------------------------


def test_a_bar_is_closed_only_if_the_response_brings_a_later_one(setup: tuple[Path, Path]) -> None:
    # El reloj del VPS va 10 s adelantado: a las "13:11:05" la vela 10 sigue abierta, con un
    # cierre provisional por encima del nivel, y la API no trae la 11. No se evalúa.
    state, toml = setup
    (toml.parent / "btc-100k.toml").write_text(
        (toml.parent / "btc-100k.toml").read_text().replace("}", ', mode = "close" }')
    )
    started(state, toml)
    save(state, fin(10), [*rows(0, 9), row(10, close=100200.0)])
    cycle(state, toml, fin(10))
    assert outbox(state) == {} and cursor(state, toml) == close_ms(9)
    # Un minuto después llega cerrada y tranquila: nada suena.
    save(state, fin(11), [*rows(0, 10), row(11, close=100200.0)])
    cycle(state, toml, fin(11))
    assert outbox(state) == {} and cursor(state, toml) == close_ms(10)


def test_a_response_from_the_future_moves_nothing(setup: tuple[Path, Path]) -> None:
    # Un `fin` 2 min por delante del reloj, aunque sea por menos de los 3 min del grabador.
    state, toml = setup
    started(state, toml)
    save(state, fin(12), [*rows(0, 12, [12]), row(13)])
    done = cycle(state, toml, fin(10))
    assert outbox(state) == {} and cursor(state, toml) == close_ms(9)
    assert any("ends after now" in s for s in done.skipped)
    assert not live.is_fresh(close_ms(12), fin(10))  # una edad negativa no es fresca


def test_a_lost_cycle_on_the_touch_still_sounds(setup: tuple[Path, Path]) -> None:
    # El toque en la vela 10; el ciclo de la 10 no corre (un 429); el de la 11 lo ve 65 s tarde.
    state, toml = setup
    started(state, toml)
    done = cycle(state, toml, snap(state, 11, spikes=[10]))
    (env,) = kind(state, "alert")
    assert env["data"]["bar_close"] == close_ms(10) and env["data"]["fresh"] is True
    assert env["urgent"] is True and "muted" not in env["data"]
    assert done.sounding == 1 and kind(state, "summary") == []


def test_a_blind_cycle_says_so(setup: tuple[Path, Path]) -> None:
    # 30 min de respuestas malas: el cursor no se mueve y el ciclo lo dice.
    state, toml = setup
    started(state, toml)
    for k in range(10, 40):
        save(state, fin(k), [{"error": "rate limited"}])
    done = cycle(state, toml, fin(39))
    assert cursor(state, toml) == close_ms(9)
    assert done.blind == [f"{INSTRUMENT} 1m: the last closed bar is 1805 s old"]
    assert done.pairs == [f"{INSTRUMENT} 1m last bar 2026-12-10 13:10 UTC, 1805 s ago"]
    # El archivo de este minuto se salta, pero el del anterior vale: aun así, ciego.
    state2 = state.parent / "state2"
    state2.mkdir()
    started(state2, toml)
    cycle(state2, toml, snap(state2, 10))
    save(state2, fin(11), [{"error": "rate limited"}])
    done = cycle(state2, toml, fin(11))
    assert done.blind == [f"{INSTRUMENT} 1m: every new file in seen/ was skipped"]
    assert cycle(state2, toml, snap(state2, 12)).blind == []


def test_the_cli_exits_blind_without_closed_bars(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    env = {k: v for k, v in os.environ.items() if k != "CREDENTIALS_DIRECTORY"}
    command = [sys.executable, "-m", "cayiforge.alarms", "live", "--state", str(state),
               "--config", str(toml)]  # fmt: skip
    out = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert out.returncode == live.BLIND_EXIT == 3, out.stderr
    assert f"blind: {INSTRUMENT} 1m: no closed bar in seen/" in out.stderr


def test_a_failing_pair_does_not_stop_the_others(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(
        tmp_path, (alarm(tmp_path, "btc-100k"), False), (alarm(tmp_path, "slow", bar="15m"), False)
    )
    started(state, toml)
    slow = live.load_live(toml)[1].spec
    live.cursor_path(state, slow).write_text("not a number\n")
    done = cycle(state, toml, snap(state, 10, spikes=[10]))
    (env,) = kind(state, "alert")
    assert env["data"]["alarm"] == "btc-100k" and cursor(state, toml) == close_ms(10)
    assert len(done.blind) == 1 and done.blind[0].startswith(f"{INSTRUMENT} 15m: the cycle failed")


def test_an_alarm_that_comes_back_starts_again(setup: tuple[Path, Path], tmp_path: Path) -> None:
    # `btc-100k` se quita de live.toml en la vela 10 y vuelve en la 40 con su cursor viejo: no
    # repasa lo de mientras (no estaba caída, estaba quitada) ni da "missed".
    state, toml = setup
    started(state, toml)
    (tmp_path / "off").mkdir()
    cycle(state, live_toml(tmp_path / "off"), snap(state, 20, spikes=[20]))  # nada activo
    sha = spec(toml).alarm_sha256
    assert cursor(state, toml) == close_ms(9)
    done = cycle(state, toml, snap(state, 40, first=35, spikes=[20, 40]))
    (env,) = [e for e in kind(state, "alert") if e["data"]["alarm_sha256"] == sha]
    assert env["data"]["bar_close"] == close_ms(40) and env["data"]["fresh"] is True
    assert kind(state, "missed") == [] and kind(state, "summary") == []
    assert (done.recovered, done.missed_bars) == (0, 0)
    # `since/` solo crece: guarda el tramo de antes (hasta su cursor) y el de ahora.
    assert live.read_since(live.since_path(state, spec(toml))) == [
        live.Watch(close_ms(9), close_ms(9)),
        live.Watch(close_ms(40), None),
    ]
    assert live.since_path(state, spec(toml)).read_text() == (
        f"on {close_ms(9)}\noff {close_ms(9)}\non {close_ms(40)}\n"
    )


def test_missed_is_per_alarm(setup: tuple[Path, Path], tmp_path: Path) -> None:
    # `btc-100k` vigila desde la 9; `touch` llega nueva en la 40 tras una caída: solo la primera
    # se perdió algo.
    state, toml = setup
    started(state, toml)
    both = live_toml(
        tmp_path, (alarm(tmp_path, "btc-100k"), False), (alarm(tmp_path, "pb", PERCENT_B), False)
    )
    cycle(state, both, snap(state, 40, first=20))
    (gap,) = kind(state, "missed")
    assert gap["data"]["alarms"] == [spec(toml).alarm_sha256]


def test_since_and_engines_say_when_watching_began(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)  # alarma nueva, fresca: evalúa la vela 9
    assert live.read_since(live.since_path(state, spec(toml))) == [live.Watch(close_ms(9), None)]
    engine = config.loaded_engine_sha256()
    assert live.read_engines(state) == {engine: close_ms(9)}
    cycle(state, toml, snap(state, 10))
    assert live.read_since(live.since_path(state, spec(toml))) == [live.Watch(close_ms(9), None)]
    assert live.read_engines(state) == {engine: close_ms(9)}
    # Otro motor evaluó después; si este vuelve, su comienzo se reescribe.
    (state / "live" / "engines" / ("e" * 64)).write_text(f"{close_ms(10)}\n")
    cycle(state, toml, snap(state, 11))
    assert live.read_engines(state) == {engine: close_ms(11), "e" * 64: close_ms(10)}
    assert (state / "live" / "active").read_text() == f"{spec(toml).alarm_sha256}\n"


def test_dying_after_a_fresh_envelope_does_not_repeat_it_or_rearm_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Muere tras dejar el sobre fresco (ya suena) y antes de la marca; el ciclo siguiente llega
    # con una vela más: no lo repite en un resumen y la marca queda puesta.
    state = tmp_path / "state"
    state.mkdir()
    toml = live_toml(tmp_path, (alarm(tmp_path, "btc-100k"), True))
    started(state, toml)
    real = live.write_new

    def dies_on_the_marker(state: Path, data: str, target: Path) -> bool:
        if target.parent.name == "once":
            raise Killed("killed")
        return real(state, data, target)

    with monkeypatch.context() as m:
        m.setattr(live, "write_new", dies_on_the_marker)
        with pytest.raises(Killed):
            cycle(state, toml, snap(state, 10, spikes=[10]))
    (env,) = kind(state, "alert")
    assert env["urgent"] is True
    snap(state, 11, spikes=[10])
    done = cycle(state, toml, close_ms(10) + live.FRESH_MS + 1)  # ya no es fresco
    assert kind(state, "summary") == [] and done.recovered == 0
    marker = live.once_path(state, spec(toml)).read_text()
    assert marker == f"{close_ms(10)} {env['id']} btc-100k\n"
    cycle(state, toml, snap(state, 13, spikes=[10, 13]))
    assert [e["urgent"] for e in kind(state, "alert")] == [True, False]


def test_an_impossible_name_in_seen_is_skipped(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    day = state / "seen" / INSTRUMENT / "1m" / "20261210"
    (day / "20261340T250000Z.json.gz").write_bytes(b"x")
    (day / "20261211T000000Z.json.gz").write_bytes(b"x")  # en la carpeta de otro día
    done = cycle(state, toml, snap(state, 10, spikes=[10]))
    assert len(kind(state, "alert")) == 1
    assert sum("not a possible time" in s for s in done.skipped) == 1
    assert sum("not in the folder of its day" in s for s in done.skipped) == 1
    assert live.prune(state, fin(10)) == 0


def test_a_cycle_reads_only_the_days_it_needs(
    setup: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, toml = setup
    for days_ago in (3, 2):  # respuestas de días anteriores, que el ciclo no necesita
        save(state, fin(9) - days_ago * 86_400_000, [row(0), row(1)])
    started(state, toml)
    names: list[str] = []
    real = live.seen_end
    monkeypatch.setattr(live, "seen_end", lambda p: names.append(p.parent.name) or real(p))
    cycle(state, toml, snap(state, 10))
    assert set(names) == {"20261210"}


def test_envelopes_are_readable_by_the_group_whatever_the_umask(setup: tuple[Path, Path]) -> None:
    state, toml = setup
    started(state, toml)
    old = os.umask(0o077)  # lo normal en una unidad endurecida
    try:
        cycle(state, toml, snap(state, 10, spikes=[10]))
    finally:
        os.umask(old)
    (path,) = (state / "outbox" / "alarms").glob("*.json")
    assert path.stat().st_mode & 0o777 == 0o640
    # Y la bandeja que crea, listable por el grupo: si no, el repartidor no vería nada.
    for folder in (path.parent, path.parent.parent):
        assert folder.stat().st_mode & 0o777 == 0o750


def test_an_orphan_temporary_with_our_pid_does_not_stop_the_cycle(
    setup: tuple[Path, Path],
) -> None:
    # Tras un SIGKILL, con PrivatePIDs el pid se repite: el temporal huérfano no estorba.
    state, toml = setup
    started(state, toml)
    orphan = state / "live" / "tmp" / f"{spec(toml).alarm_sha256}.{os.getpid()}.tmp"
    orphan.write_text("from a cycle that died\n")
    cycle(state, toml, snap(state, 10))
    assert cursor(state, toml) == close_ms(10) and not orphan.exists()


def test_the_wants_of_removed_pairs_go(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    both = live_toml(
        tmp_path, (alarm(tmp_path, "btc-100k"), False), (alarm(tmp_path, "slow", bar="15m"), False)
    )
    cycle(state, both, snap(state, 9))
    assert sorted(p.name for p in (state / "live" / "want").iterdir()) == [
        f"{INSTRUMENT}-15m", f"{INSTRUMENT}-1m"
    ]  # fmt: skip
    cycle(state, live_toml(tmp_path, (alarm(tmp_path, "btc-100k"), False)), snap(state, 10))
    assert [p.name for p in (state / "live" / "want").iterdir()] == [f"{INSTRUMENT}-1m"]


def test_the_cli_prunes(setup: tuple[Path, Path]) -> None:
    state, _ = setup
    old = save(state, T0 - 100 * 86_400_000, [row(0), row(1)])
    env = {k: v for k, v in os.environ.items() if k != "CREDENTIALS_DIRECTORY"}
    command = [sys.executable, "-m", "cayiforge.alarms", "prune", "--state", str(state)]
    # En el servidor, seen/ es del usuario que pide las velas: el vivo no puede borrar en ella.
    out = subprocess.run([*command, "--skip-seen"], capture_output=True, text=True, env=env,
                         check=False)  # fmt: skip
    assert out.returncode == 0, out.stderr
    assert "pruned 0 files" in out.stderr and old.exists()
    out = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert out.returncode == 0, out.stderr
    assert "pruned 1 file" in out.stderr and not old.exists()


def test_prune_can_leave_seen_alone(setup: tuple[Path, Path]) -> None:
    state, _ = setup
    now = fin(200)
    old_seen = save(state, now - 91 * 86_400_000, [row(0)])
    old_env = state / "outbox/alarms/91.json"
    old_env.parent.mkdir(parents=True, exist_ok=True)
    old_env.write_text("{}")
    stamp = (now - 91 * 86_400_000) / 1000
    os.utime(old_env, (stamp, stamp))
    # Sin permiso de escritura en seen/, como en el servidor: ni lo intenta.
    seen = state / "seen"
    modes = {p: p.stat().st_mode for p in (seen, *seen.rglob("*")) if p.is_dir()}
    for path in modes:
        path.chmod(0o555)
    try:
        assert live.prune(state, now, seen=False) == 1
    finally:
        for path, mode in modes.items():
            path.chmod(mode)
    assert old_seen.exists() and not old_env.exists()


@pytest.mark.parametrize(
    ("text", "watches"),
    [
        ("100\n", [(100, None)]),  # el formato de antes: solo el número
        ("on 100\noff 160\non 400\n", [(100, 160), (400, None)]),
        ("on 100\non 200\n", [(100, None), (200, None)]),  # un ciclo murió antes de su cursor
        ("on 100\noff 40\non 400\n", [(100, 40), (400, None)]),  # vigiló sin evaluar nada
    ],
)
def test_since_is_read_as_watches(
    tmp_path: Path, text: str, watches: list[tuple[int, int | None]]
) -> None:
    path = tmp_path / "since"
    path.write_text(text)
    assert live.read_since(path) == [live.Watch(*w) for w in watches]


@pytest.mark.parametrize(
    "text", ["off 100\n", "on 100\noff 160\noff 170\n", "on 200\non 100\n", "on x\n", "at 1\n"]
)
def test_a_since_that_makes_no_sense_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "since"
    path.write_text(text)
    with pytest.raises(ValueError):
        live.read_since(path)
