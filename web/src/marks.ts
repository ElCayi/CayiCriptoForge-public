// Las marcas del run sobre el gráfico (`events` de /chart, panel/events.py): dónde lo liquidaron,
// dónde se paró el grid y su cierre al acabar los datos. Qué dice cada una, en la leyenda, en lo
// que se copia y en su pastilla, y dónde va. Datos y nada más, sin DOM (el nombre de cada motivo de
// parada lo pasa quien llama, de /api/help): el dibujo, en charts/lwc/marks.ts.

import type { ChartEvent } from './api'
import type { RunMark } from './charts'
import { formatNumber } from './format'
import { COLORS } from './theme'

const PRICE_SPEC = { unit: '', scale: 1, decimals: 2 }
const USDC = { unit: 'USDC', scale: 1, decimals: 2 }

/** Si `e` es la parada del grid, y no el cierre de una orden suya posterior: lo dice el servidor
 *  (`first`), nunca una regla de aquí. Hoy la estrategia cierra con una sola orden. */
const isStop = (e: ChartEvent) => e.kind === 'stop' && e.first === true

/** La pastilla de cada marca: corta, para no ensuciar el gráfico. */
export const MARK_LABELS = { liquidation: 'LIQ', stop: 'STOP', stopClose: 'STOP CLOSE' }
/** El texto del cierre por fin de datos, en su vela (Mk-2-a): no es una señal. */
export const END_TEXT = 'end of data'

/** El nombre de un motivo de parada ("Out of range") por su código de STOP_REASONS, o null. */
export type ReasonLabel = (code: string) => string | null

/** Lo que dice la marca `e` de `events` en la leyenda y en lo que se copia, en una línea:
 *  - la liquidación, "Liquidated (market) at 9,792.08 (candle price, not mark)" (o "backstop",
 *    con lo de los 2/3 del margen de mantenimiento), y en un grid su Liquidation loss, rotulada
 *    por el signo del forfeit, nunca por `backstop`;
 *  - la parada del grid, "Grid stopped: Out of range" (el motivo, con `reasonLabel`, y su
 *    detalle) y, si cerró posición, a qué precio; una orden suya posterior, "Stop close at …";
 *  - el cierre por fin de datos, que no es una señal. */
export function markText(e: ChartEvent, reasonLabel: ReasonLabel = () => null): string {
  const at = atText(e)
  if (e.kind === 'liquidation') {
    const backstop =
      e.backstop === true ? ', taken at 2/3 of maintenance margin (pessimistic assumption)' : ''
    return `${liquidatedText(e)} (candle price, not mark)${backstop}${lossText(e)}`
  }
  if (e.kind === 'stop') {
    if (!isStop(e)) return `Stop close${at}`
    const reason = e.reason ? (reasonLabel(e.reason) ?? e.reason) : null
    const why = reason ? `: ${reason}${e.detail ? ` (${e.detail})` : ''}` : ''
    return `Grid stopped${why}${e.price === null ? ', no position to close' : `, closed${at}`}`
  }
  return `End of data: the run closed its position${at} (not a signal)`
}

/** " at 92,841.99", el precio de la marca; vacío sin él. */
const atText = (e: ChartEvent) =>
  e.price === null ? '' : ` at ${formatNumber(e.price, PRICE_SPEC)}`

/** "Liquidated (backstop) at 92,841.99": cómo y a qué precio; sin "(…)" en un run antiguo, que no
 *  guardó si fue backstop. */
function liquidatedText(e: ChartEvent): string {
  const how = e.backstop === true ? ' (backstop)' : e.backstop === false ? ' (market)' : ''
  return `Liquidated${how}${atText(e)}`
}

/** La línea de arriba de la ficha del Run, sin su enlace a Trades (Fo-3-b, Cayi, 2026-11-26: no
 *  encontraba el forfeit); null si el run no se liquidó. Sale de la marca `liquidation` de
 *  `events`, que da el servidor, nunca de sumar filas: "Liquidated (backstop) at 92,841.99 ·
 *  Liquidation loss -760.20 USDC (margin left not returned, forfeit +87.18)". Sin cifra del
 *  forfeit, "forfeit not available" y su motivo (`forfeit_reason`), como en Trades (Fz-0-a); con
 *  0, también se dice. Fuera de un grid, que no tiene reparto, solo cómo y a qué precio. */
export function liquidationLine(events: ChartEvent[]): string | null {
  const e = events.find((m) => m.kind === 'liquidation')
  if (!e) return null
  const loss = e.liquidation_loss
  if (loss === null || loss === undefined) return liquidatedText(e)
  const shown = typeof loss === 'number' ? formatNumber(loss, USDC, true) : loss
  const forfeit = e.forfeit
  // Sin motivo, el mismo respaldo que Trades (forfeitLine, Fz-0-a).
  const reason = forfeit === null ? (e.forfeit_reason ?? 'it cannot be computed') : e.forfeit_reason
  const why =
    typeof forfeit === 'number'
      ? `${forfeitMeaning(forfeit)}, forfeit ${forfeitAmount(forfeit)}`
      : `forfeit not available${reason ? `: ${reason}` : ''}`
  return `${liquidatedText(e)} · Liquidation loss ${shown} (${why})`
}

/** " · Liquidation loss -760.20 USDC: margin left not returned (forfeit +87.18)": la de un grid,
 *  con lo que pasó según el signo del forfeit (docs/backtest.md); vacío fuera de un grid (null). */
function lossText(e: ChartEvent): string {
  const loss = e.liquidation_loss
  if (loss === null || loss === undefined) return ''
  if (typeof loss !== 'number') return ` · Liquidation loss ${loss}`
  const forfeit = typeof e.forfeit === 'number' ? e.forfeit : null
  const meaning =
    forfeit === null ? '' : `: ${forfeitMeaning(forfeit)} (forfeit ${forfeitAmount(forfeit)})`
  return ` · Liquidation loss ${formatNumber(loss, USDC, true)}${meaning}`
}

/** Qué pasó con el margen según el signo del forfeit, nunca según `backstop`:
 *  positivo, la liquidación se queda lo que quedaba del margen; negativo, la pérdida
 *  pasaba del margen y se topa en él; 0, a mercado, no se queda nada más. El signo es el de la
 *  cifra que se enseña, con dos decimales: uno que redondea a 0.00 lleva el texto del 0, para no
 *  contradecirla (la cifra sigue cruda, Tb-1-b). */
export function forfeitMeaning(forfeit: number): string {
  if (Math.abs(forfeit) < 0.005) return 'no margin taken beyond the closed rows'
  return forfeit > 0 ? 'margin left not returned' : 'loss capped at the margin'
}

/** La cifra del forfeit, cruda y con el signo del cálculo (Tb-1-b): "+87.18", "-12.34" y "0". */
export const forfeitAmount = (forfeit: number): string =>
  forfeit === 0 ? '0' : formatNumber(forfeit, PRICE_SPEC, true)

/** Lo que se dibuja de `events`, en el orden en que llegan: la pastilla de la liquidación y la de
 *  la parada, el texto del fin de datos y, de cada marca con fills, su lado (la pastilla va al
 *  otro lado de su triángulo, lejos de la vela). `sideOfFill`, el lado de cada fill por su
 *  posición en fills.parquet. */
export function runMarks(
  events: ChartEvent[],
  sideOfFill: (fill: number) => 'buy' | 'sell' | undefined,
): RunMark[] {
  return events.map((e) => {
    const side = e.fill === null ? undefined : sideOfFill(e.fill)
    const base = { time: e.time, price: e.price, side: side ?? null }
    if (e.kind === 'liquidation')
      return { ...base, text: MARK_LABELS.liquidation, color: COLORS.markLiq, boxed: true }
    if (e.kind === 'stop')
      return {
        ...base,
        text: isStop(e) ? MARK_LABELS.stop : MARK_LABELS.stopClose,
        color: COLORS.markStop,
        boxed: true,
      }
    return { ...base, text: END_TEXT, color: COLORS.markEnd, boxed: false }
  })
}

/** Qué marcas hay en `events`, sin repetir y en su orden, por lo que dicen en el gráfico: "LIQ",
 *  "STOP", "end of data" (la fila "Marks" de la leyenda). */
export const markKinds = (events: ChartEvent[]): string[] => [
  ...new Set(
    events.map((e) =>
      e.kind === 'liquidation'
        ? MARK_LABELS.liquidation
        : e.kind === 'stop'
          ? MARK_LABELS.stop
          : END_TEXT,
    ),
  ),
]

/** Las velas con la raya vertical del stop (Mk-1-b): solo la de la parada, no las de sus cierres
 *  posteriores. */
export const stopTimes = (events: ChartEvent[]): number[] =>
  events.filter(isStop).map((e) => e.time)

/** Los fills de la liquidación, que llevan su triángulo con contorno. */
export const liquidationFills = (events: ChartEvent[]): Set<number> =>
  new Set(events.flatMap((e) => (e.kind === 'liquidation' ? e.fills : [])))
