// Los controles de los indicadores (StudyControl): si están, si están ocultos, sus parámetros y sus
// colores, guardados en el navegador (prefs.ts). Los usa su fila en la leyenda (👁, ⚙ y ✕,
// studylegend.ts) y "ƒx Indicators" de la fila de la sección, para volver a ponerlo. Lo que está
// puesto ahora lo da `liveStudies`, el único sitio del que salen; los gráficos de precio se enteran
// de cada cambio con `onStudiesChange` y recalculan con las velas que ya tienen, sin volver a
// pedirlas.

import type { ChoiceField, ColorField, NumberField, ToggleField } from './fields'
import { NO_QUOTE } from './format'
import type { Help } from './help'
import { k } from './keys'
import { inRange, type NumberRange, type Pref, pref, prefKey } from './prefs'
import {
  configOf,
  DEFAULT_SETTINGS as FACTORY,
  LENGTH_RANGE,
  MULT_RANGE,
  NO_LIQUIDATION,
  type StudiesConfig,
  type StudyId,
  TAIL_ROWS_RANGE,
  TPO_ROW_RANGE,
} from './studies'
import {
  COLORS,
  STUDY_PALETTE,
  type StudyColor,
  VOLUME_BARS,
  VOLUME_PALETTE,
  type VolumeColor,
} from './theme'
import { TPO_PERIODS, type TpoPeriodSetting } from './tpo'

const listeners = new Set<() => void>()

/** Avisa a los gráficos de un cambio de los indicadores, ya guardado. Lo llaman los campos y las
 *  funciones de aquí, y quien cambia directamente las prefs de STUDY_CONTROLS (deshacer los
 *  ajustes con Cancel). */
export function notifyStudies() {
  for (const cb of listeners) cb()
}

/** Avisa de cada cambio de los indicadores (en la leyenda), ya guardado. Devuelve cómo dejar de
 *  avisar. */
export function onStudiesChange(cb: () => void): () => void {
  listeners.add(cb)
  return () => listeners.delete(cb)
}

/** Un parámetro guardado: lo que no esté en `range` (de otra versión, o tocado a mano) se olvida y
 *  vale el de fábrica. */
const numberPref = (name: string, fallback: number, range: NumberRange) =>
  pref(`studies:${name}`, fallback, { accept: (v) => (inRange(v, range) ? v : undefined) })

/** Un color guardado, por su nombre: uno que no esté en `palette` (de otra versión, o tocado a
 *  mano) se olvida y vale el de fábrica. */
const colorPref = <C extends string>(name: string, fallback: C, palette: readonly C[]) =>
  pref<C>(`studies:${name}`, fallback, { accept: (v) => palette.find((color) => color === v) })

/** El %B usaba los parámetros de la Bollinger y ahora tiene los suyos: la primera vez, se queda
 *  con los guardados de ella, para que a quien los cambió no le cambie el %B en silencio al
 *  actualizar. Una marca guardada lo hace una sola vez: después, devolver el %B a los de fábrica
 *  no le vuelve a copiar los de la Bollinger. Va antes de crear sus prefs, que se leen al
 *  crearlas. */
export function adoptBollingerParams(storage: Pick<Storage, 'getItem' | 'setItem'>) {
  const done = prefKey('studies:percentB:adopted')
  if (storage.getItem(done) !== null) return
  for (const param of ['length', 'mult']) {
    const bands = storage.getItem(prefKey(`studies:bollinger:${param}`))
    const own = prefKey(`studies:percentB:${param}`)
    if (bands !== null && storage.getItem(own) === null) storage.setItem(own, bands)
  }
  storage.setItem(done, 'true')
}
try {
  adoptBollingerParams(localStorage)
} catch {
  // Sin localStorage (bloqueado o lleno), no hay nada guardado que copiar.
}

// Las prefs `studies:*` van en los espacios de trabajo, que se guardan para siempre en el disco
// (workspaces.ts): **solo cambian añadiendo prefs o valores aceptados**. Quitar una, cambiarle el
// nombre o la versión, o dejar de aceptar un valor, olvidaría en silencio lo guardado; si de
// verdad hay que hacerlo, se escribe un migrate() que convierta lo viejo. Los espacios
// congelados en web/test/fixtures/ lo vigilan (frozen-workspaces.test.mjs).

/** Lo que no se quita (las marcas del run): siempre puesto, y sin nada guardado. */
const ALWAYS: Pref<boolean> = {
  get: () => true,
  set: () => {},
  reset: () => {},
  isSaved: () => false,
}

/** Cada indicador encendido o apagado, sus parámetros y sus colores, guardados bajo
 *  `cayiforge:studies:…`. */
const enabled = {
  ema: pref('studies:ema', FACTORY.ema),
  bollinger: pref('studies:bollinger', FACTORY.bollinger),
  percentB: pref('studies:percentB', FACTORY.percentB),
  volume: pref('studies:volume', FACTORY.volume),
  tpo: pref('studies:tpo', FACTORY.tpo),
  vprofile: pref('studies:vprofile', FACTORY.vprofile),
  avgPx: pref('studies:avgPx', FACTORY.avgPx),
  liqPrice: pref('studies:liqPrice', FACTORY.liqPrice),
  marks: ALWAYS,
}
const params = {
  emaFast: numberPref('ema:fast', FACTORY.emaLengths[0], LENGTH_RANGE),
  emaSlow: numberPref('ema:slow', FACTORY.emaLengths[1], LENGTH_RANGE),
  bollingerLength: numberPref('bollinger:length', FACTORY.bollingerLength, LENGTH_RANGE),
  bollingerMult: numberPref('bollinger:mult', FACTORY.bollingerMult, MULT_RANGE),
  percentBLength: numberPref('percentB:length', FACTORY.percentBLength, LENGTH_RANGE),
  percentBMult: numberPref('percentB:mult', FACTORY.percentBMult, MULT_RANGE),
  volumeEma1: numberPref('volume:ema1:length', FACTORY.volumeEmaLengths[0], LENGTH_RANGE),
  volumeEma2: numberPref('volume:ema2:length', FACTORY.volumeEmaLengths[1], LENGTH_RANGE),
  tpoRow: numberPref('tpo:row', FACTORY.tpoRow, TPO_ROW_RANGE),
  tpoTailRows: numberPref('tpo:tailRows', FACTORY.tpoTailRows, TAIL_ROWS_RANGE),
  vprofileRow: numberPref('vprofile:row', FACTORY.vprofileRow, TPO_ROW_RANGE),
}
/** Las partes de un indicador que se ponen y se quitan en sus ajustes: las medias del volumen y los
 *  POC prolongados. Lo guardado de antes de tenerlas no las trae, y salen como las de fábrica. */
const parts = {
  volumeEma1: pref('studies:volume:ema1', FACTORY.volumeEmas[0]),
  volumeEma2: pref('studies:volume:ema2', FACTORY.volumeEmas[1]),
  tpoNaked: pref('studies:tpo:naked', FACTORY.tpoNaked),
  tpoIb: pref('studies:tpo:ib', FACTORY.tpoIb),
  tpoSingles: pref('studies:tpo:singles', FACTORY.tpoSingles),
  tpoTails: pref('studies:tpo:tails', FACTORY.tpoTails),
  vprofilePocs: pref('studies:vprofile:pocs', FACTORY.vprofilePocs),
}
/** Las opciones de entre unas pocas (el periodo del TPO y el del perfil de volumen): una que no
 *  esté entre ellas (de otra versión, o tocada a mano) se olvida y vale la de fábrica. */
const periodPref = (name: string, fallback: TpoPeriodSetting) =>
  pref<TpoPeriodSetting>(`studies:${name}:period`, fallback, {
    accept: (v) => TPO_PERIODS.find((period) => period === v),
  })
const choices = {
  tpoPeriod: periodPref('tpo', FACTORY.tpoPeriod),
  vprofilePeriod: periodPref('vprofile', FACTORY.vprofilePeriod),
}
/** Cada uno oculto (👁) o a la vista; lo guardado que no sea un sí o un no vale a la vista. */
const hidden = {
  ema: pref('studies:ema:hidden', false),
  bollinger: pref('studies:bollinger:hidden', false),
  percentB: pref('studies:percentB:hidden', false),
  volume: pref('studies:volume:hidden', false),
  tpo: pref('studies:tpo:hidden', false),
  vprofile: pref('studies:vprofile:hidden', false),
  avgPx: pref('studies:avgPx:hidden', false),
  liqPrice: pref('studies:liqPrice:hidden', false),
  marks: pref('studies:marks:hidden', false),
}
const colors = {
  emaFast: colorPref('ema:fast:color', FACTORY.emaColors[0], STUDY_PALETTE),
  emaSlow: colorPref('ema:slow:color', FACTORY.emaColors[1], STUDY_PALETTE),
  bollinger: colorPref('bollinger:color', FACTORY.bollingerColor, STUDY_PALETTE),
  percentB: colorPref('percentB:color', FACTORY.percentBColor, STUDY_PALETTE),
  volumeEma1: colorPref('volume:ema1:color', FACTORY.volumeEmaColors[0], STUDY_PALETTE),
  volumeEma2: colorPref('volume:ema2:color', FACTORY.volumeEmaColors[1], STUDY_PALETTE),
  volumeUp: colorPref('volume:up:color', FACTORY.volumeColors[0], VOLUME_PALETTE),
  volumeDown: colorPref('volume:down:color', FACTORY.volumeColors[1], VOLUME_PALETTE),
}

/** Los indicadores como están puestos. */
export function liveStudies(): StudiesConfig {
  return configOf({
    ema: enabled.ema.get(),
    emaLengths: [params.emaFast.get(), params.emaSlow.get()],
    emaColors: [colors.emaFast.get(), colors.emaSlow.get()],
    bollinger: enabled.bollinger.get(),
    bollingerLength: params.bollingerLength.get(),
    bollingerMult: params.bollingerMult.get(),
    bollingerColor: colors.bollinger.get(),
    percentB: enabled.percentB.get(),
    percentBLength: params.percentBLength.get(),
    percentBMult: params.percentBMult.get(),
    percentBColor: colors.percentB.get(),
    volume: enabled.volume.get(),
    volumeEmas: [parts.volumeEma1.get(), parts.volumeEma2.get()],
    volumeEmaLengths: [params.volumeEma1.get(), params.volumeEma2.get()],
    volumeEmaColors: [colors.volumeEma1.get(), colors.volumeEma2.get()],
    volumeColors: [colors.volumeUp.get(), colors.volumeDown.get()],
    tpo: enabled.tpo.get(),
    tpoPeriod: choices.tpoPeriod.get(),
    tpoRow: params.tpoRow.get(),
    tpoNaked: parts.tpoNaked.get(),
    tpoIb: parts.tpoIb.get(),
    tpoSingles: parts.tpoSingles.get(),
    tpoTails: parts.tpoTails.get(),
    tpoTailRows: params.tpoTailRows.get(),
    vprofile: enabled.vprofile.get(),
    vprofilePeriod: choices.vprofilePeriod.get(),
    vprofileRow: params.vprofileRow.get(),
    vprofilePocs: parts.vprofilePocs.get(),
    avgPx: enabled.avgPx.get(),
    liqPrice: enabled.liqPrice.get(),
    marks: enabled.marks.get(),
    hidden: {
      ema: hidden.ema.get(),
      bollinger: hidden.bollinger.get(),
      percentB: hidden.percentB.get(),
      volume: hidden.volume.get(),
      tpo: hidden.tpo.get(),
      vprofile: hidden.vprofile.get(),
      avgPx: hidden.avgPx.get(),
      liqPrice: hidden.liqPrice.get(),
      marks: hidden.marks.get(),
    },
  })
}

/** Los controles de un indicador, en su fila de la leyenda: 👁, ⚙ (sus campos y su ayuda) y ✕. */
export interface StudyControl {
  id: StudyId
  /** Su nombre en la interfaz: 'EMA', '%B'. */
  name: string
  help: Help
  /** Si está en los gráficos: ✕ lo quita, y conserva lo suyo; "ƒx Indicators" lo vuelve a poner. */
  shown: Pref<boolean>
  /** Si se puede quitar (✕ y "ƒx Indicators"); las marcas del run, no: solo se ocultan. */
  removable: boolean
  /** Si está oculto (👁): se calcula y sigue en la leyenda, pero no se dibuja. */
  hidden: Pref<boolean>
  /** Lo que se elige de entre unas pocas opciones (el periodo del TPO o del perfil de volumen), lo
   *  primero. */
  choices: ChoiceField[]
  /** Sus partes que se ponen y se quitan (las medias del volumen), antes de sus números. */
  toggles: ToggleField[]
  fields: NumberField[]
  colors: ColorField[]
}

const field = (label: string, value: Pref<number>, range: NumberRange): NumberField => ({
  label,
  value,
  ...range,
  onChange: notifyStudies,
})

/** La moneda de cotización del instrumento del run abierto (`quote_currency` de la API): la de
 *  las filas del TPO y del perfil de volumen, que su campo dice al pintarse. */
let quote = NO_QUOTE

/** Apunta la moneda de cotización del run que se abre (main.ts, al abrirlo). */
export function setQuoteCurrency(code: string) {
  quote = code
}

/** Un campo en la moneda de cotización (`quote`): su nombre la lleva, leída al pintarlo. */
const pricedField = (
  label: (quote: string) => string,
  value: Pref<number>,
  range: NumberRange,
): NumberField => ({
  get label() {
    return label(quote)
  },
  value,
  ...range,
  onChange: notifyStudies,
})

const toggle = (label: string, value: Pref<boolean>): ToggleField => ({
  label,
  value,
  onChange: notifyStudies,
})

/** Las muestras de la paleta, con el nombre de cada color. */
const PALETTE_CHOICES = STUDY_PALETTE.map((name) => ({ name, color: COLORS[name] }))
/** Las de las barras del volumen, a medio tono. */
const VOLUME_CHOICES = VOLUME_PALETTE.map((name) => ({ name, color: VOLUME_BARS[name] }))

const colorField = (
  label: string,
  value: Pref<StudyColor> | Pref<VolumeColor>,
  caption?: string,
  choices: ColorField['choices'] = PALETTE_CHOICES,
): ColorField => ({
  label,
  caption,
  // Pasa como Pref<string>, pero la fila solo le pone nombres de `choices`.
  value: value as Pref<string>,
  choices,
  onChange: notifyStudies,
})

/** Lo que dicen todas las ayudas de los parámetros y los colores. */
const PARAMS_HELP =
  'Un número fuera de su rango no se aplica: el campo se marca en rojo y dice cuál es. Vacío, ' +
  'vuelve al de fábrica. El color, de una paleta medida también con el filtro de luz azul, ' +
  'lejos de las velas, los fills y los niveles; el elegido, con un anillo. Cada cambio se ve al ' +
  'momento, pero solo se queda con OK: Cancel, Esc, un clic fuera o recargar la página lo ' +
  'deshacen. Se guarda en este navegador, como si está puesto o quitado; "Reset layout" no lo ' +
  'toca.'

const EMA: StudyControl = {
  id: 'ema',
  name: 'EMA',
  shown: enabled.ema,
  hidden: hidden.ema,
  removable: true,
  choices: [],
  toggles: [],
  fields: [
    field('EMA 1 length', params.emaFast, LENGTH_RANGE),
    field('EMA 2 length', params.emaSlow, LENGTH_RANGE),
  ],
  colors: [
    colorField('EMA 1 color', colors.emaFast, 'EMA 1'),
    colorField('EMA 2 color', colors.emaSlow, 'EMA 2'),
  ],
  help: {
    title: 'EMA',
    glossary: 'EMA (media móvil exponencial)',
    text:
      'Las dos medias exponenciales del cierre en todos los gráficos de precio. Los números, ' +
      `sus velas: de ${LENGTH_RANGE.min} a ${LENGTH_RANGE.max} (de fábrica, ` +
      `${FACTORY.emaLengths.join(' y ')}); debajo, el color de cada una. ${PARAMS_HELP}`,
  },
}

const BOLLINGER: StudyControl = {
  id: 'bollinger',
  name: 'Bollinger',
  shown: enabled.bollinger,
  hidden: hidden.bollinger,
  removable: true,
  choices: [],
  toggles: [],
  fields: [
    field('Bollinger length', params.bollingerLength, LENGTH_RANGE),
    field('Bollinger deviations', params.bollingerMult, MULT_RANGE),
  ],
  colors: [colorField('Bollinger color', colors.bollinger)],
  help: {
    title: 'Bollinger',
    glossary: 'Bandas de Bollinger',
    text:
      'Las bandas de Bollinger del cierre, con su relleno tenue de su mismo color. Los números, ' +
      `sus velas (de ${LENGTH_RANGE.min} a ${LENGTH_RANGE.max}) y cuántas desviaciones típicas ` +
      `hay de la media a cada banda (de ${MULT_RANGE.min} a ${MULT_RANGE.max}, con un decimal); ` +
      `de fábrica, ${FACTORY.bollingerLength} y ${FACTORY.bollingerMult.toFixed(1)}; debajo, el ` +
      `color. ${PARAMS_HELP}`,
  },
}

const PERCENT_B: StudyControl = {
  id: 'percentB',
  name: '%B',
  shown: enabled.percentB,
  hidden: hidden.percentB,
  removable: true,
  choices: [],
  toggles: [],
  fields: [
    field('%B length', params.percentBLength, LENGTH_RANGE),
    field('%B deviations', params.percentBMult, MULT_RANGE),
  ],
  colors: [colorField('%B color', colors.percentB)],
  help: {
    title: '%B',
    glossary: '%B de Bollinger',
    text:
      'El %B de Bollinger, en su panel bajo el precio: dónde cierra cada vela respecto a sus ' +
      'bandas, (cierre − baja) / (alta − baja). 0 es la banda baja, 1 la alta y 0,5 la media; ' +
      'fuera de 0 y 1, el cierre está fuera de las bandas. Los números, sus propias velas y ' +
      `desviaciones, con los rangos de la Bollinger (de fábrica, ${FACTORY.percentBLength} y ` +
      `${FACTORY.percentBMult.toFixed(1)}, los mismos): si no son los de la Bollinger, su 0 y su 1 ` +
      'no coinciden con las bandas que se ven. Debajo, su color (de fábrica, el de las bandas). ' +
      PARAMS_HELP,
  },
}

const VOLUME: StudyControl = {
  id: 'volume',
  name: 'Volume',
  shown: enabled.volume,
  hidden: hidden.volume,
  removable: true,
  choices: [],
  toggles: [toggle('Volume EMA 1', parts.volumeEma1), toggle('Volume EMA 2', parts.volumeEma2)],
  fields: [
    field('Volume EMA 1 length', params.volumeEma1, LENGTH_RANGE),
    field('Volume EMA 2 length', params.volumeEma2, LENGTH_RANGE),
  ],
  colors: [
    colorField('Volume EMA 1 color', colors.volumeEma1, 'EMA 1'),
    colorField('Volume EMA 2 color', colors.volumeEma2, 'EMA 2'),
    colorField('Volume up color', colors.volumeUp, 'Up', VOLUME_CHOICES),
    colorField('Volume down color', colors.volumeDown, 'Down', VOLUME_CHOICES),
  ],
  help: {
    title: 'Volume',
    glossary: 'EMA (media móvil exponencial)',
    text:
      'El volumen de cada vela, en BTC, en su panel bajo el precio, con su propia escala: ' +
      'barras del color de su vela (la plana, alcista) a medio tono, y encima sus dos medias ' +
      'exponenciales, calculadas como las EMA del precio y calentadas igual con las velas de ' +
      'antes del run. Su fila de la leyenda, encima de su panel, da el volumen y las dos medias ' +
      'de la vela bajo la cruz (sin cruz, de la última); el volumen va también en la línea de la ' +
      `vela (V), y ${k('view.copyCandle')} lo copia aunque esté oculto (👁). Las casillas ponen o ` +
      'quitan cada ' +
      `media; los números, sus velas: de ${LENGTH_RANGE.min} a ${LENGTH_RANGE.max} (de ` +
      `fábrica, ${FACTORY.volumeEmaLengths.join(' y ')}, como Binance). Debajo, el color de ` +
      'cada media y el de las barras de subida (Up) y de bajada (Down), estos a medio tono para ' +
      `que las medias se lean encima. ${PARAMS_HELP}`,
  },
}

/** El periodo de un perfil, con botones Auto/Day/Week/Month. */
const periodChoice = (value: Pref<TpoPeriodSetting>): ChoiceField => ({
  label: 'Period',
  value: value as Pref<string>,
  choices: [
    { name: 'auto', text: 'Auto' },
    { name: 'day', text: 'Day' },
    { name: 'week', text: 'Week' },
    { name: 'month', text: 'Month' },
  ],
  onChange: notifyStudies,
})

const TPO: StudyControl = {
  id: 'tpo',
  name: 'TPO',
  shown: enabled.tpo,
  hidden: hidden.tpo,
  removable: true,
  choices: [periodChoice(choices.tpoPeriod)],
  toggles: [
    toggle('Naked POCs', parts.tpoNaked),
    toggle('Initial balance', parts.tpoIb),
    toggle('Single prints', parts.tpoSingles),
    toggle('Tails', parts.tpoTails),
  ],
  fields: [
    pricedField((q) => `TPO row (${q}, 0 = auto)`, params.tpoRow, TPO_ROW_RANGE),
    field('Tail rows (min)', params.tpoTailRows, TAIL_ROWS_RANGE),
  ],
  colors: [],
  help: {
    title: 'TPO',
    glossary: 'TPO (Time Price Opportunity)',
    text:
      'El perfil de tiempo de cada periodo, superpuesto a las velas, como el de ATAS: cada media ' +
      'hora marca las filas de precio por las que pasó, y cada fila crece con las medias horas ' +
      'que el precio estuvo en ella. Sale siempre de las velas de 30m, sea cual sea el marco del ' +
      'gráfico, y lo calcula el servidor. Los bloques van del rojo de la primera media hora al ' +
      'azul de la última; al ampliar (filas de 9 px y celdas de 8 px), los de día pasan a letras ' +
      '(los de semana y mes, siempre en bloques): A es la media hora de las 00:00 UTC, sin la O, ' +
      'que marca la apertura; # marca el cierre (en bloques, los triángulos blancos). El POC (la ' +
      'fila con más marcas) y los bordes de la Value Area (el 70 % de las marcas alrededor del ' +
      'POC), en gris, con la regla de ATAS; discontinuos si sus números están incompletos (el run ' +
      'acaba antes que su periodo o le faltan medias horas), y la leyenda lo dice. El primero va ' +
      'entero, también lo de antes del run (a la izquierda de la primera vela), así que su POC y ' +
      'su VA no dependen de la hora a la que empieza. Mientras se ve, las velas van en gris (la ' +
      'alcista, hueca) y sin cuadrícula, también en las franjas del volumen y del %B (las barras ' +
      'del volumen siguen en su color), y la fila de la leyenda que señala el ratón lleva fondo, para leerse sobre los ' +
      'bloques. Un perfil de menos de 20 px de ancho va sin los triángulos. Period: Auto da el ' +
      'día de 1m a 15m, la semana (desde el lunes) de 30m a 4h y el mes en 1d; todo en UTC. Row: ' +
      'la fila, entera, en la moneda de cotización del instrumento (la que dice el campo: USDT ' +
      'en Binance); 0 (de fábrica) da a cada perfil la suya, del precio de su apertura × ' +
      '15/70.000 en la escalera 1-2-5: 1 por debajo de ~6.600, 2 hasta ~14.760, 5 hasta ' +
      '~33.000, 10 hasta ~66.000, 20 hasta ~147.600 y 50 por encima. El zoom cambia el ' +
      'dibujo, nunca los números. Naked POCs: cada POC se prolonga hasta que la mecha de una vela ' +
      'posterior pisa su fila; los que nadie ha pisado al acabar el run (los POC desnudos), hasta ' +
      'el borde, también los de antes del run. Initial balance: la primera hora de cada perfil ' +
      'de día (00:00-01:00 UTC), una barra ámbar a su izquierda; sin sus dos medias horas, no ' +
      'hay. Single prints: las filas con una sola marca, en una franja gris detrás de sus ' +
      'celdas. Tails: las colas, los single prints seguidos desde el máximo (vendedora, en ' +
      'granate) o desde el mínimo (compradora, en verde), si son al menos Tail rows (de 1 a 50; ' +
      'de fábrica, 5: con la fila fina, una de 2 sale casi todos los días). Los tres, apagados ' +
      `de fábrica. ${k('profile.merge')} (o + sobre el gráfico) junta el perfil bajo el cursor ` +
      'con el siguiente (repetido, sigue creciendo), y ' +
      `${k('profile.split')} (o −) deshace su última unión; el servidor lo vuelve a contar ` +
      'entero, con su POC, su VA y su POC prolongado, y la leyenda dice qué abarca. Vale para ' +
      'el TPO y el perfil de volumen del mismo periodo y para todos los runs del instrumento, ' +
      'pero solo hasta recargar la página. Una fila fuera de su rango no se aplica: el campo ' +
      'se marca en rojo y dice cuál es; vacía, vuelve a 0. Cada cambio se ve al momento, pero ' +
      'solo se queda con OK: Cancel, Esc, un clic fuera o recargar la página lo deshacen. Se ' +
      'guarda en este navegador y en los espacios de trabajo, como si está puesto o quitado; ' +
      '"Reset layout" no lo toca.',
  },
}

const VOLUME_PROFILE: StudyControl = {
  id: 'vprofile',
  name: 'Volume profile',
  shown: enabled.vprofile,
  hidden: hidden.vprofile,
  removable: true,
  choices: [periodChoice(choices.vprofilePeriod)],
  toggles: [toggle('Volume POCs ≈', parts.vprofilePocs)],
  fields: [pricedField((q) => `Volume row (${q}, 0 = auto)`, params.vprofileRow, TPO_ROW_RANGE)],
  colors: [],
  help: {
    title: 'Volume profile ≈',
    glossary: 'Perfil de volumen',
    text:
      'El perfil de volumen de cada periodo, superpuesto a las velas, como el de ATAS: cada fila ' +
      'de precio, una barra azul del largo del volumen que se negoció en ella, más clara dentro ' +
      'de la Value Area (el 70 % del volumen alrededor del POC) y más oscura fuera; el POC (la ' +
      'fila con más volumen), en magenta, discontinuo si el perfil está incompleto (el run acaba ' +
      'antes que su periodo o le faltan minutos), y la leyenda lo dice. Es una estimación (≈): ' +
      'sin las operaciones, el volumen de cada vela de 1m se reparte a partes iguales entre las ' +
      'filas de su rango. Contra las operaciones de Binance, con filas de 50 USDT el POC cae en la ' +
      'fila exacta entre la mitad y dos tercios de los días, y a una fila o menos unos 4 de cada ' +
      '5; con filas finas, mucho peor. Por eso la fila no baja de 5 por diez mil de la apertura ' +
      'de la primera vela con volumen de su perfil: en la escalera 1-2-5, 20 hasta 40.000 ' +
      '(incluidos), 50 hasta 100.000, 100 hasta 200.000 y 200 por encima (hasta 400.000); ' +
      'por debajo, 10 hasta 20.000 y 5 hasta 10.000. Lo calcula el servidor, con las mismas ' +
      'reglas de POC y VA que el TPO. Con el TPO a la vista, este va pegado a la derecha de su ' +
      'periodo y el TPO a la izquierda, como en ATAS; solo, desde la izquierda. Mientras se ve, ' +
      'las velas van en gris, como con el TPO. El primero va entero, también lo de antes del ' +
      'run. Sin velas de 1m (Hyperliquid antes del 2026-11-04), no hay perfil, y la leyenda lo ' +
      'dice; si le faltan minutos, como los 5 sin datos de Hyperliquid del 11-08 (de 01:15 a ' +
      '01:19 UTC), la leyenda de ese día lo avisa. Period: el suyo, como el del TPO (Auto: el ' +
      'día de 1m a 15m, la semana de 30m a 4h, el mes en 1d; en UTC). Row: la fila, entera, en ' +
      'la moneda de cotización, como la del TPO; ' +
      '0 (de fábrica) da a cada perfil la suya; una menor que su mínimo sube a él, y la leyenda ' +
      'dice "(min)". Volume POCs ≈: cada POC se prolonga, en magenta, hasta que la mecha de una ' +
      'vela posterior pisa su fila, como los del TPO, también los de antes del run; de fábrica, ' +
      'apagado, porque es aproximado. Una fila fuera de su rango no se aplica: el campo se marca ' +
      'en rojo y dice cuál es; vacía, vuelve a 0. Cada cambio se ve al momento, pero solo se ' +
      'queda con OK: Cancel, Esc, un clic fuera o recargar la página lo deshacen. Se guarda en ' +
      'este navegador y en los espacios de trabajo, como si está puesto o quitado; "Reset ' +
      'layout" no lo toca.',
  },
}

/** Lo que dicen las dos líneas del run en su ayuda (Mejora Continua, run 31). */
const RUN_LINES_HELP =
  'Es una línea del run, no un indicador: sale de su curva (equity.parquet), con el valor al ' +
  'cierre de cada vela, calculado con el precio de la vela y todavía no con el mark price. Va ' +
  'en escalera, porque cambia a saltos (con cada fill; la de liquidación, también con el ' +
  'funding), y cortada donde no hay posición. No mueve la escala: si queda fuera de la vista, ' +
  'la leyenda sigue dando su valor y, entre paréntesis, su distancia al cierre de la vela. Va ' +
  'en todos los gráficos de precio, no en la equity. Una mecha que cruza la línea no es una ' +
  'liquidación: dentro de la vela el precio de liquidación era otro, y en 4h o 1d el roce no se ' +
  've en el cierre (lo enseña la distancia a la liquidación de la equity, con lo peor de cada ' +
  'vela); si el simulador liquidó, lo dice la marca LIQ. Ninguna de las dos es el break-even, ' +
  'que contaría comisiones y funding. Se pone, se oculta y se quita como un indicador, y se ' +
  'guarda igual, en este navegador y en los espacios de trabajo.'

const AVG_PX: StudyControl = {
  id: 'avgPx',
  name: 'Entry price (avg)',
  shown: enabled.avgPx,
  hidden: hidden.avgPx,
  removable: true,
  choices: [],
  toggles: [],
  fields: [],
  colors: [],
  help: {
    title: 'Entry price (avg)',
    glossary: 'Entry price (avg)',
    text:
      'El precio medio de entrada de la posición abierta (`avg_px`): la media de sus fills, ' +
      'ponderada por cantidad, sin comisiones ni funding. Sin posición no hay línea. Puesta de ' +
      `fábrica: en los grids medidos, queda a un 0,3-1,3 % del precio. ${RUN_LINES_HELP}`,
  },
}

const LIQ_PRICE: StudyControl = {
  id: 'liqPrice',
  name: 'Liq. price',
  shown: enabled.liqPrice,
  hidden: hidden.liqPrice,
  removable: true,
  choices: [],
  toggles: [],
  fields: [],
  colors: [],
  help: {
    title: 'Liq. price',
    glossary: 'Liq. price',
    text:
      'El precio de liquidación de la posición abierta (`liq_price`), con la misma cuenta que ' +
      'dispara la liquidación del simulador (backtest/venue.py), en el modo de margen del run. ' +
      'Con posición y sin línea, ningún precio positivo la liquida (pasa en cross a casi 1x), y la ' +
      `leyenda dice "${NO_LIQUIDATION}". Los runs de antes del 2026-11-07 no la guardan, y ` +
      '"ƒx Indicators" no la ofrece. Quitada de fábrica: casi nunca entra en la vista salvo con ' +
      `mucho apalancamiento. ${RUN_LINES_HELP}`,
  },
}

const MARKS: StudyControl = {
  id: 'marks',
  name: 'Marks',
  shown: enabled.marks,
  hidden: hidden.marks,
  removable: false,
  choices: [],
  toggles: [],
  fields: [],
  colors: [],
  help: {
    title: 'Marks',
    glossary: 'Marcas del run',
    text:
      'Las marcas de lo que le pasó al run, en su vela y en todos los gráficos de precio: dónde lo ' +
      'liquidaron (la pastilla LIQ sobre su triángulo, que lleva un contorno de su color), dónde se ' +
      'paró el grid (la pastilla STOP y una raya vertical sólida en todos los paneles, también en ' +
      'la equity; la de un hueco de datos es gris y discontinua) y, en un grid, su cierre a mercado ' +
      'al acabar los datos (el texto "end of data": no es una señal de la estrategia). Con la cruz ' +
      'en su vela, la leyenda dice qué pasó: la liquidación, a mercado o backstop, a qué precio ' +
      '(el de la vela, todavía no el mark) y, en un grid, su Liquidation loss y qué pasó con el ' +
      `margen según el signo del forfeit; la parada, su motivo; ${k('view.copyCandle')} lo ` +
      'copia. Salen de lo que el run guardó (run.json, sus métricas y sus fills), nunca de ' +
      'orders.parquet. La ' +
      'liquidación cae siempre en la última vela, porque corta el run. El 👁 las oculta todas (el ' +
      'contorno también) y se guarda como los indicadores; no se quitan. A la vista de fábrica. La ' +
      'fila sale solo si el run tiene alguna en este marco, y dice cuáles.',
  },
}

/** Los controles de cada indicador, por su id. */
export const STUDY_CONTROLS: Record<StudyId, StudyControl> = {
  ema: EMA,
  bollinger: BOLLINGER,
  percentB: PERCENT_B,
  volume: VOLUME,
  tpo: TPO,
  vprofile: VOLUME_PROFILE,
  avgPx: AVG_PX,
  liqPrice: LIQ_PRICE,
  marks: MARKS,
}

/** Lo pone en los gráficos o lo quita (✕), con sus parámetros y colores guardados. */
export function setShown(id: StudyId, on: boolean) {
  STUDY_CONTROLS[id].shown.set(on)
  notifyStudies()
}

/** Lo oculta o lo vuelve a enseñar (👁). */
export function setHidden(id: StudyId, on: boolean) {
  STUDY_CONTROLS[id].hidden.set(on)
  notifyStudies()
}

/** Vuelve sus partes, sus parámetros y sus colores a los de fábrica, y borra lo guardado. */
export function resetStudy(id: StudyId) {
  const { choices, toggles, fields, colors } = STUDY_CONTROLS[id]
  for (const { value } of [...choices, ...toggles, ...fields, ...colors]) value.reset()
  notifyStudies()
}
