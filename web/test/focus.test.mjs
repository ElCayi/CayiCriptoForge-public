// Cómo llegó el foco (src/focus.ts), con una ventana y un documento falsos: el teclado, un clic, un
// clic seguido de una tecla (lo que encendía el anillo de Chrome) y el foco que devuelve el código.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const window = new EventTarget()
const body = {}
const root = { dataset: {} }
Object.assign(globalThis, {
  window,
  document: { documentElement: root, body, activeElement: body },
})
const { reachedByKeyboard, trackFocus } = await import('../src/focus.ts')
trackFocus()

const send = (type, props) => window.dispatchEvent(Object.assign(new Event(type), props))
const key = (name) => send('keydown', { key: name })
/** Lo que hace el navegador: el foco, y su suceso si cambia. */
const focus = (element) => {
  if (document.activeElement === element) return
  document.activeElement = element
  const e = new Event('focusin')
  Object.defineProperty(e, 'target', { value: element })
  window.dispatchEvent(e)
}
const press = (element) => {
  const e = new Event('pointerdown')
  Object.defineProperty(e, 'target', { value: { closest: () => element } })
  window.dispatchEvent(e)
}
const click = (element) => {
  press(element)
  focus(element)
}
const tab = (element) => {
  key('Tab')
  focus(element)
}

test('after a click, a key does not turn the focus into the keyboard one', () => {
  const button = {}
  click(button)
  assert.deepEqual([reachedByKeyboard(button), root.dataset.focus], [false, 'pointer'])
  key('Alt')
  key('0')
  assert.deepEqual([reachedByKeyboard(button), root.dataset.focus], [false, 'pointer'])
})

test('Tab and the arrows are the keyboard, and a click on what they reached takes it back', () => {
  const [a, b] = [{}, {}]
  tab(a)
  assert.deepEqual([reachedByKeyboard(a), root.dataset.focus], [true, undefined])
  key('ArrowRight')
  focus(b)
  assert.equal(reachedByKeyboard(b), true)
  click(b)
  assert.deepEqual([reachedByKeyboard(b), root.dataset.focus], [false, 'pointer'])
  assert.equal(reachedByKeyboard(a), true)
})

test('given back by code after a key, it keeps how it was reached; a new one is left to the browser', () => {
  const [clicked, tabbed, menu] = [{}, {}, {}]
  for (const [element, reach, mark] of [
    [clicked, click, 'pointer'],
    [tabbed, tab, undefined],
  ]) {
    reach(element)
    key('Enter')
    focus(menu)
    // El menú, del teclado si lo era lo que lo abrió.
    assert.deepEqual([reachedByKeyboard(menu), root.dataset.focus], [element === tabbed, undefined])
    key('Escape')
    focus(element)
    assert.deepEqual([reachedByKeyboard(element), root.dataset.focus], [element === tabbed, mark])
  }
})

test('put by code after a key pressed on something reached with the keyboard, it is the keyboard too', () => {
  // Cerrar un gráfico con Intro en su ✕ pasa el foco a su marco, que antes se pulsó con el ratón.
  const [frame, close] = [{}, {}]
  click(frame)
  tab(close)
  key('Enter')
  focus(frame)
  assert.deepEqual([reachedByKeyboard(frame), root.dataset.focus], [true, undefined])
  const last = {}
  click(last)
  focus(body)
  key('End')
  focus(last)
  assert.equal(reachedByKeyboard(last), true)
})

test('back from another window, the repeated focus is not of the last key', () => {
  const tabOfChart = {}
  click(tabOfChart)
  key('ArrowLeft')
  window.dispatchEvent(new Event('blur'))
  document.activeElement = body
  focus(tabOfChart)
  assert.deepEqual([reachedByKeyboard(tabOfChart), root.dataset.focus], [false, 'pointer'])
})

test('a button that refuses the focus of its click gets it later, by code, without the ring', () => {
  const [button, menu] = [{}, {}]
  press(button)
  focus(menu)
  key('Escape')
  focus(button)
  assert.deepEqual([reachedByKeyboard(button), root.dataset.focus], [false, 'pointer'])
})
