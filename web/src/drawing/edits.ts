// Lo que el teclado hace con los dibujos seleccionados (docs/panel.md, "Con un dibujo
// seleccionado"), sin la página: el texto que va al portapapeles y lo que se acepta de él, la copia
// de un dibujo, dónde cae y cuánto se mueve con una flecha. Quien lo aplica, lo apunta en el
// deshacer y lo guarda es controller.ts.
//
// Al portapapeles va texto, un JSON con la forma del archivo de dibujos (DrawingsFile) y una marca:
// así vale entre pestañas, y en cuanto se copia otra cosa ya no hay dibujo que pegar. Lo que vuelve
// llega de fuera: se lee como lo que entra por Import (migrate, model.ts) y, además, con los topes
// del servidor (drawings.py), para no poner uno que él rechazaría. Lo demás no es nuestro: nada.

import {
  type Drawing,
  FORMAT_VERSION,
  forServer,
  isObject,
  migrate,
  newId,
  type Point,
  unloadable,
} from './model'

/** Cuántos dibujos caben por instrumento en un espacio (`MAX_DRAWINGS` de drawings.py). */
export const MAX_DRAWINGS = 2000
/** Los demás topes de drawings.py: lo que ocupa un dibujo, sus puntos, su texto, el nombre de su run
 *  y el instante de un punto (ms UTC, el año 9999). */
const MAX_DRAWING_BYTES = 64 * 1024
const MAX_POINTS = 64
const MAX_TEXT = 10_000
const MAX_RUN = 255
const MAX_MS = 253_402_300_799_999
/** Lo más largo que se mira del portapapeles: lo que ocupa una petición (`MAX_REQUEST_BYTES`). */
const MAX_CLIP = 4 * 1024 * 1024
/** Lo que dice que un texto del portapapeles son dibujos de este panel. */
const MARK = 'drawings'

/** El texto que se copia: los `drawings` de `instrument`, con su estilo, su texto y su run. */
export function clipText(instrument: string, drawings: readonly Drawing[]): string {
  return JSON.stringify({
    cayiforge: MARK,
    version: FORMAT_VERSION,
    instruments: { [instrument]: { drawings: drawings.map(forServer) } },
  })
}

/** Si el servidor guardaría `d` y el panel sabe pintarlo (unloadable: también su estilo, valor a
 *  valor; uno roto fallaría al pintar, y ya guardado, en cada recarga). */
const isOurs = (d: Drawing) =>
  unloadable(d) === null &&
  d.points.length <= MAX_POINTS &&
  d.points.every((p) => p.t <= MAX_MS) &&
  (d.text ?? '').length <= MAX_TEXT &&
  new TextEncoder().encode(JSON.stringify(d)).length <= MAX_DRAWING_BYTES

/** Lo que se entiende de un texto del portapapeles. */
export interface Clip {
  drawings: Drawing[]
  /** Los que traía, también los que no valen: así se dice cuántos se quedan fuera. */
  of: number
}

/** Los dibujos de un texto del portapapeles, solo con sus campos y sin `extra`: la librería no escribe
 *  ninguno en estas herramientas. Ninguno si el texto no es de este panel. */
export function readClip(text: string): Clip {
  const none = { drawings: [], of: 0 }
  if (text.length > MAX_CLIP || !text.trimStart().startsWith('{')) return none
  let content: unknown
  try {
    content = JSON.parse(text)
  } catch {
    return none
  }
  if (!isObject(content) || content.cayiforge !== MARK) return none
  const all = Object.values(migrate(content)?.instruments ?? {}).flatMap((sec) => sec.drawings)
  const sections = isObject(content.instruments) ? Object.values(content.instruments) : []
  const of = sections.reduce<number>(
    (n, sec) => n + (isObject(sec) && Array.isArray(sec.drawings) ? sec.drawings.length : 0),
    0,
  )
  const drawings = all.filter(isOurs).map((d) => ({
    id: d.id,
    tool: d.tool,
    points: d.points.map(({ t, price }) => ({ t, price })),
    style: d.style,
    ...(d.text !== undefined && { text: d.text }),
    ...(d.run && d.run.length <= MAX_RUN && { run: d.run }),
    ...(d.position && { position: d.position }),
  }))
  return { drawings, of }
}

/** Una copia de `d`, con otro id y sin bloquear ni ocultar. Sigue atada a su run solo si es el que se
 *  ve (`run`): en otro, diría que es de un run que no se está mirando. */
export function copyOf(d: Drawing, run: string | null): Drawing {
  const { locked: _l, hidden: _h, run: tied, ...rest } = forServer(d)
  return { ...rest, id: newId(), ...(tied && tied === run ? { run: tied } : {}) }
}

/** El menor número redondo (1, 2 o 5 por una potencia de 10) que no baja de `min`. */
export function niceStep(min: number): number {
  const power = Math.floor(Math.log10(min))
  // La potencia, escrita: 10 ** -1 * 2 y parecidos arrastran decimales de más.
  for (const [digit, exp] of [
    [1, power],
    [2, power],
    [5, power],
    [1, power + 1],
  ]) {
    const step = Number(`${digit}e${exp}`)
    // Un pelo de margen: el logaritmo de una potencia de 10 puede quedarse corto.
    if (step >= min * (1 - 1e-9)) return step
  }
  return Number(`1e${power + 1}`)
}

/** `points` corridos `dt` ms y `dp` de precio. Sin moverse en precio, el suyo, tal cual: redondearlo
 *  ya lo cambiaría. */
const shiftPoints = (points: readonly Point[], dt: number, dp: number): Point[] =>
  points.map((p) => ({
    t: p.t + dt,
    price: dp ? Number((p.price + dp).toPrecision(12)) : p.price,
  }))

/** Si `points` se puede guardar (el tiempo) y no baja a un precio de cero o menos desde `from`. */
const fits = (points: readonly Point[], from: readonly Point[]) =>
  points.every((p, i) => p.t >= 0 && p.t <= MAX_MS && (p.price > 0 || from[i].price <= 0))

/** `drawings` corridos `dt` ms y `dp` de precio, todos o ninguno: null si alguno no cabe (llegaría a
 *  cero). Cada uno por su cuenta desharía el grupo. */
export function shifted(drawings: readonly Drawing[], dt: number, dp: number): Drawing[] | null {
  const next = drawings.map((d) => ({ ...d, points: shiftPoints(d.points, dt, dp) }))
  return next.every((d, i) => fits(d.points, drawings[i].points)) ? next : null
}

/** Si una flecha mueve `d` de lado (`time`) y de arriba abajo (`price`): la horizontal no tiene tiempo
 *  ni la vertical precio (serían pasos del deshacer que no se ven). */
export const movable = (d: Drawing) => ({
  time: d.tool !== 'horizontal-line',
  price: d.tool !== 'vertical-line',
})

/** De dónde salen y a qué paso van los dibujos que mueven las flechas. Cada sitio se cuenta desde
 *  `base` (tantas velas, tantos pasos) y no desde el anterior: así, ir y volver los deja idénticos. */
export interface Ladder {
  base: ReadonlyMap<string, readonly Point[]>
  /** Lo que dura una vela, en ms. */
  bar: number
  /** El paso de precio. */
  price: number
}

/** Un sitio de la escalera: velas y pasos de precio desde su base. */
export interface Rung {
  bars: number
  steps: number
}

/** `drawings` en el sitio `at` de `ladder`, todos o ninguno (null, como shifted). */
export function onLadder(ladder: Ladder, drawings: readonly Drawing[], at: Rung): Drawing[] | null {
  const next: Drawing[] = []
  for (const d of drawings) {
    const base = ladder.base.get(d.id)
    if (!base) return null
    const can = movable(d)
    const points = shiftPoints(
      base,
      can.time ? at.bars * ladder.bar : 0,
      can.price ? at.steps * ladder.price : 0,
    )
    if (!fits(points, base)) return null
    next.push({ ...d, points })
  }
  return next
}

/** En qué sitio de `ladder` están `drawings`, o null si no son los suyos o no están en ninguno (se
 *  movieron de otra forma). */
export function rungOf(ladder: Ladder, drawings: readonly Drawing[]): Rung | null {
  if (drawings.length !== ladder.base.size) return null
  const at: Rung = { bars: 0, steps: 0 }
  for (const d of drawings) {
    const from = ladder.base.get(d.id)?.[0]
    if (!from) return null
    const can = movable(d)
    if (can.time) at.bars = Math.round((d.points[0].t - from.t) / ladder.bar)
    if (can.price && ladder.price)
      at.steps = Math.round((d.points[0].price - from.price) / ladder.price)
  }
  const there = onLadder(ladder, drawings, at)
  const same = there?.every((d, i) =>
    d.points.every(
      (p, k) => p.t === drawings[i].points[k]?.t && p.price === drawings[i].points[k]?.price,
    ),
  )
  return same ? at : null
}

/** Lo más lejos que busca una flecha dónde se vuelve a ver el dibujo moverse, en velas. */
const MAX_HOLE = 100_000

/** La siguiente cuenta de velas, desde `from` hacia `way`, en que el dibujo se pinta en otro sitio
 *  (`spot` dice dónde se pinta en cada una). En un hueco de datos todas se pintan en la vela de antes:
 *  se salta entero. De las que se ven igual, la primera, o la base (0) si es de ellas: así se vuelve al
 *  mismo sitio por los dos lados. */
export function visibleBars(spot: (bars: number) => string, from: number, way: 1 | -1): number {
  const was = spot(from)
  let to = from + way
  while (spot(to) === was) {
    if (Math.abs(to - from) >= MAX_HOLE) return from + way
    to += way
  }
  const now = spot(to)
  if (spot(0) === now) return 0
  while (way < 0 && from - to < MAX_HOLE && spot(to - 1) === now) to--
  return to
}

/** El centro de la caja que encierra los puntos de `drawings`. */
export function centerOf(drawings: readonly Drawing[]): Point {
  const points = drawings.flatMap((d) => d.points)
  const middle = (values: number[]) => {
    const lo = values.reduce((a, b) => Math.min(a, b))
    return lo + (values.reduce((a, b) => Math.max(a, b)) - lo) / 2
  }
  return { t: middle(points.map((p) => p.t)), price: middle(points.map((p) => p.price)) }
}

/** `drawings` con su centro en `at`, en velas enteras de `step` ms (los puntos que caían en la apertura
 *  de una vela siguen cayendo en una); null si no caben ahí. */
export function centeredAt(
  drawings: readonly Drawing[],
  at: Point,
  step: number,
): Drawing[] | null {
  const from = centerOf(drawings)
  const dt = Math.round((at.t - from.t) / step) * step
  return shifted(drawings, dt, at.price - from.price)
}
