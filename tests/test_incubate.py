"""`incubate <id>` (backtest/incubate.py), con una congelada de juguete y lo grabado de juguete."""

import ast
import dataclasses
import fcntl
import hashlib
import inspect
import json
import math
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.currencies import BTC, USDC
from nautilus_trader.model.data import Bar, BarType, FundingRateUpdate
from nautilus_trader.model.enums import OrderSide, OrderType
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId, Symbol
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.trading.strategy import Strategy

from cayiforge.backtest import __main__ as cli
from cayiforge.backtest import (
    attempts,
    band,
    chain,
    config,
    freeze,
    hl_rules,
    incubate,
    runner,
    store,
    timestamp,
    trials,
    verdict,
)
from cayiforge.backtest.verdict import FAIL, REVIEW, VOID
from cayiforge.data import catalog as writes
from cayiforge.data import ledger, reconstruct
from cayiforge.data.bars import INTERVALS, bar_type, candles_to_bars, resample
from test_attempts import judged, sha256_of, started, windows_over
from test_backtest import GRID
from test_band import (  # noqa: F401  (los fixtures se usan por su nombre)
    MEASURE,
    Cut,
    figures,
    frozen,
    local_tsa,
    repo,
    stamps_locally,
    strip,
    tree,
)
from test_freeze import freeze_in
from test_snapshot_registry import SCRIPT, TOOLS
from test_timestamp import GitHub, git, snapshot

HL = CryptoPerpetual(
    instrument_id=InstrumentId.from_str("BTC-USD-PERP.HYPERLIQUID"),
    raw_symbol=Symbol("BTC"),
    base_currency=BTC,
    quote_currency=USDC,
    settlement_currency=USDC,
    is_inverse=False,
    price_precision=1,
    size_precision=5,
    price_increment=Price.from_str("0.1"),
    size_increment=Quantity.from_str("0.00001"),
    margin_init=Decimal(0),
    margin_maint=Decimal(0),
    maker_fee=Decimal(0),
    taker_fee=Decimal(0),
    ts_event=0,
    ts_init=0,
)
MINUTE = pd.Timedelta(minutes=1)
HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
Prices = Callable[[pd.Timestamp], float]
# Lo que trae un `--pull` y lee la incubación de una congelada en 1h con ejecución en 1m.
SERIES = ("1m", "5m", "15m", "30m", "1h", incubate.FUNDING)


def payments(frm: pd.Timestamp, to: pd.Timestamp, rate: float) -> list[FundingRateUpdate]:
    """Un pago de funding de Hyperliquid por hora en `[frm, to)`, 48 ms tras la hora en punto."""
    hours = pd.date_range(frm.ceil("1h"), to, freq="1h", inclusive="left") + pd.Timedelta("48ms")
    return [
        FundingRateUpdate(
            instrument_id=HL.id, rate=Decimal(str(rate)), interval=60, ts_event=t, ts_init=t
        )
        for t in hours.as_unit("ns").asi8
    ]


class Incubating:
    """Una congelada de juguete recién congelada, con su catálogo y su `start`."""

    def __init__(self, path: Path, checkout: Path, github: GitHub | None = None) -> None:
        self.path, self.repo, self.id = path, checkout, path.stem
        self.catalog = checkout / "data" / "catalog"
        self.archive = checkout / "data" / "raw" / "hyperliquid"
        stamps = timestamp.require(path, trials.location())
        self.start = timestamp.first_bar(stamps, "1h")
        self.end = self.start + 2 * DAY  # DAYS, el de test_band
        # El de otra congelada del mismo repo, si ya lo hay (un segundo intento).
        self.github = github or GitHub(checkout, checkout.parent / "github.git")

    def call(self, now: pd.Timestamp) -> incubate.Outcome:
        """Una llamada a `incubate` a la hora `now`, con el GitHub de juguete como esté."""
        return incubate.incubate(self.id, self.repo, trials.location(), now, self.github.url)

    def run(self, now: pd.Timestamp) -> incubate.Outcome:
        """Una llamada a `incubate` a la hora `now`, con todo lo de antes ya subido a GitHub.

        Como haría Cayi: la foto y el push antes de llamar. Y si la llamada apunta algo que GitHub
        tiene que llevar antes de seguir (la banda antes del `start`, el `start` antes del
        veredicto), otra vez la foto, el push y la llamada.
        """
        self.github.push()
        try:
            return self.call(now)
        except (timestamp.NotPushed, incubate.Refused) as exc:
            if "GitHub was not asked" not in str(exc):
                raise
        self.github.push()
        return self.call(now)

    def pull(
        self,
        frm: pd.Timestamp,
        to: pd.Timestamp,
        price: Prices,
        holes: Iterable[int] = (),
        series: Iterable[str] = SERIES,
        rate: float = 0.0,
    ) -> None:
        """Trae al catálogo lo grabado de Hyperliquid que abre en `[frm, to)`, como un `--pull`.

        Velas de 1m, salvo las de los minutos `holes` (desde `frm`), y las de 5m a 1h, enteras:
        la API las da aunque falten las de 1m. Y un pago de funding por hora, a la tasa `rate`.
        Con `series`, solo esas: un `--pull` cortado entre una y otra.
        """
        opens = pd.date_range(frm, to, freq="1min", inclusive="left")
        o = [price(t) for t in opens]
        c = [price(t + MINUTE) for t in opens]
        minutes = pd.DataFrame(
            {"open": o, "high": map(max, o, c), "low": map(min, o, c), "close": c},
            index=opens,
        ).assign(volume=1000.0)
        catalog = ParquetDataCatalog(str(self.catalog))
        for name in series:
            if name == incubate.FUNDING:
                catalog.write_data(payments(frm, to, rate))
            elif name == "1m":
                kept = minutes.drop(opens[list(holes)])
                catalog.write_data(candles_to_bars(kept, HL, INTERVALS["1m"]))
            else:
                candles = resample(minutes, INTERVALS[name])
                catalog.write_data(candles_to_bars(candles, HL, INTERVALS[name]))

    def chain(self, refusals: bool = False) -> list[dict]:
        """Los eventos de `incubation.jsonl`, con la cadena comprobada.

        Sin las negativas apuntadas (`refusal`), salvo con `refusals`: las prueban sus tests.
        """
        read = trials.read(trials.location(), band.LOG)
        assert not read.problems
        return [e for e in read.events if refusals or e["event"] != chain.REFUSAL]


@pytest.fixture
def incubating(frozen: Path, repo: Path) -> Incubating:  # noqa: F811
    """La congelada de test_band, con el instrumento de Hyperliquid y los registros, vacíos."""
    ParquetDataCatalog(str(repo / "data" / "catalog")).write_data([HL])
    archive = repo / "data" / "raw" / "hyperliquid"
    archive.mkdir(parents=True)
    for name in incubate.LOGS:
        (archive / name).touch()
    return Incubating(frozen, repo)


def first_of(log: Path, kind: str) -> int:
    """La posición en la cadena `log` de su primera línea `kind` (las negativas la desplazan)."""
    return next(n for n, raw in enumerate(log.read_bytes().splitlines()) if
                json.loads(raw)["event"] == kind)  # fmt: skip


def rising(start: pd.Timestamp, by: float = 0.10) -> Prices:
    """Un precio quieto hasta `start` y luego subiendo, sin vaivenes, un `by` en dos días."""
    return lambda t: round(10_000.0 * (1 + by * max(0.0, (t - start) / (2 * DAY))), 1)


def test_an_incubation_from_before_its_data_to_its_verdict(incubating: Incubating) -> None:
    inc, start, end = incubating, incubating.start, incubating.end
    before, counted = tree(trials.location()), figures()

    # Recién congelada, sin nada grabado tras `start`: calcula la banda y apunta el arranque.
    first = inc.run(start + pd.Timedelta(hours=1))
    assert first.verdict is None and [e["event"] for e in first.written] == ["start", "refusal"]
    assert "nothing recorded after its start yet" in first.lines[-1]
    # Esperar es una negativa apuntada (A2), con `waiting`: se arregla sola.
    assert (first.written[1]["code"], first.written[1]["waiting"]) == ("nothing_recorded", True)
    assert any("no 1m bar of Hyperliquid" in line for line in first.lines)
    header, band_line, start_line = inc.chain()
    assert header["event"] == incubate.HEADER and band_line["event"] == "band"
    assert start_line == first.written[0]
    # A2b: la cabecera lleva su `start` y su plazo, y `chain.band_state` lo lee de ahí.
    deadline = start + timestamp.BAND_LATE
    assert (header["start"], header["deadline"]) == (start.isoformat(), deadline.isoformat())
    state = chain.band_state(inc.id, trials.location(), chain.read(trials.location()))
    assert (state.deadline, state.on_time, state.done) == (deadline.isoformat(), True, 3)
    read = trials.read(trials.location(), band.LOG)  # sus hashes, sin los de las negativas
    hashes = [h for e, h in zip(read.events, read.hashes, strict=True) if e["event"] != "refusal"]
    assert start_line["band_line_sha256"] == hashes[1]
    assert (start_line["start"], start_line["end"]) == (start.isoformat(), end.isoformat())
    assert set(start_line["code"]) == {"incubate", "verdict", "gaps", "band", "chain", "attempts"}

    # El día 1 de 2: un `check`, sin veredicto, con lo visto hasta la última vela.
    price = rising(start)
    inc.pull(start - DAY, start + DAY, price)
    halfway = inc.run(start + DAY + pd.Timedelta(minutes=5))
    (check,) = halfway.written
    assert check["event"] == "check" and halfway.verdict is None and not check["final"]
    assert check["start_line_sha256"] == hashes[2] and check["upto"] == (start + DAY).isoformat()
    assert check["gaps"]["minutes"] == 1440 and check["gaps"]["gaps"] == 0
    assert 0.04 < check["run"]["total_return"] < 0.06
    assert set(check["logs"]) == set(incubate.LOGS) and check["run"]["gap_minutes_unexecuted"] == 0
    assert any(line.startswith("no verdict yet") for line in halfway.lines)
    # §3: el camino de cada día completo, con la cuenta de la banda. El run llega a la barra que
    # cierra en start + 1 día, que ya es del día 2: solo el día 1.
    assert set(check["days"]) == {"total_return", "max_drawdown", "drawdown"}
    assert [len(v) for v in check["days"].values()] == [1, 1, 1]
    assert 0.04 < check["days"]["total_return"][0] < check["run"]["total_return"]

    # El final, tras el `--pull` que pasa de `end`: el veredicto. Con 3 ventanas nada aprueba, y
    # subir un 10 % queda por encima de su p95.
    inc.pull(start + DAY, end + pd.Timedelta(hours=1), price)
    final = inc.run(end + pd.Timedelta(hours=2))
    (judged,) = final.written
    assert final.verdict == judged and judged["event"] == "verdict" and judged["final"]
    assert (judged["verdict"], judged["early"]) == (REVIEW, False)
    assert judged["gaps"]["minutes"] == 2 * 1440 and judged["gaps"]["gaps"] == 0
    # Lo apuntado es lo que da el juez con esas cifras y esa banda.
    sealed = json.loads(inc.path.read_text())["incubation"]
    seen = verdict.Seen(
        judged["run"]["total_return"], judged["run"]["max_drawdown"], 2 * 1440, 0, True
    )
    again = verdict.judge(sealed, band_line["windows"], seen)
    assert again.outcome == REVIEW and judged["thresholds"] == again.thresholds.to_dict()
    assert final.lines[-1].startswith("verdict: review")
    # Sin stops ni takes, el evento y lo que se escribe no dicen nada de ellos.
    assert not set(incubate.STOP_CONTEXT) & (set(check["run"]) | set(judged["run"]))
    assert not any("stops" in line for line in [*halfway.lines, *final.lines])
    # Los dos días, y el último, la cifra final exacta (Inc-3: la de la banda).
    assert [len(v) for v in judged["days"].values()] == [2, 2, 2]
    assert (judged["days"]["total_return"][-1], judged["days"]["max_drawdown"][-1]) == (
        judged["run"]["total_return"],
        judged["run"]["max_drawdown"],
    )

    # Después, solo lo enseña: sin simular ni apuntar nada.
    later = inc.run(end + 3 * DAY)
    assert later.written == [] and later.verdict == judged and "nothing more" in later.lines[-1]
    assert [e["event"] for e in inc.chain()] == [
        incubate.HEADER,
        "band",
        "start",
        "check",
        "verdict",
    ]
    # No son pruebas: el registro de pruebas no cambia, ni la M ni la V de ninguna familia.
    after = tree(trials.location())
    assert {k: v for k, v in after.items() if k in before} == before and figures() == counted


def test_a_change_of_the_hyperliquid_rules_is_recorded_and_the_incubation_goes_on(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # N-7 = a y Ver-1 = a: una regla de Hyperliquid que cambia a mitad de
    # incubación se apunta y sigue. Juzgan las reglas selladas; con las de hoy, solo se informa.
    inc, start, end = incubating, incubating.start, incubating.end
    today = hl_rules.current()
    assert json.loads(inc.path.read_text())["rules"] == today  # la fila que selló
    price = rising(start)
    inc.run(start + HOUR)
    inc.pull(start - DAY, start + DAY, price)
    (check,) = inc.run(start + DAY + 5 * MINUTE).written
    assert check["event"] == "check" and check["rules_changed"] == [] and "secondary" not in check

    # Hyperliquid sube el taker: una fila nueva en la tabla. Ni el simulador ni la congelada
    # cambian, así que nada se niega, y el run sigue con las selladas: las mismas cifras.
    risen = today | {
        "since": f"{start + DAY:%Y-%m-%d}",
        "source": "https://example.org/fees",
        "taker_fee": 0.001,
    }
    monkeypatch.setattr(hl_rules, "rows", lambda path=None: [today, risen])
    again = inc.run(start + DAY + 10 * MINUTE)
    (marked,) = again.written
    assert marked["event"] == "check" and marked["rules_changed"] == [risen]
    assert marked["run"] == check["run"] and marked["days"] == check["days"]
    said = (
        f"Hyperliquid changed its rules on {risen['since']} (taker_fee 0.00045 -> 0.001; "
        "https://example.org/fees): it goes on with the sealed ones"
    )
    assert said in again.lines

    # El veredicto, el de las reglas selladas (la banda también es de ellas, y las ventanas que
    # repite casan). Y aparte, las cifras de la misma ventana con las de hoy: peores, por la
    # comisión, y sin veredicto.
    inc.pull(start + DAY, end + HOUR, price)
    final = inc.run(end + 2 * HOUR)
    (closed,) = final.written
    assert closed["event"] == "verdict" and closed["verdict"] == REVIEW
    assert closed["rules_changed"] == [risen] and all(r["same"] for r in closed["rechecked"])
    second = closed["secondary"]
    assert set(second) == {"rules", "total_return", "max_drawdown", "status"}
    assert second["rules"] == risen and second["status"] == "ok"
    assert second["total_return"] < closed["run"]["total_return"]
    assert second["total_return"] == pytest.approx(closed["run"]["total_return"], abs=0.002)
    assert said in final.lines
    line = "with the rules of today (secondary, it does not judge): total_return "
    assert sum(text.startswith(line) for text in final.lines) == 1
    # Después, lo enseña igual.
    later = inc.run(end + 3 * DAY)
    assert later.written == [] and said in later.lines
    assert sum(text.startswith(line) for text in later.lines) == 1
    # No son pruebas: ni la principal ni la secundaria pasan por el registro.
    assert [e["event"] for e in inc.chain()] == [
        incubate.HEADER, "band", "start", "check", "check", "verdict"
    ]  # fmt: skip


@pytest.mark.parametrize("case", ["same", "impossible", "unreadable"])
def test_the_secondary_figures_never_hold_the_verdict(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    inc, start, end = incubating, incubating.start, incubating.end
    today = hl_rules.current()
    inc.run(start + HOUR)
    inc.pull(start - DAY, end + HOUR, rising(start))
    # Una fila que no admite el apalancamiento de la congelada (lo que pasaría si Hyperliquid
    # bajara el máximo por debajo de él), o una tabla que ya no se lee.
    low = today | {"since": f"{start + DAY:%Y-%m-%d}", "max_leverage": 0.5}

    def broken(path: Path | None = None) -> list[dict]:
        raise ValueError("row 2: it lacks maker_fee")

    if case == "impossible":
        monkeypatch.setattr(hl_rules, "rows", lambda path=None: [today, low])
    elif case == "unreadable":
        monkeypatch.setattr(hl_rules, "rows", broken)
    final = inc.run(end + 2 * HOUR)
    (closed,) = final.written
    assert closed["event"] == "verdict" and closed["verdict"] == REVIEW
    line = "with the rules of today (secondary, it does not judge): "
    if case == "same":
        # Las de hoy son las selladas: nada que comparar.
        assert closed["rules_changed"] == [] and closed["secondary"] is None
        assert not any("Hyperliquid" in text or "secondary" in text for text in final.lines)
    elif case == "impossible":
        error = "ValueError: leverage 1 is not an integer in [1, 0.5]"
        assert closed["rules_changed"] == [low]
        assert closed["secondary"] == {"rules": low, "error": error}
        assert f"{line}no figures ({error})" in final.lines
    else:
        why = "the Hyperliquid rules table cannot be read: row 2: it lacks maker_fee"
        assert closed["rules_changed"] is None and why in closed["warnings"]
        assert closed["secondary"] == {"rules": None, "error": why}
        assert f"{line}no figures ({why})" in final.lines


def asked_github(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Apunta cada pregunta al remoto (`timestamp.remote_heads`): a quién se le hizo."""
    asked: list[str] = []
    ask = timestamp.remote_heads

    def counting(frozen_id: str, outcome: str, remote: str) -> dict[str, str | None]:
        asked.append(remote)
        return ask(frozen_id, outcome, remote)

    monkeypatch.setattr(timestamp, "remote_heads", counting)
    return asked


def test_it_starts_and_closes_tied_to_github_with_one_question_each(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Inc-2 = b: sin subir no arranca ni cierra; un toque al arrancar y otro en el veredicto.
    inc, start, end = incubating, incubating.start, incubating.end
    github, asked = inc.github, asked_github(monkeypatch)

    def kinds() -> list[str]:
        return [e["event"] for e in inc.chain()]

    # La llamada que calcula la banda no arranca, ni pregunta: GitHub no puede llevarla aún.
    with pytest.raises(timestamp.NotPushed) as caught:
        inc.call(start)
    assert str(caught.value) == (
        f"the band of {inc.id} is recorded, and its incubation starts once GitHub has it: take a "
        "snapshot (scripts/snapshot-registry.sh), push it with main (`git push origin main "
        "registro`) and run it again\nnothing started (and GitHub was not asked: its snapshot "
        "cannot have this band yet)"
    )
    assert kinds() == [incubate.HEADER, "band"] and asked == []
    # La negativa, apuntada (A2), una vez por `code` seguido: las dos de después no la repiten.
    (refused,) = inc.chain(refusals=True)[2:]
    assert (refused["code"], refused["waiting"]) == ("not_pushed", False)
    assert refused["reason"] == str(caught.value)
    # Sin la foto subida: su evento `freeze` no está en la de GitHub. Con la foto y sin main: no
    # está en GitHub. Nada apuntado.
    with pytest.raises(timestamp.NotPushed, match=f"the freeze event of {inc.id} .line "):
        inc.call(start)
    heads = github.push()
    github.set("main", subprocess.check_output(
        ["git", "-C", str(inc.repo), "rev-parse", "main~1"], text=True).strip())  # fmt: skip
    with pytest.raises(timestamp.NotPushed, match=f"{inc.id} is not on GitHub: the commit of"):
        inc.call(start)
    assert kinds() == [incubate.HEADER, "band"] and len(asked) == 2
    assert len(inc.chain(refusals=True)) == 3
    # Subida: arranca, y el `start` apunta las cabezas de GitHub.
    github.set("main", heads.main)
    begun, waiting = inc.call(start + HOUR).written
    assert (waiting["event"], waiting["code"]) == ("refusal", "nothing_recorded")
    assert begun["event"] == "start" and begun["github"] == heads.to_dict()
    assert asked == [github.url] * 3

    # Las pasadas intermedias, solo lo local: ni una pregunta, tampoco sin red.
    price = rising(start)
    inc.pull(start - DAY, start + DAY, price)
    with monkeypatch.context() as m:
        m.setattr(timestamp, "pushed", lambda *args, **kwargs: pytest.fail("asked GitHub"))
        (check,) = inc.call(start + DAY + 5 * MINUTE).written
    assert check["event"] == "check" and "github" not in check and len(asked) == 3

    # El veredicto que cierra, sin la línea del `start` en la foto de GitHub: un `check` con el
    # motivo, y la incubación sigue.
    inc.pull(start + DAY, end + HOUR, price)
    with pytest.raises(incubate.Refused) as caught:
        inc.call(end + 2 * HOUR)
    assert str(caught.value) == (
        f"the start of {inc.id} (line 4) is not in the registry snapshot on GitHub (registro at "
        f"{heads.registro[:12]}, 3 lines): take a snapshot (scripts/snapshot-registry.sh), push "
        "it (`git push origin registro`) and run it again\nno verdict written: the incubation "
        "goes on, and its verdict does not change by asking later (recorded as a check in "
        f"{trials.location() / band.LOG})"
    )
    waiting = inc.chain()[-1]
    assert (waiting["event"], waiting["final"]) == ("check", True) and "verdict" not in waiting
    assert waiting["refused"].startswith(f"the start of {inc.id} (line 4) is not in")
    # GitHub, antes de repetir las ventanas (revisor del 4b, M-2): sin confirmar, no se repiten.
    assert "rechecked" not in waiting and len(asked) == 4
    # Sin red (o sin tocar la llave a tiempo): lo mismo.
    later = github.push()
    with pytest.raises(incubate.Refused, match="could not ask GitHub whether .* no verdict"):
        incubate.incubate(
            inc.id, inc.repo, trials.location(), end + 2 * HOUR, str(tmp_path / "nowhere.git")
        )
    assert kinds()[-2:] == ["check", "check"]
    # Con la foto subida: el veredicto, con las cabezas de entonces.
    final = inc.call(end + 2 * HOUR)
    (judged,) = final.written
    assert final.verdict == judged and judged["verdict"] == REVIEW
    assert judged["github"] == later.to_dict() and len(asked) == 6
    # Después solo lo enseña, sin preguntar.
    assert inc.call(end + DAY).written == [] and len(asked) == 6
    assert kinds() == [incubate.HEADER, "band", "start", "check", "check", "check", "verdict"]


def snapshot_for_real(inc: Incubating) -> subprocess.CompletedProcess[str]:
    """La foto con scripts/snapshot-registry.sh de verdad, en el repo de juguete; su salida.

    El script lee `trials/` del worktree principal: aquí, un enlace al registro de juguete. Sin
    ninguno de los dos en `git status` (`.git/info/exclude`), como en el repo de verdad.
    """
    scripts = inc.repo / "scripts"
    scripts.mkdir(exist_ok=True)
    shutil.copy2(SCRIPT, scripts)
    if not (inc.repo / "trials").exists():
        (inc.repo / "trials").symlink_to(trials.location())
        with (inc.repo / ".git" / "info" / "exclude").open("a") as f:
            f.write("/trials\n/scripts/\n")
    return subprocess.run(
        [scripts / SCRIPT.name], cwd=inc.repo, capture_output=True, text=True, check=False
    )


def push_for_real(inc: Incubating) -> subprocess.CompletedProcess[str]:
    """La foto de verdad (`snapshot_for_real`) y, si guarda, el push al GitHub de juguete."""
    done = snapshot_for_real(inc)
    if done.returncode == 0:
        for branch in ("main", "registro"):
            inc.github.set(branch, git(inc.repo, "rev-parse", branch))
    return done


@pytest.mark.skipif(any(shutil.which(t) is None for t in TOOLS), reason="the snapshot script")
@pytest.mark.parametrize("case", ["missing", "changed"])
def test_the_daily_paths_of_its_band_are_checked_in_every_call_and_restored_from_the_snapshot(
    incubating: Incubating, case: str
) -> None:
    # §3 (principal, 2026-12-12), y revisor de la tanda A, M-1: el camino diario de su banda está
    # en la foto de GitHub desde que arranca, y cada llamada lo coteja aquí con el `days_sha256`
    # de su línea (`band.find`), así que uno perdido o retocado se ve el primer día y se
    # restaura de la foto, con scripts/snapshot-registry.sh de verdad.
    inc, start, end = incubating, incubating.start, incubating.end
    with pytest.raises(timestamp.NotPushed):
        inc.call(start)  # la banda
    assert push_for_real(inc).returncode == 0
    inc.call(start + HOUR)  # el `start`
    assert push_for_real(inc).returncode == 0
    inc.pull(start - DAY, end + HOUR, rising(start))
    days = trials.location() / band.BAND_DAYS / f"{inc.id}.json"
    kept = days.read_bytes()
    if case == "missing":
        days.unlink()
    else:
        days.write_bytes(kept.replace(b'"days"', b'"days" ', 1))
        # La foto de verdad no deja cambiarlo: nada guardado.
        refused = snapshot_for_real(inc)
        assert refused.returncode == 1
        assert f"trials/{band.BAND_DAYS}/{inc.id}.json" in refused.stderr
    restore = f"`git show registro:trials/{band.BAND_DAYS}/{inc.id}.json > {days}`"
    with pytest.raises(band.Refused) as caught:
        inc.call(start + DAY)  # una de en medio, no solo la que cierra
    said = str(caught.value)
    assert caught.value.code == "band_invalid" and restore in said
    assert said.endswith(timestamp.STARTED)
    last = inc.chain(refusals=True)[-1]
    assert (last["event"], last["code"], last["waiting"]) == ("refusal", "band_invalid", False)
    # La receta: lo de la foto, tal cual.
    days.write_bytes(subprocess.check_output(
        ["git", "-C", str(inc.repo), "show", f"registro:trials/{band.BAND_DAYS}/{inc.id}.json"]
    ))  # fmt: skip
    assert days.read_bytes() == kept
    assert push_for_real(inc).returncode == 0
    out = inc.call(end + 2 * HOUR)
    assert out.verdict is not None and out.verdict["verdict"] == REVIEW


@pytest.mark.parametrize("case", ["changed before its first snapshot", "not on github"])
def test_it_does_not_start_without_the_daily_paths_of_its_band_on_github(
    incubating: Incubating, case: str
) -> None:
    # Revisor de la tanda A, M-1 (sonda P1): el arranque exige ya el camino diario en la foto de
    # GitHub, con el sha256 de su línea. Si falla, nada arrancó: se congela otra vez, perdiendo
    # solo días.
    inc, start = incubating, incubating.start
    inc.github.push()
    with pytest.raises(timestamp.NotPushed):
        inc.call(start)  # calcula la banda y espera al push
    days = trials.location() / band.BAND_DAYS / f"{inc.id}.json"
    kept = days.read_bytes()
    if case == "not on github":
        days.unlink()
        inc.github.push()  # una foto sin él
        days.write_bytes(kept)
        with pytest.raises(timestamp.NotPushed) as caught:
            inc.call(start + HOUR)
        assert (
            f"the daily paths of the band of {inc.id} (trials/{band.BAND_DAYS}/{inc.id}.json) is "
            "not in the registry snapshot on GitHub" in str(caught.value)
        )
        assert "start" not in [e["event"] for e in inc.chain()]
        inc.github.push()
        assert inc.call(start + HOUR).written[0]["event"] == "start"
        return
    days.write_bytes(kept.replace(b'"days"', b'"days" ', 1))
    inc.github.push()
    with pytest.raises(band.Refused) as caught:
        inc.call(start + HOUR)
    assert caught.value.code == "band_invalid"
    assert str(caught.value).endswith(f"to incubate, {timestamp.AGAIN}")
    assert "start" not in [e["event"] for e in inc.chain()]


@pytest.mark.skipif(any(shutil.which(t) is None for t in TOOLS), reason="the snapshot script")
def test_the_daily_paths_get_their_name_only_after_their_line(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la tanda A, M-1, punto 3 (sonda P9): un camino sin su línea se queda en su
    # temporal, que la foto no lleva; con un corte entre la línea y el nombre, la siguiente
    # llamada se lo da.
    inc, start = incubating, incubating.start
    folder = trials.location() / band.BAND_DAYS
    append = band.append

    def refused(event: dict, root: Path) -> dict:
        if event["event"] == chain.BAND:
            raise band.Refused("cut")
        return append(event, root)

    with monkeypatch.context() as m:
        m.setattr(band, "append", refused)  # la línea de la banda no llega a apuntarse
        with pytest.raises(band.Refused, match="cut"):
            incubate.band_now(inc.id, inc.repo, trials.location(), start)
    assert [p.name for p in folder.iterdir()] == [f".{inc.id}.json.tmp"]
    assert snapshot_for_real(inc).returncode == 0
    assert f"trials/{band.BAND_DAYS}" not in git(inc.repo, "ls-tree", "-r", "registro")
    with monkeypatch.context() as m:
        m.setattr(band, "settle_days", lambda *args: None)  # un corte justo tras la línea
        with pytest.raises(band.Refused, match=f"no {re.escape(str(folder))}"):
            incubate.band_now(inc.id, inc.repo, trials.location(), start)
    assert [p.name for p in folder.iterdir()] == [f".{inc.id}.json.tmp"]
    with pytest.raises(timestamp.NotPushed):
        inc.call(start)
    (settled,) = folder.iterdir()
    assert settled.name == f"{inc.id}.json"
    line = band.bands_of(inc.id, trials.location())[0].event
    assert hashlib.sha256(settled.read_bytes()).hexdigest() == line["days_sha256"]


def test_a_verdict_in_the_call_that_starts_waits_for_the_next_push(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # La primera llamada llega con el drawdown ya hondo: apunta el `start`, y el suspenso
    # temprano espera a que GitHub lleve ese `start`, sin gastar otro toque.
    inc, start = incubating, incubating.start
    incubate.band_now(inc.id, inc.repo, trials.location(), start)  # como tras `freeze`
    inc.github.push()
    asked = asked_github(monkeypatch)
    inc.pull(start - DAY, start + DAY, lambda t: 10_000.0 if t < start + 2 * HOUR else 7_000.0)
    with pytest.raises(incubate.Refused) as caught:
        inc.call(start + DAY)
    assert str(caught.value).startswith(
        f"the start of {inc.id} was recorded in this same call, and its verdict is written once "
        "GitHub has it: take a snapshot"
    )
    assert "no verdict written: the incubation goes on" in str(caught.value)
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER, "band", "start", "check"]
    assert len(asked) == 1  # la del arranque
    inc.github.push()
    out = inc.call(start + DAY)
    assert out.verdict is not None and (out.verdict["verdict"], out.verdict["early"]) == (
        FAIL,
        True,
    )
    assert len(asked) == 2 and set(out.verdict["github"]) == {"main", "registro"}


@pytest.mark.parametrize("case", ["main-forced", "start-replaced", "no-heads"])
def test_what_changed_on_github_or_in_its_start_since_it_started_gives_no_verdict(
    incubating: Incubating, case: str
) -> None:
    inc, start = incubating, incubating.start
    git = ["git", "-C", str(inc.repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "antes de arrancar"], check=True)
    inc.run(start)
    log, begun = trials.location() / band.LOG, inc.chain()[-1]
    inc.pull(start - DAY, start + DAY, lambda t: 10_000.0 if t < start + 2 * HOUR else 7_000.0)
    if case == "main-forced":
        # C: main, forzada en GitHub tras el arranque, con el commit de su `freeze` dentro.
        frozen_at = begun["github"]["main"] + "~1"
        tree = subprocess.check_output([*git, "rev-parse", f"{frozen_at}^{{tree}}"], text=True)
        forced = subprocess.check_output(
            [*git, "commit-tree", tree.strip(), "-p", frozen_at, "-m", "forzada"], text=True
        ).strip()
        inc.github.push()
        inc.github.set("main", forced)
        refused = f"GitHub's main was rewritten since {inc.id} started incubating"
    elif case == "start-replaced":
        # Inc-11b: otro `start` en lugar del subido (otra semilla para las ventanas repetidas).
        inc.github.push()
        lines = log.read_bytes().splitlines(keepends=True)
        log.write_bytes(b"".join(lines[: first_of(log, "start")]))
        band.append(strip(begun), trials.location())
        refused = f"{band.LOG} does not start with its snapshot refs/heads/registro"
    else:
        # Un `start` sin las cabezas de GitHub no lo escribió `incubate`: desde la primera llamada.
        lines = log.read_bytes().splitlines(keepends=True)
        log.write_bytes(b"".join(lines[: first_of(log, "start")]))
        band.append({k: v for k, v in strip(begun).items() if k != "github"}, trials.location())
        inc.github.push()
        refused = f"the start recorded for {inc.id} does not say the heads of GitHub it started"
    with pytest.raises(incubate.Refused, match=refused):
        inc.call(start + DAY)
    assert "verdict" not in [e["event"] for e in inc.chain()]


def test_a_chain_restored_from_an_older_copy_than_a_local_snapshot_is_refused(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del 4b, m-3 (su sonda PF): con el `start` en una foto local aún sin subir y la
    # cadena recortada a antes de él (una copia vieja), `incubate` preguntaba, GitHub (con la
    # foto vieja) pasaba, y apuntaba otro `start`: otra semilla. Ahora la cadena tiene que
    # empezar por cada foto local (`chain.not_grown`), antes de preguntar nada.
    inc, start = incubating, incubating.start
    root = trials.location()
    inc.run(start)
    log = root / band.LOG
    snapshot(inc.repo, root)  # la foto local ya lleva el `start`; sin push
    kept = log.read_bytes()
    lines = kept.splitlines(keepends=True)[: first_of(log, "start")]
    log.write_bytes(b"".join(lines))  # la copia vieja: sin el `start`
    asked = asked_github(monkeypatch)
    with pytest.raises(incubate.Refused) as caught:
        inc.call(start + HOUR)
    assert str(caught.value).startswith(
        f"{log} does not start with its snapshot refs/heads/registro: it was truncated, edited "
        "or restored from an older copy"
    )
    assert asked == [] and log.read_bytes() == b"".join(lines)
    # Restaurada como dice docs/backtest.md, sigue donde estaba.
    log.write_bytes(kept)
    assert inc.call(start + HOUR).written == []


@pytest.mark.parametrize("old", ["main", "registro"])
def test_a_start_written_by_hand_with_heads_that_do_not_tie_it_is_refused(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch, old: str
) -> None:
    # Revisor del 4b, M-1 (su sonda PA): un `start` añadido a mano, con unas cabezas de GitHub
    # viejas, no pregunta (ya hay `start`), así que sin mirarlas arrancaría con la banda sin
    # subir, y C, contra ellas, no mediría nada. Cada llamada las coteja en local, sin toque.
    inc, start, end = incubating, incubating.start, incubating.end
    root = trials.location()
    before = inc.github.push()  # una foto sin la banda
    incubate.band_now(inc.id, inc.repo, root, start)  # como tras `freeze`
    after = inc.github.push()  # y otra con ella
    asked = asked_github(monkeypatch)
    first = subprocess.check_output(
        ["git", "-C", str(inc.repo), "rev-list", "--max-parents=0", "main"], text=True
    ).strip()
    if old == "main":
        heads = timestamp.Heads(first, after.registro)  # main sin el commit de su `freeze`
        why = f"{inc.id} is not on GitHub: the commit of its freeze"
    else:
        heads = timestamp.Heads(after.main, before.registro)  # la foto sin su banda
        why = f"the band of {inc.id} .line 2. is not in the registry snapshot on GitHub"
    raw = inc.path.read_bytes()
    band.append(
        {
            "event": "start",
            "frozen_id": inc.id,
            "frozen_sha256": hashlib.sha256(raw).hexdigest(),
            "band_line_sha256": trials.read(root, band.LOG).hashes[-1],
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": json.loads(raw)["incubation"]["days"],
            "github": heads.to_dict(),
            "code": incubate.code(),
        },
        root,
    )
    with pytest.raises(incubate.Refused) as caught:
        inc.call(start + HOUR)
    said = str(caught.value)
    assert said.startswith(
        f"the start recorded for {inc.id} is not tied to GitHub: checked here, without asking it, "
        f"against the heads it records (main {heads.main[:12]}, registro {heads.registro[:12]}), "
    )
    assert re.search(why, said) and said.endswith(
        "Find out which before trusting anything: its incubation already started, so its trial "
        "is not frozen again (only gaps that leave an incubation with no verdict (void) allow "
        "that): it stays without a verdict"
    )
    assert asked == [] and [e["event"] for e in inc.chain()] == [incubate.HEADER, "band", "start"]
    # Tampoco a mitad, con datos: nada apuntado.
    inc.pull(start - DAY, start + DAY, rising(start))
    with pytest.raises(incubate.Refused, match="is not tied to GitHub"):
        inc.call(start + DAY + 5 * MINUTE)
    assert asked == [] and [e["event"] for e in inc.chain()][-1] == "start"


def test_the_command_line_asks_the_real_github_and_only_from_a_terminal(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # La línea de comandos no deja elegir el remoto: pregunta al de verdad, que sin terminal (un
    # agente, estos tests) se niega antes de lanzar git.
    inc = incubating
    assert list(inspect.signature(incubate.command).parameters) == ["frozen_id"]
    assert inspect.signature(incubate.incubate).parameters["remote"].default == timestamp.REMOTE
    with pytest.raises(SystemExit) as usage:
        cli.main(["incubate", inc.id, "--remote", inc.github.url])
    assert usage.value.code == 2
    incubate.band_now(inc.id, inc.repo, trials.location(), inc.start)
    inc.github.push()
    monkeypatch.setattr(store, "REPO", inc.repo)
    launched: list[list[str]] = []
    popen = subprocess.Popen

    def spying(args: list[str], **kwargs: Any) -> Any:  # noqa: ANN401  (los de `Popen`)
        launched.append(args)  # también lo de `subprocess.run`, que pasa por aquí
        return popen(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spying)
    with pytest.raises(SystemExit) as refused:
        cli.main(["incubate", inc.id])
    assert f"asking GitHub whether {inc.id} is pushed needs a terminal" in str(refused.value)
    assert str(refused.value).endswith("\nnothing started")
    assert not [args for args in launched if "ls-remote" in args]
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER, "band"]


def test_before_its_first_strategy_bar_there_is_nothing_to_judge_yet(
    incubating: Incubating,
) -> None:
    # Con minutos grabados tras `start` y ninguna barra de la estrategia cerrada aún, al run le
    # faltan datos (`runner.MissingData`): no hay qué juzgar todavía. Es una negativa de esperar
    # (A2): se apunta, con `waiting`, sin `check`.
    inc, start = incubating, incubating.start
    inc.run(start + HOUR)
    opens = pd.date_range(start, periods=30, freq="1min")
    flat = dict.fromkeys(("open", "high", "low", "close"), 10_000.0)
    minutes = pd.DataFrame(flat | {"volume": 1000.0}, index=opens)
    ParquetDataCatalog(str(inc.catalog)).write_data(candles_to_bars(minutes, HL, INTERVALS["1m"]))
    waiting = inc.run(start + HOUR)
    (refused,) = waiting.written
    assert waiting.verdict is None and (refused["code"], refused["waiting"]) == (
        "nothing_to_judge",
        True,
    )
    assert waiting.lines[-1].startswith("nothing to judge yet: no ")
    assert refused["reason"] == waiting.lines[-1]
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER, "band", "start"]
    assert inc.run(start + HOUR).written == []  # la misma, seguida: no se repite


def test_a_drawdown_deeper_than_its_band_fails_before_the_end(incubating: Incubating) -> None:
    inc, start = incubating, incubating.start
    inc.run(start)
    # Cae un 30 % dos horas después de empezar, con la Hold ya dentro.
    inc.pull(start - DAY, start + DAY, lambda t: 10_000.0 if t < start + 2 * HOUR else 7_000.0)
    out = inc.run(start + DAY)
    assert out.verdict is not None and (out.verdict["verdict"], out.verdict["early"]) == (
        FAIL,
        True,
    )
    assert "before the end" in out.verdict["reasons"][0] and not out.verdict["final"]
    assert inc.run(start + DAY).written == []


def test_too_many_gaps_warn_halfway_and_give_void_at_the_end(incubating: Incubating) -> None:
    inc, start, end = incubating, incubating.start, incubating.end
    price = rising(start)
    inc.run(start)
    # Un hueco de 100 minutos de 1m el primer día: el tope de 2 días es 57.
    inc.pull(start - DAY, start + DAY, price, holes=range(1500, 1600))
    halfway = inc.run(start + DAY)
    (check,) = halfway.written
    assert check["gaps"]["gaps"] == 100 and check["gaps"]["classes"]["missing"] == 100
    assert check["run"]["gap_minutes_coarse"] > 0  # ejecutado con las de 1h
    assert any("above the limit of 57" in w for w in check["warnings"])
    inc.pull(start + DAY, end + pd.Timedelta(hours=1), price)
    final = inc.run(end + pd.Timedelta(hours=2))
    assert final.verdict is not None and final.verdict["verdict"] == VOID
    # Subió por encima de su p95, pero `void` va antes que `review`.
    assert len(final.verdict["reasons"]) == 2 and "p95" in final.verdict["reasons"][1]


def test_the_band_is_pledged_by_six_hours_after_the_start(incubating: Incubating) -> None:
    inc, start = incubating, incubating.start
    log = trials.location() / band.LOG
    # Inc-8 (Cayi, 2026-12-06: "a", la forma (ii)): pasadas 6 h desde `start`, ya no se apunta
    # su cabecera ni se calcula; dice cuánto llega tarde y cómo congelar otra vez su run.
    with pytest.raises(incubate.Refused) as late:
        inc.run(start + pd.Timedelta(hours=7, minutes=30))
    said = str(late.value)
    assert f"had to be started by {start + 6 * HOUR:%Y-%m-%d %H:%M} UTC (6.0 h after" in said
    assert "1.5 h too late" in said and "Inc-8 open" not in said
    (event,) = [e for e in trials.read().events if e.get("event") == "freeze"]
    assert f"git revert --no-edit {event['commit'][:12]}\n" in said
    assert said.endswith(f"freeze {event['run_id']} --name band")
    with pytest.raises(incubate.Refused, match="0.0 h too late"):
        inc.run(start + pd.Timedelta(hours=6, minutes=1))
    # Ni cabecera ni banda; solo la negativa (A2), una vez.
    (refused,) = inc.chain(refusals=True)
    assert (refused["code"], refused["waiting"]) == ("band_late", False)
    assert refused["reason"] == said
    inc.run(start + pd.Timedelta(hours=6))  # justo en el plazo, sí
    header, line, begun = inc.chain()
    assert (header["event"], line["event"], begun["event"]) == (incubate.HEADER, "band", "start")
    assert band.header_of(line) == {k: header[k] for k in band.HEADER_KEYS}
    # Una cabecera apuntada después del plazo se niega siempre (la cadena, rehecha tras ella).
    lines = inc.chain()  # sin la negativa: la cabecera, la primera
    late = lines[0] | {"at": (start + pd.Timedelta(hours=7)).isoformat(), "prev": None}
    log.write_bytes(json.dumps(late, ensure_ascii=False).encode() + b"\n")
    for later in lines[1:]:
        band.append(strip(later), trials.location())
    with pytest.raises(incubate.Refused, match=r"was pledged at .*To incubate it, revert"):
        inc.run(start + pd.Timedelta(hours=7))


def test_the_deadline_said_in_its_header_is_the_one_that_holds(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la tanda A, s-2 (sonda P7): si `BAND_LATE` cambia con la cabecera ya apuntada,
    # vale el plazo que dijo la cabecera, en `incubate` y en `chain.band_state`.
    inc, start = incubating, incubating.start
    inc.github.push()
    with pytest.raises(timestamp.NotPushed):
        inc.call(start + 4 * HOUR)  # cabecera y banda a las +4 h, en plazo (6 h)
    said = start + timestamp.BAND_LATE
    monkeypatch.setattr(timestamp, "BAND_LATE", pd.Timedelta(hours=3))
    state = chain.band_state(inc.id, trials.location(), chain.read(trials.location()))
    assert (state.deadline, state.on_time) == (said.isoformat(), True)
    assert incubate.deadline_of(inc.id, trials.location(), start) == said
    inc.github.push()
    assert inc.call(start + 5 * HOUR).written[0]["event"] == "start"


def test_a_band_cut_short_after_its_pledge_is_resumed_after_the_deadline(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sonda C del revisor del paso 4 (M-1): empezada a tiempo y acabada tarde.
    inc, start = incubating, incubating.start
    measured: list[str] = []

    def cut_at_the_second(cfg: config.RunConfig, run_id: str) -> dict:
        measured.append(run_id)
        if len(measured) == 2:
            raise Cut
        return MEASURE(cfg, run_id)

    monkeypatch.setattr(band, "measure", cut_at_the_second)
    with pytest.raises(Cut):
        inc.run(start)
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER]
    # Pasado el plazo, con el catálogo y el código iguales: la reanuda, sin repetir la primera.
    out = inc.run(start + pd.Timedelta(hours=9))
    assert [e["event"] for e in out.written] == ["start", "refusal"]
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER, "band", "start"]
    assert [r.rsplit("-", 1)[1] for r in measured] == ["0", "1", "1", "2"]


def test_a_pledge_that_no_longer_holds_is_pledged_again_only_in_time(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    inc, start = incubating, incubating.start

    def cut(cfg: config.RunConfig, run_id: str) -> dict:
        raise Cut

    monkeypatch.setattr(band, "measure", cut)
    with pytest.raises(Cut):
        inc.run(start)
    monkeypatch.setattr(band, "measure", MEASURE)
    # Revisor del corrector del paso 4, m-5: si solo cambió band.py (un commit entre la cabecera
    # y la reanudación), dice que se reanuda desde un checkout con el de entonces.
    log, (header,) = trials.location() / band.LOG, inc.chain()
    kept = log.read_bytes()
    log.unlink()
    band.append(strip(header) | {"band_sha256": "0" * 64}, trials.location())
    with pytest.raises(incubate.Refused, match=r"only band.py changed .band_sha256 differs.: it"):
        inc.run(start + pd.Timedelta(hours=7))
    log.write_bytes(kept)
    # Un `--pull` (el funding de Hyperliquid, que leen las ventanas) tras la cabecera: ya no casa.
    inc.pull(start - DAY, start, rising(start))
    with pytest.raises(incubate.Refused, match=r"started at .*, but data differ since \(a --pull"):
        inc.run(start + pd.Timedelta(hours=7))
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER]
    # En plazo, otra cabecera, y la banda es la suya.
    inc.run(start + HOUR)
    first, second, line = inc.chain()[:3]
    assert (first["event"], second["event"]) == (incubate.HEADER, incubate.HEADER)
    assert first["data"] != second["data"] == line["data"]


@pytest.mark.parametrize("pledge", ["none", "another"])
def test_a_band_that_is_not_the_one_pledged_is_refused(incubating: Incubating, pledge: str) -> None:
    inc, start = incubating, incubating.start
    planned = band.plan(inc.path, inc.repo, trials.location()).header
    other = planned | {"catalog_end": "2000-01-01T00:00:00+00:00"}
    if pledge == "another":
        written = band.append({"event": incubate.HEADER, **other}, trials.location())
        # `compute` no calcula otra que la comprometida.
        with pytest.raises(band.Refused, match="would not be the one pledged.*catalog_end differ"):
            band.compute(inc.path, inc.repo, pledged=written)
    band.compute(inc.path, inc.repo, pledged=planned)  # sin apuntarla, o con otra apuntada
    said = "has no header recorded before it" if pledge == "none" else "catalog_end differ"
    with pytest.raises(incubate.Refused, match=said):
        inc.run(start)
    assert "start" not in [e["event"] for e in inc.chain()]


def test_freeze_says_when_its_incubation_starts_and_the_deadline_of_its_band(
    incubating: Incubating,
) -> None:
    inc, start = incubating, incubating.start
    said = freeze.incubation_next(inc.path, trials.location())
    assert said is not None and said.startswith(
        f"frozen as {inc.id}; its incubation starts at {start:%Y-%m-%d %H:%M} UTC\n"
    )
    assert f"incubate {inc.id}\n  resumes it, and has to start by " in said
    assert f"{start + 6 * HOUR:%Y-%m-%d %H:%M} UTC" in said
    # Si la incubación la rechazaría, nada: `freeze` ya lo dijo (`incubation_refuses`).
    inc.path.write_bytes(inc.path.read_bytes() + b" ")
    assert freeze.incubation_next(inc.path, trials.location()) is None


def test_freeze_and_recover_compute_the_band_in_the_same_command(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Inc-8 = a, la forma (ii): tras congelar, la banda, con el texto antes, como red.
    inc = incubating
    monkeypatch.setattr(store, "REPO", inc.repo)
    monkeypatch.setattr(freeze, "freeze", lambda run_id, name: inc.path)
    monkeypatch.setattr(freeze, "recover", lambda target: inc.path)
    cli.main(["freeze", "some-run", "--name", "band"])
    out = capsys.readouterr().out.splitlines()
    assert out[0] == str(inc.path) and out[1].startswith(f"frozen as {inc.id};")
    assert out[-1].startswith(f"the band of {inc.id}: 3 windows (0 skipped at its start)")
    # Y lo que sigue: la foto y el push, y `incubate` en una terminal (Inc-2 = b).
    assert "`git push origin main registro`); then python -m cayiforge.backtest incubate" in out[-1]
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER, "band"]
    # Solo la banda: el `start` y el run, con `incubate`. `--recover` acaba igual; con la banda
    # ya hecha, la encuentra.
    cli.main(["freeze", "--recover", inc.id])
    assert capsys.readouterr().out.splitlines()[-1].startswith(f"the band of {inc.id}: 3")
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER, "band"]


def test_it_reads_the_catalog_under_its_lock_and_records_its_print(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del paso 4, M-3: nada de leer una serie vieja y otra nueva durante una ingesta.
    inc, start = incubating, incubating.start
    inc.run(start)
    inc.pull(start - DAY, start + DAY, rising(start))
    with open(inc.catalog / ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # una ingesta escribiendo
        with pytest.raises(band.Refused, match="an ingest or a reconstruct is writing"):
            inc.run(start + DAY)  # el candado de la banda (`band.reading`, m-9)
    # Mientras lee, la ingesta que empiece se niega ella.
    simulate = runner.simulate

    def ingest_meanwhile(
        prepared: runner.Prepared, run_id: str, started: pd.Timestamp
    ) -> runner.Result:
        with pytest.raises(
            SystemExit, match="writing to .*, or an incubate, a band or a paper pass is reading"
        ):
            with writes.locked(ParquetDataCatalog(str(inc.catalog))):
                pass
        return simulate(prepared, run_id, started)

    monkeypatch.setattr(runner, "simulate", ingest_meanwhile)
    (check,) = inc.run(start + DAY).written
    one_minute = f"data/bar/{bar_type(HL, INTERVALS['1m'])}/"
    assert any(x["path"].startswith(one_minute) for x in check["data"])
    assert any(x["path"].startswith("data/funding_rate_update/") for x in check["data"])
    # Una escritura cortada (su `.new`), también.
    (inc.catalog / one_minute / "x.parquet.new").write_bytes(b"")
    with pytest.raises(incubate.Refused, match="a write to the catalog is unfinished"):
        inc.run(start + DAY)


def as_a_grid(monkeypatch: pytest.MonkeyPatch, params: dict) -> None:
    """La incubación corre un grid con `params` en vez de la estrategia de la congelada."""
    asked = incubate.incubation_config

    def grid(*args: Any) -> config.RunConfig:  # noqa: ANN401  (los de `incubation_config`)
        return dataclasses.replace(asked(*args), strategy=config.Strategy(GRID, params))

    monkeypatch.setattr(incubate, "incubation_config", grid)


class Bracketed(Strategy):
    """Compra al ver su primera barra, con un stop lejano y un take a 10 200."""

    config: "BracketedConfig"

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)
        self.sent = False

    def on_bar(self, bar: Bar) -> None:
        if self.sent:
            return
        self.sent = True
        iid, qty, make = self.config.instrument_id, Quantity.from_str("0.10000"), self.order_factory
        self.submit_order(make.market(iid, OrderSide.BUY, qty))
        for order, trigger, limit in (
            (make.stop_limit, "9000.0", "8955.0"),
            (make.limit_if_touched, "10200.0", "10149.0"),
        ):
            self.submit_order(
                order(iid, OrderSide.SELL, qty, price=Price.from_str(limit),
                      trigger_price=Price.from_str(trigger), reduce_only=True)
            )  # fmt: skip


class BracketedConfig(StrategyConfig, frozen=True):
    """Lo que necesita `Bracketed`."""

    instrument_id: InstrumentId
    bar_type: BarType


def test_the_verdict_says_what_the_stops_did_inside_a_gap(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    inc, start, end = incubating, incubating.start, incubating.end
    inc.run(start)
    asked = incubate.incubation_config

    def bracketed(*args: Any) -> config.RunConfig:  # noqa: ANN401  (los de `incubation_config`)
        cfg = asked(*args)
        return dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:Bracketed", {}))

    monkeypatch.setattr(incubate, "incubation_config", bracketed)
    # El precio pasa por 10 200 a las 9 h 36 min, dentro de un hueco de 30 minutos.
    price = rising(start)
    inc.pull(start - DAY, start + DAY, price, holes=range(1440 + 555, 1440 + 585))
    halfway = inc.run(start + DAY)
    (check,) = halfway.written
    # Ninguna posición se quedó sin su stop: la cuenta va a 0, y cuál fue la primera ni aparece.
    first = "first_position_without_its_stop"
    assert first in incubate.STOP_CONTEXT and first not in check["run"]
    shown = [k for k in incubate.STOP_CONTEXT if k != first]
    counts, stops = shown[:4], shown[4:]
    assert [check["run"][k] for k in counts] == [0, 1, 0, 0]  # un take lleno y nada más
    got = [check["run"][k] for k in stops]
    assert got[:4] == [25, 0, 0, 1]  # los 5 minutos de después del take ya no tienen nada puesto
    assert got[4] == pytest.approx(check["run"]["total_return"] * 10_000, abs=1)
    # Ningún stop enviado al ver un fill, y ninguna ida y vuelta dentro de una vela.
    assert got[5:] == [0, 0, 0, 0.0, 0.0]
    said = "25 minutes executed on candles coarser than 1m with stops or takes alive"
    assert any(line.startswith(said) and "0 stops and 1 takes" in line for line in halfway.lines)
    by_candle = "stops and takes triggered by the 1m candle, not by Hyperliquid's mark price"
    assert any(line.startswith(by_candle) for line in halfway.lines)
    # En el veredicto, lo mismo, y no lo cambia: es el del juez con sus cifras.
    inc.pull(start + DAY, end + HOUR, price)
    final = inc.run(end + 2 * HOUR)
    judged = final.verdict
    assert judged is not None and [judged["run"][k] for k in stops] == got
    assert any(line.startswith(said) for line in final.lines)
    sealed = json.loads(inc.path.read_text())["incubation"]
    seen = verdict.Seen(
        judged["run"]["total_return"], judged["run"]["max_drawdown"], 2 * 1440, 30, True
    )
    (band_line,) = (e for e in inc.chain() if e["event"] == "band")
    assert judged["verdict"] == verdict.judge(sealed, band_line["windows"], seen).outcome
    assert any(line.startswith(said) for line in inc.run(end + 3 * HOUR).lines)  # al releerlo


class Unprotected(Bracketed):
    """Vende con una límite a la vez que su stop, que se rechaza, y cierra al ver el fill."""

    def on_bar(self, bar: Bar) -> None:
        if self.sent:
            return
        self.sent = True
        iid, qty, make = self.config.instrument_id, Quantity.from_str("0.10000"), self.order_factory
        entry = Price(round(bar.close.as_double() + 2.0, 1), 1)
        self.submit_order(make.limit(iid, OrderSide.SELL, qty, entry))
        self.submit_order(
            make.stop_limit(iid, OrderSide.BUY, qty, price=Price.from_str("12060.0"),
                            trigger_price=Price.from_str("12000.0"), reduce_only=True)
        )  # fmt: skip

    def on_order_filled(self, event: OrderFilled) -> None:
        if event.order_type == OrderType.LIMIT:
            self.close_all_positions(self.config.instrument_id)


class UnprotectedConfig(BracketedConfig, frozen=True):
    """Lo mismo; el config de una estrategia se busca por su nombre."""


def test_an_incubation_says_which_position_never_had_its_stop(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    inc, start = incubating, incubating.start
    inc.run(start)
    asked = incubate.incubation_config

    def unprotected(*args: Any) -> config.RunConfig:  # noqa: ANN401  (los de `incubation_config`)
        cfg = asked(*args)
        return dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:Unprotected", {}))

    monkeypatch.setattr(incubate, "incubation_config", unprotected)
    inc.pull(start - DAY, start + DAY, rising(start))
    halfway = inc.run(start + DAY)
    (check,) = halfway.written
    run = check["run"]
    assert (run["stops_rejected"], run["positions_without_their_stop"]) == (1, 1)
    told = run["first_position_without_its_stop"]
    assert told.startswith("the stop ") and "there was no position for it to close" in told
    assert any(told in line for line in halfway.lines)
    # Y así queda en la cadena.
    assert inc.chain()[-1]["run"]["first_position_without_its_stop"] == told


def wavy(start: pd.Timestamp) -> Prices:
    """Un precio que se mueve siempre (un grid saca de él un rango que no está vacío).

    Contado desde `start`: con la hora del reloj, el run y su veredicto cambiarían según cuándo
    se lance el test.
    """
    return lambda t: round(10_000.0 + 150.0 * math.sin((t - start) / pd.Timedelta(minutes=57)), 1)


@pytest.mark.parametrize(
    ("params", "says"),
    [
        # Revisor de Inc-9 e Inc-7, M-3: sin sus `range_days` previos, con la serie ya en la
        # barra que cierra en `start` − 1 h, esperar no lo arregla.
        ({}, "cannot be prepared: the grid takes its range from the 30 days .* there are only"),
        # Revisor del paso 4, m-2: unos parámetros que la estrategia rechaza no son "aún nada".
        ({"lower": 2.0, "upper": 1.0}, "cannot be prepared: ValueError: .*empty range"),
    ],
)
def test_what_waiting_does_not_fix_is_refused_from_the_first_call(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch, params: dict, says: str
) -> None:
    inc, start = incubating, incubating.start
    as_a_grid(monkeypatch, params)
    inc.pull(
        start - DAY, start - HOUR, wavy(start)
    )  # la última barra de 1h cierra en `start` − 1 h
    with pytest.raises(incubate.Refused, match=says):
        inc.run(start + HOUR)


def test_a_healthy_grid_waits_for_the_pull_that_reaches_its_start(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del corrector del paso 4, M-1 (su sonda P1): la barra que cierra en `start` − 1 h
    # cierra después del sello, así que al congelar nunca está en el catálogo: es esperar.
    inc, start = incubating, incubating.start
    as_a_grid(monkeypatch, {"levels": 5, "range_days": 1, "stop_k": 100.0})
    inc.pull(start - 3 * DAY, start - 2 * HOUR, wavy(start))  # el último `--pull` antes de congelar
    for when in (start - HOUR, start + HOUR):
        out = inc.run(when)
        assert out.verdict is None
        assert out.lines[-1].startswith("nothing recorded up to its start yet: --pull (")
        assert "its range from the 1 days before" in out.lines[-1]
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER, "band", "start"]
    # Tras el `--pull` que pasa de `start`, un `check` normal.
    inc.pull(start - 2 * HOUR, start + 3 * HOUR, wavy(start))
    (check,) = inc.run(start + 3 * HOUR + 5 * MINUTE).written
    assert check["event"] == "check" and not check["final"]


def test_a_lack_of_data_after_strategy_bars_is_refused(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    inc, start = incubating, incubating.start
    inc.run(start)

    def missing(cfg: config.RunConfig, incubation: bool = False) -> runner.Prepared:
        raise runner.MissingData("no Hyperliquid funding")

    monkeypatch.setattr(runner, "prepare", missing)
    # Sin barras de la estrategia tras `start`, es esperar; con ellas, no.
    assert inc.run(start + HOUR).lines[-1] == "nothing recorded after its start yet"
    inc.pull(start - DAY, start + DAY, rising(start))
    with pytest.raises(incubate.Refused, match="cannot be prepared: no Hyperliquid funding"):
        inc.run(start + DAY)


def test_a_verdict_is_shown_only_if_it_holds(incubating: Incubating) -> None:
    # Revisor del paso 4, m-1 (su sonda D): un `verdict` añadido a mano no casa con nada.
    inc, start = incubating, incubating.start
    inc.run(start)
    _, _, begun = inc.chain()
    hashes = trials.read(trials.location(), band.LOG).hashes
    log = trials.location() / band.LOG
    kept = log.read_bytes()
    made_up = {
        "event": "verdict",
        "frozen_id": inc.id,
        "start_line_sha256": "0" * 64,
        "band_line_sha256": "f" * 64,
        "verdict": "pass",
        "early": False,
        "reasons": ["inside its band"],
    }
    band.append(made_up, trials.location())
    with pytest.raises(incubate.Refused, match="not the line of its start, another band"):
        inc.run(start + HOUR)
    # Con los suyos, pero sin lo que escribe `incubate`: tampoco.
    log.write_bytes(kept)
    band.append(
        made_up
        | {
            "start_line_sha256": hashes[first_of(log, "start")],
            "band_line_sha256": begun["band_line_sha256"],
        },
        trials.location(),
    )
    with pytest.raises(incubate.Refused, match="is malformed .KeyError"):
        inc.run(start + HOUR)


def test_it_refuses_what_changes_during_the_run(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del paso 4, m-7: el .json, la estrategia o el simulador, cambiados durante el run.
    inc, start = incubating, incubating.start
    inc.run(start)
    inc.pull(start - DAY, start + DAY, rising(start))
    simulate, original = runner.simulate, inc.path.read_bytes()
    for what, says in (
        ("json", "changed during the incubation run"),
        ("strategy", "the strategy changed"),
        ("simulator", "the simulator changed"),
    ):
        with monkeypatch.context() as m:

            def during(
                prepared: runner.Prepared, run_id: str, started: pd.Timestamp, what: str = what
            ) -> runner.Result:
                if what == "json":
                    inc.path.write_bytes(original + b" ")
                elif what == "strategy":
                    m.setattr(trials, "code_changed", lambda path, sha256: "strategy")
                else:
                    m.setattr(trials, "simulator_sha256", lambda: "0" * 64)
                return simulate(prepared, run_id, started)

            m.setattr(runner, "simulate", during)
            with pytest.raises(incubate.Refused, match=says):
                inc.run(start + DAY)
        inc.path.write_bytes(original)
    assert [e["event"] for e in inc.chain()] == [incubate.HEADER, "band", "start"]


def test_it_refuses_another_simulator_a_running_incubate_rules_it_cannot_judge_and_another_id(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor del paso 4, m-7. Y cada negativa, apuntada con su `code` (A2).
    inc, start = incubating, incubating.start
    inc.run(start)

    def last() -> tuple[str, bool]:
        refused = inc.chain(refusals=True)[-1]
        assert refused["event"] == "refusal"
        return refused["code"], refused["waiting"]

    with monkeypatch.context() as m:
        m.setattr(trials, "simulator_sha256", lambda: "0" * 64)
        with pytest.raises(band.Refused, match="the simulator of today"):
            inc.run(start)
    assert last() == ("simulator_changed", False)
    # Sin el candado de la congelada, no se apunta: otra llamada está escribiendo.
    count = len(inc.chain(refusals=True))
    with open(trials.location() / incubate.LOCKS / f"{inc.id}.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(incubate.Refused, match=f"another incubate of {inc.id} is running"):
            inc.run(start)
    assert len(inc.chain(refusals=True)) == count
    with monkeypatch.context() as m:
        m.setitem(verdict.KNOWN, "start", "somewhere_else")
        with pytest.raises(verdict.Unjudgeable, match="start = "):
            inc.run(start)
    assert last() == ("unjudgeable", False)
    read = band.read_frozen
    with monkeypatch.context() as m:
        m.setattr(
            band, "read_frozen", lambda path: (lambda r: (r[0], r[1] | {"id": "x"}))(read(path))
        )
        with pytest.raises(incubate.Refused, match="says it is x: restore it from git"):
            inc.run(start)
    assert last() == ("frozen_changed", False)


def test_a_refusal_neither_starts_it_nor_changes_how_its_attempt_ended(
    incubating: Incubating,
) -> None:
    # Sonda P8 del revisor de la tanda A: una negativa apuntada solo informa.
    inc, start, root = incubating, incubating.start, trials.location()
    inc.github.push()
    with pytest.raises(timestamp.NotPushed):
        inc.call(start)
    ours = chain.of(inc.id, chain.read(root))
    assert ours.kinds == [] and len(ours.refusals) == 1 and not chain.misshapen(ours.kinds)
    (freeze,) = [e for e in trials.read(root).events if e["event"] == "freeze"]
    ended = attempts.classify(freeze, chain.read(root), root, inc.repo, 1)
    assert ended.ended == attempts.NOT_STARTED


def test_a_refusal_is_recorded_once_in_a_row_and_never_on_a_broken_chain(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A2 (plan del punto 4): la negativa, apuntada con `code`, `reason`, `waiting` y `at`.
    inc, start = incubating, incubating.start
    inc.run(start)
    log = trials.location() / band.LOG
    with monkeypatch.context() as m:
        m.setattr(trials, "simulator_sha256", lambda: "0" * 64)
        with pytest.raises(band.Refused) as caught:
            inc.run(start)
        for _ in range(2):  # las mismas, seguidas: no se repiten
            with pytest.raises(band.Refused):
                inc.run(start)
    refusals = [e for e in inc.chain(refusals=True) if e["event"] == "refusal"]
    assert [e["code"] for e in refusals] == ["not_pushed", "nothing_recorded", "simulator_changed"]
    refused = refusals[-1]
    assert set(refused) == {"v", "at", "event", "frozen_id", "code", "reason", "waiting", "prev"}
    assert refused["reason"] == incubate.said(inc.id, caught.value) and not refused["waiting"]
    # Con la cadena rota, nada: la negativa es la de la cadena, y apuntar no la arreglaría.
    kept = log.read_bytes()
    log.write_bytes(kept + b'{"event": "check", "prev": null}\n')
    broken = log.read_bytes()
    with pytest.raises(incubate.Refused, match="does not follow the previous one"):
        inc.run(start)
    assert log.read_bytes() == broken
    assert incubate.refusal(inc.id, trials.location(), inc.repo, "failed", "x") is None
    log.write_bytes(kept)
    # De una congelada que `freeze` no escribió (ningún evento suyo), tampoco.
    assert incubate.refusal("20270101-000000-x-0000", trials.location(), inc.repo, "x", "y") is None
    assert log.read_bytes() == kept
    # Cada `code` que se puede apuntar está en la tabla, con si basta esperar.
    assert codes_in_the_code() == set(chain.REFUSALS)


def codes_in_the_code() -> set[str]:
    """Los `code` de negativa que escribe el código: los de `Refused`, `NotPushed` y `not_yet`.

    Leídos de su fuente (el que se da por posición, o por nombre, a `Refused`, `NotPushed`, al
    `refused` de `timestamp.pushed` y a `Untied`, y lo que devuelve `not_yet`), y los que da
    `incubate.code_of` por su cuenta.
    """
    found = {"frozen_checks", "unjudgeable", "failed", "band_failed", "not_pushed"}
    at = {"Refused": 1, "NotPushed": 1, "refused": 1, "Untied": 2}
    for module in (incubate, band, timestamp):
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            name = getattr(node.func, "id", "") if isinstance(node, ast.Call) else ""
            if isinstance(node, ast.Call) and name in at:
                given = [
                    *node.args[at[name] : at[name] + 1],
                    *(k.value for k in node.keywords if k.arg == "code"),
                ]
                for arg in given:
                    found |= {
                        c.value
                        for c in ast.walk(arg)
                        if isinstance(c, ast.Constant) and isinstance(c.value, str)
                    }
            if isinstance(node, ast.FunctionDef) and node.name == "not_yet":
                for r in ast.walk(node):
                    if isinstance(r, ast.Return) and isinstance(r.value, ast.Tuple):
                        first = r.value.elts[0]
                        if isinstance(first, ast.Constant) and isinstance(first.value, str):
                            found.add(first.value)
    return found


def last_refusal() -> tuple[str, bool]:
    """El `code` y el `waiting` de la última negativa apuntada en la cadena."""
    refused = [
        e for e in trials.read(trials.location(), band.LOG).events if e["event"] == "refusal"
    ]
    return refused[-1]["code"], refused[-1]["waiting"]


@pytest.mark.parametrize(
    "case",
    [
        "no_terminal",
        "github_unreachable",
        "catalog_busy",
        "not_fetched",
        "github_changed",
        "registry_changed",
    ],
)
def test_each_refusal_records_the_code_of_what_it_asks_for(
    incubating: Incubating, case: str, tmp_path: Path
) -> None:
    # Revisor de la tanda A, m-1 y m-10: el `code` apuntado dice qué pide, no solo que falta algo
    # en GitHub; la tabla dice si basta esperar.
    inc, start = incubating, incubating.start
    with pytest.raises(timestamp.NotPushed):
        inc.call(start)  # la banda
    heads = inc.github.push()
    remote = inc.github.url
    if case == "no_terminal":
        remote = timestamp.REMOTE  # la de verdad, sin terminal (`guard`): no llega a la red
    elif case == "github_unreachable":
        remote = str(tmp_path / "nowhere.git")
    elif case == "catalog_busy":
        inc.call(start + HOUR)  # arranca
    elif case == "not_fetched":
        inc.github.set("main", inc.github.only_here(heads.main))
    elif case == "github_changed":
        days = trials.location() / band.BAND_DAYS / f"{inc.id}.json"
        kept = days.read_bytes()
        days.write_bytes(kept.replace(b'"days"', b'"days" ', 1))
        inc.github.push()  # una foto de GitHub con otro camino: forzada
        git(inc.repo, "update-ref", "refs/heads/registro", heads.registro)
        days.write_bytes(kept)
    else:
        # La foto de GitHub lleva una cadena con una línea que la de aquí no tiene.
        other = tmp_path / "other"
        shutil.copytree(trials.location(), other)
        with (other / band.LOG).open("a") as f:
            f.write('{"event": "check", "frozen_id": "x"}\n')
        inc.github.set("registro", snapshot(inc.repo, other))
        git(inc.repo, "update-ref", "refs/heads/registro", heads.registro)
    if case == "catalog_busy":
        with open(inc.catalog / ".lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # una ingesta escribiendo
            with pytest.raises(band.Refused):
                inc.call(start + 2 * HOUR)
    else:
        with pytest.raises(timestamp.NotPushed) as caught:
            incubate.incubate(inc.id, inc.repo, trials.location(), start + HOUR, remote)
        assert caught.value.code == case
    assert last_refusal() == (case, chain.REFUSALS[case])
    assert chain.REFUSALS[case] is (case in ("github_unreachable", "catalog_busy"))


def test_the_command_says_any_value_error_and_a_liquidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Revisor del paso 4, m-3 y m-4.
    def failing(frozen_id: str) -> incubate.Outcome:
        raise ValueError("not numbers")

    monkeypatch.setattr(incubate, "incubate", failing)
    with pytest.raises(SystemExit, match="^incubate x failed: ValueError: not numbers$"):
        incubate.command("x")
    run = {"used": {"end": "2026-12-13T19:00:00+00:00"}, "total_return": -1.0, "max_drawdown": -1.0}
    event = {
        "run": run | {"status": "liquidated"},
        "gaps": {"gaps": 0, "minutes": 2880},
        "thresholds": {"total_return_p5": 0.0, "total_return_p95": 0.1, "drawdown_depth_p95": 0.1},
    }
    assert "seen up to 2026-12-13T19:00:00+00:00 (liquidated): " in incubate.seen_lines(event)[0]


@pytest.mark.parametrize("repeated", ["same", "other figures", "other data", "error", "os error"])
def test_the_final_verdict_repeats_a_few_windows_of_its_band(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch, repeated: str
) -> None:
    # Inc-11.
    inc, start, end = incubating, incubating.start, incubating.end
    inc.run(start)
    inc.pull(start - DAY, end + HOUR, rising(start))
    measured: list[str] = []

    def measure(cfg: config.RunConfig, run_id: str) -> dict:
        measured.append(run_id)
        row = MEASURE(cfg, run_id)
        if repeated in ("error", "os error") and len(measured) == 2:
            raise (OSError if repeated == "os error" else ValueError)("it failed")
        if repeated in ("same", "error", "os error"):
            return row
        moved = row | {"total_return": row["total_return"] + 0.01}
        return moved | ({"data_read_sha256": "0" * 64} if repeated == "other data" else {})

    monkeypatch.setattr(band, "measure", measure)
    if repeated in ("other figures", "error", "os error"):
        # Con los mismos datos y otras cifras, la banda no es la de este código: sin veredicto.
        # Revisor del corrector del paso 4, m-6: con las cifras, y apuntado en un `check`.
        # Con otro fallo, tampoco; "Run it again" solo si es pasajero.
        says = {
            "other figures": r"same data, gives other figures .total_return \S+ in the band, \S+ n",
            "error": r"window 1 .* \(ValueError: it failed\), .* fail the same way",
            "os error": r"window 1 .* \(OSError: it failed\), so no verdict\. Run it again",
        }[repeated]
        with pytest.raises(incubate.Refused, match=says):
            inc.run(end + 2 * HOUR)
        check = inc.chain()[-1]
        assert check["event"] == "check" and check["final"] and "verdict" not in check
        assert check["refused"].startswith("window ")
        last = check["rechecked"][-1]
        if repeated == "other figures":
            assert last["k"] == 0 and set(last["differ"]) == {"total_return"}
        else:
            assert last["k"] == 1 and last["error"].endswith("it failed")
        return
    judged = inc.run(end + 2 * HOUR).verdict
    assert judged is not None and judged["final"]
    # Las de la semilla, el sha256 de la línea del `start`: con 3 ventanas, las tres.
    seed = trials.read(trials.location(), band.LOG).hashes[2]
    picked = incubate.sample(seed, 3, incubate.RECHECKED)
    assert [r["k"] for r in judged["rechecked"]] == picked == [0, 1, 2]
    assert measured == [f"recheck-{inc.id}-{k}" for k in picked]
    same = repeated == "same"
    assert all(r["same_data"] is same and r["same"] is same for r in judged["rechecked"])
    # Con otros datos (Binance corrigió), solo avisa: el veredicto sigue.
    assert same != any("reads other data than when the band" in w for w in judged["warnings"])


def test_the_windows_repeated_depend_only_on_the_seed() -> None:
    picked = incubate.sample("a" * 64, 334, 10)
    assert picked == incubate.sample("a" * 64, 334, 10) == sorted(set(picked))
    assert len(picked) == 10 and all(0 <= k < 334 for k in picked)
    assert incubate.sample("b" * 64, 334, 10) != picked
    assert incubate.sample("a" * 64, 4, 10) == [0, 1, 2, 3]


def test_it_refuses_another_band_a_retouched_frozen_and_another_start(
    incubating: Incubating,
) -> None:
    inc, start = incubating, incubating.start
    inc.run(start)
    # El .json retocado: `timestamp.require`.
    original = inc.path.read_bytes()
    inc.path.write_bytes(original + b" ")
    with pytest.raises(SystemExit):
        inc.run(start)
    inc.path.write_bytes(original)
    # Un `start` que no es el suyo (otras fechas): se niega.
    log = trials.location() / band.LOG
    lines, k = log.read_bytes().splitlines(), first_of(log, "start")
    log.write_bytes(b"\n".join(lines[:k]) + b"\n")
    band.append(
        strip(json.loads(lines[k])) | {"end": "2000-01-01T00:00:00+00:00"}, trials.location()
    )
    with pytest.raises(incubate.Refused, match="is not this one .end differ"):
        inc.run(start)
    log.write_bytes(b"\n".join(lines) + b"\n")
    # Dos bandas: `band.find` se niega, y no se calcula otra.
    band.append(strip(json.loads(lines[1])), trials.location())
    with pytest.raises(band.Refused, match="has 2 bands"):
        inc.run(start)


def test_a_record_of_the_gaps_that_shrinks_is_refused_and_one_missing_is_not_zero(
    incubating: Incubating,
) -> None:
    inc, start, end = incubating, incubating.start, incubating.end
    price = rising(start)
    inc.run(start)
    rebuilt = inc.archive / reconstruct.LOG
    record = {
        "at": f"{start:{ledger.TIME_FORMAT}}",
        "event": "filled",
        "bar_type": str(bar_type(HL, INTERVALS["1m"])),
        "minutes": [[(start - DAY).value // 1_000_000, 1.0, 1.0, 1.0, 1.0, 1.0, 1]],
    }
    ledger.append(rebuilt, record)
    inc.pull(start - DAY, start + DAY, price)
    (check,) = inc.run(start + DAY).written
    assert check["logs"][reconstruct.LOG]["bytes"] == rebuilt.stat().st_size > 0
    # Encoge: se niega, sin apuntar nada.
    kept = rebuilt.read_bytes()
    rebuilt.write_bytes(b"")
    with pytest.raises(incubate.Refused, match="no longer starts with the"):
        inc.run(start + DAY)
    # Crecer sí vale.
    rebuilt.write_bytes(kept)
    ledger.append(rebuilt, record)
    assert inc.run(start + DAY).written[0]["event"] == "check"
    # Sin uno de los registros no se puede contar: nunca 0 huecos, y al final, sin veredicto.
    (inc.archive / ledger.FILLS_LOG).unlink()
    inc.pull(start + DAY, end + pd.Timedelta(hours=1), price)
    (uncounted,) = inc.run(end + pd.Timedelta(hours=2)).written
    assert uncounted["event"] == "check" and uncounted["final"] and "logs" not in uncounted
    assert "CannotCount" in uncounted["gaps"]["error"] and "gaps" not in uncounted["gaps"]
    assert any("could not be counted" in w for w in uncounted["warnings"])


def test_after_its_end_without_the_data_it_asks_for_a_pull(incubating: Incubating) -> None:
    inc, start, end = incubating, incubating.start, incubating.end
    inc.run(start)
    inc.pull(start - DAY, end - pd.Timedelta(hours=1), rising(start))
    out = inc.run(end + 3 * DAY)
    (check,) = out.written
    assert check["event"] == "check" and not check["final"]
    text = "\n".join(out.lines)
    assert "--pull and run it again for its verdict" in text
    # Revisor del corrector del paso 4, m-4: con la ventana acabada, no "has not ended".
    assert out.lines[-1] == "no verdict yet: the catalog does not reach its end yet"
    # Mejora Continua, run 37: la última vela tiene más de 2,5 días.
    assert "h ago: --pull within" in text


def test_no_final_verdict_while_the_series_of_the_strategy_does_not_reach_the_end(
    incubating: Incubating,
) -> None:
    # Sonda A del revisor del paso 4 (B-1): un `--pull` cortado entre series.
    inc, start, end = incubating, incubating.start, incubating.end
    inc.run(start)
    up = rising(start)

    def price(t: pd.Timestamp) -> float:  # sube el primer día y se hunde un 30 % el segundo
        return up(t) if t < start + DAY + 2 * HOUR else 7_000.0

    # Todo hasta pasado `end`, salvo la de 1h, que se queda en el día 1.
    inc.pull(start - DAY, end + HOUR, price, series=[s for s in SERIES if s != "1h"])
    inc.pull(start - DAY, start + DAY, price, series=["1h"])
    out = inc.run(end + 2 * HOUR)
    (check,) = out.written
    assert check["event"] == "check" and not check["final"] and out.verdict is None
    assert check["reach"]["1h"] == {
        "last": (start + DAY).isoformat(),
        "needed": (end - HOUR).isoformat(),
    }
    assert check["reach"]["1m"]["last"] == (end + HOUR).isoformat()
    text = "\n".join(out.lines)
    assert "1h reaches" in text and "--pull and run it again for its verdict" in text
    # Lo visto es hasta donde llegó el run, no la cola del 1m.
    assert f"seen up to {(start + DAY + HOUR).isoformat()}" in text
    # Con el resto del `--pull`, el veredicto: el día 2 se ve, y suspende.
    inc.pull(start + DAY, end + HOUR, price, series=["1h"])
    judged = inc.run(end + 3 * HOUR).verdict
    assert judged is not None and judged["final"] and judged["verdict"] == FAIL
    assert judged["run"]["used"]["end"] == end.isoformat()


@pytest.mark.parametrize(
    ("hole", "count", "first"),
    [("middle", 38, HOUR * 0), ("first", 42, 6 * HOUR)],
)
def test_strategy_bars_missing_inside_the_final_run_warn_and_do_not_refuse(
    incubating: Incubating, hole: str, count: int, first: pd.Timedelta
) -> None:
    # Revisor del corrector del paso 4, m-1 (su sonda P2): `reach` solo mira la última barra.
    # Avisa y no niega: un agujero real del exchange no se llena nunca.
    inc, start, end = incubating, incubating.start, incubating.end
    inc.run(start)
    price = rising(start)
    inc.pull(start - DAY, end + HOUR, price, series=[s for s in SERIES if s != "1h"])
    if hole == "middle":  # faltan las 10 barras de 1h que cierran de start + 11 h a start + 20 h
        inc.pull(start - DAY, start + 10 * HOUR, price, series=["1h"])
        inc.pull(start + 20 * HOUR, end + HOUR, price, series=["1h"])
    else:  # faltan las 6 primeras: la serie de 1h empieza en start + 5 h
        inc.pull(start + 5 * HOUR, end + HOUR, price, series=["1h"])
    judged = inc.run(end + 2 * HOUR).verdict
    assert judged is not None and judged["final"] and judged["verdict"] == REVIEW
    assert judged["bars"] == {"count": count, "expected": 48}
    assert judged["run"]["used"]["start"] == (start + first).isoformat()
    (warning,) = [w for w in judged["warnings"] if "bars that close from" in w]
    assert f"has {count} of the 48 1h bars" in warning
    assert (f"the first at {start + first}" in warning) == (hole == "first")


def test_no_final_verdict_without_the_funding_of_the_last_hour(incubating: Incubating) -> None:
    # Sonda B del revisor del paso 4 (B-1): el funding es lo último que escribe un `--pull`.
    inc, start, end = incubating, incubating.start, incubating.end
    inc.run(start)
    price = rising(start)
    # El funding (0,05 %/h, menos de lo que sube), solo el primer día.
    inc.pull(start - DAY, end + HOUR, price, series=[s for s in SERIES if s != incubate.FUNDING])
    inc.pull(start, start + DAY, price, series=[incubate.FUNDING], rate=0.0005)
    (check,) = inc.run(end + 3 * DAY).written
    assert check["event"] == "check" and not check["final"]
    # Con el 1m en `end`, el aviso de MC37 ya no viene a cuento (revisor del paso 4, m-5).
    assert not any("h ago: --pull" in w for w in check["warnings"])
    paid = pd.Timestamp(check["reach"][incubate.FUNDING]["last"])
    assert paid == start + DAY - HOUR + pd.Timedelta("48ms")
    assert any("funding reaches" in w for w in check["warnings"])
    # Con el que faltaba, cuesta más: el veredicto, con el funding entero.
    inc.pull(start + DAY, end, price, series=[incubate.FUNDING], rate=0.0005)
    judged = inc.run(end + 3 * DAY).verdict
    assert judged is not None and judged["final"]
    assert judged["run"]["total_return"] < check["run"]["total_return"] - 0.01


@pytest.mark.parametrize(
    "kinds",
    [["check"], ["start", "start"], ["start", "verdict", "verdict"], ["start", "verdict", "check"]],
)
def test_what_it_recorded_must_be_what_it_writes(
    tmp_path: Path,
    repo: Path,  # noqa: F811
    kinds: list[str],
) -> None:
    for kind in kinds:
        band.append({"event": kind, "frozen_id": "x"}, tmp_path)
    band.append({"event": "check", "frozen_id": "another"}, tmp_path)
    with pytest.raises(incubate.Refused, match="is not what incubate writes"):
        incubate.Ours.read("x", tmp_path, repo)
    assert incubate.Ours.read("nobody", tmp_path, repo).start is None


def test_the_cli_refuses_an_id_and_loads_the_gaps_only_for_incubate() -> None:
    with pytest.raises(SystemExit, match="is not the id of a frozen"):
        cli.main(["incubate", "../x"])
    # Importar `gaps` arrastra reconstruct e ingest: solo `incubate` lo carga (revisor del paso
    # 2, m-4).
    code = "import sys, cayiforge.backtest.__main__; print(' '.join(sys.modules))"
    loaded = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.split()
    assert "cayiforge.backtest.__main__" in loaded
    assert not {"cayiforge.backtest.incubate", "cayiforge.backtest.gaps"} & set(loaded)


def test_incubate_all_goes_through_the_frozen_without_a_verdict_one_by_one(
    incubating: Incubating, capsys: pytest.CaptureFixture[str]
) -> None:
    # A3 (plan del punto 4): las del árbol sin veredicto, una a una; una que se niega no para a
    # las demás, y un resumen al final.
    inc, start, root = incubating, incubating.start, trials.location()
    folder = inc.repo / trials.FROZEN
    # Antes de la de verdad (por su id): una que `freeze` no escribió, y otra ya juzgada.
    fake, judged = "20000101-000000-fake-0000", "20000102-000000-judged-0000"
    (folder / f"{fake}.json").write_text(json.dumps({"id": fake}))
    (folder / f"{judged}.json").write_text(json.dumps({"id": judged}))
    band.append({"event": "start", "frozen_id": judged}, root)
    band.append({"event": "verdict", "frozen_id": judged, "verdict": "pass"}, root)
    (folder / "notes.json").write_text("{}")  # no es una congelada: su negativa, sin más
    inc.github.push()

    def every(now: pd.Timestamp) -> incubate.Round:
        return incubate.incubate_all(inc.repo, root, now, inc.github.url, say=print)

    # La primera vuelta calcula la banda de la de verdad, que espera al push para arrancar.
    first = every(start)
    assert [(s.frozen_id, s.state) for s in first.rows] == [
        (fake, incubate.REFUSED),
        (inc.id, incubate.REFUSED),
        ("notes", incubate.REFUSED),
    ]
    assert first.rows[1].said.startswith(f"the band of {inc.id} is recorded")
    assert "'notes' is not the id of a frozen" in first.rows[2].said
    # La juzgada, saltada y dicha (revisor de la tanda A, m-9).
    assert (first.folder, first.found, first.judged) == (folder, 4, [judged]) and first.failed
    # Ni de la falsa ni de la juzgada se apunta nada: solo lo de la de verdad.
    assert {e["frozen_id"] for e in inc.chain(refusals=True)} == {judged, inc.id}
    # Tras el push, arranca y espera a sus datos; las otras, igual que antes.
    inc.github.push()
    second = every(start + HOUR)
    assert [s.state for s in second.rows] == [
        incubate.REFUSED,
        incubate.WAITING,
        incubate.REFUSED,
    ]
    assert second.rows[1].said == "nothing recorded after its start yet"
    shown = capsys.readouterr().out
    assert f"== {inc.id}\nincubation of {inc.id}: from {start}" in shown
    assert f"== {judged}" not in shown
    text = incubate.summary_lines(second)
    assert text[:3] == [
        f"looked in {folder}: 4 .json",
        f"1 with a verdict, skipped: {judged}",
        "3 frozen without a verdict:",
    ]
    assert text[4] == f"  {inc.id}  waiting  nothing recorded after its start yet"
    # Con un día grabado, un `check`.
    inc.pull(start - DAY, start + DAY, rising(start))
    assert every(start + DAY + 5 * MINUTE).rows[1].state == incubate.CHECKED
    empty = incubate.Round(folder, 0, [], [], [], [], [])
    assert incubate.summary_lines(empty) == [
        f"looked in {folder}: 0 .json",
        "no frozen config without a verdict here: nothing to incubate",
    ]


def test_incubate_all_goes_on_after_a_crash_and_says_what_waits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Revisor de la tanda A, m-3 y m-6 (sondas P4 y P6): una que revienta con algo que no es una
    # negativa no para a las demás, y una negativa de esperar (`catalog_busy`) no es un error.
    folder = tmp_path / trials.FROZEN
    folder.mkdir(parents=True)
    ids = ["20270101-000000-a-0000", "20270102-000000-b-0000", "20270103-000000-c-0000"]
    for frozen_id in ids:
        (folder / f"{frozen_id}.json").write_text("{}")

    def fake(frozen_id: str, *args: object) -> incubate.Outcome:
        if frozen_id == ids[0]:
            raise NotImplementedError("an order the simulator does not model")
        if frozen_id == ids[1]:
            raise band.Refused("the catalog is being written", "catalog_busy")
        return incubate.Outcome([], None, ["fine"])

    monkeypatch.setattr(incubate, "incubate", fake)
    told: list[str] = []
    went = incubate.incubate_all(tmp_path, trials.location(), say=told.append)
    crashed = (
        f"incubate {ids[0]} {incubate.CRASHED}: NotImplementedError: an order the simulator does "
        "not model"
    )
    # También puede ser de la estrategia, y no lo llama fallo del programa sin más.
    assert "if the error says what the strategy did" in crashed and "a bug and not" not in crashed
    assert [(s.state, s.said) for s in went.rows] == [
        (incubate.ERROR, crashed),
        (incubate.WAITING, "the catalog is being written"),
        (incubate.CHECKED, "fine"),
    ]
    assert went.failed
    # Revisor de la tanda B, m-A1: la que revienta, ruidosa y con su traza, sin parar a las demás.
    assert told[0].startswith(f"== {ids[0]}\n{crashed}\nTraceback (most recent call last):\n")
    assert 'raise NotImplementedError("an order the simulator does not model")' in told[0]
    assert told[1:] == [f"== {ids[1]}\nthe catalog is being written\n", f"== {ids[2]}\nfine\n"]
    monkeypatch.setattr(store, "REPO", tmp_path)
    with pytest.raises(SystemExit) as caught:
        incubate.all_command()
    assert f"  {ids[0]}  error    {crashed}" in str(caught.value.code)
    assert isinstance(caught.value.code, str)  # sale con 1, no con 0
    assert "Traceback (most recent call last)" in capsys.readouterr().out
    # Solo esperando: sale sin error.
    (folder / f"{ids[0]}.json").unlink()
    assert "2 frozen without a verdict:" in incubate.all_command()
    capsys.readouterr()


def test_an_unexpected_exception_leaves_no_refusal_and_goes_out_loud(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la tanda B, m-A1 (decidido por el coordinador principal): una excepción
    # imprevista es un fallo del programa, no una negativa. Sale tal cual, con su traza, y no
    # deja línea `refusal`; un `ValueError` llano, en cambio, sí (`code` failed).
    inc = incubating
    before = inc.chain(refusals=True)

    def broken(*args: object) -> incubate.Outcome:
        raise RuntimeError("a bug")

    monkeypatch.setattr(incubate, "incubate_locked", broken)
    with pytest.raises(RuntimeError, match="^a bug$"):
        inc.call(inc.start)
    assert inc.chain(refusals=True) == before

    def plain(*args: object) -> incubate.Outcome:
        raise ValueError("not numbers")

    monkeypatch.setattr(incubate, "incubate_locked", plain)
    with pytest.raises(ValueError, match="^not numbers$"):
        inc.call(inc.start)
    (line,) = inc.chain(refusals=True)[len(before) :]
    assert (line["event"], line["code"]) == ("refusal", "failed")


def test_incubate_all_with_a_broken_chain_says_why_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Revisor de la tanda A, m-2 (sonda P3).
    root = trials.location()
    root.mkdir(parents=True, exist_ok=True)
    (root / band.LOG).write_bytes(b'{"event": "check", "prev": "x"}\n')
    monkeypatch.setattr(store, "REPO", tmp_path)
    with pytest.raises(SystemExit) as caught:
        cli.main(["incubate", "--all"])
    assert caught.value.code == f"{root / band.LOG}: line 1 does not follow the previous one"


def test_incubate_all_says_the_frozen_of_the_registry_that_are_not_in_this_checkout(
    incubating: Incubating,
) -> None:
    # Revisor de la tanda A, m-5: desde un checkout por detrás de main, o con una revertida.
    inc, root = incubating, trials.location()
    behind = inc.repo.parent / "behind"
    git(inc.repo, "worktree", "add", "-q", "--detach", str(behind), "HEAD~1")
    went = incubate.incubate_all(behind, root, inc.start, inc.github.url)
    assert (went.found, went.rows, went.elsewhere, went.reverted) == (0, [], [inc.id], [])
    text = incubate.summary_lines(went)
    assert text[-1].startswith("not in this checkout (1, without a verdict; the commit of their")
    assert text[-1].endswith(f"on another branch): {inc.id}")
    # Revertida aquí: el commit de su `freeze` sí está en HEAD.
    git(inc.repo, "-c", "user.name=t", "-c", "user.email=t@t", "revert", "--no-edit", "HEAD")
    went = incubate.incubate_all(inc.repo, root, inc.start, inc.github.url)
    assert (went.rows, went.elsewhere, went.reverted) == ([], [], [inc.id])


def test_a_retired_frozen_is_final_anchored_and_never_frozen_again(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Inc-12 = c: retirarla es una línea más de la cadena, con su porqué, y es
    # definitiva; no abre ningún reintento (revisor de la tanda A, m-4).
    inc, start, root = incubating, incubating.start, trials.location()
    inc.run(start + HOUR)  # banda y arranque: atascada, digamos
    monkeypatch.setattr(store, "REPO", inc.repo)
    for argv, said in (
        (["incubate", "--all", "--retire", "x"], None),
        (["incubate", inc.id, "--retire", "  "], "needs its reason"),
    ):
        with pytest.raises(SystemExit) as caught:
            cli.main(argv)
        assert caught.value.code == 2 if said is None else said in str(caught.value.code)
    before = inc.chain(refusals=True)
    cli.main(["incubate", inc.id, "--retire", "stuck at its close"])
    assert f"{inc.id} retired at " in capsys.readouterr().out
    after = inc.chain(refusals=True)
    assert after[:-1] == before
    line = after[-1]
    assert set(line) == {"v", "at", "event", "frozen_id", "reason", "prev"}
    assert (line["event"], line["reason"]) == ("retired", "stuck at its close")
    recorded = chain.of(inc.id, chain.read(root))
    assert recorded.retired is not None and recorded.retired.event == line
    assert not recorded.misplaced and not chain.misshapen(recorded.kinds)
    # Definitiva: `incubate` se niega con su `code`, y no escribe nada más (ni la negativa).
    inc.pull(start - DAY, inc.end + HOUR, rising(start))
    for call in (
        lambda: inc.call(inc.end + 2 * HOUR),
        lambda: incubate.band_now(inc.id, inc.repo, root, start),
        lambda: incubate.retire(inc.id, "again", inc.repo, root),
    ):
        with pytest.raises(incubate.Refused) as refused:
            call()
        assert refused.value.code == "retired" and "stuck at its close" in str(refused.value)
    assert inc.chain(refusals=True) == after
    # No abre ningún reintento: para Inc-10, abandonada.
    (freeze,) = [e for e in trials.read(root).events if e["event"] == "freeze"]
    ended = attempts.classify(freeze, chain.read(root), root, inc.repo, 1)
    assert ended.ended == attempts.ABANDONED and ended.why is not None
    assert "retired on " in ended.why and "(stuck at its close)" in ended.why
    # `--all` la salta y lo dice, sin error.
    went = incubate.incubate_all(inc.repo, root, inc.end + 2 * HOUR, inc.github.url)
    assert (went.rows, went.retired, went.failed) == ([], [inc.id], False)
    assert f"1 retired, skipped: {inc.id}" in incubate.summary_lines(went)
    # Va a la foto y a GitHub como las demás líneas, y quitarla después no pasa.
    heads = inc.github.push()
    saved = git(inc.repo, "show", f"{heads.registro}:trials/{band.LOG}").splitlines()
    assert json.loads(saved[-1]) == line
    log = root / band.LOG
    log.write_bytes(b"".join(log.read_bytes().splitlines(keepends=True)[:-1]))
    assert "does not start with its snapshot" in str(chain.not_grown(root, inc.repo))
    with pytest.raises(incubate.Refused, match="does not start with its snapshot"):
        inc.call(inc.end + 2 * HOUR)


def test_an_earlier_attempt_is_not_retired_nor_listed_once_frozen_again(
    incubating: Incubating,
) -> None:
    # Revisor de la tanda B, M-A1 (su sonda P8): una congelada sin arrancar, revertida y
    # congelada otra vez, va sellada en el intento nuevo. Retirarla la haría abandonada, y el
    # nuevo se negaría para siempre (`attempts_changed`): 182 días perdidos por una limpieza.
    inc, root = incubating, trials.location()
    event = trials.read().events[-1]
    (inc.repo / ".git" / "info" / "exclude").write_text("data\n")  # lo de juguete no es del árbol
    rel = f"{trials.FROZEN}/{inc.id}.json"
    commit = git(inc.repo, "log", "--format=%H", "-1", "--", rel).strip()
    git(inc.repo, "-c", "user.name=t", "-c", "user.email=t@t", "revert", "--no-edit", commit)
    went = incubate.incubate_all(inc.repo, root, inc.start, inc.github.url)
    assert went.reverted == [inc.id]  # revertida y sin sucesora: se dice
    second = Incubating(freeze_in(inc.repo, event["run_id"], "band-2"), inc.repo, inc.github)
    sealed = json.loads(second.path.read_text())
    assert [(a["id"], a["ended"]) for a in sealed["previous_attempts"]] == [
        (inc.id, attempts.NOT_STARTED)
    ]
    later = attempts.successor(inc.id, trials.read().events)
    assert later is not None and later["id"] == second.id
    assert attempts.successor(second.id, trials.read().events) is None
    start = second.start
    assert second.run(start + HOUR).written[0]["event"] == "start"
    # `--all` ya no la lista, y `--retire` se niega, sin escribir nada.
    went = incubate.incubate_all(second.repo, root, start + 2 * HOUR, inc.github.url)
    assert (went.reverted, went.elsewhere) == ([], [])
    before = second.chain(refusals=True)
    with pytest.raises(incubate.Refused) as refused:
        incubate.retire(inc.id, "superseded by band-2", inc.repo, root)
    assert str(refused.value).startswith(
        f"{inc.id} is an earlier attempt of band-2 ({second.id}), frozen again later, which "
        "carries it sealed in its previous_attempts"
    )
    assert second.chain(refusals=True) == before
    # El nuevo sigue: su primer día, un `check`.
    second.pull(start - DAY, start + DAY, rising(start))
    assert [e["event"] for e in second.call(start + DAY + 5 * MINUTE).written] == ["check"]


def test_an_earlier_void_attempt_is_not_retired_once_frozen_again(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Lo mismo con un intento que acabó sin veredicto por huecos (`void`): ya tenía veredicto,
    # pero lo que dice `--retire` es por qué de verdad no se retira.
    inc, root = incubating, trials.location()
    event = trials.read().events[-1]
    windows_over(monkeypatch)
    judged(event, started(event))
    snapshot(inc.repo, root)
    (inc.repo / ".git" / "info" / "exclude").write_text("data\n")
    second = Incubating(freeze_in(inc.repo, event["run_id"], "band-2"), inc.repo, inc.github)
    with pytest.raises(incubate.Refused, match=f"^{inc.id} is an earlier attempt of band-2"):
        incubate.retire(inc.id, "void, superseded", inc.repo, root)
    later = attempts.successor(inc.id, trials.read().events)
    assert later is not None and later["id"] == second.id


def test_a_retired_line_only_holds_as_the_last_one_of_its_frozen(incubating: Incubating) -> None:
    # Inc-12: retirarla sin arrancar también es definitivo; una línea suya después del `retired`
    # (a mano) no es lo que escribe `incubate`, y entonces no se sabe cómo acabó.
    inc, root = incubating, trials.location()
    incubate.retire(inc.id, "not worth it", inc.repo, root)
    (freeze,) = [e for e in trials.read(root).events if e["event"] == "freeze"]
    ended = attempts.classify(freeze, chain.read(root), root, inc.repo, 1)
    assert ended.ended == attempts.ABANDONED  # sin arrancar, tampoco abre un reintento
    band.append({"event": "check", "frozen_id": inc.id}, root)
    recorded = chain.of(inc.id, chain.read(root))
    assert recorded.misplaced and recorded.retired is not None
    ended = attempts.classify(freeze, chain.read(root), root, inc.repo, 1)
    assert ended.ended == attempts.UNKNOWN
    with pytest.raises(incubate.Refused, match="a retired line, only as its last one"):
        incubate.Ours.read(inc.id, root, inc.repo)
    # Y una que `freeze` no escribió no se retira.
    with pytest.raises(incubate.Refused, match="has no freeze event"):
        incubate.retire("20270101-000000-x-0000", "why", inc.repo, root)


def test_the_cli_takes_an_id_or_all_but_not_both() -> None:
    for argv in (["incubate"], ["incubate", "--all", "20261204-120000-sample-ab12"]):
        with pytest.raises(SystemExit) as caught:
            cli.main(argv)
        assert caught.value.code == 2


def test_the_line_of_an_event_hashes_as_the_chain_reads_it(tmp_path: Path) -> None:
    line = band.append({"event": "start", "frozen_id": "x", "text": "ñ"}, tmp_path)
    assert incubate.line_sha256(line) == trials.read(tmp_path, band.LOG).hashes[-1]
    assert hashlib.sha256((tmp_path / band.LOG).read_bytes().rstrip(b"\n")).hexdigest() == (
        incubate.line_sha256(line)
    )


def test_a_second_attempt_says_so_and_ties_the_void_of_the_first_to_github(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inc-10 = a': la congelada nueva lleva sellado el intento sin veredicto. `incubate` comprueba
    # en cada llamada que sigue siendo el de la cadena, lo dice lo primero, y arranca solo con la
    # línea de ese `void` ya en la foto de GitHub: en la misma pregunta, sin toque nuevo.
    inc, root = incubating, trials.location()
    event = trials.read().events[-1]
    # Sin veredicto por huecos, a mano. El reloj de `freeze` y de `incubate` es el de verdad, y
    # la ventana de ese `start` acaba dentro de unos días: se da por acabada.
    windows_over(monkeypatch)
    verdict = judged(event, started(event))
    void = sha256_of(verdict)
    snapshot(inc.repo, root)
    (inc.repo / ".git" / "info" / "exclude").write_text("data\n")  # lo de juguete no es del árbol
    second = Incubating(freeze_in(inc.repo, event["run_id"], "band-2"), inc.repo, inc.github)
    sealed = json.loads(second.path.read_text())
    assert [a["id"] for a in sealed["previous_attempts"]] == [inc.id]
    assert sealed["incubation_head"] == void

    tied: dict[str, list[list[str]]] = {"pushed": [], "untied": []}
    pushed, untied = timestamp.pushed, timestamp.untied

    def asking(
        path: Path,
        registry: Path,
        lines: Iterable[timestamp.Line] = (),
        since: timestamp.Heads | None = None,
        remote: str = timestamp.REMOTE,
        files: Iterable[timestamp.Blob] = (),
    ) -> timestamp.Heads:
        lines = list(lines)
        tied["pushed"].append([line.sha256 for line in lines])
        return pushed(path, registry, lines, since, remote, files)

    def locally(
        path: Path, registry: Path, heads: timestamp.Heads, lines: Iterable[timestamp.Line] = ()
    ) -> timestamp.Untied | None:
        lines = list(lines)
        tied["untied"].append([line.sha256 for line in lines])
        return untied(path, registry, heads, lines)

    monkeypatch.setattr(timestamp, "pushed", asking)
    monkeypatch.setattr(timestamp, "untied", locally)
    start = second.start
    first = second.run(start + HOUR)
    begun, _ = first.written  # y la negativa de esperar
    assert begun["event"] == "start" and begun["frozen_id"] == second.id
    assert set(begun["code"]) == {"incubate", "verdict", "gaps", "band", "chain", "attempts"}
    # Lo primero que dice, como el panel.
    day = f"{pd.Timestamp(verdict['at']):%Y-%m-%d}"
    assert first.lines[0] == (
        f"2nd attempt · the 1st ended with no verdict (void) at -12.03% ({day})"
    )
    assert first.lines[1].startswith(f"incubation of {second.id}: from {start} to ")
    # Al arrancar, GitHub tiene que llevar la línea de su banda y la del `void` del primero.
    band_line = chain.of(second.id, chain.read(root)).bands[0].sha256
    assert tied == {"pushed": [[band_line, void]], "untied": []}
    # Y cada llamada de en medio lo coteja en local con las cabezas de su `start`.
    second.pull(start - DAY, start + DAY, rising(start))
    (check,) = second.call(start + DAY + 5 * MINUTE).written
    assert check["event"] == "check" and tied["untied"] == [[band_line, void]]
    # Si lo que la cadena dice del primer intento cambia, la nueva ya no incuba.
    whole = (root / band.LOG).read_bytes()
    band.append({"event": "check", "frozen_id": inc.id}, root)
    refused = (
        f"the previous attempts sealed in {second.id} no longer hold: already frozen as band "
        f"({inc.id}), and what the chain of the incubations has of it (start, verdict, check) is "
        "not what incubate writes"
    )
    with pytest.raises(incubate.Refused, match=re.escape(refused)):
        second.call(start + DAY + HOUR)
    with pytest.raises(incubate.Refused, match=re.escape(refused)):
        incubate.band_now(second.id, second.repo, root, start)
    (root / band.LOG).write_bytes(whole)
    assert second.call(start + DAY + HOUR).written[0]["event"] == "check"


def test_a_void_written_by_hand_before_the_end_of_its_window_does_not_freeze_again(
    incubating: Incubating,
) -> None:
    # Revisor de Inc-10, M-1 (su sonda P2): a mitad de una incubación que va mal, una línea
    # `void` escrita a mano, con cifras que no son de suspenso y más huecos que el tope, se
    # sostiene línea a línea. Antes abría el reintento con la ventana sin acabar; ahora `freeze`
    # se niega hasta su `end`, que es cuando `incubate` lo habría escrito.
    inc, start = incubating, incubating.start
    inc.run(start)
    inc.pull(start - DAY, start + DAY, rising(start, by=0.01))
    (check,) = inc.run(start + DAY).written
    assert check["event"] == "check"
    event = next(e for e in trials.read().events if e["event"] == "freeze" and e["id"] == inc.id)
    ours = chain.of(inc.id, chain.read(trials.location()))
    assert ours.start is not None
    begun = ours.start.event
    judged(
        event,
        begun,
        band_line_sha256=begun["band_line_sha256"],
        thresholds=check["thresholds"],
        run=check["run"] | {"total_return": 0.05, "max_drawdown": -0.001},
    )
    inc.github.push()
    found = attempts.history(event["trial_key"], trials.read().events, trials.location(), inc.repo)
    assert found.refusal is None and found.attempts[0].ended == attempts.VOID
    (inc.repo / ".git" / "info" / "exclude").write_text("data\n")  # lo de juguete no es del árbol
    refused = (
        f"already incubated as band ({inc.id}): its line says no verdict (void), but its window "
        f"ends at {begun['end']}, after "
    )
    with pytest.raises(SystemExit, match=re.escape(refused)):
        freeze_in(inc.repo, event["run_id"], "band-2")
    assert [e["event"] for e in trials.read().events].count("freeze") == 1


def test_a_start_written_by_hand_with_a_past_window_does_not_freeze_again(
    incubating: Incubating,
) -> None:
    # Revisor del cierre de Inc-10, M-1b (su sonda C2): una congelada que nunca arrancó, un
    # `start` a mano con su banda y una ventana de sus días ya pasada (acabada un día antes de su
    # propio `freeze`) y un `void` a mano. Se sostenía y abría el reintento en el acto; ahora la
    # ventana tiene que empezar tras el `freeze`, así que falsificarlo obliga a esperarla entera.
    inc, root = incubating, trials.location()
    event = next(e for e in trials.read().events if e["event"] == "freeze" and e["id"] == inc.id)
    days = json.loads(inc.path.read_text())["incubation"]["days"]
    ours = chain.of(inc.id, chain.read(root))
    assert ours.kinds == []  # no arrancó
    band_line = (
        ours.bands[0].sha256
        if ours.bands
        else sha256_of(band.append({"event": chain.BAND, "frozen_id": inc.id}, root))
    )
    end = pd.Timestamp(event["at"]) - DAY
    start = band.append(
        {
            "event": "start",
            "frozen_id": inc.id,
            "frozen_sha256": event["sha256"],
            "band_line_sha256": band_line,
            "start": (end - pd.Timedelta(days=days)).isoformat(),
            "end": end.isoformat(),
            "days": days,
        },
        root,
    )
    judged(event, start, run={"total_return": 0.05, "max_drawdown": -0.001, "status": "ok"})
    snapshot(inc.repo, root)
    found = attempts.history(event["trial_key"], trials.read().events, root, inc.repo)
    refused = (
        f"already incubated as band ({inc.id}), and its void verdict does not hold (its window "
        f"starts before its freeze). {attempts.ONLY}"
    )
    assert found.refusal == refused and found.void_ids == frozenset()
    (inc.repo / ".git" / "info" / "exclude").write_text("data\n")  # lo de juguete no es del árbol
    # Sin un `void` que se sostenga, la congelada sigue contando como tal: `freeze` se niega.
    with pytest.raises(SystemExit, match=f"this trial is already frozen as band .*{inc.id}"):
        freeze_in(inc.repo, event["run_id"], "band-2")
    assert [e["event"] for e in trials.read().events].count("freeze") == 1


def test_a_real_void_lets_it_freeze_again_and_the_new_one_starts(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de Inc-10, m-3 (su sonda P1): un `void` escrito por `incubate` de verdad, no por el
    # ayudante de los tests, es lo que `attempts` acepta. Si `incubate` cambiara un campo de su
    # veredicto, toda congelada sin veredicto de verdad se quedaría sin reintento.
    inc, start, end = incubating, incubating.start, incubating.end
    root = trials.location()
    price = rising(start)
    inc.run(start)
    inc.pull(start - DAY, start + DAY, price, holes=range(1500, 1600))
    inc.run(start + DAY)
    inc.pull(start + DAY, end + HOUR, price)
    final = inc.run(end + 2 * HOUR)
    assert final.verdict is not None and final.verdict["verdict"] == VOID
    event = next(e for e in trials.read().events if e["event"] == "freeze" and e["id"] == inc.id)

    def found() -> attempts.History:
        return attempts.history(event["trial_key"], trials.read().events, root, inc.repo)

    assert "is in no snapshot of the registry yet" in str(found().refusal)
    inc.github.push()
    (attempt,) = found().attempts
    assert found().refusal is None and attempt.ended == attempts.VOID
    assert attempt.entry is not None and attempt.entry["end"] == end.isoformat()
    (inc.repo / ".git" / "info" / "exclude").write_text("data\n")  # lo de juguete no es del árbol
    # Con el reloj de verdad, la ventana de juguete aún no ha acabado: `freeze` se niega (M-1).
    with pytest.raises(SystemExit, match="incubate writes a void only once the window is over"):
        freeze_in(inc.repo, event["run_id"], "band-2")
    # Lo que se prueba aquí es el formato: como si el reloj ya hubiera pasado su final.
    windows_over(monkeypatch)
    second = Incubating(freeze_in(inc.repo, event["run_id"], "band-2"), inc.repo, inc.github)
    sealed = json.loads(second.path.read_text())
    assert [(a["id"], a["ended"]) for a in sealed["previous_attempts"]] == [(inc.id, VOID)]
    first = second.run(second.start + HOUR)
    assert first.written[0]["event"] == "start" and first.lines[0].startswith(
        "2nd attempt · the 1st ended with no verdict (void) at "
    )
    # Y la primera sigue enseñando su `void`, sin escribir nada.
    assert inc.call(end + 3 * HOUR).written == []


def test_a_started_frozen_is_not_offered_to_freeze_again_when_require_refuses(
    incubating: Incubating,
) -> None:
    # Revisor de Inc-10, m-1 (su sonda P3): con su `start` apuntado, revertir y congelar otra vez
    # ya no cabe; proponerlo mataría una incubación que quizá se arregla sola.
    inc, start = incubating, incubating.start
    inc.run(start)
    identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
    raw = inc.path.read_bytes()
    for content, message in ((raw + b"\n", "toca"), (raw, "destoca")):
        inc.path.write_bytes(content)
        git(inc.repo, "add", "-A", str(inc.path))
        git(inc.repo, *identity, "commit", "-q", "-m", message)
    with pytest.raises(SystemExit) as caught:
        inc.call(start + HOUR)
    said = str(caught.value.code)
    assert said.endswith(f"Find out who made it before trusting it; {timestamp.STARTED_UNLESS}")
    assert timestamp.AGAIN not in said
    # Lo mismo en `tied`, con las cabezas de un `start` (en medio o en el cierre).
    heads = timestamp.Heads(
        git(inc.repo, "rev-parse", "main"), git(inc.repo, "rev-parse", "registro")
    )
    problem = timestamp.untied(inc.path, trials.location(), heads)
    assert problem is not None and "later commits touch" in problem.why
    assert timestamp.STARTED in problem.fix and timestamp.AGAIN not in problem.fix


def test_a_started_frozen_launched_from_another_branch_is_not_told_it_is_dead(
    incubating: Incubating,
) -> None:
    # Revisor del cierre de Inc-10, m-1 (su sonda C3): una incubación sana, lanzada desde otra
    # rama. Se arregla con un checkout: la negativa lo dice, y que solo si no se arregla se queda
    # sin veredicto (antes afirmaba que ya se quedaba).
    inc, start = incubating, incubating.start
    inc.run(start)
    git(inc.repo, "checkout", "-q", "--orphan", "aside")
    with pytest.raises(SystemExit) as caught:
        inc.call(start + HOUR)
    said = str(caught.value.code)
    assert "check out a branch that has it" in said and timestamp.AGAIN not in said
    assert said.endswith(f"Find out who made it before trusting it; {timestamp.STARTED_UNLESS}")
    git(inc.repo, "checkout", "-q", "-f", "main")
    # Arreglado, vuelve la de esperar (la última ya no es la suya: se apunta otra vez).
    (refused,) = inc.call(start + HOUR).written
    assert inc.chain(refusals=True)[-2]["code"] == "frozen_checks"
    assert refused["code"] == "nothing_recorded"


def test_a_start_with_heads_this_clone_never_saw_on_github_is_refused(
    incubating: Incubating, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de Inc-10, m-2 (su sonda P4): un `start` a mano con unas cabezas locales que nunca
    # se subieron. Con `origin/*` (lo que dejó el último push), no pasa; sin ellos, como antes.
    inc, start, end = incubating, incubating.start, incubating.end
    root = trials.location()
    pushed = inc.github.push()  # GitHub: main y una foto sin la cadena
    for branch, sha in pushed.to_dict().items():
        git(inc.repo, "update-ref", f"refs/remotes/origin/{branch}", sha)
    incubate.band_now(inc.id, inc.repo, root, start)
    asked = asked_github(monkeypatch)
    local = snapshot(inc.repo, root)  # una foto con la banda, que no se sube
    raw = inc.path.read_bytes()
    read = chain.read(root)
    band.append(
        {
            "event": "start",
            "frozen_id": inc.id,
            "frozen_sha256": hashlib.sha256(raw).hexdigest(),
            "band_line_sha256": read.hashes[-1],
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": json.loads(raw)["incubation"]["days"],
            "github": {"main": git(inc.repo, "rev-parse", "main"), "registro": local},
            "code": incubate.code(),
        },
        root,
    )
    refused = (
        f"the start recorded for {inc.id} records heads that this clone never saw on GitHub "
        f"(its registro {local[:12]} is not in origin/registro ({pushed.registro[:12]}), as its "
        "last push or fetch left them)"
    )
    with pytest.raises(incubate.Refused, match=re.escape(refused)):
        inc.call(start + HOUR)
    assert asked == []


def test_a_first_attempt_says_nothing_about_attempts(incubating: Incubating) -> None:
    inc = incubating
    sealed = json.loads(inc.path.read_text())
    assert sealed["previous_attempts"] == [] and sealed["incubation_head"] is None
    first = inc.run(inc.start + HOUR)
    assert first.lines[0].startswith(f"incubation of {inc.id}: from ")
