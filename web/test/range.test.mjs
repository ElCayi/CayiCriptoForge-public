// El zoom a un tramo con Ctrl+arrastrar (src/charts/range.ts): de los píxeles arrastrados al tramo
// de velas, recortado al área de las velas, y de ahí a la vista, con el mínimo de la rueda.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { pixelSpan, spanView, ZOOM_STEP, zoomSteps } from '../src/charts/range.ts'

// Un área de velas de 1000 px, con la vela 0 centrada en el píxel 5 y cada vela de 10 px: la vela
// k va de 10k a 10k + 10.
const WIDTH = 1000
const X0 = 5
const SPACING = 10

test('the pixels dragged over are a span of candle positions, edge to edge', () => {
  assert.deepEqual(pixelSpan(100, 300, WIDTH, X0, SPACING), { from: 9.5, to: 29.5 })
})

test('dragging right to left gives the same span', () => {
  assert.deepEqual(pixelSpan(300, 100, WIDTH, X0, SPACING), pixelSpan(100, 300, WIDTH, X0, SPACING))
})

test('beyond the candle area (the price axis, outside the chart) it stops at its edge', () => {
  assert.deepEqual(pixelSpan(-50, 1200, WIDTH, X0, SPACING), { from: -0.5, to: 99.5 })
  assert.deepEqual(pixelSpan(900, 5000, WIDTH, X0, SPACING), { from: 89.5, to: 99.5 })
})

test('the view shows the span side to side: candle centres, half a candle inside', () => {
  // Las velas 10 a 29: de la 9,5 a la 29,5 de borde a borde.
  assert.deepEqual(spanView({ from: 9.5, to: 29.5 }), { from: 10, to: 29 })
})

test('a span under the wheel minimum widens to it around its centre', () => {
  const minimum = zoomSteps({ from: 0, to: 100 }, -1000)
  const view = spanView({ from: 40, to: 42 })
  assert.equal(view.to - view.from, minimum.to - minimum.from)
  assert.deepEqual(view, { from: 38.5, to: 43.5 })
  // Justo en el mínimo, tal cual.
  assert.deepEqual(spanView({ from: 40, to: 46 }), { from: 40.5, to: 45.5 })
})

test('a wheel notch zooms 10%, as TradingView does, and the same notches back undo it', () => {
  // El smoke lee la constante; aquí, el valor (Cayi, 2026-12-29: con un 15 % era "más brusco/rápido").
  assert.equal(ZOOM_STEP, 1.1)
  const view = { from: 100, to: 220 }
  const out = zoomSteps(view, 1)
  assert.ok(Math.abs(out.to - out.from - 132) < 1e-9 && out.to === view.to)
  const back = zoomSteps(zoomSteps(view, 5), -5)
  assert.ok(Math.abs(back.from - view.from) < 1e-9 && back.to === view.to)
})
