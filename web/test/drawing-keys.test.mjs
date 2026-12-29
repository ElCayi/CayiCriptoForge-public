// Lo que el teclado hace con los dibujos seleccionados (src/drawing/edits.ts), sin la página: lo que
// va al portapapeles y lo que se acepta de él, la copia, dónde cae y cuánto se mueve.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  centeredAt,
  centerOf,
  clipText,
  copyOf,
  niceStep,
  onLadder,
  readClip,
  rungOf,
  shifted,
  visibleBars,
} = await import('../src/drawing/edits.ts')
const { forServer, sameDrawing, toLibrary, unloadable } = await import('../src/drawing/model.ts')
const { drawingShows, sceneShows } = await import('../src/charts/lwc/sight.ts')
const { factoryStyleFor, hitTestKind, sceneOf } = await import('lightweight-charts-drawing')

// Para medir un texto, la librería pide un lienzo y la letra de la página.
Object.assign(globalThis, {
  document: {
    createElement: () => ({
      getContext: () => ({ measureText: (t) => ({ width: 7 * t.length }) }),
    }),
  },
  getComputedStyle: () => ({ fontFamily: 'sans' }),
})

const FIXTURE = JSON.parse(
  readFileSync(new URL('./fixtures/drawings-v1.json', import.meta.url), 'utf8'),
)
const INSTRUMENT = 'BTCUSDT-PERP.BINANCE'
const all = FIXTURE.instruments[INSTRUMENT].drawings
const HOUR = 3_600_000
const T = 1_700_000_400_000
const line = (more = {}) => ({
  id: 'd1',
  tool: 'trend-line',
  points: [
    { t: T, price: 100 },
    { t: T + 4 * HOUR, price: 120 },
  ],
  style: { color: '#ef5350', width: 3 },
  ...more,
})
const plain = (v) => JSON.parse(JSON.stringify(v))
/** Un texto del portapapeles con `drawings`, puesto a mano. */
const clip = (drawings, more = {}) =>
  JSON.stringify({
    cayiforge: 'drawings',
    version: 1,
    instruments: { [INSTRUMENT]: { drawings } },
    ...more,
  })

const coords = {
  priceToY: (p) => 500 - p,
  yToPrice: (y) => 500 - y,
  isLog: () => true,
  timeToX: (t) => Number(t) - T / 1000,
  xToTime: (x) => x + T / 1000,
  timeToBarIndex: (t) => Number(t),
  barIndexToTime: (i) => i,
  bars: () => [],
  barAt: () => null,
  visibleTimeRange: () => null,
  pipSize: () => 0.01,
  formatTime: String,
  timeAxis: () => ({ height: 20, width: 900, fontSize: 12, fontFamily: 'sans' }),
  timeInfo: () => ({ timeZone: 'UTC', intraday: true }),
}
const pixels = (d) =>
  toLibrary(d).points.map((p) => ({ x: Number(p.time) - T / 1000, y: 500 - p.price }))
/** Lo que la librería pintaría de `d` en un panel de 900 × 500, a un segundo y un dólar por píxel. */
const draw = (d, selected = true) =>
  sceneOf(toLibrary(d), pixels(d), { w: 900, h: 500, coords, selected })

test('what is copied comes back the same, for the 17 tools', () => {
  const { drawings: back } = readClip(clipText(INSTRUMENT, all))
  assert.equal(back.length, all.length)
  for (const [i, d] of back.entries()) {
    const { locked: _l, hidden: _h, ...want } = forServer(all[i])
    assert.ok(sameDrawing(d, want), want.tool)
  }
  // Y con el estilo de fábrica de cada herramienta: una subida de la librería que le dé una clave nueva
  // u otra forma (STYLE, model.ts) salta aquí, en vez de dejar de pintar esa herramienta.
  for (const d of all) {
    const style = factoryStyleFor(d.tool)
    assert.deepEqual(readClip(clip([{ ...d, style }])).drawings[0]?.style, plain(style), d.tool)
  }
})

test('what is not one of our drawings is ignored', () => {
  for (const text of [
    '',
    'BTC 100,000',
    '{',
    '[]',
    'null',
    '{"cayiforge":"drawings"}',
    clip([line()], { version: 2 }),
    clip([line()], { cayiforge: undefined }),
    clip([line()], { cayiforge: 'workspace' }),
    clip([line()], { instruments: [] }),
    // La lista de velas que copia el ⧉ y cualquier otro JSON.
    JSON.stringify({ version: 1, instruments: FIXTURE.instruments }),
  ])
    assert.deepEqual(readClip(text).drawings, [], text.slice(0, 60))
  const point = { t: T, price: 100 }
  for (const [why, bad] of Object.entries({
    'another tool': line({ tool: 'gann-fan' }),
    'one point': line({ points: [point] }),
    'a price that is not a number': line({ points: [point, { t: T, price: '1' }] }),
    'past the year 9999': line({ points: [point, { t: 1e15, price: 1 }] }),
    'too many points': line({ tool: 'path', points: Array(65).fill(point) }),
    'too much text': line({ text: 'x'.repeat(10_001) }),
    'too big': line({ extra: { junk: 'x'.repeat(70_000) } }),
    'levels that are not levels': line({ style: { levels: 5 } }),
    'a style with an object': line({ style: { color: { r: 1 } } }),
    'a color that is a number': line({ style: { color: 5 } }),
    'a style the panel does not know': line({ style: { text: { a: 1 } } }),
    'a level with a list for a color': line({
      style: { levels: [{ coeff: 1, color: [], visible: true }] },
    }),
    'decimals the library cannot write': line({ style: { qtyPrecision: '500' } }),
    'an endless width': '{"width":1e999}',
    'a text in extra': line({ extra: { text: { a: 1 } } }),
    'hidden and locked in extra': line({ extra: { hidden: true, locked: true } }),
    'anchored in extra': line({ extra: { anchored: { x: 0.5, y: 0.5 } } }),
    'no style': line({ style: undefined }),
    'not an object': 7,
  }))
    assert.deepEqual(
      readClip(
        typeof bad === 'string'
          ? clip([line({ style: {} })]).replace('"style":{}', `"style":${bad}`)
          : clip([bad]),
      ),
      { drawings: [], of: 1 },
      why,
    )
  // Lo que vale de una lista a medias, solo con nuestros campos.
  const {
    drawings: [only, ...rest],
    of,
  } = readClip(
    clip([
      7,
      { ...line(), html: '<b>', extra: { glyph: 'x' }, points: [point, { ...point, x: 1 }] },
    ]),
  )
  assert.deepEqual([rest.length, of], [0, 2])
  assert.deepEqual(Object.keys(only).sort(), ['id', 'points', 'style', 'tool'])
  assert.deepEqual(only.points[1], point)
})

test('a copy keeps its look and its text, is born unlocked, and its run only if it is on view', () => {
  const d = line({ text: 'hola', run: 'r1', locked: true, hidden: true, author: 'cayi' })
  const same = copyOf(d, 'r1')
  assert.notEqual(same.id, d.id)
  const { id: _, ...rest } = same
  assert.deepEqual(rest, {
    tool: d.tool,
    points: d.points,
    style: d.style,
    text: 'hola',
    run: 'r1',
  })
  assert.equal('run' in copyOf(d, 'r2'), false)
  assert.equal('run' in copyOf(d, null), false)
  assert.equal('run' in copyOf(line(), null), false)
})

test('the price step is a round number that is not less than the pixels asked', () => {
  for (const [min, step] of [
    [0.1, 0.1],
    [0.11, 0.2],
    [1, 1],
    [1.01, 2],
    [2.5, 5],
    [5.1, 10],
    [73, 100],
    [100, 100],
    [1000, 1000],
    [260, 500],
    [0.0003, 0.0005],
  ])
    assert.equal(niceStep(min), step, String(min))
})

test('whatever is accepted, from the clipboard or an Import, the library can draw', () => {
  // Cada clave del estilo de cada herramienta, y las que lee sin traerlas de fábrica, con de todo.
  const junk = [null, 0, -5, 1e9, 0.0001, '', 'x', '#fff', '500', 'middle', true, [], {}, [1], [{}]]
  const more = [
    'text',
    'bold',
    'extendLeft',
    'reverse',
    'positionStats',
    'fans',
    'angle',
    'vLevels',
  ]
  let accepted = 0
  for (const d of all) {
    assert.ok(draw(d).length, d.tool)
    const keys = [...Object.keys(factoryStyleFor(d.tool)), ...more]
    const bent = [
      ...keys.flatMap((key) => junk.map((v) => ({ ...d, style: { ...d.style, [key]: v } }))),
      ...['text', 'glyph', 'points', 'anchored', 'visibility'].flatMap((key) =>
        junk.map((v) => ({ ...d, extra: { [key]: v } })),
      ),
    ].map((x) => ({ ...x, text: 'one two\nthree' }))
    for (const x of bent) {
      // Lo del portapapeles y lo que venga de un Import, por la misma lista (unloadable).
      for (const ok of [...readClip(clip([x])).drawings, ...(unloadable(x) ? [] : [x])]) {
        accepted++
        assert.doesNotThrow(
          () => draw(ok),
          JSON.stringify([d.tool, x.style, x.extra]).slice(0, 400),
        )
      }
    }
  }
  assert.ok(accepted > 1000, String(accepted))
})

test('moving is counted from where it started, and only where the drawing has something to move', () => {
  const at = (bars, steps, drawings = [line()], price = 0.1) => {
    const ladder = { base: new Map(drawings.map((d) => [d.id, d.points])), bar: HOUR, price }
    return onLadder(ladder, drawings, { bars, steps })
  }
  assert.deepEqual(at(1, 1)[0].points, [
    { t: T + HOUR, price: 100.1 },
    { t: T + 5 * HOUR, price: 120.1 },
  ])
  assert.equal(at(0, 1000)[0].points[0].price, 200)
  const one = (tool) => [line({ tool, points: [{ t: T, price: 100 }] })]
  assert.deepEqual(at(3, 2, one('horizontal-line'))[0].points, [{ t: T, price: 100.2 }])
  assert.deepEqual(at(3, 2, one('vertical-line'))[0].points, [{ t: T + 3 * HOUR, price: 100 }])
  // Ni por debajo de cero ni antes de 1970; de un grupo, ninguno.
  assert.equal(at(0, -1000), null)
  assert.equal(
    at(0, -900, [
      line(),
      line({ id: 'd2', points: line().points.map((p) => ({ ...p, price: 1 })) }),
    ]),
    null,
  )
  assert.equal(shifted([line()], 0, -100), null)
  assert.equal(shifted([line()], -T - 1, 0), null)
  assert.equal(shifted([line(), line({ points: [{ t: T, price: 1000 }] })], 0, -100), null)
})

test('a drawing knows its place on its ladder, and none if it moved some other way', () => {
  const base = line({
    points: [
      { t: T, price: 67_234.12345678901 },
      { t: T + HOUR, price: 1 / 3 },
    ],
  })
  const ladder = { base: new Map([['d1', base.points]]), bar: HOUR, price: 0.2 }
  for (const at of [
    { bars: 0, steps: 0 },
    { bars: -7, steps: 13 },
    { bars: 3, steps: -1 },
  ])
    assert.deepEqual(rungOf(ladder, onLadder(ladder, [base], at)), at)
  const [there] = onLadder(ladder, [base], { bars: 3, steps: -1 })
  const bent = { ...there, points: [there.points[0], { ...there.points[1], price: 5 }] }
  assert.equal(rungOf(ladder, [bent]), null)
  assert.equal(rungOf(ladder, [{ ...there, id: 'other' }]), null)
  assert.equal(rungOf(ladder, [there, line({ id: 'd2' })]), null)
})

test('a hole in the data is jumped whole, and back to the same place from both sides', () => {
  // De la vela 3 a la 20, nada: todo se pinta en la 3.
  const spot = (n) => String(n >= 3 && n < 20 ? 3 : n)
  assert.deepEqual([visibleBars(spot, 2, 1), visibleBars(spot, 3, 1)], [3, 20])
  assert.deepEqual([visibleBars(spot, 20, -1), visibleBars(spot, 3, -1)], [3, 2])
  // Con la base dentro del hueco, se vuelve a ella y no al borde.
  const inside = (n) => spot(n + 10)
  assert.deepEqual([visibleBars(inside, 0, 1), visibleBars(inside, 10, -1)], [10, 0])
  // Si nunca se ve moverse (sin velas), una cada vez.
  assert.equal(
    visibleBars(() => '', 5, 1),
    6,
  )
})

test('seen: what the library lets the mouse take, for the 17 tools, and nothing else but labels', () => {
  const spots = [
    { t: T + 300_000, price: 300 },
    { t: T + 400_000, price: 240 },
    { t: T + 420_000, price: 170 },
  ]
  /** Las que llevan un rótulo que se ve y no se puede coger. */
  const labelled = ['long-position', 'short-position', 'position-forecast', 'date-and-price-range']
  const SIDE = 20
  for (const d of all)
    for (const selected of [true, false]) {
      const style = { ...d.style, ...(d.position && { stopLevel: 30, profitLevel: 30 }) }
      const here = { ...d, style, text: 'one two three', points: spots.slice(0, d.points.length) }
      const [pts, scene] = [pixels(here), draw(here, selected)]
      const seen = (x, y, more = 0) =>
        drawingShows(d.tool, pts, scene, {
          x0: x - more,
          y0: y - more,
          x1: x + SIDE + more,
          y1: y + SIDE + more,
        })
      const taken = (x, y) =>
        hitTestKind(toLibrary(here), pts, { x, y }, 900, 500, coords, selected) !== null
      const wrong = []
      let shown = 0
      for (let x = 0; x < 900; x += SIDE)
        for (let y = 0; y < 500; y += SIDE) {
          const spotsIn = []
          for (let i = 0; i <= SIDE; i += 4) for (let j = 0; j <= SIDE; j += 4) spotsIn.push([i, j])
          const some = spotsIn.some(([i, j]) => taken(x + i, y + j))
          if (seen(x, y)) shown++
          if (seen(x, y) && !some && !labelled.includes(d.tool)) wrong.push(`${x},${y} not taken`)
          // Se coge desde unos píxeles más allá del trazo (hasta 12, los puntos).
          if (some && !seen(x, y, 12)) wrong.push(`${x},${y} not seen`)
        }
      assert.deepEqual(wrong, [], `${d.tool} ${selected}`)
      assert.ok(shown > 0, d.tool)
    }
})

test('seen: any painted piece in the box, as the library would draw it', () => {
  const box = { x0: 0, y0: 0, x1: 100, y1: 100 }
  const s = (x0, y0, x1, y1) => ({
    t: 'line',
    a: { x: x0, y: y0 },
    b: { x: x1, y: y1 },
    stroke: '#fff',
  })
  assert.equal(sceneShows([s(-50, 50, 150, 60)], box), true, 'through, with both ends out')
  assert.equal(sceneShows([s(-50, 40, 40, -50)], box), false, 'past a corner')
  assert.equal(sceneShows([{ ...s(0, 0, 50, 50), stroke: 'transparent' }], box), false)
  const area = {
    t: 'polygon',
    pts: [
      { x: -500, y: -500 },
      { x: 500, y: -500 },
      { x: 500, y: 500 },
      { x: -500, y: 500 },
    ],
    fill: '#fff',
  }
  assert.equal(sceneShows([area], box), true, 'inside a filled area')
  assert.equal(
    sceneShows([{ ...area, fill: 'none', stroke: '#fff' }], box),
    false,
    'its border, out',
  )
  // Un canal en diagonal: su caja cae en la vista y él no.
  const band = [
    [200, -150],
    [400, 50],
    [380, 60],
    [180, -140],
  ].map(([x, y]) => ({ x: x - 100, y }))
  assert.equal(sceneShows([{ ...area, pts: band }], box), false)
  // Un trazo suelto (el globo de una nota), por sus puntos; con coordenadas relativas no se sabe.
  const path = (d) => [{ t: 'path', d, fill: '#fff' }]
  assert.equal(sceneShows(path('M 90 90 L 200 90 A 4 4 0 0 1 204 94 L 204 200 Z'), box), true)
  assert.equal(sceneShows(path('M 110 90 L 200 90 L 204 200 Z'), box), false)
  assert.equal(sceneShows(path('M 10 10 h 5 v 5 Z'), box), false)
  assert.equal(
    sceneShows([{ t: 'hit', a: { x: 1, y: 1 }, b: { x: 9, y: 9 }, width: 12 }], box),
    false,
  )
})

test('pasted under the mouse: its middle there, in whole candles', () => {
  const pair = [
    line(),
    line({
      points: [
        { t: T, price: 60 },
        { t: T + 8 * HOUR, price: 80 },
      ],
    }),
  ]
  assert.deepEqual(centerOf(pair), { t: T + 4 * HOUR, price: 90 })
  const at = { t: T + 100 * HOUR + 1000, price: 190 }
  const [a, b] = centeredAt(pair, at, HOUR)
  assert.deepEqual(a.points[0], { t: T + 96 * HOUR, price: 200 })
  assert.deepEqual(b.points[1], { t: T + 104 * HOUR, price: 180 })
  assert.equal(centeredAt(pair, { ...at, price: 20 }, HOUR), null)
})
