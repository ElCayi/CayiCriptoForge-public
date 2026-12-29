// Las filas de los indicadores en la leyenda de un gráfico de precio, con sus controles: 👁 lo
// oculta, ⚙ abre sus ajustes en una ventana centrada y ✕ lo quita (y "ƒx Indicators", en la fila de
// la sección, lo vuelve a poner: MC-3). Los nombres van en gris y los valores, en el color de su línea
// en el gráfico. Recogerla entera es de legendshell.ts. Las filas se rehacen solo
// al cambiar los indicadores o al pintar, y los valores de cada vela se escriben en ellas como
// texto: rehacerlas con cada movimiento de la cruz les quitaría el ratón y el foco. Los iconos son
// botones sin texto, con su nombre en aria-label y su dibujo en style.css: no entran en el texto de
// la leyenda. Ni las filas ni sus controles sacan la ayuda del panel (taparía el gráfico, Cayi,
// nov-2026): la de cada indicador va en sus ajustes, tras su ?, y la de los controles, en la de la
// pestaña Chart.

import { checkbox, choiceButtons, colorSwatches, numberInput } from './fields'
import { formatNumber } from './format'
import { helpBody } from './help'
import { across, wordsOf } from './legendfit'
import { createLegendList, type ListedRow } from './legendlist'
import { closePopover, togglePopover } from './popover'
import { snapshot } from './prefs'
import { PRICE, type Shown } from './shown'
import { legendEntries, offeredRunLines, STUDY_IDS, type Study, type StudyId } from './studies'
import { notifyStudies, resetStudy, STUDY_CONTROLS, setHidden, setShown } from './studyoptions'
import { COLORS } from './theme'

/** Un botón de icono sin texto: su dibujo, en style.css; `title`, el nombre corto que da el
 *  navegador al dejar el ratón encima. Su nombre para quien no lo ve, en aria-label, lo pone quien
 *  lo crea. Sin la ayuda del panel (data-help): taparía el gráfico, y lo que explicaría va en la de
 *  la pestaña Chart. */
function iconButton(kind: string, title: string, onClick: () => void): HTMLButtonElement {
  const b = document.createElement('button')
  b.type = 'button'
  b.className = `icon ${kind}`
  b.title = title
  b.addEventListener('click', onClick)
  return b
}

/** Una fila: su elemento, lo que escribe y sus controles. */
interface Row {
  element: HTMLElement
  /** Los nombres y los valores de sus indicadores, delante de los controles. */
  items: HTMLElement
  /** Su 👁, que cambia de dibujo y de nombre al ocultar el indicador. */
  eye: HTMLButtonElement
  /** Dónde va el valor de cada indicador de la fila (ninguno si está oculto). */
  values: { element: HTMLElement; study: Study }[]
  /** Cuántos caracteres ocupa su texto con los valores de la vela `i` (sin ella, sin valores). */
  chars(i: number | undefined): number
  /** Las palabras de su texto con los valores más anchos de sus velas (legendfit.ts). */
  words: number[]
  /** Los caracteres que ocuparía en una línea con esos valores, también oculta: así, el 👁 no se mueve
   *  de debajo del ratón al ocultarla. */
  widest: number
}

/** Las filas de los indicadores de una leyenda, y lo que le pide su gráfico de precio. */
export interface StudyLegend {
  /** Las filas, con el pie de la leyenda tras ellas. */
  readonly element: HTMLElement
  /** Rehace las filas con los indicadores de `shown` (al pintar o al cambiar los indicadores). */
  setStudies(shown: Shown | null): void
  /** Escribe en las filas los valores de la vela `i` de lo último puesto (sin ella, ninguno). */
  showValues(i: number | undefined): void
  /** Abre o cierra la lista de los indicadores (Alt+I), colgada de `anchor`: el botón "ƒx
   *  Indicators" de la fila de la sección, que es el único (MC-3 = a). */
  toggleAddList(anchor: HTMLElement): void
  /** Abre o cierra la lista de los de encima de las velas (LegendList.toggle, legendlist.ts). */
  toggleList(anchor: HTMLElement, otherwise: HTMLElement): void
  /** La cierra, si está abierta. */
  closeList(): void
  /** Pone la fila del volumen y la del %B arriba de sus paneles, debajo del precio, a los píxeles
   *  de `tops` desde arriba de la leyenda (sin el suyo, con las demás). */
  placeInPanes(tops: PaneTops): void
  /** La fila que señala el ratón (null, ninguna): mientras, sus controles no se acercan a la
   *  izquierda al cambiar los valores. */
  setLit(line: HTMLElement | null): void
  /** Las palabras de cada fila de encima de las velas, con sus valores más anchos. */
  words(): number[][]
  /** Pone en una sola línea, con …, las filas de las franjas que diga `oneLine` (por sus palabras):
   *  partidas, se saldrían de la suya. */
  fitStrips(oneLine: (id: PaneStudy, words: number[]) => boolean): void
}

/** Los indicadores con su propio panel bajo el precio, en su orden. */
type PaneStudy = 'volume' | 'percentB'
/** Dónde empieza el panel de cada indicador que tiene el suyo, en píxeles desde arriba de la
 *  leyenda; null, sin él. */
export type PaneTops = Record<PaneStudy, number | null>

/** "63,427.48": un valor en la leyenda; — sin él (en el calentamiento). */
const valueText = (v: number | null | undefined) =>
  v === null || v === undefined ? '—' : formatNumber(v, PRICE)

/** Lo que escribe la leyenda de `study` en la vela `i`; sin ella, un — por valor. */
const textAt = (study: Study, i: number | undefined) =>
  study.shown
    ? study.shown.at(i)
    : study.lines.map((l) => valueText(i === undefined ? null : l.values[i])).join(' ')

/** Escribe `text` en `cell`. Una fila que no cabe se parte por los espacios; "10–20" lleva el suyo en un
 *  trozo que no se parte, porque el navegador lo haría tras el guion. */
function writeValue(cell: HTMLElement, text: string) {
  if (!text.includes('–')) {
    cell.textContent = text
    return
  }
  cell.replaceChildren(
    ...text.split(/(\S*–\S*)/).map((part, i) => {
      if (i % 2 === 0) return part
      const whole = document.createElement('span')
      whole.className = 'whole'
      whole.textContent = part
      return whole
    }),
  )
}

/** El valor más ancho de `values`, como lo escribe la leyenda. */
function widestOf(values: (number | null)[]): string {
  let largest = 0
  let negative = false
  for (const v of values) {
    if (v === null) continue
    largest = Math.max(largest, Math.abs(v))
    negative ||= v < 0
  }
  return valueText(negative ? -largest : largest)
}

/** Crea las filas de una leyenda, con `footer` (el botón de recogerla) tras ellas. */
export function createStudyLegend(footer: HTMLElement): StudyLegend {
  const element = document.createElement('div')
  element.className = 'studies'
  const rows = new Map<StudyId, Row>()
  /** Lo que ofrece "ƒx Indicators": los indicadores y las líneas que tiene el run que se ve. */
  let offered: StudyId[] = offeredIds(null)
  const toggleAddList = (anchor: HTMLElement) =>
    togglePopover({ anchor, label: 'Indicators', content: [addList(offered)] })
  element.append(footer)

  /** Dónde va la fila de cada indicador con su panel, si en él (placeInPanes). */
  let tops: PaneTops = { volume: null, percentB: null }
  const paneTop = (id: StudyId) => (id === 'volume' || id === 'percentB' ? tops[id] : null)
  /** La lista de los de encima de las velas, para cuando sus filas no caben. */
  const list = createLegendList(listRow)
  let entries: { id: StudyId; hidden: boolean }[] = []
  const placeRows = () => {
    list.set(entries.filter(({ id }) => paneTop(id) === null))
    for (const [id, { element: row }] of rows) {
      const top = paneTop(id)
      row.classList.toggle('in-pane', top !== null)
      row.style.top = top === null ? '' : `${top}px`
    }
    // La columna de los controles: tras la más ancha de encima de las velas, con los valores más anchos
    // de sus velas, para que no se mueva con la cruz.
    const above = [...rows].filter(([id]) => paneTop(id) === null)
    const widest = Math.max(0, ...above.map(([, r]) => r.widest))
    element.style.setProperty('--rows-ch', `${widest}ch`)
  }

  let last: number | undefined
  /** La última vela, la que dice la leyenda sin cruz. */
  let latest: number | undefined
  /** La fila que señala el ratón, y lo más ancho que ha sido su texto mientras. En las franjas los
   *  controles van justo tras él: el ancho se guarda para que no se vengan a la izquierda con cada vela
   *  al ir hacia ellos, contando ya el de la última, que es la que dice la leyenda sobre ellos (ahí no
   *  hay cruz). Las de encima de las velas los llevan en su columna. */
  let lit: Row | null = null
  let held = 0
  const hold = () => {
    if (!lit) return
    held = Math.max(held, lit.chars(last), lit.chars(latest))
    lit.element.style.setProperty('--held', `${held}ch`)
  }
  const showValues = (i: number | undefined) => {
    last = i
    for (const row of rows.values())
      for (const { element: el, study } of row.values) writeValue(el, textAt(study, i))
    hold()
  }

  return {
    element,
    setStudies: (shown) => {
      offered = offeredIds(shown)
      latest = shown?.candles.length ? shown.candles.length - 1 : undefined
      const next = shown ? legendEntries(shown.studies, shown.studyConfig) : []
      entries = next
      const ids = next.map((e) => e.id)
      for (const [id, row] of rows)
        if (!ids.includes(id)) {
          row.element.remove()
          rows.delete(id)
        }
      for (const { id, hidden, studies } of next) {
        const row = rows.get(id) ?? makeRow(id)
        rows.set(id, row)
        fillRow(row, id, hidden, studies)
      }
      // Solo si cambia el orden: mover una fila que tiene el foco se lo quitaría.
      const wanted = [...ids.map((id) => rows.get(id)!.element), footer]
      if (wanted.some((el, k) => element.children[k] !== el)) element.replaceChildren(...wanted)
      showValues(last)
      placeRows()
    },
    showValues,
    toggleAddList,
    toggleList: list.toggle,
    closeList: list.close,
    setLit: (line) => {
      lit?.element.style.removeProperty('--held')
      lit = [...rows.values()].find((r) => r.element === line) ?? null
      held = 0
      hold()
    },
    placeInPanes: (next) => {
      tops = next
      placeRows()
    },
    words: () => [...rows].filter(([id]) => paneTop(id) === null).map(([, r]) => r.words),
    fitStrips: (oneLine) => {
      for (const id of ['volume', 'percentB'] as const) {
        const row = rows.get(id)
        row?.element.classList.toggle('one-line', paneTop(id) !== null && oneLine(id, row.words))
      }
    },
  }
}

/** La fila de `id`, aún sin nada escrito (fillRow), con sus controles: 👁, ⚙ y ✕. */
function makeRow(id: StudyId): Row {
  const { name } = STUDY_CONTROLS[id]
  const row = document.createElement('div')
  row.className = 'study-row legend-row'
  row.dataset.study = id
  // Lo único que dice la fila de una franja con la leyenda recogida (style.css).
  row.dataset.name = name
  const items = document.createElement('span')
  items.className = 'study-items'
  const { controls, eye } = studyControls(
    id,
    (gear) => openSettings(id, gear),
    () => {
      closePopover()
      setShown(id, false)
    },
  )
  row.append(items, controls)
  return { element: row, items, eye, values: [], chars: () => 0, words: [], widest: 0 }
}

/** Los controles de `id`, en su fila o en la lista: 👁, ⚙ (`onSettings`, con su botón) y, si se quita,
 *  ✕ (`onRemove`). */
function studyControls(
  id: StudyId,
  onSettings: (gear: HTMLButtonElement) => void,
  onRemove: () => void,
): { controls: HTMLElement; eye: HTMLButtonElement } {
  const { name, removable } = STUDY_CONTROLS[id]
  const controls = document.createElement('span')
  controls.className = 'study-controls'
  const eye = iconButton('eye', 'Hide', () => setHidden(id, !STUDY_CONTROLS[id].hidden.get()))
  const gear = iconButton('gear', 'Settings', () => onSettings(gear))
  gear.setAttribute('aria-label', `${name} settings`)
  controls.append(eye, gear)
  if (removable) {
    const remove = iconButton('remove', 'Remove', onRemove)
    remove.setAttribute('aria-label', `Remove ${name}`)
    controls.append(remove)
  }
  return { controls, eye }
}

/** El dibujo y el nombre del 👁 de `id`, según esté oculto o no. */
function showEye(eye: HTMLButtonElement, id: StudyId, hidden: boolean) {
  eye.classList.toggle('off', hidden)
  eye.setAttribute('aria-label', `${hidden ? 'Show' : 'Hide'} ${STUDY_CONTROLS[id].name}`)
  eye.title = hidden ? 'Show' : 'Hide'
}

/** Abre los ajustes de `id`, centrados; al cerrarlos, el foco va a `anchor` o, si ya no se ve, a
 *  `otherwise`. */
const openSettings = (id: StudyId, anchor: HTMLElement, otherwise?: HTMLElement) =>
  togglePopover({
    anchor,
    otherwise,
    label: `${STUDY_CONTROLS[id].name} settings`,
    centered: true,
    className: 'settings',
    ...settings(id),
  })

/** La fila de `id` en la lista colgada de `anchor`: su nombre y sus controles. Solo hay una ventanita a
 *  la vez: sus ajustes la cierran, y al acabar el foco vuelve a `anchor`. */
function listRow(id: StudyId, anchor: HTMLElement, otherwise: HTMLElement): ListedRow {
  const element = document.createElement('div')
  element.className = 'legend-list-row'
  element.dataset.study = id
  const { controls, eye } = studyControls(
    id,
    () => {
      closePopover()
      openSettings(id, anchor, otherwise)
    },
    () => setShown(id, false),
  )
  controls.className = 'legend-list-controls'
  element.append(STUDY_CONTROLS[id].name, controls)
  return {
    element,
    show: (hidden) => {
      element.classList.toggle('hidden', hidden)
      showEye(eye, id, hidden)
    },
  }
}

/** Un nombre en la leyenda, en gris (style.css). */
function studyName(text: string): HTMLElement {
  const label = document.createElement('span')
  label.className = 'study-name'
  label.textContent = text
  return label
}

/** Dónde va el valor de un indicador: en su color, que dice qué línea es; uno gris, como los
 *  nombres, en el del texto, para que se distinga de ellos. */
function valueCell(study: Study): HTMLElement {
  const cell = document.createElement('b')
  // Por `style.color` y no con un atributo `style=`: la CSP del panel (api.py) no aplica los
  // estilos escritos en el HTML.
  if (study.color !== COLORS.muted) cell.style.color = study.color
  return cell
}

/** Lo que escribe la fila de `id`: cada indicador con su nombre y su valor (el volumen, el de sus
 *  barras y los de sus medias); oculto, sin valor. */
function fillRow(row: Row, id: StudyId, hidden: boolean, studies: Study[]) {
  row.element.classList.toggle('hidden', hidden)
  showEye(row.eye, id, hidden)
  row.values = []
  const parts: (Node | string)[] = [' ']
  for (const [k, study] of studies.entries()) {
    if (k > 0) parts.push(' · ')
    parts.push(studyName(study.label))
    if (hidden) continue
    const cell = valueCell(study)
    row.values.push({ element: cell, study })
    parts.push(' ', cell)
  }
  row.items.replaceChildren(...parts)
  // En monoespaciada, un carácter es un ch; sus valores aún están vacíos. El espacio del principio no
  // se ve: el navegador lo quita al empezar la línea.
  const names = row.items.textContent.trimStart().length
  const shown = row.values.map((v) => v.study)
  // En su orden: dónde se parte la fila depende de él.
  const wide = (s: Study) => s.shown?.widest ?? s.lines.map((l) => widestOf(l.values)).join(' ')
  const full = wordsOf(studies.map((s) => `${s.label} ${wide(s)}`).join(' · '))
  row.widest = across(full)
  row.words = hidden ? wordsOf(studies.map((s) => s.label).join(' · ')) : full
  row.chars = (i) => shown.reduce((sum, study) => sum + textAt(study, i).length, names)
}

/** Un botón de texto de la ventana (Defaults, Cancel, OK). */
function popupButton(text: string, onClick: () => void): HTMLButtonElement {
  const b = document.createElement('button')
  b.type = 'button'
  b.className = 'popup-button'
  b.textContent = text
  b.addEventListener('click', onClick)
  return b
}

/** La cabecera de los ajustes de `id`, su nombre con un ?, y su explicación, que el ? despliega y
 *  pliega (plegada al abrirlos: se consulta si hace falta). */
function settingsHeader(id: StudyId): [HTMLElement, HTMLElement] {
  const { name, help } = STUDY_CONTROLS[id]
  const about = document.createElement('div')
  about.className = 'popup-help help-body'
  about.id = `study-help-${id}`
  about.replaceChildren(helpBody(help))
  about.hidden = true
  const aboutButton = document.createElement('button')
  aboutButton.type = 'button'
  aboutButton.className = 'popup-about'
  aboutButton.textContent = '?'
  aboutButton.title = 'Help'
  aboutButton.setAttribute('aria-label', `About ${name}`)
  aboutButton.setAttribute('aria-controls', about.id)
  aboutButton.setAttribute('aria-expanded', 'false')
  aboutButton.addEventListener('click', () => {
    about.hidden = !about.hidden
    aboutButton.setAttribute('aria-expanded', String(!about.hidden))
  })
  const heading = document.createElement('span')
  heading.textContent = name
  const title = document.createElement('div')
  title.className = 'popup-title'
  title.append(heading, aboutButton)
  return [title, about]
}

/** Lo que va en la ventana de ajustes de `id`: su cabecera, sus opciones, sus casillas, sus
 *  números, sus colores, Defaults (los de fábrica), Cancel y OK. Con los campos de fields.ts, cada
 *  cambio se ve al momento, pero solo se queda con OK; Cancel, Esc o un clic fuera devuelven lo
 *  que había al abrirla. Sin campos, solo su cabecera y OK: no habría nada que deshacer ni que devolver a
 *  fábrica. */
function settings(id: StudyId): { content: HTMLElement[]; onClose(): void } {
  const { choices, toggles, fields, colors } = STUDY_CONTROLS[id]
  const refreshers: (() => void)[] = []
  const options = choices.map((choice) => choiceButtons(choice, refreshers))
  const boxes = toggles.map((toggle) => checkbox(toggle, refreshers))
  const numbers = fields.map((field) => {
    const label = document.createElement('label')
    label.className = 'popup-field'
    const text = document.createElement('span')
    text.textContent = field.label
    label.append(text, numberInput(field, refreshers))
    return label
  })
  const swatches = colors.map((color) => colorSwatches(color, refreshers))
  // Al abrirla, para Cancel.
  const restore = [...choices, ...toggles, ...fields, ...colors].map((f) =>
    snapshot<unknown>(f.value),
  )
  let confirmed = false
  const actions = document.createElement('div')
  actions.className = 'popup-actions'
  const ok = popupButton('OK', () => {
    confirmed = true
    closePopover(true)
  })
  if (restore.length)
    actions.append(
      popupButton('Defaults', () => {
        resetStudy(id)
        for (const refresh of refreshers) refresh()
      }),
      popupButton('Cancel', () => closePopover(true)),
    )
  actions.append(ok)
  return {
    content: [...settingsHeader(id), ...options, ...boxes, ...numbers, ...swatches, actions],
    onClose: () => {
      if (confirmed) return
      // Todos, sin parar en el primero que cambie; y solo si alguno cambió, que los gráficos
      // recalculen.
      const changed = restore.map((undo) => undo())
      if (changed.includes(true)) notifyStudies()
    },
  }
}

/** Lo que ofrece "ƒx Indicators" con `shown`: los indicadores que se quitan, y las líneas del run
 *  que tiene (sin run, ninguna): un run sin `liq_price` no ofrece "Liq. price". Las marcas no: no
 *  se quitan. */
function offeredIds(shown: Shown | null): StudyId[] {
  const lines = shown ? offeredRunLines(shown.runLines) : []
  return STUDY_IDS.filter((id) =>
    id === 'avgPx' || id === 'liqPrice' ? lines.includes(id) : STUDY_CONTROLS[id].removable,
  )
}

/** La lista de "ƒx Indicators", con los de `ids`: cada uno, puesto (marcado) o quitado; un clic lo
 *  cambia. */
function addList(ids: StudyId[]): HTMLElement {
  const list = document.createElement('div')
  list.className = 'popup-list'
  for (const id of ids) {
    const { name, shown } = STUDY_CONTROLS[id]
    const item = document.createElement('button')
    item.type = 'button'
    item.className = 'popup-item'
    item.textContent = name
    const show = () => item.setAttribute('aria-pressed', String(shown.get()))
    show()
    item.addEventListener('click', () => {
      setShown(id, !shown.get())
      show()
    })
    list.append(item)
  }
  return list
}
