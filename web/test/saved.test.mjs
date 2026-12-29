// Lo que el panel guarda para reabrirse como se dejó (src/saved.ts): un estado de antes de Hd-19,
// con gráficos que seguían la barra ('bar'), se abre en el marco de esta; uno de antes de ˅, sin
// `folded` en sus gráficos, o de antes de guardar la altura de las franjas, sin `heights`, se sigue
// reabriendo entero; y uno de antes de un panel sin botón (Trials, Trades) lo enseña como pestaña
// detrás de la suya (withNewPanels), pero uno que se cerró sigue cerrado.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  isSaved,
  keptLegend,
  legendChoice,
  LEGACY_KNOWN,
  PANEL_IDS,
  TABS_BEHIND,
  withNewPanels,
  withOwnTfs,
} = await import('../src/saved.ts')

/** Un estado guardado con un gráfico de precio `chart`. */
const savedWith = (chart) => ({
  run: '20261110-132913-sma-cross-btcusdt-1h-d4e2',
  tf: '1h',
  layout: { grid: {}, panels: {} },
  charts: { price: chart, 'price-2': { tf: '4h', cross: true, link: true, log: true, auto: true } },
  equity: { log: true, auto: true },
})
const OLD = { tf: 'bar', cross: true, link: false, log: true, auto: false }

test('a state saved before ˅ (no folded field) is still restored', () => {
  assert.equal(isSaved(savedWith(OLD)), true)
})

test('a chart saved following the bar (before Hd-19) opens in the bar timeframe of then', () => {
  const state = savedWith(OLD)
  assert.equal(isSaved(state), true)
  const charts = withOwnTfs(state)
  assert.deepEqual(charts.price, { ...OLD, tf: '1h' })
  assert.deepEqual(charts['price-2'], state.charts['price-2'])
  // Los de ahora, con el suyo, se quedan como están.
  const now = withOwnTfs({ ...state, tf: '4h', charts: { price: { ...OLD, tf: '15m' } } })
  assert.deepEqual(now, { price: { ...OLD, tf: '15m' } })
})

test('folded, if there, must be a yes or no', () => {
  assert.equal(isSaved(savedWith({ ...OLD, folded: true })), true)
  assert.equal(isSaved(savedWith({ ...OLD, folded: false })), true)
  assert.equal(isSaved(savedWith({ ...OLD, folded: 'yes' })), false)
  assert.equal(isSaved(savedWith({ ...OLD, folded: null })), false)
})

test('shown, if there, is the timeframe a chart showed because its own did not fit the run', () => {
  const fell = { ...OLD, tf: '1m', shown: '1h' }
  assert.equal(isSaved(savedWith(fell)), true)
  assert.deepEqual(withOwnTfs(savedWith(fell)).price, fell)
  assert.equal(isSaved(savedWith({ ...OLD, shown: '2h' })), false)
  assert.equal(isSaved(savedWith({ ...OLD, shown: null })), false)
})

test('heights, if there, must be whole pixels from 30 to 2000, of the volume, %B and equity strips only', () => {
  assert.equal(isSaved(savedWith({ ...OLD, heights: { volume: 140, percentB: 90 } })), true)
  // La franja de la equity (MC-1 = c) guarda su alto como las otras dos.
  assert.equal(isSaved(savedWith({ ...OLD, heights: { equity: 140 } })), true)
  assert.equal(isSaved(savedWith({ ...OLD, heights: { percentB: 120 } })), true)
  assert.equal(isSaved(savedWith({ ...OLD, heights: { volume: 30, percentB: 2000 } })), true)
  assert.equal(isSaved(savedWith({ ...OLD, heights: {} })), true)
  for (const heights of [
    null,
    [140],
    { volume: 0 },
    { volume: 1 },
    { volume: 29 },
    { volume: 2001 },
    { volume: 100000 },
    { volume: -5 },
    { volume: 12.5 },
    { volume: '140' },
    { equity: 29 },
    { equity: '90' },
    { oscillator: 90 },
  ])
    assert.equal(isSaved(savedWith({ ...OLD, heights })), false, JSON.stringify(heights))
})

test('runUnfolded (Hd-22), if there, must be a yes or no; without it, Run is folded', () => {
  const base = savedWith(OLD)
  assert.equal(isSaved(base), true)
  assert.equal(isSaved({ ...base, runUnfolded: true }), true)
  assert.equal(isSaved({ ...base, runUnfolded: false }), true)
  assert.equal(isSaved({ ...base, runUnfolded: 'yes' }), false)
  assert.equal(isSaved({ ...base, runUnfolded: null }), false)
})

test('the legend of a chart: what she chose, or the old fold as collapsed, or nothing', () => {
  const chart = { ...OLD, tf: '4h' }
  for (const legend of [undefined, 'open', 'collapsed'])
    assert.equal(isSaved(savedWith({ ...chart, legend })), true)
  for (const legend of [null, true, 'folded'])
    assert.equal(isSaved(savedWith({ ...chart, legend })), false)
  assert.equal(legendChoice({}), null)
  // `folded` a false lo escribía siempre: no lo eligió nadie.
  assert.equal(legendChoice({ folded: false }), null)
  assert.equal(legendChoice({ folded: true }), 'collapsed')
  assert.equal(legendChoice({ legend: 'open', folded: true }), 'open')
  // Lo que se guarda hoy: recogida, también como la leería un panel de antes de `legend`.
  assert.deepEqual(keptLegend('collapsed'), { legend: 'collapsed', folded: true })
  assert.deepEqual(keptLegend('open'), { legend: 'open' })
  assert.deepEqual(keptLegend(null), {})
  for (const choice of ['open', 'collapsed', null])
    assert.equal(legendChoice(keptLegend(choice)), choice)
})

test('known, if there, must be a list of panel ids', () => {
  const base = savedWith(OLD)
  assert.equal(isSaved({ ...base, known: [...PANEL_IDS] }), true)
  assert.equal(isSaved({ ...base, known: [] }), true)
  // Un id que este panel ya no tiene no lo invalida: solo dice que lo conocía.
  assert.equal(isSaved({ ...base, known: ['price', 'gone'] }), true)
  for (const known of [null, 'trades', [1], { trades: true }])
    assert.equal(isSaved({ ...base, known }), false, JSON.stringify(known))
})

/** Una disposición de dockview: el precio con la equity debajo y, a la derecha, la ficha; `extra`
 *  añade pestañas a un grupo ({ equity: ['trades'] }), y `without` quita paneles. */
function layoutOf({ extra = {}, without = [] } = {}) {
  const leaf = (id, first) => ({
    type: 'leaf',
    data: { views: [first, ...(extra[first] ?? [])], activeView: first, id },
    size: 300,
  })
  const leaves = [leaf('1', 'price'), leaf('2', 'equity'), leaf('3', 'run')].filter(
    (l) => !without.includes(l.data.views[0]),
  )
  const column = leaves.filter((l) => l.data.views[0] !== 'run')
  const right = leaves.filter((l) => l.data.views[0] === 'run')
  const ids = leaves.flatMap((l) => l.data.views)
  const title = (id) => id[0].toUpperCase() + id.slice(1)
  return {
    grid: {
      root: {
        type: 'branch',
        data: [{ type: 'branch', data: column, size: 1000 }, ...right],
        size: 900,
      },
      width: 1320,
      height: 900,
      orientation: 'HORIZONTAL',
    },
    panels: Object.fromEntries(
      ids.map((id) => [
        id,
        {
          id,
          contentComponent: id,
          tabComponent: 'help',
          title: TABS_BEHIND[id]?.title ?? title(id),
        },
      ]),
    ),
    activeGroup: '1',
  }
}
const groups = (layout) => layout.grid.root.data[0].data.concat(layout.grid.root.data.slice(1))
const viewsOf = (layout) => groups(layout).map((l) => [l.data.views.join(), l.data.activeView])

test('a layout from before Trials and Trades shows them as tabs behind Run and Equity', () => {
  const old = layoutOf()
  const opened = withNewPanels({ layout: old })
  assert.deepEqual(viewsOf(opened), [
    ['price', 'price'],
    ['equity,trades', 'equity'],
    ['run,trials', 'run'],
  ])
  assert.deepEqual(opened.panels.trades, {
    id: 'trades',
    contentComponent: 'trades',
    tabComponent: 'help',
    title: 'Trades',
  })
  assert.equal(opened.panels.trials.title, 'Trials')
  // Lo de dentro, igual; y lo guardado no se toca.
  assert.equal(opened.grid.width, 1320)
  assert.equal(opened.activeGroup, '1')
  assert.deepEqual(old, layoutOf())
  // Ya abiertos, no se vuelven a añadir: abrir otra vez da lo mismo.
  assert.deepEqual(withNewPanels({ layout: opened }), opened)
  assert.deepEqual(withNewPanels({ layout: opened, known: [...LEGACY_KNOWN] }), opened)
})

test('a panel the layout knew and does not have was closed, and stays closed', () => {
  const closed = layoutOf({ extra: { run: ['trials'] } })
  assert.equal(withNewPanels({ layout: closed, known: [...PANEL_IDS] }), closed)
  // Conocía Trials (abierto) y no Trades: solo se añade Trades.
  const opened = withNewPanels({ layout: closed, known: ['price', 'equity', 'run', 'trials'] })
  assert.deepEqual(viewsOf(opened), [
    ['price', 'price'],
    ['equity,trades', 'equity'],
    ['run,trials', 'run'],
  ])
})

test('without its anchor open, a new panel is not added (its shortcut opens it)', () => {
  const opened = withNewPanels({ layout: layoutOf({ without: ['equity'] }) })
  assert.deepEqual(viewsOf(opened), [
    ['price', 'price'],
    ['run,trials', 'run'],
  ])
  assert.equal('trades' in opened.panels, false)
})

test('a layout without the shape of dockview comes back as it was, for restore to reject', () => {
  for (const layout of [{}, { panels: {} }, { panels: {}, grid: null }, { panels: [], grid: {} }])
    assert.equal(withNewPanels({ layout }), layout)
})

const STATE = savedWith({ tf: '1h', cross: true, link: true, log: true, auto: true })

test('MC-0: a section must be a layout of the menu with its charts, parts and active', async () => {
  const { isSection } = await import('../src/saved.ts')
  const good = {
    layout: '2-columns',
    order: ['price', 'price-2'],
    sizes: [[0.5, 0.5]],
    active: 'price-2',
  }
  assert.ok(isSection(good))
  assert.ok(isSaved({ ...STATE, section: good }))
  assert.ok(!isSaved({ ...STATE, section: { ...good, active: 'price-3' } }))
  for (const bad of [
    { ...good, layout: '5-columns' },
    { ...good, order: ['price'] },
    { ...good, order: ['price-2', 'price'] },
    { ...good, order: ['price', 'price'] },
    { ...good, order: ['price', 'equity'] },
    { ...good, sizes: [[0.5, 0.6]] },
    { ...good, active: 'price-3' },
  ])
    assert.ok(!isSection(bad), JSON.stringify(bad))
})

test('MC-0: charts saved as dockview panels go into the section; Run keeps its width, Equity below its height', async () => {
  const { withSection } = await import('../src/saved.ts')
  const leaf = (id, views, size) => ({
    type: 'leaf',
    data: { views, activeView: views[0], id },
    size,
  })
  const branch = (data, size) => ({ type: 'branch', data, size })
  const panel = (id, component = id) => ({ id, contentComponent: component, tabComponent: 'help' })
  // [Chart con la equity debajo | Chart 2 | Run · Trials], como el congelado v1, con el 2 activo.
  const layout = {
    grid: {
      root: branch(
        [
          branch([leaf('1', ['price'], 600), leaf('2', ['equity'], 300)], 600),
          leaf('4', ['price-2'], 600),
          leaf('3', ['run', 'trials'], 400),
        ],
        900,
      ),
      width: 1600,
      height: 900,
      orientation: 'HORIZONTAL',
    },
    panels: Object.fromEntries(
      [
        panel('price'),
        panel('equity'),
        panel('run'),
        panel('trials'),
        panel('price-2', 'chart'),
      ].map((p) => [p.id, p]),
    ),
    activeGroup: '4',
  }
  const state = { ...STATE, layout }
  const opened = withSection(state)
  assert.deepEqual(opened.section, {
    layout: '2-columns',
    order: ['price', 'price-2'],
    sizes: [[0.5, 0.5]],
    active: 'price-2',
  })
  assert.equal('price-2' in opened.layout.panels, false)
  const [main, run] = opened.layout.grid.root.data
  // El sitio del 2, a la columna del principal; Run, con su ancho; la equity, con su alto.
  assert.deepEqual([main.size, run.size], [1200, 400])
  assert.deepEqual(
    main.data.map((n) => [n.data.views, n.size]),
    [
      [['price'], 600],
      [['equity'], 300],
    ],
  )
  assert.equal(opened.layout.activeGroup, '1')
  // Lo de entrada, sin tocar; uno que ya trae su sección, tal cual.
  assert.equal(state.layout, layout)
  assert.equal(withSection(opened), opened)
  // Tres en filas, solos en su columna: la raíz se queda con el principal, y en filas.
  const rows = {
    ...layout,
    grid: {
      ...layout.grid,
      root: branch(
        [
          branch(
            [leaf('1', ['price'], 300), leaf('5', ['price-2'], 300), leaf('6', ['price-3'], 300)],
            1200,
          ),
          leaf('3', ['run', 'trials'], 400),
        ],
        900,
      ),
    },
    panels: { ...layout.panels, 'price-3': panel('price-3', 'chart') },
    activeGroup: '1',
  }
  const three = withSection({ ...STATE, layout: rows })
  assert.equal(three.section.layout, '3-rows')
  assert.deepEqual(three.section.order, ['price', 'price-2', 'price-3'])
  assert.deepEqual(
    three.layout.grid.root.data.map((n) => [n.type, n.size]),
    [
      ['leaf', 1200],
      ['leaf', 400],
    ],
  )
  // M2 de revisor-28: el principal cerrado y el 2 abierto (el modelo de antes lo dejaba). La sección,
  // con el principal y el 2, va al sitio del 2, delante y activa; no se queda sin grupo.
  const mainClosed = withSection({
    ...STATE,
    layout: {
      ...layout,
      grid: {
        ...layout.grid,
        root: branch([leaf('4', ['price-2'], 1200), leaf('3', ['run', 'trials'], 400)], 900),
      },
      panels: Object.fromEntries(
        [panel('equity'), panel('run'), panel('trials'), panel('price-2', 'chart')].map((p) => [
          p.id,
          p,
        ]),
      ),
      activeGroup: '4',
    },
  })
  assert.deepEqual(mainClosed.section, {
    layout: '2-columns',
    order: ['price', 'price-2'],
    sizes: [[0.5, 0.5]],
    active: 'price-2',
  })
  assert.deepEqual(
    mainClosed.layout.grid.root.data.map((n) => [
      n.data.id,
      n.data.views,
      n.data.activeView,
      n.size,
    ]),
    [
      ['4', ['price'], 'price', 1200],
      ['3', ['run', 'trials'], 'run', 400],
    ],
  )
  assert.equal(mainClosed.layout.activeGroup, '4')
  assert.deepEqual(Object.keys(mainClosed.layout.panels).sort(), [
    'equity',
    'price',
    'run',
    'trials',
  ])
  assert.equal(mainClosed.layout.panels.price.contentComponent, 'price')
  assert.ok(isSaved(mainClosed))
  // Solo con añadidos abiertos (el 2 y el 3 de pestañas, el 3 delante): la sección, en su grupo, y
  // con su `section`; antes volvía sin ella y con el componente `chart`, que workspace.restore
  // rechaza.
  const onlyAdded = withSection({
    ...STATE,
    layout: {
      ...layout,
      grid: {
        ...layout.grid,
        root: branch(
          [
            {
              ...leaf('4', [], 1600),
              data: { views: ['price-2', 'price-3'], activeView: 'price-3', id: '4' },
            },
          ],
          900,
        ),
      },
      panels: { 'price-2': panel('price-2', 'chart'), 'price-3': panel('price-3', 'chart') },
      activeGroup: '4',
    },
  })
  assert.deepEqual(onlyAdded.section, {
    layout: '3-columns',
    order: ['price', 'price-2', 'price-3'],
    sizes: [[1 / 3, 1 / 3, 1 / 3]],
    active: 'price-3',
  })
  assert.deepEqual(
    onlyAdded.layout.grid.root.data.map((n) => [n.data.views, n.data.activeView]),
    [[['price'], 'price']],
  )
  assert.deepEqual(Object.keys(onlyAdded.layout.panels), ['price'])
  assert.ok(isSaved(onlyAdded))
})
