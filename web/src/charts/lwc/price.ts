// El gráfico de precio: velas, fills como triángulos, niveles del grid, indicadores, el TPO y el
// perfil de volumen.

import {
  CandlestickSeries,
  type CandlestickSeriesPartialOptions,
  type IChartApi,
  type IPriceLine,
  LineStyle,
} from 'lightweight-charts'
import { COLORS } from '../../theme'
import type {
  Candle,
  DrawingSurface,
  Marker,
  PriceChart,
  TpoDrawing,
  ValueFormat,
  VolumeProfileDrawing,
} from '../index'
import type { TimeAxis } from '../timeaxis'
import { newChart, priceFormat, toTime } from './base'
import { candleHalo } from './candlehalo'
import { drawingSurface } from './drawings'
import { fillMarks, type PlacedFill } from './fills'
import { PRICE_MARGINS } from './margins'
import { runMarksPrimitive } from './marks'
import { ringMarks } from './rings'
import { studySeries } from './studies'
import { timeChart } from './timechart'
import { tpoPrimitive } from './tpo'
import { volumePrimitive } from './vprofile'

/** Las velas de siempre: verdes las alcistas y rojas las bajistas, sin borde, y la línea del
 *  último precio y su etiqueta del eje, del color de la última vela (`priceLineColor` vacío). */
const CANDLES: CandlestickSeriesPartialOptions = {
  upColor: COLORS.up,
  downColor: COLORS.down,
  borderVisible: false,
  wickUpColor: COLORS.up,
  wickDownColor: COLORS.down,
  priceLineColor: '',
}

/** Las velas mientras se ve el TPO: en gris, para que no se confundan
 *  con sus bloques de colores, y distintas por la forma: la alcista hueca (relleno transparente,
 *  solo el borde) y la bajista rellena. La línea del último precio, gris también con la última
 *  vela alcista: la librería la pinta del relleno de esa vela, que aquí es transparente, y se
 *  perdía, y el recorte (candlehalo.ts) dejaba su franja vacía. */
const TPO_CANDLES: CandlestickSeriesPartialOptions = {
  upColor: 'rgba(0, 0, 0, 0)',
  downColor: COLORS.tpoCandle,
  borderVisible: true,
  borderUpColor: COLORS.tpoCandle,
  borderDownColor: COLORS.tpoCandle,
  wickUpColor: COLORS.tpoCandle,
  wickDownColor: COLORS.tpoCandle,
  priceLineColor: COLORS.tpoCandle,
}

export function createPriceChart(format: ValueFormat): PriceChart {
  const { chart, element } = newChart()
  const series = chart.addSeries(CandlestickSeries, {
    priceFormat: priceFormat(format),
    ...CANDLES,
  })
  series.priceScale().applyOptions({ scaleMargins: PRICE_MARGINS })
  const marks = fillMarks(chart)
  series.attachPrimitive(marks)
  let levelLines: IPriceLine[] = []
  let byTime = new Map<number, Candle>()
  let candles: Candle[] = []
  /** Los triángulos que se pusieron la última vez, para outlinedFills. */
  let markers: Marker[] = []
  const setFills = (fills: Marker[]) => {
    markers = fills
    marks.setFills(placeFills(chart, fills))
  }
  /** Las aperturas de las velas y lo que dura cada una (la menor distancia entre dos), para poner
   *  el TPO en el eje de las velas. */
  let axis: TimeAxis = { times: [], step: 60 }
  // Las marcas del run, debajo de los anillos.
  const runMarks = runMarksPrimitive(chart, (time) => byTime.get(time))
  series.attachPrimitive(runMarks)
  const rings = ringMarks(chart, (time) => byTime.get(time))
  series.attachPrimitive(rings)
  // Antes que las franjas de drawOverlays: las velas reconstruidas y la cruz, encima del TPO.
  const tpo = tpoPrimitive(chart, series, () => axis)
  series.attachPrimitive(tpo)
  /** Dónde empiezan los perfiles del TPO que se ve (s UTC): ahí va la línea de periodo (VpA). */
  let tpoStarts: ReadonlySet<number> = new Set()
  // Después del TPO: el perfil de volumen se pinta encima de él.
  const volume = volumePrimitive(
    chart,
    series,
    () => axis,
    () => tpoStarts,
  )
  series.attachPrimitive(volume)
  /** Lo que se ve de los perfiles: el TPO y el de volumen, cada uno si se ve. */
  const over = { tpo: false, volume: false }
  /** Si se ve alguno de los dos perfiles. */
  const profiled = () => over.tpo || over.volume
  // Encima de los dos perfiles y debajo de las velas y de las franjas de drawOverlays: el recorte
  // de las velas, con cualquiera de los dos a la vista (A1 y VpG).
  const halo = candleHalo(chart, series, profiled, () => candles)
  series.attachPrimitive(halo)
  let gray = false
  let gridless = false
  /** Las velas en gris solo mientras se ve el TPO (As-4a; con el perfil de volumen solo, de color:
   *  VpG), y sin cuadrícula mientras se ve cualquiera de los dos perfiles (Vg-a); si no, como
   *  siempre. */
  const showCandles = () => {
    if (over.tpo !== gray) {
      gray = over.tpo
      series.applyOptions(gray ? TPO_CANDLES : CANDLES)
    }
    if (profiled() !== gridless) {
      gridless = profiled()
      const visible = !gridless
      chart.applyOptions({ grid: { vertLines: { visible }, horzLines: { visible } } })
    }
  }

  const base = timeChart(chart, element, (time) => {
    const candle = byTime.get(time)
    return candle ? { series, value: candle.close } : null
  })
  base.drawOverlays(series)
  const studies = studySeries(chart, series, format, base)
  const paneResizeListeners: (() => void)[] = []
  // La persona cambia las alturas: se apuntan antes de avisar, para que quien lo oiga lea ya las
  // nuevas (keptStudyPaneHeights).
  base.onPaneResize((moved) => {
    studies.paneResized(moved)
    for (const cb of paneResizeListeners) cb()
  })
  const layoutListeners: (() => void)[] = []
  const laidOut = () => {
    for (const cb of layoutListeners) cb()
  }
  const layout = new ResizeObserver(laidOut)
  // Al cambiar el alto del gráfico, los paneles de debajo conservan el que se les dio (o el de
  // fábrica) y las velas toman el resto (Hd-20): la librería los estiraría o apretaría en
  // proporción, y en el mínimo de un Chart las velas se quedaban por debajo del suyo. Solo el del
  // gráfico: al arrastrar un separador, los paneles cambian y él no.
  let height = 0
  /** Si se aprieta (setSqueezed): al cambiar, los paneles de debajo vuelven a repartirse. */
  let squeezed = false
  new ResizeObserver(() => {
    const now = Math.round(element.getBoundingClientRect().height)
    if (now === height) return
    height = now
    studies.setPaneHeights(studies.keptPaneHeights())
  }).observe(element)
  // El área de las velas cambia también sin cambiar el gráfico: al ensancharse su eje de precios.
  chart.timeScale().subscribeSizeChange(laidOut)
  /** Mira el tamaño del gráfico y el de cada panel, que cambian al arrastrar su separador. Tras
   *  poner o quitar paneles: al empezar a mirarlos, avisa. */
  const watchPanes = () => {
    layout.disconnect()
    layout.observe(element)
    for (const pane of chart.panes()) {
      const el = pane.getHTMLElement()
      if (el) layout.observe(el)
    }
  }
  /** Sus dibujos, creados la primera vez que se piden (drawings.ts). */
  let surface: DrawingSurface | null = null
  return {
    ...base,
    drawings: () => {
      // Las verticales, en la vela que contiene su instante: la de la librería en el panel de las
      // velas, y la misma en los de debajo.
      surface ??= drawingSurface(
        chart,
        series,
        element,
        (lines) =>
          base.setVerticals(
            lines.flatMap((l) => {
              const time = containing(candles, l.time)
              return time === null ? [] : [{ ...l, time }]
            }),
          ),
        () => (candles.length > 1 ? shortestStep(candles) : null),
        (t) => containing(candles, t),
        () => candles,
      )
      return surface
    },
    setData: (bars, fills, levels, indicators) => {
      candles = bars
      byTime = new Map(bars.map((c) => [c.time, c]))
      axis = { times: bars.map((c) => c.time), step: shortestStep(bars) }
      series.setData(bars.map((c) => ({ ...c, time: toTime(c.time) })))
      studies.setData(bars, indicators)
      watchPanes()
      setFills(fills)
      for (const line of levelLines) series.removePriceLine(line)
      levelLines = levels.map((price) =>
        series.createPriceLine({
          price,
          color: COLORS.level,
          lineWidth: 1,
          lineStyle: LineStyle.Dotted,
          axisLabelVisible: false,
        }),
      )
    },
    setFills,
    outlinedFills: () => markers.filter((m) => m.outline).map((m) => m.time),
    priceToY: (price) => series.priceToCoordinate(price),
    setRings: rings.set,
    ringTimes: rings.times,
    setMarks: runMarks.set,
    drawnMarks: runMarks.drawn,
    setTpo: (next: TpoDrawing | null) => {
      tpoStarts = new Set(next?.visible ? next.profiles.map((p) => p.start) : [])
      tpo.set(next)
      over.tpo = next?.visible ?? false
      showCandles()
    },
    onTpoRows: (cb) => tpo.onRows(cb),
    setVolumeProfile: (next: VolumeProfileDrawing | null) => {
      volume.set(next)
      over.volume = next?.visible ?? false
      showCandles()
    },
    onVolumeRows: (cb) => volume.onRows(cb),
    volumeProfileState: () => volume.state(),
    tpoState: () => ({
      ...tpo.state(),
      gray,
      grid: chart.options().grid.horzLines.visible,
      priceLineColor: series.options().priceLineColor,
      halo: halo.state(),
    }),
    setStudies: (indicators) => {
      studies.setData(candles, indicators)
      watchPanes()
    },
    studyPaneTops: () => {
      const top = (index: number | null) => {
        const pane = index === null ? null : chart.panes()[index]?.getHTMLElement()
        return pane ? pane.getBoundingClientRect().top - element.getBoundingClientRect().top : null
      }
      const { volume, oscillator } = studies.panes()
      return { volume: top(volume), oscillator: top(oscillator) }
    },
    studyPaneHeights: studies.paneHeights,
    keptStudyPaneHeights: studies.keptPaneHeights,
    setStudyPaneHeights: studies.setPaneHeights,
    setSqueezed: (on) => {
      if (on === squeezed) return
      squeezed = on
      base.setSqueezed(on)
      studies.setPaneHeights(studies.keptPaneHeights())
    },
    onPaneResize: (cb) => paneResizeListeners.push(cb),
    candlesWidth: () => chart.timeScale().width(),
    settled: () =>
      Math.abs(
        chart.timeScale().width() + chart.priceScale('right').width() - element.clientWidth,
      ) <= 2,
    candlesHeight: () => chart.panes()[0]?.getHTMLElement()?.getBoundingClientRect().height ?? 0,
    onPaneLayout: (cb) => layoutListeners.push(cb),
    dispose: () => {
      surface?.dispose()
      layout.disconnect()
      base.dispose()
    },
    onCandle: (cb) => base.onTime((time) => cb(time === null ? null : (byTime.get(time) ?? null))),
    studyData: studies.data,
  }
}

/** Lo que dura cada vela de `bars`, en segundos: la menor distancia entre dos seguidas (un hueco
 *  solo la alarga). Con una sola vela, un minuto. */
/** La apertura de la vela de `bars` (en orden) que contiene el instante `t` (segundos): la última
 *  que abre en él o antes; null antes de la primera. */
export function containing(bars: readonly Candle[], t: number): number | null {
  let lo = 0
  let hi = bars.length - 1
  if (hi < 0 || t < bars[0].time) return null
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1
    if (bars[mid].time <= t) lo = mid
    else hi = mid - 1
  }
  return bars[lo].time
}

function shortestStep(bars: Candle[]): number {
  let step = Number.POSITIVE_INFINITY
  for (let i = 1; i < bars.length; i++) step = Math.min(step, bars[i].time - bars[i - 1].time)
  return Number.isFinite(step) ? step : 60
}

/** Pone cada fill en la posición de su vela en el eje de tiempo, ordenados por vela; fuera los de
 *  velas que no están. Tras `setData`: la posición la da el eje, que cuenta los instantes de todas
 *  las series del gráfico y no solo las velas. */
function placeFills(chart: IChartApi, fills: Marker[]): PlacedFill[] {
  const scale = chart.timeScale()
  return fills
    .flatMap((f) => {
      const index = scale.timeToIndex(toTime(f.time))
      return index === null ? [] : [{ index, price: f.price, side: f.side, outline: f.outline }]
    })
    .sort((a, b) => a.index - b.index)
}
