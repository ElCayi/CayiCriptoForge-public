// El tamaño de los triángulos de los fills (src/charts/lwc/fillsize.ts): por el ancho de las velas
// y, antes de que dos de una vela se pisen, por el hueco entre ellos.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { commonSize, fillSize, shows, tightestRoom } from '../src/charts/lwc/fillsize.ts'

const buy = (index, y) => ({ index, y, side: 'buy' })
const sell = (index, y) => ({ index, y, side: 'sell' })

test('with room, 60 % of the candle, odd, from 11×6 to 23×13', () => {
  assert.deepEqual(fillSize(0), { width: 11, height: 6 })
  assert.deepEqual(fillSize(23.53), { width: 15, height: 8 })
  assert.deepEqual(fillSize(38.71), { width: 23, height: 13 })
  assert.deepEqual(fillSize(1000), { width: 23, height: 13 })
})

test('with little room, the largest odd width that fits, never below 11×6', () => {
  assert.deepEqual(fillSize(1000, 13), { width: 23, height: 13 })
  assert.deepEqual(fillSize(1000, 12.9), { width: 21, height: 12 })
  assert.deepEqual(fillSize(1000, 10), { width: 17, height: 9 })
  assert.deepEqual(fillSize(1000, 1), { width: 11, height: 6 })
  assert.deepEqual(fillSize(23.53, 100), { width: 15, height: 8 }) // el hueco no los agranda
})

test('two on the same side fit in their distance minus one background row', () => {
  assert.equal(tightestRoom([buy(3, 100), buy(3, 110)]), 9)
  assert.equal(tightestRoom([sell(3, 110), sell(3, 100)]), 9)
})

test('a buy above a sell face each other: half fits', () => {
  assert.equal(tightestRoom([buy(3, 100), sell(3, 110)]), 5)
})

test('a sell above a buy, the hourglass or different candles do not overlap', () => {
  assert.equal(tightestRoom([sell(3, 100), buy(3, 110)]), Infinity)
  assert.equal(tightestRoom([buy(3, 100), sell(3, 100)]), Infinity)
  assert.equal(tightestRoom([buy(3, 100), buy(4, 101), sell(5, 102)]), Infinity)
  assert.equal(tightestRoom([buy(3, 100), buy(3, 100)]), Infinity) // la misma punta
})

test('a sell faces the buy above even with another buy on its row', () => {
  // La compra de 110 y la venta de 110 forman el reloj de arena; la de 100 cuelga sobre la venta.
  for (const order of [
    [buy(3, 100), buy(3, 110), sell(3, 110)],
    [buy(3, 100), sell(3, 110), buy(3, 110)],
  ])
    assert.equal(tightestRoom(order), 5)
})

test('the tightest candle decides, and only within each candle', () => {
  // La vela 1 deja 29 px; la 2, 4. La compra de la vela 4, sola, no aprieta a nadie, aunque esté
  // a 2 px de la de la vela 2.
  const marks = [buy(1, 0), buy(1, 30), buy(2, 0), sell(2, 8), buy(4, 2)]
  assert.equal(tightestRoom(marks), 4)
  assert.equal(tightestRoom(marks.slice(0, 2)), 29)
})

// En una pantalla con más de un píxel por px CSS (aquí, 1,25), las puntas y los altos se
// cuentan en filas del dispositivo, y el fondo entre dos es una fila o los px CSS de GAP.
test('on HiDPI screens, room is counted in device rows', () => {
  assert.deepEqual(fillSize(1000, tightestRoom([buy(3, 0), buy(3, 15)], 1.25), 1.25), {
    width: 19,
    height: 11,
  })
  assert.deepEqual(fillSize(1000, tightestRoom([buy(3, 0), buy(3, 15)], 1.5), 1.5), {
    width: 15,
    height: 8,
  })
  assert.deepEqual(fillSize(1000, tightestRoom([buy(3, 0), buy(3, 15)], 2), 2), {
    width: 11,
    height: 6,
  })
  assert.deepEqual(fillSize(1000, tightestRoom([buy(3, 0), sell(3, 30)], 2), 2), {
    width: 13,
    height: 7,
  })
})

test('on any screen, the size chosen leaves a background row and is the largest that does', () => {
  // Las filas de fondo entre dos triángulos de `rows` filas con las puntas a `d` filas.
  const background = (pair, d, rows) => (pair === 'same' ? d - rows : d - 2 * rows + 1)
  const rowsAt = (width, ratio) => Math.max(2, Math.round(Math.round((width * 5) / 9) * ratio))
  for (const ratio of [1, 1.25, 1.5, 2])
    for (const pair of ['same', 'facing'])
      for (let d = 1; d <= 80; d++) {
        const marks = pair === 'same' ? [buy(3, 0), buy(3, d)] : [buy(3, 0), sell(3, d)]
        const { width } = fillSize(1000, tightestRoom(marks, ratio), ratio)
        const gap = Math.max(1, Math.round(ratio))
        const where = `${pair} at ${d} rows, ratio ${ratio}: ${width}`
        if (width > 11) assert.ok(background(pair, d, rowsAt(width, ratio)) >= gap, where)
        if (width < 23) assert.ok(background(pair, d, rowsAt(width + 2, ratio)) < gap, where)
      }
})

test('the common size is fillSize with the tightest room, even when it skips the fills', () => {
  // Con velas de menos de 20 px ya sale el mínimo y no se miran los fills; con más, sí.
  const marks = [buy(3, 0), buy(3, 4), sell(3, 9), buy(5, 0), sell(5, 30)]
  for (const ratio of [1, 1.25, 1.5, 2])
    for (let spacing = 0; spacing <= 60; spacing += 0.5)
      for (let k = 0; k <= marks.length; k++) {
        const some = marks.slice(0, k)
        assert.deepEqual(
          commonSize(spacing, some, ratio),
          fillSize(spacing, tightestRoom(some, ratio), ratio),
          `${spacing} px, ${k} fills, ratio ${ratio}`,
        )
      }
  assert.deepEqual(commonSize(10, marks), { width: 11, height: 6 })
  assert.deepEqual(commonSize(1000, marks), { width: 11, height: 6 })
  assert.deepEqual(commonSize(1000, marks.slice(3)), { width: 23, height: 13 })
})

// Si un fill cuenta para el tamaño (fills.ts): si asoma su triángulo con el borde, en un lienzo de
// 800×400 píxeles del dispositivo. Con 23×13 y 1 px de borde, a ratio 1 ocupa 12 columnas a cada
// lado de la punta y 13 filas más el borde; a 1,5, 17 + 1 columnas y 20 filas más el borde.
const canvas = { width: 800, height: 400 }
const largest = { width: 23, height: 13 }
const footprints = [
  { ratio: 1, across: 12, rows: 13 },
  { ratio: 1.5, across: 18, rows: 20 },
]

test('a sell above the top edge or a buy below the bottom one does not show', () => {
  for (const { ratio, rows } of footprints) {
    const at = (side, tip) => shows({ cx: 400, tip, side }, largest, canvas, ratio, ratio)
    const where = (side, tip) => `${side} at row ${tip}, ratio ${ratio}`
    // La venta se apoya en su punta: con la punta por encima de la fila 0 solo asoma su borde, en
    // la -1. La compra cuelga de ella y asoma hasta con la punta `rows` filas por encima.
    for (let above = 2; above <= rows + 1; above++) {
      assert.equal(at('sell', -above), false, where('sell', -above))
      assert.equal(at('buy', -above), above <= rows, where('buy', -above))
    }
    assert.equal(at('sell', -1), true, where('sell', -1))
    // Y lo simétrico en el borde de abajo, la fila 399.
    for (let below = 2; below <= rows + 1; below++) {
      const tip = canvas.height - 1 + below
      assert.equal(at('buy', tip), false, where('buy', tip))
      assert.equal(at('sell', tip), below <= rows, where('sell', tip))
    }
    assert.equal(at('buy', canvas.height), true, where('buy', canvas.height))
  }
})

test('on the left and right edges, half the base and the border show', () => {
  for (const { ratio, across } of footprints)
    for (const side of ['buy', 'sell']) {
      const at = (cx) => shows({ cx, tip: 200, side }, largest, canvas, ratio, ratio)
      const where = (cx) => `${side} at column ${cx}, ratio ${ratio}`
      assert.equal(at(-across), true, where(-across))
      assert.equal(at(-across - 1), false, where(-across - 1))
      assert.equal(at(canvas.width - 1 + across), true, where(canvas.width - 1 + across))
      assert.equal(at(canvas.width + across), false, where(canvas.width + across))
    }
})

test('what counts is the size the candles allow, not the largest', () => {
  // Con 22 px por vela, las velas dan 13×7: 6 + 1 columnas y 7 filas más el borde a ratio 1. Una
  // vela con la punta 8 columnas fuera no asoma ni a ese tamaño, aunque a 23×13 asomaría.
  const free = fillSize(22)
  assert.deepEqual(free, { width: 13, height: 7 })
  const at = (cx, tip, side, size) => shows({ cx, tip, side }, size, canvas, 1, 1)
  assert.equal(at(-7, 200, 'buy', free), true)
  assert.equal(at(-8, 200, 'buy', free), false)
  assert.equal(at(-8, 200, 'buy', largest), true)
  assert.equal(at(canvas.width + 7, 200, 'sell', free), false)
  assert.equal(at(200, -7, 'buy', free), true)
  assert.equal(at(200, -8, 'buy', free), false)
  assert.equal(at(200, -8, 'buy', largest), true)
})
