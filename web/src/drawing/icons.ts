// Los iconos de la barra de dibujo (barra-diseno.md §1): los de Material Symbols donde los hay
// (Google, Apache-2.0: https://github.com/google/material-design-icons, symbols/web/*/
// materialsymbolsoutlined, solo su trazado, en su caja 0 -960 960 960) y los nuestros donde no (en
// una caja de 24, a trazo; las líneas rectas, en múltiplos de 0,8, que a 20 px y a escala 1,5 caen en
// píxeles enteros de la pantalla). Se pintan como SVG por DOM (createElementNS): ni `style=` ni `<style>`,
// que la CSP no deja.

const SVG = 'http://www.w3.org/2000/svg'

/** Un icono: el trazado de Material (relleno) o los nuestros (líneas a trazo y puntos). */
export type Icon =
  | { material: string }
  | { own: readonly string[]; dots?: readonly [number, number][]; fill?: readonly string[] }

/** Los de Material Symbols, por su nombre. */
const MATERIAL = {
  add: 'M440-440H200v-80h240v-240h80v240h240v80H520v240h-80v-240Z',
  delete:
    'M280-120q-33 0-56.5-23.5T200-200v-520h-40v-80h200v-40h240v40h200v80h-40v520q0 33-23.5 56.5T680-120H280Zm400-600H280v520h400v-520ZM360-280h80v-360h-80v360Zm160 0h80v-360h-80v360ZM280-720v520-520Z',
  horizontal_rule: 'M160-440v-80h640v80H160Z',
  keyboard_double_arrow_left:
    'M440-240 200-480l240-240 56 56-183 184 183 184-56 56Zm264 0L464-480l240-240 56 56-183 184 183 184-56 56Z',
  keyboard_double_arrow_right:
    'M383-480 200-664l56-56 240 240-240 240-56-56 183-184Zm264 0L464-664l56-56 240 240-240 240-56-56 183-184Z',
  lock: 'M240-80q-33 0-56.5-23.5T160-160v-400q0-33 23.5-56.5T240-640h40v-80q0-83 58.5-141.5T480-920q83 0 141.5 58.5T680-720v80h40q33 0 56.5 23.5T800-560v400q0 33-23.5 56.5T720-80H240Zm0-80h480v-400H240v400Zm240-120q33 0 56.5-23.5T560-360q0-33-23.5-56.5T480-440q-33 0-56.5 23.5T400-360q0 33 23.5 56.5T480-280ZM360-640h240v-80q0-50-35-85t-85-35q-50 0-85 35t-35 85v80ZM240-160v-400 400Z',
  lock_open:
    'M240-640h360v-80q0-50-35-85t-85-35q-50 0-85 35t-35 85h-80q0-83 58.5-141.5T480-920q83 0 141.5 58.5T680-720v80h40q33 0 56.5 23.5T800-560v400q0 33-23.5 56.5T720-80H240q-33 0-56.5-23.5T160-160v-400q0-33 23.5-56.5T240-640Zm0 480h480v-400H240v400Zm240-120q33 0 56.5-23.5T560-360q0-33-23.5-56.5T480-440q-33 0-56.5 23.5T400-360q0 33 23.5 56.5T480-280ZM240-160v-400 400Z',
  rectangle: 'M80-160v-640h800v640H80Zm80-80h640v-480H160v480Zm0 0v-480 480Z',
  sell: 'M856-390 570-104q-12 12-27 18t-30 6q-15 0-30-6t-27-18L103-457q-11-11-17-25.5T80-513v-287q0-33 23.5-56.5T160-880h287q16 0 31 6.5t26 17.5l352 353q12 12 17.5 27t5.5 30q0 15-5.5 29.5T856-390ZM513-160l286-286-353-354H160v286l353 354ZM260-640q25 0 42.5-17.5T320-700q0-25-17.5-42.5T260-760q-25 0-42.5 17.5T200-700q0 25 17.5 42.5T260-640Zm220 160Z',
  sticky_note_2:
    'M200-200h360v-200h200v-360H200v560Zm0 80q-33 0-56.5-23.5T120-200v-560q0-33 23.5-56.5T200-840h560q33 0 56.5 23.5T840-760v400L600-120H200Zm80-280v-80h200v80H280Zm0-160v-80h400v80H280Zm-80 360v-560 560Z',
  straighten:
    'M160-240q-33 0-56.5-23.5T80-320v-320q0-33 23.5-56.5T160-720h640q33 0 56.5 23.5T880-640v320q0 33-23.5 56.5T800-240H160Zm0-80h640v-320H680v160h-80v-160h-80v160h-80v-160h-80v160h-80v-160H160v320Zm120-160h80-80Zm160 0h80-80Zm160 0h80-80Zm-120 0Z',
  text_fields:
    'M280-160v-520H80v-120h520v120H400v520H280Zm360 0v-320H520v-120h360v120H760v320H640Z',
  trending_up:
    'm136-240-56-56 296-298 160 160 208-206H640v-80h240v240h-80v-104L536-320 376-480 136-240Z',
  visibility:
    'M480-320q75 0 127.5-52.5T660-500q0-75-52.5-127.5T480-680q-75 0-127.5 52.5T300-500q0 75 52.5 127.5T480-320Zm0-72q-45 0-76.5-31.5T372-500q0-45 31.5-76.5T480-608q45 0 76.5 31.5T588-500q0 45-31.5 76.5T480-392Zm0 192q-146 0-266-81.5T40-500q54-137 174-218.5T480-800q146 0 266 81.5T920-500q-54 137-174 218.5T480-200Zm0-300Zm0 220q113 0 207.5-59.5T832-500q-50-101-144.5-160.5T480-720q-113 0-207.5 59.5T128-500q50 101 144.5 160.5T480-280Z',
  visibility_off:
    'm644-428-58-58q9-47-27-88t-93-32l-58-58q17-8 34.5-12t37.5-4q75 0 127.5 52.5T660-500q0 20-4 37.5T644-428Zm128 126-58-56q38-29 67.5-63.5T832-500q-50-101-143.5-160.5T480-720q-29 0-57 4t-55 12l-62-62q41-17 84-25.5t90-8.5q151 0 269 83.5T920-500q-23 59-60.5 109.5T772-302Zm20 246L624-222q-35 11-70.5 16.5T480-200q-151 0-269-83.5T40-500q21-53 53-98.5t73-81.5L56-792l56-56 736 736-56 56ZM222-624q-29 26-53 57t-41 67q50 101 143.5 160.5T480-280q20 0 39-2.5t39-5.5l-36-38q-11 3-21 4.5t-21 1.5q-75 0-127.5-52.5T300-500q0-11 1.5-21t4.5-21l-84-82Zm319 93Zm-151 75Z',
} as const

const m = (name: keyof typeof MATERIAL): Icon => ({ material: MATERIAL[name] })

/** Los iconos, por herramienta (su `kind`) o utilidad. */
export const ICONS: Record<string, Icon> = {
  cross: m('add'),
  'trend-line': {
    own: ['M5 19L19 5'],
    dots: [
      [5, 19],
      [19, 5],
    ],
  },
  ray: {
    own: ['M5 17L21 7'],
    dots: [
      [5, 17],
      [12, 12.6],
    ],
  },
  'horizontal-line': m('horizontal_rule'),
  'horizontal-ray': { own: ['M6 12H22'], dots: [[6, 12]] },
  'vertical-line': { own: ['M12 3V21'], dots: [[12, 12]] },
  'parallel-channel': {
    own: ['M3 15L15 4', 'M9 20L21 9', 'M6 17.5L18 6.5'],
    dots: [
      [3, 15],
      [21, 9],
    ],
  },
  'fib-retracement': { own: ['M3 4.8H21', 'M3 9.6H21', 'M3 14.4H21', 'M3 19.2H21', 'M5 19L19 5'] },
  'trend-based-fib-extension': {
    own: ['M3 19L9 8L13 14', 'M14 4.8H22', 'M14 9.6H22', 'M14 14.4H22'],
    dots: [
      [3, 19],
      [9, 8],
      [13, 14],
    ],
  },
  'long-position': { own: ['M4 12H20', 'M4 4H20V20H4Z'], fill: ['M4 4H20V12H4Z'] },
  'short-position': { own: ['M4 12H20', 'M4 4H20V20H4Z'], fill: ['M4 12H20V20H4Z'] },
  'position-forecast': { own: ['M4 17L18 7', 'M14 7H18V11'], dots: [[4, 17]] },
  'date-and-price-range': { own: ['M4 4H20V20H4Z', 'M12 7V17', 'M7 12H17', 'M10 9L12 7L14 9'] },
  rectangle: m('rectangle'),
  path: m('trending_up'),
  text: m('text_fields'),
  pin: m('sticky_note_2'),
  'price-label': m('sell'),
  ruler: m('straighten'),
  magnet: {
    own: [
      'M5.6 4V12A6.4 6.4 0 0 0 18.4 12V4',
      'M10.4 4V12A1.6 1.6 0 0 0 13.6 12V4',
      'M5.6 7.2H10.4',
      'M13.6 7.2H18.4',
    ],
  },
  stay: { own: ['M4 20L8 19L19 8L16 5L5 16Z', 'M14 7L17 10'], dots: [[20, 20]] },
  lock: m('lock'),
  unlock: m('lock_open'),
  hide: m('visibility_off'),
  show: m('visibility'),
  delete: m('delete'),
  fold: m('keyboard_double_arrow_left'),
  unfold: m('keyboard_double_arrow_right'),
}

/** Un elemento SVG `tag` con sus atributos. */
function svgElement<K extends keyof SVGElementTagNameMap>(
  tag: K,
  attributes: Record<string, string>,
): SVGElementTagNameMap[K] {
  const e = document.createElementNS(SVG, tag)
  for (const [name, value] of Object.entries(attributes)) e.setAttribute(name, value)
  return e
}

/** El SVG del icono `name` (vacío si no hay), con la clase `draw-icon`. */
export function iconSvg(name: string): SVGSVGElement {
  const svg = svgElement('svg', { class: 'draw-icon', 'aria-hidden': 'true' })
  const icon = ICONS[name]
  if (!icon) return svg
  if ('material' in icon) {
    svg.setAttribute('viewBox', '0 -960 960 960')
    svg.append(svgElement('path', { d: icon.material, class: 'draw-icon-fill' }))
    return svg
  }
  svg.setAttribute('viewBox', '0 0 24 24')
  for (const d of icon.fill ?? []) svg.append(svgElement('path', { d, class: 'draw-icon-area' }))
  for (const d of icon.own) svg.append(svgElement('path', { d, class: 'draw-icon-line' }))
  for (const [x, y] of icon.dots ?? [])
    svg.append(
      svgElement('circle', { cx: String(x), cy: String(y), r: '1.8', class: 'draw-icon-dot' }),
    )
  return svg
}
