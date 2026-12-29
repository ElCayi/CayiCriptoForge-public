// Los dibujos de la sección Chart (Dib3): los del instrumento del run, en el espacio de trabajo
// cargado (o en Scratch, Esp-a), pintados en todos los gráficos de la sección, cada uno en su marco.
// Aquí se juntan el almacén (store.ts: la verdad y el guardado), el deshacer (history.ts) y las
// superficies de cada gráfico (charts/lwc/drawings.ts, la librería).
//
// Armar una herramienta (el leader, `Space d <tecla>`) la arma en todos los gráficos: con la regla
// del activo (barra-diseno.md §1), el gráfico donde se hace el primer clic pasa a activo y recibe el
// dibujo, y los demás se desarman hasta acabarlo. Con la mayúscula se queda armada (R3). Esc
// retrocede (R5): el punto a medias, la herramienta, la selección. La etiqueta del modo (R6) dice
// "Trend line · 2nd point · Esc".
//
// Lo que el panel no sabe pintar (otra herramienta, puntos que no son los suyos) no se pinta y se
// dice en el gráfico ("2 drawings could not be loaded"), en el ⧉ y en la API, y nunca se borra del
// estante: el almacén lo sigue teniendo y lo guarda tal cual.
//
// Con uno o más seleccionados, el teclado es suyo (keys.ts): borrarlos, copiarlos, cortarlos,
// pegarlos, duplicarlos y moverlos. Cada cosa es un paso del deshacer, también una flecha que se
// tiene pulsada: se pinta al momento y se apunta al soltarla. Un bloqueado ni se borra, ni se corta,
// ni se mueve, y se dice. Y ninguna tecla borra ni mueve uno que no se está viendo (`sees`), y todo
// borrado se dice con la tecla que lo devuelve. Las cuentas y el texto del portapapeles, en edits.ts;
// lo que se dice, en notices.ts.

import type { DrawingEdit, DrawingSurface } from '../charts'
import { plural } from '../format'
import {
  centeredAt,
  clipText,
  copyOf,
  type Ladder,
  MAX_DRAWINGS,
  movable,
  niceStep,
  onLadder,
  type Rung,
  readClip,
  rungOf,
  shifted,
  visibleBars,
} from './edits'
import { type Change, History } from './history'
import { type Drawing, inView, sameDrawing, toolOf, unloadable } from './model'
import { goneAndLeftText, goneText, type Left, leftText, theirsText } from './notices'
import { type Cause, type DrawingsServer, InstrumentStore } from './store'
import { TextEditors } from './texts'

/** Lo que el controlador necesita de main.ts. */
export interface DrawingsHost {
  /** Hace activo el gráfico `id` de la sección (el primer clic de un dibujo manda). */
  activate(id: string): void
  /** El gráfico activo de la sección. */
  active(): string
  /** El gráfico bajo el ratón y dónde está el ratón en la ventana, o null si no está sobre ninguno. */
  pointer(): { chart: string; x: number; y: number } | null
  /** El run que se ve, o null. */
  run(): string | null
  /** Un aviso pasajero (el de main.ts). */
  notify(text: string): void
  /** Las uniones de los perfiles del instrumento han llegado del estante (o de otra pestaña). */
  joinsLoaded(instrument: string, joins: Record<string, number[]>): void
}

/** Lo que sale de "copiar como texto" (⧉) y de la prueba: cuántos hay y qué no se pudo pintar. */
export interface DrawingsSummary {
  space: string
  instrument: string | null
  count: number
  hidden: number
  skipped: { id: string; tool: string; reason: string }[]
  tool: string | null
  pending: number
  /** Lo que el panel rechazó (un 4xx) y no se guardó: qué dibujo (null, las uniones) y por qué. */
  refused: { id: string | null; reason: string }[]
  magnet: MagnetMode
  locked: boolean
  hiddenAll: boolean
  /** La regla a la vista (rulerText), o null. */
  ruler: string | null
  selection: string[]
}

export type MagnetMode = 'off' | 'weak' | 'strong'

/** El imán que sigue a `mode` con un clic en su botón de la barra: débil → fuerte → apagado. */
export const nextMagnet = (mode: MagnetMode): MagnetMode =>
  mode === 'off' ? 'weak' : mode === 'weak' ? 'strong' : 'off'

/** La regla (Rg-a) de `p0` a `p1`: Δprecio, %, tiempo y, si se sabe el marco (`step`, en s), las
 *  velas. El % es el del precio, el mismo en escala log y lineal; las velas, las del marco en ese
 *  tiempo (también las de un hueco de datos, que la regla mide como tiempo). */
export function rulerText(
  p0: { t: number; price: number },
  p1: { t: number; price: number },
  step: number | null,
  format: (price: number) => string = (x) => x.toFixed(2),
): string {
  const change = p1.price - p0.price
  const percent = p0.price ? (100 * change) / Math.abs(p0.price) : 0
  const sign = (x: number) => (x > 0 ? '+' : x < 0 ? '−' : '')
  const seconds = Math.abs(p1.t - p0.t) / 1000
  const bars = step ? Math.round(seconds / step) : null
  return [
    `${sign(change)}${format(Math.abs(change))}`,
    `${sign(percent)}${Math.abs(percent).toFixed(2)}%`,
    ...(bars === null ? [] : [plural(bars, 'bar')]),
    spanText(seconds),
  ].join(' · ')
}

/** Un tiempo en días, horas y minutos ('2d 4h', '45m'). */
export function spanText(seconds: number): string {
  const d = Math.floor(seconds / 86400)
  const h = Math.floor((seconds % 86400) / 3600)
  const m = Math.round((seconds % 3600) / 60)
  const parts = [d && `${d}d`, h && `${h}h`, m && `${m}m`].filter(Boolean)
  return parts.length ? parts.join(' ') : '0m'
}

/** Lo que mueve una flecha en vertical, como poco, en píxeles: se redondea hacia arriba a un precio
 *  redondo (niceStep), así que son de 2 a 5, que se notan sin saltar. */
const NUDGE_PX = 2
/** Lo que mueve una flecha con Mayús, en pasos de los de sin ella. */
const BIG_NUDGE = 10
/** Cuánto se aparta una copia de su original, como poco, a la derecha y hacia abajo. */
const COPY_PX = 16

/** Lo seleccionado, con su gráfico: lo que tocan las teclas. */
interface Picked {
  store: InstrumentStore
  chart: string
  surface: DrawingSurface
  drawings: Drawing[]
}

/** Si `a` y `b` son de los mismos dibujos: los de un instrumento en un espacio. */
const sameSection = (a: InstrumentStore, b: InstrumentStore) =>
  a.space === b.space && a.instrument === b.instrument

/** Si `element` está puesto y con tamaño: ni cerrado, ni detrás de otro panel, ni tapado por Focus. */
function hasRoom(element: HTMLElement): boolean {
  const { width, height } = element.getBoundingClientRect()
  return element.checkVisibility() && width > 0 && height > 0
}

/** Lo que preguntó Delete drawings…: cuáles y desde cuándo (la marca del almacén). */
export interface Asked {
  ids: readonly string[]
  mark: number
}

/** El dibujo que se está cambiando con algo abierto, y desde cuándo. */
export interface Opened {
  id: string
  mark: number
}

/** Si `element` se ve en la ventana: ni en un panel cerrado o detrás de otro, ni tapado por el
 *  ampliado, ni con la página bajada hasta dejarlo fuera. */
function onScreen(element: HTMLElement): boolean {
  if (!element.checkVisibility()) return false
  const r = element.getBoundingClientRect()
  // Con otro ampliado (Focus), los demás se quedan sin tamaño.
  if (r.right <= r.left || r.bottom <= r.top) return false
  return r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth
}

const ORDINAL = ['1st', '2nd', '3rd', '4th', '5th', '6th', '7th', '8th']

/** La etiqueta del modo con la herramienta `kind` armada y `placed` clics puestos. */
export function modeText(kind: string, placed: number, name?: string): string {
  const tool = toolOf(kind)
  const label = name ?? tool?.label ?? kind
  const next =
    tool && tool.clicks === 0 && placed >= 2
      ? 'double-click to finish'
      : `${ORDINAL[placed] ?? `${placed + 1}th`} point`
  return `${label} · ${next} · Esc`
}

/** Los dibujos de la sección: el almacén del espacio e instrumento de ahora, su deshacer y la
 *  superficie de cada gráfico. */
export class DrawingsController {
  private surfaces = new Map<string, DrawingSurface>()
  private store: InstrumentStore | null = null
  /** El almacén de ahora, ya cargado: hasta entonces no se sabe cómo están sus dibujos. */
  private loaded: InstrumentStore | null = null
  private history = new History()
  private space = 'scratch'
  private spaceKnown = false
  private instrument: string | null = null
  private armed: { kind: string; sticky: boolean; ruler?: boolean } | null = null
  private magnet: MagnetMode = 'off'
  private lockAll = false
  private hideAll = false
  /** La regla a la vista: en qué gráfico y su dibujo temporal (no está en el almacén). */
  private ruler: { chart: string; drawing: Drawing } | null = null
  /** El de la barrita la última vez que se avisó, para avisar cuando deja de verse o vuelve. */
  private shown: string | null = null
  /** La marca del almacén (InstrumentStore.mark) al apretar el ratón: con ella acaba un arrastre. */
  private pressed = 0
  /** Los editores del texto de un dibujo y lo escrito que falta por guardar. */
  private readonly texts = new TextEditors({
    current: (store) => (this.loaded && sameSection(this.loaded, store) ? this.loaded : store),
    place: (store, chart) => {
      if (store !== this.store) return null
      const shown = [...this.surfaces].filter(([, s]) => hasRoom(s.element()))
      const [id, surface] = shown.find(([id]) => id === chart) ?? shown[0] ?? []
      return id !== undefined && surface ? { chart: id, element: surface.element() } : null
    },
    record: (store, changes) => this.record(store, changes),
    notify: (text) => this.host.notify(text),
    held: () => this.pointerHeld,
  })
  /** Lo que se lleva movido con una flecha que sigue pulsada: aún no está en el almacén. `mark`, la del
   *  almacén al empezar. */
  private nudging: {
    picked: Picked
    mark: number
    moved: Drawing[]
    ladder: Ladder
    at: Rung
  } | null = null
  /** La escalera de la última flecha y la escala de precios de entonces: sigue siendo la suya mientras
   *  no cambien, y así ir y volver deja el mismo precio. */
  private lastLadder: { ladder: Ladder; chart: string; scale: string } | null = null
  /** El último texto pegado sin el ratón en un gráfico y cuántas veces: cada una, más allá. */
  private pasted = { text: '', times: 0 }
  /** El marco de cada gráfico, en segundos (para las velas de la regla). */
  stepOf: (chart: string) => number | null = () => null
  /** El gráfico donde va el dibujo a medias (el del primer clic), o null. */
  private drawingOn: string | null = null
  /** El gráfico donde se está moviendo un dibujo ya puesto, o null. */
  private draggingOn: string | null = null
  /** Dónde va la etiqueta del modo (el gráfico activo al armar). */
  private modeHost: HTMLElement | null = null
  /** Si hay un botón del ratón apretado (el editor de texto se enfoca al soltarlo). */
  private pointerHeld = false
  /** Si al apretar el botón, antes de que ese clic hiciera nada, se estaba dibujando. */
  private pressedDrawing = false
  private skipped: { drawing: Drawing; reason: string }[] = []
  private readonly modeLabel = document.createElement('div')
  private readonly listeners: (() => void)[] = []

  private readonly server: DrawingsServer
  private readonly host: DrawingsHost

  constructor(server: DrawingsServer, host: DrawingsHost) {
    this.server = server
    this.host = host
    this.modeLabel.className = 'leader-mode corner drawing-mode'
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') void this.store?.refresh()
    })
    window.addEventListener('focus', () => void this.store?.refresh())
    window.addEventListener(
      'pointerdown',
      () => {
        this.pointerHeld = true
        this.pressedDrawing = this.drawing()
        this.endNudge()
        this.pressed = this.store?.mark() ?? 0
        // La regla se va al siguiente clic (Rg-a).
        if (this.ruler && !this.armed) this.clearRuler()
      },
      true,
    )
    window.addEventListener('pointerup', () => (this.pointerHeld = false), true)
    // Soltar la flecha acaba el paso; al irse a otra ventana, el soltar no llega.
    window.addEventListener('keyup', (e) => e.key.startsWith('Arrow') && this.endNudge(), true)
    window.addEventListener('blur', () => this.endNudge())
  }

  /** Avisa de cualquier cambio (para el ⧉ y la prueba). */
  onChange(cb: () => void): void {
    this.listeners.push(cb)
  }

  /** Un gráfico nuevo de la sección, con su superficie de dibujo. */
  addSurface(id: string, surface: DrawingSurface): void {
    this.surfaces.set(id, surface)
    surface.onEdit((edits) => this.edited(id, edits))
    surface.onDrag((on) => {
      this.draggingOn = on ? id : null
      this.changed()
    })
    surface.onPoint(() => this.pointPlaced(id))
    surface.onSelection((ids) => {
      if (ids.length) this.onlySelectedIn(id)
      this.changed()
    })
    // Un clic en vacío suelta lo de su gráfico, que lo hace la librería, y lo de los demás.
    surface.onPress(() => this.dropOthers(id))
    surface.onView(() => {
      // Cerrado sin quitarse (el principal), detrás de otro o tapado: su editor no se vería.
      if (!hasRoom(surface.element())) this.leaveTexts(id)
      if ((this.single()?.id ?? null) !== this.shown) this.changed()
    })
    surface.setMagnet(this.magnet)
    surface.setLockAll(this.lockAll)
    surface.setDrawingsVisible(!this.hideAll)
    // La librería lo pide justo tras avisar del dibujo nuevo, que llega al almacén al acabar ese
    // gesto (en una microtarea): después.
    surface.onTextEdit((drawingId, x, y) => setTimeout(() => this.editText(id, drawingId, x, y)))
    if (this.store) this.paint(surface)
    if (this.armed) surface.setTool(this.armed.kind, this.armed.sticky)
  }

  /** Lo que se selecciona en el gráfico `id` es lo único seleccionado: ni lo de otro gráfico, que las
   *  teclas se llevarían también sin que la barrita lo diga, ni un texto de la página que se quedó
   *  marcado, que Ctrl+C copiaría en su lugar. */
  private onlySelectedIn(id: string) {
    this.dropOthers(id)
    if (this.pointerHeld) getSelection()?.removeAllRanges()
  }

  /** Suelta lo seleccionado en los gráficos que no son `id`. */
  private dropOthers(id: string) {
    for (const [other, s] of this.surfaces) if (other !== id && s.selection().length) s.select([])
  }

  /** Un gráfico que se cierra (su superficie la quita él al quitarse): lo que se estaba haciendo en
   *  él se acaba. Lo que se arrastraba se queda donde estaba, el dibujo a medias se deja con su
   *  herramienta (los demás gráficos ya estaban desarmados), se quita su regla, su editor de texto
   *  guarda lo escrito y lo que tuviera seleccionado se va con él. */
  removeSurface(id: string): void {
    this.endNudge()
    this.texts.leave(id)
    if (this.ruler?.chart === id) this.clearRuler()
    if (this.drawingOn === id) this.disarm()
    if (this.draggingOn === id) this.draggingOn = null
    this.surfaces.delete(id)
    this.texts.settle()
    this.changed()
  }

  /** Si la persona está dibujando: una herramienta o la regla armada (también con el dibujo a
   *  medias), la regla puesta, que se va con el siguiente clic, o un dibujo que se mueve. Mientras,
   *  lo que va escrito sobre los gráficos deja pasar el ratón (`.drawing`, style.css). */
  drawing(): boolean {
    return this.placing() || this.draggingOn !== null
  }

  /** Si el siguiente clic es de dibujar: una herramienta o la regla armada, o la regla puesta. */
  placing(): boolean {
    return this.armed !== null || this.ruler !== null
  }

  /** Si el último clic se apretó dibujando: acabar un dibujo o quitar la regla pasa al apretar, y al
   *  soltar ya no se dibuja, pero ese clic era del dibujo y no de lo que tenga debajo. */
  drewOnPress(): boolean {
    return this.pressedDrawing
  }

  /** El espacio de trabajo cuyos dibujos se ven: su `id`, o 'scratch' sin ninguno cargado. */
  async setSpace(space: string): Promise<void> {
    if (space === this.space && this.store) return
    this.space = space
    this.spaceKnown = true
    await this.reload()
  }

  /** El instrumento del run que se ve. */
  async setInstrument(instrument: string): Promise<void> {
    if (instrument === this.instrument && this.store) return
    this.instrument = instrument
    await this.reload()
  }

  currentSpace(): string {
    return this.space
  }

  /** Espera a que todo lo cambiado esté guardado, o a que guardarlo falle (Save as copia lo
   *  guardado): da cuántos cambios quedan sin guardar. */
  async settled(): Promise<number> {
    return (await this.store?.settled()) ?? 0
  }

  /** Los editores del gráfico `id`, que deja de verse: se guarda lo escrito, y lo que espere respuesta
   *  pasa a otro. */
  private leaveTexts(id: string) {
    this.texts.leave(id)
    this.texts.settle()
  }

  private async reload() {
    this.endNudge()
    this.texts.leave()
    this.store?.close()
    this.history.clear()
    this.clearRuler()
    this.disarm()
    // Hasta saber el espacio (el cargado se lee del disco al arrancar), nada: si no, se verían un
    // momento los de Scratch.
    if (!this.instrument || !this.spaceKnown) return
    // Lo que diga un almacén que ya no es el de ahora (otro espacio u otro instrumento), no se
    // pinta: solo termina de guardar lo suyo.
    const current = () => this.store === store
    const store: InstrumentStore = new InstrumentStore(this.space, this.instrument, this.server, {
      changed: (ids) => current() && this.storeChanged(ids),
      joins: (joins) => current() && this.host.joinsLoaded(store.instrument, joins),
      notice: (text) => this.host.notify(text),
      pending: () => current() && this.changed(),
      // Los textos, también los de un espacio que ya no se ve: lo escrito no se pierde por eso.
      saved: (ids) => this.texts.saved(store, ids),
      lost: (ids) => this.texts.lost(store, ids, false),
      refused: (ids) => {
        this.texts.lost(store, ids, true)
        if (!current()) return
        this.showSkipped()
        this.changed()
      },
    })
    this.store = store
    this.texts.settle()
    try {
      await store.load()
    } catch (e) {
      this.host.notify(`Drawings could not be loaded: ${(e as Error).message}`)
    }
    if (this.store !== store) return
    this.loaded = store
    for (const s of this.surfaces.values()) this.paint(s)
    this.texts.settle()
    this.host.joinsLoaded(store.instrument, store.joins())
    this.changed()
  }

  /** Le da a `surface` todos los dibujos del almacén y apunta lo que no se pudo pintar. */
  private paint(surface: DrawingSurface) {
    const all = this.store?.drawings() ?? []
    this.skipped = surface.setDrawings(all)
    this.showSkipped()
  }

  private storeChanged(ids: readonly string[]) {
    const store = this.store
    if (!store) return
    for (const id of ids) {
      const d = store.get(id)
      for (const s of this.surfaces.values()) {
        if (d && !unloadable(d)) s.upsert(d)
        else s.remove(id)
      }
    }
    this.skipped = store
      .drawings()
      .map((d) => ({ drawing: d, reason: unloadable(d) ?? '' }))
      .filter((x) => x.reason)
    this.showSkipped()
    this.changed()
  }

  /** Lo que la persona hizo en el gráfico `from`: a la pila de deshacer, al almacén y a los demás. */
  private edited(from: string, edits: DrawingEdit[]) {
    const store = this.store
    if (!store) return
    if (this.armed?.ruler) {
      this.placedRuler(from, edits)
      return
    }
    const moved = edits.flatMap((e) => (e.before ? [e.id] : []))
    const theirs = this.keepTheirs(store, moved, this.pressed, 'not moved')
    // Uno que ya no está (borrado en otro sitio, o de otro espacio) no se vuelve a poner por moverlo.
    const mine = edits.filter((e) => !theirs.includes(e.id) && (!e.before || store.get(e.id)))
    const changes: Change[] = mine.map((e) => ({
      id: e.id,
      // Lo que el almacén tenía, no lo que creía la superficie: es lo que hay que poder volver.
      before: store.get(e.id),
      after: e.after && { ...e.after, ...(e.after.author ? {} : { author: 'cayi' }) },
    }))
    this.record(store, changes)
    if (this.drawingOn === from) this.drawingOn = null
    if (this.armed?.sticky) {
      for (const [id, s] of this.surfaces) if (id !== from) s.setTool(this.armed.kind, true)
      this.showMode()
    } else if (this.armed && !edits.some((e) => e.before)) this.disarm()
  }

  /** De `ids`, los que otra pestaña cambió o borró desde `mark`, cuando empezó lo que se iba a hacer con
   *  ellos aquí: se queda lo suyo (Pis1), se pinta y se dice (`what`: 'not moved'). Es la misma cuenta
   *  para todo lo que dura: una flecha pulsada, un arrastre, un campo de la barrita, el editor de texto
   *  y la pregunta de borrar. */
  private keepTheirs(
    store: InstrumentStore,
    ids: readonly string[],
    mark: number,
    what: string,
  ): string[] {
    const theirs = store.changedSince(mark, ids)
    if (!theirs.length) return theirs
    if (this.store === store) this.storeChanged(theirs)
    const gone = theirs.every((id) => !store.get(id))
    this.host.notify(theirsText(theirs.length, gone, what))
    return theirs
  }

  /** El primer clic de un dibujo en `id`: pasa a activo y los demás se desarman hasta acabarlo. */
  private pointPlaced(id: string) {
    if (!this.armed) return
    if (this.drawingOn !== id) {
      this.drawingOn = id
      this.host.activate(id)
      for (const [other, s] of this.surfaces) {
        if (other !== id) s.setTool(null, false)
      }
    }
    this.showMode()
  }

  /** Arma la herramienta `kind` en todos los gráficos (`sticky`: se queda armada tras cada uno). */
  arm(kind: string, sticky: boolean, on: HTMLElement): void {
    if (!this.store) {
      this.host.notify('Open a run to draw on its instrument')
      return
    }
    this.armed = { kind, sticky }
    this.drawingOn = null
    for (const s of this.surfaces.values()) s.setTool(kind, sticky)
    this.modeHost = on
    this.showMode()
    this.changed()
  }

  private showMode() {
    if (!this.armed) {
      this.modeLabel.remove()
      return
    }
    const placed = this.drawingOn ? (this.surfaces.get(this.drawingOn)?.placedPoints() ?? 0) : 0
    this.modeLabel.textContent = modeText(
      this.armed.kind,
      placed,
      this.armed.ruler ? 'Ruler' : undefined,
    )
    const host = this.modeHost
    if (host && this.modeLabel.parentElement !== host) host.append(this.modeLabel)
  }

  private disarm() {
    this.armed = null
    this.drawingOn = null
    for (const s of this.surfaces.values()) s.setTool(null, false)
    this.modeLabel.remove()
    this.changed()
  }

  /** Arma la regla (Alt+E, `e`): una medida de fecha y precio que no se guarda y se va al
   *  siguiente clic o con Esc. */
  armRuler(on: HTMLElement): void {
    if (!this.store) {
      this.host.notify('Open a run to measure on it')
      return
    }
    this.clearRuler()
    this.arm('date-and-price-range', false, on)
    if (this.armed) {
      this.armed.ruler = true
      this.showMode()
    }
  }

  private placedRuler(from: string, edits: DrawingEdit[]) {
    const made = edits.find((e) => e.after && !e.before)?.after
    this.disarm()
    if (!made) return
    this.ruler = { chart: from, drawing: made }
    this.changed()
  }

  private clearRuler() {
    if (!this.ruler) return
    this.surfaces.get(this.ruler.chart)?.discard(this.ruler.drawing.id)
    this.ruler = null
    this.changed()
  }

  /** El texto de la regla a la vista, o null. */
  rulerShown(): string | null {
    if (!this.ruler) return null
    const [p0, p1] = this.ruler.drawing.points
    return p1 ? rulerText(p0, p1, this.stepOf(this.ruler.chart)) : null
  }

  /** El imán (débil, fuerte o apagado) en todos los gráficos. */
  setMagnet(mode: MagnetMode): void {
    this.magnet = mode
    for (const s of this.surfaces.values()) s.setMagnet(mode)
    this.changed()
  }

  magnetMode(): MagnetMode {
    return this.magnet
  }

  /** Lock all drawings: ninguno se mueve ni se borra; se siguen seleccionando y copiando. */
  setLockAll(on: boolean): void {
    this.lockAll = on
    for (const s of this.surfaces.values()) s.setLockAll(on)
    this.changed()
  }

  lockedAll(): boolean {
    return this.lockAll
  }

  /** Hide all drawings: ocultos, no borrados; el ⧉ los sigue dando. */
  setHideAll(on: boolean): void {
    this.hideAll = on
    if (on) this.disarm()
    for (const s of this.surfaces.values()) s.setDrawingsVisible(!on)
    this.changed()
  }

  hiddenAll(): boolean {
    return this.hideAll
  }

  /** Los que borraría Delete drawings… (todos los del instrumento menos los bloqueados; con Lock
   *  all, ninguno), para preguntarlo: borra esos y no los que lleguen mientras se pregunta. */
  deletable(): Asked {
    const all = this.lockAll ? [] : (this.store?.drawings() ?? []).filter((d) => !d.locked)
    return { ids: all.map((d) => d.id), mark: this.store?.mark() ?? 0 }
  }

  /** Delete drawings…: borra los de `asked` en un solo paso (Ctrl+Z los devuelve todos) y lo dice; los
   *  que otra pestaña cambió desde la pregunta se quedan. */
  deleteAll(asked: Asked): void {
    this.endNudge()
    const store = this.store
    if (!store) return
    const theirs = this.keepTheirs(store, asked.ids, asked.mark, 'not deleted')
    const still = new Set(this.deletable().ids)
    const gone = asked.ids.flatMap((id) => {
      const d = still.has(id) && !theirs.includes(id) ? store.get(id) : null
      return d ? [d] : []
    })
    if (!gone.length) return
    this.record(
      store,
      gone.map((d) => ({ id: d.id, before: d, after: null })),
    )
    const kept = theirs.filter((id) => store.get(id)).length
    this.host.notify(
      goneText('Deleted', gone.length) +
        (kept ? ` · ${kept} changed in another tab: not deleted` : ''),
    )
  }

  /** Lo que se abre para cambiar el seleccionado (un campo o una lista de la barrita): cuál es y desde
   *  cuándo, para no pisar al acabar lo que otro cambie entretanto. */
  opened(): Opened | null {
    const id = this.single()?.id
    return id && this.store ? { id, mark: this.store.mark() } : null
  }

  /** Cambia un dibujo desde la barrita del seleccionado (su estilo, su run, bloquearlo), como un
   *  paso más del deshacer. `since`: la marca de cuando se abrió lo que lo cambia; sin ella, es algo de
   *  un momento, sobre lo que hay ahora. */
  editDrawing(id: string, change: (d: Drawing) => Drawing, since?: number): void {
    this.endNudge()
    const store = this.store
    if (!store) return
    if (since !== undefined && this.keepTheirs(store, [id], since, 'not changed').length) return
    const before = store.get(id)
    if (before) this.record(store, [{ id, before, after: change(before) }])
  }

  /** Lo seleccionado, se vea o no. Solo lo saben los gráficos: aquí no se apunta aparte. */
  selection(): readonly string[] {
    return this.chosen()?.drawings.map((d) => d.id) ?? []
  }

  /** El seleccionado, si hay uno solo y se ve: el de la barrita, que solo sale si sus botones van a
   *  hacer algo. */
  single(): Drawing | null {
    const picked = this.picked()
    return picked?.drawings.length === 1 && picked.surface.sees(picked.drawings[0])
      ? picked.drawings[0]
      : null
  }

  /** Abre el editor de texto de `id` (doble clic en la barrita de un texto o una nota). */
  openText(id: string): void {
    for (const [chart, s] of this.surfaces)
      if (s.selection().includes(id)) {
        this.editText(chart, id, 40, 40)
        return
      }
  }

  /** La cruz de la barra: desarma la herramienta y quita la regla (sin tocar la selección). */
  escapeAll(): void {
    this.clearRuler()
    this.disarm()
    this.changed()
  }

  /** Esc (R5): el punto a medias, la herramienta, la selección. True si hizo algo. */
  escape(): boolean {
    this.endNudge()
    if (this.ruler) {
      this.clearRuler()
      return true
    }
    const pending = this.drawingOn && this.surfaces.get(this.drawingOn)
    if (pending && pending.placedPoints() > 0) {
      pending.cancelPending()
      this.drawingOn = null
      if (this.armed)
        for (const s of this.surfaces.values()) s.setTool(this.armed.kind, this.armed.sticky)
      this.showMode()
      return true
    }
    if (this.armed) {
      this.disarm()
      return true
    }
    for (const s of this.surfaces.values()) {
      if (s.selection().length) {
        s.select([])
        return true
      }
    }
    return false
  }

  /** Si hay algún dibujo seleccionado en un gráfico que se ve: entonces las teclas de dibujo son suyas.
   *  Con su gráfico fuera de la ventana, cerrado o detrás de otro panel, no. */
  picking(): boolean {
    return this.picked() !== null
  }

  /** Si una flecha movería algo de lo seleccionado, de lado y de arriba abajo; si no, es del gráfico:
   *  nada se mueve sin verse, ni una horizontal de lado. */
  movable(): { time: boolean; price: boolean } {
    const picked = this.picked()
    const can = picked?.drawings.filter((d) => picked.surface.sees(d)).map(movable) ?? []
    return { time: can.some((c) => c.time), price: can.some((c) => c.price) }
  }

  /** Lo seleccionado: lo tiene un solo gráfico (onlySelectedIn). */
  private chosen(): Picked | null {
    const store = this.store
    if (!store) return null
    for (const [chart, surface] of this.surfaces) {
      const drawings = surface.selection().flatMap((id) => store.get(id) ?? [])
      if (drawings.length) return { store, chart, surface, drawings }
    }
    return null
  }

  private picked(): Picked | null {
    const chosen = this.chosen()
    return chosen && !this.hideAll && onScreen(chosen.surface.element()) ? chosen : null
  }

  /** Lo seleccionado, para hacerle algo: con lo que se llevara movido ya apuntado. Nada mientras se
   *  arrastra uno con el ratón. */
  private take(): Picked | null {
    this.endNudge()
    return this.draggingOn === null ? this.picked() : null
  }

  /** Los de `picked` que una tecla puede borrar o mover (se ven y no están bloqueados) y cuántos se
   *  quedan. */
  private free({ surface, drawings }: Picked): { free: Drawing[]; left: Left } {
    const seen = drawings.filter((d) => surface.sees(d))
    const free = this.lockAll ? [] : seen.filter((d) => !d.locked)
    return {
      free,
      left: { locked: seen.length - free.length, unseen: drawings.length - seen.length },
    }
  }

  /** Dice por qué se quedan los de `left`, si se queda alguno (`what`: 'not deleted'). */
  private sayLeft(left: Left, what: string) {
    if (this.lockAll && left.locked) this.host.notify(`All drawings are locked (Lock all): ${what}`)
    else if (left.locked || left.unseen) this.host.notify(leftText(left, what))
  }

  /** Quita los seleccionados que se pueda, en un paso, y lo dice con lo que se queda (`did`:
   *  'Deleted'; `not`: 'not deleted'); los que quitó. */
  private removeSelected(
    did: string,
    not: string,
  ): { store: InstrumentStore; gone: Drawing[] } | null {
    const picked = this.take()
    if (!picked) return null
    const { free: gone, left } = this.free(picked)
    if (!gone.length) {
      this.sayLeft(left, not)
      return null
    }
    this.record(
      picked.store,
      gone.map((d) => ({ id: d.id, before: d, after: null })),
    )
    this.host.notify(goneAndLeftText(did, gone.length, left, not))
    return { store: picked.store, gone }
  }

  /** Supr, Retroceso y el botón de la barrita: borra los seleccionados. */
  deleteSelected(): void {
    this.removeSelected('Deleted', 'not deleted')
  }

  /** Ctrl+C: el texto de los seleccionados para el portapapeles, o null si no hay. También los que no
   *  se ven: copiar no les hace nada. */
  copySelected(): string | null {
    const picked = this.take()
    if (!picked) return null
    this.pasted = { text: '', times: 0 }
    this.host.notify(`Copied ${plural(picked.drawings.length, 'drawing')}`)
    return clipText(picked.store.instrument, picked.drawings)
  }

  /** Ctrl+X: lo mismo, y los borra. Los que se quedan ni se cortan ni se copian; si son todos, null (el
   *  portapapeles se queda como estaba). */
  cutSelected(): string | null {
    const cut = this.removeSelected('Cut', 'not cut')
    if (!cut) return null
    this.pasted = { text: '', times: 0 }
    return clipText(cut.store.instrument, cut.gone)
  }

  /** Ctrl+D: una copia de cada seleccionado que se vea, un poco apartada y seleccionada en su lugar. */
  duplicateSelected(): void {
    const picked = this.take()
    if (!picked) return
    const seen = picked.drawings.filter((d) => picked.surface.sees(d))
    const unseen = picked.drawings.length - seen.length
    if (unseen) this.host.notify(leftText({ locked: 0, unseen }, 'not duplicated'))
    if (!seen.length) return
    const by = this.copyOffset(picked.chart, picked.surface, seen[0].points[0].price)
    const copies = shifted(
      seen.map((d) => copyOf(d, this.host.run())),
      by.dt,
      by.dp,
    )
    if (copies) this.addCopies(picked.store, picked.chart, copies)
    else this.host.notify('Not duplicated: it would go below zero')
  }

  /** Ctrl+V: pega los dibujos de `text` en el gráfico bajo el ratón, centrados en él; con el ratón en
   *  otro sitio, en el activo y un poco apartados de donde estaban (y de lo pegado antes), o en medio
   *  si ahí no se verían. Todos o ninguno; los que no valen se quedan fuera, y se dice. False si `text`
   *  no son dibujos de este panel. */
  paste(text: string): boolean {
    const { drawings: clip, of } = readClip(text)
    if (!clip.length) return false
    this.endNudge()
    const store = this.store
    const pointer = this.host.pointer()
    const chart = pointer?.chart ?? this.host.active()
    const surface = this.surfaces.get(chart)
    const why = !store
      ? 'open a run first'
      : this.hideAll
        ? 'all drawings are hidden (Hide all)'
        : !surface || !onScreen(surface.element())
          ? 'no chart in view'
          : store.drawings().length + clip.length > MAX_DRAWINGS
            ? `at most ${MAX_DRAWINGS} drawings per instrument`
            : null
    if (why || !store || !surface) {
      this.host.notify(`Not pasted: ${why}`)
      return true
    }
    const copies = clip.map((d) => copyOf(d, this.host.run()))
    const under = pointer && surface.pointAt(pointer.x, pointer.y)
    const placed = under
      ? centeredAt(copies, under, this.barOf(chart))
      : this.pasteApart(chart, surface, copies, text)
    if (!placed) {
      this.host.notify('Not pasted: it would go below zero here')
      return true
    }
    this.addCopies(store, chart, placed)
    if (clip.length < of)
      this.host.notify(`Pasted ${clip.length} of ${of} drawings: the rest are not valid`)
    this.host.activate(chart)
    return true
  }

  /** Lo pegado sin el ratón en un gráfico: apartado de su sitio, y más cada vez que se repite. */
  private pasteApart(
    chart: string,
    surface: DrawingSurface,
    copies: Drawing[],
    text: string,
  ): Drawing[] | null {
    this.pasted = { text, times: this.pasted.text === text ? this.pasted.times + 1 : 1 }
    const by = this.copyOffset(chart, surface, copies[0].points[0].price)
    const { times } = this.pasted
    const apart = shifted(copies, times * by.dt, times * by.dp)
    const from = surface.pointIn(0, 1)
    const to = surface.pointIn(1, 0)
    const middle = surface.pointIn(0.5, 0.5)
    if (!from || !to || !middle) return apart
    const seen = (d: Drawing) => inView(d, [from.t / 1000, to.t / 1000], [from.price, to.price])
    return apart?.some(seen) ? apart : centeredAt(copies, middle, this.barOf(chart))
  }

  /** Lo que se aparta una copia en `chart`: unas velas a la derecha y un precio redondo hacia abajo. */
  private copyOffset(chart: string, surface: DrawingSurface, price: number) {
    return {
      dt: surface.barsIn(COPY_PX) * this.barOf(chart),
      dp: -this.priceStep(surface, COPY_PX, price),
    }
  }

  /** Lo que dura una vela de `chart`, en ms. */
  private barOf(chart: string): number {
    return 1000 * (this.stepOf(chart) ?? 60)
  }

  /** Un precio redondo de `px` píxeles o más junto a `price`; 0 sin escala. */
  private priceStep(surface: DrawingSurface, px: number, price: number): number {
    const least = surface.priceIn(px, price)
    return least ? niceStep(least) : 0
  }

  /** Pone `copies`, en un solo paso del deshacer, y los deja seleccionados en `chart`. */
  private addCopies(store: InstrumentStore, chart: string, copies: Drawing[]) {
    if (store.drawings().length + copies.length > MAX_DRAWINGS)
      return this.host.notify(`Not copied: at most ${MAX_DRAWINGS} drawings per instrument`)
    this.record(
      store,
      copies.map((d) => ({ id: d.id, before: null, after: { ...d, author: 'cayi' } })),
      'copy',
    )
    this.surfaces.get(chart)?.select(copies.map((d) => d.id))
  }

  /** Una flecha: mueve los seleccionados `bars` velas y `steps` pasos de precio (con `big`, diez
   *  veces eso), todos o ninguno. `repeat`: la tecla sigue pulsada, y es el mismo paso del deshacer. */
  nudge(bars: number, steps: number, big: boolean, repeat: boolean): void {
    if (!repeat) this.endNudge()
    this.nudging ??= this.startNudge()
    this.dropChanged()
    const now = this.nudging
    if (!now?.moved.length) return
    const { surface } = now.picked
    const at = { ...now.at }
    const times = big ? BIG_NUDGE : 1
    at.steps += times * steps
    const spot = (n: number) =>
      (onLadder(now.ladder, now.moved, { bars: n, steps: 0 }) ?? [])
        .flatMap((d) => (movable(d).time ? d.points.map((p) => surface.barOf(p.t)) : []))
        .join()
    // Sin ninguno que se mueva de lado, ninguna cuenta de velas se vería distinta: buscarla no acabaría.
    if (bars && now.moved.some((d) => movable(d).time))
      for (let i = 0; i < times; i++) at.bars = visibleBars(spot, at.bars, bars > 0 ? 1 : -1)
    const next = onLadder(now.ladder, now.moved, at)
    // Los que ya no se verían dejarían de poder moverse: se paran antes, como lo que no baja de cero.
    const why = !next
      ? 'it would go below zero'
      : next.every((d) => surface.sees(d))
        ? null
        : 'it would leave the view'
    if (!next || why) {
      this.host.notify(`Not moved: ${why}`)
      return
    }
    now.at = at
    now.moved = next
    for (const d of next) for (const s of this.surfaces.values()) s.upsert(d)
  }

  private startNudge(): DrawingsController['nudging'] {
    if (this.draggingOn !== null) return null
    const picked = this.picked()
    if (!picked) return null
    const { free, left } = this.free(picked)
    this.sayLeft(left, 'not moved')
    if (!free.length) return null
    const { chart, surface } = picked
    const bar = this.barOf(chart)
    const price = this.priceStep(surface, NUDGE_PX, free[0].points[0].price)
    const scale = [0, 0.5, 1].map((f) => surface.pointIn(0, f)?.price).join()
    const last = this.lastLadder
    const same =
      last?.chart === chart &&
      last.ladder.bar === bar &&
      (last.scale === scale || last.ladder.price === price)
    const at = same ? rungOf(last.ladder, free) : null
    const ladder =
      last && at ? last.ladder : { base: new Map(free.map((d) => [d.id, d.points])), bar, price }
    this.lastLadder = { ladder, chart, scale }
    return {
      picked,
      mark: picked.store.mark(),
      moved: free,
      ladder,
      at: at ?? { bars: 0, steps: 0 },
    }
  }

  /** Deja de mover los que otra pestaña cambió o borró entretanto. */
  private dropChanged() {
    const now = this.nudging
    if (!now) return
    const ids = now.moved.map((d) => d.id)
    const theirs = this.keepTheirs(now.picked.store, ids, now.mark, 'not moved')
    if (!theirs.length) return
    now.moved = now.moved.filter((d) => !theirs.includes(d.id))
    this.lastLadder = null
  }

  /** Apunta y guarda lo movido con la flecha, si se estaba moviendo algo. */
  private endNudge() {
    this.dropChanged()
    const now = this.nudging
    if (!now) return
    this.nudging = null
    const { store } = now.picked
    const changes = now.moved.flatMap((after) => {
      const before = store.get(after.id)
      return before && !sameDrawing(before, after) ? [{ id: after.id, before, after }] : []
    })
    if (changes.length) this.record(store, changes)
  }

  /** Ctrl+Z / Ctrl+Shift+Z (Dh-1). */
  undo(): void {
    this.step('undo')
  }

  redo(): void {
    this.step('redo')
  }

  private step(cause: Extract<Cause, 'undo' | 'redo'>) {
    this.endNudge()
    const store = this.store
    if (!store) return
    const result =
      cause === 'undo'
        ? this.history.undo((id) => store.get(id))
        : this.history.redo((id) => store.get(id))
    if (result.ok) {
      const { changes } = result
      const seenBefore = changes.some((c) => this.seen(c.before))
      this.texts.changed(changes)
      store.commit(changes, cause)
      this.sayStep(cause, changes, seenBefore || changes.some((c) => this.seen(c.after)))
    } else if (result.reason === 'changed-elsewhere')
      this.host.notify(
        `Changed in another tab or panel: not ${cause === 'undo' ? 'undone' : 'redone'}`,
      )
    else this.host.notify(cause === 'undo' ? 'Nothing to undo' : 'Nothing to redo')
  }

  /** Si `d` se ve en algún gráfico. */
  private seen(d: Drawing | null): boolean {
    return d !== null && [...this.surfaces.values()].some((s) => s.sees(d))
  }

  /** Deshacer y rehacer dicen lo que quitan, como todo borrado, y lo que hacen fuera de la vista
   *  (`seen` false). */
  private sayStep(cause: 'undo' | 'redo', changes: readonly Change[], seen: boolean) {
    const gone = changes.filter((c) => c.after === null).length
    if (gone)
      this.host.notify(
        cause === 'undo'
          ? goneText('Undone: removed', gone, 'edit.redo')
          : goneText('Deleted', gone),
      )
    else if (!seen)
      this.host.notify(
        `${cause === 'undo' ? 'Undone' : 'Redone'} out of view: ${plural(changes.length, 'drawing')}`,
      )
  }

  /** Las uniones de los perfiles del instrumento cambiaron aquí (Alt++ / Alt+−): se guardan. */
  joinsChanged(instrument: string, joins: Record<string, number[]>): void {
    if (this.store?.instrument === instrument) this.store.setJoins(joins)
  }

  /** El editor del texto de un dibujo de texto o nota, sobre el gráfico `chart` (texts.ts). */
  private editText(chart: string, id: string, x: number, y: number) {
    if (this.store && this.surfaces.has(chart)) this.texts.open(this.store, chart, id, x, y)
  }

  /** Un gesto de la persona: un paso del deshacer y, al almacén, un cambio por dibujo. */
  private record(store: InstrumentStore, changes: Change[], cause: Cause = 'edit') {
    // Un texto de un espacio que ya no se ve se guarda en el suyo, sin entrar en este deshacer.
    if (store === this.store) this.history.push(changes)
    this.texts.changed(changes)
    store.commit(changes, cause)
  }

  /** El aviso del gráfico: lo que no se pudo pintar y lo que el panel rechazó guardar. */
  private showSkipped() {
    const n = this.skipped.length
    const refused = this.store?.refused() ?? []
    const text = [
      n && `${plural(n, 'drawing')} could not be loaded (kept, not drawn)`,
      refused.length &&
        `${plural(refused.length, 'drawing change')} refused by the panel (not saved)`,
    ]
    const detail = [
      ...this.skipped.map((x) => `${x.drawing.tool} ${x.drawing.id}: ${x.reason}`),
      ...refused.map((x) => `${x.id ?? 'profile joins'}: ${x.reason}`),
    ]
    for (const s of this.surfaces.values())
      s.setNotice(text.filter(Boolean).join(' · '), detail.join('\n'))
  }

  private changed() {
    this.shown = this.single()?.id ?? null
    for (const cb of this.listeners) cb()
  }

  /** Lo que hay, para el ⧉ y la prueba. */
  summary(): DrawingsSummary {
    const all = this.store?.drawings() ?? []
    return {
      space: this.space,
      instrument: this.instrument,
      count: all.length,
      hidden: all.filter((d) => d.hidden).length,
      skipped: this.skipped.map((x) => ({
        id: x.drawing.id,
        tool: x.drawing.tool,
        reason: x.reason,
      })),
      tool: this.armed?.ruler ? 'ruler' : (this.armed?.kind ?? null),
      pending: this.store?.pendingCount() ?? 0,
      refused: this.store?.refused() ?? [],
      magnet: this.magnet,
      locked: this.lockAll,
      hiddenAll: this.hideAll,
      ruler: this.rulerShown(),
      selection: [...this.selection()],
    }
  }

  /** Los dibujos del almacén (el ⧉ y la prueba). */
  drawings(): readonly Drawing[] {
    return this.store?.drawings() ?? []
  }
}
