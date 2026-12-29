// Cómo llegó el foco a lo que lo tiene: con el teclado (Tab, una flecha, Inicio o Fin) o con el ratón.
// Lo usan el anillo de foco (style.css, por `data-focus` en la raíz), Espacio (keys.ts) y el foco que se
// recupera al restaurar un panel (workspace.ts). `:focus-visible` no vale: Chrome lo enciende con cualquier
// tecla, aunque el foco lo dejara un clic, y antes de que la vean los oyentes de la página.

/** Lo último que hizo quien usa la página: una tecla que mueve el foco, un clic, u otra tecla. */
let last: 'keyboard' | 'pointer' | 'key' = 'key'
/** Con `last` en 'key', si al apretarla el foco lo tenía algo alcanzado con el teclado: lo que el código
 *  enfoque por ella (el marco, tras cerrar un gráfico con Intro en su ✕) lo hereda. */
let fromKeyboard = false
/** Las teclas que mueven el foco: también Inicio y Fin, en las pestañas. */
const MOVES = /^(Tab|Home|End|Arrow.*)$/
/** Cómo se llegó por última vez a cada elemento. Sin apuntar, lo puso el código tras otra tecla (un
 *  menú que se abre con un atajo): de ese, el anillo lo decide el navegador. */
const arrivals = new WeakMap<EventTarget, 'keyboard' | 'pointer'>()

/** Lo que recibe el foco con un clic. */
const FOCUSABLE = 'button, select, input, textarea, a[href], [tabindex]'

/** Si a `element` se llegó por última vez con el teclado. Si el foco le vuelve por código tras otra
 *  tecla (el que devuelve un menú al cerrarse con Esc), conserva lo que tenía: el ⚙ de un indicador
 *  abierto con el ratón y cerrado con Esc no es del teclado, y al que se llegó con Tab, abrió con Intro y
 *  cerró con Esc, sí. */
export const reachedByKeyboard = (element: EventTarget): boolean =>
  arrivals.get(element) === 'keyboard'

/** Empieza a apuntarlo, en toda la página, y pone `data-focus="pointer"` en la raíz mientras el foco es
 *  de un clic. Una sola vez, antes que cualquier otro oyente de teclas (entry.ts). */
export function trackFocus(): void {
  const root = document.documentElement
  const mark = (element: EventTarget) => {
    if (arrivals.get(element) === 'pointer') root.dataset.focus = 'pointer'
    else delete root.dataset.focus
  }
  window.addEventListener(
    'pointerdown',
    (e) => {
      last = 'pointer'
      // Lo pulsado, aunque no haya `focusin`: ya tenía el foco, o su botón anula el del clic y se lo da el
      // código más tarde (Multi Chart, al cerrar su menú con Esc).
      const pressed = (e.target as Element | null)?.closest?.(FOCUSABLE)
      if (!pressed) return
      arrivals.set(pressed, 'pointer')
      if (pressed === document.activeElement) mark(pressed)
    },
    true,
  )
  window.addEventListener(
    'keydown',
    (e) => {
      last = MOVES.test(e.key) ? 'keyboard' : 'key'
      const focused = document.activeElement
      fromKeyboard = focused !== null && reachedByKeyboard(focused)
    },
    true,
  )
  // Al volver a la ventana, el navegador repite el foco de lo que lo tenía: no es de la última tecla.
  window.addEventListener('blur', () => {
    last = 'key'
    fromKeyboard = false
  })
  window.addEventListener(
    'focusin',
    (e) => {
      if (!e.target) return
      if (last !== 'key') arrivals.set(e.target, last)
      else if (fromKeyboard) arrivals.set(e.target, 'keyboard')
      mark(e.target)
    },
    true,
  )
}
