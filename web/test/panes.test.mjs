// El reparto del alto de un gráfico entre el panel principal y las franjas de debajo
// (src/charts/panes.ts): cada franja con la suya y, si no caben, todas más bajas, pero ninguna en 0;
// apretado (Hd-28a), primero ellas hasta 40 y luego las velas hasta 108.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  CANDLES_PANE,
  fitPaneHeights,
  MIN_LOWER_PANE,
  MIN_MAIN_PANE,
  SQUEEZED_CANDLES_PANE,
  SQUEEZED_LOWER_PANE,
} from '../src/charts/panes.ts'

const sum = (heights) => heights.reduce((a, b) => a + b, 0)

test('each strip gets its own height and the price pane the rest', () => {
  assert.deepEqual(fitPaneHeights(612, [90, 90]), [432, 90, 90])
  assert.deepEqual(fitPaneHeights(612, [209]), [403, 209])
  assert.deepEqual(fitPaneHeights(612, [612 - MIN_MAIN_PANE - 90, 90]), [MIN_MAIN_PANE, 462, 90])
})

test('strips that do not fit shrink, the taller more, and none is left at 0', () => {
  const huge = fitPaneHeights(612, [100000, 90])
  assert.equal(sum(huge), 612)
  assert.ok(huge[0] >= MIN_MAIN_PANE && huge[0] < MIN_MAIN_PANE + 2, JSON.stringify(huge))
  assert.ok(huge[1] > 500, JSON.stringify(huge))
  assert.equal(huge[2], MIN_LOWER_PANE)
  // Guardadas en una pantalla alta y abiertas en una baja: todo cabe y la alta sigue más alta.
  const low = fitPaneHeights(300, [400, 200])
  assert.equal(sum(low), 300)
  assert.ok(low[0] >= MIN_MAIN_PANE && low[1] > low[2] && low[2] > MIN_LOWER_PANE, String(low))
})

test('in a chart too small for everything, every pane keeps its minimum', () => {
  const tiny = fitPaneHeights(100, [90, 90])
  assert.equal(tiny[0], MIN_MAIN_PANE)
  assert.deepEqual(tiny.slice(1), [MIN_LOWER_PANE, MIN_LOWER_PANE])
})

test('Hd-28a: squeezed, the strips give way first, together and in proportion, down to 40; then the candles, down to 108', () => {
  const squeezed = (total, lower) => fitPaneHeights(total, lower, true)
  // Con las velas en su mínimo de siempre (Hd-20), nada cede.
  assert.deepEqual(squeezed(CANDLES_PANE + 180, [90, 90]), [CANDLES_PANE, 90, 90])
  // 40 px menos: Volume y %B ceden 20 cada uno; las velas, en su mínimo.
  assert.deepEqual(squeezed(CANDLES_PANE + 140, [90, 90]), [CANDLES_PANE, 70, 70])
  // En proporción a lo que tienen por encima de 40: 130 y 70 ceden 3 a 1 (30 y 10).
  assert.deepEqual(squeezed(CANDLES_PANE + 160, [130, 70]), [CANDLES_PANE, 100, 60])
  // Las dos en 40: luego ceden las velas, hasta 108.
  assert.deepEqual(squeezed(CANDLES_PANE + 80, [90, 90]), [CANDLES_PANE, 40, 40])
  assert.deepEqual(squeezed(150 + 80, [90, 90]), [150, 40, 40])
  assert.deepEqual(squeezed(SQUEEZED_CANDLES_PANE + 80, [90, 90]), [
    SQUEEZED_CANDLES_PANE,
    SQUEEZED_LOWER_PANE,
    SQUEEZED_LOWER_PANE,
  ])
  // Una más baja que 40 (arrastrada a 30) no crece: cede solo la otra.
  assert.deepEqual(squeezed(CANDLES_PANE + 100, [30, 90]), [CANDLES_PANE, 30, 70])
  // Sin apretar, lo de siempre: las franjas enteras y las velas con lo que quede.
  assert.deepEqual(fitPaneHeights(CANDLES_PANE + 140, [90, 90]), [CANDLES_PANE - 40, 90, 90])
})
