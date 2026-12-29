// Atajos de teclado del panel, en una sola lista (SHORTCUTS): la que atiende el teclado es la que
// se enseña. Cada atajo tiene un nombre fijo ('view.log') y los textos del panel piden su tecla por
// ese nombre al pintarse (keyLabel, k), nunca la llevan escrita a mano: así, cuando las teclas se
// puedan cambiar (D5, ⚙ → "Keyboard shortcuts…"), los textos no mienten.
//
// El esquema (docs/panel.md, "Atajos"; MC run 34, decidido por Cayi el 2026-11-28):
// - R0. Con un dibujo seleccionado, sus teclas son suyas, esté donde esté el ratón.
//   Son las de SHORTCUTS con `selection` y amplían R1 y R4. Escribiendo en un
//   campo, no; con algo abierto encima (`covered`), tampoco; y Intro y las flechas son antes de lo
//   que tenga el foco (`focusKind`). Ninguna borra ni mueve uno que no se ve: las flechas son
//   entonces del gráfico (`moves`). Sin selección, todo como dicen las demás reglas.
// - R1. Alt+tecla hace una cosa al momento. Con Ctrl o Meta nada es del panel (son del navegador),
//   salvo Ctrl+Z, y Ctrl+Shift+Z o Ctrl+Y, para deshacer y rehacer los dibujos (Dh-1; Ctrl+Y, de
//   R0), fuera de los campos de texto.
// - R2. El leader, Espacio con el ratón sobre un gráfico, abre una tira abajo con las letras por
//   grupos (leader.ts; el menú, LEADER).
// - R3. En el menú, la minúscula es la acción y la mayúscula su variante (llegará con los dibujos:
//   t, tendencia de un uso; T, la que se queda armada). Deshacer y rehacer, solo con Ctrl+Z y
//   Ctrl+Shift+Z, no en el menú.
// - R4. Las teclas sueltas (sin Alt ni Ctrl, salvo Esc): solo con el ratón sobre un gráfico, nunca
//   con el foco en un campo, y solo las que Vimium no usa de fábrica. El panel convive con Vimium 2.4.2, cuyo
//   `defaultKeyMappings` (background_scripts/commands.js, leído del paquete de nixpkgs sin
//   ejecutarlo, 2026-11-29) usa las letras sueltas salvo a, c, e, q, s y w, las mayúsculas G, R,
//   P, V, F, N, O, T, B, H, L, K, J, W y X, los dígitos (como cuenta), `?`, `/`, `[`, `]`, `<`,
//   `>`, `*`, `#`, `^`, `` ` ``, con Alt, F, P y M, y con Ctrl, E e Y (bajar y subir la página: por
//   eso Ctrl+Y no llega aquí con Vimium activo, y Ctrl+Shift+Z sí). Espacio, `+` y `-` no las usa, ni
//   ninguna otra de las del dibujo.
//   FREE_LOOSE_KEYS es lo que queda; la prueba de keys.test.mjs no deja poner otra suelta.
// - R5. Esc retrocede un paso cada vez (hoy, en el menú del leader: del grupo al menú y del menú a
//   cerrarlo).
// - R6. El modo se ve: mientras el leader está abierto, una etiqueta en la esquina del gráfico.
//
// Lo que llega a la página (probado en Chrome, en Linux, nov-2026; docs/panel.md):
// todas las Alt+tecla del panel; Alt+D, Alt+E y Alt+F llegan antes a la página que al navegador,
// que solo actúa si la página no las atiende (por eso Alt+E vale para la regla). Vimium se queda
// Alt+F, Alt+P y Alt+M; el gestor de ventanas, Alt+Tab y Alt+F4; Chrome, Alt+Inicio y Alt+←/→ (no se usan).

import { TOOLS, type Tool } from './drawing/model'
import { reachedByKeyboard } from './focus'

/** Lo que se sabe de un atajo sin la página: su tecla de fábrica y cuándo cuenta. */
export interface ShortcutSpec {
  /** Qué hace, para la lista y el editor (interfaz: en inglés). */
  readonly description: string
  /** Las teclas que lo disparan: `e.code` (sea cual sea la distribución) con 'Ctrl+', 'Alt+' o
   *  'Shift+' delante si los lleva, en ese orden (Alt+KeyR, Shift+ArrowLeft, Ctrl+Shift+KeyZ). */
  readonly keys: readonly string[]
  /** Las que lo disparan por el carácter que escriben (`e.key`), con 'Alt+' delante si lo lleva:
   *  'Alt++', '+'. Para las que cambian de sitio según la distribución (el + del teclado español
   *  es otra tecla que el de EE. UU.) y salen igual en el teclado numérico. Sin Shift: en EE. UU.,
   *  el + ya lo pide. */
  readonly chars?: readonly string[]
  /** Se repite mientras la tecla sigue apretada (las flechas). Si no, la repetición no hace nada:
   *  mantener Alt+L no debe encender y apagar el log sin parar. */
  readonly repeat?: boolean
  /** Cuenta también con el foco en un campo (Esc). */
  readonly inFields?: boolean
  /** Tras atenderla, la tecla sigue su camino, a los demás que la escuchan (Esc: lo que cierra
   *  este atajo y lo que cierran los demás, de una vez). */
  readonly propagate?: boolean
  /** Solo con un dibujo seleccionado; entonces manda sobre el otro atajo de su tecla, esté donde esté
   *  el ratón (R0). */
  readonly selection?: boolean
  /** Solo si lo seleccionado se puede mover por ahí (KeyContext, `moves`); si no, la tecla es del otro
   *  atajo que la tenga. */
  readonly axis?: 'time' | 'price'
  /** La atiende el suceso del portapapeles del navegador (bindClipboard) y no la tecla, que sigue su
   *  camino: así se usa el portapapeles de verdad sin pedir permiso. */
  readonly clipboard?: boolean
  /** Reservado para lo que dice, sin acción todavía: la tecla se atiende (no llega al navegador)
   *  y no hace nada. */
  readonly reserved?: string
}

/** Las letras sueltas que Vimium 2.4.2 no usa de fábrica, más Espacio, `+` y `-` (R4). */
export const FREE_LOOSE_KEYS = ['KeyA', 'KeyC', 'KeyE', 'KeyQ', 'KeyS', 'KeyW', 'Space', '+', '-']

/** Las teclas sin Alt ni Ctrl que no son sueltas (no escriben): las de moverse y Esc. */
const NOT_TYPING = [
  'ArrowLeft',
  'ArrowRight',
  'ArrowUp',
  'ArrowDown',
  'Home',
  'End',
  'Escape',
  'Delete',
  'Backspace',
  'Enter',
]

export const SHORTCUTS = {
  'panel.price': { description: 'Open or close Chart', keys: ['Alt+Digit1'] },
  'panel.equity': { description: 'Open or close Equity', keys: ['Alt+Digit2'] },
  'panel.run': { description: 'Open or close Run', keys: ['Alt+Digit3'] },
  'panel.trials': { description: 'Open or close Trials', keys: ['Alt+Digit4'] },
  'panel.trades': { description: 'Open or close Trades', keys: ['Alt+Digit5'] },
  // Alt+M no llega: Chromium se la reserva.
  'panel.maximize': {
    description: 'Maximize or restore the active panel (the last clicked or opened)',
    keys: ['Alt+Digit0'],
  },
  // Maximizar llena la ventana; esta quita además las barras del navegador (fullscreen.ts).
  'view.fullscreen': {
    description: 'Full screen of the browser, with a panel maximized',
    keys: [],
  },
  'view.reset': {
    description: 'Reset: the whole run, automatic price scale',
    keys: ['Alt+KeyR'],
  },
  'view.auto': { description: 'Automatic price scale on/off', keys: ['Alt+KeyA'] },
  'view.log': { description: 'Logarithmic price scale on/off', keys: ['Alt+KeyL'] },
  'view.copyCandle': {
    description: 'Copy the candle under the cursor (also Shift+click)',
    keys: ['Alt+KeyC'],
  },
  'view.copyLink': {
    description: 'Copy a link to what the main chart shows (with its time span)',
    keys: ['Alt+KeyV'],
  },
  // Hd-24: el ⧉ del panel activo. Alt+Shift+C no lo usan Vimium 2.4.2 (con Alt,
  // solo f, p y m), Chromium ni el gestor de ventanas (comprobado el 2026-12-11); Alt+C sigue siendo la vela.
  'view.copyPanel': {
    description: 'Copy the active panel as text (TSV, also its ⧉ button)',
    keys: ['Alt+Shift+KeyC'],
  },
  'chart.smallerTf': { description: 'Smaller timeframe', keys: ['Alt+Comma'] },
  'chart.largerTf': { description: 'Larger timeframe', keys: ['Alt+Period'] },
  'chart.new': {
    description: 'Open a chart beside the active one, in its timeframe',
    keys: ['Alt+KeyN'],
  },
  'chart.close': { description: 'Close the active chart', keys: ['Alt+KeyW'] },
  // MC-2 = a: Alt+0 maximiza la sección; con Shift, el activo dentro de ella.
  'chart.focus': {
    description: 'Focus: the active chart alone in the section, and back',
    keys: ['Alt+Shift+Digit0'],
  },
  // Hd-28: Alt+M no llega (arriba: Chromium se la reserva, y Vimium también la usa); G, de grid.
  'chart.layouts': {
    description: 'Multi Chart: lay out up to 4 charts',
    keys: ['Alt+KeyG'],
  },
  'view.panLeft': { description: 'Pan left 10% of the view', keys: ['ArrowLeft'], repeat: true },
  'view.panRight': { description: 'Pan right 10% of the view', keys: ['ArrowRight'], repeat: true },
  'view.stepLeft': { description: 'Pan one candle left', keys: ['Shift+ArrowLeft'], repeat: true },
  'view.stepRight': {
    description: 'Pan one candle right',
    keys: ['Shift+ArrowRight'],
    repeat: true,
  },
  'view.zoomIn': {
    description: 'Zoom in, the last candle in view stays',
    keys: ['ArrowUp'],
    repeat: true,
  },
  'view.zoomOut': {
    description: 'Zoom out, the last candle in view stays',
    keys: ['ArrowDown'],
    repeat: true,
  },
  'view.start': { description: 'Start of the run, same zoom', keys: ['Home'] },
  'view.end': { description: 'End of the run, same zoom', keys: ['End'] },
  // Tc = b: con Alt en cualquier sitio y sueltas sobre el gráfico.
  'profile.merge': {
    description: 'Merge the profile under the mouse with the next one',
    keys: [],
    chars: ['Alt++', '+'],
    repeat: true,
  },
  'profile.split': {
    description: 'Undo the last merge of the profile under the mouse',
    keys: [],
    chars: ['Alt+-', '-'],
    repeat: true,
  },
  'app.options': { description: 'Options menu (⚙)', keys: ['Alt+KeyO'] },
  // Cayi, 2026-12-26: la leyenda que se recoge con un solo botón; por el leader, sin tecla propia.
  'view.legend': {
    description: 'Legend of the active chart: collapse or expand',
    keys: [],
  },
  'chart.indicators': {
    description: 'Indicators of the active chart (ƒx Indicators in its row)',
    keys: ['Alt+KeyI'],
  },
  // At-3 = a: sin tecla propia; Space ? (LEADER) o el botón ?.
  'app.shortcuts': { description: 'This list (also the ? button)', keys: [] },
  leader: {
    description: 'Shortcut menu: keys by group, Esc goes back a step',
    keys: ['Space'],
  },
  'app.close': {
    description: 'Close this list, the ⚙ menu, an indicator window and the help',
    keys: ['Escape'],
    inFields: true,
    propagate: true,
  },
  // Las herramientas de dibujo (Herr-1 = a, barra-diseno.md): por el leader, `Space d <tecla>`, la
  // minúscula para un dibujo y la mayúscula para que se quede armada (R3). Las de uso diario, también
  // con Alt (barra-diseno.md §5: T, H, J, B, Q, S y E; Alt+F es de Vimium, por eso el Fib va en B).
  'draw.trend': { description: 'Trend line', keys: ['Alt+KeyT'] },
  'draw.trendKeep': { description: 'Trend line, stays armed', keys: [] },
  'draw.ray': { description: 'Ray', keys: [] },
  'draw.rayKeep': { description: 'Ray, stays armed', keys: [] },
  // At-3 = a: Alt+H, la línea horizontal, como en TradingView.
  'draw.horizontal': { description: 'Horizontal line', keys: ['Alt+KeyH'] },
  'draw.horizontalKeep': { description: 'Horizontal line, stays armed', keys: [] },
  'draw.horizontalRay': { description: 'Horizontal ray', keys: ['Alt+KeyJ'] },
  'draw.horizontalRayKeep': { description: 'Horizontal ray, stays armed', keys: [] },
  'draw.vertical': { description: 'Vertical line', keys: [] },
  'draw.verticalKeep': { description: 'Vertical line, stays armed', keys: [] },
  'draw.channel': { description: 'Parallel channel', keys: [] },
  'draw.channelKeep': { description: 'Parallel channel, stays armed', keys: [] },
  'draw.fib': { description: 'Fib retracement', keys: ['Alt+KeyB'] },
  'draw.fibKeep': { description: 'Fib retracement, stays armed', keys: [] },
  'draw.fibExtension': { description: 'Trend-based fib extension', keys: [] },
  'draw.fibExtensionKeep': { description: 'Trend-based fib extension, stays armed', keys: [] },
  'draw.long': { description: 'Long position', keys: ['Alt+KeyQ'] },
  'draw.longKeep': { description: 'Long position, stays armed', keys: [] },
  'draw.short': { description: 'Short position', keys: ['Alt+KeyS'] },
  'draw.shortKeep': { description: 'Short position, stays armed', keys: [] },
  'draw.forecast': { description: 'Forecast', keys: [] },
  'draw.forecastKeep': { description: 'Forecast, stays armed', keys: [] },
  'draw.range': { description: 'Date and price range', keys: [] },
  'draw.rangeKeep': { description: 'Date and price range, stays armed', keys: [] },
  'draw.rectangle': { description: 'Rectangle', keys: [] },
  'draw.rectangleKeep': { description: 'Rectangle, stays armed', keys: [] },
  'draw.path': { description: 'Path (arrow)', keys: [] },
  'draw.pathKeep': { description: 'Path (arrow), stays armed', keys: [] },
  'draw.text': { description: 'Text', keys: [] },
  'draw.textKeep': { description: 'Text, stays armed', keys: [] },
  'draw.note': { description: 'Note', keys: [] },
  'draw.noteKeep': { description: 'Note, stays armed', keys: [] },
  'draw.priceLabel': { description: 'Price label', keys: [] },
  'draw.priceLabelKeep': { description: 'Price label, stays armed', keys: [] },
  // Con un dibujo seleccionado (R0; Cayi, 2026-12-26).
  'draw.delete': {
    description: 'Delete the selected drawings in view (not the locked ones)',
    keys: ['Delete', 'Backspace'],
    selection: true,
  },
  'draw.copy': {
    description: 'Copy the selected drawings (selected text on the page goes first)',
    keys: ['Ctrl+KeyC'],
    clipboard: true,
  },
  'draw.cut': {
    description: 'Cut the selected drawings in view (not the locked ones)',
    keys: ['Ctrl+KeyX'],
    clipboard: true,
  },
  'draw.paste': {
    description: 'Paste the copied drawings under the mouse, or beside where they were',
    keys: ['Ctrl+KeyV'],
    clipboard: true,
  },
  'draw.duplicate': {
    description: 'Duplicate the selected drawings',
    keys: ['Ctrl+KeyD'],
    selection: true,
  },
  // Por `e.key`: también el Intro del teclado numérico.
  'draw.settings': {
    description: 'Settings of the selected drawing (also double-click)',
    keys: [],
    chars: ['Enter'],
    selection: true,
  },
  'draw.left': {
    description: 'Move the selected drawings one candle left',
    keys: ['ArrowLeft'],
    repeat: true,
    selection: true,
    axis: 'time',
  },
  'draw.right': {
    description: 'Move the selected drawings one candle right',
    keys: ['ArrowRight'],
    repeat: true,
    selection: true,
    axis: 'time',
  },
  'draw.up': {
    description: 'Move the selected drawings one price step up',
    keys: ['ArrowUp'],
    repeat: true,
    selection: true,
    axis: 'price',
  },
  'draw.down': {
    description: 'Move the selected drawings one price step down',
    keys: ['ArrowDown'],
    repeat: true,
    selection: true,
    axis: 'price',
  },
  'draw.left10': {
    description: 'Move the selected drawings ten candles left',
    keys: ['Shift+ArrowLeft'],
    repeat: true,
    selection: true,
    axis: 'time',
  },
  'draw.right10': {
    description: 'Move the selected drawings ten candles right',
    keys: ['Shift+ArrowRight'],
    repeat: true,
    selection: true,
    axis: 'time',
  },
  'draw.up10': {
    description: 'Move the selected drawings ten price steps up',
    keys: ['Shift+ArrowUp'],
    repeat: true,
    selection: true,
    axis: 'price',
  },
  'draw.down10': {
    description: 'Move the selected drawings ten price steps down',
    keys: ['Shift+ArrowDown'],
    repeat: true,
    selection: true,
    axis: 'price',
  },
  // At-2 = a: la regla, con Alt+E en cualquier sitio y la e suelta sobre el gráfico.
  'draw.ruler': {
    description: 'Ruler: price, %, bars and time; gone at the next click',
    keys: ['Alt+KeyE', 'KeyE'],
  },
  // Las utilidades de la barra (barra-diseno.md §1), por el leader.
  'draw.magnet': { description: 'Magnet: weak on/off', keys: [] },
  'draw.magnetStrong': { description: 'Magnet: strong on/off', keys: [] },
  'draw.stay': { description: 'Stay in drawing mode on/off', keys: [] },
  'draw.lockAll': { description: 'Lock all drawings on/off', keys: [] },
  'draw.hideAll': { description: 'Hide all drawings on/off', keys: [] },
  'draw.deleteAll': { description: 'Delete drawings… (asks first, with the count)', keys: [] },
  // Dh-1; sin Alt+U. Sin selección también: tras deshacer un dibujo nuevo o
  // borrar uno no queda ninguna.
  'edit.undo': { description: 'Undo the last drawing change', keys: ['Ctrl+KeyZ'] },
  'edit.redo': { description: 'Redo', keys: ['Ctrl+Shift+KeyZ', 'Ctrl+KeyY'] },
} as const satisfies Record<string, ShortcutSpec>

export type ShortcutName = keyof typeof SHORTCUTS
/** Los reservados, que aún no hacen nada (sin `run` en bindShortcuts). */
export type ReservedName = {
  [N in ShortcutName]: (typeof SHORTCUTS)[N] extends { reserved: string } ? N : never
}[ShortcutName]
/** Los que atiende el portapapeles y no la tecla (bindClipboard). */
export type ClipboardName = {
  [N in ShortcutName]: (typeof SHORTCUTS)[N] extends { clipboard: true } ? N : never
}[ShortcutName]

const spec = (name: ShortcutName): ShortcutSpec => SHORTCUTS[name]

/** Una entrada del menú del leader: una tecla (por su carácter, `e.key`) que lleva a un atajo, o a
 *  un grupo con las suyas. `variant`, la mayúscula con la variante (R3). */
export interface LeaderItem {
  readonly key: string
  readonly label: string
  readonly name?: ShortcutName
  readonly items?: readonly LeaderItem[]
  readonly variant?: { readonly key: string; readonly label: string; readonly name: ShortcutName }
}

/** El atajo de una herramienta de dibujo (`draw.trend`) y el de la que se queda armada
 *  (`draw.trendKeep`). */
const toolShortcut = (tool: Tool) => `draw.${tool.name}` as ShortcutName
const keepShortcut = (tool: Tool) => `draw.${tool.name}Keep` as ShortcutName

/** Las herramientas en el grupo d del leader, en el orden de la barra y con su tecla (TOOLS de
 *  drawing/model.ts): la minúscula, un dibujo; la mayúscula, la que se queda armada (R3). */
const DRAW_TOOL_ITEMS: readonly LeaderItem[] = TOOLS.map((tool) => ({
  key: tool.key,
  label: spec(toolShortcut(tool)).description.toLowerCase(),
  name: toolShortcut(tool),
  variant: { key: tool.key.toUpperCase(), label: 'stays armed', name: keepShortcut(tool) },
}))

/** El menú del leader (R2). Sin deshacer ni rehacer: van solo con Ctrl+Z y Ctrl+Shift+Z.
 *  Las letras del grupo d, las de barra-diseno.md §5. */
export const LEADER: readonly LeaderItem[] = [
  {
    key: 'd',
    label: 'draw',
    items: [
      ...DRAW_TOOL_ITEMS,
      { key: 'e', label: 'ruler', name: 'draw.ruler' },
      {
        key: 'm',
        label: 'magnet weak',
        name: 'draw.magnet',
        variant: { key: 'M', label: 'strong', name: 'draw.magnetStrong' },
      },
      { key: 'k', label: 'stay in drawing mode', name: 'draw.stay' },
      { key: 'z', label: 'lock all', name: 'draw.lockAll' },
      { key: 'y', label: 'hide all', name: 'draw.hideAll' },
      { key: 'w', label: 'delete drawings…', name: 'draw.deleteAll' },
    ],
  },
  {
    key: 'v',
    label: 'view',
    items: [
      { key: 'r', label: 'reset', name: 'view.reset' },
      { key: 'a', label: 'automatic scale', name: 'view.auto' },
      { key: 'l', label: 'logarithmic scale', name: 'view.log' },
      { key: 'c', label: 'copy the candle', name: 'view.copyCandle' },
      { key: 'v', label: 'copy a link to the view', name: 'view.copyLink' },
      { key: 'h', label: 'collapse / expand the legend', name: 'view.legend' },
    ],
  },
  {
    key: 'w',
    label: 'charts',
    items: [
      { key: 'n', label: 'new chart', name: 'chart.new' },
      { key: 'w', label: 'close the chart', name: 'chart.close' },
      { key: 'g', label: 'multi chart', name: 'chart.layouts' },
      { key: ',', label: 'smaller timeframe', name: 'chart.smallerTf' },
      { key: '.', label: 'larger timeframe', name: 'chart.largerTf' },
      { key: '0', label: 'maximize / restore', name: 'panel.maximize' },
      {
        key: 'f',
        label: 'focus / back to the grid',
        name: 'chart.focus',
        variant: { key: 'F', label: 'full screen (maximized)', name: 'view.fullscreen' },
      },
      { key: '1', label: 'Chart', name: 'panel.price' },
      { key: '2', label: 'Equity', name: 'panel.equity' },
      { key: '3', label: 'Run', name: 'panel.run' },
      { key: '4', label: 'Trials', name: 'panel.trials' },
      { key: '5', label: 'Trades', name: 'panel.trades' },
    ],
  },
  { key: 'i', label: 'indicators', name: 'chart.indicators' },
  { key: 'o', label: 'options', name: 'app.options' },
  { key: '?', label: 'all shortcuts', name: 'app.shortcuts' },
  { key: '+', label: 'merge profile', name: 'profile.merge' },
  { key: '-', label: 'split profile', name: 'profile.split' },
]

/** Las filas de la lista de atajos (la del botón ?), en su orden: los atajos de cada fila, con su
 *  descripción si son más de uno. Los reservados van aparte, al final. */
export const KEY_LIST: readonly { names: readonly ShortcutName[]; description?: string }[] = [
  { names: ['panel.price'] },
  { names: ['panel.equity'] },
  { names: ['panel.run'] },
  { names: ['panel.trials'] },
  { names: ['panel.trades'] },
  { names: ['panel.maximize'] },
  { names: ['view.fullscreen'] },
  { names: ['view.reset'] },
  { names: ['view.auto'] },
  { names: ['view.log'] },
  { names: ['view.copyCandle'] },
  { names: ['view.copyLink'] },
  { names: ['view.copyPanel'] },
  { names: ['view.legend'] },
  { names: ['chart.smallerTf', 'chart.largerTf'], description: 'Smaller / larger timeframe' },
  { names: ['chart.new'] },
  { names: ['chart.close'] },
  { names: ['chart.layouts'] },
  { names: ['chart.focus'] },
  { names: ['view.panLeft', 'view.panRight'], description: 'Pan 10% of the view' },
  { names: ['view.stepLeft', 'view.stepRight'], description: 'Pan one candle' },
  {
    names: ['view.zoomIn', 'view.zoomOut'],
    description: 'Zoom in / out, the last candle in view stays',
  },
  { names: ['view.start', 'view.end'], description: 'Start / end of the run, same zoom' },
  {
    names: ['profile.merge', 'profile.split'],
    description: 'Merge the profile under the mouse with the next one / undo its last merge',
  },
  { names: ['app.options'] },
  { names: ['chart.indicators'] },
  { names: ['leader'] },
  { names: ['app.shortcuts'] },
  { names: ['app.close'] },
  ...TOOLS.map((tool) => ({
    names: [toolShortcut(tool), keepShortcut(tool)],
    description: `${spec(toolShortcut(tool)).description} (uppercase in Space d: stays armed)`,
  })),
  { names: ['draw.ruler'] },
  {
    names: ['draw.magnet', 'draw.magnetStrong'],
    description: 'Magnet weak / strong on/off (Space d m / M)',
  },
  { names: ['draw.stay'] },
  { names: ['draw.lockAll'] },
  { names: ['draw.hideAll'] },
  { names: ['draw.deleteAll'] },
  { names: ['draw.delete'] },
  { names: ['draw.copy'] },
  { names: ['draw.cut'] },
  { names: ['draw.paste'] },
  { names: ['draw.duplicate'] },
  { names: ['draw.settings'] },
  {
    names: ['draw.left', 'draw.right', 'draw.up', 'draw.down'],
    description: 'With a drawing selected: move it one candle / one price step',
  },
  {
    names: ['draw.left10', 'draw.right10', 'draw.up10', 'draw.down10'],
    description: 'With a drawing selected: move it ten candles / ten price steps',
  },
  { names: ['edit.undo'] },
  { names: ['edit.redo'] },
]

const CODE_NAMES: Record<string, string> = {
  Comma: ',',
  Period: '.',
  ArrowLeft: '←',
  ArrowRight: '→',
  ArrowUp: '↑',
  ArrowDown: '↓',
  Escape: 'Esc',
}

/** Cómo se escribe una tecla de `keys` o de `chars`: 'Alt+KeyR' → 'Alt+R', 'KeyE' → 'e' (la
 *  suelta, como se teclea), 'Alt+-' → 'Alt+−'. */
export function bindingLabel(binding: string): string {
  const mods = binding.match(/^((?:Ctrl\+|Alt\+|Shift\+)*)(.+)$/)!
  const [, prefix, rest] = mods
  let main = CODE_NAMES[rest] ?? rest.replace(/^Digit/, '')
  if (/^Key[A-Z]$/.test(rest)) main = prefix ? rest.slice(3) : rest.slice(3).toLowerCase()
  if (main === '-') main = '−'
  return prefix + main
}

/** Las teclas de `name`, cada una escrita (bindingLabel): primero las de `keys`, luego las de
 *  `chars`. */
export function keyLabels(name: ShortcutName): string[] {
  const s = spec(name)
  return [...s.keys, ...(s.chars ?? [])].map(bindingLabel)
}

/** El camino en el menú del leader hasta `name` ('v l'), o null si no está. */
export function leaderPath(name: ShortcutName, items = LEADER): string | null {
  for (const item of items) {
    if (item.name === name) return item.key
    if (item.variant?.name === name) return item.variant.key
    const inner = item.items && leaderPath(name, item.items)
    if (inner) return `${item.key} ${inner}`
  }
  return null
}

/** La tecla de `name` para un texto: la primera, o, si no tiene, su camino en el leader
 *  ('Space ?'); '' si no tiene ninguna de las dos (keys.test.mjs no lo deja pasar). */
export function keyLabel(name: ShortcutName): string {
  const path = leaderPath(name)
  return keyLabels(name)[0] ?? (path ? `${keyLabel('leader')} ${path}` : '')
}

const PLACEHOLDER = /\{key:([\w.]+)\}/g

/** Un hueco para la tecla de `name` dentro de un texto que se pinta después (una ficha de ayuda):
 *  keyText lo cambia por la tecla al pintarlo. Así el nombre lo comprueba tsc y la tecla es la del
 *  momento de pintar. */
export function k(name: ShortcutName): string {
  return `{key:${name}}`
}

/** `text` con cada hueco de k cambiado por su tecla (keyLabel). Uno con un nombre que no existe
 *  se queda tal cual, a la vista. */
export function keyText(text: string): string {
  return text.replace(PLACEHOLDER, (hole, name: string) =>
    name in SHORTCUTS ? keyLabel(name as ShortcutName) : hole,
  )
}

/** Si la tecla escrita así es suelta (R4): sin Alt ni Ctrl y no es de moverse ni Esc. */
export function isLoose(binding: string): boolean {
  return !/^(Ctrl|Alt)\+/.test(binding) && !NOT_TYPING.includes(binding.replace(/^Shift\+/, ''))
}

/** Las teclas sueltas que usa algún atajo, cada una una vez y escrita (bindingLabel): '+', 'e'… */
export function looseLabels(): string[] {
  const bindings = Object.values(SHORTCUTS).flatMap((s: ShortcutSpec) => [
    ...s.keys,
    ...(s.chars ?? []),
  ])
  return [...new Set(bindings.filter(isLoose).map(bindingLabel))]
}

/** Lo que importa de una pulsación (un KeyboardEvent, o uno inventado en las pruebas). */
export interface KeyPress {
  code: string
  key: string
  altKey: boolean
  shiftKey: boolean
  ctrlKey: boolean
  metaKey: boolean
}

/** Lo que tiene el foco, por las teclas que son suyas (focusKind): 'text', donde se escribe, todas;
 *  'list' (un desplegable, un menú, una tabla, las pestañas), Intro y las flechas; 'button', Intro;
 *  'none', ninguna. */
export type FocusKind = 'text' | 'list' | 'button' | 'none'

/** Dónde se pulsó: si el foco está en un campo (y si ese campo se queda las Alt+tecla,
 *  `data-own-keys`), qué tiene el foco, si el ratón está sobre un gráfico y si hay un dibujo
 *  seleccionado a la vista. */
export interface KeyContext {
  inField: boolean
  ownKeys: boolean
  focus: FocusKind
  overChart: boolean
  selected: boolean
  /** Por dónde se mueve lo seleccionado que se ve: de lado (velas) y de arriba abajo (precio). */
  moves: { time: boolean; price: boolean }
}

/** Nada seleccionado: las teclas de dibujo no son de ninguno. */
export const NO_SELECTION: Pick<KeyContext, 'selected' | 'moves'> = {
  selected: false,
  moves: { time: false, price: false },
}

/** Lo que se abre encima de los gráficos y se queda el teclado: por su papel (una ventanita, una
 *  pregunta, un menú, el leader) o, si no tiene uno de esos, por su clase. keys.test.mjs mira en
 *  style.css todo lo que va por encima de la página: una pieza nueva que no esté aquí salta allí. */
export const COVERS =
  '[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"], .shortcuts, .options-menu'

/** Si hay algo de eso abierto: entonces ninguna tecla es de un dibujo, que puede estar tapado. */
export const covered = (): boolean =>
  [...document.querySelectorAll(COVERS)].some((e) => e.checkVisibility())

/** Si Intro o una flecha (`binding`) es antes de lo que tiene el foco que del dibujo seleccionado. */
const ownedByFocus = (binding: string, focus: FocusKind) =>
  binding === 'Enter'
    ? focus === 'button' || focus === 'list'
    : focus === 'list' && /Arrow/.test(binding)

/** Si Ctrl+C y Ctrl+X, los de la página, son de los dibujos seleccionados: hay alguno a la vista, no
 *  se está en un campo de texto y no hay texto marcado en la página (`text`), que va antes. */
export const copiesDrawings = (
  where: Pick<KeyContext, 'focus' | 'selected'>,
  text: string,
): boolean => where.selected && where.focus !== 'text' && text === ''

/** La tecla de `e`: su código o, en el teclado numérico con Bloq Num apagado, la que es entonces (Supr,
 *  una flecha, Inicio, Fin). Con él encendido escribe, y no es ninguna de ellas. */
const keyCode = (e: KeyPress) =>
  e.code.startsWith('Numpad') && NOT_TYPING.includes(e.key) ? e.key : e.code

/** El atajo de una pulsación y con qué tecla de su lista, o null si no es de ninguno o no cuenta
 *  ahí. Con un dibujo seleccionado, primero los suyos (R0): fuera de los campos de texto y salvo lo
 *  que use lo que tiene el foco. Los demás: las sueltas (R4) y las flechas, solo con el ratón sobre un gráfico; con el foco en un
 *  campo, nada sin Alt (salvo los `inFields`), ni con Alt en uno con `data-own-keys`; con Meta,
 *  nada; con Ctrl, solo los que lo llevan en su tecla, y solo un campo de texto se los queda. Los del
 *  portapapeles, nunca: los atiende su suceso. */
export function shortcutFor(
  e: KeyPress,
  where: KeyContext,
): { name: ShortcutName; binding: string } | null {
  if (e.metaKey) return null
  const alt = e.altKey ? 'Alt+' : ''
  const code = `${e.ctrlKey ? 'Ctrl+' : ''}${alt}${e.shiftKey ? 'Shift+' : ''}${keyCode(e)}`
  const char = e.ctrlKey ? null : `${alt}${e.key}`
  const find = (names: ShortcutName[]) => {
    const byCode = names.find((n) => spec(n).keys.includes(code))
    const byChar = char === null ? undefined : names.find((n) => spec(n).chars?.includes(char))
    return byCode ? { name: byCode, binding: code } : byChar && { name: byChar, binding: char! }
  }
  const names = (Object.keys(SHORTCUTS) as ShortcutName[]).filter((n) => !spec(n).clipboard)
  if (where.selected && where.focus !== 'text') {
    const mine = find(names.filter((n) => spec(n).selection))
    if (mine && ownedByFocus(mine.binding, where.focus)) return null
    const axis = mine && spec(mine.name).axis
    if (mine && (!axis || where.moves[axis])) return mine
  }
  const found = find(names.filter((n) => !spec(n).selection))
  if (!found) return null
  const { binding } = found
  // Las flechas, Inicio y Fin, como hasta ahora, solo con el ratón encima: si no, desplazan la
  // ficha del run (decisión de Cayi). Esc vale en cualquier sitio.
  if (binding !== 'Escape' && !/^(Ctrl|Alt)\+/.test(binding) && !where.overChart) return null
  const typing = e.ctrlKey ? where.focus === 'text' : where.inField && (!e.altKey || where.ownKeys)
  if (typing && !spec(found.name).inFields) return null
  return found
}

/** Lo que hace un atajo en la página. */
export interface ShortcutAction {
  /** `repeat`: la tecla sigue apretada (solo los que se repiten). */
  run(repeat?: boolean): void
  /** Si da false, la tecla sigue su camino (p. ej. Esc sin nada que cerrar). */
  when?(): boolean
}

/** Lo que la página pone para cada atajo que no está reservado ni es del portapapeles. */
export type ShortcutActions = Record<
  Exclude<ShortcutName, ReservedName | ClipboardName>,
  ShortcutAction
>

/** El leader abierto, para que bindShortcuts le pase las teclas (leader.ts). */
export interface LeaderKeys {
  isOpen(): boolean
  /** Atiende una tecla con el menú abierto; false si no es suya y debe seguir su camino (una
   *  Alt+tecla, que además lo cierra). */
  key(e: KeyboardEvent): boolean
}

/** Si al apretar la tecla de ahora había algo abierto encima: esa misma tecla puede cerrarlo (Ctrl+X en
 *  el leader), y tampoco es de un dibujo. */
let pressedUnder = false

/** Lo que usa Espacio cuando tiene el foco: si se llegó a él con el teclado, Espacio es suyo. Las
 *  casillas de verificación y las de opción, también (D2 de revisor-22, opción a): no escriben. */
const SPACE_OWNERS =
  'button, [role="button"], a[href], summary, input[type="checkbox"], input[type="radio"]'

/** Atiende los atajos en toda la página, con `actions` (los reservados se atienden y no hacen
 *  nada), y, abierto, el menú del `leader` antes que nada. `overChart` dice si el ratón está sobre
 *  un gráfico, y `selection`, si hay un dibujo seleccionado a la vista y por dónde se mueve (nada, con
 *  algo abierto encima: covered).
 *
 *  La trampa del foco (MC run 34): tras pulsar LOG con el ratón, el foco se queda en el botón, y
 *  Espacio lo volvería a pulsar. Si se llegó a él con el teclado, Espacio es del botón; si no, se
 *  le quita el foco y Espacio abre el leader. Cómo llegó el foco lo apunta focus.ts. */
export function bindShortcuts(
  actions: ShortcutActions,
  leader: LeaderKeys,
  overChart: () => boolean,
  selection: () => Pick<KeyContext, 'selected' | 'moves'>,
): void {
  /** La tecla de un dibujo seleccionado que sigue apretada (`e.code`). */
  let held: string | null = null
  window.addEventListener('keyup', () => (held = null), true)
  window.addEventListener(
    'keydown',
    (e) => {
      pressedUnder = covered()
      if (leader.isOpen() && leader.key(e)) return
      const target = e.target instanceof HTMLElement ? e.target : null
      const owner = e.code === 'Space' && target?.matches(SPACE_OWNERS) ? target : null
      const where = {
        // Una casilla de verificación o de opción no escribe: Espacio, como en un botón.
        inField: isField(target) && !owner,
        ownKeys: target?.dataset.ownKeys !== undefined,
        focus: focusKind(target),
        overChart: overChart(),
        ...(pressedUnder ? NO_SELECTION : selection()),
      }
      const found = shortcutFor(e, where)
      const drawing = found !== null && !!spec(found.name).selection
      // Supr borró el dibujo y sigue apretada: lo que se repite ya no tiene dibujo, pero tampoco es
      // de lo que haya debajo (una pestaña con el foco se cerraría).
      if (e.repeat && held === e.code && !drawing) {
        e.preventDefault()
        e.stopPropagation()
        return
      }
      if (!e.repeat) held = drawing ? e.code : null
      if (!found) return
      const action = (actions as Partial<Record<ShortcutName, ShortcutAction>>)[found.name]
      if (action?.when?.() === false) return
      if (found.binding === 'Space' && owner) {
        if (reachedByKeyboard(owner)) return
        owner.blur()
      }
      e.preventDefault()
      if (!spec(found.name).propagate) e.stopPropagation()
      if (!e.repeat || spec(found.name).repeat) action?.run(e.repeat)
    },
    true, // en captura: dockview atiende teclas en sus pestañas
  )
}

/** Si `target` es un campo, que usa las teclas que escriben y las de moverse: uno de texto, un
 *  desplegable, algo `contenteditable` o un menú con flechas (`role="menu"`, popover.ts). */
export function isField(target: EventTarget | null): boolean {
  return (
    target instanceof HTMLElement &&
    (target.isContentEditable ||
      ['INPUT', 'SELECT', 'TEXTAREA'].includes(target.tagName) ||
      target.closest('[role="menu"]') !== null)
  )
}

/** Los que se quedan Intro y las flechas: un desplegable, los menús y las listas (también los de
 *  opción: las muestras de color), la tabla de filas (vtable.ts) y las pestañas de los paneles
 *  (dockview las recorre con las flechas y abre la que tiene el foco con Intro). */
const LISTS =
  'select, input[type="radio"], input[type="range"], [role="menu"], [role="listbox"], ' +
  '[role="radiogroup"], [role="tablist"], .vtable'
/** Los que Intro pulsa. Una casilla no, pero tampoco se escribe en ella. */
const BUTTONS =
  'button, a[href], summary, [role="button"], [role="tab"], input[type="checkbox"], ' +
  'input[type="button"], input[type="submit"], input[type="file"], input[type="color"]'

/** Qué teclas se queda lo que tiene el foco (FocusKind). */
export function focusKind(target: EventTarget | null): FocusKind {
  if (!(target instanceof HTMLElement)) return 'none'
  const clicked = target.matches(BUTTONS)
  // Un campo de texto, también dentro de un menú (el nombre de un espacio de trabajo).
  const writes = target.isContentEditable || target.matches('textarea, input')
  if (writes && !clicked && !target.matches(LISTS)) return 'text'
  if (target.closest(LISTS)) return 'list'
  return clicked ? 'button' : 'none'
}

/** Lo que el portapapeles necesita de los dibujos. */
export interface ClipboardOptions {
  /** Si hay un dibujo seleccionado a la vista. */
  selected(): boolean
  /** El texto de los seleccionados (y, con cut, los borra), o null si no hay nada que copiar. */
  copy(): string | null
  cut(): string | null
  /** Pega los dibujos de `text`; false si no lo son. */
  paste(text: string): boolean
}

/** Atiende copiar, cortar y pegar por los sucesos del navegador (R0): lo copiado va al portapapeles
 *  de verdad, y si no es de los dibujos, el navegador hace lo suyo. */
export function bindClipboard(o: ClipboardOptions): void {
  /** Si Ctrl+V sigue apretado: el suceso no lo dice, y una copia por repetición no es lo que se
   *  pide. */
  let repeating = false
  window.addEventListener('keydown', (e) => (repeating = e.repeat), true)
  window.addEventListener(
    'keyup',
    () => {
      repeating = false
      pressedUnder = false
    },
    true,
  )
  const blocked = () => pressedUnder || covered()
  const put = (e: ClipboardEvent, take: () => string | null) => {
    const where = {
      focus: focusKind(document.activeElement),
      selected: !blocked() && o.selected(),
    }
    if (!e.clipboardData || !copiesDrawings(where, getSelection()?.toString() ?? '')) return
    const text = take()
    // Sin nada (todos bloqueados), sin preventDefault: vaciaría lo que hubiera copiado.
    if (text === null) return
    e.clipboardData.setData('text/plain', text)
    e.preventDefault()
  }
  document.addEventListener('copy', (e) => put(e, o.copy))
  document.addEventListener('cut', (e) => put(e, o.cut))
  document.addEventListener('paste', (e) => {
    if (repeating || blocked() || focusKind(document.activeElement) === 'text') return
    if (o.paste(e.clipboardData?.getData('text/plain') ?? '')) e.preventDefault()
  })
}
