// Lo que enseña el panel de un run: sus velas, con sus indicadores, su curva y sus fills en un
// marco, cada cosa localizable por la apertura de su vela (segundos UTC). Datos y nada más, sin
// DOM.

import type { ChartData, ChartEvent } from './api'
import type { BarRange, Candle, Marker } from './charts'
import { NO_QUOTE, type NumberSpec } from './format'
import { markKinds } from './marks'
import {
  marksStudy,
  RUN_LINE_COLUMNS,
  type RunLines,
  STUDY_IDS,
  type StudiesConfig,
  type Study,
  type StudyId,
  studiesOf,
  tpoStudies,
  volumeProfileStudies,
  type Warmup,
} from './studies'
import { COLORS } from './theme'
import { type Timeframe, tfSeconds } from './timeframes'
import type { TpoShown } from './tpo'
import type { VolumeShown } from './vprofile'

export const PRICE: NumberSpec = { unit: '', scale: 1, decimals: 2 }
export const VOLUME: NumberSpec = { unit: '', scale: 1, decimals: 2 }
/** Los días de una vela de 1w entera. */
export const WEEK_DAYS = 7

/** Una columna de la curva de equity que se pinta. */
export interface CurveColumn {
  column: string
  title: string
  format: NumberSpec
  /** 0 = panel principal del gráfico; 1, 2… = paneles debajo. */
  pane: number
  color: string
  /** El fondo de su etiqueta del eje de precios (el título y el último valor), si no es `color`:
   *  la librería escribe encima en blanco o en negro, según lo claro que sea. */
  labelColor?: string
  /** Lo peor de cada vela, o de la barra del run que la contiene si es más fina (chart.py), en vez
   *  del valor a su cierre; sin fusionar. */
  worst?: boolean
  /** Una referencia, no un dato del run: discontinua, fina y sin mover la escala (`Line`). */
  reference?: boolean
}

/** La curva de la referencia de hold (backtest/hold_ref.py): no está en equity.parquet, la
 *  calcula la API, y solo si la ficha trae su Hold return (`curveColumnsOf`). */
export const HOLD_COLUMN = 'hold_equity'

const LIQ_DISTANCE = { format: { unit: '%', scale: 100, decimals: 1 }, pane: 1, color: COLORS.down }

/** Columnas de la curva de equity que se pintan, si el run las tiene (no todos las traen). La
 *  distancia a la liquidación va al peor precio de cada vela; los runs antiguos solo la traen al
 *  cierre, y entonces se pinta esa (`curveOf`). */
export const CURVE: CurveColumn[] = [
  {
    column: 'equity',
    title: 'equity',
    format: { unit: 'USDC', scale: 1, decimals: 2 },
    pane: 0,
    color: COLORS.accentLight,
    // Sobre el azul claro, la librería escribe en blanco y apenas se lee (2,7:1): la etiqueta va
    // en el azul de los rellenos, con su blanco, como las demás.
    labelColor: COLORS.equityLabel,
  },
  {
    column: 'liq_distance_worst',
    title: 'liq. distance (worst price)',
    worst: true,
    ...LIQ_DISTANCE,
  },
  { column: 'liq_distance', title: 'liq. distance (at close)', ...LIQ_DISTANCE },
  // La última, para que no cambie el orden de las que ya había (la leyenda y Alt+C).
  {
    column: HOLD_COLUMN,
    title: 'hold (kept at 1x)',
    format: { unit: 'USDC', scale: 1, decimals: 2 },
    pane: 0,
    color: COLORS.muted,
    reference: true,
  },
]

/** Las columnas de la curva de un run: las de su equity.parquet y, si su ficha trae la referencia
 *  de hold (un número en `hold_return`), la del hold. */
export function curveColumnsOf(equityColumns: string[], holdReturn: unknown): string[] {
  return typeof holdReturn === 'number' ? [...equityColumns, HOLD_COLUMN] : equityColumns
}

/** Las columnas de CURVE que se pintan para un run cuya curva tiene `columns`: la distancia a la
 *  liquidación al cierre, solo si no trae la del peor precio. */
export function curveOf(columns: string[]): CurveColumn[] {
  const worst = columns.includes('liq_distance_worst')
  return CURVE.filter((c) => columns.includes(c.column) && !(worst && c.column === 'liq_distance'))
}

/** Un fill del run. */
export interface Fill {
  /** La vela que lo contiene: su apertura, en segundos UTC. */
  time: number
  /** Instante del fill, en milisegundos UTC. */
  ts: number
  /** 'BUY' o 'SELL', como lo guarda el run. */
  side: string
  quantity: number
  price: number
  /** Su posición en fills.parquet (la de `entry_fill` y `exit_fill` de /grid). */
  fill: number
}

/** Un fill de una fila del panel de trades: por su posición en fills.parquet (`fill`, en un grid) o
 *  por su instante en ms UTC (`ts`, en Position history: el `opened` o el `closed_at` de la
 *  posición, que es el `ts_event` de su fill). */
export type FillRef = { fill: number } | { ts: number }

/** Lo que se ve: el run, el marco y sus datos. */
export interface Shown {
  runId: string
  /** El instrumento del run, el que mandó /chart con estas velas (`instrument`), y la moneda en
   *  que van sus precios (`quote_currency`). */
  instrument: string
  quote: string
  tf: Timeframe
  curve: CurveColumn[]
  candles: Candle[]
  /** Los cierres y los volúmenes de las velas de antes del run, con que se calientan los
   *  indicadores. */
  warmup: Warmup
  /** Qué indicadores llevan los gráficos de precio, y sus valores en esas velas. */
  studyConfig: StudiesConfig
  studies: Study[]
  /** Posición de cada vela, por su apertura. */
  position: Map<number, number>
  /** Cada columna de la curva, con su valor al cierre de cada vela (null: hueco). */
  series: ChartData['series']
  /** Los fills de cada vela, por su apertura. */
  fills: Map<number, Fill[]>
  /** La vela de cada fill (su apertura, la `time` que manda /chart), por su posición en
   *  fills.parquet y por su instante: el salto desde el panel de trades. */
  fillCandles: { byFill: Map<number, number>; byTs: Map<number, number> }
  /** Cuántas velas faltan justo antes de cada vela que sigue a un hueco, por su apertura. */
  gaps: Map<number, number>
  /** En 1w, los días que tiene cada semana a la que le falta alguno, por su apertura. */
  shortWeeks: Map<number, number>
  /** Las velas que se marcan como reconstruidas (`reconstructedCandles`), por su apertura. */
  reconstructed: Set<number>
  /** El TPO, si está puesto y ya llegó de la API (lo pide pricepanel.ts aparte). */
  tpo: TpoShown | null
  /** El perfil de volumen, igual. */
  vprofile: VolumeShown | null
  /** Las líneas del run sobre el precio, de las columnas de la curva que se pidieron
   *  (`runLineColumnsOf`). */
  runLines: RunLines
  /** Las marcas del run en las velas de este marco (marks.ts), en orden de tiempo. */
  events: ChartEvent[]
  /** Las marcas de cada vela, por su apertura. */
  eventsAt: Map<number, ChartEvent[]>
}

/** Las columnas de la curva que se piden para las líneas del run (RunLines), de las que tiene su
 *  equity.parquet (`equityColumns`): con alguna de ellas, también la posición. */
export function runLineColumnsOf(equityColumns: string[]): string[] {
  const lines = [RUN_LINE_COLUMNS.avgPx, RUN_LINE_COLUMNS.liqPrice]
  const wanted = lines.filter((c) => equityColumns.includes(c))
  const position = RUN_LINE_COLUMNS.position
  return wanted.length && equityColumns.includes(position) ? [...wanted, position] : wanted
}

/** Las líneas del run de lo que mandó /chart (`series`): null las que no trae. */
export function runLinesOf(series: ChartData['series']): RunLines {
  const column = (name: string) => series[name] ?? null
  return {
    avgPx: column(RUN_LINE_COLUMNS.avgPx),
    liqPrice: column(RUN_LINE_COLUMNS.liqPrice),
    position: column(RUN_LINE_COLUMNS.position),
  }
}

/** Lo que se ve de `data`, con las velas y los fills listos para buscarlos por su vela, y los
 *  indicadores de `studyConfig`, de un run que ejecuta en `executionBar`. */
export function shownFrom(
  runId: string,
  tf: Timeframe,
  curve: CurveColumn[],
  data: ChartData,
  studyConfig: StudiesConfig,
  executionBar?: string,
): Shown {
  const c = data.candles
  const candles: Candle[] = c.time.map((time, i) => ({
    time,
    open: c.open[i],
    high: c.high[i],
    low: c.low[i],
    close: c.close[i],
    volume: c.volume[i],
  }))
  const f = data.fills
  const fills = new Map<number, Fill[]>()
  f.time.forEach((time, i) => {
    const fill = {
      time,
      ts: f.ts_event[i] as number,
      side: f.order_side[i] as string,
      quantity: f.quantity[i] as number,
      price: f.price[i] as number,
      fill: f.fill[i],
    }
    fills.set(time, [...(fills.get(time) ?? []), fill])
  })
  // Del fill a su vela, tal como la manda /chart (`time`): la regla de la vela vive solo en el
  // servidor (chart.bar_open), así que aquí no se recalcula con su instante.
  const byFill = new Map(f.fill.map((n, i) => [n, f.time[i]]))
  const byTs = new Map((f.ts_event as number[]).map((ts, i) => [ts, f.time[i]]))
  const shown = {
    runId,
    instrument: data.instrument,
    quote: data.quote_currency ?? NO_QUOTE,
    tf,
    curve,
    candles,
    warmup: { close: data.warmup.close, volume: data.warmup.volume },
    position: new Map(c.time.map((time, i) => [time, i])),
    series: data.series,
    fills,
    fillCandles: { byFill, byTs },
    gaps: new Map(data.gaps.time.map((time, i) => [time, data.gaps.missing[i]])),
    shortWeeks: new Map(
      (c.days ?? []).flatMap((days, i) => (days < WEEK_DAYS ? [[c.time[i], days]] : [])),
    ),
    reconstructed: reconstructedCandles(tf, c.time, data.reconstructed, executionBar),
    tpo: null,
    vprofile: null,
    runLines: runLinesOf(data.series),
    events: data.events ?? [],
    eventsAt: byCandle(data.events ?? []),
  }
  return withStudies(shown, studyConfig)
}

/** Las marcas `events`, por la apertura de su vela. */
function byCandle(events: ChartEvent[]): Map<number, ChartEvent[]> {
  const at = new Map<number, ChartEvent[]>()
  for (const e of events) at.set(e.time, [...(at.get(e.time) ?? []), e])
  return at
}

/** El aviso de la barra cuando /chart no manda los volúmenes del calentamiento. */
export const NO_WARMUP_VOLUMES =
  'Volume EMAs not warmed up: the panel server is older than this page, restart it'

/** `data` con los volúmenes del calentamiento aunque no los traiga: un servidor de antes de la
 *  ronda 2c que sigue en marcha sirviendo esta página. Sin ellos, vacíos y con un aviso: las EMA
 *  del volumen salen frías (sin valor en sus primeras velas) en vez de romper el gráfico. */
export function withWarmupVolumes(data: ChartData): ChartData {
  if (Array.isArray(data.warmup.volume)) return data
  return {
    ...data,
    warmup: { ...data.warmup, volume: [] },
    warnings: [...data.warnings, NO_WARMUP_VOLUMES],
  }
}

/** `shown` con los indicadores de `studyConfig`, calculados sobre sus mismas velas (calentados con
 *  las de antes), y su TPO y su perfil de volumen si los tiene. */
export function withStudies(
  shown: Omit<Shown, 'studyConfig' | 'studies'>,
  studyConfig: StudiesConfig,
): Shown {
  const studies = studiesOf(
    shown.candles,
    studyConfig,
    shown.warmup,
    shown.tpo,
    shown.vprofile,
    shown.runLines,
  )
  return {
    ...shown,
    studyConfig,
    studies: [...studies, ...marksStudy(markKinds(shown.events), studyConfig)],
  }
}

/** `shown` con el TPO `tpo` (lo que mandó la API, o null), y sus filas de la leyenda rehechas sin
 *  recalcular los demás indicadores. */
export function withTpo(shown: Shown, tpo: TpoShown | null): Shown {
  const config = shown.studyConfig
  const own = config.tpo && tpo ? tpoStudies(shown.candles, tpo, config.hidden.includes('tpo')) : []
  return { ...shown, tpo, studies: replacing(shown.studies, 'tpo', own) }
}

/** `shown` con el perfil de volumen `vprofile` (lo que mandó la API, o null), como withTpo. */
export function withVolumeProfile(shown: Shown, vprofile: VolumeShown | null): Shown {
  const config = shown.studyConfig
  const hidden = config.hidden.includes('vprofile')
  const own =
    config.vprofile && vprofile ? volumeProfileStudies(shown.candles, vprofile, hidden) : []
  return { ...shown, vprofile, studies: replacing(shown.studies, 'vprofile', own) }
}

/** `studies` con las filas de `id` cambiadas por `own`, en su sitio de STUDY_IDS (cada indicador,
 *  con los suyos en su orden): rehacer uno no lo manda al final. */
const replacing = (studies: Study[], id: StudyId, own: Study[]) => {
  const all = [...studies.filter((s) => s.id !== id), ...own]
  return STUDY_IDS.flatMap((k) => all.filter((s) => s.id === k))
}

/** Si las marcas del run de `view` se ven (su 👁, Mk-ojo-a). */
export const marksSeen = (view: Shown | null): boolean =>
  !!view?.studyConfig.marks && !view.studyConfig.hidden.includes('marks')

/** Si el perfil `id` de `view` (el TPO o el de volumen) está puesto y no oculto (👁). */
export const studySeen = (view: Shown | null, id: 'tpo' | 'vprofile'): view is Shown =>
  !!view?.studyConfig[id] && !view.studyConfig.hidden.includes(id)

/** Lo que dicen la leyenda y Alt+C de una vela reconstruida de 1m. */
export const RECONSTRUCTED = 'reconstructed (CryptoHFTData, checked vs 5m)'
/** Lo que dicen de una vela de 5m o mayor, oficial, en cuyo tramo el run ejecutó sobre minutos
 *  reconstruidos. */
export const RECONSTRUCTED_RUN = 'run executed on reconstructed 1m (CryptoHFTData, checked vs 5m)'

/** Lo que dicen la leyenda y Alt+C de una vela marcada como reconstruida en el marco `tf`. */
export const reconstructedNote = (tf: Timeframe): string =>
  tf === '1m' ? RECONSTRUCTED : RECONSTRUCTED_RUN

/** De las velas que abren en `times` (en orden), las que se marcan como reconstruidas en el marco
 *  `tf`, con los minutos reconstruidos `minutes` de /chart, de un run que ejecuta en
 *  `executionBar` (su `config.data.execution_bar`, o su `bar` en las configs antiguas, que no la
 *  traen).
 *
 *  El único sitio que decide en qué marcos se marcan. En 1m, cada vela es un minuto. Las de 5m y
 *  mayores salen de su propia serie del catálogo, la oficial de la API: se marcan las que contienen
 *  algún minuto reconstruido solo si el run ejecuta en 1m, porque entonces su equity y sus fills
 *  en ese tramo salen de esos minutos. */
export function reconstructedCandles(
  tf: Timeframe,
  times: number[],
  minutes: ChartData['reconstructed'],
  executionBar?: string,
): Set<number> {
  const marked = new Set<number>()
  if (tf !== '1m' && executionBar !== '1m') return marked
  // Desde la apertura de una vela, la de su último minuto.
  const last = tfSeconds(tf) - 60
  let k = 0
  for (const time of times) {
    while (k < minutes.end.length && minutes.end[k] < time) k++
    if (k === minutes.end.length) break
    if (minutes.start[k] <= time + last) marked.add(time)
  }
  return marked
}

/** Los tramos seguidos de velas de `marked` en las que abren en `times` (en orden), en posiciones
 *  de vela de borde a borde, para sombrearlos. Un hueco de datos (`gaps`, por la primera vela tras
 *  él) los parte, aunque en el gráfico no ocupe ancho: cada tramo es de velas seguidas. */
export function markedRanges(
  times: number[],
  marked: Set<number>,
  gaps: Map<number, number>,
): BarRange[] {
  const ranges: BarRange[] = []
  let open: BarRange | null = null
  for (const [i, time] of times.entries()) {
    if (!marked.has(time)) open = null
    else if (open && !gaps.has(time)) open.to = i + 0.5
    else {
      open = { from: i - 0.5, to: i + 0.5 }
      ranges.push(open)
    }
  }
  return ranges
}

/** Los tramos de velas reconstruidas de `view`, para TimeChart.setReconstructed. */
export const reconstructedRanges = (view: Shown): BarRange[] =>
  markedRanges(
    view.candles.map((c) => c.time),
    view.reconstructed,
    view.gaps,
  )

/** La vela del fill `ref` en `shown` (su apertura), tal como la mandó /chart; null si /chart no lo
 *  trae (cae fuera de las velas del catálogo en ese marco). */
export function candleOfFill(shown: Shown, ref: FillRef): number | null {
  const { byFill, byTs } = shown.fillCandles
  return ('fill' in ref ? byFill.get(ref.fill) : byTs.get(ref.ts)) ?? null
}

/** El lado de un fill como lo pintan los triángulos y la leyenda (y su clase CSS). */
export const sideOf = (side: string): Marker['side'] => (side === 'BUY' ? 'buy' : 'sell')
