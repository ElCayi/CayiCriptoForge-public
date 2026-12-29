// El header, el mismo en todas las páginas del panel: el logo, los
// sitios y, a la derecha, la luna y lo que ponga cada página (en Lab, el ? y el ⚙). Solo
// navegación: cada sitio es una página, nunca un panel (Hd-1, 2026-11-30), y se va a otra con su
// URL y una recarga entera (Hd-2): Lab, `/` (se reabre como se dejó, saved.ts); Data,
// `/?page=data`.

import logoUrl from './assets/logo.png'
import { button } from './dom'
import { type Help, setHelp } from './help'

/** Las páginas del panel. */
export type Page = 'lab' | 'data'

/** Las páginas del header, en el orden del camino (Bar-2 = a y Bar-3 = a, Cayi, 2026-11-30: solo
 *  las que existen; luego, Incubation · Paper · Live · Alerts · Reports). **Solo páginas, nunca
 *  paneles**:
 *  Trials es un panel de Lab y no va aquí. `search`, la URL de cada
 *  una. */
const SITES: { id: Page; title: string; search: string; help: Help }[] = [
  {
    id: 'lab',
    title: 'Lab',
    search: '',
    help: {
      title: 'Lab',
      text: 'El laboratorio de backtests: el run con sus gráficos, su ficha y sus pruebas.',
      blocks: [
        {
          title: 'Qué ves',
          rows: [
            ['la barra de debajo', 'el run, Reset y los mensajes'],
            ['los paneles', 'Chart, Equity, Run, Trials y Trades'],
            ['al volver', 'como lo dejaste'],
          ],
        },
      ],
    },
  },
  {
    id: 'data',
    title: 'Data',
    search: '?page=data',
    help: {
      title: 'Data',
      text: 'Qué datos hay en el catálogo: cada instrumento, sus marcos y su funding.',
      blocks: [
        {
          title: 'Qué ves',
          rows: [
            ['From, To', 'la primera y la última vela de cada marco, en UTC'],
            ['Hyperliquid 1m', 'cuánto hace de su última vela en este PC, no en el servidor'],
            ['↻', 'lo vuelve a leer'],
          ],
        },
      ],
    },
  },
]

/** La página que pide la URL: Data con `?page=data`; si no, Lab. */
export function pageOf(search: string): Page {
  return new URLSearchParams(search).get('page') === 'data' ? 'data' : 'lab'
}

/** Crea el header con `here` encendido. Lo que la página quiera a la derecha va en `tools`, tras la
 *  luna. */
export function siteHeader(here: Page): { element: HTMLElement; tools: HTMLElement } {
  const element = document.createElement('nav')
  element.className = 'site'
  element.setAttribute('aria-label', 'Sites')
  const logo = document.createElement('img')
  logo.className = 'logo'
  logo.alt = 'CayiCriptoForge'
  logo.src = logoUrl
  // Su tamaño (el doble de lo que se ve, para pantallas densas): reserva su sitio antes de cargar.
  logo.width = 380
  logo.height = 60
  const sites = document.createElement('span')
  sites.className = 'sites'
  for (const site of SITES) {
    // En la suya, un clic no hace nada; en otra, va a ella.
    const b = button(site.title, '', () => {
      if (site.id !== here) location.search = site.search
    })
    b.className = 'site-link'
    b.dataset.help = `site:${site.id}`
    setHelp(b.dataset.help, site.help)
    if (site.id === here) {
      b.classList.add('on')
      b.setAttribute('aria-current', 'page')
    }
    sites.append(b)
  }
  const tools = document.createElement('span')
  tools.className = 'site-tools'
  tools.append(themeButton())
  element.append(logo, sites, tools)
  return { element, tools }
}

/** La luna:
 *  un botón tenue y `aria-disabled` que no
 *  hace nada; su nombre y su ficha lo dicen. Se puede enfocar, como los demás, pero se anuncia
 *  desactivado. */
function themeButton(): HTMLButtonElement {
  const b = button('', '', () => {})
  b.className = 'theme-button header-icon'
  b.setAttribute('aria-label', 'Light theme: not built yet')
  b.setAttribute('aria-disabled', 'true')
  b.dataset.help = 'theme'
  setHelp(b.dataset.help, {
    title: 'Light theme',
    text: 'El tema claro: aún sin hacer, así que la luna no hace nada.',
  })
  return b
}
