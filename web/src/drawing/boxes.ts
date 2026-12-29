// Los números de las cajas largo/corto del instrumento (position.ts): los pide a la ruta cuando
// cambia una caja (agrupados mientras se arrastra: Coalescer), los guarda y da lo que pintan los
// gráficos (las etiquetas y lo de lwc/positions.ts), la ficha y el ⧉. Sin tercer cálculo: todo
// número sale de la ruta.

import type { BoxOverlay } from '../charts'
import type { Drawing } from './model'
import {
  type BoxNumbers,
  boxCard,
  boxLabels,
  boxNotes,
  boxQuery,
  Coalescer,
  isBox,
  pct,
  price5,
} from './position'

/** Lo que el almacén de cajas necesita: pedir a la ruta y avisar de que hay números nuevos. */
export interface BoxesHost {
  fetch(query: string): Promise<BoxNumbers>
  changed(): void
}

/** Los números de cada caja del instrumento, por su id: los de la ruta, o su error. */
export class Boxes {
  private numbers = new Map<string, BoxNumbers | Error>()
  private queries = new Map<string, string>()
  private drawn: Drawing[] = []
  private readonly coalescer: Coalescer<BoxNumbers>

  constructor(host: BoxesHost, delay = 200) {
    this.coalescer = new Coalescer(
      (q) => host.fetch(q),
      (id, value) => {
        this.numbers.set(id, value)
        host.changed()
      },
      delay,
    )
  }

  /** Mira las cajas de `drawings` en `instrument` y pide lo que cambió (lo demás, nada). */
  sync(drawings: readonly Drawing[], instrument: string | null): void {
    this.drawn = drawings.filter(isBox)
    const seen = new Set<string>()
    for (const d of this.drawn) {
      seen.add(d.id)
      const q = instrument ? boxQuery(d, instrument) : null
      const query = q ? new URLSearchParams(q).toString() : ''
      if (!query || this.queries.get(d.id) === query) continue
      this.queries.set(d.id, query)
      this.coalescer.ask(d.id, query)
    }
    for (const id of [...this.queries.keys()])
      if (!seen.has(id)) {
        this.queries.delete(id)
        this.numbers.delete(id)
        this.coalescer.forget(id)
      }
  }

  /** Los números de la caja `id` (o el error de la ruta), si ya llegaron. */
  of(id: string): BoxNumbers | Error | undefined {
    return this.numbers.get(id)
  }

  /** El texto de la etiqueta `label` de la caja `id` (lo que se le da a la librería). */
  label(id: string, label: string): string | undefined {
    const n = this.numbers.get(id)
    if (!n) return undefined
    if (n instanceof Error) return label === 'position-middle' ? `⚠ ${n.message}` : undefined
    const texts = boxLabels(n)
    return label === 'position-target'
      ? texts.target
      : label === 'position-stop'
        ? texts.stop
        : texts.middle
  }

  /** Lo que pintan los gráficos de cada caja además de ella. */
  overlays(): BoxOverlay[] {
    const out: BoxOverlay[] = []
    for (const d of this.drawn) {
      const n = this.numbers.get(d.id)
      if (!n || n instanceof Error || d.hidden) continue
      out.push({
        id: d.id,
        side: n.side,
        from: d.points[0].t / 1000,
        to: (d.points[1] ?? d.points[0]).t / 1000,
        entry: n.prices.entry,
        stop: n.prices.stop,
        liquidation: n.liquidation.price,
        beyond: n.stop_beyond_liquidation,
        liqText: price5(n.liquidation.price),
        liqPercentText: pct(n.liquidation.percent),
      })
    }
    return out
  }

  /** La ficha de la caja `id` (seleccionada): lo que guarda y no vale (boxNotes) y sus líneas, o
   *  por qué no hay. */
  card(id: string): string[] | null {
    const n = this.numbers.get(id)
    if (!n) return null
    const d = this.drawn.find((x) => x.id === id)
    const notes = d ? boxNotes(d) : []
    return [...notes, ...(n instanceof Error ? [`⚠ ${n.message}`] : boxCard(n))]
  }

  /** Cuántas peticiones faltan (la prueba espera a que no quede ninguna). */
  pending(): number {
    return this.coalescer.pending()
  }

  /** Todas las cajas con sus números, para el ⧉ (`Table: positions`). */
  rows(): { drawing: Drawing; numbers: BoxNumbers | Error | undefined }[] {
    return this.drawn.map((d) => ({ drawing: d, numbers: this.numbers.get(d.id) }))
  }
}
