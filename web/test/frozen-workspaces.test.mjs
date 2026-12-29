// La red de lo guardado: espacios de trabajo de verdad, armados con el panel de
// su día (Save as) y congelados en fixtures/, que el de hoy tiene que seguir cargando enteros, y
// sin "•" nada más cargarlos. Lo guardado solo cambia añadiendo campos, como `folded`. Si esto falla, no se arregla tocando el
// archivo congelado: se deshace el cambio o se escribe un migrate() que convierta lo viejo
// (docs/panel.md, "Espacios de trabajo").
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import { test } from 'node:test'
import './src-imports.mjs'

const { ADOPTED_KEY, applyStudies, isWorkspace, panelFor, runFor, sameWorkspace, workspaceOf } =
  await import('../src/workspaces.ts')
const { understood } = await import('../src/prefs.ts')
const { CHART_COMPONENT, legendChoice, PANEL_IDS, TABS_BEHIND, withNewPanels, withOwnTfs } =
  await import('../src/saved.ts')
// Crean las prefs `studies:*`: un módulo nuevo que cree alguna tiene que venir aquí también.
await import('../src/studyoptions.ts')

const FIXTURES = new URL('./fixtures/', import.meta.url)
const frozen = readdirSync(FIXTURES)
  .filter((name) => /^workspace-.*\.json$/.test(name))
  .map((name) => ({ name, ws: JSON.parse(readFileSync(new URL(name, FIXTURES), 'utf8')) }))

/** Un localStorage falso sobre un Map, con lo que usa applyStudies. */
const fakeStorage = () => {
  const stored = new Map()
  return {
    stored,
    get length() {
      return stored.size
    },
    key: (i) => [...stored.keys()][i] ?? null,
    setItem: (key, value) => stored.set(key, String(value)),
    removeItem: (key) => stored.delete(key),
  }
}

test('there are frozen workspaces to check, from before the run, with it and with the volume', () => {
  const names = frozen.map(({ name }) => name)
  assert.ok(names.includes('workspace-v1.json'))
  assert.ok(names.includes('workspace-v1-run.json'))
  assert.ok(names.includes('workspace-v2-volume.json'))
  assert.ok(names.includes('workspace-section.json'))
  assert.ok(names.includes('workspace-legend.json'))
})

// El de la ronda 9 (MC-0, la sección Chart), guardado con Save as: versión 2, tres gráficos con uno
// grande a la izquierda, el 2 activo, en 1d y con la franja Equity. Si alguien lo recorta, esto lo
// dice.
test('workspace-section.json carries the section of round 9, at version 2', () => {
  const { ws } = frozen.find(({ name }) => name === 'workspace-section.json')
  assert.equal(ws.version, 2)
  const { section, charts, layout } = panelFor(ws, 'any-run')
  assert.equal(section.layout, '3-left')
  assert.deepEqual(section.order, ['price', 'price-2', 'price-3'])
  assert.equal(section.active, 'price-2')
  assert.deepEqual([charts['price-2'].tf, charts['price-2'].equity], ['1d', true])
  assert.ok(!Object.keys(layout.panels).some((id) => id.startsWith('price-')))
})

// El de la ronda 2c (el volumen en su franja, Alt-a), guardado con Save as: trae lo que esa ronda
// añadió, para que los tests de arriba lo vigilen. Si alguien lo recorta, esto lo dice.
test('workspace-v2-volume.json carries the strip heights and the volume prefs of round 2c', () => {
  const { ws } = frozen.find(({ name }) => name === 'workspace-v2-volume.json')
  assert.deepEqual(panelFor(ws, 'any-run').charts.price.heights, { volume: 180, percentB: 60 })
  const pref = (name) => ws.studies[`cayiforge:studies:volume:${name}:v1`]
  assert.deepEqual(
    ['ema1:length', 'ema2:length', 'ema2', 'ema1:color', 'up:color', 'down:color'].map(pref),
    [7, 20, false, 'cyan', 'sky', 'violet'],
  )
})

// El de la leyenda que se recoge, guardado con Save as: dos gráficos, el 1 abierta a
// mano y el 2 recogida a mano, que lleva además el `folded` con que un panel de antes la abriría plegada.
// Si alguien lo recorta, esto lo dice.
test('workspace-legend.json carries what she chose for the legend of each chart', () => {
  const { ws } = frozen.find(({ name }) => name === 'workspace-legend.json')
  const { charts } = panelFor(ws, 'any-run')
  assert.deepEqual([charts.price.legend, charts.price.folded], ['open', undefined])
  assert.deepEqual([charts['price-2'].legend, charts['price-2'].folded], ['collapsed', true])
  assert.deepEqual([charts.price, charts['price-2']].map(legendChoice), ['open', 'collapsed'])
})

/** La sección con que se abre cada congelado: su disposición, su activo y sus partes (sin ellas,
 *  las que guardó). Los de la versión 1, con su Chart 2 al lado y el 2 activo, en dos columnas. */
const SECTIONS = {
  'workspace-v1.json': ['2-columns', 'price-2', [[0.5, 0.5]]],
  'workspace-v1-run.json': ['2-columns', 'price-2', [[0.5, 0.5]]],
  'workspace-v2-volume.json': ['1', 'price', []],
  'workspace-section.json': ['3-left', 'price-2'],
  'workspace-legend.json': ['2-columns', 'price', [[0.5, 0.5]]],
}

for (const { name, ws } of frozen) {
  test(`${name} is still a workspace this panel loads`, () => {
    assert.equal(isWorkspace(ws), true)
  })

  test(`${name}: it opens its run if it is here, and the one being viewed if not`, () => {
    assert.equal(runFor(ws, [], 'current'), 'current')
    if (ws.run !== undefined) assert.equal(runFor(ws, ['current', ws.run], 'current'), ws.run)
  })

  test(`${name}: its layout and charts are still understood`, () => {
    assert.notEqual(panelFor(ws, 'any-run'), null)
  })

  test(`${name}: every study pref is still known and its value still accepted`, () => {
    const storage = fakeStorage()
    applyStudies(ws, storage)
    for (const [key, value] of Object.entries(ws.studies)) {
      // Lo que applyStudies no escribe (una clave con caracteres raros) se perdería al cargar.
      assert.equal(storage.stored.get(key), JSON.stringify(value), `${key} is not written`)
      if (key === ADOPTED_KEY) continue // una marca, no una pref
      assert.deepEqual(understood(key, value), value, `${key} = ${JSON.stringify(value)} is lost`)
    }
  })

  test(`${name}: its layout opens: its panels are the ones this panel registers`, () => {
    // Lo que mira workspace.restore antes de abrirla: si no, abre la de fábrica. Desde MC-0, los
    // gráficos de antes, que eran paneles (CHART_COMPONENT), van a la sección (withSection).
    const { layout, section } = panelFor(ws, 'any-run')
    for (const [id, { contentComponent }] of Object.entries(layout.panels)) {
      assert.notEqual(contentComponent, CHART_COMPONENT, `the chart ${id} is still a panel`)
      assert.ok(PANEL_IDS.includes(contentComponent), `${contentComponent} is no longer a panel`)
      assert.equal(id, contentComponent)
    }
    const before = Object.entries(ws.panel.layout.panels)
      .filter(([, p]) => p.contentComponent === CHART_COMPONENT)
      .map(([id]) => id)
    // Uno de la 2 trae su sección; uno de la 1, la que sale de sus paneles.
    assert.deepEqual(section.order, ws.panel.section?.order ?? ['price', ...before.sort()])
    // Y cuál, escrita a mano (M3 de revisor-28): si la conversión cambia, esto lo dice. Un congelado
    // nuevo trae aquí la suya. Las partes del de la sección, las que guardó.
    assert.ok(name in SECTIONS, `${name}: write here the section it opens with`)
    const [layoutId, active, sizes] = SECTIONS[name]
    assert.deepEqual(
      [section.layout, section.active, section.sizes],
      [layoutId, active, sizes ?? ws.panel.section.sizes],
    )
    for (const id of section.order)
      assert.ok(id in ws.panel.charts, `the chart ${id} has no saved state`)
  })

  test(`${name}: once loaded, it is itself again, without "•"`, () => {
    // Lo que se vería tras cargarlo: su disposición en su run, y cada indicador como lo leería su
    // pref al recargar (lo que ninguna lee no se usa ni se guardaría).
    const storage = fakeStorage()
    applyStudies(ws, storage)
    const prefs = {}
    for (const [key, raw] of storage.stored) {
      const value = understood(key, JSON.parse(raw))
      if (value !== undefined) prefs[key] = value
    }
    const view = panelFor(ws, ws.run ?? 'any-run')
    const rebuilt = workspaceOf(view, prefs, ws.helpOnHover)
    assert.ok(
      sameWorkspace(rebuilt, ws),
      'saved again, it would not be the same: does workspaceOf add a field the old ones lack?',
    )
    // Como lo vería el panel: con los paneles que no conocía, ya abiertos, y con `known`.
    const opened = { ...view, layout: withNewPanels(view), known: [...PANEL_IDS] }
    assert.ok(
      sameWorkspace(workspaceOf(opened, prefs, ws.helpOnHover), ws),
      'opened with its new panels, it has a "•" before anything changes',
    )
  })

  test(`${name}: once loaded with every chart in its own timeframe (Hd-19), still no "•"`, () => {
    // Lo que guardaría el panel nada más abrirlo: cada gráfico con su marco (un 'bar', el de la
    // barra de entonces), y eso mismo en los params de su pestaña, también la del principal; su
    // marco, en `tf`, y los títulos que ponga el panel, también los de antes de Hd-27 ("Price 4h").
    const view = panelFor(ws, ws.run ?? 'any-run')
    const charts = withOwnTfs(view)
    const panels = Object.fromEntries(
      Object.entries(view.layout.panels).map(([id, p]) => [
        id,
        {
          ...p,
          title: `${p.title} (renamed)`,
          ...(charts[id] && { params: { tf: charts[id].tf } }),
        },
      ]),
    )
    const opened = { ...view, tf: charts.price.tf, charts, layout: { ...view.layout, panels } }
    const prefs = Object.fromEntries(
      Object.entries(ws.studies).map(([key, value]) => [key, understood(key, value)]),
    )
    assert.ok(sameWorkspace(workspaceOf(opened, prefs, ws.helpOnHover), ws))
  })

  test(`${name}: once loaded, every panel without a button has its tab, behind its own`, () => {
    const view = panelFor(ws, 'any-run')
    const { panels } = withNewPanels(view)
    for (const [id, { of }] of Object.entries(TABS_BEHIND))
      if (of in view.layout.panels) assert.ok(id in panels, `${id} has no tab`)
  })
}
