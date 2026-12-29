// Las teclas de los dibujos por el controlador de verdad (src/drawing/controller.ts), con un servidor y
// unos gráficos de mentira: que ninguna tecla borre ni mueva uno que no se ve, que todo borrado se diga,
// que un grupo se mueva entero o nada, que ir y volver deje el mismo precio y que lo que cambió otra
// pestaña no se pise. Con teclas y píxeles de verdad, en web/smoke.mjs.
//
//   pnpm --dir web test   (check.sh la pasa)

import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import './src-imports.mjs'

// Lo poco de la página que usa el controlador.
const listeners = {}
const listen = (type, cb) => {
  listeners[type] ??= []
  listeners[type].push(cb)
}
Object.assign(globalThis, {
  document: {
    visibilityState: 'visible',
    addEventListener: listen,
    body: { append: (box) => (document.loose = box) },
    createElement: () => {
      const heard = {}
      const made = {
        className: '',
        style: {},
        classList: {
          names: new Set(),
          add: (name) => made.classList.names.add(name),
          contains: (name) => made.classList.names.has(name),
          toggle: (name, on) => made.classList.names[on ? 'add' : 'delete'](name),
        },
        setAttribute() {},
        append() {},
        focus() {
          document.activeElement = made
          heard.focus?.()
        },
        remove() {
          made.gone = true
        },
        addEventListener: (type, cb) => {
          heard[type] = cb
        },
        fire: (type, event = {}) =>
          heard[type]?.({ stopPropagation() {}, preventDefault() {}, ...event }),
      }
      return made
    },
  },
  window: {
    addEventListener: listen,
    removeEventListener: (type, cb) => {
      listeners[type] = (listeners[type] ?? []).filter((x) => x !== cb)
    },
  },
  innerWidth: 1600,
  innerHeight: 1000,
  getSelection: () => null,
})
const { DrawingsController } = await import('../src/drawing/controller.ts')
const { inView } = await import('../src/drawing/model.ts')
const { clipText } = await import('../src/drawing/edits.ts')
const { ShelfError } = await import('../src/shelf.ts')

const HOUR = 3_600_000
const T = 1_700_002_800_000
const INSTRUMENT = 'BTCUSDT-PERP.BINANCE'
const STYLE = { color: '#5b9dff', width: 2, lineStyle: 'solid' }
const line = (id, price = 100, more = {}) => ({
  id,
  tool: 'trend-line',
  points: [
    { t: T, price },
    { t: T + 4 * HOUR, price: price + 10 },
  ],
  style: STYLE,
  ...more,
})
const level = (id, price = 100, more = {}) => ({
  id,
  tool: 'horizontal-line',
  points: [{ t: T, price }],
  style: STYLE,
  ...more,
})

/** Un gráfico de 500 px de alto que ve las horas `hours` desde T y los precios `prices`, en log o no;
 *  `bars`, las aperturas de sus velas. */
function chart({ hours = [-10, 30], prices = [50, 200], log = false, bars = null } = {}) {
  const drawn = new Map()
  let selected = []
  const on = {}
  const view = { hours, prices, log, open: true }
  const to = (p) => (view.log ? Math.log(p) : p)
  const back = (p) => (view.log ? Math.exp(p) : p)
  const y = (p) => (500 * (to(view.prices[1]) - to(p))) / (to(view.prices[1]) - to(view.prices[0]))
  const priceAt = (at) =>
    back(to(view.prices[1]) - (at / 500) * (to(view.prices[1]) - to(view.prices[0])))
  const surface = {
    view,
    drawn,
    fire: (name, ...args) => on[name]?.(...args),
    setDrawings: (all) => {
      drawn.clear()
      for (const d of all) drawn.set(d.id, d)
      return []
    },
    upsert: (d) => drawn.set(d.id, d),
    remove: (id) => {
      drawn.delete(id)
      if (selected.includes(id)) surface.select(selected.filter((x) => x !== id))
    },
    select: (ids) => {
      selected = [...ids]
      on.onSelection?.(selected)
    },
    selection: () => selected,
    element: () => ({
      append: (box) => {
        surface.editor = box
      },
      checkVisibility: () => view.open,
      getBoundingClientRect: () => ({
        ...{ left: 0, right: 1000, top: 0, bottom: 500 },
        ...(view.open ? { width: 1000, height: 500 } : { width: 0, height: 0 }),
      }),
    }),
    priceIn: (px, price) => Math.abs(priceAt(y(price) - px) - price),
    pointIn: (fx, fy) => ({
      t: T + HOUR * (view.hours[0] + fx * (view.hours[1] - view.hours[0])),
      price: priceAt(500 * fy),
    }),
    pointAt: () => view.under ?? null,
    barsIn: () => 2,
    barOf: (t) => (bars ? bars.findLastIndex((b) => b <= t) : Math.floor(t / HOUR)),
    sees: (d) =>
      inView(
        d,
        view.hours.map((h) => (T + h * HOUR) / 1000),
        view.prices,
      ),
    placedPoints: () => 0,
  }
  for (const name of ['onSelection', 'onEdit', 'onDrag', 'onPoint', 'onTextEdit', 'onPress'])
    surface[name] = (cb) => {
      on[name] = cb
    }
  for (const name of ['setTool', 'setMagnet', 'setLockAll', 'setDrawingsVisible', 'setNotice'])
    surface[name] = () => {}
  surface.onView = (cb) => {
    on.onView = cb
  }
  return surface
}

/** El panel con `drawings` guardados y un gráfico por cada uno de `charts`. */
async function panel(drawings, ...charts) {
  const said = []
  const server = new Map(drawings.map((d) => [d.id, d]))
  const pointer = { at: null }
  /** Lo que tarda la respuesta de cada petición, ya hecha: el estado puede llegar viejo. */
  const wait = { section: async () => {}, before: async () => {}, after: async () => {} }
  let asked = 0
  const controller = new DrawingsController(
    {
      section: async () => {
        asked++
        const drawings = [...server.values()].map((d) => ({
          ...d,
          fingerprint: JSON.stringify(d),
          supported: true,
        }))
        await wait.section()
        return { fingerprint: '', drawings, joins: {}, joins_fingerprint: '' }
      },
      change: async (_s, _i, body) => {
        await wait.before()
        const fps = {}
        const conflicts = body.changes
          .filter((c) => c.base !== (server.has(c.id) ? JSON.stringify(server.get(c.id)) : null))
          .map(({ id }) => {
            const d = server.get(id)
            return {
              id,
              current: d ? { ...d, fingerprint: JSON.stringify(d), supported: true } : null,
            }
          })
        if (conflicts.length) {
          await wait.after()
          return { ok: false, conflicts }
        }
        for (const { id, drawing } of body.changes) {
          if (drawing) server.set(id, drawing)
          else server.delete(id)
          fps[id] = drawing ? JSON.stringify(drawing) : null
        }
        await wait.after()
        return { ok: true, drawings: fps, joins_fingerprint: '' }
      },
    },
    {
      activate() {},
      active: () => 'c0',
      pointer: () => pointer.at,
      run: () => null,
      notify: (text) => said.push(text),
      joinsLoaded() {},
    },
  )
  controller.stepOf = () => 3600
  for (const [i, c] of charts.entries()) controller.addSurface(`c${i}`, c)
  await controller.setInstrument(INSTRUMENT)
  await controller.setSpace('scratch')
  return {
    controller,
    server,
    said,
    pointer,
    wait,
    asked: () => asked,
    now: (id) => controller.drawings().find((d) => d.id === id) ?? null,
    /** Aprieta y suelta una flecha. */
    arrow(bars, steps, big = false) {
      controller.nudge(bars, steps, big, false)
      release()
    },
  }
}
const pause = () => new Promise((r) => setTimeout(r, 5))
/** Otra pestaña deja los dibujos `theirs` (null, borrado) y esta se entera al volver a ella. */
async function elsewhere(p, theirs) {
  for (const [id, d] of Object.entries(theirs)) d ? p.server.set(id, d) : p.server.delete(id)
  for (const cb of listeners.focus) cb()
  await pause()
}
const press = () => {
  for (const cb of listeners.pointerdown) cb({})
}
const release = () => {
  for (const cb of listeners.keyup ?? []) cb({ key: 'ArrowRight' })
}

beforeEach(() => {
  document.activeElement = undefined
  document.loose = undefined
  for (const type of Object.keys(listeners)) listeners[type] = []
})

test('out of view: not deleted, not cut, not duplicated, and it says so', async () => {
  const c = chart()
  const p = await panel([line('a')], c)
  c.select(['a'])
  for (const move of [{ hours: [100, 140] }, { prices: [300, 900] }]) {
    const { hours, prices } = c.view
    Object.assign(c.view, move)
    p.said.length = 0
    p.controller.deleteSelected()
    assert.equal(p.controller.cutSelected(), null)
    p.controller.duplicateSelected()
    p.controller.nudge(1, 0, false, false)
    release()
    assert.deepEqual(p.controller.drawings(), [line('a')])
    assert.deepEqual(p.said, [
      'Selected drawing out of view: not deleted',
      'Selected drawing out of view: not cut',
      'Selected drawing out of view: not duplicated',
      'Selected drawing out of view: not moved',
    ])
    Object.assign(c.view, { hours, prices })
  }
})

test('with several, only the ones in view, and it says how many stay; every delete says how to undo', async () => {
  const c = chart()
  const all = [line('a'), line('b', 100), line('far', 1000), level('h', 150, { locked: true })]
  const p = await panel(all, c)
  const delete_ = (...ids) => {
    c.select(ids)
    p.said.length = 0
    p.controller.deleteSelected()
    const left = p.controller
      .drawings()
      .map((d) => d.id)
      .sort()
    if (left.length < all.length) p.controller.undo()
    return [left.join(), p.said[0]]
  }
  assert.deepEqual(delete_('a'), ['b,far,h', 'Deleted 1 drawing · Ctrl+Z brings it back'])
  assert.deepEqual(delete_('a', 'b'), ['far,h', 'Deleted 2 drawings · Ctrl+Z brings them back'])
  assert.deepEqual(delete_('a', 'far'), [
    'b,far,h',
    'Deleted 1 drawing · Ctrl+Z brings it back · 1 out of view: not deleted',
  ])
  assert.deepEqual(delete_('a', 'h', 'far'), [
    'b,far,h',
    'Deleted 1 drawing · Ctrl+Z brings it back · 1 locked, 1 out of view: not deleted',
  ])
  assert.deepEqual(delete_('h'), ['a,b,far,h', '1 locked drawing: not deleted'])
  assert.deepEqual(delete_('h', 'far'), ['a,b,far,h', '1 locked, 1 out of view: not deleted'])
})

test('undo and redo say what they remove, and what they do out of view', async () => {
  const c = chart()
  const p = await panel([line('a')], c)
  c.select(['a'])
  p.controller.duplicateSelected()
  p.said.length = 0
  p.controller.undo()
  p.controller.redo()
  c.select(['a'])
  p.controller.deleteSelected()
  p.controller.undo()
  p.controller.redo()
  p.controller.undo()
  assert.deepEqual(p.said, [
    'Undone: removed 1 drawing · Ctrl+Shift+Z brings it back',
    'Deleted 1 drawing · Ctrl+Z brings it back',
    'Deleted 1 drawing · Ctrl+Z brings it back',
  ])
  c.select(['a'])
  p.arrow(1, 0)
  c.view.hours = [100, 140]
  p.said.length = 0
  p.controller.undo()
  assert.deepEqual(p.said, ['Undone out of view: 1 drawing'])
})

test('the selection lives in the charts: closing one takes its own, and the bar only when it is seen', async () => {
  const [a, b] = [chart(), chart()]
  const p = await panel([line('a')], a, b)
  b.select(['a'])
  assert.equal(p.controller.single()?.id, 'a')
  b.view.open = false
  assert.equal(p.controller.single(), null)
  b.view.open = true
  let told = 0
  p.controller.onChange(() => told++)
  b.view.hours = [100, 140]
  b.fire('onView')
  b.fire('onView')
  assert.deepEqual([told, p.controller.single()], [1, null])
  b.view.hours = [-10, 30]
  b.fire('onView')
  assert.deepEqual([told, p.controller.single()?.id], [2, 'a'])
  p.controller.removeSurface('c1')
  assert.deepEqual([...p.controller.selection()], [])
  assert.equal(p.controller.escape(), false)
})

test('a press on the empty part of another chart lets go of the selection', async () => {
  const [a, b] = [chart(), chart()]
  const p = await panel([line('a')], a, b)
  a.select(['a'])
  b.fire('onPress')
  assert.deepEqual([...p.controller.selection()], [])
})

test('what another tab changed while an arrow is held is not overwritten, and it says so', async () => {
  for (const together of [false, true]) {
    const c = chart()
    const p = await panel([line('a'), line('b')], c)
    c.select(together ? ['a', 'b'] : ['a'])
    p.controller.nudge(1, 0, false, false)
    const theirs = line('a', 155)
    p.server.set('a', theirs)
    for (const cb of listeners.focus) cb()
    await new Promise((r) => setTimeout(r, 5))
    p.controller.nudge(1, 0, false, true)
    release()
    await p.controller.settled()
    assert.deepEqual(p.server.get('a').points, theirs.points)
    assert.deepEqual(c.drawn.get('a').points, theirs.points)
    assert.deepEqual(p.said, ['1 drawing changed in another tab or panel: not moved'])
    assert.equal(p.now('b').points[0].t, T + (together ? 2 * HOUR : 0))
  }
})

test('kept theirs, and the arrow pressed again meanwhile does not take it back (Pis1)', async () => {
  const c = chart()
  const p = await panel([line('a')], c)
  c.select(['a'])
  const theirs = line('a', 155)
  p.server.set('a', theirs)
  p.arrow(1, 0)
  p.controller.nudge(1, 0, false, false)
  await p.controller.settled()
  release()
  await p.controller.settled()
  assert.deepEqual(p.server.get('a').points, theirs.points)
})

/** Una espera que se abre a mano. */
function gate() {
  let open
  const closed = new Promise((r) => {
    open = r
  })
  return { wait: () => closed, open }
}
const back = () => {
  for (const cb of listeners.focus) cb()
}
/** Un arrastre de aquí, con `during` entre apretar y soltar. */
async function gesture(p, c, id, price, during = async () => {}) {
  press()
  c.fire('onDrag', true)
  await during()
  c.fire('onDrag', false)
  const was = p.now(id)
  c.fire('onEdit', [{ id, before: was, after: { ...was, points: line(id, price).points } }])
}

test('a refresh crossed by changes made here is not taken for another tab', async () => {
  const c = chart()
  const p = await panel([line('a'), line('b')], c)
  const slow = gate()
  p.wait.section = slow.wait
  back()
  // Uno se guarda entero antes de que llegue la respuesta, que es de antes; el otro sigue a medias.
  await gesture(p, c, 'a', 120)
  await p.controller.settled()
  await gesture(p, c, 'a', 130, async () => {
    p.wait.section = async () => {}
    slow.open()
    await pause()
  })
  await p.controller.settled()
  await pause()
  assert.equal(p.now('a').points[0].price, 130)
  assert.equal(p.server.get('a').points[0].price, 130)
  assert.deepEqual(p.said, [])
  // Uno nuevo y uno borrado aquí, igual.
  const again = gate()
  p.wait.section = again.wait
  back()
  c.fire('onEdit', [{ id: 'n', before: null, after: line('n') }])
  c.select(['b'])
  p.controller.deleteSelected()
  await p.controller.settled()
  p.wait.section = async () => {}
  again.open()
  await pause()
  assert.deepEqual(
    p.controller
      .drawings()
      .map((d) => d.id)
      .sort(),
    ['a', 'n'],
  )
  assert.deepEqual(p.said, ['Deleted 1 drawing · Ctrl+Z brings it back'])
})

test('what another tab did is still taken after a crossed refresh, without asking for ever', async () => {
  const c = chart()
  const p = await panel([line('a'), line('b')], c)
  const slow = gate()
  p.wait.section = slow.wait
  back()
  back()
  await gesture(p, c, 'a', 120)
  await p.controller.settled()
  // Lo cambia otra después de guardarse lo de aquí: la respuesta en camino no lo trae.
  p.server.set('a', line('a', 155))
  p.server.set('b', line('b', 166))
  p.wait.section = async () => {}
  slow.open()
  await pause()
  assert.equal(p.now('a').points[0].price, 155)
  assert.equal(p.now('b').points[0].price, 166)
  assert.ok(p.asked() <= 4, `${p.asked()} requests`)
})

test('two answers the wrong way round: the old one does not undo the new one', async () => {
  const c = chart()
  const p = await panel([line('a')], c)
  const first = gate()
  p.wait.section = first.wait
  back()
  p.server.set('a', line('a', 155))
  p.wait.section = async () => {}
  back()
  await pause()
  first.open()
  await pause()
  assert.equal(p.now('a').points[0].price, 155)
})

/** Un arrastre del ratón que deja `after`, con lo que otra pestaña hace mientras (`theirs`). */
async function drag(p, c, after, theirs) {
  press()
  c.fire('onDrag', true)
  await elsewhere(p, theirs)
  c.fire('onDrag', false)
  c.fire(
    'onEdit',
    // `before`: lo que el gráfico creía; mueve lo que tenía al empezar.
    after.map((d) => ({ id: d.id, before: line(d.id), after: d })),
  )
  await p.controller.settled()
}

test('dragging does not overwrite what another tab changed meanwhile, nor bring back what it deleted', async () => {
  const c = chart()
  // Entero, un solo punto o el stop de una caja: el gráfico da siempre el dibujo como queda.
  const p = await panel([line('a')], c)
  await drag(p, c, [line('a', 120)], { a: line('a', 155) })
  assert.deepEqual(p.server.get('a'), line('a', 155))
  assert.deepEqual(c.drawn.get('a').points, line('a', 155).points)
  assert.deepEqual(p.said, ['1 drawing changed in another tab or panel: not moved'])
  p.controller.undo()
  assert.equal(p.said.at(-1), 'Nothing to undo')

  p.said.length = 0
  await drag(p, c, [line('a', 120)], { a: null })
  assert.equal(p.server.has('a'), false)
  assert.equal(c.drawn.has('a'), false)
  assert.deepEqual(p.said, ['1 drawing deleted in another tab or panel: not moved'])
})

test('dragging several, only the changed one stays as the other tab left it', async () => {
  const c = chart()
  const p = await panel([line('a'), line('b')], c)
  await drag(p, c, [line('a', 120), line('b', 130)], { a: line('a', 155) })
  assert.equal(p.server.get('a').points[0].price, 155)
  assert.equal(p.server.get('b').points[0].price, 130)
})

test('another drawing changed, or the same one unchanged, does not discard the drag', async () => {
  const c = chart()
  const p = await panel([line('a'), line('b')], c)
  await drag(p, c, [line('a', 120)], { a: line('a'), b: line('b', 155) })
  assert.equal(p.server.get('a').points[0].price, 120)
  assert.deepEqual(p.said, [])
  // Ni lo que cambió antes de apretar.
  await elsewhere(p, { a: line('a', 140) })
  await drag(p, c, [line('a', 125)], {})
  assert.equal(p.server.get('a').points[0].price, 125)
  assert.deepEqual(p.said, [])
})

test('a field of the bar left open does not overwrite what another tab changed meanwhile', async () => {
  const c = chart()
  const p = await panel([line('a')], c)
  c.select(['a'])
  const tied = (run) => ({ ...line('a'), run })
  const since = p.controller.opened?.()
  await elsewhere(p, { a: tied('theirs') })
  p.controller.editDrawing('a', (d) => ({ ...d, run: 'mine' }), since?.mark)
  await p.controller.settled()
  assert.equal(p.server.get('a').run, 'theirs')
  assert.deepEqual(p.said, ['1 drawing changed in another tab or panel: not changed'])
  // Un botón es de un momento: sobre lo que hay ahora, sin tocar lo demás.
  p.controller.editDrawing('a', (d) => ({ ...d, locked: true }))
  await p.controller.settled()
  assert.deepEqual(p.server.get('a'), { ...tied('theirs'), locked: true })
})

const note = (text, price = 100) => ({ ...level('n', price), tool: 'text', text })
/** Abre el editor de la nota y escribe `text`, con lo que otra pestaña hace mientras. */
async function write(text, theirs) {
  const c = chart()
  const p = await panel([note('one')], c)
  c.fire('onTextEdit', 'n', 1, 1)
  await pause()
  const box = c.editor
  if (text !== null) box.value = text
  await elsewhere(p, theirs)
  const enter = async () => {
    box.fire('keydown', { key: 'Enter' })
    await p.controller.settled()
  }
  return { p, c, box, enter }
}

test('a text written while another tab changed the drawing is neither lost nor put over theirs unasked', async () => {
  const { p, box, enter } = await write('mine', { n: note('theirs', 120) })
  await enter()
  assert.deepEqual(
    [p.server.get('n').text, box.gone ?? false, box.value],
    ['theirs', false, 'mine'],
  )
  assert.deepEqual(p.said, [
    '1 drawing changed in another tab or panel: Enter saves your text, Esc does not',
  ])
  // Perder el foco no contesta; otro Intro, sí: su texto, donde lo dejó la otra.
  box.fire('blur')
  assert.equal(box.gone ?? false, false)
  await enter()
  assert.deepEqual(p.server.get('n'), note('mine', 120))
  assert.equal(box.gone, true)
  const other = await write('mine', { n: note('theirs') })
  await other.enter()
  other.box.fire('keydown', { key: 'Escape' })
  await other.p.controller.settled()
  assert.deepEqual([other.p.server.get('n').text, other.box.gone], ['theirs', true])
})

test('a text whose drawing another tab deleted is not lost: Enter brings it back, Esc does not', async () => {
  const { p, box, enter } = await write('mine', { n: null })
  await enter()
  assert.deepEqual([p.server.has('n'), box.gone ?? false], [false, false])
  assert.deepEqual(p.said, [
    '1 drawing deleted in another tab or panel: Enter brings it back, Esc does not',
  ])
  await enter()
  assert.deepEqual(p.server.get('n'), note('mine'))
})

/** El editor de la nota, con un texto ya mandado que aún no ha llegado; `arrive` lo deja llegar. */
async function sent(charts = [chart()]) {
  const p = await panel([note('one'), note2('two')], ...charts)
  charts[0].fire('onTextEdit', 'n', 1, 1)
  await pause()
  const box = charts[0].editor
  const trip = gate()
  p.wait.before = trip.wait
  box.value = 'mine'
  box.fire('keydown', { key: 'Enter' })
  assert.equal(box.gone, true)
  charts[0].editor = undefined
  const arrive = async () => {
    p.wait.before = async () => {}
    trip.open()
    await p.controller.settled()
    await pause()
  }
  return { p, charts, arrive }
}
const note2 = (text) => ({ ...note(text), id: 'm' })
const enter = async (p, box) => {
  box.fire('keydown', { key: 'Enter' })
  await p.controller.settled()
}

test('a text the server did not take (412) comes back open, with the same question', async () => {
  for (const [theirs, says, saved] of [
    [
      note('theirs', 120),
      'changed in another tab or panel: Enter saves your text',
      note('mine', 120),
    ],
    [null, 'deleted in another tab or panel: Enter brings it back', note('mine')],
  ]) {
    const { p, charts, arrive } = await sent()
    theirs ? p.server.set('n', theirs) : p.server.delete('n')
    await arrive()
    const box = charts[0].editor
    assert.equal(box?.value, 'mine')
    assert.equal(p.said.at(-1), `1 drawing ${says}, Esc does not`)
    assert.equal(p.server.get('n')?.text, theirs?.text)
    // Un Intro que sigue apretado no contesta.
    box.fire('keydown', { key: 'Enter', repeat: true })
    assert.equal(box.gone ?? false, false)
    await enter(p, box)
    assert.deepEqual(p.server.get('n'), saved)
  }
})

test('a text the panel refuses, or that finds no panel, is not lost either', async () => {
  const { p, charts } = await sent()
  p.wait.before = async () => {}
  const refused = await write('mine', {})
  refused.p.wait.before = async () => {
    throw new ShelfError(400, 'too long')
  }
  await refused.enter()
  await pause()
  assert.equal(refused.c.editor.value, 'mine')
  assert.equal(refused.p.said.at(-1), 'Text not saved (too long): Enter tries again, Esc does not')
  refused.p.wait.before = async () => {}
  await enter(refused.p, refused.c.editor)
  assert.equal(refused.p.server.get('n').text, 'mine')
  // Guardado, ya no se pregunta al irse.
  assert.equal(listeners.beforeunload.length, 1)
  // Sin respuesta aún: irse de la página pregunta.
  let stopped = false
  const leaving = { preventDefault: () => (stopped = true) }
  for (const cb of listeners.beforeunload) cb(leaving)
  assert.equal(stopped, true)
  assert.equal(p.now('n').text, 'mine')
  assert.equal(charts[0].editor, undefined)
})

test('closing the chart of an open editor saves what was written, and it opens again', async () => {
  const [a, b] = [chart(), chart()]
  const p = await panel([note('one')], a, b)
  a.fire('onTextEdit', 'n', 1, 1)
  await pause()
  a.editor.value = 'mine'
  p.controller.removeSurface('c0')
  await p.controller.settled()
  assert.equal(p.server.get('n').text, 'mine')
  b.fire('onTextEdit', 'n', 1, 1)
  await pause()
  assert.equal(b.editor?.value, 'mine')
})

test('with a conflict it moves to another chart; with none left, it stays over the page', async () => {
  const [a, b] = [chart(), chart()]
  const p = await panel([note('one')], a, b)
  a.fire('onTextEdit', 'n', 1, 1)
  await pause()
  const box = a.editor
  box.value = 'mine'
  await elsewhere(p, { n: note('theirs', 120) })
  p.controller.removeSurface('c0')
  assert.equal(b.editor, box)
  assert.equal(
    p.said.at(-1),
    '1 drawing changed in another tab or panel: Enter saves your text, Esc does not',
  )
  // Cerrado sin quitarse, como el principal.
  b.view.open = false
  b.fire('onView')
  assert.equal(document.loose, box)
  assert.equal(box.value, 'mine')
  await enter(p, box)
  assert.deepEqual(p.server.get('n'), note('mine', 120))
})

test('changing of space with an editor open: saved in its own, and a conflict still asks', async () => {
  const c = chart()
  const p = await panel([note('one')], c)
  c.fire('onTextEdit', 'n', 1, 1)
  await pause()
  c.editor.value = 'mine'
  await p.controller.setSpace('00000000-0000-0000-0000-000000000000')
  await pause()
  assert.equal(p.server.get('n').text, 'mine')

  const { p: q, arrive } = await sent()
  await q.controller.setSpace('00000000-0000-0000-0000-000000000000')
  q.server.set('n', note('theirs', 120))
  await arrive()
  const box = document.loose
  assert.equal(box?.value, 'mine')
  await enter(q, box)
  await pause()
  assert.equal(q.server.get('n').text, 'mine')
})

test('an editor closed with nothing written leaves theirs, and another drawing asks nothing', async () => {
  const quiet = await write(null, { n: note('theirs') })
  await quiet.enter()
  assert.deepEqual([quiet.p.server.get('n').text, quiet.box.gone], ['theirs', true])
  const plain = await write('mine', { x: line('x') })
  await plain.enter()
  assert.deepEqual([plain.p.server.get('n').text, plain.p.said], ['mine', []])
})

test('Delete drawings… takes the ones it asked about, not what arrives or changes meanwhile', async () => {
  const c = chart()
  const p = await panel([line('a'), line('b')], c)
  const asked = p.controller.deletable()
  await elsewhere(p, { b: line('b', 155), new: line('new') })
  p.controller.deleteAll(asked)
  await p.controller.settled()
  assert.deepEqual([...p.server.keys()].sort(), ['b', 'new'])
  assert.equal(
    p.said.at(-1),
    'Deleted 1 drawing · Ctrl+Z brings it back · 1 changed in another tab: not deleted',
  )
})

test('a group moves whole or not at all: not below zero, not out of the view', async () => {
  const c = chart({ prices: [-10, 200] })
  const p = await panel([line('low', 3), line('high', 100)], c)
  c.select(['low', 'high'])
  const before = [...p.controller.drawings()]
  p.arrow(0, -1, true)
  assert.deepEqual(p.controller.drawings(), before)
  assert.deepEqual(p.said, ['Not moved: it would go below zero'])
  p.said.length = 0
  c.select(['high'])
  for (let i = 0; i < 20; i++) p.arrow(0, 1, true)
  assert.ok(c.sees(p.now('high')), 'the arrow stops at the edge')
  assert.equal(p.said.at(-1), 'Not moved: it would leave the view')
})

test('pasted whole or not at all, and it says what was left out', async () => {
  const c = chart({ prices: [50, 90_000] })
  const p = await panel([], c)
  const big = line('a', 60_000)
  big.points[1].price = 100_000
  p.pointer.at = { chart: 'c0', x: 1, y: 1 }
  c.view.under = { t: T, price: 9000 }
  assert.equal(p.controller.paste(clipText(INSTRUMENT, [big, level('h', 80_000)])), true)
  assert.deepEqual(p.controller.drawings(), [])
  assert.deepEqual(p.said, ['Not pasted: it would go below zero here'])
  p.said.length = 0
  p.controller.paste(clipText(INSTRUMENT, [line('a'), line('b'), { ...line('c'), tool: 'gann' }]))
  assert.equal(p.controller.drawings().length, 2)
  assert.deepEqual(p.said, ['Pasted 2 of 3 drawings: the rest are not valid'])
})

test('there and back leaves the same price, on a log scale too, with one key or with undo between', async () => {
  const c = chart({ prices: [20_000, 120_000], log: true })
  // Con todos sus decimales, y en los sitios donde cambia el paso (r31: 27 622 acababa en 27 322).
  const prices = [27_622, 67_234.12345678901, 41_000.1, 100_000 / 3]
  for (let x = 20_500; x < 110_000; x *= 1.0063) prices.push(x)
  const p = await panel(
    prices.map((x, i) => line(`d${i}`, x)),
    c,
  )
  const wrong = []
  for (const [i, x] of prices.entries()) {
    c.select([`d${i}`])
    const same = () => p.now(`d${i}`).points[0].price === x
    for (const big of [false, true]) {
      p.arrow(0, 1, big)
      assert.ok(!same())
      p.arrow(0, -1, big)
      if (!same()) wrong.push(x)
    }
    p.arrow(0, 1)
    p.arrow(0, 1)
    p.controller.undo()
    p.arrow(0, -1)
    if (!same()) wrong.push(x)
  }
  assert.deepEqual(wrong, [])
})

test('an arrow that nothing selected can follow is the chart’s', async () => {
  const c = chart()
  const p = await panel([level('h'), line('a'), line('far', 1000)], c)
  c.select(['h'])
  assert.deepEqual(p.controller.movable(), { time: false, price: true })
  c.select(['h', 'a'])
  assert.deepEqual(p.controller.movable(), { time: true, price: true })
  c.select(['far'])
  assert.deepEqual(p.controller.movable(), { time: false, price: false })
  assert.equal(p.controller.picking(), true)
})

test('an arrow sideways with nothing free to follow it looks for no candle', async () => {
  // La horizontal, libre, no se mueve de lado; la tendencia, que sí, está bloqueada.
  const c = chart()
  const p = await panel([level('h'), line('a', 100, { locked: true })], c)
  c.select(['h', 'a'])
  const from = performance.now()
  for (let i = 0; i < 10; i++) p.arrow(-1, 0, true)
  // Buscándola, un segundo largo.
  const took = performance.now() - from
  assert.ok(took < 300, `${took} ms`)
  assert.deepEqual(p.controller.drawings(), [level('h'), line('a', 100, { locked: true })])
  assert.deepEqual(new Set(p.said), new Set(['1 locked drawing: not moved']))
})

test('an arrow jumps a hole in the data, and back to the same candle', async () => {
  // Velas de T−10 h a T+3 h y de T+20 h en adelante.
  const bars = []
  for (let h = -10; h < 40; h++) if (h <= 3 || h >= 20) bars.push(T + h * HOUR)
  const c = chart({ hours: [-10, 40], bars })
  const p = await panel([{ ...line('a'), points: [T, T].map((t) => ({ t, price: 100 })) }], c)
  c.select(['a'])
  const at = () => (p.now('a').points[0].t - T) / HOUR
  const seen = []
  for (const way of [1, 1, 1, 1, 1, -1, -1, -1, -1, -1]) {
    p.arrow(way, 0)
    seen.push(at())
  }
  assert.deepEqual(seen, [1, 2, 3, 20, 21, 20, 3, 2, 1, 0])
})

/** Números al azar que se repiten (mulberry32). */
function seeded(seed) {
  let t = seed
  return () => {
    t += 0x6d2b79f5
    let r = Math.imul(t ^ (t >>> 15), 1 | t)
    r ^= r + Math.imul(r ^ (r >>> 7), 61 | r)
    return ((r ^ (r >>> 14)) >>> 0) / 4294967296
  }
}

test('a long run of changes made here, with slow and disordered answers, loses none and says nothing', async () => {
  for (const seed of [1, 2, 3]) {
    const random = seeded(seed)
    const some = (n) => Math.floor(random() * n)
    const c = chart({ prices: [1, 100_000] })
    const p = await panel([line('a'), line('b'), note('one')], c)
    const late = () => new Promise((r) => setTimeout(r, some(12)))
    Object.assign(p.wait, { section: late, before: late, after: late })
    // Lo que tiene que quedar: cada cambio se apunta aquí al hacerlo.
    const want = new Map([line('a'), line('b'), note('one')].map((d) => [d.id, d]))
    let made = 0
    for (let step = 0; step < 80; step++) {
      const lines = [...want.keys()].filter((id) => id !== 'n')
      const id = lines[some(lines.length)]
      const what = some(7)
      if (what <= 1 && id) {
        const price = 100 + some(5000)
        await gesture(p, c, id, price, random() < 0.7 ? late : undefined)
        want.set(id, line(id, price))
      } else if (what === 2) {
        const made_ = line(`x${made++}`, 100 + some(5000))
        c.fire('onEdit', [{ id: made_.id, before: null, after: made_ }])
        want.set(made_.id, made_)
      } else if (what === 3 && lines.length > 2) {
        c.select([id])
        p.controller.deleteSelected()
        want.delete(id)
      } else if (what === 4 && id) {
        c.select([id])
        p.controller.nudge(1, 0, false, false)
        await late()
        p.controller.nudge(1, 0, false, true)
        release()
        const { points } = want.get(id)
        want.set(id, { ...want.get(id), points: points.map((q) => ({ ...q, t: q.t + 2 * HOUR })) })
      } else if (what === 5) {
        c.fire('onTextEdit', 'n', 1, 1)
        await pause()
        c.editor.value = `text ${step}`
        await late()
        c.editor.fire('keydown', { key: 'Enter' })
        want.set('n', note(`text ${step}`))
      }
      // Con algo por guardar no se pide nada: la mitad de las veces, se espera a que no quede.
      if (random() < 0.5)
        while (p.controller.summary().pending > 0) await new Promise((r) => setTimeout(r, 1))
      for (let i = some(3); i > 0; i--) back()
      if (random() < 0.3) await late()
    }
    await p.controller.settled()
    await new Promise((r) => setTimeout(r, 60))
    await p.controller.settled()
    const plain = (all) =>
      Object.fromEntries(
        [...all]
          .map(({ id, points, text }) => [id, { points, text }])
          .sort(([x], [y]) => (x < y ? -1 : 1)),
      )
    assert.deepEqual(plain(p.controller.drawings()), plain(want.values()), `seed ${seed}`)
    assert.deepEqual(plain(p.server.values()), plain(want.values()), `seed ${seed}, saved`)
    const said = p.said.filter((text) => !/^Deleted 1 drawing · Ctrl\+Z/.test(text))
    assert.deepEqual(said, [], `seed ${seed}`)
  }
})
