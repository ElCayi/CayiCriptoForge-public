// Colores del tema oscuro, los mismos en la página (style.css) y en los gráficos.

/** El fondo de todo el panel, el de la cabecera.
 *  Los tres nombres que lo llevan dicen para qué es cada uno; lo
 *  que va encima se distingue por su borde, su sombra o su propio gris, nunca por otro fondo. */
const GROUND = '#1e222d'

export const COLORS = {
  /** El fondo del gráfico; también el de la leyenda del precio y el de las filas del volumen y del
   *  %B sobre sus paneles al pasar el ratón por encima (Ley-b, style.css), opaco: lo de debajo no
   *  cuenta para su contraste. */
  background: GROUND,
  /** El de la cabecera y el de lo que flota: menús, fichas, ventanitas. */
  surface: GROUND,
  control: '#363a45',
  text: '#d1d4dc',
  /** La cuadrícula: tenue, por debajo de `border` (1,14:1 sobre el fondo, como la de antes sobre el
   *  suyo). */
  grid: '#282c37',
  border: '#2a2e39',
  up: '#28a69a',
  down: '#ef5350',
  buy: '#fff',
  sell: '#f0b90b',
  level: '#868790',
  gap: '#b2b5be',
  /** El acento de la interfaz: el magenta del logo, exacto (Ac-1 = a), y solo en rayas y bordes:
   *  el borde de los botones encendidos, el
   *  subrayado de la pestaña activa y de Lab, y el anillo de foco. Nunca un relleno con texto
   *  encima (el blanco se queda en 2,61:1 a 3000 K) ni texto (3,82:1 sobre el fondo), y nunca en
   *  un gráfico: los colores de datos no cambian. */
  accent: '#ee0390',
  /** El relleno de una casilla marcada (`accent-color`): el azul de antes, con su ✓ blanco que
   *  pinta Chrome (4,9:1, 5,6 a 3000 K). Con S no hay rellenos magenta, y una casilla solo con
   *  borde pediría dibujarla a mano. */
  checked: '#2962ff',
  /** La etiqueta de la equity en el eje de precios (shown.ts): el azul de los rellenos, con su
   *  blanco, como las demás. Es de un dato, no de la interfaz: aparte del acento,
   *  para que el magenta nunca toque un gráfico (MC run 36). */
  equityLabel: '#2962ff',
  /** La curva de equity y los avisos: el acento claro, que se ve con un filtro de luz azul
   *  (el oscuro, a 3000 K, casi no). */
  accentLight: '#5b9dff',
  /** El color de fábrica de los dibujos (barra-diseno.md §5): el mismo azul, que se lee a 3000 K
   *  sobre las velas (contrast.test.mjs). */
  drawing: '#5b9dff',
  muted: '#9198a1',
  /** El "Ojo" de una ficha de ayuda (help.ts), lo único con énfasis en ella: ámbar, sobre el fondo
   *  del recuadro (contrast.test.mjs). */
  helpWarn: '#ffb020',
  /** El hueco entre las tarjetas del Lab (la barra del run y los paneles) y con los bordes de la
   *  ventana: más oscuro que ellas, como en Binance. */
  gutter: '#0b0e14',
  /** Los paneles de dockview y la barra del run: su fondo, también el de la barra de pestañas y el de
   *  las que están detrás, sin chip. */
  panel: GROUND,
  /** Lo encendido de la fila de la sección (LOG, AUTO, ✛, 🔗, Equity y Focus) y de Trades: un gris más
   *  claro que sus vecinos, sin borde magenta, con su
   *  texto; el marco activo, solo ese texto. */
  buttonOn: '#434857',
  buttonOnText: '#fff',
  /** El texto de las pestañas: la del panel a la vista, igual en todos los grupos y con su chip en
   *  `control`, y la de uno que está detrás
   *  (dockview las da en #969696 y #626262, que no pasan el contraste). */
  tabActive: '#fff',
  tabHidden: '#9d9d9d',
  /** La franja de la cruz que viene de un gráfico de marco mayor (lwc/band.ts): tenue. */
  band: 'rgb(178 181 190 / 10%)',
  /** La franja de las velas reconstruidas (lwc/band.ts): oscurece el fondo, así que las velas
   *  ganan contraste en vez de perderlo (contrast.test.mjs), y no se confunde con la de la cruz,
   *  que lo aclara. La eligió Cayi entre variantes (nov-2026). */
  reconstructed: 'rgb(0 0 0 / 60%)',
  /** El tramo de Ctrl+arrastrar mientras se arrastra (lwc/band.ts): el azul de los rellenos,
   *  tenue, que no se confunde con el gris de la cruz ni con el oscuro de las reconstruidas. Con
   *  más del 13 %, la raya de los niveles baja de 3:1 encima a 3000 K (contrast.test.mjs). */
  zoomSpan: 'rgb(41 98 255 / 12%)',
  /** La paleta de los indicadores (STUDY_PALETTE): colores de línea lejos, también a 3000 K, de
   *  las velas, los fills, los niveles y entre ellos (contrast.test.mjs). De fábrica, lima y
   *  violeta para las EMA y azul claro para la Bollinger y el %B; amarillo y rosa
   *  para las EMA del volumen (Col-2, Cayi, 2026-11-26: "1 pixel"; la lima no resaltaba entre las
   *  barras). El amarillo, pálido: de los amarillos, el que más contrasta con las dos barras del
   *  volumen y más se aleja del rosa y del amarillo de las ventas (#f0b90b), también a 3000 K. */
  yellow: '#fff176',
  lime: '#aaff66',
  green: '#00ee00',
  cyan: '#22ddff',
  sky: '#99ccff',
  violet: '#be6aff',
  fuchsia: '#f114ff',
  pink: '#ff99ff',
  /** El anillo de las velas de una fila del panel de trades (charts/lwc/rings.ts): por encima de
   *  todo y lejos de las velas, los fills y los niveles, también a 3000 K (contrast.test.mjs). */
  ring: '#00ffff',
  /** El TPO (charts/lwc/tpo.ts): su POC y los bordes de su Value Area en gris, como en ATAS (POC
   *  #b2b5be y VAH/VAL #80838e, los de la maqueta que vio Cayi; el segundo, desde el 2026-12-29 un
   *  paso más claro, #81838e, para llegar a 3:1 a 3000 K sobre #1e222d), con sus nombres en la
   *  leyenda en ese gris; y sus marcas de apertura y cierre, en blanco. */
  tpoPoc: '#b2b5be',
  tpoVa: '#81838e',
  tpoMark: '#ffffff',
  /** El IB, los single prints y las colas del TPO (ronda 3c, de partida; los elige Cayi con las
   *  capturas): el IB, una barra ámbar (el blanco ya es de los triángulos); los single prints, una
   *  franja gris oscura detrás de sus celdas, lejos del gris de la VA; y las colas, la misma
   *  franja en granate (vendedora) y en verde oscuro (compradora), como en ATAS pero más claras:
   *  sus #800000 y #006400 se quedan en 1,7:1 a 3000 K. Medidos en contrast.test.mjs. */
  tpoIb: '#f5c518',
  tpoSingle: '#555966',
  tpoSellTail: '#9e2a3a',
  tpoBuyTail: '#1f7a3a',
  /** Las velas mientras se ve el TPO (As-4a): grises, para que no se confundan con los bloques
   *  verdes y rojos. La alcista, hueca, y la bajista, rellena: se distinguen por la forma. */
  tpoCandle: '#d1d4dc',
  /** El perfil de volumen ≈ (charts/lwc/vprofile.ts): el azul monocromo de ATAS de la captura de
   *  Cayi, más claro dentro de la Value Area y más oscuro fuera; su POC y sus POC prolongados, en
   *  magenta, como la línea de esa captura (Pv-a, Mag-a). */
  vprofileVa: '#3a6fd8',
  vprofileOut: '#2e5aa0',
  vprofilePoc: '#ff00ff',
  /** La línea de periodo entre el perfil de volumen de un periodo y el TPO del siguiente, con los
   *  dos a la vez (VpA, charts/lwc/vprofile.ts): un gris que se ve a 3000 K (1,50:1 sobre el fondo,
   *  ΔE 13,1) y queda por debajo de la parte más tenue de los perfiles, el azul de fuera de la VA
   *  (1,63:1), para no competir con ellos (contrast.test.mjs). */
  periodLine: '#484952',
  /** Las líneas del run sobre el precio (ronda 18; elegidos por Cayi, col18-a, 2026-11-24):
   *  "Entry price (avg)" en verde medio y "Liq. price" en ocre, lejos también a 3000 K de las
   *  velas, los fills, los niveles, el anillo y los colores de fábrica de los indicadores del
   *  precio (contrast.test.mjs, RUN_DISTANCE). Fuera de la paleta: no se eligen en los ajustes. */
  avgPx: '#66cc00',
  liqPrice: '#bb8800',
  /** Las marcas del run (ronda 18; elegidos por Cayi, col18-a, 2026-11-24): la liquidación, su
   *  pastilla "LIQ" y el contorno de su triángulo, en el ocre de "Liq. price"; la parada del
   *  grid, su pastilla "STOP" y su raya vertical (sólida, en todos los paneles), en magenta, lejos
   *  del gris discontinuo de los huecos; y el texto del fin de datos, en el gris de los textos
   *  tenues, que no se lea como una señal (contrast.test.mjs, MARK_DISTANCE). */
  markLiq: '#bb8800',
  markStop: '#ff00ff',
  markEnd: '#9198a1',
}

/** Los colores del TPO por orden temporal, como en ATAS: del rojo del primer tramo del periodo al
 *  azul del último, por el círculo cromático (tono de 0 a 240°, saturación al 100 %). 64 tonos,
 *  de sobra para los 48 tramos de un día; con pocos, cada relleno de lwc/tpo.ts junta más
 *  rectángulos. */
export const TPO_RAINBOW: readonly string[] = Array.from({ length: 64 }, (_, i) => {
  const hue = (240 * i) / 63
  // As-3a: con la luz al 50 %, a 3000 K el último azul era azul marino sobre
  // el fondo (1,1:1). Desde el cian (180°), la luz sube hasta el 70 % del azul (240°), que queda
  // en 2,29:1 (contrast.test.mjs).
  const lightness = hue <= 180 ? 50 : 50 + ((hue - 180) / 60) * 20
  return hsl(hue, 100, lightness)
})

/** El color del tramo `slot` (0, el primero) de un periodo de `slots` tramos. */
export const tpoColor = (slot: number, slots: number): string =>
  TPO_RAINBOW[Math.round(((TPO_RAINBOW.length - 1) * slot) / Math.max(1, slots - 1))]

/** La letra de cada color del TPO: negra o blanca, la que más contraste da en la peor luz (sin
 *  filtro o a 3000 K, que apaga sobre todo los azules: ahí el blanco se lee mejor). */
export const TPO_INK: Readonly<Record<string, string>> = Object.fromEntries(
  TPO_RAINBOW.map((color) => [color, inkOn(color)]),
)

/** '#000000' o '#ffffff' sobre `color`: el que tenga más contraste WCAG en la peor de las luces
 *  sin filtro y a 3000 K (contrast.test.mjs mide las mismas). */
function inkOn(color: string): string {
  // Lo que deja pasar cada luz de cada canal (r, g, b): sin filtro y a 3000 K, como `LIGHTS`.
  const lights = [
    [1, 1, 1],
    [1, 0.71976951, 0.42860152],
  ]
  const linear = (v: number) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
  const luminance = (c: string, light: number[]) => {
    const [r, g, b] = rgb(c).map((v, i) => linear((v / 255) * light[i]))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b
  }
  const worst = (ink: string) =>
    Math.min(
      ...lights.map((light) => {
        const [hi, lo] = [luminance(color, light), luminance(ink, light)].sort((a, b) => b - a)
        return (hi + 0.05) / (lo + 0.05)
      }),
    )
  return worst('#000000') >= worst('#ffffff') ? '#000000' : '#ffffff'
}

/** '#rrggbb' de un color HSL: tono en grados, saturación y luz en %. */
function hsl(hue: number, saturation: number, lightness: number): string {
  const s = saturation / 100
  const l = lightness / 100
  const a = s * Math.min(l, 1 - l)
  const channel = (n: number) => {
    const k = (n + hue / 30) % 12
    return l - a * Math.max(-1, Math.min(k - 3, 9 - k, 1))
  }
  return `#${[0, 8, 4]
    .map((n) =>
      Math.round(channel(n) * 255)
        .toString(16)
        .padStart(2, '0'),
    )
    .join('')}`
}

/** Los colores que se pueden elegir para un indicador en sus ajustes, en el orden de sus muestras:
 *  el del círculo cromático, para que los parecidos queden juntos. */
export const STUDY_PALETTE = [
  'yellow',
  'lime',
  'green',
  'cyan',
  'sky',
  'violet',
  'fuchsia',
  'pink',
] as const satisfies readonly (keyof typeof COLORS)[]

/** Un color de la paleta de los indicadores, por su nombre. */
export type StudyColor = (typeof STUDY_PALETTE)[number]

/** Los colores que se pueden elegir para las barras del volumen, de subida y de bajada, en el
 *  orden de sus muestras: los de las velas y los de la paleta, todos a medio tono (`halfTone`),
 *  como las de fábrica, las de las velas. Sin el fucsia: a medio tono no llega al contraste de un
 *  área sobre el fondo a 5000 K (contrast.test.mjs). */
export const VOLUME_PALETTE = [
  'up',
  'down',
  'yellow',
  'lime',
  'green',
  'cyan',
  'sky',
  'violet',
  'pink',
] as const satisfies readonly (keyof typeof COLORS)[]

/** Un color de las barras del volumen, por su nombre. */
export type VolumeColor = (typeof VOLUME_PALETTE)[number]

/** `color` ('#rrggbb') mezclado a medias con el fondo de los gráficos: las barras del volumen, que
 *  se leen por su alto y no deben competir con las líneas de sus medias, que van encima. */
export function halfTone(color: string): string {
  const [a, b] = [color, COLORS.background].map(rgb)
  return `#${a
    .map((v, i) =>
      Math.round((v + b[i]) / 2)
        .toString(16)
        .padStart(2, '0'),
    )
    .join('')}`
}

/** Las barras del volumen de cada color de VOLUME_PALETTE. */
export const VOLUME_BARS = Object.fromEntries(
  VOLUME_PALETTE.map((name) => [name, halfTone(COLORS[name])]),
) as Record<VolumeColor, string>

/** Los canales (de 0 a 255) de `color` ('#rrggbb'). */
function rgb(color: string): number[] {
  if (!/^#[0-9a-f]{6}$/i.test(color)) throw new Error(`${color}: expected #rrggbb`)
  return [1, 3, 5].map((i) => Number.parseInt(color.slice(i, i + 2), 16))
}

/** `color` ('#rrggbb') con opacidad `alpha` (de 0 a 1), como lo entiende el canvas. */
export function translucent(color: string, alpha: number): string {
  const [r, g, b] = rgb(color)
  return `rgb(${r} ${g} ${b} / ${Math.round(alpha * 100)}%)`
}
