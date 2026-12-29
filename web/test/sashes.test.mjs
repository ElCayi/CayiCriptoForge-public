// Los límites mientras se arrastra un borde (sashes.ts): fijos los que no lo tocan, y el borde se para
// cuando alguno de los que lo tocan llega a su mínimo.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const { fillingGaps, limitsAt } = await import('../src/sashes.ts')

const leaf = (id, size) => ({ type: 'leaf', size, data: { id, views: [id], activeView: id } })
const branch = (size, ...data) => ({ type: 'branch', size, data })
const grid = (orientation, root) => ({
  grid: { root, orientation, width: 0, height: 0 },
  panels: {},
})
/** Los mínimos: 471 de Chart, 240 de los demás; a lo ancho, 100. */
const least = (group, stacked) => (!stacked ? 100 : group === 'chart' ? 471 : 240)
const limits = (layout, path, index) => {
  const { stacked, limits: all } = limitsAt(layout, path, index, 4, least)
  return {
    stacked,
    limits: Object.fromEntries(all.map((l) => [l.group, [l.minimum, l.maximum ?? null]])),
  }
}

test('two side by side: both touch it, each with its minimum, nobody is fixed', () => {
  const layout = grid('HORIZONTAL', branch(606, leaf('chart', 948), leaf('run', 320)))
  assert.deepEqual(limits(layout, [], 0), {
    stacked: false,
    limits: { chart: [100, null], run: [100, null] },
  })
})

test('three stacked: the one that does not touch the border is fixed, so it is never pushed', () => {
  // 8 px de huecos entre tres: 2,67 cada uno, que dockview cuenta en su tamaño.
  const at = (size) => size - 8 / 3
  const layout = grid(
    'VERTICAL',
    branch(1272, leaf('chart', at(609)), leaf('equity', at(303)), leaf('trades', at(262))),
  )
  assert.deepEqual(limits(layout, [], 0), {
    stacked: true,
    limits: { chart: [471, null], equity: [240, null], trades: [262, 262] },
  })
  assert.deepEqual(limits(layout, [], 1), {
    stacked: true,
    limits: { chart: [609, 609], equity: [240, null], trades: [240, null] },
  })
})

test('the border of Run beside [Chart over Equity | Trades]: Equity, which does not reach it, is fixed', () => {
  const row = branch(300, leaf('equity', 470), leaf('trades', 474))
  const layout = grid(
    'HORIZONTAL',
    branch(910, branch(948, leaf('chart', 606), row), leaf('run', 320)),
  )
  const { stacked, limits: at } = limits(layout, [], 0)
  assert.equal(stacked, false)
  assert.deepEqual(at.equity, [472, 472])
  // Trades (476) puede encoger 376; Chart, que llega de lado a lado, se para con él.
  assert.deepEqual(at.chart, [950 - 376, null])
  assert.deepEqual(at.run, [100, null])
  assert.equal(at.trades, undefined)
  // El borde de dentro, entre Equity y Trades, no es de nadie más.
  assert.deepEqual(Object.keys(limits(layout, [0, 1], 0).limits), ['equity', 'trades'])
})

test('a column inside the row below: only its first group touches the border above', () => {
  const column = branch(640, leaf('trades', 280), leaf('equity', 320))
  const layout = grid(
    'VERTICAL',
    branch(1272, leaf('chart', 606), branch(604, column, leaf('run', 628))),
  )
  assert.deepEqual(limits(layout, [], 0), {
    stacked: true,
    // Trades (282) puede encoger 42, y Run (606) se para con él.
    limits: { chart: [471, null], run: [606 - 42, null], equity: [322, 322] },
  })
})

test('a side with nobody along all of it: the one across the border stops it', () => {
  const column = (a, b) => branch(634, leaf(a, 300), leaf(b, 300))
  const layout = grid(
    'VERTICAL',
    branch(
      1272,
      leaf('chart', 606),
      branch(604, column('trades', 'equity'), column('run', 'trials')),
    ),
  )
  assert.deepEqual(limits(layout, [], 0).limits, {
    // Trades y Run (302) pueden encoger 62: Chart (608) no crece más que eso.
    chart: [471, 608 + 62],
    equity: [302, 302],
    trials: [302, 302],
  })
})

test('one already under its minimum does not make the border jump', () => {
  const layout = grid('VERTICAL', branch(1272, leaf('chart', 606), leaf('trades', 230)))
  assert.deepEqual(limits(layout, [], 0).limits.trades, [232, null])
})

/** El ancho o el alto de cada hijo de la rama en `path`, redondeado. */
const sizesAt = (layout, ...path) => {
  let node = layout.grid.root
  for (const i of path) node = node.data[i]
  return node.data.map((kid) => Math.round(kid.size))
}
const wide = (orientation, root) => {
  const layout = grid(orientation, root)
  return { ...layout, grid: { ...layout.grid, width: 1272 } }
}

test('closing one of three columns: its two neighbours take its place, by their size', () => {
  const before = wide(
    'HORIZONTAL',
    branch(606, leaf('chart', 638), leaf('trades', 306), leaf('run', 320)),
  )
  // dockview las deja iguales: Run pasaba de 320 a 634.
  const now = wide('HORIZONTAL', branch(606, leaf('chart', 634), leaf('run', 634)))
  const own = fillingGaps(before, now, 4)
  // 310 (Trades y su hueco) entre 638 y 320.
  assert.deepEqual(sizesAt(own), [844, 424])
  // Sin nada que se vaya, o con otra ventana, lo de dockview.
  assert.equal(fillingGaps(now, now, 4), now)
  assert.equal(fillingGaps({ ...before, grid: { ...before.grid, width: 1592 } }, now, 4), now)
  // Uno que llega no se mira: soltado junto a otro, dockview le da la mitad del de al lado; en el borde de
  // toda la zona, deja iguales todas las columnas (docs/panel.md, "Al cerrar un grupo").
  assert.equal(fillingGaps(now, before, 4), before)
})

test('closing the last one, only the one beside grows; the others stay', () => {
  const before = wide(
    'HORIZONTAL',
    branch(606, leaf('chart', 638), leaf('trades', 306), leaf('run', 320)),
  )
  const now = wide('HORIZONTAL', branch(606, leaf('chart', 634), leaf('trades', 634)))
  assert.deepEqual(sizesAt(fillingGaps(before, now, 4)), [638, 630])
})

test('one moved under its neighbour leaves its place the same way', () => {
  const before = wide(
    'HORIZONTAL',
    branch(606, leaf('chart', 638), leaf('trades', 306), leaf('run', 320)),
  )
  const column = branch(634, leaf('run', 301), leaf('trades', 301))
  const own = fillingGaps(before, wide('HORIZONTAL', branch(606, leaf('chart', 634), column)), 4)
  assert.deepEqual(sizesAt(own), [844, 424])
  assert.deepEqual(sizesAt(own, 1), [301, 301])
})

test('the ones inside another column keep their proportion, and not what dockview squeezed them to', () => {
  const inside = (width, a, b) =>
    branch(width, leaf('chart', 606), branch(300, leaf('equity', a), leaf('trades', b)))
  const before = wide(
    'HORIZONTAL',
    branch(910, inside(638, 534, 100), leaf('run', 306), leaf('trials', 320)),
  )
  // Al igualar las columnas por el camino, Equity | Trades quedó en 380 | 250.
  const now = wide('HORIZONTAL', branch(910, inside(634, 380, 250), leaf('trials', 634)))
  const own = fillingGaps(before, now, 4)
  assert.deepEqual(sizesAt(own), [844, 424])
  assert.deepEqual(sizesAt(own, 0, 1), [534, 100])
})

test('in a column of the fold, what stays keeps its px: the page gets shorter', () => {
  const column = (size, ...rows) => branch(size, ...rows)
  const before = wide(
    'HORIZONTAL',
    branch(
      1174,
      column(948, leaf('chart', 606), leaf('equity', 300), leaf('trades', 260)),
      leaf('run', 320),
    ),
  )
  const now = wide(
    'HORIZONTAL',
    branch(1174, column(948, leaf('chart', 585), leaf('trades', 585)), leaf('run', 320)),
  )
  const own = fillingGaps(before, now, 4)
  assert.deepEqual(sizesAt(own, 0), [606, 260])
  assert.deepEqual(sizesAt(own), [948, 320])
})
