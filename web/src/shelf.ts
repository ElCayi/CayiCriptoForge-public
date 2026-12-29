// Los estantes del panel (src/cayiforge/panel/shelves.py): carpetas de JSON con nombre en el
// disco, que valen en cualquier puerto y navegador. Aquí, los espacios de trabajo (workspaces.ts;
// los dibujos van por su API, drawing/api.ts). Las escrituras llevan la cabecera propia y JSON: sin
// ellas, el panel se niega (403, la regla contra CSRF de docs/panel.md).
//
// "Cambiado en otro sitio" (Pis1): cada elemento se lee con su huella (`ETag`), y guardar o borrar
// con ella (`ifMatch`) solo lo hace si nadie lo cambió desde entonces; si no, ShelfError 412 con
// `reason` 'changed-elsewhere', distinto del 412 'exists' de "ese nombre ya existe".

/** Un elemento de la lista: su nombre, cuándo se guardó (ISO, UTC) y sus bytes. */
export interface ShelfEntry {
  name: string
  updated_at: string
  bytes: number
}

/** Lo que responde el panel cuando no puede: su código, lo que dice (en inglés) y, en un 412, por
 *  qué (`X-Cayiforge-Reason`: 'exists' o 'changed-elsewhere'). */
export class ShelfError extends Error {
  readonly status: number
  readonly reason?: string

  // Sin propiedades en los parámetros: las pruebas en node (store.ts lo importa) quitan los tipos
  // sin transformar.
  constructor(status: number, detail: string, reason?: string) {
    super(detail)
    this.status = status
    this.reason = reason
  }
}

/** Si el panel se negó porque otro lo cambió o lo borró desde que se leyó (Pis1). */
export const isChangedElsewhere = (e: unknown) =>
  e instanceof ShelfError && e.status === 412 && e.reason === 'changed-elsewhere'

/** Un elemento leído con su huella (`ETag`). */
export interface Tagged {
  item: unknown
  tag: string
}

/** Cómo se guarda: solo si no existe (`createOnly`) o solo si sigue con la huella `ifMatch`. */
export interface PutOptions {
  createOnly?: boolean
  ifMatch?: string
}

/** La regla de los nombres, como la dice el panel (`NAME_RULE` de shelves.py). */
export const NAME_RULE =
  "1 to 64 characters: ASCII letters, digits, spaces, '_', '.' and '-', starting with a letter " +
  "or digit, without '..' and not ending in '.' or a space"
/** Si el panel aceptaría `name` (`check_name` de shelves.py): para avisar antes de pedir. */
export const isName = (name: string) =>
  /^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$/.test(name) && !name.includes('..') && !/[. ]$/.test(name)

/** Las cabeceras de toda escritura: JSON y la cabecera propia (la regla contra CSRF; también las
 *  de los dibujos, drawing/api.ts). */
export const WRITE_HEADERS = { 'Content-Type': 'application/json', 'X-Cayiforge': '1' }

/** El cliente de un estante (`kind`: 'workspaces'). */
export interface Shelf {
  list(): Promise<ShelfEntry[]>
  get(name: string): Promise<unknown>
  /** Lo lee con su huella, para guardarlo o borrarlo después sin pisar lo de otro. */
  getTagged(name: string): Promise<Tagged>
  /** Lo guarda y da su fila y su huella nueva. Con `createOnly`, solo si no existe (si existe,
   *  ShelfError 412 'exists'); con `ifMatch`, solo si sigue así (si no, 412
   *  'changed-elsewhere'). Ninguno de los dos se pisa. */
  put(name: string, item: unknown, options?: PutOptions): Promise<ShelfEntry & { tag: string }>
  /** Lo borra; con `ifMatch`, solo si sigue así. */
  remove(name: string, ifMatch?: string): Promise<void>
}

/** Crea el cliente del estante `kind`. */
export function shelf(kind: string): Shelf {
  const url = (name?: string) =>
    `/api/shelves/${kind}${name === undefined ? '' : `/${encodeURIComponent(name)}`}`
  return {
    list: () => call(url()),
    get: (name) => call(url(name)),
    getTagged: async (name) => {
      const res = await respond(url(name))
      return { item: await res.json(), tag: res.headers.get('ETag') ?? '' }
    },
    put: async (name, item, { createOnly = false, ifMatch }: PutOptions = {}) => {
      const headers: Record<string, string> = { ...WRITE_HEADERS }
      if (createOnly) headers['If-None-Match'] = '*'
      if (ifMatch) headers['If-Match'] = ifMatch
      const res = await respond(url(name), { method: 'PUT', headers, body: JSON.stringify(item) })
      return { ...(await res.json()), tag: res.headers.get('ETag') ?? '' }
    },
    remove: (name, ifMatch) =>
      call(url(name), {
        method: 'DELETE',
        headers: ifMatch ? { ...WRITE_HEADERS, 'If-Match': ifMatch } : WRITE_HEADERS,
      }),
  }
}

/** Pide `path` al panel y da su respuesta, sea cual sea; si no responde, ShelfError 0. */
export async function request(path: string, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(path, init)
  } catch {
    throw new ShelfError(0, 'the panel is not responding')
  }
}

/** Lo que dice el panel al negarse (`res`, una respuesta mala), como ShelfError: su motivo, si lo
 *  da, y el de un 412 (`X-Cayiforge-Reason`). */
export async function refusal(res: Response): Promise<ShelfError> {
  const detail = await res.json().then(
    (b) => (typeof b?.detail === 'string' ? b.detail : res.statusText),
    () => res.statusText,
  )
  return new ShelfError(res.status, detail, res.headers.get('X-Cayiforge-Reason') ?? undefined)
}

/** Pide `path` al panel y da su respuesta si es buena; si no puede, ShelfError. */
export async function respond(path: string, init?: RequestInit): Promise<Response> {
  const res = await request(path, init)
  if (!res.ok) throw await refusal(res)
  return res
}

/** Pide `path` al panel y devuelve su JSON (nada, si responde 204); si no puede, ShelfError. */
async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await respond(path, init)
  return (res.status === 204 ? undefined : await res.json()) as T
}
