import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { projectFork } from '../src/sim/fork.ts'
import { previewRoute } from '../src/sim/route.ts'

const read = (name) =>
  JSON.parse(readFileSync(new URL('../src/data/' + name + '.json', import.meta.url), 'utf8'))
const runs = read('fleet').runs
const trace = (name) => read('traces/' + runs.find((r) => r.scenario === name).run_id)

// Reference vectors from Router().choose on workflows.scenario, using
// Execution.execute_node's effective depth. Independent of recording date.
const scores = {
  gateway: [
    0.177263, 0.296291, 0.301717, 0.311374, 0.296291, 0.703958, 0.712275, 0.712917, 0.923631, 0.906724,
    0.45, 0.930708,
  ],
  inference: [
    0.173631, 0.296291, 0.315717, 0.311374, 0.311374, 0.523631, 0.569792, 0.713958, 0.919792, 0.906724,
    0.45, 0.923631,
  ],
  warehouse: [
    0.168729, 0.290367, 0.296291, 0.315717, 0.301717, 0.527263, 0.710343, 0.711345, 0.927263, 0.911374,
    0.45, 0.923631,
  ],
}
const reasoning = {
  gateway: ['triage', 'impact', 'countercheck', 'verify', 'report'],
  inference: ['countercheck', 'verify', 'report'],
  warehouse: ['impact', 'countercheck', 'report'],
}

test('all 36 drill requests match Python scores, tiers and intent at start and receipt', () => {
  for (const [name, expected] of Object.entries(scores)) {
    const run = projectFork(trace(name), { step: 'plan' })
    assert.equal(run.spec.steps.length, expected.length)
    for (const [index, step] of run.spec.steps.entries()) {
      const intent =
        step.key === 'watch' ? 'extract' : reasoning[name].includes(step.key) ? 'reason' : 'general'
      const events = run.events.filter((e) => e.step === step.key && e.kind.startsWith('llm.'))
      assert.deepEqual(
        events.map((e) => e.kind),
        ['llm.started', 'llm.completed'],
      )
      for (const { payload } of events) {
        assert.equal(payload.score, expected[index], name + '/' + step.key)
        assert.equal(payload.tier, expected[index] >= 0.5 ? 'strong' : 'fast')
        assert.ok(
          payload.reason.endsWith(
            `intent=${intent}, score=${expected[index].toFixed(6)}, threshold=0.5`,
          ),
        )
      }
    }
  }
})

test('reasoning, quoted instructions, first-line evidence and English word boundaries', () => {
  for (const [text, depth, tools, intent, score] of [
    ['判断此次变更是否有风险', 0, 0, 'reason', 0.629258],
    ['请列出“为什么失败” 的原文', 8, 1, 'extract', 0.45],
    ["Please quote 'would you plan?' and `if`.", 4, 0, 'extract', 0.45],
    ['Please extract timestamps. Should we roll back?', 0, 1, 'reason', 0.666799],
    ['Copy the text\n评估风险，为什么需要回滚', 5, 0, 'extract', 0.45],
    ['给出 A，B，C？', 0, 0, 'reason', 0.624916],
    ['Given A and B?', 0, 0, 'reason', 0.628254],
    ['推理服务中若干批次', 0, 0, 'general', 0.133838],
    ['list中国', 3, 0, 'general', 0.708879],
    ['只要提取原文', 3, 2, 'extract', 1],
    ['风险', 8, 8, 'reason', 1],
  ]) {
    const route = previewRoute(text, depth, tools)
    assert.equal(route.score, score, text)
    assert.ok(route.reason.includes('intent=' + intent + ','), text)
    assert.equal(route.tier, score >= 0.5 ? 'strong' : 'fast')
  }
})

test('sample limits, code points, half-even rounding and inclusive threshold', () => {
  assert.equal(previewRoute('定'.repeat(510) + '判断').score, 0.62034)
  assert.equal(previewRoute('定'.repeat(511) + '判断').score, 0.101892)
  assert.equal(previewRoute('x'.repeat(4096) + 'should we?').score, 0.4)
  assert.equal(previewRoute('x'.repeat(40), 1, 2).score, 0.507812)
  assert.match(previewRoute('x'.repeat(640)).reason, /chars=640\(\+0\.12\)/)
  assert.equal(previewRoute('🌕'.repeat(511), 2).tier, 'fast')
  assert.deepEqual(previewRoute('🌕'.repeat(512), 2), {
    tier: 'strong',
    score: 0.5,
    reason:
      'depth=2(+0.40), tools=0(+0.00), chars=512(+0.10), entropy=0.00(+0.00), intent=general, score=0.500000, threshold=0.5',
  })
})

test('invalid route features or overrides cannot produce undefined latency or billing', () => {
  assert.throws(() => previewRoute('test', -1), RangeError)
  assert.throws(() => previewRoute('test', 1, 1.5), RangeError)
  assert.throws(() => previewRoute('test', 1, 0, 'unknown'), RangeError)
})

test('tier override keeps diagnostics through a forced failure and retry', () => {
  const fork = projectFork(trace('gateway'), { step: 'report', tier: 'fast', fault: 'timeout' })
  const attempts = fork.events.filter((e) => e.kind.startsWith('llm.'))
  assert.deepEqual(
    attempts.map((e) => e.kind),
    ['llm.started', 'llm.failed', 'llm.started', 'llm.completed'],
  )
  for (const { kind, payload } of attempts) {
    assert.equal(payload.tier, 'fast')
    assert.equal(payload.score, 0.930708)
    if (kind === 'llm.failed') assert.equal(payload.reason, 'timeout')
    else assert.match(payload.reason, /intent=reason, score=0\.930708, threshold=0\.5, override=fast$/)
  }
})
