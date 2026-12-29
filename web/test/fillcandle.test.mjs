// La vela de un fill, para el salto desde el panel de trades (candleOfFill, src/shown.ts): la
// `time` que manda /chart con él, nunca una cuenta propia.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const { candleOfFill, shownFrom } = await import('../src/shown.ts')
const { configOf, DEFAULT_SETTINGS } = await import('../src/studies.ts')

test('the jump goes to the candle /chart sends with the fill, never to one worked out here', () => {
  const HOUR = 3600
  const T0 = Date.UTC(2026, 0, 1) / 1000
  // Un fill justo al cierre de la vela de las 00:00 (01:00:00 en punto): el servidor lo pone en la
  // que cierra (chart.bar_open), no en la que abre a esa hora, que daría un redondeo. Aquí /chart
  // es inventado: lo que se comprueba es que se usa su `time` tal cual, por `fill` y por instante,
  // también con fills.parquet desordenado (su `fill` no es su puesto en la respuesta).
  const times = [T0, T0 + HOUR, T0 + 2 * HOUR]
  const data = {
    tf: '1h',
    instrument: 'X',
    candles: {
      time: times,
      open: [1, 1, 1],
      high: [2, 2, 2],
      low: [0, 0, 0],
      close: [1, 1, 1],
      volume: [1, 1, 1],
    },
    series: {},
    fills: {
      time: [T0, T0 + 2 * HOUR],
      fill: [7, 2],
      ts_event: [(T0 + HOUR) * 1000, (T0 + 2 * HOUR + 1800) * 1000],
      order_side: ['BUY', 'SELL'],
      quantity: [1, 1],
      price: [1, 1],
    },
    levels: [],
    gaps: { time: [], missing: [] },
    warnings: [],
    warmup: { time: [], close: [], volume: [] },
    reconstructed: { start: [], end: [] },
  }
  const shown = shownFrom('run', '1h', [], data, configOf(DEFAULT_SETTINGS))
  assert.equal(candleOfFill(shown, { fill: 7 }), T0)
  assert.equal(candleOfFill(shown, { ts: (T0 + HOUR) * 1000 }), T0)
  assert.equal(candleOfFill(shown, { fill: 2 }), T0 + 2 * HOUR)
  // Un fill que /chart no trae (fuera de las velas de ese marco) no salta.
  assert.equal(candleOfFill(shown, { fill: 3 }), null)
  assert.equal(candleOfFill(shown, { ts: 1 }), null)
})
