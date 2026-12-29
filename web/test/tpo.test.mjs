// El TPO en el panel (src/tpo.ts y src/charts/tpo.ts): letras sin O, cuándo pasan los bloques a
// letras, el ancho de las celdas, las celdas de cada fila, el periodo de Auto, lo que dice la
// leyenda y que lo guardado de antes se abra sin TPO.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  CLOSE_MARK,
  cellsOf,
  cellWidth,
  DAY_SLOTS,
  detailOf,
  LETTERS,
  letterOf,
  OPEN_MARK,
  pixelRows,
  rowsInView,
  showsLetters,
} = await import('../src/charts/tpo.ts')
const { autoPeriod, tpoNote, periodIn, profileAt, rowsText, tpoKey, tpoLevels, tpoShown } =
  await import('../src/tpo.ts')
const { configOf, DEFAULT_SETTINGS, STUDY_IDS, studiesOf } = await import('../src/studies.ts')
const { effectiveWithPrefix, understood } = await import('../src/prefs.ts')
const { STUDIES_PREFIX } = await import('../src/workspaces.ts')
await import('../src/studyoptions.ts')

test('the letters of a day: 48, all different, none is O or o (As-6)', () => {
  const day = Array.from({ length: DAY_SLOTS }, (_, slot) => letterOf(slot))
  assert.equal(new Set(day).size, DAY_SLOTS)
  assert.ok(!LETTERS.includes('O') && !LETTERS.includes('o'))
  assert.deepEqual([day[0], day[13], day[14], day[25], day[47]], ['A', 'N', 'P', 'a', 'x'])
  // En semana y en mes, la letra es la media hora del día: el lunes y el martes a la misma hora,
  // la misma.
  assert.equal(letterOf(DAY_SLOTS + 3), letterOf(3))
  assert.equal(OPEN_MARK, 'O')
  assert.equal(CLOSE_MARK, '#')
})

test('blocks turn into letters with rows of 9 px and cells of 8 px, only in a day (Lt-b)', () => {
  assert.equal(showsLetters(DAY_SLOTS, 9, 8), true)
  assert.equal(showsLetters(DAY_SLOTS, 8.99, 16), false)
  assert.equal(showsLetters(DAY_SLOTS, 20, 7.99), false)
  // Una semana y un mes, en bloques por mucho que se amplíe.
  for (const slots of [7 * DAY_SLOTS, 28 * DAY_SLOTS, 31 * DAY_SLOTS])
    assert.equal(showsLetters(slots, 100, 16), false)
})

test('a profile under 3 px wide paints only its POC, and one under 20 px, no open/close marks', () => {
  assert.deepEqual([2.9, 3, 19.9, 20].map(detailOf), ['poc', 'rows', 'rows', 'all'])
})

test('in blocks, each pixel paints the longest of its rows, without a border per row', () => {
  // Fila de 1 $ y 10 $ por píxel: 1.000 filas en 100 px dan 100 tramos (o menos), no 1.000.
  const thin = Float64Array.from({ length: 101 }, (_, y) => 2000 - 10 * y)
  const length = (k) => (k === 555 ? 50 : k % 10)
  const runs = pixelRows(thin, 0, 100, { row: 1, base: 1000, rows: 1000 }, length)
  assert.ok(runs.length / 3 <= 100)
  // El píxel 44 (de 1.560 a 1.550 $) cubre las filas 550 a 560: pinta la 555, la más larga.
  const at = (y) => runs.findIndex((_, i) => i % 3 === 0 && runs[i + 1] <= y && y < runs[i + 2])
  assert.equal(runs[at(44)], 555)
  // Filas de 3 px (10 $ cada una, 3,33 $ por píxel): una sola por fila, de 3 o 4 px seguidos.
  const thick = Float64Array.from({ length: 31 }, (_, y) => 100 - (10 / 3) * y)
  const rows = pixelRows(thick, 0, 30, { row: 10, base: 0, rows: 10 }, () => 1)
  assert.equal(rows.length / 3, 10)
  // Fuera del perfil (NaN o precios sin filas suyas), nada.
  assert.deepEqual(
    pixelRows(Float64Array.from([5, 4]), 0, 1, { row: 10, base: 3, rows: 2 }, () => 1),
    [],
  )
})

test('a profile counts for the legend row only if one of its rows is in the price view', () => {
  // Filas de 10 $ de 1.000 a 1.050 $ (base 100, 5 filas).
  const p = { row: 10, base: 100, rows: 5 }
  assert.equal(rowsInView(p, 1040, 2000), true)
  assert.equal(rowsInView(p, 0, 1001), true)
  assert.equal(rowsInView(p, 1050, 2000), false)
  assert.equal(rowsInView(p, 0, 1000), false)
})

test('the longest row takes 85 % of the period, with cells of 16 px at most', () => {
  assert.equal(cellWidth(1000, 85), 10)
  assert.equal(cellWidth(1000, 10), 16)
  assert.equal(cellWidth(100, 0), 16)
})

/** Un perfil con las marcas `marks` ([tramo, fila baja, fila alta]) y `rows` filas. */
const profile = (marks, rows, extra = {}) => ({
  start: 0,
  end: 86400,
  row: 10,
  base: 100,
  rows,
  poc: 1,
  val: 0,
  vah: 2,
  openRow: 0,
  closeRow: 2,
  slots: 48,
  complete: true,
  marks: {
    slot: marks.map((m) => m[0]),
    low: marks.map((m) => m[1]),
    high: marks.map((m) => m[2]),
  },
  ...extra,
})

test('the cells of each row are the slots that mark it, in order', () => {
  const c = cellsOf(
    profile(
      [
        [0, 0, 1],
        [3, 1, 2],
        [5, 1, 1],
      ],
      3,
    ),
  )
  const row = (r) => [...c.slots.slice(c.offsets[r], c.offsets[r + 1])]
  assert.deepEqual([row(0), row(1), row(2)], [[0], [0, 3, 5], [3]])
  assert.equal(c.longest, 3)
})

test('Auto: the day from 1m to 15m, the week from 30m to 4h, the month in 1d and 1w', () => {
  const periods = ['1m', '5m', '15m', '30m', '1h', '4h', '1d', '1w'].map(autoPeriod)
  assert.deepEqual(periods, ['day', 'day', 'day', 'week', 'week', 'week', 'month', 'month'])
  assert.equal(periodIn('week', '1m'), 'week')
  assert.equal(periodIn('auto', '4h'), 'week')
  assert.equal(tpoKey({ period: 'day', row: null, joins: [], tailRows: 5 }), 'day|auto||5')
  // Las uniones, en orden: dos peticiones con las mismas son la misma.
  assert.equal(
    tpoKey({ period: 'week', row: 20, joins: [20, 10], tailRows: 3 }),
    tpoKey({ period: 'week', row: 20, joins: [10, 20], tailRows: 3 }),
  )
  assert.notEqual(
    tpoKey({ period: 'day', row: null, joins: [], tailRows: 5 }),
    tpoKey({ period: 'day', row: null, joins: [86400], tailRows: 5 }),
  )
})

test('the legend row says the row, and both ends when the profiles in view differ', () => {
  // En la moneda de cotización del instrumento, nunca "$".
  assert.equal(rowsText([20], 'USDT'), '20 USDT')
  assert.equal(rowsText([10, 20], 'USDC'), '10–20 USDC')
  assert.equal(rowsText([0.5, 1000], 'USDT'), '0.5–1,000 USDT')
  assert.equal(rowsText([], 'USDT'), '')
})

/** Lo que manda la API: un día entero y otro cortado por el run con 3 medias horas sin datos. */
const API = {
  instrument: 'BTC-USD-PERP.HYPERLIQUID',
  period: 'day',
  source: '30m',
  first: 0,
  end: 2 * 86400,
  profiles: [
    {
      ...profile([[0, 0, 2]], 3),
      open_row: 0,
      close_row: 2,
      cut: false,
      missing: 0,
    },
    {
      ...profile([[0, 0, 0]], 1, { start: 86400, end: 2 * 86400, row: 20, base: 4000, poc: 0 }),
      vah: 0,
      val: 0,
      open_row: 0,
      close_row: 0,
      cut: true,
      missing: 3,
    },
  ],
  pocs: { start: [0, 86400], end: [86400, 172800], price: [1010, 80000], row: [10, 20] },
  warnings: [],
}
API.pocs.touched = [90000, null]

test('what the API sends, as the chart and the legend use it', () => {
  const shown = tpoShown(API, 'day|auto')
  assert.deepEqual(
    shown.profiles.map((p) => [p.openRow, p.closeRow, p.complete]),
    [
      [0, 2, true],
      [0, 0, false],
    ],
  )
  assert.deepEqual(shown.pocs, [
    { from: 86400, to: 90000, price: 1010, row: 10 },
    { from: 172800, to: null, price: 80000, row: 20 },
  ])
  assert.deepEqual(shown.rows, [10, 20])
  assert.equal(profileAt(shown.profiles, 86399), 0)
  assert.equal(profileAt(shown.profiles, 86400), 1)
  assert.equal(profileAt(shown.profiles, 2 * 86400), -1)
  assert.equal(tpoNote(shown, 0), null)
  assert.equal(tpoNote(shown, 2 * 86400), null)
  const early = tpoShown({ ...API, warnings: ['the catalog has 30m candles from 2026-07-26'] }, '')
  assert.equal(tpoNote(early, -1), 'TPO: the catalog has 30m candles from 2026-07-26')
  assert.equal(
    tpoNote(shown, 90000),
    'Partial TPO profile: cut by the run, 3 half hours without data',
  )
  // POC: el borde de abajo de su fila; VA: del de abajo de la más baja al de arriba de la más alta.
  const candles = [0, 86400, 3 * 86400].map((time) => ({ time }))
  assert.deepEqual(tpoLevels(candles, shown.profiles), {
    poc: [1010, 80000, null],
    low: [1000, 80000, null],
    high: [1030, 80020, null],
  })
})

test('the TPO legend rows: the row and POC, and the VA, copied as TPO POC and TPO VA', () => {
  const shown = tpoShown({ ...API, quote_currency: 'USDT' }, 'day|auto')
  const config = configOf({ ...DEFAULT_SETTINGS, tpo: true })
  const candles = [{ time: 0, open: 1, high: 1, low: 1, close: 1, volume: 1 }]
  const tpo = studiesOf(candles, config, undefined, shown).filter((s) => s.id === 'tpo')
  assert.deepEqual(
    tpo.map((s) => [s.label, s.copied, s.pane, s.lines.map((l) => l.values[0])]),
    [
      ['TPO 30m · row 10–20 USDT · POC', 'TPO POC', 'legend', [1010]],
      ['VA', 'TPO VA', 'legend', [1000, 1030]],
    ],
  )
  // Sin la moneda (un servidor de antes o un instrumento sin su definición), "quote", nunca "$".
  const unknown = studiesOf(candles, config, undefined, tpoShown(API, 'day|auto'))
  assert.equal(unknown.find((s) => s.id === 'tpo').label, 'TPO 30m · row 10–20 quote · POC')
  // Mientras llega de la API, su fila, sin valores.
  const waiting = studiesOf(candles, config).filter((s) => s.id === 'tpo')
  assert.deepEqual(
    waiting.map((s) => [s.label, s.lines.map((l) => l.values[0])]),
    [
      ['TPO 30m · POC', [null]],
      ['VA', [null, null]],
    ],
  )
})

test('the TPO is off by default, and on it is Auto, with each profile its row and naked POCs', () => {
  assert.equal(DEFAULT_SETTINGS.tpo, false)
  assert.equal(configOf(DEFAULT_SETTINGS).tpo, null)
  // En la leyenda, tras los de antes; luego, el perfil de volumen (ronda 3b), las líneas del run y
  // sus marcas (ronda 18).
  assert.deepEqual(STUDY_IDS.slice(-5), ['tpo', 'vprofile', 'avgPx', 'liqPrice', 'marks'])
  assert.deepEqual(configOf({ ...DEFAULT_SETTINGS, tpo: true }).tpo, {
    period: 'auto',
    row: null,
    naked: true,
    // El IB, los single prints y las colas, apagados de fábrica; las colas, de 5 filas (ronda 3c).
    ib: false,
    singles: false,
    tails: false,
    tailRows: 5,
  })
  assert.deepEqual(configOf({ ...DEFAULT_SETTINGS, tpo: true, tpoRow: 20 }).tpo.row, 20)
})

const FIXTURES = new URL('./fixtures/', import.meta.url)
const frozen = readdirSync(FIXTURES)
  .filter((name) => /^workspace-.*\.json$/.test(name))
  .map((name) => ({ name, ws: JSON.parse(readFileSync(new URL(name, FIXTURES), 'utf8')) }))

test('what was saved before the TPO opens the same, without it: nothing to migrate', () => {
  assert.ok(frozen.length >= 3)
  const key = (name) => `${STUDIES_PREFIX}${name}:v1`
  for (const { name, ws } of frozen) {
    assert.ok(!Object.keys(ws.studies).some((k) => k.startsWith(key('tpo').slice(0, -3))), name)
    const used = effectiveWithPrefix(STUDIES_PREFIX, ws.studies)
    assert.deepEqual(
      [
        ...['tpo', 'tpo:hidden', 'tpo:period', 'tpo:row', 'tpo:naked'],
        ...['tpo:ib', 'tpo:singles', 'tpo:tails', 'tpo:tailRows'],
      ].map((n) => used[key(n)]),
      [false, false, 'auto', 0, true, false, false, false, 5],
      name,
    )
  }
})

test('the TPO prefs a workspace saves are understood when it is loaded', () => {
  const key = (name) => `${STUDIES_PREFIX}${name}:v1`
  for (const [name, value] of [
    ['tpo', true],
    ['tpo:hidden', true],
    ['tpo:period', 'month'],
    ['tpo:row', 50],
    ['tpo:naked', false],
    ['tpo:ib', true],
    ['tpo:singles', true],
    ['tpo:tails', true],
    ['tpo:tailRows', 10],
  ])
    assert.deepEqual(understood(key(name), value), value, name)
  // Lo que no entiende, el de fábrica (al cargarlo, effectiveWithPrefix).
  assert.equal(understood(key('tpo:period'), 'year'), undefined)
  assert.equal(understood(key('tpo:row'), -5), undefined)
  assert.equal(understood(key('tpo:row'), 12.5), undefined)
  assert.equal(understood(key('tpo:tailRows'), 0), undefined)
  assert.equal(understood(key('tpo:tailRows'), 51), undefined)
})
