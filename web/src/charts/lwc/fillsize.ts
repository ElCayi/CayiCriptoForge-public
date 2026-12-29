// El tamaño de los triángulos de los fills (fills.ts): crece con el ancho de las velas, entre un
// mínimo y un tope, y se encoge antes de que dos de la misma vela se pisen. Uno para todos los
// que se ven: el que cabe en el sitio más apretado. Sin imports, para que lo
// pruebe node (web/test).

/** Ancho del triángulo en píxeles CSS, sin el borde: el 60 % del espacio de una vela, entre
 *  MIN_WIDTH y MAX_WIDTH. Siempre impar: la punta cae en una columna de píxeles y no repartida
 *  entre dos. El alto, 5/9 del ancho (11×6 el más pequeño). */
const MIN_WIDTH = 11
export const MAX_WIDTH = 23
const WIDTH_PER_BAR = 0.6
const HEIGHT_PER_WIDTH = 5 / 9
const heightOf = (width: number) => Math.round(width * HEIGHT_PER_WIDTH)
/** Las filas del dispositivo en que se pinta un triángulo de `height` px CSS (fills.ts). */
export const rowsOf = (height: number, pixelRatio: number) =>
  Math.max(2, Math.round(height * pixelRatio))
/** El fondo entre dos triángulos que no se pisan: GAP px CSS redondeados a filas del dispositivo,
 *  y como poco una (con 1,25 píxeles por px CSS, una fila: 0,8 px CSS). */
const GAP = 1

/** Los píxeles del dispositivo de borde (del color del fondo) alrededor de cada triángulo. */
export const borderOf = (horizontalPixelRatio: number) =>
  Math.max(1, Math.floor(horizontalPixelRatio))
/** Las columnas del dispositivo a cada lado de la punta en la base de un triángulo de `width` px
 *  CSS, sin el borde (fills.ts). */
export const halfOf = (width: number, horizontalPixelRatio: number) =>
  Math.round(((width - 1) / 2) * horizontalPixelRatio)

/** Si asoma en un lienzo de `bitmap` píxeles del dispositivo el triángulo de `size` px CSS, con su
 *  borde, de un fill con la punta en la columna `cx` y la fila `tip` (enteras, del dispositivo).
 *  Lo que ocupa es lo que pinta fills.ts: en horizontal, media base y el borde a cada lado de la
 *  punta; en vertical, una compra cuelga de su punta y una venta se apoya en ella, así que una
 *  venta por encima del borde de arriba o una compra por debajo del de abajo no se ven. */
export function shows(
  mark: { cx: number; tip: number; side: 'buy' | 'sell' },
  size: { width: number; height: number },
  bitmap: { width: number; height: number },
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
): boolean {
  const border = borderOf(horizontalPixelRatio)
  const across = halfOf(size.width, horizontalPixelRatio) + border
  const reach = rowsOf(size.height, verticalPixelRatio) - 1 + border
  const { cx, tip, side } = mark
  const [top, bottom] = side === 'buy' ? [tip - border, tip + reach] : [tip - reach, tip + border]
  return cx + across >= 0 && cx - across < bitmap.width && bottom >= 0 && top < bitmap.height
}

/** Un fill ya en el gráfico: su vela, la fila en que se pinta su punta (en píxeles del
 *  dispositivo, hacia abajo, entera) y su lado. */
export interface FillMark {
  index: number
  y: number
  side: 'buy' | 'sell'
}

/** Ancho y alto del triángulo en píxeles CSS con `barSpacing` px entre vela y vela y, como mucho,
 *  `room` filas de alto en una pantalla de `pixelRatio` píxeles por px CSS (`tightestRoom`). Nunca
 *  baja de MIN_WIDTH: por debajo no se lee, y con fills casi al mismo precio se deja que se pisen. */
export function fillSize(
  barSpacing: number,
  room = Infinity,
  pixelRatio = 1,
): { width: number; height: number } {
  const wanted = Math.min(Math.max(barSpacing * WIDTH_PER_BAR, MIN_WIDTH), MAX_WIDTH)
  let width = 2 * Math.round((wanted - 1) / 2) + 1
  while (width > MIN_WIDTH && rowsOf(heightOf(width), pixelRatio) > room) width -= 2
  return { width, height: heightOf(width) }
}

/** El tamaño común de los triángulos de `marks` (`fillSize` con el hueco de `tightestRoom`). Si
 *  las velas ya dan el mínimo, que no encoge más, no mira los fills: es 1m de lejos, con más. */
export function commonSize(
  barSpacing: number,
  marks: FillMark[],
  pixelRatio = 1,
): { width: number; height: number } {
  const free = fillSize(barSpacing, Infinity, pixelRatio)
  if (free.width === MIN_WIDTH) return free
  return fillSize(barSpacing, tightestRoom(marks, pixelRatio), pixelRatio)
}

/** El alto que cabe en todas las velas sin que dos triángulos de una misma vela se pisen, en filas
 *  del dispositivo (Infinity si ninguno puede pisar a otro): se mide entre las filas en que se
 *  pintan las puntas, con `pixelRatio` filas por px CSS, y no entre los precios exactos.
 *
 *  Una compra cuelga de su precio hacia abajo y una venta se apoya en él hacia arriba. Así, dos del
 *  mismo lado se pisan si su distancia es menor que el alto; una compra encima de una venta, si es
 *  menor que dos altos (se miran de frente). Una venta encima de una compra no se pisa (al mismo
 *  precio, el reloj de arena). Las velas vecinas no cuentan: el triángulo mide como mucho el 60 %
 *  del espacio de una vela (+1 px al redondear a impar), salvo en el mínimo, que ya no se encoge.
 *  `marks`, ordenados por vela. */
export function tightestRoom(marks: FillMark[], pixelRatio = 1): number {
  const gap = Math.max(1, Math.round(GAP * pixelRatio))
  let room = Infinity
  for (let start = 0; start < marks.length; ) {
    let end = start
    while (end < marks.length && marks[end].index === marks[start].index) end++
    room = Math.min(room, candleRoom(marks.slice(start, end), gap))
    start = end
  }
  return room
}

/** El alto que cabe entre los triángulos de una vela, con `gap` filas de fondo entre dos
 *  (Infinity si ninguno puede pisar a otro). */
function candleRoom(candle: FillMark[], gap: number): number {
  if (candle.length < 2) return Infinity
  let room = Infinity
  // De arriba abajo: la fila del último de cada lado y las de todas las compras.
  const last = { buy: -Infinity, sell: -Infinity }
  const buys: number[] = []
  for (const { y, side } of [...candle].sort((a, b) => a.y - b.y)) {
    // Dos del mismo lado dejan entre ellos su distancia menos un alto; con la misma punta, se
    // pintan como uno (`seen` en fills.ts).
    const sameSide = y - last[side]
    if (sameSide > 0) room = Math.min(room, sameSide - gap)
    last[side] = y
    if (side === 'buy') {
      buys.push(y)
      continue
    }
    // La compra más cercana por encima, sin contar las de su misma punta (su reloj de arena).
    let k = buys.length - 1
    while (k >= 0 && buys[k] === y) k--
    // Entre la base de la compra y la de la venta quedan su distancia + 1 - 2 altos.
    if (k >= 0) room = Math.min(room, (y - buys[k] + 1 - gap) / 2)
  }
  return room
}
