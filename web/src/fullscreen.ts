// La pantalla completa del navegador (⛶, `Space w F`), solo con un panel maximizado: maximizar llena la
// ventana (workspace.ts) y esto le quita además las barras del navegador.
//
// En pantalla completa, Esc sale de ella antes de llegar a la página, y en el panel Esc es soltar la
// herramienta o cerrar lo abierto. Donde se puede (Chromium, `navigator.keyboard.lock`), se le pide: Esc
// corto es del panel, y mantenido unos dos segundos, sale. Donde no (Firefox), Esc sale, y la ficha del
// botón lo dice.

/** Lo de la Keyboard Lock API, que TypeScript no trae (solo la tiene Chromium). */
interface KeyboardLock {
  lock?(codes: string[]): Promise<void>
  unlock?(): void
}

const keyboard = (): KeyboardLock | undefined =>
  (navigator as Navigator & { keyboard?: KeyboardLock }).keyboard

/** Si está puesta (por el panel: la de F11, la página no la ve). */
export const inFullscreen = (): boolean => document.fullscreenElement !== null

const listeners = new Set<() => void>()
const tell = () => {
  for (const cb of listeners) cb()
}

/** Si, estando puesta, Esc corto es del panel y hay que mantenerlo para salir. */
let held = typeof keyboard()?.lock === 'function'
export const escapeHeld = (): boolean => held

/** La pone. Falla si el navegador no quiere (pide un clic o una tecla de la persona). */
async function enter(): Promise<void> {
  await document.documentElement.requestFullscreen({ navigationUI: 'hide' })
  // Rechazado (sin permiso) o sin él: Esc sale, como siempre en un navegador.
  held = await (keyboard()
    ?.lock?.(['Escape'])
    .then(
      () => true,
      () => false,
    ) ?? false)
  tell()
}

/** La quita, si está. */
export async function leaveFullscreen(): Promise<void> {
  if (inFullscreen()) await document.exitFullscreen()
}

/** La pone o la quita. */
export const toggleFullscreen = (): Promise<void> => (inFullscreen() ? leaveFullscreen() : enter())

/** Avisa cada vez que se pone o se quita, también con Esc, y cuando se sabe si el navegador cede Esc
 *  (escapeHeld). Devuelve cómo dejar de avisar. */
export function onFullscreenChange(cb: () => void): () => void {
  listeners.add(cb)
  return () => listeners.delete(cb)
}

document.addEventListener('fullscreenchange', () => {
  if (!inFullscreen()) keyboard()?.unlock?.()
  tell()
})
