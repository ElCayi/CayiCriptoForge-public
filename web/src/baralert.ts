// La señal de los avisos de la barra con un panel maximizado, que la oculta (workspace.ts): junto a ⛶ y
// ⤢, también en la fila de Chart, un botón que solo está si hay alguno, con las piezas de la señal de la leyenda (legendshell.ts):
// ⚠ con el servidor caído o un aviso de los datos y, con lo demás, un punto naranja. El texto entero, en
// su ficha, al pasar el ratón o con el foco, y en su nombre accesible.

import { createLegendCard } from './legendcard'

/** Un aviso de la barra: su texto y si es de los graves. */
export interface BarAlert {
  text: string
  severe: boolean
}

/** De dónde viene: cada origen cambia solo los suyos. En el orden en que se leen en la barra. */
const SOURCES = ['server', 'data', 'status'] as const
const current = new Map<(typeof SOURCES)[number], readonly BarAlert[]>()
const listeners = new Set<() => void>()
const all = () => SOURCES.flatMap((source) => current.get(source) ?? [])

const card = createLegendCard('bar')

/** Los avisos que enseña ahora `source` en la barra. */
export function setBarAlerts(source: (typeof SOURCES)[number], alerts: readonly BarAlert[]): void {
  current.set(source, alerts)
  // Con el color de los avisos de la leyenda: el de lo grave y el de lo demás.
  card.set(all().map(({ text, severe }) => ({ text, className: severe ? 'mark-liquidation' : '' })))
  for (const show of listeners) show()
}

/** La de un grupo de paneles, oculta: `maximized` dice si es el maximizado, y `otherwise`, a dónde va el
 *  foco si estaba en ella y se va. */
export function barAlertButton(maximized: () => boolean, otherwise: HTMLElement) {
  const element = document.createElement('button')
  element.type = 'button'
  element.className = 'bar-alert'
  const show = () => {
    const alerts = all()
    const on = maximized() && alerts.length > 0
    if (!on) {
      card.hide(element)
      if (document.activeElement === element) otherwise.focus({ preventScroll: true })
    }
    element.hidden = !on
    element.dataset.alert = alerts.some((a) => a.severe) ? 'severe' : 'data'
    const count = `${alerts.length} ${alerts.length === 1 ? 'warning' : 'warnings'}`
    element.setAttribute('aria-label', `${count}: ${alerts.map((a) => a.text).join('; ')}`)
  }
  // Como ⤢: el ratón no le deja el foco.
  element.addEventListener('pointerdown', (e) => e.preventDefault())
  element.addEventListener('pointerenter', () => card.show(element))
  element.addEventListener('pointerleave', () => card.hide(element))
  element.addEventListener('focus', () => element.matches(':focus-visible') && card.show(element))
  element.addEventListener('blur', () => card.hide(element))
  element.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') card.hide()
  })
  listeners.add(show)
  show()
  return {
    element,
    /** Vuelve a mirar si se ve: se ha maximizado o restaurado. */
    show,
    dispose: () => {
      listeners.delete(show)
      card.hide(element)
    },
  }
}
