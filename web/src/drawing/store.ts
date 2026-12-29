// Los dibujos de un instrumento en un espacio, en esta pestaña, y su guardado en el estante del
// panel (Mz-a: por trazo y solo lo que cambió; Pis1: si otro lo cambió, no se pisa). Una sola verdad
// por instrumento: todos los gráficos de la sección pintan lo que hay aquí (Dib3), y un cambio en
// uno pasa a los demás por aquí.
//
// Un cambio se aplica al momento en la pestaña y se manda al servidor en orden, uno tras otro, cada
// dibujo con la huella con que se vio por última vez (`base`). Si el servidor dice que otro lo
// cambió (412 `changed-elsewhere`), se queda lo del otro, se avisa y se reenvía lo demás, que no
// chocaba: la mezcla es por dibujo. Lo que no se pudo mandar (sin red, el panel parado, un 5xx) se
// reintenta, cada vez más tarde y hasta un tope de intentos; después, con el siguiente cambio o al
// volver a la pestaña. Lo que el panel rechaza (un 4xx: un dibujo que no vale, el tope de 2000) no
// se reintenta: lo rechazaría igual; se dice en el gráfico, en el ⧉ y en la API de la prueba
// (r29, I2). Al volver a la pestaña se pide el estado y se toma lo que otros cambiaron, salvo lo que
// esta tenga aún sin mandar.

import { plural } from '../format'
import { ShelfError } from '../shelf'
import type { Change } from './history'
import { canonical, type Drawing, forServer, isDrawing, sameDrawing } from './model'

/** La sección de un instrumento, como la da la API (GET /api/drawings/{space}/{instrument}). */
export interface SectionView {
  fingerprint: string
  drawings: (Drawing & { fingerprint: string; supported: boolean })[]
  joins: Record<string, number[]>
  joins_fingerprint: string
}

/** Por qué se manda un cambio, para el diario del servidor. */
export type Cause = 'edit' | 'undo' | 'redo' | 'copy' | 'import'

/** Un dibujo como lo da la API: con su huella y si el panel sabe pintarlo. */
export type ViewDrawing = Drawing & { fingerprint: string; supported?: boolean }

/** Lo que dice el servidor de cada cambio que chocó: cómo está ahora ese dibujo (null, borrado), o
 *  `id` null si chocaron las uniones (y las de ahora, `joins`). */
type Conflicts = {
  id: string | null
  current?: ViewDrawing | null
  joins?: Record<string, number[]>
}[]

/** Un dibujo de la API sin lo que añade ella (`fingerprint`, `supported`): lo que se guarda y se
 *  reenvía. Con ellos, el servidor rechazaría el siguiente cambio (400, "unknown fields"). */
export function fromView(v: ViewDrawing): {
  drawing: Drawing
  fingerprint: string
  supported: boolean
} {
  const { fingerprint, supported, ...drawing } = v
  return { drawing, fingerprint, supported: supported !== false }
}

/** Lo que responde el servidor a un cambio. */
export type ChangeReply =
  | { ok: true; drawings: Record<string, string | null>; joins_fingerprint: string }
  | { ok: false; conflicts: Conflicts }

/** Cómo habla el almacén con el servidor (api.ts; en las pruebas, uno falso). */
export interface DrawingsServer {
  section(space: string, instrument: string): Promise<SectionView>
  change(
    space: string,
    instrument: string,
    body: {
      cause: Cause
      changes: { id: string; base: string | null; drawing: Drawing | null }[]
      joins?: { base: string; value: Record<string, number[]> }
    },
  ): Promise<ChangeReply>
}

/** Lo que el almacén cuenta a quien lo pinta. */
export interface StoreEvents {
  /** Cambió la lista (de esta pestaña o de otra): `ids`, los dibujos que cambiaron. */
  changed(ids: readonly string[]): void
  /** Cambiaron las uniones de los perfiles (de otra pestaña o al cargar). */
  joins(joins: Record<string, number[]>): void
  /** Algo que decir a la persona (inglés, interfaz) y si es un fallo. */
  notice(text: string, error: boolean): void
  /** Si quedan cambios sin guardar (para el "Not saved yet"). */
  pending(count: number): void
  /** El panel rechazó cambios (un 4xx): ya no se reintentan (`refused()`). */
  refused?(ids: readonly string[]): void
  /** El servidor aceptó lo último de estos dibujos. */
  saved?(ids: readonly string[]): void
  /** Lo que se mandó de estos dibujos se perdió: otro los había cambiado (412). */
  lost?(ids: readonly string[]): void
}

interface Queued {
  cause: Cause
  drawing: Drawing | null
}

/** Si `a` y `b` dejan un dibujo igual (null: borrado). */
const alike = (a: Drawing | null, b: Drawing | null) =>
  a === null || b === null ? a === b : sameDrawing(a, b)

/** Cuántos cambios van en una petición (`MAX_CHANGES` de drawings.py). */
export const MAX_CHANGES = 500

/** Cuándo reintentar tras un fallo de red o un 5xx: primero a `first` ms, luego el doble cada vez
 *  hasta `max`, y tras `attempts` fallos seguidos se para hasta el siguiente cambio o el regreso a
 *  la pestaña (~4 min con lo de fábrica). */
export interface RetryTiming {
  first: number
  max: number
  attempts: number
}
export const RETRY: RetryTiming = { first: 1000, max: 30_000, attempts: 12 }

/** Los dibujos de un instrumento en un espacio, en esta pestaña, y su guardado. */
export class InstrumentStore {
  private list: Drawing[] = []
  /** La huella que tiene en el servidor cada dibujo que se sabe guardado. */
  private fps = new Map<string, string>()
  private joinsValue: Record<string, number[]> = {}
  private joinsFp = ''
  /** Cuántas veces se ha tomado algo de otro, y en cuál se tomó por última vez cada dibujo. */
  private taken = 0
  private theirs = new Map<string, number>()
  /** Cuántos cambios se han hecho aquí, y en cuál se cambió por última vez cada dibujo y las uniones. */
  private own = 0
  private ownAt = new Map<string, number>()
  private joinsOwnAt = 0
  /** Si hay una petición del estado en camino, si hay que pedir otra al acabar y si la última se cruzó
   *  con un cambio de aquí y no se pudo tomar entera. */
  private asking = false
  private askAgain = false
  private crossed = false
  /** Lo que se mandó de cada dibujo sin saber si llegó (sin respuesta): puede ser lo que el servidor
   *  tenga ahora. */
  private unsure = new Map<string, (Drawing | null)[]>()
  /** Lo que falta por mandar, por dibujo (el último cambio de cada uno). */
  private queue = new Map<string, Queued>()
  private joinsQueued: Record<string, number[]> | null = null
  private sending = false
  private retry: number
  /** Los fallos seguidos (red o 5xx) desde el último envío bueno. */
  private failures = 0
  private retryTimer: ReturnType<typeof setTimeout> | null = null
  /** Tras `attempts` fallos seguidos, no reintenta solo. */
  private stalled = false
  /** Lo que el panel rechazó (un 4xx), por dibujo (`null`: las uniones), con su motivo. */
  private refusals = new Map<string | null, string>()
  private closed = false
  /** Los que el servidor tiene y el panel no sabe pintar (`supported: false`). */
  unsupported = 0

  readonly space: string
  readonly instrument: string
  private readonly server: DrawingsServer
  private readonly events: StoreEvents
  private readonly timing: RetryTiming

  // Sin propiedades en los parámetros: las pruebas en node quitan los tipos sin transformar.
  constructor(
    space: string,
    instrument: string,
    server: DrawingsServer,
    events: StoreEvents,
    timing: RetryTiming = RETRY,
  ) {
    this.space = space
    this.instrument = instrument
    this.server = server
    this.events = events
    this.timing = timing
    this.retry = timing.first
  }

  /** Los dibujos, en el orden en que se pintan. */
  drawings(): readonly Drawing[] {
    return this.list
  }

  get(id: string): Drawing | null {
    return this.list.find((d) => d.id === id) ?? null
  }

  /** La marca de ahora, para preguntar al acabar un gesto qué ha cambiado otro desde que empezó
   *  (changedSince). */
  mark(): number {
    return this.taken
  }

  /** Los de `ids` que otra pestaña (u otro panel) cambió o borró desde `mark`, por lo que se ha tomado
   *  de ella: ni lo que se hizo en esta ni lo que volvió igual. */
  changedSince(mark: number, ids: readonly string[]): string[] {
    return ids.filter((id) => (this.theirs.get(id) ?? 0) > mark)
  }

  joins(): Record<string, number[]> {
    return this.joinsValue
  }

  /** Lo pide al servidor y lo toma (al abrir; y al volver a la pestaña, refresh). */
  async load(): Promise<void> {
    await this.ask()
    if (this.askAgain || this.crossed) void this.refresh()
  }

  /** Vuelve a pedirlo y toma lo que cambiaron otros, salvo lo que esta pestaña aún no mandó. */
  async refresh(): Promise<void> {
    if (this.closed) return
    // Parado tras muchos fallos: volver a la pestaña lo reintenta.
    if (this.stalled) this.resume()
    // Con algo en camino, lo del servidor aún no lo tiene: tomarlo desharía lo de esta pestaña un
    // momento. El siguiente regreso a la pestaña lo tomará.
    if (this.pendingCount() > 0) return
    // De una en una: dos respuestas podrían llegar al revés, y la vieja parecería un cambio de otro.
    if (this.asking) {
      this.askAgain = true
      return
    }
    // Sin servidor, se sigue con lo que hay; el siguiente cambio lo dirá.
    await this.ask().catch(() => {})
    if (this.askAgain || this.crossed) await this.refresh()
  }

  /** Pide el estado y lo toma, menos lo que se haya cambiado aquí mientras venía. */
  private async ask(): Promise<void> {
    const since = this.own
    this.asking = true
    this.askAgain = false
    this.crossed = false
    try {
      const view = await this.server.section(this.space, this.instrument)
      if (!this.closed) this.take(view, since)
    } finally {
      this.asking = false
    }
  }

  /** Aplica `changes` en la pestaña y los pone en la cola del servidor. */
  commit(changes: readonly Change[], cause: Cause): void {
    if (!changes.length) return
    this.own++
    for (const c of changes) {
      this.put(c.id, c.after)
      this.ownAt.set(c.id, this.own)
      this.queue.set(c.id, { cause, drawing: c.after })
    }
    this.events.changed(changes.map((c) => c.id))
    this.resume()
  }

  /** Cambia las uniones de los perfiles y las manda. */
  setJoins(joins: Record<string, number[]>): void {
    this.joinsValue = joins
    this.joinsQueued = joins
    this.joinsOwnAt = ++this.own
    this.resume()
  }

  /** Deja de mandar (al cambiar de espacio o de instrumento); lo que quede en la cola se manda. */
  close(): void {
    this.closed = true
  }

  /** Cuántos cambios faltan por guardar (también el que va en camino). */
  pendingCount(): number {
    return this.unsaved() + (this.sending ? 1 : 0)
  }

  /** Lo que el panel rechazó (un 4xx) y ya no se reintenta: qué dibujo (null, las uniones) y por
   *  qué. Se olvida cuando ese dibujo se guarda bien. */
  refused(): { id: string | null; reason: string }[] {
    return [...this.refusals].map(([id, reason]) => ({ id, reason }))
  }

  /** Espera a que no quede nada por mandar o a que mandarlo falle (las pruebas y Save as, que copia
   *  lo guardado): nunca se cuelga por un error. Da cuántos cambios quedan sin guardar. */
  async settled(): Promise<number> {
    while (this.sending || (this.unsaved() > 0 && this.failures === 0 && !this.closed))
      await new Promise((r) => setTimeout(r, 20))
    return this.unsaved()
  }

  private unsaved(): number {
    return this.queue.size + (this.joinsQueued ? 1 : 0)
  }

  /** Vuelve a mandar ya si estaba parado tras muchos fallos (un cambio nuevo, volver a la
   *  pestaña); si espera un reintento, espera. */
  private resume() {
    if (this.stalled) {
      this.stalled = false
      this.failures = 0
      this.retry = this.timing.first
    }
    this.flush()
  }

  private put(id: string, after: Drawing | null) {
    const at = this.list.findIndex((d) => d.id === id)
    if (after === null) {
      if (at >= 0) this.list.splice(at, 1)
    } else if (at >= 0) this.list[at] = after
    else this.list.push(after)
  }

  /** Toma lo que dice el servidor, en una respuesta pedida cuando aquí se llevaban `since` cambios. Lo que
   *  se cambió aquí después (aunque ya esté guardado) se queda: la respuesta puede ser de antes. Si no
   *  dice lo mismo, se vuelve a pedir cuando no quede nada por mandar (`crossed`). */
  private take(view: SectionView, since: number) {
    const newer = (id: string) => (this.ownAt.get(id) ?? 0) > since
    const changed: string[] = []
    const seen = new Set<string>()
    const next: Drawing[] = []
    this.unsupported = 0
    this.taken++
    for (const v of view.drawings) {
      const { drawing: d, fingerprint, supported } = fromView(v)
      if (!supported) this.unsupported++
      seen.add(d.id)
      const queued = this.queue.get(d.id)
      const mine = this.get(d.id)
      if (queued) {
        // Lo de esta pestaña aún no está guardado: se queda lo suyo (o fuera, si lo borró).
        if (queued.drawing) next.push(queued.drawing)
        continue
      }
      if (newer(d.id)) {
        if (mine) next.push(mine)
        if (!alike(mine, d)) this.crossed = true
        continue
      }
      if (!isDrawing(d)) continue
      if (this.fps.get(d.id) !== fingerprint || !mine || !sameDrawing(mine, d)) changed.push(d.id)
      if (!mine || !sameDrawing(mine, d)) this.theirs.set(d.id, this.taken)
      this.fps.set(d.id, fingerprint)
      next.push(d)
    }
    for (const [id, q] of this.queue) if (!seen.has(id) && q.drawing) next.push(q.drawing)
    for (const d of this.list) {
      if (seen.has(d.id) || this.queue.has(d.id)) continue
      if (newer(d.id)) {
        next.push(d)
        this.crossed = true
      } else {
        // Borrado en otro sitio.
        this.fps.delete(d.id)
        this.theirs.set(d.id, this.taken)
        changed.push(d.id)
      }
    }
    this.list = next
    if (changed.length) this.events.changed(changed)
    // Las uniones de otro, solo si esta pestaña no tiene unas suyas por mandar.
    if (!this.joinsQueued && this.joinsOwnAt <= since) {
      const theirs = view.joins_fingerprint !== this.joinsFp
      this.joinsFp = view.joins_fingerprint
      if (theirs) {
        this.joinsValue = view.joins
        this.events.joins(view.joins)
      }
    }
  }

  private flush() {
    if (this.sending || this.stalled || this.retryTimer || !this.unsaved()) return
    this.sending = true
    this.events.pending(this.pendingCount())
    void this.send().finally(() => {
      this.sending = false
      this.events.pending(this.pendingCount())
      if (this.queue.size || this.joinsQueued) this.flush()
      else if (this.crossed && !this.asking) void this.refresh()
    })
  }

  private async send(): Promise<void> {
    const batch = [...this.queue.entries()]
    // Una petición, una causa (el diario la apunta): las de la primera, y las demás después.
    const cause = batch[0]?.[1].cause ?? 'edit'
    // Como mucho MAX_CHANGES por petición (el tope del servidor); lo demás, en la siguiente.
    const mine = batch.filter(([, q]) => q.cause === cause).slice(0, MAX_CHANGES)
    for (const [id] of mine) this.queue.delete(id)
    const joins = this.joinsQueued
    this.joinsQueued = null
    const body = {
      cause,
      changes: mine.map(([id, q]) => ({
        id,
        base: this.fps.get(id) ?? null,
        drawing: q.drawing && forServer(q.drawing),
      })),
      ...(joins ? { joins: { base: this.joinsFp, value: joins } } : {}),
    }
    let reply: ChangeReply
    try {
      reply = await this.server.change(this.space, this.instrument, body)
    } catch (e) {
      const why = e instanceof Error ? e.message : String(e)
      const status = e instanceof ShelfError ? e.status : 0
      if (status >= 400 && status < 500) return this.refuse(mine, joins, why)
      // Sin respuesta, o un fallo del panel (5xx): se vuelve a poner en la cola (sin pisar lo que
      // llegó después) y se reintenta más tarde.
      for (const [id, q] of mine) {
        if (!this.queue.has(id)) this.queue.set(id, q)
        this.unsure.set(id, [...(this.unsure.get(id) ?? []), q.drawing])
      }
      if (joins && !this.joinsQueued) this.joinsQueued = joins
      this.failures++
      if (this.failures >= this.timing.attempts) {
        this.stalled = true
        this.events.notice(
          `Drawings not saved: ${why}. Trying again with the next change or when you come back.`,
          true,
        )
        return
      }
      this.events.notice(`Drawings not saved yet: ${why}`, true)
      this.retryTimer = setTimeout(() => {
        this.retryTimer = null
        this.flush()
      }, this.retry)
      this.retry = Math.min(this.retry * 2, this.timing.max)
      return
    }
    this.failures = 0
    this.retry = this.timing.first
    if (reply.ok) {
      for (const [id, fp] of Object.entries(reply.drawings)) {
        this.refusals.delete(id)
        this.unsure.delete(id)
        if (fp === null) this.fps.delete(id)
        else this.fps.set(id, fp)
      }
      this.saidSaved(mine.map(([id]) => id))
      if (joins) {
        this.refusals.delete(null)
        this.joinsFp = reply.joins_fingerprint
      }
      return
    }
    await this.keepTheirs(reply.conflicts, mine, joins, cause)
  }

  /** Avisa de los de `ids` que ya están guardados del todo (sin otro cambio detrás). */
  private saidSaved(ids: readonly string[]) {
    const done = ids.filter((id) => !this.queue.has(id))
    if (done.length) this.events.saved?.(done)
  }

  /** El panel rechazó la petición (un 4xx): no se reintenta, porque la rechazaría igual. Se queda
   *  como está en la pestaña (al volver a ella, se toma lo del servidor) y se dice. */
  private refuse(mine: [string, Queued][], joins: Record<string, number[]> | null, why: string) {
    for (const [id] of mine) this.refusals.set(id, why)
    if (joins) this.refusals.set(null, why)
    const n = mine.length + (joins ? 1 : 0)
    this.events.notice(
      `${plural(n, 'drawing change')} not saved, refused by the panel: ${why}`,
      true,
    )
    this.events.refused?.(mine.map(([id]) => id))
  }

  /** Otro cambió algo de lo que se mandó (412): se queda lo suyo y se dice, y lo demás de esta
   *  petición (`mine`, `joins`) vuelve a la cola. */
  private async keepTheirs(
    conflicts: Conflicts,
    mine: [string, Queued][],
    joins: Record<string, number[]> | null,
    cause: Cause,
  ): Promise<void> {
    const lost: string[] = []
    /** Los que el servidor ya tenía como se mandaron: llegó una vez y se perdió la respuesta. */
    const there: string[] = []
    let joinsLost = false
    this.taken++
    for (const c of conflicts) {
      if (c.id === null) {
        joinsLost = true
        continue
      }
      const { drawing, fingerprint } = c.current
        ? fromView(c.current)
        : { drawing: null, fingerprint: null }
      if (fingerprint === null) this.fps.delete(c.id)
      else this.fps.set(c.id, fingerprint)
      const sent = mine.find(([id]) => id === c.id)?.[1].drawing ?? null
      const arrived = (this.unsure.get(c.id) ?? []).some((d) => alike(d, drawing))
      this.unsure.delete(c.id)
      // Es lo de aquí, y no de otro: con su huella, lo que falte por mandar ya no choca.
      if (alike(sent, drawing)) there.push(c.id)
      else if (!arrived) {
        lost.push(c.id)
        this.theirs.set(c.id, this.taken)
        this.put(c.id, drawing)
      }
    }
    // Lo que esta pestaña cambió después en esos dibujos chocaría igual: se queda lo del otro.
    for (const id of lost) this.queue.delete(id)
    for (const [id, q] of mine)
      if (!lost.includes(id) && !there.includes(id) && !this.queue.has(id)) this.queue.set(id, q)
    for (const id of there) this.refusals.delete(id)
    this.saidSaved(there)
    if (joins && !joinsLost && !this.joinsQueued) this.joinsQueued = joins
    if (lost.length) {
      this.events.changed(lost)
      const what = cause === 'undo' ? 'not undone' : cause === 'redo' ? 'not redone' : 'kept theirs'
      this.events.notice(
        `${plural(lost.length, 'drawing')} changed in another tab or panel: ${what}.`,
        true,
      )
      this.events.lost?.(lost)
    }
    if (joinsLost) {
      const same = conflicts.some(
        (c) => c.joins && joins && canonical(c.joins) === canonical(joins),
      )
      // Las uniones del otro (lo demás en la cola se respeta: take no lo toca). Sin servidor, las
      // tomará el siguiente regreso a la pestaña.
      const since = this.own
      await this.server
        .section(this.space, this.instrument)
        .then((view) => this.take(view, since))
        .catch(() => {})
      if (!same)
        this.events.notice('Profile joins changed in another tab or panel: kept theirs.', true)
    }
  }
}
