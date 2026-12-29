// Contraste de los colores del tema (theme.ts) sin filtro y con un filtro de luz azul
// (gammastep: 5000 K de día y 3000 K de noche), que apaga sobre todo los azules. Cada color declara
// su papel; uno sin papel hace fallar la prueba, para que ninguno entre sin medir.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { dockviewCss } from '../dockview-css.mjs'
import { HALO_COLOR } from '../src/charts/lwc/candlebox.ts'
import {
  COLORS,
  halfTone,
  STUDY_PALETTE,
  TPO_INK,
  TPO_RAINBOW,
  VOLUME_BARS,
  VOLUME_PALETTE,
} from '../src/theme.ts'
import './src-imports.mjs'

const { SWATCHES } = await import('../src/drawing/selected.ts')
const { DEFAULT_SETTINGS } = await import('../src/studies.ts')

/** Contraste WCAG mínimo (de 1, ninguno, a 21, negro sobre blanco) por uso y por luz. Cayi
 *  (nov-2026): texto, 4,5:1 sin filtro y a 5000 K (una luz de día) y 3:1 a 3000 K; líneas y el texto
 *  de un botón encendido sobre su relleno, 3:1 siempre. `area`, las barras del volumen, que se
 *  leen por su alto y no deben competir con las líneas de encima (Cayi lo dio por bueno,
 *  nov-2026). */
const MIN = {
  text: { none: 4.5, '5000K': 4.5, '3000K': 3 },
  line: { none: 3, '5000K': 3, '3000K': 3 },
  state: { none: 3, '5000K': 3, '3000K': 3 },
  area: { none: 2, '5000K': 2, '3000K': 1.5 },
}

/** Multiplicadores de cada canal (R, G, B) de gammastep, que son los de redshift: tabla
 *  `blackbody_color` de colorramp.c (https://github.com/jonls/redshift/blob/master/src/colorramp.c),
 *  filas de 5000 K y 3000 K. La rampa de gamma multiplica el valor del canal tal cual, codificado en
 *  sRGB (gamma 1 y brillo 1, los de fábrica). */
const LIGHTS = {
  none: [1, 1, 1],
  '5000K': [1, 0.9019823, 0.81465502],
  '3000K': [1, 0.71976951, 0.42860152],
}

/** Los colores del texto de la leyenda del precio (style.css, .legend, y los nombres de los
 *  indicadores, en su color de la paleta). */
const LEGEND_TEXT = [
  'text',
  'muted',
  'up',
  'down',
  'buy',
  'sell',
  'gap',
  'tpoPoc',
  'vprofilePoc',
  'avgPx',
  'liqPrice',
  'markLiq',
  'markStop',
  'markEnd',
  ...STUDY_PALETTE,
]

/** El papel de cada color de theme.ts. `background`: un fondo, contra el que se miden los demás.
 *  `text` y `line`: los fondos sobre los que va como texto o como trazo del gráfico (velas, curvas,
 *  rayas, triángulos), con los umbrales de `MIN`; `area`, como relleno de una barra. `label`: es
 *  el fondo de una etiqueta del eje de precios de Lightweight Charts (el último valor de una serie
 *  y su título), cuyo texto elige la librería (`labelText`). `shade` y `tint`: una franja
 *  translúcida sobre el fondo del gráfico, con los colores que van encima (`SHADE`); la `shade`
 *  oscurece y lo de encima no pierde contraste, la `tint` aclara y lo de encima sigue en
 *  `MIN.line`. `decorative`: no se mide.
 *
 *  `background`, `surface` y `panel` son el mismo color (la prueba del fondo único): lo que va sobre
 *  cualquiera de los tres se declara sobre `background`.
 *
 *  Un color nuevo en theme.ts entra aquí con los fondos sobre los que se dibuja; por ejemplo, una
 *  curva sobre el gráfico del precio: `ema: { line: ['background'] }`. */
const ROLES = {
  // También el de las etiquetas de la cruz en los ejes (base.ts).
  background: { background: true, label: true },
  surface: { background: true },
  control: { background: true },
  // Fondo de los botones de la barra y raya entre bloques.
  border: { background: true },
  grid: { decorative: true },
  band: { decorative: true },
  // Las velas reconstruidas, debajo de las velas.
  reconstructed: { shade: ['up', 'down'] },
  // El tramo de Ctrl+arrastrar, debajo de las velas y de las curvas de los dos gráficos.
  zoomSpan: {
    tint: ['up', 'down', 'accentLight', 'buy', 'sell', 'level', 'gap', ...STUDY_PALETTE],
  },
  // También el botón ⤢ de las barras de pestañas: muted, y text al pasar el ratón.
  // Y la ✕ de una pestaña, un dibujo, sobre su chip.
  text: {
    text: ['background', 'border', 'control'],
    line: ['border', 'control'],
  },
  // Y los iconos del header (la luna, el ? y el ⚙), sueltos sobre él; al pasar el
  // ratón, en `text`.
  muted: { text: ['background'], line: ['background'] },
  // El "Ojo" de las fichas de ayuda: en su tarjeta, dentro del recuadro
  // (y en los ajustes de un indicador); las fichas sin reescribir no lo llevan. Y el punto de la señal
  // de los avisos: en la leyenda y, maximizado, junto a ⤢.
  helpWarn: { text: ['background'], line: ['background'] },
  // El acento (Hd-4 = S): solo rayas y bordes, a 3:1 sobre lo que tocan. El borde de un botón
  // encendido de la barra (sobre `border`, y por fuera sobre la barra), el subrayado de Lab y el anillo de foco (sobre cualquier fondo de la página; el de una pestaña, por
  // fuera de su chip). Nunca sobre `control`: ahí no llega (2,73:1).
  accent: { line: ['background', 'border'] },
  // El relleno de una casilla marcada: el azul de antes, con el ✓ blanco de Chrome encima.
  checked: { background: true },
  // El fondo de la etiqueta del eje de la equity: un dato, aparte del acento (MC run 36).
  equityLabel: { label: true },
  // La curva de equity y el aviso "Copied…" de la barra; en la vista de pruebas, lo que está en
  // curso (texto sobre el panel y sus recuadros) y la raya de la M de congelar en la curva.
  accentLight: { line: ['background'], text: ['background'] },
  // El color de fábrica de los dibujos: sus líneas y su texto sobre el gráfico, y el de la barrita
  // del seleccionado y la etiqueta de la regla.
  drawing: { line: ['background'], text: ['background'] },
  // En la vista de pruebas, también lo que pasa (✓, Can freeze, un DSR sobre el listón) y la curva
  // DSR(N). Sobre el fondo, lo justo: 4,50:1 a 5000 K; sobre `border` no llegaría.
  up: { line: ['background'], text: ['background'], label: true },
  // También los avisos en rojo de la ficha del run.
  down: { line: ['background'], text: ['background'], label: true },
  // Los triángulos de los fills llevan un borde del color del fondo: lo que tocan es el fondo.
  buy: { line: ['background'], text: ['background'] },
  // También el listón de la curva DSR(N) de la vista de pruebas, en su recuadro.
  sell: { line: ['background'], text: ['background'] },
  level: { line: ['background'] },
  gap: { line: ['background'], text: ['background'] },
  // La paleta de los indicadores: sus líneas, con su nombre en la leyenda en su color (y el relleno
  // de las bandas, el de sus líneas tenue, que no se mide). Además, lejos de lo que hay en el
  // precio (STUDY_DISTANCE).
  ...Object.fromEntries(
    STUDY_PALETTE.map((name) => [name, { line: ['background'], text: ['background'] }]),
  ),
  // También "● server" en la barra, el servidor al día (Vig2).
  green: { line: ['background'], text: ['background'] },
  // El hueco entre las tarjetas: sin nada encima. Que la tarjeta se distinga de él, en su prueba.
  gutter: { background: true },
  // El fondo de los paneles de dockview y de la barra del run: el mismo que `background`.
  panel: { background: true },
  // Lo encendido de la fila y de Trades; el marco activo, su texto sobre la fila.
  buttonOn: { background: true },
  buttonOnText: { text: ['buttonOn', 'background'] },
  // El texto de las pestañas de dockview: se mide por la variable de dockview a la que style.css lo
  // da (la prueba de dockview, más abajo).
  tabActive: { dockview: true },
  tabHidden: { dockview: true },
  // El TPO: el POC y los bordes de la VA, en bandas sobre el fondo, y el POC con su nombre en la
  // leyenda en su gris (el de la VA, en `muted`: el suyo no llega a 4,5:1 a 5000 K); sus marcas
  // de apertura y cierre, y las velas mientras se ve: con su recorte (A1, candlebox.ts), que es
  // lo único que tocan, también encima de los bloques. Su gris es también el de la línea del
  // último precio y el fondo de su etiqueta del eje mientras se ve (TPO_CANDLES, price.ts).
  tpoPoc: { line: ['background'], text: ['background'] },
  tpoVa: { line: ['background'] },
  tpoMark: { line: ['background'] },
  tpoCandle: { line: [HALO_COLOR], label: true },
  // El IB, una barra sobre el fondo; las franjas de los single prints y de las colas, áreas sobre
  // el fondo (ronda 3c).
  tpoIb: { line: ['background'] },
  tpoSingle: { area: ['background'] },
  tpoSellTail: { area: ['background'] },
  tpoBuyTail: { area: ['background'] },
  // El perfil de volumen ≈ (ronda 3b): sus barras, dentro y fuera de la Value Area, como áreas
  // sobre el fondo, y su POC (la fila y los prolongados) como línea; con su nombre en la leyenda
  // en su magenta.
  vprofileVa: { area: ['background'] },
  vprofileOut: { area: ['background'] },
  vprofilePoc: { line: ['background'], text: ['background'] },
  // La línea de periodo de los dos perfiles a la vez (VpA): tenue a propósito, con su prueba.
  periodLine: { decorative: true },
  // El anillo de las velas de una fila del panel de trades, encima de todo (RING_DISTANCE), y el
  // borde de esa fila en la tabla.
  ring: { line: ['background'] },
  // Las líneas del run sobre el precio, con su nombre y su valor en la leyenda en su color; además,
  // lejos de lo que hay en el precio (RUN_DISTANCE).
  avgPx: { line: ['background'], text: ['background'] },
  liqPrice: { line: ['background'], text: ['background'] },
  // Las marcas del run: la pastilla (su borde y su texto, sobre el fondo, que la rellena), el
  // contorno del triángulo de la liquidación, la raya de la parada (en el precio y en la equity) y
  // lo que dicen en la leyenda; además, lejos de lo que hay en el gráfico (MARK_DISTANCE). El ocre es
  // también el ⚠ de los avisos de la barra, junto a ⤢.
  markLiq: { line: ['background'], text: ['background'] },
  markStop: { line: ['background'], text: ['background'] },
  markEnd: { text: ['background'] },
}

/** El anillo del panel de trades rodea velas con sus fills y va sobre los indicadores: tiene que
 *  distinguirse de todo eso, en todas las luces, como una línea de la paleta (`STUDY_DISTANCE`).
 *  De los indicadores, todos los colores que se pueden elegir (`STUDY_PALETTE`), no solo los de
 *  fábrica (M3, revisor de la ronda 17). */
const RING_DISTANCE = {
  min: 10,
  from: ['up', 'down', 'buy', 'sell', 'level', ...STUDY_PALETTE],
}

/** Colores de los que el anillo no llega a `RING_DISTANCE.min`, con las luces en que no llega y su
 *  porqué. Uno que ya llega en esa luz hace fallar la prueba, como uno nuevo que no llegue. */
const RING_EXCEPTIONS = {
  // ΔE 9,4 sin filtro, 8,7 a 5000 K y 7,3 a 3000 K. Cayi se queda el cian (Tb-2-a, 2026-11-23):
  // el anillo se distingue además por su forma (un aro alrededor de dos velas, no una línea), y
  // el cyan de la paleta no es de fábrica: solo lo ve junto al anillo quien lo elige.
  cyan: ['none', '5000K', '3000K'],
  // ΔE 8,2 a 3000 K: por lo mismo, pendiente de Cayi (Rg-1): ella decidió sobre el cian, no sobre
  // el verde. Si lo rechaza, se cambia el color del anillo y esta línea sobra.
  green: ['3000K'],
}

/** Las líneas del run sobre el precio (ronda 18) van con las velas, los fills, los niveles, el
 *  anillo y los indicadores de fábrica del precio (las dos EMA y la Bollinger): tienen que
 *  distinguirse de todo eso y entre ellas, en todas las luces, como una línea de la paleta. De la
 *  paleta, solo los de fábrica: los demás los elige quien los pone, y las del run se distinguen
 *  además por ir en escalera. */
const RUN_DISTANCE = {
  min: 10,
  lines: ['avgPx', 'liqPrice'],
  from: [
    'up',
    'down',
    'buy',
    'sell',
    'level',
    'ring',
    ...new Set([...DEFAULT_SETTINGS.emaColors, DEFAULT_SETTINGS.bollingerColor]),
  ],
}

/** Las marcas del run que se pintan en el gráfico (la pastilla y el contorno de la liquidación, y
 *  la pastilla y la raya de la parada): lejos de las velas, los fills (el contorno rodea una venta
 *  o una compra), los niveles, el anillo, los indicadores de fábrica, la equity y la distancia a
 *  la liquidación (la raya cruza también ese gráfico) y la línea de "Entry price (avg)". De "Liq.
 *  price", no: la liquidación va a propósito en su color. Entre ellas, también. */
const MARK_DISTANCE = {
  min: 10,
  marks: ['markLiq', 'markStop'],
  from: [...RUN_DISTANCE.from, 'accentLight', 'avgPx'],
  /** Lo que solo cuenta para una: la raya de la parada, vertical como la de los huecos (Mk-1-b:
   *  "con otro trazo"); el contorno de la liquidación no se cruza con ella. */
  also: { markStop: ['gap'] },
}

/** Lo que tiene que separarse de cada color de la paleta de los indicadores, sin filtro y con él
 *  (que no siempre acerca: apaga el azul y separa los que solo se distinguían por él): las velas,
 *  los fills y los niveles del grid, que van en el mismo gráfico, y los demás colores de la
 *  paleta, para que dos indicadores se distingan. Distancia ΔE en OKLab (×100: 1 es
 *  apenas perceptible lado a lado y 2, ya claro). Con 10, las líneas, finas, se distinguen de una
 *  vela o de otra línea; Cayi aceptó los fills de compra y venta a 12, que también se distinguen
 *  por su forma. Más no cabe: a 3000 K solo el verde, el azul claro y el violeta quedan muy lejos
 *  de todo, y el rosa, el mejor de los cálidos, se queda en 10,3 de la vela roja (los naranjas,
 *  los amarillos y los rojos no llegan). La raya de los huecos no cuenta: es vertical y
 *  discontinua (el azul claro de fábrica queda a 5,5 de ella). */
const STUDY_DISTANCE = {
  min: 10,
  // También la barra del IB y los triángulos del TPO, que van en el precio con los indicadores
  // (P5 de revisor-16).
  from: ['up', 'down', 'buy', 'sell', 'level', 'tpoIb', 'tpoMark'],
}

/** Pares de la paleta que no llegan a `STUDY_DISTANCE.min` y se quedan, con las luces en que no
 *  llegan y su porqué. Uno que ya llega en esa luz hace fallar la prueba, como un par nuevo que no
 *  llegue. */
const DISTANCE_EXCEPTIONS = {
  // ΔE 8,4 sin filtro y 9,3 a 5000 K (11,9 a 3000 K). Cayi vio los siete colores y se quedó con
  // todos: "7 está bien" (nov-2026).
  'cyan sky': ['none', '5000K'],
  // El amarillo pálido de la EMA 5 del volumen, a 3000 K, ΔE 4,5 del
  // blanco de las compras (15,4 sin filtro). Cayi acepta que se pueda elegir en cualquier EMA,
  // también del precio (Pf-1, 2026-11-27: "a"): de fábrica va solo en el panel del volumen, donde
  // no hay fills, y los fills se distinguen además por su forma (triángulos).
  'yellow buy': ['3000K'],
  // Aceptada por Cayi (Pf-1b, 2026-11-27: "a"; la pregunta decía "el amarillo #fff176 frente al
  // amarillo de las ventas, ΔE 9,8 a 3000 K (mínimo 10): aceptarlo también"; D4 de revisor-16): a
  // 3000 K, ΔE 9,8 del amarillo de las ventas (14,1 sin filtro). Por lo mismo que arriba.
  'yellow sell': ['3000K'],
  // Aceptadas por Cayi (Pf-1, 2026-11-27: "a"; la pregunta decía "se confunde con los triángulos
  // blancos de compra y un poco con el ámbar del Initial Balance"; P5 de revisor-16): del ámbar
  // de la barra del IB, ΔE 9,8 a 5000 K y 7,6 a 3000 K (11,1 sin filtro); del blanco de los
  // triángulos del TPO, 4,5 a 3000 K, como de las compras. El IB va apagado de fábrica, y la barra
  // y los triángulos son verticales y cortos, no una línea que cruza el gráfico.
  'yellow tpoIb': ['5000K', '3000K'],
  'yellow tpoMark': ['3000K'],
}

/** Una franja (`shade` o `tint`) sobre el fondo del gráfico, con y sin filtro: que se vea (ΔE en
 *  OKLab desde el fondo, como en `STUDY_DISTANCE`; 2 ya es claro) y que lo que va encima se siga
 *  viendo. Con `shade`, que no pierda contraste respecto al fondo sin ella (encargo de Cayi para la
 *  de las velas reconstruidas, nov-2026); con `tint`, que aclara y eso no lo cumpliría nunca, que
 *  siga en `MIN.line`. */
const SHADE = { on: 'background', minDistance: 2 }

/** Botones y pestañas con dos estados (style.css). Se mide, con y sin filtro:
 *  - que el encendido se vea más claro que el apagado: `on` y `off`, el color que cambia al
 *    encenderse, encendido y apagado (si no, el estado se lee al revés);
 *  - que el texto del encendido se lea sobre su relleno: `label`, [texto, relleno], con el umbral
 *    `MIN.state`.
 *  No se mide el contraste del encendido con el apagado ni con lo que lo rodea: la pastilla de
 *  LOG/AUTO no llega a 3:1 frente a su fila, y se lee por su texto, blanco frente al gris de los
 *  apagados. Lo que sigue en magenta sí se mide: "the magenta edges". */
const STATES = [
  // Hd-4 = S: lo que cambia al encenderse es el borde, de `control` a magenta.
  {
    what: 'bar buttons (.bar button.on)',
    on: 'accent',
    off: 'control',
    label: ['text', 'border'],
  },
  {
    what: 'Trades buttons (.trades button.on)',
    on: 'buttonOn',
    off: 'border',
    label: ['buttonOnText', 'buttonOn'],
  },
  // El subrayado magenta de Lab, sobre el header (apagado, no hay raya: el header).
  {
    what: 'header sites (.site .site-link.on): Lab, the active one',
    on: 'accent',
    off: 'surface',
    label: ['text', 'surface'],
  },
  {
    what: 'LOG, AUTO, ✛, 🔗, Equity, Focus (.scale-buttons, .chart-row)',
    on: 'buttonOn',
    off: 'panel',
    label: ['buttonOnText', 'buttonOn'],
  },
  {
    what: 'chart timeframe (.tf-picker)',
    on: 'buttonOnText',
    off: 'muted',
    label: ['buttonOnText', 'panel'],
  },
]

/** El número de filas de cada pestaña del panel de trades (`.trades button .count`), atenuado con
 *  su `opacity` de style.css (y la de `.trades button.on .count`, si la hay): se mide el color que
 *  queda sobre el relleno de la pestaña, apagada y encendida, como texto. */
const TAB_COUNT = {
  off: { selector: '.trades button .count', fg: 'text', bg: 'border', use: 'text' },
  on: { selector: '.trades button.on .count', fg: 'buttonOnText', bg: 'buttonOn', use: 'text' },
}

/** Etiquetas del eje que hoy no llegan, con su porqué; se arreglarán en otra ronda. Una que ya
 *  llega hace fallar la prueba, para que no se quede aquí tapando una regresión. */
const LABEL_EXCEPTIONS = {
  // El último precio de las velas alcistas: blanco sobre #28a69a, 3,00:1 sin filtro, 3,05 a
  // 5000 K y 3,21 a 3000 K. Ya era así antes de medir (nov-2026).
  up: 'last price of rising candles',
  // El último precio de las velas bajistas y la distancia a la liquidación: blanco sobre #ef5350,
  // 3,49:1 sin filtro, 3,04 a 5000 K y 2,30 a 3000 K. Ya era así antes de medir (nov-2026).
  down: 'last price of falling candles, liquidation distance',
}

/** Las pestañas de dockview, por el nombre de sus variables: en el grupo activo y en otro, la del
 *  panel a la vista y la de uno que está detrás, cada una con su texto y su fondo. */
const TAB_GROUPS = ['activegroup', 'inactivegroup']
const tabVariable = (group, panel, what) => `--dv-${group}-${panel}panel-tab-${what}`

/** '#rgb' o '#rrggbb' a canales de 0 a 1. */
function channels(color) {
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(color)?.[1]
  if (!hex) throw new Error(`${color}: solo se miden colores #rgb o #rrggbb`)
  const full = hex.length === 3 ? [...hex].map((c) => c + c).join('') : hex
  return [0, 2, 4].map((i) => Number.parseInt(full.slice(i, i + 2), 16) / 255)
}

/** `color` ('rgb(R G B / A%)', como lo da `translucent` de theme.ts) pintado sobre `under`
 *  ('#rrggbb'): el color opaco que queda, en '#rrggbb'. El canvas mezcla en sRGB, sin linealizar. */
function over(color, under) {
  const m = /^rgb\((\d+) (\d+) (\d+) \/ (\d+)%\)$/.exec(color)
  if (!m) throw new Error(`${color}: a shade must be rgb(R G B / A%)`)
  const alpha = Number(m[4]) / 100
  const below = channels(under)
  const mixed = [1, 2, 3].map((i, k) => alpha * Number(m[i]) + (1 - alpha) * below[k] * 255)
  return `#${mixed.map((v) => Math.round(v).toString(16).padStart(2, '0')).join('')}`
}

/** Un canal sRGB (de 0 a 1) en lineal. */
const linear = (v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)

/** Luminancia relativa WCAG del color visto con la luz `light` (una clave de `LIGHTS`). */
function luminance(color, light) {
  const [r, g, b] = channels(color).map((c, i) => linear(c * LIGHTS[light][i]))
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

/** Contraste WCAG entre dos colores vistos con la luz `light`. */
function contrast(a, b, light) {
  const [hi, lo] = [luminance(a, light), luminance(b, light)].sort((x, y) => y - x)
  return (hi + 0.05) / (lo + 0.05)
}

/** El color en OKLab visto con la luz `light` (de Björn Ottosson:
 *  https://bottosson.github.io/posts/oklab/). */
function oklab(color, light) {
  const [r, g, b] = channels(color).map((c, i) => linear(c * LIGHTS[light][i]))
  const [l, m, s] = [
    0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b,
    0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b,
    0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b,
  ].map(Math.cbrt)
  return [
    0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s,
    1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s,
    0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s,
  ]
}

/** La distancia ΔE entre dos colores en OKLab (×100), vistos con la luz `light`. */
function deltaE(a, b, light) {
  const [p, q] = [oklab(a, light), oklab(b, light)]
  return 100 * Math.hypot(p[0] - q[0], p[1] - q[1], p[2] - q[2])
}

/** El texto que Lightweight Charts 5.2.1 pone en una etiqueta de fondo `color`: negro si
 *  0,199·R + 0,687·G + 0,114·B > 160 (de 0 a 255), blanco si no (`rgbaToGrayscale` y
 *  `generateContrastColors` en su color.ts; revisar al subir de versión). */
function labelText(color) {
  const [r, g, b] = channels(color).map((c) => c * 255)
  return 0.199 * r + 0.687 * g + 0.114 * b > 160 ? '#000000' : '#ffffff'
}

/** Lo que no llega al umbral `MIN[use]` de `fg` sobre cada fondo: una línea por fondo y luz, con
 *  la cifra. */
function shortfalls(use, fg, backgrounds) {
  const out = []
  for (const bg of backgrounds) {
    for (const light of Object.keys(LIGHTS)) {
      const ratio = contrast(COLORS[fg], COLORS[bg], light)
      if (ratio < MIN[use][light]) {
        out.push(
          `${fg} ${COLORS[fg]} as ${use} on ${bg} ${COLORS[bg]}, ${light}: ` +
            `${ratio.toFixed(2)}:1 < ${MIN[use][light]}:1`,
        )
      }
    }
  }
  return out
}

test('the trades ring stays apart from candles, fills, levels and the study palette', () => {
  const close = RING_DISTANCE.from.flatMap((name) =>
    Object.keys(LIGHTS).flatMap((light) => {
      const d = deltaE(COLORS.ring, COLORS[name], light)
      if (d >= RING_DISTANCE.min) return []
      const excused = RING_EXCEPTIONS[name]?.includes(light) ?? false
      return [{ excused, key: `${name} ${light}`, line: `${name} ${light}: ΔE ${d.toFixed(1)}` }]
    }),
  )
  assert.deepEqual(
    close.filter((c) => !c.excused).map((c) => c.line),
    [],
    'ring too close to',
  )
  assert.deepEqual(
    Object.entries(RING_EXCEPTIONS)
      .flatMap(([name, lights]) => lights.map((light) => `${name} ${light}`))
      .filter((key) => !close.some((c) => c.key === key)),
    [],
    'ring exceptions that already pass: remove them from RING_EXCEPTIONS',
  )
})

test('the run lines stay apart from candles, fills, levels, the ring, the factory studies and each other', () => {
  const pairs = RUN_DISTANCE.lines.flatMap((line, k) =>
    [...RUN_DISTANCE.from, ...RUN_DISTANCE.lines.slice(k + 1)].map((other) => [line, other]),
  )
  const close = pairs.flatMap(([line, other]) =>
    Object.keys(LIGHTS).flatMap((light) => {
      const d = deltaE(COLORS[line], COLORS[other], light)
      return d < RUN_DISTANCE.min ? [`${line} ${other} ${light}: ΔE ${d.toFixed(1)}`] : []
    }),
  )
  assert.deepEqual(close, [], 'run line too close to')
})

test('the run marks stay apart from what is on the charts and from each other', () => {
  const pairs = MARK_DISTANCE.marks.flatMap((mark, k) =>
    [
      ...MARK_DISTANCE.from,
      ...(MARK_DISTANCE.also[mark] ?? []),
      ...MARK_DISTANCE.marks.slice(k + 1),
    ].map((other) => [mark, other]),
  )
  const close = pairs.flatMap(([mark, other]) =>
    Object.keys(LIGHTS).flatMap((light) => {
      const d = deltaE(COLORS[mark], COLORS[other], light)
      return d < MARK_DISTANCE.min ? [`${mark} ${other} ${light}: ΔE ${d.toFixed(1)}`] : []
    }),
  )
  assert.deepEqual(close, [], 'run mark too close to')
})

test('every theme colour declares its role', () => {
  assert.deepEqual(
    Object.keys(COLORS).filter((name) => !(name in ROLES)),
    [],
    'colours without a role in ROLES (contrast.test.mjs)',
  )
  assert.deepEqual(
    Object.keys(ROLES).filter((name) => !(name in COLORS)),
    [],
    'roles of colours that are no longer in theme.ts',
  )
})

test('text, lines and areas are measured on backgrounds', () => {
  const notBackgrounds = Object.entries(ROLES).flatMap(([name, role]) =>
    [...(role.text ?? []), ...(role.line ?? []), ...(role.area ?? [])]
      .filter((bg) => !(bg in COLORS) || !ROLES[bg]?.background)
      .map((bg) => `${name}: ${bg}`),
  )
  assert.deepEqual(notBackgrounds, [], 'backgrounds that are not a background')
})

test('one ground: the header, the cards and the charts are the same colour', () => {
  // Cayi, 2026-12-29: el de la cabecera, en todo el panel. Mientras sea así, lo que se mide sobre
  // `background` vale para los tres (ROLES); si un día se separan, cada papel vuelve a decir los suyos.
  const { background, surface, panel } = COLORS
  assert.deepEqual([background, surface, panel], ['#1e222d', '#1e222d', '#1e222d'])
})

test('the grid and the rules between blocks show, faint, and the grid less than them', () => {
  // Decorativas, sin mínimo de WCAG. La cuadrícula, 1,14 / 1,12 / 1,09:1, como la de antes sobre su
  // fondo (1,15 / 1,13 / 1,09); las rayas (`border`), 1,17 / 1,15 / 1,11.
  for (const light of Object.keys(LIGHTS)) {
    const [grid, border] = [COLORS.grid, COLORS.border].map((c) => {
      assert.ok(luminance(c, light) > luminance(COLORS.background, light), `lighter, ${light}`)
      return contrast(c, COLORS.background, light)
    })
    assert.ok(grid >= 1.08 && grid < border && border <= 1.25, `${light}: ${grid}, ${border}`)
  }
})

test('the cards stand out from the gutter between them, in every light', () => {
  // Es un fondo contra otro, sin mínimo de WCAG: que la tarjeta, y el gráfico, que llega a su borde,
  // sean siempre lo claro: 1,22:1 sin filtro y 1,13 a 3000 K (Binance, 1,11).
  const failures = ['panel', 'background'].flatMap((card) =>
    Object.keys(LIGHTS)
      .filter((light) => luminance(COLORS[card], light) <= luminance(COLORS.gutter, light))
      .map((light) => `${card} is not lighter than the gutter, ${light}`),
  )
  assert.deepEqual(failures, [])
  const ratio = contrast(COLORS.panel, COLORS.gutter, '3000K')
  assert.ok(ratio > 1.12, `panel on gutter, 3000K: ${ratio.toFixed(2)}:1`)
})

test('text, lines and areas reach the thresholds, without and with the filter', () => {
  const failures = Object.entries(ROLES).flatMap(([name, role]) => [
    ...shortfalls('text', name, role.text ?? []),
    ...shortfalls('line', name, role.line ?? []),
    ...shortfalls('area', name, role.area ?? []),
  ])
  assert.deepEqual(failures, [])
})

/** Lo que falla de las franjas con el papel `kind` (`shade` o `tint`), en cada luz: que no se
 *  vean y, de cada color que va encima, lo que diga `overFails(fg, strip, light)`, con `strip` la
 *  franja ya pintada sobre el fondo. */
function stripFailures(kind, overFails) {
  return Object.entries(ROLES)
    .filter(([, role]) => role[kind])
    .flatMap(([name, role]) => {
      const bg = COLORS[SHADE.on]
      const strip = over(COLORS[name], bg)
      return Object.keys(LIGHTS).flatMap((light) => {
        const out = []
        const d = deltaE(strip, bg, light)
        if (d < SHADE.minDistance)
          out.push(`${name} on ${SHADE.on}, ${light}: ΔE ${d.toFixed(1)} < ${SHADE.minDistance}`)
        for (const fg of role[kind]) {
          const failure = overFails(fg, strip, light)
          if (failure) out.push(`${fg} on ${name} ${strip}, ${light}: ${failure}`)
        }
        return out
      })
    })
}

test('a shade shows on the chart and what goes over it keeps its contrast, in every light', () => {
  const failures = stripFailures('shade', (fg, strip, light) => {
    const bg = COLORS[SHADE.on]
    const [on, off] = [contrast(COLORS[fg], strip, light), contrast(COLORS[fg], bg, light)]
    return on < off ? `${on.toFixed(2)}:1 < ${off.toFixed(2)}:1 on ${SHADE.on}` : null
  })
  assert.ok(Object.values(ROLES).some((role) => role.shade))
  assert.deepEqual(failures, [])
})

test('a tint shows on the chart and the lines over it still reach theirs, in every light', () => {
  const failures = stripFailures('tint', (fg, strip, light) => {
    const ratio = contrast(COLORS[fg], strip, light)
    return ratio < MIN.line[light] ? `${ratio.toFixed(2)}:1 < ${MIN.line[light]}:1` : null
  })
  assert.ok(Object.values(ROLES).some((role) => role.tint))
  assert.deepEqual(failures, [])
})

test('the study palette stays apart from candles, fills, levels and itself, in every light', () => {
  const pairs = STUDY_PALETTE.flatMap((name, i) => [
    ...STUDY_DISTANCE.from.map((other) => [name, other]),
    ...STUDY_PALETTE.slice(i + 1).map((other) => [name, other]),
  ])
  const close = pairs.flatMap(([a, b]) =>
    Object.keys(LIGHTS)
      .map((light) => [light, deltaE(COLORS[a], COLORS[b], light)])
      .filter(([, d]) => d < STUDY_DISTANCE.min)
      .map(([light, d]) => ({
        excused: DISTANCE_EXCEPTIONS[`${a} ${b}`]?.includes(light) ?? false,
        line: `${a} ${COLORS[a]} and ${b} ${COLORS[b]}, ${light}: ΔE ${d.toFixed(1)}`,
        key: `${a} ${b} ${light}`,
      })),
  )
  assert.deepEqual(
    close.filter((c) => !c.excused).map((c) => c.line),
    [],
    `closer than ΔE ${STUDY_DISTANCE.min}`,
  )
  assert.deepEqual(
    Object.entries(DISTANCE_EXCEPTIONS)
      .flatMap(([pair, lights]) => lights.map((light) => `${pair} ${light}`))
      .filter((key) => !close.some((c) => c.key === key)),
    [],
    'distance exceptions that already pass: remove them from DISTANCE_EXCEPTIONS',
  )
})

test('axis labels: the text Lightweight Charts picks reads on the label colour', () => {
  const labels = Object.keys(ROLES).filter((name) => ROLES[name].label)
  const failing = labels.flatMap((name) =>
    Object.keys(LIGHTS)
      .map((light) => [light, contrast(labelText(COLORS[name]), COLORS[name], light)])
      .filter(([light, ratio]) => ratio < MIN.text[light])
      .map(([light, ratio]) => ({
        name,
        line:
          `${labelText(COLORS[name])} on ${name} ${COLORS[name]} (axis label), ${light}: ` +
          `${ratio.toFixed(2)}:1 < ${MIN.text[light]}:1`,
      })),
  )
  assert.deepEqual(
    failing.filter(({ name }) => !(name in LABEL_EXCEPTIONS)).map(({ line }) => line),
    [],
  )
  assert.deepEqual(
    Object.keys(LABEL_EXCEPTIONS).filter((name) => !failing.some((f) => f.name === name)),
    [],
    'label exceptions that already pass: remove them from LABEL_EXCEPTIONS',
  )
})

test('the drawing swatches read as lines on the chart, in every light', () => {
  const short = SWATCHES.filter((color) =>
    Object.keys(LIGHTS).some(
      (light) => contrast(color, COLORS.background, light) < MIN.line[light],
    ),
  )
  // Pendiente, ronda de dibujos: el morado, 3,30 / 3,08 / 2,77:1 (sobre el fondo de antes, 3,72 / 3,42 /
  // 2,99, tampoco llegaba). Un dibujo guarda su color en hexadecimal.
  assert.deepEqual(short, ['#ab47bc'])
})

test('a button looks lighter on than off, and its text reads on its fill', () => {
  const failures = STATES.flatMap(({ what, on, off, label: [fg, bg] }) => [
    ...Object.keys(LIGHTS)
      .filter((light) => luminance(COLORS[on], light) <= luminance(COLORS[off], light))
      .map((light) => `${what}, ${light}: on ${COLORS[on]} is not lighter than off ${COLORS[off]}`),
    ...shortfalls('state', fg, [bg]),
  ])
  assert.deepEqual(failures, [])
})

/** `fg` con opacidad `alpha` sobre `bg` (los dos '#rrggbb'): el color opaco que queda, mezclado en
 *  sRGB, como el navegador. */
function faded(fg, alpha, bg) {
  const [a, b] = [channels(fg), channels(bg)]
  const mixed = a.map((c, i) => alpha * c + (1 - alpha) * b[i])
  return `#${mixed
    .map((v) =>
      Math.round(v * 255)
        .toString(16)
        .padStart(2, '0'),
    )
    .join('')}`
}

test('the row count of the trades view tabs reads on its tab, on and off', () => {
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  /** La `opacity` de la regla de `selector`; undefined si no hay regla, null si no la lleva. */
  const opacityOf = (selector) => {
    const rule = css.split('}').find((r) => r.split('{')[0].trim() === selector)
    if (rule === undefined) return undefined
    const m = /opacity:\s*([\d.]+)/.exec(rule)
    return m ? Number(m[1]) : null
  }
  const off = opacityOf(TAB_COUNT.off.selector)
  assert.notEqual(off, undefined, `style.css has no ${TAB_COUNT.off.selector}`)
  const alpha = { off: off ?? 1, on: opacityOf(TAB_COUNT.on.selector) ?? off ?? 1 }
  const failures = Object.entries(TAB_COUNT).flatMap(([state, { fg, bg, use }]) =>
    Object.keys(LIGHTS).flatMap((light) => {
      const ratio = contrast(faded(COLORS[fg], alpha[state], COLORS[bg]), COLORS[bg], light)
      return ratio < MIN[use][light]
        ? [`${state}, ${light}: ${fg} at ${alpha[state]} on ${bg}, ${ratio.toFixed(2)}:1`]
        : []
    }),
  )
  assert.deepEqual(failures, [])
})

/** La regla de style.css que les da otro color a las pestañas de detrás con el ratón encima. */
const TAB_HOVER = '.dock .dv-tab:hover'

/** Las variables de dockview de la regla `selector` de style.css y el color de theme.ts que les da
 *  cada una (`--dv-…: var(--color)`). */
function ourDockviewColours(selector = ':root .dockview-theme-dark') {
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rule = css.split(`\n${selector} {`)[1]?.split('}')[0]
  assert.ok(rule, `style.css has no ${selector}`)
  const set = [...rule.matchAll(/(--dv-[\w-]+):\s*([^;]+);/g)]
  const notTheme = set.filter(([, , value]) => !/^var\(--\w+\)$/.test(value.trim()))
  assert.deepEqual(
    notTheme.map(([decl]) => decl),
    [],
    'dockview variables must take a theme colour: var(--name)',
  )
  return Object.fromEntries(set.map(([, name, value]) => [name, value.trim().slice(6, -1)]))
}

test('the dockview colours of style.css are variables of its dark theme', () => {
  // Si dockview cambia el nombre de una, la nuestra no pinta nada y la prueba mediría otro color.
  const ours = ourDockviewColours()
  // Las declaraciones de las reglas de su tema oscuro (hay varias con ese selector).
  const dark = [...dockviewCss().matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter(([, selector]) => selector.includes('.dockview-theme-dark'))
    .map(([, , body]) => body)
    .join('')
  assert.ok(Object.keys(ours).length > 0)
  assert.deepEqual(
    Object.keys(ours).filter((name) => !dark.includes(`${name}:`)),
    [],
  )
  assert.deepEqual(
    Object.values(ours).filter((colour) => !(colour in COLORS)),
    [],
    'not theme colours',
  )
  const used = new Set(Object.values(ours))
  assert.deepEqual(
    Object.keys(ROLES).filter((name) => ROLES[name].dockview && !used.has(name)),
    [],
    'dockview colours that no dockview variable takes',
  )
})

test('no other rule of style.css sets a dockview variable', () => {
  // Las dos reglas que se miden, y ninguna más: una suelta pintaría un color sin medir.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const measured = [ourDockviewColours(), ourDockviewColours(TAB_HOVER)]
  assert.equal(
    [...css.matchAll(/--dv-[\w-]+:/g)].length,
    measured.reduce((n, set) => n + Object.keys(set).length, 0),
  )
})

test('a tab behind another, with the mouse over it: a chip lighter than the bar, with its text', () => {
  const hover = ourDockviewColours(TAB_HOVER)
  const failures = TAB_GROUPS.flatMap((group) => {
    const [text, chip] = ['color', 'background-color'].map(
      (w) => hover[tabVariable(group, 'hidden', w)],
    )
    assert.ok(text && chip, `${TAB_HOVER} does not set ${group}`)
    return [
      ...shortfalls('text', text, [chip]),
      ...Object.keys(LIGHTS)
        .filter((light) => luminance(COLORS[chip], light) <= luminance(COLORS.panel, light))
        .map((light) => `${group}, ${light}: ${chip} is not lighter than the bar`),
    ]
  })
  assert.deepEqual(failures, [])
})

test('the tab in view looks the same in every group, and its chip is lighter than a hovered one', () => {
  // Cayi, 2026-12-29: dos estados y ya. El chip, 1,40:1 sobre la barra sin filtro y 1,25 a 3000 K; el
  // de una de detrás con el ratón encima, 1,17 y 1,11.
  const [ours, hover] = [ourDockviewColours(), ourDockviewColours(TAB_HOVER)]
  const looks = (group) =>
    ['background-color', 'color'].map((what) => ours[tabVariable(group, 'visible', what)])
  assert.deepEqual(looks('inactivegroup'), looks('activegroup'))
  const [chip] = looks('activegroup')
  for (const group of TAB_GROUPS) {
    const under = hover[tabVariable(group, 'hidden', 'background-color')]
    for (const light of Object.keys(LIGHTS)) {
      const [seen, passing] = [chip, under].map((c) => contrast(COLORS[c], COLORS.panel, light))
      assert.ok(
        seen >= 1.25 && passing < seen - 0.1,
        `${light}: ${chip} ${seen}, ${under} ${passing}`,
      )
    }
  }
})

test('dockview tabs, with the colours style.css gives them', () => {
  // Con los nombres de dockview: cruzar dos variables en style.css cambia lo que se mide.
  const ours = ourDockviewColours()
  assert.equal(ours['--dv-group-view-background-color'], 'panel', 'the panels are on `panel`')
  const colour = (group, panel, what) => {
    const name = tabVariable(group, panel, what)
    assert.ok(name in ours, `style.css does not set ${name}`)
    return ours[name]
  }
  const failures = TAB_GROUPS.flatMap((group) => {
    const [visible, hidden] = ['visible', 'hidden'].map((panel) => colour(group, panel, 'color'))
    return [
      ...['visible', 'hidden'].flatMap((panel) =>
        shortfalls('text', colour(group, panel, 'color'), [
          colour(group, panel, 'background-color'),
        ]),
      ),
      // La pestaña del panel a la vista, más clara que la de uno de detrás.
      ...Object.keys(LIGHTS)
        .filter((light) => luminance(COLORS[visible], light) <= luminance(COLORS[hidden], light))
        .map((light) => `${group}, ${light}: tab in view ${visible} not lighter than ${hidden}`),
    ]
  })
  assert.deepEqual(failures, [])
})

test('volume bars: each choice reads as an area, and the left-out colours do not', () => {
  const failures = VOLUME_PALETTE.flatMap((name) =>
    Object.keys(LIGHTS)
      .map((light) => [light, contrast(VOLUME_BARS[name], COLORS.background, light)])
      .filter(([light, ratio]) => ratio < MIN.area[light])
      .map(([light, ratio]) => `${name} ${VOLUME_BARS[name]}, ${light}: ${ratio.toFixed(2)}:1`),
  )
  assert.deepEqual(failures, [])
  // Lo que se queda fuera, por no llegar: si un día llega, puede entrar (el fucsia, 1,93:1 a
  // 5000 K).
  const left = ['up', 'down', ...STUDY_PALETTE].filter((name) => !VOLUME_PALETTE.includes(name))
  const reaching = left.filter((name) =>
    Object.keys(LIGHTS).every(
      (light) => contrast(halfTone(COLORS[name]), COLORS.background, light) >= MIN.area[light],
    ),
  )
  assert.deepEqual(reaching, [], 'left out of VOLUME_PALETTE, yet they reach MIN.area')
})

test('volume bars: the factory ones are the candle colours at half tone', () => {
  // Las de antes de poder elegirlas (theme.ts, nov-2026), mezcladas con el fondo de ahora (hasta el
  // 2026-12-29, sobre #131722, #1d5f5e y #813539).
  assert.deepEqual(
    DEFAULT_SETTINGS.volumeColors.map((name) => VOLUME_BARS[name]),
    ['#236464', '#873b3f'],
  )
})

test('volume EMAs: the factory colours read as lines over the factory bars, in every light', () => {
  // Col-2: amarillo y rosa. El amarillo, sobre la barra de subida y la de
  // bajada, 5,88 y 6,63:1 sin filtro y 5,57 y 4,75 a 3000 K; sobre el fondo, 13,69 y 9,43; del
  // rosa, a ΔE 32,1 sin filtro y 16,8 a 3000 K. El rosa, lo justo: 3,23:1 sobre la de bajada a
  // 3000 K.
  assert.deepEqual(DEFAULT_SETTINGS.volumeEmaColors, ['yellow', 'pink'])
  assert.deepEqual(shortfalls('line', 'yellow', ['background']), [])
  const bars = DEFAULT_SETTINGS.volumeColors.map((name) => VOLUME_BARS[name])
  const failures = DEFAULT_SETTINGS.volumeEmaColors.flatMap((name) =>
    bars.flatMap((bar) =>
      Object.keys(LIGHTS)
        .map((light) => [light, contrast(COLORS[name], bar, light)])
        .filter(([light, ratio]) => ratio < MIN.line[light])
        .map(([light, ratio]) => `${name} over ${bar}, ${light}: ${ratio.toFixed(2)}:1`),
    ),
  )
  assert.deepEqual(failures, [])
  const [a, b] = DEFAULT_SETTINGS.volumeEmaColors
  const apart = Object.keys(LIGHTS).map((light) => deltaE(COLORS[a], COLORS[b], light))
  assert.ok(
    apart.every((d) => d >= STUDY_DISTANCE.min),
    `the two volume EMAs apart: ΔE ${apart.map((d) => d.toFixed(1))}`,
  )
})

test('the TPO rainbow shows on the chart in every light, also its last blues (As-3a)', () => {
  // Cada bloque, como un área sobre el fondo del gráfico.
  const failures = TPO_RAINBOW.flatMap((color, i) =>
    Object.keys(LIGHTS)
      .map((light) => [light, contrast(color, COLORS.background, light)])
      .filter(([light, ratio]) => ratio < MIN.area[light])
      .map(([light, ratio]) => `step ${i} ${color}, ${light}: ${ratio.toFixed(2)}:1`),
  )
  assert.deepEqual(failures, [])
  // El azul puro de la maqueta se quedaba en 1,1:1 a 3000 K (1-fina-3000k.png); el aclarado, 2:1
  // o más.
  assert.ok(contrast('#0000ff', COLORS.background, '3000K') < 1.2)
  const last = TPO_RAINBOW.at(-1)
  assert.ok(contrast(last, COLORS.background, '3000K') >= 2, `${last} at 3000K`)
})

test('the volume profile: inside the VA brighter than outside, and its POC apart from both', () => {
  for (const light of Object.keys(LIGHTS)) {
    const [va, out, poc] = [COLORS.vprofileVa, COLORS.vprofileOut, COLORS.vprofilePoc]
    assert.ok(luminance(va, light) > luminance(out, light), `VA over outside, ${light}`)
    assert.ok(deltaE(va, out, light) >= 5, `VA and outside apart, ${light}`)
    for (const bar of [va, out])
      assert.ok(deltaE(poc, bar, light) >= STUDY_DISTANCE.min, `POC apart from ${bar}, ${light}`)
    // Y lejos del gris del POC del TPO, que puede ir al lado.
    assert.ok(deltaE(poc, COLORS.tpoPoc, light) >= STUDY_DISTANCE.min, `POC vs TPO POC, ${light}`)
  }
})

test('the period line between the two profiles shows at 3000K without competing with them (VpA)', () => {
  // Con el TPO y el perfil de volumen a la vez, una línea de 1 px entre el de volumen de un periodo
  // y el TPO del siguiente. Se ve en las tres luces (1,78 / 1,67 /
  // 1,50:1 sobre el fondo, ΔE 15,5 / 14,6 / 13,1) y queda por debajo de lo más tenue de los
  // perfiles, el azul de fuera de la VA (2,33 / 2,06 / 1,63:1), y del gris de los bordes de la VA.
  const { periodLine, background, vprofileOut, tpoVa } = COLORS
  for (const light of Object.keys(LIGHTS)) {
    const own = contrast(periodLine, background, light)
    assert.ok(own >= MIN.area['3000K'], `seen: ${own.toFixed(2)}:1, ${light}`)
    assert.ok(deltaE(periodLine, background, light) >= 10, `apart from the background, ${light}`)
    for (const louder of [vprofileOut, tpoVa])
      assert.ok(own < contrast(louder, background, light), `quieter than ${louder}, ${light}`)
  }
})

test('the single prints, the tails and the IB stay apart from the gray bands and each other', () => {
  const { tpoSingle, tpoSellTail, tpoBuyTail, tpoIb, tpoVa, tpoPoc, tpoMark } = COLORS
  for (const light of Object.keys(LIGHTS)) {
    // Las franjas, lejos de las bandas grises del POC y la VA, que cruzan el mismo perfil.
    for (const band of [tpoSingle, tpoSellTail, tpoBuyTail])
      for (const gray of [tpoVa, tpoPoc])
        assert.ok(deltaE(band, gray, light) >= 10, `${band} vs ${gray}, ${light}`)
    // Las dos colas, distintas entre sí y del gris de los single prints.
    assert.ok(deltaE(tpoSellTail, tpoBuyTail, light) >= 15, `tails apart, ${light}`)
    for (const tail of [tpoSellTail, tpoBuyTail])
      assert.ok(deltaE(tail, tpoSingle, light) >= 10, `${tail} vs single prints, ${light}`)
    // El IB, lejos del blanco de los triángulos, que van a su lado.
    assert.ok(deltaE(tpoIb, tpoMark, light) >= 10, `IB vs marks, ${light}`)
  }
})

test('the gray candles touch only their halo, the chart background, never the TPO (A1)', () => {
  // El recorte es del color del fondo del gráfico (un fondo en ROLES), así que la vela gris se lee
  // encima del TPO como fuera de él (10,71:1 sin filtro, 9,29 a 5000 K y 7,01 a 3000 K), y ningún
  // color del TPO ni del perfil de volumen tiene que separarse de ella.
  assert.equal(HALO_COLOR, 'background')
  assert.deepEqual(shortfalls('line', 'tpoCandle', [HALO_COLOR]), [])
  // Sin el recorte no se leería: sobre el bloque más claro del arco, en 1,02:1 sin filtro y en
  // 1,00:1 a 3000 K, y sobre las bandas grises del POC, en 1,38:1 y 1,35:1.
  const bare = Math.min(...TPO_RAINBOW.map((block) => contrast(COLORS.tpoCandle, block, '3000K')))
  assert.ok(bare < 1.1, `gray candle on the lightest block, 3000K: ${bare}`)
  assert.ok(contrast(COLORS.tpoCandle, COLORS.tpoPoc, '3000K') < 1.5)
})

test('over the volume profile alone, the green and red candles touch only their halo too (VpG)', () => {
  // Con el perfil de volumen solo, las velas van de color y con el mismo recorte que las grises:
  // tocan solo el fondo, como fuera del perfil (la verde, 5,30:1 sin
  // filtro, 4,50 a 5000 K y 3,19 a 3000 K; la roja, 4,56, 4,51 y 4,45).
  for (const candle of ['up', 'down']) {
    assert.ok(ROLES[candle].line.includes(HALO_COLOR), `${candle} is measured on its halo`)
    assert.deepEqual(shortfalls('line', candle, [HALO_COLOR]), [])
  }
  // Sin el recorte no llegarían a 3:1 sobre ninguno de sus colores, en ninguna luz: medido el
  // 2026-11-25, la verde se queda en 1,54:1 sobre el azul de la VA a 3000 K y la roja en 1,03:1
  // sobre el POC magenta.
  const profile = [COLORS.vprofileVa, COLORS.vprofileOut, COLORS.vprofilePoc]
  for (const candle of [COLORS.up, COLORS.down])
    for (const bar of profile)
      for (const light of Object.keys(LIGHTS))
        assert.ok(contrast(candle, bar, light) < 3, `${candle} on ${bar}, ${light}`)
})

test('the TPO letters read on their blocks and on the gray bands, in every light', () => {
  // La de cada bloque (TPO_INK) y la negra de las celdas grises, al 3:1 de un estado.
  const pairs = [
    ...TPO_RAINBOW.map((color) => [TPO_INK[color], color]),
    ['#000000', COLORS.tpoPoc],
    ['#000000', COLORS.tpoVa],
  ]
  const failures = pairs.flatMap(([ink, block]) =>
    Object.keys(LIGHTS)
      .map((light) => [light, contrast(ink, block, light)])
      .filter(([light, ratio]) => ratio < MIN.state[light])
      .map(([light, ratio]) => `${ink} on ${block}, ${light}: ${ratio.toFixed(2)}:1`),
  )
  assert.deepEqual(failures, [])
})

/** Las reglas de `css`, en orden y sin comentarios: sus selectores y sus declaraciones, con los
 *  espacios normalizados. Las de dentro de un @media salen como las demás, sin él. */
function cssRules(css) {
  const squeeze = (text) => text.trim().replace(/\s+/g, ' ')
  return [...css.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(
    ([, selectors, body]) => ({
      selectors: selectors.split(',').map(squeeze),
      declarations: body.split(';').map(squeeze).filter(Boolean),
    }),
  )
}

test('the legend: bare it does not read over the TPO, lit on hover it does over anything (Ley-b)', () => {
  // Al pasar el ratón, la fila que señala (también la del volumen o la del %B sobre su panel) lleva
  // un fondo opaco (style.css), con cualquier cosa detrás (2026-11-25): lo de debajo no cuenta, y
  // cada texto de la leyenda tiene que leerse sobre él como texto. Solo cinco reglas las tocan: las
  // de siempre (una fila cualquiera y las que van sobre sus paneles), sin fondo ni nada que cambie
  // cómo se ve el texto, la encendida, que solo dice qué fondo, y la que lo pinta (y las de recogida, que ocultan).
  // Otra regla, también una posterior, o algo más en la encendida (una opacidad), cambiaría lo que
  // se mide aquí.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rules = cssRules(css).filter((r) =>
    r.selectors.some((s) => s.includes('.legend-row') || s.includes('.in-pane')),
  )
  // La que recoge la leyenda, o le hace ceder lo que no cabe, nombra las filas sobre sus paneles solo
  // para dejarlas (12-18): sus demás selectores son de lo que oculta.
  const hidden = rules.find((r) =>
    r.selectors.includes('.legend.collapsed .legend-notes'),
  )?.selectors
  assert.ok(hidden?.every((s) => /^\.legend(\.collapsed|\[data-yielded="[123]"\]) /.test(s)))
  assert.deepEqual(
    rules.map((r) => r.selectors),
    [
      ['.legend .study-row:not(.in-pane)'],
      ['.legend .legend-row'],
      ['.legend .legend-row.lit:not(.see-through)', '.legend .legend-row.keyed'],
      ['.legend .legend-row:not(.study-row)', '.legend .in-pane'],
      ['.legend .study-row.in-pane'],
      hidden,
      ['.legend.collapsed .in-pane::before'],
    ],
    'only the bare rules and the lit one style the legend backdrop',
  )
  const [columnRule, bareRule, litRule, paintRule, inPaneRule, foldRule, nameRule] = rules
  assert.deepEqual(foldRule.declarations, ['display: none'], 'collapsing only hides')
  // Recogida, la fila de una franja dice su nombre, en el gris de los textos tenues (LEGEND_TEXT).
  assert.deepEqual(nameRule.declarations, ['content: attr(data-name)', 'color: var(--muted)'])
  for (const rule of [columnRule, bareRule, inPaneRule]) {
    const looks = rule.declarations.filter((d) =>
      /^(background|opacity|color|filter|mix-blend-mode)\b/.test(d),
    )
    assert.deepEqual(looks, [], 'the bare legend has no backdrop and keeps its text as it is')
  }
  assert.equal(
    litRule.declarations.length,
    1,
    `the lit rule only sets its backdrop: ${litRule.declarations}`,
  )
  // Quién lo pinta: la fila entera o, en las de encima de las velas, solo su texto y sus iconos
  // (Ley-1 = b), con el gráfico a la vista entre los dos.
  const paint = 'background: var(--backdrop, transparent)'
  assert.deepEqual(paintRule.declarations, [paint])
  for (const part of ['.legend .study-items', '.legend .study-controls'])
    assert.ok(
      cssRules(css)
        .find((r) => r.selectors.join() === part)
        ?.declarations.includes(paint),
      part,
    )
  const lit = /^--backdrop: var\(--(\w+)\)$/.exec(litRule.declarations[0])?.[1]
  assert.equal(lit, 'background', 'the lit legend takes the chart background, opaque')
  const failures = LEGEND_TEXT.flatMap((name) =>
    Object.keys(LIGHTS)
      .map((light) => [light, contrast(COLORS[name], COLORS[lit], light)])
      .filter(([light, ratio]) => ratio < MIN.text[light])
      .map(([light, ratio]) => `${name} on ${lit}, ${light}: ${ratio.toFixed(2)}:1`),
  )
  assert.deepEqual(failures, [])
  // Sin fondo, como lo pidió Cayi, y sin trazo en las letras (2026-11-25: "No, la idea es que
  // moleste lo menos posible"): sobre el bloque más claro del arco no se lee, un límite conocido y
  // aceptado. Medido el 2026-11-24, el texto de fábrica se queda en 1,02:1 sin filtro y a 5000 K y
  // en 1,00:1 a 3000 K (sobre el verde lima), y sobre las velas grises del TPO, de su mismo color,
  // en 1:1.
  const bare = Math.min(...TPO_RAINBOW.map((block) => contrast(COLORS.text, block, '3000K')))
  assert.ok(bare < 1.5, `text on the lightest block without backdrop, 3000K: ${bare}`)
})

test('the collapsed legend, its dot and its card read on the chart background', () => {
  // De style.css: el color del punto, el de la línea recogida ("15m"), el de los nombres y el del
  // nombre solo de una franja, sobre el fondo del gráfico; y la ficha, con ese fondo, opaco.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rules = cssRules(css)
  const value = (selector, property) =>
    /var\(--(\w+)\)/.exec(
      rules
        .find((r) => r.selectors.includes(selector))
        ?.declarations.find((d) => d.startsWith(`${property}:`)) ?? '',
    )?.[1]
  // La señal de los avisos: naranja con lo de los datos, magenta con una parada y ⚠ ocre con una
  // liquidación. Se distinguen por el color en cualquier luz (MARK_DISTANCE; a 3000 K, el ocre y el
  // naranja se quedan en ΔE 14,8, poco para un punto), y la liquidación, además, por la forma.
  const signs = ['', '[data-alert="stop"]', '[data-alert="liquidation"]'].map((which) =>
    value(`.legend .legend-dot${which}::before`, 'background'),
  )
  assert.deepEqual(signs, ['helpWarn', 'markStop', 'markLiq'])
  for (const [i, sign] of signs.entries()) {
    assert.deepEqual(shortfalls('line', sign, ['background']), [])
    for (const other of signs.slice(i + 1))
      for (const light of Object.keys(LIGHTS))
        assert.ok(
          deltaE(COLORS[sign], COLORS[other], light) >= MARK_DISTANCE.min,
          `${sign} ${other}`,
        )
  }
  const liquidated = rules.find((r) =>
    r.selectors.includes('.legend .legend-dot[data-alert="liquidation"]::before'),
  )
  assert.ok(liquidated.declarations.some((d) => d.startsWith('mask: url(')))
  // La de los avisos de la barra, maximizado (baralert.ts), con esos dos dibujos.
  assert.ok(liquidated.selectors.includes('.group-actions .bar-alert[data-alert="severe"]::before'))
  assert.equal(value('.group-actions .bar-alert::before', 'background'), 'helpWarn')
  assert.equal(value('.legend.collapsed .legend-said', 'color'), 'text')
  assert.equal(value('.legend .study-name', 'color'), 'muted')
  assert.equal(value('.legend.collapsed .in-pane::before', 'color'), 'muted')
  for (const name of ['text', 'muted'])
    assert.deepEqual(shortfalls('text', name, ['background']), [])
  // Un indicador cuyo color es el gris de los nombres va en el del texto (studylegend.ts).
  assert.equal(COLORS.text === COLORS.muted, false)
  assert.equal(value('.legend-card', 'background'), 'background')
  for (const selector of ['.legend-card', '.legend-card .muted', '.legend-card .mark-liquidation'])
    assert.deepEqual(shortfalls('text', value(selector, 'color'), ['background']), [])
})

test('the legend dimmed while drawing still shows, without competing with the drawing', () => {
  // Atenuada no se lee como texto, pero se tiene que ver qué hay: como un área (MIN.area).
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rule = cssRules(css).find((r) => r.selectors.includes('.chart-section.drawing .legend'))
  // Con ella, el aviso de los dibujos y FREE, que tampoco se pueden pulsar.
  assert.deepEqual(rule?.selectors, [
    '.chart-section.drawing .legend',
    '.chart-section.drawing .drawing-notice',
    '.chart-section.drawing .chart-free',
  ])
  const opacity = Number(/^opacity: ([\d.]+)$/.exec(rule?.declarations.join() ?? '')?.[1])
  assert.ok(opacity < 0.7, `it steps back: opacity ${opacity}`)
  const translucent = (color) => {
    const [r, g, b] = channels(color).map((v) => Math.round(v * 255))
    return `rgb(${r} ${g} ${b} / ${Math.round(opacity * 100)}%)`
  }
  const failures = LEGEND_TEXT.flatMap((name) =>
    Object.keys(LIGHTS)
      .map((light) => [
        light,
        contrast(over(translucent(COLORS[name]), COLORS.background), COLORS.background, light),
      ])
      .filter(([light, ratio]) => ratio < MIN.area[light])
      .map(([light, ratio]) => `${name} dimmed, ${light}: ${ratio.toFixed(2)}:1`),
  )
  // Esos dos llevan su texto (`sell`) y su fondo (`panel`), los dos atenuados, sobre el gráfico.
  const under = faded(COLORS.panel, opacity, COLORS.background)
  for (const light of Object.keys(LIGHTS)) {
    const ratio = contrast(faded(COLORS.sell, opacity, COLORS.background), under, light)
    if (ratio < MIN.area[light]) failures.push(`sell dimmed, ${light}: ${ratio.toFixed(2)}:1`)
  }
  assert.deepEqual(failures, [])
})

/** El filete entre las filas de una tarjeta de ayuda: decorativo (no lleva texto ni se pulsa),
 *  pero tiene que verse también a 3000 K, de noche. Medido el 2026-12-29: `buttonOn`
 *  sobre `background`, 1,74 sin filtro, 1,64 a 5000 K y 1,46 a 3000 K (`control`, el de antes, se
 *  quedaría en 1,25 a 3000 K). */
const HELP_RULE_MIN = 1.3

test('help cards: their text reads on the card, the rule between rows and the scrollbar show, in every light', () => {
  // De style.css: el fondo de una tarjeta (`.help-block`), su borde y el filete entre filas
  // (`.help-rule`). Un cambio de color ahí se mide aquí sin tocar la prueba.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rules = cssRules(css)
  const value = (selector, property) => {
    const rule = rules.findLast(
      (r) =>
        r.selectors.includes(selector) && r.declarations.some((d) => d.startsWith(`${property}:`)),
    )
    const declaration = rule?.declarations.findLast((d) => d.startsWith(`${property}:`))
    return /var\(--(\w+)\)/.exec(declaration ?? '')?.[1]
  }
  const card = value('.help-tip .help-block', 'background')
  const edge = value('.help-tip .help-block', 'border')
  const rule = value('.help-tip .help-block > .help-rule', 'border-top')
  assert.deepEqual([card, edge, rule], ['background', 'control', 'buttonOn'])
  // Lo que va escrito en una tarjeta: el texto, el gris del glosario y del código, y el Ojo.
  assert.deepEqual(
    ['text', 'muted', 'helpWarn'].flatMap((fg) => shortfalls('text', fg, [card])),
    [],
  )
  // Con scroll (la ficha no cabe), el pulgar de su barra, sobre el recuadro: una pieza de la
  // interfaz que se ve y se arrastra, a 3:1 como una línea.
  const thumb = /^scrollbar-color: var\(--(\w+)\) transparent$/.exec(
    rules
      .findLast((r) => r.selectors.includes('.help-tip.help-scrolls .help-content'))
      ?.declarations.find((d) => d.startsWith('scrollbar-color:')) ?? '',
  )?.[1]
  const tipBackground = value('.help-tip', 'background')
  assert.deepEqual([thumb, tipBackground], ['muted', 'surface'])
  assert.deepEqual(shortfalls('line', thumb, [tipBackground]), [])
  for (const light of Object.keys(LIGHTS)) {
    const shown = contrast(COLORS[rule], COLORS[card], light)
    assert.ok(shown >= HELP_RULE_MIN, `the rule on the card, ${light}: ${shown.toFixed(2)}:1`)
    // Más marcado que el borde de la tarjeta, que la separa del recuadro.
    assert.ok(shown > contrast(COLORS[edge], COLORS[card], light), `rule over edge, ${light}`)
  }
})

test('over a chart, the focus ring is in the text color and reads on its background (Hd-5, b)', () => {
  // A prueba hasta que Cayi lo vea (style.css): los botones de la leyenda y el enlace del logo de
  // TradingView, sobre el fondo del gráfico, con el anillo en `text` y no en magenta.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rule = cssRules(css).findLast((r) =>
    r.selectors.includes('.tv-lightweight-charts a[href]:focus-visible'),
  )
  assert.deepEqual(rule?.selectors, [
    '.legend button:focus-visible',
    '.tv-lightweight-charts a[href]:focus-visible',
  ])
  assert.deepEqual(rule?.declarations, ['outline-color: var(--text)'])
  assert.deepEqual(shortfalls('line', 'text', ['background']), [])
})

test('the magenta edges (Hd-4 = S) read on the fill they sit on, as style.css draws them', () => {
  // De style.css: el relleno de cada botón encendido, también con el ratón encima, y que su borde
  // sea el acento. Si un relleno cambia (el hover de un encendido de la barra pasando a `control`,
  // donde el magenta se queda en 2,73:1), se mide aquí sin tocar la prueba. Los de la fila de la
  // sección y los de Trades ya no lo llevan: su prueba, la siguiente.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rules = cssRules(css)
  const last = (selector, property) => {
    const rule = rules.findLast(
      (r) =>
        r.selectors.includes(selector) && r.declarations.some((d) => d.startsWith(`${property}:`)),
    )
    return rule?.declarations.findLast((d) => d.startsWith(`${property}:`))
  }
  const variable = (declaration) => /var\(--(\w+)\)/.exec(declaration ?? '')?.[1]
  // El relleno que se ve, como la cascada: del grupo de selectores más específico que pone
  // `background`; dentro de uno (los de igual peso), el de la última regla.
  const fill = (...tiers) => {
    for (const tier of tiers) {
      const rule = rules.findLast(
        (r) =>
          tier.some((selector) => r.selectors.includes(selector)) &&
          r.declarations.some((d) => d.startsWith('background:')),
      )
      if (rule) return variable(rule.declarations.findLast((d) => d.startsWith('background:')))
    }
  }
  // Encendido y, con el ratón encima, encendido y en hover (revisor-24, M3).
  const states = (button) => [
    fill([`${button}.on`], [button]),
    fill([`${button}.on:hover`], [`${button}:hover`, `${button}.on`], [button]),
  ]
  const [barOn, barHover] = states('.bar button')
  const barEdge = last('.bar button.on', 'border-color')
  // Los iconos del header no tienen relleno: abiertos, el subrayado va sobre el header.
  const toolFill =
    last('.site-tools button.header-icon.on', 'background') === 'background: none'
      ? variable(last('.site', 'background'))
      : undefined
  const toolEdge = last('.site-tools button.header-icon.on', 'box-shadow')
  const edges = [
    // [qué, el relleno que se ve encendido, la declaración del borde magenta]
    ['bar button on', barOn, barEdge],
    ['bar button on, hovered', barHover, barEdge],
    ['header icon open (? or ⚙), underlined on the header', toolFill, toolEdge],
  ]
  assert.deepEqual(
    edges.filter(([, fill, edge]) => !fill || variable(edge) !== 'accent').map(([what]) => what),
    [],
    'each on button keeps a fill of the theme and a magenta edge',
  )
  assert.deepEqual(
    edges.flatMap(([what, fill]) =>
      shortfalls('line', 'accent', [fill]).map((s) => `${what}: ${s}`),
    ),
    [],
  )
})

test('on buttons of the section row and of Trades: a gray pill with white text, and no magenta', () => {
  // Cayi, 2026-12-27: "también quitamos el recuadrito rosa y lo ponemos de un gris más claro y ya"; el
  // marco activo, "solo la iluminamos". Lo que dice style.css para cada uno encendido: su relleno y su
  // texto, y que ninguna de sus reglas (tampoco con el ratón encima) use el acento.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rules = cssRules(css)
  const said = (selector) =>
    Object.fromEntries(
      rules
        .filter((r) => r.selectors.includes(selector))
        .flatMap((r) => r.declarations.map((d) => d.split(/:\s*/))),
    )
  const pill = { background: 'var(--buttonOn)', color: 'var(--buttonOnText)' }
  for (const selector of [
    '.scale-buttons button.on',
    '.chart-row button.on',
    '.trades button.on',
  ]) {
    const { background, color } = said(selector)
    assert.deepEqual({ background, color }, pill, selector)
  }
  assert.deepEqual(said('.tf-picker button.on'), { ...pill, background: 'none' })
  const magenta = rules.filter(
    (r) =>
      r.selectors.some((s) => /^\.(scale-buttons|chart-row|tf-picker|trades) .*button/.test(s)) &&
      r.declarations.some((d) => d.includes('--accent)')),
  )
  assert.deepEqual(
    magenta.map((r) => r.selectors),
    [],
  )
})

test('the header icons, bare: muted at rest, text on hover and open, as lines on the header', () => {
  // La luna, el ? y el ⚙ (style.css, `header-icon`): sin relleno, así que el icono va sobre el
  // header, en `muted` y, con el ratón encima o abiertos, en `text`; a 3:1 en las tres luces.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rules = cssRules(css)
  const last = (selector, property) =>
    rules
      .findLast(
        (r) =>
          r.selectors.includes(selector) &&
          r.declarations.some((d) => d.startsWith(`${property}:`)),
      )
      ?.declarations.findLast((d) => d.startsWith(`${property}:`))
  const variable = (declaration) => /var\(--(\w+)\)/.exec(declaration ?? '')?.[1]
  const icon = '.site-tools button.header-icon'
  assert.equal(last(icon, 'background'), 'background: none')
  assert.equal(last(`${icon}:hover`, 'background'), 'background: none')
  const colors = {
    rest: variable(last(icon, 'color')),
    hover: variable(last(`${icon}:hover`, 'color')),
    open: variable(last(`${icon}.on`, 'color')),
    header: variable(last('.site', 'background')),
  }
  assert.deepEqual(colors, { rest: 'muted', hover: 'text', open: 'text', header: 'surface' })
  // La luna, como el ? y el ⚙: ninguna regla suya cambia cómo reacciona al
  // ratón (antes no cambiaba ni al pasarlo ni al pulsar).
  const moon = rules.filter((r) => r.selectors.some((s) => s.includes('theme-button')))
  assert.ok(moon.length > 0)
  assert.deepEqual(
    moon.flatMap((r) => [
      ...r.selectors.filter((s) => /:hover|:active/.test(s)),
      ...r.declarations.filter((d) => /^(color|cursor|transform|background)\b/.test(d)),
    ]),
    [],
  )
  assert.deepEqual(
    [
      ...shortfalls('line', colors.rest, [colors.header]),
      ...shortfalls('line', colors.hover, [colors.header]),
    ],
    [],
  )
})

test('nothing marks a state, or floats, with the ground colour alone', () => {
  // Con un solo fondo (theme.ts, GROUND), un relleno de ese color no dice nada: ni lo de debajo del
  // ratón, ni lo encendido o elegido. Y lo que flota se separa por su borde y su sombra.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rules = cssRules(css)
  const ground = Object.keys(COLORS).filter((name) => COLORS[name] === COLORS.background)
  const state = /:hover|:active|\.(on|sel|active)\b|\[aria-(checked|pressed|expanded)="true"\]/
  const silent = rules.filter(
    (r) =>
      r.selectors.some((s) => state.test(s)) &&
      r.declarations.some(
        (d) =>
          /^(background|background-color|--dv-[\w-]+-background-color):/.test(d) &&
          ground.some((name) => d.endsWith(`var(--${name})`)),
      ),
  )
  assert.deepEqual(
    silent.map((r) => r.selectors),
    [],
  )
  const said = (selector) =>
    rules.filter((r) => r.selectors.includes(selector)).flatMap((r) => r.declarations)
  const floating = [
    '.legend-card',
    '.study-popup',
    '.shortcuts',
    '.leader-mode.floating',
    '.help-tip',
    '.options-menu',
    '.draw-menu',
    '.drawing-selected',
    '.draw-confirm',
    '.trials .curve-hover',
    // De `:is(.notice, .status.error)`: cssRules parte los selectores por sus comas.
    '.maximized .bar .messages > :is(.notice',
    ':root .dv-tabs-overflow-container',
  ]
  for (const selector of floating) {
    const all = said(selector)
    assert.ok(all.includes('border: 1px solid var(--control)'), `${selector}: border`)
    assert.ok(all.includes('box-shadow: 0 4px 12px rgb(0 0 0 / 50%)'), `${selector}: shadow`)
  }
})

/** Lo menos que se distingue del fondo de su lista la fila bajo el ratón.
 *  Medido el
 *  2026-12-29: `control` sobre el fondo (la ficha de Run y Data), 1,40 sin filtro, 1,34 a 5000 K y
 *  1,25 a 3000 K. */
const ROW_HOVER_MIN = 1.25

test('Hd-23: the row under the mouse shows on its list, and what is on it still reads, in every light', () => {
  // De style.css: en la ficha de Run y en Data, un relleno y todo el texto de la fila en un color;
  // en Trials y en Trades, una raya (su verde no llega a 4,5:1 sobre ningún relleno más claro que el
  // panel). Un cambio de color ahí se mide aquí sin tocar la prueba.
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  const rules = cssRules(css)
  const last = (selector, property) =>
    rules
      .findLast(
        (r) =>
          r.selectors.includes(selector) &&
          r.declarations.some((d) => d.startsWith(`${property}:`)),
      )
      ?.declarations.findLast((d) => d.startsWith(`${property}:`))
  const variables = (declaration) =>
    [...(declaration ?? '').matchAll(/var\(--(\w+)\)/g)].map((m) => m[1])
  const rows = [
    // [la fila, el fondo de su lista]
    ['.runinfo tr[data-help]:hover', 'panel'],
    ['.data-page .data-instrument tr:has(td):hover', 'background'],
  ]
  for (const [row, list] of rows) {
    const [fill] = variables(last(row, 'background'))
    const [ink] = variables(last(`${row} > *`, 'color'))
    assert.ok(fill in COLORS && ink in COLORS, `${row}: ${fill}, ${ink}`)
    assert.deepEqual(shortfalls('text', ink, [fill]), [], row)
    for (const light of Object.keys(LIGHTS)) {
      const shown = contrast(COLORS[fill], COLORS[list], light)
      assert.ok(shown >= ROW_HOVER_MIN, `${row} on ${list}, ${light}: ${shown.toFixed(2)}:1`)
    }
  }
  const lines = [
    last('.trials-table tr:hover td', 'box-shadow'),
    last('.trials-family:hover', 'border-left-color'),
    last('.vt-row:hover', 'border-color'),
  ].map(variables)
  for (const line of lines) {
    assert.ok(line.length > 0 && line.every((color) => color in COLORS), `${line}`)
    for (const color of line) assert.deepEqual(shortfalls('line', color, ['panel']), [], color)
  }
})
