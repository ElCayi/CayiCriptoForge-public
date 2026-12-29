// La entrada de la interfaz: pone los colores del tema (theme.ts) como variables de CSS, empieza a
// apuntar cómo llega el foco (focus.ts, antes que cualquier otro oyente de teclas) y carga la
// página que pide la URL (site.ts): Data con `?page=data` (Hd-2) o, si no, Lab (main.ts). Cada una,
// en su trozo: Data no carga los gráficos.

import './style.css'
import { trackFocus } from './focus'
import { pageOf } from './site'
import { COLORS } from './theme'

for (const [name, color] of Object.entries(COLORS)) {
  document.documentElement.style.setProperty(`--${name}`, color)
}

trackFocus()

if (pageOf(location.search) === 'data') void import('./datapage')
else void import('./main')
