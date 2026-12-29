// Indicadores técnicos sobre las velas que hay, como los de TradingView: medias (SMA, EMA),
// Bollinger y si una vela sube o baja. Solo números, sin DOM ni librería de gráficos (studies.ts
// dice cuáles salen y charts/ los pinta).
//
// Cada uno recibe los valores en el orden de las velas y devuelve uno por vela, null mientras no
// hay velas suficientes (el calentamiento). Un hueco de datos (docs/panel.md) no los reinicia ni
// se rellena: se calcula sobre las velas que hay, una tras otra, como hace TradingView con las
// velas que tiene.

/** Las tres líneas de las bandas de Bollinger, cada una con un valor por vela. */
export interface Bollinger {
  middle: (number | null)[]
  upper: (number | null)[]
  lower: (number | null)[]
}

/** Comprueba que `length` sirve como número de velas: un entero de 1 en adelante. */
function checkLength(length: number) {
  if (!Number.isInteger(length) || length < 1)
    throw new RangeError(`length must be a positive integer, got ${length}`)
}

/** La media de `values` de `from` (incluida) a `to` (excluida). */
function mean(values: number[], from: number, to: number): number {
  let sum = 0
  for (let i = from; i < to; i++) sum += values[i]
  return sum / (to - from)
}

/** Media simple de las últimas `length` velas (`ta.sma` de TradingView). */
export function sma(values: number[], length: number): (number | null)[] {
  checkLength(length)
  return values.map((_, i) => (i + 1 < length ? null : mean(values, i + 1 - length, i + 1)))
}

/** Media exponencial de `length` velas, con el alfa de `ta.ema` de TradingView: 2 / (length + 1).
 *
 *  Empieza en la vela `length` con la media simple de las `length` primeras, como TA-Lib
 *  (https://ta-lib.org/functions/ema.html: "Seed: EMA = SMA of first period bars"); antes, null.
 *  Si un gráfico de TradingView siembra igual, sin comprobar: la referencia de Pine (`ta.ema`) da
 *  como equivalente una que arranca en la primera vela con su cierre. Las dos se juntan al
 *  alejarse del principio (la diferencia se multiplica por 1 − alfa en cada vela). */
export function ema(values: number[], length: number): (number | null)[] {
  checkLength(length)
  const alpha = 2 / (length + 1)
  const out: (number | null)[] = values.map(() => null)
  if (values.length < length) return out
  let last = mean(values, 0, length)
  out[length - 1] = last
  for (let i = length; i < values.length; i++) {
    last = alpha * values[i] + (1 - alpha) * last
    out[i] = last
  }
  return out
}

/** Desviación típica poblacional (divide entre `length`, no entre `length` − 1) de las últimas
 *  `length` velas: `ta.stdev` de TradingView, cuyo `biased` es true de fábrica. Con todas iguales
 *  (velas planas), 0 exacto. */
export function stdev(values: number[], length: number): (number | null)[] {
  checkLength(length)
  return values.map((_, i) => {
    if (i + 1 < length) return null
    const from = i + 1 - length
    // La media de 20 cierres iguales a 100000.37 no da 100000.37 en coma flotante, y quedaría una
    // desviación de 4e-11 que el %B convertiría en una posición inventada.
    if (values.slice(from, i + 1).every((v) => v === values[i])) return 0
    const m = mean(values, from, i + 1)
    let squares = 0
    for (let j = from; j <= i; j++) squares += (values[j] - m) ** 2
    return Math.sqrt(squares / length)
  })
}

/** Bandas de Bollinger (`ta.bb` de TradingView): la media simple de `length` velas y, encima y
 *  debajo, `mult` desviaciones típicas poblacionales de esas mismas velas. */
export function bollinger(values: number[], length: number, mult: number): Bollinger {
  const middle = sma(values, length)
  const dev = stdev(values, length)
  const band = (sign: number) =>
    middle.map((m, i) => {
      const d = dev[i]
      return m === null || d === null ? null : m + sign * mult * d
    })
  return { middle, upper: band(1), lower: band(-1) }
}

/** %B de Bollinger: dónde cierra cada vela respecto a sus bandas, (cierre − baja) / (alta − baja),
 *  con las bandas de `bollinger(values, length, mult)`. 0 es la banda baja, 1 la alta y 0,5 la
 *  media; por debajo de 0 o por encima de 1, fuera de las bandas. Definición de John Bollinger,
 *  como el "Bollinger Bands %B" de TradingView
 *  (https://www.tradingview.com/support/solutions/43000501971-bollinger-bands-b-b/:
 *  "%b = (Current Price - Lower Band) / (Upper Band - Lower Band)").
 *
 *  Null en el calentamiento, como las bandas, y también con las bandas cerradas (velas planas: la
 *  división sería entre 0): ahí el cierre no está en ninguna posición entre ellas.
 *
 *  El cuarto argumento, las bandas de esos mismos parámetros si ya están calculadas (las que se
 *  pintan), para no volver a hacerlo. */
export function percentB(
  values: number[],
  length: number,
  mult: number,
  { upper, lower } = bollinger(values, length, mult),
): (number | null)[] {
  return values.map((close, i) => {
    const [top, bottom] = [upper[i], lower[i]]
    if (top === null || bottom === null || top === bottom) return null
    return (close - bottom) / (top - bottom)
  })
}

/** Si la vela sube: cierra por encima de su apertura o igual (la plana cuenta como alcista, como
 *  en la leyenda, en las velas de Lightweight Charts y en el volumen de TradingView). */
export const rising = (candle: { open: number; close: number }) => candle.close >= candle.open
