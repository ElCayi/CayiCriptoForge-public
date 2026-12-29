// Las disposiciones del menú Multi Chart (src/multichart.ts, Hd-28): cómo se reconoce cada una en una
// disposición de dockview de antes de MC-0 (para convertirla), su dibujo y, dentro de la sección
// Chart (MC-0), su árbol de puestos, sus partes, su familia (Alt+N, Alt+W), su rejilla de dockview y
// qué gráficos se aprietan.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  evenParts,
  familyStep,
  gridJson,
  LAYOUTS,
  layoutById,
  layoutIcon,
  layoutOf,
  partsFit,
  partsOf,
  shapeOf,
  shapeOfTree,
  slotTree,
  squeezedIn,
  treeMinimum,
  wholeParts,
} = await import('../src/multichart.ts')

const leaf = (id, views, size) => ({
  type: 'leaf',
  data: { views, activeView: views[0], id },
  size,
})
const branch = (data, size) => ({ type: 'branch', data, size })
const isChart = (id) => id === 'price' || id.startsWith('price-')
/** Una disposición con la raíz en fila (`HORIZONTAL`) y Run · Trials a la derecha de `charts`. */
const withRun = (...charts) => ({
  grid: {
    root: branch([...charts, leaf('3', ['run', 'trials'], 320)], 901),
    width: 1600,
    height: 901,
    orientation: 'HORIZONTAL',
  },
  panels: {},
})

test('every layout of the menu, from 1 to 4 charts, as in her screenshot', () => {
  assert.deepEqual(
    [1, 2, 3, 4].map((n) => LAYOUTS.filter((l) => l.count === n).map((l) => l.id)),
    [
      ['1'],
      ['2-columns', '2-rows'],
      ['3-columns', '3-rows', '3-left', '3-top'],
      ['4-grid', '4-columns', '4-left', '4-top'],
    ],
  )
  for (const l of LAYOUTS) assert.equal(l.steps.length, l.count - 1, l.id)
})

test('the layout of the charts is recognised, beside Run · Trials and with Equity · Trades behind or below', () => {
  // De fábrica: uno, con Equity y Trades detrás.
  assert.equal(layoutOf(withRun(leaf('1', ['price', 'equity', 'trades'], 1280)), isChart).id, '1')
  // Dos en columnas, y tres en filas.
  const two = withRun(leaf('1', ['price'], 640), leaf('4', ['price-2'], 640))
  assert.equal(layoutOf(two, isChart).id, '2-columns')
  const rows = withRun(
    branch(
      [leaf('1', ['price'], 300), leaf('4', ['price-2'], 300), leaf('5', ['price-3'], 301)],
      1280,
    ),
  )
  assert.equal(layoutOf(rows, isChart).id, '3-rows')
  // Con la equity arrastrada debajo de los tres, sigue siendo la misma.
  const below = withRun(
    branch(
      [
        leaf('1', ['price'], 300),
        leaf('4', ['price-2'], 300),
        leaf('5', ['price-3'], 301),
        leaf('2', ['equity', 'trades'], 260),
      ],
      1280,
    ),
  )
  assert.deepEqual(shapeOf(below, isChart), { column: ['C', 'C', 'C'] })
  // La rejilla, por columnas o por filas.
  const grid = withRun(
    branch([leaf('1', ['price'], 450), leaf('6', ['price-3'], 451)], 640),
    branch([leaf('4', ['price-2'], 450), leaf('7', ['price-4'], 451)], 640),
  )
  assert.equal(layoutOf(grid, isChart).id, '4-grid')
  const left = withRun(
    leaf('1', ['price'], 640),
    branch(
      [leaf('4', ['price-2'], 300), leaf('5', ['price-3'], 300), leaf('6', ['price-4'], 301)],
      640,
    ),
  )
  assert.equal(layoutOf(left, isChart).id, '4-left')
  // Con la equity debajo del principal, solo bajo él (Multi Chart, Hd-28): en columnas y en
  // rejilla, la misma.
  const underMain = withRun(
    branch([leaf('1', ['price'], 901), leaf('2', ['equity', 'trades'], 260)], 640),
    leaf('4', ['price-2'], 640),
  )
  assert.equal(layoutOf(underMain, isChart).id, '2-columns')
  const gridUnder = withRun(
    branch(
      [
        leaf('1', ['price'], 450),
        leaf('6', ['price-3'], 451),
        leaf('2', ['equity', 'trades'], 260),
      ],
      640,
    ),
    branch([leaf('4', ['price-2'], 450), leaf('7', ['price-4'], 451)], 640),
  )
  assert.equal(layoutOf(gridUnder, isChart).id, '4-grid')
  // Arrastrada a otra forma (Run entre dos gráficos, o uno con la equity al lado en su columna):
  // ninguna.
  const split = {
    ...two,
    grid: {
      ...two.grid,
      root: branch(
        [leaf('1', ['price'], 640), leaf('3', ['run'], 320), leaf('4', ['price-2'], 640)],
        901,
      ),
    },
  }
  assert.equal(layoutOf(split, isChart), null)
})

test('each layout has its own drawing, made from its shape', () => {
  const icons = LAYOUTS.map((l) => layoutIcon(l.shape, l.first))
  assert.equal(new Set(icons).size, LAYOUTS.length)
  for (const icon of icons) assert.match(icon, /^url\("data:image\/svg\+xml,[^"]+"\)$/)
  // Uno solo, el recuadro sin rayas; dos en columnas, una raya de arriba abajo en medio.
  assert.ok(decodeURIComponent(icons[0]).includes("d=''"))
  assert.ok(decodeURIComponent(icons[1]).includes("d='M8 2v12'"))
})

test('whole pixels in equal parts or with a large first one, the last one taking what is left', () => {
  const third = 1 / 3
  assert.deepEqual(wholeParts(1280, [1]), [1280])
  assert.deepEqual(wholeParts(1001, [third, third, third]), [334, 334, 333])
  assert.deepEqual(wholeParts(1001, [0.5, 0.25, 0.25]), [501, 250, 250])
  for (const sizes of [
    wholeParts(901, [0.25, 0.25, 0.25, 0.25]),
    wholeParts(901, [0.5, 0.25, 0.25]),
  ])
    assert.equal(
      sizes.reduce((sum, size) => sum + size, 0),
      901,
    )
})

test('MC-0: each layout is the tree its steps build, with every chart in its place', () => {
  for (const l of LAYOUTS) assert.deepEqual(shapeOfTree(slotTree(l)), l.shape, l.id)
  // El 2×2: el principal arriba a la izquierda, el 2 a su derecha, el 3 debajo de él y el 4 debajo
  // del 2, como los ponía Multi Chart con dockview.
  assert.deepEqual(slotTree(layoutById('4-grid')), {
    row: [{ column: [0, 2] }, { column: [1, 3] }],
  })
  assert.deepEqual(slotTree(layoutById('4-left')), { row: [0, { column: [1, 2, 3] }] })
  assert.equal(slotTree(layoutById('1')), 0)
})

test('MC-0: the parts of each branch, even, the large one in its own, and what fits a layout', () => {
  assert.deepEqual(evenParts(layoutById('1')), [])
  assert.deepEqual(evenParts(layoutById('3-left')), [
    [0.5, 0.5],
    [0.5, 0.5],
  ])
  assert.deepEqual(evenParts(layoutById('4-top')), [
    [0.5, 0.5],
    [1 / 3, 1 / 3, 1 / 3],
  ])
  for (const l of LAYOUTS) assert.ok(partsFit(evenParts(l), l), l.id)
  const grid = layoutById('4-grid')
  assert.ok(
    partsFit(
      [
        [0.3, 0.7],
        [0.5, 0.5],
        [0.6, 0.4],
      ],
      grid,
    ),
  )
  // Una rama de más o de menos, una parte de 0 o que no suma 1: no.
  assert.ok(
    !partsFit(
      [
        [0.3, 0.7],
        [0.5, 0.5],
      ],
      grid,
    ),
  )
  assert.ok(
    !partsFit(
      [
        [0, 1],
        [0.5, 0.5],
        [0.5, 0.5],
      ],
      grid,
    ),
  )
  assert.ok(
    !partsFit(
      [
        [0.3, 0.6],
        [0.5, 0.5],
        [0.5, 0.5],
      ],
      grid,
    ),
  )
  assert.ok(!partsFit('even', grid))
})

test('MC-0: Alt+N and Alt+W keep the family of the layout, up to 4 and down to 1', () => {
  const step = (id, n) => familyStep(layoutById(id), n)?.id
  assert.equal(step('1', 1), '2-columns')
  assert.equal(step('2-columns', 1), '3-columns')
  assert.equal(step('2-rows', 1), '3-rows')
  assert.equal(step('3-left', 1), '4-left')
  assert.equal(step('3-top', 1), '4-top')
  assert.equal(step('3-rows', 1), '4-grid')
  assert.equal(step('4-grid', 1), undefined)
  assert.equal(step('4-grid', -1), '3-left')
  assert.equal(step('3-top', -1), '2-rows')
  assert.equal(step('2-rows', -1), '1')
  assert.equal(step('1', -1), undefined)
  // Cada una, con un gráfico más o menos.
  for (const l of LAYOUTS)
    for (const n of [1, -1]) {
      const next = familyStep(l, n)
      if (next) assert.equal(next.count, l.count + n, `${l.id} ${n}`)
    }
})

test('MC-0: the dockview grid of a layout and its parts, read back the same', () => {
  const order = ['price', 'price-2', 'price-3', 'price-4']
  const grid = layoutById('4-grid')
  const parts = [
    [0.3, 0.7],
    [0.4, 0.6],
    [0.5, 0.5],
  ]
  const json = gridJson(slotTree(grid), order, parts, (id) => (id === 'price' ? 300 : 200))
  assert.equal(json.grid.orientation, 'HORIZONTAL')
  const [left, right] = json.grid.root.data
  assert.deepEqual(
    left.data.map((n) => [n.data.id, n.data.minimumHeight, n.size]),
    [
      ['price', 300, 400],
      ['price-3', 200, 600],
    ],
  )
  assert.deepEqual(
    right.data.map((n) => n.data.id),
    ['price-2', 'price-4'],
  )
  assert.deepEqual([left.size, right.size], [300, 700])
  const back = partsOf(json, slotTree(grid))
  assert.deepEqual(
    back.map((p) => p.map((x) => x.toFixed(2))),
    parts.map((p) => p.map((x) => x.toFixed(2))),
  )
  // Uno solo, en una rama con él; filas, en vertical.
  const one = gridJson(slotTree(layoutById('1')), ['price'], [])
  assert.deepEqual(
    one.grid.root.data.map((n) => n.data.id),
    ['price'],
  )
  assert.deepEqual(partsOf(one, 0), [])
  assert.equal(gridJson(slotTree(layoutById('3-rows')), order, []).grid.orientation, 'VERTICAL')
  // Otra forma no se lee como esta.
  assert.equal(partsOf(one, slotTree(grid)), null)
})

test('Hd-28a in the section: charts that share a column squeeze, and the minimum of the grid', () => {
  const order = ['price', 'price-2', 'price-3', 'price-4']
  assert.deepEqual([...squeezedIn(slotTree(layoutById('2-columns')), order)], [])
  assert.deepEqual([...squeezedIn(slotTree(layoutById('3-left')), order)].sort(), [
    'price-2',
    'price-3',
  ])
  assert.equal(squeezedIn(slotTree(layoutById('4-grid')), order).size, 4)
  const min = (id) => ({ price: 300, 'price-2': 200, 'price-3': 250, 'price-4': 100 })[id]
  // En columnas, el mayor; en filas, la suma; el 2×2, el mayor de sus dos columnas.
  assert.equal(treeMinimum(slotTree(layoutById('3-columns')), order, min), 300)
  assert.equal(treeMinimum(slotTree(layoutById('3-rows')), order, min), 750)
  assert.equal(treeMinimum(slotTree(layoutById('4-grid')), order, min), 550)
})
