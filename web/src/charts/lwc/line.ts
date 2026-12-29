// El gráfico de líneas: la curva de equity y lo que va debajo, cada columna en su panel.

import { type ISeriesApi, LineSeries, LineStyle } from 'lightweight-charts'
import type { Line, LineChart } from '../index'
import { lowerPaneScale, newChart, priceFormat, toTime } from './base'
import { gappedConflation, gappedPoints } from './gapped'
import { timeChart } from './timechart'

export function createLineChart(): LineChart {
  const { chart, element } = newChart()
  // Los paneles apilados recortan cada uno la marca de su borde, y la del de arriba pisaba la del
  // de abajo: sin las que no caben enteras. En el de precio no, que perdería el 2.00 del %B.
  chart.applyOptions({ rightPriceScale: { entireTextOnly: true } })
  let series: ISeriesApi<'Line'>[] = []
  let index = new Map<number, number>()
  let lines: Line[] = []

  const base = timeChart(chart, element, (time) => {
    const i = index.get(time)
    const value = i === undefined ? null : lines[0]?.values[i]
    return value === null || value === undefined ? null : { series: series[0], value }
  })
  return {
    ...base,
    setData: (times, newLines) => {
      // De abajo arriba: un panel que se queda vacío desaparece (si no es el único), y si fuera el
      // principal, el de debajo ocuparía su sitio con su escala, en lineal, y se perdería LOG.
      const paneOf = (s: ISeriesApi<'Line'>) => s.getPane().paneIndex()
      for (const s of series.toSorted((a, b) => paneOf(b) - paneOf(a))) base.removeSeries(s)
      lines = newLines
      index = new Map(times.map((time, i) => [time, i]))
      series = lines.map((line) => {
        const s = chart.addSeries(
          LineSeries,
          {
            color: line.color,
            lineWidth: line.pane === 0 && !line.reference ? 2 : 1,
            lineStyle: line.reference ? LineStyle.Dashed : LineStyle.Solid,
            ...(line.reference && { autoscaleInfoProvider: () => null }),
            title: line.title,
            priceFormat: priceFormat(line.format),
            // Una columna `unfused` (ver Line), o con un hueco (liq_distance, vacía sin posición),
            // no se fusiona nunca.
            conflationThresholdFactor: gappedConflation(line.values, { unfused: line.unfused }),
            // La etiqueta del eje toma el color de la raya del último valor (`priceLineColor`):
            // con otro, esa raya se esconde y se pinta aparte, en el de la línea.
            ...(line.labelColor && { priceLineColor: line.labelColor, priceLineVisible: false }),
          },
          line.pane,
        )
        if (line.pane > 0) lowerPaneScale(s)
        s.setData(gappedPoints(times.map(toTime), line.values))
        // La raya del último valor, como la de la librería (discontinua, de 1 px, al valor de la
        // última vela con datos, aunque no se vea), sin su etiqueta: esa la pone la serie.
        const last = line.values.findLast((v) => v !== null)
        if (line.labelColor && last !== undefined && last !== null) {
          s.createPriceLine({
            price: last,
            color: line.color,
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: false,
          })
        }
        return s
      })
      // Las rayas y la franja, en la primera serie de cada panel: así ocupan el alto de todos.
      series.forEach((s, i) => {
        if (lines.findIndex((l) => l.pane === lines[i].pane) === i) base.drawOverlays(s)
      })
      base.defaultPaneHeights()
    },
    conflationFactors: () => series.map((s) => s.options().conflationThresholdFactor),
    paneModes: () => chart.panes().map((p) => p.priceScale('right').options().mode),
    onValues: (cb) =>
      base.onTime((time) => {
        const i = time === null ? undefined : index.get(time)
        cb(i === undefined ? null : lines.map((line) => line.values[i]), time)
      }),
  }
}
