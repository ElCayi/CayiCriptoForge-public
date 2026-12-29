// La ficha del run: estrategia, datos, avisos, métricas, parámetros, cuenta y con qué código se
// hizo. Qué es cada métrica, cómo se enseña y qué significan los valores con código y las filas de
// la procedencia vienen de /api/help (registerHelp).

import type {
  ChartEvent,
  HelpData,
  MetricInfo,
  Note,
  ProvenanceWarning,
  RunDetail,
  RunRow,
  RunWarning,
} from './api'
import type { RunHelp } from './copytext'
import { formatIso, formatMetric, formatValue } from './format'
import { escapeHtml, type Help, setGlossary, setHelp } from './help'
import { liquidationLine } from './marks'
import { liquidationViewOf, VIEW_LABELS } from './tradesmodel'

// La línea de la liquidación, arriba de la ficha (liquidationParagraph): su texto, no su enlace.
setHelp('run:liquidation', {
  title: 'Liquidated',
  text: 'Cómo y a qué precio se liquidó el run.',
  blocks: [
    {
      title: 'Qué ves',
      rows: [
        ['(backstop)', 'cuando la equity cae a 2/3 del margen de mantenimiento'],
        ['forfeit', 'en un grid, su signo dice qué pasó con el margen'],
      ],
    },
  ],
  warn:
    'Se mira con el rango de la vela, todavía no con el mark: con él pudo liquidarse antes, o ' +
    'donde la vela no llega.',
})

let metricInfo: Record<string, MetricInfo> = {}
let valueNotes: Record<string, Record<string, Note>> = {}
let provenanceNotes: Record<string, Note> = {}

/** Registra la ayuda de /api/help: la de cada métrica, aviso, valor con código y fila de la
 *  procedencia, y el glosario. Antes de pintar ninguna ficha. */
export function registerHelp(help: HelpData) {
  metricInfo = help.metrics
  valueNotes = help.values
  setGlossary(help.glossary)
  const helpOf = (n: Note | MetricInfo, code: string): Help => ({
    title: n.label,
    text: n.help,
    blocks: n.blocks,
    warn: n.warn,
    related: n.related,
    code,
    glossary: n.glossary,
  })
  for (const [key, m] of Object.entries(metricInfo)) setHelp(`metric:${key}`, helpOf(m, key))
  for (const [code, n] of Object.entries(help.warnings)) {
    setHelp(`warning:${code}`, helpOf(n, code))
  }
  for (const [key, notes] of Object.entries(valueNotes)) {
    for (const [code, n] of Object.entries(notes)) setHelp(`value:${key}:${code}`, helpOf(n, code))
  }
  provenanceNotes = help.provenance
  for (const [key, n] of Object.entries(provenanceNotes))
    setHelp(`provenance:${key}`, helpOf(n, key))
  for (const [key, n] of Object.entries(help.trials)) setHelp(`trials:${key}`, helpOf(n, key))
}

/** El nombre corto ("Out of range") del valor con código `code` de la métrica `key`, de /api/help;
 *  null si no lo tiene. */
export const valueNoteLabel = (key: string, code: string): string | null =>
  valueNotes[key]?.[code]?.label ?? null

/** Lo que la ficha sabe por /api/help, para copiarla en texto (copytext.ts, runText): cada
 *  métrica y cada fila de la procedencia, en su orden, y el nombre de cada motivo de parada. */
export const runHelp = (): RunHelp => ({
  metrics: metricInfo,
  provenance: provenanceNotes,
  reasonLabel: (code) => valueNoteLabel('grid_stop_reason', code),
})

/** El valor `value` de la métrica `key` con su formato ('+81.15 USDC'), el de la ficha. */
export const formatMetricOf = (key: string, value: unknown): string =>
  metricInfo[key] ? formatMetric(value, metricInfo[key]) : formatValue(value)

/** Cómo se nombra un run en el selector: su id y, si lo tiene, su rentabilidad total. */
export function runLabel(run: RunRow): string {
  const ret =
    typeof run.total_return === 'number'
      ? ` · ${formatMetric(run.total_return, metricInfo.total_return)}`
      : ''
  return `${run.run_id}${ret}`
}

/** La ficha del run `id`, en HTML: arriba, a todo el ancho, el run, su liquidación (si la hubo,
 *  de `events` de /chart) y sus avisos (también los de la procedencia); debajo, sus secciones
 *  (cada grupo de métricas, los parámetros, la cuenta y la procedencia), que con sitio se reparten
 *  en columnas (style.css). */
export function runPanel(id: string, d: RunDetail, events: ChartEvent[]): string {
  const { data, strategy, account } = d.config
  const row = ([key, value]: [string, unknown]) =>
    `<tr><th>${escapeHtml(key)}</th><td>${escapeHtml(formatValue(value))}</td></tr>`
  const rows = (o: Record<string, unknown>) => Object.entries(o).map(row).join('')
  const warnings = (d.run.warnings as RunWarning[] | undefined) ?? []
  return `
    <h3>${escapeHtml(strategy.path.split(':').pop()!)}</h3>
    <p>${escapeHtml(id)}</p>
    ${liquidationParagraph(d, events)}
    <p>${escapeHtml(data.instrument)} · ${escapeHtml(data.bar)}<br>
      ${escapeHtml(formatIso(data.start))} → ${escapeHtml(formatIso(data.end))} UTC</p>
    ${warnings.map((w) => warningLine(w)).join('')}
    ${d.provenance.warnings.map(provenanceLine).join('')}
    <div class="sections">
      ${metricSections(d.metrics)}
      ${section('Parameters', rows(strategy.params))}
      ${section('Account', rows(account))}
      ${section('Provenance', provenanceRows(d.run))}
    </div>`
}

/** La línea de la liquidación, arriba de la ficha y solo si la hubo (Fo-3-b, Cayi, 2026-11-26:
 *  no encontraba el forfeit), con su enlace a Trades en la vista donde están la Liquidation loss y
 *  el forfeit: Unpaired lots en un grid, Position history en los demás (la de `firstViewOf`). */
function liquidationParagraph(d: RunDetail, events: ChartEvent[]): string {
  const line = liquidationLine(events)
  if (line === null) return ''
  const view = VIEW_LABELS[liquidationViewOf(d.metrics)]
  // La ayuda, en el texto y no en el enlace: con la ayuda al pulsar, un clic en el enlace la
  // abriría a la vez que abre Trades (help.ts solo deja actuar sin ayuda a lo que es un control).
  return `<p class="warning liquidated"><span data-help="run:liquidation">${escapeHtml(line)}</span>
    · <button type="button" class="link" data-open-trades>see Trades › ${escapeHtml(view)}</button>
    </p>`
}

/** Lo que run.json dice del código del run. Los runs a los que les falta algo lo dicen "unknown". */
interface RunCode {
  git?: { commit?: string | null; dirty?: boolean | null }
  versions?: Record<string, string>
}

/** Las filas de la procedencia, cada una con su ayuda: el commit corto, si había cambios sin
 *  commitear y las versiones de Nautilus y de Python. */
function provenanceRows(run: RunDetail['run']): string {
  const { git, versions } = run as RunCode
  const values: Record<string, string | undefined> = {
    commit: git?.commit?.slice(0, 8),
    dirty: typeof git?.dirty === 'boolean' ? formatValue(git.dirty) : undefined,
    nautilus_trader: versions?.nautilus_trader,
    python: versions?.python,
  }
  return Object.entries(provenanceNotes)
    .map(
      ([key, n]) => `<tr data-help="provenance:${key}">
        <th>${escapeHtml(n.label)}</th><td>${escapeHtml(values[key] ?? 'unknown')}</td></tr>`,
    )
    .join('')
}

/** Una sección de la ficha: su título y su tabla. Es una lista: la ayuda de sus filas sale al lado
 *  (help.ts). */
const section = (title: string, rows: string, tableClass = '') =>
  `<section data-help-side><h4>${escapeHtml(title)}</h4>
    <table${tableClass && ` class="${tableClass}"`}>${rows}</table></section>`

/** Un aviso del run, con su explicación al pasar el ratón; los de runs antiguos, solo el texto. */
function warningLine(w: RunWarning, classes = 'warning'): string {
  if (typeof w === 'string') return `<p class="${classes}">${escapeHtml(w)}</p>`
  return `<p class="${classes}" data-help="warning:${escapeHtml(w.code)}">${escapeHtml(w.text)}</p>`
}

/** Un aviso de la procedencia: arriba con los del run, para que se vea, y el de un run que no
 *  se puede repetir, más fuerte. */
const provenanceLine = (w: ProvenanceWarning) =>
  warningLine(w, `warning provenance${w.severe ? ' severe' : ''}`)

/** Las métricas del run en el orden y con el formato del diccionario, una sección por grupo, cada
 *  una con su ayuda. Las que el diccionario no conoce (de un run antiguo) van al final, tal cual. */
function metricSections(metrics: RunDetail['metrics']): string {
  const groups = new Map<string, string[]>()
  for (const [key, m] of Object.entries(metricInfo)) {
    if (!(key in metrics)) continue
    const rows = groups.get(m.group) ?? []
    rows.push(`<tr data-help="metric:${key}"><th>${escapeHtml(m.label)}</th>
      <td${valueHelp(key, metrics[key])}>${escapeHtml(formatMetric(metrics[key], m))}</td></tr>`)
    groups.set(m.group, rows)
  }
  const unknown = Object.keys(metrics).filter((key) => !(key in metricInfo))
  if (unknown.length) {
    groups.set(
      'Other',
      unknown.map(
        (key) =>
          `<tr><th>${escapeHtml(key)}</th><td>${escapeHtml(formatValue(metrics[key]))}</td></tr>`,
      ),
    )
  }
  return [...groups].map(([group, rows]) => section(group, rows.join(''), 'metrics')).join('')
}

/** Si el valor empieza por un código explicado ('order rejected: …'), su ayuda al pasar el ratón
 *  por él (la de la fila es la de la métrica). Los valores de runs antiguos no la tienen. */
function valueHelp(key: string, value: unknown): string {
  const code = typeof value === 'string' ? value.split(': ')[0] : ''
  return valueNotes[key]?.[code] ? ` data-help="value:${escapeHtml(`${key}:${code}`)}"` : ''
}
