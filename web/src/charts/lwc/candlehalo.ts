// El recorte de las velas (A1, Cayi, 2026-11-25: "A1 queda genial, es perfecto"; VpG; Vel-zoom =
// b): debajo de las velas y encima del TPO y del perfil de volumen, pinta del color del fondo el
// cuerpo y la mecha de cada vela a la vista, 1 px CSS más anchos por cada lado (candlebox.ts),
// también de lejos. Así la vela toca siempre el fondo, como fuera de los perfiles: la gris del TPO,
// sobre su amarillo, se quedaba en 1,02:1, y la verde y la roja, sobre el azul del perfil de
// volumen solo, en 1,35-1,58:1. La gris alcista sigue hueca (su hueco, del fondo) y la bajista,
// rellena. Y la línea del último precio, que la librería pinta encima en el color de la vela (en
// gris con el TPO): una franja del fondo en sus filas y 1 px más por arriba y por abajo, para que
// solo toque el fondo, como fuera de los perfiles; sobre el amarillo
// del TPO se quedaba en 1,02:1.

import {
  type IChartApi,
  type ISeriesApi,
  type ISeriesPrimitive,
  type Logical,
  PriceScaleMode,
  type Time,
} from 'lightweight-charts'
import { COLORS } from '../../theme'
import type { Candle, HaloState } from '../index'
import { toTime } from './base'
import {
  conflationTracker,
  HALO_COLOR,
  type HaloPaint,
  type HaloView,
  haloPaint,
  haloSpan,
  priceLineHalo,
} from './candlebox'
import { bitmapRenderer } from './profilepaint'

/** La y en px CSS de un precio en la escala de `series`, NaN sin ella, para una vista entera de
 *  velas. La librería la saca de una recta sobre el precio o, con la escala logarítmica, sobre
 *  log10(precio + 0,0001) (`toLog`, con su `defLogFormula`, la de rangos de 1 o más): se mide con
 *  dos precios de verdad y se comprueba con un tercero, y así cuesta una multiplicación por precio
 *  en vez de una llamada a la librería. Si el tercero no cae en la recta, la llamada (`probe`: un
 *  precio del run). */
function priceToY(series: ISeriesApi<'Candlestick'>, probe: number): (price: number) => number {
  const call = (price: number) => series.priceToCoordinate(price) ?? Number.NaN
  const log = series.priceScale().options().mode === PriceScaleMode.Logarithmic
  const g = log ? (p: number) => Math.log10(p + 1e-4) : (p: number) => p
  const [p1, p2, p3] = [probe, probe * 2, probe * 0.5]
  const [y1, y2, y3] = [p1, p2, p3].map(call)
  const slope = (y2 - y1) / (g(p2) - g(p1))
  const line = (p: number) => y1 + slope * (g(p) - g(p1))
  return Math.abs(line(p3) - y3) <= 1e-4 ? line : call
}

/** El recorte de las velas de `series`, que son `candles()` (las de su setData, en el mismo orden),
 *  solo mientras `on()` (algún perfil a la vista). Mira solo las velas del rango visible
 *  (haloSpan) y, de lejos, las junta como la librería (haloPaint), con su factor
 *  (conflationTracker). Los rectángulos se rehacen solo al cambiar la vista: con el ratón encima,
 *  se repintan los de antes. `state` dice lo que hizo en el último pintado. */
export function candleHalo(
  chart: IChartApi,
  series: ISeriesApi<'Candlestick'>,
  on: () => boolean,
  candles: () => readonly Candle[],
): ISeriesPrimitive<Time> & { state(): HaloState } {
  let view: HaloView | null = null
  /** Lo que decide la vista: si cambia, se rehacen los rectángulos. */
  let viewKey = ''
  let spacing = 0
  let factor = 1
  let paint: HaloPaint = { rects: [], looked: 0, painted: 0, centers: [] }
  let paintKey = ''
  /** La y en px CSS de la línea del último precio (el cierre de la última vela del run, no de la
   *  última a la vista: `priceLineSource` LastBar), NaN sin ella, y su recorte del último pintado. */
  let lineY = Number.NaN
  let line: number[] = []
  /** Las velas de la última vista y cuántas veces han cambiado (otro run u otro marco). */
  let seen: readonly Candle[] = []
  let version = 0
  /** El factor con que pinta la librería, que no lo recalcula en cada pintado. */
  const track = conflationTracker()
  const renderer = bitmapRenderer((ctx, bitmap, hr, vr) => {
    if (!view) {
      paint = { rects: [], looked: 0, painted: 0, centers: [] }
      paintKey = ''
      line = []
      return
    }
    const key = `${viewKey} ${hr} ${vr}`
    if (key !== paintKey) {
      paint = haloPaint(candles(), view, hr, vr)
      paintKey = key
    }
    line = Number.isNaN(lineY)
      ? []
      : priceLineHalo(lineY, series.options().priceLineWidth, hr, vr, bitmap)
    const r = paint.rects
    if (!r.length && !line.length) return
    ctx.fillStyle = COLORS[HALO_COLOR]
    ctx.beginPath()
    for (let i = 0; i < r.length; i += 4) ctx.rect(r[i], r[i + 1], r[i + 2], r[i + 3])
    if (line.length) ctx.rect(line[0], line[1], line[2], line[3])
    ctx.fill()
  })
  return {
    updateAllViews: () => {
      view = null
      lineY = Number.NaN
      const bars = candles()
      if (bars !== seen) {
        seen = bars
        version++
      }
      const scale = chart.timeScale()
      const options = scale.options()
      spacing = options.barSpacing
      // También con el recorte apagado, para enterarse de cuándo recalcula la librería su factor.
      factor = track({
        enabled: options.enableConflation,
        barSpacing: spacing,
        devicePixelRatio: window.devicePixelRatio || 1,
        scaleSmoothing: options.conflationThresholdFactor,
        seriesSmoothing: series.options().conflationThresholdFactor,
        data: version,
      })
      const range = scale.getVisibleLogicalRange()
      if (!on() || !range || !bars.length) return
      // La posición de cada vela en el eje de tiempo, que cuenta los instantes de todas las series
      // del gráfico: si no hay más que los de las velas, de la primera a la última sin huecos, se
      // calcula; si no, se pregunta a la librería vela a vela.
      const indexOf = (position: number) =>
        scale.timeToIndex(toTime(bars[position].time)) ?? Number.NaN
      const [i0, iN] = [indexOf(0), indexOf(bars.length - 1)]
      const dense = iN - i0 === bars.length - 1
      const index = dense ? (position: number) => i0 + position : indexOf
      const [xA, xB] = [i0, iN].map((i) => scale.logicalToCoordinate(i as Logical) ?? Number.NaN)
      const step = bars.length > 1 ? (xB - xA) / (bars.length - 1) : spacing
      const xOf = dense
        ? (position: number) => xA + position * step
        : (position: number) => scale.logicalToCoordinate(index(position) as Logical) ?? Number.NaN
      // Las posiciones de las velas del rango visible (y una más por cada lado).
      const [from, to] = haloSpan(range)
      /** La primera posición en `logical` o después. */
      const positionAt = (logical: number) => {
        let [lo, hi] = [0, bars.length]
        while (lo < hi) {
          const mid = (lo + hi) >> 1
          if (index(mid) < logical) lo = mid + 1
          else hi = mid
        }
        return lo
      }
      const first = Math.max(0, positionAt(from))
      const last = Math.min(bars.length - 1, positionAt(to + 1) - 1)
      const yOf = priceToY(series, bars[first]?.close ?? bars[0].close)
      const probe = [yOf(1), yOf(2)]
      if (series.options().priceLineVisible) lineY = yOf(bars[bars.length - 1].close)
      view = { first, last, factor, spacing, xOf, yOf }
      viewKey = [version, first, last, factor, spacing, xA, xB, ...probe].join()
    },
    paneViews: () => [{ renderer: () => renderer, zOrder: () => 'bottom' }],
    state: () => ({
      on: on(),
      spacing,
      factor,
      looked: view ? paint.looked : 0,
      painted: view ? paint.painted : 0,
      rects: view ? paint.rects.length / 4 : 0,
      centers: view ? paint.centers : [],
      line: view ? line : [],
    }),
  }
}
