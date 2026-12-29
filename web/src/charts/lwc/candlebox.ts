// Dónde pinta Lightweight Charts 5.2.1 el cuerpo y la mecha de cada vela y la línea del último
// precio, y el recorte (candlehalo.ts) alrededor, de cerca y de lejos. Lo que se copia de la
// librería, que no lo exporta, está todo aquí (conflationFactor y conflatedGroup, bodyWidth,
// wickWidth, las filas y columnas de haloRects y las filas de priceLineRows), y
// candlebox.test.mjs lo compara con la instalada. Sin imports, para que lo prueben node (web/test)
// y el smoke.

/** El recorte, en px CSS por cada lado del cuerpo y de la mecha. */
export const HALO_PX = 1
/** Su color, el del fondo del gráfico (el nombre en COLORS de theme.ts): la vela, gris o de color,
 *  toca solo eso, como fuera de los perfiles (contrast.test.mjs). */
export const HALO_COLOR = 'background'

/** Cuántas velas seguidas pinta la librería como una sola con `barSpacing` px CSS entre velas,
 *  `devicePixelRatio` (el de la ventana) y `smoothing` (`conflationThresholdFactor`): por debajo de
 *  1 / dpr px entre velas, la potencia de 2 que las deja a entre medio y un píxel del lienzo, hasta
 *  512; si no, 1. Copia de Lightweight Charts 5.2.1 (`enableConflation`, base.ts), que no la
 *  exporta: `_updateConflationFactor` de la escala de tiempo y
 *  `calculateConflationLevelWithSmoothing`. */
export function conflationFactor(
  barSpacing: number,
  devicePixelRatio: number,
  smoothing = 1,
): number {
  const threshold = (1 / devicePixelRatio) * smoothing
  if (barSpacing >= threshold) return 1
  return Math.min(2 ** Math.floor(Math.log2(threshold / barSpacing)), 512)
}

/** El suavizado con que la librería junta las velas de una serie: el de la serie, si lo tiene; si
 *  no, el de la escala de tiempo, y si no, 1. Copia de `_getConflationParams` de Lightweight Charts
 *  5.2.1 (TradingView, Apache-2.0: https://github.com/tradingview/lightweight-charts). */
export const conflationSmoothing = (series?: number, scale?: number): number => series ?? scale ?? 1

/** Lo que mira la librería para saber de cuántas en cuántas junta las velas (conflationTracker). */
export interface ConflationInput {
  /** `enableConflation` de la escala de tiempo. */
  enabled: boolean
  /** El espacio entre velas de la escala de tiempo, en px CSS (`options().barSpacing`). */
  barSpacing: number
  devicePixelRatio: number
  /** `conflationThresholdFactor` de la escala de tiempo y el de la serie. */
  scaleSmoothing?: number
  seriesSmoothing?: number
  /** Cambia con cada `setData` de la serie. */
  data: number
}

/** De cuántas en cuántas pinta la librería las velas de una serie, llamada en cada
 *  `updateAllViews` con lo que ve. No basta con conflationFactor: Lightweight Charts 5.2.1 no lo
 *  recalcula en cada pintado. La escala de tiempo guarda su factor, con el devicePixelRatio de ese
 *  momento, y solo lo rehace al cambiar el espacio entre velas (`_setBarSpacing`) o sus opciones
 *  de fusión (`applyOptions`). La vista de las velas las vuelve a juntar, con el factor de la
 *  serie (el espacio, el devicePixelRatio y el suavizado de ese momento), solo cuando cambia ese
 *  factor guardado o tras un `setData` (`_makeValid` y `_fillRawPoints`). Así, tras el zoom del
 *  navegador o al pasar a otra pantalla, sigue pintando con el factor de antes hasta la siguiente
 *  rueda, y el recorte también. */
export function conflationTracker(): (input: ConflationInput) => number {
  let scaleKey = ''
  let scaleFactor = 1
  let drawnKey = ''
  let drawn = 1
  return (input) => {
    const { enabled, barSpacing, devicePixelRatio, scaleSmoothing, seriesSmoothing, data } = input
    const scale = [enabled, barSpacing, scaleSmoothing].join()
    if (scale !== scaleKey) {
      scaleKey = scale
      scaleFactor = enabled
        ? conflationFactor(barSpacing, devicePixelRatio, scaleSmoothing ?? 1)
        : 1
    }
    const key = `${enabled ? scaleFactor : 0} ${data}`
    if (key !== drawnKey) {
      drawnKey = key
      drawn = enabled
        ? conflationFactor(
            barSpacing,
            devicePixelRatio,
            conflationSmoothing(seriesSmoothing, scaleSmoothing),
          )
        : 1
    }
    return drawn
  }
}

/** Las velas que la librería junta en la `k`-ésima de un run de `count` velas con `factor` (de
 *  conflationFactor): de `factor` en `factor` desde la primera, y la última, también con las que
 *  sobran al final (`_buildChunksFromData`, que las junta a la anterior nivel a nivel). Posiciones
 *  [desde, hasta), sin la de `hasta`. */
export function conflatedGroup(k: number, factor: number, count: number): [number, number] {
  const groups = conflatedGroups(factor, count)
  const start = k * factor
  return [start, k === groups - 1 ? count : start + factor]
}

/** Cuántas velas pinta la librería de un run de `count` con `factor` (conflatedGroup): una por
 *  cada `factor` enteras, y al menos una. */
export const conflatedGroups = (factor: number, count: number): number =>
  Math.max(1, Math.floor(count / factor))

/** El ancho del cuerpo de una vela en px del lienzo con `barSpacing` px CSS entre velas y
 *  `pixelRatio` px del lienzo por px CSS. Copia de Lightweight Charts 5.2.1 (TradingView, Apache-2.0,
 *  reescrita), que no la exporta:
 *  `optimalCandlestickWidth` y la paridad con la mecha de `PaneRendererCandlesticks._drawImpl`
 *  (si la mecha mide un número impar de px, el cuerpo también). Al subir la librería, compararla
 *  con la suya (docs/panel.md, la lista de lo que hay que mirar al subirla). */
export function bodyWidth(barSpacing: number, pixelRatio: number): number {
  let width: number
  if (barSpacing >= 2.5 && barSpacing <= 4) width = Math.floor(3 * pixelRatio)
  else {
    const coeff = 1 - (0.2 * Math.atan(Math.max(4, barSpacing) - 4)) / (Math.PI * 0.5)
    const res = Math.floor(barSpacing * coeff * pixelRatio)
    width = Math.max(Math.floor(pixelRatio), Math.min(res, Math.floor(barSpacing * pixelRatio)))
  }
  if (width >= 2 && Math.floor(pixelRatio) % 2 !== width % 2) width--
  return width
}

/** El ancho de la mecha en px del lienzo: un px CSS, redondeado hacia abajo. `_drawWicks` de
 *  Lightweight Charts 5.2.1 lo acota por el ancho del cuerpo, pero con este mismo como mínimo, así
 *  que siempre sale este. */
export const wickWidth = (pixelRatio: number): number => Math.floor(pixelRatio)

/** Una vela en el gráfico, en px CSS: la x de su centro y la y de su apertura, máximo, mínimo y
 *  cierre. */
export interface CandleBox {
  x: number
  open: number
  high: number
  low: number
  close: number
}

/** Los dos rectángulos del recorte de `candle` en px del lienzo (x, y, ancho, alto, seguidos): el
 *  del cuerpo y el de la mecha, cada uno `HALO_PX` px CSS más ancho por cada lado que lo que pinta
 *  la librería (las mismas filas y columnas que `_drawBorder` y `_drawWicks`: el cuerpo, de la fila
 *  de arriba a la de abajo, y la mecha, del máximo al mínimo, las dos incluidas). `hr` y `vr`: px
 *  del lienzo por px CSS, de ancho y de alto. */
export function haloRects(candle: CandleBox, barSpacing: number, hr: number, vr: number): number[] {
  const body = bodyWidth(barSpacing, hr)
  const wick = wickWidth(hr)
  const padX = Math.max(1, Math.round(HALO_PX * hr))
  const padY = Math.max(1, Math.round(HALO_PX * vr))
  const centerX = Math.round(candle.x * hr)
  const top = Math.round(Math.min(candle.open, candle.close) * vr)
  const bottom = Math.round(Math.max(candle.open, candle.close) * vr)
  const high = Math.round(candle.high * vr)
  const low = Math.round(candle.low * vr)
  const bodyLeft = centerX - Math.floor(body * 0.5)
  const wickLeft = centerX - Math.floor(wick * 0.5)
  return [
    ...[bodyLeft - padX, top - padY, body + 2 * padX, bottom - top + 1 + 2 * padY],
    ...[wickLeft - padX, high - padY, wick + 2 * padX, low - high + 1 + 2 * padY],
  ]
}

/** Las filas del lienzo de la línea del último precio en `y` px CSS, `lineWidth` px CSS de grueso
 *  (`priceLineWidth`), como las pinta Lightweight Charts 5.2.1, que no lo exporta: la fila de
 *  `Math.round(y · vr)` y el grueso `floor(lineWidth · hr)`, con el ancho y no con el alto, y el
 *  trazo medio píxel más abajo si es impar (`HorizontalLineRenderer._drawImpl` y
 *  `drawHorizontalLine`), así que cubre filas enteras desde `round(y · vr) - floor(grueso / 2)`.
 *  Un grueso de 0 el lienzo no lo acepta y se queda con 1. La primera fila y cuántas, o null si
 *  la librería no la pinta (fuera de las `height` filas del lienzo). */
export function priceLineRows(
  y: number,
  lineWidth: number,
  hr: number,
  vr: number,
  height: number,
): [number, number] | null {
  const row = Math.round(y * vr)
  if (!(row >= 0 && row <= height)) return null
  const width = Math.max(1, Math.floor(lineWidth * hr))
  return [row - Math.floor(width / 2), width]
}

/** El recorte de la línea del último precio: de lado a lado del
 *  lienzo de `width` × `height` px, sus filas (priceLineRows) y `HALO_PX` px CSS más por arriba y
 *  por abajo, en px del lienzo (x, y, ancho, alto); vacío si la librería no la pinta. */
export function priceLineHalo(
  y: number,
  lineWidth: number,
  hr: number,
  vr: number,
  { width, height }: { width: number; height: number },
): number[] {
  const rows = priceLineRows(y, lineWidth, hr, vr, height)
  if (!rows) return []
  const pad = Math.max(1, Math.round(HALO_PX * vr))
  return [0, rows[0] - pad, width, rows[1] + 2 * pad]
}

/** Las posiciones de vela que mirar para recortar lo que se ve del rango lógico visible (`from`,
 *  `to`, fraccionarios, como los da la librería): las que caen dentro y una más por cada lado,
 *  cuyo cuerpo y recorte pueden asomar por el borde. Las dos incluidas. */
export function haloSpan(range: { from: number; to: number }): [number, number] {
  return [Math.floor(range.from) - 1, Math.ceil(range.to) + 1]
}

/** Las velas de un run, en precio. */
export interface Ohlc {
  open: number
  high: number
  low: number
  close: number
}

/** Lo que necesita haloPaint de la vista. `first` y `last`: las posiciones de las velas que mirar
 *  (las dos incluidas); `factor`, cuántas pinta juntas la librería (conflationFactor); `spacing`,
 *  los px CSS entre velas; `xOf`, la x en px CSS del centro de la vela en una posición, y `yOf`, la
 *  y en px CSS de un precio (NaN si no la hay). */
export interface HaloView {
  first: number
  last: number
  factor: number
  spacing: number
  xOf(position: number): number
  yOf(price: number): number
}

/** El recorte de un pintado: sus rectángulos en px del lienzo (x, y, ancho, alto, seguidos),
 *  cuántas velas miró (`looked`), cuántas pinta la librería y recortó (`painted`; juntas, de lejos,
 *  cuentan como una) y el centro de cada una en px del lienzo. */
export interface HaloPaint {
  rects: number[]
  looked: number
  painted: number
  centers: [number, number][]
}

/** El recorte de las velas `view.first` a `view.last` de `candles`, en px del lienzo, como las
 *  pinta la librería: de lejos, junta las que pinta como una sola (conflatedGroup), con el máximo
 *  y el mínimo de todas, la apertura de la primera y el cierre de la última, en la x de la primera.
 *  Cada vela, con sus dos rectángulos (haloRects). Cuando el cuerpo y la mecha ocupan las mismas
 *  columnas (velas de un px CSS de ancho), las seguidas que caen en las mismas columnas y se tocan
 *  en alto (con el recorte) van en un solo rectángulo: es el mismo recorte que el de cada una por
 *  separado, y de lejos deja uno por columna del lienzo en vez de uno por vela. */
export function haloPaint(
  candles: readonly Ohlc[],
  view: HaloView,
  hr: number,
  vr: number,
): HaloPaint {
  const { factor, spacing, xOf, yOf } = view
  const groups = conflatedGroups(factor, candles.length)
  const rects: number[] = []
  const centers: [number, number][] = []
  let looked = 0
  // La tira de columnas que se va juntando: su x y su ancho, y sus filas, las dos incluidas.
  let runX = Number.NaN
  let runW = 0
  let runTop = 0
  let runBottom = 0
  const flush = () => {
    if (!Number.isNaN(runX)) rects.push(runX, runTop, runW, runBottom - runTop + 1)
    runX = Number.NaN
  }
  if (!candles.length || view.last < view.first) return { rects, looked, painted: 0, centers }
  const k0 = Math.min(groups - 1, Math.max(0, Math.floor(view.first / factor)))
  const k1 = Math.min(groups - 1, Math.max(0, Math.floor(view.last / factor)))
  for (let k = k0; k <= k1; k++) {
    const [start, end] = conflatedGroup(k, factor, candles.length)
    let high = candles[start].high
    let low = candles[start].low
    for (let i = start + 1; i < end; i++) {
      if (candles[i].high > high) high = candles[i].high
      if (candles[i].low < low) low = candles[i].low
    }
    looked += end - start
    const box = {
      x: xOf(start),
      open: yOf(candles[start].open),
      high: yOf(high),
      low: yOf(low),
      close: yOf(candles[end - 1].close),
    }
    if ([box.x, box.open, box.high, box.low, box.close].some(Number.isNaN)) continue
    const r = haloRects(box, spacing, hr, vr)
    centers.push([Math.round(box.x * hr), Math.round(((box.open + box.close) / 2) * vr)])
    if (r[0] !== r[4] || r[2] !== r[6]) {
      flush()
      rects.push(...r)
      continue
    }
    const top = Math.min(r[1], r[5])
    const bottom = Math.max(r[1] + r[3], r[5] + r[7]) - 1
    if (r[0] === runX && top <= runBottom + 1 && bottom >= runTop - 1) {
      runTop = Math.min(runTop, top)
      runBottom = Math.max(runBottom, bottom)
    } else {
      flush()
      runX = r[0]
      runW = r[2]
      runTop = top
      runBottom = bottom
    }
  }
  flush()
  return { rects, looked, painted: centers.length, centers }
}
