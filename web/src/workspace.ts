// Los paneles acoplables (dockview): se abren y cierran con la barra o con Alt+tecla, se mueven
// arrastrando su pestaña y se redimensionan por los bordes; panel.maximize (Alt+0) maximiza o
// restaura el activo, y el botón ⤢ de una barra de pestañas, ese grupo. Las teclas, de la fila de
// números, las dice y las atiende keys.ts ('panel.<id>'). Al pasar el ratón por su pestaña, cada
// panel explica qué es.
//
// La página hace scroll, como Binance (Cayi, 2026-11-30 y, el pliegue, 2026-12-03): la fila de
// arriba llena la ventana bajo el header y la fila del run, y lo que se arrastre debajo conserva su
// alto en px; cada panel tiene un alto mínimo y, si no cabe, la página baja en vez de apretarlo
// (las cuentas, en pageheight.ts). De fábrica, nada va debajo: un grupo
// [Chart | Equity | Trades] y, al lado, [Run | Trials], los dos en el pliegue y sin scroll. El
// mínimo se pone a los grupos de dockview (`setConstraints`), que no lo guardan en la disposición:
// los espacios guardados no cambian (con
// `addPanel({minimumHeight})`, dockview lo guardaría en cada panel y lo pisaría al cargar lo
// guardado). Al arrastrar un borde, solo cambian los grupos que lo tocan (sashes.ts): los demás llevan
// mientras dura un mínimo y un máximo, que tampoco se guardan. Maximizado, el grupo llena la ventana entera (o su mínimo): sin el header, sin la barra
// del run y sin el hueco del borde; con
// Chart delante, tampoco su barra de pestañas (2026-12-28: "no hace falta que esté esta barra").
//
// Todos los paneles son fijos (PanelSpec): se cierran y se reabren con el mismo contenido. Los
// gráficos de precio van dentro de uno, la sección Chart (chartsection.ts, MC-0): hasta MC-0, cada
// uno era un panel, y lo guardado así se convierte antes de llegar aquí (withSection, saved.ts).

import {
  type AddPanelOptions,
  createDockview,
  DefaultTab,
  type DockviewApi,
  type DockviewGroupPanel,
  type DockviewPanelApi,
  type IGroupHeaderProps,
  type SerializedDockview,
  themeDark,
} from 'dockview-core'
import 'virtual:dockview.css'
import { barAlertButton } from './baralert'
import { markClosed, tooSoon } from './closing'
import { reachedByKeyboard } from './focus'
import { escapeHeld, inFullscreen, leaveFullscreen, onFullscreenChange } from './fullscreen'
import { type Grid, holdWhileDragged, setSizes } from './groupsizes'
import { type Help, setHelp } from './help'
import { k, keyText } from './keys'
import {
  aloneInColumn,
  byContent,
  columnShapes,
  DOCK_GAP,
  type Ended,
  endsAlone,
  FOLDING,
  foldLayout,
  type GroupHeight,
  gapExtras,
  groupMinimum,
  isChart,
  type Minimum,
  maximizedHeight,
  sameSizes,
  TAB_BAR,
  wholeHeights,
  wholePx,
  withGaps,
  withoutBackground,
} from './pageheight'
import { closePopover, menuKeys, togglePopover } from './popover'
import { type Arrival, fillingGaps, hasNewGroup } from './sashes'

export interface PanelSpec {
  id: string
  title: string
  element: HTMLElement
  /** Lo que explica al pasar el ratón por su pestaña. */
  help: Help
  /** El sitio, dentro del panel, al que bajan la señal de los avisos, ⛶ y ⤢ de su grupo al maximizarlo
   *  con él delante: la barra de pestañas deja entonces de verse. Sin él, se quedan en ella. */
  actions?: HTMLElement
  /** Dónde se abre: junto al primer panel, junto a todos (`of: 'all'`) o, con `within`, como otra
   *  pestaña en el grupo del panel `of` (la última, o en `index`). Con varios, el primero que se
   *  pueda (`within`, si `of` está abierto; junto al primero, si lo está); si ninguno, donde
   *  dockview lo ponga. */
  place?: Place | Place[]
}

type Place =
  | { direction: 'below' | 'right'; size: number; of: 'first' | 'all' }
  | { direction: 'within'; of: string; index?: number }

export interface Workspace {
  toggle(id: string): void
  /** Abre el panel fijo `id` o, si ya está abierto, trae su pestaña delante; nunca lo cierra. */
  show(id: string): void
  isOpen(id: string): boolean
  /** Maximiza el panel activo, o lo restaura si ya lo estaba. */
  toggleMaximize(): void
  /** Si hay un panel maximizado. */
  maximized(): boolean
  /** El id del panel activo (el último pulsado o abierto, el de panel.maximize), o null. */
  activePanel(): string | null
  close(id: string): void
  setTitle(id: string, title: string): void
  /** Guarda en el panel otros `params` (los que guardaría toJSON), sin recrearlo. */
  setParams(id: string, params: Record<string, unknown>): void
  /** La disposición: paneles, grupos y tamaños, con los params de cada uno. */
  toJSON(): SerializedDockview
  /** Pone una disposición de toJSON. Si no se puede (de otra versión, rota, con un panel que no
   *  existe, como un gráfico de antes de MC-0 sin convertir), vuelve a la de fábrica y devuelve
   *  false. */
  restore(layout: SerializedDockview): boolean
  /** La disposición de fábrica: los paneles fijos, todos abiertos (cada uno en su `place`). */
  reset(): void
  /** Avisa de cada cambio de la disposición (abrir, cerrar, mover, redimensionar). */
  onChange(cb: () => void): void
  /** Avisa cuando un panel vuelve a verse tras estar oculto detrás de otra pestaña de su grupo:
   *  mientras tanto no tenía tamaño y no pudo seguir a los demás. */
  onShown(cb: (id: string) => void): void
  /** Vuelve a mirar el mínimo de cada panel (`minimumOf`) y, si alguno cambió, lo pone, con un
   *  separador arrastrado donde está (Hd-10): tras poner o quitar un panel de indicador de un
   *  Chart, o cambiar su alto (Hd-20). */
  refit(): void
  /** Si Run · Trials está desplegado (Hd-22): solo en su columna, mide su contenido entero. */
  unfolded(): boolean
  /** Lo pliega o lo despliega, como su botón pero sin avisar (para abrir lo guardado); Reset y una
   *  disposición que no se puede poner lo pliegan. */
  setUnfolded(on: boolean): void
}

/** Lo que la página pone en el espacio de trabajo, aparte de sus paneles. */
export interface WorkspaceHooks {
  /** Avisa cada vez que se reabre un panel fijo. */
  onOpen(id: string): void
  /** El alto mínimo de un panel que lo sabe (la sección Chart, por sus gráficos y sus paneles de
   *  indicadores: Hd-20), con su barra de pestañas, o undefined para el de MIN_HEIGHT. */
  minimumOf?(id: string): number | undefined
  /** Abre o cierra el menú Multi Chart (Hd-28) colgado de `anchor`, el botón del grupo de la
   *  sección Chart. */
  multiChart?(anchor: HTMLElement): void
  /** Copia en texto el panel `id`, el de delante del grupo cuyo ⧉ se pulsó (Hd-24). */
  copy?(id: string): void
  /** Pone o quita la pantalla completa del navegador (⛶). */
  fullscreen?(): void
}

/** Crea los paneles fijos, todos abiertos, en `container`, debajo de `above` (el header y la fila
 *  del run, que dejan el pliegue), con lo de `hooks`. */
export function createWorkspace(
  container: HTMLElement,
  above: HTMLElement,
  panels: PanelSpec[],
  hooks: WorkspaceHooks,
): Workspace {
  const { onOpen } = hooks
  const multiChart = (anchor: HTMLElement) => hooks.multiChart?.(anchor)
  const copy = (id: string) => hooks.copy?.(id)
  const byId = new Map(panels.map((p) => [p.id, p]))
  for (const p of panels) setHelp(`panel:${p.id}`, p.help)
  // El elemento de cada panel fijo, para medir el contenido de Run · Trials desplegado: si cambia
  // (otro run, otro ancho), su grupo lo sigue. `fitted`, más abajo: un ResizeObserver avisa siempre
  // después del script que observa, cuando ya existe. Cada reapertura, Reset o carga crea otro
  // elemento; el de antes se deja de observar al soltarlo.
  const contents = new Map<string, HTMLElement>()
  const contentWatch = new ResizeObserver(() => {
    if (fitted.unfolded()) fitted.refit()
  })
  /** Dónde van la señal, ⛶ y ⤢ del grupo `id` en vez de en su barra de pestañas (PanelSpec.actions), o null:
   *  solo maximizado, y si ese sitio está de verdad en el grupo. */
  const rowOf = (id: string) => {
    const group = api.groups.find((g) => g.id === id)
    const row = byId.get(group?.activePanel?.id ?? '')?.actions
    return row && group?.api.isMaximized() && group.element.contains(row) ? row : null
  }
  const changeListeners: (() => void)[] = []
  const shownListeners: ((id: string) => void)[] = []
  const watchShown = (id: string, panel: DockviewPanelApi) => {
    let hidden = !panel.isVisible
    panel.onDidVisibilityChange(({ isVisible }) => {
      if (isVisible && hidden) for (const cb of shownListeners) cb(id)
      hidden = !isVisible
    })
  }
  const api = createDockview(container, {
    // El hueco entre grupos, de dockview.
    theme: { ...themeDark, gap: DOCK_GAP },
    createComponent: ({ id, name }) => {
      const element = document.createElement('div')
      element.className = 'host'
      return {
        element,
        init: ({ api: panel }) => {
          element.append(byId.get(name)!.element)
          watchShown(id, panel)
          contents.set(id, element)
          contentWatch.observe(element)
        },
        dispose: () => contentWatch.unobserve(element),
      }
    },
    // dockview crea otra pestaña cada vez que el panel cambia de grupo: todas llevan la ayuda.
    defaultTabComponent: 'help',
    createTabComponent: ({ id }) => {
      const tab = new DefaultTab()
      tab.element.dataset.help = `panel:${id}`
      return tab
    },
    // `restore`, más abajo: un botón no se pulsa antes de que exista.
    createRightHeaderActionComponent: () =>
      groupActions(
        () => restore(),
        multiChart,
        copy,
        () => hooks.fullscreen?.(),
        rowOf,
      ),
    // `closed` y `addTo`, más abajo, como `restore`.
    createLeftHeaderActionComponent: () => addButton(closed, (group, id) => addTo(group, id)),
  })
  // De fábrica, una pestaña añadida a un grupo (`within`) se queda detrás: el grupo enseña la suya.
  const open = (spec: PanelSpec, factory = false) =>
    api.addPanel(options(api, spec, panels[0].id, factory))
  const reopen = (id: string) => {
    open(byId.get(id)!)
    onOpen(id)
  }
  const toggle = (id: string) => {
    const panel = api.getPanel(id)
    if (panel) api.removePanel(panel)
    else reopen(id)
  }
  /** Los paneles fijos cerrados, en el orden de `panels`: los que ofrece el + de cada grupo. */
  const closed = () => panels.filter((p) => !api.getPanel(p.id))
  /** Abre el panel fijo `id` como pestaña del grupo `group`, delante (el + de ese grupo). */
  const addTo = (group: string, id: string) => {
    const spec = byId.get(id)!
    changing(() => {
      api.addPanel({
        id,
        component: id,
        title: spec.title,
        position: { referenceGroup: group, direction: 'within' },
      })
      onOpen(id)
    })()
  }
  const reset = () => {
    api.clear()
    for (const spec of panels) open(spec, true)
  }
  for (const spec of panels) open(spec, true)
  const fitted = minimums(
    api,
    container,
    above,
    (id, component) => {
      const group = api.getPanel(id)?.group
      const tabs = group?.activePanel?.id === id && rowOf(group.id) ? TAB_BAR : 0
      return (hooks.minimumOf?.(id) ?? byContent(id, component)) - tabs
    },
    (id) => contents.get(id),
    () => {
      for (const cb of changeListeners) cb()
    },
  )
  const restore = () => {
    fitted.beforeExit()
    api.exitMaximizedGroup()
  }
  // dockview también sale del maximizado por su cuenta, sin avisar antes: al añadir, quitar o
  // mover un grupo y al activar otro (addView, removeView, moveView y doSetGroupAndPanelActive, en
  // 8.8.3). Lo haría en el alto del maximizado, y los grupos perderían sus tamaños de antes
  // (revisor-24, I1). Así que todo lo que puede llevarle a ello pasa antes por `beforeExit`, como
  // `restore`, y después por `settle`, que pone el pliegue si había uno maximizado o si cambió qué
  // grupos hay. Traer delante un panel ya abierto no lo pone: un separador arrastrado se queda
  // (Hd-10).
  const changing =
    <A extends unknown[]>(change: (...args: A) => void) =>
    (...args: A) => {
      const exited = fitted.beforeExit()
      change(...args)
      fitted.settle(exited)
    }
  api.onDidRemovePanel(markClosed)
  // Lo mismo con lo que hace dockview solo, desde las pestañas: cerrarla con su ✕, soltar una
  // pestaña arrastrada y sacarla flotando con Shift. `settle`, en el siguiente fotograma: lo de
  // dockview llega después que esto.
  const byDockview = () => {
    if (fitted.beforeExit()) requestAnimationFrame(() => fitted.settle(true))
  }
  api.onWillDrop(({ kind, position }) => {
    byDockview()
    if (kind === 'edge')
      fitted.arriving(position === 'left' || position === 'top' ? 'first' : 'last')
  })
  const closeIn = (e: Event) =>
    e.target instanceof Element ? e.target.closest('.dv-default-tab-action') : null
  // La ✕ que se apretó. En una pantalla táctil, apretar el borde de una pestaña de detrás la trae
  // delante, y su ✕ sale bajo el dedo antes del click: ese no la cierra.
  let closePressed: Element | null = null
  container.addEventListener('pointerdown', (e) => (closePressed = closeIn(e)), true)
  container.addEventListener(
    'click',
    (e) => {
      const close = closeIn(e)
      if (!close) return
      // `detail` 0: sin puntero (el lector de pantalla, un `click()`).
      if (tooSoon(e) || (e.detail > 0 && close !== closePressed)) e.preventDefault()
      else byDockview()
    },
    true,
  )
  container.addEventListener(
    'pointerdown',
    (e) => {
      if (
        e.shiftKey &&
        e.target instanceof Element &&
        e.target.closest('.dv-tabs-and-actions-container')
      )
        byDockview()
    },
    true,
  )
  api.onDidLayoutChange(fitted.fit)
  // Maximizar deja la página arriba del todo: al volver, donde estaba.
  let scrolled = 0
  api.onDidMaximizedGroupChange(({ isMaximized }) => {
    if (isMaximized) scrolled = scrollY
    fitted.refold()
    if (isMaximized) requestAnimationFrame(() => intoView(container))
    else {
      scrollTo(0, scrolled)
      // La pantalla completa es de lo maximizado: sin ello, ⛶ no estaría para quitarla.
      leaveFullscreen().catch(() => {})
    }
  })
  // Si el navegador cede Esc no se sabe hasta la primera vez.
  onFullscreenChange(setFullscreenHelp)
  fitted.fold()
  return {
    toggle: changing(toggle),
    show: changing((id: string) => {
      const panel = api.getPanel(id)
      if (panel) panel.api.setActive()
      else reopen(id)
    }),
    isOpen: (id) => api.getPanel(id) !== undefined,
    toggleMaximize: () => {
      if (api.hasMaximizedGroup()) restore()
      else if (api.activePanel) api.maximizeGroup(api.activePanel)
    },
    maximized: () => api.hasMaximizedGroup(),
    activePanel: () => api.activePanel?.id ?? null,
    close: changing((id: string) => {
      const panel = api.getPanel(id)
      if (panel) api.removePanel(panel)
    }),
    setTitle: (id, title) => api.getPanel(id)?.api.setTitle(title),
    setParams: (id, params) => api.getPanel(id)?.api.updateParameters(params),
    toJSON: () => withoutMaximized(fitted.unsqueezed(() => fitted.own(api.toJSON()))),
    restore: (layout) => {
      // Un componente que no existe rompería a medias: se mira antes.
      const states = Object.values(layout.panels ?? {})
      const known = (state: { id: string; contentComponent?: string }) =>
        byId.has(state.contentComponent ?? '') && state.id === state.contentComponent
      try {
        if (!states.every(known)) throw new Error('bad layout')
        api.fromJSON(fitted.prepare(withoutMaximized(layout)))
        return true
      } catch {
        fitted.forget()
        reset()
        return false
      }
    },
    // Reset pone siempre el pliegue, también si dockview devolviera los mismos grupos.
    reset: changing(() => {
      fitted.forget()
      reset()
      fitted.fold()
    }),
    onChange: (cb) => {
      api.onDidLayoutChange(cb)
      changeListeners.push(cb)
    },
    onShown: (cb) => shownListeners.push(cb),
    refit: fitted.refit,
    unfolded: fitted.unfolded,
    setUnfolded: (on) => fitted.setUnfolded(on),
  }
}

function options(
  api: DockviewApi,
  spec: PanelSpec,
  firstId: string,
  inactive: boolean,
): AddPanelOptions {
  const base = { id: spec.id, component: spec.id, title: spec.title }
  const places = spec.place === undefined ? [] : [spec.place].flat()
  const place = places.find(
    (p) => p.of === 'all' || api.getPanel(p.of === 'first' ? firstId : p.of),
  )
  if (!place) return base
  if (place.direction === 'within') {
    const position = {
      referencePanel: api.getPanel(place.of)!,
      direction: 'within',
      index: place.index,
    } as const
    return { ...base, position, inactive }
  }
  const reference = place.of === 'first' ? api.getPanel(firstId) : undefined
  const size = place.direction === 'below' ? 'initialHeight' : 'initialWidth'
  return {
    ...base,
    position: reference
      ? { referencePanel: reference, direction: place.direction }
      : { direction: place.direction },
    [size]: place.size,
  }
}

setHelp('panel:add', {
  title: 'Add a panel',
  text: 'Abre en este grupo, como otra pestaña, un panel que está cerrado.',
  blocks: [
    {
      title: 'Cómo',
      rows: [
        ['la lista', 'los cerrados: Chart, Equity, Trades, Run y Trials'],
        ['↑ ↓, Intro, Esc', 'elegir, abrir y cerrar la lista'],
        [`${k('panel.price')}…${k('panel.trades')}`, 'abren o cierran cada uno donde iba'],
        ['✕ de su pestaña', 'lo cierra'],
      ],
    },
  ],
})

setHelp('panel:maximize', {
  title: `Maximize (${k('panel.maximize')})`,
  text: `Este panel llena la ventana. Se sale con ⤢, ${k('panel.maximize')} o Space w 0; Esc no.`,
  blocks: [
    {
      title: 'Cómo',
      rows: [
        [k('panel.maximize'), 'con el último panel pulsado'],
        ['se ocultan', 'todo lo demás y, en Chart, sus pestañas'],
        ['recargar, Workspace', 'lo abren restaurado: no se guarda ni pone "•"'],
      ],
    },
  ],
})

/** El botón ⤢ de la barra de pestañas de un grupo: maximiza ese grupo o,
 *  si ya lo está, lo restaura con `restore`, como panel.maximize con el activo. Maximizado, su
 *  dibujo y su nombre cambian a los de restaurar, también si lo maximizó el atajo. */
function maximizeButton(restore: () => void) {
  const element = document.createElement('div')
  element.className = 'group-actions'
  const b = document.createElement('button')
  b.type = 'button'
  b.className = 'icon maximize'
  b.dataset.help = 'panel:maximize'
  element.append(b)
  let unsubscribe = () => {}
  return {
    element,
    button: b,
    init: ({ api, containerApi }: IGroupHeaderProps) => {
      const show = () => {
        const on = api.isMaximized()
        b.classList.toggle('on', on)
        b.title = `${on ? 'Restore' : 'Maximize'} (${keyText(k('panel.maximize'))})`
        b.setAttribute('aria-label', on ? 'Restore' : 'Maximize')
      }
      b.addEventListener('click', () => (api.isMaximized() ? restore() : api.maximize()))
      // El ratón no le deja el foco: un Intro o un Espacio pensados para otra cosa lo volverían a
      // pulsar. Con Tab se sigue llegando.
      b.addEventListener('pointerdown', (e) => e.preventDefault())
      const changes = containerApi.onDidMaximizedGroupChange(show)
      unsubscribe = () => changes.dispose()
      show()
    },
    dispose: () => unsubscribe(),
  }
}

/** Lo que dice la ficha de ⛶, según si Esc llega al panel en pantalla completa (fullscreen.ts). */
function setFullscreenHelp() {
  setHelp('panel:fullscreen', {
    title: `Full screen (${k('view.fullscreen')})`,
    text: 'Quita también las barras del navegador; el panel sigue maximizado al salir.',
    blocks: [
      {
        title: 'Para salir',
        rows: [
          ['⛶', 'o su tecla; restaurar el panel también sale'],
          escapeHeld()
            ? [
                'Esc mantenido',
                'sale; corto, es del panel: suelta la herramienta o cierra lo abierto',
              ]
            : ['Esc', 'sale antes de llegar al panel: este navegador no lo cede'],
        ],
      },
    ],
  })
}
setFullscreenHelp()

/** El botón ⛶ de la barra de pestañas del grupo maximizado, a la izquierda de ⤢, que así no se mueve:
 *  pone y quita la pantalla completa del navegador (`toggle`). */
function fullscreenButton(toggle: () => void) {
  const b = document.createElement('button')
  b.type = 'button'
  b.className = 'icon fullscreen'
  b.dataset.help = 'panel:fullscreen'
  let unsubscribe = () => {}
  return {
    element: b,
    init: ({ api, containerApi }: IGroupHeaderProps) => {
      const show = () => {
        const on = inFullscreen()
        b.hidden = !api.isMaximized() || !document.fullscreenEnabled
        b.classList.toggle('on', on)
        const label = on ? 'Exit full screen' : 'Full screen'
        b.setAttribute('aria-label', `${label} (${keyText(k('view.fullscreen'))})`)
      }
      b.addEventListener('click', toggle)
      // Como ⤢: el ratón no le deja el foco.
      b.addEventListener('pointerdown', (e) => e.preventDefault())
      const changes = containerApi.onDidMaximizedGroupChange(show)
      const stop = onFullscreenChange(show)
      unsubscribe = () => {
        changes.dispose()
        stop()
      }
      show()
    },
    dispose: () => unsubscribe(),
  }
}

/** El botón "+" al final de la tira de pestañas de un grupo:
 *  abre la lista de los paneles
 *  fijos cerrados (`closed`) y el elegido se abre en ese grupo (`add`). Sin ninguno cerrado, la
 *  lista lo dice, tenue. */
function addButton(closed: () => PanelSpec[], add: (group: string, id: string) => void) {
  const element = document.createElement('div')
  element.className = 'group-add'
  const b = document.createElement('button')
  b.type = 'button'
  b.className = 'add-panel'
  b.textContent = '+'
  b.dataset.help = 'panel:add'
  b.setAttribute('aria-label', 'Add a panel')
  element.append(b)
  return {
    element,
    init: ({ group }: IGroupHeaderProps) => {
      b.addEventListener('click', () => {
        const wasOpen = b.getAttribute('aria-expanded') === 'true'
        const list = document.createElement('div')
        list.className = 'popup-list'
        const items = closed().map((spec) => {
          const item = document.createElement('button')
          item.type = 'button'
          item.className = 'popup-item'
          item.textContent = spec.title
          item.dataset.panel = spec.id
          item.addEventListener('click', () => {
            closePopover()
            add(group.id, spec.id)
          })
          return item
        })
        list.append(...items)
        if (items.length === 0) {
          const empty = document.createElement('div')
          empty.className = 'popup-empty'
          empty.textContent = 'Nothing else to add yet'
          list.append(empty)
        }
        togglePopover({ anchor: b, label: 'Add a panel', content: [list], className: 'add-menu' })
        if (!wasOpen && items.length)
          menuKeys(
            list,
            items.map((item) => [item]),
          )
      })
    },
    dispose: () => {},
  }
}

setHelp('panel:multichart', {
  title: `Multi Chart (${k('chart.layouts')})`,
  text: 'Varios gráficos a la vez, hasta 4, dentro de esta sección.',
  blocks: [
    {
      title: 'Al elegir',
      rows: [
        ['los que hay', 'se quedan, con su marco y sus indicadores'],
        ['los nuevos', 'en el marco del activo'],
        ['los de más', 'se cierran los últimos, salvo el activo y el principal'],
        [`${k('chart.new')} ${k('chart.close')}`, 'uno más junto al activo; cerrar el activo'],
      ],
    },
  ],
})

setHelp('panel:copy', {
  title: `Copy as text (${k('view.copyPanel')})`,
  text: 'Copia este panel en texto, por tabuladores, para una hoja de cálculo o un agente.',
  blocks: [
    {
      title: 'Qué copia',
      rows: [
        ['Chart, Equity', 'lo que está a la vista, vela a vela'],
        ['Trades', 'la tabla entera, con filtro, orden y totales'],
        [k('view.copyPanel'), 'lo mismo con el panel activo'],
      ],
    },
  ],
  warn: 'Los números de la API, sin formato; de más de 5000 velas, las últimas.',
})

/** El botón ⧉ de la barra de pestañas de un grupo (Hd-24): copia en texto el panel de delante
 *  (`copy`, con su id), como view.copyPanel con el activo. Va siempre justo a la izquierda de ⤢,
 *  así que está en el mismo sitio en todos los grupos (Multi Chart, que solo sale con un Chart
 *  delante, a su izquierda). */
function copyButton(copy: (id: string) => void) {
  const b = document.createElement('button')
  b.type = 'button'
  b.className = 'icon copy'
  b.dataset.help = 'panel:copy'
  b.setAttribute('aria-label', `Copy as text (${keyText(k('view.copyPanel'))})`)
  // Como ⤢: el ratón no le deja el foco.
  b.addEventListener('pointerdown', (e) => e.preventDefault())
  return {
    element: b,
    init: ({ group }: IGroupHeaderProps) => {
      b.addEventListener('click', () => {
        const id = group.activePanel?.id
        if (id) copy(id)
      })
    },
  }
}

/** Los botones de la derecha de la tira de pestañas de un grupo: Multi Chart (Hd-28), solo si
 *  delante está la sección Chart, ⧉ (copyButton), ⛶ (fullscreenButton), solo maximizado, y ⤢
 *  (maximizeButton); maximizado, delante de todos, la señal de los avisos de la barra (baralert.ts).
 *  `multiChart` abre su menú; `copy` copia el panel de delante, y `fullscreen` pone o quita la pantalla
 *  completa. La señal, ⛶ y ⤢ se mudan, los mismos, a donde diga `rowOf` (con Chart maximizado, a su
 *  fila); la barra se oculta sola mientras ⤢ no está en ella (style.css), así que nunca faltan los dos. */
function groupActions(
  restore: () => void,
  multiChart: (anchor: HTMLElement) => void,
  copy: (id: string) => void,
  fullscreen: () => void,
  rowOf: (group: string) => HTMLElement | null,
) {
  const max = maximizeButton(restore)
  const copier = copyButton(copy)
  const full = fullscreenButton(fullscreen)
  const b = document.createElement('button')
  b.type = 'button'
  b.className = 'icon multichart'
  b.dataset.help = 'panel:multichart'
  b.setAttribute('aria-label', `Multi Chart (${keyText(k('chart.layouts'))})`)
  let maximized = () => false
  const alert = barAlertButton(() => maximized(), max.button)
  // La señal, la primera: al salir o irse, los demás, que van pegados a la derecha, no se mueven.
  const moving = [alert.element, full.element, max.button]
  const inBar = [alert.element, b, copier.element, full.element, max.button]
  max.element.append(...inBar)
  let unsubscribe = () => {}
  // Lo que tenía el foco del teclado en la barra al ocultarse (una pestaña, ⧉): lo recupera si, al volver,
  // nadie ha pulsado nada con el ratón y nada tiene el foco. El que dejó un clic, no: un Supr pensado para
  // un dibujo cerraría Chart desde su pestaña. Enfocar otra cosa no lo olvida: el leader (`Space w 0`) se
  // lleva el foco a su casilla mientras está abierto.
  let left: HTMLElement | null = null
  const forget = () => {
    left = null
    removeEventListener('pointerdown', forget, true)
  }
  const leave = (element: HTMLElement) => {
    left = element
    addEventListener('pointerdown', forget, true)
  }
  /** Pone la señal, ⛶ y ⤢ en `row` o, sin ella, en la barra; `restored`, si es por restaurar el panel y no
   *  por haberse puesto otro delante. */
  const place = (row: HTMLElement | null, restored: boolean) => {
    if (max.button.parentElement === (row ?? max.element)) return
    const focused = document.activeElement
    if (row) row.append(...moving)
    else max.element.append(...inBar)
    // Mudado, un botón pierde el foco.
    const moved = moving.find((e) => e === focused)
    if (moved) moved.focus({ preventScroll: true })
    else if (row) {
      const bar = max.element.closest('.dv-tabs-and-actions-container')
      if (focused instanceof HTMLElement && reachedByKeyboard(focused) && bar?.contains(focused))
        leave(focused)
    }
    if (row) return
    const back = left
    forget()
    if (restored && back?.isConnected && document.activeElement === document.body)
      back.focus({ preventScroll: true })
  }
  return {
    element: max.element,
    init: (props: IGroupHeaderProps) => {
      max.init(props)
      copier.init(props)
      full.init(props)
      maximized = () => props.api.isMaximized()
      const maximizing = props.containerApi.onDidMaximizedGroupChange(() => {
        place(rowOf(props.group.id), chartInFront() !== null)
        alert.show()
      })
      alert.show()
      const chartInFront = () => {
        const panel = props.group.activePanel
        return panel && isChart(panel.api.component) ? panel.id : null
      }
      const show = () => {
        b.hidden = chartInFront() === null
      }
      b.addEventListener('click', () => {
        if (chartInFront()) multiChart(b)
      })
      b.addEventListener('pointerdown', (e) => e.preventDefault())
      const changes = props.group.api.onDidActivePanelChange(() => {
        show()
        place(rowOf(props.group.id), false)
      })
      unsubscribe = () => {
        changes.dispose()
        maximizing.dispose()
      }
      show()
    },
    dispose: () => {
      unsubscribe()
      forget()
      alert.dispose()
      full.dispose()
      max.dispose()
    },
  }
}

/** La disposición sin el grupo maximizado: maximizar es mirar un
 *  momento, así que ni se guarda (en el navegador ni en los espacios) ni se reabre así, aunque lo
 *  traiga algo guardado antes. El resto de la disposición es la de sin maximizar: dockview la
 *  serializa restaurando un momento. */
function withoutMaximized(layout: SerializedDockview): SerializedDockview {
  // dockview (8.8.3) lo pone en grid, pero el tipo de SerializedDockview no lo declara.
  const { maximizedNode: _, ...grid }: SerializedDockview['grid'] & { maximizedNode?: unknown } =
    layout.grid
  return { ...layout, grid }
}

/** El alto de la zona de los paneles (`container`) y los mínimos de cada grupo de `api`
 *  (pageheight.ts). `above` es lo que hay encima (el header y la barra de Lab): el pliegue es el
 *  alto de la ventana bajo él.
 *
 *  `fold` pone el pliegue: la fila de arriba hasta el borde de abajo de la ventana y lo de debajo
 *  con su alto en px (foldLayout); maximizado, la zona al alto de la ventana, sin barras ni huecos
 *  (`fillWindow`), o al mínimo del maximizado si es más. Se pone al abrir, al cambiar el tamaño de la ventana o de lo de
 *  encima, al cambiar qué grupos o paneles hay o dónde (abrir, cerrar, mover, Reset) y al maximizar
 *  o salir (`refold`); nunca al arrastrar un separador. Con `keep`, siempre que no sea la ventana, lo
 *  de encima ni Reset, una fila de arriba arrastrada se queda donde está, o sube justo a su mínimo
 *  (Hd-10: "se queda donde lo suelta hasta que cambie el tamaño de la ventana o recargue"), si su
 *  columna sigue con los mismos grupos y paneles: si gana o pierde uno, vuelve al pliegue. `fit`, a
 *  cada aviso de dockview: pone a cada grupo el mínimo de sus paneles, el fondo de página bajo los
 *  que acaban antes del fondo de la zona (con un separador arrastrado, lo que se ve de ellos lo
 *  sigue) y, si cambió un mínimo o qué grupos o paneles hay o dónde, el pliegue con `keep`. `prepare`
 *  devuelve una disposición guardada con el pliegue ya puesto, y la zona a su alto, antes de
 *  ponerla: si no, dockview la repartiría en el alto de antes. `own` lee la disposición de dockview
 *  sin ese fondo (withoutBackground): es lo que se guarda.
 *
 *  Run plegado (Hd-22): un grupo de Run · Trials solo en su columna (`foldable`) acaba en el
 *  pliegue, sin scroll propio, con lo que no cabe bajo un difuminado y un botón abajo a la
 *  izquierda (`unfolded` y `setUnfolded`) que lo despliega: entonces mide su contenido entero
 *  (`contentOf`, el elemento del panel que se ve, con su alto natural), y la zona crece con él si
 *  es más alto que la columna de al lado. `changed` avisa de un cambio del botón (se guarda), y
 *  `forget` vuelve a lo de fábrica (plegado). Maximizado, el grupo es como los demás: llena la
 *  pantalla con su propio scroll.
 *
 *  `beforeExit`, antes de salir del maximizado: devuelve a la zona el alto que tenía sin
 *  maximizar, para que dockview reparta en él y no en el del maximizado, que es menor y le haría
 *  perder los tamaños de antes; devuelve si había uno maximizado. `unsqueezed` lee la disposición
 *  (`read`) con ese alto y luego vuelve al del maximizado: dockview la serializa saliendo del
 *  maximizado un momento, y en el alto menor apretaría los grupos ocultos y les cambiaría el
 *  tamaño que recuerdan para cuando vuelvan a verse (con Run · Trials maximizado, Chart 608 /
 *  Equity 240 volvía como 460/388). `settle`, tras un `beforeExit`: si había uno maximizado, el
 *  pliegue y dockview al alto de la zona que queda; si no, lo de `fit`. Solo se escribe lo que
 *  cambia. */
function minimums(
  api: DockviewApi,
  container: HTMLElement,
  above: HTMLElement,
  minimum: Minimum,
  contentOf: (id: string) => HTMLElement | undefined,
  changed: () => void,
) {
  const given = new WeakMap<object, number>()
  let written = 0
  // Lo que cada grupo cede a los huecos de su columna (`lost`), y lo que se le da de más por ello, en
  // enteros (`extras`), que su mínimo tiene que llevar.
  let lost: ReadonlyMap<string, number> = new Map()
  let extras: ReadonlyMap<string, number> = new Map()
  const countGaps = (json: SerializedDockview) => {
    lost = gapExtras(json, DOCK_GAP)
    extras = gapExtras(json, DOCK_GAP, true)
  }
  // El alto de la zona sin maximizar, mientras hay uno maximizado.
  let kept: number | null = null
  // Qué grupos hay, con qué paneles y cuáles van solos en su columna: si cambia, el pliegue se vuelve a poner.
  let shape = ''
  let folding = false
  // Run · Trials, desplegado (Hd-22).
  let unfolded = false
  // Los grupos que acaban antes del fondo de la zona y el fondo de página que dejan debajo.
  let ended: Ended[] = []
  // Lo que dio el último pliegue a la fila de arriba de cada columna: si ahora mide otra cosa, se
  // arrastró (Hd-10).
  let tops: GroupHeight[] = []
  // Lo que había en cada columna entonces: solo se conserva lo arrastrado en las que siguen igual.
  let columns: ReadonlyMap<string, string> = new Map()
  // Los tamaños de antes de lo último que cambió, o null si no hay (recién abierto).
  let sizesBefore: SerializedDockview | null = null
  // Los últimos que no puso un cambio de ventana: de ellos sale cada reparto. Partir del anterior sumaba
  // los redondeos de cada paso, y un grupo que llegó a su mínimo en una ventana baja se quedaba en él.
  let chosen: SerializedDockview | null = null
  // Si lo último que se soltó fue un panel en el borde de toda la zona, hasta el reparto que lo sigue.
  let arrival: Arrival | null = null
  // Si la zona llena la ventana: sin lo de encima y sin los huecos de los bordes (style.css).
  let whole = false
  const fillWindow = (on: boolean) => {
    whole = on
    document.documentElement.classList.toggle('maximized', on)
  }
  /** Los dos huecos de los bordes, arriba y abajo o a los lados: el relleno de `container`. */
  const edges = () => (whole ? 0 : 2 * DOCK_GAP)
  let minHeight = ''
  // Solo si cambia: cada escritura hace que dockview vuelva a repartir y avise de un cambio.
  const setPage = (height: number) => {
    written = height
    const next = `${height + edges()}px`
    if (next === minHeight) return
    minHeight = next
    container.style.minHeight = next
  }
  // `clientWidth`, `clientHeight` e `innerHeight` redondean al más cercano: con zoom, medio px de más es
  // una barra de scroll. Se miden los de verdad, y se redondea hacia abajo.
  const zoneWidth = () => wholePx(container.getBoundingClientRect().width) - edges()
  const layout = () =>
    api.layout(zoneWidth(), wholePx(container.getBoundingClientRect().height) - edges())
  const windowProbe = document.createElement('div')
  windowProbe.className = 'window-probe'
  document.body.append(windowProbe)
  const windowHeight = () => windowProbe.getBoundingClientRect().height
  /** El alto que queda para los grupos: la ventana, sin lo de encima ni los huecos de los bordes. */
  const foldHeight = () =>
    whole
      ? windowHeight()
      : windowHeight() - (above.getBoundingClientRect().bottom + scrollY) - edges()
  /** El alto de la barra de pestañas del grupo cuyo elemento es `group`. */
  const tabsOf = (group: HTMLElement) =>
    group.querySelector<HTMLElement>(':scope > .dv-tabs-and-actions-container')?.offsetHeight ?? 0
  const contentIn = (group: DockviewGroupPanel) =>
    group.element.querySelector<HTMLElement>(':scope > .dv-content-container')
  /** El mínimo de un panel; desplegado, el de Run · Trials que se ve, el alto entero de su
   *  contenido con su pestaña. */
  const withContent: Minimum = (id, component) => {
    const base = minimum(id, component)
    const element = unfolded ? contentOf(id) : undefined
    const group = element?.closest<HTMLElement>('.dv-groupview.foldable')
    if (!element || !group || !element.isConnected) return base
    return Math.max(base, element.offsetHeight + tabsOf(group))
  }
  // Maximizado, ninguno: el maximizado llena la ventana, sin fondo debajo.
  const backgroundOf = (group: DockviewGroupPanel) =>
    api.hasMaximizedGroup() ? 0 : (ended.find((e) => e.group === group.id)?.background ?? 0)
  /** Lo que se le da de más al grupo `group` por los huecos de su columna; maximizado, está solo: nada. */
  const extraOf = (group: { id: string }) =>
    api.hasMaximizedGroup() ? 0 : (extras.get(group.id) ?? 0)
  /** El alto que se le dio al grupo `group`, sin eso: lo que mide puede irse hasta 0,67 px de él. */
  const heightOf = (group: { id: string; api: { height: number } }) =>
    Math.round(
      group.api.height + (api.hasMaximizedGroup() ? 0 : (lost.get(group.id) ?? 0)) - extraOf(group),
    )
  /** El mínimo que se le da a dockview del grupo `group`: el de sus paneles, con el fondo de página que
   *  lleve debajo, que no es suyo, y lo que cede a los huecos. */
  const floorOf = (group: DockviewGroupPanel) =>
    groupMinimum(
      group.panels.map((p) => ({ id: p.id, component: p.api.component })),
      withContent,
    ) +
    backgroundOf(group) +
    extraOf(group)
  /** Si el mínimo de algún grupo ya no es el que se le puso, sin ponerlo: dockview apretaría en el
   *  acto lo de debajo para hacerle sitio, y el pliegue, que lo lee después, lo conservaría
   *  apretado (Hd-8). El pliegue lo pone (constrain) tras leer la disposición. */
  const minimumsMoved = () => api.groups.some((group) => given.get(group) !== floorOf(group))
  /** Pone a cada grupo su mínimo (floorOf); devuelve si alguno cambió. */
  const constrain = () => {
    let changes = false
    for (const group of api.groups) {
      const height = floorOf(group)
      if (given.get(group) === height) continue
      changes = true
      given.set(group, height)
      group.api.setConstraints({ minimumHeight: height })
    }
    return changes
  }
  /** Marca los grupos de Run · Trials solos en su columna (`alone`, sus ids) como plegables, con su
   *  tira y su botón, y desplegados si lo están; sin `alone` (maximizado), ninguno. */
  const mark = (alone: readonly string[]) => {
    for (const group of api.groups) {
      const on = alone.includes(group.id) && group.panels.some((p) => FOLDING.has(p.api.component))
      group.element.classList.toggle('foldable', on)
      group.element.classList.toggle('unfolded', on && unfolded)
      const content = contentIn(group)
      let strip = content?.querySelector<HTMLElement>(':scope > .fold-strip')
      if (!on) strip?.remove()
      else if (content) {
        strip ??= content.appendChild(foldStrip(() => setUnfolded(!unfolded, true)))
        showFoldButton(strip, unfolded)
      }
    }
  }
  const aloneNow = () => (api.hasMaximizedGroup() ? [] : aloneInColumn(api.toJSON()))
  const shapeNow = () =>
    `${api.groups.map((g) => `${g.id}:${g.panels.map((p) => p.id)}`).join(' ')} | ${aloneNow()}`
  /** Enseña cada grupo de `ended` hasta donde se ve (su alto menos el fondo de debajo) y los demás
   *  enteros; maximizado (`whole`), todos enteros. dockview no deja una columna más corta que la
   *  zona: el grupo sigue midiéndola, su contenido mide lo que se ve y, debajo, el grupo enseña el
   *  fondo de la página, sin nada que pulsar. Va tras cada cambio: con un separador arrastrado, lo
   *  que se ve de ese grupo cambia con él. */
  const showBackground = (whole = false) => {
    for (const group of api.groups) {
      const content = contentIn(group)
      if (!content) continue
      const background = whole ? 0 : backgroundOf(group)
      group.element.classList.toggle('ends-at-fold', background > 0)
      const seen = heightOf(group) - tabsOf(group.element) - background
      content.style.flex = background > 0 ? `0 0 ${Math.max(0, seen)}px` : ''
    }
  }
  const grid: Grid = {
    layout: () => api.toJSON(),
    group: (id) => api.groups.find((group) => group.id === id),
  }
  const own = (layoutNow: SerializedDockview) =>
    withoutBackground(wholeHeights(layoutNow, DOCK_GAP), ended)
  /** Apunta los tamaños de ahora; `byWindow`, si los puso un cambio de ventana. */
  const settled = (byWindow = false) => {
    if (api.hasMaximizedGroup()) return
    const now = own(api.toJSON())
    if (!chosen || !(byWindow || (sizesBefore && sameSizes(now, sizesBefore)))) chosen = now
    sizesBefore = now
  }
  const borders = holdWhileDragged(container, grid, DOCK_GAP, () => !api.hasMaximizedGroup())
  const fold = (keep = false) => {
    if (folding) return
    // Lo que va a repartir los tamaños a media vuelta, sin límites; el alto de Run desplegada, que
    // sigue a su ancho mientras se arrastra, no los toca.
    if (borders.stacked() || !keep || shapeNow() !== shape) borders.release()
    folding = true
    try {
      const maximized = api.hasMaximizedGroup()
      fillWindow(maximized)
      // Antes que los mínimos: desplegado, el de Run es su contenido, que se mide con su CSS.
      const now = maximized ? null : own(api.toJSON())
      const byWindow = !keep && shapeNow() === shape
      let json = now
      if (now && byWindow) json = chosen ?? now
      else if (now && sizesBefore) {
        // Con uno maximizado, dockview sale de él y avisa antes de añadir el que se suelta.
        const arrived = arrival && hasNewGroup(sizesBefore, now) ? arrival : null
        json = fillingGaps(sizesBefore, now, DOCK_GAP, arrived)
      }
      if (json) countGaps(json)
      mark(json ? aloneInColumn(json) : [])
      constrain()
      shape = shapeNow()
      kept = maximized ? (kept ?? written) : null
      if (maximized) {
        // Otra ventana o lo de encima, mientras está maximizado: al salir, al pliegue.
        if (!keep) tops = []
        const group = api.groups.find((g) => g.api.isMaximized())
        setPage(maximizedHeight(foldHeight(), given.get(group ?? {}) ?? 0))
        layout()
        showBackground(true)
        return
      }
      if (!json || api.groups.length === 0) return
      const before = columns
      columns = columnShapes(json)
      const same = ({ group }: GroupHeight) => before.get(group) === columns.get(group)
      const folded = foldLayout(
        json,
        foldHeight(),
        withContent,
        endsAlone(unfolded),
        keep ? tops.filter(same) : undefined,
        DOCK_GAP,
      )
      ended = folded.ended
      tops = folded.tops
      // Con el fondo nuevo: el de antes, en el mínimo de lo de debajo, no le dejaría bajar.
      constrain()
      setPage(folded.height)
      layout()
      setSizes(grid, folded.layout, true, zoneWidth(), DOCK_GAP)
      // Los anchos, si salen de otros que los de ahora: los de antes de irse un grupo, o los elegidos.
      if (json !== now) setSizes(grid, folded.layout, false, zoneWidth(), DOCK_GAP)
      showBackground()
      settled(byWindow)
    } finally {
      folding = false
    }
  }
  // Un mínimo que cambia (el contenido de Run desplegado, que llega con el run) también lo pone,
  // con `keep`: si no, el aviso de su ResizeObserver, que llega después, ya no vería el cambio.
  const fit = () => {
    const minimumsChanged = minimumsMoved()
    if (shapeNow() !== shape || minimumsChanged) fold(true)
    else if (!api.hasMaximizedGroup()) {
      showBackground()
      settled()
    }
  }
  const prepare = (saved: SerializedDockview) => {
    fillWindow(false)
    const folded = foldLayout(
      saved,
      foldHeight(),
      withContent,
      endsAlone(unfolded),
      undefined,
      DOCK_GAP,
    )
    countGaps(saved)
    ended = folded.ended
    tops = folded.tops
    columns = columnShapes(saved)
    // Los grupos de la que llega pueden llamarse como los de la que se va.
    sizesBefore = null
    chosen = null
    setPage(folded.height)
    // dockview reparte lo que pone en el alto que tenía: que ya sea el nuevo.
    layout()
    return withGaps(folded.layout, zoneWidth(), DOCK_GAP)
  }
  const beforeExit = () => {
    if (kept === null) return false
    fillWindow(false)
    setPage(kept)
    layout()
    return true
  }
  const unsqueezed = <T>(read: () => T): T => {
    const maximized = written
    if (!beforeExit()) return read()
    try {
      return read()
    } finally {
      fillWindow(true)
      setPage(maximized)
      layout()
    }
  }
  /** El pliegue al maximizar o salir: volver a como estaba no suelta un separador arrastrado
   *  (Hd-10). */
  const refold = () => fold(true)
  // Tras un `beforeExit` (`exited`, si había uno maximizado), el pliegue: la zona puede volver al
  // alto que tenía antes de él, y entonces dockview no se entera (su ResizeObserver no ve ningún
  // cambio), así que se le da el alto que queda. Si no, lo de `fit`.
  const settle = (exited: boolean) => {
    if (!exited) return fit()
    refold()
    layout()
  }
  /** Pliega o despliega Run · Trials; `byButton`, si lo pidió la persona (se avisa con `changed`). */
  const setUnfolded = (on: boolean, byButton = false) => {
    if (on === unfolded) return
    unfolded = on
    // Como un mínimo que cambia: la columna de al lado no se toca (Hd-10).
    fold(true)
    if (byButton) changed()
  }
  /** Un panel se va a soltar en el borde `side` de toda la zona. */
  const arriving = (side: Arrival) => {
    arrival = side
    // Después del reparto que lo sigue: si no llegó nadie, no es de lo próximo que se abra.
    requestAnimationFrame(() => (arrival = null))
  }
  /** Lo de fábrica (Reset, o una disposición guardada que no se pudo poner): plegado y sin fondo
   *  de página de la disposición de antes. */
  const forget = () => {
    unfolded = false
    ended = []
    tops = []
    columns = new Map()
    sizesBefore = null
    chosen = null
  }
  addEventListener('resize', () => fold())
  // Solo si cambia lo que mide a la vista: al maximizar se oculta, y a la vuelta mide lo de antes, que
  // no debe soltar un separador arrastrado (Hd-10).
  let aboveHeight = above.offsetHeight
  new ResizeObserver(() => {
    if (whole || above.offsetHeight === aboveHeight) return
    aboveHeight = above.offsetHeight
    fold()
  }).observe(above)
  const refit = () => {
    if (minimumsMoved()) fold(true)
  }
  return {
    fit,
    fold,
    refold,
    refit,
    prepare,
    beforeExit,
    unsqueezed,
    settle,
    own,
    unfolded: () => unfolded,
    setUnfolded,
    forget,
    arriving,
  }
}

setHelp('panel:fold', {
  title: 'Expand / Collapse',
  text: 'Despliega Run · Trials entera, sin scroll propio: la página crece con ella.',
  blocks: [
    {
      title: 'Cómo',
      rows: [
        ['plegada', 'acaba en el borde de la ventana'],
        ['Workspace', 'se guarda; cambiarla pone "•"'],
        ['Reset layout', 'la pliega'],
        ['maximizada', 'llena la pantalla, con su scroll'],
      ],
    },
  ],
})

/** La tira de abajo de un grupo de Run · Trials solo en su columna (Hd-22), con el botón que lo
 *  despliega o lo pliega (`toggle`): como la franja de LOG y AUTO de un Chart, a la izquierda. */
function foldStrip(toggle: () => void): HTMLElement {
  const strip = document.createElement('div')
  strip.className = 'fold-strip'
  const b = document.createElement('button')
  b.type = 'button'
  b.dataset.help = 'panel:fold'
  b.addEventListener('click', toggle)
  // Como ⤢: el ratón no le deja el foco, y un Intro pensado para otra cosa no lo vuelve a pulsar.
  b.addEventListener('pointerdown', (e) => e.preventDefault())
  strip.append(b)
  return strip
}

/** El texto del botón de `strip` (foldStrip), plegado o desplegado (`unfolded`). */
function showFoldButton(strip: HTMLElement, unfolded: boolean) {
  const b = strip.querySelector('button')
  if (!b) return
  b.textContent = unfolded ? 'Collapse' : 'Expand'
  b.setAttribute('aria-expanded', String(unfolded))
}

/** Desplaza la página lo justo para que `element` se vea entero; si no cabe, desde arriba. */
function intoView(element: HTMLElement) {
  const { top, bottom, height } = element.getBoundingClientRect()
  if (height > innerHeight || top < 0) scrollBy(0, top)
  else if (bottom > innerHeight) scrollBy(0, bottom - innerHeight)
}
