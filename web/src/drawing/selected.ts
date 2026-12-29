// La barrita del dibujo seleccionado (barra-diseno.md §1), como la de TradingView: su color, su
// grosor, `run: none ▾` para atarlo a un run (Dib3), bloquearlo y borrarlo. Sale arriba de la
// sección mientras hay uno solo seleccionado y no se está dibujando otra cosa; un doble clic en él o
// Intro abren sus ajustes (el texto, con el editor de la tanda A; si no, el estilo de la línea). Cada
// cambio es un paso del deshacer.

import { el } from '../dom'
import type { Opened } from './controller'
import type { Drawing } from './model'
import { type BoxParams, boxParams, isBox } from './position'

/** Los colores de la barrita: el de fábrica (#5b9dff, COLORS.drawing) y los de la paleta de
 *  TradingView que se leen sobre el fondo del gráfico. El verde es el de TradingView, #26a69a, y no
 *  el de las velas (COLORS.up, #28a69a desde el 2026-12-29): un dibujo guarda su color en
 *  hexadecimal, y así los de antes conservan su muestra marcada. */
export const SWATCHES = ['#5b9dff', '#26a69a', '#ef5350', '#ffb020', '#ab47bc', '#d1d4dc'] as const
export const WIDTHS = [1, 2, 3, 4] as const
export const LINE_STYLES = ['solid', 'dashed', 'dotted'] as const

/** Lo que la barrita necesita. */
export interface SelectedHost {
  /** El seleccionado, o null si no hay uno solo o si se está dibujando. */
  selected(): Drawing | null
  /** Los runs que se pueden atar (los de este checkout). */
  runs(): readonly string[]
  /** El seleccionado de ahora y desde cuándo, al abrir un campo o una lista (controller.ts, opened). */
  opened(): Opened | null
  /** Cambia el seleccionado; con `since`, el que era al abrir lo que lo cambia. */
  edit(change: (d: Drawing) => Drawing, since?: Opened | null): void
  /** Lo borra. */
  remove(): void
  /** Abre el editor de su texto. */
  editText(): void
  /** La ficha de una caja largo/corto seleccionada (sus números, del servidor), o null. */
  card(): string[] | null
}

/** La barrita ya puesta. */
export interface SelectedBar {
  /** La pone al día con el seleccionado de ahora (o la oculta). */
  refresh(): void
  /** Abre sus ajustes (doble clic o Intro): el texto o el estilo de la línea. */
  settings(): void
}

/** Pone la barrita en `host` (la sección), oculta hasta que haya uno seleccionado. */
export function createSelectedBar(host: HTMLElement, o: SelectedHost): SelectedBar {
  const bar = el('div', 'drawing-selected')
  bar.setAttribute('role', 'toolbar')
  bar.setAttribute('aria-label', 'Selected drawing')
  bar.dataset.help = 'drawbar:selected'
  bar.hidden = true
  /** El dibujo y el momento en que se abrió el campo o la lista que tiene el foco: puede pasar un rato
   *  hasta que se elija, y otra pestaña cambiarlo entretanto. Los botones son de un momento. */
  let since: Opened | null = null
  const begin = () => {
    since = o.opened()
  }
  const editOpened = (change: (d: Drawing) => Drawing) => {
    o.edit(change, since)
    begin()
  }
  /** El número que se está escribiendo: refresh no lo cambia hasta que se acaba. */
  let typing: HTMLInputElement | null = null
  const colors = el('div', 'drawing-swatches')
  for (const color of SWATCHES) {
    const b = el('button', 'drawing-swatch')
    b.dataset.color = color
    b.title = color
    b.setAttribute('aria-label', `Color ${color}`)
    // El color de la muestra: el único estilo, y por CSSOM (la CSP no deja `style=`).
    b.style.backgroundColor = color
    b.addEventListener('click', () => o.edit((d) => ({ ...d, style: { ...d.style, color } })))
    colors.append(b)
  }
  const width = el('select', 'drawing-width')
  width.setAttribute('aria-label', 'Line width')
  for (const w of WIDTHS) width.append(new Option(`${w} px`, String(w)))
  width.addEventListener('change', () =>
    editOpened((d) => ({ ...d, style: { ...d.style, width: Number(width.value) } })),
  )
  const style = el('select', 'drawing-line-style')
  style.setAttribute('aria-label', 'Line style')
  for (const s of LINE_STYLES) style.append(new Option(s, s))
  style.addEventListener('change', () =>
    editOpened((d) => ({ ...d, style: { ...d.style, lineStyle: style.value } })),
  )
  const run = el('select', 'drawing-run')
  run.setAttribute('aria-label', 'Tied to a run')
  run.addEventListener('change', () =>
    editOpened((d) => {
      const { run: _, ...rest } = d
      return run.value ? { ...rest, run: run.value } : rest
    }),
  )
  const lock = el('button', 'drawing-lock')
  lock.addEventListener('click', () => o.edit((d) => ({ ...d, locked: !d.locked })))
  const remove = el('button', 'drawing-delete', 'Delete')
  remove.addEventListener('click', () => o.remove())
  const text = el('button', 'drawing-text', 'Text…')
  text.addEventListener('click', () => o.editText())
  // Elegido con el ratón, el foco no se queda en la lista: las flechas la cambiarían en vez de mover
  // el dibujo (como runSelect en main.ts). Con el teclado, sí: se sigue eligiendo.
  const leaveOnPick = (select: HTMLSelectElement) => {
    let byMouse = false
    select.addEventListener('focus', begin)
    select.addEventListener('pointerdown', () => {
      byMouse = true
      begin()
    })
    select.addEventListener('keydown', () => (byMouse = false))
    select.addEventListener('change', () => byMouse && select.blur())
  }
  // El ⚙ de una caja largo/corto (su doble clic): cuenta, riesgo, apalancamiento y entrada.
  const boxFields = el('div', 'drawing-box-fields')
  const field = (label: string, name: keyof BoxParams, step: string) => {
    const input = el('input', 'drawing-box-input')
    input.type = 'number'
    input.step = step
    input.min = step
    input.dataset.field = name
    input.dataset.ownKeys = ''
    input.setAttribute('aria-label', label)
    input.addEventListener('focus', begin)
    input.addEventListener('input', () => (typing = input))
    input.addEventListener('blur', () => (typing = null))
    input.addEventListener('change', () => {
      const value = Number(input.value)
      typing = null
      editOpened((d) => ({ ...d, position: { ...boxParams(d), [name]: value } }))
    })
    const wrap = el('label', 'drawing-box-field', label)
    wrap.append(input)
    boxFields.append(wrap)
    return input
  }
  const account = field('Account', 'account', '1')
  const risk = field('Risk %', 'risk', '0.1')
  const leverage = field('Leverage', 'leverage', '1')
  const entry = el('select', 'drawing-box-entry')
  entry.setAttribute('aria-label', 'Entry')
  entry.append(new Option('market entry', 'market'), new Option('limit entry', 'limit'))
  entry.addEventListener('change', () =>
    editOpened((d) => ({ ...d, position: { ...boxParams(d), entryType: entry.value } })),
  )
  boxFields.append(entry)
  for (const select of [width, style, run, entry]) leaveOnPick(select)
  const card = el('div', 'drawing-card')
  card.dataset.help = 'drawbar:position'
  bar.append(colors, width, style, run, lock, text, remove, boxFields, card)
  host.append(bar)
  let expanded = false

  function refresh() {
    const d = o.selected()
    bar.hidden = d === null
    // Ahora es otro (Ctrl+D deja la copia): lo que tiene el foco es de este. Un número a medio escribir,
    // no: es del que se estaba cambiando.
    if (d && since && since.id !== d.id && !typing) begin()
    if (!d) {
      expanded = false
      return
    }
    for (const b of colors.querySelectorAll<HTMLElement>('.drawing-swatch'))
      b.classList.toggle('on', String(d.style.color).toLowerCase() === b.dataset.color)
    width.value = String(d.style.width ?? 1)
    style.value = String(d.style.lineStyle ?? 'solid')
    const runs = o.runs()
    run.replaceChildren(new Option('run: none', ''))
    for (const r of new Set([...(d.run ? [d.run] : []), ...runs]))
      run.append(new Option(`run: ${r}`, r))
    run.value = d.run ?? ''
    lock.textContent = d.locked ? 'Unlock' : 'Lock'
    lock.setAttribute('aria-pressed', String(!!d.locked))
    remove.disabled = !!d.locked
    text.hidden = !['text', 'pin', 'price-label'].includes(d.tool) && d.text === undefined
    const box = isBox(d)
    boxFields.hidden = !box || !expanded
    style.hidden = !expanded || box
    if (box) {
      const p = boxParams(d)
      for (const [input, value] of [
        [account, p.account],
        [risk, p.risk],
        [leverage, p.leverage],
      ] as const)
        if (input !== typing) input.value = String(value)
      entry.value = p.entryType
    }
    const lines = box ? o.card() : null
    card.hidden = !lines
    card.replaceChildren(
      ...(lines ?? []).map((line, i) => {
        const row = el('div', i === 0 ? 'drawing-card-head' : 'drawing-card-line', line)
        if (line.startsWith('⚠')) row.classList.add('warn')
        return row
      }),
    )
  }

  return {
    refresh,
    settings() {
      const d = o.selected()
      if (!d) return
      if (['text', 'pin'].includes(d.tool)) return o.editText()
      expanded = true
      refresh()
    },
  }
}
