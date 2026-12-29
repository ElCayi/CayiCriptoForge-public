// El modelo de los dibujos (Dib3 y Cv-1, docs/panel.md, "Dibujos"): lo que se guarda en el estante
// (src/cayiforge/panel/drawings.py) y da la API, en nuestro formato, no en el de la librería. Cada
// dibujo es un dato: su herramienta, sus puntos en instante UTC real (ms) y precio (nunca "la vela de
// tal marco"), su texto y su estilo, quién lo hizo y cuándo, y si está atado a un run, bloqueado u
// oculto. Lo que la librería guarde de más (glyph, fmt…) va en `extra`, tal cual, para devolvérselo.
//
// El formato lleva `version` (FORMAT_VERSION) y solo cambia añadiendo campos; si un día hay que
// subirla, migrate() convierte lo de antes, pura, como la de los espacios (workspaces.ts). El fixture
// congelado (web/test/fixtures/drawings-v1.json) tiene un dibujo de cada herramienta y la prueba lo
// pasa por la librería en cada subida de esta.
//
// Aquí solo lo puro: ni la librería (charts/lwc/drawings.ts) ni el servidor (store.ts).

/** La versión del formato que escribe este panel. */
export const FORMAT_VERSION = 1

/** Un punto: el instante UTC en ms y el precio, en la moneda de cotización del instrumento. */
export interface Point {
  t: number
  price: number
}

/** Un dibujo, como lo guarda el estante. `author`, `created_at` y `updated_at` los pone el
 *  servidor (la interfaz los manda pero él no los cree: Cv-1). */
export interface Drawing {
  id: string
  /** La herramienta: el `kind` de la librería ('trend-line'). */
  tool: string
  points: Point[]
  /** El estilo de la librería (color, grosor…), tal cual. */
  style: Record<string, unknown>
  text?: string
  /** 'cayi' o el agente que lo propuso (cuando haya puente, Cv-1). */
  author?: string
  created_at?: string
  updated_at?: string
  /** El run al que va atado, si se quiere. */
  run?: string
  locked?: boolean
  hidden?: boolean
  /** Lo que la librería guarda y nosotros no usamos (glyph, fmt, anchored…), para devolvérselo. */
  extra?: Record<string, unknown>
  /** Solo en una caja largo/corto: su cuenta, su riesgo, su apalancamiento y cómo entra
   *  (position.ts, BoxParams). Añadido en la tanda C: sin él, los de fábrica. */
  position?: Record<string, unknown>
}

/** Una herramienta de la barra (barra-diseno.md §1): su nombre en la interfaz, su tecla del leader
 *  (`Space d <tecla>`; la mayúscula la deja armada), cuántos clics lleva (0: los que quieras,
 *  doble clic para acabar) y cuántos puntos guarda ya puesta. La "Note" es la `pin` de la librería
 *  (principal, 12-18). */
export interface Tool {
  /** Su atajo, `draw.<name>` (y `draw.<name>Keep`, la que se queda armada; keys.ts). */
  name: string
  kind: string
  label: string
  key: string
  clicks: number
  /** Los puntos de uno ya puesto (el `Points` de la librería; null, los que sean, como el camino).
   *  Las posiciones guardan 2 con un clic: la entrada y el final de la caja. */
  points: number | null
}

/** Las 17 herramientas que dibujan (las 18 de la barra menos la cruz), en el orden de la barra. */
export const TOOLS: readonly Tool[] = [
  { name: 'trend', kind: 'trend-line', label: 'Trend line', key: 't', clicks: 2, points: 2 },
  { name: 'ray', kind: 'ray', label: 'Ray', key: 'r', clicks: 2, points: 2 },
  {
    name: 'horizontal',
    kind: 'horizontal-line',
    label: 'Horizontal line',
    key: 'h',
    clicks: 1,
    points: 1,
  },
  {
    name: 'horizontalRay',
    kind: 'horizontal-ray',
    label: 'Horizontal ray',
    key: 'j',
    clicks: 1,
    points: 1,
  },
  {
    name: 'vertical',
    kind: 'vertical-line',
    label: 'Vertical line',
    key: 'v',
    clicks: 1,
    points: 1,
  },
  {
    name: 'channel',
    kind: 'parallel-channel',
    label: 'Parallel channel',
    key: 'p',
    clicks: 3,
    points: 3,
  },
  {
    name: 'fib',
    kind: 'fib-retracement',
    label: 'Fib retracement',
    key: 'f',
    clicks: 2,
    points: 2,
  },
  {
    name: 'fibExtension',
    kind: 'trend-based-fib-extension',
    label: 'Trend-based fib extension',
    key: 'x',
    clicks: 3,
    points: 3,
  },
  { name: 'long', kind: 'long-position', label: 'Long position', key: 'l', clicks: 1, points: 2 },
  {
    name: 'short',
    kind: 'short-position',
    label: 'Short position',
    key: 's',
    clicks: 1,
    points: 2,
  },
  {
    name: 'forecast',
    kind: 'position-forecast',
    label: 'Forecast',
    key: 'o',
    clicks: 2,
    points: 2,
  },
  {
    name: 'range',
    kind: 'date-and-price-range',
    label: 'Date and price range',
    key: 'd',
    clicks: 2,
    points: 2,
  },
  { name: 'rectangle', kind: 'rectangle', label: 'Rectangle', key: 'b', clicks: 2, points: 2 },
  { name: 'path', kind: 'path', label: 'Path', key: 'a', clicks: 0, points: null },
  { name: 'text', kind: 'text', label: 'Text', key: 'i', clicks: 1, points: 1 },
  { name: 'note', kind: 'pin', label: 'Note', key: 'n', clicks: 1, points: 1 },
  { name: 'priceLabel', kind: 'price-label', label: 'Price label', key: 'q', clicks: 1, points: 1 },
]

/** La herramienta `kind`, o undefined si el panel no la pinta. */
export const toolOf = (kind: string) => TOOLS.find((t) => t.kind === kind)

type Rule = (v: unknown) => boolean
const flag: Rule = (v) => typeof v === 'boolean'
const amount: Rule = (v) => typeof v === 'number' && Number.isFinite(v)
const word: Rule = (v) => typeof v === 'string'
const color: Rule = (v) =>
  typeof v === 'string' && /^(#[\da-f]{3,8}|rgba?\([\d.,%\s/]+\)|[a-z]{1,30})$/i.test(v)
const oneOf =
  (...values: string[]): Rule =>
  (v) =>
    typeof v === 'string' && values.includes(v)
const dashes = oneOf('solid', 'dashed', 'dotted')
/** Un objeto con las claves de `rules` y ninguna otra. */
const shape =
  (rules: Record<string, Rule>): Rule =>
  (v) =>
    isObject(v) && Object.entries(v).every(([k, x]) => Object.hasOwn(rules, k) && rules[k](x))

/** Lo que vale en cada clave del estilo: las que la librería pone de fábrica en las 17 herramientas y
 *  las que pone al dibujar o lee de ellas. Un valor de otro tipo la haría fallar al pintar.
 *  drawing-keys.test.mjs pasa por aquí el estilo de fábrica de cada una: si una subida de la librería
 *  trae una clave nueva, salta allí. */
const STYLE: Record<string, Rule> = {
  color,
  width: amount,
  lineStyle: dashes,
  textColor: color,
  fontSize: amount,
  bold: flag,
  italic: flag,
  horzLabelsAlign: oneOf('left', 'center', 'right'),
  vertLabelsAlign: oneOf('top', 'middle', 'bottom'),
  extendLeft: flag,
  extendRight: flag,
  extendLine: flag,
  leftEnd: amount,
  rightEnd: amount,
  showPriceLabels: flag,
  showTime: flag,
  fillBackground: flag,
  backgroundColor: color,
  borderColor: color,
  drawBorder: flag,
  transparency: amount,
  wordWrap: flag,
  wordWrapWidth: amount,
  customTextColor: color,
  customTextSize: amount,
  levels: (v) =>
    Array.isArray(v) &&
    v.every(
      shape({ coeff: amount, color, visible: flag, width: amount, style: dashes, label: word }),
    ),
  reverse: flag,
  fibLevelsAsPercents: flag,
  fibLevelsBasedOnLogScale: flag,
  rectMiddleLine: shape({ visible: flag, color, width: amount, style: dashes }),
  stopLevel: amount,
  profitLevel: amount,
  stopColor: color,
  stopTransparency: amount,
  targetColor: color,
  targetTransparency: amount,
  accountSize: amount,
  riskPercent: amount,
  lotSize: amount,
  riskDisplayMode: oneOf('percents', 'money'),
  leverage: amount,
  qtyPrecision: (v) => typeof v === 'string' && /^(default|\d|10)$/.test(v),
  sourceTextColor: color,
  sourceBackColor: color,
  sourceStrokeColor: color,
  targetTextColor: color,
  targetBackColor: color,
  targetStrokeColor: color,
  successTextColor: color,
  successBackground: color,
  failureTextColor: color,
  failureBackground: color,
}

/** Lo que no puede ir en `extra`, que se le da suelto a la librería: los campos que tienen su sitio en
 *  el modelo (ahí se saltarían su comprobación) y `anchored`, que cambia los puntos por otros. */
const NOT_EXTRA = ['id', 'kind', 'points', 'style', 'text', 'locked', 'hidden', 'anchored']

/** Qué tiene `d` que no vale para la librería, o null: un valor del estilo de otro tipo, una clave que
 *  el panel no conoce o algo en `extra` que no va ahí. */
function broken(d: Drawing): string | null {
  for (const [k, v] of Object.entries(d.style)) {
    if (!Object.hasOwn(STYLE, k)) return `unknown style ${k}`
    if (!STYLE[k](v)) return `bad style ${k}`
  }
  const loose = NOT_EXTRA.find((k) => d.extra && Object.hasOwn(d.extra, k))
  return loose ? `${loose} in extra` : null
}

/** Por qué el panel no puede pintar `d` (una herramienta que no conoce, un número de puntos que no es
 *  el suyo o un estilo que haría fallar a la librería), o null si puede. Uno que no puede no se pinta,
 *  se avisa y nunca se borra: venga del portapapeles, de un Import o de la API. */
export function unloadable(d: Drawing): string | null {
  const tool = toolOf(d.tool)
  if (!tool) return `unknown tool ${d.tool}`
  const n = tool.points
  if (n === null ? d.points.length < 2 : d.points.length !== n)
    return `${d.points.length} points for a ${d.tool}`
  return broken(d)
}

/** Si `v` es un objeto JSON (ni null ni una lista). */
export const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === 'object' && v !== null && !Array.isArray(v)

const isPoint = (p: unknown): p is Point =>
  isObject(p) &&
  Number.isInteger(p.t) &&
  (p.t as number) >= 0 &&
  typeof p.price === 'number' &&
  Number.isFinite(p.price)

/** Si `v` tiene la forma de un dibujo guardado (lo que la interfaz acepta del estante). */
export const isDrawing = (v: unknown): v is Drawing =>
  isObject(v) &&
  typeof v.id === 'string' &&
  v.id.length > 0 &&
  typeof v.tool === 'string' &&
  Array.isArray(v.points) &&
  v.points.length > 0 &&
  v.points.every(isPoint) &&
  isObject(v.style) &&
  (v.text === undefined || typeof v.text === 'string') &&
  (v.run === undefined || typeof v.run === 'string') &&
  (v.locked === undefined || typeof v.locked === 'boolean') &&
  (v.hidden === undefined || typeof v.hidden === 'boolean') &&
  (v.extra === undefined || isObject(v.extra)) &&
  (v.position === undefined || isObject(v.position))

/** Un archivo de dibujos (el fixture, o lo que va dentro de un Export): su versión y, por
 *  instrumento, sus dibujos y sus uniones. */
export interface DrawingsFile {
  version: number
  instruments: Record<string, { drawings: Drawing[]; joins?: Record<string, number[]> }>
}

/** `file` en la versión de este panel, o null si no se entiende (otra versión, otra forma). Pura:
 *  hoy la 1 es la única, y lo que sobre se ignora; los dibujos que no tienen la forma se quedan
 *  fuera (y quien llama lo cuenta y lo dice). */
export function migrate(file: unknown): DrawingsFile | null {
  if (!isObject(file) || file.version !== FORMAT_VERSION || !isObject(file.instruments)) return null
  const instruments: DrawingsFile['instruments'] = {}
  for (const [name, sec] of Object.entries(file.instruments)) {
    if (!isObject(sec) || !Array.isArray(sec.drawings)) continue
    instruments[name] = {
      drawings: sec.drawings.filter(isDrawing),
      ...(isObject(sec.joins) ? { joins: sec.joins as Record<string, number[]> } : {}),
    }
  }
  return { version: FORMAT_VERSION, instruments }
}

/** Los campos de la librería que el modelo tiene con su nombre (el resto va a `extra`). */
const LIB_OWN = new Set(['id', 'kind', 'points', 'style', 'text', 'locked', 'hidden'])

/** Un dibujo en la forma de la librería (su `Drawing`): `kind`, puntos con `time` en segundos UTC
 *  (el `Time` de nuestras velas, su apertura) y lo de `extra` suelto. */
export interface LibraryDrawing {
  id: string
  kind: string
  points: { time: number; price: number }[]
  style: Record<string, unknown>
  [field: string]: unknown
}

/** `d` para la librería. Los segundos pueden tener decimales (un instante de 1m en un gráfico de
 *  4h): la librería lo pinta en la vela que lo contiene y lo conserva al moverlo. */
export function toLibrary(d: Drawing): LibraryDrawing {
  const out: LibraryDrawing = {
    ...(d.extra ?? {}),
    id: d.id,
    kind: d.tool,
    points: d.points.map((p) => ({ time: p.t / 1000, price: p.price })),
    style: d.style,
  }
  if (d.text !== undefined) out.text = d.text
  if (d.locked) out.locked = true
  if (d.hidden) out.hidden = true
  return out
}

/** Lo que dice la librería de un dibujo (`lib`), en el modelo, sobre lo que ya sabíamos de él
 *  (`prev`: autor, fechas, run). Los instantes, en ms enteros. */
export function fromLibrary(lib: LibraryDrawing, prev?: Drawing): Drawing {
  const extra: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(lib)) if (!LIB_OWN.has(k) && v !== undefined) extra[k] = v
  const out: Drawing = {
    id: lib.id,
    tool: lib.kind,
    points: lib.points.map((p) => ({ t: Math.round(Number(p.time) * 1000), price: p.price })),
    style: { ...lib.style },
  }
  if (typeof lib.text === 'string') out.text = lib.text
  if (lib.locked === true) out.locked = true
  if (lib.hidden === true) out.hidden = true
  if (Object.keys(extra).length) out.extra = extra
  for (const k of ['author', 'created_at', 'updated_at', 'run'] as const)
    if (prev?.[k] !== undefined) out[k] = prev[k]
  if (prev?.position !== undefined) out.position = prev.position
  return out
}

/** Lo que el servidor guarda de `d`: sin `author` ni las fechas, que pone él. */
export function forServer(d: Drawing): Drawing {
  // Lo que añade la API al leer (huella, `supported`) tampoco: el servidor lo rechazaría.
  const {
    author: _a,
    created_at: _c,
    updated_at: _u,
    fingerprint: _f,
    supported: _s,
    ...rest
  } = d as Drawing & { fingerprint?: string; supported?: boolean }
  return rest
}

/** Si `a` y `b` dicen lo mismo de un dibujo (sin mirar autor ni fechas, que pone el servidor). */
export function sameDrawing(a: Drawing, b: Drawing): boolean {
  return canonical(forServer(a)) === canonical(forServer(b))
}

/** El JSON de `v` con las claves ordenadas: el mismo para dos objetos iguales. */
export function canonical(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(canonical).join(',')}]`
  if (isObject(v))
    return `{${Object.keys(v)
      .filter((k) => v[k] !== undefined)
      .sort()
      .map((k) => `${JSON.stringify(k)}:${canonical(v[k])}`)
      .join(',')}}`
  return JSON.stringify(v)
}

/** Un id nuevo para un dibujo: 'd' y 20 caracteres al azar (crypto). */
export function newId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(15))
  return `d${Array.from(bytes, (b) => b.toString(36).padStart(2, '0'))
    .join('')
    .slice(0, 20)}`
}

/** Un tramo [desde, hasta]; ±Infinity, sin borde. */
type Span = [number, number]

/** Si el segmento de `a` hacia `b`, de `a + s·(b − a)` con `s` en `[s0, s1]` (±Infinity: se
 *  extiende), cruza el rectángulo `t` × `p` (Liang–Barsky). */
function crosses(a: Point, b: Point, s0: number, s1: number, t: Span, p: Span): boolean {
  const dt = b.t - a.t
  const dp = b.price - a.price
  // s·k ≤ q para cada borde.
  const edges: [number, number][] = [
    [-dt, a.t - t[0]],
    [dt, t[1] - a.t],
    [-dp, a.price - p[0]],
    [dp, p[1] - a.price],
  ]
  for (const [k, q] of edges) {
    if (k === 0) {
      if (q < 0) return false
      continue
    }
    const r = q / k
    if (k < 0) {
      if (r > s1) return false
      s0 = Math.max(s0, r)
    } else {
      if (r < s0) return false
      s1 = Math.min(s1, r)
    }
  }
  return s0 <= s1
}

/** Si el dibujo `d` se ve en el tramo de tiempo `times` (s UTC) y de precio `prices` (null: sin
 *  saberlo, todo precio vale) de un gráfico: con lo que se extiende hasta el borde (la horizontal,
 *  el rayo, un `extendLeft`/`extendRight`), no solo sus puntos (r29, M1). Las líneas, por donde
 *  pasan (en precio lineal); las áreas (rectángulo, Fibonacci, canal, caja…), por su caja de tiempo
 *  y precio. Lo que el ⧉ da como `in_view`. */
export function inView(d: Drawing, times: Span, prices: Span | null): boolean {
  const t: Span = [times[0] * 1000, times[1] * 1000]
  const p: Span = prices ?? [-Infinity, Infinity]
  const pts = d.points
  if (!pts.length) return false
  const [a, b = a] = pts
  const left = d.style.extendLeft === true
  const right = d.style.extendRight === true
  const line = (from: Point, to: Point, s0: number, s1: number) => crosses(from, to, s0, s1, t, p)
  const across = (start: number, end: number, lo: number, hi: number) =>
    start <= t[1] && end >= t[0] && lo <= p[1] && hi >= p[0]
  switch (d.tool) {
    case 'horizontal-line':
      return line(a, { t: a.t + 1, price: a.price }, -Infinity, Infinity)
    case 'horizontal-ray':
      return line(a, { t: a.t + 1, price: a.price }, 0, Infinity)
    case 'vertical-line':
      return line(a, { t: a.t, price: a.price + 1 }, -Infinity, Infinity)
    case 'trend-line':
    case 'ray':
      return line(a, b, left ? -Infinity : 0, right || d.tool === 'ray' ? Infinity : 1)
    case 'path':
      return pts.slice(1).some((q, i) => line(pts[i], q, 0, 1)) || line(a, a, 0, 0)
    case 'text':
    case 'pin':
    case 'price-label':
      return line(a, a, 0, 0)
  }
  // Un área: su caja, con lo que se extienda a los lados (las cuentas de sus niveles, las de la
  // librería).
  let ts = pts.map((q) => q.t)
  let ps = pts.map((q) => q.price)
  const levels = (Array.isArray(d.style.levels) ? d.style.levels : [])
    .filter((l) => isObject(l) && l.visible !== false && typeof l.coeff === 'number')
    .map((l) => (l as { coeff: number }).coeff)
  const reverse = d.style.reverse === true
  if (d.tool === 'long-position' || d.tool === 'short-position') {
    const up = d.tool === 'long-position' ? 1 : -1
    const stop = Number(d.style.stopLevel ?? 0)
    const target = Number(d.style.profitLevel ?? 0)
    ps = [a.price, a.price - up * stop, a.price + up * target]
  } else if (d.tool === 'fib-retracement') {
    // Del segundo punto (0) al primero (1); al revés con `reverse`.
    const [from, to] = reverse ? [a.price, b.price] : [b.price, a.price]
    ps = [...ps, ...levels.map((c) => from + c * (to - from))]
  } else if (d.tool === 'trend-based-fib-extension' && pts[2]) {
    // Desde el tercer punto, el movimiento del primero al segundo; solo entre los dos últimos.
    const move = reverse ? a.price - b.price : b.price - a.price
    ts = [b.t, pts[2].t]
    ps = [b.price, pts[2].price, ...levels.map((c) => pts[2].price + c * move)]
  } else if (d.tool === 'parallel-channel' && pts[2]) {
    // El tercer punto da el ancho: su distancia en precio a la línea de los dos primeros.
    const c = pts[2]
    const at = b.t === a.t ? 0 : (c.t - a.t) / (b.t - a.t)
    const width = c.price - (a.price + (b.price - a.price) * at)
    ts = [a.t, b.t]
    ps = [0, 1, ...levels].flatMap((k) => [a.price + k * width, b.price + k * width])
  }
  const start = left ? -Infinity : Math.min(...ts)
  const end = right ? Infinity : Math.max(...ts)
  return across(start, end, Math.min(...ps), Math.max(...ps))
}
