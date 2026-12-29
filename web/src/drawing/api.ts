// Cómo hablan los dibujos con el panel (src/cayiforge/panel/drawings.py; docs/panel.md, "Leer el
// panel sin navegador"): leer los de un espacio, mandar cambios por dibujo con la huella con que se
// vieron, y borrar los de un espacio que se borra (Esp-c). Las escrituras llevan las cabeceras de la
// regla contra CSRF, como los estantes (shelf.ts).

import { refusal, request, respond, ShelfError, WRITE_HEADERS } from '../shelf'
import type { Drawing, DrawingsFile } from './model'
import { type ChangeReply, type DrawingsServer, MAX_CHANGES, type SectionView } from './store'

/** Todo un espacio, como lo da GET /api/drawings/{space}. */
export interface SpaceView {
  space: string
  fingerprint: string
  count: number
  instruments: Record<string, SectionView & { unsupported: number }>
}

const url = (space: string, instrument?: string) =>
  `/api/drawings/${encodeURIComponent(space)}${
    instrument === undefined ? '' : `/${encodeURIComponent(instrument)}`
  }`

/** Los dibujos de todo el espacio `space` (para contarlos, copiarlos o exportarlos). */
export async function spaceDrawings(space: string): Promise<SpaceView> {
  return (await respond(url(space))).json()
}

/** Borra los dibujos de `space` si siguen siendo los de la huella `fingerprint` (Esp-c). */
export async function deleteSpaceDrawings(space: string, fingerprint: string): Promise<void> {
  await respond(url(space), {
    method: 'DELETE',
    headers: { ...WRITE_HEADERS, 'If-Match': `"${fingerprint}"` },
  })
}

/** El servidor de verdad para el almacén (store.ts). */
export const drawingsServer: DrawingsServer = {
  async section(space, instrument) {
    return (await respond(url(space, instrument))).json()
  },
  async change(space, instrument, body) {
    const res = await request(url(space, instrument), {
      method: 'POST',
      headers: WRITE_HEADERS,
      body: JSON.stringify(body),
    })
    // Un 412 no es un fallo: dice cómo está cada dibujo que chocó (store.ts los toma).
    if (res.status === 412) {
      const b = await res.json()
      return { ok: false, conflicts: b.conflicts } as ChangeReply
    }
    if (!res.ok) throw await refusal(res)
    return { ok: true, ...(await res.json()) } as ChangeReply
  },
}

/** Copia todos los dibujos de `from` (lo que da spaceDrawings) al espacio `to`, cada uno con un id
 *  nuevo (Esp-b, Save as…; Esp-d, Import), y con sus uniones. `newId` da los ids. */
export async function copyDrawings(
  from: Pick<DrawingsFile, 'instruments'>,
  to: string,
  cause: 'copy' | 'import',
  newId: () => string,
): Promise<number> {
  let count = 0
  for (const [instrument, sec] of Object.entries(from.instruments)) {
    // Sin lo que pone el servidor (autor, fechas) ni lo que añade la API (huella, `supported`).
    const changes = sec.drawings.map((d) => {
      const {
        author: _a,
        created_at: _c,
        updated_at: _u,
        fingerprint: _f,
        supported: _s,
        ...clean
      } = d as Drawing & { fingerprint?: string; supported?: boolean }
      const id = newId()
      return { id, base: null, drawing: { ...clean, id } }
    })
    const joins = sec.joins && Object.keys(sec.joins).length ? sec.joins : undefined
    if (!changes.length && !joins) continue
    const target = await drawingsServer.section(to, instrument)
    // De MAX_CHANGES en MAX_CHANGES (el tope de una petición); las uniones, con el primero.
    for (let at = 0; at === 0 || at < changes.length; at += MAX_CHANGES) {
      const reply = await drawingsServer.change(to, instrument, {
        cause,
        changes: changes.slice(at, at + MAX_CHANGES),
        ...(joins && at === 0 ? { joins: { base: target.joins_fingerprint, value: joins } } : {}),
      })
      if (!reply.ok)
        throw new ShelfError(412, 'the new workspace already has drawings', 'changed-elsewhere')
    }
    count += changes.length
  }
  return count
}
