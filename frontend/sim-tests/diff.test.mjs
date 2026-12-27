import assert from 'node:assert/strict'
import test from 'node:test'
import { diffText } from '../src/diff.ts'

const changed = (parts) => parts.filter((p) => p.changed).map((p) => p.text)
const shared = (parts) =>
  parts
    .filter((p) => !p.changed)
    .map((p) => p.text)
    .join('')

function check(before, after) {
  const result = diffText(before, after)
  for (const [side, original] of Object.entries({ before, after })) {
    const parts = result[side]
    assert.equal(parts.map((p) => p.text).join(''), original)
    parts.forEach((part, i) => {
      assert.ok(part.text.length)
      assert.equal(typeof part.changed, 'boolean')
      assert.notEqual(part.changed, parts[i - 1]?.changed)
    })
  }
  assert.equal(shared(result.before), shared(result.after))
  return result
}

test('empty, identical and one-sided inputs stay literal, including markup', () => {
  const text = '<img src=x onerror="alert(1)"> & \r\n  <script>🚀</script>'
  assert.deepEqual(check('', ''), { before: [], after: [] })
  assert.deepEqual(check(text, text).before, [{ text, changed: false }])
  assert.deepEqual(changed(check('', text).after), [text])
  assert.deepEqual(changed(check(text, '').before), [text])
})

test('rewritten recommendations retain a shared observation without scattered punctuation matches', () => {
  const evidence = '｜支付网关 P95 从 182 ms 升至 846 ms。'
  const left = '旧版仍在运行，可先切回 5% 流量做对照'
  const right = '暂不变更，按版本比较连接等待，排除流量突增'
  const result = check(
    '回滚建议' + evidence + left + '。',
    '暂缓回滚，先核对新旧版本' + evidence + right + '。',
  )
  assert.deepEqual(changed(result.before), ['回滚建议', left])
  assert.deepEqual(changed(result.after), ['暂缓回滚，先核对新旧版本', right])
})

test('highlight whole decimals, counts and ASCII identifiers while keeping units', () => {
  const result = check('CPU 99.5% 延时 100ms 后端 worker_01', 'CPU 94.5% 延时 120ms 后端 worker_02')
  assert.deepEqual(changed(result.before), ['99.5', '100', 'worker_01'])
  assert.deepEqual(changed(result.after), ['94.5', '120', 'worker_02'])
})

test('line inserts and deletions preserve whitespace and grapheme clusters', () => {
  const base = '日志\r\n\t复测完成\n'
  const extra = '日志\r\n👩🏿‍🚀 值班\r\n\t复测完成\n'
  assert.deepEqual(changed(check(base, extra).after), ['👩🏿‍🚀 值班\r\n'])
  assert.deepEqual(changed(check(extra, base).before), ['👩🏿‍🚀 值班\r\n'])
  const result = check('状态👩🏿‍🚀\r\n节点🟡', '状态👩🏼‍🚀\r\n节点🟢')
  assert.deepEqual(changed(result.before), ['👩🏿‍🚀', '🟡'])
  assert.deepEqual(changed(result.after), ['👩🏼‍🚀', '🟢'])
})

test('large repeated prompts preserve distant matches and can be entirely replaced', () => {
  const context = '⚠️请核对队列长度并确认位点。'.repeat(350)
  const result = check('甲'.repeat(512) + context + '乙', '丙' + context + '丁')
  assert.equal(shared(result.before), context)
  const rewrite = check('甲'.repeat(8192), '乙'.repeat(8192))
  assert.deepEqual(changed(rewrite.after), ['乙'.repeat(8192)])
})
