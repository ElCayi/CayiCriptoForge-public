// La base de los dos gráficos (TimeChart de charts/index.ts): cursor, rango, escalas, rueda,
// arrastres, zoom a un tramo, vista libre, huecos y velas reconstruidas. Cada gráfico le añade sus
// series.

import {
  type IChartApi,
  type ISeriesApi,
  type ISeriesPrimitive,
  type MouseEventParams,
  PriceScaleMode,
  type SeriesType,
  type Time,
} from 'lightweight-charts'
import { COLORS } from '../../theme'
import type { BarRange, DrawnVertical, TimeChart } from '../index'
import { fitPaneHeights } from '../panes'
import { panBars, pixelSpan, spanView } from '../range'
import { bands, barPixels } from './band'
import { anyVisible, crosshairTime, LOWER_PANE_HEIGHT, toTime } from './base'
import { createFreeView, createPrices, movePrices, type PaneAt, paneAt } from './free'
import { drawnLines, gapLines, stopLines } from './gaps'
import { wheel } from './wheel'

/** Lo que se mueve el ratón apretado antes de que cuente como arrastre y no como clic. */
const DRAG_SLOP = 4

/** Cursor, rango y reinicio, comunes a los dos gráficos. `cursorAt` da dónde poner la cruz.
 *
 *  `onTime` avisa del instante bajo la cruz venga de donde venga, para las leyendas: la librería
 *  no avisa cuando la cruz la pone setCursor.
 *
 *  La cruz la manda el gráfico con el ratón encima: `onCursor` avisa de todo lo que mueva la
 *  suya, también lo que no mueve el ratón (al cambiar la vista con el ratón quieto, la librería la
 *  recoloca en el píxel del ratón, que ya es otra vela). Los otros gráficos tienen la cruz en el
 *  instante (y el precio) que les pidió setCursor; si la librería se la mueve al cambiar la vista,
 *  vuelve a él.
 *
 *  "Con el ratón encima" es mientras el elemento siga en la página: uno que se quita con el ratón
 *  encima (al cerrar su panel) no recibe pointerleave, y seguiría reenviando rango y cruz.
 *
 *  `onRange` solo avisa mientras la persona usa este gráfico (el ratón encima o arrastrando). La
 *  librería avisa de los cambios de rango más tarde, en otro fotograma, y sin saber quién los
 *  hizo: si cada gráfico reenviara todos, los avisos atrasados de uno deshacen lo último del otro
 *  (medido al cargar: el gráfico encajaba y un aviso viejo lo devolvía a una vista parcial). La
 *  rueda avisa en el acto con el rango que pone: si el ratón sale en ese mismo instante, el aviso
 *  de la librería ya no se reenviaría.
 *
 *  `cursorAt` da también la serie con que se lee el precio bajo el ratón, en el panel principal. */
export function timeChart(
  chart: IChartApi,
  element: HTMLElement,
  cursorAt: (time: number) => { series: ISeriesApi<SeriesType>; value: number } | null,
): TimeChart & {
  onTime(cb: (time: number | null) => void): void
  /** Da a todos los paneles de debajo del principal su altura de fábrica, cuando el gráfico tenga
   *  tamaño. */
  defaultPaneHeights(): void
  /** Da `height` píxeles al panel de `series`, uno de debajo del principal (`fresh`: recién
   *  puesto), sin cambiar la de los otros de debajo, cuando el gráfico tenga tamaño. */
  paneHeight(series: ISeriesApi<SeriesType>, height: number, fresh?: boolean): void
  /** Si se aprieta (Hd-28a, fitPaneHeights): a partir de las próximas alturas que se pongan. */
  setSqueezed(on: boolean): void
  /** Avisa cuando la persona cambia la altura de los paneles: al soltar un separador que movió,
   *  con los números de los dos paneles que cambió (`moved`), o con su doble clic, que les devuelve
   *  la de fábrica a todos (`moved` null). */
  onPaneResize(cb: (moved: number[] | null) => void): void
  /** Pone las franjas de las velas reconstruidas, la de la cruz, la del tramo de Ctrl+arrastrar,
   *  las rayas de los huecos y la de la parada en el panel de `series`, en ese orden: cada una,
   *  encima de la anterior. */
  drawOverlays(series: ISeriesApi<SeriesType>): void
  /** Quita `series` del gráfico, soltando antes lo que le puso drawOverlays: la librería (5.2.1)
   *  no suelta las primitivas de una serie que se quita, y seguirían pidiendo redibujarse. Si con
   *  ella se va su panel, uno de debajo, su sitio se lo queda el principal: los demás no cambian de
   *  altura. */
  removeSeries(series: ISeriesApi<SeriesType>): void
} {
  let hovering = false
  const over = () => hovering && element.isConnected
  let dragging = false
  // Dura lo que el gráfico: dispose la aborta, y eso quita lo que escucha en la ventana y para lo
  // pendiente para el fotograma siguiente (con el gráfico ya quitado, la librería falla).
  const lifetime = new AbortController()
  const { signal } = lifetime
  // La librería no avisa cuando cambia la escala (arrastrar el eje de precios la pasa a manual;
  // un doble clic en él, a automática): se avisa tras lo que puede cambiarla, ya aplicado.
  const scaleListeners: (() => void)[] = []
  const scaleChanged = () =>
    requestAnimationFrame(() => {
      if (signal.aborted) return
      for (const cb of scaleListeners) cb()
    })
  const rangeListeners: ((range: BarRange) => void)[] = []
  const linkedZoomListeners: ((zoom: number) => void)[] = []
  const spanZoomListeners: (() => void)[] = []
  const plainMoveListeners: (() => void)[] = []
  const prices = createPrices(chart)
  const freeView = createFreeView(chart, prices, scaleChanged)
  /** Enciende o apaga el desplazamiento de la librería al arrastrar (`pressedMouseMove`). Lo
   *  apagan al apretar el Alt+arrastre (desplaza freeDrag) y el Ctrl+arrastre (no desplaza nada,
   *  tampoco tras Esc o el menú contextual), y vuelve al acabar: con dragEnded al soltar o
   *  cancelarse o, si el soltar no llega (se lo queda el menú contextual), al mover sin el botón o
   *  al volver a apretar. */
  const libraryPan = (on: boolean) => chart.applyOptions({ handleScroll: { pressedMouseMove: on } })
  /** Los factores de los paneles al apretar un separador, hasta soltarlo: los que cambien son los
   *  dos que movió. */
  let separatorFrom: number[] | null = null
  /** Los de onPaneResize. */
  const paneResizeListeners: ((moved: number[] | null) => void)[] = []
  /** Dónde se apretó y si fue en el eje de precios, hasta que se arrastra: entonces, sin Alt, se
   *  navega (o, en el eje, se escala). Un clic sin mover no cambia nada. */
  let down: { x: number; y: number; axis: boolean } | null = null
  const dragged = (e: PointerEvent) =>
    down !== null && Math.hypot(e.clientX - down.x, e.clientY - down.y) > DRAG_SLOP
  /** Se mueve sin el botón izquierdo: el soltar no llegó (soltar fuera de la ventana, en algún
   *  compositor, o un menú que se lo quedó). El arrastre se da por acabado, sin ampliar. */
  const released = (e: PointerEvent) => (e.buttons & 1) === 0
  /** Alt+arrastre en curso: desde dónde y qué rango, cuántas velas vale un píxel, el panel cuyos
   *  precios se mueven, la última altura del ratón y si ya se movió (un Alt+clic no es nada). */
  let freeDrag: {
    x: number
    range: BarRange
    barsPerPixel: number
    pane: PaneAt | null
    y: number
    moving: boolean
  } | null = null
  /** Ctrl+arrastre en curso (zoom a un tramo), de apretar a soltar: dónde se apretó, si ya se
   *  movió (un Ctrl+clic no es nada), si Esc lo canceló y el tramo sombreado, en posiciones de vela
   *  de borde a borde (null hasta moverse y tras Esc). Cancelado, sigue hasta soltar sin desplazar:
   *  si no, la librería desplazaría con lo que quede de arrastre. */
  let spanDrag: {
    x: number
    y: number
    moving: boolean
    cancelled: boolean
    span: BarRange | null
  } | null = null
  const shadedSpan = () => (spanDrag?.span ? [spanDrag.span] : [])
  element.addEventListener('pointerdown', (e) => {
    // Un Ctrl+arrastre o un Alt+arrastre cuyo soltar no llegó: el menú contextual se lo quedó.
    if (spanDrag || freeDrag) dragEnded(false)
    dragging = true
    const separator = e.target instanceof HTMLElement && e.target.style.cursor === 'row-resize'
    if (separator && e.button === 0)
      separatorFrom = chart.panes().map((pane) => pane.getStretchFactor())
    const box = element.getBoundingClientRect()
    const x = e.clientX - box.left
    const axis = x > chart.timeScale().width()
    // La tira de las fechas, como el eje de precios: arrastrarla escala el tiempo (la librería),
    // también con Ctrl, así que ahí no empieza el tramo.
    const onTime = e.clientY - box.top > element.clientHeight - chart.timeScale().height()
    const range = chart.timeScale().getVisibleLogicalRange()
    // Con Ctrl y Alt, el tramo y no la vista libre, como Ctrl+Alt+rueda es Ctrl+rueda.
    if (!axis && !onTime && !separator && e.button === 0 && e.ctrlKey) {
      libraryPan(false)
      spanDrag = { x: e.clientX, y: e.clientY, moving: false, cancelled: false, span: null }
    } else if (axis || (!separator && e.button === 0 && !e.altKey))
      down = { x: e.clientX, y: e.clientY, axis }
    else if (!separator && e.button === 0 && range) {
      // El desplazamiento lo hace freeDrag: la librería solo movería el tiempo.
      libraryPan(false)
      const barsPerPixel = (range.to - range.from) / chart.timeScale().width()
      const pane = paneAt(chart, e.clientY)
      freeDrag = { x: e.clientX, range, barsPerPixel, pane, y: e.clientY, moving: false }
    }
  })
  element.addEventListener('pointermove', (e) => {
    if (!down || !dragged(e)) return
    // Arrastrar el eje se queda con la escala que se ve (la librería la pasa a manual).
    if (down.axis) freeView.leave(false)
    else for (const cb of plainMoveListeners) cb()
    down = null
  })
  const moveFreeDrag = (e: PointerEvent) => {
    if (!freeDrag) return
    if (released(e)) return dragEnded(false)
    if (!freeDrag.moving) {
      if (Math.hypot(e.clientX - freeDrag.x, e.clientY - freeDrag.y) <= DRAG_SLOP) return
      freeDrag.moving = true
      if (freeDrag.pane) freeView.enter()
    }
    // El tiempo, desde donde empezó: la librería aplica el rango en el fotograma siguiente.
    const range = panBars(freeDrag.range, -(e.clientX - freeDrag.x) * freeDrag.barsPerPixel)
    chart.timeScale().setVisibleLogicalRange(range)
    for (const cb of rangeListeners) cb(range)
    // Los precios, paso a paso: setPrices sí se aplica en el acto.
    const dy = e.clientY - freeDrag.y
    freeDrag.y = e.clientY
    if (freeDrag.pane && dy) movePrices(prices, freeDrag.pane, (edge) => edge - dy)
  }
  /** El tramo de Ctrl+arrastre hasta el ratón, recortado al área de las velas. */
  const moveSpan = (e: PointerEvent) => {
    if (!spanDrag) return
    if (released(e)) return dragEnded(false)
    if (spanDrag.cancelled) return
    if (!spanDrag.moving) {
      if (Math.hypot(e.clientX - spanDrag.x, e.clientY - spanDrag.y) <= DRAG_SLOP) return
      spanDrag.moving = true
    }
    const at = barPixels(chart)
    if (!at) return
    const left = element.getBoundingClientRect().left
    const width = chart.timeScale().width()
    spanDrag.span = pixelSpan(spanDrag.x - left, e.clientX - left, width, at.x0, at.spacing)
    redrawOverlays()
  }
  /** Esc o el menú contextual a medias en el Ctrl+arrastre: deja de sombrear y, al soltar, no
   *  cambia nada. */
  const cancelSpan = () => {
    if (!spanDrag) return
    spanDrag.cancelled = true
    spanDrag.span = null
    redrawOverlays()
  }
  /** Acaba el Ctrl+arrastre: con `zoom`, pone el tramo a la vista, como la rueda sin Alt (acaba
   *  la vista libre), y enciende AUTO, para que los precios se ajusten al tramo como con la lupa
   *  de TradingView: con la escala manual, las velas quedarían aplastadas en una franja. */
  const endSpan = (zoom: boolean) => {
    if (!spanDrag) return
    if (zoom && spanDrag.span && !spanDrag.cancelled) {
      const range = spanView(spanDrag.span)
      chart.timeScale().setVisibleLogicalRange(range)
      for (const cb of spanZoomListeners) cb()
      for (const cb of rangeListeners) cb(range)
      for (const cb of plainMoveListeners) cb()
      setAutoScale(true)
    }
    libraryPan(true)
    spanDrag = null
    redrawOverlays()
  }
  /** Acaba cualquier arrastre: al soltar (`zoom`), el tramo de Ctrl+arrastre se pone a la vista;
   *  si se cancela (pointercancel, blur), no. */
  const dragEnded = (zoom: boolean) => {
    endSpan(zoom)
    if (dragging) scaleChanged()
    dragging = false
    down = null
    if (freeDrag) libraryPan(true)
    freeDrag = null
  }
  // En la ventana: el arrastre sigue aunque el ratón salga del gráfico, y soltar fuera vale.
  window.addEventListener('pointermove', moveFreeDrag, { signal })
  window.addEventListener('pointermove', moveSpan, { signal })
  window.addEventListener('pointerup', () => dragEnded(true), { signal })
  // Soltar un separador que se movió: la librería ya ha cambiado los factores de los dos paneles
  // junto a él, y sus alturas, en el fotograma siguiente. Un clic sin mover (los del doble clic) no
  // avisa: se mira ya, porque el doble clic llega antes de ese fotograma y cambia los factores.
  window.addEventListener(
    'pointerup',
    () => {
      const from = separatorFrom
      separatorFrom = null
      const panes = chart.panes()
      if (!from || panes.length !== from.length) return
      const moved = panes.flatMap((pane, i) => (pane.getStretchFactor() !== from[i] ? [i] : []))
      if (moved.length)
        requestAnimationFrame(() => {
          if (!signal.aborted) for (const cb of paneResizeListeners) cb(moved)
        })
    },
    { signal },
  )
  window.addEventListener('pointercancel', () => (separatorFrom = null), { signal })
  for (const type of ['pointercancel', 'blur'])
    window.addEventListener(type, () => dragEnded(false), { signal })
  window.addEventListener('keydown', (e) => e.key === 'Escape' && cancelSpan(), { signal })
  // El botón derecho a medias (en Linux, el menú sale al apretarlo) cancela como Esc. En macOS,
  // Ctrl+clic abre el menú, que puede quedarse con el soltar: lo acaba mover sin el botón o el
  // siguiente pointerdown.
  element.addEventListener('contextmenu', cancelSpan, { signal })
  // El ratón ya está en otro sitio, aunque este elemento no se enterase al quitarlo.
  window.addEventListener(
    'pointerover',
    (e) => {
      if (!(e.target instanceof Node && element.contains(e.target))) hovering = false
    },
    { signal },
  )
  // La librería aplica el rango en el fotograma siguiente: hasta entonces, cada rueda parte del
  // último rango pedido, no del que aún se ve, o varias en un fotograma contarían como una.
  let wheelRange: BarRange | null = null
  element.addEventListener(
    'wheel',
    (e) => {
      // Un gesto que empezó fuera del gráfico (bajando la página) llega aquí sin poderse frenar
      // (Chrome, desde la 65): es de la página, que sigue bajando; el gráfico no amplía.
      if (!e.cancelable) return
      const free = e.altKey && !e.ctrlKey
      const moved = wheel(chart, e, wheelRange)
      if (!moved) return
      if (!wheelRange) requestAnimationFrame(() => (wheelRange = null))
      wheelRange = moved.range
      // El precio, en la misma proporción que el tiempo: si este ya no se amplía ni se reduce
      // (5 velas, o todas las que caben), el precio tampoco. Con todas, la librería se queda un
      // poco por debajo de las que caben según range.ts: esa diferencia no cuenta.
      const zoomed = Math.abs(moved.zoom - 1) > 1e-3
      const pane = free && zoomed ? paneAt(chart, e.clientY) : null
      if (pane) {
        freeView.enter()
        const y = e.clientY - pane.top
        movePrices(prices, pane, (edge) => y + (edge - y) * moved.zoom)
      }
      if (e.ctrlKey) for (const cb of linkedZoomListeners) cb(moved.zoom)
      for (const cb of rangeListeners) cb(moved.range)
      if (!free) for (const cb of plainMoveListeners) cb()
    },
    { passive: false },
  )
  const timeListeners: ((time: number | null) => void)[] = []
  const notify = (time: number | null) => {
    for (const cb of timeListeners) cb(time)
  }
  /** El instante y el precio que pidió setCursor, mientras el ratón no esté encima. */
  let cursorTime: number | null = null
  let cursorPrice: number | null = null
  const placeCursor = (time: number | null, price: number | null = null) => {
    const at = time === null ? null : cursorAt(time)
    cursorTime = at ? time : null
    cursorPrice = at ? price : null
    if (at && time !== null && anyVisible(chart, at.series))
      chart.setCrosshairPosition(price ?? at.value, toTime(time), at.series)
    else chart.clearCrosshairPosition()
    notify(cursorTime)
  }
  chart.subscribeCrosshairMove((p) => {
    const time = crosshairTime(p)
    if (!over() && !p.sourceEvent && time !== cursorTime) placeCursor(cursorTime, cursorPrice)
    else notify(time)
  })
  const cursorListeners: ((time: number | null, price: number | null) => void)[] = []
  /** El precio bajo el ratón, si está en el panel principal. */
  const priceAt = (p: MouseEventParams, time: number | null) => {
    const series = time === null ? null : cursorAt(time)?.series
    return series && p.point && p.paneIndex === 0 ? series.coordinateToPrice(p.point.y) : null
  }
  chart.subscribeCrosshairMove((p) => {
    if (!p.sourceEvent && !over()) return
    const time = crosshairTime(p)
    const price = priceAt(p, time)
    for (const cb of cursorListeners) cb(time, price)
  })
  // Al salir el ratón se borran todas las cruces, como en TradingView. La librería avisa de su
  // salida sin sourceEvent, y ya sin el ratón encima: ese aviso no se reenviaría.
  element.addEventListener('pointerenter', () => {
    hovering = true
    cursorTime = null
    cursorPrice = null
  })
  element.addEventListener('pointerleave', () => {
    hovering = false
    placeCursor(null)
    for (const cb of cursorListeners) cb(null, null)
  })
  // Un panel recién creado, reabierto, oculto (otro maximizado) o en una pestaña de fondo aún no
  // tiene tamaño para la librería, y mover la vista en 0 px no hace nada: lo último que se pida de
  // cada cosa (la vista, las alturas) espera a que lo tenga (o se pierde si el panel se cerró).
  const pending = new Map<'view' | 'heights', () => void>()
  const whenSized = (action: () => void, what: 'view' | 'heights' = 'view') => {
    if (chart.timeScale().width() > 0) return action()
    const waiting = pending.size > 0
    pending.set(what, action)
    if (waiting) return
    const retry = () => {
      if (signal.aborted || !element.isConnected) pending.clear()
      else if (chart.timeScale().width() === 0) requestAnimationFrame(retry)
      else {
        for (const run of pending.values()) run()
        pending.clear()
      }
    }
    requestAnimationFrame(retry)
  }
  const setAutoScale = (on: boolean) => {
    freeView.forget()
    for (const pane of chart.panes()) pane.priceScale('right').applyOptions({ autoScale: on })
    scaleChanged()
  }
  // La escala, en el acto; el tiempo, cuando el panel tenga tamaño (cerrado, nunca, y al
  // reabrirlo toma la vista del otro gráfico).
  const reset = () => {
    setAutoScale(true)
    whenSized(() => chart.timeScale().fitContent())
  }
  /** Las alturas pedidas para paneles de debajo, por la serie que los ocupa, y si su panel es
   *  nuevo; y si se piden las de fábrica para todos. */
  const wanted = new Map<ISeriesApi<SeriesType>, { height: number; fresh: boolean }>()
  let allDefault = false
  /** Si comparte su columna con otro gráfico y se aprieta (Hd-28a). */
  let squeezed = false
  /** Pone a los paneles de debajo la altura pedida (a todos la de fábrica con `allDefault`, o a los
   *  de `wanted` la suya), deja a los demás la que tenían y da al principal lo que quede; si no
   *  caben, menguan (fitPaneHeights).
   *
   *  Los factores (`stretchFactor`) van en píxeles: la librería reparte la altura en proporción a
   *  ellos, y su setHeight no sirve porque reparte la diferencia también entre los otros de debajo.
   *  Suman el alto que reparte la librería (panesHeight), y no lo que miden ahora los paneles: con
   *  uno recién puesto, aún miden lo de antes (él, 0, y sin su separador), y con esa suma cada uno
   *  salía con un píxel de más o de menos y el de abajo perdía lo que sobraba. Espera a tener tamaño
   *  (whenSized): sin él, la librería (5.2.1) divide por 0, deja factores de -Infinity y el
   *  separador ya no se arrastra, ni lo arregla su doble clic. */
  const applyHeights = () =>
    whenSized(() => {
      const panes = chart.panes()
      const total = panesHeight()
      if (panes.length < 2 || total <= 0) return
      const byPane = new Map([...wanted].map(([series, w]) => [series.getPane().paneIndex(), w]))
      const all = allDefault
      wanted.clear()
      allDefault = false
      // Los factores de los paneles que ya estaban, que repartían la altura antes de los nuevos: un
      // panel nuevo no los cambia, y de ellos sale la altura que tenían.
      const before = panes
        .filter((_, i) => !byPane.get(i)?.fresh)
        .reduce((sum, pane) => sum + pane.getStretchFactor(), 0)
      const lower = panes.slice(1).map((pane, k) => {
        if (all) return LOWER_PANE_HEIGHT
        return byPane.get(k + 1)?.height ?? (pane.getStretchFactor() / before) * total
      })
      const heights = fitPaneHeights(total, lower, squeezed)
      for (const [i, pane] of panes.entries()) pane.setStretchFactor(heights[i])
    }, 'heights')
  /** El alto que la librería (5.2.1) reparte entre los paneles: el de su elemento, en píxeles
   *  enteros y pares (como `suggestChartSize`), sin el eje de tiempo ni un píxel por separador. */
  const panesHeight = () => {
    const height = Math.floor(element.getBoundingClientRect().height)
    const separators = chart.panes().length - 1
    return height - (height % 2) - chart.timeScale().height() - separators
  }
  const defaultPaneHeights = () => {
    allDefault = true
    applyHeights()
  }
  // Doble clic en el separador de paneles devuelve sus alturas; en el eje de precios (a la derecha
  // del ancho del tiempo) lo atiende la librería, que pone AUTO en ese panel, y aquí se pone en los
  // demás (AUTO es de todo el gráfico: si no, el botón seguiría apagado con un panel debajo, como
  // el del volumen) y acaba la vista libre; en el resto, reinicia, salvo con Ctrl: Chromium cuenta
  // como doble clic dos Ctrl+arrastres seguidos que empiecen casi en el mismo punto, y deshacerlos
  // no es lo que se quería. La librería marca el separador con ese cursor y no da otra forma de
  // reconocerlo.
  element.addEventListener('dblclick', (e) => {
    const x = e.clientX - element.getBoundingClientRect().left
    if (e.target instanceof HTMLElement && e.target.style.cursor === 'row-resize') {
      defaultPaneHeights()
      for (const cb of paneResizeListeners) cb(null)
    } else if (x <= chart.timeScale().width()) {
      if (!e.ctrlKey) reset()
    } else {
      freeView.leave(false)
      setAutoScale(true)
    }
    scaleChanged()
  })
  const mainScale = () => chart.priceScale('right', 0)
  let gapTimes: number[] = []
  let stopTimes: number[] = []
  /** Las líneas verticales de los dibujos, para los paneles de debajo (setVerticals). */
  let verticals: DrawnVertical[] = []
  /** Cuántas puso cada panel de debajo en su último pintado (para la prueba sin cabeza). */
  const verticalsPlaced = new Map<number, number>()
  let band: BarRange | null = null
  let reconstructed: BarRange[] = []
  const overlayRedraws = new Set<() => void>()
  const overlays = new Map<ISeriesApi<SeriesType>, ISeriesPrimitive<Time>[]>()
  const redrawOverlays = () => {
    for (const redraw of overlayRedraws) redraw()
  }
  return {
    element,
    hovered: over,
    onCursor: (cb) => cursorListeners.push(cb),
    setCursor: placeCursor,
    onTime: (cb) => timeListeners.push(cb),
    onRange: (cb) => {
      rangeListeners.push(cb)
      chart.timeScale().subscribeVisibleLogicalRangeChange((r) => {
        if (r && (over() || dragging)) cb({ from: r.from, to: r.to })
      })
    },
    onLinkedZoom: (cb) => linkedZoomListeners.push(cb),
    onSpanZoom: (cb) => spanZoomListeners.push(cb),
    range: () => chart.timeScale().getVisibleLogicalRange(),
    setRange: (range) => whenSized(() => chart.timeScale().setVisibleLogicalRange(range)),
    visibleTimes: () => {
      const r = chart.timeScale().getVisibleRange()
      return r ? [r.from as number, r.to as number] : null
    },
    showTimes: (from, to) =>
      whenSized(() => chart.timeScale().setVisibleRange({ from: toTime(from), to: toTime(to) })),
    reset,
    autoScaled: () => chart.panes().every((p) => p.priceScale('right').options().autoScale),
    setAutoScale,
    logScale: () => mainScale().options().mode === PriceScaleMode.Logarithmic,
    // Con la escala que hubiera, automática o manual, y los mismos precios a la vista. La 5.2.1
    // no convierte al modo nuevo un rango fijado con setVisibleRange (la vista libre), que
    // quedaría sin sentido: applyOptions mezcla las opciones antes de _internal_setMode, que
    // entonces ve el modo nuevo como el viejo y no convierte nada. Se vuelve a fijar.
    setLogScale: (on) => {
      const scale = mainScale()
      const auto = scale.options().autoScale
      const shown = prices.get(0)
      scale.applyOptions({ mode: on ? PriceScaleMode.Logarithmic : PriceScaleMode.Normal })
      if (!auto && shown) prices.set(0, shown)
      scaleChanged()
    },
    onScaleChange: (cb) => scaleListeners.push(cb),
    barsPerPixel: () => {
      const r = chart.timeScale().getVisibleLogicalRange()
      const width = chart.timeScale().width()
      return r && width > 0 ? (r.to - r.from) / width : null
    },
    visiblePrices: () => {
      const r = prices.get(0)
      return r ? [r.from, r.to] : null
    },
    free: freeView.active,
    endFree: () => freeView.leave(true),
    onPlainMove: (cb) => plainMoveListeners.push(cb),
    setGaps: (times) => {
      gapTimes = times
      redrawOverlays()
    },
    setStops: (times) => {
      if (!times.length && !stopTimes.length) return
      stopTimes = times
      redrawOverlays()
    },
    stopTimes: () => stopTimes,
    setVerticals: (lines) => {
      if (!lines.length && !verticals.length) return
      verticals = lines
      redrawOverlays()
    },
    verticals: () => ({ lines: verticals, placed: Object.fromEntries(verticalsPlaced) }),
    setReconstructed: (ranges) => {
      if (!ranges.length && !reconstructed.length) return
      reconstructed = ranges
      redrawOverlays()
    },
    setBand: (range) => {
      if (range === null && band === null) return
      band = range
      redrawOverlays()
    },
    defaultPaneHeights,
    setSqueezed: (on) => {
      squeezed = on
    },
    paneHeight: (series, height, fresh = false) => {
      // Uno nuevo lo sigue siendo aunque, antes de tener tamaño, se le pida otra altura.
      wanted.set(series, { height, fresh: fresh || (wanted.get(series)?.fresh ?? false) })
      applyHeights()
    },
    onPaneResize: (cb) => paneResizeListeners.push(cb),
    drawOverlays: (series) => {
      const primitives = [
        bands(chart, () => reconstructed, COLORS.reconstructed, overlayRedraws),
        bands(chart, () => (band ? [band] : []), COLORS.band, overlayRedraws),
        bands(chart, shadedSpan, COLORS.zoomSpan, overlayRedraws),
        gapLines(chart, () => gapTimes, overlayRedraws),
        stopLines(chart, () => stopTimes, overlayRedraws),
        drawnLines(
          chart,
          series,
          () => verticals,
          overlayRedraws,
          (pane, n) => verticalsPlaced.set(pane, n),
        ),
      ]
      for (const p of primitives) series.attachPrimitive(p)
      overlays.set(series, primitives)
    },
    removeSeries: (series) => {
      wanted.delete(series)
      for (const p of overlays.get(series) ?? []) series.detachPrimitive(p)
      overlays.delete(series)
      const pane = series.getPane()
      const [index, factor, count] = [
        pane.paneIndex(),
        pane.getStretchFactor(),
        chart.panes().length,
      ]
      chart.removeSeries(series)
      // La librería repartiría su sitio entre todos, en proporción a sus factores.
      const main = chart.panes()[0]
      if (index > 0 && chart.panes().length < count)
        main.setStretchFactor(main.getStretchFactor() + factor)
    },
    dispose: () => {
      lifetime.abort()
      // Sin vaciarlas, sus filas (unos 3 KB por vela) siguen vivas mientras algo guarde la serie:
      // remove() no las suelta, y el pagehide de main.ts lo necesita.
      for (const series of chart.panes().flatMap((pane) => pane.getSeries())) series.setData([])
      chart.remove()
    },
  }
}
