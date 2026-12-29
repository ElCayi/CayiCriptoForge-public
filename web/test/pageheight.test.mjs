// El alto de la zona de los paneles con el pliegue (pageheight.ts, Hd-7..11): la fila de arriba
// llena la ventana bajo el header y la barra; lo de debajo conserva su alto en px; nadie baja de su
// mínimo; y un espacio guardado se abre así sin "•".
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import { test } from 'node:test'
import { px } from './css.mjs'
import './src-imports.mjs'

const {
  aloneInColumn,
  byContent,
  columnShapes,
  DOCK_GAP,
  endsAlone,
  foldLayout,
  gapExtras,
  givenSizes,
  groupMinimum,
  maximizedHeight,
  MIN_HEIGHT,
  PRICE_CHROME,
  priceMinimum,
  resizes,
  runFolded,
  SECTION_CHROME,
  SECTION_ROW,
  squeezedMinimum,
  TAB_BAR,
  toFold,
  wholeHeights,
  withGaps,
  withoutBackground,
} = await import('../src/pageheight.ts')
const { migrate, panelFor, sameWorkspace, workspaceOf } = await import('../src/workspaces.ts')
const { DRAW_BAR, DRAW_BAR_FOLDED } = await import('../src/chartsection.ts')
const { withNewPanels } = await import('../src/saved.ts')

const FIXTURES = new URL('./fixtures/', import.meta.url)
const frozen = readdirSync(FIXTURES)
  .filter((name) => /^workspace-.*\.json$/.test(name))
  .map((name) => ({ name, ws: JSON.parse(readFileSync(new URL(name, FIXTURES), 'utf8')) }))

/** Lo que ocupan el header y la barra de Lab: 58 + 41 = 99 px; con la barra en dos líneas, más
 *  (140), y la fila de arriba queda más baja. */
const BARS = [99, 140]
/** Las ventanas en que se mira: una grande y la de un portátil. */
const WINDOWS = [
  [1600, 1000],
  [1280, 720],
]

/** El alto de cada grupo de `layout`, por su id, desde el de la zona (`grid.height`): una rama que
 *  apila reparte el suyo con los `size` de sus hijos y, además, se comprueba que sumen lo mismo; una
 *  que no, se lo da entero a cada hijo. */
function groupHeights(layout) {
  const heights = {}
  const walk = (node, height, stacks) => {
    if (node.type === 'leaf') {
      heights[node.data.id] = height
      return
    }
    if (stacks) {
      const total = node.data.reduce((sum, child) => sum + child.size, 0)
      assert.equal(total, height, 'the children of a column add up to its height')
      for (const child of node.data) walk(child, child.size, false)
    } else for (const child of node.data) walk(child, height, true)
  }
  walk(layout.grid.root, layout.grid.height, layout.grid.orientation === 'VERTICAL')
  return heights
}

/** Las filas de debajo del pliegue de `layout`, por su primer grupo, con su alto en dockview: los hijos
 *  de cada columna que apila varios, salvo el de arriba. */
function rowsBelow(layout) {
  const { root, orientation } = layout.grid
  const first = (node) => (node.type === 'leaf' ? node.data.id : first(node.data[0]))
  const columns = orientation === 'VERTICAL' || root.type === 'leaf' ? [root] : root.data
  return columns
    .filter((column) => column.type !== 'leaf')
    .flatMap((column) => column.data.slice(1))
    .map((row) => ({ group: first(row), height: row.size }))
}

/** El mínimo de cada grupo de `layout`, por su id. */
function groupMinimums(layout) {
  const minimums = {}
  const walk = (node) => {
    if (node.type === 'leaf')
      minimums[node.data.id] = groupMinimum(
        node.data.views.map((id) => ({ id, component: layout.panels[id]?.contentComponent })),
      )
    else node.data.forEach(walk)
  }
  walk(layout.grid.root)
  return minimums
}

const leaf = (id, views, size) => ({
  type: 'leaf',
  data: { views, activeView: views[0], id },
  size,
})
const branch = (data, size) => ({ type: 'branch', data, size })
const panels = (...ids) =>
  Object.fromEntries(
    ids.map((id) => [id, { id, contentComponent: id.startsWith('price-') ? 'chart' : id }]),
  )
const grid = (orientation, root, width, height) => ({
  grid: { root, width, height, orientation },
  panels: panels('price', 'price-2', 'equity', 'trades', 'run', 'trials'),
})

test('the frozen workspaces open with the top row filling the window and the rest at its px', () => {
  assert.ok(frozen.length >= 3)
  // Los de antes de Hd-29, con la equity arrastrada bajo Chart; el de la sección (ronda 9) y el de la
  // leyenda son el de fábrica, sin nada debajo.
  const factory = ['workspace-section.json', 'workspace-legend.json']
  for (const { name, ws } of frozen.filter(({ name }) => !factory.includes(name))) {
    // Como se abre: con los paneles que no conocía (withNewPanels), en su run.
    const layout = withNewPanels(panelFor(ws, ws.run ?? 'any'))
    // Todos tienen Price arriba de una columna con la equity debajo (id 2, en el alto guardado).
    const saved = groupHeights({ ...layout, grid: { ...layout.grid } })
    for (const [, height] of WINDOWS)
      for (const bars of BARS) {
        const fold = height - bars
        const { height: zone, layout: folded } = foldLayout(layout, fold)
        const below = rowsBelow(folded)
        const heights = groupHeights(folded)
        const minimums = groupMinimums(folded)
        const at = `${name} at ${height} with ${bars} px of bars`
        // Price, la fila de arriba de su columna, termina justo en el borde de la ventana.
        const price = folded.grid.root.data[0].data[0]
        assert.deepEqual(price.data.views, ['price'], at)
        assert.equal(heights[price.data.id], fold, `${at}: Price is not at the fold`)
        // La equity, debajo, con su alto guardado (o su mínimo, si era menos).
        assert.deepEqual(below, [{ group: '2', height: Math.max(Math.round(saved['2']), 240) }])
        assert.equal(heights['2'], below[0].height, at)
        assert.equal(zone, fold + below[0].height, at)
        for (const [id, h] of Object.entries(heights))
          assert.ok(h >= minimums[id], `${at}: group ${id} of ${h} px < ${minimums[id]}`)
        // Y sin "•": lo abierto es el mismo espacio que lo guardado.
        const opened = { ...panelFor(ws, ws.run ?? 'any'), layout: folded }
        assert.ok(
          sameWorkspace(workspaceOf(opened, ws.studies, ws.helpOnHover), {
            ...migrate(ws),
            panel: { ...migrate(ws).panel, layout },
          }),
          `${at}: opened with the fold, it has a "•"`,
        )
      }
  }
})

test('the frozen workspaces: what is below keeps its saved px, and the columns beside fill the zone', () => {
  const { ws } = frozen.find(({ name }) => name === 'workspace-v2-volume.json')
  const layout = withNewPanels(panelFor(ws, ws.run ?? 'any'))
  // v2: Price 699 y Equity 260 en 959, con Run · Trials al lado.
  const { height, layout: folded } = foldLayout(layout, 1000 - 99)
  assert.equal(height, 901 + 260)
  const heights = groupHeights(folded)
  assert.deepEqual(
    Object.values(heights).sort((a, b) => a - b),
    [260, 901, 1161],
  )
  // Los anchos, como estaban.
  assert.deepEqual(
    folded.grid.root.data.map((column) => column.size),
    layout.grid.root.data.map((column) => column.size),
  )
  // v1: la equity guardada en 239, uno menos que su mínimo: sube a 240.
  const v1 = frozen.find(({ name }) => name === 'workspace-v1.json').ws
  const { layout: opened } = foldLayout(withNewPanels(panelFor(v1, 'any')), 621)
  assert.deepEqual(rowsBelow(opened), [{ group: '2', height: 240 }])
})

/** Lo de fábrica: [Chart | Equity | Trades] y, al lado, [Run |
 *  Trials], sin nada debajo. */
const factoryLayout = () =>
  grid(
    'HORIZONTAL',
    branch(
      [leaf('1', ['price', 'equity', 'trades'], 1280), leaf('3', ['run', 'trials'], 320)],
      901,
    ),
    1600,
    901,
  )

/** Un espacio congelado con algo debajo: el de la ronda 2c (v2), con Price arriba, Equity ·
 *  Trades debajo, en 260 px (Trades, que no conocía, detrás de Equity: withNewPanels), y Run ·
 *  Trials al lado. Así era lo de fábrica antes de Hd-29, y así se sigue abriendo. */
const frozenBelow = () => {
  const { ws } = frozen.find(({ name }) => name === 'workspace-v2-volume.json')
  const layout = withNewPanels(panelFor(ws, ws.run ?? 'any'))
  const [price, below] = layout.grid.root.data[0].data
  assert.deepEqual([price.data.views, below.data.views], [['price'], ['equity', 'trades']])
  assert.equal(below.size, 260)
  return layout
}

test('the default shape (Hd-29): Chart, Equity and Trades in one group, nothing below the fold, no scroll', () => {
  for (const fold of [901, 621]) {
    const { height, layout: folded, ended, tops } = foldLayout(factoryLayout(), fold)
    // La zona mide justo el pliegue: el grupo de Chart y Run · Trials plegado acaban en él.
    assert.equal(height, fold)
    assert.deepEqual(groupHeights(folded), { 1: fold, 3: fold })
    assert.deepEqual([rowsBelow(folded), ended, tops], [[], [], []])
    assert.equal(folded.grid.root.size, fold)
  }
  // Los dos, solos en su columna.
  assert.deepEqual(aloneInColumn(factoryLayout()), ['1', '3'])
  // Su mínimo es el mayor de sus pestañas: el de Chart (484), también con Equity delante.
  assert.equal(groupMinimums(factoryLayout())['1'], MIN_HEIGHT.price)
  // Más baja que él, manda el mínimo y la página baja: Run · Trials, en su pliegue.
  const low = foldLayout(factoryLayout(), 351)
  assert.equal(low.height, MIN_HEIGHT.price)
  assert.deepEqual(low.ended, [{ group: '3', background: MIN_HEIGHT.price - 351, column: '3' }])
  // Desplegada, Run · Trials mide su contenido y la página crece con ella (Hd-22).
  const content = (id, component) => (id === 'run' ? 2011 : (MIN_HEIGHT[component] ?? 0))
  const open = foldLayout(factoryLayout(), 901, content, endsAlone(true))
  assert.equal(open.height, 2011)
  assert.deepEqual(open.ended, [{ group: '1', background: 2011 - 901, column: '1' }])
})

test('a frozen workspace with Equity · Trades below: Price at the fold, what is below at its px', () => {
  for (const [fold, zone] of [
    [901, 1161],
    [621, 881],
  ]) {
    const { height, layout: folded, ended } = foldLayout(frozenBelow(), fold)
    assert.equal(height, zone)
    // dockview mide Run · Trials hasta el fondo; se ve hasta el pliegue (Hd-22).
    assert.deepEqual(groupHeights(folded), { 1: fold, 2: 260, 3: zone })
    assert.deepEqual(rowsBelow(folded), [{ group: '2', height: 260 }])
    assert.deepEqual(ended, [{ group: '3', background: 260, column: '3' }])
    assert.equal(folded.grid.root.size, zone)
  }
})

test('a window lower than the minimum: the minimum wins and the page grows', () => {
  const layout = grid(
    'HORIZONTAL',
    branch(
      [
        branch([leaf('1', ['price'], 641), leaf('2', ['equity', 'trades'], 260)], 1280),
        leaf('3', ['run', 'trials'], 320),
      ],
      901,
    ),
    1600,
    901,
  )
  // A 1000×450 quedan 351 px: Chart no baja de 471.
  const { height, layout: folded } = foldLayout(layout, 351)
  assert.equal(height, MIN_HEIGHT.price + 260)
  assert.deepEqual(groupHeights(folded), { 1: 471, 2: 260, 3: 731 })
  // Lo de debajo tampoco baja del suyo.
  const squeezed = grid(
    'VERTICAL',
    branch([leaf('1', ['price'], 800), leaf('2', ['equity', 'trades'], 100)], 1600),
    1600,
    900,
  )
  assert.deepEqual(groupHeights(foldLayout(squeezed, 621).layout), { 1: 621, 2: 240 })
  // Con Chart debajo: guardado en su mínimo de antes del aire (468) sube al de ahora; en el de entre
  // medias (476), se queda como estaba.
  const below = (price) =>
    grid(
      'VERTICAL',
      branch([leaf('2', ['trades'], 424), leaf('1', ['price'], price)], 1600),
      1600,
      900,
    )
  const opened = (price) => groupHeights(foldLayout(below(price), 621).layout)['1']
  assert.deepEqual([468, 476].map(opened), [471, 476])
})

test('a root that stacks: its first row at the fold, whatever it holds; the rows below at their px', () => {
  // Price | Run · Trials arriba, Equity · Trades debajo, a todo el ancho.
  const layout = grid(
    'VERTICAL',
    branch(
      [
        branch([leaf('1', ['price'], 1280), leaf('3', ['run', 'trials'], 320)], 600),
        leaf('2', ['equity', 'trades'], 300),
      ],
      1600,
    ),
    1600,
    900,
  )
  const { height, layout: folded } = foldLayout(layout, 621)
  assert.equal(height, 921)
  assert.deepEqual(groupHeights(folded), { 1: 621, 3: 621, 2: 300 })
  assert.deepEqual(rowsBelow(folded), [{ group: '2', height: 300 }])
  // Hd-9: sin Run, Price llena él solo la fila de arriba (dockview deja la raíz apilando).
  const alone = grid(
    'VERTICAL',
    branch([leaf('1', ['price'], 600), leaf('2', ['equity', 'trades'], 300)], 1600),
    1600,
    900,
  )
  assert.deepEqual(groupHeights(foldLayout(alone, 901).layout), { 1: 901, 2: 300 })
  // Y sin nada debajo, la zona es el pliegue.
  const only = grid('VERTICAL', branch([leaf('1', ['price'], 900)], 1600), 1600, 900)
  const { height: h, layout: f } = foldLayout(only, 901)
  assert.equal(h, 901)
  assert.deepEqual(groupHeights(f), { 1: 901 })
})

test('inside the top row, what stacks keeps its proportions, in whole pixels', () => {
  // Arriba, Price con un segundo precio debajo, en una columna dentro de la fila de arriba.
  const layout = grid(
    'VERTICAL',
    branch(
      [
        branch(
          [
            branch([leaf('1', ['price'], 600), leaf('4', ['price-2'], 300)], 1280),
            leaf('3', ['run', 'trials'], 320),
          ],
          900,
        ),
        leaf('2', ['equity', 'trades'], 260),
      ],
      1600,
    ),
    1600,
    1160,
  )
  const { layout: folded } = foldLayout(layout, 1001)
  const heights = groupHeights(folded)
  assert.equal(heights['1'] + heights['4'], 1001)
  assert.equal(heights['1'], Math.round((1001 * 600) / 900))
  assert.equal(heights['3'], 1001)
})

test('inside the top row, nobody goes under its minimum: the others in its column give it up', () => {
  // Chart sobre Equity, y Run al lado; debajo, a todo lo ancho, Trials.
  const row = (price, equity) =>
    branch(
      [
        branch([leaf('1', ['price'], price), leaf('2', ['equity'], equity)], 640),
        leaf('3', ['run'], 628),
      ],
      price + equity + 4,
    )
  const heights = (fold) => {
    const layout = grid('VERTICAL', branch([row(530, 352), leaf('4', ['trials'], 436)], 1272))
    const { layout: folded } = foldLayout(layout, fold, undefined, undefined, undefined, 4)
    const [top, below] = folded.grid.root.data
    return [...top.data[0].data.map(({ size }) => size), top.size, below.size]
  }
  // Donde caben, en su proporción; a 750, a Chart le tocarían 448 y lleva su mínimo, 471.
  assert.deepEqual(heights(886), [530, 352, 886, 436])
  assert.deepEqual(heights(750), [471, 275, 750, 436])
})

test('maximized, the zone is the height under the bars, or the minimum of the group', () => {
  assert.equal(maximizedHeight(621, MIN_HEIGHT.price), 621)
  assert.equal(maximizedHeight(351, MIN_HEIGHT.price), 471)
  // Hacia abajo: un px de más es una página con scroll (con zoom, o a escala 1,25).
  assert.equal(maximizedHeight(620.6, MIN_HEIGHT.equity), 620)
  assert.equal(maximizedHeight(619.99, MIN_HEIGHT.equity), 620)
})

test('Hd-20: Price has the minimum of its parts, so it fits whole in the fold or the page grows', () => {
  // Pestañas 36, con el aire, y eje 28 (medido, ronda-6/f33/hd20-medidas.md); cada panel, su alto y 1 px.
  // Desde MC-0, la pestaña y la fila de la sección (32) van una vez, y los marcos y LOG/AUTO, en esa
  // fila: cada gráfico, solo su eje.
  assert.equal(PRICE_CHROME, 28)
  assert.equal(SECTION_CHROME, 68)
  // Lo de fábrica, Volume y %B de 90: un gráfico, y la sección con él (antes de MC-0, 484).
  assert.equal(priceMinimum([90, 90]), 403)
  assert.equal(MIN_HEIGHT.price, 471)
  assert.equal(priceMinimum([]), 221)
  assert.equal(priceMinimum([90]), 312)
  assert.equal(priceMinimum([90, 90, 90]), 494)
  // El v2, con sus franjas guardadas (Volume 180, %B 60).
  assert.equal(priceMinimum([180, 60]), 463)
  // Con el mínimo que diga cada panel: un Price con tres paneles a 1280×720 (pliegue 621) cabe; en
  // una ventana más baja (400), manda su mínimo y la página baja.
  const layout = grid(
    'HORIZONTAL',
    branch(
      [
        branch([leaf('1', ['price'], 641), leaf('2', ['equity', 'trades'], 260)], 1280),
        leaf('3', ['run', 'trials'], 320),
      ],
      901,
    ),
    1600,
    901,
  )
  const minimum = (id, component) =>
    id === 'price' ? SECTION_CHROME + priceMinimum([90, 90, 90]) : (MIN_HEIGHT[component] ?? 0)
  assert.deepEqual(groupHeights(foldLayout(layout, 621, minimum).layout), {
    1: 621,
    2: 260,
    3: 881,
  })
  assert.deepEqual(groupHeights(foldLayout(layout, 400, minimum).layout), {
    1: 562,
    2: 260,
    3: 822,
  })
  // Y sin quitar paneles, uno sin ninguno baja su mínimo: a 400, Price mide el pliegue.
  const bare = (id, component) =>
    id === 'price' ? SECTION_CHROME + priceMinimum([]) : (MIN_HEIGHT[component] ?? 0)
  assert.equal(groupHeights(foldLayout(layout, 400, bare).layout)['1'], 400)
  assert.equal(groupMinimum([{ id: 'price', component: 'price' }], minimum), 562)
})

test('a Price alone in its column ends at the fold; the rest of its column is page background', () => {
  // Chart | Trades con Equity debajo | Run · Trials.
  const layout = grid(
    'HORIZONTAL',
    branch(
      [
        leaf('1', ['price'], 640),
        branch([leaf('4', ['trades'], 641), leaf('2', ['equity'], 260)], 640),
        leaf('3', ['run', 'trials'], 320),
      ],
      901,
    ),
    1600,
    901,
  )
  const { height, layout: folded, ended } = foldLayout(layout, 901)
  // dockview lo mide entero (la zona); se ve hasta el pliegue, como Run · Trials plegado.
  assert.equal(height, 1161)
  assert.deepEqual(groupHeights(folded), { 1: 1161, 4: 901, 2: 260, 3: 1161 })
  assert.deepEqual(ended, [
    { group: '1', background: 260, column: '1' },
    { group: '3', background: 260, column: '3' },
  ])
  // Por debajo de su mínimo, hasta su mínimo (Chart, 471; Trades, 240; Run · Trials, 300).
  assert.deepEqual(foldLayout(layout, 351).ended, [
    { group: '1', background: 611 - 471, column: '1' },
    { group: '3', background: 611 - 351, column: '3' },
  ])
  // El congelado (v2), solo Run · Trials; y si la zona es el pliegue (sin nada debajo), ninguno.
  assert.deepEqual(foldLayout(frozenBelow(), 901).ended, [
    { group: '3', background: 260, column: '3' },
  ])
  const flat = grid(
    'HORIZONTAL',
    branch([leaf('1', ['price'], 901), leaf('3', ['run', 'trials'], 320)], 901),
    1600,
    901,
  )
  assert.deepEqual(foldLayout(flat, 901).ended, [])
  // Quien lo pide decide: ninguno, y los dos miden la zona.
  assert.deepEqual(foldLayout(layout, 901, undefined, () => null).ended, [])
})

test('Hd-22: Run · Trials folded, unfolded, and what it shows folded comes from its own function', () => {
  // Plegado, lo que se ve sale de runFolded (hoy, como un Price: el pliegue o su mínimo), aparte
  // del estado (endsAlone) y del botón.
  assert.equal(endsAlone(false)(['run', 'trials']), runFolded)
  assert.equal(endsAlone(false)(['trials']), runFolded)
  assert.equal(endsAlone(true)(['run', 'trials']), toFold)
  assert.equal(endsAlone(true)(['price']), toFold)
  assert.equal(endsAlone(false)(['equity', 'trades']), null)
  assert.equal(runFolded(620.6, 300), 620)
  assert.equal(runFolded(200, 300), 300)
  // Solo en su columna: el del congelado; con la raíz apilando, ninguno.
  assert.deepEqual(aloneInColumn(frozenBelow()), ['3'])
  const stacked = grid(
    'VERTICAL',
    branch(
      [
        branch([leaf('1', ['price'], 1280), leaf('3', ['run', 'trials'], 320)], 600),
        leaf('2', ['equity', 'trades'], 300),
      ],
      1600,
    ),
    1600,
    900,
  )
  assert.deepEqual(aloneInColumn(stacked), [])
  assert.deepEqual(foldLayout(stacked, 621).ended, [])
})

test('Hd-22: Run unfolded taller than its neighbour, the zone grows; Price stays at the fold and Equity at its px', () => {
  // Desplegado, su mínimo es su contenido con la pestaña: 2011 px (workspace.ts lo mide).
  const content = (id, component) => (id === 'run' ? 2011 : (MIN_HEIGHT[component] ?? 0))
  const { height, layout: folded, ended } = foldLayout(frozenBelow(), 901, content, endsAlone(true))
  assert.equal(height, 2011)
  // dockview mide Equity · Trades hasta el fondo: se ve en sus 260 y debajo, fondo de página.
  assert.deepEqual(groupHeights(folded), { 1: 901, 2: 2011 - 901, 3: 2011 })
  assert.deepEqual(rowsBelow(folded), [{ group: '2', height: 2011 - 901 }])
  assert.deepEqual(ended, [{ group: '2', background: 2011 - 901 - 260, column: '(1 2)' }])
  // Lo que se guarda y lo que se vuelve a plegar, sin ese fondo: Equity, sus 260.
  const own = withoutBackground(folded, ended)
  assert.equal(own.grid.root.data[0].data[1].size, 260)
  const again = foldLayout(own, 901, content, endsAlone(true))
  assert.deepEqual([again.height, again.ended], [height, ended])
  // Más corto que el pliegue y lo de debajo, acaba en lo suyo (o el pliegue) y debajo, fondo.
  const short = (id, component) => (id === 'run' ? 500 : (MIN_HEIGHT[component] ?? 0))
  const low = foldLayout(frozenBelow(), 901, short, endsAlone(true))
  assert.deepEqual([low.height, low.ended], [1161, [{ group: '3', background: 260, column: '3' }]])
  // Sin fondo que quitar, la misma disposición.
  const saved = frozenBelow()
  assert.equal(withoutBackground(saved, []), saved)
})

test('Hd-10: a dragged top row stays where it was dropped when a minimum changes, not the window', () => {
  // 1600×1000, pliegue 901: el congelado, en el pliegue. `tops` dice dónde dejó a Price.
  const first = foldLayout(frozenBelow(), 901)
  assert.deepEqual(first.tops, [{ group: '1', height: 901 }])
  // El separador de debajo de Price, arrastrado 60 px arriba: Price 841, Equity 320.
  const dragged = grid(
    'HORIZONTAL',
    branch(
      [
        branch([leaf('1', ['price'], 841), leaf('2', ['equity', 'trades'], 320)], 1280),
        leaf('3', ['run', 'trials'], 320),
      ],
      1161,
    ),
    1600,
    1161,
  )
  // El Volume más alto (120): el mínimo de Chart pasa de 471 a 501 y Chart se queda donde está.
  const withPrice = (lower) => (_id, component) =>
    component === 'price' ? SECTION_CHROME + priceMinimum(lower) : (MIN_HEIGHT[component] ?? 0)
  const taller = withPrice([120, 90])
  const kept = foldLayout(dragged, 901, taller, endsAlone(false), first.tops)
  assert.deepEqual(groupHeights(kept.layout), { 1: 841, 2: 320, 3: 1161 })
  assert.deepEqual(kept.ended, [{ group: '3', background: 1161 - 901, column: '3' }])
  // Sigue arrastrado para el siguiente: `tops` dice el pliegue, no lo que se le dejó.
  assert.deepEqual(kept.tops, [{ group: '1', height: 901 }])
  assert.equal(
    groupHeights(foldLayout(kept.layout, 901, taller, endsAlone(false), kept.tops).layout)['1'],
    841,
  )
  // Sin `placed` (otra ventana, o recargar), vuelve al pliegue.
  assert.equal(groupHeights(foldLayout(dragged, 901, taller).layout)['1'], 901)
  // Al salir del maximizado, con los `tops` de antes de maximizar, como estaba; si la ventana
  // cambió mientras tanto (workspace.ts los olvida), al pliegue.
  const back = (placed) =>
    groupHeights(foldLayout(dragged, 901, undefined, endsAlone(false), placed).layout)['1']
  assert.deepEqual([back(first.tops), back([])], [841, 901])
  // Un mínimo por encima de lo arrastrado (Volume de 480: 861): sube justo a él.
  const high = foldLayout(dragged, 901, withPrice([480, 90]), endsAlone(false), first.tops)
  assert.deepEqual(groupHeights(high.layout), { 1: 861, 2: 320, 3: 1181 })
  // Sin arrastrar, el mínimo nuevo con el pliegue: en una ventana más baja que el mínimo (pliegue
  // 401), Chart en el suyo sube con él a 501 y vuelve a bajar a 471.
  const low = foldLayout(frozenBelow(), 401)
  assert.deepEqual(low.tops, [{ group: '1', height: 471 }])
  const up = foldLayout(low.layout, 401, taller, endsAlone(false), low.tops)
  assert.equal(groupHeights(up.layout)['1'], 501)
  const down = foldLayout(up.layout, 401, undefined, endsAlone(false), up.tops)
  assert.equal(groupHeights(down.layout)['1'], 471)
})

test('Hd-10: a column is the same whatever happens in another, and not if it gains or loses a panel', () => {
  const column = (...views) => branch([leaf('1', ['price'], 841), leaf('2', views, 320)], 1280)
  const both = grid(
    'HORIZONTAL',
    branch([column('equity', 'trades'), leaf('3', ['run', 'trials'], 320)], 1161),
    1600,
    1161,
  )
  const shapes = columnShapes(both)
  assert.deepEqual([...shapes.keys()], ['1', '3'])
  // Sin Run ni Trials, dockview deja la columna de Chart como raíz; ni eso ni sus pestañas la cambian.
  const alone = grid('VERTICAL', column('trades', 'equity'), 1600, 1161)
  assert.equal(columnShapes(alone).get('1'), shapes.get('1'))
  // Otro panel en la de Run solo cambia esa; uno menos en la de Chart, la suya.
  const other = structuredClone(both)
  other.grid.root.data[1] = leaf('3', ['run'], 320)
  assert.equal(columnShapes(other).get('1'), shapes.get('1'))
  assert.notEqual(columnShapes(other).get('3'), shapes.get('3'))
  const less = grid('HORIZONTAL', branch([column('equity')], 1161), 1600, 1161)
  assert.notEqual(columnShapes(less).get('1'), shapes.get('1'))
})

test('Hd-10 with Run unfolded: the zone follows its content, and the dragged column beside stays', () => {
  const content = (height) => (id, component) =>
    id === 'run' || id === 'trials' ? height : (MIN_HEIGHT[component] ?? 0)
  // Desplegada, con Run delante (2011 px): Equity · Trades se ve en 260, con 850 de fondo debajo.
  const open = foldLayout(frozenBelow(), 901, content(2011), endsAlone(true))
  assert.deepEqual(open.ended, [{ group: '2', background: 850, column: '(1 2)' }])
  // Arrastrado 60 px arriba, dockview da Price 841 y Equity con el fondo, 1170: suya, 320.
  const dragged = grid(
    'HORIZONTAL',
    branch(
      [
        branch([leaf('1', ['price'], 841), leaf('2', ['equity', 'trades'], 1170)], 1280),
        leaf('3', ['run', 'trials'], 320),
      ],
      2011,
    ),
    1600,
    2011,
  )
  const own = withoutBackground(dragged, open.ended)
  // La pestaña Trials (3524 px): la zona la sigue, y Price y Equity siguen como se arrastraron.
  const trials = foldLayout(own, 901, content(3524), endsAlone(true), open.tops)
  assert.equal(trials.height, 3524)
  assert.deepEqual(groupHeights(trials.layout), { 1: 841, 2: 3524 - 841, 3: 3524 })
  assert.deepEqual(trials.ended, [{ group: '2', background: 3524 - 841 - 320, column: '(1 2)' }])
  // Lo mismo al plegarla (Run vuelve al pliegue; la zona, a Price y Equity).
  const folded = foldLayout(own, 901, undefined, endsAlone(false), open.tops)
  assert.deepEqual(groupHeights(folded.layout), { 1: 841, 2: 320, 3: 1161 })
})

test('a group moved whole to another column does not lose the page background of its old place', () => {
  // En el congelado, Run · Trials plegada acaba en el pliegue con 260 de fondo debajo.
  const opened = foldLayout(frozenBelow(), 901)
  // Movida entera (dockview le deja su id, 3) bajo Equity · Trades: dockview le da 400.
  const runBelow = grid(
    'HORIZONTAL',
    branch(
      [
        branch(
          [
            leaf('1', ['price'], 901),
            leaf('2', ['equity', 'trades'], 260),
            leaf('3', ['run', 'trials'], 400),
          ],
          1600,
        ),
      ],
      1561,
    ),
    1600,
    1561,
  )
  const own = withoutBackground(runBelow, opened.ended)
  assert.equal(own.grid.root.data[0].data[2].size, 400)
  assert.deepEqual(groupHeights(foldLayout(own, 901).layout), { 1: 901, 2: 260, 3: 400 })
  // Run desplegada (Equity · Trades con 850 de fondo), y Equity · Trades movida entera bajo Run.
  const content = (id, component) => (id === 'run' ? 2011 : (MIN_HEIGHT[component] ?? 0))
  const open = foldLayout(frozenBelow(), 901, content, endsAlone(true))
  const equityBelow = grid(
    'HORIZONTAL',
    branch(
      [
        leaf('1', ['price'], 1280),
        branch([leaf('3', ['run', 'trials'], 1200), leaf('2', ['equity', 'trades'], 260)], 320),
      ],
      1460,
    ),
    1600,
    1460,
  )
  const moved = withoutBackground(equityBelow, open.ended)
  assert.equal(moved.grid.root.data[1].data[1].size, 260)
  assert.equal(groupHeights(foldLayout(moved, 901, byContent, endsAlone(true)).layout)['2'], 260)
  // En su columna de siempre, sí se le quita.
  const kept = withoutBackground(open.layout, open.ended)
  assert.equal(kept.grid.root.data[0].data[1].size, 260)
})

test('a column that needs less than the zone does not stretch: its last group shows its px, page below', () => {
  // Price con Equity debajo, y Price 4h con Trades debajo, más alto.
  const layout = grid(
    'HORIZONTAL',
    branch(
      [
        branch([leaf('1', ['price'], 641), leaf('2', ['equity'], 260)], 800),
        branch([leaf('4', ['price-2'], 600), leaf('5', ['trades'], 400)], 800),
      ],
      1000,
    ),
    1600,
    1000,
  )
  layout.panels = panels('price', 'price-2', 'equity', 'trades')
  const { height, layout: folded, ended } = foldLayout(layout, 901)
  assert.equal(height, 901 + 400)
  assert.deepEqual(groupHeights(folded), { 1: 901, 2: 400, 4: 901, 5: 400 })
  assert.deepEqual(ended, [{ group: '2', background: 140, column: '(1 2)' }])
})

/** Chart y, debajo, una fila con otra columna dentro, [Trades sobre Equity | Trials]; al lado, Run. */
const nestedRow = () =>
  grid(
    'HORIZONTAL',
    branch(
      [
        branch(
          [
            leaf('1', ['price'], 901),
            branch(
              [
                branch([leaf('2', ['trades'], 280), leaf('3', ['equity'], 320)], 480),
                leaf('4', ['trials'], 476),
              ],
              604,
            ),
          ],
          960,
        ),
        leaf('5', ['run'], 320),
      ],
      901 + 604 + 4,
    ),
    1284,
    901 + 604 + 4,
  )
const foldNested = (layout, minimum, ends) => foldLayout(layout, 901, minimum, ends, undefined, 4)

test('a column inside a row below the fold: the page background goes under its last group only', () => {
  const unfolded = (id, component) => (id === 'run' ? 2011 : (MIN_HEIGHT[component] ?? 0))
  const { height, layout, ended } = foldNested(nestedRow(), unfolded, endsAlone(true))
  assert.equal(height, 2011)
  const background = 2011 - 901 - 604 - 4
  const [trades, equity] = layout.grid.root.data[0].data[1].data[0].data
  assert.deepEqual([trades.size, equity.size], [280, 320 + background])
  assert.deepEqual(
    ended.map((e) => [e.group, e.background]),
    [
      ['3', background],
      ['4', background],
    ],
  )
  // Quitado, los de antes: ni crece Trades ni encoge Equity al volver a plegar.
  const own = withoutBackground(layout, ended)
  assert.deepEqual(own.grid.root.data[0], nestedRow().grid.root.data[0])
  assert.deepEqual(foldNested(own, unfolded, endsAlone(true)).layout, layout)
})

test('the rows are asked for from the outside in, by a group that fills each one', () => {
  const { layout } = foldNested(nestedRow())
  const given = withGaps(layout, 1284, 4)
  // Chart; la fila de debajo es la última y se queda con lo que sobra. Dentro, Trades, y no la fila.
  assert.deepEqual(resizes(given, true), [
    { groups: [{ group: '1', size: 903 }], rest: 0 },
    { groups: [{ group: '2', size: 282 }], rest: 0 },
  ])
  // Lo pedido es lo que dockview ya tiene si nada se ha movido: no se le vuelve a pedir.
  const heights = givenSizes(layout, 4, true)
  assert.deepEqual(Object.fromEntries(heights), { 1: 903, 2: 282, 3: 322, 4: 606, 5: 1509 })
  for (const { groups } of resizes(given, true))
    for (const { group, size } of groups) assert.equal(heights.get(group), size)
})

test('the columns are asked for the same way, by their width', () => {
  const given = withGaps(foldNested(nestedRow()).layout, 1284, 4)
  // La de Chart, por Chart, que la llena; dentro, la de Trades y Equity, por cualquiera de los dos.
  assert.deepEqual(resizes(given, false), [
    { groups: [{ group: '1', size: 962 }], rest: 0 },
    { groups: [{ group: '2', size: 482 }], rest: 0 },
  ])
  assert.deepEqual(Object.fromEntries(givenSizes(nestedRow(), 4, false)), {
    1: 962,
    2: 482,
    3: 482,
    4: 478,
    5: 322,
  })
})

test('a row of several columns is asked for by one that fills it, or by a whole column at once', () => {
  /** Una fila `row` de 604 entre Chart y Trials. */
  const between = (row) => {
    const layout = grid(
      'VERTICAL',
      branch([leaf('1', ['price'], 621), row, leaf('9', ['trials'], 300)], 1272),
      1272,
      621 + 604 + 300 + 8,
    )
    return resizes(withGaps(layout, 1272, 4), true)
  }
  const column = branch([leaf('2', ['trades'], 280), leaf('3', ['equity'], 320)], 640)
  // Con uno que la llena (Run), por él, aunque no sea el primero.
  assert.deepEqual(between(branch([column, leaf('5', ['run'], 628)], 604)), [
    { groups: [{ group: '1', size: 624 }], rest: 0 },
    { groups: [{ group: '5', size: 607 }], rest: 0 },
    { groups: [{ group: '2', size: 282 }], rest: 0 },
  ])
  // Si no lo hay, los dos de una columna, que con lo que cede al hueco (3) suman la fila.
  const other = branch([leaf('5', ['run'], 300), leaf('6', ['equity'], 300)], 628)
  assert.deepEqual(between(branch([column, other], 604))[1], {
    groups: [
      { group: '2', size: 282 },
      { group: '3', size: 322 },
    ],
    rest: 3,
  })
})

// Hd-28a = c: un gráfico que comparte su columna, a lo alto, con otro se aprieta
// hasta su suelo (lo fijo, velas 108 y 40 por indicador); por debajo, la página baja. Desde MC-0,
// dentro de la sección (qué gráficos y el mínimo de la rejilla: multichart.test.mjs).

test('Hd-28a: the floor of a squeezed chart of the section', () => {
  // Lo fijo de cada gráfico (su eje, 28), 108 de velas y el píxel sin usar, y 40 + 1 por
  // indicador: 219 (antes de MC-0, con su pestaña, su fila de marcos y su tira, 300).
  assert.equal(squeezedMinimum([90, 90]), PRICE_CHROME + 109 + 41 + 41)
  assert.equal(squeezedMinimum([90, 90]), 219)
  // Uno más bajo que 40 (arrastrado a 30) no crece.
  assert.equal(squeezedMinimum([30, 90]), PRICE_CHROME + 109 + 31 + 41)
})

test('Hd-28a with MC-0: three charts in rows fit the fold at 1600×1000; at 1280×720 the page grows', () => {
  // Los tres en filas dentro de la sección: la sección pide su fila y tres suelos, 725 (antes, 900
  // con lo de cada uno). En el pliegue de 1600×1000 (901) caben con 176 de sobra; en el de
  // 1280×720 (621), no, y la página baja.
  const three = SECTION_CHROME + 3 * squeezedMinimum([90, 90])
  assert.equal(three, 725)
  const layout = grid(
    'HORIZONTAL',
    branch(
      [leaf('1', ['price', 'equity', 'trades'], 1280), leaf('3', ['run', 'trials'], 320)],
      901,
    ),
    1600,
    901,
  )
  const minimum = (id, component) => (id === 'price' ? three : (MIN_HEIGHT[component] ?? 0))
  assert.equal(foldLayout(layout, 901, minimum).height, 901)
  assert.equal(foldLayout(layout, 621, minimum).height, 725)
})

// El hueco entre las tarjetas. Lo que se guarda es lo que se ve, que es lo que da
// el `toJSON` de dockview; al ponérselo, dockview lo toma por lo de antes de quitarle a cada grupo su
// parte de los huecos.

/** Lo que dockview enseña de cada grupo con una disposición como la de withGaps en una zona de `width`
 *  por `height`: reparte cada rama en proporción a los `size` de sus hijos, en enteros, y le quita a
 *  cada uno `gap * (n - 1) / n` (splitview.ts, layoutViews, de dockview 8.8.3). */
function seenInDockview(layout, width, height, gap) {
  const seen = {}
  const walk = (node, along, across, stacks) => {
    if (node.type === 'leaf') {
      seen[node.data.id] = stacks ? [along, across] : [across, along]
      return
    }
    const total = node.data.reduce((sum, child) => sum + child.size, 0)
    const n = node.data.length
    let left = along
    node.data.forEach((child, i) => {
      const slot = i === n - 1 ? left : Math.round((child.size / total) * along)
      left -= slot
      walk(child, across, slot - (gap * (n - 1)) / n, !stacks)
    })
  }
  const { root, orientation } = layout.grid
  const stacks = orientation === 'VERTICAL'
  walk(root, stacks ? height : width, stacks ? width : height, stacks)
  return seen
}

const near = (a, b, what) => assert.ok(Math.abs(a - b) <= 1, `${what}: ${a}, not ${b}`)

test('the layout constants are the px of style.css', () => {
  assert.equal(px(':root', '--dock-gap'), DOCK_GAP)
  assert.equal(px('.dock .dv-tabs-and-actions-container', 'height'), TAB_BAR)
  assert.equal(px('.section-row', 'height'), SECTION_ROW)
  assert.equal(px('.draw-bar', 'width'), DRAW_BAR)
  assert.equal(px('.draw-bar.folded', 'width'), DRAW_BAR_FOLDED)
})

test('the gap counts between stacked groups and in no group: the zone grows by it', () => {
  const layout = grid(
    'HORIZONTAL',
    branch(
      [
        branch(
          [leaf('1', ['price'], 621), leaf('2', ['equity'], 260), leaf('3', ['trades'], 300)],
          960,
        ),
        leaf('4', ['run', 'trials'], 320),
      ],
      1181,
    ),
    1280,
    1181,
  )
  const ends = endsAlone(false)
  const folded = foldLayout(layout, 610, byContent, ends, undefined, 4)
  assert.equal(folded.height, 610 + 260 + 300 + 2 * 4)
  assert.deepEqual(rowsBelow(folded.layout), [
    { group: '2', height: 260 },
    { group: '3', height: 300 },
  ])
  // Run · Trials, sola en su columna, acaba en el pliegue, como la fila de arriba.
  assert.deepEqual(
    folded.ended.map(({ group, background }) => ({ group, background })),
    [{ group: '4', background: 260 + 300 + 2 * 4 }],
  )
  const seen = seenInDockview(withGaps(folded.layout, 1272, 4), 1272, folded.height, 4)
  near(seen['1'][0], 610, 'Chart')
  near(seen['2'][0], 260, 'Equity')
  near(seen['3'][0], 300, 'Trades')
  assert.equal(seen['4'][0], folded.height)
})

test('the gap: reopening what was saved does not move the columns, however many times', () => {
  let layout = grid(
    'HORIZONTAL',
    branch([leaf('1', ['price', 'equity'], 950), leaf('2', ['run', 'trials'], 318)], 610),
    1272,
    610,
  )
  for (let reload = 0; reload < 20; reload++) {
    const seen = seenInDockview(withGaps(layout, 1272, 4), 1272, 610, 4)
    assert.deepEqual([seen['1'][1], seen['2'][1]], [950, 318], `reload ${reload}`)
    const [one, two] = layout.grid.root.data
    const data = [
      { ...one, size: seen['1'][1] },
      { ...two, size: seen['2'][1] },
    ]
    layout = { ...layout, grid: { ...layout.grid, root: { ...layout.grid.root, data } } }
  }
})

test('the gap: with three stacked, reopening does not move the heights either', () => {
  // Con 2,67 px de hueco por grupo, dockview redondeaba: Trades perdía un píxel en cada recarga.
  const stacked = (...sizes) =>
    grid(
      'HORIZONTAL',
      branch(
        [
          branch(
            sizes.map((size, i) => leaf(String(i + 1), [['price', 'equity', 'trades'][i]], size)),
            960,
          ),
          leaf('4', ['run', 'trials'], 320),
        ],
        1138,
      ),
      1280,
      1138,
    )
  let layout = stacked(621, 240, 280)
  for (let reload = 0; reload < 20; reload++) {
    const { height, layout: folded } = foldLayout(
      layout,
      610,
      byContent,
      endsAlone(false),
      undefined,
      4,
    )
    assert.equal(height, 610 + 240 + 280 + 2 * 4, `reload ${reload}`)
    const seen = seenInDockview(withGaps(folded, 1272, 4), 1272, height, 4)
    for (const [id, h] of [
      ['1', 610],
      ['2', 240],
      ['3', 280],
    ])
      near(seen[id][0], h, `${id}, reload ${reload}`)
    layout = wholeHeights(stacked(seen['1'][0], seen['2'][0], seen['3'][0]), 4)
    assert.deepEqual(
      layout.grid.root.data[0].data.map((g) => g.size),
      [610, 240, 280],
      `reload ${reload}`,
    )
  }
  // Lo que se le da de más a cada uno, en enteros, suma los huecos.
  assert.deepEqual([...gapExtras(layout, 4, true).values()], [3, 3, 2, 0])
})

test('the gap: a workspace saved without it keeps its proportions', () => {
  // 960 y 320 en 1280, de antes del hueco: 3 a 1, también con él y en otra ventana.
  const layout = grid(
    'HORIZONTAL',
    branch([leaf('1', ['price'], 960), leaf('2', ['run'], 320)], 621),
    1280,
    621,
  )
  for (const width of [1272, 1592, 1092]) {
    const seen = seenInDockview(withGaps(layout, width, 4), width, 621, 4)
    near(seen['1'][1], (3 * (width - 4)) / 4, `Chart at ${width}`)
    near(seen['2'][1], (width - 4) / 4, `Run at ${width}`)
  }
})

test('the gap: each minimum carries what its group gives up, also in nested columns', () => {
  const layout = grid(
    'VERTICAL',
    branch(
      [
        branch(
          [
            leaf('1', ['price'], 640),
            branch([leaf('2', ['run'], 300), leaf('3', ['trials'], 300)], 640),
          ],
          604,
        ),
        leaf('4', ['equity'], 240),
      ],
      1280,
    ),
    1280,
    848,
  )
  const extras = gapExtras(layout, 4)
  // Dos filas: 2 cada una. Dentro de la de arriba, los dos apilados se reparten esos 2, más los suyos.
  assert.deepEqual(
    [...extras],
    [
      ['1', 2],
      ['2', 3],
      ['3', 3],
      ['4', 2],
    ],
  )
  // Un grupo solo no cede nada.
  const alone = grid('HORIZONTAL', branch([leaf('1', ['price'], 1280)], 621), 1280, 621)
  assert.deepEqual([...gapExtras(alone, 4)], [['1', 0]])
})
