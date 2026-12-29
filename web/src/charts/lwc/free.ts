// La vista libre (Alt+rueda, Alt+arrastre): mover los precios de un panel sin perder la escala
// que tenía, y el rodeo para fijar precios en log con la librería (setPrices).

import {
  type IChartApi,
  type IPriceScaleApi,
  type IRange,
  type ISeriesApi,
  PriceScaleMode,
  type SeriesType,
} from 'lightweight-charts'
import { anyVisible } from './base'

/** Un panel de un gráfico: su posición, una de sus series para pasar de píxeles a precios y su
 *  borde de arriba en la página. */
export interface PaneAt {
  index: number
  series: ISeriesApi<SeriesType>
  top: number
}

/** El panel bajo la altura `clientY` de la página, si tiene alguna serie con valores a la vista
 *  en su escala de la derecha, la que se mueve (el volumen, en su propio panel, también). No vale
 *  cualquiera: la primera del panel del precio es una EMA, vacía si hay menos velas que su
 *  periodo. */
export function paneAt(chart: IChartApi, clientY: number): PaneAt | null {
  for (const pane of chart.panes()) {
    const rect = pane.getHTMLElement()?.getBoundingClientRect()
    const series = pane
      .getSeries()
      .find((s) => (s.options().priceScaleId ?? 'right') === 'right' && anyVisible(chart, s))
    if (rect && series && clientY >= rect.top && clientY < rect.bottom)
      return { index: pane.paneIndex(), series, top: rect.top }
  }
  return null
}

/** En log, lo más bajo que se deja ver: cerca de 10^-d (abajo) la fórmula de la librería deja de
 *  ser logarítmica y da precios negativos. Ningún precio de este panel se acerca. */
const LOG_FLOOR = 1e-3

/** Fija los precios visibles de una escala, quitándole AUTO. Solo modos normal y log (el panel
 *  no usa Percentage ni IndexedTo100). En log, nada por debajo de LOG_FLOOR: ahí no hace nada.
 *
 *  En log, setVisibleRange de la librería (5.2.1) toma los valores como si ya fueran sus
 *  logaritmos internos (toLog: log10(|p| + 10^-d) + d), aunque getVisibleRange los da en precios.
 *  Su desplazamiento d sale de la última autoescala (logFormulaForPriceRange: 4, o más si aquel
 *  rango medía menos de 1) y se queda así con la escala manual, así que se averigua con una sonda:
 *  [0, 20] interno se lee como [0, 10^(20-d)]. Si aun así no da los precios pedidos (la librería
 *  arregló su fallo o cambió la fórmula), vuelve a AUTO y lo avisa en la consola, que la prueba
 *  del navegador cuenta como fallo. Devuelve si los puso. */
export function setPrices(scale: IPriceScaleApi, range: IRange<number>): boolean {
  if (scale.options().mode !== PriceScaleMode.Logarithmic) {
    scale.setVisibleRange(range)
    return true
  }
  if (range.from < LOG_FLOOR) return false
  scale.setVisibleRange({ from: 0, to: 20 })
  const probe = scale.getVisibleRange()?.to ?? 0
  const offset = 20 - Math.round(Math.log10(probe))
  const toLog = (price: number) => Math.log10(price + 10 ** -offset) + offset
  scale.setVisibleRange({ from: toLog(range.from), to: toLog(range.to) })
  const got = scale.getVisibleRange()
  // getVisibleRange redondea al minMove; una fórmula equivocada falla por órdenes de magnitud.
  const near = (a: number, b: number) =>
    Math.abs(a - b) <= Math.max(0.01 * (range.to - range.from), 1e-4 * Math.abs(b))
  if (got && near(got.from, range.from) && near(got.to, range.to)) return true
  scale.applyOptions({ autoScale: true })
  console.warn('setPrices: the log scale did not take the prices; back to AUTO', range, got)
  return false
}

/** Los precios visibles de cada panel de un gráfico, sin el redondeo de la librería: en log,
 *  getVisibleRange los redondea al minMove (5.2.1), y partir de ahí atasca los gestos pequeños
 *  (con la equity casi plana, Alt+rueda deja de ampliar y Alt+arrastre no se mueve). Se recuerda
 *  el último rango que se puso y se usa mientras la librería siga leyendo lo mismo que leyó tras
 *  ponerlo. */
export function createPrices(chart: IChartApi) {
  const exact = new Map<number, { put: IRange<number>; read: IRange<number> }>()
  const scaleOf = (pane: number) => chart.panes()[pane].priceScale('right')
  const same = (a: IRange<number>, b: IRange<number>) => a.from === b.from && a.to === b.to
  return {
    get: (pane: number): IRange<number> | null => {
      const read = scaleOf(pane).getVisibleRange()
      const known = exact.get(pane)
      return known && read && same(known.read, read) ? known.put : read
    },
    set: (pane: number, range: IRange<number>) => {
      const scale = scaleOf(pane)
      if (!setPrices(scale, range)) return
      const read = scale.getVisibleRange()
      if (read) exact.set(pane, { put: range, read })
    },
  }
}

export type Prices = ReturnType<typeof createPrices>

/** Mueve la escala de precios de un panel llevando sus bordes de arriba y de abajo al píxel que
 *  diga `edge`. La conversión es la de la propia escala, así que vale igual en log que en lineal
 *  (old-research hacía las cuentas en precios, que en log deforman). */
export function movePrices(prices: Prices, pane: PaneAt, edge: (y: number) => number) {
  const r = prices.get(pane.index)
  const top = r && pane.series.priceToCoordinate(r.to)
  const bottom = r && pane.series.priceToCoordinate(r.from)
  if (top === null || bottom === null) return
  const to = pane.series.coordinateToPrice(edge(top))
  const from = pane.series.coordinateToPrice(edge(bottom))
  if (to !== null && from !== null && to > from) prices.set(pane.index, { from, to })
}

/** La escala de precios de cada panel antes de la vista libre, para devolverla al salir.
 *  `changed` avisa de que la vista libre empezó o acabó. */
export function createFreeView(chart: IChartApi, prices: Prices, changed: () => void) {
  let before: { auto: boolean; range: IRange<number> | null }[] | null = null
  return {
    active: () => before !== null,
    /** Guarda la escala de cada panel, si no estaba ya en la vista libre. */
    enter: () => {
      if (before) return
      before = chart.panes().map((pane, i) => ({
        auto: pane.priceScale('right').options().autoScale,
        range: prices.get(i),
      }))
      changed()
    },
    /** Sale de la vista libre; con `restore`, devuelve las escalas de antes. */
    leave: (restore: boolean) => {
      if (!before) return
      const saved = before
      before = null
      if (restore)
        chart.panes().forEach((pane, i) => {
          const { auto, range } = saved[i] ?? { auto: true, range: null }
          if (auto || !range) pane.priceScale('right').applyOptions({ autoScale: true })
          else prices.set(i, range)
        })
      changed()
    },
    /** Olvida la escala guardada sin tocar la de ahora ni avisar: quien llama pone otra. */
    forget: () => {
      before = null
    },
  }
}
