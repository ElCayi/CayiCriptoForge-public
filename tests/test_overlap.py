"""La comparación de lo que graban a la vez SOUTH y north (`cayiforge.data.overlap`)."""

import gzip
import json
import random
import shutil
from collections.abc import Callable, Iterable
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.data import overlap
from cayiforge.data.bars import INTERVALS
from cayiforge.data.overlap import HOUR_MS, Prices, compare_marks

START = int(pd.Timestamp("2027-01-04", tz="UTC").timestamp() * 1000)
HOURS = 12  # enteras y con los dos, 10: las de la 1 a la 11
WANTED = 8
END = START + HOURS * HOUR_MS
NOW = pd.Timestamp(END, unit="ms", tz="UTC") + pd.Timedelta("1h")

Line = tuple[int, str]  # la hora de llegada y lo demás


def prices(late: int, seed: int) -> list[Line]:
    """Lo que ve una conexión: un precio por segundo, `late` ms tarde, con algo de azar."""
    noise = random.Random(seed)
    return [
        (t + late + noise.randrange(60),
         json.dumps({"mark": f"{50_000 + (t // 3000) % 997}.0", "mid": f"{t // 1000 % 86_413}.5"}))
        for t in range(START, END, 1000)
    ]  # fmt: skip


def stamp(t: int) -> str:
    """Una hora como la escribe el grabador en un nombre."""
    return f"{pd.Timestamp(t, unit='ms'):%Y%m%dT%H%M%S}.{t % 1000:03}Z"


def seal(archive: Path, lines: Iterable[Line]) -> None:
    """Escribe las horas selladas de `lines`, como los grabadores."""
    folder = archive / "marks"
    folder.mkdir(parents=True, exist_ok=True)
    hours: dict[int, list[Line]] = {}
    for t, rest in lines:
        hours.setdefault(t // HOUR_MS, []).append((t, rest))
    for rows in hours.values():
        text = f'{{"t":{rows[0][0]},"ev":"connect"}}\n'
        text += "".join(f'{{"t":{t},{rest[1:]}\n' for t, rest in rows)
        name = f"{stamp(rows[0][0])}_{stamp(rows[-1][0])}.jsonl.gz"
        (folder / name).write_bytes(gzip.compress(text.encode(), 1))


def record_candles(archive: Path, names: Iterable[str], every: pd.Timedelta) -> None:
    """Graba velas como los grabadores: una pasada cada `every`, con las que haya y la abierta."""
    for name in names:
        step = int(INTERVALS[name].delta / pd.Timedelta("1ms"))
        folder = archive / "candles" / name
        folder.mkdir(parents=True, exist_ok=True)
        ends = pd.date_range(
            pd.Timestamp(START, unit="ms"), pd.Timestamp(END, unit="ms"), freq=every
        )
        for end in ends:
            last = int(end.value // 1_000_000) // step * step
            rows = [{"t": t, "o": "1", "h": "2", "l": "1", "c": "2", "v": "9" if t < last else "1",
                     "n": 3} for t in range(last - 300 * step, last + 1, step)]  # fmt: skip
            data = gzip.compress(json.dumps(rows).encode(), 1)
            (folder / f"{end:%Y%m%dT%H%M%SZ}.json.gz").write_bytes(data)


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Doce horas grabadas por los dos sin un fallo."""
    root = tmp_path_factory.mktemp("overlap")
    seal(root, prices(100, 1))
    seal(root / "north", prices(20, 2))
    record_candles(root, ("1m", "5m", "15m"), pd.Timedelta("4h"))
    record_candles(root / "north", INTERVALS, pd.Timedelta("1h"))
    for folder in ("funding", "meta", "fees"):
        (root / "north" / folder).mkdir()
        (root / "north" / folder / f"{NOW - pd.Timedelta('1h'):%Y%m%dT%H%M%SZ}.json.gz").touch()
    return root


@pytest.fixture
def root(recorded: Path, tmp_path: Path) -> Path:
    """Una copia que se puede estropear."""
    return Path(shutil.copytree(recorded, tmp_path / "hyperliquid"))


def lacks(root: Path, wanted: int = WANTED, now: pd.Timestamp = NOW) -> list[str]:
    """Lo que falta para fiarse de north."""
    return overlap.report(root, wanted, False, now)[0]


def change(root: Path, how: Callable[[list[Line]], list[Line]]) -> None:
    """Rehace el mark de north con lo que devuelva `how`."""
    shutil.rmtree(root / "north/marks")
    seal(root / "north", how(prices(20, 2)))


def test_two_healthy_recorders_are_ready(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert lacks(root) == []
    said = capsys.readouterr().out
    assert "8 h not shown" in said and "; 0 only in SOUTH" in said
    assert "0 different, 0 missing in north, 0 missing in SOUTH, 0 missing in both" in said
    monkeypatch.setattr(overlap, "report", lambda *_: ([], "24 h with both"))
    assert overlap.main(["--root", str(root)]) == 0
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.startswith("READY: north records the same as SOUTH (24 h with both)")
    # Es la línea con la que se decide: no puede decir que ya se puede apagar.
    assert "can be turned off" not in last and "docs/caducidades.md" in last
    monkeypatch.setattr(overlap, "report", lambda *_: (["one thing"], ""))
    assert overlap.main(["--root", str(root)]) == 1
    assert "NOT YET: do not turn SOUTH off" in capsys.readouterr().out


def test_it_writes_nothing(root: Path) -> None:
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    lacks(root)
    assert {p: p.stat().st_mtime_ns for p in root.rglob("*")} == before


def test_a_week_is_asked_for_and_a_recent_one(root: Path) -> None:
    [missing] = lacks(root, 168)
    assert missing.startswith("158 h more with both recording: there are 10 of 168")
    [old] = lacks(root, now=NOW + pd.Timedelta("8h"))
    assert "pull from both" in old


def test_nothing_of_north_yet(tmp_path: Path) -> None:
    seal(tmp_path, prices(100, 1)[:9000])
    [missing] = lacks(tmp_path)
    assert "no whole hour of the mark in common" in missing


def test_an_outage_of_north_counts_as_coverage_and_not_twice(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outage = range(START + 5 * HOUR_MS, START + 6 * HOUR_MS)
    change(root, lambda lines: [x for x in lines if x[0] not in outage])
    [missing] = lacks(root)
    assert "north covered 87.4" in missing
    assert "; 0 only in SOUTH" in capsys.readouterr().out


def test_prices_that_north_loses_while_recording_are_seen(root: Path) -> None:
    # Uno de cada 50: ningún hueco pasa de 5 s, así que la cobertura diría 100 %.
    change(root, lambda lines: [x for i, x in enumerate(lines) if i % 50])
    [missing] = lacks(root)
    assert "north lacks messages of SOUTH in some hours: 8 (" in missing


def test_a_price_that_is_not_the_one_of_south_is_seen(root: Path) -> None:
    def wrong(lines: list[Line]) -> list[Line]:
        return [(t, x.replace('"mark": "50', '"mark": "51') if i % 50 == 0 else x)
                for i, (t, x) in enumerate(lines)]  # fmt: skip

    change(root, wrong)
    found = "\n".join(lacks(root))
    assert "north lacks messages of SOUTH" in found and "SOUTH lacks messages of north" in found


def test_a_few_photos_that_differ_are_normal(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    change(root, lambda lines: [(t, x.replace(".5", ".6") if i % 600 == 0 else x)
                                for i, (t, x) in enumerate(lines)])  # fmt: skip
    assert lacks(root) == []
    assert "(0 with a mark that north did not see)" in capsys.readouterr().out


def test_a_clock_that_goes_wrong_is_seen(root: Path) -> None:
    change(root, lambda lines: [(t + 3000, x) for t, x in lines])
    assert any("ms apart" in missing for missing in lacks(root))


def test_a_clock_that_goes_back_does_not_count_twice() -> None:
    lines = prices(0, 1)[:7200]
    back = lines[:3000] + [(t - 600_000, x) for t, x in lines[3000:]]
    honest, jumped = Prices(), Prices()
    for wanted, source in ((honest, lines), (jumped, back)):
        for t, rest in source:
            wanted.add(f'{{"t":{t},{rest[1:]}'.encode())
    assert len(jumped.jumps) == 1 and not honest.jumps
    hours = compare_marks(honest, jumped, START, START + 2 * HOUR_MS)
    assert all(h.north.covered_ms <= HOUR_MS for h in hours)


@pytest.mark.parametrize(
    "line", [b"{", b"[1]", b'{"mark":"1"}', b'{"t":"1","mark":"1"}', b"[" * 100_000, b"\xff"]
)
def test_a_line_nobody_understands_is_counted(line: bytes) -> None:
    found = Prices()
    found.add(line)
    assert found.unreadable == 1 and not found.times


def test_candles_that_differ_or_are_missing_are_named(root: Path) -> None:
    def rewrite(name: str, how: Callable[[list[dict]], list[dict]]) -> None:
        for path in (root / "north/candles" / name).iterdir():
            rows = how(json.loads(gzip.decompress(path.read_bytes())))
            path.write_bytes(gzip.compress(json.dumps(rows).encode(), 1))

    wrong = START + 5 * HOUR_MS
    rewrite("30m", lambda rows: [r for r in rows if r["t"] != wrong])
    rewrite("5m", lambda rows: [{**r, "c": "1.5"} if r["t"] == wrong else r for r in rows])
    rewrite("1m", lambda rows: [r for r in rows if r["t"] != wrong])
    assert lacks(root) == [
        "candles of 1m, missing in north: 1 (2027-01-04 05:00)",
        "candles of 5m, different: 1 (2027-01-04 05:00)",
        "candles of 30m, missing in north: 1 (2027-01-04 05:00)",
    ]


def test_what_only_north_records_has_to_be_there_and_up_to_date(root: Path) -> None:
    shutil.rmtree(root / "north/fees")
    found = lacks(root)
    assert "fees: north has recorded nothing" in found
    [last] = (root / "north/funding").iterdir()
    last.rename(last.with_name("20270104T000000Z.json.gz"))
    assert any(
        x.startswith("funding: the last one of north is from 2027-01-04") for x in lacks(root)
    )


def test_the_candle_service_of_north_dead_is_not_ready(root: Path) -> None:
    # Todo lo de esa unidad para a la vez, y el mark sigue: ninguna carpeta se atrasa
    # respecto a otra.
    dead = pd.Timestamp(START, unit="ms") + pd.Timedelta("4h")
    for path in (root / "north").rglob("*.json.gz"):
        if pd.Timestamp(path.name[:15]) > dead:
            path.unlink()
    for folder in ("funding", "meta", "fees"):
        (root / "north" / folder / f"{dead:%Y%m%dT%H%M%SZ}.json.gz").touch()
    found = "\n".join(lacks(root))
    for name in INTERVALS:
        assert f"candles/{name}: the last one of north is from 2027-01-04 04:00" in found
    for name in ("1m", "5m", "15m"):
        assert f"candles of {name}, missing in north: " in found
    assert "funding: the last one of north is from" in found


@pytest.mark.parametrize("folder", ["funding", "meta", "fees"])
def test_each_old_folder_is_seen_by_itself(root: Path, folder: str) -> None:
    [last] = (root / "north" / folder).iterdir()
    last.rename(last.with_name("20270103T000000Z.json.gz"))
    [missing] = lacks(root)
    assert missing.startswith(f"{folder}: the last one of north is from 2027-01-03")


def test_a_day_without_its_photo_is_seen(root: Path) -> None:
    found = overlap.report_only_north(root / "north", START, START + 48 * HOUR_MS)
    assert [x for x in found if "days" in x] == [
        f"{x}, days without one: 1 (2027-01-05 00:00)" for x in ("meta", "fees")
    ]


def test_hours_without_south_are_not_in_common(root: Path) -> None:
    shutil.rmtree(root / "marks")
    seal(root, [x for x in prices(100, 1) if not 3 <= (x[0] - START) / HOUR_MS < 10])
    found = lacks(root)
    assert found[0].startswith("5 h more with both recording: there are 3 of 8")


def test_an_hour_that_south_lost_is_replaced_by_an_earlier_one(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lost = range(START + 5 * HOUR_MS, START + 6 * HOUR_MS)
    shutil.rmtree(root / "marks")
    seal(root, [x for x in prices(100, 1) if x[0] not in lost])
    assert lacks(root) == []
    assert "compared: 9 h, from 2027-01-04 02:00" in capsys.readouterr().out


def test_prices_repeated_or_that_only_north_has_are_seen(root: Path) -> None:
    change(root, lambda lines: [x for line in lines for x in (line, line)])
    [missing] = lacks(root)
    assert "SOUTH lacks messages of north in some hours: 8" in missing

    def invented(lines: list[Line]) -> list[Line]:
        more = [(t + 300, x.replace('"mark": "50', '"mark": "99')) for t, x in lines[::4]]
        return sorted([*lines, *more])

    change(root, invented)
    [missing] = lacks(root)
    assert "SOUTH lacks messages of north in some hours: 8" in missing


def test_one_bad_hour_is_not_lost_in_the_total(root: Path) -> None:
    bad = range(START + 5 * HOUR_MS, START + 5 * HOUR_MS + 400_000)
    change(root, lambda lines: [x for x in lines if x[0] not in bad or x[0] // 1000 % 3])
    [missing] = lacks(root)
    assert missing == (
        "the mark, north lacks messages of SOUTH in some hours: 1 (2027-01-04 05:00)"
    )


def test_what_arrives_late_in_bursts_is_seen(root: Path) -> None:
    # Una pasada de velas que frenara al mark 3 s cada 15 min: la mediana no se mueve.
    def held(lines: list[Line]) -> list[Line]:
        return [(t + 3000 - t % 900_000 if t % 900_000 < 3000 else t, x) for t, x in lines]

    change(root, held)
    [missing] = lacks(root)
    assert "more than 1 s late or early at north" in missing


def test_what_is_recorded_before_its_time_is_seen_too(root: Path) -> None:
    # El proveedor congela la máquina 4 s: su reloj queda atrasado, sin ir hacia atrás, hasta que
    # NTP lo corrige dos horas después.
    frozen = range(START + 3 * HOUR_MS, START + 5 * HOUR_MS)
    change(root, lambda lines: [(t - 4000 if t - 4000 in frozen else t, x) for t, x in lines
                                if t not in range(frozen.start, frozen.start + 4000)])  # fmt: skip
    assert any("late or early at north" in missing for missing in lacks(root))


def test_candles_that_nobody_has_are_named(root: Path) -> None:
    hole = range(START + 4 * HOUR_MS, START + 5 * HOUR_MS)
    for archive in (root, root / "north"):
        for path in (archive / "candles/1m").iterdir():
            rows = [r for r in json.loads(gzip.decompress(path.read_bytes())) if r["t"] not in hole]
            path.write_bytes(gzip.compress(json.dumps(rows).encode(), 1))
    [missing] = lacks(root)
    assert missing.startswith("candles of 1m, missing in both: 60 (2027-01-04 04:00")


def test_what_north_missed_is_in_the_last_line(root: Path) -> None:
    # 4 min de 8 h: la regla del 99 % lo admite, y quien decide tiene que verlo.
    outage = range(START + 5 * HOUR_MS, START + 5 * HOUR_MS + 4 * 60_000)
    change(root, lambda lines: [x for x in lines if x[0] not in outage])
    found, said = overlap.report(root, WANTED, False, NOW)
    assert found == [] and said.endswith("north missed 4 min of the mark")


def test_a_blocked_archive_is_not_ready(root: Path) -> None:
    (root / "north/BLOCKED").write_text("an incident\n")
    [missing] = lacks(root)
    assert "north is blocked after an incident" in missing
