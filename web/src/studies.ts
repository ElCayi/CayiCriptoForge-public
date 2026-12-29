// Los indicadores de los gráficos de precio: lo que se elige de ellos (StudySettings: cuáles se ven
// y sus parámetros), lo que eso da (StudiesConfig: con qué colores y dónde) y sus valores en las
// velas que se ven. Datos y nada más, sin DOM: las cuentas, en indicators.ts; lo que se elige,
// guardado, en studyoptions.ts, y sus controles en la leyenda, en studylegend.ts; el dibujo, en
// charts/.

import type { Candle } from './charts'
import { formatNumber, NO_QUOTE } from './format'
import { bollinger, ema, percentB } from './indicators'
import { COLORS, type StudyColor, translucent, VOLUME_BARS, type VolumeColor } from './theme'
import { rowsText, type TpoPeriodSetting, type TpoShown, tpoLevels } from './tpo'
import { type VolumeShown, volumeRowsText } from './vprofile'

/** Cada indicador que se pone, se oculta y se quita por separado, con su fila en la leyenda (las
 *  dos EMA van juntas). En el orden en que se añadieron: el TPO, el perfil de volumen, las dos
 *  líneas del run, su precio medio de entrada y su precio de liquidación, y las marcas del run
 *  (ronda 18), que no se quitan: solo se ocultan (Mk-ojo-a). */
export const STUDY_IDS = [
  'ema',
  'bollinger',
  'percentB',
  'volume',
  'tpo',
  'vprofile',
  'avgPx',
  'liqPrice',
  'marks',
] as const
export type StudyId = (typeof STUDY_IDS)[number]

/** Qué indicadores lleva cada gráfico de precio. */
export interface StudiesConfig {
  /** Medias exponenciales del cierre: de cuántas velas, su color y su grosor en píxeles. */
  emas: { length: number; color: string; width: number }[]
  /** Bandas de Bollinger del cierre: de cuántas velas y cuántas desviaciones; el color de sus tres
   *  líneas y el del relleno entre las bandas (null: sin relleno). Null: sin bandas. */
  bollinger: { length: number; mult: number; color: string; fill: string | null } | null
  /** El %B de unas bandas de Bollinger (de cuántas velas y cuántas desviaciones), en su color y en
   *  su propio panel bajo el precio. Null: sin él. */
  percentB: { length: number; mult: number; color: string } | null
  /** El volumen de cada vela, en su propio panel bajo el precio: el color de sus barras de subida
   *  y de bajada, y sus medias exponenciales (de cuántas velas, su color y su grosor), encima.
   *  Null: sin él. */
  volume: {
    up: string
    down: string
    emas: { length: number; color: string; width: number }[]
  } | null
  /** El TPO sobre el precio: su periodo (Auto, el del marco), su fila en la moneda de cotización
   *  del instrumento (null: la de cada perfil, de su apertura), si se prolongan sus POC hasta que
   *  una vela los pisa, si se pintan su IB, sus single prints y sus colas, y cuántas filas hacen
   *  una cola. Null: sin él. */
  tpo: {
    period: TpoPeriodSetting
    row: number | null
    naked: boolean
    ib: boolean
    singles: boolean
    tails: boolean
    tailRows: number
  } | null
  /** El perfil de volumen ≈ sobre el precio: su periodo (Auto, el del marco), su fila (como la del
   *  TPO; null: la de cada perfil; con el mínimo, también a mano) y si se prolongan sus POC. Null:
   *  sin él. */
  vprofile: { period: TpoPeriodSetting; row: number | null; pocs: boolean } | null
  /** Las líneas del run sobre el precio: su precio medio de entrada (`avg_px`) y su precio de
   *  liquidación (`liq_price`), si el run las tiene (RunLines). */
  avgPx: boolean
  liqPrice: boolean
  /** Las marcas del run (marks.ts): siempre puestas; su 👁 las oculta. */
  marks: boolean
  /** Los que están pero ocultos (👁): se calculan y siguen en la leyenda, sin dibujarse. */
  hidden: StudyId[]
}

/** Lo que se elige de los indicadores en la leyenda: cuáles se ven y sus parámetros. El %B tiene
 *  los suyos: si no son los de la Bollinger, su 0 y su 1 no son las bandas que se ven. */
export interface StudySettings {
  ema: boolean
  /** Las velas de las dos medias y sus colores, en el mismo orden. */
  emaLengths: [number, number]
  emaColors: [StudyColor, StudyColor]
  bollinger: boolean
  bollingerLength: number
  bollingerMult: number
  /** El de sus tres líneas; su relleno, el mismo y tenue. */
  bollingerColor: StudyColor
  percentB: boolean
  percentBLength: number
  percentBMult: number
  percentBColor: StudyColor
  volume: boolean
  /** Las dos medias del volumen: si están, sus velas y sus colores, en el mismo orden. */
  volumeEmas: [boolean, boolean]
  volumeEmaLengths: [number, number]
  volumeEmaColors: [StudyColor, StudyColor]
  /** Los de sus barras de subida y de bajada. */
  volumeColors: [VolumeColor, VolumeColor]
  tpo: boolean
  tpoPeriod: TpoPeriodSetting
  /** La fila en $, fijada a mano; 0, la de cada perfil (Fila-a). */
  tpoRow: number
  /** Si se prolongan sus POC hasta que una vela los pisa (los desnudos, hasta el borde). */
  tpoNaked: boolean
  /** Si se pintan el Initial Balance (solo en los perfiles de día), los single prints y las colas
   *  (ronda 3c): apagados de fábrica. */
  tpoIb: boolean
  tpoSingles: boolean
  tpoTails: boolean
  /** Cuántos single prints seguidos, pegados al máximo o al mínimo, hacen una cola. */
  tpoTailRows: number
  vprofile: boolean
  vprofilePeriod: TpoPeriodSetting
  /** La fila en $, fijada a mano; 0, la de cada perfil. Con el mínimo de 5 bp, también a mano. */
  vprofileRow: number
  /** Si se prolongan sus POC (≈, Mag-a). */
  vprofilePocs: boolean
  avgPx: boolean
  liqPrice: boolean
  marks: boolean
  /** Los ocultos (👁), de los que están. */
  hidden: Record<StudyId, boolean>
}

/** Los de fábrica: EMA 20 y 50 en lima y violeta, Bollinger 20 2.0 y %B 20 2.0
 *  en azul claro, y el volumen, en los colores de las velas a medio tono y con sus EMA 5 y 10, como
 *  las MA(5) y MA(10) de Binance, en amarillo y rosa y de 1 px (Col-2,
 *  Cayi, 2026-11-26; antes, lima y rosa). El violeta no: sobre la barra de bajada no llega a 3:1
 *  (contrast.test.mjs). El TPO, quitado, y al ponerlo, en Auto,
 *  con la fila de cada perfil y sus POC prolongados. El perfil de volumen,
 *  quitado, y al ponerlo, en Auto, con la fila de cada perfil y sin sus POC prolongados, que son
 *  aproximados. El IB, los single prints y las colas del TPO, apagados,
 *  y las colas, de 5 filas o más: con la fila fina, una de 2 sale casi todos los días (ronda 3c).
 *  Las líneas del run, el precio medio de entrada puesto y el de liquidación quitado (Ls-2-b, Cayi,
 *  2026-11-24: el medio queda a un 0,3-1,3 % del precio y se ve siempre; el de liquidación casi
 *  nunca entra en la vista salvo a 20x). Las marcas, a la vista (Mk-ojo-a2). */
export const DEFAULT_SETTINGS: StudySettings = {
  ema: true,
  emaLengths: [20, 50],
  emaColors: ['lime', 'violet'],
  bollinger: true,
  bollingerLength: 20,
  bollingerMult: 2,
  bollingerColor: 'sky',
  percentB: true,
  percentBLength: 20,
  percentBMult: 2,
  percentBColor: 'sky',
  volume: true,
  volumeEmas: [true, true],
  volumeEmaLengths: [5, 10],
  volumeEmaColors: ['yellow', 'pink'],
  volumeColors: ['up', 'down'],
  tpo: false,
  tpoPeriod: 'auto',
  tpoRow: 0,
  tpoNaked: true,
  tpoIb: false,
  tpoSingles: false,
  tpoTails: false,
  tpoTailRows: 5,
  vprofile: false,
  vprofilePeriod: 'auto',
  vprofileRow: 0,
  vprofilePocs: false,
  avgPx: true,
  liqPrice: false,
  marks: true,
  hidden: {
    ema: false,
    bollinger: false,
    percentB: false,
    volume: false,
    tpo: false,
    vprofile: false,
    avgPx: false,
    liqPrice: false,
    marks: false,
  },
}

/** Las velas de una media o de unas bandas: de 2 (con 1, la EMA es el cierre y las bandas se
 *  cierran) a 300. Tope: la API manda hasta 1000 cierres previos al run para calentarlas
 *  (`warmup`, docs/panel.md), y una EMA 300 llega a la primera vela del run con su semilla al
 *  1 % ((1 − 2/301)^700); una mayor empezaría el run aún fría. */
export const LENGTH_RANGE = { min: 2, max: 300, step: 1 }
/** Las desviaciones de las bandas: de 0.5 a 5.0, con un decimal (lo habitual, de 1.5 a 3). */
export const MULT_RANGE = { min: 0.5, max: 5, step: 0.1 }

/** La fila del TPO fijada a mano, entera, en la moneda de cotización: 0 es la de cada perfil (de
 *  su apertura); hasta 10.000, el tope de la API. */
export const TPO_ROW_RANGE = { min: 0, max: 10_000, step: 1 }
/** Cuántas filas hacen una cola del TPO: de 1 a 50, el rango de la API. */
export const TAIL_ROWS_RANGE = { min: 1, max: 50, step: 1 }

/** La opacidad del relleno de las bandas: tenue, para que las velas se lean encima. */
export const BOLLINGER_FILL_ALPHA = 0.08

/** Lo que dan `settings`: lo apagado no está, y cada uno con su color de theme.ts; lo oculto,
 *  apuntado si está. */
export function configOf(settings: StudySettings): StudiesConfig {
  const bandsColor = COLORS[settings.bollingerColor]
  return {
    emas: settings.ema
      ? settings.emaLengths.map((length, i) => ({
          length,
          color: COLORS[settings.emaColors[i]],
          width: 1,
        }))
      : [],
    bollinger: settings.bollinger
      ? {
          length: settings.bollingerLength,
          mult: settings.bollingerMult,
          color: bandsColor,
          fill: translucent(bandsColor, BOLLINGER_FILL_ALPHA),
        }
      : null,
    percentB: settings.percentB
      ? {
          length: settings.percentBLength,
          mult: settings.percentBMult,
          color: COLORS[settings.percentBColor],
        }
      : null,
    volume: settings.volume
      ? {
          up: VOLUME_BARS[settings.volumeColors[0]],
          down: VOLUME_BARS[settings.volumeColors[1]],
          emas: settings.volumeEmaLengths.flatMap((length, i) =>
            settings.volumeEmas[i]
              ? [{ length, color: COLORS[settings.volumeEmaColors[i]], width: 1 }]
              : [],
          ),
        }
      : null,
    tpo: settings.tpo
      ? {
          period: settings.tpoPeriod,
          row: settings.tpoRow > 0 ? settings.tpoRow : null,
          naked: settings.tpoNaked,
          ib: settings.tpoIb,
          singles: settings.tpoSingles,
          tails: settings.tpoTails,
          tailRows: settings.tpoTailRows,
        }
      : null,
    vprofile: settings.vprofile
      ? {
          period: settings.vprofilePeriod,
          row: settings.vprofileRow > 0 ? settings.vprofileRow : null,
          pocs: settings.vprofilePocs,
        }
      : null,
    avgPx: settings.avgPx,
    liqPrice: settings.liqPrice,
    marks: settings.marks,
    hidden: STUDY_IDS.filter((id) => settings[id] && settings.hidden[id]),
  }
}

/** Los de fábrica, ya resueltos. */
export const STUDIES: StudiesConfig = configOf(DEFAULT_SETTINGS)

/** Un indicador ya calculado: de cuál es (las dos EMA, del mismo) y si está oculto; su nombre en
 *  la leyenda ("EMA 20", "BB 20 2.0") y en lo que se copia (`copied`: "Volume EMA 5"; null, no se
 *  copia: el volumen ya va con la vela), su color y grosor, y sus líneas, cada una con su nombre
 *  (vacío si es la única) y un valor por vela (null: aún sin él). Con `fill`, el relleno de su
 *  color entre los valores de `upper` y los de `lower` (los de dos de sus líneas). `pane`: dónde
 *  se pintan, sobre el precio ('price'), en el panel del volumen ('volume': sus barras y sus
 *  medias) o en el del oscilador, debajo ('below', con rayas de referencia en `levels`). */
export interface Study {
  id: StudyId
  hidden: boolean
  label: string
  copied: string | null
  color: string
  width: number
  lines: { name: string; values: (number | null)[] }[]
  fill: { color: string; upper: (number | null)[]; lower: (number | null)[] } | null
  /** 'legend': solo en la leyenda; lo pinta otro (el TPO y el perfil de volumen, sus primitivas). */
  pane: 'price' | 'volume' | 'below' | 'legend'
  levels: number[]
  /** En escalera: el valor cambia a saltos (las líneas del run), y una diagonal entre dos velas
   *  dibujaría un valor que no hubo. Cortada antes de cada vela de `breaks`. */
  steps?: boolean
  breaks?: number[]
  /** Lo que escribe la leyenda en la vela `i` (sin ella, ninguna), si no es solo el valor, y lo
   *  más ancho que puede escribir (las líneas del run: el valor con su distancia al cierre, o
   *  por qué no hay). */
  shown?: { at(i: number | undefined): string; widest: string }
  /** Lo que copia (Alt+C) en la vela `i`, si no es solo el valor (o vacío sin él): las líneas del
   *  run, que con posición y sin precio de liquidación dicen por qué (NO_LIQUIDATION). */
  copiedAt?(i: number): string
}

/** Las columnas de la curva del run que se pintan como líneas sobre el precio, cada una con un
 *  valor por vela, al cierre (null: sin él); `position`, la posición de cada vela, para decir por
 *  qué falta un valor. Null la que el run no tiene: los runs de antes del 2026-11-07 no guardan
 *  `liq_price`. */
export interface RunLines {
  avgPx: (number | null)[] | null
  liqPrice: (number | null)[] | null
  position: (number | null)[] | null
}

/** Las dos líneas del run, por su id en STUDY_IDS. */
const RUN_LINE_IDS = ['avgPx', 'liqPrice'] as const
type RunLineId = (typeof RUN_LINE_IDS)[number]

/** Las columnas de equity.parquet que se piden para RunLines, por su nombre en él. */
export const RUN_LINE_COLUMNS = { avgPx: 'avg_px', liqPrice: 'liq_price', position: 'position' }

/** Un run sin ninguna (o mientras no llega). */
export const NO_RUN_LINES: RunLines = { avgPx: null, liqPrice: null, position: null }

/** Las líneas del run que se pueden poner con `lines`: las que tiene. */
export const offeredRunLines = (lines: RunLines): StudyId[] =>
  RUN_LINE_IDS.filter((id) => lines[id] !== null)

/** Lo de antes del run con que se calientan los indicadores: los cierres y los volúmenes de esas
 *  velas, en su orden y uno por vela (el `warmup` de /chart). */
export interface Warmup {
  close: number[]
  volume: number[]
}

/** Las rayas de referencia del %B en su panel: las bandas baja y alta, y la media. */
export const PERCENT_B_LEVELS = [0, 0.5, 1]

/** "20 2.0": los parámetros de unas bandas como los escribe la leyenda. */
const bandParams = (length: number, mult: number) =>
  `${length} ${Number.isInteger(mult) ? mult.toFixed(1) : mult}`

/** Los indicadores de `config` sobre `candles`, en su orden: las medias, las bandas, el volumen
 *  (sus barras, con el de cada vela, y sus medias), el %B, el TPO, el perfil de volumen y las
 *  líneas del run, con un valor por vela. Se calculan desde los cierres y los volúmenes de
 *  `warmup`, las velas de antes (que no se pintan): así la primera vela ya los tiene. Las medias
 *  del volumen, con la misma `ema` que las del cierre. El TPO no se calcula aquí: sale de `tpo`, lo
 *  que mandó la API, y sin él aún no tiene fila; el perfil de volumen, igual, de `vprofile`, y las
 *  líneas del run, de `runLines`, las columnas de su curva (sin ellas, no salen). */
export function studiesOf(
  candles: Candle[],
  config: StudiesConfig,
  warmup: Warmup = { close: [], volume: [] },
  tpo: TpoShown | null = null,
  vprofile: VolumeShown | null = null,
  runLines: RunLines = NO_RUN_LINES,
): Study[] {
  const closes = [...warmup.close, ...candles.map((c) => c.close)]
  /** Lo de las velas, sin lo del calentamiento: el de los cierres, o el de los volúmenes en las
   *  medias del volumen (cada serie, con el suyo). */
  const own = <T>(values: T[]) => values.slice(warmup.close.length)
  const ownVolume = <T>(values: T[]) => values.slice(warmup.volume.length)
  const hidden = (id: StudyId) => config.hidden.includes(id)
  const studies: Study[] = config.emas.map(({ length, color, width }) => ({
    id: 'ema',
    hidden: hidden('ema'),
    label: `EMA ${length}`,
    copied: `EMA ${length}`,
    color,
    width,
    lines: [{ name: '', values: own(ema(closes, length)) }],
    fill: null,
    pane: 'price',
    levels: [],
  }))
  const bb = config.bollinger
  const bands = bb && bollinger(closes, bb.length, bb.mult)
  if (bb && bands) {
    const [middle, upper, lower] = [bands.middle, bands.upper, bands.lower].map(own)
    studies.push({
      id: 'bollinger',
      hidden: hidden('bollinger'),
      label: `BB ${bandParams(bb.length, bb.mult)}`,
      copied: `BB ${bandParams(bb.length, bb.mult)}`,
      color: bb.color,
      width: 1,
      lines: [
        { name: 'middle', values: middle },
        { name: 'upper', values: upper },
        { name: 'lower', values: lower },
      ],
      fill: bb.fill === null ? null : { color: bb.fill, upper, lower },
      pane: 'price',
      levels: [],
    })
  }
  const vol = config.volume
  if (vol) {
    const volumes = [...warmup.volume, ...candles.map((c) => c.volume)]
    const base = { id: 'volume' as const, hidden: hidden('volume'), fill: null, levels: [] }
    studies.push(
      {
        ...base,
        label: 'Volume',
        copied: null,
        color: COLORS.text,
        width: 1,
        lines: [{ name: '', values: candles.map((c) => c.volume) }],
        pane: 'volume',
      },
      ...vol.emas.map(
        ({ length, color, width }): Study => ({
          ...base,
          label: `EMA ${length}`,
          copied: `Volume EMA ${length}`,
          color,
          width,
          lines: [{ name: '', values: ownVolume(ema(volumes, length)) }],
          pane: 'volume',
        }),
      ),
    )
  }
  const pb = config.percentB
  if (pb) {
    // Las bandas de la Bollinger, si están y tienen sus mismos parámetros; si no, percentB
    // calcula las suyas.
    const same = bb && bands && bb.length === pb.length && bb.mult === pb.mult ? bands : undefined
    studies.push({
      id: 'percentB',
      hidden: hidden('percentB'),
      label: `%B ${bandParams(pb.length, pb.mult)}`,
      copied: `%B ${bandParams(pb.length, pb.mult)}`,
      color: pb.color,
      width: 1,
      lines: [{ name: '', values: own(percentB(closes, pb.length, pb.mult, same)) }],
      fill: null,
      pane: 'below',
      levels: PERCENT_B_LEVELS,
    })
  }
  if (config.tpo) studies.push(...tpoStudies(candles, tpo ?? NO_TPO, hidden('tpo')))
  if (config.vprofile)
    studies.push(...volumeProfileStudies(candles, vprofile ?? NO_VOLUME, hidden('vprofile')))
  for (const id of RUN_LINE_IDS) {
    const values = runLines[id]
    if (config[id] && values) studies.push(runLineStudy(id, candles, values, runLines, hidden(id)))
  }
  return studies
}

/** Las velas en que la posición cambia de lado respecto a la anterior, de largo a corto o al revés
 *  sin pasar por plana: ahí se cortan las líneas del run (gappedPoints). */
export function sideChanges(position: (number | null)[] | null): number[] {
  const out: number[] = []
  for (const [i, p] of (position ?? []).entries()) {
    const before = i > 0 ? position?.[i - 1] : null
    if (p && before && Math.sign(p) !== Math.sign(before)) out.push(i)
  }
  return out
}

/** Cómo se llaman en la leyenda y en lo que se copia (Ls-1-a, Cayi, 2026-11-24: nunca
 *  "Break-even"), y su color de theme.ts. */
export const RUN_LINES = {
  avgPx: { label: 'Entry price (avg)', color: COLORS.avgPx },
  liqPrice: { label: 'Liq. price', color: COLORS.liqPrice },
} as const

/** Lo que dice la leyenda de "Liq. price" con posición y sin valor: el simulador no da precio
 *  (`margin_call_price`, backtest/venue.py), porque ninguno positivo la liquida (d4e2, en cross y a
 *  casi 1x). */
export const NO_LIQUIDATION = 'none (no positive price liquidates)'

/** Cómo se escriben en la leyenda el valor de una línea del run y su distancia al cierre. */
const PRICE_SPEC = { unit: '', scale: 1, decimals: 2 }
const DISTANCE = { unit: '%', scale: 100, decimals: 1 }

/** La línea `id` del run, con sus `values` al cierre de cada vela de `candles`: en escalera, y en
 *  la leyenda con su distancia al cierre de esa vela ("38,943.44 (-32.7%)"), aunque la línea quede
 *  fuera de la vista. Sin valor, "—" sin posición y, con ella, NO_LIQUIDATION. */
function runLineStudy(
  id: RunLineId,
  candles: Candle[],
  values: (number | null)[],
  lines: RunLines,
  hidden: boolean,
): Study {
  const { label, color } = RUN_LINES[id]
  /** Por qué no hay valor en la vela `i`: con posición, ningún precio la liquida; si no, null. */
  const missing = (i: number) => (id === 'liqPrice' && lines.position?.[i] ? NO_LIQUIDATION : null)
  const at = (i: number | undefined) => {
    const value = i === undefined ? null : (values[i] ?? null)
    const close = i === undefined ? undefined : candles[i]?.close
    if (value !== null && close)
      return `${formatNumber(value, PRICE_SPEC)} (${formatNumber(value / close - 1, DISTANCE, true)})`
    return (i !== undefined && missing(i)) || '—'
  }
  // Lo más ancho que puede escribir: el mayor valor con la mayor distancia, o lo de sin valor.
  let [widest, farthest, unpriced] = [0, 0, false]
  for (const [i, v] of values.entries()) {
    const close = candles[i]?.close
    if (v !== null && close) {
      widest = Math.max(widest, v)
      farthest = Math.max(farthest, Math.abs(v / close - 1))
    } else unpriced ||= missing(i) !== null
  }
  const priced = `${formatNumber(widest, PRICE_SPEC)} (${formatNumber(-farthest, DISTANCE)})`
  return {
    id,
    hidden,
    label,
    copied: label,
    color,
    width: 1,
    lines: [{ name: '', values }],
    fill: null,
    pane: 'price',
    levels: [],
    steps: true,
    breaks: sideChanges(lines.position),
    shown: {
      at,
      widest: unpriced && NO_LIQUIDATION.length > priced.length ? NO_LIQUIDATION : priced,
    },
    copiedAt: (i) => String(values[i] ?? missing(i) ?? ''),
  }
}

/** La fila "Marks" de la leyenda: con su 👁, que oculta las pastillas,
 *  la raya de la parada, el texto del fin de datos y el contorno de la liquidación. Solo si el run
 *  tiene alguna marca en las velas de este marco (`kinds`, sus nombres en orden: lo que dice). */
export function marksStudy(kinds: string[], config: StudiesConfig): Study[] {
  if (!config.marks || !kinds.length) return []
  const text = kinds.join(' · ')
  return [
    {
      id: 'marks',
      hidden: config.hidden.includes('marks'),
      label: 'Marks',
      copied: null,
      color: COLORS.muted,
      width: 1,
      lines: [],
      fill: null,
      pane: 'legend',
      levels: [],
      shown: { at: () => text, widest: text },
    },
  ]
}

/** El TPO mientras llega de la API (o si no llega): sin perfiles, su fila de la leyenda sin
 *  valores, para poder quitarlo o cambiarlo. */
const NO_TPO: TpoShown = {
  key: '',
  period: 'day',
  profiles: [],
  gaps: [],
  pocs: [],
  rows: [],
  quote: NO_QUOTE,
  warnings: [],
}

/** Las filas del TPO en la leyenda: "TPO 30m · row 20 USDT · POC" y "VA", con el POC y la Value Area
 *  del perfil de cada vela de `candles`, en grises: el del POC, el suyo, y la VA en el de los
 *  textos tenues (el de sus bordes no se lee como texto a 5000 K); "row 10–20 $" si a la vista hay
 *  perfiles con filas distintas. Alt+C los copia como "TPO POC" y "TPO VA low/high". */
export function tpoStudies(candles: Candle[], tpo: TpoShown, hidden: boolean): Study[] {
  const row = tpo.rows.length ? ` · row ${rowsText(tpo.rows, tpo.quote)}` : ''
  return levelStudies('tpo', tpoLevels(candles, tpo.profiles), hidden, {
    label: `TPO 30m${row}`,
    copied: 'TPO',
    color: COLORS.tpoPoc,
  })
}

/** Las dos filas de la leyenda de un perfil (del TPO o de volumen), con los `levels` de cada vela:
 *  "<label> · POC", en el color de su POC, y "VA", en el de los textos tenues. Alt+C las copia
 *  como "<copied> POC" y "<copied> VA low/high". */
function levelStudies(
  id: 'tpo' | 'vprofile',
  levels: ReturnType<typeof tpoLevels>,
  hidden: boolean,
  names: { label: string; copied: string; color: string },
): Study[] {
  const base = { id, hidden, width: 1, fill: null, pane: 'legend' as const, levels: [] }
  return [
    {
      ...base,
      label: `${names.label} · POC`,
      copied: `${names.copied} POC`,
      color: names.color,
      lines: [{ name: '', values: levels.poc }],
    },
    {
      ...base,
      label: 'VA',
      copied: `${names.copied} VA`,
      color: COLORS.muted,
      lines: [
        { name: 'low', values: levels.low },
        { name: 'high', values: levels.high },
      ],
    },
  ]
}

/** El perfil de volumen mientras llega de la API (o si no llega), como NO_TPO. */
const NO_VOLUME: VolumeShown = { ...NO_TPO, profiles: [], raised: [] }

/** Las filas del perfil de volumen en la leyenda: "Volume profile ≈ from 1m candles · row 50 USDT ·
 *  POC" y "VA", con el POC y la Value Area del perfil de cada vela, el POC en su magenta y la VA en
 *  el de los textos tenues; "(min)" si el mínimo subió la fila a mano. Alt+C los copia como
 *  "Volume profile POC" y "Volume profile VA low/high". */
export function volumeProfileStudies(
  candles: Candle[],
  shown: VolumeShown,
  hidden: boolean,
): Study[] {
  const row = shown.rows.length
    ? ` · row ${volumeRowsText(shown.rows, shown.raised, shown.quote)}`
    : ''
  return levelStudies('vprofile', tpoLevels(candles, shown.profiles), hidden, {
    label: `${VOLUME_PROFILE_LABEL}${row}`,
    copied: 'Volume profile',
    color: COLORS.vprofilePoc,
  })
}

/** Cómo empieza su fila en la leyenda: es una estimación. */
export const VOLUME_PROFILE_LABEL = 'Volume profile ≈ from 1m candles'

/** Las medias del volumen de `studies` (las de studiesOf), sin sus barras, que van primero. */
export const volumeEmaStudies = (studies: Study[]): Study[] =>
  studies.filter((s) => s.pane === 'volume').slice(1)

/** Una fila de la leyenda: un indicador que está, con sus controles. `studies`, lo que escribe
 *  (las dos EMA, juntas; el volumen, sus barras y sus medias). */
export interface LegendEntry {
  id: StudyId
  hidden: boolean
  studies: Study[]
}

/** Las filas de la leyenda de `studies` (calculados con `config`), en el orden de STUDY_IDS: una
 *  por indicador que está, también los ocultos; lo quitado no tiene fila. */
export function legendEntries(studies: Study[], config: StudiesConfig): LegendEntry[] {
  return STUDY_IDS.flatMap((id) => {
    const own = studies.filter((s) => s.id === id)
    if (own.length === 0) return []
    return [{ id, hidden: config.hidden.includes(id), studies: own }]
  })
}

/** El nombre con que se copia una línea de un indicador: el del indicador (`copied`) y, si tiene
 *  varias, el de la línea ("BB 20 2.0 middle"; la única, sin nombre: "EMA 20"). Es el mismo que da
 *  `studies=` de /chart (panel/studies.py), y la prueba de paridad lo compara. */
export const copiedName = (copied: string, line: string): string =>
  line ? `${copied} ${line}` : copied

/** Una línea que se copia de un indicador: su nombre (copiedName), en qué va (`unit`: la moneda de
 *  cotización, los de precio; BTC, las medias del volumen; nada, el %B) y su valor en la vela `i`. */
export interface CopiedColumn {
  name: string
  unit: 'quote' | 'base' | null
  /** El número (null en el calentamiento) o, en las líneas del run, su texto (`copiedAt`). */
  at(i: number): number | string | null
}

/** Las líneas que se copian de los indicadores de `studies` que se ven (Alt+C, Shift+clic y el ⧉
 *  de un Chart), en su orden, salvo lo que ya va con la vela (las barras del volumen). Una que se
 *  llama igual que otra anterior (las dos EMA de 20 velas) es la misma: va una vez, como en
 *  `studies=` de /chart. */
export function copiedColumns(studies: Study[]): CopiedColumn[] {
  const unitOf = (pane: Study['pane']) =>
    pane === 'volume' ? ('base' as const) : pane === 'below' ? null : ('quote' as const)
  const all = studies.flatMap(({ hidden, copied, lines, copiedAt, pane }) =>
    hidden || copied === null
      ? []
      : lines.map(({ name, values }) => ({
          name: copiedName(copied, name),
          unit: unitOf(pane),
          at: (i: number) => (copiedAt ? copiedAt(i) : (values[i] ?? null)),
        })),
  )
  return all.filter((c, k) => all.findIndex((other) => other.name === c.name) === k)
}

/** Lo que copia Alt+C de los indicadores de `studies` que se ven, en la vela `i`: una línea por
 *  cada una de copiedColumns, "BB 20 2.0 middle: 63427.48" (vacío en el calentamiento). */
export function copiedLines(studies: Study[], i: number): string[] {
  return copiedColumns(studies).map(({ name, at }) => `${name}: ${at(i) ?? ''}`)
}
