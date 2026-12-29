// La hoja de estilos de dockview-core, para la compilación (vite.config.ts) y para la prueba de
// contraste, que mide el texto sobre los fondos de su tema.
//
// dockview-core 8.8.3 no la publica para quien lo importa como módulo ES: solo la lleva su paquete
// UMD, como una cadena que inyecta al cargarse. Se saca de ahí sin ejecutar el UMD. Revisar al
// subir de versión.

import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'

/** Lee el CSS de dockview-core del paquete instalado. */
export function dockviewCss() {
  const umd = createRequire(import.meta.url).resolve('dockview-core/dist/dockview-core.js')
  const literal = readFileSync(umd, 'utf8').match(/textContent = ("(?:[^"\\]|\\.)*")/)?.[1]
  if (!literal) throw new Error(`no encuentro el CSS de dockview en ${umd}`)
  return JSON.parse(literal)
}
