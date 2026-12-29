// Los editores del texto de un dibujo (texto o nota) y lo que se escribe en ellos hasta que el panel lo
// guarda (docs/panel.md, "Un texto a medio escribir no se pierde"). Uno se cierra al guardar, pero su
// texto se recuerda (`drafts`) hasta que el servidor lo acepta: si dice que otro cambió el dibujo (412) o
// lo rechaza, el editor vuelve a abrirse con lo escrito y pregunta. Con su gráfico cerrado, pasa a otro
// que lo pinte; si no hay ninguno (o el dibujo es de otro espacio), se queda suelto sobre la página.

import type { Change } from './history'
import type { Drawing } from './model'
import { theirsText } from './notices'
import type { InstrumentStore } from './store'

/** Lo que los editores necesitan del controlador. */
export interface TextHost {
  /** El almacén de ahora del espacio y del instrumento de `store`, o él mismo si ya no se ven. */
  current(store: InstrumentStore): InstrumentStore
  /** El gráfico a la vista donde poner el editor de un dibujo de `store`: `chart` si puede ser, si no,
   *  otro; null si no hay (o no se ven los de `store`). */
  place(store: InstrumentStore, chart: string): { chart: string; element: HTMLElement } | null
  /** Apunta un cambio como un gesto. */
  record(store: InstrumentStore, changes: Change[]): void
  notify(text: string): void
  /** Si hay un botón del ratón apretado. */
  held(): boolean
}

/** Por qué espera respuesta: otro lo cambió o lo borró, o el panel no quiso guardarlo. */
type Asked = 'changed' | 'deleted' | 'refused'

interface Editor {
  store: InstrumentStore
  id: string
  chart: string
  x: number
  y: number
  box: HTMLTextAreaElement
  /** El dibujo al abrirlo. */
  opened: Drawing
  /** La marca del almacén al abrirlo o al preguntar (InstrumentStore.mark). */
  mark: number
  asked: Asked | null
}

/** Un texto ya mandado que el servidor aún no ha aceptado. */
type Draft = Pick<Editor, 'store' | 'id' | 'chart' | 'x' | 'y' | 'opened'> & { text: string }

/** Lo que separa, en píxeles, un editor suelto del siguiente. */
const LOOSE_STEP = 90

/** Los editores de texto abiertos y los textos por guardar. */
export class TextEditors {
  private readonly editors = new Map<string, Editor>()
  private readonly drafts = new Map<string, Draft>()
  private guarded = false
  private readonly host: TextHost

  constructor(host: TextHost) {
    this.host = host
  }

  /** Abre el editor de `id` en `chart`, en `x`, `y`; si ya lo está, le da el foco. */
  open(store: InstrumentStore, chart: string, id: string, x: number, y: number): void {
    const already = this.editors.get(id)
    if (already) {
      already.box.focus()
      return
    }
    const opened = store.get(id)
    if (!opened) return
    const editor = this.show({ store, id, chart, x, y, opened, text: opened.text ?? '' })
    // La librería lo pide al apretar: el clic, al soltar, se llevaría el foco a la página y el editor se
    // cerraría solo. Se enfoca tras soltar, y desde entonces perder el foco lo guarda.
    const focus = () => setTimeout(() => this.editors.get(id) === editor && editor.box.focus())
    if (this.host.held()) window.addEventListener('pointerup', focus, { once: true })
    else focus()
  }

  private show({ text, ...draft }: Draft): Editor {
    const box = document.createElement('textarea')
    const editor: Editor = { ...draft, box, mark: draft.store.mark(), asked: null }
    this.editors.set(draft.id, editor)
    this.guard()
    box.className = 'drawing-text-editor'
    box.value = text
    box.rows = 3
    box.setAttribute('aria-label', 'Drawing text')
    let focused = false
    box.addEventListener('focus', () => (focused = true))
    box.addEventListener('blur', () => {
      // Tras preguntar, solo contestan Intro y Esc.
      if (focused && !editor.asked && this.editors.get(editor.id) === editor) this.save(editor)
    })
    box.addEventListener('keydown', (e) => {
      e.stopPropagation()
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault()
        if (!e.repeat) this.save(editor)
      } else if (e.key === 'Escape') this.close(editor)
    })
    this.put(editor)
    return editor
  }

  /** Lo pone en su gráfico, en otro o suelto sobre la página. */
  private put(editor: Editor) {
    const { box } = editor
    // Al cambiarlo de sitio, el navegador le quita el foco.
    const focused = document.activeElement === box
    const place = this.host.place(editor.store, editor.chart)
    box.classList.toggle('loose', !place)
    if (place) {
      if (place.chart !== editor.chart) [editor.x, editor.y] = [40, 40]
      editor.chart = place.chart
      box.style.left = `${Math.round(editor.x)}px`
      box.style.top = `${Math.round(editor.y)}px`
      place.element.append(box)
      if (focused) box.focus()
      return
    }
    const others = [...this.editors.values()].filter((e) => e !== editor)
    const n = others.filter((e) => e.box.classList.contains('loose')).length
    box.style.left = ''
    box.style.top = `${120 + n * LOOSE_STEP}px`
    document.body.append(box)
    if (focused) box.focus()
  }

  private close(editor: Editor) {
    this.editors.delete(editor.id)
    this.guard()
    editor.box.remove()
  }

  private save(editor: Editor) {
    const { store, id, opened, asked } = editor
    const now = store.get(id)
    const text = editor.box.value
    // Sin nada escrito, o si ya dice lo mismo, no hay nada que guardar encima de lo que haya.
    if (text === (opened.text ?? '')) return this.close(editor)
    if (now && text === (now.text ?? '') && asked !== 'refused') return this.close(editor)
    if (store.changedSince(editor.mark, [id]).length)
      return this.ask(editor, now ? 'changed' : 'deleted')
    this.close(editor)
    // Borrado aquí mismo: no se devuelve sin haberlo preguntado.
    if (!now && !asked) return
    const { chart, x, y } = editor
    this.drafts.set(id, { store, id, chart, x, y, opened, text })
    this.guard()
    const after = { ...(now ?? opened), text }
    this.host.record(store, [{ id, before: now, after }])
  }

  /** Lo deja abierto, lo dice y espera a Intro (guarda este texto) o a Esc (no). */
  private ask(editor: Editor, why: Asked) {
    const { box, store, id } = editor
    editor.mark = store.mark()
    editor.asked = why
    box.classList.add('conflict')
    const reason = store.refused().find((r) => r.id === id)?.reason
    box.title =
      why === 'refused'
        ? `Text not saved (${reason ?? 'refused by the panel'}): Enter tries again`
        : theirsText(
            1,
            why === 'deleted',
            `Enter ${why === 'deleted' ? 'brings it back' : 'saves your text'}`,
          )
    this.host.notify(`${box.title}, Esc does not`)
    // Que Intro y Esc le lleguen, salvo si se está en otra cosa.
    setTimeout(() => {
      const busy = document.activeElement
      if (this.editors.get(id) === editor && (!busy || busy === document.body)) box.focus()
    })
  }

  /** El servidor aceptó lo de `ids`: sus textos ya están guardados. */
  saved(store: InstrumentStore, ids: readonly string[]): void {
    for (const id of ids) if (this.drafts.get(id)?.store === store) this.drafts.delete(id)
    this.guard()
  }

  /** Lo de `ids` no se guardó: otro los cambió (`refused` false) o el panel los rechazó. Los que
   *  llevaban un texto recién escrito vuelven a abrirse con él. */
  lost(store: InstrumentStore, ids: readonly string[], refused: boolean): void {
    for (const id of ids) {
      const draft = this.drafts.get(id)
      if (draft?.store !== store) continue
      this.drafts.delete(id)
      const now = store.get(id)
      if (!refused && now?.text === draft.text) continue
      const open = this.editors.get(id)
      // Abierto otra vez mientras se guardaba: con lo que lleve, que parte del texto no guardado.
      if (open) open.opened = draft.opened
      const editor = open ?? this.show({ ...draft, store: this.host.current(store) })
      this.ask(editor, refused ? 'refused' : now ? 'changed' : 'deleted')
    }
    this.guard()
  }

  /** Lo que se acaba de hacer aquí (`changes`): un texto que ya no es el de su dibujo (se deshizo, se
   *  borró) no hay que recordarlo. */
  changed(changes: readonly Change[]): void {
    for (const { id, after } of changes)
      if (after?.text !== this.drafts.get(id)?.text) this.drafts.delete(id)
    this.guard()
  }

  /** El gráfico `chart` se cierra o deja de verse, o (sin él) se va el espacio o el instrumento: guarda lo
   *  escrito, y lo que espere respuesta pasa a otro sitio. */
  leave(chart?: string): void {
    for (const editor of [...this.editors.values()]) {
      if (chart !== undefined && editor.chart !== chart) continue
      if (editor.box.classList.contains('loose')) continue
      if (!editor.asked) this.save(editor)
    }
  }

  /** Vuelve a poner los que siguen abiertos en su sitio, tras irse un gráfico o cambiar de almacén. */
  settle(): void {
    for (const editor of this.editors.values()) {
      const store = this.host.current(editor.store)
      if (store !== editor.store) {
        editor.store = store
        editor.mark = store.mark()
      }
      const place = this.host.place(editor.store, editor.chart)
      const loose = editor.box.classList.contains('loose')
      if (place ? loose || place.chart !== editor.chart : !loose) this.put(editor)
    }
  }

  /** Al irse de la página con algo escrito que se perdería, el navegador pregunta. */
  private readonly onLeave = (e: BeforeUnloadEvent) => {
    const written = [...this.editors.values()].some((x) => x.box.value !== (x.opened.text ?? ''))
    if (written || this.drafts.size) e.preventDefault()
  }

  /** Solo escucha `beforeunload` mientras hay un editor o un texto por guardar: puesto siempre, el
   *  navegador consulta a la página antes de cada recarga y la retrasa. */
  private guard() {
    const on = this.editors.size > 0 || this.drafts.size > 0
    if (on === this.guarded) return
    this.guarded = on
    if (on) window.addEventListener('beforeunload', this.onLeave)
    else window.removeEventListener('beforeunload', this.onLeave)
  }
}
