// Las medidas de style.css, para comprobar que son las de las constantes de src/.

import { readFileSync } from 'node:fs'

const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')

/** Lo que dice `name` en la regla de `selector` (una que empieza línea con él solo). */
function declared(selector, name) {
  const rule = css.split(`\n${selector} {`)[1]?.split('}')[0]
  const value = rule?.match(new RegExp(`\\n  ${name}: ([^;]+);`))?.[1]
  if (value === undefined) throw new Error(`style.css: no hay ${name} en ${selector}`)
  return value
}

/** Los px de `name` en la regla de `selector`, con sus `calc` y las variables de `:root` resueltos. */
export function px(selector, name) {
  let value = declared(selector, name)
  while (value.includes('var('))
    value = value.replace(/var\((--[\w-]+)\)/g, (_, variable) => `(${declared(':root', variable)})`)
  const sum = value.replaceAll('calc', '').replaceAll('px', '')
  if (!/^[\d\s()+*/.-]+$/.test(sum)) throw new Error(`style.css: ${selector} ${name}: ${value}`)
  return Function(`return ${sum}`)()
}
