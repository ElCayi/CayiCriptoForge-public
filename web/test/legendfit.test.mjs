// Cuándo se recoge sola la leyenda y qué cede abierta (src/legendfit.ts): lo puro, sin el navegador.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  COVER_FOLD,
  COVER_OPEN,
  coverOf,
  HEIGHT_FOLD,
  HEIGHT_OPEN,
  collapsesAlone,
  stripFit,
  studiesWidth,
  wordsOf,
  wrapped,
  yieldedIn,
} = await import('../src/legendfit.ts')

const candle = wordsOf(
  'Thu 2024-12-05 22:00 O 98,967.90 H 99,105.00 L 90,200.00 C 94,101.90 V 40,582.65',
)
const few = {
  title: null,
  candle,
  studies: [
    'EMA 20 99,954.47 · EMA 50 100,216.57',
    'BB 20 2.0 100,722.54 104,996.85 96,448.22',
  ].map(wordsOf),
}
/** Los de la captura de Cayi. */
const many = {
  ...few,
  studies: [
    ...few.studies,
    ...[
      'TPO 30m · row 20 USDT · POC 95,880.00 · VA 94,520.00 99,460.00',
      'Volume profile ≈ from 1m candles · row 50 USDT · POC 95,950.00 · VA 93,750.00 100,000.00',
      'Entry price (avg) 100,300.00 (+1.2%)',
      'Marks LIQ',
    ].map(wordsOf),
  ],
}
const room = (width, height) => ({
  width: width - 12,
  height: height - 8,
  studies: studiesWidth({ pane: width, left: 10, width: width - 12, gap: 6, controls: 56 }),
  pane: { width, height },
  // Con Volume y %B de fábrica, sus separadores y el eje.
  chart: height + 2 * 91 + 28,
  ch: 7.2,
  line: 15,
  icon: 16,
  controls: 56,
})
/** Dónde queda la columna de los iconos, desde la izquierda del panel, si la fila más ancha no cabe. */
const column = (pane) => room(pane, 346).studies + 10 + 6

test('the icons column goes no further than 60 % of the pane, nor than 460 px, nor out of it', () => {
  assert.equal(column(1154), 0.6 * 1154)
  assert.equal(column(834), 0.6 * 834)
  // Donde el 60 % da menos de 460, los 460; y en uno estrecho, hasta donde llegue el panel.
  assert.equal(column(700), 460)
  assert.equal(column(530), 460)
  assert.equal(column(376), 376 - 12 - 56 + 16)
  // Sin saltos: un píxel más de panel nunca la mueve más de uno, ni hacia la izquierda.
  for (let pane = 60; pane < 1400; pane++) {
    const step = column(pane + 1) - column(pane)
    assert.ok(step >= 0 && step <= 1, `from ${pane}: ${step}`)
  }
})

test('the rows broken by that limit count, for what it covers and for what it yields', () => {
  // En su captura, solo el perfil de volumen se parte: una línea más.
  const rows = 15 + 5 * 16 + 30 + 16
  assert.equal(yieldedIn(many, room(834, 8 + rows + 2 * 15)), 0)
  assert.equal(yieldedIn(many, room(834, 8 + rows + 2 * 15 - 1)), 1)
  const free = { ...room(834, 346), studies: 834 - 12 - 56 }
  // Más baja y más ancha sin él; con él, el ancho es el de la vela.
  assert.ok(coverOf(many, room(834, 346)) !== coverOf(many, free))
  assert.ok(Math.abs(coverOf(many, room(834, 346)) - (79 * 7.2 * rows) / (834 * 346)) < 0.02)
})

test('words wrap at the spaces, as the browser does', () => {
  assert.equal(wrapped([3, 3, 3], 11), 1)
  assert.equal(wrapped([3, 3, 3], 10), 2)
  assert.equal(wrapped([3, 3, 3], 3), 3)
  // Una más ancha que la línea va sola, y no deja una línea vacía delante.
  assert.equal(wrapped([20], 5), 1)
  assert.equal(wrapped([2, 20, 2], 5), 3)
  assert.equal(wrapped([], 5), 1)
  assert.deepEqual(wordsOf(' EMA 20  1,234.50 '), [3, 2, 8])
})

test('the state of her capture folds alone; big charts, or few studies, do not', () => {
  assert.ok(coverOf(many, room(834, 346)) > COVER_FOLD, 'her chart at 1280×720')
  assert.ok(coverOf(few, room(834, 346)) < COVER_OPEN, 'the same with the factory studies')
  assert.ok(coverOf(many, room(1100, 626)) < COVER_OPEN, 'her studies at 1600×1000')
  // Lo que tapa nunca pasa de todo, y un panel sin tamaño no se abre.
  assert.equal(coverOf(many, room(200, 40)), 1)
  assert.equal(coverOf(few, { ...room(0, 0), pane: { width: 0, height: 0 } }), 1)
})

test('it does not come and go: folded over one limit, open again under a lower one', () => {
  const between = (COVER_FOLD + COVER_OPEN) / 2
  assert.ok(COVER_OPEN < COVER_FOLD)
  const tall = 818
  assert.equal(collapsesAlone(COVER_FOLD + 0.01, tall, null), true)
  assert.equal(collapsesAlone(COVER_FOLD + 0.01, tall, false), true)
  assert.equal(collapsesAlone(between, tall, false), false)
  assert.equal(collapsesAlone(between, tall, true), true)
  assert.equal(collapsesAlone(between, tall, null), false)
  assert.equal(collapsesAlone(COVER_OPEN - 0.01, tall, true), false)
})

test('a low chart starts folded, whatever it covers, and opens again a bit further up', () => {
  assert.deepEqual([HEIGHT_FOLD, HEIGHT_OPEN], [700, 730])
  const little = 0.01
  const at = (before) =>
    [699, 700, 729, 730].map((height) => collapsesAlone(little, height, before))
  // Al decidir por primera vez y si estaba abierta, a los 700; si ya estaba recogida, a los 730.
  assert.deepEqual(at(null), [true, false, false, false])
  assert.deepEqual(at(false), [true, false, false, false])
  assert.deepEqual(at(true), [true, true, true, false])
  /** Cómo va quedando al pasar por esos altos, desde cómo estaba. */
  const along = (heights, start) => {
    let folded = start
    return heights.map((height) => (folded = collapsesAlone(little, height, folded)))
  }
  assert.deepEqual(along([699, 700, 729, 730, 729, 700, 699, 700], true), [
    true,
    true,
    true,
    false,
    false,
    false,
    true,
    true,
  ])
  // Con alto de sobra, manda lo que tapa.
  assert.equal(collapsesAlone(COVER_FOLD + 0.01, 1000, false), true)
  // Los de Cayi, medidos: a 1280×720, también maximizada, recogida con los de fábrica; a 1600×1000, no.
  for (const height of [538, 652]) assert.equal(collapsesAlone(0.1, height, null), true)
  assert.equal(collapsesAlone(0.21, 818, null), false)
})

test('open and short of room, it yields the studies, then the notes, then to one line each', () => {
  const order = []
  for (let height = 400; height >= 60; height -= 2) {
    const y = yieldedIn(many, room(834, height))
    if (order.at(-1) !== y) order.push(y)
  }
  assert.deepEqual(order, [0, 1, 2])
  // Estrecho, la vela se parte en varias líneas y al final va en una.
  assert.equal(yieldedIn(many, room(220, 80)), 3)
  // Con lo que queda en cada paso, cabe: 8 px de margen y, sin indicadores ni notas, vela y pie.
  assert.equal(yieldedIn(many, room(834, 8 + 15 + 16)), 2)
  assert.equal(yieldedIn(many, room(834, 8 + 15 + 16 - 1)), 3)
})

test('the room for the notes counts always, whatever the candle under the cursor says', () => {
  const rows = 15 + 6 * 16 + 16
  assert.equal(yieldedIn(many, room(1154, 8 + rows + 2 * 15)), 0)
  assert.equal(yieldedIn(many, room(1154, 8 + rows + 2 * 15 - 1)), 1)
})

test('the row of a strip goes in one line when it would leave its strip', () => {
  const volume = wordsOf('Volume 40,582.65 · EMA 5 19,601.93 · EMA 10 15,721.98')
  const fit = (width, height) => stripFit(volume, room(width, 346), height, false)
  assert.deepEqual(fit(834, 40), { oneLine: false, logo: 'usual' })
  assert.deepEqual(fit(240, 40), { oneLine: true, logo: 'usual' })
  assert.deepEqual(fit(240, 90), { oneLine: false, logo: 'usual' })
})

test('in the lowest strip the logo gives way, never the row', () => {
  const percentB = wordsOf('%B 20 2.0 -0.27')
  const logo = (height) => stripFit(percentB, room(376, 168), height, true)
  // De fábrica, 90; el suelo de un gráfico apretado, 40: uno sobre otro, sin tocarse.
  assert.deepEqual(logo(90), { oneLine: false, logo: 'usual' })
  assert.deepEqual(logo(49), { oneLine: false, logo: 'usual' })
  assert.deepEqual(logo(48), { oneLine: false, logo: 'low' })
  assert.deepEqual(logo(40), { oneLine: false, logo: 'low' })
  assert.deepEqual(logo(39), { oneLine: false, logo: 'low' })
  // Lo menos que deja la librería al arrastrar: no caben, y el logo va al otro lado.
  assert.deepEqual(logo(30), { oneLine: true, logo: 'aside' })
})
