import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { projectFork } from '../src/sim/fork.ts'

const read = (name) =>
  JSON.parse(readFileSync(new URL('../src/data/' + name + '.json', import.meta.url), 'utf8'))
const fleet = read('fleet')
const trace = (id) => read('traces/' + id)
const gateway = trace(fleet.runs.find((r) => r.scenario === 'gateway').run_id)
const events = (run, kind) => run.events.filter((e) => e.kind === kind)
const get = (run, kind, key) => run.events.find((e) => e.kind === kind && e.step === key)
const report = (run) => get(run, 'step.completed', 'report').payload.output
const metering = ['input_tokens', 'output_tokens', 'cost_nano', 'baseline_nano', 'saved_tokens']

test('report and billing agree with the three exported report forks', () => {
  assert.equal(Object.keys(fleet.branches).length, 3)
  for (const [id, { request, run_id }] of Object.entries(fleet.branches)) {
    const projected = projectFork(trace(id), request)
    const recorded = trace(run_id)
    assert.equal(projected.fork_seq, recorded.fork_seq)
    assert.equal(report(projected), report(recorded))
    for (const field of metering) assert.equal(projected.state[field], recorded.state[field])
    assert.match(projected.run_id, /^preview-/)
    assert.equal(projected.events[0].payload.estimated, true)
    assert.equal(projected.head_hash, '')
    assert.ok(projected.events.every((e) => !e.state_hash && !e.event_hash && !e.prev_hash))
  }
})

test('each recorded input checkpoint inherits only completed work at zero charge', () => {
  for (const run of fleet.runs) {
    const parent = trace(run.run_id)
    for (const step of parent.spec.steps) {
      const start = get(parent, 'step.started', step.key)
      const fork = projectFork(parent, { step: step.key, prompt: '只读核对样本，等待审批' })
      const done = events(parent, 'step.completed').filter((e) => e.seq_id < start.seq_id)
      assert.equal(fork.fork_seq, start.seq_id)
      assert.equal(fork.parent_id, parent.run_id)
      assert.deepEqual(fork.spec.injections, [])
      assert.equal(events(fork, 'step.inherited').length, done.length)
      for (const e of done) {
        const inherited = get(fork, 'step.inherited', e.step)
        assert.equal(inherited.payload.source_seq, e.seq_id)
        assert.equal(inherited.payload.output, e.payload.output)
        assert.equal(inherited.duration_ms, 0)
        for (const field of metering) assert.equal(inherited[field], 0)
        assert.equal(get(fork, 'llm.completed', e.step), undefined)
      }
      assert.equal(events(fork, 'step.completed').length, parent.spec.steps.length - done.length)
      assert.equal(fork.head_seq, fork.events.at(-1).seq_id)
      assert.equal(fork.updated_ms, fork.events.at(-1).at_ms)
      assert.ok(fork.events.every((e, i) => !i || e.at_ms >= fork.events[i - 1].at_ms))
      for (const e of events(fork, 'step.completed')) {
        const refs = fork.state.steps[e.step]
        assert.equal(refs.completed, e.seq_id)
        assert.equal(fork.events[refs.llm - 1].payload.output, e.payload.output)
        assert.equal(e.at_ms - fork.events[refs.start - 1].at_ms, e.duration_ms)
        assert.equal(typeof e.payload.tool_result, 'string')
        assert.equal(typeof e.payload.cached, 'boolean')
      }
      assert.match(report(fork), /暂不变更/)
      assert.doesNotMatch(report(fork), /小流量回滚|分批回退|确认后只补跑/)
    }
  }
})

test('a sibling already in flight is rerun and may hit the exact parent cache', () => {
  const fork = projectFork(gateway, { step: 'change', tool_result: '最近两周未发布，连接池配置不变' })
  assert.ok(get(gateway, 'step.started', 'metrics').seq_id < fork.fork_seq)
  assert.ok(get(gateway, 'step.completed', 'metrics').seq_id > fork.fork_seq)
  const hit = get(fork, 'llm.completed', 'metrics')
  assert.equal(hit.payload.cached, true)
  assert.ok(hit.saved_tokens > 0 && hit.cost_nano === 0)
  assert.equal(get(fork, 'llm.completed', 'change').payload.cached, false)
  assert.doesNotMatch(JSON.stringify(fork.events), /v3\.8|小流量回滚/)
  assert.match(report(fork), /最近两周未发布，连接池配置不变/)
  assert.match(report(fork), /暂无回滚依据/)
  assert.match(report(gateway), /v3\.8/)
})

test('tool replacements reach the report without reading stale summaries', () => {
  for (const step of gateway.spec.steps.filter((s) => s.tool)) {
    const fork = projectFork(gateway, { step: step.key, tool_result: '演练样本已复查，暂缓回滚' })
    assert.equal(get(fork, 'tool.completed', step.key).payload.output, '演练样本已复查，暂缓回滚')
    assert.match(report(fork), /演练样本已复查，暂缓回滚/)
    assert.doesNotMatch(report(fork), /小流量回滚|可先切回/)
    if (step.evidence) assert.ok(!JSON.stringify(fork.events).includes(step.evidence))
  }
  const cleared = projectFork(gateway, { step: 'change', tool_result: '' })
  assert.equal(get(cleared, 'tool.completed', 'change').payload.output, '')
  assert.doesNotMatch(report(cleared), /v3\.8|小流量回滚/)
})

test('resubmitting prefilled tool results preserves the observations and exact cache inputs', () => {
  for (const { run_id } of fleet.runs) {
    const parent = trace(run_id)
    for (const step of parent.spec.steps.filter((s) => s.tool)) {
      const original = get(parent, 'step.completed', step.key).payload
      const fork = projectFork(parent, {
        step: step.key,
        prompt: step.prompt,
        tool_result: original.tool_result,
      })
      assert.equal(get(fork, 'step.completed', step.key).payload.output, original.output)
      assert.equal(report(fork), report(parent))
      assert.equal(fork.state.cost_nano, 0)
    }
  }
})

test('a contradictory verification suspends the original action', () => {
  const fork = projectFork(gateway, { step: 'verify', tool_result: '变更系统显示最近两周未发布' })
  assert.match(report(fork), /变更系统显示最近两周未发布/)
  assert.match(report(fork), /变更记录相互矛盾，暂不变更/)
  assert.doesNotMatch(report(fork), /小流量回滚|可先切回/)
})

test('a single forced failure bypasses cached answers and only malformed JSON incurs a failed charge', () => {
  for (const fault of ['rate_limit', 'timeout', 'malformed_json', 'tool_crash']) {
    const fork = projectFork(gateway, { step: 'report', fault })
    const phase = fault === 'tool_crash' ? 'tool' : 'llm'
    const failure = get(fork, phase + '.failed', 'report')
    assert.equal(failure.payload.reason, fault)
    assert.equal(events(fork, 'retry.scheduled').length, 1)
    assert.equal(get(fork, phase + '.completed', 'report').payload.attempt, 2)
    const ok = get(fork, 'llm.completed', 'report')
    if (phase === 'llm') assert.ok(!ok.payload.cached && ok.cost_nano > 0)
    assert.equal(failure.cost_nano, fault === 'malformed_json' ? ok.cost_nano : 0)
    for (const field of metering) assert.equal(fork.state[field], failure[field] + ok[field])
  }
})

test('a worker lost at commit reuses the single paid model receipt and tool', () => {
  const fork = projectFork(gateway, { step: 'report', tier: 'fast', fault: 'worker_kill' })
  assert.equal(events(fork, 'llm.completed').length, 1)
  assert.equal(events(fork, 'tool.completed').length, 1)
  assert.equal(events(fork, 'retry.scheduled').length, 0)
  assert.equal(fork.state.recoveries, 1)
  assert.deepEqual(get(fork, 'step.resumed', 'report').payload, { reuse_llm: true, reuse_tool: true })
  const receipt = get(fork, 'llm.completed', 'report')
  assert.equal(fork.state.cost_nano, 150 * receipt.input_tokens + 600 * receipt.output_tokens)
  assert.equal(
    events(fork, 'run.recovered')[0].payload.replay_tokens,
    receipt.input_tokens + receipt.output_tokens,
  )
  const rerouted = projectFork(fork, { step: 'report', tier: 'auto' })
  assert.equal(get(rerouted, 'step.completed', 'report').payload.tier, 'strong')
  assert.equal(rerouted.state.recoveries, 0)
  assert.equal(events(rerouted, 'step.inherited').length, 11)
})

test('prompts are inert data, parent is unchanged and repeated estimates are deterministic', () => {
  const copy = structuredClone(gateway)
  const edit = { step: 'plan', prompt: '  只读复查「发布 v9.9」  ', tier: 'strong' }
  const fork = projectFork(gateway, edit)
  assert.deepEqual(fork, projectFork(gateway, edit))
  assert.deepEqual(copy, gateway)
  assert.equal(fork.spec.steps[0].prompt, edit.prompt.trim())
  assert.match(report(fork), /复核要求「只读复查“发布 v9\.9”」/)
  assert.doesNotMatch(report(fork), /小流量回滚/)
  assert.equal(get(fork, 'step.completed', 'plan').payload.tier, 'strong')
  const script = 'throw new Error("not executed")'
  const inert = projectFork(gateway, { step: 'metrics', tool_result: script })
  assert.equal(get(inert, 'tool.completed', 'metrics').payload.output, script)
  assert.throws(() => projectFork(gateway, { step: 'plan', fault: 'tool_crash' }))
  assert.throws(() => projectFork(gateway, { step: 'watch', tool_result: '' }))
  assert.throws(() => projectFork(gateway, { step: 'unknown' }))
  assert.throws(() => projectFork(gateway, { step: 'report', prompt: '  ' }))
})
