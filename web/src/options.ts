// El menú de opciones ⚙, a la derecha de la barra de arriba: lo de la aplicación, no lo de los
// gráficos (los indicadores, en su leyenda). Interruptores guardados en el navegador (prefs.ts) y
// acciones.
// Cada entrada se añade con una llamada (`addToggle`, `addAction` o, con sus propios controles,
// `addBlock`) y explica qué hace al pasar el ratón, a la izquierda del menú, como las listas
// (help.ts). Se abre y se cierra con el ⚙ o con Alt+O; se cierra también con Esc o con un clic
// fuera.

import { type Help, hideHelp, setHelp } from './help'
import { k, keyText } from './keys'
import type { Pref } from './prefs'

/** Un interruptor: una opción encendida o apagada, guardada en `value`. */
export interface Toggle {
  label: string
  help: Help
  value: Pref<boolean>
  /** Tras cambiar (y guardar) el valor. */
  onChange?(on: boolean): void
}

/** Una acción: se ejecuta al pulsarla, y el menú se cierra. */
export interface Action {
  label: string
  help: Help
  run(): void
}

/** El menú ⚙ ya creado: su elemento y cómo llenarlo y abrirlo. */
export interface OptionsMenu {
  /** El ⚙ con su menú, para ponerlo en la barra. */
  element: HTMLElement
  addToggle(entry: Toggle): void
  addAction(entry: Action): void
  /** Añade un bloque con sus propios controles, que no cierran el menú (los espacios de trabajo,
   *  workspacemenu.ts). `refresh` lo pone al día cada vez que se abre el menú. */
  addBlock(element: HTMLElement, refresh?: () => void): void
  /** Abre el menú, o lo cierra si está abierto (Alt+O). */
  toggle(): void
}

setHelp('options', {
  title: `Options (${k('app.options')})`,
  text: 'Opciones del panel, guardadas en este navegador.',
  blocks: [
    {
      title: 'Qué hay',
      rows: [
        ['Help on hover', 'cuándo sale la ayuda'],
        ['Reset layout', 'la disposición de fábrica'],
        ['Workspace', 'espacios con nombre, en el disco: en cualquier navegador o puerto'],
      ],
    },
  ],
  warn:
    'No pasan a otro navegador, equipo ni dirección (otro puerto, o localhost en vez de ' +
    '127.0.0.1).',
})

/** Crea el ⚙ con su menú, aún vacío. */
export function createOptionsMenu(): OptionsMenu {
  const element = document.createElement('span')
  element.className = 'options'
  const button = document.createElement('button')
  // El icono settings de Material Symbols, en style.css; su nombre, en aria-label.
  button.className = 'options-button header-icon'
  button.setAttribute('aria-label', `Options (${keyText(k('app.options'))})`)
  button.dataset.help = 'options'
  const menu = document.createElement('div')
  menu.className = 'options-menu'
  // Un desplegable (disclosure) y no aria-haspopup, que anunciaría un role=menu con sus flechas.
  menu.id = 'options-menu'
  button.setAttribute('aria-controls', menu.id)
  menu.dataset.helpSide = ''
  menu.hidden = true
  element.append(button, menu)

  let open = false
  /** Ponen cada entrada como está guardada: al abrir el menú, por si cambió. */
  const refreshers: (() => void)[] = []
  const setOpen = (next: boolean) => {
    if (next) for (const refresh of refreshers) refresh()
    // Al ocultarse el menú, el foco que tenga dentro se perdería en la página.
    if (!next && menu.contains(document.activeElement)) button.focus()
    open = next
    menu.hidden = !open
    button.classList.toggle('on', open)
    button.setAttribute('aria-expanded', String(open))
    // Abierto, la ayuda del ⚙ taparía el menú.
    if (open) {
      hideHelp()
      delete button.dataset.help
    } else {
      button.dataset.help = 'options'
    }
  }
  setOpen(false)
  button.addEventListener('click', () => setOpen(!open))
  document.addEventListener('pointerdown', (e) => {
    if (!element.contains(e.target as Node)) setOpen(false)
  })
  document.addEventListener('keydown', (e) => e.key === 'Escape' && setOpen(false))

  /** Añade al menú una fila con su ayuda, bajo la clave `option:<label>`. */
  const addRow = (tag: 'div' | 'button', label: string, help: Help) => {
    const el = document.createElement(tag)
    el.className = 'option'
    el.dataset.help = `option:${label}`
    setHelp(el.dataset.help, help)
    menu.append(el)
    return el
  }
  return {
    element,
    toggle: () => setOpen(!open),
    addToggle({ label, help, value, onChange }) {
      const row = addRow('div', label, help)
      const box = document.createElement('input')
      box.type = 'checkbox'
      box.checked = value.get()
      refreshers.push(() => {
        box.checked = value.get()
      })
      box.addEventListener('change', () => {
        value.set(box.checked)
        onChange?.(box.checked)
      })
      const text = document.createElement('span')
      text.className = 'option-label'
      text.textContent = label
      const toggle = document.createElement('label')
      toggle.className = 'option-toggle'
      toggle.append(box, text)
      row.append(toggle)
    },
    addAction({ label, help, run }) {
      const item = addRow('button', label, help)
      item.textContent = label
      item.addEventListener('click', () => {
        setOpen(false)
        run()
      })
    },
    addBlock(block, refresh) {
      menu.append(block)
      if (refresh) refreshers.push(refresh)
    },
  }
}
