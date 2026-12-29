// La caja largo/corto (barra-diseno.md §2; Pos-1 = a, Pos-2 = a): la forma y el arrastre son de la
// librería; los números, del servidor (GET /api/position, src/cayiforge/panel/position.py), con las
// mismas cuentas que el simulador y las reglas de Hyperliquid de hoy. Aquí, lo puro: qué se pide
// de un dibujo, cómo se escriben los números (precios a 5 cifras significativas, como los acepta
// Hyperliquid) y el agrupado de las peticiones mientras se arrastra (la última gana). Nunca un
// tercer cálculo: si falta un número, lo da la ruta.

import { type Drawing, isObject } from './model'

/** Los parámetros de una caja que viven en el dibujo (`position`, opcional: sin él, los de
 *  fábrica). Cuenta en USDC, riesgo en % de la cuenta, apalancamiento entero. */
export interface BoxParams {
  account: number
  risk: number
  leverage: number
  entryType: 'market' | 'limit'
}

/** De fábrica: cuenta 1 000 USDC, riesgo 1 %, 10x, a mercado. */
export const BOX_DEFAULTS: BoxParams = { account: 1000, risk: 1, leverage: 10, entryType: 'market' }

/** Qué vale de cada parámetro numérico, y cómo se dice cuando no (boxNotes). */
const RULES: Record<'account' | 'risk' | 'leverage', { ok: (x: number) => boolean; is: string }> = {
  account: { ok: (x) => x > 0, is: 'a number above 0' },
  risk: { ok: (x) => x > 0 && x <= 100, is: 'a percent above 0 and at most 100' },
  leverage: { ok: (x) => Number.isInteger(x) && x >= 1, is: 'a whole number from 1' },
}

const valid = (v: unknown, ok: (x: number) => boolean): v is number =>
  typeof v === 'number' && Number.isFinite(v) && ok(v)

/** Los parámetros de la caja `d`: los suyos que valgan y, si no, los de fábrica (boxNotes lo
 *  dice). */
export function boxParams(d: Drawing): BoxParams {
  const own = isObject(d.position) ? d.position : {}
  const num = (name: keyof typeof RULES) =>
    valid(own[name], RULES[name].ok) ? own[name] : BOX_DEFAULTS[name]
  return {
    account: num('account'),
    risk: num('risk'),
    leverage: num('leverage'),
    entryType: own.entryType === 'limit' ? 'limit' : 'market',
  }
}

/** Lo que la caja `d` guarda y no vale, y lo de fábrica que se usa en su lugar ("⚠ leverage 2.5
 *  is not a whole number from 1: using 10"), para la ficha y el ⧉: nunca en silencio (r29, M3). */
export function boxNotes(d: Drawing): string[] {
  const own = isObject(d.position) ? d.position : {}
  const notes: string[] = []
  for (const name of ['account', 'risk', 'leverage'] as const) {
    const v = own[name]
    if (v !== undefined && !valid(v, RULES[name].ok))
      notes.push(
        `⚠ ${name} ${JSON.stringify(v)} is not ${RULES[name].is}: using ${BOX_DEFAULTS[name]}`,
      )
  }
  const entry = own.entryType
  if (entry !== undefined && entry !== 'market' && entry !== 'limit')
    notes.push(`⚠ entry ${JSON.stringify(entry)} is not market or limit: using market`)
  return notes
}

/** Si `d` es una caja largo/corto. */
export const isBox = (d: Drawing) => d.tool === 'long-position' || d.tool === 'short-position'

/** Lo que se pide a la ruta para la caja `d` en `instrument`: su entrada (el primer punto), su
 *  stop y su objetivo (las distancias de precio del estilo, `stopLevel` y `profitLevel`, como las
 *  guarda la librería) y sus parámetros. Null si aún no tiene distancias. */
export function boxQuery(d: Drawing, instrument: string): Record<string, string> | null {
  const long = d.tool === 'long-position'
  const entry = d.points[0]?.price
  const stopLevel = Number(d.style.stopLevel)
  const profitLevel = Number(d.style.profitLevel)
  if (!entry || !(stopLevel > 0) || !(profitLevel > 0)) return null
  const p = boxParams(d)
  return {
    instrument,
    side: long ? 'long' : 'short',
    entry: String(entry),
    stop: String(long ? entry - stopLevel : entry + stopLevel),
    target: String(long ? entry + profitLevel : entry - profitLevel),
    leverage: String(p.leverage),
    account: String(p.account),
    risk: String(p.risk),
    entry_type: p.entryType,
  }
}

/** Lo que da la ruta (position.py, `box`). */
export interface BoxNumbers {
  side: 'long' | 'short'
  entry_type: 'market' | 'limit'
  prices: { entry: number; stop: number; target: number }
  leverage: number
  account: number
  risk: number
  qty: number
  position: number
  margin: number
  /** El margen que comprueba el simulador al enviarla (a mercado, con el colchón de envío). */
  margin_needed: number
  margin_exceeds_account: boolean
  /** El menor apalancamiento entero con que cabe en la cuenta (0: ninguno). */
  fits_from_leverage: number
  /** Lo más, al lote, que cabe en la cuenta con este apalancamiento. */
  max_fitting_qty: number
  liquidation: { price: number; percent: number }
  at_target: { net: number; gross: number; costs: number }
  at_stop: { net: number; gross: number; costs: number }
  rr: { net: number | null; gross: number }
  stop_beyond_liquidation: boolean
  liquidation_loss: number | null
  max_safe_leverage: number
  funding: {
    rate: number | null
    per_day: number | null
    from: string | null
    to: string | null
    payments: number
    /** Si el último pago tiene más de 24 h. */
    old: boolean
    note: string | null
    days: number
  }
  rules: Record<string, string | number>
  rules_note: string
  instrument_note: string | null
}

/** Un precio a 5 cifras significativas (como los acepta Hyperliquid), con separador de miles:
 *  97,307 · 100,170 · 0.012346. */
export function price5(x: number): string {
  if (!Number.isFinite(x) || x === 0) return String(x)
  const magnitude = Math.floor(Math.log10(Math.abs(x)))
  const digits = Math.max(0, 4 - magnitude)
  const step = 10 ** (magnitude - 4)
  const rounded = Math.round(x / step) * step
  return rounded.toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
}

/** Dinero con su signo y dos decimales: +16.78, −10.00 (el menos de verdad). */
export function money(x: number): string {
  const sign = x > 0 ? '+' : x < 0 ? '−' : ''
  return `${sign}${Math.abs(x).toFixed(2)}`
}

/** Un % con signo y dos decimales. */
export const pct = (x: number) => `${money(x)}%`

/** Las etiquetas de la caja sobre el gráfico (las de la librería, con nuestros números): el
 *  objetivo, el stop y el centro (el R:R neto, o el aviso del caso rojo). */
export function boxLabels(n: BoxNumbers): { target: string; stop: string; middle: string } {
  const rr =
    n.rr.net === null ? '⚠ R:R n/a: stop beyond liquidation' : `R:R ${n.rr.net.toFixed(2)} net`
  return {
    target: `Target ${price5(n.prices.target)} · ${money(n.at_target.net)} USDC`,
    stop: `Stop ${price5(n.prices.stop)} · ${money(n.at_stop.net)} USDC`,
    middle: rr,
  }
}

/** La ficha entera de una caja seleccionada, línea a línea. El ⧉ copia cada número que enseña
 *  (`POSITION_COLUMNS` de copytext.ts; una prueba lo comprueba campo a campo). */
export function boxCard(n: BoxNumbers): string[] {
  const lines: string[] = []
  if (n.stop_beyond_liquidation) {
    lines.push('⚠ Stop beyond liquidation')
    lines.push(`R:R n/a: lose the whole margin, ${money(n.liquidation_loss ?? -n.margin)} USDC`)
    lines.push(
      n.max_safe_leverage
        ? `With ${n.max_safe_leverage}x or less, the stop comes first`
        : 'No leverage puts the stop first: move the stop',
    )
  } else lines.push(`R:R ${n.rr.net?.toFixed(2)} net · ${n.rr.gross.toFixed(2)} gross`)
  lines.push(
    `${n.qty} BTC · ${n.position.toFixed(2)} USDC · ${n.entry_type === 'market' ? 'market' : 'limit'} entry`,
  )
  lines.push(
    `Margin ${n.margin.toFixed(2)} USDC (isolated, ${n.leverage}x) · Liq. ${price5(n.liquidation.price)} (${pct(n.liquidation.percent)})`,
  )
  if (n.margin_exceeds_account) lines.push(marginLine(n))
  lines.push(
    `At target ${money(n.at_target.net)} net (${money(n.at_target.gross)} gross) · at stop ${money(n.at_stop.net)} net (${money(n.at_stop.gross)} gross)`,
  )
  lines.push(`Fees + slippage ${n.at_target.costs.toFixed(2)} · ${n.at_stop.costs.toFixed(2)} USDC`)
  lines.push(fundingLine(n))
  lines.push(
    `${n.rules_note} (taker ${pctOf(n.rules.taker_fee)}, maint. ${pctOf(n.rules.maintenance_margin)})`,
  )
  if (n.instrument_note) lines.push(n.instrument_note)
  return lines
}

/** El aviso de un margen que no cabe en la cuenta (r29, I5): cuánto pide al enviarla y con qué
 *  apalancamiento cabría; si con ninguno, cuánto cabe. La cantidad no se recorta. */
export function marginLine(n: BoxNumbers): string {
  const buffer =
    n.entry_type === 'market'
      ? ` (market +${pctOf(Number(n.rules.market_buffer_bps) / 10_000)})`
      : ''
  const fix = n.fits_from_leverage
    ? `with ${n.fits_from_leverage}x or more, it fits`
    : `no leverage fits: at most ${n.max_fitting_qty} BTC at ${n.leverage}x`
  return `⚠ Margin ${n.margin_needed.toFixed(2)}${buffer} > account ${n.account.toFixed(2)}: ${fix}`
}

/** Una fracción como %, sin ceros de más (0.00045 → 0.045%). */
const pctOf = (v: string | number) => `${Number((Number(v) * 100).toPrecision(6))}%`

/** La línea del funding: la estimación por día con su ventana, o por qué no hay. */
export function fundingLine(n: BoxNumbers): string {
  const f = n.funding
  if (f.per_day === null || f.rate === null) return f.note ?? 'funding: no data'
  const to = (f.to ?? '').replace('T', ' ').replace(/:00Z$/, ' UTC')
  const who = f.per_day < 0 ? 'pays' : 'gets'
  // 168 pagos en 7 días si no falta ninguno; si faltan, se dice cuántos.
  const avg = f.payments === f.days * 24 ? `${f.days}-day avg` : `avg of ${f.payments} payments`
  const old = f.old ? ', old' : ''
  return `Funding ${money(f.per_day)} USDC/day (${who}; ${avg} ${(f.rate * 100).toFixed(4)}%/h to ${to}${old})`
}

/** Pide los números de cada caja sin inundar al servidor mientras se arrastra: por caja, espera
 *  `delay` ms sin cambios y, si ya hay una petición en camino, pide de nuevo al acabar; la última
 *  gana (una respuesta de una petición vieja no se guarda). */
export class Coalescer<T> {
  private timers = new Map<string, ReturnType<typeof setTimeout>>()
  private inFlight = new Set<string>()
  private wanted = new Map<string, string>()
  private readonly fetchOne: (query: string) => Promise<T>
  private readonly done: (id: string, value: T | Error) => void
  private readonly delay: number

  // Sin propiedades en los parámetros: las pruebas en node quitan los tipos sin transformar.
  constructor(
    fetchOne: (query: string) => Promise<T>,
    done: (id: string, value: T | Error) => void,
    delay = 200,
  ) {
    this.fetchOne = fetchOne
    this.done = done
    this.delay = delay
  }

  /** Pide para `id` lo de `query` (las anteriores aún sin pedir se olvidan). */
  ask(id: string, query: string): void {
    this.wanted.set(id, query)
    clearTimeout(this.timers.get(id))
    this.timers.set(
      id,
      setTimeout(() => this.fire(id), this.delay),
    )
  }

  /** Olvida `id` (la caja se borró). */
  forget(id: string): void {
    clearTimeout(this.timers.get(id))
    this.timers.delete(id)
    this.wanted.delete(id)
  }

  /** Cuántas peticiones faltan (para la prueba). */
  pending(): number {
    return this.timers.size + this.inFlight.size
  }

  private async fire(id: string) {
    this.timers.delete(id)
    const query = this.wanted.get(id)
    if (query === undefined || this.inFlight.has(id)) return
    this.inFlight.add(id)
    let value: T | Error
    try {
      value = await this.fetchOne(query)
    } catch (e) {
      value = e instanceof Error ? e : new Error(String(e))
    }
    this.inFlight.delete(id)
    // Si mientras tanto se pidió otra cosa, esta ya no vale: se pide la última.
    const now = this.wanted.get(id)
    if (now === undefined) return
    if (now !== query) {
      this.ask(id, now)
      return
    }
    this.done(id, value)
  }
}
