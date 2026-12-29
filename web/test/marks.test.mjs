// Las marcas del run (src/marks.ts): qué dicen en la leyenda y en lo que se copia, sus pastillas y
// la raya de la parada, con las marcas de /chart (`events`, panel/events.py).
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { COLORS } from '../src/theme.ts'
import './src-imports.mjs'

const { END_TEXT, liquidationFills, liquidationLine, markKinds, markText, runMarks, stopTimes } =
  await import('../src/marks.ts')

/** Lo que daría /api/help (metric_help.STOP_REASONS). */
const reasons = (code) => ({ 'out of range': 'Out of range' })[code] ?? null

const mark = (kind, over = {}) => ({
  kind,
  time: 3600,
  ts: 3_600_000,
  fills: [7],
  fill: 7,
  price: 9792.081952,
  ...over,
})

test('a liquidation says how, at what price, that it is the candle price, and its loss by the forfeit sign', () => {
  const market = mark('liquidation', { backstop: false, liquidation_loss: null, forfeit: null })
  assert.equal(markText(market), 'Liquidated (market) at 9,792.08 (candle price, not mark)')
  const backstop = mark('liquidation', {
    backstop: true,
    liquidation_loss: -760.1967,
    forfeit: 87.1786,
  })
  assert.equal(
    markText(backstop),
    'Liquidated (backstop) at 9,792.08 (candle price, not mark), taken at 2/3 of maintenance ' +
      'margin (pessimistic assumption) · Liquidation loss -760.20\u00a0USDC: margin left not ' +
      'returned (forfeit +87.18)',
  )
  // Por el signo del forfeit, nunca por la bandera backstop (una backstop tras un hueco).
  const past = { ...backstop, forfeit: -12.5 }
  assert.match(markText(past), /-760\.20\u00a0USDC: loss capped at the margin \(forfeit -12\.50\)$/)
  const none = { ...market, liquidation_loss: -175.4, forfeit: 0 }
  assert.match(
    markText(none),
    /-175\.40\u00a0USDC: no margin taken beyond the closed rows \(forfeit 0\)$/,
  )
  const unknown = { ...market, liquidation_loss: 'not available', forfeit: 'not available' }
  assert.match(markText(unknown), / · Liquidation loss not available$/)
  // Un run antiguo, sin la bandera.
  const old = mark('liquidation', { backstop: null })
  assert.equal(markText(old), 'Liquidated at 9,792.08 (candle price, not mark)')
})

test('the line atop the Run card: only if liquidated, with the loss and the forfeit by its sign', () => {
  const stop = mark('stop', { first: true, reason: 'out of range', detail: null })
  assert.equal(liquidationLine([]), null)
  assert.equal(liquidationLine([stop, mark('end')]), null)
  const liq = (over) =>
    mark('liquidation', {
      backstop: true,
      price: 92841.987,
      liquidation_loss: -760.1967,
      forfeit: 87.1786,
      forfeit_reason: null,
      ...over,
    })
  const head = 'Liquidated (backstop) at 92,841.99 · Liquidation loss -760.20\u00a0USDC'
  assert.equal(
    liquidationLine([stop, liq({})]),
    `${head} (margin left not returned, forfeit +87.18)`,
  )
  assert.equal(
    liquidationLine([liq({ forfeit: -12.3449 })]),
    `${head} (loss capped at the margin, forfeit -12.34)`,
  )
  // Con 0 también se dice (en Trades no sale la línea, Fz-0-a; aquí es la respuesta).
  assert.equal(
    liquidationLine([liq({ backstop: false, forfeit: 0 })]),
    'Liquidated (market) at 92,841.99 · Liquidation loss -760.20\u00a0USDC (no margin taken ' +
      'beyond the closed rows, forfeit 0)',
  )
  // Sin cifra: "forfeit not available" con el motivo del servidor, sea null o "not available".
  const why = 'the cross liquidation took the whole account'
  assert.equal(
    liquidationLine([
      liq({ liquidation_loss: 'not available', forfeit: null, forfeit_reason: why }),
    ]),
    `Liquidated (backstop) at 92,841.99 · Liquidation loss not available (forfeit not ` +
      `available: ${why})`,
  )
  assert.match(
    liquidationLine([liq({ liquidation_loss: 'not available', forfeit: 'not available' })]),
    /Liquidation loss not available \(forfeit not available\)$/,
  )
  // A null sin motivo, el respaldo de Trades (forfeitLine, Fz-0-a).
  assert.match(
    liquidationLine([liq({ liquidation_loss: 'not available', forfeit: null })]),
    /Liquidation loss not available \(forfeit not available: it cannot be computed\)$/,
  )
  // Uno que redondea a 0.00, con cualquier signo, lleva el texto del 0: el sentido no contradice
  // la cifra que se enseña (en la ficha y en la vela).
  for (const forfeit of [0.004, -0.004, 0.0049]) {
    assert.equal(
      liquidationLine([liq({ forfeit })]),
      `${head} (no margin taken beyond the closed rows, forfeit 0.00)`,
    )
    assert.match(
      markText(liq({ forfeit })),
      /USDC: no margin taken beyond the closed rows \(forfeit 0\.00\)$/,
    )
  }
  assert.equal(
    liquidationLine([liq({ forfeit: 0.005 })]),
    `${head} (margin left not returned, forfeit +0.01)`,
  )
  assert.equal(
    liquidationLine([liq({ forfeit: -0.006 })]),
    `${head} (loss capped at the margin, forfeit -0.01)`,
  )
  // Fuera de un grid, sin reparto: solo cómo y a qué precio.
  assert.equal(
    liquidationLine([liq({ backstop: false, liquidation_loss: null, forfeit: null })]),
    'Liquidated (market) at 92,841.99',
  )
})

test('a stop says why, from STOP_REASONS; later orders of the same stop are its close', () => {
  const first = mark('stop', { first: true, reason: 'out of range', detail: null, price: 74474.7 })
  const later = mark('stop', { first: false, ts: 3_660_000, reason: 'out of range', price: 74480 })
  const events = [first, later]
  assert.equal(markText(first, reasons), 'Grid stopped: Out of range, closed at 74,474.70')
  assert.equal(markText(later, reasons), 'Stop close at 74,480.00')
  const flat = mark('stop', {
    first: true,
    reason: 'order rejected',
    detail: 'x',
    fills: [],
    fill: null,
    price: null,
  })
  // Un código sin nombre, tal cual.
  assert.equal(markText(flat, reasons), 'Grid stopped: order rejected (x), no position to close')
  assert.deepEqual(stopTimes(events), [3600])
  assert.deepEqual(
    runMarks(events, () => 'buy').map((m) => m.text),
    ['STOP', 'STOP CLOSE'],
  )
  // Sin la vela de la parada, la orden posterior sigue siendo su cierre: lo dice el servidor.
  assert.deepEqual(stopTimes([later]), [])
  assert.deepEqual(
    runMarks([later], () => 'buy').map((m) => m.text),
    ['STOP CLOSE'],
  )
})

test('the marks: a pill for the liquidation and the stop, a plain text for the end of data', () => {
  const events = [
    mark('end', { time: 60, fill: 3 }),
    mark('liquidation', { fill: 4, fills: [4, 5] }),
    mark('stop', { first: true, fill: null, fills: [], price: null }),
  ]
  const sides = { 3: 'sell', 4: 'sell' }
  assert.deepEqual(
    runMarks(events, (n) => sides[n]),
    [
      {
        time: 60,
        price: 9792.081952,
        side: 'sell',
        text: END_TEXT,
        color: COLORS.markEnd,
        boxed: false,
      },
      {
        time: 3600,
        price: 9792.081952,
        side: 'sell',
        text: 'LIQ',
        color: COLORS.markLiq,
        boxed: true,
      },
      { time: 3600, price: null, side: null, text: 'STOP', color: COLORS.markStop, boxed: true },
    ],
  )
  assert.deepEqual([...liquidationFills(events)], [4, 5])
  assert.match(markText(events[0]), /^End of data: .* \(not a signal\)$/)
})

test('the Marks row names the kinds there are, once each, in order', () => {
  const events = [mark('stop'), mark('stop', { ts: 1 }), mark('end'), mark('liquidation')]
  assert.deepEqual(markKinds(events), ['STOP', END_TEXT, 'LIQ'])
  assert.deepEqual(markKinds([]), [])
})
