"""Tests sin red de lo que la ingesta de Binance fija en el repo (`binance_state`, `Cache`)."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from binance_fakes import empty_state
from cayiforge.data import binance, binance_state, ingest

KEY = "data/futures/um/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01.zip"
REPO = Path(__file__).resolve().parents[1]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Published:
    """Lo que publica Binance hoy (clave -> bytes, y su CHECKSUM), y qué se le ha pedido."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.files: dict[str, bytes] = {}
        self.asked: list[str] = []
        monkeypatch.setattr(binance, "download", self.download)

    def put(self, key: str, data: bytes) -> None:
        self.files[key] = data
        self.files[key + ".CHECKSUM"] = f"{sha(data)}  {key.rsplit('/', 1)[1]}\n".encode()

    def download(self, key: str) -> bytes:
        self.asked.append(key)
        return self.files[key]


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> Published:
    binance_published = Published(monkeypatch)
    binance_published.put(KEY, b"the first zip")
    return binance_published


def snapshot(root: Path) -> list[tuple[Path, bytes]]:
    return sorted((p, p.read_bytes()) for p in root.rglob("*") if p.is_file())


def test_a_new_zip_is_pinned_in_the_repo_and_saved_sorted(
    tmp_path: Path, published: Published
) -> None:
    pins = empty_state(tmp_path).pins
    other = "data/futures/um/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2024-12.zip"
    published.put(other, b"the december zip")
    cache = binance.Cache(tmp_path / "raw", pins)
    cache.fetch(KEY)
    cache.fetch(other)
    assert pins.added == [KEY, other]
    pins.save()
    assert (tmp_path / "binance-state" / "pins.txt").read_text() == (
        f"{sha(b'the december zip')}  {other}\n{sha(b'the first zip')}  {KEY}\n"
    )
    again = binance_state.Pins.load(tmp_path / "binance-state")
    assert again.shas == {KEY: sha(b"the first zip"), other: sha(b"the december zip")}
    published.asked.clear()
    binance.Cache(tmp_path / "raw", again).fetch(KEY)
    assert again.added == []
    assert published.asked == [KEY + ".CHECKSUM"]


def test_a_stored_zip_the_repo_lacks_is_pinned_from_its_stored_pin(
    tmp_path: Path, published: Published
) -> None:
    # La primera ingesta con las huellas en el repo: la caché ya tenía el zip y su huella.
    binance.fetch(KEY, tmp_path / "raw")
    published.asked.clear()
    pins = empty_state(tmp_path).pins
    assert binance.Cache(tmp_path / "raw", pins).fetch(KEY) == b"the first zip"
    assert pins.shas == {KEY: sha(b"the first zip")}
    assert published.asked == [KEY + ".CHECKSUM"]


def test_a_pin_in_the_raw_dir_that_is_not_the_repos_stops(
    tmp_path: Path, published: Published
) -> None:
    binance.fetch(KEY, tmp_path / "raw")
    pins = empty_state(tmp_path).pins
    pins.shas[KEY] = "c" * 64
    before = snapshot(tmp_path / "raw")
    with pytest.raises(binance.PinMismatch, match=f"the repo pins {'c' * 64}"):
        binance.Cache(tmp_path / "raw", pins).fetch(KEY)
    assert snapshot(tmp_path / "raw") == before


def test_with_the_raw_dir_lost_the_repo_pin_checks_the_download(
    tmp_path: Path, published: Published
) -> None:
    # C1 del revisor: antes, borrar zip y huella hacía fijar en silencio lo que Binance publicara.
    pins = empty_state(tmp_path).pins
    pins.shas[KEY] = sha(b"the first zip")
    assert binance.Cache(tmp_path / "raw", pins).fetch(KEY) == b"the first zip"
    assert (tmp_path / "raw" / KEY).read_bytes() == b"the first zip"
    (tmp_path / "raw" / KEY).unlink()
    binance.pin_path(tmp_path / "raw", KEY).unlink()
    published.put(KEY, b"what Binance publishes after losing the disk")
    published.asked.clear()
    cache = binance.Cache(tmp_path / "raw", pins)
    with pytest.raises(binance.Republished) as caught:
        cache.fetch(KEY)
    (change,) = caught.value.changes
    assert (change.pinned, change.kept) == (sha(b"the first zip"), False)
    assert not (tmp_path / "raw" / KEY).exists()
    assert KEY not in published.asked  # el zip nuevo, ni se baja


def test_with_a_repo_pin_a_republished_zip_is_noted_against_it(
    tmp_path: Path, published: Published
) -> None:
    pins = empty_state(tmp_path).pins
    cache = binance.Cache(tmp_path / "raw", pins)
    cache.fetch(KEY)
    published.put(KEY, b"the second zip")
    again = binance.Cache(tmp_path / "raw", pins)
    assert again.fetch(KEY) == b"the first zip"
    assert again.republished == [
        binance.Republication(KEY, sha(b"the first zip"), sha(b"the second zip"))
    ]
    assert pins.shas[KEY] == sha(b"the first zip")


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("abc  data/x.zip\n", "is not '<sha256>  <key>'"),
        (f"{'a' * 64} data/x.zip\n", "is not '<sha256>  <key>'"),  # un solo espacio
        (f"{'a' * 64}  ../x.zip\n", "stays inside the raw dir"),
    ],
)
def test_a_pins_file_that_is_not_one_is_refused(tmp_path: Path, text: str, error: str) -> None:
    (tmp_path / "pins.txt").write_text(text)
    with pytest.raises(ValueError, match=error):
        binance_state.Pins.load(tmp_path)


def test_without_a_pins_file_it_says_where_to_run_it(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="run the ingest from the root of the repo"):
        binance_state.Pins.load(tmp_path)


def test_a_pin_is_never_overwritten_by_add(tmp_path: Path) -> None:
    pins = empty_state(tmp_path).pins
    pins.add(KEY, "a" * 64)
    with pytest.raises(ValueError, match="already pinned"):
        pins.add(KEY, "b" * 64)


def test_the_pins_of_a_cache_are_read_from_next_to_each_zip(
    tmp_path: Path, published: Published
) -> None:
    raw = tmp_path / "raw"
    binance.fetch(KEY, raw)
    assert binance_state.pins_from_cache(raw) == {KEY: sha(b"the first zip")}
    (raw / "data" / "lost.zip").write_bytes(b"x")
    with pytest.raises(ValueError, match="1 zips in .* have no pin"):
        binance_state.pins_from_cache(raw)


def test_the_ingest_saves_the_new_pins_even_when_the_pair_stops(
    tmp_path: Path,
    published: Published,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def available_zips(symbol: str) -> list[str]:
        binance.Cache(tmp_path / "raw", pins).fetch(KEY)  # como haría load_1m con su Cache
        raise ValueError("the listing broke after one zip")

    state = empty_state(tmp_path)
    pins = state.pins
    monkeypatch.setattr(binance, "available_zips", available_zips)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    warning = ingest.ingest_binance_or_stop(catalog, "BTCUSDT", tmp_path / "raw", state)
    assert warning is not None and warning.startswith("STOPPED")
    assert binance_state.Pins.load(tmp_path / "binance-state").shas == {KEY: sha(b"the first zip")}
    out = capsys.readouterr().out
    assert f"BTCUSDT: pinned 1 new zips (e.g. {KEY})" in out
    assert f"BTCUSDT: changed {pins.path}; commit it" in out


def test_the_repo_pins_every_daily_file_the_repairs_need() -> None:
    state = binance_state.State.load(REPO / binance_state.STATE_DIR)
    for symbol, days in state.repairs.items():
        for day, repair in days.items():
            assert (
                binance.DAILY_KEYS[repair.source].format(symbol=symbol, day=day) in state.pins.shas
            )


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ('{"BTCUSDX": {}}', "is not a Binance pair"),
        ('{"BTCUSDT": {"2025-01-14": {"source": "trades"}}}', "is not {source, why}"),
        ('{"BTCUSDT": {"2025-01-14": {"source": "aggTrades", "why": "x"}}}', "is not {source"),
        ('{"BTCUSDT": {"2025-01-14": {"source": "trades", "why": " "}}}', "is not {source"),
        ('{"BTCUSDT": {"2025-1-14": {"source": "trades", "why": "x"}}}', "is not {source"),
    ],
)
def test_a_repairs_file_that_is_not_one_is_refused(tmp_path: Path, text: str, error: str) -> None:
    (tmp_path / "repairs.json").write_text(text)
    with pytest.raises(ValueError, match=error):
        binance_state.load_repairs(tmp_path / "repairs.json")


EXCEPTION = {
    "symbol": "BTCUSDT",
    "interval": "1h",
    "open": "2022-07-16 05:00",
    "difference": {"close": "-7.30", "volume": "+28.044"},
    "why": "el 1h trae el mismo minuto cortado",
}


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"why": ""}, "is not \\['difference'"),
        ({"interval": "4h"}, "is not a pair, interval and opening"),
        ({"open": "2022-07-16 05:00:00"}, "is not a pair, interval and opening"),
        ({"difference": {"vwap": "+1"}}, "is not a pair, interval and opening"),
        ({"difference": {"close": "7.30"}}, "is not a signed, non-zero number"),
        ({"difference": {"close": "+0"}}, "is not a signed, non-zero number"),
        ({"difference": {"close": "+x"}}, "is not a number"),
    ],
)
def test_an_exceptions_file_that_is_not_one_is_refused(
    tmp_path: Path, change: dict[str, object], error: str
) -> None:
    path = tmp_path / "exceptions.json"
    binance_state.write_json(path, [{**EXCEPTION, **change}])
    with pytest.raises(ValueError, match=error):
        binance_state.load_exceptions(path)


def test_the_state_says_what_it_changed_and_writes_only_that(tmp_path: Path) -> None:
    state = empty_state(tmp_path)
    assert state.save() == []
    state.add_repair("BTCUSDT", "2025-01-14", binance_state.Repair("trades", "medido"))
    key = ("BTCUSDT", "1h", "2022-07-16 05:00")
    state.add_exception(key, binance_state.KnownException(EXCEPTION["difference"], "medido"))
    with pytest.raises(ValueError, match="already"):
        state.add_repair("BTCUSDT", "2025-01-14", binance_state.Repair("trades", "otra vez"))
    assert state.save() == [state.dir / "repairs.json", state.dir / "exceptions.json"]
    again = binance_state.State.load(state.dir)
    assert again.repairs_of("BTCUSDT") == {"2025-01-14": "trades"}
    assert again.witness_exceptions() == {key: {"close": "-7.30", "volume": "+28.044"}}
    assert again.drop_exception(key).why == "medido"
    assert again.save() == [state.dir / "exceptions.json"]
    assert binance_state.State.load(state.dir).exceptions == {}


def test_the_repo_state_is_written_as_the_ingest_would_write_it() -> None:
    # Así un cambio de la ingesta solo toca las líneas que cambian.
    state = binance_state.State.load(REPO / binance_state.STATE_DIR)
    for name, data in (
        ("repairs.json", binance_state.dump_repairs(state.repairs)),
        ("exceptions.json", binance_state.dump_exceptions(state.exceptions)),
    ):
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        assert (state.dir / name).read_text() == text
    pins = "".join(f"{sha}  {key}\n" for key, sha in sorted(state.pins.shas.items()))
    assert (state.dir / "pins.txt").read_text() == pins
    seen = "".join(f"{s.time}  {s.kind}  {s.sha}  {s.key}\n" for s in sorted(state.seen))
    assert (state.dir / "republications.txt").read_text() == seen


def test_uncommitted_changes_in_binance_state_are_listed(tmp_path: Path) -> None:
    # D8 del revisor: nada avisaba de un binance-state/ con cambios sin commit.
    state = empty_state(tmp_path)
    assert binance_state.uncommitted(state.dir) is None  # aún no es un repo: no se sabe
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run(
        [*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], check=True
    )
    assert binance_state.uncommitted(state.dir) == []
    state.add_repair("BTCUSDT", "2025-01-14", binance_state.Repair("trades", "medido"))
    state.save()
    assert binance_state.uncommitted(state.dir) == [" M binance-state/repairs.json"]


@pytest.mark.parametrize(
    "line",
    [
        "2026-11-27T10:00:00  accepted  " + "a" * 64 + "  " + KEY,  # sin zona
        "2026-11-27T10:00:00+00:00  seen  " + "a" * 64 + "  " + KEY,
        "2026-11-27T10:00:00+00:00  accepted  ABC  " + KEY,
        "2026-11-27T10:00:00+00:00  accepted  " + "a" * 64,
    ],
)
def test_a_republications_line_that_is_not_one_is_refused(tmp_path: Path, line: str) -> None:
    path = tmp_path / "republications.txt"
    path.write_text(line + "\n")
    with pytest.raises(ValueError, match="is not '<time>  <what>  <sha256>  <key>'"):
        binance_state.load_seen(path)
