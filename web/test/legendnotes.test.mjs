// Los avisos de una vela en la leyenda (src/legendnotes.ts): su orden, cuáles encienden la
// señal del pie y con qué gravedad, y cuáles van sin línea; y lo que dice la señal a quien no la ve.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const { alertLabel, priceNotes: notesOf, worstAlert } = await import('../src/legendnotes.ts')
/** Sin nombre para los motivos de parada: el suyo, el código. */
const priceNotes = (view, time, perPixel) => notesOf(view, time, perPixel, () => null)

const HOUR = 3600
const T0 = Date.UTC(2026, 0, 5) / 1000
const at = (i) => T0 + i * HOUR
const event = (kind, extra = {}) => ({
  kind,
  time: at(5),
  ts: at(5) * 1000,
  fills: [],
  fill: null,
  price: 100,
  reason: null,
  detail: null,
  first: kind === 'stop',
  backstop: kind === 'liquidation' ? true : null,
  ...extra,
})
/** Un perfil TPO de las diez velas, cortado por el run o juntado de dos días. */
const profile = (extra = {}) => ({
  start: T0,
  end: T0 + 86400,
  joined: [],
  ...extra,
})
/** Diez velas de 1h con todo en la 5, salvo lo que cambie `extra`. */
const view = (extra = {}) => ({
  tf: '1h',
  candles: Array.from({ length: 10 }, (_, i) => ({ time: at(i) })),
  position: new Map(Array.from({ length: 10 }, (_, i) => [at(i), i])),
  // En desorden: el orden lo pone priceNotes, no los datos.
  eventsAt: new Map([[at(5), [event('end'), event('stop'), event('liquidation')]]]),
  gaps: new Map([[at(5), 2]]),
  reconstructed: new Set([at(5)]),
  shortWeeks: new Map([[at(5), 6]]),
  studyConfig: { hidden: [], tpo: {}, vprofile: null },
  tpo: { period: 'day', profiles: [profile()], gaps: [{ cut: true, missing: 3 }], warnings: [] },
  vprofile: null,
  ...extra,
})
const brief = (notes) => notes.map((n) => `${n.text.split(/[ :]/)[0]} ${n.alert} ${n.quiet}`)

test('the notes of a candle go worst first, and only the profile ones have no line of their own', () => {
  const notes = priceNotes(view(), at(5), 12)
  assert.deepEqual(brief(notes), [
    'Liquidated liquidation false',
    'Grid stop false',
    'Data data false',
    'run data false',
    '6 data false',
    'End null false',
    'Partial data true',
    '1 null false',
  ])
  assert.equal(notes[0].className, 'mark-liquidation')
  assert.equal(notes[1].className, 'mark-stop')
  assert.match(notes[0].text, /^Liquidated \(backstop\) at 100\.00/)
  assert.deepEqual(
    priceNotes(view(), at(3), null).map((n) => n.quiet),
    [true],
  )
})

test('the sign takes the worst alert of the candle, whatever the order of its notes', () => {
  const notes = priceNotes(view(), at(5), null)
  assert.equal(worstAlert(notes), 'liquidation')
  assert.equal(worstAlert(notes.toReversed()), 'liquidation')
  assert.equal(worstAlert(notes.slice(1)), 'stop')
  assert.equal(worstAlert(notes.slice(2)), 'data')
  assert.equal(worstAlert([]), null)
})

test('the end of the data, a merged profile and the density are said, but light no sign', () => {
  const calm = view({
    eventsAt: new Map([[at(5), [event('end')]]]),
    gaps: new Map(),
    reconstructed: new Set(),
    shortWeeks: new Map(),
    tpo: {
      period: 'day',
      profiles: [profile({ joined: [T0 + 86400], end: T0 + 2 * 86400 })],
      gaps: [null],
      warnings: [],
    },
  })
  const notes = priceNotes(calm, at(5), 12)
  assert.deepEqual(brief(notes), ['End null false', 'Merged null true', '1 null false'])
  assert.equal(worstAlert(notes), null)
})

test('the sign says in words what happened when it is serious, and how many notes there are', () => {
  const [liquidated, stopped, gap, rebuilt, , end] = priceNotes(view(), at(5), null)
  assert.equal(alertLabel([liquidated]), 'Liquidation')
  assert.equal(alertLabel([liquidated, gap]), 'Liquidation and 1 more note')
  assert.equal(alertLabel([liquidated, stopped, gap, end]), 'Liquidation and 2 more notes')
  assert.equal(alertLabel([stopped]), 'Grid stop')
  assert.equal(alertLabel([gap]), '1 note')
  assert.equal(alertLabel([gap, rebuilt, end]), '2 notes')
  assert.equal(alertLabel([end]), 'No notes')
})
