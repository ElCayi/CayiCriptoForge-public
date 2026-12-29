// La sincronía entre los gráficos de precio, cada uno en su marco, y la equity pegada al principal.
//
// El gráfico que usa la persona reparte su vista y su cruz a los demás, en estrella y nunca en
// cadena (de uno a otro se acumularía el redondeo). Un gráfico de precio y lo que va pegado a él
// (la equity del principal, con sus mismas velas) forman un grupo y se mueven siempre juntos, por
// posición. Entre grupos, por instante (charts/timeaxis.ts), y solo si los dos tienen encendido
// el interruptor que toca (decisiones de Cayi, nov-2026):
// - Posición (🔗): el borde derecho de la vista cae en el mismo instante; cada uno, con su zoom.
//   Siempre, también más allá del final de los datos: el grupo llega hasta donde pueda seguirle
//   el más limitado, el que mueve la persona también. Antes del principio, cada uno hasta su
//   límite, para que uno fino vea el principio del run. Ctrl+rueda amplía todos en la misma
//   proporción; Ctrl+arrastrar, a la misma ventana de tiempo. Todo gráfico al que Ctrl+arrastrar
//   le cambia la ventana (también lo pegado al arrastrado, con 🔗 o sin él) enciende AUTO.
// - Cruz (✛): en la vela que contiene el instante de la del ratón, por debajo (de 1m a 1d, el día
//   de ese minuto). De un marco mayor a uno menor, en la apertura de la vela gruesa, con una franja
//   tenue que cubre lo que dura (de 1d a 1m, el día entero). La línea horizontal, al precio del
//   ratón si viene de otro gráfico de precio; en la equity, a su valor.

import type { BarRange, TimeChart } from './charts'
import {
  between,
  containing,
  edgeTime,
  endingAt,
  farthestEdge,
  positionOf,
  startTime,
  type TimeAxis,
} from './charts/timeaxis'

/** Un gráfico de precio y lo que va pegado a él, para la sincronía. */
export interface SyncGroup {
  price: TimeChart
  /** Los que tienen las mismas velas que `price` y lo siguen siempre: la equity del principal. */
  glued: TimeChart[]
  /** Sus velas y su marco; null mientras no tiene datos. */
  axis(): TimeAxis | null
  /** Sus interruptores de cruz (✛) y de posición (🔗). */
  cross(): boolean
  link(): boolean
  /** Si la cruz de otro grupo está en un instante sin vela de este (antes de su primera, después
   *  de su última o en un hueco): sin ella, su leyenda daría la última vela, que no es la de ese
   *  instante. Se avisa antes de poner su cruz. */
  noCandle(on: boolean): void
}

export interface Sync {
  /** Empieza a sincronizar `group`: escucha a sus gráficos desde ya. */
  add(group: SyncGroup): void
  /** Deja de sincronizarlo (al cerrar su panel). */
  remove(group: SyncGroup): void
  /** La persona ha puesto `range` en `chart` (con el teclado: lo que hace con el ratón lo avisa
   *  el propio gráfico): lo reparte a los demás, a los de su grupo en el acto y a los otros en el
   *  fotograma siguiente, con la vista que haya puesto la librería. */
  moved(chart: TimeChart, range: BarRange): void
  /** Pone `range` en `chart` como si la persona hubiera ampliado a ese tramo con Ctrl+arrastrar:
   *  AUTO en su grupo, y los enlazados toman su misma ventana de tiempo, también con AUTO. Para
   *  el `view=` de un enlace (viewlink.ts). */
  spanned(chart: TimeChart, range: BarRange): void
  /** Tras pintar `group` con otros datos (otro marco, un gráfico nuevo): si su 🔗 está encendido,
   *  lleva su borde al de `to` o, sin él, al del último grupo que movió la persona (al principio,
   *  el primero que se añadió); si fue él mismo, lleva el de los demás al suyo. Dos fotogramas
   *  después, cuando la librería ya ha puesto su vista y los paneles su tamaño. */
  settle(group: SyncGroup, to?: SyncGroup): void
  /** Tras pintar por primera vez `group` (un gráfico nuevo), le pone la ventana de tiempo de
   *  `from`, los dos bordes (Cayi, nov-2026: así se ve a la vez lo mismo en los dos); después,
   *  cada uno con su zoom. Dos fotogramas después, como settle. */
  adopt(group: SyncGroup, from: SyncGroup): void
}

/** Lo menos que enseña un gráfico que toma la ventana de otro más fino: las velas a la vista
 *  cuando no se puede ampliar más (range.ts). */
const MIN_BARS = 5

const members = (g: SyncGroup) => [g.price, ...g.glued]

/** Cuánto pueden diferir dos instantes (s) y contar como el mismo: lo que se pierde al pasar de
 *  instante a posición y vuelta. */
const SLACK = 1e-3

export function createSync(): Sync {
  const groups = new Set<SyncGroup>()
  /** El último grupo que movió la persona (al principio, el primero): al que se ajusta uno que
   *  cambia de datos. */
  let leader: SyncGroup | null = null
  const groupOf = (chart: TimeChart) => [...groups].find((g) => members(g).includes(chart))
  /** Los grupos con la cruz de otro puesta. */
  const crossed = new Set<SyncGroup>()

  /** El instante del borde derecho de `g` con la vista `range`, si su 🔗 está encendido. */
  const edgeOf = (g: SyncGroup, range: BarRange) => {
    const axis = g.axis()
    return g.link() && axis ? edgeTime(axis, range) : null
  }
  /** El ancho de la vista de `g` (to - from); null sin ella. */
  const widthOf = (g: SyncGroup) => {
    const r = g.price.range()
    return r && r.to - r.from
  }
  /** Los grupos con 🔗 que se ven (uno con su panel cerrado no cuenta para los límites). */
  const linked = () =>
    [...groups].filter((g) => g.link() && members(g).some((c) => c.element.isConnected))
  /** El instante `t` del borde derecho, limitado a lo que puedan seguir hacia el futuro todos los
   *  grupos con 🔗, cada uno con el ancho de `widths` o el de su vista (decisiones de Cayi,
   *  nov-2026: enlazados, siempre alineados más allá del final; al principio, cada uno hasta su
   *  límite, que pone la librería). Con uno solo enlazado, `t`. */
  const reachable = (t: number, widths: Map<SyncGroup, number>) => {
    const all = linked()
    if (all.length < 2) return t
    let hi = Infinity
    for (const g of all) {
      const axis = g.axis()
      const width = widths.get(g) ?? widthOf(g)
      const far = axis && width !== null ? farthestEdge(axis, width) : null
      if (far !== null) hi = Math.min(hi, far)
    }
    const reached = Math.min(t, hi)
    return Math.abs(reached - t) < SLACK ? t : reached
  }
  /** La vista `range` de `g`, llevada a donde puedan seguirla los demás enlazados. */
  const limited = (g: SyncGroup, range: BarRange) => {
    const axis = g.axis()
    const t = edgeOf(g, range)
    if (!axis || t === null) return range
    const width = range.to - range.from
    const reached = reachable(t, new Map([[g, width]]))
    return reached === t ? range : (endingAt(axis, reached, width) ?? range)
  }
  /** Lleva el borde derecho de `g` al instante `t`, con `width` posiciones o, sin él, su zoom. */
  const alignEdge = (g: SyncGroup, t: number, width = widthOf(g)) => {
    const axis = g.axis()
    const next = axis && width !== null && endingAt(axis, t, width)
    if (next) for (const chart of members(g)) chart.setRange(next)
  }
  /** Lleva los grupos con 🔗 al instante `t`, limitado a lo que puedan seguir todos, cada uno con
   *  el ancho de `widths` o con su zoom. `from`, que ya está en `t`, solo si hay que limitarlo. */
  const align = (t: number, from: SyncGroup | null, widths = new Map<SyncGroup, number>()) => {
    const reached = reachable(t, widths)
    for (const g of groups)
      if (g.link() && (g !== from || reached !== t)) alignEdge(g, reached, widths.get(g))
  }
  /** El ancho (to - from) de la vista de `g` de los instantes `start` a `end`; null sin velas. */
  const widthBetween = (g: SyncGroup, start: number | null, end: number) => {
    const axis = g.axis()
    const r = axis && start !== null ? between(axis, start, end) : null
    return r && r.to - r.from
  }
  /** Lleva a los demás grupos enlazados al borde de `g` con la vista `range` (y a `g`, si no
   *  pueden seguirle), con su ancho por `zoom` o, con 'span' (Ctrl+arrastrar), con la ventana de
   *  tiempo de `g` y AUTO encendido en todos sus gráficos, para que se ajusten a ella. */
  const spread = (g: SyncGroup, range: BarRange, zoom: number | 'span' = 1) => {
    const t = edgeOf(g, range)
    const axis = g.axis()
    if (t === null || !axis) return
    const widths = new Map([[g, range.to - range.from]])
    const start = startTime(axis, range)
    for (const other of zoom === 1 ? [] : groups) {
      if (other === g || !other.link()) continue
      const own = widthOf(other)
      const width =
        zoom === 'span' ? widthBetween(other, start, t) : own === null ? null : own * zoom
      if (width !== null) widths.set(other, Math.max(width, MIN_BARS))
    }
    align(t, g, widths)
    if (zoom === 'span')
      for (const other of widths.keys())
        if (other !== g) for (const chart of members(other)) chart.setAutoScale(true)
  }
  /** Lo que ha ampliado cada grupo con Ctrl+rueda desde el último reparto. Ampliar en la misma
   *  proporción, y no a la misma ventana de tiempo, porque entre un 1d y un 1m la misma ventana
   *  casi nunca cabe (meses de 1m, o menos de una vela de 1d); si ya la compartían, la conservan. */
  const zooms = new Map<SyncGroup, number>()
  /** Los grupos ampliados a un tramo con Ctrl+arrastrar desde el último reparto: los enlazados
   *  toman su misma ventana de tiempo, con 5 velas como mínimo, como
   *  Ctrl+rueda. */
  const spans = new Set<SyncGroup>()
  /** Apunta `g` en `spans` y enciende AUTO en sus gráficos, que cambian de ventana con el tramo;
   *  menos en `except`, el arrastrado, que ya lo enciende él. */
  const spanGroup = (g: SyncGroup, except?: TimeChart) => {
    spans.add(g)
    for (const c of members(g)) if (c !== except) c.setAutoScale(true)
  }

  /** Los grupos cuya vista hay que repartir en el fotograma siguiente, con el gráfico que la
   *  movió. */
  const toSpread = new Map<SyncGroup, TimeChart>()
  const moved = (chart: TimeChart, range: BarRange) => {
    const g = groupOf(chart)
    if (!g) return
    leader = g
    // Más allá de lo que pueden seguir los demás, se queda en el límite, sin asomarse: la rueda,
    // el teclado y (en 5.2.1) el arrastre de la librería avisan antes de pintar.
    const reached = limited(g, range)
    for (const c of members(g)) if (c !== chart || reached !== range) c.setRange(reached)
    // A los demás, la vista que la librería pone de verdad, no la pedida: en el borde de los
    // datos la recorta (deja un par de velas a la vista), y con la pedida se irían más allá. La
    // pone en el fotograma siguiente, antes que este.
    if (!toSpread.size)
      requestAnimationFrame(() => {
        for (const [group, source] of toSpread) {
          const applied = source.range()
          if (applied && groups.has(group))
            spread(group, applied, spans.has(group) ? 'span' : zooms.get(group))
        }
        toSpread.clear()
        zooms.clear()
        spans.clear()
      })
    toSpread.set(g, chart)
  }

  /** Pone en `target` la cruz que viene de `chart`, del grupo `source`: `time` es la apertura de
   *  la vela bajo el ratón y `price`, el precio bajo él. */
  const showCursor = (
    target: SyncGroup,
    source: SyncGroup,
    chart: TimeChart,
    time: number | null,
    price: number | null,
  ) => {
    const sourceAxis = source.axis()
    const targetAxis = target.axis()
    let at: number | null = null
    let band: BarRange | null = null
    if (time !== null && sourceAxis && targetAxis) {
      const i = containing(targetAxis, time)
      at = i === null ? null : targetAxis.times[i]
      const start = positionOf(targetAxis, time)
      const end = positionOf(targetAxis, time + sourceAxis.step)
      if (sourceAxis.step > targetAxis.step && start !== null && end !== null)
        band = { from: start, to: end }
    }
    const fromPrice = chart === source.price ? price : null
    target.noCandle(time !== null && at === null)
    for (const c of members(target)) {
      c.setCursor(at, c === target.price ? fromPrice : null)
      c.setBand(band)
    }
  }

  const cursor = (chart: TimeChart, time: number | null, price: number | null) => {
    const source = groupOf(chart)
    if (!source) return
    for (const c of members(source)) {
      if (c !== chart) c.setCursor(time)
      // La de cuando otro gráfico tenía el ratón.
      c.setBand(null)
    }
    for (const other of groups) {
      if (other === source) continue
      const shared = source.cross() && other.cross()
      // Uno que apagó ✛ con la cruz puesta, o cuya fuente la apagó, la pierde.
      if (shared || crossed.has(other))
        showCursor(other, source, chart, shared ? time : null, price)
      if (shared && time !== null) crossed.add(other)
      else crossed.delete(other)
    }
  }

  return {
    add: (g) => {
      groups.add(g)
      leader ??= g
      for (const chart of members(g)) {
        chart.onLinkedZoom((zoom) => {
          if (groups.has(g)) zooms.set(g, (zooms.get(g) ?? 1) * zoom)
        })
        chart.onSpanZoom(() => {
          if (groups.has(g)) spanGroup(g, chart)
        })
        chart.onRange((range) => moved(chart, range))
        chart.onCursor((time, price) => cursor(chart, time, price))
      }
    },
    remove: (g) => {
      groups.delete(g)
      crossed.delete(g)
      if (leader === g) leader = null
    },
    moved,
    spanned: (chart, range) => {
      const g = groupOf(chart)
      if (!g) return
      chart.setRange(range)
      spanGroup(g)
      moved(chart, range)
    },
    settle: (g, to) => {
      const later = () => {
        const reference = to ?? leader
        if (!groups.has(g) || !g.link()) return
        const from = reference && reference !== g && groups.has(reference) ? reference : null
        const range = (from ?? g).price.range()
        if (!range) return
        if (!from) return spread(g, range)
        const t = edgeOf(from, range)
        if (t !== null) align(t, from)
      }
      requestAnimationFrame(() => requestAnimationFrame(later))
    },
    adopt: (g, from) => {
      const later = () => {
        const axis = g.axis()
        const fromAxis = from.axis()
        const range = from.price.range()
        if (!groups.has(g) || !axis || !fromAxis || !range) return
        const start = startTime(fromAxis, range)
        const end = edgeTime(fromAxis, range)
        const next = start !== null && end !== null ? between(axis, start, end) : null
        if (!next) return
        next.from = Math.min(next.from, next.to - MIN_BARS)
        for (const chart of members(g)) chart.setRange(next)
      }
      requestAnimationFrame(() => requestAnimationFrame(later))
    },
  }
}
