// El perfil de volumen ≈ en el panel (src/vprofile.ts): lo que manda la API como lo usan el gráfico
// y la leyenda, la fila con su mínimo, a qué lado va con el TPO, y que lo guardado de antes se abra
// sin él.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import { test } from 'node:test'
import './src-imports.mjs'

const { volumeDrawing, volumeKey, volumeNote, volumeRowsText, volumeShown } = await import(
  '../src/vprofile.ts'
)
const { tpoDrawing, tpoLevels, tpoShown } = await import('../src/tpo.ts')
const {
  BESIDE_GAP,
  BESIDE_SHARE,
  barSpan,
  MARKS_FROM,
  PERIOD_LINE,
  TPO_BESIDE_SHARE,
  WIDTH_SHARE,
  cellWidth,
  detailOf,
  periodBreak,
  volumeEnd,
} = await import('../src/charts/tpo.ts')
const { configOf, DEFAULT_SETTINGS, studiesOf, VOLUME_PROFILE_LABEL } = await import(
  '../src/studies.ts'
)
const { effectiveWithPrefix, understood } = await import('../src/prefs.ts')
const { STUDIES_PREFIX } = await import('../src/workspaces.ts')
await import('../src/studyoptions.ts')

/** Dos perfiles diarios: el primero entero, con filas de 50 $; el segundo cortado por el run, con
 *  30 minutos sin vela y la fila a mano (10 $) subida a su mínimo (50 $). */
const API = {
  instrument: 'BTCUSDT-PERP.BINANCE',
  period: 'day',
  source: '1m',
  first: 0,
  end: 90000,
  profiles: [
    {
      start: 0,
      end: 86400,
      row: 50,
      raised: false,
      base: 1200,
      volumes: [1, 5, 2],
      poc: 1,
      val: 1,
      vah: 2,
      cut: false,
      missing: 0,
    },
    {
      start: 86400,
      end: 172800,
      row: 50,
      raised: true,
      base: 1300,
      volumes: [3, 1],
      poc: 0,
      val: 0,
      vah: 1,
      cut: true,
      missing: 30,
    },
  ],
  pocs: { start: [0], end: [86400], price: [60050], row: [50], touched: [null] },
  warnings: [],
}

test('what the API sends, as the chart and the legend use it', () => {
  const shown = volumeShown(API, 'day|auto|pocs')
  assert.deepEqual(
    shown.profiles.map((p) => [p.rows, p.complete]),
    [
      [3, true],
      [2, false],
    ],
  )
  assert.deepEqual(shown.pocs, [{ from: 86400, to: null, price: 60050, row: 50 }])
  assert.deepEqual([shown.rows, shown.raised], [[50], [50]])
  assert.equal(volumeNote(shown, 0), null)
  assert.equal(
    volumeNote(shown, 90000),
    'Partial volume profile: cut by the run, 30 minutes without data',
  )
  const none = volumeShown({ ...API, warnings: ['the catalog has 1m candles from 2026-11-04'] }, '')
  assert.equal(volumeNote(none, -1), 'Volume profile: the catalog has 1m candles from 2026-11-04')
  // Con los niveles del TPO: POC, el borde de abajo de su fila; VA, del de abajo de la más baja al
  // de arriba de la más alta.
  const candles = [0, 86400, 3 * 86400].map((time) => ({ time }))
  assert.deepEqual(tpoLevels(candles, shown.profiles), {
    poc: [60050, 65000, null],
    low: [60050, 65000, null],
    high: [60150, 65100, null],
  })
  const request = { period: 'day', row: null, pocs: true, joins: [] }
  assert.notEqual(volumeKey(request), volumeKey({ ...request, pocs: false }))
  assert.notEqual(volumeKey(request), volumeKey({ ...request, joins: [86400] }))
})

test('the row says "(min)" when the minimum raised a manual row', () => {
  assert.equal(volumeRowsText([50], [], 'USDT'), '50 USDT')
  assert.equal(volumeRowsText([50], [50], 'USDT'), '50 USDT (min)')
  assert.equal(volumeRowsText([20, 50], [50], 'USDC'), '20–50 USDC (min)')
  assert.equal(volumeRowsText([100], [50], 'USD'), '100 USD')
})

test('the legend rows: "≈ from 1m candles", the row, the POC and the VA', () => {
  const shown = volumeShown({ ...API, quote_currency: 'USDT' }, 'day|auto|no-pocs')
  const config = configOf({ ...DEFAULT_SETTINGS, vprofile: true })
  const candles = [{ time: 0, open: 1, high: 1, low: 1, close: 1, volume: 1 }]
  const own = studiesOf(candles, config, undefined, null, shown).filter((s) => s.id === 'vprofile')
  assert.deepEqual(
    own.map((s) => [s.label, s.copied, s.pane, s.lines.map((l) => l.values[0])]),
    [
      [
        `${VOLUME_PROFILE_LABEL} · row 50 USDT (min) · POC`,
        'Volume profile POC',
        'legend',
        [60050],
      ],
      ['VA', 'Volume profile VA', 'legend', [60050, 60150]],
    ],
  )
  // Sin la moneda, "quote", nunca "$".
  const unknown = studiesOf(candles, config, undefined, null, volumeShown(API, 'k'))
  assert.equal(
    unknown.find((s) => s.id === 'vprofile').label,
    `${VOLUME_PROFILE_LABEL} · row 50 quote (min) · POC`,
  )
  assert.ok(VOLUME_PROFILE_LABEL.includes('≈ from 1m candles'))
  // Mientras llega, su fila sin valores, para poder quitarlo.
  const waiting = studiesOf(candles, config).filter((s) => s.id === 'vprofile')
  assert.equal(waiting[0].label, `${VOLUME_PROFILE_LABEL} · POC`)
})

test('alone it starts at the left of its period; with the TPO, they share it side by side', () => {
  const shown = volumeShown(API, '')
  assert.equal(volumeDrawing(shown, true, false).side, 'left')
  assert.equal(volumeDrawing(shown, true, true).side, 'right')
  const tpo = {
    profiles: [],
    pocs: [],
    rows: [],
    gaps: [],
    warnings: [],
    key: '',
    period: 'day',
    quote: 'USDT',
  }
  const parts = { naked: true, ib: false, singles: false, tails: false }
  assert.equal(tpoDrawing(tpo, true, parts).width, WIDTH_SHARE)
  assert.equal(tpoDrawing(tpo, true, parts, true).width, TPO_BESIDE_SHARE)
  // Lado a lado no se pisan: lo que ocupa el TPO más lo del volumen, menos que el periodo.
  assert.ok(TPO_BESIDE_SHARE + BESIDE_SHARE < 1)
  assert.ok(Math.abs(cellWidth(100, 10, TPO_BESIDE_SHARE) - 5.5) < 1e-9)
})

test('with the TPO, a 3 px gap and a 1 px period line before the next TPO (VpA)', () => {
  // VpA = a: "un hueco de 3-4 px y una línea fina de periodo".
  assert.equal(PERIOD_LINE, 1)
  assert.ok(BESIDE_GAP - PERIOD_LINE >= 3 && BESIDE_GAP - PERIOD_LINE <= 4)
  const all = detailOf(MARKS_FROM)
  const day = 86_400
  const tpoDays = new Set([0, day, 2 * day])
  assert.ok(periodBreak(day, 'right', all, tpoDays))
  assert.equal(volumeEnd(100, true), 100 - BESIDE_GAP)
  // Pegada a la derecha, su fila más larga acaba en el hueco, no en el borde.
  assert.deepEqual(barSpan(0, volumeEnd(100, true), 0.5, BESIDE_SHARE, 'right'), [
    96 - 96 * BESIDE_SHARE * 0.5,
    96,
  ])
  assert.equal(volumeEnd(100, false), 100)
  // Solo, desde la izquierda, como antes; y en un perfil estrecho (sin marcas), sin hueco.
  assert.ok(!periodBreak(day, 'left', all, tpoDays))
  assert.ok(!periodBreak(day, 'right', detailOf(MARKS_FROM - 1), tpoDays))
})

test('VpA: the gap and the line only where a TPO profile really starts (D1 of revisor-16)', () => {
  const all = detailOf(MARKS_FROM)
  const [day, week] = [86_400, 7 * 86_400]
  // El TPO por semanas y el de volumen por días: de los siete bordes de día de una semana, solo el
  // de la semana siguiente lleva hueco y línea; los de dentro cruzarían el TPO semanal.
  const tpoWeeks = new Set([0, week])
  const borders = Array.from({ length: 7 }, (_, k) => (k + 1) * day)
  assert.deepEqual(
    borders.filter((t) => periodBreak(t, 'right', all, tpoWeeks)),
    [week],
  )
  // Al final del run (un borde donde no empieza ningún TPO), nada; sin TPO pintado, tampoco.
  assert.ok(!periodBreak(week + 3 * day, 'right', all, tpoWeeks))
  assert.ok(!periodBreak(week, 'right', all, new Set()))
})

test('the last profile, cut by the run, is drawn up to the end of the run (D1)', () => {
  // El segundo perfil de API, del día 86.400-172.800, lo corta el run a los 90.000 s.
  const [whole, cut] = volumeShown(API, '').profiles
  assert.equal(whole.until, whole.end)
  assert.equal(cut.until, API.end)
  // Con un px cada 1.000 s, el cortado va de 86,4 a 90 px. A la derecha, su fila más larga acaba
  // en el final del run y mide el 40 % de lo que dura (antes, el 40 % del periodo entero, de 138,2
  // a 172,8 px: fuera de las velas).
  const x = (t) => t / 1000
  const [x0, x1] = barSpan(x(cut.start), x(cut.until), 1, BESIDE_SHARE, 'right')
  assert.equal(x1, 90)
  assert.ok(Math.abs(x1 - x0 - 3.6 * BESIDE_SHARE) < 1e-9 && x0 > x(cut.start))
  // Una más corta, también pegada a la derecha; y desde la izquierda, el 85 % desde su apertura.
  assert.deepEqual(barSpan(0, 10, 0.5, BESIDE_SHARE, 'right'), [8, 10])
  assert.deepEqual(barSpan(0, 10, 1, WIDTH_SHARE, 'left'), [0, 8.5])
  // El TPO, lo mismo: su último perfil, hasta el cierre de la vela de 30m que corta el run.
  const tpo = tpoShown(
    {
      ...API,
      source: '30m',
      profiles: API.profiles.map((p) => ({ ...p, rows: 2, open_row: 0, close_row: 0, slots: 48 })),
    },
    '',
  )
  assert.deepEqual(
    tpo.profiles.map((p) => p.until),
    [86400, 90000],
  )
})

test('off by default; on, Auto, each profile its row and no prolonged POCs (Mag-a)', () => {
  assert.equal(DEFAULT_SETTINGS.vprofile, false)
  assert.equal(configOf(DEFAULT_SETTINGS).vprofile, null)
  assert.deepEqual(configOf({ ...DEFAULT_SETTINGS, vprofile: true }).vprofile, {
    period: 'auto',
    row: null,
    pocs: false,
  })
  assert.equal(configOf({ ...DEFAULT_SETTINGS, vprofile: true, vprofileRow: 20 }).vprofile.row, 20)
})

const FIXTURES = new URL('./fixtures/', import.meta.url)
const frozen = readdirSync(FIXTURES)
  .filter((name) => /^workspace-.*\.json$/.test(name))
  .map((name) => ({ name, ws: JSON.parse(readFileSync(new URL(name, FIXTURES), 'utf8')) }))

test('what was saved before the volume profile opens the same, without it', () => {
  assert.ok(frozen.length >= 3)
  const key = (name) => `${STUDIES_PREFIX}${name}:v1`
  const names = ['vprofile', 'vprofile:hidden', 'vprofile:period', 'vprofile:row', 'vprofile:pocs']
  for (const { name, ws } of frozen) {
    assert.ok(!Object.keys(ws.studies).some((k) => k.includes('vprofile')), name)
    const used = effectiveWithPrefix(STUDIES_PREFIX, ws.studies)
    assert.deepEqual(
      names.map((n) => used[key(n)]),
      [false, false, 'auto', 0, false],
      name,
    )
  }
})

test('the volume profile prefs a workspace saves are understood when it is loaded', () => {
  const key = (name) => `${STUDIES_PREFIX}${name}:v1`
  for (const [name, value] of [
    ['vprofile', true],
    ['vprofile:hidden', true],
    ['vprofile:period', 'week'],
    ['vprofile:row', 100],
    ['vprofile:pocs', true],
  ])
    assert.deepEqual(understood(key(name), value), value, name)
  assert.equal(understood(key('vprofile:period'), 'year'), undefined)
  assert.equal(understood(key('vprofile:row'), -5), undefined)
})
