// La tabla virtual del panel de trades (src/vtable.ts): qué filas van al documento y el orden y
// los filtros sobre una lista de índices.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'

const { filteredIndices, OVERSCAN, ROW_HEIGHT, sortedOrder, visibleWindow } = await import(
  '../src/vtable.ts'
)

test('with 100,000 rows, the table draws only the rows in view and a few more', () => {
  const count = 100_000
  const viewport = 600
  for (const scrollTop of [0, 1234.5, ROW_HEIGHT * 50_000, ROW_HEIGHT * count - viewport]) {
    const { from, to } = visibleWindow(scrollTop, viewport, count)
    assert.ok(to - from < 100, `${to - from} rows at ${scrollTop}`)
    // Las que se ven, todas dentro.
    const first = Math.floor(scrollTop / ROW_HEIGHT)
    const last = Math.ceil((scrollTop + viewport) / ROW_HEIGHT) - 1
    assert.ok(from <= first && to > Math.min(last, count - 1), `${from}..${to} at ${scrollTop}`)
  }
  assert.deepEqual(visibleWindow(0, viewport, count), {
    from: 0,
    to: Math.ceil(viewport / ROW_HEIGHT) + OVERSCAN,
  })
  // Al final no pasa de la última, y con pocas filas, todas.
  assert.equal(visibleWindow(ROW_HEIGHT * count, viewport, count).to, count)
  assert.deepEqual(visibleWindow(0, viewport, 5), { from: 0, to: 5 })
  assert.deepEqual(visibleWindow(0, viewport, 0), { from: 0, to: 0 })
})

test('sorting and filtering work on a list of indices, not on the data', () => {
  const closed = [30, null, 10, 30, 20]
  const value = (i) => closed[i]
  // De mayor a menor: lo abierto (null) arriba, y a igualdad, por el orden de los datos.
  assert.deepEqual(sortedOrder([0, 1, 2, 3, 4], value, -1), [1, 0, 3, 4, 2])
  assert.deepEqual(sortedOrder([0, 1, 2, 3, 4], value, 1), [2, 4, 0, 3, 1])
  const kept = filteredIndices(5, (i) => i !== 3)
  assert.deepEqual(kept, [0, 1, 2, 4])
  assert.deepEqual(sortedOrder(kept, value, -1), [1, 0, 4, 2])
  // 100.000 filas se ordenan y se filtran sin tocar los datos.
  const many = Array.from({ length: 100_000 }, (_, i) => (i * 7919) % 100_000)
  const order = sortedOrder(
    filteredIndices(many.length, (i) => i % 2 === 0),
    (i) => many[i],
    -1,
  )
  assert.equal(order.length, 50_000)
  assert.ok(order.every((i, k) => k === 0 || many[order[k - 1]] >= many[i]))
})
