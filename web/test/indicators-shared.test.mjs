// La tabla de indicadores que comparten el panel y Python (tests/fixtures/indicators-cases.json):
// src/indicators.ts tiene que dar exactamente sus salidas, igual que src/cayiforge/indicators.py
// (tests/test_indicators.py). Si los dos cálculos se separan, check.sh se pone en rojo.
//
// La comparación es exacta, bit a bit: los dos hacen las mismas operaciones de coma flotante en
// el mismo orden, y JSON guarda cada número con los dígitos justos para leer el mismo double.
//
//   pnpm --dir web test   (check.sh la pasa)
//
// Los esperados salen de este mismo TypeScript. Se regeneran solo si la definición cambia a
// propósito (y entonces Python tiene que cambiar igual), desde la raíz del repo:
//
//   node web/test/indicators-shared.test.mjs --regen
//
// Regenerar es un modo aparte: escribe la tabla y sale, sin pasar ningún test. `pnpm test` no
// puede pedirlo (no pasa `--regen`), así que nunca compara la tabla consigo misma.

import assert from 'node:assert/strict'
import { readFileSync, writeFileSync } from 'node:fs'
import { test } from 'node:test'
import { bollinger, ema, percentB, sma, stdev } from '../src/indicators.ts'

const TABLE = new URL('../../tests/fixtures/indicators-cases.json', import.meta.url)
const table = JSON.parse(readFileSync(TABLE, 'utf8'))

/** Las salidas de cada indicador para un caso, con los nombres de la tabla. */
function outputs({ values, length, mult }) {
  return {
    sma: sma(values, length),
    ema: ema(values, length),
    stdev: stdev(values, length),
    bollinger: { ...bollinger(values, length, mult) },
    percent_b: percentB(values, length, mult),
  }
}

/** Los indicadores por su nombre en la tabla, con los argumentos de un caso de error. */
const BY_NAME = {
  sma: (values, length) => sma(values, length),
  ema: (values, length) => ema(values, length),
  stdev: (values, length) => stdev(values, length),
  bollinger: (values, length, mult) => bollinger(values, length, mult),
  percent_b: (values, length, mult) => percentB(values, length, mult),
}

// Los casos que hay como mínimo: una tabla vaciada por error no pasa en blanco.
const MIN_CASES = 12

if (process.argv.includes('--regen')) {
  for (const c of table.cases) c.expected = outputs(c)
  // Cada lista de números en una línea, para que la tabla se lea caso a caso.
  const text = JSON.stringify(table, null, 2).replace(/\[[^[\]{}"]*\]/g, (list) =>
    list.replace(/\s+/g, ' ').replace('[ ', '[').replace(' ]', ']'),
  )
  writeFileSync(TABLE, `${text}\n`)
  console.log(`regenerated ${table.cases.length} cases in ${TABLE.pathname}`)
  process.exit(0)
}

test('the shared table has its cases', () => {
  assert.ok(table.cases.length >= MIN_CASES, `only ${table.cases.length} cases`)
})

for (const c of table.cases) {
  test(`shared indicator case: ${c.name}`, () => {
    assert.ok(c.expected, 'the case has no expected outputs: regenerate the table')
    assert.deepStrictEqual(outputs(c), c.expected)
  })
}

test('shared indicator errors: a length that is not a positive integer throws', () => {
  const { functions, values, mult, lengths } = table.errors
  assert.deepStrictEqual(Object.keys(BY_NAME).sort(), [...functions].sort())
  for (const name of functions)
    for (const length of lengths)
      assert.throws(() => BY_NAME[name](values, length, mult), RangeError, `${name}(${length})`)
})
