// Cómo se reparte el alto de un gráfico entre su panel principal y los de debajo (applyHeights en
// lwc/timechart.ts), sin la librería: así se prueba en node.

/** Alto de fábrica de cada panel bajo el principal; este se queda con el resto. */
export const LOWER_PANE_HEIGHT = 90

/** Lo que se le deja como poco al panel principal al dar su altura a los de debajo, en píxeles. */
export const MIN_MAIN_PANE = 60

/** Lo menos que mide un panel de debajo, en píxeles: lo que deja la librería (5.2.1) al arrastrar
 *  su separador. */
export const MIN_LOWER_PANE = 30

/** Lo menos que miden las velas de un gráfico en su alto mínimo (Hd-20; CANDLES_MIN, en
 *  pageheight.ts, con el píxel que la librería deja sin usar). Por encima, los paneles de debajo
 *  tienen su alto entero. */
export const CANDLES_PANE = 192

/** Hasta dónde se aprieta un gráfico que comparte su columna con otro:
 *  los paneles de debajo, hasta 40 px cada uno (su leyenda y un trazo legible), y
 *  luego las velas, hasta 108 (carril-perfil, ronda 7: con lo fijo de un Chart, 109 px, su suelo
 *  es 300 con Volume y %B, y tres en filas caben en el pliegue de 1600×1000, 901). */
export const SQUEEZED_LOWER_PANE = 40
export const SQUEEZED_CANDLES_PANE = 108

const sum = (heights: readonly number[]) => heights.reduce((total, h) => total + h, 0)

/** Las alturas de los paneles para repartir `total` píxeles, la del principal primero: cada uno de
 *  debajo, la suya de `lower`, y el principal, lo que quede. Si no caben (una altura guardada en
 *  una pantalla alta que se abre en una baja), cada uno de debajo se queda con MIN_LOWER_PANE y lo
 *  que sobre para el principal de MIN_MAIN_PANE se reparte en proporción a lo que pedían de más:
 *  ninguno se queda en 0.
 *
 *  Un gráfico apretado (`squeezed`: comparte su columna con otro, Hd-28a) cede antes: si al
 *  principal le quedan menos de CANDLES_PANE, ceden primero los de debajo, todos a la vez y en
 *  proporción a lo que tienen por encima de SQUEEZED_LOWER_PANE, hasta él (uno más bajo se queda
 *  como está); y luego las velas, hasta SQUEEZED_CANDLES_PANE. Más abajo de eso (no debería: el
 *  mínimo de su grupo lo impide y la página baja), como los demás. Solo con `squeezed`: uno solo
 *  nunca baja de su mínimo, pero mientras crece hasta él (tras subir un panel de debajo) sus
 *  paneles no deben ceder. */
export function fitPaneHeights(total: number, lower: number[], squeezed = false): number[] {
  const wanted = lower.map((h) => Math.max(MIN_LOWER_PANE, h))
  const asked = sum(wanted)
  if (squeezed && total - asked < CANDLES_PANE) {
    const floors = wanted.map((h) => Math.min(h, SQUEEZED_LOWER_PANE))
    const above = wanted.map((h, i) => h - floors[i])
    const room = total - CANDLES_PANE - sum(floors)
    if (room >= 0 && sum(above) > 0) {
      const kept = floors.map((f, i) => f + Math.floor((above[i] * room) / sum(above)))
      return [total - sum(kept), ...kept]
    }
    if (total - sum(floors) >= SQUEEZED_CANDLES_PANE) return [total - sum(floors), ...floors]
  }
  const room = total - MIN_MAIN_PANE
  const floor = MIN_LOWER_PANE * wanted.length
  const fitted =
    asked <= room
      ? wanted
      : wanted.map(
          (h) =>
            MIN_LOWER_PANE +
            Math.floor(((h - MIN_LOWER_PANE) * Math.max(0, room - floor)) / (asked - floor)),
        )
  return [Math.max(MIN_MAIN_PANE, total - sum(fitted)), ...fitted]
}
