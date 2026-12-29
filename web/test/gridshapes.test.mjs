// El reparto con la rejilla de dockview de verdad (gridpage.mjs), en las 120 disposiciones de 2 a 5
// grupos: un borde no mueve a quien no lo toca, y recargar o cambiar la ventana no mueve nada. Por
// formas elegidas a mano se colaron tres fallos que solo salían con cinco (revisor-34, 2026-12-28).
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  bordersOf,
  chartGrid,
  dragIn,
  everyLayout,
  GridPage,
  layoutOf,
  touchingIn,
} from './gridpage.mjs'

const { MIN_HEIGHT } = await import('../src/pageheight.ts')
const {
  evenParts,
  gridJson,
  LAYOUTS: CHART_LAYOUTS,
  slotTree,
} = await import('../src/multichart.ts')

const LAYOUTS = everyLayout()
/** El pliegue a 1280×720 y a 1600×1000, más o menos; el ancho, el de 1280. */
const FOLDS = [606, 886]
const WIDTH = 1272
/** Lo que se le perdona a cada tamaño: los huecos se parten en fracciones de px. */
const SAME = 0.75

/** Qué grupos cambian de `a` a `b` (GridPage.seen), sin los de `except`: 'equity: ancho -3'. */
function changes(a, b, except = []) {
  return Object.keys(a)
    .filter((id) => !except.includes(id))
    .flatMap((id) =>
      ['ancho', 'alto']
        .map((what, k) => [what, b[id][k] - a[id][k]])
        .filter(([, by]) => Math.abs(by) > SAME)
        .map(([what, by]) => `${id}: ${what} ${Math.round(by * 10) / 10}`),
    )
}

test('the shapes are all there: 120, from 2 to 5 groups', () => {
  assert.equal(LAYOUTS.length, 120)
  assert.equal(new Set(LAYOUTS.map(({ name }) => name)).size, 120)
})

test('dragging any border moves only the groups that touch it, and none under its minimum', () => {
  const wrong = []
  // En la segunda, los de debajo del pliegue empiezan a 1 px de su mínimo: el borde no puede empujarlos.
  for (const [px, fold] of [
    [300, 606],
    [241, 886],
  ])
    for (const { name, layout } of everyLayout(px)) {
      const borders = new GridPage(layout, WIDTH, fold).borders()
      for (const [i, border] of borders.entries())
        for (const by of [20, -20, 60, -60, 500, -500]) {
          const page = new GridPage(layout, WIDTH, fold)
          const before = page.seen()
          const touching = page.touching(border)
          page.drag(border, by)
          const after = page.seen()
          const low = Object.keys(after).filter((id) => after[id][1] < MIN_HEIGHT[id] - 1)
          const off = changes(before, after, touching)
          if (off.length || low.length)
            wrong.push(`${name} (${fold}), borde ${i}, ${by} px: ${off} | ${low}`)
        }
    }
  assert.deepEqual(wrong, [])
})

test('taking a border and dropping it where it was moves nothing, however many times', () => {
  const wrong = []
  for (const { name, layout } of LAYOUTS)
    for (const [i, border] of new GridPage(layout, WIDTH, FOLDS[0]).borders().entries()) {
      const page = new GridPage(layout, WIDTH, FOLDS[0])
      const before = page.seen()
      for (let click = 0; click < 5; click++) page.drag(border, 0)
      const off = changes(before, page.seen())
      if (off.length) wrong.push(`${name}, borde ${i}: ${off}`)
    }
  assert.deepEqual(wrong, [])
})

test('reloading moves nothing, however many times, also after dragging every border', () => {
  const wrong = []
  for (const px of [300, 241])
    for (const { name, layout } of everyLayout(px))
      for (const by of [0, 37]) {
        const page = new GridPage(layout, WIDTH, FOLDS[1])
        for (const border of page.borders()) page.drag(border, by)
        // Al recargar, la fila de arriba vuelve al pliegue: lo de después es lo que no se mueve.
        page.reload()
        const before = page.seen()
        for (let reload = 0; reload < 4; reload++) page.reload()
        const off = changes(before, page.seen())
        if (off.length) wrong.push(`${name} (${px}, ${by} px): ${off}`)
      }
  assert.deepEqual(wrong, [])
})

test('making the window lower and back, step by step: what is below the fold keeps its height, and at the end nothing has moved', () => {
  const wrong = []
  // De 400, para que se vea si alguno pierde alto: con menos ya estarían en su mínimo.
  for (const { name, layout } of everyLayout(400)) {
    const page = new GridPage(layout, WIDTH, 886)
    const [before, seen] = [page.rowsBelow(), page.seen()]
    const steps = Array.from({ length: 15 }, (_, i) => 886 - Math.round((280 * (i + 1)) / 15))
    for (const fold of steps) page.resize(WIDTH, fold)
    const low = page.rowsBelow()
    for (const fold of [...steps.toReversed(), 886]) page.resize(WIDTH, fold)
    const back = page.rowsBelow()
    if ([low, back].some((now) => now.some((h, i) => Math.abs(h - before[i]) > 1)))
      wrong.push(`${name}: ${before} → ${low} → ${back}`)
    const off = changes(seen, page.seen())
    if (off.length) wrong.push(`${name}: ${off}`)
  }
  assert.deepEqual(wrong, [])
})

test('closing any group: the rows and columns it was not in keep their proportions', () => {
  /** Las partes de cada rama que no lleva a `closed`, por sus grupos; las columnas del pliegue, no: sus
   *  filas van en px. */
  const parts = ({ grid }, closed) => {
    const out = {}
    const walk = (node, stacks, depth) => {
      if (node.type === 'leaf') return [node.data.id]
      const ids = node.data.map((kid) => walk(kid, !stacks, depth + 1))
      if (!ids.flat().includes(closed) && !(stacks && depth < 2)) {
        const total = node.data.reduce((sum, { size }) => sum + size, 0)
        out[ids.map((id) => id.join('+')).join(' ')] = node.data.map(({ size }) => size / total)
      }
      return ids.flat()
    }
    walk(grid.root, grid.orientation === 'VERTICAL', 0)
    return out
  }
  const wrong = []
  // Estrecha y con los bordes movidos: al igualar las columnas, dockview aprieta alguno en su mínimo.
  for (const by of [60, -60, 200])
    for (const { name, layout } of LAYOUTS)
      for (const closed of name.match(/\w{3,}/g)) {
        const page = new GridPage(layout, 700, FOLDS[1])
        for (const border of page.borders()) page.drag(border, by)
        const before = parts(page.saved(), closed)
        page.close(closed)
        const after = parts(page.saved(), closed)
        for (const [ids, old] of Object.entries(before))
          if (after[ids] && old.some((part, i) => Math.abs(part - after[ids][i]) > 0.01))
            wrong.push(`${name}, sin ${closed}, ${by} px, ${ids}: ${old} → ${after[ids]}`)
      }
  assert.deepEqual(wrong, [])
})

test('closing or opening a tab without changing any size: the next window still sees it', () => {
  // Cerrar Equity, detrás de Chart, no cambia ningún tamaño; mover el borde y cerrar Trials, tampoco el de
  // la columna de Chart, que se queda donde se soltó (Hd-10).
  const page = new GridPage(layoutOf('H[V[price+equity trades] run+trials]'), WIDTH, 886)
  page.setViews('price+equity', ['price'])
  page.resize(WIDTH, 806)
  page.resize(WIDTH, 886)
  const under = page.borders().find(({ path }) => path.length === 1)
  page.drag(under, -60)
  page.setViews('run+trials', ['run'])
  assert.equal(page.seen()['price+equity'][1], 826)
  // Run, en el grupo de Equity, es lo que lo hace acabar en el pliegue: sin él mide la zona entera, y al
  // volver, el pliegue otra vez.
  const other = new GridPage(layoutOf('H[V[price trades] equity+run]'), WIDTH, 886)
  const equity = () => other.seen()['equity+run'][1]
  other.setViews('equity+run', ['equity'])
  const whole = equity()
  other.resize(WIDTH, 880)
  assert.deepEqual([whole, equity()], [886 + 4 + 300, 880 + 4 + 300])
  other.setViews('equity+run', ['equity', 'run'])
  other.resize(WIDTH, 870)
  assert.equal(equity(), 870)
})

test('making the window narrower and back, step by step: no column has moved', () => {
  const wrong = []
  for (const { name, layout } of LAYOUTS)
    for (const by of [0, 60]) {
      const page = new GridPage(layout, 1592, 886)
      for (const border of page.borders()) page.drag(border, by)
      page.resize(1592, 886)
      const before = page.seen()
      const steps = Array.from({ length: 12 }, (_, i) => 1592 - 81 * (i + 1))
      for (const width of steps) page.resize(width, 886)
      for (const width of [...steps.toReversed(), 1592]) page.resize(width, 886)
      const off = changes(before, page.seen())
      if (off.length) wrong.push(`${name} (${by} px): ${off}`)
    }
  assert.deepEqual(wrong, [])
})

test('dropping a panel on the edge of the whole zone: only the one beside makes room', () => {
  const page = (name) => new GridPage(layoutOf(name), WIDTH, 886)
  const drop = (name, id, side, by = 0) => {
    const at = page(name)
    // Columnas distintas: con todas iguales, repartir por igual no se notaría.
    for (const border of at.borders().filter(({ path }) => path.length === 0)) at.drag(border, by)
    const before = at.seen()
    at.dropAtEdge(id, side)
    return { before, after: at.seen() }
  }
  // Equity, pestaña de Chart, a la derecha del todo: la mitad de Run; Chart y Trades, como estaban.
  const right = drop('H[price+equity trades run]', 'equity', 'right', 150)
  assert.deepEqual(changes(right.before, right.after, ['run']), [])
  const half = (right.before.run[0] - 4) / 2
  assert.ok(Math.abs(right.after.run[0] - half) <= 1, `${right.after.run[0]}, no ${half}`)
  assert.ok(Math.abs(right.after['new-equity'][0] - half) <= 1)
  // A la izquierda, la mitad de Chart.
  const left = drop('H[price+equity trades run]', 'equity', 'left', 150)
  assert.deepEqual(changes(left.before, left.after, ['price+equity']), [])
  // Trades, sola en su columna: su hueco, para Chart y Run; y entonces, la mitad de Run.
  const moved = drop('H[price trades run trials]', 'trades', 'right', 60).after
  assert.ok(Math.abs(moved.trials[0] - moved['new-trades'][0]) <= 1)
  // Abajo, a todo lo ancho: las filas de debajo conservan su alto y la página crece.
  const bottom = drop('V[price trades run+trials]', 'trials', 'bottom')
  assert.deepEqual(changes(bottom.before, bottom.after), [])
})

test('dropping a panel on the edge with a group maximized: the same as without it', () => {
  // Al salir del maximizado, dockview avisa antes de que el panel llegue: ese reparto no cuenta.
  const widths = (maximized) => {
    const page = new GridPage(layoutOf('H[price equity+trades run]'), WIDTH, 606)
    page.drag(page.borders()[0], 220)
    page.dropAtEdge('trades', 'right', maximized)
    return page.seen()
  }
  assert.deepEqual(changes(widths(false), widths(true)), [])
})

test('dropping a panel alone in its group on the edge where it already is: nothing changes', () => {
  const wrong = []
  for (const [name, id, side] of [
    ['H[price equity run]', 'run', 'right'],
    ['H[run V[price trades]]', 'run', 'left'],
    ['H[V[price trades] run]', 'run', 'right'],
    ['V[price equity trades]', 'trades', 'bottom'],
    ['H[price run]', 'run', 'right'],
  ]) {
    const page = new GridPage(layoutOf(name), WIDTH, 886)
    for (const border of page.borders()) page.drag(border, 60)
    const before = page.seen()
    page.dropAtEdge(id, side)
    const { [`new-${id}`]: moved, ...rest } = page.seen()
    const off = changes(before, { ...rest, [id]: moved })
    if (off.length) wrong.push(`${name}, ${id} ${side}: ${off}`)
  }
  assert.deepEqual(wrong, [])
})

test('dropping a tab on each side of the zone, in every shape: no other column changes its width', () => {
  const wrong = []
  for (const { name } of LAYOUTS.filter(({ name }) => !name.includes('trials')))
    for (const side of ['left', 'right', 'top', 'bottom']) {
      const page = new GridPage(layoutOf(name.replace('price', 'price+trials')), WIDTH, 886)
      for (const border of page.borders()) page.drag(border, 60)
      const before = page.seen()
      const { root } = page.grid
      const beside = side === 'left' ? 0 : root.children.length - 1
      // La de al lado: el primer o el último hijo de la raíz; si la raíz apila, todo es de al lado.
      const makesRoom = !['left', 'right'].includes(side)
        ? []
        : root.orientation === 'VERTICAL'
          ? Object.keys(before)
          : page.under([beside])
      page.dropAtEdge('trials', side)
      const off = changes(before, page.seen(), makesRoom).filter((what) => what.includes('ancho'))
      if (off.length) wrong.push(`${name}, ${side}: ${off}`)
    }
  assert.deepEqual(wrong, [])
})

test('Multi Chart: dragging a border between charts moves only the charts that touch it', () => {
  const ids = ['price', 'price-2', 'price-3', 'price-4']
  const wrong = []
  for (const layout of CHART_LAYOUTS.filter(({ count }) => count > 1)) {
    const open = () =>
      chartGrid(
        gridJson(slotTree(layout), ids, evenParts(layout), () => 200),
        1200,
        900,
      )
    for (const [i, border] of bordersOf(open().grid).entries())
      for (const by of [60, -60, 700, -700]) {
        const charts = open()
        const before = charts.seen()
        dragIn(charts.grid, charts, border, by, 0)
        const off = changes(before, charts.seen(), touchingIn(charts.grid, border))
        if (off.length) wrong.push(`${layout.id}, borde ${i}, ${by} px: ${off}`)
      }
  }
  assert.deepEqual(wrong, [])
})
