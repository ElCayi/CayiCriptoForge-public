// Las cuentas de la barra de dibujo en una ventana baja (bar.ts): cuánto puede medir, si queda algo
// por ver y dónde caen sus listas. Sin DOM, para las pruebas (barscroll.test.mjs).

/** Lo que ocupa el pie fijo de la barra, « con su margen de abajo (px; lo mismo en style.css): lo
 *  menos que mide la barra, por poco que se vea de la sección. */
export const BAR_FOOT = 38

/** El hueco entre una lista (o la pregunta de Delete drawings…) y el borde de la ventana. */
const MARGIN = 6

/** El alto que le cabe a la barra: lo que se ve de su sitio, que va de `top` a `bottom` (px desde el
 *  borde de arriba de la ventana), en una ventana de alto `inner`; nunca menos que su pie. */
export function barRoom(top: number, bottom: number, inner: number): number {
  return Math.max(BAR_FOOT, Math.min(bottom, inner) - Math.max(top, 0))
}

/** Si queda algo por ver por arriba y por abajo de lo que se desplaza. Con zoom, el navegador deja
 *  fracciones de píxel en los extremos: menos de 1 px no cuenta. */
export function moreToSee(
  scrollTop: number,
  clientHeight: number,
  scrollHeight: number,
): { above: boolean; below: boolean } {
  return { above: scrollTop >= 1, below: scrollHeight - clientHeight - scrollTop >= 1 }
}

/** Lo que mide el difuminado de un borde (px; lo mismo en style.css): bajo él, un botón no se ve
 *  entero. */
export const FADE = 28

/** Lo que sobresale del botón su anillo de foco (px; lo mismo en style.css). */
export const RING = 2

/** El `scrollTop` con el que un botón que va de `top` a `bottom` (px desde el principio de lo que se
 *  desplaza) se ve entero, con su anillo, y fuera de los difuminados, moviendo lo justo; el que hay
 *  si ya se ve así. En los extremos el navegador lo recorta, y allí no hay difuminado. */
export function scrollToSee(
  top: number,
  bottom: number,
  scrollTop: number,
  clientHeight: number,
): number {
  const room = FADE + RING
  if (top - room < scrollTop) return top - room
  return Math.max(scrollTop, bottom + room - clientHeight)
}

/** El `top` de una lista de alto `height` que querría empezar en `top`: ahí o, si se sale de una
 *  ventana de alto `inner`, lo justo más arriba para caber entera. */
export function popupTop(top: number, height: number, inner: number): number {
  return Math.round(Math.max(MARGIN, Math.min(top, inner - height - MARGIN)))
}

/** Los píxeles de un giro de la rueda: `mode` es el `deltaMode` del evento (0, píxeles; 1, líneas,
 *  de un botón cada tres; 2, páginas, de `page` px). */
export function wheelPixels(delta: number, mode: number, page: number): number {
  return delta * (mode === 1 ? 40 / 3 : mode === 2 ? page : 1)
}
