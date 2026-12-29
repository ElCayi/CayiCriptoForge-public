// Solo compila: la interfaz la sirve el servidor del panel (python -m cayiforge.panel) en el
// mismo puerto que la API.
import { defineConfig, type Plugin } from 'vite'
import { dockviewCss } from './dockview-css.mjs'

/** `import 'virtual:dockview.css'`: la hoja de estilos de dockview-core (`dockview-css.mjs`). */
function dockviewCssPlugin(): Plugin {
  const id = '\0dockview.css'
  return {
    name: 'dockview-css',
    resolveId: (source) => (source === 'virtual:dockview.css' ? id : null),
    load: (source) => (source === id ? dockviewCss() : null),
  }
}

export default defineConfig({
  plugins: [dockviewCssPlugin()],
  // Es local: el tamaño del paquete (dockview + Lightweight Charts, ~530 kB) no importa.
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    chunkSizeWarningLimit: 1000,
    // El logo y el favicon, siempre en su archivo con hash y servidos por el panel, nunca dentro
    // del HTML o del JS como data: (Vite lo hace con los de menos de 4 KiB).
    assetsInlineLimit: 0,
  },
})
