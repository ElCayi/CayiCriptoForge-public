// La caché de las últimas que se usaron (src/cache.ts), la de las respuestas del TPO y del perfil
// de volumen en main.ts.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { cachedIn } from '../src/cache.ts'

test('the cache keeps the last ones used, and makes each one only once', () => {
  const cache = new Map()
  let made = 0
  const get = (key) => cachedIn(cache, key, 2, () => `${key}${++made}`)
  assert.equal(get('a'), 'a1')
  assert.equal(get('b'), 'b2')
  assert.equal(get('a'), 'a1')
  // Con 'c' se va 'b', la que lleva más sin usarse, no 'a', que se usó después.
  assert.equal(get('c'), 'c3')
  assert.deepEqual([...cache.keys()], ['a', 'c'])
  assert.equal(get('b'), 'b4')
  assert.equal(made, 4)
})
