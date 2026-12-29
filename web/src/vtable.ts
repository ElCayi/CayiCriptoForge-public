// Una tabla virtual propia, sin librería: todas las filas, sin paginar,
// pero en el documento solo las que se ven (y unas pocas más por arriba y por abajo). Las filas
// tienen altura fija, así que la que cae en cada píxel se calcula sin medir nada; el orden y los
// filtros son una lista de índices de las filas, que se ordena y se filtra sin tocar los datos.
// La comparten las tres vistas del panel de trades (trades.ts). El precio: Ctrl+F del navegador
// solo encuentra las filas dibujadas; los filtros lo sustituyen en parte.

/** Lo que mide cada fila, en píxeles CSS. */
export const ROW_HEIGHT = 22
/** Las filas de más que se dibujan por encima y por debajo de las que se ven, para que al
 *  desplazar rápido no asome un hueco antes de dibujarlas. */
export const OVERSCAN = 8

/** Una columna: su cabecera, con su ayuda, y cómo se escribe y se ordena cada fila. `i` es el
 *  índice de la fila en los datos, no su puesto en la tabla. */
export interface Column {
  key: string
  label: string
  /** La clave de su ayuda (`data-help`). */
  help: string
  /** El texto de su celda. */
  text(i: number): string
  /** Una clase más para su celda (el color de una cifra con signo). */
  tone?(i: number): string
  /** Por lo que se ordena; sin él, su cabecera no ordena. null va como lo más alto: un lote
   *  abierto, sin cierre, es lo más reciente. */
  sort?(i: number): number | string | null
  /** Su ancho, en caracteres de la letra de la tabla. */
  width: number
  /** Las cifras, a la derecha. */
  numeric?: boolean
}

/** Las filas que se dibujan con el desplazamiento `scrollTop` en una ventana de `viewport` píxeles
 *  de alto, de `count` filas de `rowHeight`: de `from` (incluida) a `to` (excluida). */
export function visibleWindow(
  scrollTop: number,
  viewport: number,
  count: number,
  rowHeight = ROW_HEIGHT,
  overscan = OVERSCAN,
): { from: number; to: number } {
  const first = Math.floor(Math.max(scrollTop, 0) / rowHeight)
  const last = Math.ceil((Math.max(scrollTop, 0) + Math.max(viewport, 0)) / rowHeight)
  const from = Math.min(Math.max(first - overscan, 0), count)
  return { from, to: Math.max(from, Math.min(last + overscan, count)) }
}

/** `indices` ordenados por `value`: de mayor a menor con `dir` -1 y de menor a mayor con 1. null va
 *  como lo más alto; a igualdad, por el índice, de menor a mayor (el orden de los datos). No toca
 *  `indices`. */
export function sortedOrder(
  indices: readonly number[],
  value: (i: number) => number | string | null,
  dir: 1 | -1,
): number[] {
  const keyed = indices.map((i) => ({ i, v: value(i) }))
  keyed.sort((a, b) => {
    const c = compare(a.v, b.v)
    return c === 0 ? a.i - b.i : c * dir
  })
  return keyed.map((k) => k.i)
}

function compare(a: number | string | null, b: number | string | null): number {
  if (a === b) return 0
  if (a === null) return 1
  if (b === null) return -1
  return a < b ? -1 : a > b ? 1 : 0
}

/** Los índices de 0 a `count` - 1 que pasan `keep`, en orden. */
export function filteredIndices(count: number, keep: (i: number) => boolean): number[] {
  const out: number[] = []
  for (let i = 0; i < count; i++) if (keep(i)) out.push(i)
  return out
}

export interface VirtualTable {
  /** La tabla: la cabecera fija arriba y las filas que se desplazan debajo. */
  readonly element: HTMLElement
  /** Pone sus columnas y las filas a enseñar, en su orden (`order`, índices de los datos); la
   *  cabecera de `sortKey` lleva la flecha de `dir`. Vuelve arriba si cambian las filas. */
  set(columns: Column[], order: number[], sortKey: string, dir: 1 | -1): void
  /** Marca la fila `i` (índice de los datos) como elegida; null, ninguna. */
  select(i: number | null): void
  /** Desplaza lo justo para que se vea la fila `i`, si está entre las que enseña. */
  reveal(i: number): void
  /** Cuántas filas hay ahora en el documento (para la prueba sin cabeza). */
  rendered(): number
}

export interface VirtualTableOptions {
  /** La persona pulsa una fila, o la elige con ↑ ↓ con el foco en la tabla. */
  onPick(i: number): void
  /** La persona pulsa la cabecera de una columna que ordena. */
  onSort(key: string): void
}

/** Crea una tabla vacía; `set` le pone filas. */
export function createVirtualTable(o: VirtualTableOptions): VirtualTable {
  const element = document.createElement('div')
  element.className = 'vtable'
  // Con el foco, ↑ ↓ eligen la fila de arriba o de abajo.
  element.tabIndex = 0
  const head = document.createElement('div')
  head.className = 'vt-head'
  const body = document.createElement('div')
  body.className = 'vt-body'
  element.append(head, body)
  let columns: Column[] = []
  let order: number[] = []
  let selected: number | null = null
  /** El puesto de cada fila en `order`, por su índice, para `reveal` y ↑ ↓. */
  let place = new Map<number, number>()
  let drawn = { from: 0, to: 0 }

  const draw = () => {
    const span = visibleWindow(
      element.scrollTop,
      element.clientHeight - head.offsetHeight,
      order.length,
    )
    drawn = span
    const rows: HTMLElement[] = []
    for (let k = span.from; k < span.to; k++) {
      const i = order[k]
      const row = document.createElement('div')
      row.className = `vt-row${i === selected ? ' sel' : ''}`
      row.dataset.row = String(i)
      row.style.top = `${k * ROW_HEIGHT}px`
      for (const c of columns) {
        const cell = document.createElement('span')
        cell.className = `vt-cell${c.numeric ? ' num' : ''}${c.tone ? ` ${c.tone(i)}` : ''}`
        cell.textContent = c.text(i)
        row.append(cell)
      }
      rows.push(row)
    }
    body.replaceChildren(...rows)
  }
  let pending = 0
  const schedule = () => {
    if (pending) return
    pending = requestAnimationFrame(() => {
      pending = 0
      draw()
    })
  }
  element.addEventListener('scroll', schedule, { passive: true })
  new ResizeObserver(schedule).observe(element)
  element.addEventListener('click', (e) => {
    const target = e.target instanceof Element ? e.target : null
    const sorter = target?.closest<HTMLElement>('.vt-th[data-sort]')
    if (sorter) return o.onSort(sorter.dataset.sort!)
    const row = target?.closest<HTMLElement>('.vt-row')
    if (row) o.onPick(Number(row.dataset.row))
  })
  element.addEventListener('keydown', (e) => {
    if (e.altKey || e.ctrlKey || e.metaKey || !order.length) return
    const step = e.key === 'ArrowDown' ? 1 : e.key === 'ArrowUp' ? -1 : 0
    if (!step) return
    e.preventDefault()
    const at = selected === null ? undefined : place.get(selected)
    const k = at === undefined ? (step > 0 ? 0 : order.length - 1) : at + step
    if (k >= 0 && k < order.length) o.onPick(order[k])
  })

  return {
    element,
    set: (cols, rows, sortKey, dir) => {
      const changed = rows.length !== order.length || rows.some((i, k) => i !== order[k])
      columns = cols
      order = rows
      place = new Map(rows.map((i, k) => [i, k]))
      const template = cols.map((c) => `${c.width}ch`).join(' ')
      element.style.setProperty('--vt-columns', template)
      head.replaceChildren(
        ...cols.map((c) => {
          const th = document.createElement('span')
          th.className = `vt-th${c.numeric ? ' num' : ''}`
          th.dataset.help = c.help
          if (c.sort) th.dataset.sort = c.key
          th.textContent = c.key === sortKey ? `${c.label} ${dir < 0 ? '▼' : '▲'}` : c.label
          return th
        }),
      )
      body.style.height = `${rows.length * ROW_HEIGHT}px`
      if (changed) element.scrollTop = 0
      draw()
    },
    select: (i) => {
      selected = i
      for (const row of body.children as HTMLCollectionOf<HTMLElement>)
        row.classList.toggle('sel', Number(row.dataset.row) === i)
    },
    reveal: (i) => {
      const k = place.get(i)
      if (k === undefined) return
      const viewport = element.clientHeight - head.offsetHeight
      const top = k * ROW_HEIGHT
      if (top < element.scrollTop) element.scrollTop = top
      else if (top + ROW_HEIGHT > element.scrollTop + viewport)
        element.scrollTop = top + ROW_HEIGHT - viewport
      if (k < drawn.from || k >= drawn.to) draw()
    },
    rendered: () => body.children.length,
  }
}
