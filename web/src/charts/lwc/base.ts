// Lo común a todos los gráficos de Lightweight Charts: crearlos con el tema y los controles del
// panel, y pasar tiempos y formatos de charts/index.ts a los de la librería.

import {
  ColorType,
  CrosshairMode,
  createChart,
  type IChartApi,
  type ISeriesApi,
  MismatchDirection,
  type MouseEventParams,
  PriceScaleMode,
  type SeriesType,
  type Time,
  type UTCTimestamp,
} from 'lightweight-charts'
import { formatSeconds } from '../../format'
import { COLORS } from '../../theme'
import type { ValueFormat } from '../index'
import { LIBRARY_MARGINS } from './margins'

export const toTime = (seconds: number) => seconds as UTCTimestamp
export const priceFormat = ({ format, step }: ValueFormat) =>
  ({ type: 'custom', formatter: format, minMove: step }) as const
export { LOWER_PANE_HEIGHT } from '../panes'
export const crosshairTime = (p: MouseEventParams) =>
  p.time === undefined ? null : (p.time as number)

/** Pone en lineal y con `margins` (de fábrica, los de la librería) la escala de la derecha del
 *  panel de `series`, uno de debajo del principal. Un panel nuevo toma las opciones de la escala
 *  del principal, también LOG y sus márgenes (la librería las guarda como las del gráfico), y el
 *  botón LOG solo toca el principal: sin esto, saldría en log o en lineal según estuviera LOG al
 *  crearse, y con los márgenes pequeños del precio (PRICE_MARGINS) su línea pisaría su leyenda. */
export function lowerPaneScale(series: ISeriesApi<SeriesType>, margins = LIBRARY_MARGINS) {
  series.priceScale().applyOptions({ mode: PriceScaleMode.Normal, scaleMargins: margins })
}

/** Si `series` tiene algún valor desde el borde izquierdo de la vista: sin ninguno (el panel
 *  cerrado, la vista más allá de los datos o una línea aún sin valores, como una EMA con menos
 *  velas que su periodo), su escala de precios no tiene primer valor (5.2.1) y no sirve para pasar
 *  de precios a píxeles: priceToCoordinate da null y setCrosshairPosition falla. */
export function anyVisible(chart: IChartApi, series: ISeriesApi<SeriesType>): boolean {
  const range = chart.timeScale().getVisibleLogicalRange()
  return (
    range !== null &&
    chart.timeScale().width() > 0 &&
    series.dataByIndex(Math.floor(range.from), MismatchDirection.NearestRight) !== null
  )
}

export function newChart(): { chart: IChartApi; element: HTMLElement } {
  const element = document.createElement('div')
  const chart = createChart(element, {
    autoSize: true,
    layout: {
      background: { type: ColorType.Solid, color: COLORS.background },
      textColor: COLORS.text,
      panes: { separatorColor: COLORS.border },
    },
    grid: { vertLines: { color: COLORS.grid }, horzLines: { color: COLORS.grid } },
    crosshair: {
      mode: CrosshairMode.Normal,
      // Sus etiquetas de los ejes, del color del fondo: la librería las da fijas, en #131722.
      vertLine: { labelBackgroundColor: COLORS.background },
      horzLine: { labelBackgroundColor: COLORS.background },
    },
    // Fechas del eje de tiempo en inglés, como el resto de la interfaz; sin esto, la librería usa
    // el idioma del navegador. La de la cruz, como la leyenda, con el día de la semana.
    localization: { locale: 'en-US', timeFormatter: (time: Time) => formatSeconds(time as number) },
    // minBarSpacing pequeño: reiniciar enseña el run entero aunque sean decenas de miles de velas.
    // Con tantas, enableConflation fusiona las que caen en un mismo píxel (de las velas guarda el
    // máximo y el mínimo): sin ella, cada fotograma tarda varias veces más. Una línea fusionada pone
    // en la x de la primera vela de cada grupo su extremo más lejano del cierre, y la cruz y la
    // etiqueta del eje, el valor real: el punto puede quedar fuera de la línea. Es cosmético, y
    // enseña los picos y las caídas en vez de esconderlos. Las líneas que no deben fusionarse lo
    // dicen al crearse (line.ts).
    timeScale: {
      timeVisible: true,
      secondsVisible: false,
      borderColor: COLORS.border,
      minBarSpacing: 0.01,
      enableConflation: true,
    },
    // Ancho fijo del eje: los gráficos apilados tienen el mismo ancho útil y sus tiempos
    // quedan uno encima del otro. 82 px es lo que pide una etiqueta de seis cifras ("126,000.00",
    // y hasta 999,999.99: las cifras de la fuente miden igual); con 80, el eje crecía con BTC sobre
    // 100.000 $ y la librería solo lo encogía al cambiar una opción (P2 de revisor-9).
    rightPriceScale: { borderColor: COLORS.border, minimumWidth: 82 },
    // La rueda la atiende wheel(): la librería amplía en el cursor y no deja fijar el borde.
    handleScale: { mouseWheel: false },
    handleScroll: { mouseWheel: false },
  })
  return { chart, element }
}
