// La vista de pruebas ("Trials"): de un vistazo, qué familia se puede congelar y por qué no. A la
// izquierda, las familias (con su estado y el DSR de su candidata) y las congeladas; a la derecha,
// la familia elegida: sus cifras, la curva de cómo baja el DSR de una prueba al sumar pruebas, la
// lista de comprobaciones de freeze y la tabla de pruebas (pulsar una fila cambia la curva y las
// comprobaciones a esa prueba) y, aparte, la de sus papeles, que cuentan en M. Todo sale de
// /api/trials (panel/trialsview.py), que juzga con judge y freeze: aquí no se calcula nada, solo se
// enseña.
//
// Decisiones de Cayi (nov-2026): en grande, el DSR con la M de congelar, y el de la M de los
// resultados, pequeño al lado; M < 5 solo avisa; congelar, solo copiando el comando; una congelada
// cuyo DSR de hoy cayó del listón solo informa, en gris.

import {
  type FreezeCheck,
  type FrozenConfig,
  getTrials,
  type TrialFamily,
  type TrialRow,
  type TrialsData,
} from './api'
import type { TrialsViewState } from './copytext'
import { formatFloor, formatIso, formatNumber } from './format'
import { escapeHtml } from './help'
import { barsOf, listedM, mParts, statusText, strategiesOf } from './papers'

export interface TrialsView {
  element: HTMLElement
  /** Vuelve a pedir el registro (cambia con cada backtest) y repinta lo que se ve. */
  refresh(): Promise<void>
  /** Lo que se ve, para copiarlo en texto (copytext.ts, trialsText): el registro, la familia y la
   *  prueba elegida; null si aún no se ha leído. */
  snapshot(): TrialsViewState | null
}

interface Options {
  /** Abre un run en los gráficos. */
  openRun(runId: string): void
  /** Un aviso breve en la barra ("Copied…"). */
  notify(text: string): void
}

/** Crea la vista, vacía hasta el primer `refresh`. */
export function createTrialsView({ openRun, notify }: Options): TrialsView {
  const element = document.createElement('div')
  element.className = 'host trials'
  let data: TrialsData | null = null
  let family: string | null = null
  let selected: string | null = null // el run_id de la prueba elegida; null: la candidata

  const draw = () => {
    if (!data) return
    const shown = data.families.find((f) => f.name === family) ?? data.families[0]
    family = shown?.name ?? null
    element.innerHTML = header(data) + (shown ? body(data, shown, selected) : empty(data))
    sizeGauges(element)
  }

  element.addEventListener('click', (e) => {
    const target = e.target instanceof Element ? e.target : null
    const pick = target?.closest<HTMLElement>('[data-family]')
    const row = target?.closest<HTMLElement>('tr[data-run]')
    const open = target?.closest<HTMLElement>('[data-open]')
    const copy = target?.closest<HTMLElement>('[data-copy]')
    if (open) return openRun(open.dataset.open!)
    if (copy) return copyCommand(copy.dataset.copy!, notify)
    if (target?.closest('.trials-reload')) return void refresh()
    if (pick) {
      family = pick.dataset.family!
      selected = null
    } else if (row) selected = row.dataset.run!
    else return
    draw()
  })
  element.addEventListener('pointermove', (e) => hoverCurve(element, e))
  element.addEventListener('pointerleave', () => hoverCurve(element, null))

  // La primera lectura, cuando se ve por primera vez: detrás de otra pestaña no tiene tamaño, y
  // pedir el registro en cada carga de la página sería juzgarlo para nadie. Después, al volver a
  // verse (main.ts) y con ↻.
  const firstSeen = new ResizeObserver(() => {
    if (element.offsetWidth > 0) void refresh()
  })
  firstSeen.observe(element)

  const refresh = async () => {
    firstSeen.disconnect()
    try {
      data = await getTrials()
      draw() // dentro: un fallo al pintar también se dice, no deja la vista vacía
    } catch (error) {
      element.innerHTML = `<p class="trials-error">${escapeHtml(String(error))}</p>`
    }
  }
  return { element, refresh, snapshot: () => (data ? { data, family, selected } : null) }
}

function copyCommand(command: string, notify: (text: string) => void) {
  navigator.clipboard.writeText(command).then(
    () => notify('Copied the command'),
    (error: unknown) => notify(`Copy failed: ${error instanceof Error ? error.message : error}`),
  )
}

const num = (x: number | null | undefined, decimals: number) =>
  x === null || x === undefined ? '—' : formatNumber(x, { unit: '', scale: 1, decimals })
/** Un DSR, truncado hacia abajo a tres decimales: junto al listón, la cifra nunca contradice el
 *  veredicto (un 0.9496 no se lee "0.950"). */
const dsrText = (x: number | null | undefined) =>
  x === null || x === undefined ? '—' : formatFloor(x, 3)
const pct = (x: number | null) =>
  x === null ? '—' : formatNumber(x, { unit: '%', scale: 100, decimals: 2 })
const params = (p: Record<string, unknown>) =>
  Object.keys(p)
    .sort()
    .map((k) => `${k}=${typeof p[k] === 'object' ? JSON.stringify(p[k]) : p[k]}`)
    .join(' ')
/** La candidata de la familia: la de más DSR al congelar entre las que se pueden congelar. */
const candidateOf = (f: TrialFamily) => f.trials.find((t) => t.run_id === f.best)
/** Cuántas pruebas en curso suma la M de congelar a la de los resultados. */
const inProgress = (f: TrialFamily) => f.m_at_freeze - f.m

const GLYPH = { can: '✓', wait: '◷', cannot: '✕', frozen: '❄' }

/** La línea de arriba: el registro, su cadena, la M de todo BTC perp y el listón. */
function header(d: TrialsData): string {
  const chain = d.registry.problems.length
    ? `<span class="bad" data-help="trials:chain"><span class="sym">✕</span> chain broken</span>`
    : `<span data-help="trials:chain"><span class="sym ok">✓</span> chain intact</span>`
  const other = d.registry.common
    ? ''
    : `<span class="warn" data-help="trials:registry">not the common registry: freeze would refuse</span>`
  const code = d.checkout
    ? `<span class="warn" data-help="trials:checkout">this panel runs the code of ${escapeHtml(d.checkout)}: freeze in main may disagree</span>`
    : ''
  return `<div class="trials-head">
    <b data-help="trials:registry">Trials</b>
    <span class="path">${escapeHtml(d.registry.path)}</span>
    ${d.registry.exists ? chain : ''}${other}${code}${d.notice ? `<span class="warn">${escapeHtml(d.notice)}</span>` : ''}
    <span data-help="trials:m_all">M, all BTC perp: <b>${d.m_all}</b></span>
    <span data-help="trials:dsr_at_freeze">Bar: DSR ≥ ${d.bar}</span>
    <button class="trials-reload" title="Reload the registry">↻</button>
  </div>`
}

function empty(d: TrialsData): string {
  const text = d.registry.exists
    ? 'The registry has no trials with a family yet.'
    : 'No trials registry yet. Every backtest adds to it (docs/backtest.md, the registry).'
  return `<p class="trials-empty">${text}</p>`
}

/** La lista de familias y congeladas, y el detalle de la familia `f`. */
function body(d: TrialsData, f: TrialFamily, selected: string | null): string {
  const trial = f.trials.find((t) => t.run_id === (selected ?? f.best)) ?? f.trials[0]
  return `<div class="trials-main">
    <aside>${families(d, f.name)}${frozen(d.frozen)}</aside>
    <div class="trials-detail">${detail(d, f, trial)}</div>
  </div>`
}

function families(d: TrialsData, shown: string): string {
  const items = d.families.map((f) => {
    const dsr = candidateOf(f)?.dsr_at_freeze ?? null
    const m = listedM(f, (more) => `<span class="info">${more}</span>`)
    return `<div class="trials-family ${f.name === shown ? 'sel' : ''}" data-family="${escapeHtml(f.name)}">
      <div class="top"><span class="name">${escapeHtml(f.name)}</span>
        <span class="${f.status.code}" data-help="trials:${f.status.code}"><span class="sym">${GLYPH[f.status.code]}</span> ${escapeHtml(shortStatus(f))}</span></div>
      <div class="sub"><span>${escapeHtml(barsOf(f).join(' '))}</span><span>${m}</span>
        <span class="dsr">${gauge(dsr, d.bar, f.status.code === 'can')}<span>${dsrText(dsr)}</span></span></div>
    </div>`
  })
  return `<h4>Families</h4>${items.join('')}`
}

const shortStatus = (f: TrialFamily) => f.status.text.replace(/:.*/, '')

/** Un medidor del DSR con la marca del listón, en verde solo si se puede congelar: no pasar es lo
 *  normal, no una alarma, y un DSR que pasa con algo más que lo bloquea (unos supuestos que lo
 *  inflan) no es un éxito. */
function gauge(dsr: number | null, bar: number, ok: boolean): string {
  const width = Math.max(0, Math.min(1, dsr ?? 0)) * 100
  const cls = ok ? 'ok' : ''
  return `<span class="gauge ${cls}" data-gauge-fill="${width}" data-gauge-bar="${bar * 100}"><i></i><b></b></span>`
}

/** Da a cada medidor de `element` su relleno y su listón (en %, de `data-gauge-fill` y
 *  `data-gauge-bar`).
 *
 *  Por `style` tras escribir el HTML y no con un `style=` en él: la CSP del panel (api.py) no
 *  aplica los estilos escritos en el HTML. */
function sizeGauges(element: HTMLElement): void {
  for (const g of element.querySelectorAll<HTMLElement>('.gauge')) {
    g.querySelector<HTMLElement>('i')!.style.width = `${g.dataset.gaugeFill}%`
    g.querySelector<HTMLElement>('b')!.style.left = `${g.dataset.gaugeBar}%`
  }
}

/** Las congeladas: el nombre en grande y el id en gris, el DSR al congelar y
 *  el de hoy, en gris aunque haya caído. */
function frozen(list: FrozenConfig[]): string {
  if (!list.length) return ''
  const items = list.map((z) => {
    // Sin nombre: no se lee. Su id, el de su archivo, en su lugar.
    if (z.error)
      return `<div class="trials-frozen"><span class="name">${escapeHtml(z.id)}</span>
        <div class="bad">${escapeHtml(z.file)}: ${escapeHtml(z.error)}</div></div>`
    const today =
      z.dsr_today === null || z.dsr_today === undefined
        ? 'not in the registry today'
        : `${dsrText(z.dsr_today)} today (M = ${z.m_today})`
    return `<div class="trials-frozen">
      <div class="top"><span class="name"><span class="sym info">❄</span> ${escapeHtml(z.name ?? '')}</span>
        <span class="muted">${escapeHtml(z.family ?? '')} · ${escapeHtml(z.bar ?? '')}</span></div>
      <div class="sub frozen-id">${escapeHtml(z.id)}</div>
      ${attempts(z)}
      <div class="sub" data-help="trials:frozen">${dsrText(z.dsr_at_freeze)} at freeze (M = ${z.m_at_freeze}) · ${today}</div>
      <div class="sub">${z.frozen_at ? `${escapeHtml(formatIso(z.frozen_at))} UTC` : ''}</div>
      ${orphan(z)}
    </div>`
  })
  return `<h4 data-help="trials:frozen">Frozen</h4>${items.join('')}`
}

/** Un segundo intento (Inc-10): su prueba ya se había congelado, y el intento anterior (sin
 *  veredicto por huecos, o sin arrancar) va sellado dentro. La frase la da la API; en color de
 *  aviso. */
function attempts(z: FrozenConfig): string {
  if (!z.attempts_text) return ''
  return `<div class="sub attempts" data-help="trials:attempts"><span class="warn">${escapeHtml(z.attempts_text)}</span></div>`
}

/** Una huérfana: sin ningún evento `freeze` con su id, nunca incuba; el comando que la
 *  recupera, para copiarlo (el panel nunca congela). Solo con el registro común y sus
 *  comprobaciones en verde: si no, dice que no se sabe (revisor-b del paso 0, m-1). */
function orphan(z: FrozenConfig): string {
  if (z.orphan === null && z.unsure)
    return `<div class="muted">Orphan? Cannot tell: ${escapeHtml(z.unsure)}.</div>`
  if (!z.orphan) return ''
  const what = '<div class="bad">Orphan: no freeze event in the registry, so it never incubates'
  // Un registro restaurado de una copia también pierde el evento (revisor del paso 0, M-3).
  const restored =
    'If trials/ was restored from a copy, first fetch its snapshot from GitHub (git fetch): a lost event looks like an orphan.'
  // Sin comando, por qué: su archivo no lleva id, o la ruta no se pega en un shell.
  if (!z.recover) return `${what}: ${escapeHtml(z.no_recover ?? '')}. ${restored}</div>`
  return `${what}. Recover it: it reverts it and freezes it again. ${restored}</div>
      <div class="cmd">${escapeHtml(z.recover)}</div>
      <button data-copy="${escapeHtml(z.recover)}">Copy recover command</button>`
}

function detail(d: TrialsData, f: TrialFamily, t: TrialRow | undefined): string {
  const nHat =
    f.effective_n !== null
      ? num(f.effective_n, 1)
      : `<span title="${escapeHtml(f.effective_n_missing ?? '')}">n/c</span>`
  const pending = inProgress(f) > 0
  const best = candidateOf(f)
  const big = best
    ? `<span class="big ${f.status.code === 'can' ? 'ok' : ''}" data-help="trials:dsr_at_freeze">DSR ${dsrText(best.dsr_at_freeze)}</span>
       <span class="muted" data-help="trials:m_at_freeze">with M = ${f.m_at_freeze}</span>
       ${pending ? `<span class="small muted" data-help="trials:dsr_results">${dsrText(best.dsr)} with M = ${f.m}</span>` : ''}`
    : ''
  return `<div class="trials-title">
      <span class="family-name">${escapeHtml(f.name)}</span>
      <span class="muted">${escapeHtml(strategiesOf(f).join(', '))} · ${escapeHtml(barsOf(f).join(' '))}</span>
      <span class="badge ${f.status.code}" data-help="trials:${f.status.code}"><span class="sym">${GLYPH[f.status.code]}</span> ${escapeHtml(statusText(f))}</span>
      ${big}
    </div>
    <div class="kpis">
      ${kpi('m', String(f.m), f.papers.length ? `M (${mParts(f)})` : 'M')}
      ${kpi('m_at_freeze', String(f.m_at_freeze), 'M at freeze', pending ? 'info' : '')}
      ${kpi('m_all', String(f.m_all), 'All BTC perp')}
      ${kpi('sr0', num(f.sr0_annual, 2), pending ? 'SR0 at freeze' : 'SR0')}
      ${kpi('var', num(f.var_annual, 3), 'Sharpe variance')}
      ${kpi('n_hat', nHat, 'N^')}
    </div>
    ${t ? `<div class="trials-row2">${curvePanel(d, f, t)}${checksPanel(f, t)}</div>` : ''}
    ${table(f, t)}${papersTable(f)}`
}

function kpi(help: string, value: string, label: string, cls = ''): string {
  return `<div class="kpi" data-help="trials:${help}"><div class="v ${cls}">${value}</div><div class="caption">${label}</div></div>`
}

// La curva: tamaño en unidades del SVG, que se escala al ancho que haya.
const W = 560
const H = 230
const PAD = { left: 36, right: 14, top: 12, bottom: 24 }
/** La x en el SVG de `n` pruebas, con N en escala log de 1 a `top`. */
const xOf = (n: number, top: number) =>
  PAD.left + (Math.log10(n) / Math.log10(top)) * (W - PAD.left - PAD.right)

/** La curva DSR(N) de la prueba `t`, con el listón, la M de hoy, la de congelar y la ruptura. */
function curvePanel(d: TrialsData, f: TrialFamily, t: TrialRow): string {
  const title = `<h3 data-help="trials:curve">How the DSR of ${escapeHtml(params(t.params)) || 'this trial'} falls as trials grow</h3>`
  if (!t.curve) return `<div class="panel">${title}<p class="muted">No Sharpe: no curve.</p></div>`
  const { n, dsr } = t.curve
  const top = n[n.length - 1]
  const x = (v: number) => xOf(v, top)
  const y = (v: number) => PAD.top + (1 - v) * (H - PAD.top - PAD.bottom)
  const at = (m: number) => dsr[n.indexOf(m)] ?? null
  const decades = Array.from({ length: Math.round(Math.log10(top)) + 1 }, (_, i) => 10 ** i)
  const grid =
    decades
      .map(
        (v) =>
          `<line class="grid" x1="${x(v)}" x2="${x(v)}" y1="${PAD.top}" y2="${H - PAD.bottom}"/><text x="${x(v)}" y="${H - 8}" text-anchor="middle">${v}</text>`,
      )
      .join('') +
    [0, 0.5, 1]
      .map(
        (v) =>
          `<line class="grid" x1="${PAD.left}" x2="${W - PAD.right}" y1="${y(v)}" y2="${y(v)}"/><text x="${PAD.left - 5}" y="${y(v) + 4}" text-anchor="end">${v.toFixed(1)}</text>`,
      )
      .join('')
  const points = n
    .map((v, i) => (dsr[i] === null ? null : `${x(v).toFixed(1)},${y(dsr[i]!).toFixed(1)}`))
    .filter((p) => p !== null)
    .join(' ')
  const bar = `<line class="bar" x1="${PAD.left}" x2="${W - PAD.right}" y1="${y(d.bar)}" y2="${y(d.bar)}"/><text class="bar" x="${W - PAD.right}" y="${y(d.bar) - 5}" text-anchor="end">${d.bar} bar</text>`
  const mark = (m: number, cls: string, label: string, dy: number) => {
    const v = at(m)
    return `<line class="${cls}" x1="${x(m)}" x2="${x(m)}" y1="${PAD.top}" y2="${H - PAD.bottom}"/>
      ${v === null ? '' : `<circle class="${cls}" cx="${x(m)}" cy="${y(v)}" r="4"/>`}
      <text class="${cls}" x="${x(m) + 6}" y="${y(0.3) + dy}">${label}: ${dsrText(v)}</text>`
  }
  const marks = [mark(Math.max(f.m, 1), 'm-now', `M = ${f.m}`, 0)]
  if (inProgress(f) > 0)
    marks.push(mark(f.m_at_freeze, 'm-freeze', `at freeze ${f.m_at_freeze}`, 16))
  const brk =
    t.break_n !== null && t.break_n >= 1 && t.break_n <= top
      ? `<circle class="break" cx="${x(t.break_n)}" cy="${y(at(t.break_n) ?? d.bar)}" r="5"/><text class="break" x="${x(t.break_n) + 8}" y="${y(d.bar) + 18}">break N = ${t.break_n}</text>`
      : ''
  const note =
    t.break_n === null
      ? 'No N sinks it: the trials do not spread (variance 0).'
      : t.break_n === 0
        ? 'It does not pass even with a single trial.'
        : `It passes while the curve is above ${d.bar}: up to N = ${escapeHtml(t.break_n_text)}.`
  const sweep = inProgress(f) > 0 ? ` The trials in progress take M to ${f.m_at_freeze}.` : ''
  return `<div class="panel trials-curve">${title}
    <div class="curve-box"><svg viewBox="0 0 ${W} ${H}" data-n="${n.join(',')}" data-dsr="${dsr.join(',')}" data-top="${top}">
      ${grid}${bar}<polyline class="dsr" points="${points}"/>${marks.join('')}${brk}
      <line class="cursor" y1="${PAD.top}" y2="${H - PAD.bottom}" visibility="hidden"/>
    </svg><div class="curve-hover" hidden></div></div>
    <div class="note">N on a log scale. ${note}${sweep}</div>
  </div>`
}

/** Al pasar el ratón por la curva: el DSR con el N bajo el cursor (el punto más cercano). */
function hoverCurve(root: HTMLElement, e: PointerEvent | null) {
  const svg = root.querySelector<SVGSVGElement>('.trials-curve svg')
  const label = root.querySelector<HTMLElement>('.curve-hover')
  const cursor = svg?.querySelector('.cursor')
  if (!svg || !label || !cursor) return
  const box = svg.getBoundingClientRect()
  const inside =
    e !== null &&
    e.clientX >= box.left &&
    e.clientX <= box.right &&
    e.clientY >= box.top &&
    e.clientY <= box.bottom
  if (!inside) {
    label.hidden = true
    cursor.setAttribute('visibility', 'hidden')
    return
  }
  const n = svg.dataset.n!.split(',').map(Number)
  const dsr = svg.dataset.dsr!.split(',')
  const top = Number(svg.dataset.top)
  const pointerX = ((e.clientX - box.left) / box.width) * W
  const wanted = 10 ** (((pointerX - PAD.left) / (W - PAD.left - PAD.right)) * Math.log10(top))
  let i = 0
  for (let k = 1; k < n.length; k++)
    if (Math.abs(Math.log(n[k] / wanted)) < Math.abs(Math.log(n[i] / wanted))) i = k
  const cursorX = xOf(n[i], top)
  cursor.setAttribute('x1', String(cursorX))
  cursor.setAttribute('x2', String(cursorX))
  cursor.setAttribute('visibility', 'visible')
  label.hidden = false
  // data-dsr guarda un null como '' y un 0 como '0': solo lo vacío es "sin DSR".
  label.textContent = `N = ${n[i]} · DSR ${dsr[i] === '' ? '—' : dsrText(Number(dsr[i]))}`
  label.style.left = `${(cursorX / W) * box.width + 8}px`
}

/** Las comprobaciones de freeze para la prueba `t`: las que bloquean (✕), las que pasan (✓), los
 *  avisos de la familia (!) y las pruebas en curso (◷), y el comando para copiar si pasa todas. */
function checksPanel(f: TrialFamily, t: TrialRow): string {
  const item = (cls: string, glyph: string, help: string, text: string) =>
    `<li data-help="trials:${help}"><span class="sym ${cls}">${glyph}</span><span>${escapeHtml(text)}</span></li>`
  const checks = t.checks.map((c: FreezeCheck) =>
    c.passed ? item('ok', '✓', c.code, c.text) : item('bad', '✕', c.code, c.text),
  )
  const notes = f.warnings.map((w) => item('warn', '!', 'family_warning', w))
  if (inProgress(f) > 0)
    notes.push(
      item(
        'info',
        '◷',
        'in_progress',
        `${inProgress(f)} trials in progress count at freeze: M = ${f.m_at_freeze}`,
      ),
    )
  const action = t.command
    ? `<div class="cmd">${escapeHtml(t.command)}</div>
       <button data-copy="${escapeHtml(t.command)}" data-help="trials:copy_freeze">Copy freeze command</button>`
    : `<p class="note">${escapeHtml(noCommand(f, t))}</p>`
  return `<div class="panel trials-checks" data-help-side>
    <h3 data-help="trials:can">Freeze ${escapeHtml(params(t.params)) || escapeHtml(t.run_id)}?</h3>
    <ul>${checks.join('')}${notes.join('')}</ul>${action}
  </div>`
}

/** La tabla de pruebas, de mayor a menor Sharpe, y debajo las que están en curso. Vacía si no hay ni
 *  unas ni otras: una familia solo con papeles tiene la de ellos (papersTable). */
function table(f: TrialFamily, t: TrialRow | undefined): string {
  const pending = inProgress(f) > 0
  const columns = [
    ['', ''],
    ['Params', ''],
    ['Bar', ''],
    ['Status', ''],
    ['Sharpe', 'sharpe'],
    ['PSR', 'psr'],
    ['DSR', 'dsr_at_freeze'],
    ...(pending ? [[`DSR M=${f.m}`, 'dsr_results']] : []),
    ['Break N', 'break_n'],
    ['Min days', 'min_days'],
    ['Days', 'days'],
    ['Skew', 'skew'],
    ['Kurt', 'kurtosis'],
    ['Return', 'total_return'],
    ['Run', 'run'],
  ]
  const head = columns
    .map(([label, help]) => `<th${help ? ` data-help="trials:${help}"` : ''}>${label}</th>`)
    .join('')
  const rows = f.trials.map((r) => {
    const run = r.run_exists
      ? `<button class="link" data-open="${escapeHtml(r.run_id)}" title="Open in the charts">${escapeHtml(r.run_id)}</button>`
      : `<span class="muted" title="not in runs/">${escapeHtml(r.run_id)}</span>`
    const minDays = r.min_days === null ? r.min_days_text : num(Math.ceil(r.min_days), 0)
    return `<tr data-run="${escapeHtml(r.run_id)}" class="${r.run_id === t?.run_id ? 'sel' : ''}">
      <td>${rowMark(f, r)}</td><td class="l">${escapeHtml(params(r.params))}</td><td class="l">${escapeHtml(r.bar)}</td>
      <td class="l ${r.status === 'liquidated' ? 'bad' : ''}">${escapeHtml(r.status)}</td>
      <td>${num(r.sharpe, 2)}</td><td>${num(r.psr, 3)}</td>
      <td class="${r.freezable ? 'ok' : ''}">${dsrText(r.dsr_at_freeze)}</td>
      ${pending ? `<td class="muted">${dsrText(r.dsr)}</td>` : ''}
      <td>${escapeHtml(r.break_n_text)}</td><td>${escapeHtml(minDays)}</td><td>${num(r.days, 0)}</td>
      <td>${num(r.skew, 2)}</td><td>${num(r.kurtosis, 1)}</td><td>${pct(r.total_return)}</td>
      <td class="l">${run}</td></tr>`
  })
  // Debajo, sin cifras: el símbolo en la primera columna y el texto en todas las demás.
  const wide = columns.length - 1
  const unfinished = f.without_result.map(
    (w) =>
      `<tr class="pending"><td><span class="sym info">◷</span></td><td class="l" colspan="2">${escapeHtml(w.run_id)}</td>
        <td class="l" colspan="${wide - 2}" data-help="trials:in_progress">no result yet${w.launched_at ? `, launched ${escapeHtml(formatIso(w.launched_at))} UTC` : ''}: running, or its process died</td></tr>`,
  )
  if (f.planned)
    unfinished.push(
      `<tr class="pending"><td></td><td class="l" colspan="${wide}" data-help="trials:in_progress">${f.planned} planned in a sweep, not launched yet</td></tr>`,
    )
  if (f.failed)
    unfinished.push(
      `<tr class="pending"><td></td><td class="l" colspan="${wide}">${f.failed} ended in error or aborted (they do not count)</td></tr>`,
    )
  if (!rows.length && !unfinished.length) return ''
  return `<div class="table-box"><table class="trials-table"><thead><tr>${head}</tr></thead>
    <tbody>${rows.join('')}${unfinished.join('')}</tbody></table></div>`
}

/** Los papeles de la familia, en su tabla y debajo de la de pruebas: cuentan en M sin ser pruebas ni
 *  estar en curso, y nada de aquí se elige ni se congela. Con muchos, la tabla se desplaza dentro de
 *  su caja (style.css). */
function papersTable(f: TrialFamily): string {
  if (!f.papers.length) return ''
  const rows = f.papers.map(
    (p) => `<tr><td class="l">${escapeHtml(p.strategy)}</td><td class="l">${escapeHtml(p.bar)}</td>
      <td class="l">${escapeHtml(formatIso(p.launched_at))} UTC</td><td class="l id">${escapeHtml(p.run_id)}</td></tr>`,
  )
  return `<section class="trials-papers">
    <h3 data-help="trials:m">Papers (${f.papers.length})</h3>
    <p class="note">Each one counts in M from its launch, even if stopped or dead. A paper has no result here and is never frozen.</p>
    <div class="table-box"><table class="trials-table"><thead><tr>
      <th>Strategy</th><th>Bar</th><th>Launched</th><th>Paper</th></tr></thead>
      <tbody>${rows.join('')}</tbody></table></div>
  </section>`
}

/** Por qué no hay comando que copiar para la prueba `t`, y qué hacer. */
function noCommand(f: TrialFamily, t: TrialRow): string {
  if (t.frozen)
    return `Already frozen as ${t.frozen.name} (${t.frozen.id}): its incubation judges it.`
  if (t.freezable)
    return 'Its run id or the repo path has characters that are not safe to paste into a shell: run freeze by hand.'
  if (f.status.code === 'wait' && t.run_id === f.best)
    return 'Wait for the trials in progress, then look again.'
  return 'Fix the ✕ above first.'
}

/** La marca de una fila: ❄ una congelada (también si es la candidata), ★ la candidata, ! si la
 *  bloquea algo más que el DSR. */
function rowMark(f: TrialFamily, r: TrialRow): string {
  if (r.frozen)
    return `<span class="sym info" title="frozen as ${escapeHtml(`${r.frozen.name} (${r.frozen.id})`)}">❄</span>`
  if (r.run_id === f.best) return '<span class="sym ok" title="candidate">★</span>'
  if (r.checks.some((c) => !c.passed && c.code !== 'dsr'))
    return '<span class="sym warn" title="blocked by a check other than the DSR">!</span>'
  return ''
}
