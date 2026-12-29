// Lo que copia el ⧉ de cada panel (src/copytext.ts, Hd-24): el formato (líneas "Clave: valor" y
// tablas TSV con su cabecera), los números tal cual, sin formato, y qué lleva cada panel.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  COPY_CANDLES,
  cell,
  chartText,
  copiedNotice,
  dataText,
  equityText,
  runText,
  studiesParam,
  tradesText,
  trialsText,
  tsv,
  visibleCandles,
  withContextLine,
} = await import('../src/copytext.ts')
const { curveOf, shownFrom, withTpo, withVolumeProfile } = await import('../src/shown.ts')
const { configOf, copiedLines, DEFAULT_SETTINGS, STUDIES } = await import('../src/studies.ts')
const { tpoShown } = await import('../src/tpo.ts')
const { volumeShown } = await import('../src/vprofile.ts')
const { FORFEIT_LABEL, NOT_AVAILABLE } = await import('../src/tradesmodel.ts')

/** Lee lo copiado como lo leería un agente: las líneas de contexto (en orden, con repetidas) y
 *  cada tabla por su nombre, con su cabecera y sus filas (texto). */
function parse(text) {
  assert.ok(text.endsWith('\n'), 'acaba en un salto de línea')
  const [head, ...blocks] = text.slice(0, -1).split('\n\n')
  const context = head.split('\n').map((l) => {
    const at = l.indexOf(': ')
    assert.ok(at > 0, `línea de contexto sin "Clave: valor": ${l}`)
    return [l.slice(0, at), l.slice(at + 2)]
  })
  const tables = {}
  for (const block of blocks) {
    const [title, header, ...rows] = block.split('\n')
    assert.match(title, /^Table: /)
    const columns = header.split('\t')
    for (const r of rows) assert.equal(r.split('\t').length, columns.length, `fila de ${title}`)
    tables[title.slice(7)] = { header: columns, rows: rows.map((r) => r.split('\t')) }
  }
  return { context, get: (k) => context.find(([key]) => key === k)?.[1], tables }
}

/** La columna `name` de una tabla de `parse`, como texto. */
const column = (table, name) => {
  const k = table.header.indexOf(name)
  assert.ok(k >= 0, `sin la columna ${name}: ${table.header.join(' | ')}`)
  return table.rows.map((r) => r[k])
}

test('cells: numbers as the API gives them, missing values empty, text without tabs', () => {
  assert.equal(cell(63427.48), '63427.48')
  assert.equal(cell(0.059), '0.059')
  assert.equal(cell(1e-7), '1e-7')
  assert.equal(cell(12345678.9), '12345678.9')
  assert.equal(cell(-0.5), '-0.5')
  assert.equal(cell(null), '')
  assert.equal(cell(undefined), '')
  assert.equal(cell(Number.NaN), '')
  assert.equal(cell(true), 'true')
  assert.equal(cell('a\tb\nc'), 'a b c')
  // El mismo double que la API: leerlo da el número exacto.
  for (const x of [0.1 + 0.2, 1 / 3, 63427.48000000001, 2 ** -40]) assert.equal(Number(cell(x)), x)
})

test('the text: context lines, then each table after a blank line with its title and header', () => {
  const text = tsv(
    [
      ['Panel', 'Test'],
      ['Empty', ''],
      ['Missing', null],
      ['Rows', 2],
    ],
    [
      {
        name: 'One',
        header: ['a', 'b (USDC)'],
        rows: [
          [1, 'x'],
          [2.5, null],
        ],
      },
      { name: 'Two', header: ['c'], rows: [] },
    ],
  )
  assert.equal(
    text,
    'Panel: Test\nRows: 2\n\nTable: One\na\tb (USDC)\n1\tx\n2.5\t\n\nTable: Two\nc\n',
  )
  const parsed = parse(text)
  assert.deepEqual(parsed.tables.One.rows, [
    ['1', 'x'],
    ['2.5', ''],
  ])
  assert.deepEqual(parsed.tables.Two.rows, [])
  assert.equal(copiedNotice({ text, rows: 1 }), 'Copied 1 row')
  assert.equal(
    copiedNotice({ text, rows: 5000, note: 'last 5000 of 6000 candles in view' }),
    'Copied 5000 rows (last 5000 of 6000 candles in view)',
  )
})

test('studies= for the factory indicators is the API default, in its order', () => {
  // El DEFAULT de panel/studies.py, que la API calcula con `studies=default`.
  const python = readFileSync(
    new URL('../../src/cayiforge/panel/studies.py', import.meta.url),
    'utf8',
  )
  const fromPython = /^DEFAULT = "([^"]+)"/m.exec(python)?.[1]
  assert.equal(studiesParam(STUDIES), fromPython)
  // Los ocultos (👁) no van: tampoco van en las columnas.
  const hidden = configOf({
    ...DEFAULT_SETTINGS,
    bollingerMult: 2.5,
    hidden: { ...DEFAULT_SETTINGS.hidden, volume: true },
  })
  assert.equal(studiesParam(hidden), 'ema:20,ema:50,bb:20:2.5,percent_b:20:2')
  assert.equal(
    studiesParam(
      configOf({
        ...DEFAULT_SETTINGS,
        ema: false,
        bollinger: false,
        volume: false,
        percentB: false,
      }),
    ),
    '',
  )
})

const HOUR = 3600
const T0 = Date.UTC(2026, 0, 5) / 1000

/** Unos datos de /chart inventados, con `n` velas de 1h, dos fills en la vela 3, un hueco antes de
 *  la 5, una parada del grid en la 6 y una curva. */
function chartData(n) {
  const time = Array.from({ length: n }, (_, i) => T0 + i * HOUR)
  const close = time.map((_, i) => 100 + Math.sin(i) * 3 + i * 0.01)
  return {
    tf: '1h',
    instrument: 'BTCUSDT-PERP.BINANCE',
    quote_currency: 'USDT',
    candles: {
      time,
      open: close.map((c) => c - 0.5),
      high: close.map((c) => c + 1.25),
      low: close.map((c) => c - 1.75),
      close,
      volume: close.map((_, i) => 10 + (i % 7)),
    },
    series: {
      equity: close.map((c) => 1000 + c / 7),
      liq_distance_worst: close.map((_, i) => (i === 2 ? null : 0.25 + i / 1e4)),
      hold_equity: close.map((c) => c * 10),
    },
    fills: {
      time: [T0 + 3 * HOUR, T0 + 3 * HOUR],
      fill: [1, 0],
      ts_event: [(T0 + 3 * HOUR + 900) * 1000, (T0 + 3 * HOUR + 60) * 1000],
      order_side: ['SELL', 'BUY'],
      quantity: [0.001, 0.002],
      price: [101.25, 99.5],
    },
    levels: [95, 100, 105],
    events: [
      {
        kind: 'stop',
        time: T0 + 6 * HOUR,
        ts: (T0 + 6 * HOUR + 30) * 1000,
        fills: [],
        fill: null,
        price: null,
        reason: 'out_of_range',
        detail: null,
        first: true,
      },
    ],
    gaps: { time: [T0 + 5 * HOUR], missing: [2] },
    warnings: [],
    warmup: {
      time: Array.from({ length: 60 }, (_, i) => T0 - (60 - i) * HOUR),
      close: Array.from({ length: 60 }, (_, i) => 98 + (i % 5)),
      volume: Array.from({ length: 60 }, (_, i) => 9 + (i % 3)),
    },
    reconstructed: { start: [], end: [] },
  }
}

const CURVE = ['equity', 'liq_distance_worst', 'hold_equity']
const chartState = (extra = {}) => ({
  name: 'Chart 2',
  id: 'price-2',
  wanted: '1h',
  visible: null,
  layout: '2-columns',
  log: true,
  auto: false,
  legend: { collapsed: true, automatic: true, alert: null },
  levels: [95, 100, 105],
  reasonLabel: (code) => (code === 'out_of_range' ? 'Out of range' : null),
  warnings: [],
  ...extra,
})

test('Chart: the Legend line says how it is and, in words, the worst alert of its candle', () => {
  const view = shownFrom('run-1', '1h', curveOf(CURVE), chartData(5), STUDIES)
  const line = (legend) => parse(chartText(view, chartState({ legend })).text).get('Legend')
  assert.equal(line({ collapsed: true, automatic: true, alert: null }), 'collapsed (automatic)')
  const time = T0 + HOUR
  assert.equal(
    line({ collapsed: false, automatic: false, alert: { kind: 'liquidation', time } }),
    'open (chosen); alert: liquidation in the candle 2026-01-05T01:00:00Z',
  )
  const said = (kind) => line({ collapsed: true, automatic: true, alert: { kind, time } })
  assert.match(said('stop'), /; alert: grid stop in the candle /)
  assert.match(said('data'), /; alert: data note in the candle /)
})

test('Chart: the candles in view, each indicator by its Alt+C name, fills, marks and levels', () => {
  const data = chartData(40)
  const view = shownFrom('run-1', '1h', curveOf(CURVE), data, STUDIES)
  const visible = [T0 + 2 * HOUR, T0 + 30 * HOUR]
  const copied = chartText(view, chartState({ visible }))
  const p = parse(copied.text)
  assert.equal(p.get('Panel'), 'Chart 2 (price-2)')
  assert.equal(p.get('Run'), 'run-1')
  assert.equal(p.get('Timeframe'), '1h')
  assert.equal(p.get('Chosen timeframe'), undefined)
  assert.equal(p.get('View'), '2026-01-05T02:00:00Z to 2026-01-06T06:00:00Z (candle open, UTC)')
  assert.equal(p.get('Candles'), '29 in view of 40')
  assert.equal(
    p.get('Indicators'),
    'EMA 20, EMA 50, BB 20 2.0, Volume EMA 5, Volume EMA 10, %B 20 2.0',
  )
  assert.equal(p.get('Price scale'), 'log, manual')
  assert.equal(p.get('Multi Chart'), '2-columns')
  assert.match(
    p.get('API'),
    /chart\?tf=1h&studies=ema:20,ema:50,bb:20:2,volume_ema:5,volume_ema:10,percent_b:20:2 /,
  )
  assert.equal(copied.rows, 29)
  const candles = p.tables.Candles
  assert.deepEqual(column(candles, 'time (s)').map(Number), data.candles.time.slice(2, 31))
  for (const field of ['open', 'high', 'low', 'close'])
    assert.deepEqual(
      column(candles, `${field} (USDT)`).map(Number),
      data.candles[field].slice(2, 31),
    )
  assert.deepEqual(column(candles, 'volume (BTC)').map(Number), data.candles.volume.slice(2, 31))
  // Cada indicador, lo mismo que copia Alt+C de esa vela, número a número, con su unidad en la
  // cabecera: los de precio, en la moneda de cotización; las medias del volumen, en BTC; el %B,
  // sin ella.
  const units = { 'EMA 20': ' (USDT)', 'Volume EMA 5': ' (BTC)', '%B 20 2.0': '' }
  for (const [name, unit] of Object.entries(units))
    assert.ok(candles.header.includes(`${name}${unit}`), name)
  const headerOf = (name) => candles.header.find((h) => h === name || h.startsWith(`${name} (`))
  for (let k = 0; k < 29; k++) {
    const i = k + 2
    for (const line of copiedLines(view.studies, i)) {
      const [name, value] = line.split(': ')
      const at = candles.header.indexOf(headerOf(name))
      assert.equal(candles.rows[k][at], value, `${name} en la vela ${i}`)
    }
  }
  // La vela 3 tiene dos fills; la 5, un hueco de dos velas antes; la 6, la parada.
  assert.equal(column(candles, 'fills')[1], '2')
  assert.equal(column(candles, 'gap before (missing candles)')[3], '2')
  assert.equal(column(candles, 'gap before (missing candles)')[2], '')
  assert.equal(column(candles, 'marks')[4], 'Grid stopped: Out of range, no position to close')
  assert.deepEqual(column(candles, 'reconstructed').slice(0, 2), ['false', 'false'])
  // Los fills de esas velas, en el orden en que pasaron, con los campos de /chart.
  const fills = p.tables.Fills
  assert.deepEqual(column(fills, 'fill'), ['0', '1'])
  assert.deepEqual(column(fills, 'price (USDT)').map(Number), [99.5, 101.25])
  assert.deepEqual(column(fills, 'ts_event (ms)').map(Number), [
    (T0 + 3 * HOUR + 60) * 1000,
    (T0 + 3 * HOUR + 900) * 1000,
  ])
  assert.equal(column(fills, 'ts_event (UTC)')[0], '2026-01-05T03:01:00Z')
  assert.deepEqual(column(p.tables.Marks, 'kind'), ['stop'])
  assert.deepEqual(column(p.tables.Marks, 'reason'), ['out_of_range'])
  assert.deepEqual(column(p.tables['Grid levels'], 'price (USDT)'), ['95', '100', '105'])
  assert.equal(p.get('Instrument'), 'BTCUSDT-PERP.BINANCE (prices in USDT, its quote currency)')
  // Sin TPO ni perfil de volumen a la vista, sin su bloque.
  assert.ok(!Object.keys(p.tables).some((t) => t.startsWith('TPO')))
})

test('Chart: hidden indicators and marks do not go; a chart showing another timeframe says so', () => {
  const settings = {
    ...DEFAULT_SETTINGS,
    hidden: { ...DEFAULT_SETTINGS.hidden, bollinger: true, marks: true },
  }
  const view = shownFrom('run-1', '1h', [], chartData(10), configOf(settings))
  const p = parse(chartText(view, chartState({ wanted: '1m', levels: [] })).text)
  assert.ok(!p.tables.Candles.header.some((h) => h.startsWith('BB ')))
  assert.ok(p.tables.Candles.header.includes('%B 20 2.0'))
  assert.equal(p.get('Hidden indicators'), 'BB 20 2.0, Marks')
  assert.ok(!p.tables.Candles.header.includes('marks'))
  assert.equal(p.tables.Marks, undefined)
  assert.equal(p.tables['Grid levels'], undefined)
  assert.equal(p.get('Chosen timeframe'), '1m (too many candles for this run)')
  assert.equal(p.get('Candles'), '10 in view of 10')
})

test('Chart: more candles than the cap copies the last ones and says so', () => {
  const n = COPY_CANDLES + 7
  const view = shownFrom('run-1', '1h', [], chartData(n), STUDIES)
  assert.deepEqual(visibleCandles(view, null, 3).indices, [n - 3, n - 2, n - 1])
  const copied = chartText(view, chartState())
  const p = parse(copied.text)
  assert.equal(copied.rows, COPY_CANDLES)
  assert.equal(copied.note, `last ${COPY_CANDLES} of ${n} candles in view`)
  assert.equal(p.get('Candles'), `last ${COPY_CANDLES} of ${n} in view (capped at ${COPY_CANDLES})`)
  assert.equal(Number(column(p.tables.Candles, 'time (s)')[0]), T0 + 7 * HOUR)
})

test('Chart: the TPO in view goes in its own block, with its fields and its POC and VA', () => {
  const config = configOf({ ...DEFAULT_SETTINGS, tpo: true })
  const base = shownFrom('run-1', '1h', [], chartData(48), config)
  const day = 24 * HOUR
  const profile = (start, cut, missing, joined) => ({
    start,
    end: start + day,
    row: 20,
    base: 4,
    rows: 3,
    poc: 1,
    val: 0,
    vah: 2,
    open_row: 0,
    close_row: 2,
    slots: 48,
    cut,
    missing,
    marks: { slot: [], low: [], high: [] },
    joined,
    ib: null,
    singles: [],
    tails: { sell: null, buy: null },
  })
  const tpo = tpoShown(
    {
      instrument: 'X',
      period: 'day',
      source: '30m',
      first: T0,
      end: T0 + 2 * day,
      profiles: [profile(T0, false, 0, []), profile(T0 + day, true, 3, [T0 + day])],
      pocs: { start: [], end: [], price: [], row: [], touched: [] },
      warnings: [],
    },
    'k',
  )
  const view = withTpo(base, tpo)
  // Solo la segunda mitad a la vista: solo su perfil.
  const p = parse(chartText(view, chartState({ visible: [T0 + day, T0 + 2 * day] })).text)
  const block = p.tables['TPO (day, row auto)']
  assert.ok(block)
  assert.deepEqual(column(block, 'start (s)').map(Number), [T0 + day])
  assert.deepEqual(column(block, 'row (USDT)').map(Number), [20])
  assert.deepEqual(column(block, 'POC (USDT)').map(Number), [(4 + 1) * 20])
  assert.deepEqual(column(block, 'VA low (USDT)').map(Number), [4 * 20])
  assert.deepEqual(column(block, 'VA high (USDT)').map(Number), [(4 + 2 + 1) * 20])
  assert.deepEqual(column(block, 'cut'), ['true'])
  assert.deepEqual(column(block, 'missing'), ['3'])
  assert.deepEqual(column(block, 'joined (s)'), [String(T0 + day)])
  // Y en cada vela, el POC y la VA de su perfil, como Alt+C.
  assert.ok(p.tables.Candles.header.includes('TPO POC (USDT)'))
  assert.equal(column(p.tables.Candles, 'TPO VA high (USDT)')[0], String(140))
})

test('Equity: the curve in view, one row per candle, by its /chart column with its unit', () => {
  const data = chartData(12)
  const view = shownFrom('run-1', '1h', curveOf(CURVE), data, STUDIES)
  const copied = equityText(view, [T0 + HOUR, T0 + 4 * HOUR], { log: true, auto: true })
  const p = parse(copied.text)
  const t = p.tables.Equity
  assert.deepEqual(t.header, [
    'time (UTC, open)',
    'time (s)',
    'equity (USDC)',
    'liq_distance_worst (fraction)',
    'hold_equity (USDC)',
    'stop',
    'gap before (missing candles)',
    'reconstructed',
  ])
  assert.equal(copied.rows, 4)
  assert.deepEqual(column(t, 'equity (USDC)').map(Number), data.series.equity.slice(1, 5))
  // Un hueco de la curva, vacío.
  assert.equal(column(t, 'liq_distance_worst (fraction)')[1], '')
  assert.equal(p.get('Timeframe'), "1h (the main chart's)")
  assert.match(
    p.get('Lines'),
    /^equity = equity; liq_distance_worst = liq\. distance \(worst price\)/,
  )
  assert.match(p.get('API'), /series=equity,liq_distance_worst,hold_equity /)
})

test('Equity: also what it paints on each candle, as the price: the stop, the gaps, rebuilt', () => {
  const data = { ...chartData(12), reconstructed: { start: [T0 + 7 * HOUR], end: [T0 + 8 * HOUR] } }
  // Un run de 1m: solo entonces se marcan sus velas reconstruidas (reconstructedCandles).
  const view = shownFrom('run-1', '1h', curveOf(CURVE), data, STUDIES, '1m')
  const t = parse(equityText(view, null, { log: false, auto: true }).text).tables.Equity
  const at = (time) => t.rows[column(t, 'time (s)').indexOf(String(time))]
  const cellOf = (time, name) => at(time)[t.header.indexOf(name)]
  // La raya de la parada, en la vela 6; el hueco de dos velas, antes de la 5; reconstruidas, la 7 y
  // la 8: lo mismo que pinta drawEquity (setStops, setGaps, setReconstructed).
  assert.deepEqual(
    column(t, 'stop').flatMap((v, i) => (v === 'true' ? [i] : [])),
    [column(t, 'time (s)').indexOf(String(T0 + 6 * HOUR))],
  )
  assert.equal(cellOf(T0 + 5 * HOUR, 'gap before (missing candles)'), '2')
  assert.equal(cellOf(T0 + 6 * HOUR, 'gap before (missing candles)'), '')
  assert.deepEqual(
    column(t, 'reconstructed').flatMap((v, i) => (v === 'true' ? [column(t, 'time (s)')[i]] : [])),
    [String(T0 + 7 * HOUR), String(T0 + 8 * HOUR)],
  )
  // Con las marcas ocultas (👁), la raya no se pinta, y la columna no va.
  const hidden = configOf({
    ...DEFAULT_SETTINGS,
    hidden: { ...DEFAULT_SETTINGS.hidden, marks: true },
  })
  const noMarks = shownFrom('run-1', '1h', curveOf(CURVE), data, hidden, '1m')
  const header = parse(equityText(noMarks, null, { log: false, auto: true }).text).tables.Equity
    .header
  assert.ok(!header.includes('stop'))
  assert.ok(header.includes('reconstructed'))
})

/** Un reparto de grid con tres lotes, uno liquidado, y un ciclo. */
const gridSource = (summary) => ({
  kind: 'grid',
  grid: {
    cycles: {
      opened: [1000],
      closed_at: [61000],
      side: ['long'],
      quantity: [0.001],
      entry_px: [100],
      exit_px: [101],
      commissions: [0.01],
      net_pnl: [0.99],
      entry_fill: [0],
      exit_fill: [1],
    },
    lots: {
      opened: [2000, 3000, 4000],
      closed_at: [5000, null, 9000],
      side: ['long', 'short', 'long'],
      quantity: [0.001, 0.002, 0.003],
      entry_px: [100, 102, 98],
      exit_px: [99, null, 90],
      commissions: [0.01, 0.02, 0.03],
      net_pnl: [-1.01, 0.5, -24.03],
      entry_fill: [2, 3, 4],
      exit_fill: [5, null, 6],
      level: [1, 2, 3],
      exit: ['stop', 'open', 'liquidation'],
    },
    summary,
  },
})

test('Trades: the whole table in the order and with the filter of the view, and the totals', () => {
  const source = gridSource({
    grid_profit: 0.99,
    inventory_pnl: -24.54,
    liquidation_loss: -30,
    forfeit: 5.97,
    grid_breakdown_check: 'ok',
    status: 'ok',
    reason: null,
  })
  // Los largos, por Net PnL de menor a mayor: el liquidado (2) y luego el del stop (0).
  const copied = tradesText({
    runId: 'run-g',
    quote: 'USDT',
    source,
    view: 'lots',
    filters: { side: 'long', exit: 'all' },
    sort: { key: 'net', dir: 1 },
    order: [2, 0],
  })
  const p = parse(copied.text)
  assert.equal(copied.rows, 2)
  assert.equal(p.get('View'), 'Unpaired lots (lots)')
  assert.equal(p.get('Prices in'), 'USDT')
  assert.equal(p.get('Filter'), 'side=long, exit=all')
  assert.equal(p.get('Sort'), 'Net PnL (net), ascending')
  assert.equal(p.get('Rows'), '2 of 3 (filtered)')
  assert.match(p.get('API'), /trades\?view=lots&side=long&exit=all /)
  const rows = p.tables['Unpaired lots']
  assert.deepEqual(rows.header, [
    '#',
    'side',
    'level',
    'opened (UTC)',
    'opened (ms)',
    'closed_at (UTC)',
    'closed_at (ms)',
    'duration (ms)',
    'quantity (BTC)',
    'entry_px (USDT)',
    'exit_px (USDT)',
    'exit',
    'commissions (USDC)',
    'net_pnl (USDC)',
  ])
  assert.deepEqual(column(rows, '#'), ['3', '1'])
  assert.deepEqual(column(rows, 'net_pnl (USDC)').map(Number), [-24.03, -1.01])
  assert.deepEqual(column(rows, 'duration (ms)').map(Number), [5000, 3000])
  assert.deepEqual(column(rows, 'opened (UTC)'), ['1970-01-01T00:00:04Z', '1970-01-01T00:00:02Z'])
  const totals = p.tables.Totals
  assert.deepEqual(column(totals, 'label'), [
    'Inventory PnL',
    'Liquidation loss',
    FORFEIT_LABEL,
    'Filtered net PnL',
  ])
  assert.deepEqual(column(totals, 'value').map(Number), [-24.54, -30, 5.97, -24.03 + -1.01])
  assert.deepEqual(column(totals, 'metric'), ['inventory_pnl', 'liquidation_loss', '', ''])
})

test('Trades: a breakdown that does not add up says "not available" with its reason, and why', () => {
  const source = gridSource({
    grid_profit: NOT_AVAILABLE,
    inventory_pnl: NOT_AVAILABLE,
    grid_breakdown_check: 'x',
    status: 'does not add up',
    reason: 'off by 3 USDC',
  })
  const p = parse(
    tradesText({
      runId: 'run-g',
      quote: 'USDT',
      source,
      view: 'cycles',
      filters: { side: 'all', exit: 'all' },
      sort: { key: 'closed', dir: -1 },
      order: [0],
    }).text,
  )
  assert.deepEqual(p.tables.Totals.rows, [
    ['Grid profit', 'grid_profit', NOT_AVAILABLE, '', 'off by 3 USDC'],
  ])
  assert.equal(p.get('Notice'), "These rows do not add up to the run's result")
  assert.equal(p.get('Sort'), 'Closed (closed), descending')
  assert.equal(p.get('Rows'), '1 of 1')
})

test('Trades: Position history carries its net_return, funding and excursions', () => {
  const source = {
    kind: 'positions',
    table: {
      opened: [1000, 2000],
      closed_at: [1500, null],
      side: ['long', 'short'],
      liquidated: [false, true],
      quantity: [1, 2],
      entry_px: [10, 20],
      exit_px: [11, null],
      net_pnl: [0.9, -3],
      net_return: [0.09, -0.075],
      funding: [0.01, -0.02],
      commissions: [0.1, 0.2],
      slippage: [0, 0.01],
      mae: [-0.5, -4],
      mfe: [1.1, 0.2],
    },
    openPositions: 1,
    metrics: { net_pnl: -2.1, funding: -0.01 },
  }
  const p = parse(
    tradesText({
      runId: 'run-s',
      quote: 'USDT',
      source,
      view: 'positions',
      filters: { side: 'all', exit: 'all' },
      sort: { key: 'closed', dir: -1 },
      order: [1, 0],
    }).text,
  )
  const rows = p.tables['Position history']
  assert.ok(!rows.header.includes('duration (ms)'))
  assert.deepEqual(column(rows, 'net_return (fraction)').map(Number), [-0.075, 0.09])
  assert.deepEqual(column(rows, 'liquidated'), ['true', 'false'])
  assert.deepEqual(column(rows, 'mfe (USDC)').map(Number), [0.2, 1.1])
  assert.deepEqual(column(rows, 'closed_at (ms)'), ['', '1500'])
  assert.deepEqual(column(p.tables.Totals, 'value').map(Number), [-2.1, -0.01])
  assert.equal(p.get('Notice'), '1 open position: the rows do not add up to Net PnL')
})

test('Run: every figure with its label and its unit, the whole config and the warnings', () => {
  const metrics = {
    total_return: { group: 'Period', label: 'Total return', kind: 'pct', unit: '%', scale: 100 },
    net_pnl: { group: 'PnL', label: 'Net PnL', kind: 'usdc', unit: 'USDC', scale: 1 },
    trades: { group: 'Trades', label: 'Trades', kind: 'int', unit: '', scale: 1 },
  }
  const detail = {
    run: {
      warnings: ['an old one', { code: 'short', text: 'Short data' }],
      git: { commit: 'abcdef0123456789', dirty: false },
      versions: { nautilus_trader: '1.231.0', python: '3.13.1' },
    },
    config: {
      data: {
        instrument: 'BTC',
        bar: '1h',
        start: '2026-01-01T00:00:00Z',
        end: '2026-02-01T00:00:00Z',
      },
      strategy: {
        path: 'cayiforge.strategies.sma:SmaCross',
        params: { fast: 10, slow: 30, list: [1, 2] },
      },
      account: { leverage: 2, margin_mode: 'isolated' },
    },
    metrics: { total_return: 0.059, net_pnl: 59.1, trades: 12, mystery: 'x' },
    tables: {},
    open_positions: 0,
    provenance: {
      simulator_changes: [],
      simulator_untracked: [],
      warnings: [{ code: 'dirty', text: 'Uncommitted', severe: true }],
    },
  }
  const provenance = { commit: { label: 'Commit' }, dirty: { label: 'Uncommitted changes' } }
  const copied = runText('run-s', detail, [], { metrics, provenance, reasonLabel: () => null })
  const p = parse(copied.text)
  assert.equal(copied.rows, 4)
  assert.deepEqual(p.tables.Metrics.rows, [
    ['Period', 'total_return', 'Total return', '0.059', 'fraction'],
    ['PnL', 'net_pnl', 'Net PnL', '59.1', 'USDC'],
    ['Trades', 'trades', 'Trades', '12', ''],
    ['Other', 'mystery', 'mystery', 'x', ''],
  ])
  assert.deepEqual(Object.fromEntries(p.tables.Config.rows), {
    'data.instrument': 'BTC',
    'data.bar': '1h',
    'data.start': '2026-01-01T00:00:00Z',
    'data.end': '2026-02-01T00:00:00Z',
    'strategy.path': 'cayiforge.strategies.sma:SmaCross',
    'strategy.params.fast': '10',
    'strategy.params.slow': '30',
    'strategy.params.list': '[1,2]',
    'account.leverage': '2',
    'account.margin_mode': 'isolated',
  })
  assert.deepEqual(p.tables.Provenance.rows, [
    ['commit', 'Commit', 'abcdef0123456789'],
    ['dirty', 'Uncommitted changes', 'false'],
  ])
  assert.equal(p.get('Strategy'), 'SmaCross')
  assert.equal(p.get('Execution bar'), '1h (not in this config: its bar)')
  assert.deepEqual(
    p.context.filter(([k]) => k === 'Warning').map(([, v]) => v),
    ['an old one', 'Short data (short)'],
  )
  assert.equal(p.get('Provenance warning'), 'Uncommitted (dirty, severe)')
  assert.equal(p.get('Liquidation'), undefined)
  // La moneda de sus precios, la de la API; sin ella (un servidor de antes), "quote", nunca "$".
  assert.equal(p.get('Quote currency'), 'quote')
  const usdt = parse(
    runText('run-s', { ...detail, quote_currency: 'USDT' }, [], {
      metrics,
      provenance,
      reasonLabel: () => null,
    }).text,
  )
  assert.equal(usdt.get('Quote currency'), 'USDT')
})

test('Trials: the families, the whole table of the family in view in its order, its checks', () => {
  const trial = (run_id, sharpe, extra = {}) => ({
    key: run_id,
    run_id,
    run_exists: true,
    bar: '1h',
    params: { slow: 30, fast: 10 },
    status: 'ok',
    sharpe,
    psr: 0.9,
    dsr: 0.5,
    dsr_at_freeze: 0.4,
    break_n: 3,
    break_n_text: '3',
    min_days: null,
    min_days_text: 'n/c',
    days: 300,
    skew: -0.1,
    kurtosis: 4.2,
    total_return: 0.12,
    frozen: null,
    checks: [{ code: 'dsr', passed: false, text: 'DSR below 0.95' }],
    freezable: false,
    command: null,
    curve: null,
    ...extra,
  })
  const family = (name, trials) => ({
    name,
    strategies: ['sma'],
    bars: ['1h'],
    m: 2,
    m_at_freeze: 3,
    m_all: 5,
    var_annual: 0.25,
    sr0_annual: 0.7,
    effective_n: null,
    effective_n_missing: 'one trial',
    without_result: [{ run_id: 'run-x', launched_at: '2026-12-01T00:00:00Z' }],
    papers: [],
    planned: 0,
    failed: 1,
    warnings: ['M < 5'],
    best: trials[0].run_id,
    status: { code: 'wait', text: 'wait: 1 in progress' },
    trials,
  })
  const data = {
    registry: { path: '/r/trials', exists: true, common: true, problems: [], checks: [] },
    checkout: null,
    bar: 0.95,
    m_all: 5,
    families: [
      family('a', [trial('run-a', 1.2)]),
      family('b', [trial('run-b1', 2), trial('run-b2', 1)]),
    ],
    frozen: [],
  }
  const copied = trialsText({ data, family: 'b', selected: 'run-b2' })
  const p = parse(copied.text)
  assert.equal(copied.rows, 2)
  assert.equal(p.get('Family'), 'b')
  assert.equal(p.get('Selected trial'), 'run-b2')
  assert.equal(p.get('N^'), 'n/c: one trial')
  assert.deepEqual(column(p.tables.Families, 'name'), ['a', 'b'])
  const table = p.tables['Trials of b']
  assert.deepEqual(column(table, 'run_id'), ['run-b1', 'run-b2'])
  assert.deepEqual(column(table, 'mark'), ['candidate', ''])
  assert.deepEqual(column(table, 'params'), ['fast=10 slow=30', 'fast=10 slow=30'])
  assert.deepEqual(column(table, 'total_return (fraction)'), ['0.12', '0.12'])
  assert.deepEqual(p.tables['Freeze checks of run-b2'].rows, [['dsr', 'false', 'DSR below 0.95']])
  assert.deepEqual(p.tables['In progress'].rows, [['run-x', '2026-12-01T00:00:00Z']])
  // Sin papeles, su cuenta a cero y su tabla, vacía.
  assert.equal(p.get('Papers in M (never frozen)'), '0')
  assert.deepEqual(p.tables.Papers.rows, [])
  assert.deepEqual(p.tables.Frozen.rows, [])
  // Sin Sharpe, sin curva: su tabla, vacía.
  assert.deepEqual(p.tables['DSR curve of run-b2'].rows, [])
})

test('Trials: the DSR curve of the chosen trial, and of the frozen ones their attempts and how to recover them', () => {
  const curve = { n: [1, 2, 5, 10], dsr: [0.99, 0.97, null, 0] }
  const row = {
    key: 'k',
    run_id: 'run-c',
    run_exists: true,
    bar: '1h',
    params: {},
    status: 'ok',
    sharpe: 1,
    psr: 0.9,
    dsr: 0.5,
    dsr_at_freeze: 0.4,
    break_n: 3,
    break_n_text: '3',
    min_days: null,
    min_days_text: 'n/c',
    days: 300,
    skew: 0,
    kurtosis: 3,
    total_return: 0.1,
    frozen: null,
    checks: [],
    freezable: false,
    command: null,
    curve,
  }
  const data = {
    registry: { path: '/r/trials', exists: true, common: true, problems: [], checks: [] },
    checkout: null,
    bar: 0.95,
    m_all: 1,
    families: [
      {
        name: 'c',
        strategies: ['sma'],
        bars: ['1h'],
        m: 1,
        m_at_freeze: 1,
        m_all: 1,
        var_annual: 0,
        sr0_annual: 0,
        effective_n: 1,
        effective_n_missing: null,
        without_result: [],
        papers: [],
        planned: 0,
        failed: 0,
        warnings: [],
        best: 'run-c',
        status: { code: 'cannot', text: 'cannot' },
        trials: [row],
      },
    ],
    frozen: [
      {
        id: 'f-1',
        name: 'one',
        file: '/r/frozen/f-1.json',
        family: 'c',
        run_id: 'run-c',
        orphan: true,
        unsure: null,
        recover: 'uv run cayiforge freeze --recover f-1',
        no_recover: null,
        attempts_text: '2nd attempt · the 1st ended with no verdict (void) at -12.03% (2027-07-07)',
      },
      {
        id: 'f-2',
        name: 'two',
        file: '/r/frozen/f-2.json',
        orphan: true,
        recover: null,
        no_recover: 'its file has no id',
      },
      { id: 'f-3', file: '/r/frozen/f-3.json', orphan: null, unsure: 'another registry' },
      { id: 'f-4', file: '/r/frozen/f-4.json', error: 'not JSON' },
    ],
  }
  const p = parse(trialsText({ data, family: 'c', selected: null }).text)
  const t = p.tables['DSR curve of run-c']
  assert.deepEqual(t.header, ['n', 'dsr'])
  assert.deepEqual(t.rows, [
    ['1', '0.99'],
    ['2', '0.97'],
    ['5', ''],
    ['10', '0'],
  ])
  const frozen = p.tables.Frozen
  assert.deepEqual(column(frozen, 'recover'), ['uv run cayiforge freeze --recover f-1', '', '', ''])
  assert.deepEqual(column(frozen, 'no_recover'), ['', 'its file has no id', '', ''])
  assert.deepEqual(column(frozen, 'unsure'), ['', '', 'another registry', ''])
  assert.deepEqual(
    column(frozen, 'file'),
    ['f-1', 'f-2', 'f-3', 'f-4'].map((id) => `/r/frozen/${id}.json`),
  )
  assert.deepEqual(column(frozen, 'error'), ['', '', '', 'not JSON'])
  // La frase de un segundo intento (Inc-10), la que enseña la lista; vacía en un primer intento.
  assert.deepEqual(column(frozen, 'attempts_text'), [
    '2nd attempt · the 1st ended with no verdict (void) at -12.03% (2027-07-07)',
    '',
    '',
    '',
  ])
})

test('Trials: the papers of a family, apart from its trials, and how many of M they are', () => {
  const paper = (n) => ({
    run_id: `paper-${n}`,
    launched_at: `2026-12-0${n}T09:00:00+00:00`,
    strategy: 'cayiforge.strategies.sma_cross:SmaCross',
    bar: '4h',
  })
  const base = {
    strategies: [],
    bars: [],
    m_at_freeze: 2,
    m_all: 5,
    var_annual: 0,
    sr0_annual: 0,
    effective_n: null,
    effective_n_missing: 'no trials',
    without_result: [],
    planned: 0,
    failed: 0,
    warnings: [],
    best: null,
    status: { code: 'cannot', text: 'No trials with a result' },
    trials: [],
  }
  const row = {
    run_id: 'run-d',
    params: {},
    checks: [],
    curve: null,
    frozen: null,
    dsr_at_freeze: 0.4,
  }
  const mixed = {
    ...base,
    name: 'mixed',
    strategies: ['sma'],
    bars: ['1h'],
    m: 3,
    papers: [paper(1), paper(2)],
    best: 'run-d',
    status: { code: 'cannot', text: 'Cannot freeze' },
    trials: [row],
  }
  const data = {
    registry: { path: '/r/trials', exists: true, common: true, problems: [], checks: [] },
    checkout: null,
    bar: 0.95,
    m_all: 5,
    families: [mixed, { ...base, name: 'only', m: 2, papers: [paper(3), paper(4)] }],
    frozen: [],
  }
  const inMixed = trialsText({ data, family: 'mixed', selected: null })
  const m = parse(inMixed.text)
  assert.equal(inMixed.rows, 1)
  assert.deepEqual(
    ['M', 'Trials in M', 'Papers in M (never frozen)', 'Status', 'Strategies', 'Bars'].map((k) =>
      m.get(k),
    ),
    ['3', '1', '2', 'cannot: Cannot freeze', 'sma', '1h'],
  )
  assert.deepEqual(column(m.tables.Families, 'm'), ['3', '2'])
  assert.deepEqual(column(m.tables.Families, 'papers in m'), ['2', '2'])
  // Las barras, las que enseña la lista: en la que solo tiene papeles, las de ellos.
  assert.deepEqual(column(m.tables.Families, 'bars'), ['1h', '4h'])
  assert.deepEqual(m.tables.Papers.header, ['run_id', 'launched_at', 'strategy', 'bar'])
  assert.deepEqual(m.tables.Papers.rows, [paper(1), paper(2)].map(Object.values))
  // Ni entre las pruebas ni en curso.
  assert.deepEqual(column(m.tables['Trials of mixed'], 'run_id'), ['run-d'])
  assert.deepEqual(m.tables['In progress'].rows, [])

  // Una familia solo con papeles: qué corre lo dicen ellos, y que no hay nada que congelar.
  const inOnly = trialsText({ data, family: 'only', selected: null })
  const o = parse(inOnly.text)
  assert.equal(inOnly.rows, 2)
  assert.equal(o.get('Status'), 'cannot: No trials with a result: 2 papers, never frozen')
  assert.equal(o.get('Strategies'), 'cayiforge.strategies.sma_cross:SmaCross')
  assert.equal(o.get('Bars'), '4h')
  assert.equal(o.get('Selected trial'), undefined)
  assert.deepEqual(o.tables['Trials of only'].rows, [])
  assert.deepEqual(column(o.tables.Papers, 'run_id'), ['paper-3', 'paper-4'])
})

test('Data: the catalog, each series from first to last, and how old the last 1m candle was', () => {
  const copied = dataText({
    read_at: '2026-12-11T10:00:00Z',
    hyperliquid_1m_last: '2026-12-11T09:58:30Z',
    error: null,
    instruments: [
      {
        id: 'BTC-USD-PERP.HYPERLIQUID',
        timeframes: [{ tf: '1m', first: '2026-11-12T00:01:00Z', last: '2026-12-11T09:58:30Z' }],
        funding: { first: '2026-11-12T01:00:00Z', last: '2026-12-11T09:00:00Z' },
        problems: [],
      },
      {
        id: 'BTCUSDC.BINANCE',
        timeframes: [],
        funding: null,
        problems: [{ series: '5m', text: 'half written' }],
      },
    ],
  })
  const p = parse(copied.text)
  assert.equal(copied.rows, 3)
  assert.equal(p.get('Hyperliquid 1m age (s)'), '90')
  assert.deepEqual(p.tables.Catalog.rows, [
    ['BTC-USD-PERP.HYPERLIQUID', '1m', '2026-11-12T00:01:00Z', '2026-12-11T09:58:30Z'],
    ['BTC-USD-PERP.HYPERLIQUID', 'funding', '2026-11-12T01:00:00Z', '2026-12-11T09:00:00Z'],
    ['BTCUSDC.BINANCE', 'funding', 'none', ''],
  ])
  assert.deepEqual(p.tables.Problems.rows, [['BTCUSDC.BINANCE', '5m', 'half written']])
})

test('Chart: what the TPO and the volume profile draw, their POC lines and every warning', () => {
  const config = configOf({
    ...DEFAULT_SETTINGS,
    tpo: true,
    tpoIb: true,
    tpoTails: true,
    vprofile: true,
    vprofilePocs: true,
  })
  const day = 24 * HOUR
  const base = shownFrom('run-1', '1h', [], chartData(48), config)
  const pocs = {
    // Uno pisado antes del tramo (no se ve), uno pisado dentro y uno desnudo hasta el final.
    start: [T0 - 2 * day, T0 - day, T0],
    end: [T0 - day, T0, T0 + day],
    price: [90, 95, 100],
    row: [5, 5, 5],
    touched: [T0 + 2 * HOUR, T0 + day + 3 * HOUR, null],
  }
  const tpo = tpoShown(
    {
      instrument: 'X',
      period: 'day',
      source: '30m',
      first: T0,
      end: T0 + 2 * day,
      profiles: [
        {
          start: T0 + day,
          end: T0 + 2 * day,
          row: 5,
          base: 18,
          rows: 4,
          poc: 2,
          val: 1,
          vah: 3,
          open_row: 0,
          close_row: 3,
          slots: 48,
          cut: false,
          missing: 0,
          marks: { slot: [0, 1], low: [0, 1], high: [2, 3] },
          joined: [],
          ib: [0, 3],
          singles: [[0, 0]],
          tails: { sell: null, buy: [0, 0] },
        },
      ],
      pocs,
      warnings: ['the catalog has no 30m candles before 2026-01-05'],
    },
    'k',
  )
  const vp = volumeShown(
    {
      instrument: 'X',
      period: 'day',
      source: '1m',
      first: T0,
      end: T0 + 2 * day,
      profiles: [
        {
          start: T0 + day,
          end: T0 + 2 * day,
          row: 10,
          raised: true,
          base: 9,
          volumes: [1.5, 3, 0.25],
          poc: 1,
          val: 0,
          vah: 2,
          cut: false,
          missing: 0,
          joined: [],
        },
      ],
      pocs,
      warnings: [],
    },
    'v',
  )
  const view = withVolumeProfile(withTpo(base, tpo), vp)
  const visible = [T0 + day, T0 + 2 * day]
  const warnings = ['the catalog does not cover the whole run in 1h']
  const p = parse(chartText(view, chartState({ visible, warnings })).text)
  const block = p.tables['TPO (day, row auto)']
  assert.deepEqual(column(block, 'open_row'), ['0'])
  assert.deepEqual(column(block, 'close_row'), ['3'])
  assert.deepEqual(column(block, 'slots'), ['48'])
  assert.deepEqual(column(block, 'ib'), ['[0,3]'])
  assert.deepEqual(column(block, 'singles'), ['[[0,0]]'])
  assert.deepEqual(column(block, 'tail sell'), [''])
  assert.deepEqual(column(block, 'tail buy'), ['[0,0]'])
  assert.deepEqual(JSON.parse(column(block, 'marks (slot, low, high)')[0]), {
    slot: [0, 1],
    low: [0, 1],
    high: [2, 3],
  })
  assert.equal(p.get('TPO draws'), 'naked POCs, IB, tails (5 rows or more)')
  // Los POC prolongados que se ven en el tramo: el pisado antes, no.
  for (const name of ['TPO POCs', 'Volume profile POCs']) {
    const lines = p.tables[name]
    assert.deepEqual(column(lines, 'from (s)').map(Number), [T0, T0 + day], name)
    assert.deepEqual(column(lines, 'to (s)'), [String(T0 + day + 3 * HOUR), ''], name)
    assert.deepEqual(column(lines, 'price (USDT)').map(Number), [95, 100], name)
  }
  const volume = p.tables['Volume profile (day, row auto)']
  assert.deepEqual(column(volume, 'raised'), ['true'])
  assert.deepEqual(
    JSON.parse(column(volume, 'volumes (BTC, from the base row up)')[0]),
    [1.5, 3, 0.25],
  )
  // Los avisos de la barra de estado del gráfico y los del TPO, cada uno en su línea.
  assert.deepEqual(
    p.context.filter(([k]) => k.endsWith('Warning') || k.endsWith('warning')),
    [
      ['Warning', warnings[0]],
      ['TPO warning', 'the catalog has no 30m candles before 2026-01-05'],
    ],
  )
  // Sin los POC prolongados del TPO encendidos, su tabla no va.
  const off = configOf({ ...DEFAULT_SETTINGS, tpo: true, tpoNaked: false })
  const plain = withTpo(shownFrom('run-1', '1h', [], chartData(48), off), tpo)
  const q = parse(chartText(plain, chartState({ visible })).text)
  assert.equal(q.tables['TPO POCs'], undefined)
  assert.equal(q.get('TPO draws'), 'profiles only')
})

test('Chart: two equal indicators are one column, one line of Alt+C and one in studies=', () => {
  // El panel deja poner las dos medias iguales; la API las da una vez (revisor-27, M3).
  const twins = configOf({ ...DEFAULT_SETTINGS, emaLengths: [20, 20], volumeEmaLengths: [5, 5] })
  const view = shownFrom('run-1', '1h', [], chartData(30), twins)
  const p = parse(chartText(view, chartState()).text)
  const header = p.tables.Candles.header
  assert.equal(header.filter((h) => h === 'EMA 20 (USDT)').length, 1)
  assert.equal(header.filter((h) => h === 'Volume EMA 5 (BTC)').length, 1)
  assert.equal(p.get('Indicators'), 'EMA 20, BB 20 2.0, Volume EMA 5, %B 20 2.0')
  assert.equal(studiesParam(twins), 'ema:20,bb:20:2,volume_ema:5,percent_b:20:2')
  // Alt+C, igual: una línea por nombre.
  const names = copiedLines(view.studies, 25).map((l) => l.split(': ')[0])
  assert.deepEqual(names, [...new Set(names)])
  assert.ok(names.includes('EMA 20'))
})

test('Chart: the instrument is that of the candles in view, never that of a run still loading', () => {
  // Al cambiar de run, el ⧉ copia la vista que hay hasta que llega la nueva: entera, también su
  // instrumento, el que mandó /chart con esas velas (revisor-27, M7).
  const data = { ...chartData(5), instrument: 'BTCUSDC-PERP.BINANCE', quote_currency: 'USDC' }
  const view = shownFrom('run-old', '1h', [], data, STUDIES)
  const p = parse(chartText(view, chartState()).text)
  assert.equal(p.get('Run'), 'run-old')
  assert.equal(p.get('Instrument'), 'BTCUSDC-PERP.BINANCE (prices in USDC, its quote currency)')
})

test('Chart: an instrument without its quote currency says "quote", never "$"', () => {
  const { quote_currency, ...data } = chartData(5)
  assert.equal(quote_currency, 'USDT')
  const p = parse(chartText(shownFrom('run-1', '1h', [], data, STUDIES), chartState()).text)
  assert.equal(p.get('Instrument'), 'BTCUSDT-PERP.BINANCE (prices in quote, its quote currency)')
  assert.ok(p.tables.Candles.header.includes('close (quote)'))
  assert.ok(!p.text?.includes('$'))
  assert.ok(!Object.values(p.tables).some((t) => t.header.some((h) => h.includes('$'))))
})

test('the Lab adds the loaded workspace after the panel line, and the text keeps its shape', () => {
  const copied = {
    text: tsv(
      [
        ['Panel', 'Equity'],
        ['Run', 'r'],
      ],
      [],
    ),
    rows: 0,
  }
  const p = parse(withContextLine(copied, 'Workspace', 'Smoke A (modified, •)').text)
  assert.deepEqual(p.context, [
    ['Panel', 'Equity'],
    ['Workspace', 'Smoke A (modified, •)'],
    ['Run', 'r'],
  ])
})
