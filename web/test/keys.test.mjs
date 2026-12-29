// El esquema de atajos (src/keys.ts) y el menú del leader (src/leader.ts), sin la página: nombres
// y teclas sin choques, la tecla por nombre, las sueltas solo con el ratón sobre un gráfico y fuera
// de los campos (R4), y Esc que retrocede un paso (R5).
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import './src-imports.mjs'

const {
  bindingLabel,
  COVERS,
  copiesDrawings,
  FREE_LOOSE_KEYS,
  isLoose,
  k,
  KEY_LIST,
  keyLabel,
  keyText,
  LEADER,
  leaderPath,
  looseLabels,
  SHORTCUTS,
  shortcutFor,
} = await import('../src/keys.ts')
const { leaderItems, leaderStep } = await import('../src/leader.ts')
const { PANEL_IDS } = await import('../src/saved.ts')

const STYLE = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
const NAMES = Object.keys(SHORTCUTS)
/** Un menú de prueba con una variante (R3): el del leader ya no tiene ninguna. */
const VARIANT_MENU = [
  {
    key: 'g',
    label: 'test',
    items: [
      {
        key: 'u',
        label: 'undo',
        name: 'edit.undo',
        variant: { key: 'U', label: 'redo', name: 'edit.redo' },
      },
    ],
  },
]
const reserved = (name) => 'reserved' in SHORTCUTS[name]

/** Una pulsación: `code` y `key`, con los modificadores que se den. */
const press = (code, key, mods = {}) => ({
  code,
  key,
  altKey: false,
  shiftKey: false,
  ctrlKey: false,
  metaKey: false,
  ...mods,
})
const AWAY = {
  inField: false,
  ownKeys: false,
  focus: 'none',
  overChart: false,
  selected: false,
  moves: { time: false, price: false },
}
const OVER = { ...AWAY, overChart: true }
const FIELD = { ...OVER, inField: true, focus: 'text' }
/** Los contextos con un dibujo seleccionado: el ratón sobre un gráfico y fuera de todos. */
const PICKED = [
  { ...OVER, selected: true, moves: { time: true, price: true } },
  { ...AWAY, selected: true, moves: { time: true, price: true } },
]
const nameOf = (e, where) => shortcutFor(e, where)?.name ?? null

test('no two shortcuts share a key or a character, but the ones of a selected drawing', () => {
  // Los de un dibujo seleccionado (R0) repiten las flechas del gráfico: mandan solo con él.
  const seen = new Map()
  for (const name of NAMES) {
    for (const b of [
      ...SHORTCUTS[name].keys,
      ...(SHORTCUTS[name].chars ?? []).map((c) => `char ${c}`),
    ].map((key) => (SHORTCUTS[name].selection ? `selection ${key}` : key))) {
      assert.equal(seen.get(b), undefined, `${b}: ${seen.get(b)} and ${name}`)
      seen.set(b, name)
    }
  }
})

test('every shortcut has a key to show, by its name', () => {
  for (const name of NAMES) assert.notEqual(keyLabel(name), '', name)
  assert.equal(keyLabel('view.log'), 'Alt+L')
  assert.equal(keyLabel('panel.maximize'), 'Alt+0')
  assert.equal(keyLabel('chart.smallerTf'), 'Alt+,')
  // Sin tecla propia (At-3 = a), su camino en el leader.
  assert.equal(keyLabel('app.shortcuts'), 'Space ?')
  assert.equal(leaderPath('view.log'), 'v l')
  // Deshacer y rehacer, solo con Ctrl+Z y Ctrl+Shift+Z, no en el menú (D1-a = b).
  assert.equal(leaderPath('edit.undo'), null)
  assert.equal(leaderPath('edit.redo'), null)
  assert.equal(keyLabel('edit.redo'), 'Ctrl+Shift+Z')
  // La variante (R3), con un menú de prueba: su camino es su mayúscula.
  assert.equal(leaderPath('edit.redo', VARIANT_MENU), 'g U')
  // Los textos piden la tecla con un hueco que se llena al pintarlos.
  assert.equal(keyText(`LOG (${k('view.log')})`), 'LOG (Alt+L)')
  assert.equal(keyText(`${k('app.shortcuts')}: all controls`), 'Space ?: all controls')
  assert.equal(keyText('{key:nope.nothing}'), '{key:nope.nothing}')
})

test('keys are written as they are pressed', () => {
  assert.equal(bindingLabel('Alt+KeyR'), 'Alt+R')
  assert.equal(bindingLabel('Alt+Digit5'), 'Alt+5')
  assert.equal(bindingLabel('Alt+Period'), 'Alt+.')
  assert.equal(bindingLabel('Shift+ArrowLeft'), 'Shift+←')
  assert.equal(bindingLabel('Escape'), 'Esc')
  assert.equal(bindingLabel('KeyE'), 'e')
  assert.equal(bindingLabel('Ctrl+Shift+KeyZ'), 'Ctrl+Shift+Z')
  assert.equal(bindingLabel('Alt+-'), 'Alt+−')
  assert.equal(bindingLabel('+'), '+')
})

test('loose keys are only the ones Vimium leaves free (R4)', () => {
  for (const name of NAMES)
    for (const b of [...SHORTCUTS[name].keys, ...(SHORTCUTS[name].chars ?? [])])
      if (isLoose(b)) assert.ok(FREE_LOOSE_KEYS.includes(b), `${name}: ${b} is loose and taken`)
  // Las que no escriben no son sueltas; las Alt y Ctrl, tampoco.
  assert.ok(!isLoose('ArrowLeft') && !isLoose('Shift+ArrowLeft') && !isLoose('Escape'))
  assert.ok(!isLoose('Alt+KeyE') && !isLoose('Ctrl+KeyZ') && !isLoose('Alt++'))
  assert.ok(isLoose('KeyE') && isLoose('Space') && isLoose('+'))
  // El pie de la lista las saca de aquí (P4 de revisor-22).
  assert.deepEqual([...looseLabels()].sort(), ['+', 'Space', 'e', '−'].sort())
})

test('loose keys count only with the mouse over a chart and never in a field', () => {
  const loose = [
    [press('Space', ' '), 'leader'],
    [press('KeyE', 'e'), 'draw.ruler'],
    [press('BracketRight', '+'), 'profile.merge'], // el + del teclado español
    [press('Equal', '+', { shiftKey: true }), 'profile.merge'], // el de EE. UU.
    [press('NumpadAdd', '+'), 'profile.merge'],
    [press('Minus', '-'), 'profile.split'],
    [press('ArrowLeft', 'ArrowLeft'), 'view.panLeft'],
  ]
  for (const [e, name] of loose) {
    assert.equal(nameOf(e, OVER), name, `${e.code} over a chart`)
    assert.equal(nameOf(e, AWAY), null, `${e.code} away from the charts`)
    assert.equal(nameOf(e, FIELD), null, `${e.code} in a field`)
  }
  // Con Alt, en cualquier sitio, también con el foco en un campo (salvo `data-own-keys`).
  const altPlus = press('BracketRight', '+', { altKey: true })
  assert.equal(nameOf(altPlus, AWAY), 'profile.merge')
  assert.equal(nameOf(altPlus, FIELD), 'profile.merge')
  assert.equal(nameOf(altPlus, { ...FIELD, ownKeys: true }), null)
  // Una mayúscula no es la suelta: Shift+E no es la regla.
  assert.equal(nameOf(press('KeyE', 'E', { shiftKey: true }), OVER), null)
  // Esc, en cualquier sitio y también en un campo.
  assert.equal(nameOf(press('Escape', 'Escape'), { ...FIELD, overChart: false }), 'app.close')
})

test('Alt+Shift+C copies the active panel anywhere; Alt+C is still the candle', () => {
  const panel = press('KeyC', 'C', { altKey: true, shiftKey: true })
  assert.equal(nameOf(panel, AWAY), 'view.copyPanel')
  assert.equal(nameOf(panel, OVER), 'view.copyPanel')
  assert.equal(nameOf(press('KeyC', 'c', { altKey: true }), OVER), 'view.copyCandle')
  assert.equal(keyLabel('view.copyPanel'), 'Alt+Shift+C')
  // Vimium 2.4.2 solo usa, con Alt, f, p y m (R4): ni la C ni su mayúscula.
  assert.ok(!['KeyF', 'KeyP', 'KeyM'].some((c) => SHORTCUTS['view.copyPanel'].keys[0].endsWith(c)))
})

test('Alt+H no longer opens the list: it is the horizontal line', () => {
  assert.equal(nameOf(press('KeyH', 'h', { altKey: true }), AWAY), 'draw.horizontal')
  assert.ok(!reserved('draw.horizontal'))
  // La regla, con Alt+E y la e suelta (At-2 = a), y las Alt+ de uso diario (§5).
  assert.ok(!reserved('draw.ruler'))
  for (const [code, name] of [
    ['KeyT', 'draw.trend'],
    ['KeyJ', 'draw.horizontalRay'],
    ['KeyB', 'draw.fib'],
    ['KeyQ', 'draw.long'],
    ['KeyS', 'draw.short'],
    ['KeyE', 'draw.ruler'],
  ])
    assert.equal(nameOf(press(code, code.slice(3).toLowerCase(), { altKey: true }), AWAY), name)
  assert.equal(nameOf(press('KeyE', 'e'), OVER), 'draw.ruler')
  assert.equal(nameOf(press('KeyE', 'e'), AWAY), null)
  assert.deepEqual(SHORTCUTS['app.shortcuts'].keys, [])
  assert.equal(nameOf(press('KeyE', 'e', { altKey: true }), AWAY), 'draw.ruler')
})

test('with Ctrl only undo and redo of the drawings, and never in a field (Dh-1)', () => {
  const undo = press('KeyZ', 'z', { ctrlKey: true })
  const redo = press('KeyZ', 'Z', { ctrlKey: true, shiftKey: true })
  assert.equal(nameOf(undo, AWAY), 'edit.undo')
  assert.equal(nameOf(redo, AWAY), 'edit.redo')
  assert.equal(nameOf(undo, FIELD), null)
  assert.equal(nameOf(redo, FIELD), null)
  assert.ok(!reserved('edit.undo') && !reserved('edit.redo'))
  // Las demás con Ctrl son del navegador, también las que con Alt son nuestras; con Meta, nada.
  assert.equal(nameOf(press('KeyL', 'l', { ctrlKey: true }), OVER), null)
  assert.equal(nameOf(press('KeyL', 'l', { ctrlKey: true, altKey: true }), OVER), null)
  assert.equal(nameOf(press('KeyL', 'l', { metaKey: true, altKey: true }), OVER), null)
  // Ctrl++ y Ctrl+− son el zoom del navegador: nunca juntan ni parten perfiles (P3 de revisor-22).
  for (const e of [
    press('BracketRight', '+', { ctrlKey: true }),
    press('Equal', '+', { ctrlKey: true, shiftKey: true }),
    press('NumpadAdd', '+', { ctrlKey: true }),
    press('Minus', '-', { ctrlKey: true }),
    press('NumpadSubtract', '-', { ctrlKey: true }),
    press('BracketRight', '+', { ctrlKey: true, altKey: true }),
  ])
    assert.equal(nameOf(e, OVER), null, `Ctrl with ${e.code}`)
  // Sin Alt+U (Dh-1).
  assert.equal(nameOf(press('KeyU', 'u', { altKey: true }), OVER), null)
})

test('Esc goes back one step in the leader, then closes it (R5)', () => {
  assert.deepEqual(leaderStep([], 'v'), { path: ['v'] })
  assert.deepEqual(leaderStep(['v'], 'Escape'), { path: [] })
  assert.deepEqual(leaderStep([], 'Escape'), { path: null })
  // Una de atajo lo hace y cierra.
  assert.deepEqual(leaderStep(['v'], 'l'), { path: null, run: 'view.log' })
  assert.deepEqual(leaderStep([], '?'), { path: null, run: 'app.shortcuts' })
  assert.deepEqual(leaderStep([], '+'), { path: null, run: 'profile.merge' })
  // u y U ya no están (D1-a = b): no hacen nada.
  assert.deepEqual(leaderStep([], 'u'), { path: [] })
  assert.deepEqual(leaderStep([], 'U'), { path: [] })
  // La mayúscula, su variante (R3), con un menú de prueba (los dibujos lo usarán).
  assert.deepEqual(leaderStep([], 'g', VARIANT_MENU), { path: ['g'] })
  assert.deepEqual(leaderStep(['g'], 'u', VARIANT_MENU), { path: null, run: 'edit.undo' })
  assert.deepEqual(leaderStep(['g'], 'U', VARIANT_MENU), { path: null, run: 'edit.redo' })
  assert.deepEqual(leaderStep(['g'], 'Escape', VARIANT_MENU), { path: [] })
  // Una que no está no hace nada: el menú sigue donde estaba.
  assert.deepEqual(leaderStep(['w'], 'z'), { path: ['w'] })
  assert.deepEqual(leaderStep([], 'l'), { path: [] })
})

test('the leader menu has no repeated key and only names that exist', () => {
  const walk = (items, at) => {
    const keys = items.flatMap((i) => [i.key, ...(i.variant ? [i.variant.key] : [])])
    assert.equal(new Set(keys).size, keys.length, `repeated key in "${at}"`)
    for (const i of items) {
      for (const name of [i.name, i.variant?.name].filter(Boolean)) assert.ok(name in SHORTCUTS)
      if (i.items) walk(i.items, `${at} ${i.key}`)
    }
  }
  walk(LEADER, '')
  walk(VARIANT_MENU, 'test')
  assert.equal(leaderItems(['v']).length > 0, true)
})

test('Space d has the 17 drawing tools with the letters of the bar design, uppercase stays armed', () => {
  // barra-diseno.md §5: t r h j v p · f x · l s o d · b a · i n q (la e, la regla, va aparte).
  const all = leaderItems(['d'])
  const draw = all.filter((i) => i.variant?.label === 'stays armed')
  assert.deepEqual(draw.map((i) => i.key).join(''), 'trhjvpfxlsodbainq')
  // Las utilidades (§5): e la regla, m/M el imán, k seguir dibujando, z bloquear, y ocultar y w
  // borrar todos.
  assert.deepEqual(
    all
      .filter((i) => !draw.includes(i))
      .map((i) => i.key + (i.variant?.key ?? ''))
      .join(' '),
    'e mM k z y w',
  )
  for (const item of draw) {
    assert.equal(item.variant?.key, item.key.toUpperCase(), item.label)
    assert.equal(item.variant?.name, `${item.name}Keep`, item.label)
  }
  assert.deepEqual(leaderStep(['d'], 't'), { path: null, run: 'draw.trend' })
  assert.deepEqual(leaderStep(['d'], 'T'), { path: null, run: 'draw.trendKeep' })
  assert.deepEqual(leaderStep(['d'], 'n'), { path: null, run: 'draw.note' })
})

const ctrl = (code, more = {}) => press(code, code.at(-1).toLowerCase(), { ctrlKey: true, ...more })
const shift = (code) => press(code, code, { shiftKey: true })
/** Las teclas de un dibujo seleccionado que atiende el teclado, con su atajo. */
const SELECTION_KEYS = [
  [press('Delete', 'Delete'), 'draw.delete'],
  [press('Backspace', 'Backspace'), 'draw.delete'],
  [ctrl('KeyD'), 'draw.duplicate'],
  [press('Enter', 'Enter'), 'draw.settings'],
  [press('NumpadEnter', 'Enter'), 'draw.settings'],
  [press('ArrowLeft', 'ArrowLeft'), 'draw.left'],
  [press('ArrowRight', 'ArrowRight'), 'draw.right'],
  [press('ArrowUp', 'ArrowUp'), 'draw.up'],
  [press('ArrowDown', 'ArrowDown'), 'draw.down'],
  [shift('ArrowLeft'), 'draw.left10'],
  [shift('ArrowRight'), 'draw.right10'],
  [shift('ArrowUp'), 'draw.up10'],
  [shift('ArrowDown'), 'draw.down10'],
]
const isArrow = (e) => e.code.startsWith('Arrow')

test('with a drawing selected its keys are its own, wherever the mouse is (R0)', () => {
  for (const [e, name] of SELECTION_KEYS)
    for (const where of PICKED) assert.equal(nameOf(e, where), name, `${e.code} ${where.overChart}`)
  // Escribiendo en un campo, ninguna.
  for (const [e] of SELECTION_KEYS)
    assert.equal(
      nameOf(e, { ...PICKED[0], inField: true, focus: 'text' }),
      null,
      `${e.code} in a field`,
    )
  // Lo demás sigue igual: las sueltas, solo con el ratón sobre un gráfico; Inicio y Fin, del gráfico.
  for (const where of PICKED) {
    assert.equal(nameOf(press('KeyE', 'e'), where), where.overChart ? 'draw.ruler' : null)
    assert.equal(nameOf(press('Home', 'Home'), where), where.overChart ? 'view.start' : null)
    assert.equal(nameOf(press('Escape', 'Escape'), where), 'app.close')
  }
})

test('an arrow the selection cannot follow is the chart’s: out of view, or a horizontal line sideways', () => {
  for (const [moves, side, up] of [
    [{ time: false, price: false }, 'view.panLeft', 'view.zoomIn'],
    [{ time: false, price: true }, 'view.panLeft', 'draw.up'],
    [{ time: true, price: false }, 'draw.left', 'view.zoomIn'],
  ]) {
    const where = { ...PICKED[0], moves }
    assert.equal(nameOf(press('ArrowLeft', 'ArrowLeft'), where), side)
    assert.equal(nameOf(press('ArrowUp', 'ArrowUp'), where), up)
    // Con el ratón fuera del gráfico, como sin selección.
    if (!moves.time)
      assert.equal(nameOf(press('ArrowLeft', 'ArrowLeft'), { ...PICKED[1], moves }), null)
    // En una lista o una tabla, de ella: el gráfico no se mueve a media lista porque el dibujo se
    // haya quedado fuera de la vista.
    assert.equal(nameOf(press('ArrowLeft', 'ArrowLeft'), { ...where, focus: 'list' }), null)
    // Supr sigue siendo suya: dice que no lo borra.
    assert.equal(nameOf(press('Delete', 'Delete'), where), 'draw.delete')
  }
})

test('everything that opens over the page takes the keyboard (COVERS), or is known not to', () => {
  // Las piezas de encima: lo que en style.css va de z-index 50 para arriba.
  const over = [...STYLE.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter(([, , body]) => Number(/z-index:\s*(\d+)/.exec(body)?.[1]) >= 50)
    .map(([, selector]) => selector.trim())
  /** Las que se reconocen por su papel: dónde se lo ponen. */
  const byRole = {
    '.study-popup': ['popover.ts', 'dialog'],
    '.leader': ['leader.ts', 'dialog'],
    '.draw-menu': ['drawing/bar.ts', 'menu'],
    '.draw-confirm': ['main.ts', 'alertdialog'],
  }
  /** Las que no se quedan el teclado: la ayuda, la etiqueta del leader, que va con su tira, y la
   *  cabecera con un panel maximizado: mide 0 y no se ve; de ella solo asoma un aviso de la barra, que
   *  no se pulsa ni tapa más que la ayuda (su menú ⚙ sí se lo queda, y va en COVERS por su clase). */
  const plain = ['.help-tip', '.leader-mode.floating', '.maximized .top']
  const listed = COVERS.split(', ')
  assert.ok(over.length >= 8, over.join(' '))
  for (const selector of over) {
    if (plain.includes(selector) || listed.includes(selector)) continue
    const [file, role] = byRole[selector] ?? []
    assert.ok(file, `${selector} opens over the page: is it in COVERS?`)
    const source = readFileSync(new URL(`../src/${file}`, import.meta.url), 'utf8')
    assert.ok(source.includes(`setAttribute('role', '${role}')`), `${selector} without its role`)
    assert.ok(listed.includes(`[role="${role}"]`), role)
  }
})

test('the numeric keypad: Delete, Enter and the arrows without Num Lock; with it, it types', () => {
  const [where] = PICKED
  assert.equal(nameOf(press('NumpadDecimal', 'Delete'), where), 'draw.delete')
  assert.equal(nameOf(press('NumpadEnter', 'Enter'), where), 'draw.settings')
  assert.equal(nameOf(press('Numpad4', 'ArrowLeft'), where), 'draw.left')
  assert.equal(nameOf(press('Numpad4', 'ArrowLeft'), OVER), 'view.panLeft')
  for (const key of ['.', ',']) assert.equal(nameOf(press('NumpadDecimal', key), where), null)
  assert.equal(nameOf(press('Numpad4', '4'), where), null)
  assert.equal(nameOf(press('NumpadDecimal', 'Delete'), OVER), null)
})

test('the focus goes first: Enter presses a button, and a list keeps Enter and the arrows', () => {
  for (const where of PICKED)
    for (const [e, name] of SELECTION_KEYS) {
      const enter = e.key === 'Enter'
      assert.equal(
        nameOf(e, { ...where, focus: 'button' }),
        enter ? null : name,
        `${e.code} button`,
      )
      // Un <select> es también un campo; una tabla, no. Supr y Ctrl+D no los usa ninguno.
      for (const inField of [true, false])
        assert.equal(
          nameOf(e, { ...where, focus: 'list', inField }),
          enter || isArrow(e) ? null : name,
          `${e.code} list`,
        )
    }
})

test('without a selection everything is as before: the keys are of the chart or the browser', () => {
  for (const [e] of SELECTION_KEYS) assert.equal(nameOf(e, AWAY), null, e.code)
  for (const code of ['Delete', 'Backspace', 'Enter', 'NumpadEnter'])
    assert.equal(nameOf(press(code, code.replace('Numpad', '')), OVER), null, code)
  assert.equal(nameOf(ctrl('KeyD'), OVER), null)
  assert.equal(nameOf(press('ArrowLeft', 'ArrowLeft'), OVER), 'view.panLeft')
  assert.equal(nameOf(shift('ArrowRight'), OVER), 'view.stepRight')
  assert.equal(nameOf(press('ArrowUp', 'ArrowUp'), OVER), 'view.zoomIn')
  assert.equal(nameOf(shift('ArrowUp'), OVER), null)
})

test('copy, cut and paste are never a key: the clipboard events do them', () => {
  for (const code of ['KeyC', 'KeyX', 'KeyV'])
    for (const where of [OVER, AWAY, ...PICKED]) assert.equal(nameOf(ctrl(code), where), null, code)
  assert.equal(copiesDrawings({ focus: 'none', selected: true }, ''), true)
  assert.equal(copiesDrawings({ focus: 'button', selected: true }, ''), true)
  assert.equal(copiesDrawings({ focus: 'list', selected: true }, ''), true)
  // Un texto marcado en la página, un campo de texto o nada seleccionado: del navegador.
  assert.equal(copiesDrawings({ focus: 'none', selected: true }, 'grid'), false)
  assert.equal(copiesDrawings({ focus: 'text', selected: true }, ''), false)
  assert.equal(copiesDrawings({ focus: 'none', selected: false }, ''), false)
})

test('undo and redo also with the focus on a button or a list, and Ctrl+Y redoes', () => {
  for (const selected of [true, false])
    for (const [focus, inField] of [
      ['none', false],
      ['button', false],
      ['button', true], // una casilla
      ['list', true], // el grosor de la barrita
    ]) {
      const where = { ...AWAY, focus, inField, selected }
      assert.equal(nameOf(ctrl('KeyZ'), where), 'edit.undo', focus)
      assert.equal(nameOf(ctrl('KeyZ', { shiftKey: true }), where), 'edit.redo', focus)
      assert.equal(nameOf(ctrl('KeyY'), where), 'edit.redo', focus)
    }
  assert.equal(nameOf(ctrl('KeyY'), { ...FIELD, selected: true }), null)
})

test('the list shows every shortcut that does something, once; the reserved ones apart', () => {
  const listed = KEY_LIST.flatMap((row) => row.names)
  assert.equal(new Set(listed).size, listed.length)
  assert.deepEqual([...listed].sort(), NAMES.filter((n) => !reserved(n)).sort())
  for (const row of KEY_LIST)
    assert.ok(row.names.length === 1 || row.description, `${row.names}: a pair needs its text`)
})

test('every fixed panel has its shortcut, panel.<id>', () => {
  for (const id of PANEL_IDS) assert.ok(`panel.${id}` in SHORTCUTS, id)
})
