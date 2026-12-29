// Las notas de una vela en la leyenda del precio: qué avisos tiene, en qué orden y cuáles encienden la
// señal del pie (legendshell.ts). Datos y nada más, sin DOM; cómo se escribe lo demás de la vela, en
// legends.ts.

import type { ChartEvent } from './api'
import { formatSeconds } from './format'
import { mergedNote } from './joins'
import { markText, type ReasonLabel } from './marks'
import { reconstructedNote, type Shown, studySeen, WEEK_DAYS } from './shown'
import { profileAt, tpoNote } from './tpo'
import { volumeNote } from './vprofile'

/** El aviso de que caen varias velas en cada píxel: la leyenda da una sola, y el dibujo puede
 *  fusionarlas (la ayuda de la pestaña del panel lo explica). Null si no. */
export function densityNote(perPixel: number | null): string | null {
  if (perPixel === null || perPixel <= 1) return null
  const n = Math.max(2, Math.round(perPixel))
  return `1 of ~${n} candles per pixel · zoom in`
}

/** El hueco de datos justo antes de la vela `time`, si lo hay: cuántas velas faltan y desde
 *  cuándo. Las que faltan van de la anterior que hay a esta, a paso fijo. */
export function gapBefore(view: Shown, time: number): { missing: number; since: number } | null {
  const missing = view.gaps.get(time)
  const i = view.position.get(time)
  if (missing === undefined || i === undefined || i === 0) return null
  const previous = view.candles[i - 1].time
  return { missing, since: previous + (time - previous) / (missing + 1) }
}

/** "candle" o "candles", según cuántas falten. */
export const candles = (missing: number) => (missing === 1 ? 'candle' : 'candles')

/** El aviso de que faltan velas justo antes de la de `time`; null si no. */
export function gapNote(view: Shown, time: number): string | null {
  const gap = gapBefore(view, time)
  if (!gap) return null
  const count = `${gap.missing} ${view.tf} ${candles(gap.missing)}`
  return `Data gap before this candle: ${count} missing since ${formatSeconds(gap.since)}`
}

/** El TPO de `view` si está puesto y a la vista; si no, null. */
export const shownTpo = (view: Shown | null) => (studySeen(view, 'tpo') ? view.tpo : null)

/** El perfil de volumen de `view` si está puesto y a la vista; si no, null. */
export const shownVolume = (view: Shown | null) =>
  studySeen(view, 'vprofile') ? view.vprofile : null

/** Lo que dicen los perfiles juntados de la vela de `time` (joins.ts): "Merged profile: 2026-11-03
 *  to 11-05 (3 days)", una vez si el TPO y el de volumen dicen lo mismo. */
function mergedNotes(view: Shown, time: number): string[] {
  const notes = [shownTpo(view), shownVolume(view)].flatMap((shown) => {
    const p = shown?.profiles[profileAt(shown.profiles, time)]
    const note = p && mergedNote(p, shown.period)
    return note ? [note] : []
  })
  return [...new Set(notes)]
}

/** De qué avisa una nota de la vela, de lo más grave a lo menos: la liquidación, la parada del grid o
 *  algo de los datos (un hueco, un perfil incompleto…). */
export const ALERTS = ['liquidation', 'stop', 'data'] as const
export type LegendAlert = (typeof ALERTS)[number]

/** Una nota de la vela bajo la cruz: su texto entero, su clase (su color, en style.css) y, si es un
 *  aviso, de qué (`alert`): enciende la señal del pie (legendshell.ts). `quiet`: sin línea propia, solo
 *  la señal y la ficha. */
export interface LegendNote {
  text: string
  className: string
  alert: LegendAlert | null
  quiet: boolean
}

/** El aviso más grave de `notes`; null, sin ninguno. */
export const worstAlert = (notes: readonly LegendNote[]): LegendAlert | null =>
  ALERTS.find((a) => notes.some((n) => n.alert === a)) ?? null

/** Lo que dice la señal a quien no la ve: qué pasó, si es grave, y cuántos avisos más hay. */
export function alertLabel(notes: readonly LegendNote[]): string {
  const alerts = notes.filter((n) => n.alert !== null).length
  const worst = worstAlert(notes)
  if (worst === null) return 'No notes'
  if (worst === 'data') return `${alerts} ${alerts === 1 ? 'note' : 'notes'}`
  const name = worst === 'liquidation' ? 'Liquidation' : 'Grid stop'
  return alerts > 1 ? `${name} and ${alerts - 1} more ${alerts === 2 ? 'note' : 'notes'}` : name
}

/** Las notas de la vela de `time`, la más grave primero: la liquidación y la parada del grid; un
 *  hueco de datos justo antes; que esté reconstruida; que a su semana le falten días en los datos
 *  (Cayi, nov-2026: su máximo, su mínimo y su volumen pueden quedarse cortos); el cierre por acabar
 *  los datos; que su perfil TPO o el de volumen esté incompleto (o no haya, y por qué) o juntado; y, con
 *  `perPixel`, que caigan varias velas en cada píxel. No avisan de nada malo, y no encienden la señal,
 *  el fin de los datos, los perfiles que juntó ella ni la densidad.
 *  `stopReason`, el nombre de cada motivo de parada. */
export function priceNotes(
  view: Shown,
  time: number,
  perPixel: number | null,
  stopReason: ReasonLabel,
): LegendNote[] {
  const note = (
    text: string | null,
    { className = 'gap', quiet = false, alert = 'data' }: Partial<LegendNote> = {},
  ): LegendNote[] => (text ? [{ text, className, alert, quiet }] : [])
  const events = view.eventsAt.get(time) ?? []
  const marks = (kind: ChartEvent['kind'], alert: LegendAlert | null) =>
    events
      .filter((e) => e.kind === kind)
      .flatMap((e) => note(markText(e, stopReason), { className: `mark-${kind}`, alert }))
  const days = view.shortWeeks.get(time)
  return [
    ...marks('liquidation', 'liquidation'),
    ...marks('stop', 'stop'),
    ...note(gapNote(view, time)),
    ...note(view.reconstructed.has(time) ? reconstructedNote(view.tf) : null),
    ...note(days === undefined ? null : `${days} of ${WEEK_DAYS} days`),
    ...marks('end', null),
    ...note(tpoNote(shownTpo(view), time), { quiet: true }),
    ...note(volumeNote(shownVolume(view), time), { quiet: true }),
    ...mergedNotes(view, time).flatMap((text) => note(text, { quiet: true, alert: null })),
    ...note(densityNote(perPixel), { className: 'muted', alert: null }),
  ]
}
