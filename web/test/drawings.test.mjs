// Los dibujos (src/drawing/): el modelo y su paso a la librería, el fixture congelado con uno de cada
// herramienta, el deshacer y el almacén con un servidor falso (la mezcla por dibujo de Pis1).
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  FORMAT_VERSION,
  TOOLS,
  canonical,
  forServer,
  fromLibrary,
  migrate,
  newId,
  sameDrawing,
  toLibrary,
  unloadable,
} = await import('../src/drawing/model.ts')
const { History, HISTORY_STEPS } = await import('../src/drawing/history.ts')
const { InstrumentStore } = await import('../src/drawing/store.ts')
const { ShelfError } = await import('../src/shelf.ts')
const { modeText, nextMagnet, rulerText, spanText } = await import('../src/drawing/controller.ts')
const { OVERLAY_SPECS, parseDrawings } = await import('lightweight-charts-drawing')

const FIXTURE = JSON.parse(
  readFileSync(new URL('./fixtures/drawings-v1.json', import.meta.url), 'utf8'),
)
const fixtureDrawings = FIXTURE.instruments['BTCUSDT-PERP.BINANCE'].drawings

const trend = (id = 'd1', price = 100) => ({
  id,
  tool: 'trend-line',
  points: [
    { t: 1_700_000_000_000, price },
    { t: 1_700_003_600_000, price: 110 },
  ],
  style: { color: '#5b9dff', width: 2, lineStyle: 'solid' },
})

test('the frozen fixture has one drawing of each of the 17 tools of the bar, and Note is a pin', () => {
  assert.equal(FIXTURE.version, FORMAT_VERSION)
  assert.deepEqual(
    fixtureDrawings.map((d) => d.tool),
    TOOLS.map((t) => t.kind),
  )
  assert.equal(TOOLS.find((t) => t.label === 'Note').kind, 'pin')
  assert.deepEqual(migrate(FIXTURE), FIXTURE)
})

test('the library loads every drawing of the fixture, with its kind and its points', () => {
  // Si una subida de la librería pierde una herramienta o cambia sus puntos, salta aquí.
  for (const d of fixtureDrawings) assert.equal(unloadable(d), null, d.tool)
  const lib = fixtureDrawings.map(toLibrary)
  const loaded = parseDrawings(JSON.parse(JSON.stringify(lib)))
  assert.equal(loaded.length, fixtureDrawings.length)
  for (const [i, d] of loaded.entries()) {
    const want = fixtureDrawings[i]
    assert.ok(d.kind in OVERLAY_SPECS, d.kind)
    assert.equal(d.kind, want.tool)
    assert.equal(d.points.length, want.points.length, want.tool)
    // Y vuelve igual al modelo (instantes en ms, flags, texto, lo que no es nuestro en `extra`).
    const back = fromLibrary(d, want)
    assert.ok(sameDrawing(back, want), `${want.tool}: ${canonical(back)} vs ${canonical(want)}`)
  }
})

test('points are UTC instants in ms, never "the candle of some timeframe"', () => {
  const d = {
    ...trend(),
    points: [
      { t: 1_700_000_060_000, price: 1 },
      { t: 1_700_003_600_000, price: 2 },
    ],
  }
  const lib = toLibrary(d)
  // Un instante de 1m (a las :01) se queda en el segundo exacto, aunque el gráfico sea de 4h.
  assert.deepEqual(lib.points[0], { time: 1_700_000_060, price: 1 })
  assert.deepEqual(fromLibrary(lib, d).points, d.points)
})

test('what the panel cannot draw is said, never dropped by the model', () => {
  assert.match(unloadable({ ...trend(), tool: 'gann-fan' }), /unknown tool/)
  assert.match(unloadable({ ...trend(), points: [trend().points[0]] }), /1 points for a trend-line/)
  assert.equal(unloadable({ ...trend(), tool: 'path', points: trend().points }), null)
  // migrate deja fuera lo que no tiene forma de dibujo, pero conserva una herramienta desconocida.
  const file = {
    version: 1,
    instruments: { X: { drawings: [{ ...trend('a'), tool: 'gann-fan' }, { id: 'broken' }] } },
  }
  assert.deepEqual(
    migrate(file).instruments.X.drawings.map((d) => d.id),
    ['a'],
  )
  assert.equal(migrate({ version: 2, instruments: {} }), null)
})

test("author and dates are the server's: not sent, not compared", () => {
  const d = { ...trend(), author: 'cayi', created_at: 'x', updated_at: 'y' }
  assert.deepEqual(Object.keys(forServer(d)).sort(), ['id', 'points', 'style', 'tool'])
  assert.ok(sameDrawing(d, trend()))
  assert.ok(!sameDrawing(trend('d1', 101), trend()))
  assert.match(newId(), /^d[0-9a-z]{20}$/)
  assert.notEqual(newId(), newId())
})

test('undo and redo a step, and a drag is one step', () => {
  const h = new History()
  const a = trend('a', 100)
  const b = trend('a', 105)
  const now = new Map()
  const current = (id) => now.get(id) ?? null
  h.push([{ id: 'a', before: null, after: a }])
  now.set('a', a)
  h.push([{ id: 'a', before: a, after: b }])
  now.set('a', b)
  const undo = h.undo(current)
  assert.ok(undo.ok)
  assert.deepEqual(undo.changes, [{ id: 'a', before: b, after: a }])
  now.set('a', a)
  const undo2 = h.undo(current)
  assert.deepEqual(undo2.changes, [{ id: 'a', before: a, after: null }])
  now.delete('a')
  assert.deepEqual(h.undo(current), { ok: false, reason: 'empty' })
  const redo = h.redo(current)
  assert.deepEqual(redo.changes, [{ id: 'a', before: null, after: a }])
  // Un paso que no cambia nada no cuenta.
  h.push([{ id: 'a', before: a, after: { ...a } }])
  assert.equal(h.sizes().undo, 1)
})

test('undo does not overwrite what another tab changed: it says so and forgets the step', () => {
  const h = new History()
  const a = trend('a', 100)
  const b = trend('a', 105)
  h.push([{ id: 'a', before: a, after: b }])
  // Otra pestaña lo movió a 120.
  const r = h.undo(() => trend('a', 120))
  assert.deepEqual(r, { ok: false, reason: 'changed-elsewhere', ids: ['a'] })
  assert.equal(h.sizes().undo, 0)
  // Deshacer un borrado lo devuelve; si otra ya lo creó con ese id, no.
  h.push([{ id: 'a', before: a, after: null }])
  assert.deepEqual(h.undo(() => null).changes, [{ id: 'a', before: null, after: a }])
})

test(`the stack keeps the last ${HISTORY_STEPS} steps`, () => {
  const h = new History()
  for (let i = 0; i <= HISTORY_STEPS + 5; i++)
    h.push([{ id: 'a', before: trend('a', i), after: trend('a', i + 1) }])
  assert.equal(h.sizes().undo, HISTORY_STEPS)
})

/** Lo que acepta drawings.py en un dibujo (`FIELDS`): lo demás, 400 "unknown fields". */
const SERVER_FIELDS = new Set([
  'id',
  'tool',
  'points',
  'style',
  'text',
  'run',
  'locked',
  'hidden',
  'extra',
  'position',
])

/** Un servidor de mentira con la semántica de drawings.py: huella por dibujo, todo o nada; un
 *  dibujo con campos de más, 400; y el `current` de un 412, como la API (con `supported`). */
function fakeServer() {
  const sections = new Map()
  const fp = (d) => (d ? `fp:${canonical(d)}` : null)
  const key = (s, i) => `${s}|${i}`
  const server = {
    calls: [],
    fail: 0,
    sections,
    section: async (space, instrument) => {
      const sec = sections.get(key(space, instrument)) ?? { drawings: [], joins: {} }
      return {
        fingerprint: 'x',
        drawings: sec.drawings.map((d) => ({
          ...d,
          fingerprint: fp(d),
          supported: d.tool !== 'gann-fan',
        })),
        joins: sec.joins,
        joins_fingerprint: `j:${canonical(sec.joins)}`,
      }
    },
    change: async (space, instrument, body) => {
      server.calls.push(body)
      if (server.fail > 0) {
        server.fail--
        throw server.failWith ?? new ShelfError(0, 'the panel is not responding')
      }
      for (const c of body.changes) {
        const extra = Object.keys(c.drawing ?? {}).filter((k) => !SERVER_FIELDS.has(k))
        if (extra.length) throw new ShelfError(400, `unknown fields ${JSON.stringify(extra)}`)
      }
      const k = key(space, instrument)
      const sec = sections.get(k) ?? { drawings: [], joins: {} }
      const conflicts = []
      for (const c of body.changes) {
        const now = sec.drawings.find((d) => d.id === c.id) ?? null
        if (fp(now) !== c.base)
          conflicts.push({
            id: c.id,
            current: now && { ...now, fingerprint: fp(now), supported: true },
          })
      }
      if (body.joins && `j:${canonical(sec.joins)}` !== body.joins.base)
        conflicts.push({ id: null })
      if (conflicts.length) return { ok: false, conflicts }
      const out = {}
      for (const c of body.changes) {
        const at = sec.drawings.findIndex((d) => d.id === c.id)
        if (c.drawing === null) sec.drawings.splice(at, 1)
        else if (at >= 0) sec.drawings[at] = { ...c.drawing, author: 'cayi' }
        else sec.drawings.push({ ...c.drawing, author: 'cayi' })
        out[c.id] = c.drawing && fp({ ...c.drawing, author: 'cayi' })
      }
      if (body.joins) sec.joins = body.joins.value
      sections.set(k, sec)
      return { ok: true, drawings: out, joins_fingerprint: `j:${canonical(sec.joins)}` }
    },
  }
  return server
}

/** Espera `ms`. */
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
/** Reintentos rápidos para las pruebas: 5 ms, luego el doble hasta 20, y para tras 4 fallos. */
const FAST = { first: 5, max: 20, attempts: 4 }

function events() {
  const seen = { changed: [], notices: [], joins: [] }
  return {
    seen,
    changed: (ids) => seen.changed.push([...ids]),
    joins: (j) => seen.joins.push(j),
    notice: (text, error) => seen.notices.push({ text, error }),
    pending: () => {},
  }
}

test('a change is applied at once and saved with the fingerprint it was seen with', async () => {
  const server = fakeServer()
  const ev = events()
  const store = new InstrumentStore('scratch', 'BTCUSDT-PERP.BINANCE', server, ev)
  await store.load()
  store.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  assert.equal(store.get('a').id, 'a') // al momento, antes de guardarse
  await store.settled()
  store.commit([{ id: 'a', before: trend('a'), after: trend('a', 101) }], 'edit')
  await store.settled()
  assert.equal(server.calls[0].changes[0].base, null)
  assert.equal(
    server.calls[1].changes[0].base,
    `fp:${canonical({ ...trend('a'), author: 'cayi' })}`,
  )
  assert.equal(server.sections.get('scratch|BTCUSDT-PERP.BINANCE').drawings[0].points[0].price, 101)
  assert.deepEqual(ev.seen.notices, [])
})

test('changed in another tab: theirs stays, it says so, and the rest is still saved', async () => {
  const server = fakeServer()
  const ev = events()
  const mine = new InstrumentStore('scratch', 'I', server, ev)
  const theirs = new InstrumentStore('scratch', 'I', server, events())
  await mine.load()
  mine.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  await mine.settled()
  await theirs.load()
  theirs.commit([{ id: 'a', before: trend('a'), after: trend('a', 120) }], 'edit')
  await theirs.settled()
  // Esta mueve a (que la otra ya movió) y crea b, en el mismo envío.
  mine.commit(
    [
      { id: 'a', before: trend('a'), after: trend('a', 90) },
      { id: 'b', before: null, after: trend('b') },
    ],
    'edit',
  )
  await mine.settled()
  assert.equal(mine.get('a').points[0].price, 120) // lo del otro
  assert.ok(mine.get('b'))
  const saved = server.sections.get('scratch|I').drawings
  assert.deepEqual(
    saved.map((d) => [d.id, d.points[0].price]),
    [
      ['a', 120],
      ['b', 100],
    ],
  )
  assert.equal(ev.seen.notices.length, 1)
  assert.match(ev.seen.notices[0].text, /1 drawing changed in another tab or panel: kept theirs/)
})

test('coming back to the tab takes what others changed, but not over what is not saved yet', async () => {
  const server = fakeServer()
  const ev = events()
  const mine = new InstrumentStore('s', 'I', server, ev)
  const other = new InstrumentStore('s', 'I', server, events())
  await mine.load()
  await other.load()
  other.commit([{ id: 'x', before: null, after: trend('x') }], 'edit')
  await other.settled()
  await mine.refresh()
  assert.ok(mine.get('x'))
  other.commit([{ id: 'x', before: trend('x'), after: null }], 'edit')
  await other.settled()
  await mine.refresh()
  assert.equal(mine.get('x'), null)
  assert.ok(ev.seen.changed.flat().includes('x'))
})

test('without the panel the change waits and is sent again', async () => {
  const server = fakeServer()
  server.fail = 1
  const ev = events()
  const store = new InstrumentStore('s', 'I', server, ev, { first: 100, max: 100, attempts: 4 })
  await store.load()
  store.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  // settled() vuelve tras el fallo (no se cuelga) y dice que falta uno; el reintento lo guarda.
  assert.equal(await store.settled(), 1)
  await sleep(150)
  assert.equal(await store.settled(), 0)
  assert.equal(server.calls.length, 2)
  assert.equal(server.sections.get('s|I').drawings.length, 1)
  assert.match(ev.seen.notices[0].text, /not saved yet/)
})

test('undo through the store goes to the server as undo, and joins are saved with the drawings', async () => {
  const server = fakeServer()
  const store = new InstrumentStore('s', 'I', server, events())
  await store.load()
  store.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  store.setJoins({ day: [86400] })
  await store.settled()
  store.commit([{ id: 'a', before: trend('a'), after: null }], 'undo')
  await store.settled()
  assert.equal(server.calls.at(-1).cause, 'undo')
  assert.ok(server.calls.slice(0, -1).every((c) => c.cause === 'edit'))
  assert.deepEqual(server.sections.get('s|I').joins, { day: [86400] })
})

test('a drawing the panel cannot draw is kept in the store and counted', async () => {
  const server = fakeServer()
  server.sections.set('s|I', {
    drawings: [{ ...trend('g'), tool: 'gann-fan' }, trend('t')],
    joins: {},
  })
  const store = new InstrumentStore('s', 'I', server, events())
  await store.load()
  assert.equal(store.unsupported, 1)
  assert.deepEqual(
    store.drawings().map((d) => d.id),
    ['g', 't'],
  )
})

test('the mode label says the tool, the next point and Esc (R6)', () => {
  assert.equal(modeText('trend-line', 1), 'Trend line · 2nd point · Esc')
  assert.equal(modeText('pin', 0), 'Note · 1st point · Esc')
  assert.equal(modeText('path', 3), 'Path · double-click to finish · Esc')
})

test('coming back to the tab while a change is on its way does not undo it for a moment', async () => {
  const server = fakeServer()
  const slow = {
    ...server,
    change: async (...a) => {
      await new Promise((r) => setTimeout(r, 50))
      return server.change(...a)
    },
  }
  const store = new InstrumentStore('s', 'I', slow, events())
  await store.load()
  store.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  await store.refresh() // en camino: el servidor aún no lo tiene
  assert.ok(store.get('a'))
  await store.settled()
  await store.refresh()
  assert.ok(store.get('a'))
})

test('the magnet button goes weak, strong and off', () => {
  assert.deepEqual(['off', 'weak', 'strong'].map(nextMagnet), ['weak', 'strong', 'off'])
})

test('the ruler: price change, %, bars of the timeframe and time; the same % on a log scale', () => {
  const H = 3_600_000
  const p0 = { t: 1_700_000_000_000, price: 100 }
  // El % es del precio: el mismo en escala lineal y log (no depende de dónde se pinte).
  assert.equal(
    rulerText(p0, { t: p0.t + 26 * H, price: 110 }, 3600),
    '+10.00 · +10.00% · 26 bars · 1d 2h',
  )
  assert.equal(
    rulerText(p0, { t: p0.t + 4 * H, price: 90 }, 4 * 3600),
    '−10.00 · −10.00% · 1 bar · 4h',
  )
  // Con un hueco de datos en medio, las velas son las del marco en ese tiempo: la regla mide
  // tiempo, no filas cargadas.
  assert.equal(rulerText(p0, { t: p0.t + 48 * H, price: 100 }, 3600), '0.00 · 0.00% · 48 bars · 2d')
  // Sin marco conocido, sin velas.
  assert.equal(
    rulerText(p0, { t: p0.t + 90 * 60_000, price: 101 }, null),
    '+1.00 · +1.00% · 1h 30m',
  )
  assert.equal(spanText(0), '0m')
})

test('Delete drawings… is one step: Ctrl+Z brings them all back, also past 500', async () => {
  const server = fakeServer()
  const store = new InstrumentStore('s', 'I', server, events())
  await store.load()
  const all = Array.from({ length: 520 }, (_, i) => ({
    id: `d${i}`,
    before: null,
    after: trend(`d${i}`),
  }))
  store.commit(all, 'edit')
  await store.settled()
  const h = new History()
  const gone = store.drawings().map((d) => ({ id: d.id, before: d, after: null }))
  h.push(gone)
  store.commit(gone, 'edit')
  await store.settled()
  assert.equal(server.sections.get('s|I').drawings.length, 0)
  const back = h.undo((id) => store.get(id))
  assert.ok(back.ok)
  store.commit(back.changes, 'undo')
  await store.settled()
  assert.equal(server.sections.get('s|I').drawings.length, 520)
  // De 500 en 500 (el tope del servidor).
  assert.ok(server.calls.every((c) => c.changes.length <= 500))
})

const { boxParams, boxQuery, boxLabels, Coalescer, price5, BOX_DEFAULTS } = await import(
  '../src/drawing/position.ts'
)

test('box prices go at 5 significant figures, as Hyperliquid takes them', () => {
  assert.equal(price5(97307.4), '97,307')
  assert.equal(price5(100173), '100,170')
  assert.equal(price5(88743.984), '88,744')
  assert.equal(price5(0.0123456), '0.012346')
})

test('a box keeps its own parameters, with the factory ones for what is missing or bad', () => {
  const long = fixtureDrawings.find((d) => d.tool === 'long-position')
  const short = fixtureDrawings.find((d) => d.tool === 'short-position')
  assert.deepEqual(boxParams(long), { account: 1000, risk: 1, leverage: 10, entryType: 'market' })
  assert.deepEqual(boxParams(short), { account: 1000, risk: 1, leverage: 25, entryType: 'limit' })
  assert.deepEqual(boxParams({ ...long, position: { risk: 0, leverage: 2.5 } }), BOX_DEFAULTS)
  // Su stop y su objetivo salen de las distancias de la librería (stopLevel, profitLevel).
  const q = boxQuery(long, 'BTCUSDT-PERP.BINANCE')
  assert.equal(q.side, 'long')
  assert.equal(Number(q.stop), 97300 - 973)
  assert.equal(Number(q.target), 97300 + 1946)
  assert.equal(boxQuery(short, 'X').stop, String(97250 + 2920))
  assert.equal(boxQuery({ ...long, style: {} }, 'X'), null)
})

test('the labels and the red case', () => {
  const n = {
    prices: { entry: 97307, stop: 96334, target: 99253 },
    at_target: { net: 16.78, gross: 17.86, costs: 1.08 },
    at_stop: { net: -10, gross: -8.93, costs: 1.07 },
    rr: { net: 1.678, gross: 2 },
  }
  assert.deepEqual(boxLabels(n), {
    target: 'Target 99,253 · +16.78 USDC',
    stop: 'Stop 96,334 · −10.00 USDC',
    middle: 'R:R 1.68 net',
  })
  assert.equal(
    boxLabels({ ...n, rr: { net: null, gross: 1 } }).middle,
    '⚠ R:R n/a: stop beyond liquidation',
  )
})

test('while dragging, the box asks once per pause and the last wins', async () => {
  const asked = []
  const got = []
  const c = new Coalescer(
    async (q) => {
      asked.push(q)
      await new Promise((r) => setTimeout(r, 30))
      return q
    },
    (id, v) => got.push([id, v]),
    20,
  )
  for (const q of ['a', 'b', 'c']) c.ask('box', q)
  await new Promise((r) => setTimeout(r, 35))
  // En camino 'c': otra mientras tanto se pide al acabar, y la de 'c' no se guarda.
  c.ask('box', 'd')
  await new Promise((r) => setTimeout(r, 150))
  assert.deepEqual(asked, ['c', 'd'])
  assert.deepEqual(got, [['box', 'd']])
  assert.equal(c.pending(), 0)
})

const { boxCard, boxNotes, fundingLine, marginLine } = await import('../src/drawing/position.ts')
const { POSITION_COLUMNS } = await import('../src/copytext.ts')

/** Una caja como la da la ruta, con todo lo que la ficha puede enseñar a la vista. */
const BOX = {
  side: 'long',
  entry_type: 'market',
  prices: { entry: 97307, stop: 96334, target: 99253 },
  leverage: 1,
  account: 1000,
  risk: 10,
  risk_percent: 1,
  qty: 0.04679,
  position: 4552.99,
  margin: 4552.99,
  margin_needed: 4575.76,
  margin_exceeds_account: true,
  fits_from_leverage: 5,
  max_fitting_qty: 0.01022,
  liquidation: { price: 88744, percent: -8.8 },
  at_target: { net: 16.78, gross: 17.86, costs: 1.08 },
  at_stop: { net: -10, gross: -8.93, costs: 1.07 },
  rr: { net: 1.678, gross: 2 },
  stop_beyond_liquidation: false,
  liquidation_loss: -12.8,
  max_safe_leverage: 22,
  funding: {
    rate: 0.000013,
    per_day: -0.28,
    from: '2026-12-05T21:00:00Z',
    to: '2026-12-12T20:00:00Z',
    payments: 168,
    old: true,
    note: 'funding: no data',
    days: 7,
  },
  rules: {
    since: '2025-05-05',
    taker_fee: 0.00045,
    maker_fee: 0.00015,
    maintenance_margin: 0.0125,
    max_leverage: 40,
    slippage_bps: 1.5,
    market_buffer_bps: 50,
  },
  rules_note: 'Hyperliquid rules from 2025-05-05',
  instrument_note: "Computed with Hyperliquid's rules and funding, where we trade, not X's",
}

/** Las hojas de `o` con su camino ('funding.rate'). */
function leaves(o, prefix = '') {
  return Object.entries(o).flatMap(([k, v]) =>
    v && typeof v === 'object' ? leaves(v, `${prefix}${k}.`) : [[`${prefix}${k}`, v]],
  )
}
/** `o` con la hoja `path` cambiada por `value`. */
function withLeaf(o, path, value) {
  const copy = structuredClone(o)
  const keys = path.split('.')
  let at = copy
  for (const k of keys.slice(0, -1)) at = at[k]
  at[keys.at(-1)] = value
  return copy
}
const other = (v) =>
  typeof v === 'number' ? (v === 0 ? 7 : v * 1.37 + 0.123) : typeof v === 'string' ? `${v}Z` : !v

test('the ⧉ copies every number the box card shows (Table: positions, field by field)', () => {
  // Cada hoja que, cambiada, cambia la ficha, se enseña: tiene que ser una columna del ⧉. Con
  // las ramas de la ficha: lo normal, el caso rojo, ningún apalancamiento cabe y sin funding.
  const cases = [
    BOX,
    { ...BOX, stop_beyond_liquidation: true, fits_from_leverage: 0, entry_type: 'limit' },
    withLeaf(withLeaf(BOX, 'funding.per_day', null), 'funding.payments', 100),
  ]
  const shown = new Set()
  for (const n of cases) {
    const card = boxCard(n).join('\n')
    for (const [path, v] of leaves(n))
      if (v !== null && boxCard(withLeaf(n, path, other(v))).join('\n') !== card) shown.add(path)
  }
  const missing = [...shown].filter((p) => !POSITION_COLUMNS.includes(p)).sort()
  assert.deepEqual(missing, [], `the card shows ${missing.join(', ')} and the ⧉ does not copy it`)
  assert.ok(shown.size >= 25, `${shown.size} fields shown`)
})

test('a margin that does not fit the account is said, with the leverage that fits (r29, I5)', () => {
  assert.equal(
    marginLine(BOX),
    '⚠ Margin 4575.76 (market +0.5%) > account 1000.00: with 5x or more, it fits',
  )
  assert.equal(
    marginLine({ ...BOX, entry_type: 'limit', fits_from_leverage: 0 }),
    '⚠ Margin 4575.76 > account 1000.00: no leverage fits: at most 0.01022 BTC at 1x',
  )
  assert.ok(boxCard(BOX).includes(marginLine(BOX)))
  assert.ok(!boxCard({ ...BOX, margin_exceeds_account: false }).some((l) => l.includes('account')))
})

test('a bad parameter of a box goes back to the factory one and says so (r29, M3)', () => {
  const long = fixtureDrawings.find((d) => d.tool === 'long-position')
  assert.deepEqual(boxNotes(long), [])
  assert.deepEqual(boxNotes({ ...long, position: { risk: 0, leverage: 2.5, entryType: 'stop' } }), [
    '⚠ risk 0 is not a percent above 0 and at most 100: using 1',
    '⚠ leverage 2.5 is not a whole number from 1: using 10',
    '⚠ entry "stop" is not market or limit: using market',
  ])
})

test('the funding line says how many payments, and old past a day (r29, M7)', () => {
  const fresh = { ...BOX, funding: { ...BOX.funding, old: false } }
  assert.equal(
    fundingLine(fresh),
    'Funding −0.28 USDC/day (pays; 7-day avg 0.0013%/h to 2026-12-12 20:00 UTC)',
  )
  assert.equal(
    fundingLine({ ...BOX, funding: { ...BOX.funding, payments: 100 } }),
    'Funding −0.28 USDC/day (pays; avg of 100 payments 0.0013%/h to 2026-12-12 20:00 UTC, old)',
  )
})
test('after a 412, editing the same drawing again is saved (no `supported` sent back, r29 I2)', async () => {
  const server = fakeServer()
  const ev = events()
  const mine = new InstrumentStore('s', 'I', server, ev, FAST)
  const theirs = new InstrumentStore('s', 'I', server, events(), FAST)
  await mine.load()
  mine.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  await mine.settled()
  await theirs.load()
  theirs.commit([{ id: 'a', before: trend('a'), after: trend('a', 120) }], 'edit')
  await theirs.settled()
  // Esta lo mueve: 412, se queda lo del otro, tal como lo da la API.
  mine.commit([{ id: 'a', before: mine.get('a'), after: trend('a', 90) }], 'edit')
  await mine.settled()
  const kept = mine.get('a')
  assert.equal(kept.points[0].price, 120)
  assert.ok(!('supported' in kept) && !('fingerprint' in kept))
  // Y le cambia el color como la barrita, con {...d}: se guarda a la primera.
  const calls = server.calls.length
  mine.commit(
    [{ id: 'a', before: kept, after: { ...kept, style: { ...kept.style, color: '#123456' } } }],
    'edit',
  )
  assert.equal(await mine.settled(), 0)
  assert.equal(server.calls.length, calls + 1)
  assert.equal(server.sections.get('s|I').drawings[0].style.color, '#123456')
  assert.equal(mine.pendingCount(), 0)
  assert.ok(!ev.seen.notices.some((n) => /unknown fields/.test(n.text)))
})

test('a 4xx is not retried: it is said, leaves the queue and is listed as refused', async () => {
  const server = fakeServer()
  const ev = events()
  let refusedEvents = 0
  const store = new InstrumentStore(
    's',
    'I',
    server,
    { ...ev, refused: () => refusedEvents++ },
    FAST,
  )
  await store.load()
  server.fail = 1
  server.failWith = new ShelfError(400, 'a drawing needs 1 to 64 points')
  store.commit([{ id: 'p', before: null, after: trend('p') }], 'edit')
  assert.equal(await store.settled(), 0)
  await sleep(60)
  assert.equal(server.calls.length, 1) // ni un reintento
  assert.equal(store.pendingCount(), 0)
  assert.deepEqual(store.refused(), [{ id: 'p', reason: 'a drawing needs 1 to 64 points' }])
  assert.equal(refusedEvents, 1)
  assert.match(
    ev.seen.notices.at(-1).text,
    /1 drawing change not saved, refused by the panel: a drawing needs/,
  )
  // Volver a la pestaña ya no está bloqueado por la cola: toma lo del servidor.
  await store.refresh()
  assert.equal(store.get('p'), null)
  // Uno que luego se guarda bien sale de la lista.
  store.commit([{ id: 'p', before: null, after: trend('p') }], 'edit')
  await store.settled()
  assert.deepEqual(store.refused(), [])
})

test('without the panel: settled() does not hang, retries grow and stop at a cap', async () => {
  const server = fakeServer()
  const ev = events()
  const store = new InstrumentStore('s', 'I', server, ev, FAST)
  await store.load()
  server.fail = 100
  server.failWith = new ShelfError(503, 'Service Unavailable')
  store.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  // Vuelve tras el primer fallo, diciendo cuántos quedan sin guardar.
  assert.equal(await store.settled(), 1)
  await sleep(150)
  // 4 intentos (el tope de FAST) y se para; nada se pierde.
  assert.equal(server.calls.length, 4)
  assert.equal(store.pendingCount(), 1)
  assert.match(ev.seen.notices.at(-1).text, /Trying again with the next change/)
  // refresh() no se cuelga, y volver a la pestaña lo reintenta; con el panel de vuelta, se guarda.
  server.fail = 0
  await store.refresh()
  assert.equal(await store.settled(), 0)
  assert.equal(server.sections.get('s|I').drawings.length, 1)
})

const { inView } = await import('../src/drawing/model.ts')

/** Los casos de `in_view` (r29, M1): lo que se ve es de 1000 a 2000 s y de 90 a 110 de precio. */
const VIEW = [1000, 2000]
const PRICES = [90, 110]
const at = (s, price) => ({ t: s * 1000, price })
const IN_VIEW_CASES = [
  [
    'a horizontal line drawn before the view crosses it',
    'horizontal-line',
    [at(10, 100)],
    {},
    true,
  ],
  ['a horizontal line above the prices in view', 'horizontal-line', [at(1500, 200)], {}, false],
  ['a horizontal ray drawn before the view reaches it', 'horizontal-ray', [at(10, 100)], {}, true],
  ['a horizontal ray drawn after the view does not', 'horizontal-ray', [at(3000, 100)], {}, false],
  ['a vertical line inside the time in view', 'vertical-line', [at(1500, 5)], {}, true],
  [
    'a trend line with its points on both sides',
    'trend-line',
    [at(500, 100), at(2500, 100)],
    {},
    true,
  ],
  [
    'a trend line that passes above the view',
    'trend-line',
    [at(500, 300), at(2500, 400)],
    {},
    false,
  ],
  ['a trend line before the view', 'trend-line', [at(100, 100), at(500, 100)], {}, false],
  [
    'the same, extended to the right',
    'trend-line',
    [at(100, 100), at(500, 100)],
    { extendRight: true },
    true,
  ],
  ['a ray that enters from the left', 'ray', [at(100, 100), at(500, 100)], {}, true],
  ['a ray that points away from the view', 'ray', [at(500, 100), at(100, 100)], {}, false],
  ['a rectangle around the whole view', 'rectangle', [at(500, 50), at(2500, 150)], {}, true],
  ['a rectangle below the view', 'rectangle', [at(500, 10), at(2500, 20)], {}, false],
  ['a text before the view', 'text', [at(500, 100)], {}, false],
  ['a path that crosses the view', 'path', [at(500, 100), at(2500, 100), at(3000, 120)], {}, true],
  [
    'a fib whose 1.618 level reaches the view',
    'fib-retracement',
    [at(1200, 70), at(1800, 60)],
    {
      levels: [
        { coeff: 0, visible: true },
        { coeff: 1, visible: true },
        { coeff: 4.236, visible: true },
      ],
    },
    true,
  ],
]

test('in_view: what extends counts, and the price too (r29, M1)', () => {
  for (const [what, tool, points, style, expected] of IN_VIEW_CASES)
    assert.equal(inView({ id: 'x', tool, points, style }, VIEW, PRICES), expected, what)
  // Sin el tramo de precio, solo cuenta el tiempo.
  assert.ok(
    inView({ id: 'x', tool: 'horizontal-line', points: [at(1500, 200)], style: {} }, VIEW, null),
  )
})

/** Un servidor que aplica el cambio y pierde la respuesta las próximas `lose` veces. */
function lossy(server) {
  const { change } = server
  server.lose = 0
  server.change = async (...args) => {
    const reply = await change(...args)
    if (server.lose <= 0) return reply
    server.lose--
    throw new ShelfError(0, 'the panel is not responding')
  }
  return server
}

test('a save whose answer was lost is ours when the server says it already has it (412)', async () => {
  const server = lossy(fakeServer())
  const e = { ...events(), lost: (ids) => lost.push(...ids), saved: (ids) => saved.push(...ids) }
  const lost = []
  const saved = []
  const store = new InstrumentStore('scratch', 'X', server, e, FAST)
  await store.load()
  const mark = store.mark()
  server.lose = 1
  store.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  await sleep(40)
  assert.equal(server.calls.length, 2, 'sent, and tried again')
  // Otra vez perdida, y cambiado aquí antes del reintento: el servidor tiene lo de antes, también suyo.
  server.lose = 1
  store.commit([{ id: 'a', before: trend('a'), after: trend('a', 120) }], 'edit')
  await sleep(1)
  store.commit([{ id: 'a', before: trend('a', 120), after: trend('a', 130) }], 'edit')
  await sleep(80)
  // Y un borrado.
  store.commit([{ id: 'b', before: null, after: trend('b') }], 'edit')
  await store.settled()
  server.lose = 1
  store.commit([{ id: 'b', before: trend('b'), after: null }], 'edit')
  await sleep(40)
  const [sec] = server.sections.values()
  assert.deepEqual(
    sec.drawings.map((d) => [d.id, d.points[0].price]),
    [['a', 130]],
  )
  assert.equal(store.get('a').points[0].price, 130)
  assert.deepEqual(lost, [])
  assert.deepEqual(store.changedSince(mark, ['a', 'b']), [])
  assert.ok(saved.includes('a') && saved.includes('b'))
  assert.deepEqual(
    e.seen.notices.map((n) => n.text).filter((text) => !text.startsWith('Drawings not saved yet')),
    [],
  )
})

test('a real 412 is still theirs, also after a lost answer', async () => {
  const server = lossy(fakeServer())
  const lost = []
  const e = { ...events(), lost: (ids) => lost.push(...ids) }
  const store = new InstrumentStore('scratch', 'X', server, e, FAST)
  await store.load()
  store.commit([{ id: 'a', before: null, after: trend('a') }], 'edit')
  await store.settled()
  const mark = store.mark()
  server.lose = 1
  store.commit([{ id: 'a', before: trend('a'), after: trend('a', 120) }], 'edit')
  await sleep(1)
  const [sec] = server.sections.values()
  sec.drawings[0] = trend('a', 155)
  await sleep(40)
  assert.equal(store.get('a').points[0].price, 155)
  assert.deepEqual(lost, ['a'])
  assert.deepEqual(store.changedSince(mark, ['a']), ['a'])
})

test('profile joins changed here while the state was on its way are not put back', async () => {
  const server = fakeServer()
  const e = events()
  const store = new InstrumentStore('scratch', 'X', server, e, FAST)
  await store.load()
  const { section } = server
  let open
  server.section = async (...args) => {
    const view = await section(...args)
    await new Promise((r) => {
      open = r
    })
    return view
  }
  const asked = store.refresh()
  await sleep(1)
  store.setJoins({ day: [1_700_000_000] })
  await store.settled()
  server.section = section
  open()
  await asked
  assert.deepEqual(store.joins(), { day: [1_700_000_000] })
  assert.deepEqual(e.seen.notices, [])
})
