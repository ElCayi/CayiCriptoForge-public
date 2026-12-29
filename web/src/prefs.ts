// Preferencias guardadas en el navegador (localStorage): cada dueño guarda lo suyo bajo su propia
// clave, `cayiforge:<nombre>:v<versión>`, sin pisar a los demás. Si cambia la forma de lo que se
// guarda, se sube la versión: lo de la anterior se ignora y se parte de los valores de fábrica.
// Salvo las que van en un espacio de trabajo (`panel` y las `studies:*`, workspaces.ts), que se
// guardan para siempre en el disco: esas solo cambian añadiendo campos (docs/panel.md).
//
// Tolerante: si localStorage no se puede usar (bloqueado, lleno) o lo guardado no se entiende, se
// usan los valores de fábrica en silencio, sin romper la página ni ensuciar la consola.

/** Una preferencia guardada en el navegador, con su valor de fábrica. */
export interface Pref<T> {
  get(): T
  /** Cambia el valor y lo guarda (si no se puede guardar, vale hasta recargar). */
  set(value: T): void
  /** Vuelve al valor de fábrica y borra lo guardado. */
  reset(): void
  /** Si tiene un valor guardado (con `set`, ahora o en otra visita), aunque sea el de fábrica. */
  isSaved(): boolean
}

/** Lo opcional al crear una preferencia con `pref`. */
export interface PrefOptions<T> {
  /** Sube con cada cambio de forma de lo guardado (por defecto, 1). */
  version?: number
  /** Lo guardado, ya leído como JSON, si es válido; si no, `undefined` (y se usa el de fábrica).
   *  Por defecto, lo acepta si es del mismo tipo que el de fábrica (`typeof`): basta para
   *  booleanos, números y textos, pero un objeto necesita el suyo, porque `typeof` no distingue
   *  `null`, una lista ni un objeto de otra forma. */
  accept?(stored: unknown): T | undefined
}

/** La clave en localStorage de la preferencia `name` en su `version`. */
export const prefKey = (name: string, version = 1) => `cayiforge:${name}:v${version}`

/** Las preferencias ya creadas, por clave. */
const created = new Map<string, Pref<unknown>>()
/** Cómo lee lo guardado cada una de `created`, por clave: lo que acepta y su valor de fábrica. */
const readers = new Map<string, { accept(stored: unknown): unknown; fallback: unknown }>()

/** Crea la preferencia `name`, con `fallback` como valor de fábrica. Se lee una sola vez.
 *
 *  Pedirla otra vez con el mismo nombre y versión devuelve la misma (y su `fallback` y `accept`,
 *  los de la primera), para que dos dueños no se desincronicen. */
export function pref<T>(name: string, fallback: T, options: PrefOptions<T> = {}): Pref<T> {
  const key = prefKey(name, options.version)
  const existing = created.get(key)
  if (existing) return existing as Pref<T>
  const accept =
    options.accept ?? ((v: unknown) => (typeof v === typeof fallback ? (v as T) : undefined))
  const stored = read(key, accept)
  let value = stored ?? fallback
  let saved = stored !== undefined
  const made: Pref<T> = {
    get: () => value,
    set(next) {
      value = next
      saved = true
      attempt(() => localStorage.setItem(key, JSON.stringify(next)))
    },
    reset() {
      value = fallback
      saved = false
      attempt(() => localStorage.removeItem(key))
    },
    isSaved: () => saved,
  }
  created.set(key, made)
  readers.set(key, { accept, fallback })
  return made
}

/** Lo que haría con `stored` (ya leído como JSON) la preferencia ya creada con clave `key` al
 *  leerlo: el valor que usaría, o undefined si no hay ninguna con esa clave o no lo entiende. */
export function understood(key: string, stored: unknown): unknown {
  return readers.get(key)?.accept(stored)
}

/** Lo que usarían las preferencias ya creadas cuya clave empieza por `prefix` si lo guardado fuera
 *  `stored` (por clave, ya leído como JSON): cada una, lo suyo si lo entiende y, si no o si no
 *  está, su valor de fábrica. Lo de `stored` que ninguna lee se queda tal cual. Así, guardar a
 *  mano el valor de fábrica es lo mismo que no guardar nada, como se ve. */
export function effectiveWithPrefix(
  prefix: string,
  stored: Record<string, unknown>,
): Record<string, unknown> {
  const out = { ...stored }
  for (const [key, { accept, fallback }] of readers) {
    if (key.startsWith(prefix))
      out[key] = (key in stored ? accept(stored[key]) : undefined) ?? fallback
  }
  return out
}

/** Las preferencias ya creadas que tienen un valor guardado y cuya clave empieza por `prefix`, por
 *  clave, con el valor que usa esta pestaña: el de la memoria, que es el que se ve, aunque otra
 *  pestaña ya haya cambiado localStorage. */
export function savedWithPrefix(prefix: string): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const [key, p] of created) if (key.startsWith(prefix) && p.isSaved()) out[key] = p.get()
  return out
}

/** Lo que devuelve `p` a como está ahora: su valor y si estaba guardada; al llamarlo, dice si
 *  ha tenido que cambiar algo. Deshacer con `set` sin más guardaría el valor de fábrica que no lo
 *  estaba, y dejaría de seguir a la fábrica. */
export function snapshot<T>(p: Pref<T>): () => boolean {
  const value = p.get()
  const saved = p.isSaved()
  return () => {
    if (!saved) {
      if (!p.isSaved()) return false
      p.reset()
    } else if (p.isSaved() && p.get() === value) return false
    else p.set(value)
    return true
  }
}

function read<T>(key: string, accept: (stored: unknown) => T | undefined): T | undefined {
  try {
    const raw = localStorage.getItem(key)
    return raw === null ? undefined : accept(JSON.parse(raw))
  } catch {
    return undefined
  }
}

function attempt(write: () => void) {
  try {
    write()
  } catch {
    // Sin localStorage (bloqueado o lleno), la preferencia dura hasta recargar.
  }
}

/** Un número de `min` a `max` (los dos incluidos), en pasos de `step` desde `min`: con 1, enteros;
 *  con 0.1, un decimal. */
export interface NumberRange {
  min: number
  max: number
  step: number
}

/** Si `n` es un número de `range`, exacto: uno que no lo es del todo (20.0000000001, guardado o
 *  tocado a mano) haría fallar a quien lo usa, como una EMA que pide un entero. */
export function inRange(n: unknown, range: NumberRange): n is number {
  return (
    typeof n === 'number' &&
    Number.isFinite(n) &&
    n >= range.min &&
    n <= range.max &&
    n === snap(n, range)
  )
}

/** El número de `range` que es `n` o casi (a menos de una milmillonésima de paso: 20.0000000001
 *  es 20), para guardar y aplicar ese y no `n`; null si no hay ninguno. */
export function toRange(n: number, range: NumberRange): number | null {
  const near = snap(n, range)
  return inRange(near, range) && Math.abs(n - near) < 1e-9 * range.step ? near : null
}

/** Los decimales de un paso: 0 con 1, 1 con 0.1. */
export const decimalsOf = (step: number) => Math.max(0, Math.round(-Math.log10(step)))

/** `n` llevado al paso más cercano desde `min`, con los decimales del paso: 2.3 da 2.3 y no
 *  2.2999999999999998, que es lo que da la cuenta (0.5 + 18 · 0.1). */
function snap(n: number, { min, step }: NumberRange): number {
  return Number((min + Math.round((n - min) / step) * step).toFixed(decimalsOf(step)))
}
