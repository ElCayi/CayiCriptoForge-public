// Deshacer y rehacer los dibujos (Dh-1, Cayi, 2026-11-28: Ctrl+Z y Ctrl+Shift+Z): una pila por
// pestaña, de los últimos HISTORY_STEPS pasos. Un paso es lo que hizo un gesto (un arrastre entero,
// un dibujo nuevo, un borrado de varios): por cada dibujo, cómo estaba y cómo quedó. Deshacer es
// otro cambio normal, de vuelta (store.ts lo manda al servidor con su huella, como cualquiera), y
// solo si el dibujo sigue como lo dejó ese paso: si otra pestaña lo cambió entretanto, no se pisa
// y se avisa. Pura: quien la usa le da lo que hay ahora y aplica lo que devuelve.

import { type Drawing, sameDrawing } from './model'

/** Cuántos pasos se recuerdan (los más viejos se olvidan). */
export const HISTORY_STEPS = 100

/** Lo que un paso hizo con un dibujo: cómo estaba (null, no existía) y cómo quedó (null, borrado). */
export interface Change {
  id: string
  before: Drawing | null
  after: Drawing | null
}

/** Lo que deshacer o rehacer quiere aplicar, o por qué no puede. */
export type Step =
  | { ok: true; changes: Change[] }
  | { ok: false; reason: 'empty' | 'changed-elsewhere'; ids?: string[] }

/** El cambio contrario: de cómo quedó a cómo estaba. */
const inverse = (c: Change): Change => ({ id: c.id, before: c.after, after: c.before })

/** Si `now` (null: no está) es `want` (null: no debe estar). */
const matches = (now: Drawing | null, want: Drawing | null) =>
  now === null || want === null ? now === want : sameDrawing(now, want)

/** La pila de deshacer y rehacer de esta pestaña. */
export class History {
  private done: Change[][] = []
  private undone: Change[][] = []

  /** Apunta un paso nuevo (sin cambios de verdad, nada); lo deshecho ya no se puede rehacer. */
  push(changes: readonly Change[]): void {
    const real = changes.filter((c) => !matches(c.before, c.after))
    if (!real.length) return
    this.done.push(real)
    if (this.done.length > HISTORY_STEPS) this.done.shift()
    this.undone = []
  }

  /** Lo que hay que aplicar para deshacer el último paso, dado cómo está cada dibujo ahora
   *  (`current`). Si alguno ya no está como lo dejó (otra pestaña lo cambió), nada, y el paso se
   *  olvida: ya no se puede deshacer sin pisar lo de la otra, y así el siguiente Ctrl+Z sigue con
   *  el anterior. */
  undo(current: (id: string) => Drawing | null): Step {
    return this.move(this.done, this.undone, current, true)
  }

  /** Lo mismo para rehacer lo último deshecho. */
  redo(current: (id: string) => Drawing | null): Step {
    return this.move(this.undone, this.done, current, false)
  }

  /** Si hay algo que deshacer y que rehacer. */
  sizes(): { undo: number; redo: number } {
    return { undo: this.done.length, redo: this.undone.length }
  }

  /** Lo olvida todo (al cambiar de espacio o de instrumento). */
  clear(): void {
    this.done = []
    this.undone = []
  }

  private move(
    from: Change[][],
    to: Change[][],
    current: (id: string) => Drawing | null,
    back: boolean,
  ): Step {
    const step = from.at(-1)
    if (!step) return { ok: false, reason: 'empty' }
    const changes = back ? step.map(inverse).reverse() : step
    const stale = changes.filter((c) => !matches(current(c.id), c.before)).map((c) => c.id)
    from.pop()
    if (stale.length) return { ok: false, reason: 'changed-elsewhere', ids: stale }
    to.push(step)
    return { ok: true, changes }
  }
}
