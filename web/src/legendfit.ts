// Cuándo se recoge sola la leyenda de un gráfico, y qué cede si abierta no cabe en su panel de velas.
// Sin DOM: aquí llegan las palabras de cada fila, en
// caracteres (la leyenda es monoespaciada), y el sitio que hay. Las palabras son las de los valores
// más anchos de sus velas, no los de la vela bajo la cruz: así, mover el ratón no cambia nada.
//
// Se recoge sola en un gráfico bajo, tape lo que tape, y en los demás según lo que tapa. Lo que tapa se
// cuenta como el rectángulo que la encierra (su fila más ancha por su alto), en parte del panel de
// velas, y sin las notas, que cambian con cada vela.

/** Más de esto del panel de velas, y se recoge sola. Medido el 2026-12-26 (docs/panel.md, la tabla):
 *  separa los gráficos en que Cayi no podía dibujar de los que daba por buenos. */
export const COVER_FOLD = 0.25
/** Y no se vuelve a abrir sola hasta bajar de esto: la holgura, para que no vaya y venga al arrastrar
 *  un borde. */
export const COVER_OPEN = 0.21
/** Un gráfico más bajo que esto, en px y con sus franjas y su eje, empieza recogido, tape lo que tape:
 *  en un portátil (1280×720) ninguno pasa de 688, ni maximizado, y a 1600×1000 mide unos 820. */
export const HEIGHT_FOLD = 700
/** Y no se abre solo hasta llegar a esto: la misma holgura. */
export const HEIGHT_OPEN = 730

/** Las filas de encima de las velas, cada una como lo que miden sus palabras, en caracteres. */
export interface LegendText {
  /** La del título ("Chart 3 · 15m"), o null con un gráfico solo. */
  title: readonly number[] | null
  candle: readonly number[]
  /** Una por indicador que va encima de las velas. */
  studies: readonly (readonly number[])[]
}

/** El sitio, en píxeles. */
export interface LegendRoom {
  /** El ancho que tiene una fila para su texto y el alto que tienen todas. */
  width: number
  /** El de una de encima de las velas con iconos, que van en columna: hasta ellos (studiesWidth). */
  studies: number
  height: number
  /** El panel de velas entero. */
  pane: { width: number; height: number }
  /** El alto del gráfico entero, con sus franjas y su eje. */
  chart: number
  /** Lo que mide un carácter de ancho, una línea de texto de alto, y lo que piden los iconos: el
   *  alto mínimo de una fila que los lleva y lo que ocupan los suyos tras el texto. */
  ch: number
  line: number
  icon: number
  controls: number
}

/** Cuántas líneas ocupan las palabras `words` (en caracteres) a `width` caracteres por línea,
 *  partidas por los espacios como lo hace el navegador. Una más ancha que la línea va sola. */
export function wrapped(words: readonly number[], width: number): number {
  let lines = 1
  let used = 0
  for (const w of words) {
    if (used > 0 && used + 1 + w > width) {
      lines++
      used = w
    } else used += (used > 0 ? 1 : 0) + w
  }
  return lines
}

/** Lo que miden las palabras de `text`. */
export const wordsOf = (text: string): number[] =>
  text
    .trim()
    .split(/\s+/)
    .map((w) => w.length)

/** Lo que mide `words` en una sola línea, en caracteres. */
export const across = (words: readonly number[]) =>
  words.reduce((a, b) => a + b, 0) + Math.max(0, words.length - 1)

/** Lo más lejos que va la columna de los iconos de los indicadores, desde la izquierda del panel de
 *  velas: esta parte de su ancho o, en uno estrecho, estos píxeles (Ley-5 = a, 2026-12-27: en su
 *  portátil, con el perfil de volumen, se iba al 78 %). Las filas que no caben se parten. */
const COLUMN_SHARE = 0.6
const COLUMN_MIN = 460

/** Lo que mide como mucho, en píxeles, el texto de una fila de encima de las velas, en un panel de
 *  `pane` de ancho con la leyenda a `left` de su izquierda y `width` para una fila entera; tras él, `gap`
 *  y los iconos, que con él piden `controls`. */
export function studiesWidth(o: {
  pane: number
  left: number
  width: number
  gap: number
  controls: number
}): number {
  const column = Math.max(COLUMN_SHARE * o.pane, COLUMN_MIN)
  return Math.max(0, Math.min(column - o.gap - o.left, o.width - o.controls))
}

/** El alto de unas palabras en un ancho de `width` píxeles; `icons`, si llevan iconos detrás. */
function heightOf(
  words: readonly number[],
  room: LegendRoom,
  width = room.width,
  icons = false,
): number {
  const text = wrapped(words, Math.floor(width / room.ch)) * room.line
  return icons ? Math.max(room.icon, text) : text
}

const rowHeight = (room: LegendRoom) => Math.max(room.icon, room.line)

/** El alto de la leyenda abierta y entera, sin las notas: el título, la vela, los indicadores y el
 *  pie con su botón. */
function wholeHeight(text: LegendText, room: LegendRoom): number {
  return (
    (text.title ? heightOf(text.title, room) : 0) +
    heightOf(text.candle, room) +
    text.studies.reduce((sum, words) => sum + heightOf(words, room, room.studies, true), 0) +
    rowHeight(room)
  )
}

/** La parte del panel de velas que taparía la leyenda abierta (de 0 a 1). */
export function coverOf(text: LegendText, room: LegendRoom): number {
  const area = room.pane.width * room.pane.height
  if (area <= 0) return 1
  const widest = (rows: readonly (readonly number[])[], width: number) =>
    Math.min(width, Math.max(0, ...rows.map(across)) * room.ch)
  const width = Math.max(
    widest([...(text.title ? [text.title] : []), text.candle], room.width),
    widest(text.studies, room.studies),
  )
  return Math.min(1, (width * wholeHeight(text, room)) / area)
}

/** Si la leyenda se recoge sola en un gráfico de `height` de alto (`chart` de LegendRoom) tapando
 *  `cover`; `before`, si ya lo estaba (null: aún no se ha decidido, o es otro run). */
export function collapsesAlone(cover: number, height: number, before: boolean | null): boolean {
  const [low, much] = before === true ? [HEIGHT_OPEN, COVER_OPEN] : [HEIGHT_FOLD, COVER_FOLD]
  return height < low || cover > much
}

/** Lo que cede la leyenda abierta, y en qué orden (lo aprobó Cayi): 0, nada; 1, los indicadores ("› N
 *  indicators"); 2, además las notas (queda la señal con su ficha); 3, además el título y la vela,
 *  cada uno en una línea con …. */
export type Yielded = 0 | 1 | 2 | 3

/** Las líneas que pueden pedir las notas: los fills de la vela y el aviso. Se cuentan siempre: si
 *  no, los indicadores irían y vendrían al pasar el ratón por las velas. */
const NOTE_LINES = 2

/** Lo que tiene que ceder la leyenda abierta para no salir del panel de velas. */
export function yieldedIn(text: LegendText, room: LegendRoom): Yielded {
  const notes = NOTE_LINES * room.line
  if (wholeHeight(text, room) + notes <= room.height) return 0
  const without = wholeHeight({ ...text, studies: [] }, room)
  if (without + notes <= room.height) return 1
  return without <= room.height ? 2 : 3
}

/** Lo que baja la fila de una franja de su borde de arriba, en píxeles. */
export const STRIP_TOP = 4
/** El logo de TradingView, que Lightweight Charts (5.2.1) pone abajo a la izquierda de la última
 *  franja: su alto y lo que lo separa del borde. */
const LOGO = { height: 19, bottom: 10 }

/** Cómo va la fila de una franja: en una línea, con …, si partida no cabe; y dónde va el logo si la
 *  franja lo lleva: donde siempre (`usual`), pegado al borde de abajo (`low`) o, sin sitio ni así, al
 *  otro lado (`aside`). La fila no se mueve nunca: cede el logo. */
export interface StripFit {
  oneLine: boolean
  logo: 'usual' | 'low' | 'aside'
}

/** Coloca la fila de una franja de `height` píxeles, con las palabras `words`; `logo`, si la franja
 *  lleva el logo de TradingView. */
export function stripFit(
  words: readonly number[],
  room: LegendRoom,
  height: number,
  logo: boolean,
): StripFit {
  for (const oneLine of [false, true]) {
    const row = oneLine ? rowHeight(room) : heightOf(words, room, room.width - room.controls, true)
    const free = height - STRIP_TOP - row
    if (free < 0) continue
    if (!logo || free >= LOGO.height + LOGO.bottom) return { oneLine, logo: 'usual' }
    if (free >= LOGO.height) return { oneLine, logo: 'low' }
  }
  return { oneLine: true, logo: logo ? 'aside' : 'usual' }
}
