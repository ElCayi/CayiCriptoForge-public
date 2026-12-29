// Los espacios de trabajo: una forma de trabajar guardada con nombre en el disco,
// a través del panel (shelf.ts), para cargarla con un clic en cualquier puerto o navegador, o
// llevársela en un archivo. Es lo que el panel ya recuerda solo en el navegador: el run abierto
// (Cayi, WR2: trabajar en estrategias distintas, cada una con todo como lo dejó), los gráficos y su
// disposición, el marco y los interruptores de cada uno (saved.ts), los indicadores con sus ajustes
// (todas las prefs `cayiforge:studies:*`, tomadas por prefijo para que entren solas las que se
// añadan, con el valor que usa la pestaña) y si la ayuda sale al pasar el ratón.
//
// Cargar escribe esas prefs y recarga la página en su run: arranca como si se hubiera dejado así.
// Lo que no se entienda se ignora como al arrancar (isSaved, el `accept` de cada pref), sin romper
// nada, y un run que no está en este checkout deja el de ahora. Lo guardado solo cambia añadiendo
// campos, como `run` (docs/panel.md), salvo cuando un panel anterior lo leería mal: entonces sube la
// versión y migrate() convierte lo de antes (la 2, con los gráficos en la sección Chart, MC-0).
// Aquí, solo lo puro; los botones, en workspacemenu.ts.

import type { SerializedDockview } from 'dockview-core'
import { foldsAlone } from './pageheight'
import { effectiveWithPrefix } from './prefs'
import { isSaved, legendChoice, type Saved, withNewPanels, withOwnTfs, withSection } from './saved'

/** La versión que escribe este panel: la 2 desde MC-0, porque con la 1 un panel anterior abriría
 *  solo el gráfico principal y, al guardar, borraría los demás. La versión sube solo cuando un
 *  panel anterior leería mal el espacio; un campo opcional nuevo no la sube. */
export const WORKSPACE_VERSION = 2

/** Un espacio guardado: lo mismo en el disco y en el archivo exportado. La 1 (de antes de MC-0)
 *  se lee convertida (migrate). */
export interface SavedWorkspace {
  version: 1 | 2
  /** Su identidad, un UUID que no cambia al renombrarlo y nombra el archivo de sus dibujos
   *  (drawings.py; Dib3). Añadido en la ronda de dibujos: uno de antes lo recibe al leerse
   *  (workspacemenu.ts, adoptId). Save as… e Import dan uno nuevo. */
  id?: string
  /** Solo en un archivo de Export (Esp-d): sus dibujos, por instrumento (drawing/model.ts). En el
   *  disco nunca: allí van en su estante. */
  drawings?: unknown
  /** El run abierto al guardarlo. Añadido después: los de antes no lo traen y se cargan sobre el
   *  que se vea. Hoy todos los gráficos ven el mismo run; si uno llegara a tener el suyo, iría en
   *  su estado (saved.ts), también como campo añadido. */
  run?: string
  /** Lo de saved.ts sin el run. */
  panel: Omit<Saved, 'run'>
  /** Cada pref de los indicadores por su clave de localStorage, ya leída como JSON. */
  studies: Record<string, unknown>
  helpOnHover: boolean
}

/** Lo más que puede ocupar un espacio: el tope del panel (`max_bytes` de shelves.py). */
export const MAX_BYTES = 256 * 1024
/** Lo más que puede ocupar un archivo de Export, que lleva además los dibujos (Esp-d): el tope de
 *  los dibujos de un espacio (`MAX_FILE_BYTES` de drawings.py) más el del espacio. */
export const MAX_IMPORT_BYTES = 8 * 1024 * 1024 + MAX_BYTES

/** El `id` de un espacio: un UUID en minúsculas (`WORKSPACE_ID` de shelves.py). */
export const isWorkspaceId = (v: unknown): v is string =>
  typeof v === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(v)

/** Un `id` nuevo para un espacio. */
export const newWorkspaceId = (): string => crypto.randomUUID()

/** Las claves de los indicadores: solo estas escribe un espacio al cargarse. */
export const STUDIES_PREFIX = 'cayiforge:studies:'
/** Una clave que un espacio guarda y escribe: la de un indicador, sin caracteres raros, para que
 *  un archivo importado no meta en localStorage nada que el panel no sepa leer. */
const STUDY_KEY = /^cayiforge:studies:[A-Za-z0-9:_.-]+$/
/** La marca de que el %B ya copió los parámetros de la Bollinger (adoptBollingerParams): cargar
 *  la deja siempre puesta, o al recargar copiaría los de la Bollinger del espacio al %B. */
export const ADOPTED_KEY = 'cayiforge:studies:percentB:adopted:v1'

const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === 'object' && v !== null && !Array.isArray(v)

/** Las claves que hay en `storage`. */
function keysOf(storage: Pick<Storage, 'length' | 'key'>): string[] {
  const keys: string[] = []
  for (let i = 0; i < storage.length; i++) {
    const key = storage.key(i)
    if (key !== null) keys.push(key)
  }
  return keys
}

/** Las prefs de los indicadores de entre `prefs` (las guardadas, por clave: savedWithPrefix). */
export function studiesIn(prefs: Record<string, unknown>) {
  return Object.fromEntries(
    Object.entries(prefs).filter(([key, value]) => STUDY_KEY.test(key) && value !== undefined),
  )
}

/** El espacio de lo que se ve ahora: `view`, lo que guardaría el panel, y `prefs`, las prefs
 *  guardadas por clave, de la memoria de la pestaña y no de localStorage: si otra pestaña las
 *  cambió, esta guardaría lo de la otra con su disposición. */
export function workspaceOf(
  view: Saved,
  prefs: Record<string, unknown>,
  helpOnHover: boolean,
): SavedWorkspace {
  const { run, ...panel } = view
  return { version: WORKSPACE_VERSION, run, panel, studies: studiesIn(prefs), helpOnHover }
}

/** El espacio `ws` en la versión de este panel: uno de la 1 (de antes de MC-0, con cada gráfico
 *  como un panel de dockview), con ellos en la sección Chart (withSection, saved.ts). Es pura y no
 *  toca el archivo: se usa al cargar y al comparar para el "•", así que un espacio viejo no sale
 *  con "•" solo por la versión. Uno de la 2, tal cual. */
export function migrate(ws: SavedWorkspace): SavedWorkspace {
  if (ws.version === WORKSPACE_VERSION) return ws
  const panel = isObject(ws.panel.layout) ? withSection(ws.panel) : ws.panel
  return { ...ws, version: WORKSPACE_VERSION, panel }
}

/** Lo más largo que es un run: el nombre de su carpeta, que en Linux no pasa de 255 (NAME_MAX).
 *  Uno más largo no es de ningún checkout: lo traería un archivo importado a mano. */
export const MAX_RUN = 255

/** Si `v` es un espacio que se puede cargar: por encima, como el panel. Lo de dentro lo
 *  comprueban al cargar isSaved y las prefs. */
export const isWorkspace = (v: unknown): v is SavedWorkspace =>
  isObject(v) &&
  (v.version === 1 || v.version === WORKSPACE_VERSION) &&
  (v.run === undefined || (typeof v.run === 'string' && v.run.length <= MAX_RUN)) &&
  (v.id === undefined || isWorkspaceId(v.id)) &&
  isObject(v.panel) &&
  isObject(v.studies) &&
  typeof v.helpOnHover === 'boolean'

/** El run en que se abre `ws`: el suyo si está entre `runs`, los que ve el panel (runs/ del
 *  principal, comunes a todos los worktrees desde Ef-5a); si no (ya borrado, o de un espacio que
 *  viene de otro equipo), o si no trae ninguno, `current`, el que se ve. */
export const runFor = (ws: SavedWorkspace, runs: readonly string[], current: string) =>
  ws.run !== undefined && runs.includes(ws.run) ? ws.run : current

/** Lo que se guarda de lo que se ve (`now`) cuando el cargado `stored` trae un run que no está en
 *  este checkout y en su lugar se quedó `kept` al cargarlo (undefined si no es el caso): lo
 *  mismo, pero con el run de `stored` si no se ha cambiado de run desde entonces, para que
 *  guardar no lo pierda. Si se cambió a propósito, el de ahora. */
export function keepingAbsentRun(
  now: SavedWorkspace,
  stored: SavedWorkspace | null,
  kept: string | undefined,
): SavedWorkspace {
  const run = stored?.run
  return run !== undefined && kept !== undefined && now.run === kept ? { ...now, run } : now
}

/** Lo que hay que guardar para abrir `ws` sobre el run `run`: lo de saved.ts, o null si su
 *  disposición no se entiende (y entonces se queda la de ahora). */
export function panelFor(ws: SavedWorkspace, run: string): Saved | null {
  const state = { ...migrate(ws).panel, run }
  return isSaved(state) ? state : null
}

/** Pone en `storage` los indicadores de `ws` en lugar de los que hubiera: los que el espacio no
 *  trae vuelven a los de fábrica. Una clave que no es de un indicador no se escribe (un archivo
 *  importado no puede tocar otras prefs). */
export function applyStudies(
  ws: SavedWorkspace,
  storage: Pick<Storage, 'length' | 'key' | 'setItem' | 'removeItem'>,
) {
  // Primero se leen todas: borrar mientras se recorre cambiaría los índices de storage.key.
  const old = keysOf(storage).filter((key) => key.startsWith(STUDIES_PREFIX))
  for (const key of old) storage.removeItem(key)
  for (const [key, value] of Object.entries(ws.studies)) {
    if (STUDY_KEY.test(key) && value !== undefined) storage.setItem(key, JSON.stringify(value))
  }
  storage.setItem(ADOPTED_KEY, 'true')
}

/** Si lo que se ve (`now`) es el espacio guardado `stored`: el "•" del nombre lo dice cuando no.
 *  El run cuenta, salvo si `stored` no trae ninguno (es de antes y vale para cualquiera). Los
 *  indicadores, por el valor que se usaría: uno guardado en su valor de fábrica es como ninguno, y
 *  uno que su pref no entiende, el de fábrica. Run · Trials plegada es como no traer
 *  `runUnfolded` (Hd-22), y desplegada también si no va sola en su columna: así no cambia nada.
 *
 *  La disposición, como la pone el pliegue (foldLayout, pageheight.ts): la fila de arriba de cada
 *  columna, sin su alto, que es el de la ventana; lo de debajo, por su alto en píxeles, que se
 *  conserva (Hd-8); lo demás, por proporciones, que se conservan al cambiar de ventana. Sin el
 *  grupo activo, que cambia con solo pulsar un gráfico, ni el maximizado, que no se guarda (Max-b)
 *  pero puede traerlo un espacio de antes. Y como se abre: con los paneles que no conocía, que se
 *  añaden al cargarlo (withNewPanels), así que da igual qué paneles conocía (`known`); y con cada
 *  gráfico en su marco (withOwnTfs: un 'bar' de antes de Hd-19, el de la barra de entonces), sin
 *  lo que sale de ellos: el marco del principal repetido (`tf`), los params de las pestañas (su
 *  marco, otra vez) ni sus títulos, que pone el panel ("Price 4h" antes de Hd-27). */
export function sameWorkspace(now: SavedWorkspace, stored: SavedWorkspace): boolean {
  const comparable = (ws: SavedWorkspace) => {
    const layout: unknown = isObject(ws.panel.layout) ? withNewPanels(ws.panel) : ws.panel.layout
    let shape = layout
    if (isObject(layout)) {
      const { activeGroup: _, ...rest } = layout
      shape = { ...rest, grid: shapeOf(rest.grid), panels: withoutDerived(rest.panels) }
    }
    const charts = comparableCharts(
      isSaved({ ...ws.panel, run: '' }) ? withOwnTfs(ws.panel) : ws.panel.charts,
    )
    return {
      ...ws,
      studies: { ...effectiveWithPrefix(STUDIES_PREFIX, ws.studies), [ADOPTED_KEY]: true },
      // Run plegada es como no decir nada (lo guardado antes no lo trae).
      panel: {
        ...ws.panel,
        // El activo cambia con solo pulsar un gráfico, como el grupo activo.
        section: isObject(ws.panel.section)
          ? { ...ws.panel.section, active: undefined }
          : undefined,
        tf: undefined,
        charts,
        layout: shape,
        known: undefined,
        runUnfolded: !!ws.panel.runUnfolded && unfoldable(layout),
      },
    }
  }
  const seen = stored.run === undefined ? { ...now, run: undefined } : now
  // Su `id` y sus dibujos no son lo que se ve: los dibujos se guardan solos (Mz-a, Esp-e).
  const plain = (ws: SavedWorkspace) => ({ ...ws, id: undefined, drawings: undefined })
  return equal(comparable(migrate(plain(seen))), comparable(migrate(plain(stored))))
}

/** Los gráficos `charts` sin el marco que enseñaba cada uno si no era el suyo (`shown`), que depende
 *  del run y no de la forma de trabajar, y con lo elegido para su leyenda como se lee hoy
 *  (legendChoice): el `folded` de antes cuenta plegada, y desplegada es como no decir nada. Lo que
 *  no tenga la forma, tal cual. */
function comparableCharts(charts: unknown): unknown {
  if (!isObject(charts)) return charts
  return Object.fromEntries(
    Object.entries(charts).map(([id, c]) => [
      id,
      isObject(c)
        ? { ...c, shown: undefined, folded: undefined, legend: legendChoice(c) ?? undefined }
        : c,
    ]),
  )
}

/** Los paneles `panels` de una disposición sin lo que pone el panel a partir de los marcos de los
 *  gráficos: el título de cada uno y sus params, que solo llevan el marco (el del principal, desde
 *  Hd-19, también en el suyo), repetido en `charts` (sameWorkspace). Lo que no tenga la forma, tal
 *  cual. */
function withoutDerived(panels: unknown): unknown {
  if (!isObject(panels)) return panels
  return Object.fromEntries(
    Object.entries(panels).map(([id, p]) => [
      id,
      isObject(p) ? { ...p, title: undefined, params: undefined } : p,
    ]),
  )
}

/** Si la disposición `layout` (la de un espacio, que puede traer cualquier cosa) tiene un Run ·
 *  Trials que se despliega: solo en su columna (foldsAlone). Una que no se entiende, no. */
function unfoldable(layout: unknown): boolean {
  if (!isObject(layout) || !isObject(layout.grid) || !isObject(layout.panels)) return false
  try {
    return foldsAlone(layout as unknown as SerializedDockview)
  } catch {
    return false
  }
}

/** La rejilla sin su tamaño en píxeles ni el maximizado, con el pliegue: las columnas (la raíz, si
 *  apila sus hijos; si no, cada hija suya) por `columnShape`, y lo demás con el tamaño de cada
 *  hijo como parte del de su rama. */
function shapeOf(grid: unknown): unknown {
  if (!isObject(grid)) return grid
  const { width: _w, height: _h, maximizedNode: _m, root, ...rest } = grid
  if (rest.orientation === 'VERTICAL') return { ...rest, root: columnShape(root, null) }
  return { ...rest, root: proportions(root, null, columnShape) }
}

/** Una columna (`node`, con su parte `share` del ancho): si apila varios hijos, el de arriba sin
 *  su alto, que es el del pliegue, y los demás con su alto en píxeles (`px`); si no, como los
 *  demás nodos. */
function columnShape(node: unknown, share: number | null): unknown {
  const stacksSeveral =
    isObject(node) && node.type === 'branch' && Array.isArray(node.data) && node.data.length >= 2
  if (!stacksSeveral) return proportions(node, share)
  const { size: _, data, ...rest } = node
  const out: Record<string, unknown> = share === null ? rest : { ...rest, share }
  const [top, ...below] = data as unknown[]
  return {
    ...out,
    data: [
      proportions(top, null),
      ...below.map((child) => ({
        ...(proportions(child, null) as Record<string, unknown>),
        px: isObject(child) ? Number(child.size) || 0 : 0,
      })),
    ],
  }
}

/** El nodo `node` de la rejilla con su `size` en píxeles cambiado por `share`, su parte del de su
 *  rama (sin `share`, la raíz), y lo mismo en sus hijos, pasados por `childShape` (en la raíz,
 *  las columnas van por `columnShape`). */
function proportions(
  node: unknown,
  share: number | null,
  childShape: (node: unknown, share: number) => unknown = proportions,
): unknown {
  if (!isObject(node)) return node
  const { size: _, data, ...rest } = node
  const out: Record<string, unknown> = share === null ? rest : { ...rest, share }
  if (node.type !== 'branch' || !Array.isArray(data)) return { ...out, data }
  const sizes = data.map((c) => (isObject(c) ? Number(c.size) || 0 : 0))
  const total = sizes.reduce((a, b) => a + b, 0) || 1
  return { ...out, data: data.map((c, i) => childShape(c, sizes[i] / total)) }
}

/** Iguales como JSON, sin mirar el orden de las claves; las partes (`share`, y las de la sección,
 *  `sizes`), a menos de medio punto, y los altos de lo de debajo del pliegue (`px`), a un píxel: al
 *  recargar, dockview reparte los píxeles con redondeos. */
function equal(a: unknown, b: unknown, key = ''): boolean {
  if ((key === 'share' || key === 'sizes') && typeof a === 'number' && typeof b === 'number')
    return Math.abs(a - b) < 0.005
  // Las partes de la sección: dentro, cada número como una parte.
  if (key === 'sizes' && Array.isArray(a) && Array.isArray(b))
    return a.length === b.length && a.every((x, i) => equal(x, b[i], 'sizes'))
  if (key === 'px' && typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) <= 1
  if (Array.isArray(a) || Array.isArray(b)) {
    return (
      Array.isArray(a) &&
      Array.isArray(b) &&
      a.length === b.length &&
      a.every((x, i) => equal(x, b[i]))
    )
  }
  if (isObject(a) && isObject(b)) {
    const keys = (o: Record<string, unknown>) => Object.keys(o).filter((k) => o[k] !== undefined)
    const [ka, kb] = [keys(a), keys(b)]
    return ka.length === kb.length && ka.every((k) => k in b && equal(a[k], b[k], k))
  }
  return a === b
}
