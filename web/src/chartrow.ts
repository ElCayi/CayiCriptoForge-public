// La fila de controles de la sección Chart:
// una sola, arriba, que manda sobre el
// gráfico activo. De izquierda a derecha: sus marcos, "ƒx Indicators", LOG y AUTO, ✛ y 🔗 (con dos o
// más gráficos), Equity (su franja) y Focus; a la derecha, cuál es ("Chart 3 of 4 · 15m"). Enseña
// el estado del activo (show), y lo que se pulsa va a él (main.ts).

import { scaleButton } from './controls'
import { setHelp } from './help'
import { k, keyText } from './keys'
import { tfPicker } from './pricepanel'
import type { Timeframe } from './timeframes'

/** Lo que hace cada botón de la fila, sobre el activo. */
export interface RowActions {
  pickTf(tf: Timeframe): void
  indicators(anchor: HTMLElement): void
  log(): void
  auto(): void
  cross(): void
  link(): void
  equity(): void
  focus(): void
}

/** Lo que enseña la fila: el estado del activo y de la sección. */
export interface RowState {
  /** El marco que enseña el activo (o el suyo, antes de su primera carga). */
  tf: Timeframe | null
  log: boolean
  auto: boolean
  cross: boolean
  link: boolean
  /** Si lleva la franja de la equity. */
  equity: boolean
  /** Si está agrandado (Focus). */
  focused: boolean
  /** Su puesto (1 a 4) y cuántos hay. */
  slot: number
  count: number
}

setHelp('chart:focus', {
  title: `Focus (${k('chart.focus')})`,
  text: 'Agranda el gráfico activo dentro de la sección; otra vez, vuelve a la rejilla.',
  blocks: [
    {
      title: 'Cómo',
      rows: [
        ['los demás', 'se ocultan sin cerrarse, con sus tamaños'],
        [`⤢, ${k('panel.maximize')}`, 'maximizan la sección entera'],
        ['recargar', 'vuelve a la rejilla: Focus no se guarda'],
      ],
    },
  ],
})
setHelp('chart:equity', {
  title: 'Equity',
  text: 'Pone o quita la franja de la equity en el gráfico activo, vela a vela en su marco.',
  blocks: [
    {
      title: 'Cómo',
      rows: [
        ['su alto', 'se arrastra y se guarda, como Volume y %B'],
        ['pestaña Equity', 'la misma curva, en grande'],
      ],
    },
  ],
})
setHelp('chart:indicators', {
  title: `Indicators (${k('chart.indicators')})`,
  text: 'Pone o quita indicadores; son los mismos en todos los gráficos.',
})
setHelp('chart:which', {
  title: 'Active chart',
  text: 'El gráfico al que van la fila y los Alt+: el del borde, el último pulsado.',
  blocks: [
    {
      title: 'Cómo se cambia',
      rows: [
        ['clic o arrastre', 'en otro gráfico'],
        ['Espacio', 'abre el menú en el gráfico bajo el ratón, que pasa a activo'],
        ['rueda, flechas, cruz', 'van al gráfico bajo el ratón sin cambiar el activo'],
      ],
    },
  ],
})

/** Crea la fila, con lo que hace cada botón (`act`). */
export function createChartRow(act: RowActions) {
  const element = document.createElement('div')
  element.className = 'chart-row'
  const picker = tfPicker(act.pickTf)
  const indicators = scaleButton('ƒx Indicators', 'indicators', () => act.indicators(indicators))
  indicators.setAttribute('aria-label', `Indicators (${keyText(k('chart.indicators'))})`)
  const log = scaleButton('LOG', 'log', act.log)
  const auto = scaleButton('AUTO', 'auto', act.auto)
  const cross = scaleButton('✛', 'cross', act.cross)
  const link = scaleButton('🔗', 'link', act.link)
  for (const b of [cross, link]) b.classList.add('sync')
  const equity = scaleButton('Equity', 'equity', act.equity)
  const focus = scaleButton('Focus', 'focus', act.focus)
  focus.setAttribute('aria-label', `Focus (${keyText(k('chart.focus'))})`)
  const which = document.createElement('span')
  which.className = 'chart-which'
  which.dataset.help = 'chart:which'
  const group = (...items: HTMLElement[]) => {
    const g = document.createElement('span')
    g.className = 'row-group'
    g.append(...items)
    return g
  }
  element.append(
    picker.element,
    group(indicators),
    group(log, auto),
    group(cross, link),
    group(equity, focus),
    which,
  )
  return {
    element,
    /** Enseña el estado del activo (`s`). */
    show: (s: RowState) => {
      picker.show(s.tf)
      log.classList.toggle('on', s.log)
      auto.classList.toggle('on', s.auto)
      cross.classList.toggle('on', s.cross)
      link.classList.toggle('on', s.link)
      equity.classList.toggle('on', s.equity)
      focus.classList.toggle('on', s.focused)
      focus.hidden = s.count < 2
      for (const b of [log, auto, cross, link, equity, focus])
        b.setAttribute('aria-pressed', String(b.classList.contains('on')))
      which.textContent = `Chart ${s.slot} of ${s.count}${s.tf ? ` · ${s.tf}` : ''}`
    },
    stop: picker.stop,
  }
}
