"""Pinta PNG sin dependencias: un lienzo de numpy, una fuente de mapa de bits y zlib.

El entorno no tiene matplotlib ni Pillow, y no merece una dependencia nueva para una maqueta: un
PNG es una cabecera, filas de bytes comprimidas con zlib y un CRC por bloque.
"""

import struct
import zlib
from pathlib import Path

import numpy as np

# Multiplicadores de cada canal de gammastep a 3000 K, un filtro de luz azul de noche (los de
# `blackbody_color` de redshift; los mismos que web/test/contrast.test.mjs).
FILTER_3000K = np.array([1.0, 0.71976951, 0.42860152])

# Fuente de 5x7 píxeles: solo lo que usan los rótulos (mayúsculas, cifras y unos signos).
GLYPHS: dict[str, tuple[str, ...]] = {
    " ": ("00000",) * 7,
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11111", "00010", "00100", "00010", "00001", "10001", "01110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01111"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "00010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "10001", "11001", "10101", "10011", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "10101", "01010"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    ",": ("00000", "00000", "00000", "00000", "01100", "00100", "01000"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "%": ("11000", "11001", "00010", "00100", "01000", "10011", "00011"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
    "=": ("00000", "00000", "11111", "00000", "11111", "00000", "00000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    "≈": ("00000", "01001", "10110", "00000", "01001", "10110", "00000"),
    "·": ("00000", "00000", "00000", "01100", "01100", "00000", "00000"),
}


def hex_rgb(color: str) -> np.ndarray:
    """Convierte "#rrggbb" en un vector RGB de 0 a 255."""
    return np.array([int(color[i : i + 2], 16) for i in (1, 3, 5)], dtype=float)


def text(canvas: np.ndarray, x: int, y: int, s: str, color: np.ndarray, scale: int = 2) -> int:
    """Escribe `s` en mayúsculas con la esquina superior izquierda en (x, y).

    :returns: el ancho escrito, en píxeles.
    """
    h, w = canvas.shape[:2]
    cx = x
    for ch in s.upper():
        glyph = GLYPHS.get(ch, GLYPHS[" "])
        for r, row in enumerate(glyph):
            for col, bit in enumerate(row):
                if bit == "1":
                    y0, x0 = y + r * scale, cx + col * scale
                    if 0 <= y0 and y0 + scale <= h and 0 <= x0 and x0 + scale <= w:
                        canvas[y0 : y0 + scale, x0 : x0 + scale] = color
        cx += 6 * scale
    return cx - x


def text_width(s: str, scale: int = 2) -> int:
    """El ancho que ocupará `s` con `text`."""
    return len(s) * 6 * scale


def filtered(canvas: np.ndarray) -> np.ndarray:
    """Simula cómo se ve el lienzo con gammastep a 3000 K (multiplica cada canal sRGB)."""
    return np.clip(canvas * FILTER_3000K, 0, 255)


def write_png(path: Path, canvas: np.ndarray) -> None:
    """Escribe un lienzo RGB (alto, ancho, 3) de 0 a 255 como PNG de 8 bits."""
    rgb = np.clip(np.rint(canvas), 0, 255).astype(np.uint8)
    h, w, _ = rgb.shape
    raw = b"".join(b"\x00" + rgb[r].tobytes() for r in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def read_png(path: Path) -> np.ndarray:
    """Lee un PNG RGB de 8 bits sin filtros como el que escribe `write_png` (para los tests)."""
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, size = 8, b"", (0, 0)
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind, body = data[pos + 4 : pos + 8], data[pos + 8 : pos + 8 + length]
        if kind == b"IHDR":
            size = struct.unpack(">II", body[:8])
        elif kind == b"IDAT":
            idat += body
        pos += 12 + length
    w, h = size
    rows = np.frombuffer(zlib.decompress(idat), dtype=np.uint8).reshape(h, 1 + 3 * w)
    return rows[:, 1:].reshape(h, w, 3)
