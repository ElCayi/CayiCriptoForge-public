// Qué fila de la leyenda señala el ratón (src/legendhover.ts, Ley-b) y cómo queda, también con un
// dibujo debajo: lo puro, sin el navegador.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const { lightOf, lineAt, staysOn } = await import('../src/legendhover.ts')

/** Las filas de una leyenda: la de la vela, dos indicadores (el primero, más ancho) y una nota, una
 *  debajo de otra. */
const lines = [
  { left: 10, top: 6, right: 400, bottom: 20 },
  { left: 10, top: 20, right: 600, bottom: 38 },
  { left: 10, top: 38, right: 200, bottom: 56 },
  { left: 10, top: 56, right: 300, bottom: 70 },
]

test('the pointer is over one line, bounds included', () => {
  assert.equal(lineAt(lines, 200, 12), 0)
  assert.equal(lineAt(lines, 550, 30), 1)
  assert.equal(lineAt(lines, 10, 6), 0)
  assert.equal(lineAt(lines, 300, 70), 3)
  // Del borde de una a la siguiente no hay hueco.
  assert.equal(lineAt(lines, 100, 38), 1)
})

test('beside a line narrower than the others, or outside, it is over none', () => {
  assert.equal(lineAt(lines, 300, 47), -1)
  assert.equal(lineAt(lines, 500, 12), -1)
  assert.equal(lineAt(lines, 9, 30), -1)
  assert.equal(lineAt(lines, 100, 71), -1)
  assert.equal(lineAt([], 100, 50), -1)
})

test('an empty line, such as a note with nothing to say, never counts', () => {
  assert.equal(lineAt([{ left: 10, top: 120, right: 300, bottom: 120 }], 100, 120), -1)
  assert.equal(lineAt([{ left: 10, top: 6, right: 10, bottom: 20 }], 10, 10), -1)
})

test('while drawing nothing lights; over a drawing the line keeps it in view', () => {
  const at = { drawing: false, overDrawing: false, spot: 'text', was: false }
  assert.equal(lightOf(at), 'lit')
  assert.equal(lightOf({ ...at, spot: 'controls' }), 'lit')
  assert.equal(lightOf({ ...at, overDrawing: true }), 'see-through')
  for (const spot of ['text', 'gap', 'controls'])
    for (const overDrawing of [true, false])
      for (const was of [true, false])
        assert.equal(lightOf({ ...at, drawing: true, spot, overDrawing, was }), 'off')
})

test('a drawing under the place of the controls wins, unless the line was already lit', () => {
  const at = { drawing: false, overDrawing: true, spot: 'controls' }
  assert.equal(lightOf({ ...at, was: false }), 'off')
  assert.equal(lightOf({ ...at, was: true }), 'see-through')
})

test('the gap before the controls is of the chart: it lights nothing, it only keeps what was lit', () => {
  const at = { drawing: false, overDrawing: false, spot: 'gap' }
  assert.equal(lightOf({ ...at, was: false }), 'off')
  assert.equal(lightOf({ ...at, was: true }), 'lit')
  // Y un dibujo que pase por él se coge.
  assert.equal(lightOf({ ...at, overDrawing: true, was: true }), 'see-through')
})

test('going from the text to the controls keeps the line, also drifting towards a neighbour', () => {
  // La tercera fila, corta, con sus controles en la columna.
  const row = { left: 10, top: 38, right: 660, bottom: 56 }
  const text = { left: 10, top: 38, right: 200, bottom: 56 }
  const controls = { left: 604, top: 38, right: 660, bottom: 56 }
  /** Con el puntero en `to`, tras salir de su texto por `exit`. */
  const stays = (exit, to) =>
    staysOn(row, text, controls, exit && { x: exit[0], y: exit[1] }, { x: to[0], y: to[1] })
  // A su altura, vaya hacia donde vaya.
  assert.equal(stays([199, 47], [300, 40]), true)
  assert.equal(stays(null, [300, 47]), true)
  // Desviándose: hasta una fila de más, y yendo a la derecha más que de lado desde que salió.
  assert.equal(stays([199, 54], [300, 60]), true)
  assert.equal(stays([199, 40], [300, 22]), true)
  assert.equal(stays([199, 40], [300, 21]), false)
  assert.equal(stays([199, 54], [204, 60]), false)
  assert.equal(stays(null, [300, 60]), false)
  // Despacio: de píxel en píxel, también el que cruza el borde de lado.
  let [x, y] = [199, 47]
  while (x < 603) {
    if (x % 3 === 0 && y < 70) {
      y++
      assert.equal(stays([199, 47], [x, y]), true, `at ${x}, ${y}`)
    }
    x++
    if (x > text.right) assert.equal(stays([199, 47], [x, y]), true, `at ${x}, ${y}`)
  }
  // En los textos y en los controles, la fila que haya debajo.
  assert.equal(stays([190, 47], [195, 47]), false)
  assert.equal(stays([590, 57], [604, 60]), false)
})
