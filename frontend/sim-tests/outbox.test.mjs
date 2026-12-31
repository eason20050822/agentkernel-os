import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { projectFork } from '../src/sim/fork.ts'
import { safeCheckpoint, isIssue, finalStatus } from '../src/traceUtils.ts'

function markedTrace() {
  const record = (name) =>
    JSON.parse(readFileSync(new URL('../src/data/' + name + '.json', import.meta.url)))
  const source = record('fleet').runs.find((run) => run.scenario === 'gateway')
  const trace = record('traces/' + source.run_id)
  const keys = trace.events.filter((e) => e.kind === 'step.completed').map((e) => e.step)
  const key = keys[0]
  Object.assign(
    trace.spec.steps.find((s) => s.key === key),
    { tool: 'payment', side_effect: 'queryable' },
  )
  return { trace, key, last: keys.at(-1) }
}

test('a marked external write cannot be reissued by browser fork or override', () => {
  const { trace, key, last } = markedTrace()
  assert.equal(safeCheckpoint(trace, key), false)
  assert.throws(() => projectFork(trace, { step: key, tool_result: 'not-a-receipt' }), /外部写操作/)
  assert.equal(safeCheckpoint(trace, last), true)
  const suffix = projectFork(trace, { step: last })
  assert.ok(suffix.events.some((e) => e.step === key && e.kind === 'step.inherited'))
  assert.ok(!suffix.events.some((e) => e.step === key && e.kind === 'tool.started'))
})

test('parallel incomplete effects still block cuts outside their own dependency chain', () => {
  const { trace, key, last } = markedTrace()
  const cut = trace.state.steps[last].start
  trace.state.steps[key].completed = cut + 1
  trace.events.find((e) => e.kind === 'step.completed' && e.step === key).seq_id = cut + 1
  assert.equal(safeCheckpoint(trace, last), false)
  assert.throws(() => projectFork(trace, { step: last }), /外部写操作/)
})

test('a held run is visible as an incident but never an eligible terminal parent', () => {
  const { trace, last } = markedTrace()
  trace.status = 'AMBIGUOUS_SIDE_EFFECT'
  assert.equal(finalStatus(trace), false)
  assert.equal(isIssue({ kind: 'AMBIGUOUS_SIDE_EFFECT' }), true)
  assert.equal(isIssue({ kind: 'run.suspended' }), true)
  assert.throws(() => projectFork(trace, { step: last }), /等待父任务/)
})
