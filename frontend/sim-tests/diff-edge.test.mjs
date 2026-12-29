import assert from 'node:assert/strict'
import test from 'node:test'
import { diffText } from '../src/diff.ts'

const graphemes = new Intl.Segmenter('zh-CN', { granularity: 'grapheme' })

function highlights(before, after) {
  const diff = diffText(before, after)
  const shared = []
  const changes = []
  for (const [side, source] of Object.entries({ before, after })) {
    const parts = diff[side]
    const boundaries = new Set(Array.from(graphemes.segment(source), (s) => s.index))
    let offset = 0
    for (const [i, part] of parts.entries()) {
      assert.ok(part.text.length && boundaries.has(offset))
      assert.equal(typeof part.changed, 'boolean')
      assert.notEqual(part.changed, parts[i - 1]?.changed)
      offset += part.text.length
    }
    assert.equal(parts.map((p) => p.text).join(''), source)
    shared.push(
      parts
        .filter((p) => !p.changed)
        .map((p) => p.text)
        .join(''),
    )
    changes.push(parts.filter((p) => p.changed).map((p) => p.text))
  }
  assert.equal(shared[0], shared[1])
  return changes
}

test('small field edits stay separate even when digits repeat across fields', () => {
  const gaps = ['到', '，', '；', 'ms | ', ' → ', '% ', '\t', '秒，', '\r\n', '; y=', ' / ']
  for (let start = 0; start < gaps.length; start++) {
    const values = (n) => Array.from({ length: 24 }, (_, i) => String((n + i) % 10))
    const join = (xs) => xs.map((x, i) => (i ? gaps[(i + start) % gaps.length] : '') + x).join('')
    const a = values(start),
      b = values(start + 1)
    assert.deepEqual(highlights(join(a), join(b)), [a, b])
  }
})

test('versions, path components and decimals keep stable delimiters and units', () => {
  assert.deepEqual(
    highlights(
      '发布 v1.2.3 读 /api/v1/order.json，耗时1,024.5ms',
      '发布 v1.2.4 读 /api/v2/state.json，耗时1,128.5ms',
    ),
    [
      ['v1.2.3', 'v1', 'order', '1,024.5'],
      ['v1.2.4', 'v2', 'state', '1,128.5'],
    ],
  )
})

test('short Chinese connectors survive changes in word boundaries without fragmenting rewrites', () => {
  assert.deepEqual(highlights('先开再关', '先关再开'), [
    ['开', '关'],
    ['关', '开'],
  ])
  assert.deepEqual(highlights('先回滚再复核', '先扩容再观察'), [
    ['回滚', '复核'],
    ['扩容', '观察'],
  ])
  assert.deepEqual(highlights('old mode now', 'new state later'), [
    ['old mode now'],
    ['new state later'],
  ])
})

test('whitespace edits keep literal markup and repeated words intact in either direction', () => {
  const a = '<script>甲  乙\t丙\r\nfoo bar👩🏿‍🚀</script>'
  const b = '<script>甲 乙  丙\nfoobar👩🏿‍🚀</script>'
  const deleted = [' ', '\t', '\r\n', ' '],
    inserted = ['  ', '\n']
  assert.deepEqual(highlights(a, b), [deleted, inserted])
  assert.deepEqual(highlights(b, a), [inserted, deleted])
})

test('adjacent keycaps, joined emoji, flags and combining marks remain complete', () => {
  assert.deepEqual(highlights('👩🏿‍🚀/🇯🇵/e\u0301/1️⃣2️⃣3️⃣', '👩🏼‍🚀/🇨🇦/é/4️⃣2️⃣5️⃣'), [
    ['👩🏿‍🚀', '🇯🇵', 'e\u0301', '1️⃣', '3️⃣'],
    ['👩🏼‍🚀', '🇨🇦', 'é', '4️⃣', '5️⃣'],
  ])
})

test('repeated lines retain later edits and align a moved block as a unit', () => {
  const repeat = (word) => ('开关状态：' + word + '。\n').repeat(40)
  assert.deepEqual(highlights(repeat('alpha'), repeat('beta')), [
    Array(40).fill('alpha'),
    Array(40).fill('beta'),
  ])
  const gap = '\n重复行\n'
  assert.deepEqual(highlights(['A', 'B', 'C'].join(gap), ['B', 'C', 'D'].join(gap)), [
    ['A' + gap],
    [gap + 'D'],
  ])
})

test('long unbroken text isolates a single edit and large lists have a bounded number of marks', () => {
  const text = (ch) => 'a'.repeat(8192) + ch + 'z'.repeat(8192)
  assert.deepEqual(highlights(text('X'), text('Y')), [['X'], ['Y']])
  const changes = highlights('1,2;'.repeat(300), '3,4;'.repeat(300))
  for (const side of changes) assert.ok(side.length <= 256)
  assert.deepEqual(
    changes.map((side) => [side[0], side.at(-1)]),
    [
      ['1', '2'],
      ['3', '4'],
    ],
  )
})
