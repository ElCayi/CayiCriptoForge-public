// El panel, llamado desde Python: las pruebas de la API (tests/test_panel_parity.py) le pasan lo
// mismo que manda la API y comparan lo que el panel calcula en el navegador con lo que da la API
// para un agente. Así, si los dos cálculos se separan, check.sh se pone en rojo. No es un test
// (no acaba en .test.mjs): lo lanza pytest.
//
//   node web/test/probe.mjs < pregunta.json > respuesta.json
//
// La pregunta, un objeto JSON con `ask` y sus datos:
// - "studies": `candles` y `warmup` de /chart y `settings` (lo que cambie de DEFAULT_SETTINGS de
//   studies.ts; vacío, los de fábrica). Da cada línea de los indicadores que se copian (Alt+C),
//   por su nombre, con un valor por vela.
// - "reconstructed": `tf`, `times` (las aperturas de las velas), `minutes` (`reconstructed` de
//   /chart) y `executionBar`. Da las velas que se marcan como reconstruidas.
// - "trades": `source` (la de tradesmodel.ts), `view` (null: la de fábrica) y `filters`. Da las
//   vistas, la elegida, la duración de cada fila, los totales, los avisos, las filas que deja el
//   filtro y, si filtra, "Filtered net PnL"; y qué ofrecen sus filtros (`offered`).

import { readFileSync } from 'node:fs'
import './src-imports.mjs'

const { configOf, copiedName, DEFAULT_SETTINGS, studiesOf } = await import('../src/studies.ts')
const { reconstructedCandles } = await import('../src/shown.ts')
const { filteredIndices } = await import('../src/vtable.ts')
const trades = await import('../src/tradesmodel.ts')

/** Las líneas de los indicadores que copia el panel, por su nombre ("BB 20 2.0 middle"). */
function studies({ candles, warmup, settings }) {
  const rows = candles.time.map((time, i) => ({
    time,
    open: candles.open[i],
    high: candles.high[i],
    low: candles.low[i],
    close: candles.close[i],
    volume: candles.volume[i],
  }))
  const config = configOf({ ...DEFAULT_SETTINGS, ...settings })
  const out = {}
  for (const { copied, lines } of studiesOf(rows, config, warmup))
    if (copied !== null)
      for (const { name, values } of lines) out[copiedName(copied, name)] = values
  return out
}

/** Lo que enseña el panel de trades de `source` en la vista `view` con `filters`. */
function tradesView({ source, view, filters }) {
  const shown = view ?? trades.firstViewOf(source)
  const table = trades.tableOf(source, shown)
  const durationColumn = table && trades.columnsOf(shown, table).find((c) => c.key === 'duration')
  const all = [...Array(trades.rowCount(table)).keys()]
  const kept = table ? filteredIndices(all.length, trades.keepRow(table, filters)) : []
  return {
    views: trades.viewsOf(source),
    view: shown,
    duration: durationColumn ? all.map((i) => durationColumn.sort(i)) : null,
    totals: trades.totalsOf(source, shown),
    notices: trades.noticesOf(source, shown).map((n) => n.text),
    kept,
    filtered: table && trades.isFiltered(filters) ? trades.filteredLine(source, table, kept) : null,
    // Lo que ofrecen sus filtros (filterControls de trades.ts): sin tabla, ninguno; Side, siempre;
    // Exit kind, si la tabla lo tiene, con los que hay.
    offered: {
      side: table ? ['all', 'long', 'short'] : ['all'],
      exit: table?.exit ? ['all', ...trades.exitKinds(table)] : ['all'],
    },
  }
}

const ask = JSON.parse(readFileSync(0, 'utf8'))
const answers = {
  studies,
  reconstructed: ({ tf, times, minutes, executionBar }) => [
    ...reconstructedCandles(tf, times, minutes, executionBar ?? undefined),
  ],
  trades: tradesView,
}
process.stdout.write(JSON.stringify(answers[ask.ask](ask)))
