// Los espacios de trabajo (src/workspaces.ts): qué prefs se toman, cómo se arma y se aplica uno y
// cuándo lo que se ve ya no es lo guardado (el "•").
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  ADOPTED_KEY,
  applyStudies,
  isWorkspace,
  keepingAbsentRun,
  MAX_RUN,
  migrate,
  panelFor,
  runFor,
  sameWorkspace,
  studiesIn,
  WORKSPACE_VERSION,
  workspaceOf,
  isWorkspaceId,
  MAX_BYTES,
  MAX_IMPORT_BYTES,
  newWorkspaceId,
} = await import('../src/workspaces.ts')
const { pref, savedWithPrefix } = await import('../src/prefs.ts')
const { PANEL_IDS, withNewPanels } = await import('../src/saved.ts')

/** Un localStorage falso sobre un Map, con lo que usan los espacios. */
const fakeStorage = (entries) => {
  const stored = new Map(entries)
  return {
    stored,
    get length() {
      return stored.size
    },
    key: (i) => [...stored.keys()][i] ?? null,
    getItem: (key) => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, String(value)),
    removeItem: (key) => stored.delete(key),
  }
}

const RUN = '20261110-132913-sma-cross-btcusdt-1h-d4e2'
const OTHER = '20261110-141220-grid-neutral-btcusdt-1a64'
const CHART = { tf: 'bar', cross: true, link: true, log: true, auto: true }
/** Una disposición como la de dockview: el principal con la equity debajo, y otro gráfico. La
 *  equity, en la parte `1 - split` del alto o, con `below`, en ese alto en px. */
const layout = (width, height, split = 0.7, below = height * (1 - split)) => ({
  grid: {
    root: {
      type: 'branch',
      data: [
        {
          type: 'branch',
          data: [
            {
              type: 'leaf',
              data: { views: ['price'], activeView: 'price', id: '1' },
              size: height - below,
            },
            {
              type: 'leaf',
              data: { views: ['equity'], activeView: 'equity', id: '2' },
              size: below,
            },
          ],
          size: width / 2,
        },
        {
          type: 'leaf',
          data: { views: ['price-2'], activeView: 'price-2', id: '3' },
          size: width / 2,
        },
      ],
      size: height,
    },
    width,
    height,
    orientation: 'HORIZONTAL',
  },
  panels: { price: { id: 'price', contentComponent: 'price', title: 'Price' } },
  activeGroup: '1',
})
const view = (over = {}) => ({
  run: RUN,
  tf: '1h',
  layout: layout(1600, 900),
  charts: { price: CHART, 'price-2': { ...CHART, tf: '4h' } },
  equity: { log: true, auto: true },
  ...over,
})
const STUDIES = [
  ['cayiforge:studies:ema:v1', 'true'],
  ['cayiforge:studies:bollinger:length:v1', '30'],
  ['cayiforge:studies:ema:fast:color:v1', '"lime"'],
  [ADOPTED_KEY, 'true'],
]
/** Las prefs guardadas por clave, como las da savedWithPrefix, de unas entradas de localStorage. */
const prefsOf = (entries) => Object.fromEntries(entries.map(([k, v]) => [k, JSON.parse(v)]))
/** Las de un localStorage (falso), como las tendría en memoria la página al recargar. */
const prefsIn = (storage) => prefsOf([...storage.stored])

test('the studies are the saved prefs with their key, also ones added later, and nothing else', () => {
  const prefs = prefsOf([
    ...STUDIES,
    ['cayiforge:studies:volume:ma:v1', '20'], // uno que aún no existe (la 2c)
    ['cayiforge:studies:../x', '1'],
  ])
  assert.deepEqual(studiesIn(prefs), {
    'cayiforge:studies:ema:v1': true,
    'cayiforge:studies:bollinger:length:v1': 30,
    'cayiforge:studies:ema:fast:color:v1': 'lime',
    [ADOPTED_KEY]: true,
    'cayiforge:studies:volume:ma:v1': 20,
  })
})

test('the prefs of a workspace come from this tab, not from what another tab stored', () => {
  const storage = fakeStorage([['cayiforge:studies:test:fast:v1', '30']])
  globalThis.localStorage = storage
  try {
    const fast = pref('studies:test:fast', 20)
    pref('studies:test:slow', 50) // de fábrica: no entra
    pref('other', 1).set(2) // de otro prefijo: no entra
    // Otra pestaña cambia lo guardado; esta sigue viendo (y guardaría) lo suyo.
    storage.setItem('cayiforge:studies:test:fast:v1', '50')
    assert.deepEqual(savedWithPrefix('cayiforge:studies:test:'), {
      'cayiforge:studies:test:fast:v1': 30,
    })
    fast.set(40)
    assert.deepEqual(savedWithPrefix('cayiforge:studies:test:'), {
      'cayiforge:studies:test:fast:v1': 40,
    })
  } finally {
    delete globalThis.localStorage
  }
})

test('a workspace is the view with its run, the studies and the help', () => {
  const ws = workspaceOf(view(), prefsOf(STUDIES), false)
  assert.equal(ws.version, 2)
  assert.equal(ws.run, RUN)
  assert.equal('run' in ws.panel, false)
  assert.equal(ws.panel.tf, '1h')
  assert.equal(ws.helpOnHover, false)
  assert.equal(ws.studies['cayiforge:studies:bollinger:length:v1'], 30)
  assert.equal(isWorkspace(JSON.parse(JSON.stringify(ws))), true)
})

test('only the top shape makes a workspace', () => {
  const ws = workspaceOf(view(), prefsOf(STUDIES), true)
  // Uno de una versión que este panel no conoce, no (uno anterior a MC-0 tampoco leía la 2).
  assert.equal(isWorkspace({ ...ws, version: 3 }), false)
  assert.equal(isWorkspace({ ...ws, version: 1 }), true)
  assert.equal(isWorkspace({ ...ws, panel: [] }), false)
  assert.equal(isWorkspace({ ...ws, studies: null }), false)
  assert.equal(isWorkspace({ ...ws, helpOnHover: 'yes' }), false)
  assert.equal(isWorkspace({ ...ws, run: 7 }), false)
  // Un run tan largo como el nombre de una carpeta, sí; uno más largo no es de ningún checkout.
  assert.equal(isWorkspace({ ...ws, run: `${RUN}-${'x'.repeat(MAX_RUN - RUN.length - 1)}` }), true)
  assert.equal(isWorkspace({ ...ws, run: 'x'.repeat(MAX_RUN + 1) }), false)
  const { run: _, ...withoutRun } = ws
  assert.equal(isWorkspace(withoutRun), true) // de antes del run: se sigue cargando
  assert.equal(isWorkspace(null), false)
})

test('loading opens its run if it is here; if not, or without one, the run being viewed', () => {
  const ws = workspaceOf(view(), prefsOf(STUDIES), true)
  const { run: _, ...old } = ws
  assert.equal(runFor(ws, [OTHER, RUN], OTHER), RUN)
  assert.equal(runFor(ws, [OTHER], OTHER), OTHER) // de otro worktree, o ya borrado
  assert.equal(runFor(old, [OTHER, RUN], OTHER), OTHER)
  assert.equal(runFor(ws, [], ''), '')
})

test('saving keeps a run that is not here, unless the run was changed on purpose', () => {
  const away = '20261231-000000-not-here-0000'
  // Cargado sobre RUN, el que se quedó en lugar de su run ausente.
  const stored = { ...workspaceOf(view(), prefsOf(STUDIES), true), run: away }
  const seen = workspaceOf(
    view(),
    prefsOf([...STUDIES, ['cayiforge:studies:ema:fast:v1', '9']]),
    true,
  )
  const kept = keepingAbsentRun(seen, stored, RUN)
  assert.equal(kept.run, away) // sin cambiar de run: el suyo
  assert.deepEqual({ ...kept, run: RUN }, seen) // y lo demás, lo que se ve
  const moved = { ...seen, run: OTHER }
  assert.equal(keepingAbsentRun(moved, stored, RUN).run, OTHER) // cambiado a propósito: el de ahora
  // Un espacio normal (su run está: no hay `kept`), o uno sin run, guarda lo que se ve.
  assert.equal(keepingAbsentRun(seen, { ...stored, run: RUN }, undefined), seen)
  const { run: _, ...old } = stored
  assert.equal(keepingAbsentRun(seen, old, RUN), seen)
  assert.equal(keepingAbsentRun(seen, null, undefined), seen)
})

test('loading puts the run it opens, and ignores a layout it cannot read', () => {
  const ws = workspaceOf(view(), prefsOf(STUDIES), true)
  const other = 'another-run'
  assert.deepEqual(panelFor(ws, other), { ...view(), run: other })
  assert.equal(
    panelFor({ ...ws, panel: { ...ws.panel, charts: { price: { tf: '7h' } } } }, other),
    null,
  )
})

test('loading replaces the studies, and never writes other prefs', () => {
  const storage = fakeStorage([
    ['cayiforge:studies:ema:v1', 'false'],
    ['cayiforge:studies:percentB:mult:v1', '3'],
    ['cayiforge:panel:v1', '"mine"'],
  ])
  const ws = {
    version: 1,
    panel: {},
    helpOnHover: true,
    studies: {
      'cayiforge:studies:ema:v1': true,
      'cayiforge:studies:bollinger:length:v1': 30,
      'cayiforge:panel:v1': 'theirs',
      'cayiforge:studies:../x': 1,
      helpOnHover: false,
    },
  }
  applyStudies(ws, storage)
  assert.deepEqual(Object.fromEntries(storage.stored), {
    'cayiforge:studies:ema:v1': 'true',
    'cayiforge:studies:bollinger:length:v1': '30',
    'cayiforge:panel:v1': '"mine"',
    [ADOPTED_KEY]: 'true', // si no, el %B copiaría la Bollinger del espacio al recargar
  })
})

test('built, applied and built again, it is the same workspace', () => {
  const ws = workspaceOf(view(), prefsOf(STUDIES), true)
  const storage = fakeStorage([['cayiforge:studies:volume:v1', 'false']])
  applyStudies(ws, storage)
  const again = workspaceOf(panelFor(ws, runFor(ws, [OTHER, RUN], OTHER)), prefsIn(storage), true)
  assert.deepEqual(again, ws)
  assert.equal(sameWorkspace(again, ws), true)
})

test('the "•": the window, key order, the active group and the maximized one do not count; the rest does', () => {
  const stored = workspaceOf(view(), prefsOf(STUDIES), true)
  const now = (over = {}, studies = STUDIES, help = true) =>
    workspaceOf(view(over), prefsOf(studies), help)
  assert.equal(sameWorkspace(now(), stored), true)
  // Otra ventana, con el pliegue (Hd-7): el principal, en el alto que queda; la equity, debajo,
  // con su alto en px (270), y a un píxel por el redondeo; lo de a lo ancho, en proporción.
  assert.equal(sameWorkspace(now({ layout: layout(1280, 640, 0, 270) }), stored), true)
  assert.equal(sameWorkspace(now({ layout: layout(1280, 640, 0, 271) }), stored), true)
  assert.equal(
    sameWorkspace(now({ layout: { ...layout(1600, 900), activeGroup: '3' } }), stored),
    true,
  )
  const reordered = JSON.parse(JSON.stringify(stored), (_, v) =>
    v && typeof v === 'object' && !Array.isArray(v)
      ? Object.fromEntries(Object.entries(v).reverse())
      : v,
  )
  assert.equal(sameWorkspace(reordered, stored), true)
  // Uno guardado maximizado, de antes de Max-b: el maximizado no cuenta.
  const maximized = layout(1600, 900)
  maximized.grid.maximizedNode = { location: [0] }
  assert.equal(
    sameWorkspace(now(), workspaceOf(view({ layout: maximized }), prefsOf(STUDIES), true)),
    true,
  )
  // Sin la marca del %B: es de la migración, no un ajuste.
  assert.equal(sameWorkspace(now({}, STUDIES.slice(0, 3)), stored), true)

  assert.equal(sameWorkspace(now({ layout: layout(1600, 900, 0.6) }), stored), false)
  // La misma proporción en otra ventana ya no es lo mismo: la equity, en otro alto (210 y no 270),
  // es un separador arrastrado.
  assert.equal(sameWorkspace(now({ layout: layout(1280, 700) }), stored), false)
  assert.equal(sameWorkspace(now({ layout: layout(1600, 900, 0, 268) }), stored), false)
  assert.equal(sameWorkspace(now({ tf: '4h' }), stored), false)
  assert.equal(
    sameWorkspace(now({ charts: { price: CHART, 'price-2': { ...CHART, tf: '1d' } } }), stored),
    false,
  )
  assert.equal(sameWorkspace(now({ equity: { log: false, auto: true } }), stored), false)
  const longer = [
    ...STUDIES.slice(0, 1),
    ['cayiforge:studies:bollinger:length:v1', '40'],
    ...STUDIES.slice(2),
  ]
  assert.equal(sameWorkspace(now({}, longer), stored), false)
  assert.equal(sameWorkspace(now({}, STUDIES, false), stored), false)
  // Otro run: también es otra forma de trabajar.
  assert.equal(sameWorkspace(now({ run: OTHER }), stored), false)
  // Run desplegada sí cuenta (Hd-22), con Run · Trials sola en su columna (a la derecha, en vez
  // del otro gráfico); plegada es como lo guardado sin el campo, de antes.
  const runAlone = layout(1600, 900)
  runAlone.grid.root.data[1].data = { views: ['run'], activeView: 'run', id: '3' }
  runAlone.panels.run = { id: 'run', contentComponent: 'run', title: 'Run' }
  const withRun = (over) => now({ layout: runAlone, ...over })
  const storedRun = workspaceOf(view({ layout: runAlone }), prefsOf(STUDIES), true)
  assert.equal(sameWorkspace(withRun({ runUnfolded: true }), storedRun), false)
  assert.equal(sameWorkspace(withRun({ runUnfolded: false }), storedRun), true)
  const unfolded = workspaceOf(
    view({ layout: runAlone, runUnfolded: true }),
    prefsOf(STUDIES),
    true,
  )
  assert.equal(sameWorkspace(withRun({ runUnfolded: true }), unfolded), true)
  assert.equal(sameWorkspace(withRun({ runUnfolded: false }), unfolded), false)
  // Sin Run · Trials sola en su columna, desplegarla no cambia nada a la vista: sin "•".
  assert.equal(sameWorkspace(now({ runUnfolded: true }), stored), true)
  const underPrice = layout(1600, 900)
  underPrice.grid.root.data[0].data.push({
    type: 'leaf',
    data: { views: ['run'], activeView: 'run', id: '4' },
    size: 300,
  })
  underPrice.panels.run = { id: 'run', contentComponent: 'run', title: 'Run' }
  const storedUnder = workspaceOf(view({ layout: underPrice }), prefsOf(STUDIES), true)
  assert.equal(sameWorkspace(now({ layout: underPrice, runUnfolded: true }), storedUnder), true)
  // Lo que no se entiende tampoco se despliega, ni rompe.
  const broken = { ...layout(1600, 900), grid: { root: 'x', orientation: 'HORIZONTAL' } }
  const storedBroken = workspaceOf(view({ layout: broken }), prefsOf(STUDIES), true)
  assert.equal(sameWorkspace(now({ layout: broken, runUnfolded: true }), storedBroken), true)
})

test('the "•" does not count the timeframe a chart shows because its own does not fit (shown)', () => {
  const own = { price: { ...CHART, tf: '1m' }, 'price-2': { ...CHART, tf: '4h' } }
  const stored = workspaceOf(view({ charts: own }), prefsOf(STUDIES), true)
  const now = (price) => workspaceOf(view({ charts: { ...own, price } }), prefsOf(STUDIES), true)
  // Depende del run: el elegido es el mismo, aunque se vea otro.
  assert.equal(sameWorkspace(now({ ...own.price, shown: '1h' }), stored), true)
  // Otro elegido sí es otra forma de trabajar.
  assert.equal(sameWorkspace(now({ ...own.price, tf: '5m', shown: '1h' }), stored), false)
})

test('the "•" counts the legend she chose, never the automatic one, and reads the old fold', () => {
  const ws = (chart) =>
    workspaceOf(view({ charts: { price: { ...CHART, ...chart } } }), prefsOf(STUDIES), true)
  // Sin `legend` (automática), lo guardado antes con `folded` a false, o sin él, es lo mismo.
  assert.equal(sameWorkspace(ws({}), ws({ folded: false })), true)
  assert.equal(sameWorkspace(ws({ legend: 'open' }), ws({ folded: false })), false)
  assert.equal(sameWorkspace(ws({ legend: 'collapsed' }), ws({})), false)
  assert.equal(sameWorkspace(ws({ legend: 'open' }), ws({ legend: 'open' })), true)
  // Con los indicadores plegados se abre recogida: sigue siendo él hasta que ella la abre.
  assert.equal(sameWorkspace(ws({ legend: 'collapsed' }), ws({ folded: true })), true)
  assert.equal(sameWorkspace(ws({ legend: 'open' }), ws({ folded: true })), false)
})

test('the "•" of a workspace from before a panel: its new tab is no change, closing it is', () => {
  const old = view()
  delete old.known
  const stored = workspaceOf(old, prefsOf(STUDIES), true)
  // Como lo abre el panel: Trades detrás de Equity, y con `known`.
  const opened = view({ layout: withNewPanels(old), known: [...PANEL_IDS] })
  assert.deepEqual(opened.layout.grid.root.data[0].data[1].data.views, ['equity', 'trades'])
  assert.equal(sameWorkspace(workspaceOf(opened, prefsOf(STUDIES), true), stored), true)
  // Cerrado a mano tras cargarlo: lo que se ve ya no es lo que el espacio abre.
  const closed = view({ known: [...PANEL_IDS] })
  assert.equal(sameWorkspace(workspaceOf(closed, prefsOf(STUDIES), true), stored), false)
  // Guardado así, cerrado se queda: es su forma de trabajar, sin "•".
  const savedClosed = workspaceOf(closed, prefsOf(STUDIES), true)
  assert.equal(sameWorkspace(workspaceOf(closed, prefsOf(STUDIES), true), savedClosed), true)
})

test('the "•" counts each study by the value it would use, not by whether it was saved', () => {
  pref('studies:test:hidden', false)
  pref('studies:test:length', 20, { accept: (v) => (v === 20 || v === 30 ? v : undefined) })
  const stored = workspaceOf(view(), prefsOf(STUDIES), true)
  const now = (extra) => workspaceOf(view(), prefsOf([...STUDIES, ...extra]), true)
  const storedWith = (key, value) => ({ ...stored, studies: { ...stored.studies, [key]: value } })
  // 👁 dos veces: guardada a mano en su valor de fábrica, se ve igual.
  assert.equal(sameWorkspace(now([['cayiforge:studies:test:hidden:v1', 'false']]), stored), true)
  assert.equal(sameWorkspace(now([['cayiforge:studies:test:hidden:v1', 'true']]), stored), false)
  assert.equal(sameWorkspace(now([['cayiforge:studies:test:length:v1', '30']]), stored), false)
  // Uno que su pref no entiende se carga en el de fábrica: se ve igual.
  assert.equal(sameWorkspace(now([]), storedWith('cayiforge:studies:test:length:v1', 7)), true)
  // Uno que ninguna pref de este panel lee (de uno más nuevo): Save lo perdería, así que cuenta.
  assert.equal(sameWorkspace(now([]), storedWith('cayiforge:studies:future:v1', 1)), false)
})

test('the "•" of a workspace saved without a run: any run is its own', () => {
  const { run: _, ...old } = workspaceOf(view(), prefsOf(STUDIES), true)
  const now = (over = {}) => workspaceOf(view(over), prefsOf(STUDIES), true)
  assert.equal(sameWorkspace(now(), old), true)
  assert.equal(sameWorkspace(now({ run: OTHER }), old), true)
  assert.equal(sameWorkspace(now({ run: OTHER, tf: '4h' }), old), false)
})

test('a workspace id and the drawings of an Export file are not what is seen: no "•" for them', () => {
  const id = newWorkspaceId()
  assert.ok(isWorkspaceId(id))
  const stored = { ...workspaceOf(view(), prefsOf(STUDIES), true), id }
  assert.ok(isWorkspace(stored))
  assert.equal(sameWorkspace(workspaceOf(view(), prefsOf(STUDIES), true), stored), true)
  const exported = { ...stored, drawings: { version: 1, instruments: {} } }
  assert.ok(isWorkspace(exported))
  assert.equal(sameWorkspace(workspaceOf(view(), prefsOf(STUDIES), true), exported), true)
  // Un id que no es un UUID no es un espacio que se pueda cargar.
  assert.equal(isWorkspace({ ...stored, id: '../x' }), false)
  assert.ok(MAX_IMPORT_BYTES > MAX_BYTES)
})

test('MC-0: a workspace is saved as version 2, and one of version 1 is migrated, not touched', () => {
  assert.equal(WORKSPACE_VERSION, 2)
  // Uno de la 1 con un segundo gráfico como panel de dockview, a la derecha del principal.
  const old = {
    ...workspaceOf(view(), prefsOf(STUDIES), false),
    version: 1,
  }
  const panels = { ...old.panel.layout.panels }
  panels['price-2'] = {
    id: 'price-2',
    contentComponent: 'chart',
    tabComponent: 'help',
    title: 'Chart',
  }
  const root = old.panel.layout.grid.root
  old.panel = {
    ...old.panel,
    layout: {
      ...old.panel.layout,
      panels,
      grid: {
        ...old.panel.layout.grid,
        root: {
          ...root,
          data: [
            root.data[0],
            {
              type: 'leaf',
              data: { views: ['price-2'], activeView: 'price-2', id: '9' },
              size: 400,
            },
            ...root.data.slice(1),
          ],
        },
      },
    },
  }
  const frozen = JSON.stringify(old)
  const now = migrate(old)
  assert.equal(JSON.stringify(old), frozen, 'migrate does not touch what it reads')
  assert.equal(now.version, 2)
  assert.deepEqual(now.panel.section.order, ['price', 'price-2'])
  assert.equal(now.panel.section.layout, '2-columns')
  assert.equal('price-2' in now.panel.layout.panels, false)
  // Uno de la 2, tal cual.
  assert.equal(migrate(now), now)
  // Migrado y vuelto a guardar sin cambios, no enciende el "•"; tampoco con otro activo.
  const saved = workspaceOf({ ...now.panel, run: RUN }, prefsOf(STUDIES), false)
  assert.ok(sameWorkspace(saved, old))
  const clicked = { ...saved.panel.section, active: 'price-2' }
  assert.ok(sameWorkspace({ ...saved, panel: { ...saved.panel, section: clicked } }, old))
  // Otra disposición o un separador movido de verdad, sí.
  const moved = { ...saved.panel.section, sizes: [[0.3, 0.7]] }
  assert.ok(!sameWorkspace({ ...saved, panel: { ...saved.panel, section: moved } }, old))
  // Al cargarlo, lo que se abre es lo migrado.
  assert.deepEqual(panelFor(old, RUN).section, now.panel.section)
})
