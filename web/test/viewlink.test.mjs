// Un enlace al panel (src/viewlink.ts): los marcos de `charts=`, también los de antes de Hd-19 con
// 'bar' y `tf=`; y el tramo, del texto de `view=` al tramo y vuelta, de lo que se ve al tramo y del
// tramo a la vista, el recorte al run y lo que no se entiende.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

// Una zona sin cambio de hora y lejos de UTC, antes de crear ninguna fecha: en una máquina en UTC
// (un servidor), leer o escribir a hora local pasaría las pruebas sin notarse.
process.env.TZ = 'America/Sao_Paulo'

const {
  chartsFromUrl,
  clipToRun,
  formatMinute,
  formatView,
  parseMinute,
  parseView,
  spanRange,
  visibleSpan,
} = await import('../src/viewlink.ts')

const HOUR = 3600
const T0 = Date.UTC(2026, 10, 10, 0, 0) / 1000
/** 48 velas de 1h desde el 2026-11-10 00:00, con un hueco de 3 horas tras la vela 29. */
const times = Array.from({ length: 48 }, (_, i) => T0 + (i < 30 ? i : i + 3) * HOUR)
const AXIS = { times, step: HOUR }
const at = (text) => parseMinute(text)

test('an instant is written and read back in ISO UTC to the minute', () => {
  assert.equal(formatMinute(T0 + 14 * HOUR), '2026-11-10T14:00')
  assert.equal(parseMinute('2026-11-10T14:00'), T0 + 14 * HOUR)
  assert.equal(parseMinute('2026-11-10T14:00Z'), T0 + 14 * HOUR)
})

test('what is not an instant to the minute, or does not exist, is not read', () => {
  for (const text of [
    '2026-11-10',
    '2026-11-10T14:00:00',
    '2026-11-10 14:00',
    '2026-04-31T00:00',
    '2026-11-10T24:00',
    '1731247200',
    '',
  ])
    assert.equal(parseMinute(text), null, text)
})

test('view= is read as a span and written back the same', () => {
  const text = '2026-11-10T14:00,2026-11-12T08:00'
  const span = parseView(text)
  assert.deepEqual(span, { from: at('2026-11-10T14:00'), to: at('2026-11-12T08:00') })
  assert.equal(formatView(span), text)
})

test('an unreadable view= is null: one end, three, reversed, empty or garbage', () => {
  for (const text of [
    '2026-11-10T14:00',
    '2026-11-10T14:00,2026-11-10T15:00,2026-11-10T16:00',
    '2026-11-12T08:00,2026-11-10T14:00',
    '2026-11-10T14:00,2026-11-10T14:00',
    '',
    'yesterday,today',
  ])
    assert.equal(parseView(text), null, text)
})

test('the candles in view, from the opening of the first to the close of the last', () => {
  // Del centro de la 10 al de la 20: las velas 10 a 20.
  assert.deepEqual(visibleSpan(AXIS, { from: 10, to: 20 }), {
    from: times[10],
    to: times[20] + HOUR,
  })
  // Media vela de la 9 y de la 21 no cuenta; más de media, sí.
  assert.deepEqual(visibleSpan(AXIS, { from: 9.5, to: 20.5 }), {
    from: times[10],
    to: times[20] + HOUR,
  })
  assert.deepEqual(visibleSpan(AXIS, { from: 9.4, to: 20.6 }), {
    from: times[9],
    to: times[21] + HOUR,
  })
})

test('the void in view beyond the data counts as candles at a fixed step', () => {
  assert.deepEqual(visibleSpan(AXIS, { from: -20, to: 3 }), {
    from: times[0] - 20 * HOUR,
    to: times[3] + HOUR,
  })
  assert.deepEqual(visibleSpan(AXIS, { from: 40, to: 80 }), {
    from: times[40],
    to: times[47] + 34 * HOUR,
  })
  assert.equal(visibleSpan({ times: [], step: HOUR }, { from: 0, to: 5 }), null)
})

test('the span goes back to the same view, candle by candle, also across the gap', () => {
  for (const range of [
    { from: 10, to: 20 },
    { from: 25, to: 35 },
    { from: 0, to: 47 },
    { from: 29, to: 34 },
  ]) {
    const span = visibleSpan(AXIS, range)
    assert.deepEqual(spanRange(AXIS, parseView(formatView(span))), range)
  }
})

test('at the edge of the run, the span takes the void with it and opens the same', () => {
  // Las 3 últimas (45 a 47) y vacío a la derecha hasta la 55: el enlace lleva también las 8 que
  // habría, y abrirlo enseña lo mismo, también con 2 velas y vacío a la izquierda.
  for (const range of [
    { from: 45.2, to: 55.2 },
    { from: -8, to: 1 },
    { from: -30, to: 77 },
  ]) {
    const span = visibleSpan(AXIS, range)
    const opened = spanRange(AXIS, parseView(formatView(span)))
    assert.deepEqual(visibleSpan(AXIS, opened), span, JSON.stringify(range))
  }
  const span = visibleSpan(AXIS, { from: 45.2, to: 55.2 })
  assert.deepEqual(span, { from: times[45], to: times[47] + 9 * HOUR })
  assert.deepEqual(spanRange(AXIS, span), { from: 45, to: 55 })
})

test('a hand-written span shows every candle it touches, with 5 at least', () => {
  // De las 14:30 a las 19:10: las velas de las 14:00 a las 19:00.
  assert.deepEqual(spanRange(AXIS, { from: at('2026-11-10T14:30'), to: at('2026-11-10T19:10') }), {
    from: 14,
    to: 19,
  })
  // Una vela sola: 5, alrededor de su centro.
  assert.deepEqual(spanRange(AXIS, { from: at('2026-11-10T14:00'), to: at('2026-11-10T15:00') }), {
    from: 11.5,
    to: 16.5,
  })
})

test('a span that leaves the run is trimmed to it; one wholly outside is null', () => {
  const start = times[0]
  const end = times[47] + HOUR
  assert.deepEqual(clipToRun(AXIS, { from: start - 10 * HOUR, to: end + 10 * HOUR }), {
    from: start,
    to: end,
  })
  assert.deepEqual(clipToRun(AXIS, { from: start + HOUR, to: end + HOUR }), {
    from: start + HOUR,
    to: end,
  })
  assert.equal(clipToRun(AXIS, { from: start - 5 * HOUR, to: start }), null)
  assert.equal(clipToRun(AXIS, { from: end, to: end + 5 * HOUR }), null)
  assert.equal(clipToRun({ times: [], step: HOUR }, { from: start, to: end }), null)
})

test('charts= gives one timeframe per chart, up to the limit; what is not understood, null', () => {
  assert.deepEqual(chartsFromUrl('1h,4h', null, 4), ['1h', '4h'])
  assert.deepEqual(chartsFromUrl('1w', null, 4), ['1w'])
  for (const text of [null, '', '1h,,4h', '2h', '1h,4h,1d,1w,1m', 'bar', '1H'])
    assert.equal(chartsFromUrl(text, null, 4), null, String(text))
})

test('a link from before Hd-19 reads each bar as the tf of the bar, and opens as it looked', () => {
  assert.deepEqual(chartsFromUrl('bar,4h', '1h', 4), ['1h', '4h'])
  assert.deepEqual(chartsFromUrl('bar,bar', '1d', 4), ['1d', '1d'])
  // Con charts= de ahora, tf= no cambia nada.
  assert.deepEqual(chartsFromUrl('15m,4h', '1h', 4), ['15m', '4h'])
  // Un 'bar' sin una barra que se entienda no se entiende.
  assert.equal(chartsFromUrl('bar,4h', null, 4), null)
  assert.equal(chartsFromUrl('bar,4h', 'bar', 4), null)
  assert.equal(chartsFromUrl('bar,4h', '2h', 4), null)
})
