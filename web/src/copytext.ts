// Lo que copia el ⧉ de cada panel,
// sin DOM: unas líneas "Clave: valor" con lo que es de
// la vista (el run, el panel, el marco, el tramo, el filtro, el orden, los indicadores puestos…) y
// después cada tabla, con su cabecera, separada por tabuladores (TSV; Hd-24a = a). Los números van
// sin formato, los mismos que da la API (punto decimal, sin separador de miles ni %: una fracción es
// una fracción), con su unidad en la cabecera; los instantes, en sus segundos o milisegundos de la
// API y, al lado, en ISO 8601 UTC. Un valor que falta, vacío.
//
// El formato, entero: las líneas de contexto; luego, por cada tabla, una línea en blanco, "Table:
// <nombre>", la cabecera y sus filas. Se pega en una hoja de cálculo tal cual y un programa lo lee
// partiendo por líneas en blanco. Un texto con un tabulador o un salto de línea los cambia por un
// espacio: nunca rompe una fila.
//
// El gráfico copia lo que está a la vista: las velas del tramo, con
// un tope (COPY_CANDLES; si se pasa, las últimas, y lo dice), cada indicador a la vista con sus
// parámetros, los fills y las marcas en su vela y, si se ven, el TPO y el perfil de volumen en su
// bloque.

import type {
  CatalogData,
  ChartEvent,
  MetricInfo,
  Note,
  ProvenanceWarning,
  RunDetail,
  RunWarning,
  TrialFamily,
  TrialRow,
  TrialsData,
} from './api'
import type { TpoPocLine } from './charts'
import { inView } from './drawing/model'
import { isoUtc, NO_QUOTE } from './format'
import type { LegendAlert } from './legendnotes'
import { liquidationLine, markText, type ReasonLabel, stopTimes } from './marks'
import { barsOf, statusText, strategiesOf } from './papers'
import { type CurveColumn, marksSeen, type Shown, studySeen } from './shown'
import { copiedColumns, type StudiesConfig } from './studies'
import type { Timeframe } from './timeframes'
import { profileAt, profileLevels } from './tpo'
import {
  columnsOf,
  type Filters,
  filteredLine,
  isFiltered,
  noticesOf,
  rowCount,
  type TotalLine,
  type TradesSource,
  tableOf,
  totalsOf,
  VIEW_LABELS,
  type ViewId,
  viewsOf,
} from './tradesmodel'

/** Lo más que copia un gráfico o la equity: las últimas del tramo si hay más (Hd-24b). Unas
 *  5000 velas son unos 600 KB de texto con todos los indicadores. */
export const COPY_CANDLES = 5000

/** Un valor de una celda o de una línea "Clave: valor". */
export type Cell = string | number | boolean | null | undefined

/** Una tabla: su nombre (la línea "Table:"), su cabecera y sus filas. */
export interface Table {
  name: string
  header: string[]
  rows: Cell[][]
}

/** Lo que se copia de un panel: el texto, cuántas filas tiene su tabla principal (lo que dice
 *  "Copied N rows") y, si se recortó, por qué (lo añade la barra). */
export interface Copied {
  text: string
  rows: number
  note?: string
}

/** Un valor como va en el texto: el número tal cual (el mismo double que da la API; `String` lo
 *  escribe con los dígitos justos para leerlo igual), vacío lo que falta, y un texto sin
 *  tabuladores ni saltos de línea. */
export function cell(value: Cell): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : ''
  if (typeof value === 'boolean') return value ? 'true' : 'false'
  return value.replace(/[\t\r\n]+/g, ' ')
}

/** El texto entero: las líneas de `context` ("Clave: valor"; una sin valor no sale) y cada tabla
 *  de `tables`, tras una línea en blanco, con su "Table:", su cabecera y sus filas. */
export function tsv(context: [string, Cell][], tables: Table[]): string {
  const lines = context
    .filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]) => `${cell(key)}: ${cell(value)}`)
  for (const t of tables) {
    lines.push('', `Table: ${cell(t.name)}`, t.header.map(cell).join('\t'))
    for (const row of t.rows) lines.push(row.map(cell).join('\t'))
  }
  return `${lines.join('\n')}\n`
}

/** Un instante en segundos UTC, en ISO 8601. */
const isoSeconds = (s: number | null | undefined) =>
  typeof s === 'number' ? isoUtc(s * 1000) : null
/** Un instante en milisegundos UTC, en ISO 8601. */
const isoMs = (ms: unknown) => (typeof ms === 'number' ? isoUtc(ms) : null)
/** "1 row", "3 rows". */
const rowsWord = (n: number) => `${n} row${n === 1 ? '' : 's'}`

/** Lo que pide `studies=` de /chart para los indicadores a la vista de `config` (los ocultos con 👁
 *  no): "ema:20,ema:50,bb:20:2,volume_ema:5,volume_ema:10,percent_b:20:2", en el orden de
 *  studiesOf, sin repetir uno; vacío sin ninguno. Así un agente pide a la API los mismos números
 *  que copió. */
export function studiesParam(config: StudiesConfig): string {
  const seen = (id: 'ema' | 'bollinger' | 'volume' | 'percentB') => !config.hidden.includes(id)
  const parts: string[] = []
  if (seen('ema')) for (const e of config.emas) parts.push(`ema:${e.length}`)
  const bb = config.bollinger
  if (bb && seen('bollinger')) parts.push(`bb:${bb.length}:${bb.mult}`)
  if (config.volume && seen('volume'))
    for (const e of config.volume.emas) parts.push(`volume_ema:${e.length}`)
  const pb = config.percentB
  if (pb && seen('percentB')) parts.push(`percent_b:${pb.length}:${pb.mult}`)
  // Dos medias de las mismas velas son una sola línea, en la API y en las columnas.
  return [...new Set(parts)].join(',')
}

/** Las posiciones de las velas de `view` que caen en `visible` (primer y último instante a la
 *  vista; null: todas), y cuántas son antes del tope `cap`: si pasan, las últimas `cap`. */
export function visibleCandles(
  view: Shown,
  visible: [number, number] | null,
  cap = COPY_CANDLES,
): { indices: number[]; inView: number } {
  const all = view.candles.flatMap((c, i) =>
    !visible || (c.time >= visible[0] && c.time <= visible[1]) ? [i] : [],
  )
  return { indices: all.slice(-cap), inView: all.length }
}

/** Las líneas de contexto del tramo: de qué vela a qué vela (su apertura) y cuántas son, o que se
 *  recortó a las últimas. */
function spanLines(view: Shown, indices: number[], inView: number): [string, Cell][] {
  const first = view.candles[indices[0]]?.time
  const last = view.candles[indices.at(-1) ?? -1]?.time
  const capped = inView > indices.length
  return [
    [
      'View',
      first === undefined
        ? 'no candles'
        : `${isoSeconds(first)} to ${isoSeconds(last)} (candle open, UTC)`,
    ],
    [
      'Candles',
      capped
        ? `last ${indices.length} of ${inView} in view (capped at ${indices.length})`
        : `${indices.length} in view of ${view.candles.length}`,
    ],
  ]
}

/** Lo que añade "Copied N rows" si las velas a la vista pasaban del tope; nada si no. */
const capNote = (indices: number[], inView: number) =>
  inView > indices.length ? `last ${indices.length} of ${inView} candles in view` : undefined

/** La escala de precios de un gráfico, como sus botones LOG y AUTO: "log, auto". */
const scaleText = ({ log, auto }: { log: boolean; auto: boolean }) =>
  `${log ? 'log' : 'linear'}, ${auto ? 'auto' : 'manual'}`

/** Lo que es de la vista de un gráfico de precio y no está en sus velas. El run y su instrumento,
 *  sí: son los de las velas (Shown), también mientras carga otro run. */
export interface ChartViewState {
  /** "Chart 1", como lo nombra la barra, y su id de panel. */
  name: string
  id: string
  /** El marco elegido, si enseña otro porque el suyo no cabe en el run. */
  wanted: Timeframe | null
  /** Primer y último instante a la vista; null, el run entero. */
  visible: [number, number] | null
  /** La disposición de Multi Chart de ahora (su id), o null si ninguna. */
  layout: string | null
  /** La sección Chart (MC-0): cuántos gráficos hay, cuál es el activo (su puesto y su id), una
   *  línea por gráfico ("1 price 4h log linked cross") y si está en Focus. Opcional: sin ella, solo
   *  `Multi Chart`. */
  section?: { count: number; slot: number; active: string; charts: string[]; focus: boolean }
  /** Si lleva la franja de la equity (MC-1 = c): va su tabla, con las columnas de `series=`. */
  equity?: boolean
  /** LOG y AUTO de su escala de precios. */
  log: boolean
  auto: boolean
  /** Si su leyenda está recogida, si es lo automático o lo eligió la persona, y el aviso más grave de
   *  la vela que dice (la de debajo de la cruz o la última), con su apertura. */
  legend: {
    collapsed: boolean
    automatic: boolean
    alert: { kind: LegendAlert; time: number } | null
  }
  /** Los niveles del grid que pinta (`levels` de /chart). */
  levels: number[]
  /** El nombre de un motivo de parada, para el texto de las marcas (runinfo.valueNoteLabel). */
  reasonLabel: ReasonLabel
  /** Los avisos de cobertura de su /chart (`warnings`), los que dice la barra de estado. */
  warnings: readonly string[]
}

/** Cómo nombra la línea `Legend` cada aviso (la señal del pie de la leyenda). */
const ALERT_NAMES: Record<LegendAlert, string> = {
  liquidation: 'liquidation',
  stop: 'grid stop',
  data: 'data note',
}

/** La línea `Legend`: "collapsed (automatic); alert: liquidation in the candle 2024-12-05T22:00:00Z". */
const legendLine = ({ collapsed, automatic, alert }: ChartViewState['legend']) =>
  `${collapsed ? 'collapsed' : 'open'} (${automatic ? 'automatic' : 'chosen'})` +
  (alert ? `; alert: ${ALERT_NAMES[alert.kind]} in the candle ${isoSeconds(alert.time)}` : '')

/** Lo que copia un gráfico de precio (Hd-24b = a): las velas a la vista (hasta COPY_CANDLES, las
 *  últimas) con sus indicadores a la vista, por el nombre con que los copia Alt+C y los da
 *  `studies=` de /chart ("EMA 20", "BB 20 2.0 middle"), cuántos fills y qué marcas hay en cada una;
 *  los fills y las marcas de esas velas, con los campos de /chart; los niveles del grid; el TPO y
 *  el perfil de volumen que se ven, con los perfiles que tocan esas velas (los campos de /tpo y
 *  /volume-profile y, en precio, su POC y su Value Area, la cuenta de profileLevels) y sus POC
 *  prolongados si se pintan; y los avisos de la barra de estado del gráfico, del TPO y del
 *  perfil. */
export function chartText(view: Shown, s: ChartViewState): Copied {
  const { indices, inView } = visibleCandles(view, s.visible)
  const studies = view.studies.filter((st) => !st.hidden && st.copied !== null)
  const columns = copiedColumns(view.studies)
  const marks = marksSeen(view)
  const week = view.tf === '1w'
  const q = view.quote
  const unitOf = (c: (typeof columns)[number]) =>
    c.unit === 'quote' ? ` (${q})` : c.unit === 'base' ? ' (BTC)' : ''
  const header = [
    'time (UTC, open)',
    'time (s)',
    `open (${q})`,
    `high (${q})`,
    `low (${q})`,
    `close (${q})`,
    'volume (BTC)',
    ...columns.map((c) => `${c.name}${unitOf(c)}`),
    'fills',
    ...(marks ? ['marks'] : []),
    'gap before (missing candles)',
    'reconstructed',
    ...(week ? ['days'] : []),
  ]
  const rows = indices.map((i) => {
    const c = view.candles[i]
    return [
      isoSeconds(c.time),
      c.time,
      c.open,
      c.high,
      c.low,
      c.close,
      c.volume,
      ...columns.map((col) => col.at(i)),
      view.fills.get(c.time)?.length ?? 0,
      ...(marks
        ? [(view.eventsAt.get(c.time) ?? []).map((e) => markText(e, s.reasonLabel)).join('; ')]
        : []),
      view.gaps.get(c.time) ?? null,
      view.reconstructed.has(c.time),
      ...(week ? [view.shortWeeks.get(c.time) ?? 7] : []),
    ]
  })
  const times = new Set(indices.map((i) => view.candles[i].time))
  const fills = [...view.fills.entries()]
    .filter(([time]) => times.has(time))
    .flatMap(([, list]) => list)
    .sort((a, b) => a.ts - b.ts || a.fill - b.fill)
  const tables: Table[] = [
    { name: 'Candles', header, rows },
    {
      name: 'Fills',
      header: [
        'time (UTC, candle open)',
        'time (s)',
        'ts_event (UTC)',
        'ts_event (ms)',
        'order_side',
        'quantity (BTC)',
        `price (${q})`,
        'fill',
      ],
      rows: fills.map((f) => [
        isoSeconds(f.time),
        f.time,
        isoMs(f.ts),
        f.ts,
        f.side,
        f.quantity,
        f.price,
        f.fill,
      ]),
    },
  ]
  if (marks)
    tables.push({
      name: 'Marks',
      header: [
        'time (UTC, candle open)',
        'time (s)',
        'kind',
        'ts (UTC)',
        'ts (ms)',
        `price (${q})`,
        'fill',
        'reason',
        'text',
      ],
      rows: view.events
        .filter((e) => times.has(e.time))
        .map((e) => [
          isoSeconds(e.time),
          e.time,
          e.kind,
          isoMs(e.ts),
          e.ts,
          e.price,
          e.fill,
          e.reason ?? null,
          markText(e, s.reasonLabel),
        ]),
    })
  if (s.levels.length)
    tables.push({ name: 'Grid levels', header: [`price (${q})`], rows: s.levels.map((l) => [l]) })
  const span: [number, number] | null = indices.length
    ? [view.candles[indices[0]].time, view.candles[indices.at(-1)!].time]
    : null
  const config = view.studyConfig
  const tpo = studySeen(view, 'tpo') && config.tpo ? view.tpo : null
  const vprofile = studySeen(view, 'vprofile') && config.vprofile ? view.vprofile : null
  if (tpo && config.tpo) {
    tables.push(
      profileTable(`TPO (${tpo.period}, row ${config.tpo.row ?? 'auto'})`, tpo, span, q, {
        header: [
          'open_row',
          'close_row',
          'slots',
          'ib',
          'singles',
          'tail sell',
          'tail buy',
          'marks (slot, low, high)',
        ],
        cells: (p) => [
          p.openRow,
          p.closeRow,
          p.slots,
          json(p.ib),
          json(p.singles),
          json(p.tails.sell),
          json(p.tails.buy),
          json(p.marks),
        ],
      }),
    )
    if (config.tpo.naked) tables.push(pocTable('TPO POCs', tpo.pocs, span, q))
  }
  if (vprofile && config.vprofile) {
    tables.push(
      profileTable(
        `Volume profile (${vprofile.period}, row ${config.vprofile.row ?? 'auto'})`,
        vprofile,
        span,
        q,
        {
          header: ['raised', 'volumes (BTC, from the base row up)'],
          cells: (p) => [vprofile.raised.includes(p.row), json(p.volumes)],
        },
      ),
    )
    if (config.vprofile.pocs) tables.push(pocTable('Volume profile POCs', vprofile.pocs, span, q))
  }
  const tpoParts = config.tpo
    ? [
        ...(config.tpo.naked ? ['naked POCs'] : []),
        ...(config.tpo.ib ? ['IB'] : []),
        ...(config.tpo.singles ? ['single prints'] : []),
        ...(config.tpo.tails ? [`tails (${config.tpo.tailRows} rows or more)`] : []),
      ].join(', ')
    : ''
  const studiesLine = [...new Set(studies.map((st) => st.copied))].join(', ')
  const hidden = view.studies.filter((st) => st.hidden).map((st) => st.copied ?? st.label)
  const param = studiesParam(config)
  const context: [string, Cell][] = [
    ['Panel', `${s.name} (${s.id})`],
    ['Run', view.runId],
    ['Instrument', `${view.instrument} (prices in ${q}, its quote currency)`],
    ['Timeframe', view.tf],
    [
      'Chosen timeframe',
      s.wanted && s.wanted !== view.tf ? `${s.wanted} (too many candles for this run)` : null,
    ],
    ...spanLines(view, indices, inView),
    ['Indicators', studiesLine || 'none'],
    ['Hidden indicators', [...new Set(hidden)].join(', ')],
    ['Price scale', scaleText(s)],
    ['Legend', legendLine(s.legend)],
    ['Multi Chart', s.section ? `${s.layout} (${s.section.count} charts)` : s.layout],
    ['Active chart', s.section ? `${s.section.slot} (${s.section.active})` : null],
    ['Charts', s.section ? s.section.charts.join('; ') : null],
    ['Focus', s.section ? (s.section.focus ? 'on' : 'off') : null],
    ['Equity strip', s.equity ? 'on' : null],
    ['TPO draws', tpo ? tpoParts || 'profiles only' : null],
    ...s.warnings.map((w): [string, Cell] => ['Warning', w]),
    ...(tpo?.warnings ?? []).map((w): [string, Cell] => ['TPO warning', w]),
    ...(vprofile?.warnings ?? []).map((w): [string, Cell] => ['Volume profile warning', w]),
    [
      'API',
      `/api/runs/${view.runId}/chart?tf=${view.tf}${param ? `&studies=${param}` : ''}${s.equity ? '&series=equity' : ''} (the same numbers)`,
    ],
  ]
  // La franja de la equity (MC-1 = c): su curva en estas velas, por su nombre de `series=`.
  const strip = s.equity ? view.curve.find((c) => c.column === 'equity') : undefined
  if (strip)
    tables.push({
      name: 'Equity',
      header: ['time (UTC, open)', 'time (s)', `${strip.column} (${curveUnit(strip)})`],
      rows: indices.map((i) => [
        isoSeconds(view.candles[i].time),
        view.candles[i].time,
        view.series[strip.column]?.[i] ?? null,
      ]),
    })
  return {
    text: tsv(context, tables),
    rows: rows.length,
    note: capNote(indices, inView),
  }
}

/** Un perfil del TPO o de volumen, con lo que manda la API de él. */
interface ProfileRow {
  start: number
  end: number
  row: number
  base: number
  rows: number
  poc: number
  val: number
  vah: number
  joined: number[]
}

/** Un valor como JSON (un tramo de filas, una lista): un texto de una sola línea, sin
 *  tabuladores; null, vacío. */
const json = (value: unknown): Cell => (value === null ? null : JSON.stringify(value))

/** La tabla de los perfiles de `shown` (en orden) que tocan `span` (la primera y la última vela
 *  copiadas, por su apertura): sus campos de la API, los propios del TPO o del perfil de volumen
 *  (`extra`), si está cortado o le faltan tramos y, en precio, su POC y su Value Area
 *  (profileLevels, la cuenta de la leyenda). */
function profileTable<P extends ProfileRow>(
  name: string,
  shown: { profiles: readonly P[]; gaps: readonly ({ cut: boolean; missing: number } | null)[] },
  span: [number, number] | null,
  quote: string,
  extra: { header: string[]; cells: (p: P) => Cell[] },
): Table {
  const { profiles, gaps } = shown
  const from = span ? Math.max(0, profileAt(profiles, span[0])) : 0
  const shows = (p: P, k: number) =>
    span !== null && k >= from && p.end > span[0] && p.start <= span[1]
  const rows = profiles.flatMap((p, k) => {
    if (!shows(p, k)) return []
    const levels = profileLevels(p)
    return [
      [
        isoSeconds(p.start),
        p.start,
        p.end,
        p.row,
        p.base,
        p.rows,
        p.poc,
        p.val,
        p.vah,
        levels.poc,
        levels.low,
        levels.high,
        gaps[k]?.cut ?? false,
        gaps[k]?.missing ?? 0,
        p.joined.join(','),
        ...extra.cells(p),
      ],
    ]
  })
  return {
    name,
    header: [
      'start (UTC)',
      'start (s)',
      'end (s)',
      `row (${quote})`,
      'base',
      'rows',
      'poc',
      'val',
      'vah',
      `POC (${quote})`,
      `VA low (${quote})`,
      `VA high (${quote})`,
      'cut',
      'missing',
      'joined (s)',
      ...extra.header,
    ],
    rows,
  }
}

/** La tabla de los POC prolongados de `pocs` que se ven en `span` (los que empiezan antes de su
 *  última vela y no los pisó una vela antes de la primera): desde el cierre de su perfil hasta la
 *  vela que lo pisa (vacío: desnudo hasta el final), en la banda de su fila. */
function pocTable(
  name: string,
  pocs: readonly TpoPocLine[],
  span: [number, number] | null,
  quote: string,
): Table {
  return {
    name,
    header: ['from (UTC)', 'from (s)', 'to (s)', `price (${quote})`, `row (${quote})`],
    rows: span
      ? pocs
          .filter((l) => l.from <= span[1] && (l.to === null || l.to >= span[0]))
          .map((l) => [isoSeconds(l.from), l.from, l.to, l.price, l.row])
      : [],
  }
}

/** La unidad de un número de la curva tal como lo da la API: la distancia a la liquidación es una
 *  fracción (el panel la enseña ×100, en %). */
const curveUnit = (c: CurveColumn) =>
  c.format.scale === 1 ? c.format.unit : c.format.unit === '%' ? 'fraction' : `÷${c.format.scale}`

/** Lo que copia la equity: la curva a la vista, una fila por vela (hasta COPY_CANDLES, las últimas),
 *  con las columnas que pinta, por su nombre en /chart (`series=`) y su unidad, y lo demás que
 *  pinta en cada vela, como el precio (drawEquity): la raya de la parada del grid (`stop`, si se
 *  ven las marcas), el hueco de datos que la precede y si es reconstruida. */
export function equityText(
  view: Shown,
  visible: [number, number] | null,
  scale: { log: boolean; auto: boolean },
): Copied {
  const { indices, inView } = visibleCandles(view, visible)
  const marks = marksSeen(view)
  const stops = new Set(stopTimes(marks ? view.events : []))
  const header = [
    'time (UTC, open)',
    'time (s)',
    ...view.curve.map((c) => `${c.column} (${curveUnit(c)})`),
    ...(marks ? ['stop'] : []),
    'gap before (missing candles)',
    'reconstructed',
  ]
  const rows = indices.map((i) => {
    const t = view.candles[i].time
    return [
      isoSeconds(t),
      t,
      ...view.curve.map((c) => view.series[c.column]?.[i] ?? null),
      ...(marks ? [stops.has(t)] : []),
      view.gaps.get(t) ?? null,
      view.reconstructed.has(t),
    ]
  })
  const context: [string, Cell][] = [
    ['Panel', 'Equity'],
    ['Run', view.runId],
    ['Timeframe', `${view.tf} (the main chart's)`],
    ...spanLines(view, indices, inView),
    ['Lines', view.curve.map((c) => `${c.column} = ${c.title}`).join('; ')],
    ['Price scale', scaleText(scale)],
    [
      'API',
      `/api/runs/${view.runId}/chart?tf=${view.tf}&series=${view.curve.map((c) => c.column).join(',')} (the same numbers)`,
    ],
  ]
  return {
    text: tsv(context, [{ name: 'Equity', header, rows }]),
    rows: rows.length,
    note: capNote(indices, inView),
  }
}

/** Lo que es de la vista de Trades: la vista, el filtro, el orden y las filas que se ven, en su
 *  orden (posiciones de la tabla). */
export interface TradesViewState {
  runId: string
  /** La moneda de cotización del instrumento del run (`quote_currency`): la de sus precios. */
  quote: string
  source: TradesSource
  view: ViewId
  filters: Filters
  sort: { key: string; dir: 1 | -1 }
  order: number[]
}

/** Las columnas de la API que enseña cada columna de Trades (`columnsOf`), por su clave: cada
 *  una con su campo y su unidad (los precios, en `quote`, la moneda de cotización del instrumento;
 *  las cifras, en USDC, la de la cuenta); los instantes, también en ISO. `duration`, la de
 *  /trades. */
const tradeFields = (
  quote: string,
): Record<string, [field: string, header: string, iso?: boolean][]> => ({
  n: [['#', '#']],
  side: [['side', 'side']],
  level: [['level', 'level']],
  opened: [
    ['opened', 'opened (UTC)', true],
    ['opened', 'opened (ms)'],
  ],
  closed: [
    ['closed_at', 'closed_at (UTC)', true],
    ['closed_at', 'closed_at (ms)'],
  ],
  duration: [['duration', 'duration (ms)']],
  qty: [['quantity', 'quantity (BTC)']],
  entry: [['entry_px', `entry_px (${quote})`]],
  exit: [['exit_px', `exit_px (${quote})`]],
  exitKind: [['exit', 'exit']],
  fees: [['commissions', 'commissions (USDC)']],
  net: [['net_pnl', 'net_pnl (USDC)']],
  funding: [['funding', 'funding (USDC)']],
  liquidated: [['liquidated', 'liquidated']],
  slippage: [['slippage', 'slippage (USDC)']],
  mae: [['mae', 'mae (USDC)']],
  mfe: [['mfe', 'mfe (USDC)']],
})

/** Lo que copia Trades: la tabla entera de la vista, todas las filas que deja el filtro en el orden
 *  en que se ven, con los campos de la API (/trades: la de Position history, con su `net_return`;
 *  la duración, la de su columna: `closed_at` − `opened` en ms); los totales del servidor (`totals` de /trades) y,
 *  con un filtro, su "Filtered net PnL" (`filtered`); los avisos, y la vista, el filtro y el
 *  orden. */
export function tradesText(t: TradesViewState): Copied {
  const table = tableOf(t.source, t.view)
  const count = rowCount(table)
  const columns = table ? columnsOf(t.view, table) : []
  const known = tradeFields(t.quote)
  const fields = columns.flatMap((c) => {
    const own = known[c.key] ?? [[c.key, c.key]]
    // Position history: su Net PnL lleva también su rentabilidad.
    return c.key === 'net' && t.view === 'positions'
      ? [...own, ['net_return', 'net_return (fraction)'] as [string, string]]
      : own
  })
  // La duración, la de su columna (la que ordena), sin volver a restar.
  const duration = columns.find((c) => c.key === 'duration')?.sort
  const value = (i: number, field: string, iso?: boolean): Cell => {
    if (field === '#') return i + 1
    if (field === 'duration') return duration?.(i) ?? null
    const v = table?.[field]?.[i]
    return iso ? isoMs(v) : v
  }
  const rows = t.order.map((i) => fields.map(([field, , iso]) => value(i, field, iso)))
  const totals: TotalLine[] = totalsOf(t.source, t.view)
  const filtered = isFiltered(t.filters)
  if (filtered && table) totals.push(filteredLine(t.source, table, t.order))
  const sortColumn = columns.find((c) => c.key === t.sort.key)
  const unit = (line: TotalLine) => (typeof line.value === 'number' ? 'USDC' : null)
  const context: [string, Cell][] = [
    ['Panel', 'Trades'],
    ['Run', t.runId],
    ['Prices in', t.quote],
    ['View', `${VIEW_LABELS[t.view]} (${t.view})`],
    [
      'Views',
      viewsOf(t.source)
        .map((v) => `${VIEW_LABELS[v]} (${v}, ${rowCount(tableOf(t.source, v))} rows)`)
        .join('; '),
    ],
    ['Filter', `side=${t.filters.side}, exit=${t.filters.exit}`],
    [
      'Sort',
      `${sortColumn?.label ?? t.sort.key} (${t.sort.key}), ${t.sort.dir < 0 ? 'descending' : 'ascending'}`,
    ],
    ['Rows', `${t.order.length} of ${count}${filtered ? ' (filtered)' : ''}`],
    ...noticesOf(t.source, t.view).map((n): [string, Cell] => ['Notice', n.text]),
    [
      'API',
      `/api/runs/${t.runId}/trades?view=${t.view}${filtered ? `&side=${t.filters.side}&exit=${t.filters.exit}` : ''} (the same numbers; # is the row + 1)`,
    ],
  ]
  return {
    text: tsv(context, [
      {
        name: 'Totals',
        header: ['label', 'metric', 'value', 'unit', 'reason'],
        rows: totals.map((l) => [l.label, l.metric ?? null, l.value, unit(l), l.reason ?? null]),
      },
      { name: VIEW_LABELS[t.view], header: fields.map(([, h]) => h), rows },
    ]),
    rows: rows.length,
  }
}

/** La unidad de un número de una métrica tal como lo da la API: una fracción, si el panel la
 *  enseña ×100 en %; si no, la suya. El smoke la usa para leer lo copiado. */
export const metricUnit = (m: MetricInfo) =>
  m.scale === 1 ? m.unit : m.unit === '%' ? 'fraction' : `${m.unit} ÷ ${m.scale}`

/** Las claves de `value` aplanadas con puntos ("strategy.params.levels"), cada una con su valor;
 *  una lista va entera, en JSON. */
function flatten(value: unknown, prefix = ''): [string, Cell][] {
  if (value !== null && typeof value === 'object' && !Array.isArray(value))
    return Object.entries(value).flatMap(([k, v]) => flatten(v, prefix ? `${prefix}.${k}` : k))
  if (value === null || ['string', 'number', 'boolean'].includes(typeof value))
    return [[prefix, value as Cell]]
  return [[prefix, JSON.stringify(value)]]
}

/** Lo que se sabe de la ficha por /api/help: cada métrica y cada fila de la procedencia. */
export interface RunHelp {
  metrics: Record<string, MetricInfo>
  provenance: Record<string, Note>
  reasonLabel: ReasonLabel
}

/** Lo que copia la ficha del Run: el run y sus datos, su liquidación y sus avisos (también los de
 *  la procedencia); todas sus métricas, por grupos y en el orden de la ficha, con su etiqueta, su
 *  valor de la API y su unidad (las que el diccionario no conoce, al final, en "Other"); la config
 *  entera, aplanada, y la procedencia. */
export function runText(id: string, d: RunDetail, events: ChartEvent[], help: RunHelp): Copied {
  const { data, strategy } = d.config
  const known = Object.entries(help.metrics).filter(([key]) => key in d.metrics)
  const metrics: Cell[][] = known.map(([key, m]) => [
    m.group,
    key,
    m.label,
    d.metrics[key],
    metricUnit(m),
  ])
  for (const key of Object.keys(d.metrics).filter((k) => !(k in help.metrics)))
    metrics.push(['Other', key, key, d.metrics[key], null])
  const runCode = d.run as {
    git?: { commit?: string | null; dirty?: boolean | null }
    versions?: Record<string, string>
  }
  const provenanceValues: Record<string, Cell> = {
    commit: runCode.git?.commit ?? null,
    dirty: runCode.git?.dirty ?? null,
    nautilus_trader: runCode.versions?.nautilus_trader ?? null,
    python: runCode.versions?.python ?? null,
  }
  const warnings = ((d.run.warnings as RunWarning[] | undefined) ?? []).map((w) =>
    typeof w === 'string' ? w : `${w.text} (${w.code})`,
  )
  const provenance = d.provenance.warnings.map(
    (w: ProvenanceWarning) => `${w.text} (${w.code}${w.severe ? ', severe' : ''})`,
  )
  const liquidation = events.find((e) => e.kind === 'liquidation')
  const context: [string, Cell][] = [
    ['Panel', 'Run'],
    ['Run', id],
    ['Strategy', strategy.path.split(':').pop()],
    ['Instrument', data.instrument],
    ['Quote currency', d.quote_currency ?? NO_QUOTE],
    ['Bar', data.bar],
    ['Execution bar', data.execution_bar ?? `${data.bar} (not in this config: its bar)`],
    ['Start', data.start],
    ['End', data.end],
    ['Liquidation', liquidation ? liquidationLine(events) : null],
    ...warnings.map((w): [string, Cell] => ['Warning', w]),
    ...provenance.map((w): [string, Cell] => ['Provenance warning', w]),
    ['API', `/api/runs/${id} (the same numbers; their help, /api/help)`],
  ]
  return {
    text: tsv(context, [
      { name: 'Metrics', header: ['group', 'key', 'label', 'value', 'unit'], rows: metrics },
      { name: 'Config', header: ['key', 'value'], rows: flatten(d.config) },
      {
        name: 'Provenance',
        header: ['key', 'label', 'value'],
        rows: Object.entries(help.provenance).map(([key, n]) => [
          key,
          n.label,
          provenanceValues[key] ?? null,
        ]),
      },
    ]),
    rows: metrics.length,
  }
}

/** Lo que es de la vista de Trials: la familia que se ve y la prueba elegida (null: su candidata,
 *  o la primera). */
export interface TrialsViewState {
  data: TrialsData
  family: string | null
  selected: string | null
}

/** La marca de una fila de pruebas, como su primera columna: frozen, candidate o blocked (la bloquea
 *  algo más que el DSR). */
function trialMark(f: TrialFamily, r: TrialRow): string | null {
  if (r.frozen) return 'frozen'
  if (r.run_id === f.best) return 'candidate'
  if (r.checks.some((c) => !c.passed && c.code !== 'dsr')) return 'blocked'
  return null
}

/** Los parámetros de una prueba como los escribe su fila: "a=1 b=2", por orden alfabético. */
const paramsText = (p: Record<string, unknown>) =>
  Object.keys(p)
    .sort()
    .map((k) => `${k}=${typeof p[k] === 'object' ? JSON.stringify(p[k]) : p[k]}`)
    .join(' ')

/** Lo que copia Trials: el registro, las familias, la familia que se ve con sus cifras, su tabla de
 *  pruebas entera en su orden (de mayor a menor Sharpe, el de /api/trials), las que están en
 *  curso, sus papeles (que cuentan en M), las comprobaciones de freeze de la prueba elegida y su
 *  curva del DSR, y las congeladas, con su archivo, la frase de sus intentos anteriores (Inc-10) y,
 *  de una huérfana, el comando que la recupera o por qué no lo hay. */
export function trialsText(s: TrialsViewState): Copied {
  const d = s.data
  const f = d.families.find((x) => x.name === s.family) ?? d.families[0]
  const t = f?.trials.find((r) => r.run_id === (s.selected ?? f.best)) ?? f?.trials[0]
  const candidate = (x: TrialFamily) => x.trials.find((r) => r.run_id === x.best)
  const context: [string, Cell][] = [
    ['Panel', 'Trials'],
    ['Registry', d.registry.path],
    ['Registry exists', d.registry.exists],
    ['Chain', d.registry.problems.length ? `broken: ${d.registry.problems.join('; ')}` : 'intact'],
    ['Common registry', d.registry.common],
    ['Panel code from', d.checkout],
    ['M, all BTC perp', d.m_all],
    ['Bar (DSR at freeze)', d.bar],
    ['Notice', d.notice],
    ['Family', f ? f.name : 'none'],
  ]
  if (f)
    context.push(
      ['Status', `${f.status.code}: ${statusText(f)}`],
      ['Strategies', strategiesOf(f).join(', ')],
      ['Bars', barsOf(f).join(' ')],
      ['M', f.m],
      // De qué se compone: las dos suman M (Pap-2 = b).
      ['Trials in M', f.trials.length],
      ['Papers in M (never frozen)', d.notice ? null : f.papers.length],
      ['M at freeze', f.m_at_freeze],
      ['M all', f.m_all],
      ['SR0 (annual, at freeze)', f.sr0_annual],
      ['Sharpe variance (annual)', f.var_annual],
      ['N^', f.effective_n ?? `n/c: ${f.effective_n_missing ?? ''}`],
      ['Planned', f.planned],
      ['Failed', f.failed],
      ...f.warnings.map((w): [string, Cell] => ['Family warning', w]),
      ['Selected trial', t ? `${t.run_id}${t.run_id === f.best ? ' (candidate)' : ''}` : null],
      ['Order', 'by Sharpe, highest first (as /api/trials)'],
    )
  context.push(['API', '/api/trials (the same numbers)'])
  const tables: Table[] = [
    {
      name: 'Families',
      header: [
        'name',
        'status',
        'status text',
        'bars',
        'm',
        'papers in m',
        'm_at_freeze',
        'best',
        'best dsr_at_freeze',
      ],
      rows: d.families.map((x) => [
        x.name,
        x.status.code,
        x.status.text,
        barsOf(x).join(' '),
        x.m,
        d.notice ? null : x.papers.length,
        x.m_at_freeze,
        x.best,
        candidate(x)?.dsr_at_freeze ?? null,
      ]),
    },
  ]
  const trials = f?.trials ?? []
  if (f) {
    tables.push(
      {
        name: `Trials of ${f.name}`,
        header: [
          'mark',
          'params',
          'bar',
          'status',
          'sharpe',
          'psr',
          'dsr_at_freeze',
          'dsr',
          'break_n',
          'break_n_text',
          'min_days',
          'min_days_text',
          'days',
          'skew',
          'kurtosis',
          'total_return (fraction)',
          'run_id',
          'run_exists',
          'freezable',
          'frozen',
          'command',
        ],
        rows: trials.map((r) => [
          trialMark(f, r),
          paramsText(r.params),
          r.bar,
          r.status,
          r.sharpe,
          r.psr,
          r.dsr_at_freeze,
          r.dsr,
          r.break_n,
          r.break_n_text,
          r.min_days,
          r.min_days_text,
          r.days,
          r.skew,
          r.kurtosis,
          r.total_return,
          r.run_id,
          r.run_exists,
          r.freezable,
          r.frozen ? `${r.frozen.name} (${r.frozen.id})` : null,
          r.command,
        ]),
      },
      {
        name: 'In progress',
        header: ['run_id', 'launched_at'],
        rows: f.without_result.map((w) => [w.run_id, w.launched_at]),
      },
      {
        name: 'Papers',
        header: ['run_id', 'launched_at', 'strategy', 'bar'],
        rows: f.papers.map((p) => [p.run_id, p.launched_at, p.strategy, p.bar]),
      },
    )
    if (t)
      tables.push(
        {
          name: `Freeze checks of ${t.run_id}`,
          header: ['code', 'passed', 'text'],
          rows: t.checks.map((c) => [c.code, c.passed, c.text]),
        },
        // La curva de la vista (curvePanel): el DSR de la prueba con N pruebas; sin Sharpe, vacía.
        {
          name: `DSR curve of ${t.run_id}`,
          header: ['n', 'dsr'],
          rows: t.curve ? t.curve.n.map((n, i) => [n, t.curve!.dsr[i]]) : [],
        },
      )
  }
  tables.push({
    name: 'Frozen',
    header: [
      'id',
      'name',
      'family',
      'bar',
      'run_id',
      'frozen_at',
      'dsr_at_freeze',
      'm_at_freeze',
      'dsr_today',
      'm_today',
      'attempts_text',
      'orphan',
      'unsure',
      'recover',
      'no_recover',
      'file',
      'error',
    ],
    rows: d.frozen.map((z) => [
      z.id,
      z.name,
      z.family,
      z.bar,
      z.run_id,
      z.frozen_at,
      z.dsr_at_freeze,
      z.m_at_freeze,
      z.dsr_today,
      z.m_today,
      z.attempts_text,
      z.orphan,
      z.unsure,
      z.recover,
      z.no_recover,
      z.file,
      z.error,
    ]),
  })
  // La tabla principal: la de pruebas o, sin ninguna, la de sus papeles.
  return { text: tsv(context, tables), rows: trials.length || (f?.papers.length ?? 0) }
}

/** Lo que copia la página Data: cuándo se leyó el catálogo, la última vela de 1m de Hyperliquid y
 *  cuánto hacía (`read_at` − esa vela, en segundos: lo que la página dice "ago"), y cada
 *  instrumento con sus marcos y su funding, de la primera a la última; debajo, lo que no se pudo
 *  leer bien. */
export function dataText(d: CatalogData): Copied {
  const last = d.hyperliquid_1m_last
  const age = last === null ? null : (Date.parse(d.read_at) - Date.parse(last)) / 1000
  const rows: Cell[][] = d.instruments.flatMap((item) => [
    ...item.timeframes.map((tf): Cell[] => [item.id, tf.tf, tf.first, tf.last]),
    // Sin funding y sin un problema que lo explique, "none", como la página.
    ...(item.funding
      ? [[item.id, 'funding', item.funding.first, item.funding.last]]
      : item.problems.some((p) => p.series === 'funding')
        ? []
        : [[item.id, 'funding', 'none', null]]),
  ])
  const context: [string, Cell][] = [
    ['Panel', 'Data'],
    ['Read at', d.read_at],
    ['Hyperliquid 1m last candle close', last ?? 'no candles'],
    ['Hyperliquid 1m age (s)', age],
    ['Error', d.error],
    ['API', '/api/data (the same values)'],
  ]
  return {
    text: tsv(context, [
      { name: 'Catalog', header: ['instrument', 'series', 'first (UTC)', 'last (UTC)'], rows },
      {
        name: 'Problems',
        header: ['instrument', 'series', 'text'],
        rows: d.instruments.flatMap((item) =>
          item.problems.map((p): Cell[] => [item.id, p.series, p.text]),
        ),
      },
    ]),
    rows: rows.length,
  }
}

/** `copied` con una línea de contexto más, `key: value`, tras la primera (la del panel): la del
 *  espacio de trabajo cargado, que los paneles del Lab saben y copytext no (main.ts). */
export function withContextLine(copied: Copied, key: string, value: string): Copied {
  const at = copied.text.indexOf('\n')
  const line = `${cell(key)}: ${cell(value)}`
  return { ...copied, text: `${copied.text.slice(0, at + 1)}${line}\n${copied.text.slice(at + 1)}` }
}

/** "Copied 240 rows", y si se recortó, por qué. */
export const copiedNotice = (c: Copied): string =>
  `Copied ${rowsWord(c.rows)}${c.note ? ` (${c.note})` : ''}`

/** Lo que el ⧉ de un Chart dice de sus dibujos (barra-diseno.md §3): cuántos y ocultos, la
 *  herramienta armada, el imán, "Stay in drawing mode", la regla si hay una a la vista, lo que no se
 *  pudo pintar o guardar y cada dibujo del instrumento en el espacio, con `in_view` (si se ve en el
 *  gráfico: model.ts, inView). */
export interface DrawingsCopy {
  count: number
  hidden: number
  hiddenAll: boolean
  locked: boolean
  tool: string | null
  magnet: string
  stay: boolean
  ruler: string | null
  skipped: { id: string; tool: string }[]
  /** Lo que el panel rechazó guardar (un 4xx): qué dibujo (null, las uniones) y por qué. */
  refused: { id: string | null; reason: string }[]
  /** La ruta de la API con los dibujos de ese espacio e instrumento. */
  api: string | null
  drawings: {
    id: string
    tool: string
    points: { t: number; price: number }[]
    style: Record<string, unknown>
    text?: string
    author?: string
    created_at?: string
    run?: string
    locked?: boolean
    hidden?: boolean
  }[]
  /** Lo que se ve, en segundos UTC (null: nada). */
  view: [number, number] | null
  /** El tramo de precio a la vista (null: sin saberlo; entonces solo cuenta el tiempo). */
  prices: [number, number] | null
}

/** `text` con `what route` añadido al final de su línea `API:` (si la tiene). */
const withRoute = (text: string, what: string, route: string) =>
  text.replace(/^API: (.*)$/m, (_, routes) => `API: ${routes}; ${what} ${route}`)

/** `copied` con `text` y, al final, la tabla `table`. */
function withTable(copied: Copied, text: string, table: Table): Copied {
  const block = tsv([], [table]).replace(/^\n/, '')
  return { ...copied, text: `${text}\n${block}` }
}

/** `copied` (el de un Chart) con sus dibujos: las líneas de contexto tras la primera, la ruta en
 *  su línea `API:` y la tabla `drawings` al final. */
export function withDrawings(copied: Copied, d: DrawingsCopy): Copied {
  const flags = [
    d.hidden && `${d.hidden} hidden`,
    d.hiddenAll && 'all hidden',
    d.locked && 'all locked',
  ]
  const extra = flags.filter(Boolean).join(', ')
  const lines: [string, Cell][] = [
    ['Drawings', `${d.count}${extra ? ` (${extra})` : ''}`],
    ['Drawing tool', d.tool ?? 'none'],
    ['Magnet', d.magnet],
    ['Stay in drawing mode', d.stay ? 'on' : 'off'],
  ]
  if (d.ruler) lines.push(['Ruler', d.ruler])
  if (d.skipped.length)
    lines.push(['Drawings not drawn', d.skipped.map((s) => `${s.tool} ${s.id}`).join(', ')])
  if (d.refused.length)
    lines.push([
      'Drawings not saved',
      d.refused.map((r) => `${r.id ?? 'profile joins'}: ${r.reason}`).join('; '),
    ])
  let text = copied.text
  for (const [key, value] of lines.reverse())
    text = withContextLine({ ...copied, text }, key, String(value)).text
  if (d.api) text = withRoute(text, 'drawings', d.api)
  const table: Table = {
    name: 'drawings',
    header: [
      'id',
      'tool',
      'points',
      'text',
      'author',
      'created_at',
      'run',
      'locked',
      'hidden',
      'in_view',
    ],
    rows: d.drawings.map((x) => [
      x.id,
      x.tool,
      x.points.map((p) => `${isoMs(p.t)} ${p.price}`).join('; '),
      x.text ?? null,
      x.author ?? null,
      x.created_at ?? null,
      x.run ?? null,
      !!x.locked,
      !!x.hidden,
      d.view !== null && inView(x, d.view, d.prices),
    ]),
  }
  return withTable(copied, text, table)
}

/** Una caja largo/corto para el ⧉: su dibujo, lo que dio la ruta (o su error) y lo que guarda y
 *  no vale (`notes`, boxNotes). */
export interface PositionCopy {
  id: string
  tool: string
  numbers: Record<string, unknown> | { error: string } | null
  notes?: string[]
}

/** Las columnas de `Table: positions`: todo lo que enseña la ficha de una caja (boxCard), con el
 *  nombre que le da la ruta. drawings.test.mjs comprueba, campo a campo, que no falta ninguno. */
export const POSITION_COLUMNS = [
  'side',
  'entry_type',
  'prices.entry',
  'prices.stop',
  'prices.target',
  'leverage',
  'account',
  'risk',
  'qty',
  'position',
  'margin',
  'margin_needed',
  'margin_exceeds_account',
  'fits_from_leverage',
  'max_fitting_qty',
  'liquidation.price',
  'liquidation.percent',
  'at_target.net',
  'at_target.gross',
  'at_target.costs',
  'at_stop.net',
  'at_stop.gross',
  'at_stop.costs',
  'rr.net',
  'rr.gross',
  'stop_beyond_liquidation',
  'liquidation_loss',
  'max_safe_leverage',
  'funding.per_day',
  'funding.rate',
  'funding.days',
  'funding.payments',
  'funding.from',
  'funding.to',
  'funding.old',
  'funding.note',
  'rules.since',
  'rules.taker_fee',
  'rules.maintenance_margin',
  'rules.market_buffer_bps',
  'rules_note',
  'instrument_note',
] as const

/** `copied` (el de un Chart) con `Table: positions`: cada caja con los números de la ruta, los
 *  mismos que su ficha y que GET /api/position (barra-diseno.md §3), y esa ruta en su línea
 *  `API:`. Sin cajas, tal cual. */
export function withPositions(copied: Copied, boxes: PositionCopy[], route: string): Copied {
  if (!boxes.length) return copied
  const text = withRoute(copied.text, 'positions', route)
  const pick = (n: Record<string, unknown> | null, path: string): Cell => {
    let v: unknown = n
    for (const k of path.split('.'))
      v = v && typeof v === 'object' ? (v as Record<string, unknown>)[k] : undefined
    return typeof v === 'number' || typeof v === 'string' || typeof v === 'boolean' ? v : null
  }
  const table: Table = {
    name: 'positions',
    header: ['id', 'tool', ...POSITION_COLUMNS, 'notes', 'error'],
    rows: boxes.map((b) => {
      const n = b.numbers && !('error' in b.numbers) ? b.numbers : null
      const error = b.numbers && 'error' in b.numbers ? String(b.numbers.error) : null
      const notes = b.notes?.length ? b.notes.join(' | ') : null
      return [b.id, b.tool, ...POSITION_COLUMNS.map((c) => pick(n, c)), notes, error]
    }),
  }
  return withTable(copied, text, table)
}
