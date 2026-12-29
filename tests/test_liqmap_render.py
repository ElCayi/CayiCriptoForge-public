"""Tests del pintor de PNG sin dependencias y de la rampa de las imágenes del mapa."""

from pathlib import Path

import numpy as np

from cayiforge.liqmap import images, render


def test_png_round_trip(tmp_path: Path) -> None:
    rng = np.random.default_rng(0)
    canvas = rng.integers(0, 256, size=(7, 11, 3)).astype(float)
    path = tmp_path / "x.png"
    render.write_png(path, canvas)
    assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    np.testing.assert_array_equal(render.read_png(path), canvas.astype(np.uint8))


def test_text_draws_inside_the_canvas_only() -> None:
    canvas = np.zeros((20, 40, 3))
    width = render.text(canvas, 0, 0, "≈ 5%", np.array([255.0, 255, 255]), scale=1)
    assert width == render.text_width("≈ 5%", scale=1) == 24
    assert canvas.any()
    render.text(canvas, 38, 18, "WWWW", np.array([255.0, 0, 0]))  # se sale: no rompe


def test_the_3000k_filter_dims_blue_most() -> None:
    white = np.full((1, 1, 3), 255.0)
    r, g, b = render.filtered(white)[0, 0]
    assert r == 255 and b < g < r


def test_the_ramp_gets_brighter_with_and_without_the_filter() -> None:
    lines = images.ramp_report()
    assert len(lines) == 2 and all("luminance always rising: True" in line for line in lines)
