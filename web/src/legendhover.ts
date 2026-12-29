// Qué fila de la leyenda señala el ratón, y qué se enciende con ello (Ley-b, Cayi, 2026-11-24: "que
// la leyenda no tuviera fondo pero que si dejo el cursor sobre ella, se opacara el fondo"; y, con un
// gráfico pequeño, 2026-12-26: encendida entera tapaba más de medio gráfico). La leyenda va sin
// fondo; con el ratón encima, **solo la fila que señala** lleva el del gráfico, detrás de su
// texto y de sus controles, que enseña (style.css, `lit`).
//
// Ninguna fila recibe el ratón: la rueda, el arrastre y los dibujos de debajo siguen siendo del
// gráfico, también justo bajo el texto. Así que el "encima" no se puede saber con :hover: se mira con
// cada movimiento del puntero contra los rectángulos de las filas. Solo reciben el ratón los
// controles de la fila encendida, y los botones que están siempre a la vista.
//
// Los controles de los indicadores van en columna, tras la fila más ancha: entre el
// texto de una corta y los suyos queda un hueco, en el que se ve el gráfico y que sigue siendo suyo.
// Entrar en él no enciende nada, pero yendo del texto a los controles la fila sigue encendida, también
// si el ratón se desvía hacia una vecina (`staysOn`).
//
// Un dibujo bajo una fila (`overDrawing`: el puntero está sobre su trazo o su punto) se coge igual:
// la fila enseña sus controles pero no pone su fondo (`see-through`), que lo taparía. Si está bajo
// el sitio de los controles, que sin encender no se ven, y se llega a él sin pasar por el texto, la
// fila ni se enciende: el dibujo gana. Yendo desde el texto, ganan los controles.

/** Un rectángulo en píxeles de la ventana, como el de getBoundingClientRect. */
export type Box = { left: number; top: number; right: number; bottom: number }

/** La primera de `boxes` que tiene el punto (`x`, `y`), bordes incluidos, por su puesto; -1 si
 *  ninguna. Una caja vacía (sin alto o sin ancho, como una nota sin nada que decir) no cuenta. */
export function lineAt(boxes: readonly Box[], x: number, y: number): number {
  return boxes.findIndex(
    (b) =>
      b.right > b.left &&
      b.bottom > b.top &&
      x >= b.left &&
      x <= b.right &&
      y >= b.top &&
      y <= b.bottom,
  )
}

/** Cómo queda la fila que señala el puntero: apagada, encendida, o encendida sin su fondo. */
export type Light = 'off' | 'lit' | 'see-through'

/** En qué parte de su fila está el puntero: su texto, sus controles o el hueco entre los dos. Una fila
 *  sin controles es toda texto. */
export type Spot = 'text' | 'gap' | 'controls'

/** Cómo queda la fila bajo el puntero. `drawing`, si se está dibujando; `overDrawing`, si el puntero
 *  está sobre el trazo de un dibujo; `spot`, en qué parte de ella está; `was`, si ya estaba
 *  encendida. */
export function lightOf(o: {
  drawing: boolean
  overDrawing: boolean
  spot: Spot
  was: boolean
}): Light {
  if (o.drawing) return 'off'
  if (o.spot === 'gap' && !o.was) return 'off'
  if (!o.overDrawing) return 'lit'
  return o.spot === 'controls' && !o.was ? 'off' : 'see-through'
}

/** Cuánto se puede desviar hacia una vecina, en píxeles, quien va del texto de una fila a sus
 *  controles: lo que mide una fila. */
const DRIFT = 16

/** Lo que tarda en mandar la fila de debajo si el ratón se para sobre su texto, en milisegundos. */
const PAUSE = 250

/** Si la fila encendida lo sigue estando con el puntero en `to`: en el hueco entre su texto y sus
 *  controles, siempre a su altura; y hasta DRIFT por encima o por debajo mientras, contando desde donde
 *  salió de su texto (`exit`), haya ido más hacia los controles que de lado. Se cuenta desde ahí, y no
 *  desde el movimiento anterior: despacio, cada uno es de un píxel, y el que cruza el borde puede ir solo
 *  de lado. En los textos y en los controles manda la fila que haya debajo. */
export function staysOn(
  row: Box,
  text: Box,
  controls: Box,
  exit: { x: number; y: number } | null,
  to: { x: number; y: number },
): boolean {
  if (to.x <= text.right || to.x >= controls.left) return false
  const off = offOf(row, to.y)
  if (off === 0) return true
  return exit !== null && off <= DRIFT && Math.abs(to.y - exit.y) <= to.x - exit.x
}

/** Lo que se sale la altura `y` de la fila `row`, en píxeles; 0, a su altura. */
const offOf = (row: Box, y: number) => Math.max(row.top - y, y - row.bottom, 0)

/** Lo que devuelve lightOnHover. */
export interface LegendHover {
  /** Vuelve a mirar con el puntero donde quedó: al empezar o acabar de dibujar. */
  refresh(): void
  /** Vuelve a apuntar qué filas hay, tras poner o quitar alguna. */
  watch(): void
  /** Quita sus oyentes y su observador, para cuando se destruye el gráfico. */
  stop(): void
}

export interface LegendHoverOptions {
  /** Si se está dibujando en la sección: entonces no se enciende nada. */
  drawing(): boolean
  /** Si el puntero está sobre el trazo o el punto de un dibujo de este gráfico. */
  overDrawing(): boolean
  /** La fila encendida pasa a ser `line` (null, ninguna). */
  changed?(line: HTMLElement | null): void
}

/** Las filas de la leyenda, cada una con su fondo: la de su título, la de la vela, una por
 *  indicador, el pie y las de las notas. */
const LINE = '.legend-row'

/** El sitio del texto y el de los controles de una fila; null si no los lleva. Recogida, la fila de una
 *  franja solo dice su nombre, que pone style.css y no tiene elemento: es todo lo que hay delante de los
 *  controles. */
function partsOf(line: HTMLElement): { text: Box; controls: Box } | null {
  const [text, controls] = ['.study-items', '.study-controls'].map((s) =>
    line.querySelector(s)?.getBoundingClientRect(),
  )
  if (!text || !controls) return null
  if (text.width > 0) return { text, controls }
  const { left, top, bottom } = line.getBoundingClientRect()
  return { text: { left, top, right: controls.left, bottom }, controls }
}

/** Enciende la fila de `legend` que señala el puntero, mirándolo con los movimientos sobre `area`,
 *  que la contiene junto al gráfico, y cada vez que una fila cambia de tamaño; y la que tiene el foco
 *  del teclado (`keyed`), si se llegó a ella navegando con él. */
export function lightOnHover(
  area: HTMLElement,
  legend: HTMLElement,
  o: LegendHoverOptions,
): LegendHover {
  /** Dónde está el puntero sobre `area`; fuera de ella, null. */
  let at: { x: number; y: number } | null = null
  /** Dónde estuvo por última vez sobre el texto de la fila encendida. */
  let exit: { x: number; y: number } | null = null
  let pause: ReturnType<typeof setTimeout> | undefined
  let lines: HTMLElement[] = []
  let lit: HTMLElement | null = null
  const turnOff = (line: HTMLElement | null) => line?.classList.remove('lit', 'see-through')
  const check = () => {
    clearTimeout(pause)
    let next: HTMLElement | null = null
    let light: Light = 'off'
    let onText = false
    if (at && !o.drawing()) {
      const { x, y } = at
      const under =
        lines[
          lineAt(
            lines.map((l) => l.getBoundingClientRect()),
            x,
            y,
          )
        ] ?? null
      const kept = lit && partsOf(lit)
      const row = lit?.getBoundingClientRect()
      if (lit && row && kept && staysOn(row, kept.text, kept.controls, exit, at)) {
        next = lit
        // Desviado hasta el texto de otra: si se para en él, es que va a esa.
        const text = under && under !== lit ? partsOf(under)?.text : null
        if (text && x <= text.right)
          pause = setTimeout(() => {
            exit = null
            check()
          }, PAUSE)
      } else next = under
      const parts = next && partsOf(next)
      const spot =
        !parts || x <= parts.text.right ? 'text' : x < parts.controls.left ? 'gap' : 'controls'
      onText = spot === 'text'
      light = lightOf({
        drawing: false,
        overDrawing: o.overDrawing(),
        spot,
        was: next === lit,
      })
    }
    if (light === 'off') next = null
    if (next === null || (next !== lit && !onText)) exit = null
    if (next && onText) exit = at
    if (next !== lit) turnOff(lit)
    next?.classList.add('lit')
    next?.classList.toggle('see-through', light === 'see-through')
    if (next === lit) return
    lit = next
    o.changed?.(lit)
  }
  const stopping = new AbortController()
  const { signal } = stopping
  const moved = (e: PointerEvent) => {
    at = { x: e.clientX, y: e.clientY }
    check()
  }
  area.addEventListener('pointermove', moved, { signal })
  // Si el gráfico se mueve hasta quedar bajo el puntero quieto (al cambiar la ventana de tamaño),
  // el navegador avisa con pointerenter, sin pointermove.
  area.addEventListener('pointerenter', moved, { signal })
  area.addEventListener(
    'pointerleave',
    () => {
      at = null
      check()
    },
    { signal },
  )
  // Lightweight Charts mueve la cruz con el mousemove, que llega tras el pointermove: la línea de
  // la vela, los valores y las notas se reescriben con la vela nueva después de mirar, y cambian de
  // ancho y de alto. Recoger la leyenda o cambiar el tamaño de la ventana también las cambia, sin
  // mover el ratón. Se vuelve a mirar entonces, tras el layout y antes de pintar, con el puntero
  // donde quedó (Ley-b, D1 y P1 de revisor-11).
  const resized = new ResizeObserver(() => {
    if (at) check()
  })
  const watch = () => {
    resized.disconnect()
    lines = [...legend.querySelectorAll<HTMLElement>(LINE)]
    for (const l of lines) resized.observe(l)
    if (lit && !lines.includes(lit)) {
      lit = null
      o.changed?.(null)
    }
  }
  watch()
  // El foco del teclado dentro también enciende su fila (la clase `keyed`), pero solo si se llegó a
  // ella navegando con el teclado, con Tab o una flecha. Cerrar con Esc una ventanita de la leyenda
  // devuelve el foco a su control, y con el ratón fuera no tiene que quedarse opaca; el siguiente
  // movimiento del ratón también la apaga (D2 y P5 de revisor-11, opción b).
  const page = legend.ownerDocument
  let navigating = false
  page.addEventListener(
    'keydown',
    (e) => {
      navigating = e.key === 'Tab' || e.key.startsWith('Arrow')
    },
    { capture: true, signal },
  )
  page.addEventListener(
    'pointerdown',
    () => {
      navigating = false
    },
    { capture: true, signal },
  )
  const unkey = () => {
    for (const line of legend.querySelectorAll('.keyed')) line.classList.remove('keyed')
  }
  legend.addEventListener(
    'focusin',
    (e) => {
      unkey()
      if (navigating && e.target instanceof Element) e.target.closest(LINE)?.classList.add('keyed')
    },
    { signal },
  )
  legend.addEventListener('focusout', unkey, { signal })
  page.addEventListener('pointermove', unkey, { signal })
  return {
    refresh: check,
    watch,
    stop: () => {
      clearTimeout(pause)
      stopping.abort()
      resized.disconnect()
    },
  }
}
