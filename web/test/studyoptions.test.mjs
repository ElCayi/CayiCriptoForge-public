// Lo guardado de los indicadores (src/studyoptions.ts): el %B, que antes usaba los parámetros de la
// Bollinger, se queda una sola vez con los guardados de ella; lo oculto (👁) y lo quitado (✕),
// volver a lo de fábrica y deshacer (Cancel de la ventanita de ajustes, con snapshot de prefs.ts).
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

/** Un localStorage falso sobre un Map. */
const fakeStorage = (entries) => {
  const stored = new Map(entries)
  return {
    stored,
    getItem: (key) => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, String(value)),
    removeItem: (key) => stored.delete(key),
  }
}

// Lo que tendría guardado quien cambió la Bollinger antes de que el %B tuviera los suyos, y algún
// oculto. Va antes de importar studyoptions.ts, que lo lee al cargarse, y se queda para lo que
// guarda.
const storage = fakeStorage([
  ['cayiforge:studies:bollinger:length:v1', '34'],
  ['cayiforge:studies:bollinger:mult:v1', '2.5'],
  ['cayiforge:studies:ema:hidden:v1', '"yes"'],
  ['cayiforge:studies:percentB:hidden:v1', 'true'],
  ['cayiforge:studies:volume:v1', 'false'],
  ['cayiforge:studies:volume:hidden:v1', 'true'],
  // La lima de antes de Col-2, elegida a mano para la EMA 5 del volumen.
  ['cayiforge:studies:volume:ema1:color:v1', '"lime"'],
  // El violeta y el fucsia de antes del 2026-12-29, con otro tono: se guardan por su nombre.
  ['cayiforge:studies:bollinger:color:v1', '"violet"'],
  ['cayiforge:studies:percentB:color:v1', '"fuchsia"'],
])
globalThis.localStorage = /** @type {Storage} */ (storage)
const { adoptBollingerParams, liveStudies, resetStudy, setHidden, setShown, STUDY_CONTROLS } =
  await import('../src/studyoptions.ts')
const { effectiveWithPrefix, savedWithPrefix, snapshot } = await import('../src/prefs.ts')
const THEME = await import('../src/theme.ts')

test('the %B takes the stored Bollinger parameters when it first gets its own', () => {
  assert.deepEqual([liveStudies().percentB.length, liveStudies().percentB.mult], [34, 2.5])
  assert.equal(storage.stored.get('cayiforge:studies:percentB:length:v1'), '34')
  assert.equal(storage.stored.get('cayiforge:studies:percentB:adopted:v1'), 'true')
})

test('only once: back to its factory values, the %B does not copy them again', () => {
  storage.removeItem('cayiforge:studies:percentB:length:v1')
  storage.removeItem('cayiforge:studies:percentB:mult:v1')
  adoptBollingerParams(storage)
  assert.equal(storage.getItem('cayiforge:studies:percentB:length:v1'), null)
  assert.equal(storage.getItem('cayiforge:studies:percentB:mult:v1'), null)
})

test('nothing stored: the %B starts from its factory values, and its own are not overwritten', () => {
  const fresh = fakeStorage([])
  adoptBollingerParams(fresh)
  assert.deepEqual([...fresh.stored.keys()], ['cayiforge:studies:percentB:adopted:v1'])
  const own = fakeStorage([
    ['cayiforge:studies:bollinger:mult:v1', '2.5'],
    ['cayiforge:studies:percentB:mult:v1', '3'],
  ])
  adoptBollingerParams(own)
  assert.equal(own.getItem('cayiforge:studies:percentB:mult:v1'), '3')
})

test('a colour stored by its name opens in its tone of now, with nothing changed', () => {
  const { COLORS } = THEME
  assert.deepEqual(
    [liveStudies().bollinger.color, liveStudies().percentB.color],
    [COLORS.violet, COLORS.fuchsia],
  )
  // Lo que se compara con el espacio guardado (la • de "con cambios"): los nombres, los mismos.
  const stored = {
    'cayiforge:studies:bollinger:color:v1': 'violet',
    'cayiforge:studies:percentB:color:v1': 'fuchsia',
  }
  const now = savedWithPrefix('cayiforge:studies:')
  const kept = effectiveWithPrefix('cayiforge:studies:', stored)
  for (const [key, name] of Object.entries(stored))
    assert.deepEqual([now[key], kept[key]], [name, name])
})

test('hidden: a stored yes or no; anything else is shown, and what is removed is not hidden', () => {
  // ema:hidden guarda "yes", que no vale; volume está oculto pero quitado.
  assert.deepEqual(liveStudies().hidden, ['percentB'])
  setHidden('ema', true)
  assert.deepEqual(liveStudies().hidden, ['ema', 'percentB'])
  assert.equal(storage.getItem('cayiforge:studies:ema:hidden:v1'), 'true')
  setShown('volume', true)
  assert.deepEqual(liveStudies().hidden, ['ema', 'percentB', 'volume'])
  setHidden('ema', false)
  setShown('volume', false)
})

test('Col-2: the stored colour of a volume EMA wins; only the factory one is now yellow', () => {
  setShown('volume', true)
  const { COLORS } = THEME
  assert.deepEqual(
    liveStudies().volume.emas.map((e) => e.color),
    [COLORS.lime, COLORS.pink],
  )
  const ema1 = STUDY_CONTROLS.volume.colors[0].value
  ema1.reset()
  assert.deepEqual(
    liveStudies().volume.emas.map((e) => e.color),
    [COLORS.yellow, COLORS.pink],
  )
  ema1.set('lime')
  setShown('volume', false)
})

test('each switch of the TPO reaches the studies on its own, and so do its tail rows', () => {
  setShown('tpo', true)
  const { toggles, fields } = STUDY_CONTROLS.tpo
  const SWITCHES = [
    ['Initial balance', 'ib'],
    ['Single prints', 'singles'],
    ['Tails', 'tails'],
  ]
  for (const [label, on] of SWITCHES) {
    const value = toggles.find((t) => t.label === label).value
    value.set(true)
    const { tpo } = liveStudies()
    assert.deepEqual(
      SWITCHES.map(([, k]) => tpo[k]),
      SWITCHES.map(([, k]) => k === on),
      label,
    )
    value.reset()
  }
  const rows = fields.find((f) => f.label === 'Tail rows (min)').value
  rows.set(7)
  assert.equal(liveStudies().tpo.tailRows, 7)
  rows.reset()
  setShown('tpo', false)
})

test('resetStudy: its parameters and colours back to factory, the stored ones deleted', () => {
  const { fields, colors } = STUDY_CONTROLS.percentB
  fields[0].value.set(14)
  colors[0].value.set('green')
  resetStudy('percentB')
  assert.deepEqual([liveStudies().percentB.length, liveStudies().percentB.mult], [20, 2])
  assert.equal(storage.getItem('cayiforge:studies:percentB:length:v1'), null)
  assert.equal(storage.getItem('cayiforge:studies:percentB:color:v1'), null)
})

test('undo (Cancel): a factory value never stored stays unstored, a stored one comes back', () => {
  const fast = STUDY_CONTROLS.ema.fields[0].value
  const key = 'cayiforge:studies:ema:fast:v1'
  assert.equal(storage.getItem(key), null)
  const undoFactory = snapshot(fast)
  fast.set(30)
  assert.equal(undoFactory(), true)
  assert.deepEqual([fast.get(), fast.isSaved(), storage.getItem(key)], [20, false, null])
  // Guardado aunque sea el de fábrica: vuelve guardado, también tras Defaults.
  fast.set(20)
  const undoStored = snapshot(fast)
  fast.reset()
  assert.equal(undoStored(), true)
  assert.deepEqual([fast.get(), fast.isSaved(), storage.getItem(key)], [20, true, '20'])
  fast.set(34)
  const undoOther = snapshot(fast)
  fast.set(40)
  assert.equal(undoOther(), true)
  assert.equal(storage.getItem(key), '34')
  fast.reset()
})

test('undo says whether it changed anything: closing settings untouched recomputes nothing', () => {
  const fast = STUDY_CONTROLS.ema.fields[0].value
  assert.equal(snapshot(fast)(), false)
  fast.set(34)
  assert.equal(snapshot(fast)(), false)
  // Tocado y vuelto a lo de antes a mano: nada que deshacer.
  const undoBack = snapshot(fast)
  fast.set(40)
  fast.set(34)
  assert.equal(undoBack(), false)
  assert.equal(storage.getItem('cayiforge:studies:ema:fast:v1'), '34')
  fast.reset()
})
