// Los dibujos sobre un gráfico de precio, con `lightweight-charts-drawing` (docs/panel.md): el único
// sitio del panel que la importa. El resto habla con DrawingSurface (charts/index.ts), así que si
// un día cambia la librería, cambia este archivo.
//
// La librería pinta, coloca, selecciona y arrastra; lo demás es nuestro (su README: "the host keeps
// undo stack, storage, toolbar…"). Va con `keyboard: false`: Esc y Supr pasan por keys.ts. Lo que
// se le da sale del modelo (drawing/model.ts) y lo que cambia la persona se cuenta como cambios por
// dibujo al acabar cada gesto (un arrastre entero es uno: `gestureEnd`), para el guardado y el
// deshacer. Lo que pone el código (setDrawings, upsert, remove) no se cuenta: ya viene del almacén.
//
// Fíjate: mientras dura un gesto, la librería apaga el desplazamiento del gráfico
// (`handleScroll`/`handleScale`) y al soltar devuelve lo que guardó; nada del panel cambia esas
// opciones a mitad de un gesto.

import {
  type IChartApi,
  type ISeriesApi,
  PriceScaleMode,
  type SeriesType,
} from 'lightweight-charts'
import {
  type DrawingKind,
  type DrawingLabel,
  DrawingManager,
  factoryStyleFor,
  type Drawing as LibDrawing,
  makeCoords,
  type OHLC,
  sceneOf,
  setDefaultStyleOverride,
} from 'lightweight-charts-drawing'
import { fibPrice, shownFibLabels } from '../../drawing/fiblabels'
import {
  type Drawing,
  fromLibrary,
  type LibraryDrawing,
  type Point,
  toLibrary,
  unloadable,
} from '../../drawing/model'
import { plural } from '../../format'
import { COLORS } from '../../theme'
import type { BoxOverlay, Candle, DrawingEdit, DrawingSurface, DrawnVertical } from '..'
import { toTime } from './base'
import { positionOverlays } from './positions'
import { drawingShows, overlap, visibleBox } from './sight'

/** El color de fábrica de los dibujos (barra-diseno.md §5): el azul del panel, medido a 3000 K
 *  (contrast.test.mjs), en lugar del de TradingView (#2962ff) que trae la librería. */
const FACTORY = '#2962ff'
setDefaultStyleOverride((kind) => {
  const style = factoryStyleFor(kind as DrawingKind) as Record<string, unknown>
  for (const [k, v] of Object.entries(style))
    if (typeof v === 'string' && v.toLowerCase() === FACTORY) style[k] = COLORS.drawing
  return style as unknown as ReturnType<typeof factoryStyleFor>
})

/** Crea la superficie de dibujo de un gráfico, sobre su serie de velas. `verticals` recibe las
 *  líneas verticales para los paneles de debajo (en el de las velas las pinta la librería); `step`
 *  da el marco en segundos (las velas de una medida), `holder`, la vela que contiene un instante
 *  (donde se pinta lo de las cajas), o null, y `candles`, las velas de ahora. */
export function drawingSurface(
  chart: IChartApi,
  series: ISeriesApi<SeriesType>,
  element: HTMLElement,
  verticals: (lines: DrawnVertical[]) => void,
  step: () => number | null,
  holder: (time: number) => number | null,
  candles: () => readonly Candle[],
): DrawingSurface {
  /** Las etiquetas de las cajas, con los números del servidor (setBoxLabels). */
  let boxLabel: (id: string, label: string) => string | undefined = () => undefined
  let boxes: BoxOverlay[] = []
  // Las velas de una medida (la regla, el rango de fecha y precio): las del marco en su tiempo,
  // como el ⧉ (rulerText), también a través de un hueco de datos; la librería contaría solo las
  // cargadas.
  const formatLabel = (label: DrawingLabel) => {
    if (label.id.startsWith('position-')) return boxLabel(label.drawingId, label.id)
    if (label.id === 'fib-level') return fibLabel(label.drawingId, label.coeff, label.price)
    if (label.id !== 'bars-range') return undefined
    const d = manager.get(label.drawingId)
    const seconds = step()
    const [p0, p1] = d?.points ?? []
    if (!seconds || !p0 || !p1) return undefined
    const bars = Math.round(Math.abs(Number(p1.time) - Number(p0.time)) / seconds)
    return plural(bars, 'bar')
  }
  /** La etiqueta de un nivel de Fibonacci: la de la librería o, si se pisaría con otra del mismo
   *  dibujo más importante, ninguna (shownFibLabels). La librería la pide al pintar, así que las
   *  alturas son las de esa vista. */
  const fibLabel = (drawingId: string, coeff: number, price: number | null): string | undefined => {
    const d = manager.get(drawingId)
    if (!d) return previewLabel(coeff, price)
    const shape = {
      kind: d.kind,
      prices: d.points.map((p) => p.price),
      reverse: d.style.reverse === true,
      log:
        d.style.fibLevelsBasedOnLogScale === true &&
        series.priceScale().options().mode === PriceScaleMode.Logarithmic,
    }
    const all = d.style.levels ?? factoryStyleFor(d.kind).levels ?? []
    const levels = all
      .filter((l) => l.visible)
      .flatMap((l) => {
        const price = fibPrice(shape, l.coeff)
        const y = price === null ? null : series.priceToCoordinate(price)
        return y === null ? [] : [{ coeff: l.coeff, y }]
      })
    return !levels.length || shownFibLabels(levels).has(coeff) ? undefined : ''
  }
  /** El dibujo a medias no está en la librería: solo se saben los precios que manda, nivel a nivel,
   *  cada vez que lo pinta. Se decide con los de la vez anterior (`seen`), un movimiento del ratón
   *  antes; la primera, se enseñan todas. */
  let seen = new Map<number, number>()
  let coming = new Map<number, number>()
  const previewLabel = (coeff: number, price: number | null): string | undefined => {
    if (price === null) return undefined
    // Van de menor a mayor: uno que ya vino empieza otra vuelta.
    if (coming.has(coeff)) {
      seen = coming
      coming = new Map()
    }
    coming.set(coeff, price)
    const levels = [...seen].flatMap(([c, p]) => {
      const y = series.priceToCoordinate(p)
      return y === null ? [] : [{ coeff: c, y }]
    })
    const known = levels.some((l) => l.coeff === coeff)
    return !known || shownFibLabels(levels).has(coeff) ? undefined : ''
  }
  const manager: DrawingManager = new DrawingManager(chart, series, {
    keyboard: false,
    magnet: 'off',
    formatLabel,
  })
  /** Todos bloqueados (Lock all drawings, del espacio): la librería los ve con `locked`, el
   *  modelo no cambia. */
  let lockAll = false
  const selectionListeners: ((ids: readonly string[]) => void)[] = []
  manager.on('selection', (ids) => {
    for (const cb of selectionListeners) cb(ids)
  })
  /** Las verticales de ahora, a los paneles de debajo. */
  const showVerticals = () => {
    const lines: DrawnVertical[] = []
    if (manager.drawingsVisible())
      for (const d of manager.drawings())
        if (d.kind === 'vertical-line' && !d.hidden)
          lines.push({
            time: Number(d.points[0].time),
            color: String(d.style.color ?? COLORS.drawing),
            width: Number(d.style.width ?? 1),
            dashed: d.style.lineStyle === 'dashed' || d.style.lineStyle === 'dotted',
          })
    verticals(lines)
  }
  manager.on('change', showVerticals)
  manager.on('visibility', showVerticals)
  // Lo de las cajas que la librería no pinta, en la vela que contiene cada instante.
  const overlays = positionOverlays(chart, series, () =>
    boxes.flatMap((b) => {
      const from = holder(b.from)
      return from === null ? [] : [{ ...b, from, to: holder(b.to) ?? from }]
    }),
  )
  series.attachPrimitive(overlays)
  /** Lo que el modelo sabe de cada dibujo que tiene la librería (autor, fechas, run). */
  const known = new Map<string, Drawing>()
  /** Cómo estaba cada dibujo que el gesto en curso ha tocado, antes de él. */
  let touched = new Map<string, Drawing | null>()
  /** Mientras el código pone dibujos, los avisos de la librería no son de la persona. */
  let quiet = 0
  const editListeners: ((edits: DrawingEdit[]) => void)[] = []
  const toolListeners: ((kind: string | null) => void)[] = []
  const pointListeners: (() => void)[] = []
  const pressListeners: (() => void)[] = []
  const dragListeners: ((on: boolean) => void)[] = []
  /** Si se está moviendo un dibujo ya puesto. La librería no avisa al empezar, solo al acabar
   *  (`gestureEnd`): empieza con el primer cambio que hace la persona sin herramienta armada. */
  let dragging = false
  const drag = (on: boolean) => {
    if (on === dragging) return
    dragging = on
    for (const cb of dragListeners) cb(on)
  }
  const textListeners: ((id: string, x: number, y: number) => void)[] = []
  /** Los clics puestos de la herramienta armada, para la etiqueta del modo. */
  let placed = 0
  /** El aviso de lo que no se pudo pintar, abajo a la izquierda, sobre el eje de tiempo. */
  const notice = document.createElement('div')
  notice.className = 'drawing-notice'
  notice.dataset.help = 'drawings:skipped'

  const silently = (work: () => void) => {
    quiet++
    try {
      work()
    } finally {
      quiet--
    }
  }
  const remember = (id: string) => {
    if (!touched.has(id)) touched.set(id, known.get(id) ?? null)
  }
  manager.on('add', (d) => {
    if (quiet) return
    remember(d.id)
    placed = 0
    // La librería no avisa de un gesto acabado al poner un dibujo de un clic.
    queueMicrotask(flush)
  })
  manager.on('update', (d) => {
    if (!quiet) {
      remember(d.id)
      if (!manager.tool()) drag(true)
    }
    if (d.kind === 'vertical-line') showVerticals()
  })
  manager.on('remove', (d) => {
    if (!quiet) remember(d.id)
  })
  manager.on('gestureEnd', () => {
    drag(false)
    flush()
  })
  manager.on('tool', (kind) => {
    placed = 0
    for (const cb of toolListeners) cb(kind)
  })
  manager.on('textEdit', (d, at) => {
    for (const cb of textListeners) cb(d.id, at.x, at.y)
  })
  // Los clics con la herramienta armada: la librería no dice cuántos puntos lleva.
  element.addEventListener(
    'pointerdown',
    (e) => {
      if (manager.tool() && e.button === 0) {
        placed++
        for (const cb of pointListeners) cb()
      } else if (
        e.button === 0 &&
        !e.ctrlKey &&
        !e.metaKey &&
        e.target instanceof HTMLCanvasElement
      )
        for (const cb of pressListeners) cb()
    },
    true,
  )
  const viewListeners: (() => void)[] = []
  let viewing = 0
  const viewMoved = () => {
    if (viewing || !viewListeners.length) return
    viewing = requestAnimationFrame(() => {
      viewing = 0
      for (const cb of viewListeners) cb()
    })
  }
  // La librería no avisa de un cambio de la escala de precios; sí le pide a cada primitive que se ponga
  // al día en cada repintado.
  const watcher = { updateAllViews: viewMoved }
  series.attachPrimitive(watcher)
  document.addEventListener('scroll', viewMoved, { capture: true, passive: true })
  const appearing = new IntersectionObserver(viewMoved)
  appearing.observe(element)

  /** `d` como se le da a la librería: con Lock all, bloqueado. */
  const shown = (d: Drawing) => toLibrary(lockAll ? { ...d, locked: true } : d)
  /** Quita `id` sin contarlo como un gesto. */
  const forget = (id: string) => {
    known.delete(id)
    silently(() => manager.remove(id))
  }

  /** Cuenta lo que cambió desde el último gesto: por dibujo, cómo estaba y cómo quedó. */
  function flush() {
    if (!touched.size) return
    const edits: DrawingEdit[] = []
    for (const [id, before] of touched) {
      const lib = manager.get(id) as unknown as LibraryDrawing | undefined
      const after = lib ? fromLibrary(lib, before ?? undefined) : null
      // Bloqueado por Lock all, no por sí mismo: el modelo no lo apunta.
      if (after && lockAll && !before?.locked) delete after.locked
      if (after) known.set(id, after)
      else known.delete(id)
      edits.push({ id, before, after })
    }
    touched = new Map()
    for (const cb of editListeners) cb(edits)
  }

  /** Dónde está el panel de las velas en la ventana, sin el eje de precios; null sin tamaño. */
  const pane = () => {
    const box = chart.panes()[0]?.getHTMLElement()?.getBoundingClientRect()
    const width = chart.timeScale().width()
    return box?.height && width ? { x: box.x, y: box.y, width, height: box.height } : null
  }
  /** De instante y precio a píxeles, con las mismas cuentas que la librería al pintar. */
  const coords = makeCoords(chart, series, () => candles() as unknown as OHLC[])
  /** Si se ve algún trozo de `d`: lo que la librería pintaría de él, en la parte del panel de las velas
   *  que está a la vista. */
  const sees = (d: Drawing): boolean => {
    const cell = chart.panes()[0]?.getHTMLElement()
    const p = pane()
    const seen = cell && visibleBox(cell)
    if (!p || !seen || !manager.drawingsVisible() || d.hidden || unloadable(d)) return false
    const part = overlap(seen, { x0: p.x, y0: p.y, x1: p.x + p.width, y1: p.y + p.height })
    if (!part) return false
    const box = { x0: part.x0 - p.x, y0: part.y0 - p.y, x1: part.x1 - p.x, y1: part.y1 - p.y }
    const lib = toLibrary(d)
    const pts = lib.points.flatMap(({ time, price }) => {
      const x = coords.timeToX(toTime(time))
      const y = coords.priceToY(price)
      return x === null || y === null ? [] : [{ x, y }]
    })
    if (pts.length < lib.points.length) return false
    const scene = sceneOf(lib as unknown as LibDrawing, pts, {
      w: p.width,
      h: p.height,
      coords,
      selected: !d.locked && !lockAll,
    })
    // La liquidación de una caja la pinta positions.ts, no la librería: una raya hasta el eje. Va con
    // la entrada, así que donde estaría la caja se mueve con ella.
    const own = boxes.find((b) => b.id === d.id)
    const y = own?.liquidation
      ? coords.priceToY((own.liquidation * d.points[0].price) / own.entry)
      : null
    if (y !== null)
      scene.push({
        t: 'line',
        a: { x: Math.min(...pts.map((p) => p.x)), y },
        b: { x: p.width, y },
        stroke: COLORS.down,
      })
    return drawingShows(d.tool, pts, scene, box)
  }
  /** El instante y el precio en `x`, `y` del panel de las velas. Más allá de la primera y de la última
   *  vela, las que habría con el mismo marco, como al dibujar. */
  const pointIn = (x: number, y: number): Point | null => {
    const bars = series.data()
    const logical = chart.timeScale().coordinateToLogical(x)
    const price = series.coordinateToPrice(y)
    if (!bars.length || logical === null || price === null) return null
    const i = Math.round(logical)
    const at = Math.max(0, Math.min(bars.length - 1, i))
    const t = 1000 * (Number(bars[at].time) + (i - at) * (step() ?? 0))
    return { t: Math.max(0, t), price }
  }

  return {
    setDrawings(drawings) {
      const skipped: { drawing: Drawing; reason: string }[] = []
      const lib: LibraryDrawing[] = []
      known.clear()
      for (const d of drawings) {
        const why = unloadable(d)
        if (why) skipped.push({ drawing: d, reason: why })
        else {
          lib.push(shown(d))
          known.set(d.id, d)
        }
      }
      let loaded = 0
      silently(() => {
        loaded = manager.importJSON(lib)
      })
      // Lo que la librería tiró sin decir (no debería: ya lo comprobó unloadable).
      if (loaded < lib.length) {
        const kept = new Set(manager.drawings().map((d) => d.id))
        for (const d of drawings)
          if (known.has(d.id) && !kept.has(d.id)) {
            known.delete(d.id)
            skipped.push({ drawing: d, reason: 'the drawing library dropped it' })
          }
      }
      return skipped
    },
    upsert(d) {
      if (unloadable(d)) return
      known.set(d.id, d)
      const lib = shown(d) as unknown as LibDrawing
      silently(() => (manager.get(d.id) ? manager.update(lib) : manager.add(lib)))
    },
    remove: forget,
    setTool(kind, keep) {
      manager.setStayInDrawingMode(keep)
      manager.setTool((kind as DrawingKind | null) ?? null)
    },
    tool: () => manager.tool(),
    placedPoints: () => placed,
    cancelPending() {
      placed = 0
      manager.cancelPending()
    },
    selection: () => manager.selection(),
    hovered: () => manager.hoveredId() !== null,
    select: (ids) => manager.select(ids),
    onEdit: (cb) => editListeners.push(cb),
    onDrag: (cb) => dragListeners.push(cb),
    onTool: (cb) => toolListeners.push(cb),
    onPoint: (cb) => pointListeners.push(cb),
    onTextEdit: (cb) => textListeners.push(cb),
    setNotice(text, detail) {
      notice.textContent = text
      notice.title = detail
      if (text) element.append(notice)
      else notice.remove()
    },
    element: () => element,
    setMagnet: (mode) => manager.setMagnet(mode),
    setBoxLabels(text) {
      boxLabel = text
      manager.redraw()
    },
    setBoxes(next) {
      boxes = next
      overlays.redraw()
      manager.redraw()
    },
    boxEdges: () => overlays.edges(),
    setDrawingsVisible: (on) => manager.setDrawingsVisible(on),
    setLockAll(on) {
      if (on === lockAll) return
      lockAll = on
      silently(() => {
        for (const d of known.values()) manager.update(shown(d) as unknown as LibDrawing)
      })
    },
    onSelection: (cb) => selectionListeners.push(cb),
    pointAt(x, y) {
      const p = pane()
      if (!p || x < p.x || y < p.y || x > p.x + p.width || y > p.y + p.height) return null
      return pointIn(x - p.x, y - p.y)
    },
    pointIn(fx, fy) {
      const p = pane()
      return p && pointIn(fx * p.width, fy * p.height)
    },
    priceIn(px, price) {
      const y = series.priceToCoordinate(price)
      const other = y === null ? null : series.coordinateToPrice(y - px)
      return other === null ? null : Math.abs(other - price)
    },
    barsIn: (px) => Math.max(1, Math.ceil(px / chart.timeScale().options().barSpacing)),
    barOf: (t) => coords.timeToBarIndex(toTime(t / 1000)),
    sees,
    onView: (cb) => viewListeners.push(cb),
    onPress: (cb) => pressListeners.push(cb),
    discard: forget,
    painted: () => manager.drawings().map((d) => `${d.kind}:${d.id}`),
    dispose: () => {
      cancelAnimationFrame(viewing)
      viewListeners.length = 0
      document.removeEventListener('scroll', viewMoved, { capture: true })
      appearing.disconnect()
      series.detachPrimitive(watcher)
      series.detachPrimitive(overlays)
      notice.remove()
      manager.destroy()
    },
  }
}
