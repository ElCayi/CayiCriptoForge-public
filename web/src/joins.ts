// Partir y juntar perfiles: Alt++ junta el perfil bajo el cursor con el
// siguiente y Alt+− deshace su última unión. Solo se guardan los instantes de corte quitados (las
// uniones), nunca perfiles calculados: el servidor rehace el perfil juntado (panel/tpo.py,
// `join_periods`). Viven en memoria, por (instrumento, periodo base), compartidas por el TPO y el
// perfil de volumen y por todos los gráficos; recargar la página las pierde. Se guardarán con los
// dibujos cuando exista su estante (docs/panel.md, "Decidido, por construir").

import { profileAt, type TpoPeriod } from './tpo'

/** Lo que miran las uniones de un perfil (del TPO o de volumen): su apertura y su cierre. */
type Span = { start: number; end: number }

/** Las uniones de `instrument` y `period`: los cierres de periodo tras los que un perfil sigue con
 *  el siguiente, en el orden en que se hicieron. */
const stored = new Map<string, readonly number[]>()
const listeners = new Set<() => void>()

const keyOf = (instrument: string, period: TpoPeriod) => `${instrument}|${period}`

/** Las uniones de `instrument` y `period` (vacía si no hay). */
export const joinsOf = (instrument: string, period: TpoPeriod): readonly number[] =>
  stored.get(keyOf(instrument, period)) ?? []

/** Les pone `joins` y avisa a quien escuche (los gráficos, que piden sus perfiles de nuevo). */
export function setJoins(instrument: string, period: TpoPeriod, joins: readonly number[]) {
  const key = keyOf(instrument, period)
  if (joins.length) stored.set(key, joins)
  else stored.delete(key)
  for (const cb of listeners) cb()
}

/** Llama a `cb` al cambiar unas uniones; da con qué dejar de escuchar. */
export function onJoinsChange(cb: () => void): () => void {
  listeners.add(cb)
  return () => listeners.delete(cb)
}

/** `joins` con el perfil de `profiles` (en orden) que contiene el instante `time` unido al
 *  siguiente: con su cierre añadido al final. Null si no hay perfil en `time` o es el último. */
export function joinNext(
  joins: readonly number[],
  profiles: readonly Span[],
  time: number,
): number[] | null {
  const at = profileAt(profiles, time)
  if (at < 0 || at === profiles.length - 1) return null
  const end = profiles[at].end
  return joins.includes(end) ? null : [...joins, end]
}

/** `joins` sin la última unión que se hizo dentro del perfil de `profiles` que contiene `time`.
 *  Null si no hay perfil en `time` o no está juntado. */
export function splitLast(
  joins: readonly number[],
  profiles: readonly Span[],
  time: number,
): number[] | null {
  const p = profiles[profileAt(profiles, time)]
  if (!p) return null
  const last = joins.findLastIndex((j) => j > p.start && j < p.end)
  return last < 0 ? null : joins.filter((_, i) => i !== last)
}

/** Las uniones nuevas de cada periodo tras Alt++ (`step` 1) o Alt+− (-1) en el instante `time`,
 *  con los perfiles que se ven (`shown`: el TPO y el de volumen, cada uno con su periodo) y las
 *  uniones de cada periodo (`joinsIn`). Con el mismo periodo, las uniones son las mismas y cambian
 *  una vez, con los perfiles del primero que puede: el otro aún tiene los de antes, y deshacería
 *  otra más. Sin nada que cambiar, vacío. */
export function joinsStep(
  shown: readonly { period: TpoPeriod; profiles: readonly Span[] }[],
  joinsIn: (period: TpoPeriod) => readonly number[],
  time: number,
  step: 1 | -1,
): Map<TpoPeriod, number[]> {
  const out = new Map<TpoPeriod, number[]>()
  for (const { period, profiles } of shown) {
    if (out.has(period)) continue
    const after = (step > 0 ? joinNext : splitLast)(joinsIn(period), profiles, time)
    if (after) out.set(period, after)
  }
  return out
}

const DAY = 86_400

/** La apertura del periodo `period` que contiene el instante `t` (segundos UTC), como
 *  `period_start` en panel/tpo.py: el día, el lunes o el día 1 del mes. */
export function periodStart(t: number, period: TpoPeriod): number {
  const day = Math.floor(t / DAY)
  // El 1 de enero de 1970 fue jueves: el lunes de su semana, 3 días antes.
  if (period === 'week') return (day - ((day + 3) % 7)) * DAY
  if (period === 'day') return day * DAY
  const d = new Date(t * 1000)
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1) / 1000
}

/** Las de `joins` que pueden juntar algo en un run de `start` a `end` (segundos UTC): tras la
 *  apertura de su primer periodo y antes de su final. Las demás (de otros runs del instrumento) el
 *  servidor no las usa; fuera de la petición, tampoco cambian la clave de la caché. */
export const joinsInRun = (
  joins: readonly number[],
  period: TpoPeriod,
  start: number,
  end: number,
): number[] => {
  const first = periodStart(start, period)
  return joins.filter((j) => j > first && j < end)
}

/** Lo que dice la leyenda de un perfil juntado: "Merged profile: 2026-11-03 to 11-05 (3 days)".
 *  Cuenta los periodos que abarca (con los vacíos de en medio); en mes, los de `joined` más uno.
 *  Null si no está juntado. */
export function mergedNote(
  p: Span & { joined: readonly number[] },
  period: TpoPeriod,
): string | null {
  if (!p.joined.length) return null
  const day = (t: number) => new Date(t * 1000).toISOString().slice(0, 10)
  const first = day(p.start)
  const last = day(p.end - 1)
  const to = last.slice(0, 4) === first.slice(0, 4) ? last.slice(5) : last
  const days = Math.round((p.end - p.start) / DAY)
  const count =
    period === 'day'
      ? `${days} days`
      : period === 'week'
        ? `${Math.round(days / 7)} weeks`
        : `${p.joined.length + 1} months`
  return `Merged profile: ${first} to ${to} (${count})`
}
