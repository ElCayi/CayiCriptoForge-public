// Lo puro del dibujo del TPO (lwc/tpo.ts): letras, cuándo caben, el ancho de las celdas y las celdas
// de cada fila. Sin la librería, para que las pruebas de node lo importen. Dónde cae un instante en
// el eje de las velas, con sus huecos, lo dice timeaxis.ts.

import type { TpoProfile } from './index'

/** Las letras de los tramos de 30 min de un día, de la A (00:00 UTC) en adelante: mayúsculas y
 *  luego minúsculas, sin la O ni la o, que quedan para la apertura. Solo
 *  en los perfiles de día (`showsLetters`). */
export const LETTERS = 'ABCDEFGHIJKLMNPQRSTUVWXYZabcdefghijklmnpqrstuvwxyz'
export const OPEN_MARK = 'O'
export const CLOSE_MARK = '#'
/** Los tramos de 30 min de un día. */
export const DAY_SLOTS = 48

/** La letra del tramo `slot` (0, el primero del periodo, que abre a las 00:00 UTC). */
export const letterOf = (slot: number): string => LETTERS[slot % DAY_SLOTS]

/** Letras con filas de 9 px o más y celdas de 8 px o más; si no, bloques. Los umbrales de la
 *  maqueta que vio Cayi: con una fila de 9 px, la letra ya mide 7 px (`FONT_SHARE`). */
export const LETTERS_FROM = { row: 9, cell: 8 }
/** La letra, monoespaciada, al 80 % del alto de su fila, para que no toque la de arriba ni la
 *  de abajo, y de 13 px como mucho (los dos, de la maqueta). */
export const FONT_SHARE = 0.8
export const MAX_FONT = 13
/** La parte de su periodo que ocupa la fila más larga de un perfil ("Width (% of area)" de ATAS):
 *  solo, el 85 % desde la izquierda; con el TPO y el de volumen a la vez, como en ATAS, el TPO a la
 *  izquierda en el 55 % y el de volumen pegado a la derecha en el 40 %, para que no se pisen. */
export const WIDTH_SHARE = 0.85
export const TPO_BESIDE_SHARE = 0.55
export const BESIDE_SHARE = 0.4
/** Con los dos a la vez, entre el perfil de volumen de un periodo y el TPO del siguiente, en px
 *  CSS: un hueco de `BESIDE_GAP` − `PERIOD_LINE` y una línea de periodo de `PERIOD_LINE`, justo
 *  antes del borde. Sin ellos, el de volumen, pegado al borde, parecía
 *  del TPO de su derecha. Solo en los perfiles con marcas (`MARKS_FROM` px o más). */
export const BESIDE_GAP = 4
export const PERIOD_LINE = 1
/** De dónde a dónde va, en px, una barra de un perfil pintado de `from` a `to` (px; `to`, el de
 *  su `until`) que mide la parte `fraction` de su fila más larga, cuando esta ocupa la parte
 *  `share` del perfil: desde la izquierda o pegada a la derecha. */
export function barSpan(
  from: number,
  to: number,
  fraction: number,
  share: number,
  side: 'left' | 'right',
): [number, number] {
  const len = (to - from) * share * fraction
  return side === 'right' ? [to - len, to] : [from, from + len]
}

/** Cada celda del TPO mide 16 px como mucho (de la maqueta). */
export const MAX_CELL = 16

/** Si un perfil de `slots` tramos de 30 min, con filas de `rowPx` y celdas de `cellPx` (en px
 *  CSS), va en letras. Solo los de día: en semana y en mes, la letra de la media hora se
 *  repetiría cada día en la misma fila, y van siempre en bloques. */
export const showsLetters = (slots: number, rowPx: number, cellPx: number): boolean =>
  slots <= DAY_SLOTS && rowPx >= LETTERS_FROM.row && cellPx >= LETTERS_FROM.cell

/** El ancho de una celda, en px, de un perfil cuyo periodo mide `periodPx` y cuya fila más larga
 *  tiene `longest` marcas, y ocupa la parte `share` del periodo. */
export const cellWidth = (periodPx: number, longest: number, share = WIDTH_SHARE): number =>
  Math.min((periodPx * share) / Math.max(1, longest), MAX_CELL)

/** Un perfil más estrecho que esto, en px CSS, pinta solo la banda de su POC: sus filas no se
 *  distinguirían, y pintarlas, con el run entero a la vista, costaba cientos de ms. */
export const POC_ONLY_BELOW = 3
/** Un perfil más estrecho que esto, en px CSS, va sin las marcas de apertura y cierre, que lo
 *  taparían (cada triángulo mide 7 px). Mar-a. */
export const MARKS_FROM = 20

/** Qué se pinta de un perfil de `widthPx` px CSS de ancho: solo la banda de su POC, sus filas
 *  sin las marcas de apertura y cierre, o todo. */
export const detailOf = (widthPx: number): 'poc' | 'rows' | 'all' =>
  widthPx < POC_ONLY_BELOW ? 'poc' : widthPx < MARKS_FROM ? 'rows' : 'all'

/** Si un perfil de volumen deja antes de su borde derecho el hueco y la línea de periodo (VpA):
 *  con el TPO a la vez (`side` 'right'), con detalle (`detail` 'all') y solo si en ese borde
 *  (`until`, s UTC) empieza de verdad un perfil del TPO pintado (`tpoStarts`). Con periodos
 *  distintos (el TPO por semanas y el de volumen por días), solo en los bordes de semana: la línea
 *  no cruza el TPO por dentro (D1 de revisor-16). Al final del run no empieza ninguno: el último,
 *  sin hueco ni línea; y al principio no hay perfil antes que la pinte. */
export const periodBreak = (
  until: number,
  side: 'left' | 'right',
  detail: ReturnType<typeof detailOf>,
  tpoStarts: ReadonlySet<number>,
): boolean => side === 'right' && detail === 'all' && tpoStarts.has(until)

/** Hasta dónde llega, en px, un perfil de volumen pintado hasta `to` (px): con su hueco y su línea
 *  de periodo (`brk`, de `periodBreak`), `BESIDE_GAP` antes; si no, hasta `to`. */
export const volumeEnd = (to: number, brk: boolean): number => (brk ? to - BESIDE_GAP : to)

/** La fila que pinta cada tramo de píxeles de alto de un perfil en bloques, de `yTop` a
 *  `yBottom`: en cada píxel, la más larga (`lengthOf`) de las filas que caen en él, y los píxeles
 *  seguidos con la misma, juntos. `prices` tiene el precio del borde de arriba de cada píxel (y del
 *  de abajo del último). Da tríos seguidos (fila, primer píxel, píxel tras el último); los
 *  píxeles sin fila del perfil, en ninguno. Lo que cuesta va con los píxeles y las filas, sin
 *  convertir un borde por fila. */
export function pixelRows(
  prices: Float64Array,
  yTop: number,
  yBottom: number,
  p: Pick<TpoProfile, 'row' | 'base' | 'rows'>,
  lengthOf: (k: number) => number,
): number[] {
  const out: number[] = []
  let shown = -1
  let from = yTop
  for (let y = yTop; y <= yBottom; y++) {
    let longest = -1
    if (y < yBottom) {
      // Las filas del píxel: de la del precio de su borde de abajo a la del de arriba.
      const kLow = Math.max(0, Math.floor(prices[y + 1] / p.row) - p.base)
      const kHigh = Math.min(p.rows - 1, Math.floor(prices[y] / p.row) - p.base)
      for (let k = kLow; k <= kHigh; k++)
        if (longest < 0 || lengthOf(k) > lengthOf(longest)) longest = k
      if (longest === shown) continue
    }
    if (shown >= 0 && y > from) out.push(shown, from, y)
    shown = longest
    from = y
  }
  return out
}

/** Si alguna fila de `p` cae entre los precios `bottom` y `top` (los bordes del panel): solo
 *  entonces cuenta su fila para la leyenda ("row 10–20 $"). Vale igual para el perfil de volumen. */
export const rowsInView = (
  p: Pick<TpoProfile, 'row' | 'base' | 'rows'>,
  bottom: number,
  top: number,
) => (p.base + p.rows) * p.row > bottom && p.base * p.row < top

/** Las celdas de cada fila de un perfil: los tramos que la marcan, en orden. `slots` las tiene
 *  todas seguidas, fila a fila desde la de abajo, y la fila r va de `offsets[r]` a
 *  `offsets[r + 1]`. */
export interface Cells {
  offsets: Int32Array
  slots: Int32Array
  /** Las marcas de la fila más larga. */
  longest: number
}

/** Las celdas de `p`, de sus marcas. */
export function cellsOf(p: TpoProfile): Cells {
  const { slot, low, high } = p.marks
  const counts = new Int32Array(p.rows + 1)
  for (let m = 0; m < slot.length; m++) {
    counts[low[m]]++
    counts[high[m] + 1]--
  }
  const offsets = new Int32Array(p.rows + 1)
  let running = 0
  let longest = 0
  for (let r = 0; r < p.rows; r++) {
    running += counts[r]
    offsets[r + 1] = offsets[r] + running
    longest = Math.max(longest, running)
  }
  const slots = new Int32Array(offsets[p.rows])
  const filled = offsets.slice(0, p.rows)
  // Las marcas van por orden de tramo: cada fila queda ordenada.
  for (let m = 0; m < slot.length; m++)
    for (let r = low[m]; r <= high[m]; r++) slots[filled[r]++] = slot[m]
  return { offsets, slots, longest }
}

/** El IB, una barra vertical de `IB_BAR` px CSS en el borde izquierdo de un perfil de día, centrada
 *  en él y por encima de las velas (Ib-1 = a+b, Cayi, 2026-11-26: de 4-5 px y encima de las velas;
 *  antes, de 3 px y debajo, donde las velas y su recorte la tapaban). Centrada, a cada vela de al
 *  lado le tapa lo mismo, poco: con 6 px o más entre velas (5 en HiDPI), nunca su mecha. Con el IB
 *  encendido, las celdas de los perfiles de día empiezan `IB_GUTTER` px más a la derecha, para no
 *  taparlas, y el triángulo de apertura, media barra más a la izquierda. Solo en los perfiles que llevan
 *  triángulos (de `MARKS_FROM` px o más). */
export const IB_BAR = 4
export const IB_GUTTER = 6

/** Una franja de single prints o de una cola: sus filas (primera y última, de abajo arriba) y de
 *  qué es. */
export interface SingleBand {
  low: number
  high: number
  kind: 'single' | 'sell' | 'buy'
}

/** Las franjas que pinta un perfil con los single prints (`singles`) y las colas (`tails`)
 *  encendidos: cada tramo de single prints que es una cola, en la suya si `tails`; los demás (y las
 *  colas, sin `tails`), en gris si `singles`. */
export function singleBands(
  p: Pick<TpoProfile, 'singles' | 'tails'>,
  singles: boolean,
  tails: boolean,
): SingleBand[] {
  const same = (a: [number, number], b: [number, number] | null) =>
    b !== null && a[0] === b[0] && a[1] === b[1]
  return p.singles.flatMap(([low, high]): SingleBand[] => {
    const tail = same([low, high], p.tails.sell)
      ? 'sell'
      : same([low, high], p.tails.buy)
        ? 'buy'
        : null
    if (tails && tail) return [{ low, high, kind: tail }]
    return singles ? [{ low, high, kind: 'single' }] : []
  })
}
