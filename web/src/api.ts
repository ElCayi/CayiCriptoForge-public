// Lo que devuelve la API del panel (src/cayiforge/panel/api.py). Tablas por columnas, velas en
// segundos UTC (su apertura), instantes de las tablas en milisegundos UTC, null donde falte.

import type { HelpBlock } from './help'
import { withPapers } from './papers'
import type { Timeframe } from './timeframes'
import { joinsParam } from './tpo'

export type Columns = Record<string, (number | string | boolean | null)[]>

/** Una fila del índice de runs: identidad, config principal, param_* y todas las métricas. */
export interface RunRow {
  run_id: string
  name: string
  created_at: string
  strategy: string
  instrument: string
  bar: string
  total_return?: number | null
  [key: string]: unknown
}

export interface RunDetail {
  run: Record<string, unknown>
  /** La moneda de cotización del instrumento (la de su definición en el catálogo: USDT, USDC,
   *  USD): en ella van sus precios. Falta en un servidor de antes (NO_QUOTE). */
  quote_currency?: string
  config: {
    data: {
      instrument: string
      bar: string
      start: string
      end: string
      /** La barra en que ejecuta el run. Falta en las configs antiguas, que ejecutaban en las de
       *  `bar` (config.py, `load`): la interfaz toma entonces `bar`. */
      execution_bar?: string
    }
    strategy: { path: string; params: Record<string, unknown> }
    account: Record<string, unknown>
  }
  metrics: Record<string, number | string | boolean | null>
  /** Columnas de cada tabla del run. */
  tables: Record<string, string[]>
  /** Cuántas filas de trades.parquet siguen abiertas al final (null: no se sabe, el run no guarda
   *  `closed`). No llevan su no realizado: con alguna, la tabla no suma el Net PnL del run. */
  open_positions: number | null
  /** Si los cambios sin commitear tocaban el simulador (panel/provenance.py). */
  provenance: {
    /** null: no se sabe (un run sin estado de git, o con cambios y sin su diff). */
    simulator_changes: string[] | null
    simulator_untracked: string[]
    warnings: ProvenanceWarning[]
  }
}

/** Un aviso de la procedencia; `severe`, el de un run que no se puede repetir. */
export interface ProvenanceWarning {
  code: string
  text: string
  severe?: boolean
}

export interface ChartData {
  tf: string
  instrument: string
  /** La moneda de cotización del instrumento (la de su definición en el catálogo: USDT, USDC,
   *  USD): en ella van sus precios. Falta en un servidor de antes (NO_QUOTE). */
  quote_currency?: string
  candles: {
    time: number[]
    open: number[]
    high: number[]
    low: number[]
    close: number[]
    volume: number[]
    /** Solo en 1w: de cuántas velas de 1d se hizo cada semana (7, o menos si faltan en los datos). */
    days?: number[]
  }
  /** Columnas de la curva de equity, una fila por vela. */
  series: Record<string, (number | null)[]>
  /** Solo los fills que caen en alguna vela: `time`, la apertura de su vela (la regla vive solo en
   *  el servidor, chart.bar_open), y `fill`, su posición en fills.parquet (la de `entry_fill` y
   *  `exit_fill` de /grid). */
  fills: Columns & { time: number[]; fill: number[] }
  levels: number[]
  /** Las marcas del run (panel/events.py), en orden de tiempo; un servidor de antes de la ronda 18
   *  no las manda. */
  events?: ChartEvent[]
  /** Velas que faltan entre dos que sí hay: cada hueco, por la primera vela tras él. */
  gaps: { time: number[]; missing: number[] }
  /** Lo que no se ve en este marco porque el catálogo no tiene esas velas. */
  warnings: string[]
  /** Los cierres y los volúmenes de las velas del catálogo justo antes del run (hasta 1000), solo
   *  para calentar los indicadores (los del precio y los del volumen): no se pintan. */
  warmup: { time: number[]; close: number[]; volume: number[] }
  /** Los minutos de 1m del run que no se grabaron sino que se reconstruyeron con trades de otra
   *  fuente, en tramos seguidos: de la apertura del primero (`start`) a la del último (`end`).
   *  Siempre de minutos, en cualquier marco. */
  reconstructed: { start: number[]; end: number[] }
  /** Las velas de este marco que el panel marca como reconstruidas, por su apertura: la regla de
   *  `reconstructedCandles` (shown.ts), que el servidor repite (chart.reconstructed_candles) para
   *  quien no tiene navegador. El panel no la lee: la calcula él, con la misma regla. Un servidor
   *  de antes de la ronda 8 no la manda. */
  reconstructed_candles?: number[]
  /** Con `studies=`, los indicadores del panel en cada vela, por el nombre con que los copian
   *  Alt+C y ⧉ ("EMA 20", "BB 20 2.0 middle"; panel/studies.py): un valor por vela, null sin velas
   *  suficientes. Sin pedirlos, vacío. El panel no los lee: los calcula él (studiesOf), con la
   *  misma definición; un servidor de antes de la ronda 8 no los manda. */
  studies?: Record<string, (number | null)[]>
}

/** Una marca del run en `events` de /chart (docs/panel.md): dónde lo liquidaron (`liquidation`),
 *  dónde se paró el grid (`stop`) o su cierre al acabar los datos (`end`). `time`, la apertura de su
 *  vela, como la de los fills; `ts`, su instante en ms; `fills`, sus fills por su posición en
 *  fills.parquet (`fill`, el primero; null sin ninguno); `price`, el medio de sus fills o, en la
 *  liquidación, el suyo. Lo que el run no guardó llega null, nunca false. */
export interface ChartEvent {
  kind: 'liquidation' | 'stop' | 'end'
  time: number
  ts: number
  fills: number[]
  fill: number | null
  price: number | null
  /** La liquidación: si fue la backstop y si fue tras los fills de su barra. */
  backstop?: boolean | null
  after_fills?: boolean | null
  /** La liquidación de un grid: con el contrato de `summary` de /grid (null fuera de un grid). */
  liquidation_loss?: number | string | null
  forfeit?: number | string | null
  /** Por qué el forfeit no es un número (el `reason` de `summary`); null si lo es o fuera de un
   *  grid. */
  forfeit_reason?: string | null
  /** El stop: el código de STOP_REASONS y lo que va tras ": " (null sin él). */
  reason?: string | null
  detail?: string | null
  /** El stop: si es la parada del grid (true) o el cierre de una orden suya posterior (false).
   *  Lo decide el servidor, que sabe cuál es aunque falte la vela de la parada. */
  first?: boolean
}

/** El TPO de un run (/api/runs/{id}/tpo, panel/tpo.py): instantes en segundos UTC; las filas de
 *  cada perfil, desde la de abajo (0), cuyo precio es `base` × `row`. */
export interface TpoData {
  instrument: string
  /** La de `row`, como en ChartData. */
  quote_currency?: string
  period: 'day' | 'week' | 'month'
  /** El marco de las velas de que sale: siempre 30m. */
  source: string
  /** La apertura del primer periodo (el del primer instante del run: su perfil va entero) y el
   *  cierre de la vela de 30m que contiene el último instante, aunque no cuente si acaba después
   *  del run (entonces su perfil va cortado, `cut`). */
  first: number
  end: number
  profiles: {
    start: number
    end: number
    row: number
    base: number
    rows: number
    poc: number
    val: number
    vah: number
    open_row: number
    close_row: number
    slots: number
    /** Si el run acaba antes que su periodo: sus números también se quedan ahí. */
    cut: boolean
    /** Los tramos sin marca de los que cuentan, de su apertura al final del run: huecos del
     *  catálogo o velas de volumen 0. */
    missing: number
    marks: { slot: number[]; low: number[]; high: number[] }
    /** Las uniones que caen dentro (segundos UTC): vacía, un periodo solo; si no, un perfil
     *  juntado de esos periodos y los siguientes. */
    joined: number[]
    /** Las filas más baja y más alta de su Initial Balance (la primera hora; solo por días), o
     *  null. */
    ib: [number, number] | null
    /** Los tramos seguidos de filas con una sola marca (primera y última), de abajo arriba. */
    singles: [number, number][]
    /** Sus colas, vendedora (desde arriba) y compradora (desde abajo), o null. */
    tails: { sell: [number, number] | null; buy: [number, number] | null }
  }[]
  /** Los POC prolongados: los de los perfiles del run y los de antes que seguían desnudos al
   *  empezarlo, con la apertura de la vela que los pisa (`touched`; null, desnudos al acabar). */
  pocs: {
    start: number[]
    end: number[]
    price: number[]
    row: number[]
    touched: (number | null)[]
  }
  warnings: string[]
}

/** Una tabla del reparto de un grid (grid_pnl.CYCLE_COLUMNS y LOT_COLUMNS), por columnas: instantes
 *  en ms UTC; `entry_fill` y `exit_fill`, la posición de sus fills en fills.parquet (null en el
 *  `exit_fill` de un lote abierto). */
export type GridTable = Columns & {
  opened: number[]
  closed_at: (number | null)[]
  side: string[]
  quantity: number[]
  entry_px: number[]
  exit_px: (number | null)[]
  commissions: number[]
  net_pnl: (number | null)[]
  entry_fill: number[]
  exit_fill: (number | null)[]
}

/** Lo que dice el servidor de los totales de las tablas del grid (grid_pnl.summary): lo de la
 *  ficha más el estado del reparto. Una cifra que no se puede dar, "not available". */
export interface GridSummary {
  grid_profit: number | string
  inventory_pnl: number | string
  /** Solo si hubo liquidación, y siempre junto a `forfeit`. */
  liquidation_loss?: number | string | null
  /** Lo que la liquidación se quedó (>0) o devolvió (<0) además de cerrar a su precio; null si no
   *  se puede calcular, "not available" si el reparto no cuadra. Solo si hubo liquidación. */
  forfeit?: number | string | null
  grid_breakdown_check: string
  /** "ok", "does not add up" o "unchecked". */
  status: string
  /** Por qué no cuadra; null si cuadra. */
  reason: string | null
}

/** El reparto de un run de rejilla (/api/runs/{id}/grid). `cycles` y `lots`, null si el run no se
 *  deja repartir. */
export interface GridData {
  cycles: GridTable | null
  lots: (GridTable & { level: number[]; exit: string[] }) | null
  summary: GridSummary
}

/** El perfil de volumen ≈ de un run (/api/runs/{id}/volume-profile, panel/volprofile.py),
 *  estimado desde velas de 1m: instantes en segundos UTC; las filas de cada perfil, desde la de
 *  abajo (0), cuyo precio es `base` × `row`, con su volumen en BTC. */
export interface VolumeProfileData {
  instrument: string
  /** La de `row`, como en ChartData. */
  quote_currency?: string
  period: 'day' | 'week' | 'month'
  /** El marco de las velas de que sale: siempre 1m. */
  source: string
  /** La apertura del primer periodo (su perfil va entero) y el final de lo que cuenta del run. */
  first: number
  end: number
  profiles: {
    start: number
    end: number
    row: number
    /** Si la fila a mano era menor que el mínimo y subió a él. */
    raised: boolean
    base: number
    volumes: number[]
    poc: number
    val: number
    vah: number
    /** Si el run acaba antes que su periodo. */
    cut: boolean
    /** Los minutos sin vela de los que cuentan, de su apertura al final del run. */
    missing: number
    /** Las uniones que caen dentro, como en el TPO. */
    joined: number[]
  }[]
  /** Los POC prolongados, si se pidieron (vacíos si no), como los del TPO. */
  pocs: TpoData['pocs']
  warnings: string[]
}

/** Lo que una ficha reescrita con el esquema suma a su línea de qué es (`help`), como en help.ts
 *  (metric_help.py, `Block`): sus filas, de dos o de tres (con la categoría), como las de
 *  `HelpBlock`. Las aún sin reescribir los traen vacíos. */
export interface HelpParts {
  blocks: HelpBlock[]
  warn: string | null
  related: string | null
}

/** Qué es una métrica y cómo se enseña (src/cayiforge/backtest/metric_help.py). */
export interface MetricInfo extends HelpParts {
  group: string
  label: string
  help: string
  /** pct, usdc, price, ratio, times, int, days, minutes, btc, date, bool o text. */
  kind: string
  /** Con + delante si es positiva. */
  signed: boolean
  /** Término de src/cayiforge/panel/glossary.md, o null. */
  glossary: string | null
  unit: string
  /** Se enseña el valor por `scale` (100 en las fracciones que se ven en %). */
  scale: number
  /** null en fechas, sí/no y texto. */
  decimals: number | null
}

/** Qué significa un aviso del run o un valor con código (metric_help.py, Note). */
export interface Note extends HelpParts {
  label: string
  help: string
  glossary: string | null
}

/** Un aviso de run.json. Los runs anteriores a los códigos solo traen el texto. */
export type RunWarning = string | { code: string; text: string }

/** Un aviso sobre los datos, no ligado a un run (/api/warnings, freshness.py). */
export interface DataWarning {
  code: string
  text: string
  /** En español, sin decir cada cuánto se vuelve a mirar (eso lo sabe la interfaz). */
  help: string
}

/** El estado del servidor según el badge de Healthchecks.io (/api/server, health.py). */
export interface ServerStatus {
  status: 'up' | 'down' | 'unknown'
  text: string
  /** En español, sin decir cada cuánto se vuelve a mirar (eso lo sabe la interfaz). */
  help: string
}

export interface HelpData {
  /** En el orden en que se enseñan. */
  metrics: Record<string, MetricInfo>
  /** Por código de aviso. */
  warnings: Record<string, Note>
  /** Por métrica de texto, y dentro por el código con que empieza su valor. */
  values: Record<string, Record<string, Note>>
  /** Las filas de la sección Provenance de la ficha, en su orden. */
  provenance: Record<string, Note>
  /** La vista de pruebas: sus cifras, cada comprobación de freeze y el estado de una familia. */
  trials: Record<string, Note>
  /** {término: explicación} de src/cayiforge/panel/glossary.md. */
  glossary: Record<string, string>
}

/** Una comprobación de freeze (freeze.trial_checks y registry_checks): si no pasa, `text` es el
 *  motivo y qué hacer. */
export interface FreezeCheck {
  code: string
  passed: boolean
  text: string
}

/** Una prueba con su último resultado (panel/trialsview.py). */
export interface TrialRow {
  key: string
  run_id: string
  /** Si su directorio sigue en runs/: el registro sobrevive a un run borrado. */
  run_exists: boolean
  bar: string
  params: Record<string, unknown>
  status: string
  sharpe: number | null
  psr: number | null
  /** Con la M de los resultados. */
  dsr: number | null
  /** Con la M de congelar: la que decide. */
  dsr_at_freeze: number | null
  break_n: number | null
  break_n_text: string
  min_days: number | null
  min_days_text: string
  days: number
  skew: number | null
  kurtosis: number | null
  total_return: number | null
  /** Su congelada, si la hay: su id (su identidad, que no se repite) y su nombre. */
  frozen: { id: string; name: string } | null
  /** Las del registro y las suyas, en el orden en que freeze se niega. */
  checks: FreezeCheck[]
  freezable: boolean
  /** El comando que la congela, para copiarlo, si pasa todas. */
  command: string | null
  /** El DSR con N pruebas y la misma varianza; null sin Sharpe. */
  curve: { n: number[]; dsr: (number | null)[] } | null
}

/** Un papel: su id, cuándo se lanzó y qué corre (`strategy`, su ruta, como en `strategies`). */
export interface Paper {
  run_id: string
  launched_at: string
  strategy: string
  bar: string
}

export interface TrialFamily {
  name: string
  strategies: string[]
  bars: string[]
  m: number
  m_at_freeze: number
  m_all: number
  var_annual: number
  /** Con la M de congelar. */
  sr0_annual: number
  effective_n: number | null
  effective_n_missing: string | null
  without_result: { run_id: string; launched_at: string | null }[]
  /** Los papeles (el bot de papel) lanzados en la familia, por orden de lanzamiento: ya van dentro
   *  de `m`, `m_at_freeze` y `m_all`, nunca salen en `trials` ni en `without_result` y nunca se
   *  congelan (Pap-2 = b). Una familia solo con papeles lleva `strategies` y `bars` vacías. */
  papers: Paper[]
  planned: number
  failed: number
  warnings: string[]
  /** El run_id de la candidata: la de más DSR al congelar entre las que se pueden congelar. */
  best: string | null
  status: { code: 'can' | 'wait' | 'cannot' | 'frozen'; text: string }
  /** De mayor a menor Sharpe. */
  trials: TrialRow[]
}

/** Un intento anterior de una prueba, sellado dentro de la congelada que la intenta otra vez
 *  (Inc-10; backtest/attempts.py). Solo dos finales dejan congelar otra vez. */
export interface PreviousAttempt {
  id: string
  name: string
  run_id: string
  /** El sha256 de su .json y el commit de su `freeze`, de su evento en el registro. */
  frozen_sha256: string
  freeze_commit: string
  frozen_at: string
  /** `void`: sin veredicto por huecos, con las cifras de su ventana entera. `not_started`: no
   *  llegó a arrancar su incubación; lleva `idle_days`. */
  ended: 'void' | 'not_started'
  /** Los días desde que se congeló hasta el intento siguiente (solo `not_started`). */
  idle_days?: number
  start?: string
  end?: string
  verdict_at?: string
  /** El sha256 de la línea de su `void` en la cadena de la incubación. */
  verdict_line_sha256?: string
  total_return?: number
  max_drawdown?: number
  /** El de su run (`ok`, `liquidated`…). */
  status?: string
  /** Los minutos de su ventana entera (días · 1440) y, de ellos, los de hueco. */
  minutes?: number
  gap_minutes?: number
  max_gap_minutes?: number
  /** Los minutos de su ventana que no se ejecutaron: lo que un hueco pudo tapar. */
  gap_minutes_unexecuted?: number | null
  /** Los umbrales de su banda con que se juzgó (`windows`, `total_return_p5`…). */
  thresholds?: Record<string, number>
  reasons?: string[]
}

export interface FrozenConfig {
  /** Su identidad, la de su archivo (`<id>.json`): nunca se repite. */
  id: string
  /** El que se le dio al congelarla; puede repetirse tras `--recover`. Falta si no se lee. */
  name?: string
  file: string
  family?: string
  run_id?: string
  trial_key?: string
  frozen_at?: string
  bar?: string
  dsr_at_freeze?: number | null
  m_at_freeze?: number
  /** Con la M de congelar de hoy; null si su prueba ya no está en el registro. */
  dsr_today?: number | null
  m_today?: number | null
  /** Los intentos anteriores de su prueba, sellados dentro; vacía en un primer intento. */
  previous_attempts?: PreviousAttempt[]
  /** La frase que los resume ("2nd attempt · the 1st ended with no verdict (void) at -12.03%
   *  (…)"), o null en un primer intento. */
  attempts_text?: string | null
  /** Sin ningún evento `freeze` con su id: una huérfana, que nunca incuba. null si no se
   *  puede saber (otro registro, o uno cuyas comprobaciones fallan): por qué, en `unsure`. */
  orphan?: boolean | null
  unsure?: string | null
  /** El comando que recupera la huérfana, con su id entero; null si no lo es o no lo hay. */
  recover?: string | null
  /** Por qué una huérfana no tiene comando: su archivo no lleva id, o la ruta no se pega en un
   *  shell. */
  no_recover?: string | null
  /** Si el archivo no se puede leer. */
  error?: string
}

export interface TrialsData {
  /** Lo que falta por venir de un servidor anterior a esta página (withPapers): no lo manda la API. */
  notice?: string
  registry: {
    path: string
    exists: boolean
    /** Si es el común (trials/ del worktree principal): con otro, freeze se niega. */
    common: boolean
    problems: string[]
    checks: FreezeCheck[]
  }
  /** El checkout cuyo código corre el panel, si no es el principal (donde se congela); si no, null. */
  checkout: string | null
  /** El listón del DSR para incubar. */
  bar: number
  m_all: number
  families: TrialFamily[]
  frozen: FrozenConfig[]
}

/** Un rango del catálogo, de la apertura de la primera vela (o el primer pago) al cierre de la
 *  última, en ISO UTC. */
export interface CatalogSpan {
  first: string
  last: string
}

/** Lo que hay en el catálogo (/api/data, panel/catalogview.py). */
export interface CatalogData {
  read_at: string
  instruments: {
    id: string
    timeframes: (CatalogSpan & { tf: string })[]
    funding: CatalogSpan | null
    /** Lo que no se pudo leer bien de una serie (`series`: su marco o 'funding'): que falla, o que
     *  está a medias de una escritura. El resto del instrumento se ve. */
    problems: { series: string; text: string }[]
  }[]
  /** El cierre de la última vela de 1m de Hyperliquid, o null si no hay. */
  hyperliquid_1m_last: string | null
  /** Lo que impidió leerlo entero, o null. */
  error: string | null
}

/** Una respuesta de error de la API, con su código (413: demasiadas velas para ese marco). */
export class ApiError extends Error {
  readonly status: number
  // El campo, aparte y no en el parámetro: así node puede cargar este módulo en las pruebas.
  constructor(status: number, detail: string) {
    super(detail)
    this.status = status
  }
}

/** Pide `path`; con `signal`, la petición se puede abortar (fetch lanza un AbortError). */
async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(path, { signal })
  if (!res.ok) {
    const detail = await res.json().then(
      (b) => b.detail,
      () => res.statusText,
    )
    throw new ApiError(res.status, `${path}: ${detail}`)
  }
  return res.json() as Promise<T>
}

export const getHelp = () => get<HelpData>('/api/help')
/** Lo que hay en el catálogo, para la página Data (panel/catalogview.py). */
export const getCatalog = () => get<CatalogData>('/api/data')
export const getDataWarnings = () => get<DataWarning[]>('/api/warnings')
/** Lo que se espera a /api/server: el panel no tarda más de 3 s en pedir el badge (health.py). */
const SERVER_TIMEOUT_MS = 10 * 1000
/** null sin badge configurado. Lanza un TimeoutError si el panel no responde a tiempo. */
export const getServer = () =>
  get<ServerStatus | null>('/api/server', AbortSignal.timeout(SERVER_TIMEOUT_MS))
export const listRuns = () => get<RunRow[]>('/api/runs')
/** El registro de pruebas, con sus papeles aunque el servidor sea anterior a ellos (withPapers). */
export const getTrials = () => get<TrialsData>('/api/trials').then(withPapers)
export const getRun = (id: string, signal?: AbortSignal) =>
  get<RunDetail>(`/api/runs/${encodeURIComponent(id)}`, signal)
const joinsQuery = (joins: readonly number[]) => (joins.length ? `&joins=${joinsParam(joins)}` : '')
/** El TPO del run `id` por `period`, con la fila `row` en $ (null: la de cada perfil), los
 *  perfiles unidos por `joins` y las colas de `tailRows` filas o más. */
export const getTpo = (
  id: string,
  period: string,
  row: number | null,
  joins: readonly number[],
  tailRows: number,
  signal?: AbortSignal,
) =>
  get<TpoData>(
    `/api/runs/${encodeURIComponent(id)}/tpo?period=${period}${row === null ? '' : `&row=${row}`}` +
      `${joinsQuery(joins)}&tail_rows=${tailRows}`,
    signal,
  )
/** El reparto del grid del run `id`; null si no es de rejilla. */
export const getGrid = (id: string) =>
  get<GridData | null>(`/api/runs/${encodeURIComponent(id)}/grid`)
/** Una tabla del run, entera y por columnas (trades, fills…). */
export const getTable = (id: string, name: string) =>
  get<Columns>(`/api/runs/${encodeURIComponent(id)}/tables/${encodeURIComponent(name)}`)
export const getVolumeProfile = (
  id: string,
  period: string,
  row: number | null,
  pocs: boolean,
  joins: readonly number[],
  signal?: AbortSignal,
) =>
  get<VolumeProfileData>(
    `/api/runs/${encodeURIComponent(id)}/volume-profile?period=${period}` +
      `${row === null ? '' : `&row=${row}`}${pocs ? '&pocs=true' : ''}${joinsQuery(joins)}`,
    signal,
  )
export const getChart = (id: string, tf: Timeframe, series: string[], signal?: AbortSignal) =>
  get<ChartData>(
    `/api/runs/${encodeURIComponent(id)}/chart?tf=${tf}&series=${series.join(',')}`,
    signal,
  )
