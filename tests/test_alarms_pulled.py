"""La copia del vivo que trae `pull-state` (`cayiforge.alarms.pulled`): qué entra y qué no.

El tar lo manda el servidor, que puede estar comprometido: nada se escribe si trae algo que no es
un archivo de los que lee `parity`, con su nombre exacto.
"""

import gzip
import io
import re
import tarfile
from pathlib import Path

import pytest

from alarms_host import ROOT
from cayiforge.alarms import live, pulled
from cayiforge.data import recorded
from hostile_tars import HOSTILE, spoil

SHA = "ab" * 32
PAIR = "seen/BTC-USD-PERP.HYPERLIQUID/1m"
GOOD = {
    f"live/cursor/{SHA}": b"1765000000000\n",
    f"live/since/{SHA}": b"on 1765000000000\n",
    f"live/engines/{SHA}": b"1765000000000\n",
    "live/active": f"{SHA}\n".encode(),
    "outbox/alarms/0123456789abcdef.json": b"{}\n",
    "outbox/alarms/test1765000000.json": b"{}\n",
    f"{PAIR}/20261216/20261216T120000Z.json.gz": gzip.compress(b"[]"),
}


def member(name: str, data: bytes = b"1\n", kind: bytes = tarfile.REGTYPE) -> tuple:
    """Un miembro de un tar: su cabecera y su contenido."""
    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
        info.linkname = "/etc/passwd"
    return info, data


def make(path: Path, *extra: tuple, good: dict[str, bytes] = GOOD) -> Path:
    """Escribe un tar con lo bueno y, detrás, los miembros de `extra`."""
    with tarfile.open(path, "w", format=tarfile.GNU_FORMAT) as tar:
        for info, data in [*(member(n, d) for n, d in good.items()), *extra]:
            tar.addfile(info, io.BytesIO(data))
    return path


def test_a_good_copy_is_written_as_it_came(tmp_path: Path) -> None:
    folders = [member(n, b"", tarfile.DIRTYPE) for n in
               ("seen", "seen/BTC-USD-PERP.HYPERLIQUID", PAIR, f"{PAIR}/20261216",
                "outbox/alarms", "live/cursor", "live/since", "live/engines")]  # fmt: skip
    found = pulled.unpack(make(tmp_path / "x.tar", *folders), tmp_path / "copy")
    assert found == {"seen": 1, "envelopes": 2, "cursor": 1, "since": 1, "engines": 1, "active": 1}
    copy = tmp_path / "copy"
    assert {str(p.relative_to(copy)): p.read_bytes() for p in copy.rglob("*") if p.is_file()} == (
        GOOD
    )
    assert sorted(p.name for p in tmp_path.iterdir()) == ["copy", "x.tar"]


@pytest.mark.parametrize(
    "bad",
    [
        member("../../.bashrc"),
        member("/etc/cron.d/x"),
        member(f"live/cursor/../../../{SHA}"),
        member(f"./live/cursor/{'cd' * 32}"),
        member(f"live/cursor/{'cd' * 32}\n"),
        member("live/cursor/short"),
        member(f"live/once/{SHA}"),
        member("live/last-cycle"),
        member("state/alarms/a1.acked"),
        member("seen/.fetch/bad-cycles"),
        member(f"{PAIR}/20261216/20261217T120000Z.json.gz"),  # otro día que el de su carpeta
        member(f"{PAIR}/٢٠٢٦١٢١٦/٢٠٢٦١٢١٦T120000Z.json.gz"),  # cifras de Unicode
        member("seen/BTCUSDT-PERP.BINANCE/1m/20261216/20261216T120000Z.json.gz"),
        member("outbox/incubation/a1.json"),
        member("outbox/alarms/a1.pkl"),
        member(f"outbox/alarms/{'a' * 40}.json"),
        member(f"live/cursor/{SHA}"),  # repetido
        member("live/cursor", b"", tarfile.DIRTYPE + b""),
        member(f"live/cursor/{'cd' * 32}", b"", tarfile.SYMTYPE),
        member(f"live/cursor/{'cd' * 32}", b"", tarfile.LNKTYPE),
        member(f"live/cursor/{'cd' * 32}", b"", tarfile.FIFOTYPE),
        member(f"live/cursor/{'cd' * 32}", b"", tarfile.CHRTYPE),
        member(f"live/cursor/{'cd' * 32}", b"", tarfile.GNUTYPE_SPARSE),
        member(f"live/cursor/{'cd' * 32}", b"", tarfile.DIRTYPE),
        member("live/tmp", b"", tarfile.DIRTYPE),
        member("state", b"", tarfile.DIRTYPE),
        member(f"live/engines/{'cd' * 32}", b"1" * 65),
        member("outbox/alarms/big.json", b" " * (pulled.MAX_ENVELOPE_BYTES + 1)),
    ],
    ids=lambda m: repr(m[0].name)[:40] + m[0].type.decode(),
)
def test_anything_else_is_tampering_and_nothing_is_written(
    tmp_path: Path, bad: tuple, capsys: pytest.CaptureFixture[str]
) -> None:
    if bad[0].name == "live/cursor":  # una carpeta buena, pero dos veces
        tar = make(tmp_path / "x.tar", bad, bad)
    else:
        tar = make(tmp_path / "x.tar", bad)
    assert pulled.main([str(tar), str(tmp_path / "copy")]) == 6
    said = capsys.readouterr().err
    assert "POSSIBLE TAMPERING ON THE SERVER, nothing written" in said
    assert "\n\n" not in said and "٢" not in said.replace(repr(bad[0].name), "")
    assert [p.name for p in tmp_path.iterdir()] == ["x.tar"]


@pytest.mark.parametrize("bad", HOSTILE.values(), ids=HOSTILE)
def test_a_tar_that_would_choke_tarfile_never_reaches_it(
    tmp_path: Path,
    bad: bytes,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spoil(make(tmp_path / "x.tar"), bad)

    def never(*_: object, **__: object) -> None:
        raise AssertionError("tarfile opened it")

    monkeypatch.setattr(tarfile, "open", never)
    assert pulled.main([str(tmp_path / "x.tar"), str(tmp_path / "copy")]) == 6
    assert "POSSIBLE TAMPERING ON THE SERVER, nothing written" in capsys.readouterr().err
    assert not (tmp_path / "copy").exists()


def test_a_cut_or_empty_copy_is_only_incomplete(tmp_path: Path) -> None:
    whole = make(tmp_path / "x.tar").read_bytes()
    for name, data in (("empty", b""), ("cut", whole[: len(whole) // 2])):
        (tmp_path / name).write_bytes(data)
        assert pulled.main([str(tmp_path / name), str(tmp_path / "copy")]) == 5
    none = {k: v for k, v in GOOD.items() if "since" not in k}
    tar = make(tmp_path / "y.tar", good=none)
    with pytest.raises(recorded.Incomplete, match="no live/since/"):
        pulled.unpack(tar, tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


def test_the_caps_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tar = make(tmp_path / "x.tar")
    monkeypatch.setattr(pulled, "MAX_MEMBERS", len(GOOD) - 1)
    with pytest.raises(recorded.Suspicious, match="members or"):
        pulled.unpack(tar, tmp_path / "copy")
    # Pasarse del tope del tar puede ser honrado (una alarma con mucho calentamiento): no es un
    # incidente, pero tampoco se escribe nada.
    monkeypatch.setattr(pulled, "MAX_TAR_BYTES", 1000)
    assert pulled.main([str(tar), str(tmp_path / "copy")]) == 1
    assert not (tmp_path / "copy").exists()


def test_it_never_writes_over_something(tmp_path: Path) -> None:
    tar = make(tmp_path / "x.tar")
    full, link = tmp_path / "full", tmp_path / "link"
    full.mkdir()
    (full / "mine").write_text("x")
    link.symlink_to(tmp_path / "empty")
    (tmp_path / "empty").mkdir()
    for folder in (full, link):
        assert pulled.main([str(tar), str(folder)]) == 1
    assert [p.name for p in full.iterdir()] == ["mine"]
    assert not list((tmp_path / "empty").iterdir())
    pulled.unpack(tar, tmp_path / "empty")  # una carpeta vacía sí vale
    assert (tmp_path / "empty/live/active").exists()


def test_the_caps_and_names_are_those_of_who_writes_them() -> None:
    deploy = (ROOT / "scripts/deploy-alarms.sh").read_text()
    assert f"max_tar_bytes={pulled.MAX_TAR_BYTES}\n" in deploy
    rust = (ROOT / "server/cayi-notify/src").joinpath
    assert "const MAX_ENVELOPE: u64 = 1 << 20;" in rust("spool.rs").read_text()
    assert pulled.MAX_ENVELOPE_BYTES == 1 << 20
    assert "(1..=39).contains(&b.len())" in rust("routes.rs").read_text()
    [asked] = re.findall(r"for p in ([^;]*); do'", deploy)
    kinds = {k.name: k.pattern for k in pulled.KINDS}
    assert len(asked.split()) == len(kinds)
    for name in GOOD:
        assert any(name.startswith(p) for p in asked.split())
        assert any(k.fullmatch(name) for k in kinds.values())
    assert live.SHA256.fullmatch(SHA)
