// Los campos de un parámetro: un número dentro de su rango, un sí o un no, un color de una paleta
// corta y una opción de unas pocas, guardados en el navegador (prefs.ts). Los usan los ajustes de cada indicador
// (studylegend.ts) y valen para cualquier sitio que los enseñe.

import { decimalsOf, type NumberRange, type Pref, toRange } from './prefs'

/** Un número guardado en `value`, dentro de su rango. Uno fuera de él no se aplica: el campo se
 *  marca y dice por qué, y lo guardado no cambia (al volver a abrirlo, enseña lo guardado).
 *  Vacío, vuelve al de fábrica. */
export interface NumberField extends NumberRange {
  /** Su nombre, para quien no ve el campo y en el aviso: 'EMA 1 length'. */
  label: string
  value: Pref<number>
  /** Tras cambiar (y guardar) el valor. */
  onChange?(value: number): void
}

/** Un sí o un no guardado en `value`: si una parte del indicador está (una de las medias del
 *  volumen). */
export interface ToggleField {
  /** Su nombre, junto a la casilla y para quien no la ve: 'Volume EMA 1'. */
  label: string
  value: Pref<boolean>
  /** Tras cambiar (y guardar) el valor. */
  onChange?(value: boolean): void
}

/** Un color elegido de una paleta corta, guardado en `value` por su nombre: una fila de muestras,
 *  con la elegida rodeada por un anillo. */
export interface ColorField {
  /** Su nombre, para quien no ve las muestras: 'EMA 1 color'. */
  label: string
  /** Lo que va delante de las muestras, si el indicador tiene más de un color: 'EMA 1'. */
  caption?: string
  value: Pref<string>
  /** Las que se pueden elegir, en su orden: su nombre (para quien no ve el color) y su color. */
  choices: { name: string; color: string }[]
  /** Tras cambiar (y guardar) el valor. */
  onChange?(name: string): void
}

/** Una opción elegida de unas pocas, guardada en `value` por su nombre: una fila de botones, con
 *  la elegida encendida. */
export interface ChoiceField {
  /** Su nombre, delante de los botones y para quien no los ve: 'Period'. */
  label: string
  value: Pref<string>
  /** Las que se pueden elegir, en su orden: su nombre (lo que se guarda) y lo que dice su botón. */
  choices: { name: string; text: string }[]
  /** Tras cambiar (y guardar) el valor. */
  onChange?(name: string): void
}

/** El campo de `field`: guarda lo que se escribe si está en su rango (al pulsar Intro o salir del
 *  campo), y si no, lo dice y no lo aplica; Esc lo descarta (y cierra los ajustes). Las teclas,
 *  para el campo: ni las flechas ni las Alt+tecla llegan a los atajos del panel (`data-own-keys`,
 *  keys.ts). La rueda no lo cambia. Con decimales, enseña el punto (2.0) y acepta también la coma
 *  (2,5). */
export function numberInput(field: NumberField, refreshers: (() => void)[]): HTMLInputElement {
  const input = document.createElement('input')
  const decimals = decimalsOf(field.step)
  // Con decimales, de texto: un type=number enseña el separador del idioma del navegador (2,0 en
  // es-ES) y no el de la página, y los números van en inglés.
  const text = decimals > 0
  input.type = text ? 'text' : 'number'
  if (text) input.inputMode = 'decimal'
  input.className = 'option-number'
  input.min = String(field.min)
  input.max = String(field.max)
  input.step = String(field.step)
  input.dataset.ownKeys = ''
  input.setAttribute('aria-label', field.label)
  const mark = (problem: string | null) => {
    input.setCustomValidity(problem ?? '')
    input.classList.toggle('invalid', problem !== null)
    if (problem) input.reportValidity()
  }
  const show = () => {
    input.value = field.value.get().toFixed(decimals)
    mark(null)
  }
  show()
  refreshers.push(show)
  // Puesto desde aquí, el valor vale como el de partida: al salir del campo no hay change.
  input.addEventListener('keydown', (e) => e.key === 'Escape' && show())
  input.addEventListener('wheel', (e) => e.preventDefault(), { passive: false })
  input.addEventListener('change', () => {
    // En un type=number, lo que no es un número da '' con badInput; vacío de verdad, vuelve al
    // de fábrica.
    const empty = input.value.trim() === '' && !input.validity.badInput
    const typed = text ? Number(input.value.replace(',', '.')) : input.valueAsNumber
    const n = toRange(typed, field)
    if (!empty && n === null) {
      mark(`${field.label}: ${rangeText(field)}`)
      return
    }
    if (n === null) field.value.reset()
    else field.value.set(n)
    show()
    field.onChange?.(field.value.get())
  })
  return input
}

/** La casilla de `field`, con su nombre detrás: marcarla o desmarcarla lo guarda. Las teclas, para
 *  ella, como en los números (`data-own-keys`): el espacio la cambia y no llega al panel. */
export function checkbox(field: ToggleField, refreshers: (() => void)[]): HTMLLabelElement {
  const label = document.createElement('label')
  label.className = 'option-toggle'
  const input = document.createElement('input')
  input.type = 'checkbox'
  input.dataset.ownKeys = ''
  input.setAttribute('aria-label', field.label)
  const show = () => {
    input.checked = field.value.get()
  }
  show()
  refreshers.push(show)
  input.addEventListener('change', () => {
    field.value.set(input.checked)
    field.onChange?.(input.checked)
  })
  const text = document.createElement('span')
  text.textContent = field.label
  label.append(input, text)
  return label
}

/** "2 to 300, whole number" o "0.5 to 5, 1 decimal": el rango de un campo, para su aviso. */
function rangeText({ min, max, step }: NumberRange): string {
  const decimals = decimalsOf(step)
  return `${min} to ${max}, ${decimals > 0 ? `${decimals} decimal` : 'whole number'}`
}

/** La fila de muestras de `field`: un clic en una la elige y la guarda. Un grupo de botones de
 *  radio para quien no ve el color: cada muestra dice su nombre, y la elegida, que lo está. */
export function colorSwatches(field: ColorField, refreshers: (() => void)[]): HTMLElement {
  const row = document.createElement('div')
  row.className = 'option-colors'
  row.setAttribute('role', 'radiogroup')
  row.setAttribute('aria-label', field.label)
  // Sin texto, ocupa lo mismo: todas las filas de muestras empiezan a la misma altura.
  const caption = document.createElement('span')
  caption.className = 'option-caption'
  caption.textContent = field.caption ?? ''
  row.append(caption)
  const swatches = field.choices.map(({ name, color }) => {
    const swatch = document.createElement('button')
    swatch.type = 'button'
    swatch.className = 'swatch'
    swatch.style.background = color
    swatch.dataset.color = name
    swatch.setAttribute('role', 'radio')
    swatch.setAttribute('aria-label', name)
    swatch.addEventListener('click', () => {
      field.value.set(name)
      show()
      field.onChange?.(name)
    })
    return swatch
  })
  const show = () => {
    const chosen = field.value.get()
    for (const swatch of swatches)
      swatch.setAttribute('aria-checked', String(swatch.dataset.color === chosen))
  }
  show()
  refreshers.push(show)
  row.append(...swatches)
  return row
}

/** La fila de botones de `field`, con su nombre delante: un clic en uno lo elige y lo guarda. Como
 *  `colorSwatches`, un grupo de botones de radio para quien no ve cuál está encendido. */
export function choiceButtons(field: ChoiceField, refreshers: (() => void)[]): HTMLElement {
  const row = document.createElement('div')
  row.className = 'option-choices'
  row.setAttribute('role', 'radiogroup')
  row.setAttribute('aria-label', field.label)
  const caption = document.createElement('span')
  caption.className = 'option-caption'
  caption.textContent = field.label
  const buttons = field.choices.map(({ name, text }) => {
    const button = document.createElement('button')
    button.type = 'button'
    button.className = 'choice'
    button.textContent = text
    button.dataset.choice = name
    button.setAttribute('role', 'radio')
    button.addEventListener('click', () => {
      field.value.set(name)
      show()
      field.onChange?.(name)
    })
    return button
  })
  const show = () => {
    const chosen = field.value.get()
    for (const button of buttons)
      button.setAttribute('aria-checked', String(button.dataset.choice === chosen))
  }
  show()
  refreshers.push(show)
  row.append(caption, ...buttons)
  return row
}
