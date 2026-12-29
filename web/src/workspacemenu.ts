// El bloque "Workspace" del menú ⚙: un clic o Intro en un espacio de trabajo lo
// carga (preguntando antes si lo que se ve no está guardado en ninguno), y sus botones lo guardan
// (Save pisa el cargado; Save as…, con nombre nuevo), le cambian el nombre, lo borran, lo
// descargan a un archivo (Export) o suben uno (Import). Lo que pregunta (un nombre, si borrar o
// pisar) va en una línea del propio bloque, y lo que sale mal, debajo, con lo que dice el panel.
// El nombre del cargado se guarda en este navegador y lleva "•" si lo que se ve ya no es lo
// guardado. Lo puro, en workspaces.ts; el disco, en shelf.ts.
//
// Los dibujos (Dib3) van aparte, en su estante, por el `id` del espacio, y se guardan solos con
// cada trazo (Mz-a): por eso el "•" no los mira, y recargar uno con cambios sin guardar no los toca
// (Esp-e). Sin espacio cargado, los de Scratch (Esp-a). Save as… los copia al nuevo con ids nuevos
// (Esp-b), Delete los borra con él, diciendo cuántos (Esp-c), y Export los lleva en el archivo, que
// Import sube como espacio nuevo, con ids nuevos (Esp-d).
//
// "Cambiado en otro sitio" (Pis1): Save y Delete van con la huella con que se leyó el cargado; si
// otra pestaña u otro puerto lo cambió entretanto, pregunta: Overwrite, Reload o Cancel.

import { copyDrawings, deleteSpaceDrawings, type SpaceView, spaceDrawings } from './drawing/api'
import {
  type DrawingsFile,
  FORMAT_VERSION,
  migrate as migrateDrawings,
  newId as newDrawingId,
} from './drawing/model'
import { plural } from './format'
import { HELP_ON_HOVER, type Help, setHelp } from './help'
import type { OptionsMenu } from './options'
import { closePopover } from './popover'
import { pref, prefKey, savedWithPrefix } from './prefs'
import { type Saved, save } from './saved'
import { isChangedElsewhere, isName, NAME_RULE, type ShelfEntry, ShelfError, shelf } from './shelf'
import {
  applyStudies,
  isWorkspace,
  keepingAbsentRun,
  MAX_IMPORT_BYTES,
  newWorkspaceId,
  panelFor,
  runFor,
  type SavedWorkspace,
  STUDIES_PREFIX,
  sameWorkspace,
  workspaceOf,
} from './workspaces'

/** Lo que el bloque necesita del panel. */
export interface WorkspaceHost {
  /** Lo que se ve, como lo guardaría el panel; null mientras arranca. */
  view(): Saved | null
  /** El run que se ve: el que se queda al cargar un espacio sin run o con uno que no está. */
  run(): string | null
  /** Los runs de este checkout, los que se pueden abrir. */
  runs(): string[]
  /** Guarda lo pendiente y deja de guardar: al recargar, no debe pisar lo que se carga. */
  stopSaving(): void
  /** Se ha guardado `panel` en el espacio (Save, Save as…): lo guardado es ahora eso. */
  saved(panel: Omit<Saved, 'run'>): void
  /** El espacio de los dibujos cambió: el `id` del cargado, o 'scratch' sin ninguno (Esp-a). */
  spaceChanged(space: string): void
  /** Espera a que los dibujos cambiados estén guardados, o a que guardarlos falle (antes de
   *  copiarlos con Save as…): da cuántos cambios quedan sin guardar. */
  drawingsSettled(): Promise<number>
  /** Un aviso pasajero en la barra (el de main.ts). */
  notify(text: string): void
}

/** El espacio de los dibujos sin espacio de trabajo cargado (Esp-a). */
export const SCRATCH = 'scratch'

/** El espacio cargado, por su nombre ('' si ninguno). */
const loaded = pref('workspace', '')
/** Lo que se quedó al cargar `name` en lugar de lo suyo que no se pudo usar (load): la disposición
 *  de entonces, si la suya no se pudo leer, y el run, si el suyo no está en este checkout. Con eso
 *  se compara lo que se ve (isDirty): el primer cambio enciende el "•". */
interface Kept {
  name: string
  panel?: Omit<Saved, 'run'>
  run?: string
}
const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === 'object' && v !== null && !Array.isArray(v)
const kept = pref<Kept | null>('workspace:kept', null, {
  accept: (v) =>
    isObject(v) &&
    typeof v.name === 'string' &&
    (v.panel === undefined || isObject(v.panel)) &&
    (v.run === undefined || typeof v.run === 'string')
      ? (v as unknown as Kept)
      : undefined,
})
const workspaces = shelf('workspaces')
/** Las prefs que, si otra pestaña las cambia, dejan a esta desfasada (con las de los indicadores,
 *  por prefijo): lo que se ve y el cargado. */
const WATCHED = [
  prefKey('panel'),
  prefKey('workspace'),
  prefKey('workspace:kept'),
  prefKey('helpOnHover'),
]

/** Un espacio que Save as… va a pisar, tal como se leyó: su huella, su `id` y sus dibujos. */
interface Overwritten {
  id?: string
  tag: string
  count: number
  fingerprint: string
}

/** Los dibujos de un espacio como van en un archivo de Export: en el formato del modelo
 *  (drawing/model.ts), sin las huellas de la API. */
function exportable(view: SpaceView): DrawingsFile {
  const instruments: DrawingsFile['instruments'] = {}
  for (const [name, sec] of Object.entries(view.instruments)) {
    instruments[name] = {
      drawings: sec.drawings.map(({ fingerprint: _f, supported: _s, ...d }) => d),
      joins: sec.joins,
    }
  }
  return { version: FORMAT_VERSION, instruments }
}

const HELPS: Record<string, Help> = {
  block: {
    title: 'Workspace',
    text:
      'Lo que se ve, guardado con nombre: el run, los gráficos y su disposición, los ' +
      'indicadores y Help on hover.',
    blocks: [
      {
        title: 'Qué ves',
        rows: [
          ['clic, Intro', 'lo carga, en su run'],
          ['•', 'sin guardar: hasta Save, el espacio no cambia'],
        ],
      },
    ],
    warn:
      'Va en el disco de este equipo, en cualquier navegador o puerto; a otro equipo, con Export ' +
      'e Import.',
  },
  save: {
    title: 'Save',
    text: 'Guarda lo que se ve en el cargado; si otro lo cambió, pregunta (Overwrite, Reload).',
    blocks: [
      {
        title: 'Su run no está',
        text:
          'si se borró o viene de otro equipo, conserva el suyo, salvo que se haya cambiado de ' +
          'run; Save as…, igual.',
      },
    ],
  },
  saveAs: {
    title: 'Save as…',
    text: 'Guarda lo que se ve, con sus dibujos, como un espacio nuevo, y lo deja cargado.',
    blocks: [
      { title: 'Si ya existe', text: 'pregunta antes de pisarlo (Overwrite).' },
      {
        title: 'Pestaña desfasada',
        text:
          'si otra cambió los ajustes, es lo único que guarda lo que se ve, y lo de esta, hasta ' +
          'recargarla.',
      },
    ],
  },
  rename: {
    title: 'Rename',
    text: 'Cambia el nombre del espacio cargado.',
    blocks: [{ title: 'Si ya existe', text: 'no lo pisa: pide otro nombre.' }],
  },
  delete: {
    title: 'Delete',
    text:
      'Borra del disco el espacio cargado y sus dibujos, tras preguntar diciendo cuántos; lo que ' +
      'se ve no cambia.',
    blocks: [
      {
        title: 'De otra versión',
        text: 'uno que este panel no sabe leer solo se puede borrar (no exportar).',
      },
    ],
    warn: 'No hay papelera: para guardarlo aparte, Export antes.',
  },
  export: {
    title: 'Export',
    text:
      'Descarga el espacio cargado en un archivo .json, tal como está guardado (sin lo del "•"), ' +
      'con sus dibujos.',
    blocks: [
      {
        title: 'Para qué',
        text: 'guardarlo aparte al momento, o llevarlo a otro equipo con Import.',
      },
    ],
  },
  import: {
    title: 'Import',
    text:
      `Sube un .json de Export (hasta ${MAX_IMPORT_BYTES / 1024 / 1024} MiB) como un espacio ` +
      'más, con sus dibujos, con el nombre del archivo, sin cargarlo.',
    blocks: [{ title: 'Si ya existe', text: 'pregunta: otro nombre, o pisarlo (Replace).' }],
  },
}
for (const [key, help] of Object.entries(HELPS)) setHelp(`workspace:${key}`, help)

/** `text` en `max` caracteres como mucho, cortado con "…": un run de otro equipo puede ser largo
 *  y el aviso no debe llenar el menú. */
const clip = (text: string, max = 64) => (text.length > max ? `${text.slice(0, max - 1)}…` : text)

/** Si el panel se negó porque ya hay uno con ese nombre (412, por `If-None-Match`). */
const isTaken = (e: unknown) =>
  e instanceof ShelfError && e.status === 412 && e.reason !== 'changed-elsewhere'

/** Un botón del bloque; con `help`, la clave de su ayuda en HELPS. */
function button(label: string, run: () => void, help?: string) {
  const b = document.createElement('button')
  b.className = 'workspace-button'
  b.textContent = label
  if (help) b.dataset.help = `workspace:${help}`
  b.addEventListener('click', run)
  return b
}

function buttonRow(...items: HTMLElement[]) {
  const row = document.createElement('div')
  row.className = 'workspace-buttons'
  row.append(...items)
  return row
}

/** Crea el bloque y lo pone en el menú ⚙. */
/** Lo que dice el ⧉ de cada panel del espacio cargado (M9 de revisor-27): su nombre, con
 *  "(modified, •)" si lo que se ve ya no es él, o "none". */
export interface WorkspaceBlock {
  loadedText(): string
  /** El espacio de los dibujos al arrancar: el `id` del cargado (leído del disco) o 'scratch'. */
  space(): Promise<string>
}

export function addWorkspaceBlock(menu: OptionsMenu, host: WorkspaceHost): WorkspaceBlock {
  const block = document.createElement('div')
  block.className = 'workspace-block'
  const title = document.createElement('div')
  title.className = 'workspace-title'
  title.textContent = 'Workspace'
  title.dataset.help = 'workspace:block'
  const select = document.createElement('select')
  select.className = 'workspace-select'
  select.size = 3
  select.setAttribute('aria-label', 'Workspace')
  select.dataset.help = 'workspace:block'
  const saveButton = button('Save', () => attempt(saveLoaded()), 'save')
  const saveAsButton = button('Save as…', () => askSaveAs(), 'saveAs')
  const renameButton = button('Rename', () => askRename(), 'rename')
  const deleteButton = button('Delete', () => askDelete(), 'delete')
  const exportButton = button('Export', () => attempt(exportLoaded()), 'export')
  const file = document.createElement('input')
  file.type = 'file'
  file.accept = '.json,application/json'
  file.hidden = true
  const importButton = button('Import', () => file.click(), 'import')
  // Una pregunta: su texto, un nombre si lo pide, y sus botones con Cancel.
  const ask = document.createElement('div')
  ask.className = 'workspace-ask'
  const message = document.createElement('div')
  message.className = 'workspace-message'
  message.setAttribute('role', 'status')
  // Un aviso que dura mientras dure lo que dice (otra pestaña dejó a esta desfasada), aparte de lo
  // que dijo la última acción.
  const notice = document.createElement('div')
  notice.className = 'workspace-message workspace-notice'
  block.append(
    title,
    select,
    buttonRow(saveButton, saveAsButton, renameButton, deleteButton),
    buttonRow(exportButton, importButton, file),
    ask,
    message,
    notice,
  )

  let entries: ShelfEntry[] = []
  /** El cargado tal como está en el disco, para saber si lo que se ve ha cambiado. */
  let stored: SavedWorkspace | null = null
  /** La huella con que se leyó el cargado (Pis1): Save y Delete solo si sigue siendo esa. */
  let storedTag = ''
  /** El espacio de los dibujos que se le dijo al panel por última vez. */
  let space = ''
  /** El espacio de los dibujos de ahora: el `id` del cargado, o Scratch sin ninguno (Esp-a). */
  const drawingsSpace = () => (loaded.get() && stored?.id ? stored.id : SCRATCH)
  /** Le dice al panel de qué espacio son los dibujos, si cambió. */
  const tellSpace = () => {
    const next = drawingsSpace()
    if (next === space) return
    space = next
    host.spaceChanged(next)
  }
  /** El cargado que otra pestaña u otro panel borró (forgetGone), hasta cargar o guardar otro. */
  let gone = ''
  /** Si otra pestaña cambió lo que se ve o el cargado: lo que esta tiene en memoria ya no es lo
   *  del navegador, y guardar o cambiar el cargado mezclaría o pisaría lo de la otra. Hasta
   *  recargar, solo se puede cargar (recarga), exportar o importar. */
  let stale = false
  window.addEventListener('storage', (e) => {
    const key = e.key
    if (e.storageArea !== localStorage) return
    if (key !== null && !key.startsWith(STUDIES_PREFIX) && !WATCHED.includes(key)) return
    stale = true
    closeAsk()
    show()
  })

  /** Lo que se ve, como espacio: todo de la memoria de esta pestaña, no de localStorage. */
  const now = (): SavedWorkspace | null => {
    const view = host.view()
    return view && workspaceOf(view, savedWithPrefix(STUDIES_PREFIX), HELP_ON_HOVER.value.get())
  }
  const say = (text: string, error = false) => {
    message.textContent = text
    message.classList.toggle('error', error)
  }
  const fail = (what: string, e: unknown) =>
    say(`${what}: ${e instanceof Error ? e.message : String(e)}`, true)
  /** Lo que lanzó attempt y aún no ha acabado: mientras haya algo, el selector lo dice
   *  (`data-busy`), y la prueba de humo espera a que acabe en vez de dormir un rato fijo. */
  let working = 0
  function attempt(work: Promise<void>) {
    working++
    select.dataset.busy = ''
    work
      .catch((e) => fail('Error', e))
      .finally(() => {
        if (--working === 0) delete select.dataset.busy
      })
  }
  const exists = (name: string) => entries.some((e) => e.name === name)
  const sayTaken = (name: string) => say(`"${name}" already exists: pick another name.`, true)

  /** Lo de `ws` que no se pudo usar al cargarlo (load): su disposición, si no se pudo leer, y su
   *  run, si no está en este checkout. */
  const unusable = (ws: SavedWorkspace) => ({
    layout: panelFor(ws, '') === null,
    run: ws.run !== undefined && !host.runs().includes(ws.run),
  })
  /** Si lo que se ve ya no es el cargado (su "•"), calculado ahora y no al abrir el menú: con él
   *  abierto también se cambian cosas (Help on hover, los atajos Alt). En lo que de él no se pudo
   *  usar, se compara con lo que se quedó al cargarlo (`kept`); si no se sabe (cargado antes de
   *  recordarlo), con lo que se ve, como si fuera suyo. */
  function isDirty() {
    const view = now()
    if (!loaded.get() || stored === null || view === null) return false
    const lost = unusable(stored)
    const instead = kept.get()?.name === loaded.get() ? kept.get() : null
    const reference = {
      ...stored,
      panel: lost.layout ? (instead?.panel ?? view.panel) : stored.panel,
      run: lost.run ? (instead?.run ?? view.run) : stored.run,
    }
    return !sameWorkspace(view, reference)
  }

  /** El selector y los botones como están ahora: el cargado, con "•" si lo que se ve difiere. */
  function show() {
    const name = loaded.get()
    const dirty = isDirty()
    select.replaceChildren(new Option('— none —', ''))
    for (const { name: n } of entries) {
      select.append(new Option(n === name && dirty ? `${n} •` : n, n))
    }
    // Una lista y no un desplegable: se ven todos a la vez y cargar uno es un solo clic.
    select.size = Math.min(Math.max(entries.length + 1, 3), 8)
    select.value = name
    // Uno que este panel no sabe leer (de otra versión) solo se puede borrar: guardarlo,
    // renombrarlo o exportarlo perdería lo que trae.
    const known = exists(name)
    const unreadable = known && stored === null
    for (const b of [saveButton, renameButton, exportButton]) b.disabled = !known || unreadable
    deleteButton.disabled = !known
    // Desfasada, nada que pise lo que guardó la otra ni cambie el cargado sin recargar; Save as…
    // sí, que guarda lo de esta con nombre nuevo o preguntando antes de pisar.
    for (const b of [saveButton, renameButton, deleteButton]) b.disabled ||= stale
    select.options[0].disabled = stale
    const lost = stored && unusable(stored)
    const keptText = [
      lost?.layout && 'its layout could not be read',
      lost?.run && `run ${clip(stored?.run ?? '')} is not here`,
    ]
      .filter(Boolean)
      .join(' and ')
    if (name) gone = ''
    notice.textContent = stale
      ? 'Another tab changed the settings: Save as… to keep what you see here, then reload.'
      : unreadable
        ? `"${name}": this panel cannot read it.`
        : keptText
          ? `"${name}": ${keptText}: kept the current one.`
          : gone
            ? goneText(gone)
            : ''
    notice.classList.toggle('error', stale || unreadable || gone !== '')
  }

  /** Vuelve a leer la lista y el cargado del disco. Uno cargado que ya no está se olvida. Va
   *  siempre dentro de attempt, que marca el selector mientras dura. */
  async function refresh() {
    entries = await workspaces.list()
    forgetGone()
    const read = exists(loaded.get()) ? await workspaces.getTagged(loaded.get()) : null
    stored = read && isWorkspace(read.item) ? read.item : null
    storedTag = read?.tag ?? ''
    if (stored && !stored.id && !stale) await adoptId(loaded.get())
    tellSpace()
    show()
  }
  /** Si el cargado ya no está (otra pestaña u otro panel lo borró), se olvida: sus dibujos pasan a
   *  los de Scratch, para no volver a crear los suyos sin espacio que los nombre (r29, M9), y se
   *  dice. Desfasada, no: la otra pestaña manda. */
  function forgetGone() {
    const name = loaded.get()
    if (!name || exists(name) || stale) return
    loaded.set('')
    stored = null
    gone = name
    tellSpace()
    host.notify(goneText(name))
  }
  /** Lo que dice el bloque, hasta cargar o guardar otro, de un cargado que se borró en otro sitio. */
  const goneText = (name: string) => `"${name}" was deleted elsewhere: now drawing in Scratch.`
  /** Al volver a la pestaña: si el cargado sigue en el disco (M9). Lo demás, al abrir el menú. */
  async function checkLoaded() {
    if (!loaded.get() || stale) return
    entries = await workspaces.list()
    forgetGone()
    show()
  }
  window.addEventListener('focus', () => attempt(checkLoaded()))
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') attempt(checkLoaded())
  })
  /** Un espacio de antes de los dibujos recibe su `id` (Dib3): se escribe en el disco solo, con la
   *  huella con que se leyó; si otro lo cambió entretanto, se queda sin él hasta el próximo. */
  async function adoptId(name: string) {
    if (!stored) return
    const withId = { ...stored, id: newWorkspaceId() }
    try {
      const saved = await workspaces.put(name, withId, { ifMatch: storedTag })
      stored = withId
      storedTag = saved.tag
    } catch (e) {
      if (!isChangedElsewhere(e)) throw e
    }
  }
  /** Pregunta qué hacer con `name`, que otra pestaña u otro panel cambió desde que se leyó (Pis1):
   *  pisarlo con lo que se ve (`overwrite`), recargarlo o nada. */
  function askChanged(name: string, what: string, overwrite: () => Promise<void>) {
    question(`"${name}" changed elsewhere since you loaded it: ${what}`, null, [
      { label: 'Overwrite', run: () => attempt(overwrite()) },
      { label: 'Reload', run: () => attempt(load(name)) },
    ])
  }

  function closeAsk() {
    ask.replaceChildren()
    ask.hidden = true
  }
  /** Pregunta en el bloque: `text`, un campo con `value` si no es null, y un botón por cada
   *  opción (que recibe lo escrito), más Cancel. Intro es la primera opción. */
  function question(
    text: string,
    value: string | null,
    options: { label: string; run(name: string): void }[],
  ) {
    closeAsk()
    const label = document.createElement('span')
    label.textContent = text
    ask.append(label)
    const input = document.createElement('input')
    if (value !== null) {
      input.className = 'workspace-name'
      input.value = value
      input.maxLength = 64
      input.dataset.ownKeys = ''
      input.setAttribute('aria-label', 'Workspace name')
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') options[0].run(input.value.trim())
      })
      ask.append(input)
    }
    const buttons = options.map((o) => button(o.label, () => o.run(input.value.trim())))
    ask.append(buttonRow(...buttons, button('Cancel', closeAsk)))
    ask.hidden = false
    ;(value !== null ? input : buttons[0]).focus()
  }
  /** Si `name` vale como nombre; si no, lo dice. */
  const goodName = (name: string) => {
    if (isName(name)) return true
    say(`Bad name: ${NAME_RULE}.`, true)
    return false
  }

  /** Lo que guardan Save y Save as: lo que se ve, pero con el run del cargado si no está aquí y
   *  no se ha cambiado de run desde que se cargó (keepingAbsentRun), y entonces `absent`, ese run. */
  function toSave() {
    const ws = now()
    if (!ws) return null
    const instead = kept.get()?.name === loaded.get() ? kept.get() : null
    const lostRun = stored !== null && unusable(stored).run
    const saved = keepingAbsentRun(ws, stored, lostRun ? instead?.run : undefined)
    return { ws: saved, absent: saved.run !== ws.run ? saved.run : undefined }
  }
  /** Tras guardar como `name`: lo que se quedó en lugar de su run, si se conservó el ausente
   *  (`absent`), sigue valiendo para el "•"; si no, ya es todo suyo. */
  function keepAfterSave(name: string, absent: string | undefined) {
    const run = kept.get()?.run
    if (absent !== undefined && run !== undefined) kept.set({ name, run })
    else kept.reset()
  }
  /** Lo que dice Save de un run conservado. */
  const absentNote = (run: string | undefined) =>
    run === undefined ? '' : ` (run ${clip(run)} is not here: kept it in the workspace)`

  /** Guarda lo que se ve en el cargado. Con `force` (Overwrite), aunque otro lo haya cambiado. */
  async function saveLoaded(force = false): Promise<void> {
    const name = loaded.get()
    const saving = toSave()
    if (!name || !saving) return
    const ws = { ...saving.ws, id: stored?.id ?? newWorkspaceId() }
    try {
      const saved = await workspaces.put(name, ws, force ? {} : { ifMatch: storedTag })
      storedTag = saved.tag
    } catch (e) {
      if (!isChangedElsewhere(e)) throw e
      return askChanged(
        name,
        'overwrite it with what you see here, or reload it?',
        (): Promise<void> => saveLoaded(true),
      )
    }
    closeAsk()
    stored = ws
    host.saved(ws.panel)
    keepAfterSave(name, saving.absent)
    say(`Saved "${name}"${absentNote(saving.absent)}.`)
    await refresh()
  }

  function askSaveAs() {
    question('Save as', '', [
      { label: 'Save', run: (name) => goodName(name) && attempt(saveAs(name, true)) },
    ])
  }
  /** Guarda lo que se ve como `name` y lo deja cargado, con sus dibujos copiados (Esp-b). Con
   *  `createOnly`, si ya hay uno, pregunta antes de pisarlo, diciendo cuántos dibujos
   *  tiene: pisarlo los borra como Delete (Esp-c) y el pisado, con su mismo `id`, recibe los
   *  copiados; así no quedan dibujos huérfanos en el disco. `over`, el que se pisa, como se leyó. */
  async function saveAs(name: string, createOnly: boolean, over?: Overwritten): Promise<void> {
    const saving = toSave()
    if (!saving) return
    const id = over?.id ?? newWorkspaceId()
    try {
      await workspaces.put(
        name,
        { ...saving.ws, id },
        over ? { ifMatch: over.tag } : { createOnly },
      )
    } catch (e) {
      if (!isTaken(e)) return fail('Save failed', e)
      const found = await overwritten(name)
      const and = found.count ? ` and its ${plural(found.count, 'drawing')}` : ''
      return question(
        `"${name}" already exists. Overwrite it${and} with what you see here?`,
        null,
        [{ label: 'Overwrite', run: () => attempt(saveAs(name, false, found)) }],
      )
    }
    closeAsk()
    host.saved(saving.ws.panel)
    // Se copia lo guardado: lo que no se pudo guardar (sin panel, o rechazado) no va, y se dice.
    const unsaved = await host.drawingsSettled()
    const from = space || SCRATCH
    // Pisar el que se ve consigo mismo: sus dibujos ya son los que se ven.
    const same = id === from
    if (over?.count && !same) await deleteSpaceDrawings(id, over.fingerprint)
    const copied = same
      ? (await spaceDrawings(id)).count
      : await copyDrawings(await spaceDrawings(from), id, 'copy', newDrawingId)
    keepAfterSave(name, saving.absent)
    loaded.set(name)
    const replacing = over ? ', replacing the one there was' : ''
    const drawings = copied ? ` with ${plural(copied, 'drawing')}` : ''
    const lost = unsaved ? ` ${plural(unsaved, 'drawing change')} not saved yet: not copied.` : ''
    say(`Saved "${name}"${drawings}${replacing}${absentNote(saving.absent)}.${lost}`, !!unsaved)
    await refresh()
  }
  /** El espacio `name` que se va a pisar: su huella, su `id` (si tiene) y sus dibujos. */
  async function overwritten(name: string): Promise<Overwritten> {
    const { item, tag } = await workspaces.getTagged(name)
    const id = isWorkspace(item) && item.id ? item.id : undefined
    const view = id ? await spaceDrawings(id) : null
    return { id, tag, count: view?.count ?? 0, fingerprint: view?.fingerprint ?? '' }
  }

  function askRename() {
    const old = loaded.get()
    if (!old) return
    question('Rename to', old, [
      {
        label: 'Rename',
        run: (name) => {
          if (name === old) return closeAsk()
          if (!goodName(name)) return
          attempt(
            renameTo(old, name).catch((e) =>
              isTaken(e) ? sayTaken(name) : fail('Rename failed', e),
            ),
          )
        },
      },
    ])
  }
  /** Copia con el nombre nuevo, sin pisar ninguno, y luego borra el viejo. */
  async function renameTo(old: string, name: string) {
    const { item, tag } = await workspaces.getTagged(old)
    await workspaces.put(name, item, { createOnly: true })
    await workspaces.remove(old, tag)
    closeAsk()
    loaded.set(name)
    const was = kept.get()
    if (was?.name === old) kept.set({ ...was, name })
    say(`Renamed "${old}" to "${name}".`)
    await refresh()
  }

  function askDelete() {
    const name = loaded.get()
    if (!name) return
    attempt(askDeleteWithDrawings(name))
  }
  /** Pregunta si borrar `name` y sus dibujos, diciendo cuántos (Esp-c), y lo borra: primero el
   *  espacio (con su huella: si otro lo cambió, pregunta) y luego sus dibujos, con la huella de los
   *  que se contaron (si otro dibujó entretanto, no se borran y se dice). */
  async function askDeleteWithDrawings(name: string) {
    const id = stored?.id
    const drawings = id ? await spaceDrawings(id) : null
    const count = drawings?.count ?? 0
    const and = count ? ` and its ${plural(count, 'drawing')}` : ''
    const remove = async (force: boolean): Promise<void> => {
      try {
        await workspaces.remove(name, force ? undefined : storedTag)
      } catch (e) {
        if (!isChangedElsewhere(e)) return fail('Delete failed', e)
        return askChanged(
          name,
          'delete it anyway, or reload it?',
          (): Promise<void> => remove(true),
        )
      }
      closeAsk()
      loaded.set('')
      let note = ''
      if (id && drawings && count) {
        try {
          await deleteSpaceDrawings(id, drawings.fingerprint)
        } catch (e) {
          if (!isChangedElsewhere(e)) throw e
          note = ': its drawings changed meanwhile and were kept'
        }
      }
      say(`Deleted "${name}"${count && !note ? and : ''}${note}.`, note !== '')
      await refresh()
    }
    question(`Delete "${name}"${and}? There is no undo.`, null, [
      { label: 'Delete', run: () => attempt(remove(false)) },
    ])
  }

  async function exportLoaded() {
    const name = loaded.get()
    if (!name) return
    const item = await workspaces.get(name)
    const id = isWorkspace(item) ? item.id : undefined
    const view = id ? await spaceDrawings(id) : null
    // Sin dibujos, el archivo es el guardado tal cual.
    const drawings = view?.count ? exportable(view) : undefined
    const out = isObject(item) && drawings ? { ...item, drawings } : item
    const blob = new Blob([`${JSON.stringify(out, null, 2)}\n`], { type: 'application/json' })
    const link = document.createElement('a')
    const href = URL.createObjectURL(blob)
    link.href = href
    link.download = `${name}.json`
    link.click()
    // Revocarla al momento puede cortar la descarga en algún navegador (Firefox, Bugzilla 1282407).
    setTimeout(() => URL.revokeObjectURL(href), 1000)
    const unsaved = isDirty() ? ', without the unsaved changes (•)' : ''
    say(`Exported "${name}" as saved${unsaved}.`)
  }

  file.addEventListener('change', () => {
    const chosen = file.files?.[0]
    file.value = ''
    if (chosen) attempt(importFile(chosen))
  })
  async function importFile(chosen: File) {
    // Sin leerlo: uno enorme colgaría la pestaña, y el panel tampoco lo guardaría.
    if (chosen.size > MAX_IMPORT_BYTES)
      return say(
        `"${chosen.name}" is larger than ${MAX_IMPORT_BYTES / 1024 / 1024} MiB: not a workspace file.`,
        true,
      )
    let item: unknown
    try {
      item = JSON.parse(await chosen.text())
    } catch {
      item = null
    }
    if (!isWorkspace(item)) return say(`"${chosen.name}" is not a workspace file.`, true)
    const name = chosen.name.replace(/\.json$/i, '')
    if (isName(name) && !exists(name)) return importAs(item, name)
    const why = isName(name) ? `"${name}" already exists.` : 'Import as'
    askImport(item, isName(name) ? name : '', why)
  }
  function askImport(item: SavedWorkspace, name: string, why: string) {
    question(why, name, [
      { label: 'Import', run: (typed) => goodName(typed) && attempt(importAs(item, typed)) },
      {
        label: 'Replace',
        run: (typed) => goodName(typed) && attempt(askReplace(item, typed)),
      },
    ])
  }
  /** Replace sobre uno que existe: pregunta antes diciendo cuántos dibujos tiene, que se borran con
   *  él como con Delete (r29, I3); sobre uno que no, lo importa sin más. */
  async function askReplace(item: SavedWorkspace, name: string) {
    await refresh()
    if (!exists(name)) return importAs(item, name)
    const found = await overwritten(name)
    const and = found.count ? ` and its ${plural(found.count, 'drawing')}` : ''
    question(`Replace "${name}"${and} with the file?`, null, [
      { label: 'Replace', run: () => attempt(importAs(item, name, found)) },
    ])
  }
  /** Sube `item` como `name`, con un `id` nuevo (no pisa los dibujos de ningún otro) y sus dibujos,
   *  si los trae, con ids nuevos (Esp-d). Con `over` (Replace), pisa ese, tal como se leyó, y borra
   *  sus dibujos como Delete, enteros al diario (Esp-c): ninguno queda huérfano en el disco. */
  async function importAs(item: SavedWorkspace, name: string, over?: Overwritten) {
    const { drawings, ...plain } = item
    const id = newWorkspaceId()
    try {
      await workspaces.put(
        name,
        { ...plain, id },
        over ? { ifMatch: over.tag } : { createOnly: true },
      )
    } catch (e) {
      if (isTaken(e)) {
        await refresh()
        return askImport(item, name, `"${name}" already exists.`)
      }
      if (isChangedElsewhere(e))
        return say(`"${name}" changed elsewhere since you asked: not replaced.`, true)
      throw e
    }
    closeAsk()
    let kept = ''
    if (over?.id && over.count) {
      try {
        await deleteSpaceDrawings(over.id, over.fingerprint)
      } catch (e) {
        if (!isChangedElsewhere(e)) throw e
        kept = ' (its drawings changed meanwhile and were kept)'
      }
    }
    const file = migrateDrawings(drawings)
    const copied = file ? await copyDrawings(file, id, 'import', newDrawingId) : 0
    const what = copied ? ` with ${plural(copied, 'drawing')}` : ''
    const gone = over?.count && !kept ? ` and its ${plural(over.count, 'drawing')}` : ''
    say(
      over
        ? `Imported "${name}"${what}, replacing the one there was${gone}${kept}.`
        : `Imported "${name}"${what}.`,
      kept !== '',
    )
    if (drawings !== undefined && !file)
      say(`Imported "${name}", but its drawings are in a format this panel cannot read.`, true)
    await refresh()
  }

  // Las flechas (y las letras) solo mueven la selección; cargan el clic o Intro. Por
  // `click` y no por `change`: un clic en el que ya se movió con las flechas no cambia el valor.
  select.addEventListener('click', () => {
    if (select.value !== loaded.get()) attempt(choose(select.value))
  })
  select.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && select.value !== loaded.get()) attempt(choose(select.value))
  })

  /** Elige `name` en la lista: "— none —" deja de tener uno cargado sin tocar lo que se ve; otro,
   *  lo carga, pero si lo que se ve no está guardado en ningún espacio, pregunta antes. */
  async function choose(name: string) {
    const current = loaded.get()
    if (!name) {
      loaded.set('')
      stored = null
      tellSpace()
      return show()
    }
    show() // hasta cargarlo, el selector sigue en el de ahora
    if (await savedSomewhere()) return load(name)
    const text =
      stored !== null
        ? `"${current}" has unsaved changes (•). Load "${name}" and lose them?`
        : `What you see is not saved in any workspace. Load "${name}" and lose it?`
    question(text, null, [{ label: 'Load', run: () => attempt(load(name)) }])
  }

  /** Si lo que se ve está guardado: es el cargado sin "•" o algún otro de la lista. */
  async function savedSomewhere() {
    const view = now()
    if (!view || (stored !== null && !isDirty())) return true
    // A la vez y no uno tras otro: con 200, uno tras otro tardaba casi un segundo.
    const items = await Promise.all(entries.map((e) => workspaces.get(e.name).catch(() => null)))
    return items.some((item) => isWorkspace(item) && sameWorkspace(view, item))
  }

  /** Carga `name`: escribe sus prefs y recarga la página en su run (si no está aquí, en el de
   *  ahora: lo dice el bloque al abrirse, show). */
  async function load(name: string) {
    const item = await workspaces.get(name)
    if (!isWorkspace(item)) return say(`"${name}" is not a workspace this panel can read.`, true)
    closePopover()
    // Lo suyo que no se puede usar se queda como está ahora: la disposición, también en el run al
    // que se va, y el run. Se recuerda para compararlo después (isDirty). Antes de stopSaving, tras
    // el que view() ya no da nada.
    const view = host.view()
    host.stopSaving()
    const run = runFor(item, host.runs(), host.run() ?? '')
    const panel = panelFor(item, run)
    const runKept = item.run !== undefined && item.run !== run
    if (panel) save(panel)
    else if (view) save({ ...view, run })
    if (view && (!panel || runKept)) {
      const { run: _, ...current } = view
      kept.set({ name, panel: panel ? undefined : current, run: runKept ? run : undefined })
    } else kept.reset()
    applyStudies(item, localStorage)
    HELP_ON_HOVER.value.set(item.helpOnHover)
    loaded.set(name)
    location.search = run ? `?run=${encodeURIComponent(run)}` : ''
  }

  menu.addBlock(block, () => {
    closeAsk()
    say('')
    attempt(refresh())
  })
  closeAsk()
  // Con uno cargado, se lee ya (y no al abrir el menú): el ⧉ dice si lleva "•", y los dibujos son
  // los de su `id`.
  const first = loaded.get() ? refresh().catch(() => {}) : Promise.resolve()
  return {
    loadedText: () => {
      const name = loaded.get()
      if (!name) return 'none'
      return isDirty() ? `${name} (modified, •)` : name
    },
    space: async () => {
      await first
      return drawingsSpace()
    },
  }
}
