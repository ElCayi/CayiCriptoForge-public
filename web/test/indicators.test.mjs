// Los indicadores (src/indicators.ts y src/studies.ts): EMA, Bollinger, %B, el volumen con sus EMA
// y si la vela sube, con su calentamiento, series cortas, velas planas y huecos de datos; y los
// rangos de sus parámetros (src/prefs.ts).
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { bollinger, ema, percentB, rising, sma, stdev } from '../src/indicators.ts'
import { inRange, pref, toRange } from '../src/prefs.ts'
import { COLORS, VOLUME_BARS } from '../src/theme.ts'
import './src-imports.mjs'

const {
  configOf,
  copiedLines,
  DEFAULT_SETTINGS,
  LENGTH_RANGE,
  legendEntries,
  marksStudy,
  MULT_RANGE,
  NO_LIQUIDATION,
  offeredRunLines,
  sideChanges,
  STUDIES,
  studiesOf,
} = await import('../src/studies.ts')
const { NO_WARMUP_VOLUMES, runLineColumnsOf, runLinesOf, withWarmupVolumes } = await import(
  '../src/shown.ts'
)

/** Compara dos series número a número, con nulls en el mismo sitio. */
function near(actual, expected, what) {
  assert.equal(actual.length, expected.length, `${what}: length`)
  actual.forEach((v, i) => {
    if (expected[i] === null) assert.equal(v, null, `${what}[${i}]`)
    else assert.ok(Math.abs(v - expected[i]) < 1e-9, `${what}[${i}]: ${v} ≠ ${expected[i]}`)
  })
}

test('EMA: alpha 2/(n+1), seeded with the SMA of the first n closes, empty before', () => {
  // n = 3, alfa = 0,5: la primera, la media de 2, 4 y 6; después, 0,5·cierre + 0,5·la anterior.
  near(ema([2, 4, 6, 8, 4], 3), [null, null, 4, 6, 5], 'ema 3')
  // n = 4, alfa = 0,4: semilla (1+2+3+4)/4 = 2,5; 0,4·10 + 0,6·2,5 = 5,5; 0,4·0 + 0,6·5,5 = 3,3.
  near(ema([1, 2, 3, 4, 10, 0], 4), [null, null, null, 2.5, 5.5, 3.3], 'ema 4')
  near(ema([7, 8, 9], 1), [7, 8, 9], 'ema 1 is the close')
})

test('SMA and population standard deviation, as ta.sma and ta.stdev (biased)', () => {
  near(sma([1, 2, 3, 4, 5], 5), [null, null, null, null, 3], 'sma 5')
  // Desviaciones de 1..5 respecto a 3: 4+1+0+1+4 = 10; poblacional √(10/5) = √2 (la muestral,
  // √2,5).
  near(stdev([1, 2, 3, 4, 5], 5), [null, null, null, null, Math.SQRT2], 'stdev 5')
  near(stdev([2, 4, 4, 4, 5, 5, 7, 9], 8).slice(-1), [2], 'the textbook example: σ = 2')
})

test('Bollinger: SMA ± mult population deviations of the same closes', () => {
  const bb = bollinger([1, 2, 3, 4, 5, 6], 5, 2)
  near(bb.middle, [null, null, null, null, 3, 4], 'middle')
  near(bb.upper, [null, null, null, null, 3 + 2 * Math.SQRT2, 4 + 2 * Math.SQRT2], 'upper')
  near(bb.lower, [null, null, null, null, 3 - 2 * Math.SQRT2, 4 - 2 * Math.SQRT2], 'lower')
})

test('fewer candles than the length: all empty, and an empty series stays empty', () => {
  near(ema([1, 2, 3], 4), [null, null, null], 'ema')
  const bb = bollinger([1, 2, 3], 4, 2)
  for (const line of ['middle', 'upper', 'lower']) near(bb[line], [null, null, null], line)
  assert.deepEqual(ema([], 20), [])
  assert.deepEqual(bollinger([], 20, 2), { middle: [], upper: [], lower: [] })
})

test('flat candles: the EMA is the price and the bands close on the middle', () => {
  const flat = [100, 100, 100, 100]
  near(ema(flat, 2), [null, 100, 100, 100], 'ema')
  const bb = bollinger(flat, 3, 2)
  near(bb.upper, [null, null, 100, 100], 'upper')
  near(bb.lower, [null, null, 100, 100], 'lower')
  assert.equal(rising({ open: 100, close: 100 }), true, 'a flat candle counts as rising')
  assert.equal(rising({ open: 100, close: 99 }), false)
  assert.equal(rising({ open: 99, close: 100 }), true)
})

test('%B: where the close sits between the bands, 0 at the lower and 1 at the upper', () => {
  // Ventana 1..5: media 3, σ = √2, bandas 3 ± 2√2; el cierre 5 da (2 + 2√2) / 4√2 ≈ 0,854. La
  // siguiente (2, 3, 4, 5, 1): media 3 y σ = √2 otra vez, y el cierre 1, (2√2 − 2) / 4√2 ≈ 0,146.
  const r2 = Math.SQRT2
  near(
    percentB([1, 2, 3, 4, 5, 1], 5, 2),
    [null, null, null, null, (2 + 2 * r2) / (4 * r2), (2 * r2 - 2) / (4 * r2)],
    '%B 5 2',
  )
  // Con mult = 1 y la ventana 1..5, el cierre 5 queda por encima de la banda alta (3 + √2): > 1.
  assert.ok(percentB([1, 2, 3, 4, 5], 5, 1)[4] > 1, 'above the upper band')
  assert.deepEqual(percentB([1, 2, 3], 4, 2), [null, null, null], 'warm-up, as the bands')
  assert.deepEqual(percentB([], 20, 2), [])
})

test('%B with closed bands (flat candles): no value, never a made-up position', () => {
  // 100000.37 no es exacto en coma flotante: la media de 20 no lo da y, sin el 0 exacto de
  // stdev, quedaría una desviación de ~4e-11 y un %B de 0,25 o 0,75.
  const flat = Array(22).fill(100000.37)
  assert.deepEqual(stdev(flat, 20).slice(19), [0, 0, 0], 'the deviation is exactly 0')
  assert.deepEqual(percentB(flat, 20, 2), Array(22).fill(null))
  // Una vela distinta en la ventana ya abre las bandas: 19 iguales y una 0,01 más arriba dan
  // cierre − media = 0,01·19/20 y σ = 0,01·√19/20, así que %B = (√19 + 2) / 4 ≈ 1,59.
  const moved = [...flat.slice(0, 21), 100000.38]
  const opened = percentB(moved, 20, 2)[21]
  assert.ok(Math.abs(opened - (Math.sqrt(19) + 2) / 4) < 1e-6, `one candle opens them: ${opened}`)
})

test('a length that is not a positive integer is an error', () => {
  for (const length of [0, -1, 2.5, Number.NaN])
    assert.throws(() => ema([1, 2], length), RangeError)
})

const HOUR = 3600
const candle = (time, close) => ({ time, open: close, high: close, low: close, close, volume: 1 })

test('a data gap is neither filled nor a reset: one value per candle there is', () => {
  // Faltan las velas de las 3h y las 4h: la EMA sigue de la vela de las 2h a la de las 5h.
  const closes = [10, 20, 30, 60, 30]
  const times = [0, 1, 2, 5, 6].map((h) => h * HOUR)
  const studies = studiesOf(
    times.map((t, i) => candle(t, closes[i])),
    {
      emas: [{ length: 2, color: '#fff', width: 1 }],
      bollinger: null,
      percentB: null,
      volume: null,
      hidden: [],
    },
  )
  // Semilla 15; alfa = 2/3: 2/3·30 + 1/3·15 = 25; 2/3·60 + 1/3·25 = 48,33…;
  // 2/3·30 + 1/3·48,33… = 36,11…
  near(studies[0].lines[0].values, [null, 15, 25, 145 / 3, 325 / 9], 'ema over the gap')
})

test('studiesOf: the EMAs, then the bands, with their names, which study and if hidden', () => {
  const candles = [1, 2, 3, 4, 5].map((c, i) => candle(i * HOUR, c))
  const studies = studiesOf(candles, {
    emas: [
      { length: 2, color: '#aaa', width: 1 },
      { length: 3, color: '#bbb', width: 2 },
    ],
    bollinger: { length: 5, mult: 2, color: '#ccc', fill: null },
    percentB: null,
    volume: null,
    hidden: ['bollinger'],
  })
  assert.deepEqual(
    studies.map((s) => [s.id, s.hidden, s.label, s.color, s.width, s.lines.map((l) => l.name)]),
    [
      ['ema', false, 'EMA 2', '#aaa', 1, ['']],
      ['ema', false, 'EMA 3', '#bbb', 2, ['']],
      ['bollinger', true, 'BB 5 2.0', '#ccc', 1, ['middle', 'upper', 'lower']],
    ],
  )
  near(studies[2].lines[1].values, [null, null, null, null, 3 + 2 * Math.SQRT2], 'upper band')
})

test('studiesOf: warmed up with the closes before, the first candle already has its values', () => {
  // Las mismas velas, enteras o con las 4 primeras como calentamiento: lo de las demás, igual.
  const closes = [10, 12, 11, 15, 14, 13, 17, 16, 18, 20]
  const candles = closes.map((c, i) => candle(i * HOUR, c))
  const config = {
    emas: [{ length: 3, color: '#fff', width: 1 }],
    bollinger: { length: 4, mult: 2, color: '#ccc', fill: '#ddd' },
    percentB: { length: 4, mult: 2, color: '#ccc' },
    volume: null,
    hidden: [],
  }
  const whole = studiesOf(candles, config)
  const before = (n) => ({ close: closes.slice(0, n), volume: closes.slice(0, n).map(() => 1) })
  const warmed = studiesOf(candles.slice(4), config, before(4))
  for (const [k, study] of warmed.entries()) {
    for (const [j, line] of study.lines.entries()) {
      near(line.values, whole[k].lines[j].values.slice(4), `${study.label} ${line.name}`)
      assert.notEqual(line.values[0], null, `${study.label} ${line.name}: first candle`)
    }
  }
  assert.equal(warmed[1].fill?.upper, warmed[1].lines[1].values)
  // Sin calentamiento suficiente, lo que falte sigue vacío: con 1 vela antes, la EMA 3 empieza en
  // la segunda.
  const short = studiesOf(candles.slice(1), config, before(1))
  assert.deepEqual(
    short[0].lines[0].values.slice(0, 2).map((v) => v === null),
    [true, false],
  )
})

test('studiesOf: the fill carries the bands themselves, and nothing without one', () => {
  const candles = [1, 2, 3, 4, 5].map((c, i) => candle(i * HOUR, c))
  const bands = (fill) =>
    studiesOf(candles, {
      emas: [],
      bollinger: { length: 5, mult: 2, color: '#ccc', fill },
      percentB: null,
      volume: null,
      hidden: [],
    })[0]
  const filled = bands('#ddd')
  assert.equal(filled.fill?.color, '#ddd')
  assert.equal(filled.fill?.upper, filled.lines[1].values)
  assert.equal(filled.fill?.lower, filled.lines[2].values)
  assert.equal(bands(null).fill, null)
})

test('studiesOf: %B after the bands, with their parameters, in its own pane', () => {
  const candles = [1, 2, 3, 4, 5, 1].map((c, i) => candle(i * HOUR, c))
  const [pctB] = studiesOf(candles, {
    emas: [],
    bollinger: null,
    percentB: { length: 5, mult: 2.5, color: '#eee' },
    volume: null,
    hidden: [],
  })
  assert.deepEqual(
    [pctB.label, pctB.color, pctB.pane, pctB.levels, pctB.lines.map((l) => l.name)],
    ['%B 5 2.5', '#eee', 'below', [0, 0.5, 1], ['']],
  )
  near(pctB.lines[0].values, percentB([1, 2, 3, 4, 5, 1], 5, 2.5), '%B values')
})

test('studiesOf: %B with the bands drawn or, with other parameters, its own', () => {
  const closes = [1, 2, 3, 4, 5, 1, 7, 2]
  const candles = closes.map((c, i) => candle(i * HOUR, c))
  const pctB = (bollinger) =>
    studiesOf(candles, {
      emas: [],
      bollinger: bollinger && { ...bollinger, color: '#aaa', fill: null },
      percentB: { length: 5, mult: 2.5, color: '#eee' },
      volume: null,
      hidden: [],
    }).at(-1).lines[0].values
  const own = percentB(closes, 5, 2.5)
  assert.deepEqual(pctB({ length: 5, mult: 2.5 }), own, 'the same bands')
  assert.deepEqual(pctB({ length: 4, mult: 2.5 }), own, 'other length')
  assert.deepEqual(pctB({ length: 5, mult: 2 }), own, 'other deviations')
})

test('the factory studies: EMA 20 and 50, Bollinger and %B 20 2.0, volume with EMA 5 and 10, no profiles, the entry price and no liq. price', () => {
  assert.deepEqual(STUDIES, {
    emas: [
      { length: 20, color: COLORS.lime, width: 1 },
      { length: 50, color: COLORS.violet, width: 1 },
    ],
    bollinger: { length: 20, mult: 2, color: COLORS.sky, fill: 'rgb(153 204 255 / 8%)' },
    percentB: { length: 20, mult: 2, color: COLORS.sky },
    volume: {
      up: VOLUME_BARS.up,
      down: VOLUME_BARS.down,
      // Col-2: amarillo y rosa, de 1 px.
      emas: [
        { length: 5, color: COLORS.yellow, width: 1 },
        { length: 10, color: COLORS.pink, width: 1 },
      ],
    },
    tpo: null,
    vprofile: null,
    // Ls-2-b.
    avgPx: true,
    liqPrice: false,
    // Las marcas del run, siempre puestas y a la vista (Mk-ojo-a2).
    marks: true,
    hidden: [],
  })
  assert.deepEqual([COLORS.yellow, COLORS.pink], ['#fff176', '#ff99ff'])
})

test('configOf: each study in its palette colour; the bands fill, in theirs, faint', () => {
  const config = configOf({
    ...DEFAULT_SETTINGS,
    emaColors: ['cyan', 'cyan'],
    bollingerColor: 'pink',
    percentBColor: 'green',
  })
  assert.deepEqual(
    config.emas.map((e) => e.color),
    [COLORS.cyan, COLORS.cyan],
  )
  assert.equal(config.bollinger.color, COLORS.pink)
  assert.equal(config.bollinger.fill, 'rgb(255 153 255 / 8%)')
  assert.equal(config.percentB.color, COLORS.green)
})

test('configOf: the IB, the single prints and the tails of the TPO, each on its own', () => {
  const PARTS = ['tpoIb', 'tpoSingles', 'tpoTails']
  for (const on of PARTS) {
    const { tpo } = configOf({ ...DEFAULT_SETTINGS, tpo: true, [on]: true })
    assert.deepEqual(
      [tpo.ib, tpo.singles, tpo.tails],
      PARTS.map((k) => k === on),
      on,
    )
  }
  assert.equal(configOf({ ...DEFAULT_SETTINGS, tpo: true, tpoTailRows: 7 }).tpo.tailRows, 7)
})

test('configOf: what is off is gone; %B with its own parameters, not the Bollinger ones', () => {
  const settings = {
    ...DEFAULT_SETTINGS,
    ema: false,
    bollinger: false,
    bollingerLength: 34,
    bollingerMult: 2.5,
    percentB: true,
    volume: false,
    hidden: [],
  }
  const config = configOf(settings)
  assert.deepEqual(config.emas, [])
  assert.equal(config.bollinger, null)
  assert.equal(config.volume, null)
  assert.deepEqual(config.percentB, { length: 20, mult: 2, color: COLORS.sky })
  const own = configOf({ ...settings, bollinger: true, percentBLength: 10, percentBMult: 1.5 })
  assert.deepEqual(
    [own.bollinger.length, own.bollinger.mult, own.percentB.length, own.percentB.mult],
    [34, 2.5, 10, 1.5],
  )
  assert.equal(configOf({ ...DEFAULT_SETTINGS, percentB: false }).percentB, null)
  const lengths = configOf({ ...DEFAULT_SETTINGS, emaLengths: [9, 21] }).emas
  assert.deepEqual(
    lengths.map((e) => [e.length, e.color]),
    [
      [9, COLORS.lime],
      [21, COLORS.violet],
    ],
  )
})

test('legendEntries: one row per study that is on, hidden ones too; the two EMAs together', () => {
  const candles = [1, 2, 3, 4, 5, 6].map((c, i) => candle(i * HOUR, c))
  const hidden = { ...DEFAULT_SETTINGS.hidden, bollinger: true, volume: true }
  const settings = { ...DEFAULT_SETTINGS, emaLengths: [2, 3], percentB: false, hidden }
  const config = configOf(settings)
  const studies = studiesOf(candles, config)
  assert.deepEqual(config.hidden, ['bollinger', 'volume'])
  const rows = legendEntries(studies, config)
  assert.deepEqual(
    rows.map((r) => [r.id, r.hidden, r.studies.map((s) => s.label)]),
    [
      ['ema', false, ['EMA 2', 'EMA 3']],
      ['bollinger', true, ['BB 20 2.0']],
      ['volume', true, ['Volume', 'EMA 5', 'EMA 10']],
    ],
  )
  // Lo oculto se calcula igual: solo no se dibuja.
  const bands = studies.find((s) => s.id === 'bollinger')
  assert.equal(bands.hidden, true)
  assert.deepEqual(bands.lines, studiesOf(candles, configOf(DEFAULT_SETTINGS))[2].lines)
  // Lo quitado no está, aunque estuviera oculto: ni se calcula ni tiene fila.
  const removed = configOf({ ...settings, bollinger: false, volume: false })
  assert.deepEqual(removed.hidden, [])
  assert.deepEqual(
    legendEntries(studiesOf(candles, removed), removed).map((r) => r.id),
    ['ema'],
  )
})

test('ranges: whole lengths from 2 to 300, deviations from 0.5 to 5 with one decimal', () => {
  for (const ok of [2, 20, 300]) assert.ok(inRange(ok, LENGTH_RANGE), `length ${ok}`)
  for (const bad of [1, 301, 2.5, 0, -20, Number.NaN, Number.POSITIVE_INFINITY, '20', null])
    assert.ok(!inRange(bad, LENGTH_RANGE), `length ${bad}`)
  // 2.3 y 0.7 no son exactos en coma flotante y tienen que valer igual.
  for (const ok of [0.5, 0.7, 2, 2.3, 5]) assert.ok(inRange(ok, MULT_RANGE), `mult ${ok}`)
  for (const bad of [0.4, 2.35, 5.1, Number.NaN, 2.30000000001])
    assert.ok(!inRange(bad, MULT_RANGE), `mult ${bad}`)
  // Casi enteros: la EMA los rechazaría (y rompería el gráfico).
  for (const bad of [20.0000000001, 19.9999999999])
    assert.ok(!inRange(bad, LENGTH_RANGE), `length ${bad}`)
})

test('toRange: what a field applies, the number of the range it is or almost is', () => {
  assert.equal(toRange(20.0000000001, LENGTH_RANGE), 20)
  assert.equal(toRange(299.9999999999, LENGTH_RANGE), 300)
  assert.equal(toRange(2.30000000001, MULT_RANGE), 2.3)
  assert.equal(toRange(2.3, MULT_RANGE), 2.3)
  for (const bad of [20.4, 1, 301, Number.NaN]) assert.equal(toRange(bad, LENGTH_RANGE), null)
  assert.equal(toRange(2.35, MULT_RANGE), null)
})

test('a stored number that is not exactly one of its range loads as the factory value', () => {
  const stored = new Map([['cayiforge:test:length:v1', '20.0000000001']])
  globalThis.localStorage = /** @type {Storage} */ ({ getItem: (key) => stored.get(key) ?? null })
  try {
    const accept = (v) => (inRange(v, LENGTH_RANGE) ? v : undefined)
    assert.equal(pref('test:length', 50, { accept }).get(), 50)
  } finally {
    delete globalThis.localStorage
  }
})

test('the volume, in its pane: its bars, then its EMAs, with the same ema as the close', () => {
  const volumes = [3, 1, 4, 1, 5, 9, 2, 6]
  const candles = volumes.map((v, i) => ({ ...candle(i * HOUR, 100 + i), volume: v }))
  const config = configOf({ ...DEFAULT_SETTINGS, volumeEmaLengths: [2, 3] })
  const studies = studiesOf(candles, config).filter((s) => s.id === 'volume')
  assert.deepEqual(
    studies.map((s) => [s.label, s.copied, s.color, s.pane]),
    [
      ['Volume', null, COLORS.text, 'volume'],
      ['EMA 2', 'Volume EMA 2', COLORS.yellow, 'volume'],
      ['EMA 3', 'Volume EMA 3', COLORS.pink, 'volume'],
    ],
  )
  assert.deepEqual(studies[0].lines[0].values, volumes)
  near(studies[1].lines[0].values, ema(volumes, 2), 'volume EMA 2')
  near(studies[2].lines[0].values, ema(volumes, 3), 'volume EMA 3')
})

test('the volume EMAs warm up with the volumes before, not with the closes', () => {
  const volumes = [3, 1, 4, 1, 5, 9, 2, 6, 5, 3]
  const closes = volumes.map((_, i) => 100 + i)
  const candles = volumes.map((v, i) => ({ ...candle(i * HOUR, closes[i]), volume: v }))
  const config = configOf({ ...DEFAULT_SETTINGS, volumeEmaLengths: [3, 5] })
  const emas = (studies) => studies.filter((s) => s.copied?.startsWith('Volume EMA'))
  const whole = emas(studiesOf(candles, config))
  const warmed = emas(
    studiesOf(candles.slice(5), config, { close: closes.slice(0, 5), volume: volumes.slice(0, 5) }),
  )
  for (const [k, study] of warmed.entries()) {
    near(study.lines[0].values, whole[k].lines[0].values.slice(5), study.label)
    assert.notEqual(study.lines[0].values[0], null, `${study.label}: first candle`)
  }
})

test('each series cuts its own warm-up: the volume EMAs, the volumes before, and not the closes', () => {
  const volumes = [3, 1, 4, 1, 5, 9, 2, 6, 5, 3]
  const candles = volumes.map((v, i) => ({ ...candle(i * HOUR, 100 + i), volume: v }))
  const config = configOf({ ...DEFAULT_SETTINGS, emaLengths: [2, 3], volumeEmaLengths: [3, 5] })
  // Sin volúmenes de antes (un servidor viejo) pero con cierres: frías, una por vela.
  const cold = studiesOf(candles, config, { close: [90, 91, 92, 93], volume: [] })
  const emas = cold.filter((s) => s.copied?.startsWith('Volume EMA'))
  for (const [k, n] of [3, 5].entries()) {
    assert.equal(emas[k].lines[0].values.length, candles.length, `EMA ${n}`)
    near(emas[k].lines[0].values, ema(volumes, n), `EMA ${n}`)
  }
  for (const s of cold.filter((s) => s.id === 'ema'))
    assert.equal(s.lines[0].values.length, candles.length, s.label)
})

test('without the warm-up volumes from /chart (an old server), empty ones and a warning', () => {
  const data = { warnings: ['other'], warmup: { time: [1], close: [2] } }
  const fixed = withWarmupVolumes(data)
  assert.deepEqual(fixed.warmup, { time: [1], close: [2], volume: [] })
  assert.deepEqual(fixed.warnings, ['other', NO_WARMUP_VOLUMES])
  const current = { warnings: [], warmup: { time: [1], close: [2], volume: [3] } }
  assert.equal(withWarmupVolumes(current), current)
})

test('configOf: the volume with its colours and only the EMAs that are on', () => {
  const config = configOf({
    ...DEFAULT_SETTINGS,
    volumeEmas: [false, true],
    volumeEmaColors: ['cyan', 'green'],
    volumeColors: ['sky', 'violet'],
  })
  assert.deepEqual(config.volume, {
    up: VOLUME_BARS.sky,
    down: VOLUME_BARS.violet,
    emas: [{ length: 10, color: COLORS.green, width: 1 }],
  })
  assert.equal(configOf({ ...DEFAULT_SETTINGS, volume: false }).volume, null)
})

test('copiedLines: the visible lines by their copied name, not the volume bars (in the candle)', () => {
  const candles = [1, 2, 3].map((c, i) => ({ ...candle(i * HOUR, c), volume: c * 10 }))
  const config = configOf({ ...DEFAULT_SETTINGS, emaLengths: [2, 3], volumeEmaLengths: [2, 3] })
  const studies = studiesOf(candles, { ...config, bollinger: null, percentB: null })
  assert.deepEqual(copiedLines(studies, 2), [
    'EMA 2: 2.5',
    'EMA 3: 2',
    'Volume EMA 2: 25',
    'Volume EMA 3: 20',
  ])
  const hidden = studiesOf(candles, {
    ...config,
    bollinger: null,
    percentB: null,
    hidden: ['volume'],
  })
  assert.deepEqual(copiedLines(hidden, 0), ['EMA 2: ', 'EMA 3: '])
})

/** Unas velas de cierre `closes`, de una hora. */
const hourly = (closes) =>
  closes.map((close, i) => ({
    time: i * 3600,
    open: close,
    high: close,
    low: close,
    close,
    volume: 1,
  }))

test('the run lines: in steps, valued in the legend with their distance to the close, or why not', () => {
  const candles = hourly([100, 100, 80, 50])
  const runLines = {
    avgPx: [null, 101, 101, null],
    liqPrice: [null, 60, null, null],
    position: [0, 1, 1, 0],
  }
  const config = configOf({ ...DEFAULT_SETTINGS, liqPrice: true })
  const studies = studiesOf(candles, config, undefined, null, null, runLines)
  const [avg, liq] = studies.filter((s) => s.id === 'avgPx' || s.id === 'liqPrice')
  assert.deepEqual([avg.label, liq.label], ['Entry price (avg)', 'Liq. price'])
  assert.deepEqual([avg.steps, liq.steps, avg.pane, liq.pane], [true, true, 'price', 'price'])
  assert.deepEqual([avg.color, liq.color], [COLORS.avgPx, COLORS.liqPrice])
  assert.equal(avg.shown.at(1), '101.00 (+1.0%)')
  assert.equal(liq.shown.at(1), '60.00 (-40.0%)')
  // Con posición y sin valor, ningún precio positivo la liquida; sin posición, nada.
  assert.equal(liq.shown.at(2), NO_LIQUIDATION)
  assert.equal(liq.shown.at(3), '—')
  assert.equal(avg.shown.at(3), '—')
  assert.equal(avg.shown.at(undefined), '—')
  assert.ok(liq.shown.widest.length >= NO_LIQUIDATION.length)
  assert.ok(avg.shown.widest.length >= '101.00 (+1.0%)'.length)
  assert.deepEqual(copiedLines(studies, 1).slice(-2), ['Entry price (avg): 101', 'Liq. price: 60'])
  // Alt+C dice también por qué no hay precio de liquidación, no un vacío como sin posición.
  assert.deepEqual(copiedLines(studies, 2).slice(-2), [
    'Entry price (avg): 101',
    `Liq. price: ${NO_LIQUIDATION}`,
  ])
  assert.deepEqual(copiedLines(studies, 3).slice(-2), ['Entry price (avg): ', 'Liq. price: '])
})

test('the run lines: only those the run has, and only if put (Ls-2-b: liq. price off)', () => {
  const candles = hourly([100])
  const ids = (config, lines) =>
    studiesOf(candles, config, undefined, null, null, lines)
      .map((s) => s.id)
      .filter((id) => id === 'avgPx' || id === 'liqPrice')
  const both = { avgPx: [100], liqPrice: [50], position: [1] }
  assert.deepEqual(ids(STUDIES, both), ['avgPx'])
  assert.deepEqual(ids(configOf({ ...DEFAULT_SETTINGS, liqPrice: true }), both), [
    'avgPx',
    'liqPrice',
  ])
  const old = { avgPx: [100], liqPrice: null, position: [1] }
  assert.deepEqual(ids(configOf({ ...DEFAULT_SETTINGS, liqPrice: true }), old), ['avgPx'])
  assert.deepEqual(offeredRunLines(old), ['avgPx'])
  assert.deepEqual(offeredRunLines(both), ['avgPx', 'liqPrice'])
  // Lo que se pide a /chart y cómo vuelve.
  assert.deepEqual(runLineColumnsOf(['ts', 'equity', 'position', 'avg_px']), ['avg_px', 'position'])
  assert.deepEqual(runLineColumnsOf(['ts', 'equity']), [])
  assert.deepEqual(runLinesOf({ avg_px: [1], position: [1] }), {
    avgPx: [1],
    liqPrice: null,
    position: [1],
  })
})

test('the Marks row: only with marks in this timeframe, saying which, with its eye', () => {
  assert.deepEqual(marksStudy([], STUDIES), [])
  const [row] = marksStudy(['LIQ', 'end of data'], STUDIES)
  assert.deepEqual(
    [row.id, row.label, row.hidden, row.copied, row.pane],
    ['marks', 'Marks', false, null, 'legend'],
  )
  assert.equal(row.shown.at(0), 'LIQ · end of data')
  const hidden = configOf({
    ...DEFAULT_SETTINGS,
    hidden: { ...DEFAULT_SETTINGS.hidden, marks: true },
  })
  assert.equal(marksStudy(['STOP'], hidden)[0].hidden, true)
  assert.deepEqual(hidden.hidden, ['marks'])
})

test('the run lines are cut where the position changes side without going flat', () => {
  assert.deepEqual(sideChanges([0, 1, 2, -1, -1, 0, 1, null, -1]), [3])
  assert.deepEqual(sideChanges(null), [])
  const candles = hourly([100, 100, 100])
  const runLines = { avgPx: [99, 101, 101], liqPrice: [50, 150, 150], position: [1, -1, -1] }
  const [avg] = studiesOf(candles, STUDIES, undefined, null, null, runLines).filter(
    (s) => s.id === 'avgPx',
  )
  assert.deepEqual(avg.breaks, [1])
})
