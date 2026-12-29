// Partir y juntar perfiles (src/joins.ts) y lo que pinta el TPO de sus single prints, sus colas y
// su IB (src/charts/tpo.ts): lo puro, sin la librería.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  joinNext,
  joinsInRun,
  joinsOf,
  joinsStep,
  mergedNote,
  onJoinsChange,
  periodStart,
  setJoins,
  splitLast,
} = await import('../src/joins.ts')
const { IB_BAR, IB_GUTTER, MARKS_FROM, singleBands } = await import('../src/charts/tpo.ts')
const { tpoDrawing } = await import('../src/tpo.ts')

const DAY = 86_400
/** Cuatro perfiles de día, del día 0 al 3, y el 5 (el 4, sin velas). */
const days = [0, 1, 2, 3, 5].map((d) => ({ start: d * DAY, end: (d + 1) * DAY }))

test('Alt++ joins the profile under the cursor with the next one', () => {
  // A mediodía del día 1: su cierre, el 2, es la unión.
  assert.deepEqual(joinNext([], days, 1.5 * DAY), [2 * DAY])
  // Las de antes siguen, y la nueva va al final (el orden en que se hicieron).
  assert.deepEqual(joinNext([3 * DAY], days, 1.5 * DAY), [3 * DAY, 2 * DAY])
  // Del día 3 al 5, con el 4 vacío en medio: la unión es el cierre del 3.
  assert.deepEqual(joinNext([], days, 3.5 * DAY), [4 * DAY])
  // El último no tiene siguiente; fuera de los perfiles, nada.
  assert.equal(joinNext([], days, 5.5 * DAY), null)
  assert.equal(joinNext([], days, -1), null)
  // Con Alt++ mantenido, el perfil que se ve aún no está juntado (la respuesta no ha llegado) y su
  // unión ya está: no se apunta dos veces.
  assert.equal(joinNext([2 * DAY], days, 1.5 * DAY), null)
})

test('Alt+− undoes the last join made inside the profile under the cursor', () => {
  // El perfil juntado de los días 0 a 2 (uniones 1 y 2, hechas en ese orden) y el 3 suelto.
  const merged = [{ start: 0, end: 3 * DAY }, days[3], days[4]]
  assert.deepEqual(splitLast([DAY, 2 * DAY], merged, 0.5 * DAY), [DAY])
  // Hechas al revés, deshace la última que se hizo, no la de más a la derecha.
  assert.deepEqual(splitLast([2 * DAY, DAY], merged, 2.5 * DAY), [2 * DAY])
  // Las de otros perfiles no se tocan.
  assert.deepEqual(
    splitLast(
      [DAY, 2 * DAY, 4 * DAY],
      [...merged.slice(0, 2), { start: 3 * DAY, end: 6 * DAY }],
      DAY,
    ),
    [DAY, 4 * DAY],
  )
  // Un perfil sin juntar no tiene nada que partir.
  assert.equal(splitLast([DAY], merged, 3.5 * DAY), null)
  // Tampoco si hay uniones justo en su apertura y en su cierre (de otro run del mismo
  // instrumento): no son suyas.
  assert.equal(splitLast([DAY, 2 * DAY], days, 1.5 * DAY), null)
})

test('joins live in memory per instrument and period, and say when they change', () => {
  let calls = 0
  const stop = onJoinsChange(() => calls++)
  setJoins('BTC-USD-PERP.HYPERLIQUID', 'day', [2 * DAY, DAY])
  assert.deepEqual(joinsOf('BTC-USD-PERP.HYPERLIQUID', 'day'), [2 * DAY, DAY])
  // Otro periodo u otro instrumento, sus propias uniones (de fábrica, ninguna).
  assert.deepEqual(joinsOf('BTC-USD-PERP.HYPERLIQUID', 'week'), [])
  assert.deepEqual(joinsOf('BTCUSDT-PERP.BINANCE', 'day'), [])
  setJoins('BTC-USD-PERP.HYPERLIQUID', 'day', [])
  assert.deepEqual(joinsOf('BTC-USD-PERP.HYPERLIQUID', 'day'), [])
  stop()
  setJoins('BTC-USD-PERP.HYPERLIQUID', 'day', [DAY])
  assert.equal(calls, 2)
})

test('the legend says what a merged profile spans', () => {
  const start = Date.UTC(2026, 10, 3) / 1000
  const p = { start, end: start + 3 * DAY, joined: [start + DAY, start + 2 * DAY] }
  assert.equal(mergedNote(p, 'day'), 'Merged profile: 2026-11-03 to 11-05 (3 days)')
  assert.equal(
    mergedNote({ start, end: start + 14 * DAY, joined: [start + 7 * DAY] }, 'week'),
    'Merged profile: 2026-11-03 to 11-16 (2 weeks)',
  )
  assert.equal(mergedNote({ ...p, joined: [] }, 'day'), null)
  // En meses, los periodos que junta: uno más que sus uniones.
  const [jan, feb, mar] = [0, 1, 2].map((m) => Date.UTC(2026, m, 1) / 1000)
  assert.equal(
    mergedNote({ start: jan, end: mar, joined: [feb] }, 'month'),
    'Merged profile: 2026-01-01 to 02-28 (2 months)',
  )
  // De un año a otro, con el año.
  const dec = Date.UTC(2025, 11, 31) / 1000
  assert.equal(
    mergedNote({ start: dec, end: dec + 2 * DAY, joined: [dec + DAY] }, 'day'),
    'Merged profile: 2025-12-31 to 2026-01-01 (2 days)',
  )
})

test('single prints in gray, tails in their colour, each only when switched on', () => {
  const p = {
    singles: [
      [0, 1],
      [4, 4],
      [7, 9],
    ],
    tails: { sell: [7, 9], buy: null },
  }
  assert.deepEqual(singleBands(p, false, false), [])
  assert.deepEqual(
    singleBands(p, true, false).map((b) => b.kind),
    ['single', 'single', 'single'],
  )
  // Solo las colas: la de abajo (0-1) no llega al mínimo y no es cola.
  assert.deepEqual(singleBands(p, false, true), [{ low: 7, high: 9, kind: 'sell' }])
  assert.deepEqual(
    singleBands(p, true, true).map((b) => [b.low, b.kind]),
    [
      [0, 'single'],
      [4, 'single'],
      [7, 'sell'],
    ],
  )
  const both = {
    singles: [
      [0, 5],
      [8, 9],
    ],
    tails: { sell: [8, 9], buy: [0, 5] },
  }
  assert.deepEqual(
    singleBands(both, false, true).map((b) => b.kind),
    ['buy', 'sell'],
  )
})

test('the IB leaves its gap only in day profiles wide enough for the marks', () => {
  const shown = (period) => ({
    profiles: [],
    pocs: [],
    rows: [],
    gaps: [],
    warnings: [],
    key: '',
    period,
  })
  const parts = { naked: true, ib: true, singles: false, tails: false }
  assert.equal(tpoDrawing(shown('day'), true, parts).days, true)
  assert.equal(tpoDrawing(shown('week'), true, parts).days, false)
  assert.equal(tpoDrawing(shown('day'), true, { ...parts, ib: false }).ib, false)
  // Cada interruptor llega al dibujo por separado.
  const PARTS = ['ib', 'singles', 'tails']
  for (const on of PARTS) {
    const only = { naked: false, ib: false, singles: false, tails: false, [on]: true }
    const drawing = tpoDrawing(shown('day'), true, only)
    assert.deepEqual(
      PARTS.map((k) => drawing[k]),
      PARTS.map((k) => k === on),
      on,
    )
  }
  // La barra, de 4-5 px, centrada en el borde: su mitad derecha cabe en
  // su hueco, con otro entre ella y las celdas, y todo en un perfil con marcas.
  assert.ok(IB_BAR >= 4 && IB_BAR <= 5)
  assert.ok(IB_BAR / 2 + 3 <= IB_GUTTER && IB_GUTTER < MARKS_FROM)
})

test('with the TPO and the volume profile in the same period, a key changes the joins once', () => {
  const merged = [{ start: 0, end: 3 * DAY }, days[3], days[4]]
  const joins = { day: [DAY, 2 * DAY], week: [] }
  // Los dos por días: Alt+− deshace una sola unión, aunque el de volumen la busque también.
  const both = [
    { period: 'day', profiles: merged },
    { period: 'day', profiles: merged },
  ]
  assert.deepEqual([...joinsStep(both, (p) => joins[p], DAY, -1)], [['day', [DAY]]])
  // El de volumen, aún con sus perfiles de antes (su respuesta llega después): del 0 al 2 juntado
  // y no hasta el 3. Por su cuenta desharía la unión del 1; manda la del TPO, el primero, y solo
  // esa (fallo de 57d4e50: deshacía dos).
  const stale = [
    { period: 'day', profiles: merged },
    { period: 'day', profiles: [{ start: 0, end: 2 * DAY }, ...days.slice(2)] },
  ]
  assert.deepEqual([...joinsStep(stale, (p) => joins[p], 0.5 * DAY, -1)], [['day', [DAY]]])
  // Con periodos distintos, cada uno los suyos.
  const weeks = [
    { start: 0, end: 7 * DAY },
    { start: 7 * DAY, end: 14 * DAY },
  ]
  const apart = [
    { period: 'day', profiles: days },
    { period: 'week', profiles: weeks },
  ]
  const none = () => []
  assert.deepEqual(
    [...joinsStep(apart, none, 0.5 * DAY, 1)],
    [
      ['day', [DAY]],
      ['week', [7 * DAY]],
    ],
  )
  // Sin nada que cambiar, vacío.
  assert.equal(joinsStep(apart, none, 0.5 * DAY, -1).size, 0)
})

test('a request takes only the joins that can change the run, not those of other runs', () => {
  // Su día, el lunes de su semana y el día 1 de su mes, como el servidor.
  const jan15 = Date.UTC(2026, 0, 15, 13) / 1000
  assert.equal(periodStart(jan15, 'day'), Date.UTC(2026, 0, 15) / 1000)
  assert.equal(periodStart(jan15, 'week'), Date.UTC(2026, 0, 12) / 1000)
  assert.equal(periodStart(Date.UTC(2026, 0, 12) / 1000, 'week'), Date.UTC(2026, 0, 12) / 1000)
  assert.equal(periodStart(jan15, 'month'), Date.UTC(2026, 0, 1) / 1000)
  // Un run del 15 a las 13:00 al 20: su primer periodo abre el 15 (o el lunes 12, o el día 1).
  const end = Date.UTC(2026, 0, 20) / 1000
  const joins = [12, 15, 16, 19, 20, 21].map((d) => Date.UTC(2026, 0, d) / 1000)
  assert.deepEqual(joinsInRun(joins, 'day', jan15, end), joins.slice(2, 4))
  assert.deepEqual(joinsInRun(joins, 'week', jan15, end), joins.slice(1, 4))
})
