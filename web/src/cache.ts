// Una caché pequeña sobre un Map, de las últimas que se usaron (LRU): el Map guarda en el orden en
// que se insertó, así que lo que se usa se vuelve a insertar al final y se suelta lo del principio.

/** Lo de `key` en `cache`, apuntado como lo último que se usó, o, si no está, lo que dé `make`,
 *  guardado, soltando lo que lleve más sin usarse hasta que no pase de `max`. */
export function cachedIn<K, V>(cache: Map<K, V>, key: K, max: number, make: () => V): V {
  let value = cache.get(key)
  if (value === undefined) value = make()
  else cache.delete(key)
  cache.set(key, value)
  for (const old of cache.keys()) {
    if (cache.size <= max) break
    cache.delete(old)
  }
  return value
}
