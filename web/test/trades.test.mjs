// El panel de trades sin navegador: lo que enseña cada vista (src/tradesmodel.ts): sus totales,
// sus avisos, sus filtros y a qué fills apunta cada fila.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import './src-imports.mjs'

const { filteredIndices } = await import('../src/vtable.ts')
const {
  columnsOf,
  exitKinds,
  FORFEIT_LABEL,
  FORFEIT_LABELS,
  fillRefsOf,
  filteredLine,
  filteredNet,
  firstViewOf,
  forfeitLine,
  keepRow,
  liquidationViewOf,
  LOT_EXITS,
  NOT_AVAILABLE,
  noticesOf,
  totalsOf,
  totalToneOf,
  UNBALANCED,
  UNCHECKED,
} = await import('../src/tradesmodel.ts')

/** Un reparto de grid con `summary` y dos lotes, uno liquidado. */
const grid = (summary) => ({
  kind: 'grid',
  grid: {
    cycles: {
      opened: [1000],
      closed_at: [2000],
      side: ['long'],
      quantity: [0.1],
      entry_px: [100],
      exit_px: [110],
      commissions: [0.01],
      net_pnl: [0.99],
      entry_fill: [0],
      exit_fill: [3],
    },
    lots: {
      opened: [1500, 1600],
      closed_at: [null, 4000],
      side: ['long', 'short'],
      level: [2, 5],
      quantity: [0.1, 0.1],
      entry_px: [100, 120],
      exit_px: [90, 130],
      exit: ['open', 'liquidation'],
      commissions: [0.01, 0.02],
      net_pnl: [-1, -1.02],
      entry_fill: [1, 2],
      exit_fill: [null, 4],
    },
    summary: {
      grid_profit: 0.99,
      inventory_pnl: -1,
      grid_breakdown_check: 'ok',
      status: 'ok',
      reason: null,
      ...summary,
    },
  },
})

test('Pie-a: when the split does not add up, the rows stay, with a notice, and no total', () => {
  const reason = 'the parts add up to 1.00 USDC, not 2.00'
  const source = grid({
    grid_profit: NOT_AVAILABLE,
    inventory_pnl: NOT_AVAILABLE,
    grid_breakdown_check: `does not add up: ${reason}`,
    status: 'does not add up',
    reason,
  })
  for (const view of ['cycles', 'lots']) {
    assert.deepEqual(
      noticesOf(source, view).map((n) => n.text),
      [UNBALANCED],
    )
    const [total] = totalsOf(source, view)
    assert.equal(total.value, NOT_AVAILABLE)
    assert.equal(total.reason, reason)
  }
  // Las filas se siguen enseñando, normales.
  assert.equal(columnsOf('cycles', source.grid.cycles)[0].text(0), '1')
  // Con un filtro que no quita ninguna fila (Side = short en el caso del revisor, I1), la suma de
  // lo visible sería la entera que los totales no dan: tampoco hay cifra.
  const lots = { ...source.grid.lots, side: ['short', 'short'] }
  const all = filteredIndices(2, keepRow(lots, { side: 'short', exit: 'all' }))
  assert.deepEqual(all, [0, 1])
  assert.deepEqual(filteredLine(source, lots, all), {
    label: 'Filtered net PnL',
    help: 'trades:filtered',
    value: NOT_AVAILABLE,
    reason,
  })
  const unchecked = grid({ status: 'unchecked', reason: 'no levels' })
  assert.equal(filteredLine(unchecked, lots, [1]).value, NOT_AVAILABLE)
  // Cuadrando, la suma de lo que se ve, aparte.
  assert.equal(filteredLine(grid({}), lots, [1]).value, -1.02)
  // Cuadrando, ni aviso ni motivo, y la cifra del servidor.
  const ok = grid({})
  assert.deepEqual(noticesOf(ok, 'cycles'), [])
  assert.deepEqual(totalsOf(ok, 'cycles'), [
    { label: 'Grid profit', metric: 'grid_profit', value: 0.99, reason: null },
  ])
})

test('the forfeit line shows the raw figure, to subtract, hidden at 0, without one if unknown', () => {
  const liquidated = (forfeit, extra = {}) =>
    grid({ liquidation_loss: typeof forfeit === 'number' ? -3 : NOT_AVAILABLE, forfeit, ...extra })
  const line = (source) => totalsOf(source, 'lots').find((l) => l.help === 'trades:forfeit')
  // Tb-1-b: la cifra cruda, con el signo del cálculo (positiva si se queda margen), y el mismo
  // rótulo con los dos signos: filas liquidadas − forfeit = Liquidation loss.
  assert.deepEqual(line(liquidated(20)), {
    label: FORFEIT_LABEL,
    help: 'trades:forfeit',
    neutral: true,
    value: 20,
  })
  assert.deepEqual(line(liquidated(-10.5)), {
    label: FORFEIT_LABEL,
    help: 'trades:forfeit',
    neutral: true,
    value: -10.5,
  })
  // Las dos redacciones (Fr-1) dicen "liquidated rows": con "rows" a secas, la cuenta sería falsa
  // en cuanto la tabla trae una fila que no es de la liquidación.
  assert.ok(Object.values(FORFEIT_LABELS).includes(FORFEIT_LABEL))
  for (const label of Object.values(FORFEIT_LABELS)) assert.match(label, /liquidated rows/)
  assert.match(FORFEIT_LABELS.formula, /liquidated rows − forfeit = Liquidation loss/)
  // Fz-0-a: con 0, sin línea.
  assert.equal(line(liquidated(0)), undefined)
  assert.equal(forfeitLine(liquidated(0).grid.summary), null)
  // null: no se puede calcular; "not available": el reparto no cuadra. Sin cifra, con su motivo.
  const reason = 'cross liquidation took the whole account'
  const unknown = line(liquidated(null, { status: 'unchecked', reason }))
  assert.equal(unknown.label, FORFEIT_LABEL)
  assert.equal(unknown.value, NOT_AVAILABLE)
  assert.equal(unknown.reason, reason)
  const unbalanced = line(liquidated(NOT_AVAILABLE, { status: 'does not add up', reason: 'x' }))
  assert.equal(unbalanced.value, NOT_AVAILABLE)
  // Sin el verde ni el rojo de ganar y perder, con los dos signos; las demás líneas sí los llevan.
  assert.equal(totalToneOf(line(liquidated(20))), '')
  assert.equal(totalToneOf(line(liquidated(-10.5))), '')
  assert.equal(totalToneOf(unknown), 'unavailable')
  const [inventory, loss] = totalsOf(liquidated(20, { inventory_pnl: 4 }), 'lots')
  assert.deepEqual([totalToneOf(inventory), totalToneOf(loss)], ['pos', 'neg'])
  assert.equal(totalToneOf({ value: 0 }), '')
  // Sin liquidación, ni la línea ni la Liquidation loss.
  assert.deepEqual(
    totalsOf(grid({}), 'lots').map((l) => l.label),
    ['Inventory PnL'],
  )
  assert.deepEqual(
    totalsOf(liquidated(20), 'lots').map((l) => l.label),
    ['Inventory PnL', 'Liquidation loss', FORFEIT_LABEL],
  )
})

test('a split that could not be checked says so and why, not that it does not add up', () => {
  const reason = 'the cross liquidation took the whole account'
  const source = grid({
    status: 'unchecked',
    reason,
    liquidation_loss: NOT_AVAILABLE,
    forfeit: null,
  })
  for (const view of ['cycles', 'lots'])
    assert.deepEqual(noticesOf(source, view), [
      { text: `${UNCHECKED}: ${reason}`, help: 'trades:unchecked' },
    ])
})

test('a run that cannot be split says why, and has no rows', () => {
  const source = grid({ status: 'unchecked', reason: 'levels.parquet is missing' })
  source.grid.cycles = null
  source.grid.lots = null
  assert.deepEqual(
    noticesOf(source, 'cycles').map((n) => n.text),
    ['This run cannot be split: levels.parquet is missing'],
  )
  assert.equal(fillRefsOf(source, 'cycles', 0), null)
})

test('Fo-2-a: a liquidated grid opens in Unpaired lots, by what the server says', () => {
  // `summary` trae liquidation_loss solo si hubo liquidación, también sin cifra.
  assert.equal(firstViewOf(grid({ liquidation_loss: -760.2, forfeit: 87.18 })), 'lots')
  assert.equal(
    firstViewOf(grid({ liquidation_loss: NOT_AVAILABLE, forfeit: NOT_AVAILABLE })),
    'lots',
  )
  assert.equal(firstViewOf(grid({})), 'cycles')
  const positions = { kind: 'positions', table: {}, openPositions: 0, metrics: {} }
  assert.equal(firstViewOf(positions), 'positions')
})

test('Fo-3-b: the Run card link goes where the liquidation is, by the run metrics', () => {
  // Un grid que se deja repartir y uno que no (el Breakdown check sale igual), y uno que no es grid.
  assert.equal(liquidationViewOf({ grid_breakdown_check: 'ok', net_pnl: -760.2 }), 'lots')
  assert.equal(
    liquidationViewOf({ grid_breakdown_check: 'unchecked: levels.parquet is missing' }),
    'lots',
  )
  assert.equal(liquidationViewOf({ net_pnl: -175.4, funding: -0.25 }), 'positions')
})

test('Position history: open positions warn, and the totals are the run ones', () => {
  const positions = (openPositions) => ({
    kind: 'positions',
    table: { opened: [1, 5], closed_at: [3, null], side: ['long', 'short'], net_pnl: [2, -1] },
    openPositions,
    metrics: { net_pnl: 1.5, funding: -0.25 },
  })
  assert.deepEqual(
    noticesOf(positions(1), 'positions').map((n) => n.text),
    ['1 open position: the rows do not add up to Net PnL'],
  )
  assert.deepEqual(
    noticesOf(positions(2), 'positions').map((n) => n.text),
    ['2 open positions: the rows do not add up to Net PnL'],
  )
  assert.deepEqual(noticesOf(positions(0), 'positions'), [])
  assert.equal(noticesOf(positions(null), 'positions').length, 1)
  assert.deepEqual(
    totalsOf(positions(0), 'positions').map((l) => [l.label, l.value]),
    [
      ['Net PnL', 1.5],
      ['Net funding', -0.25],
    ],
  )
  // Liquidated, tras Side: al final quedaba fuera de la vista (M6).
  assert.deepEqual(
    columnsOf('positions', positions(0).table)
      .slice(0, 4)
      .map((c) => c.key),
    ['n', 'side', 'liquidated', 'opened'],
  )
  // Cada fila apunta a sus fills por su instante; lo abierto, sin cierre.
  assert.deepEqual(fillRefsOf(positions(0), 'positions', 0), { entry: { ts: 1 }, exit: { ts: 3 } })
  assert.deepEqual(fillRefsOf(positions(0), 'positions', 1), { entry: { ts: 5 }, exit: null })
})

test('filters keep side and exit kind, and the filtered sum is apart from the totals', () => {
  const { lots } = grid({}).grid
  const shorts = filteredIndices(2, keepRow(lots, { side: 'short', exit: 'all' }))
  assert.deepEqual(shorts, [1])
  assert.deepEqual(filteredIndices(2, keepRow(lots, { side: 'all', exit: 'open' })), [0])
  assert.equal(filteredNet(lots, [0, 1]), -2.02)
  assert.equal(filteredNet({ net_pnl: [1, null] }, [0, 1]), null)
  // En un grid, cada fila apunta a sus fills por su posición en fills.parquet.
  assert.deepEqual(fillRefsOf(grid({}), 'lots', 0), { entry: { fill: 1 }, exit: null })
  assert.deepEqual(fillRefsOf(grid({}), 'cycles', 0), { entry: { fill: 0 }, exit: { fill: 3 } })
})

test('the Exit kind filter offers the known exits in order, and any new one after them', () => {
  // La lista de la web es la de grid_pnl.py: si allí cambia, aquí se ve.
  const python = readFileSync(
    new URL('../../src/cayiforge/backtest/grid_pnl.py', import.meta.url),
    'utf8',
  )
  const line = /^STOP, END_OF_DATA, LIQUIDATION, OPEN = (.+)$/m.exec(python)?.[1]
  assert.ok(line, 'grid_pnl.py no longer declares STOP, END_OF_DATA, LIQUIDATION, OPEN')
  assert.deepEqual(JSON.parse(`[${line}]`), LOT_EXITS)
  // Solo las que hay, en ese orden, y una que el servidor añada sale detrás (M8).
  assert.deepEqual(exitKinds({ exit: ['open', 'stop', 'open'] }), ['stop', 'open'])
  assert.deepEqual(exitKinds({ exit: ['margin call', 'open', 'stop'] }), [
    'stop',
    'open',
    'margin call',
  ])
  assert.deepEqual(exitKinds({}), [])
})
