// Los papeles (el bot de papel) de una familia, como los dice Trials y como los copia su ⧉, sin DOM.
// Cada papel cuenta en la M de su familia desde que se lanza, también parado o muerto, y nunca se
// congela (Cayi, Pap-2 = b; docs/backtest.md, "Papel"): no es una prueba ni una en curso, así que
// va siempre aparte y con su cuenta al lado de la M.

import type { TrialFamily, TrialsData } from './api'

/** El aviso de Trials cuando /api/trials no manda los papeles. */
export const NO_PAPERS = 'Papers unknown: the panel server is older than this page, restart it'

/** `data` con los papeles de cada familia aunque no los traiga: un servidor anterior a ellos que
 *  sigue en marcha sirviendo esta página. Sin ellos, ninguno y con un aviso, en vez de dejar Trials
 *  sin pintar. */
export function withPapers(data: TrialsData): TrialsData {
  if (data.families.every((f) => Array.isArray(f.papers))) return data
  const families = data.families.map((f) => ({ ...f, papers: f.papers ?? [] }))
  return { ...data, families, notice: NO_PAPERS }
}

const plural = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`

/** "3 papers"; vacío sin ninguno. */
export const papersCount = (f: TrialFamily) =>
  f.papers.length ? plural(f.papers.length, 'paper') : ''

/** De qué se compone la M de una familia con papeles: "3 trials + 3 papers", como los comandos
 *  `trials` y `freeze`; vacío sin papeles (son todo pruebas). */
export const mParts = (f: TrialFamily) =>
  f.papers.length ? `${plural(f.trials.length, 'trial')} + ${papersCount(f)}` : ''

/** La M de una familia en la lista: "M 6+2 (3 papers)". El "+2", las pruebas en curso, que aún no van
 *  en la M, pegado a ella; los papeles, que sí van, detrás. `mark` viste el "+2" (en la vista, su
 *  color). */
export const listedM = (f: TrialFamily, mark = (more: string) => more) => {
  const more = f.m_at_freeze > f.m ? mark(`+${f.m_at_freeze - f.m}`) : ''
  return `M ${f.m}${more}${f.papers.length ? ` (${papersCount(f)})` : ''}`
}

/** Si no tiene ninguna prueba con resultado y sí papeles: su estrategia y su barra solo las dicen
 *  ellos. */
const onlyPapers = (f: TrialFamily) => f.trials.length === 0 && f.papers.length > 0

/** El estado entero de una familia. Sin pruebas con resultado y con papeles, los dice: "No trials
 *  with a result: 2 papers, never frozen". Lo que va detrás de ":" no sale en la lista, que enseña
 *  el estado corto. */
export const statusText = (f: TrialFamily) =>
  onlyPapers(f) ? `${f.status.text}: ${papersCount(f)}, never frozen` : f.status.text

const distinct = (values: string[]) => [...new Set(values)].sort()

/** Las estrategias de una familia: las de sus pruebas o, sin ninguna, las de sus papeles. */
export const strategiesOf = (f: TrialFamily) =>
  onlyPapers(f) ? distinct(f.papers.map((p) => p.strategy)) : f.strategies

/** Las barras de una familia: las de sus pruebas o, sin ninguna, las de sus papeles. */
export const barsOf = (f: TrialFamily) =>
  onlyPapers(f) ? distinct(f.papers.map((p) => p.bar)) : f.bars
