"""Pinta el mapa (≈ model) sobre el precio en 15m, 4h y 1d alrededor del 2024-08-05, para Cayi.

Cada imagen sale dos veces: tal cual y simulada a 3000 K (gammastep, un filtro de luz azul).
La rampa tiene 16 tonos en los que la luminosidad lleva el dato (más claro, más masa estimada) y
lo bajo es transparente; los tonos son cálidos, que el filtro apaga poco.

    uv run --frozen python -m cayiforge.liqmap.images --out DIR
"""

import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd

from cayiforge.liqmap import model, render, sources

EVENT = pd.Timestamp("2024-08-05", tz="UTC")
# Marco temporal, inicio, fin y margen de precio por encima y por debajo de las velas.
FRAMES = {
    "15m": ("15min", "2024-08-03", "2024-08-08", 0.05),
    "4h": ("4h", "2024-06-01", "2024-09-01", 0.10),
    "1d": ("1D", "2023-09-01", "2024-12-01", 0.15),
}
TONES = 16
FLOOR = 1 / TONES  # por debajo de esta fracción del tope, transparente
BG = render.hex_rgb("#131722")  # el fondo del gráfico del panel (web/src/theme.ts)
TEXT = render.hex_rgb("#d1d4dc")
MUTED = render.hex_rgb("#9198a1")
GRID = render.hex_rgb("#2a2e39")
UP, DOWN, OUTLINE = render.hex_rgb("#e6e6e6"), render.hex_rgb("#808690"), render.hex_rgb("#000000")


def ramp() -> np.ndarray:
    """Los 16 colores de la rampa, de rojo muy oscuro a amarillo casi blanco (luz creciente)."""
    stops = np.array([[70, 10, 20], [170, 30, 20], [235, 110, 20], [250, 200, 60], [255, 250, 205]])
    x = np.linspace(0, 1, TONES)
    pos = np.linspace(0, 1, len(stops))
    return np.stack([np.interp(x, pos, stops[:, k]) for k in range(3)], axis=1)


def alpha(tone: np.ndarray) -> np.ndarray:
    """Opacidad de cada tono (1..16): los bajos casi transparentes, los altos opacos."""
    return 0.25 + 0.75 * (tone / TONES)


def luminance(rgb: np.ndarray) -> np.ndarray:
    """Luminancia relativa WCAG de colores sRGB de 0 a 255."""
    c = rgb / 255
    lin = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    return lin @ np.array([0.2126, 0.7152, 0.0722])


def ramp_report() -> list[str]:
    """Mide la rampa sobre el fondo, sin filtro y a 3000 K: luminancia y contraste con el fondo."""
    colors = ramp()
    tones = np.arange(1, TONES + 1)
    blended = BG * (1 - alpha(tones))[:, None] + colors * alpha(tones)[:, None]
    lines = []
    for name, rgb, bg in (
        ("no filter", blended, BG),
        ("3000K", render.filtered(blended), render.filtered(BG)),
    ):
        lum = luminance(rgb)
        lb = float(luminance(bg))
        contrast = (lum + 0.05) / (lb + 0.05)
        steps = np.diff(lum)
        lines.append(
            f"ramp {name}: contrast vs background from {contrast[0]:.2f} to {contrast[-1]:.2f}, "
            f"luminance always rising: {bool((steps > 0).all())}, smallest step ratio "
            f"{float(((lum[1:] + 0.05) / (lum[:-1] + 0.05)).min()):.3f}"
        )
    return lines


def bars_of(price: pd.DataFrame, freq: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Agrega las velas de 1m de precio a `freq`, por apertura, entre `start` y `end`."""
    one = price[(price.index >= start) & (price.index < end)]
    g = one.resample(freq, label="left", closed="left")
    return pd.DataFrame(
        {"open": g.open.first(), "high": g.high.max(), "low": g.low.min(), "close": g.close.last()}
    ).dropna()


def nice_step(span: float, target: int) -> float:
    """Un paso redondo (1, 2 o 5 por potencia de 10) que da unas `target` marcas en `span`."""
    raw = span / target
    mag = 10 ** math.floor(math.log10(raw))
    return next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw)


def draw(
    bars: pd.DataFrame,
    longs: np.ndarray,
    shorts: np.ndarray,
    tf: str,
    margin: float,
    p: model.Params,
    caption: str,
) -> np.ndarray:
    """Pinta un marco: mapa por columna (el del inicio de cada barra), velas, ejes y rótulos."""
    n = len(bars)
    px = max(2, 1500 // n)
    plot_w, plot_h = n * px, 820
    left, top, right, bottom = 16, 120, 110, 48
    canvas = np.empty((top + plot_h + bottom, left + plot_w + right, 3))
    canvas[:] = BG
    lo = float(bars.low.min()) * (1 - margin)
    hi = float(bars.high.max()) * (1 + margin)

    def y_of(price: np.ndarray | float) -> np.ndarray:
        frac = (np.log(hi) - np.log(np.asarray(price, dtype=float))) / (np.log(hi) - np.log(lo))
        return top + frac * plot_h

    # Precio del centro de cada fila de píxeles y su franja del modelo.
    rows = np.arange(plot_h) + 0.5
    row_price = np.exp(np.log(hi) - rows / plot_h * (np.log(hi) - np.log(lo)))
    row_bucket = model.bucket_of(row_price, p)
    c = model.centers(p)
    usd = (longs + shorts) * c[None, :]  # BTC por franja → USD
    visible = usd[:, row_bucket.min() : row_bucket.max() + 1]
    q = float(np.percentile(visible[visible > 0], 99)) if (visible > 0).any() else 1.0
    t = np.clip(usd[:, row_bucket] / q, 0, 1)  # (barras, filas)
    tone = np.where(t < FLOOR, 0, np.ceil(t * TONES)).astype(int)
    colors = ramp()
    for i in range(n):
        col = tone[i]
        lit = col > 0
        if not lit.any():
            continue
        a = alpha(col[lit])[:, None]
        rgb = BG * (1 - a) + colors[col[lit] - 1] * a
        x0 = left + i * px
        canvas[top + np.flatnonzero(lit), x0 : x0 + px] = rgb[:, None, :]

    # Rejilla y eje de precios.
    step = nice_step(hi - lo, 10)
    for level in np.arange(math.ceil(lo / step) * step, hi, step):
        y = int(y_of(level))
        canvas[y, left : left + plot_w] = canvas[y, left : left + plot_w] * 0.6 + GRID * 0.4
        render.text(canvas, left + plot_w + 8, y - 7, f"{level:,.0f}", MUTED)

    # El 2024-08-05, línea vertical de puntos.
    if bars.index[0] <= EVENT <= bars.index[-1]:
        xe = left + int(pd.DatetimeIndex(bars.index).searchsorted(EVENT)) * px
        canvas[top : top + plot_h : 4, xe] = TEXT

    # Velas.
    for i, (o, h, low, cl) in enumerate(bars[["open", "high", "low", "close"]].to_numpy()):
        x0 = left + i * px
        color = UP if cl >= o else DOWN
        mid = x0 + px // 2
        canvas[int(y_of(h)) : int(y_of(low)) + 1, mid] = color
        yb0, yb1 = sorted((int(y_of(o)), int(y_of(cl))))
        if px >= 4:
            canvas[yb0 : yb1 + 1, x0 + 1 : x0 + px - 1] = OUTLINE
            if px >= 6 and yb1 - yb0 >= 2:
                canvas[yb0 + 1 : yb1, x0 + 2 : x0 + px - 2] = color
            else:
                canvas[yb0 : yb1 + 1, x0 + 1 : x0 + px - 1] = color
        else:
            canvas[yb0 : yb1 + 1, x0 : x0 + max(1, px - 1)] = color

    # Eje de tiempo: unas 8 marcas.
    every = max(1, n // 8)
    fmt = "%m-%d %H:%M" if tf == "15m" else "%Y-%m-%d"
    for i in range(0, n, every):
        x = left + i * px
        canvas[top + plot_h : top + plot_h + 6, x] = MUTED
        label = bars.index[i].strftime(fmt)
        if x + 2 + render.text_width(label) <= canvas.shape[1]:
            render.text(canvas, x + 2, top + plot_h + 12, label, MUTED)

    # Rótulos y leyenda.
    render.text(
        canvas, left, 10, f"BTCUSDT PERP (BINANCE) {tf.upper()} · LIQUIDATION MAP ≈ MODEL", TEXT, 3
    )
    render.text(
        canvas,
        left,
        40,
        "ESTIMATED FROM OPEN INTEREST, 10/25/50/100X ASSUMED · NOT ORDERS · NOT A PREDICTION",
        MUTED,
    )
    render.text(canvas, left, 62, caption, MUTED)
    lx = left + render.text_width("LOW ")
    render.text(canvas, left, 88, "LOW", MUTED)
    for k in range(TONES):
        a = float(alpha(np.array([k + 1]))[0])
        canvas[86:102, lx + k * 18 : lx + k * 18 + 16] = BG * (1 - a) + colors[k] * a
    render.text(
        canvas,
        lx + TONES * 18 + 8,
        88,
        f"HIGH: ESTIMATED LIQUIDATIONS, TOP = {q / 1e6:,.0f}M USD PER 0.25% BAND",
        MUTED,
    )
    return canvas


def main() -> None:
    """Pinta los tres marcos, con y sin filtro, e imprime la medida de la rampa."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--raw", type=Path, default=Path("data/raw/liqmap"))
    parser.add_argument("--binance-raw", type=Path, default=Path("data/raw"))
    parser.add_argument("--out", type=Path, required=True, help="dónde dejar las PNG")
    parser.add_argument("--caption", default="")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    p = model.Params()
    metrics, _ = sources.load_metrics(args.raw, "BTCUSDT")
    mark = sources.load_mark(args.raw, "BTCUSDT")
    price = sources.load_price_1m(args.binance_raw)
    for tf, (freq, start, end, margin) in FRAMES.items():
        bars = bars_of(price, freq, pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"))
        longs, shorts = model.simulate(metrics, mark, pd.DatetimeIndex(bars.index), p)
        canvas = draw(bars, longs, shorts, tf, margin, p, args.caption)
        render.write_png(args.out / f"liqmap-{tf}.png", canvas)
        render.write_png(args.out / f"liqmap-{tf}-3000K.png", render.filtered(canvas))
        print(f"{tf}: {len(bars)} bars -> {args.out / f'liqmap-{tf}.png'} (+ -3000K)")
    for line in ramp_report():
        print(line)


if __name__ == "__main__":
    main()
