// El recorte de las velas (src/charts/lwc/candlebox.ts): el ancho de las velas y cómo las junta
// de lejos (y cuándo), copiados de Lightweight Charts 5.2.1, los rectángulos del recorte, de cerca y de lejos
// (juntos por columna), que solo mire las velas a la vista, y las filas de la línea del último
// precio y su franja.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import {
  bodyWidth,
  conflatedGroup,
  conflatedGroups,
  conflationFactor,
  conflationSmoothing,
  conflationTracker,
  HALO_PX,
  haloPaint,
  haloRects,
  haloSpan,
  priceLineHalo,
  priceLineRows,
  wickWidth,
} from '../src/charts/lwc/candlebox.ts'

/** El código de Lightweight Charts que se pinta, el que instaló pnpm. */
const LIBRARY = readFileSync(
  new URL(
    '../node_modules/lightweight-charts/dist/lightweight-charts.development.mjs',
    import.meta.url,
  ),
  'utf8',
)

/** `optimalCandlestickWidth` de la librería, sacada de su código y ejecutable. */
function libraryOptimalWidth() {
  const source = /function optimalCandlestickWidth\([^)]*\) \{[\s\S]*?\n\}/.exec(LIBRARY)?.[0]
  assert.ok(source, 'optimalCandlestickWidth is no longer in lightweight-charts: see docs/panel.md')
  return new Function(`${source}; return optimalCandlestickWidth`)()
}

/** Números al azar entre 0 y 1, siempre los mismos para la misma `seed`. */
function seeded(seed) {
  return () => {
    seed = (seed * 16807) % 2147483647
    return seed / 2147483647
  }
}

const SPACINGS = [0.5, 1, 2, 2.5, 3, 3.9, 4, 5, 6, 7, 8, 9, 10, 15, 21.39, 40, 100]
const RATIOS = [1, 1.25, 1.5, 2, 3]

test('the body width is the one Lightweight Charts paints (its own function, and the parity)', () => {
  const optimal = libraryOptimalWidth()
  // La paridad con la mecha de PaneRendererCandlesticks._drawImpl, que bodyWidth copia.
  assert.ok(
    LIBRARY.includes('if ((wickWidth % 2) !== (this._private__barWidth % 2)) {'),
    'the parity of the candle body changed in lightweight-charts: see docs/panel.md',
  )
  for (const ratio of RATIOS)
    for (const spacing of SPACINGS) {
      let width = optimal(spacing, ratio)
      if (width >= 2 && Math.floor(ratio) % 2 !== width % 2) width--
      assert.equal(bodyWidth(spacing, ratio), width, `${spacing} px at ${ratio}x`)
    }
  // A mano, los de pantalla normal: 3 px de 2,5 a 4; luego, impar y cerca del 80 %.
  assert.deepEqual(
    [2, 3, 4, 5, 8, 10, 21.39].map((s) => bodyWidth(s, 1)),
    [1, 3, 3, 3, 5, 7, 17],
  )
  assert.equal(bodyWidth(21.39, 2), 34)
})

test('the wick is one CSS pixel wide, rounded down, as Lightweight Charts paints it', () => {
  assert.ok(
    LIBRARY.includes(
      'wickWidth = Math.max(Math.floor(horizontalPixelRatio), Math.min(wickWidth, this._private__barWidth));',
    ),
    'the wick width changed in lightweight-charts: see docs/panel.md',
  )
  assert.deepEqual(RATIOS.map(wickWidth), [1, 1, 1, 2, 3])
})

test('the halo is the body and the wick, one CSS pixel wider on each side', () => {
  // Una vela bajista en x = 100,4 px CSS: abre en 50, máximo en 40, mínimo en 90 y cierra en 70.
  const candle = { x: 100.4, open: 50, high: 40, low: 90, close: 70 }
  const [bx, by, bw, bh, wx, wy, ww, wh] = haloRects(candle, 21.39, 1, 1)
  // Cuerpo de 17 px desde 100 - 8 = 92, filas 50 a 70: el recorte, de 91 a 109 y de 49 a 71.
  assert.deepEqual([bx, by, bw, bh], [91, 49, 19, 23])
  // Mecha de 1 px en 100, filas 40 a 90: de 99 a 101 y de 39 a 91.
  assert.deepEqual([wx, wy, ww, wh], [99, 39, 3, 53])
  // Con 2 píxeles por px CSS, 2 de recorte por cada lado: el mismo px CSS.
  const [bx2, by2, bw2, bh2, wx2, , ww2] = haloRects(candle, 21.39, 2, 2)
  assert.deepEqual([bx2, by2, bw2, bh2], [201 - 17 - 2, 98, 34 + 4, 41 + 4])
  assert.deepEqual([wx2, ww2], [201 - 1 - 2, 2 + 4])
  // Con 1,5 (la escala de muchos portátiles): 1,5 px del lienzo se redondean a 2 por cada lado, sin
  // medios píxeles. El cuerpo, de 25 px desde round(150,6) - 12 = 139 y filas 75 a 105; la mecha,
  // de 1 px en 151 y filas 60 a 135.
  const [bx3, by3, bw3, bh3, wx3, wy3, ww3, wh3] = haloRects(candle, 21.39, 1.5, 1.5)
  assert.deepEqual([bx3, by3, bw3, bh3], [139 - 2, 75 - 2, 25 + 4, 31 + 4])
  assert.deepEqual([wx3, wy3, ww3, wh3], [151 - 2, 60 - 2, 1 + 4, 76 + 4])
  // Entre dos filas, a la más cercana, como la librería: 20,4 → 20, 25,2 → 25, 10,6 → 11 y
  // 30,4 → 30.
  const between = { x: 10.3, open: 20.4, high: 10.6, low: 30.4, close: 25.2 }
  const [, by4, , bh4, , wy4, , wh4] = haloRects(between, 21.39, 1, 1)
  assert.deepEqual([by4, bh4, wy4, wh4], [20 - 1, 6 + 2, 11 - 1, 20 + 2])
  assert.equal(HALO_PX, 1)
})

test('the halo takes the columns and rows that Lightweight Charts paints', () => {
  // haloRects copia de _drawBorder (las velas grises, con borde), _drawCandles (las de color, sin
  // él) y _drawWicks dónde empieza cada cosa: el cuerpo, centrado con floor(ancho / 2) y de la fila
  // de arriba a la de abajo, las dos incluidas; la mecha, igual de
  // centrada y del máximo al mínimo, en dos trozos alrededor del cuerpo. Si la librería cambia una
  // de estas líneas, el recorte puede quedar desplazado de la vela (docs/panel.md, al subirla).
  const copied = [
    'let left = Math.round(bar._internal_x * horizontalPixelRatio) - Math.floor(this._private__barWidth * 0.5);',
    'const top = Math.round(Math.min(bar._internal_openY, bar._internal_closeY) * verticalPixelRatio);',
    'const bottom = Math.round(Math.max(bar._internal_openY, bar._internal_closeY) * verticalPixelRatio);',
    'fillRectInnerBorder(ctx, left, top, right - left + 1, bottom - top + 1, borderWidth);',
    'let top = Math.round(Math.min(bar._internal_openY, bar._internal_closeY) * verticalPixelRatio);',
    'let bottom = Math.round(Math.max(bar._internal_openY, bar._internal_closeY) * verticalPixelRatio);',
    'ctx.fillRect(left, top, right - left + 1, bottom - top + 1);',
    'const wickOffset = Math.floor(wickWidth * 0.5);',
    'const scaledX = Math.round(horizontalPixelRatio * bar._internal_x);',
    'let left = scaledX - wickOffset;',
    'const high = Math.round(bar._internal_highY * verticalPixelRatio);',
    'const low = Math.round(bar._internal_lowY * verticalPixelRatio);',
    'ctx.fillRect(left, high, width, top - high);',
    'ctx.fillRect(left, bottom + 1, width, low - bottom);',
  ]
  const missing = copied.filter((line) => !LIBRARY.includes(line))
  assert.deepEqual(
    missing,
    [],
    'the candle geometry changed in lightweight-charts: see docs/panel.md',
  )
})

test('it looks only at the candles in view, and one more on each side', () => {
  assert.deepEqual(haloSpan({ from: 185, to: 240 }), [184, 241])
  assert.deepEqual(haloSpan({ from: 185.3, to: 240.7 }), [184, 242])
  // Cuántas, solo por el ancho de la vista: 56 velas a la vista de un run de 43.200.
  const [first, last] = haloSpan({ from: 40000, to: 40055 })
  assert.equal(last - first + 1, 58)
})

/** Una constante de la librería, sacada de su código. */
function libraryConst(name) {
  const source = new RegExp(`const ${name} = [^;]+;`).exec(LIBRARY)?.[0]
  assert.ok(source, `${name} is no longer in lightweight-charts: see docs/panel.md`)
  return source
}

/** `DataConflater` de la librería, la que junta las velas de lejos, sacada de su código. */
function libraryConflater() {
  const source = /\nclass DataConflater \{[\s\S]*?\n\}\n/.exec(LIBRARY)?.[0]
  assert.ok(source, 'DataConflater is no longer in lightweight-charts: see docs/panel.md')
  const consts = ['CONFLATION_LEVELS', 'MAX_CONFLATION_LEVEL', 'DPR_CONFLATION_THRESHOLD']
  return new Function(
    `${consts.map(libraryConst).join('\n')}${source}; return new DataConflater()`,
  )()
}

test('from afar, the candles are joined as Lightweight Charts joins them (enableConflation)', () => {
  const conflater = libraryConflater()
  // Cuántas: la librería, con el dpr y el suavizado; la escala de tiempo hace la misma cuenta.
  assert.ok(
    LIBRARY.includes('const adjustedThreshold = (1.0 / devicePixelRatio) * smoothingFactor;'),
    'the conflation threshold of the time scale changed in lightweight-charts: see docs/panel.md',
  )
  for (const dpr of RATIOS)
    for (const smoothing of [1, 2])
      for (const spacing of [0.001, 0.01, 0.028, 0.1, 0.3, 0.42, 0.5, 0.6, 0.66, 0.8, 1, 1.5, 4])
        assert.equal(
          conflationFactor(spacing, dpr, smoothing),
          conflater._internal_calculateConflationLevelWithSmoothing(spacing, dpr, smoothing),
          `${spacing} px at ${dpr}x, smoothing ${smoothing}`,
        )
  // A mano: a 1x, por encima de 1 px, ninguna; 0,028 px (un mes de 1m), de 32 en 32; el tope, 512.
  assert.deepEqual(
    [1, 0.99, 0.5, 0.42, 0.028, 0.0001].map((s) => conflationFactor(s, 1)),
    [1, 1, 2, 2, 32, 512],
  )
  assert.equal(conflationFactor(0.6, 2), 1)
  // Cuáles: las de la librería, con todas sus cuentas de las que sobran al final.
  for (let count = 1; count <= 70; count++)
    for (const factor of [2, 4, 8, 16, 32, 64]) {
      const rows = Array.from({ length: count }, (_, i) => ({
        _internal_index: 100 + i,
        _internal_time: 1000 + i,
        _internal_value: [i, i + 0.5 + (i % 3), i - 0.5 - (i % 5), i + 0.25],
      }))
      const library = conflater._internal_conflateByFactor(rows, factor)
      const ours = Array.from({ length: conflatedGroups(factor, count) }, (_, k) => {
        const [start, end] = conflatedGroup(k, factor, count)
        const values = rows.slice(start, end).map((r) => r._internal_value)
        return [
          100 + start,
          values[0][0],
          Math.max(...values.map((v) => v[1])),
          Math.min(...values.map((v) => v[2])),
          values.at(-1)[3],
        ]
      })
      assert.deepEqual(
        ours,
        library.map((r) => [r._internal_index, ...r._internal_value]),
        `${count} candles, by ${factor}`,
      )
    }
  // A mano: 7 de 4 en 4 son una sola, con las tres que sobran.
  assert.equal(conflatedGroups(4, 7), 1)
  assert.deepEqual(conflatedGroup(0, 4, 7), [0, 7])
  assert.deepEqual(conflatedGroup(2, 4, 13), [8, 13])
})

/** El método `name` de la clase `owner` de la librería, sacado de su código, como función que lee
 *  `window` de `scope` (un objeto que la prueba cambia). */
function libraryMethod(owner, name, scope) {
  const start = LIBRARY.indexOf(`\nclass ${owner} `)
  assert.ok(start >= 0, `${owner} is no longer in lightweight-charts: see docs/panel.md`)
  const method = new RegExp(`\\n    ${name}\\(([^)]*)\\) \\{([\\s\\S]*?)\\n    \\}\\n`).exec(
    LIBRARY.slice(start),
  )
  assert.ok(method, `${owner}.${name} is no longer in lightweight-charts: see docs/panel.md`)
  return new Function('window', `return function (${method[1]}) {${method[2]}}`)(scope)
}

/** La escala de tiempo, la serie y la vista de las velas de la librería, solo con lo que decide de
 *  cuántas en cuántas junta las velas al pintar: sus métodos, sacados de su código. `drawn()` es el
 *  factor con que las juntó la vista la última vez que lo hizo (`_fillRawPoints`). */
function libraryConflation({ enabled, barSpacing, dpr, scaleSmoothing, seriesSmoothing }) {
  const scope = { devicePixelRatio: dpr }
  const scaleOptions = { enableConflation: enabled, conflationThresholdFactor: scaleSmoothing }
  const timeScale = {
    _private__options: scaleOptions,
    _private__barSpacing: barSpacing,
    _private__conflationFactor: 1,
    _private__correctBarSpacing() {},
    _private__resetTimeMarksCache() {},
    _internal_options: () => scaleOptions,
    _internal_barSpacing() {
      return this._private__barSpacing
    },
    _internal_conflationFactor() {
      return this._private__conflationFactor
    },
    _private__updateConflationFactor: libraryMethod(
      'TimeScale',
      '_private__updateConflationFactor',
      scope,
    ),
    _private__setBarSpacing: libraryMethod('TimeScale', '_private__setBarSpacing', scope),
  }
  timeScale._private__updateConflationFactor()
  const model = { _internal_timeScale: () => timeScale }
  const series = {
    _private__options: { conflationThresholdFactor: seriesSmoothing },
    _private__dataConflater: libraryConflater(),
    _internal_model: () => model,
    _private__getConflationParams: libraryMethod('Series', '_private__getConflationParams', scope),
    _private__calculateConflationFactor: libraryMethod(
      'Series',
      '_private__calculateConflationFactor',
      scope,
    ),
  }
  let drawn = Number.NaN
  const view = {
    _internal__model: model,
    _private__lastConflationKey: -1,
    _internal__dataInvalidated: true,
    _internal__optionsInvalidated: false,
    _internal__invalidated: false,
    _internal__fillRawPoints() {
      drawn = timeScale._internal_options().enableConflation
        ? series._private__calculateConflationFactor()
        : 1
    },
    _internal__makeValid: libraryMethod('SeriesPaneViewBase', '_internal__makeValid', scope),
  }
  return {
    scope,
    timeScale,
    series,
    setData: () => {
      view._internal__dataInvalidated = true
    },
    drawn: () => {
      view._internal__makeValid()
      return drawn
    },
  }
}

test('the halo recomputes its conflation factor when Lightweight Charts does, not on each paint', () => {
  // Que la librería siga recalculándolo solo ahí (con un setData, la serie invalida su vista).
  for (const [code, what] of [
    ['_internal_setData(data, updateInfo) {', 'setData'],
    ['        this._internal_invalidatePaneViewData();\n', 'setData invalidating the view'],
    [
      'if (options.enableConflation !== undefined || options.conflationThresholdFactor !== undefined) {',
      'applyOptions of the time scale',
    ],
  ])
    assert.ok(LIBRARY.includes(code), `${what} changed in lightweight-charts: see docs/panel.md`)
  // Al azar: el zoom (el espacio entre velas), la densidad (zoom del navegador u otra pantalla),
  // otras velas, el suavizado de la serie y la fusión encendida o apagada (applyOptions de la
  // escala), como lo haría la librería y como lo hace el recorte.
  const random = seeded(7)
  const pick = (values) => values[Math.floor(random() * values.length)]
  const SPACING = [0.028, 0.1, 0.2, 0.3, 0.4158, 0.44, 0.6, 0.9, 1.2, 3]
  for (let run = 0; run < 40; run++) {
    const start = {
      enabled: run % 10 !== 9,
      barSpacing: pick(SPACING),
      dpr: pick(RATIOS),
      scaleSmoothing: pick([undefined, 1, 2]),
      seriesSmoothing: pick([undefined, undefined, 1, 4]),
    }
    const library = libraryConflation(start)
    const track = conflationTracker()
    let data = 0
    const ours = () =>
      track({
        enabled: library.timeScale._private__options.enableConflation,
        barSpacing: library.timeScale._private__barSpacing,
        devicePixelRatio: library.scope.devicePixelRatio,
        scaleSmoothing: start.scaleSmoothing,
        seriesSmoothing: library.series._private__options.conflationThresholdFactor,
        data,
      })
    // El recorte mira desde el primer pintado, como la librería.
    const steps = [JSON.stringify(start)]
    assert.equal(ours(), library.drawn(), steps.join(' '))
    for (let step = 0; step < 60; step++) {
      const event = pick(['zoom', 'zoom', 'dpr', 'dpr', 'data', 'series', 'toggle', 'paint'])
      if (event === 'zoom') library.timeScale._private__setBarSpacing(pick(SPACING))
      if (event === 'dpr') library.scope.devicePixelRatio = pick(RATIOS)
      if (event === 'data') {
        library.setData()
        data++
      }
      if (event === 'toggle') {
        const options = library.timeScale._private__options
        options.enableConflation = !options.enableConflation
        library.timeScale._private__updateConflationFactor()
      }
      if (event === 'series')
        library.series._private__options.conflationThresholdFactor = pick([undefined, 1, 4])
      steps.push(event)
      assert.equal(ours(), library.drawn(), steps.join(' '))
    }
  }
  // A mano, lo que vio revisor-14: el demo entero en 15m, a 0,4158 px, se pinta de 2 en 2 a 1x; con
  // la densidad a 2x, la librería sigue de 2 en 2 hasta la siguiente rueda o el siguiente setData.
  const track = conflationTracker()
  const at = (barSpacing, devicePixelRatio, data = 0) =>
    track({ enabled: true, barSpacing, devicePixelRatio, data })
  assert.deepEqual(
    [at(0.4158, 1), at(0.4158, 2), at(0.4158, 2), at(0.4163, 2), at(0.4163, 1)],
    [2, 2, 2, 1, 1],
  )
  assert.deepEqual([at(0.4163, 1, 1), at(0.4163, 2, 1), at(0.4163, 2, 2)], [2, 2, 1])
  // Si el factor de la escala no cambia, no vuelve a juntarlas: el de la vista se queda en 1 a
  // 0,2 px y 2x (la escala sigue en 2, del setData a 1x), aunque ahora tocaría 2.
  const quiet = conflationTracker()
  const then = (barSpacing, devicePixelRatio, data) =>
    quiet({ enabled: true, barSpacing, devicePixelRatio, data })
  assert.deepEqual([then(0.3, 1, 0), then(0.3, 2, 1), then(0.2, 2, 1)], [2, 1, 1])
  assert.equal(conflationFactor(0.2, 2), 2)
})

test('the smoothing is the series one, then the time scale one, then 1, as Lightweight Charts', () => {
  const getParams = libraryMethod('Series', '_private__getConflationParams', {
    devicePixelRatio: 1,
  })
  for (const scale of [undefined, 1, 2])
    for (const own of [undefined, 1, 4]) {
      const timeScale = {
        _internal_barSpacing: () => 1,
        _internal_options: () => ({ conflationThresholdFactor: scale }),
      }
      const series = {
        _private__options: { conflationThresholdFactor: own },
        _internal_model: () => ({ _internal_timeScale: () => timeScale }),
      }
      assert.equal(
        conflationSmoothing(own, scale),
        getParams.call(series)._internal_effectiveSmoothing,
        `series ${own}, time scale ${scale}`,
      )
    }
  assert.deepEqual([conflationSmoothing(4, 2), conflationSmoothing(undefined, 2)], [4, 2])
  assert.equal(conflationSmoothing(), 1)
})

/** Una vista de prueba: la vela en la posición `i` en x = `x0` + `i` · `spacing` px CSS y el
 *  precio en y = `yOf(precio)` (px CSS; por defecto, igual a él), de `first` a `last`. */
const testView = ({ first, last, factor = 1, spacing, x0 = 10, yOf = (price) => price }) => ({
  first,
  last,
  factor,
  spacing,
  xOf: (i) => x0 + i * spacing,
  yOf,
})

/** Los píxeles del lienzo que tapan los rectángulos `rects` (x, y, ancho, alto, seguidos). */
function covered(rects) {
  const cells = new Set()
  for (let i = 0; i < rects.length; i += 4)
    for (let x = rects[i]; x < rects[i] + rects[i + 2]; x++)
      for (let y = rects[i + 1]; y < rects[i + 1] + rects[i + 3]; y++) cells.add(`${x},${y}`)
  return cells
}

test('with the candles apart, each has its own halo, as before', () => {
  const candles = [
    { open: 50, high: 40, low: 90, close: 70 },
    { open: 70, high: 60, low: 80, close: 62 },
  ]
  const view = testView({ first: 0, last: 1, spacing: 21.39 })
  const { rects, looked, painted } = haloPaint(candles, view, 1, 1)
  const each = candles.flatMap((c, i) => haloRects({ ...c, x: view.xOf(i) }, 21.39, 1, 1))
  assert.deepEqual(rects, each)
  assert.deepEqual([looked, painted], [2, 2])
})

test('from afar, candles in the same column are one rectangle, and a gap keeps them apart', () => {
  // A 1x, velas de un px CSS: cuerpo y mecha en la misma columna, y su recorte, de 3 de ancho.
  // Las dos primeras caen en la columna 10 (10,2 y 10,4) y se tocan en alto: un rectángulo, del
  // máximo de las dos al mínimo de las dos, más el recorte.
  const together = [
    { open: 20, high: 15, low: 30, close: 25 },
    { open: 25, high: 22, low: 40, close: 35 },
  ]
  const view = testView({ first: 0, last: 1, spacing: 0.2, x0: 10.2 })
  assert.deepEqual(haloPaint(together, view, 1, 1).rects, [9, 14, 3, 40 - 15 + 1 + 2])
  // Un hueco en el precio: la segunda empieza 2 filas más abajo de lo que acaba la primera con su
  // recorte (31). Dos rectángulos, para no tapar el TPO del hueco.
  const gap = [together[0], { open: 36, high: 34, low: 40, close: 38 }]
  assert.deepEqual(haloPaint(gap, view, 1, 1).rects, [9, 14, 3, 18, 9, 33, 3, 9])
  // Con los recortes en filas seguidas (el de la segunda empieza en 32, justo debajo del 31 de
  // la primera), una sola.
  const touching = [together[0], { open: 35, high: 33, low: 40, close: 38 }]
  assert.deepEqual(haloPaint(touching, view, 1, 1).rects, [9, 14, 3, 28])
  // En columnas distintas (10 y 11), una cada una, aunque se toquen.
  const apart = testView({ first: 0, last: 1, spacing: 0.8, x0: 10.2 })
  assert.deepEqual(haloPaint(together, apart, 1, 1).rects, [9, 14, 3, 18, 10, 21, 3, 21])
  // A 1,5x y a 2x, el recorte, de 2 px del lienzo por cada lado: 1 + 4 y 2 + 4 de ancho.
  assert.equal(haloPaint(together, view, 1.5, 1.5).rects[2], 5)
  assert.equal(haloPaint(together, view, 2, 2).rects[2], 6)
})

test('joining by column paints exactly the halos of each candle', () => {
  // Velas que suben y bajan al azar, con huecos, de cerca y de lejos y a cada densidad: los píxeles
  // de los rectángulos juntos son los mismos que los de cada vela por separado. En precio (el
  // máximo, arriba) y en y = 400 - precio, como en el gráfico.
  const random = seeded(7)
  let price = 200
  const candles = Array.from({ length: 300 }, (_, i) => {
    const jump = i % 37 === 0 ? 40 * (random() - 0.5) : 0
    const open = price + jump
    const close = open + 8 * (random() - 0.5)
    price = close
    return {
      open,
      close,
      high: Math.max(open, close) + 6 * random(),
      low: Math.min(open, close) - 6 * random(),
    }
  })
  for (const ratio of RATIOS)
    for (const spacing of [0.05, 0.3, 0.5, 0.8, 1, 1.7, 2.6, 5]) {
      const factor = conflationFactor(spacing, ratio)
      const yOf = (p) => 400 - p
      const view = testView({ first: 0, last: candles.length - 1, factor, spacing, x0: 3.3, yOf })
      const { rects, painted } = haloPaint(candles, view, ratio, ratio)
      const each = []
      for (let k = 0; k < conflatedGroups(factor, candles.length); k++) {
        const [start, end] = conflatedGroup(k, factor, candles.length)
        const group = candles.slice(start, end)
        const box = {
          x: view.xOf(start),
          open: yOf(group[0].open),
          high: yOf(Math.max(...group.map((c) => c.high))),
          low: yOf(Math.min(...group.map((c) => c.low))),
          close: yOf(group.at(-1).close),
        }
        each.push(...haloRects(box, spacing, ratio, ratio))
      }
      const [ours, theirs] = [covered(rects), covered(each)]
      const label = `${spacing} px at ${ratio}x`
      assert.equal(painted, each.length / 8, label)
      assert.equal(ours.size, theirs.size, label)
      assert.ok(
        [...ours].every((cell) => theirs.has(cell)),
        label,
      )
      // Con más de una vela pintada por columna del lienzo, menos rectángulos que velas: uno por
      // columna, no uno por vela.
      if (factor * spacing * ratio < 1) assert.ok(rects.length / 4 < painted, label)
    }
})

test('it joins only the candles of the view, and at most one canvas column per rectangle', () => {
  // 43.200 velas (un mes de 1m) en 1198 px: 0,028 px entre velas, de 32 en 32.
  const count = 43200
  const candles = Array.from({ length: count }, (_, i) => {
    const p = 100 + 50 * Math.sin(i / 500)
    return { open: p, high: p + 1, low: p - 1, close: p + 0.1 }
  })
  const spacing = 1198 / count
  const factor = conflationFactor(spacing, 1)
  assert.equal(factor, 32)
  const all = haloPaint(candles, testView({ first: 0, last: count - 1, factor, spacing }), 1, 1)
  assert.equal(all.looked, count)
  assert.equal(all.painted, count / 32)
  assert.ok(all.rects.length / 4 <= 1200, `${all.rects.length / 4} rectangles`)
  // De una parte, solo las de sus grupos.
  const part = haloPaint(candles, testView({ first: 1000, last: 2000, factor, spacing }), 1, 1)
  assert.equal(part.looked, (Math.floor(2000 / 32) - Math.floor(1000 / 32) + 1) * 32)
  // Cada grupo, con la apertura de la primera y el cierre de la última: 10 velas de 4 en 4 son
  // dos grupos, de 0 a 3 y de 4 a 9, con el centro entre esas dos.
  const ten = Array.from({ length: 10 }, (_, i) => ({
    open: 10 * i,
    high: 10 * i + 20,
    low: 10 * i - 20,
    close: 10 * i + 5,
  }))
  const { centers } = haloPaint(ten, testView({ first: 0, last: 9, factor: 4, spacing }), 1, 1)
  assert.deepEqual(
    centers.map(([, y]) => y),
    [Math.round((0 + 35) / 2), Math.round((40 + 95) / 2)],
  )
  // Sin velas o con la vista fuera de ellas, nada.
  assert.equal(haloPaint([], testView({ first: 0, last: 3, spacing }), 1, 1).rects.length, 0)
  assert.equal(haloPaint(candles, testView({ first: 5, last: 4, spacing }), 1, 1).looked, 0)
})

/** `HorizontalLineRenderer._drawImpl` de la librería, la que pinta la línea del último precio,
 *  sacada de su código con su `drawHorizontalLine`, y ejecutada en un lienzo de mentira: el grueso
 *  que le pone (que, como el de verdad, no acepta 0 y empieza en 1) y la y del trazo. Las filas que
 *  cubre de lleno, la primera y cuántas, o null si no pinta. */
function libraryPriceLineRows() {
  const start = LIBRARY.indexOf('\nclass HorizontalLineRenderer ')
  assert.ok(
    start >= 0,
    'HorizontalLineRenderer is no longer in lightweight-charts: see docs/panel.md',
  )
  const method = /\n {4}_internal__drawImpl\(([^)]*)\) \{([\s\S]*?)\n {4}\}\n/.exec(
    LIBRARY.slice(start),
  )
  assert.ok(
    method,
    'HorizontalLineRenderer._drawImpl changed in lightweight-charts: see docs/panel.md',
  )
  const line = /function drawHorizontalLine\([^)]*\) \{[\s\S]*?\n\}/.exec(LIBRARY)?.[0]
  assert.ok(line, 'drawHorizontalLine is no longer in lightweight-charts: see docs/panel.md')
  const draw = new Function(
    'setLineStyle',
    `${line}; return function (${method[1]}) {${method[2]}}`,
  )(() => {})
  return (y, lineWidth, hr, vr, height) => {
    let width = 1
    const moves = []
    const ctx = {
      get lineWidth() {
        return width
      },
      set lineWidth(value) {
        if (value > 0 && Number.isFinite(value)) width = value
      },
      beginPath() {},
      stroke() {},
      moveTo: (_x, at) => moves.push(at),
      lineTo: (_x, at) => moves.push(at),
    }
    const data = { _internal_visible: true, _internal_y: y, _internal_lineWidth: lineWidth }
    draw.call(
      { _private__data: { ...data, _internal_color: '#fff', _internal_lineStyle: 2 } },
      {
        context: ctx,
        bitmapSize: { width: 800, height },
        horizontalPixelRatio: hr,
        verticalPixelRatio: vr,
      },
    )
    if (!moves.length) return null
    assert.equal(moves[0], moves[1], 'the price line is no longer horizontal')
    const [top, bottom] = [moves[0] - width / 2, moves[0] + width / 2]
    // Sin medios píxeles: el trazo empieza y acaba en el borde de una fila.
    assert.ok(Number.isInteger(top) && Number.isInteger(bottom), `${y} at ${hr}x: ${top}-${bottom}`)
    return [top, bottom - top]
  }
}

test('the price line takes the rows that Lightweight Charts paints, at 1x, 1.5x and 2x', () => {
  // Que la línea siga siendo la del cierre de la última vela del run (priceLineSource LastBar, que
  // no se cambia), en su y, y que se pinte con priceLineWidth.
  const copied = [
    'const lastValueData = this._internal__series._internal_lastValueData(seriesOptions.priceLineSource === 0 /* PriceLineSource.LastBar */);',
    'data._internal_y = lastValueData._internal_coordinate;',
    'data._internal_lineWidth = seriesOptions.priceLineWidth;',
    'if (!seriesOptions.priceLineVisible || !this._internal__series._internal_visible()) {',
    // Su color: el de la serie y, si es '' (CANDLES, en price.ts), el de la última vela.
    'return this._private__options.priceLineColor || lastBarColor;',
  ]
  assert.deepEqual(
    copied.filter((line) => !LIBRARY.includes(line)),
    [],
    'the price line changed in lightweight-charts: see docs/panel.md',
  )
  const library = libraryPriceLineRows()
  const random = seeded(11)
  const ys = [-0.6, -0.4, 0, 0.5, 1, 99.5, 250.25, 399.6, 400, 400.4, 401]
  for (let i = 0; i < 40; i++) ys.push(410 * random() - 5)
  for (const [hr, vr] of [
    [1, 1],
    [1.25, 1.25],
    [1.5, 1.5],
    [2, 2],
    [3, 3],
    [0.9, 0.9],
    [2, 1.5],
  ])
    for (const lineWidth of [1, 2, 3, 4])
      for (const y of ys) {
        const height = Math.round(400 * vr)
        // + 0, porque Math.round(-0,4) es -0 y la fila 0 es la misma.
        assert.deepEqual(
          priceLineRows(y, lineWidth, hr, vr, height)?.map((v) => v + 0) ?? null,
          library(y, lineWidth, hr, vr, height),
          `y ${y}, ${lineWidth} px at ${hr}x${vr}`,
        )
      }
  // A mano, la de siempre (1 px CSS): a 1x, la fila de y; a 1,5x, una fila (floor(1,5)); a 2x, dos,
  // la de round(2y) (201) y la de encima.
  assert.deepEqual(priceLineRows(100.4, 1, 1, 1, 400), [100, 1])
  assert.deepEqual(priceLineRows(100.4, 1, 1.5, 1.5, 600), [151, 1])
  assert.deepEqual(priceLineRows(100.4, 1, 2, 2, 800), [200, 2])
  assert.equal(priceLineRows(-1, 1, 1, 1, 400), null)
})

test('the price line halo is its rows, one CSS pixel more above and below, across the chart', () => {
  const bitmap = { width: 1200, height: 800 }
  // A 1x, la fila 100 y una más por cada lado: de 99 a 101.
  assert.deepEqual(priceLineHalo(100.4, 1, 1, 1, bitmap), [0, 99, 1200, 3])
  // A 1,5x, la fila 151 y 2 px del lienzo por cada lado, como el de las velas.
  assert.deepEqual(priceLineHalo(100.4, 1, 1.5, 1.5, bitmap), [0, 149, 1200, 5])
  // A 2x, las filas 200 y 201 (round(200,8) y la de encima) y 2 por cada lado: centrada en la
  // línea.
  assert.deepEqual(priceLineHalo(100.4, 1, 2, 2, bitmap), [0, 198, 1200, 6])
  // Lo que pinta la librería queda siempre dentro, con HALO_PX libre por arriba y por abajo.
  const library = libraryPriceLineRows()
  for (const ratio of RATIOS)
    for (const y of [3.3, 57.5, 200.49, 255.7]) {
      const [top, rows] = library(y, 1, ratio, ratio, bitmap.height)
      const [, haloTop, , haloRows] = priceLineHalo(y, 1, ratio, ratio, bitmap)
      const pad = Math.max(1, Math.round(HALO_PX * ratio))
      assert.deepEqual([haloTop, haloRows], [top - pad, rows + 2 * pad], `${y} at ${ratio}x`)
    }
  // Con otra densidad de ancho que de alto, las filas y el margen, con la de alto; el grueso, con
  // la de ancho (como la librería): a 2 de ancho y 1 de alto, 2 filas, la 100 y la de encima, y
  // 1 px por cada lado.
  assert.deepEqual(priceLineHalo(100.4, 1, 2, 1, bitmap), [0, 98, 1200, 4])
  // Y al revés: 1 fila, la round(200,8) = 201, y 2 por cada lado.
  assert.deepEqual(priceLineHalo(100.4, 1, 1, 2, bitmap), [0, 199, 1200, 5])
  // Si la librería no la pinta, nada.
  assert.deepEqual(priceLineHalo(900, 1, 1, 1, bitmap), [])
})
