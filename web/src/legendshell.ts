// Abrir y recoger la leyenda de un gráfico de precio con un solo botón.
// Abierta: título, vela, una fila por indicador y, debajo, ⌃; tras él, las notas,
// que cambian con cada vela y así no lo mueven. Recogida: solo ⌄, "Chart 2 · 15m" (sin "Chart 2" con
// un gráfico solo) y la señal del aviso más grave de la vela, si tiene alguno; las filas del volumen y
// del %B, sobre sus franjas, dicen solo su nombre.
//
// La señal: ⚠ con una liquidación (a 3000 K, dos puntos de color casi no se distinguen, así que lo
// grave cambia de forma) y, si no, un punto, en magenta con una parada del grid y
// en naranja con lo de los datos. Las dos en el mismo hueco: nada se mueve de una vela a otra.
//
// Lo que ella elige (el botón, un clic en la línea recogida, `Space v h`) manda en ese gráfico y se
// guarda (`ChartState.legend`). Sin elegir, se decide sola según el alto del gráfico y lo que taparía
// (legendfit.ts), al
// cargar y al cambiar el tamaño del gráfico, el run, el marco o los indicadores: nunca al mover el
// ratón ni al desplazar la vista. Lo automático no se guarda. Si al pulsar queda como iría sola, se
// olvida lo elegido, salvo que sea volver a lo que estaba guardado.
//
// Abierta y sin sitio, no sale nunca del panel de velas: cede los indicadores ("› N indicators", que
// abre su lista: legendlist.ts), luego las notas y al final las líneas de más del título y de la vela.
// Tampoco eso se guarda.

import { createLegendCard } from './legendcard'
import { collapsesAlone, coverOf, type LegendRoom, type LegendText, yieldedIn } from './legendfit'
import { lineAt } from './legendhover'
import { alertLabel, type LegendAlert, type LegendNote, worstAlert } from './legendnotes'

/** Lo que ella eligió para la leyenda de un gráfico. */
export type LegendChoice = 'open' | 'collapsed'

/** La primera línea de la leyenda con dos o más gráficos: cuál es, su marco y en qué difiere de lo
 *  de fábrica; con uno solo, `chart` null: solo se enseña el marco, recogida. */
export interface LegendTitle {
  chart: number | null
  tf: string | null
  /** "linear", "unlinked"… */
  notes: readonly string[]
}

/** Qué hay ahora, para decidir si se abre o se recoge sola. */
export interface LegendState {
  text: LegendText
  room: LegendRoom
  /** El run: con otro, se decide sin mirar cómo estaba. */
  run: string
  /** Lo demás que, si cambia, hace que se vuelva a decidir: el marco, los indicadores y el tamaño del
   *  gráfico. No, lo que cambia al mover el ratón o la vista (el ancho del eje, la fila del TPO). */
  key: string
}

export interface LegendShell {
  /** Las tres partes que van en la leyenda además de los indicadores. */
  readonly title: HTMLElement
  readonly notes: HTMLElement
  /** El pie: el botón, la línea recogida y la señal de los avisos. Va tras los indicadores. */
  readonly foot: HTMLElement
  setTitle(title: LegendTitle): void
  /** Los fills de la vela (HTML, en una línea; '' sin ninguno) y sus notas, la más grave primero. */
  setNotes(fills: string, notes: readonly LegendNote[]): void
  /** Mira si se abre o se recoge sola, y qué cede. */
  fit(state: LegendState): void
  /** La fila que señala el ratón: con la de los avisos, su ficha. */
  setLit(line: HTMLElement | null): void
  /** La abre o la recoge, porque ella lo ha pedido. */
  toggle(): void
  collapsed(): boolean
  /** El aviso más grave de la vela que dice la leyenda; null, sin ninguno. */
  alert(): LegendAlert | null
  /** La parte del panel de velas que taparía abierta (de 0 a 1), la última vez que se decidió. */
  cover(): number
  /** Lo que eligió ella; null, va sola. */
  choice(): LegendChoice | null
  setChoice(choice: LegendChoice | null): void
  /** Lo que acaba de guardar el espacio de trabajo: desde ahora, volver a ello es volver a lo guardado. */
  setGiven(choice: LegendChoice | null): void
  hideCard(): void
  dispose(): void
}

const div = (className: string) => {
  const e = document.createElement('div')
  e.className = className
  return e
}

/** Lo que le pide a quien la crea. */
export interface LegendShellHost {
  /** Ella la ha abierto o recogido. */
  onChoose(): void
  /** Abre o cierra la lista de los indicadores que ceden, colgada de su botón; `otherwise`, a dónde va el
   *  foco si ese botón ya no se ve. */
  toggleList(anchor: HTMLElement, otherwise: HTMLElement): void
  /** Ya no ceden, o se recoge: esa lista se cierra. */
  closeList(): void
}

/** Crea la de `legend`, la leyenda del gráfico `id`, abierta y vacía. */
export function createLegendShell(
  id: string,
  legend: HTMLElement,
  host: LegendShellHost,
): LegendShell {
  const title = div('chart-title legend-row')
  title.hidden = true
  const foot = div('legend-footer legend-row')
  const fold = document.createElement('button')
  fold.type = 'button'
  fold.className = 'icon fold'
  /** "Chart 2 · 15m", recogida. Lo escribe style.css (data-text), para que no entre en el texto de la
   *  leyenda. */
  const said = document.createElement('span')
  said.className = 'legend-said'
  /** "› 5 indicators", igual: abierta, los que no caben, y abre su lista. */
  const more = document.createElement('button')
  more.type = 'button'
  more.className = 'legend-said legend-listed'
  more.title = 'Hide, set up or remove them'
  more.setAttribute('aria-haspopup', 'dialog')
  more.setAttribute('aria-expanded', 'false')
  more.hidden = true
  more.addEventListener('click', () => host.toggleList(more, fold))
  const dot = document.createElement('button')
  dot.type = 'button'
  dot.className = 'legend-dot'
  dot.hidden = true
  foot.append(fold, said, more, dot)
  const notes = div('legend-notes')
  const fillsLine = div('legend-fills legend-row')
  const alertLine = div('legend-alert legend-row')
  const alertText = document.createElement('span')
  const alertMore = document.createElement('span')
  alertMore.className = 'legend-more'
  alertLine.append(alertText, alertMore)
  notes.append(fillsLine, alertLine)
  const card = createLegendCard(id)
  dot.setAttribute('aria-describedby', card.id)

  let choice: LegendChoice | null = null
  /** Lo que lleva lo guardado (setChoice, setGiven): volver a ello no es olvidarlo, aunque iría sola
   *  igual. */
  let given: LegendChoice | null = null
  let alone = false
  let yielded = 0
  let cover = 0
  let titled: LegendTitle = { chart: null, tf: null, notes: [] }
  let studies = 0
  let last: { run: string; key: string } | null = null
  const collapsed = () => (choice === null ? alone : choice === 'collapsed')

  let alert: LegendAlert | null = null
  let label = ''
  /** Dónde está el ratón en la ventana; null, fuera. Por su sitio y no con pointerenter: si la señal
   *  sale bajo el ratón quieto, el navegador no lo avisa. */
  let pointer: { x: number; y: number } | null = null
  const onDot = () => {
    if (!pointer) return false
    return lineAt([dot.getBoundingClientRect()], pointer.x, pointer.y) === 0
  }
  /** Pone la señal del aviso de ahora, el de la vela que dice la leyenda: nunca el de otra. Sin aviso se
   *  esconde y, si tenía el foco, pasa al botón. Con el ratón encima se queda en blanco en su sitio: ahí
   *  la vela es la última y, escondida, el gráfico recuperaría el ratón y con él la vela de debajo, que
   *  la volvería a sacar: parpadearía. */
  const showDot = () => {
    dot.dataset.alert = alert ?? 'none'
    dot.setAttribute('aria-label', label)
    if (alert !== null) dot.hidden = false
    else if (!dot.hidden && !onDot()) {
      const focused = document.activeElement === dot
      dot.hidden = true
      if (focused) fold.focus({ preventScroll: true })
    }
  }

  const show = () => {
    const shut = collapsed()
    legend.classList.toggle('collapsed', shut)
    legend.dataset.yielded = shut ? '' : String(yielded)
    const label = shut ? 'Expand legend' : 'Collapse legend'
    fold.setAttribute('aria-expanded', String(!shut))
    fold.setAttribute('aria-label', label)
    fold.title = label
    const name = [titled.chart === null ? '' : `Chart ${titled.chart}`, titled.tf ?? '']
    said.dataset.text = shut ? name.filter(Boolean).join(' · ') : ''
    said.hidden = !shut
    const listed = !shut && yielded > 0 && studies > 0
    // Antes de esconder su botón: el foco vuelve a él y, escondido, pasa al de recogerla.
    if (!listed && !more.hidden) host.closeList()
    const focused = document.activeElement
    more.hidden = !listed
    more.dataset.text = `› ${studies} ${studies === 1 ? 'indicator' : 'indicators'}`
    more.setAttribute('aria-label', more.dataset.text.slice(2))
    // El foco en algo que se acaba de recoger no se pierde: pasa al botón.
    if (focused instanceof HTMLElement && legend.contains(focused) && !focused.checkVisibility())
      fold.focus({ preventScroll: true })
  }
  const toggle = () => {
    const shut = !collapsed()
    // Si queda como iría sola, vuelve a ir sola: sin nada elegido, sin guardar y
    // sin "•". Antes de decidirse por primera vez (sin run), aún no se sabe cómo iría.
    const next = shut ? 'collapsed' : 'open'
    choice = last !== null && shut === alone && next !== given ? null : next
    card.hide()
    show()
    host.onChoose()
  }
  fold.addEventListener('click', toggle)
  // La señal es parte de la línea recogida: un clic en ella la abre.
  dot.addEventListener('click', () => {
    if (collapsed()) toggle()
  })
  const stopping = new AbortController()
  const moved = (e: PointerEvent) => {
    pointer = e.type === 'pointerleave' ? null : { x: e.clientX, y: e.clientY }
    if (alert === null && !dot.hidden) showDot()
  }
  // También con pointerout: al salir del gráfico hacia la señal, llega antes que el pointerleave que le
  // quita la cruz, y el pointermove, después.
  const listening = { capture: true, signal: stopping.signal }
  document.addEventListener('pointerout', moved, listening)
  document.addEventListener('pointermove', moved, listening)
  document.documentElement.addEventListener('pointerleave', moved, { signal: stopping.signal })
  dot.addEventListener('pointerenter', () => card.show(dot))
  dot.addEventListener('pointerleave', () => card.hide(dot))
  dot.addEventListener('focus', () => dot.matches(':focus-visible') && card.show(dot))
  dot.addEventListener('blur', () => card.hide(dot))
  dot.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') card.hide()
  })
  show()

  return {
    title,
    notes,
    foot,
    setTitle: (next) => {
      titled = next
      title.hidden = next.chart === null
      show()
      if (next.chart === null) return title.replaceChildren()
      const name = document.createElement('b')
      name.textContent = `Chart ${next.chart}`
      const differs = document.createElement('span')
      differs.className = 'muted'
      differs.textContent = next.notes.length ? ` · ${next.notes.join(' · ')}` : ''
      title.replaceChildren(name, next.tf ? ` · ${next.tf}` : '', differs)
    },
    setNotes: (fills, list) => {
      fillsLine.innerHTML = fills
      const line = list.find((n) => !n.quiet)
      alertText.className = `legend-alert-text ${line?.className ?? ''}`
      alertText.textContent = line?.text ?? ''
      alertMore.textContent = line && list.length > 1 ? `+${list.length - 1}` : ''
      alert = worstAlert(list)
      label = alertLabel(list)
      showDot()
      card.set(list)
    },
    fit: ({ text, room, run, key }) => {
      // Sin tamaño (su panel, detrás de otra pestaña), nada que mirar.
      if (room.pane.width <= 0 || room.pane.height <= 0) return
      const same = last?.run === run && last.key === key
      const needs = yieldedIn(text, room)
      if (same) yielded = Math.max(yielded, needs)
      else {
        cover = coverOf(text, room)
        alone = collapsesAlone(cover, room.chart, last?.run === run ? alone : null)
        yielded = needs
      }
      last = { run, key }
      studies = text.studies.length
      show()
    },
    setLit: (line) => {
      if (line === alertLine) card.show(alertLine)
      else card.hide(alertLine)
    },
    toggle,
    collapsed,
    alert: () => alert,
    cover: () => cover,
    choice: () => choice,
    setChoice: (next) => {
      choice = given = next
      show()
    },
    setGiven: (next) => {
      given = next
    },
    hideCard: () => card.hide(),
    dispose: () => {
      stopping.abort()
      card.dispose()
    },
  }
}
