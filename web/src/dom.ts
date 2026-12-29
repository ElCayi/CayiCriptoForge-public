// Piezas de DOM que comparten la página y los controles.

export function button(label: string, title: string, onClick: () => void): HTMLButtonElement {
  const b = document.createElement('button')
  b.textContent = label
  b.title = title
  b.addEventListener('click', onClick)
  return b
}

/** Un elemento `tag` con su clase y, si se da, su texto. */
export function el<K extends keyof HTMLElementTagNameMap>(tag: K, className: string, text = '') {
  const e = document.createElement(tag)
  e.className = className
  if (text) e.textContent = text
  return e
}

/** El contenido de un panel: un gráfico con lo que va encima (leyenda, botones). */
export function host(chart: HTMLElement, ...overlays: HTMLElement[]): HTMLElement {
  const el = document.createElement('div')
  el.className = 'host'
  chart.classList.add('chart')
  el.append(chart, ...overlays)
  return el
}
