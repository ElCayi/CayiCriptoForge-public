// Los indicadores del gráfico de precio (PriceStudies de charts/index.ts): sus líneas sobre las
// velas, el relleno tenue entre las bandas, y debajo, cada uno en su panel, el volumen con sus
// medias y el oscilador.

import {
  type AutoscaleInfo,
  HistogramSeries,
  type IChartApi,
  type IPriceLine,
  type IPrimitivePaneRenderer,
  type ISeriesApi,
  type ISeriesPrimitive,
  LineSeries,
  LineStyle,
  LineType,
  type LineWidth,
  type Logical,
  type Time,
  type UTCTimestamp,
} from 'lightweight-charts'
import { COLORS } from '../../theme'
import type { Candle, PriceStudies, StudyLine, ValueFormat } from '../index'
import { LOWER_PANE_HEIGHT, lowerPaneScale, priceFormat, toTime } from './base'
import { gappedConflation, gappedPoints, HIDDEN } from './gapped'
import { VOLUME_MARGINS } from './margins'
import type { timeChart } from './timechart'

/** Lo que usa studySeries de timeChart: los paneles de debajo llevan también las rayas de los
 *  huecos y la franja de la cruz, que se sueltan al quitarlos, y su altura. */
type Base = Pick<ReturnType<typeof timeChart>, 'drawOverlays' | 'paneHeight' | 'removeSeries'>

/** La altura en píxeles que se le dio al panel del volumen, la del oscilador y la de la franja de
 *  la equity; sin ella, la de fábrica. */
export interface StudyPaneHeights {
  volume?: number
  oscillator?: number
  equity?: number
}

/** Una serie con lo último que se le puso: si no cambia, no se le vuelve a poner. */
interface Drawn<T extends 'Line' | 'Histogram', D> {
  series: ISeriesApi<T>
  data: D
}

/** Unas líneas, por su clave (lineKeys). */
type Lines = Map<string, Drawn<'Line', (number | null)[]>>

/** Las series de los indicadores de un gráfico de precio, junto a sus velas (`candles`, la
 *  primera serie del gráfico), que quedan por encima de ellas.
 *
 *  Poner, quitar o cambiar uno (en la leyenda) toca solo sus series: las demás se quedan, y con
 *  ellas la altura que se le dio a los paneles de debajo (al quitar uno, su sitio se lo queda el
 *  precio). Quitar y poner series, y ponerles datos, es lo caro con decenas de miles de velas (cada
 *  una rehace el eje de tiempo). Ocultar uno (👁) ni eso: su serie se queda, sin pintarse.
 *
 *  La altura de cada panel de debajo solo la cambia la persona, con su separador o su doble clic
 *  (paneResized), o setPaneHeights; la que se le dio se guarda aquí, también la de un panel que no
 *  está, que sale con ella al volver a ponerlo. */
export function studySeries(
  chart: IChartApi,
  candles: ISeriesApi<'Candlestick'>,
  format: ValueFormat,
  base: Base,
) {
  /** Las líneas sobre el precio. */
  let lines: Lines = new Map()
  /** Las barras del volumen (con sus colores) y sus medias, en su panel. */
  let volume: Drawn<'Histogram', string[]> | null = null
  let volumeLines: Lines = new Map()
  let oscillator: (Drawn<'Line', (number | null)[]> & { key: string }) | null = null
  /** La franja de la equity (MC-1 = c), la de más abajo; su alto, como el de las demás. */
  let equity: Drawn<'Line', (number | null)[]> | null = null
  let levels: IPriceLine[] = []
  /** Las alturas que se dieron a sus paneles, estén o no (setPaneHeights y paneResized). */
  let heights: StudyPaneHeights = {}
  const fills = bandFills(chart, candles)
  candles.attachPrimitive(fills)
  /** Las velas que se pintaron, sus instantes y sus rellenos. */
  let bars: Candle[] = []
  let times: UTCTimestamp[] = []
  let filled: PriceStudies['fills'] = []
  /** Pone a `series` los puntos de `values` en `times`, con sus huecos cortados (gappedPoints), y
   *  a la vez su factor de fusión: con un hueco o un corte no se fusiona (gappedConflation), y
   *  cambia con los datos. Juntos, para que ninguna línea tenga uno sin el otro. */
  const setGapped = (
    series: ISeriesApi<'Line'>,
    values: (number | null)[],
    steps = false,
    breaks: number[] = [],
  ) => {
    const factor = gappedConflation(values, { steps, unfused: breaks.length > 0 })
    if (series.options().conflationThresholdFactor !== factor)
      series.applyOptions({ conflationThresholdFactor: factor })
    series.setData(gappedPoints(times, values, steps, breaks))
  }
  /** Lo que diga `pick` de cada punto con valor de `series`, en cada vela de `times` (null: sin
   *  él, o un punto transparente en escalera, el relleno de un hueco o de un corte de
   *  gappedPoints). data() de la librería empieza en el primer valor: sin esto, perdería el
   *  calentamiento. */
  const perBar = <V>(
    series: ISeriesApi<'Line'> | ISeriesApi<'Histogram'>,
    pick: (point: { value: number; color?: string }) => V,
  ): (V | null)[] => {
    const options = series.options()
    const steps = 'lineType' in options && options.lineType === LineType.WithSteps
    const filler = (p: { color?: string }) => steps && p.color === HIDDEN
    const byTime = new Map(
      series
        .data()
        .flatMap((p) => ('value' in p && !filler(p) ? [[p.time, pick(p)] as const] : [])),
    )
    return times.map((time) => byTime.get(time) ?? null)
  }
  /** Una línea en el panel `pane`. Con `scaled`, cuenta para la escala automática de su panel; si
   *  no, la escala la dan las velas: con los indicadores, el precio se ve igual que sin ellos (una
   *  banda que se sale por arriba o por abajo queda cortada). Con `steps`, en escalera. */
  const addLine = (
    color: string,
    width: number,
    valueFormat: ValueFormat,
    pane = 0,
    scaled = false,
    steps = false,
  ) =>
    chart.addSeries(
      LineSeries,
      {
        color,
        lineWidth: width as LineWidth,
        priceFormat: priceFormat(valueFormat),
        lastValueVisible: false,
        priceLineVisible: false,
        crosshairMarkerVisible: false,
        ...(steps && { lineType: LineType.WithSteps }),
        ...(!scaled && { autoscaleInfoProvider: () => null }),
      },
      pane,
    )
  /** Quita las líneas de `drawn` que no están en `wanted` y pone con `add` las que faltan (sin
   *  datos). */
  const reshapeLines = (
    drawn: Lines,
    wanted: StudyLine[],
    add: (line: StudyLine) => ISeriesApi<'Line'>,
  ): Lines => {
    const keys = lineKeys(wanted)
    for (const [key, line] of drawn) if (!keys.includes(key)) base.removeSeries(line.series)
    return new Map(
      wanted.map((line, i) => [keys[i], drawn.get(keys[i]) ?? { series: add(line), data: [] }]),
    )
  }
  /** Lo común de un panel nuevo debajo del precio, con `series` como su primera serie: su escala en
   *  lineal y con `margins` (lowerPaneScale), las rayas de los huecos y la franja de la cruz, y
   *  `height` píxeles (sin ella, los de fábrica). */
  const lowerPane = <T extends 'Line' | 'Histogram'>(
    series: ISeriesApi<T>,
    height: number | undefined,
    margins?: typeof VOLUME_MARGINS,
  ) => {
    lowerPaneScale(series, margins)
    base.drawOverlays(series)
    base.paneHeight(series, height ?? LOWER_PANE_HEIGHT, true)
    return series
  }
  /** El volumen en un panel nuevo, justo debajo del precio (encima del oscilador, si está), con su
   *  escala, que llega abajo del todo: las barras salen del borde del panel. */
  const addVolume = (valueFormat: ValueFormat) => {
    const series = chart.addSeries(
      HistogramSeries,
      { priceFormat: priceFormat(valueFormat), lastValueVisible: false, priceLineVisible: false },
      chart.panes().length,
    )
    series.getPane().moveTo(1)
    return lowerPane(series, heights.volume, VOLUME_MARGINS)
  }
  /** El oscilador `o` en un panel nuevo, el de más abajo, con su escala, que incluye siempre sus
   *  rayas (las deja en `levels`). */
  const addOscillator = (o: NonNullable<PriceStudies['oscillator']>) => {
    const series = addLine(o.color, o.width, o.format, chart.panes().length)
    const [low, high] = [Math.min(...o.levels), Math.max(...o.levels)]
    series.applyOptions({
      autoscaleInfoProvider: (original: () => AutoscaleInfo | null) => {
        const range = original()?.priceRange
        return {
          priceRange: {
            minValue: Math.min(range?.minValue ?? low, low),
            maxValue: Math.max(range?.maxValue ?? high, high),
          },
        }
      },
    })
    // Las de los extremos (las bandas), discontinuas en el gris de los niveles del grid; las de
    // dentro, del mismo gris y punteadas con más hueco, más tenues.
    levels = o.levels.map((price) =>
      series.createPriceLine({
        price,
        color: COLORS.level,
        lineWidth: 1,
        lineStyle: [low, high].includes(price) ? LineStyle.Dashed : LineStyle.SparseDotted,
        axisLabelVisible: false,
      }),
    )
    return lowerPane(series, heights.oscillator)
  }
  /** Pone `studies` y quita lo que sobra de lo que había, de abajo arriba: un panel que se vacía
   *  desaparece y los de debajo suben. Lo nuevo, sin datos. */
  const reshape = (studies: PriceStudies) => {
    const o = studies.oscillator
    // Sin el color: cambiarlo no rehace el panel, que perdería la altura que se le dio.
    const oscillatorKey = o && JSON.stringify([o.width, o.levels])
    // La equity va siempre la de más abajo: si va a entrar el oscilador, que entra abajo del todo,
    // se quita y se vuelve a poner después.
    const e = studies.equity ?? null
    if (equity && (!e || (oscillatorKey && oscillator?.key !== oscillatorKey))) {
      base.removeSeries(equity.series)
      equity = null
    }
    if (oscillator && oscillator.key !== oscillatorKey) {
      base.removeSeries(oscillator.series)
      oscillator = null
      levels = []
    }
    if (o && oscillator && oscillator.series.options().color !== o.color)
      oscillator.series.applyOptions({ color: o.color })
    const v = studies.volume
    if (volume && !v) {
      // Sus medias antes que sus barras: el panel se va con la última serie.
      for (const line of volumeLines.values()) base.removeSeries(line.series)
      volumeLines = new Map()
      base.removeSeries(volume.series)
      volume = null
    }
    lines = reshapeLines(lines, studies.lines, (l) =>
      addLine(l.color, l.width, format, 0, false, l.steps),
    )
    if (v) {
      const histogram = volume?.series ?? addVolume(v.format)
      volume ??= { series: histogram, data: [] }
      volumeLines = reshapeLines(volumeLines, v.lines, (l) =>
        addLine(l.color, l.width, v.format, histogram.getPane().paneIndex(), true),
      )
    }
    // Lo nuevo se añade encima de todo: el orden se pone entero, para que no dependa de qué se
    // apagó y se encendió. En el precio, las líneas, en el suyo, y delante las velas, y con ellas
    // los triángulos de los fills, que se pintan con su serie. En el volumen, las barras detrás y
    // sus medias delante.
    const order = (series: (ISeriesApi<'Line' | 'Histogram' | 'Candlestick'> | undefined)[]) => {
      for (const [i, s] of series.filter((s) => s !== undefined).entries()) s.setSeriesOrder(i)
    }
    order([...[...lines.values()].map((l) => l.series), candles])
    order([volume?.series, ...[...volumeLines.values()].map((l) => l.series)])
    if (o && oscillatorKey && !oscillator)
      oscillator = { series: addOscillator(o), data: [], key: oscillatorKey }
    if (e && !equity) {
      const series = addLine(e.color, e.width, e.format, chart.panes().length, true)
      series.applyOptions({ lastValueVisible: true, title: e.title })
      equity = { series: lowerPane(series, heights.equity), data: [] }
    }
  }
  /** La enseña o la oculta, sin tocar sus datos ni su panel. */
  const show = (series: ISeriesApi<'Line'> | ISeriesApi<'Histogram'>, visible: boolean) => {
    if (series.options().visible !== visible) series.applyOptions({ visible })
  }
  /** Lo que tiene la librería de unas líneas, para studyData. */
  const linesData = (drawn: Lines) =>
    [...drawn.values()].map(({ series: s }) => ({
      color: s.options().color,
      width: s.options().lineWidth,
      values: perBar(s, (p) => p.value),
      order: s.seriesOrder(),
      visible: s.options().visible,
    }))
  return {
    /** Pinta `studies` con las velas `next` (las mismas, en el mismo orden). */
    setData: (next: Candle[], studies: PriceStudies) => {
      reshape(studies)
      const newBars = next !== bars
      bars = next
      if (newBars) times = bars.map((c) => toTime(c.time))
      const update = <T extends 'Line' | 'Histogram', D extends unknown[]>(
        drawn: Drawn<T, D> | null | undefined,
        data: D,
        put: (series: ISeriesApi<T>) => void,
      ) => {
        if (!drawn || (!newBars && sameItems(drawn.data, data))) return
        put(drawn.series)
        drawn.data = data
      }
      const updateLines = (drawn: Lines, wanted: StudyLine[]) =>
        [...drawn.values()].forEach((line, i) => {
          const { values, visible, steps, breaks } = wanted[i]
          update(line, values, (s) => setGapped(s, values, steps, breaks))
          show(line.series, visible)
        })
      updateLines(lines, studies.lines)
      const v = studies.volume
      if (v && volume) {
        update(volume, v.colors, (s) =>
          s.setData(bars.map((c, i) => ({ time: times[i], value: c.volume, color: v.colors[i] }))),
        )
        show(volume.series, v.visible)
        updateLines(volumeLines, v.lines)
      }
      const o = studies.oscillator
      if (o && oscillator) {
        update(oscillator, o.values, (s) => setGapped(s, o.values))
        // Sus rayas se van con ella: la librería no pinta las de una serie oculta.
        show(oscillator.series, o.visible)
      }
      const e = studies.equity
      if (e && equity) update(equity, e.values, (s) => setGapped(s, e.values))
      filled = studies.fills
      fills.setFills(filled)
    },
    /** Pone a los paneles del volumen, del oscilador y de la equity las alturas `next` (sin una, la
     *  de fábrica), ahora a los que están y al ponerlos a los que no. */
    setPaneHeights: (next: StudyPaneHeights) => {
      heights = {
        ...(next.volume !== undefined && { volume: next.volume }),
        ...(next.oscillator !== undefined && { oscillator: next.oscillator }),
        ...(next.equity !== undefined && { equity: next.equity }),
      }
      if (volume) base.paneHeight(volume.series, heights.volume ?? LOWER_PANE_HEIGHT)
      if (oscillator) base.paneHeight(oscillator.series, heights.oscillator ?? LOWER_PANE_HEIGHT)
      if (equity) base.paneHeight(equity.series, heights.equity ?? LOWER_PANE_HEIGHT)
    },
    /** Apunta lo que hizo la persona con las alturas (timeChart, onPaneResize): de los paneles
     *  `moved` que son suyos, la que miden ahora, en píxeles enteros; los demás se quedan con la que
     *  tenían. Sin `moved` (el doble clic, que ya les devolvió la de fábrica), ninguna. */
    paneResized: (moved: number[] | null) => {
      if (moved === null) {
        heights = {}
        return
      }
      const measured = (series: ISeriesApi<'Line'> | ISeriesApi<'Histogram'> | undefined) => {
        const pane = series?.getPane()
        return pane && moved.includes(pane.paneIndex()) ? Math.round(pane.getHeight()) : undefined
      }
      const next = { ...heights }
      const [v, o, e] = [
        measured(volume?.series),
        measured(oscillator?.series),
        measured(equity?.series),
      ]
      if (v !== undefined) next.volume = v
      if (o !== undefined) next.oscillator = o
      if (e !== undefined) next.equity = e
      heights = next
    },
    /** Las alturas que se dieron a sus paneles, estén o no; sin una, la de fábrica. */
    keptPaneHeights: (): StudyPaneHeights => ({ ...heights }),
    /** La altura en píxeles del panel del volumen, la del oscilador y la de la equity; null, sin
     *  él. */
    paneHeights: () => ({
      volume: volume?.series.getPane().getHeight() ?? null,
      oscillator: oscillator?.series.getPane().getHeight() ?? null,
      equity: equity?.series.getPane().getHeight() ?? null,
    }),
    /** El panel del volumen y el del oscilador, por su número; null, sin él. */
    panes: () => ({
      volume: volume?.series.getPane().paneIndex() ?? null,
      oscillator: oscillator?.series.getPane().paneIndex() ?? null,
    }),
    data: () => ({
      lines: linesData(lines),
      fills: filled.map((f) => f.color),
      volume: volume && {
        values: perBar(volume.series, (p) => p.value),
        colors: perBar(volume.series, (p) => p.color ?? null),
        mode: volume.series.priceScale().options().mode,
        order: volume.series.seriesOrder(),
        pane: volume.series.getPane().paneIndex(),
        visible: volume.series.options().visible,
        lines: linesData(volumeLines),
      },
      oscillator: oscillator && {
        color: oscillator.series.options().color,
        values: perBar(oscillator.series, (p) => p.value),
        levels: levels.map((l) => l.options().price),
        pane: oscillator.series.getPane().paneIndex(),
        mode: oscillator.series.priceScale().options().mode,
        visible: oscillator.series.options().visible,
      },
      panes: chart.panes().length,
    }),
  }
}

/** La clave de cada línea: su color, su grosor, si va en escalera y cuántas iguales van antes
 *  (las tres de las bandas). Con ella, una línea que sigue en su sitio conserva su serie. */
function lineKeys(lines: PriceStudies['lines']): string[] {
  const seen = new Map<string, number>()
  return lines.map(({ color, width, steps }) => {
    const same = `${color}|${width}|${steps ? 'steps' : 'line'}`
    seen.set(same, (seen.get(same) ?? -1) + 1)
    return `${same}|${seen.get(same)}`
  })
}

/** Si `a` y `b` tienen lo mismo en el mismo orden. */
function sameItems(a: unknown[], b: unknown[]): boolean {
  return a.length === b.length && a.every((x, i) => x === b[i])
}

/** Los rellenos entre dos líneas: un "primitive" de la serie de las velas (con su escala, también
 *  en log), detrás de ellas. Cada relleno va por tramos de velas con las dos líneas; con muchas
 *  velas por píxel, toma una de cada píxel (un relleno tenue no necesita más). */
function bandFills(chart: IChartApi, series: ISeriesApi<'Candlestick'>) {
  let fills: PriceStudies['fills'] = []
  /** Cada tramo, con sus puntos de arriba y de abajo, en píxeles CSS. */
  let shapes: { color: string; upper: [number, number][]; lower: [number, number][] }[] = []
  let redraw: (() => void) | null = null
  const renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useBitmapCoordinateSpace(({ context, horizontalPixelRatio, verticalPixelRatio }) => {
        for (const { color, upper, lower } of shapes) {
          context.beginPath()
          for (const [k, [x, y]] of [...upper, ...lower.toReversed()].entries()) {
            const at: [number, number] = [x * horizontalPixelRatio, y * verticalPixelRatio]
            if (k === 0) context.moveTo(...at)
            else context.lineTo(...at)
          }
          context.closePath()
          context.fillStyle = color
          context.fill()
        }
      }),
  }
  const primitive: ISeriesPrimitive<Time> & { setFills(next: PriceStudies['fills']): void } = {
    attached: ({ requestUpdate }) => {
      redraw = requestUpdate
    },
    detached: () => {
      redraw = null
    },
    updateAllViews: () => {
      shapes = []
      const scale = chart.timeScale()
      const range = scale.getVisibleLogicalRange()
      const width = scale.width()
      if (!range || width <= 0) return
      const step = Math.max(1, Math.floor((range.to - range.from) / width))
      for (const { color, upper, lower } of fills) {
        // Una vela más a cada lado, para que el relleno llegue al borde; la última, siempre.
        const first = Math.max(0, Math.floor(range.from) - 1)
        const last = Math.min(upper.length - 1, Math.ceil(range.to) + 1)
        const indices: number[] = []
        for (let i = first; i < last; i += step) indices.push(i)
        if (first <= last) indices.push(last)
        let run: (typeof shapes)[number] | null = null
        for (const i of indices) {
          const x = scale.logicalToCoordinate(i as Logical)
          const [top, bottom] = [upper[i], lower[i]]
          const hi = top === null ? null : series.priceToCoordinate(top)
          const lo = bottom === null ? null : series.priceToCoordinate(bottom)
          if (x === null || hi === null || lo === null) {
            run = null
            continue
          }
          if (!run) {
            run = { color, upper: [], lower: [] }
            shapes.push(run)
          }
          run.upper.push([x, hi])
          run.lower.push([x, lo])
        }
      }
    },
    paneViews: () => [{ renderer: () => renderer, zOrder: () => 'bottom' }],
    setFills: (next) => {
      fills = next
      redraw?.()
    },
  }
  return primitive
}
