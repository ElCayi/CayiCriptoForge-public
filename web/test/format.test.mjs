// Los números truncados hacia abajo (formatFloor de src/format.ts): la cifra de un DSR, que se
// enseña junto a su listón y nunca puede leerse por encima de lo que es.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const { formatFloor } = await import('../src/format.ts')

const BAR = 0.95

test('a DSR just below the bar never reads as the bar', () => {
  // Redondeado, 0.9496 se leería "0.950" al lado de "Cannot freeze".
  const shown = [
    [0.9496, '0.949'],
    [0.94999999, '0.949'],
    [0.9499999999999998, '0.949'],
    [0.95, '0.950'],
    [0.9504, '0.950'],
    [0.951, '0.951'],
    [0.9996, '0.999'],
    [1, '1.000'],
    [0.0005, '0.000'],
    [0, '0.000'],
    [0.1 + 0.2, '0.300'],
  ]
  for (const [x, text] of shown) assert.equal(formatFloor(x, 3), text, String(x))
})

test('what is read is never above the figure, and is on its side of the bar', () => {
  // Los mismos casos que el test de `judge.dsr_text`: cerca del listón y en todo el rango.
  let seed = 7
  const random = () => {
    seed = (seed * 1103515245 + 12345) % 2 ** 31
    return seed / 2 ** 31
  }
  const near = Array.from({ length: 2000 }, () => BAR + (random() - 0.5) * 4e-3)
  const anywhere = Array.from({ length: 2000 }, random)
  for (const x of [...near, ...anywhere]) {
    const read = Number(formatFloor(x, 3))
    assert.ok(read <= x && read > x - 1e-3, `${x} reads ${read}`)
    assert.equal(read >= BAR, x >= BAR, `${x} reads ${read}`)
  }
})

test('other decimals, and a negative number, go down too', () => {
  assert.equal(formatFloor(1.239, 2), '1.23')
  assert.equal(formatFloor(1234.5678, 1), '1,234.5')
  assert.equal(formatFloor(-0.9496, 3), '-0.950')
})

test('utcText and ago: the times of the Data page, in UTC and coarse', async () => {
  const { ago, utcText } = await import('../src/format.ts')
  assert.equal(utcText('2026-11-28T00:37:00Z'), '2026-11-28 00:37 UTC')
  const at = '2026-11-30T23:00:00Z'
  assert.equal(ago('2026-11-28T00:37:00Z', at), '2 d 22 h ago')
  assert.equal(ago('2026-11-30T19:55:00Z', at), '3 h 5 min ago')
  assert.equal(ago('2026-11-30T22:20:00Z', at), '40 min ago')
  // Un reloj que va por detrás del de la vela no da tiempos negativos.
  assert.equal(ago('2026-12-01T00:00:00Z', at), '0 min ago')
})
