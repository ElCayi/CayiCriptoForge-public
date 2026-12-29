// Para importar en node (las pruebas y smoke.mjs) un módulo de src/ que importa otros: src/ los
// importa sin extensión, como pide Vite, y node no la añade. Este gancho se la pone a los que
// importa un módulo de src/ (y un directorio, './charts', es su index.ts, como en Vite). Se
// importa antes de importar el módulo, y este con import(): las importaciones estáticas se
// resuelven todas antes de que corra nada.

import { registerHooks } from 'node:module'

registerHooks({
  resolve: (specifier, context, next) => {
    if (!(/^\.\.?\/[^.]+$/.test(specifier) && context.parentURL?.includes('/src/')))
      return next(specifier, context)
    try {
      return next(`${specifier}.ts`, context)
    } catch (e) {
      if (e?.code !== 'ERR_MODULE_NOT_FOUND') throw e
      return next(`${specifier}/index.ts`, context)
    }
  },
})
