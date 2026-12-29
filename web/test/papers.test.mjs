// Cómo dice Trials los papeles de una familia (src/papers.ts; Pap-2 = b): cuántos son de su M, y qué
// se dice de una familia que solo tiene papeles.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import './src-imports.mjs'

const { getTrials } = await import('../src/api.ts')
const { trialsText } = await import('../src/copytext.ts')
const { barsOf, listedM, mParts, papersCount, statusText, strategiesOf } = await import(
  '../src/papers.ts'
)

const paper = (strategy, bar) => ({
  run_id: 'p',
  launched_at: '2026-12-01T00:00:00Z',
  strategy,
  bar,
})
const family = (trials, papers, extra = {}) => ({
  strategies: trials ? ['sma'] : [],
  bars: trials ? ['1h'] : [],
  trials: Array.from({ length: trials }, () => ({})),
  papers,
  status: trials
    ? { code: 'can', text: 'Can freeze' }
    : { code: 'cannot', text: 'No trials with a result' },
  ...extra,
})

test('without papers, nothing changes', () => {
  const f = family(3, [])
  assert.equal(papersCount(f), '')
  assert.equal(mParts(f), '')
  assert.equal(statusText(f), 'Can freeze')
  assert.deepEqual([strategiesOf(f), barsOf(f)], [['sma'], ['1h']])
  // Sin pruebas con resultado ni papeles (la primera, en curso): lo que dice la API.
  const running = family(0, [])
  assert.equal(statusText(running), 'No trials with a result')
  assert.deepEqual([strategiesOf(running), barsOf(running)], [[], []])
})

test('with trials and papers, M says its parts, and the status and the strategies stay', () => {
  const f = family(3, [paper('grid', '15m'), paper('grid', '15m'), paper('grid', '15m')])
  assert.equal(papersCount(f), '3 papers')
  assert.equal(mParts(f), '3 trials + 3 papers')
  assert.equal(mParts(family(1, [paper('grid', '15m')])), '1 trial + 1 paper')
  assert.equal(statusText(f), 'Can freeze')
  assert.deepEqual([strategiesOf(f), barsOf(f)], [['sma'], ['1h']])
})

test('the M of the list: the ones in progress next to it, the papers it already counts after', () => {
  const papers = [paper('sma', '4h'), paper('sma', '4h'), paper('sma', '4h')]
  const listed = (trials, list, more) =>
    listedM({
      ...family(trials, list),
      m: trials + list.length,
      m_at_freeze: trials + list.length + more,
    })
  assert.equal(listed(3, papers, 2), 'M 6+2 (3 papers)')
  assert.equal(listed(3, papers, 0), 'M 6 (3 papers)')
  assert.equal(listed(5, [], 4), 'M 5+4')
  assert.equal(listed(5, [], 0), 'M 5')
  // El "+n", con su marca en la vista.
  const f = { ...family(0, papers.slice(0, 1)), m: 1, m_at_freeze: 2 }
  assert.equal(
    listedM(f, (n) => `<b>${n}</b>`),
    'M 1<b>+1</b> (1 paper)',
  )
})

test('with only papers, it says so, that they never freeze, and what they run', () => {
  const f = family(0, [paper('sma', '4h'), paper('grid', '15m'), paper('sma', '4h')])
  assert.equal(mParts(f), '0 trials + 3 papers')
  assert.equal(statusText(f), 'No trials with a result: 3 papers, never frozen')
  // La lista enseña el estado corto, hasta ":" (trials.ts): el de la API.
  assert.equal(statusText(f).replace(/:.*/, ''), f.status.text)
  assert.deepEqual(
    [strategiesOf(f), barsOf(f)],
    [
      ['grid', 'sma'],
      ['15m', '4h'],
    ],
  )
})

/** Lo que da getTrials si el servidor contesta `data`. */
async function received(data) {
  const real = globalThis.fetch
  globalThis.fetch = async () => new Response(JSON.stringify(data), { status: 200 })
  try {
    return await getTrials()
  } finally {
    globalThis.fetch = real
  }
}

test('from a server older than the papers, Trials still reads, and says to restart it', async () => {
  const { papers, ...old } = family(0, [], {
    name: 'old',
    m: 0,
    m_at_freeze: 1,
    without_result: [],
    warnings: [],
  })
  const data = {
    registry: { path: '/r/trials', exists: true, common: true, problems: [], checks: [] },
    families: [old],
    frozen: [],
  }
  const got = await received(data)
  assert.deepEqual(got.families[0].papers, [])
  assert.match(got.notice, /^Papers unknown: .*older than this page, restart it$/)
  // El texto copiado lo dice, y no dice "0 papeles", que no lo sabe.
  const lines = trialsText({ data: got, family: 'old', selected: null }).text.split('\n')
  assert.ok(lines.includes(`Notice: ${got.notice}`))
  assert.ok(!lines.some((l) => l.startsWith('Papers in M')))
  const at = lines.indexOf('Table: Families') + 1
  const column = lines[at].split('\t').indexOf('papers in m')
  assert.equal(lines[at + 1].split('\t')[column], '')
  // Uno de ahora, tal cual: sin aviso.
  const current = { ...data, families: [{ ...old, papers }] }
  assert.deepEqual(await received(current), current)
  assert.deepEqual(await received({ ...data, families: [] }), { ...data, families: [] })
})
