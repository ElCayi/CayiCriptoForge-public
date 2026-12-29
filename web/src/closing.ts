// La pausa de las ✕ tras cerrarse algo (la de un gráfico, pricepanel.ts; las de las pestañas,
// workspace.ts): lo que queda se recoloca, y otra ✕ puede caer justo bajo el ratón, así que el segundo
// clic de un doble clic cerraría dos. Es de todas a la vez, sea cual sea la que quede debajo.

/** Lo que dura, en milisegundos. */
const PAUSE_MS = 400

let until = Number.NEGATIVE_INFINITY

/** Algo se acaba de cerrar. Se llama al acabar de cerrarlo, que puede bloquear la página más que la propia
 *  pausa. */
export const markClosed = (): void => {
  until = performance.now() + PAUSE_MS
}

/** Si el clic `e` cae en la pausa. Cuenta cuándo se dio, no cuándo se atiende: uno que esperaba a que
 *  acabara el cierre, también. */
export const tooSoon = (e: Event): boolean => e.timeStamp < until
