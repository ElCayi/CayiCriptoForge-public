// Las velas reconstruidas (src/shown.ts): cuáles se marcan en cada marco, los tramos que se
// sombrean y lo que dicen la leyenda y Alt+C.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const { markedRanges, RECONSTRUCTED, RECONSTRUCTED_RUN, reconstructedCandles, reconstructedNote } =
  await import('../src/shown.ts')

const M = 60
/** Minutos reconstruidos como los da /chart: tramos [primero, último], en minutos. */
const minutes = (...spans) => ({
  start: spans.map(([first]) => first * M),
  end: spans.map(([, last]) => last * M),
})
const at = (...ms) => ms.map((m) => m * M)

test('the texts decided by Cayi: the 1m candle, and in 5m and larger, the run', () => {
  assert.equal(RECONSTRUCTED, 'reconstructed (CryptoHFTData, checked vs 5m)')
  assert.equal(RECONSTRUCTED_RUN, 'run executed on reconstructed 1m (CryptoHFTData, checked vs 5m)')
  assert.equal(reconstructedNote('1m'), RECONSTRUCTED)
  for (const tf of ['5m', '15m', '1h', '4h', '1d', '1w'])
    assert.equal(reconstructedNote(tf), RECONSTRUCTED_RUN)
})

test('in 1m, the candles inside a span, both ends included', () => {
  const times = at(0, 1, 2, 3, 4, 5, 6, 7, 8, 9)
  const marked = reconstructedCandles('1m', times, minutes([2, 4], [7, 7], [20, 30]))
  assert.deepEqual([...marked], at(2, 3, 4, 7))
  assert.deepEqual([...reconstructedCandles('1m', times, minutes())], [])
  // Un tramo que empieza antes de las velas y otro que acaba después.
  assert.deepEqual([...reconstructedCandles('1m', times, minutes([-5, 0], [9, 12]))], at(0, 9))
})

test('in 1m, the run’s execution bar changes nothing', () => {
  const times = at(0, 1, 2, 3)
  for (const bar of [undefined, '1m', '5m', '1h'])
    assert.deepEqual([...reconstructedCandles('1m', times, minutes([1, 2]), bar)], at(1, 2), bar)
})

test('in 15m and 1h, of a run executed in 1m, the candles with any reconstructed minute', () => {
  // Como el run real: de 19:09 a 01:14 y de 01:20 a 04:25 (en minutos desde las 00:00).
  const spans = minutes([19 * 60 + 9, 25 * 60 + 14], [25 * 60 + 20, 28 * 60 + 25])
  const hours = Array.from({ length: 30 }, (_, h) => h * 60)
  assert.deepEqual(
    [...reconstructedCandles('1h', at(...hours), spans, '1m')],
    at(...hours.slice(19, 29)),
  )
  const quarters = Array.from({ length: 30 * 4 }, (_, q) => q * 15)
  const marked = [...reconstructedCandles('15m', at(...quarters), spans, '1m')]
  // La primera, la de 19:00 (19:09 cae dentro); la última, la de 04:15 (04:25 cae dentro). Las de
  // 01:15 y 01:30 rodean el hueco de 01:15 a 01:19, y las dos tienen minutos reconstruidos.
  assert.deepEqual(marked, at(...quarters.filter((q) => q >= 19 * 60 && q <= 28 * 60 + 15)))
})

test('in 5m and larger, a run not executed in 1m marks nothing', () => {
  const times = at(0, 60, 120)
  for (const bar of [undefined, '5m', '1h'])
    for (const tf of ['5m', '15m', '1h', '4h', '1d', '1w'])
      assert.deepEqual(
        [...reconstructedCandles(tf, times, minutes([0, 179]), bar)],
        [],
        `${tf} ${bar}`,
      )
})

test('a larger candle is marked by its last minute, not by the first one of the next', () => {
  const times = at(0, 60, 120)
  // El minuto 59 es el último de la vela de 0; el 60, el primero de la de 60.
  assert.deepEqual([...reconstructedCandles('1h', times, minutes([59, 59]), '1m')], at(0))
  assert.deepEqual([...reconstructedCandles('1h', times, minutes([60, 60]), '1m')], at(60))
  // Un tramo que empieza en el último minuto de una vela y acaba en el primero de la otra.
  assert.deepEqual([...reconstructedCandles('1h', times, minutes([59, 60]), '1m')], at(0, 60))
  // En 15m, igual: el 14 marca la de 0 y el 15, la de 15.
  const quarters = at(0, 15, 30)
  assert.deepEqual([...reconstructedCandles('15m', quarters, minutes([14, 14]), '1m')], at(0))
  assert.deepEqual([...reconstructedCandles('15m', quarters, minutes([15, 15]), '1m')], at(15))
})

test('each run of marked candles is shaded edge to edge, and a data gap splits it', () => {
  // Velas de 0 a 9, con un hueco antes de la 7 (faltan la 5 y la 6): posiciones 0 a 7.
  const times = at(0, 1, 2, 3, 4, 7, 8, 9)
  const gaps = new Map([[7 * M, 2]])
  const marked = new Set(at(1, 2, 4, 7, 8))
  assert.deepEqual(markedRanges(times, marked, gaps), [
    { from: 0.5, to: 2.5 },
    { from: 3.5, to: 4.5 },
    { from: 4.5, to: 6.5 },
  ])
  assert.deepEqual(markedRanges(times, new Set(), gaps), [])
  assert.deepEqual(markedRanges(times, new Set(times), new Map()), [{ from: -0.5, to: 7.5 }])
})
