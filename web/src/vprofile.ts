// El perfil de volumen ≈ en el panel: lo que manda la API como lo pinta el gráfico y lo que dice la
// leyenda (la fila, el POC y la VA de cada vela, si su perfil está incompleto). Datos y nada más,
// sin DOM: la cuenta es del servidor (panel/volprofile.py); el dibujo, de charts/lwc/vprofile.ts.
// Los periodos, los POC prolongados y los avisos, con lo del TPO (tpo.ts).

import type { VolumeProfileData } from './api'
import type { TpoPocLine, VolumeProfileDrawing, VolumeProfileShape } from './charts'
import { NO_QUOTE } from './format'
import {
  distinct,
  gapsOf,
  joinsParam,
  partialNote,
  pocLinesOf,
  rowsText,
  type TpoGap,
  type TpoPeriod,
} from './tpo'

/** El perfil de volumen de un gráfico, tal como lo mandó la API para `key`. */
export interface VolumeShown {
  key: string
  period: TpoPeriod
  profiles: VolumeProfileShape[]
  /** Por qué no está completo cada perfil, en su orden (`missing`, en minutos); null, completo. */
  gaps: (TpoGap | null)[]
  pocs: TpoPocLine[]
  /** Las filas de los perfiles a la vista, de menor a mayor: las da el gráfico al pintar; hasta
   *  entonces, las de todos. En `quote`, como en el TPO. */
  rows: number[]
  quote: string
  /** Las filas que subió el mínimo (la fila a mano era menor). */
  raised: number[]
  warnings: string[]
}

/** Lo que se pide a la API del perfil de volumen: el periodo, la fila (null: la de cada perfil),
 *  si van sus POC prolongados y las uniones (joins.ts). */
export interface VolumeRequest {
  period: TpoPeriod
  row: number | null
  pocs: boolean
  joins: readonly number[]
}

/** La clave de lo que se pide a la API: lo de `VolumeRequest`. */
export const volumeKey = (r: VolumeRequest) =>
  `${r.period}|${r.row ?? 'auto'}|${r.pocs ? 'pocs' : 'no-pocs'}|${joinsParam(r.joins)}`

/** Lo que manda la API (`data`, pedido con `key`), como lo usan el gráfico y la leyenda. */
export function volumeShown(data: VolumeProfileData, key: string): VolumeShown {
  const profiles = data.profiles.map(
    (p): VolumeProfileShape => ({
      start: p.start,
      end: p.end,
      until: Math.min(p.end, data.end),
      row: p.row,
      base: p.base,
      rows: p.volumes.length,
      volumes: p.volumes,
      poc: p.poc,
      val: p.val,
      vah: p.vah,
      complete: !p.cut && p.missing === 0,
      joined: p.joined,
    }),
  )
  return {
    key,
    period: data.period,
    profiles,
    gaps: gapsOf(data.profiles),
    pocs: pocLinesOf(data.pocs),
    rows: distinct(profiles.map((p) => p.row)),
    quote: data.quote_currency ?? NO_QUOTE,
    raised: [...new Set(data.profiles.filter((p) => p.raised).map((p) => p.row))],
    warnings: data.warnings,
  }
}

/** Lo que pinta el gráfico de `shown`: sus POC prolongados, solo si se pidieron; nada si está
 *  oculto. `beside`: con el TPO a la vista, el perfil va a la derecha de su periodo y más corto,
 *  para que el TPO, a la izquierda, se vea entero. */
export const volumeDrawing = (
  shown: VolumeShown,
  visible: boolean,
  beside: boolean,
): VolumeProfileDrawing => ({
  profiles: shown.profiles,
  pocs: shown.pocs,
  visible,
  side: beside ? 'right' : 'left',
})

/** "50 USDT", "20–50 USDT", y "(min)" si el mínimo subió alguna de esas filas; en `quote`. */
export const volumeRowsText = (rows: number[], raised: number[], quote: string): string =>
  rowsText(rows, quote) + (rows.some((r) => raised.includes(r)) ? ' (min)' : '')

/** Lo que dice la leyenda del perfil de volumen de la vela `time` si no está completo: "Partial
 *  volume profile: cut by the run, 30 minutes without data". Sin perfil, por qué, si la API lo
 *  dijo. Null si está completo o no hay nada que decir. */
export const volumeNote = (shown: VolumeShown | null, time: number): string | null =>
  shown &&
  partialNote(shown, time, {
    name: 'Volume profile',
    partial: 'Partial volume profile',
    unit: ['minute', 'minutes'],
  })
