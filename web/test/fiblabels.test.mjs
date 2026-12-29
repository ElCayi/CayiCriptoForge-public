// Qué etiquetas de un Fibonacci se enseñan (src/drawing/fiblabels.ts) y que los precios de sus
// niveles son los de la librería: lo puro, sin el navegador.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const { FIB_LABEL_HEIGHT, fibPrice, shownFibLabels } = await import('../src/drawing/fiblabels.ts')

const COEFFS = [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1, 1.618, 2.618, 3.618, 4.236]
/** Los niveles de fábrica con `span` píxeles del 0 al 1. */
const levels = (span) => COEFFS.map((coeff) => ({ coeff, y: 500 - coeff * span }))
const shownAt = (span) => [...shownFibLabels(levels(span))].sort((a, b) => a - b)

test('with room, every level says its price', () => {
  assert.deepEqual(shownAt(200), COEFFS)
})

test('whatever the size, no two labels of a drawing overlap', () => {
  for (let span = 0; span <= 300; span++) {
    const ys = levels(span)
      .filter(({ coeff }) => shownFibLabels(levels(span)).has(coeff))
      .map((l) => l.y)
      .sort((a, b) => a - b)
    assert.ok(ys.length > 0)
    for (let i = 1; i < ys.length; i++)
      assert.ok(ys[i] - ys[i - 1] >= FIB_LABEL_HEIGHT, `${span} px: ${ys}`)
  }
})

test('0, 1, 0.5 and 0.618 are the last to go', () => {
  assert.deepEqual(
    shownAt(130),
    [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1, 1.618, 2.618, 3.618, 4.236],
  )
  assert.deepEqual(shownAt(128).slice(0, 2), [0, 0.236])
  // Entre el 0 y el 1 ya no caben los siete: ceden los de en medio, no ellos.
  assert.deepEqual(
    shownAt(40).filter((c) => c <= 1),
    [0, 0.5, 1],
  )
  assert.deepEqual(
    shownAt(20).filter((c) => c <= 1),
    [0, 1],
  )
  assert.equal(shownAt(8).includes(0), true)
})

test('the price of a level, as the library works it out', () => {
  const retracement = { kind: 'fib-retracement', prices: [100, 200], reverse: false, log: false }
  assert.equal(fibPrice(retracement, 0), 200)
  assert.equal(fibPrice(retracement, 1), 100)
  assert.equal(fibPrice(retracement, 0.5), 150)
  assert.equal(fibPrice({ ...retracement, reverse: true }, 0), 100)
  assert.ok(Math.abs(fibPrice({ ...retracement, log: true }, 0.5) - Math.sqrt(100 * 200)) < 1e-9)
  const extension = {
    kind: 'trend-based-fib-extension',
    prices: [100, 150, 120],
    reverse: false,
    log: false,
  }
  assert.equal(fibPrice(extension, 0), 120)
  assert.equal(fibPrice(extension, 1), 170)
  assert.equal(fibPrice({ ...extension, reverse: true }, 1), 70)
  assert.equal(fibPrice({ ...retracement, kind: 'trend-line' }, 0.5), null)
  assert.equal(fibPrice({ ...retracement, prices: [100] }, 0.5), null)
})
