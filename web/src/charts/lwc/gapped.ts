// Las líneas con huecos (un null entre dos valores): la librería (5.2.1) no las corta, y une los
// puntos de los dos lados con una recta que no son datos. Lo común de line.ts (la equity y lo de
// debajo) y studies.ts (los indicadores y las líneas del run sobre el precio).

import type { LineData, Time, UTCTimestamp, WhitespaceData } from 'lightweight-charts'

/** El color de lo que no se ve: el tramo que cruzaría un hueco y, en escalera, sus puntos de
 *  relleno (los que van en un instante sin valor). */
export const HIDDEN = 'transparent'

/** Si hay algún null entre el primer valor y el último (los de los bordes no parten la línea). */
export function hasInnerGap(values: (number | null)[]): boolean {
  const first = values.findIndex((v) => v !== null)
  const last = values.findLastIndex((v) => v !== null)
  return values.slice(first, last + 1).includes(null)
}

/** El factor de fusión de una línea con `values` (en escalera, `steps`): con un hueco, o
 *  `unfused`, no se fusiona nunca (con este factor, solo por debajo de 0.001 px por vela, y
 *  minBarSpacing no baja de 0.01). La fusión junta filas por número sin ver los null, así que
 *  cruzaría el hueco con una recta falsa, y el grupo toma el color de su primera fila: se
 *  perderían los puntos transparentes de `gappedPoints`. En escalera cuenta también un hueco al
 *  final, que lleva su punto de relleno. Sin huecos, undefined: el de la librería. */
export function gappedConflation(
  values: (number | null)[],
  { unfused = false, steps = false } = {},
): number | undefined {
  const first = values.findIndex((v) => v !== null)
  const gap = steps ? first >= 0 && values.slice(first).includes(null) : hasInnerGap(values)
  return unfused || gap ? 0.001 : undefined
}

/** Los puntos de una línea en `times`, con un valor (o null: hueco) por instante. Un null ocupa
 *  su instante sin valor: así todos los gráficos tienen las mismas posiciones de vela.
 *
 *  La librería pinta el tramo entre dos puntos con el color del primero. Una línea recta pone
 *  transparente el punto de antes de cada hueco, y su tramo hasta el otro lado no se ve.
 *
 *  En escalera (`steps`, `LineType.WithSteps`), cada valor va en horizontal hasta el punto
 *  siguiente y allí sube o baja con el color de ese punto: así, el último valor antes del hueco
 *  no se vería y la subida al primero de después sí. Por eso el hueco lleva un punto de relleno
 *  transparente en su primer instante, hasta el que llega el último valor, y otro en el último,
 *  con el valor de después, desde el que la subida mide cero. Un hueco al final lleva solo el
 *  primero. Lo de relleno no es un dato: quien lea los puntos los reconoce por su color
 *  (`HIDDEN`).
 *
 *  En escalera, además, la línea se corta entre dos valores seguidos antes de cada vela de
 *  `breaks` (las líneas del run, al cambiar de lado la posición: el precio de liquidación de un
 *  largo y el de un corto están a los dos lados del precio, y la subida entre ellos sería una raya
 *  vertical de todo el alto). Ese punto va transparente: su subida no se ve, ni su valor hasta la
 *  vela siguiente. */
export function gappedPoints(
  times: UTCTimestamp[],
  values: (number | null)[],
  steps = false,
  breaks: number[] = [],
): (LineData<Time> | WhitespaceData<Time>)[] {
  if (!steps)
    return times.map((time, i) => {
      const value = values[i]
      if (value === null) return { time }
      return values[i + 1] === null ? { time, value, color: HIDDEN } : { time, value }
    })
  const points: (LineData<Time> | WhitespaceData<Time>)[] = times.map((time, i) => {
    const value = values[i]
    return value === null ? { time } : { time, value }
  })
  for (let i = 0; i < values.length; ) {
    if (values[i] !== null) {
      i++
      continue
    }
    // El hueco va de `i` a `end` (sin él); antes, el valor `before`, si lo hay.
    let end = i
    while (end < values.length && values[end] === null) end++
    const before = i > 0 ? values[i - 1] : null
    if (before !== null) {
      const after = values[end]
      if (after !== undefined && after !== null)
        points[end - 1] = { time: times[end - 1], value: after, color: HIDDEN }
      if (end - 1 !== i || after === undefined)
        points[i] = { time: times[i], value: before, color: HIDDEN }
    }
    i = end
  }
  for (const i of breaks) {
    const [before, value] = [values[i - 1], values[i]]
    if (before !== null && before !== undefined && value !== null && value !== undefined)
      points[i] = { time: times[i], value, color: HIDDEN }
  }
  return points
}
