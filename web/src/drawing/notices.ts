// Lo que dice el aviso breve de la barra cuando una tecla (o Delete) quita dibujos o los deja como
// estaban (docs/panel.md, "Con un dibujo seleccionado"): todo borrado se dice, con la tecla que lo
// devuelve, y lo que se queda, por qué. Cortos: se leen enteros en una ventana de 1280 px.

import { plural } from '../format'
import { keyLabel } from '../keys'

/** Lo que no se tocó de lo seleccionado, y por qué. */
export interface Left {
  locked: number
  unseen: number
}

/** "Deleted 2 drawings · Ctrl+Z brings them back" (`did`: 'Deleted', 'Cut'). */
export const goneText = (did: string, n: number, key: 'edit.undo' | 'edit.redo' = 'edit.undo') =>
  `${did} ${plural(n, 'drawing')} · ${keyLabel(key)} brings ${n === 1 ? 'it' : 'them'} back`

/** Por qué se quedan los de `left` (`what`: 'not deleted'); '' si no se queda ninguno. */
export function leftText({ locked, unseen }: Left, what: string): string {
  if (locked && unseen) return `${locked} locked, ${unseen} out of view: ${what}`
  if (locked) return `${plural(locked, 'locked drawing')}: ${what}`
  if (unseen === 1) return `Selected drawing out of view: ${what}`
  return unseen ? `${unseen} selected drawings out of view: ${what}` : ''
}

/** Lo que se iba a hacer con `n` dibujos que otra pestaña cambió (o borró, `gone`) entretanto, y no se
 *  hizo (`what`: 'not moved'). */
export const theirsText = (n: number, gone: boolean, what: string) =>
  `${plural(n, 'drawing')} ${gone ? 'deleted' : 'changed'} in another tab or panel: ${what}`

/** Lo que se quitó y, detrás, lo que se quedó. */
export function goneAndLeftText(did: string, n: number, left: Left, what: string): string {
  const { locked, unseen } = left
  const kept = [locked && `${locked} locked`, unseen && `${unseen} out of view`].filter(Boolean)
  return goneText(did, n) + (kept.length ? ` · ${kept.join(', ')}: ${what}` : '')
}
