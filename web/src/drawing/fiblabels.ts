// Qué niveles de un Fibonacci llevan su etiqueta ("0.618 (101,302.40)"): con los niveles juntos (el
// dibujo pequeño, o la vista alejada), unas se pisarían con otras hasta no leerse.
// Se callan las que no caben; los niveles se siguen pintando todos. Sin DOM ni librería.

/** El alto que pide una etiqueta (12 px de letra), en píxeles: dos a menos de esto se pisan. */
export const FIB_LABEL_HEIGHT = 15

/** Los niveles que mandan, los últimos en callarse, en su orden. */
const FIRST = [0, 1, 0.5, 0.618]

/** Los niveles de `levels` (su coeficiente y su altura `y` en píxeles) cuya etiqueta se enseña: los
 *  de FIRST y luego los demás, de menor a mayor, cada uno si no pisa a otro ya puesto. */
export function shownFibLabels(levels: readonly { coeff: number; y: number }[]): Set<number> {
  const rank = (coeff: number) => {
    const at = FIRST.indexOf(coeff)
    return at < 0 ? FIRST.length : at
  }
  const placed: number[] = []
  const shown = new Set<number>()
  for (const { coeff, y } of [...levels].sort(
    (a, b) => rank(a.coeff) - rank(b.coeff) || a.coeff - b.coeff,
  )) {
    if (placed.some((other) => Math.abs(other - y) < FIB_LABEL_HEIGHT)) continue
    placed.push(y)
    shown.add(coeff)
  }
  return shown
}

/** Un dibujo con niveles, como lo da la librería: sus precios y lo que cambia sus niveles. */
export interface FibShape {
  kind: string
  prices: readonly number[]
  reverse: boolean
  /** Si sus niveles van en proporción al logaritmo del precio (`fibLevelsBasedOnLogScale`, solo en
   *  escala log). */
  log: boolean
}

/** El precio del nivel `coeff` de `shape`, como lo calcula la librería (0.11.2): el retroceso, del
 *  segundo punto (0) al primero (1); la extensión, desde el tercero, con lo que va del primero al
 *  segundo. Null si no es un Fibonacci con sus puntos. */
export function fibPrice(shape: FibShape, coeff: number): number | null {
  const { kind, prices, reverse } = shape
  const log = shape.log && prices.every((p) => p > 0)
  const [to, from] = log ? [Math.log, Math.exp] : [(x: number) => x, (x: number) => x]
  const [a, b, c] = prices.map((p) => to(p))
  if (kind === 'fib-retracement' && prices.length >= 2) {
    const [zero, one] = reverse ? [a, b] : [b, a]
    return from(zero + coeff * (one - zero))
  }
  if (kind === 'trend-based-fib-extension' && prices.length >= 3)
    return from(c + coeff * (reverse ? a - b : b - a))
  return null
}
