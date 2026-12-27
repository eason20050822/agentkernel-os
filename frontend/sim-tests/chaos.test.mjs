import assert from 'node:assert/strict'
import test from 'node:test'
import benchmark from '../src/data/benchmark.json' with { type: 'json' }
import { simulateChaos } from '../src/sim/chaos.ts'

const faults = ['rate_limit', 'timeout', 'malformed_json', 'tool_crash', 'worker_kill']
const clean = Object.fromEntries(faults.map((key) => [key, 0]))
const full = Object.fromEntries(faults.map((key) => [key, 1]))
const trial = (rates, config = {}) =>
  simulateChaos({ ...benchmark, config: { ...benchmark.config, ...config } }, { ...clean, ...rates })

function checkStats(row) {
  const values = [row]
  while (values.length) {
    const value = values.pop()
    if (value && typeof value === 'object') values.push(...Object.values(value))
    else if (typeof value === 'number') assert.ok(Number.isFinite(value) && value >= 0)
    else assert.ok(value === null || typeof value === 'string')
  }
  assert.equal(row.tokens, row.input_tokens + row.output_tokens)
  assert.ok(row.completed <= row.tasks)
  assert.ok(row.cost_usd <= row.baseline_usd)
  assert.ok(row.latency_ms.p50 <= row.latency_ms.p95 && row.latency_ms.p95 <= row.wall_ms)
  assert.ok(row.recoveries <= row.tasks * benchmark.config.recoveries)
  assert.ok(row.cache_hits <= row.cache_lookups)
  assert.ok(row.page_hits <= row.page_requests)
  if (row.key === 'kernel') {
    assert.equal(row.cache_lookups, row.llm_calls + row.cache_hits)
    assert.equal(row.duplicate_llm + row.duplicate_tools, 0)
  } else {
    assert.equal(row.cost_usd, (2500 * row.input_tokens + 10000 * row.output_tokens) / 1e9)
    assert.equal(row.cost_usd, row.baseline_usd)
    assert.equal(row.cache_hit_rate, null)
    assert.equal(row.replay_saving, null)
    assert.equal(row.page_hit_rate, null)
  }
}

test('fixed seed is repeatable, independent of recorded results and previous runs', () => {
  const before = structuredClone(benchmark)
  const rates = benchmark.config.rates
  const first = simulateChaos(benchmark, rates)
  const second = simulateChaos(benchmark, rates, 0)
  assert.notDeepEqual(
    first.map((r) => r.faults),
    second.map((r) => r.faults),
  )
  assert.deepEqual(first, simulateChaos(benchmark, rates, benchmark.config.seed))
  const labelsOnly = benchmark.runners.map(({ key, label }) => ({ key, label }))
  assert.deepEqual(first, simulateChaos({ ...benchmark, runners: labelsOnly }, rates))
  assert.deepEqual(benchmark, before)
  const [naive, retry, kernel] = first
  first.forEach(checkStats)
  assert.ok(naive.completed < retry.completed)
  assert.ok(retry.duplicate_llm > 0 && retry.duplicate_tools > 0)
  assert.ok(kernel.replay_tokens > 0 && kernel.cost_usd < retry.cost_usd)
})

test('clean workload has 12 model steps, eight tools and six kernel recalls per job', () => {
  const rows = trial(clean)
  assert.deepEqual(
    rows.map((r) => r.key),
    ['naive', 'retry', 'kernel'],
  )
  for (const r of rows) {
    checkStats(r)
    assert.equal(r.completed, 100)
    assert.equal(r.survival, 1)
    assert.equal(r.llm_calls + r.cache_hits, 1200)
    assert.equal(r.tool_calls, 800)
    assert.equal(r.recoveries + r.duplicate_llm + r.duplicate_tools, 0)
    assert.deepEqual(r.faults, {})
    assert.equal(r.latency_ms.p95, r.latency_ms.success_p95)
  }
  const [naive, retry, kernel] = rows
  assert.deepEqual({ ...naive, key: retry.key, label: retry.label }, retry)
  assert.equal(kernel.page_requests, 600)
  assert.ok(kernel.cache_hits > 0 && kernel.cache_saved_tokens > 0)
  assert.ok(kernel.cost_usd < retry.cost_usd)
  assert.equal(trial(clean, { tasks: 6 })[2].cache_hits, 0, 'different sites and incidents are isolated')
})

test('one attempt without recovery gives paired outcomes even when a sibling is cancelled', () => {
  const [naive, retry] = trial(benchmark.config.rates, { attempts: 1, recoveries: 0 })
  assert.deepEqual({ ...naive, key: retry.key, label: retry.label }, retry)
})

test('all 100% and each individual 100% fault fail within budget with defined empty statistics', () => {
  for (const rates of [full, ...faults.map((key) => ({ [key]: 1 }))]) {
    for (const r of trial(rates)) {
      checkStats(r)
      assert.equal(r.completed, 0)
      assert.equal(r.throughput, 0)
      assert.equal(r.cost_per_success_usd, null)
      assert.equal(r.latency_ms.success_p50, null)
      assert.equal(r.latency_ms.success_p95, null)
      assert.ok(r.llm_calls <= 500 && r.tool_calls <= 1600)
      assert.ok(Object.values(r.faults).some((n) => n > 0))
    }
  }
  assert.deepEqual(
    trial(full),
    trial({ rate_limit: 1 }),
    'first model fault wins before tool and commit',
  )
})

test('transport failures are free, malformed completions are billed and never cached', () => {
  for (const fault of ['rate_limit', 'timeout', 'malformed_json']) {
    for (const r of trial({ [fault]: 1 })) {
      const expected = r.tasks * (r.key === 'naive' ? 1 : benchmark.config.attempts)
      assert.equal(r.llm_calls, expected)
      assert.deepEqual(r.faults, { [fault]: expected })
      assert.equal(r.cache_hits + r.duplicate_llm + r.tool_calls, 0)
      assert.equal(r.cost_usd > 0, fault === 'malformed_json')
      assert.equal(r.tokens > 0, fault === 'malformed_json')
    }
  }
})

test('a lost commit repeats paid work only on the restart arm', () => {
  const [naive, retry, kernel] = trial({ worker_kill: 1 }, { recoveries: 2 })
  assert.equal(naive.recoveries, 0)
  assert.equal(retry.recoveries, 200)
  assert.equal(retry.duplicate_llm, 200)
  assert.equal(retry.tokens, 3 * naive.tokens)
  assert.equal(kernel.recoveries, 200)
  assert.equal(kernel.cache_lookups, 100)
  assert.equal(kernel.replay_tokens, 2 * kernel.tokens)
  assert.equal(kernel.duplicate_llm, 0)
  assert.equal(kernel.faults.worker_kill, 300)
})

test('nearest-rank latency includes FIFO waiting, retry backoff and failed tasks', () => {
  const [naive, retry] = trial(
    { timeout: 1 },
    {
      tasks: 5,
      concurrency: 2,
      min_ms: 10,
      max_ms: 10,
      attempts: 3,
      backoff_ms: 4,
    },
  )
  assert.equal(naive.latency_ms.p50, 20)
  assert.equal(naive.latency_ms.p95, 30)
  const slot = 3 * 10 + 4 + 8
  assert.equal(retry.latency_ms.p50, 2 * slot)
  assert.equal(retry.latency_ms.p95, 3 * slot)
  assert.equal(retry.wall_ms, 3 * slot)
})

test('two parallel stages shorten a single job without changing baseline billing', () => {
  const config = { tasks: 1, min_ms: 10, max_ms: 10, tool_ms: 3 }
  const [serial] = trial(clean, { ...config, concurrency: 1 })
  const [parallel] = trial(clean, { ...config, concurrency: 4 })
  assert.equal(serial.wall_ms, 12 * 10 + 8 * 3)
  assert.equal(parallel.wall_ms, 8 * 10 + 5 * 3)
  assert.equal(serial.tokens, parallel.tokens)
})

test('shared first-call fault tape is independent of routing and scheduling', () => {
  // A guaranteed timeout after the rate-limit check prevents cache warming.
  const [naive, retry, kernel] = trial({ rate_limit: 0.35, timeout: 1 }, { attempts: 1 })
  assert.ok(naive.faults.rate_limit > 0 && naive.faults.timeout > 0)
  assert.deepEqual(naive.faults, retry.faults)
  assert.deepEqual(naive.faults, kernel.faults)
  assert.equal(naive.faults.rate_limit + naive.faults.timeout, naive.tasks)
})

test('residency changes the context of a cold-cache job within its token budget', () => {
  const [, , small] = trial(clean, { tasks: 1, budget: 64 })
  const [, , large] = trial(clean, { tasks: 1, budget: 1024 })
  assert.equal(small.page_requests, 6)
  assert.equal(large.page_hits, 6)
  assert.ok(small.page_hits < large.page_hits)
  assert.ok(small.input_tokens < large.input_tokens)
  assert.equal(small.output_tokens, large.output_tokens)
})
