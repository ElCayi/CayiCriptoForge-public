// Las cuentas de la barra de dibujo en una ventana baja (drawing/barscroll.ts): mide lo que se ve de
// la sección, dice si queda algo por ver y sus listas caen enteras dentro de la ventana.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { px } from './css.mjs'
import './src-imports.mjs'

const { BAR_FOOT, barRoom, FADE, moreToSee, popupTop, RING, scrollToSee, wheelPixels } =
  await import('../src/drawing/barscroll.ts')

test('la barra mide lo que se ve de la sección', () => {
  // Con la página arriba, la sección empieza bajo la cabecera (164 px, medido).
  assert.equal(barRoom(164, 600, 600), 436)
  // La sección, más alta que la ventana: hasta el borde de la ventana.
  assert.equal(barRoom(164, 900, 600), 436)
  // Con la página bajada, pegada arriba: la ventana entera o hasta donde acaba la sección.
  assert.equal(barRoom(-50, 900, 600), 600)
  assert.equal(barRoom(-200, 250, 600), 250)
})

test('por poco que se vea de la sección, queda el pie con «', () => {
  assert.equal(barRoom(-500, 10, 600), BAR_FOOT)
  assert.equal(barRoom(590, 1100, 600), BAR_FOOT)
  // El pie es el botón de 34 px y su margen de abajo, los de style.css.
  assert.equal(px('.draw-tool', 'height') + px('.draw-fold', 'margin-bottom'), BAR_FOOT)
})

test('se dice que hay más por el lado por el que lo hay', () => {
  assert.deepEqual(moreToSee(0, 394, 495), { above: false, below: true })
  assert.deepEqual(moreToSee(50, 394, 495), { above: true, below: true })
  assert.deepEqual(moreToSee(101, 394, 495), { above: true, below: false })
  assert.deepEqual(moreToSee(0, 495, 495), { above: false, below: false })
  // Con el zoom del navegador, el final se queda a una fracción de píxel.
  assert.deepEqual(moreToSee(100.6, 394, 495), { above: true, below: false })
})

test('el botón con el foco sale del difuminado moviendo lo justo', () => {
  // Ya se ve entero, fuera de los difuminados: no se mueve.
  assert.equal(scrollToSee(200, 238, 100, 394), 100)
  // Bajo el de abajo y bajo el de arriba.
  assert.equal(scrollToSee(335, 373, 0, 394), 373 + RING + FADE - 394)
  assert.equal(scrollToSee(84, 122, 101, 394), 84 - RING - FADE)
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  for (const side of ['above', 'below'])
    assert.match(css, new RegExp(`\\.more-${side} \\{\\n  --${side}: ${FADE}px;`))
})

test('una lista empieza en su botón o, si se sale, más arriba', () => {
  assert.equal(popupTop(200, 160, 600), 200)
  assert.equal(popupTop(500, 160, 600), 434)
  // Más alta que la ventana: desde arriba.
  assert.equal(popupTop(500, 700, 600), 6)
})

test('la rueda en líneas o en páginas, a píxeles', () => {
  assert.equal(wheelPixels(-100, 0, 400), -100)
  assert.equal(Math.round(wheelPixels(3, 1, 400)), 40)
  assert.equal(wheelPixels(1, 2, 400), 400)
})
