// Si se ve algún trozo de un dibujo, en píxeles (docs/panel.md, "Lo que no se ve no se toca"): con la
// escena que la librería pintaría de él (sus líneas, sus rellenos, sus textos), así que cuenta lo que
// se extiende hasta el borde y vale igual en escala log. Pura: quien la usa (drawings.ts) da la escena
// y la parte del panel que está a la vista.

import type { Scene, SceneItem } from 'lightweight-charts-drawing'

/** Un rectángulo en píxeles. */
export interface Box {
  x0: number
  y0: number
  x1: number
  y1: number
}

interface Spot {
  x: number
  y: number
}

/** La parte común de `a` y `b`, o null si no se tocan. */
export function overlap(a: Box, b: Box): Box | null {
  const both = {
    x0: Math.max(a.x0, b.x0),
    y0: Math.max(a.y0, b.y0),
    x1: Math.min(a.x1, b.x1),
    y1: Math.min(a.y1, b.y1),
  }
  return both.x1 > both.x0 && both.y1 > both.y0 ? both : null
}

/** Si el segmento de `a` a `b` pasa por `box` (Liang–Barsky). */
function passes(a: Spot, b: Spot, box: Box): boolean {
  const dx = b.x - a.x
  const dy = b.y - a.y
  let from = 0
  let to = 1
  // s·k ≤ q para cada borde.
  for (const [k, q] of [
    [-dx, a.x - box.x0],
    [dx, box.x1 - a.x],
    [-dy, a.y - box.y0],
    [dy, box.y1 - a.y],
  ]) {
    if (k === 0) {
      if (q < 0) return false
    } else if (k < 0) from = Math.max(from, q / k)
    else to = Math.min(to, q / k)
  }
  return from <= to
}

const along = (pts: readonly Spot[], box: Box) =>
  pts.some((p, i) => i > 0 && passes(pts[i - 1], p, box))

/** Si `p` está dentro del polígono `pts` (par o impar de lados a su derecha). */
function within(p: Spot, pts: readonly Spot[]): boolean {
  let inside = false
  for (const [i, a] of pts.entries()) {
    const b = pts[(i + 1) % pts.length]
    if (a.y > p.y !== b.y > p.y && p.x < a.x + ((b.x - a.x) * (p.y - a.y)) / (b.y - a.y))
      inside = !inside
  }
  return inside
}

/** Un área: su contorno pasa por `box` o, con relleno, `box` entero cae dentro. */
const covers = (pts: readonly Spot[], filled: boolean, box: Box) =>
  along([...pts, pts[0]], box) ||
  (filled && within({ x: (box.x0 + box.x1) / 2, y: (box.y0 + box.y1) / 2 }, pts))

const corners = (x: number, y: number, w: number, h: number): Spot[] => [
  { x, y },
  { x: x + w, y },
  { x: x + w, y: y + h },
  { x, y: y + h },
]

const painted = (color: string | undefined) =>
  color !== undefined && color !== 'none' && color !== 'transparent'

/** Los puntos de un trazo con coordenadas absolutas (M, L y el final de cada A); ninguno si lleva otra
 *  cosa: los que usan coordenadas relativas van siempre alrededor de algo que ya cuenta. */
function pathSpots(d: string): Spot[] {
  const spots: Spot[] = []
  for (const [, command, args] of d.matchAll(/([a-z])([^a-z]*)/gi)) {
    if (command === 'Z') continue
    const n = args
      .trim()
      .split(/[\s,]+/)
      .map(Number)
    if (!['M', 'L', 'A'].includes(command) || n.length < 2) return []
    spots.push({ x: n[n.length - 2], y: n[n.length - 1] })
  }
  return spots
}

/** Lo ancho que es un texto, en veces su letra, sin medirlo: solo decide en su borde. */
const GLYPH = 0.55

function shows(item: SceneItem, box: Box): boolean {
  switch (item.t) {
    case 'line':
      return painted(item.stroke) && passes(item.a, item.b, box)
    case 'polyline':
      return painted(item.stroke) && along(item.pts, box)
    case 'polygon':
      return (
        (painted(item.fill) || painted(item.stroke)) && covers(item.pts, painted(item.fill), box)
      )
    case 'rect':
      return (
        (painted(item.fill) || painted(item.stroke)) &&
        covers(corners(item.x, item.y, item.w, item.h), painted(item.fill), box)
      )
    case 'circle':
      return overlap(around({ x: item.cx, y: item.cy }, item.r), box) !== null
    case 'text': {
      const w = item.text.length * item.size * GLYPH
      const x = item.x - (item.anchor === 'end' ? w : item.anchor === 'middle' ? w / 2 : 0)
      const y = item.y - item.size / 2
      return w > 0 && overlap({ x0: x, y0: y, x1: x + w, y1: y + item.size }, box) !== null
    }
    case 'path': {
      const spots = item.transform === undefined ? pathSpots(item.d) : []
      const inked = painted(item.fill) || painted(item.stroke)
      return inked && spots.length > 1 && covers(spots, painted(item.fill), box)
    }
    case 'anchors':
      return item.pts.some((p) => overlap(around(p, 4), box) !== null)
    case 'group':
      // Los girados (el texto de una vertical) van con algo que ya cuenta: su línea.
      return item.transform === undefined && sceneShows(item.items, box)
    default:
      return false
  }
}

/** El cuadrado de lado 2·`r` alrededor de `p`. */
const around = (p: Spot, r: number): Box => ({
  x0: p.x - r,
  y0: p.y - r,
  x1: p.x + r,
  y1: p.y + r,
})

/** Si algo de lo que pinta `scene` cae en `box`. */
export function sceneShows(scene: Scene, box: Box): boolean {
  return scene.some((item) => shows(item, box))
}

/** Si se ve en `box` algún trozo del dibujo de la herramienta `tool`, con su escena y sus puntos en
 *  píxeles. Dos no se saben por la escena sola: el texto va girado (cero grados) dentro de una caja
 *  transparente, que es la suya, y el marcador de la nota es un trazo suelto, de 24 × 30 sobre su
 *  punto. */
export function drawingShows(tool: string, pts: readonly Spot[], scene: Scene, box: Box): boolean {
  if (tool === 'text')
    return scene.some(
      (i) => i.t === 'rect' && overlap({ x0: i.x, y0: i.y, x1: i.x + i.w, y1: i.y + i.h }, box),
    )
  const [at] = pts
  const marker = tool === 'pin' && { x0: at.x - 12, y0: at.y - 30, x1: at.x + 12, y1: at.y }
  return (marker && overlap(marker, box) !== null) || sceneShows(scene, box)
}

/** La parte de `element` que está a la vista, en la ventana: sin lo que cortan la propia ventana y los
 *  contenedores que recortan (la página bajada, un panel con scroll); null si nada. */
export function visibleBox(element: HTMLElement): Box | null {
  const boxOf = (e: HTMLElement): Box => {
    const r = e.getBoundingClientRect()
    return { x0: r.left, y0: r.top, x1: r.right, y1: r.bottom }
  }
  let box = overlap(boxOf(element), { x0: 0, y0: 0, x1: innerWidth, y1: innerHeight })
  for (let e = element.parentElement; e && e !== document.body && box; e = e.parentElement)
    if (getComputedStyle(e).overflow !== 'visible') box = overlap(box, boxOf(e))
  return box
}
