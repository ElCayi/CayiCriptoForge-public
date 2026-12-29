// Lo que comparten las dos primitivas de perfiles sobre el precio, la del TPO (tpo.ts) y la del
// perfil de volumen (vprofile.ts): juntar los rectángulos por color para pintarlos de una vez, las
// bandas discontinuas de un perfil incompleto, el precio de cada píxel de alto, los POC prolongados
// y el aviso de las filas a la vista para la leyenda.

import type { IPrimitivePaneRenderer, ISeriesApi } from 'lightweight-charts'
import type { TpoPocLine } from '../index'

/** Los trazos de la banda de un perfil incompleto, en px CSS: lleno y hueco. */
const DASH = [6, 4]

/** Los rectángulos de cada color, en px del lienzo: x, y, ancho, alto, seguidos. */
export type Rects = Map<string, number[]>

/** Cómo se pasa de tiempo y precio a píxeles en un pintado. Los px del lienzo son los px CSS por
 *  `hr` (de ancho) y `vr` (de alto), la densidad de la pantalla. */
export interface PaneGeometry {
  series: ISeriesApi<'Candlestick'>
  hr: number
  vr: number
  /** El ancho y el alto del panel, en px CSS. */
  width: number
  height: number
  /** Dónde cae el instante `t` en el eje de las velas, en px CSS (NaN, fuera de él). */
  xOf(t: number): number
}

/** El pintor de una primitiva: `paint` recibe el lienzo, su tamaño y su densidad (`hr`, `vr`). */
export const bitmapRenderer = (
  paint: (
    ctx: CanvasRenderingContext2D,
    bitmap: { width: number; height: number },
    hr: number,
    vr: number,
  ) => void,
): IPrimitivePaneRenderer => ({
  draw: (target) =>
    target.useBitmapCoordinateSpace(
      ({ context, bitmapSize, horizontalPixelRatio, verticalPixelRatio }) =>
        paint(context, bitmapSize, horizontalPixelRatio, verticalPixelRatio),
    ),
})

/** El precio del borde de arriba de cada píxel de alto de un lienzo de `bitmapHeight` px (y del
 *  de abajo del último); NaN donde la escala no lo da. */
export const pixelPricesOf = (
  series: ISeriesApi<'Candlestick'>,
  bitmapHeight: number,
  vr: number,
): Float64Array =>
  Float64Array.from({ length: bitmapHeight + 1 }, (_, y) =>
    Number(series.coordinateToPrice(y / vr) ?? Number.NaN),
  )

/** Añade a `fills` un rectángulo de `color`, en px del lienzo. */
export function addRect(fills: Rects, color: string, x: number, y: number, w: number, h: number) {
  let list = fills.get(color)
  if (!list) {
    list = []
    fills.set(color, list)
  }
  list.push(x, y, w, h)
}

/** Rellena de `color` los rectángulos de `list` (x, y, ancho, alto, seguidos), de una vez. */
export function fillRects(ctx: CanvasRenderingContext2D, color: string, list: number[]) {
  ctx.fillStyle = color
  ctx.beginPath()
  for (let i = 0; i < list.length; i += 4) ctx.rect(list[i], list[i + 1], list[i + 2], list[i + 3])
  ctx.fill()
}

/** Una banda discontinua de `x0` a `x1`, de `y` a `y + h` (px del lienzo), en el color que tenga
 *  puesto `ctx`: la de un perfil incompleto. */
export function fillDashed(
  ctx: CanvasRenderingContext2D,
  x0: number,
  x1: number,
  y: number,
  h: number,
  hr: number,
) {
  const [on, off] = DASH.map((d) => Math.round(d * hr))
  for (let x = x0; x < x1; x += on + off) ctx.fillRect(x, y, Math.min(on, x1 - x), h)
}

/** Añade a `fills` los POC prolongados, en `color`, hasta la vela que los pisa o, desnudos, hasta
 *  el borde derecho: una línea en mitad de su fila. Da cuántos se ven. */
export function addPocLines(
  pocs: readonly TpoPocLine[],
  color: string,
  view: PaneGeometry,
  fills: Rects,
): number {
  const line = Math.max(1, Math.round(view.vr))
  let seen = 0
  for (const poc of pocs) {
    const x0 = view.xOf(poc.from)
    const x1 = poc.to === null ? view.width : view.xOf(poc.to)
    if (x1 < 0 || x0 > view.width || x1 <= x0) continue
    const y = view.series.priceToCoordinate(poc.price + poc.row / 2)
    if (y === null || y < 0 || y > view.height) continue
    seen++
    const left = Math.round(x0 * view.hr)
    const top = Math.round(y * view.vr - line / 2)
    addRect(fills, color, left, top, Math.round(x1 * view.hr) - left, line)
  }
  return seen
}

/** Avisa a quien escuche de las filas (en $) de los perfiles a la vista, solo si cambiaron, y
 *  fuera del pintado: la leyenda toca el DOM. */
export function rowsReporter() {
  const listeners: ((rows: number[]) => void)[] = []
  let last = ''
  return {
    listen: (cb: (rows: number[]) => void) => {
      listeners.push(cb)
    },
    /** Las filas de los perfiles de `seen` (las de todos, `profiles`, si no se ve ninguno), de
     *  menor a mayor. Da las que avisa. */
    report: (seen: Set<number>, profiles: readonly { row: number }[]): number[] => {
      const rows = [...new Set(seen.size ? [...seen] : profiles.map((p) => p.row))].sort(
        (a, b) => a - b,
      )
      const key = rows.join()
      if (key !== last) {
        last = key
        queueMicrotask(() => {
          for (const cb of listeners) cb(rows)
        })
      }
      return rows
    },
    /** Que el siguiente aviso salga aunque traiga las mismas filas: un perfil nuevo trae las de
     *  todos sus perfiles, y el primer pintado tiene que decir las de los que se ven. */
    reset: () => {
      last = ''
    },
  }
}
