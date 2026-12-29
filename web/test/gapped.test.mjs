// Las líneas con huecos (src/charts/lwc/gapped.ts): la librería no corta una línea en un null, así
// que el tramo que cruzaría el hueco va transparente; en escalera, con puntos de relleno.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { gappedConflation, gappedPoints, HIDDEN } from '../src/charts/lwc/gapped.ts'

const times = (n) => Array.from({ length: n }, (_, i) => i * 60)
/** Cada punto como [valor, si se ve]: null el instante vacío. */
const shape = (points) => points.map((p) => ('value' in p ? [p.value, p.color !== HIDDEN] : null))

test('a straight line hides the stretch from the point before each gap', () => {
  assert.deepEqual(shape(gappedPoints(times(5), [null, 1, 2, null, 3])), [
    null,
    [1, true],
    [2, false],
    null,
    [3, true],
  ])
})

test('a step line fills a gap with hidden points at its two ends', () => {
  // El 2 llega hasta el primer instante del hueco, y desde el último el 3 sube cero.
  assert.deepEqual(shape(gappedPoints(times(7), [1, 2, null, null, null, 3, 4], true)), [
    [1, true],
    [2, true],
    [2, false],
    null,
    [3, false],
    [3, true],
    [4, true],
  ])
})

test('a one-candle gap gets one hidden point, with the value after it', () => {
  assert.deepEqual(shape(gappedPoints(times(3), [2, null, 3], true)), [
    [2, true],
    [3, false],
    [3, true],
  ])
})

test('a gap at the end gets only its first point; one at the start, none', () => {
  assert.deepEqual(shape(gappedPoints(times(5), [null, 1, 2, null, null], true)), [
    null,
    [1, true],
    [2, true],
    [2, false],
    null,
  ])
})

test('lines with a gap are never fused; a step line also with one at the end', () => {
  assert.equal(gappedConflation([1, 2, 3]), undefined)
  assert.equal(gappedConflation([null, 1, 2]), undefined)
  assert.equal(gappedConflation([1, null, 2]), 0.001)
  assert.equal(gappedConflation([1, 2, null]), undefined)
  assert.equal(gappedConflation([1, 2, null], { steps: true }), 0.001)
  assert.equal(gappedConflation([null, 1, 2], { steps: true }), undefined)
  assert.equal(gappedConflation([1, 2, 3], { unfused: true }), 0.001)
})

test('a step line is cut before each break, hiding that rise and that one value', () => {
  assert.deepEqual(shape(gappedPoints(times(4), [10, 10, 90, 90], true, [2])), [
    [10, true],
    [10, true],
    [90, false],
    [90, true],
  ])
  // Junto a un hueco, o sin valor a un lado, no hay nada que cortar.
  assert.deepEqual(shape(gappedPoints(times(3), [10, null, 90], true, [2])), [
    [10, true],
    [90, false],
    [90, true],
  ])
})
