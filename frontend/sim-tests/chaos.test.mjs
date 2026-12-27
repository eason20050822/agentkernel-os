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
  assert.ok(row.cache_coalesced_hits <= row.cache_hits)
  assert.ok(row.cache_coalesced_hits <= row.cache_waits)
  assert.equal(row.fast_calls + row.strong_calls, row.llm_calls)
  assert.ok(row.page_hits <= row.page_requests)
  if (row.key === 'kernel') {
    assert.equal(row.cache_lookups, row.llm_calls + row.cache_hits)
    assert.equal(row.duplicate_llm + row.duplicate_tools, 0)
  } else {
    assert.equal(row.fast_calls + row.cache_waits + row.cache_coalesced_hits, 0)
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

test('only identical in-flight phrasings share a receipt, even if the checkpoint is lost', () => {
  // Force every job to finish at its first checkpoint. Keep all journal
  // starts inside one model call so completed-cache hits cannot mask waits.
  const config = { concurrency: 36, min_ms: 100, max_ms: 100, recoveries: 0 }
  const onePerKey = trial({ worker_kill: 1 }, { ...config, tasks: 18 })[2]
  const pairs = trial({ worker_kill: 1 }, { ...config, tasks: 36 })[2]
  const serial = trial({ worker_kill: 1 }, { ...config, tasks: 36, concurrency: 1 })[2]
  for (const row of [onePerKey, pairs, serial]) {
    checkStats(row)
    assert.equal(row.cache_lookups, row.tasks)
    assert.equal(row.faults.worker_kill, row.tasks)
  }
  const rawKeys = 3 * 2 * 3 // incident × site × phrasing
  assert.equal(onePerKey.llm_calls, rawKeys)
  assert.equal(onePerKey.cache_hits + onePerKey.cache_waits, 0)
  assert.equal(pairs.llm_calls, rawKeys)
  assert.equal(pairs.cache_hits, rawKeys)
  assert.equal(pairs.cache_waits, rawKeys)
  assert.equal(pairs.cache_coalesced_hits, rawKeys)
  assert.equal(pairs.cost_usd, onePerKey.cost_usd)
  assert.equal(pairs.tokens, onePerKey.tokens)
  assert.equal(pairs.cache_saved_tokens, onePerKey.tokens)
  assert.equal(pairs.baseline_usd, 2 * onePerKey.baseline_usd)
  assert.equal(serial.llm_calls, 3 * 2, 'completed values can match punctuation and courtesy variants')
  assert.equal(serial.cache_waits + serial.cache_coalesced_hits, 0)
})

test('repeated owner failures wake queued callers once per reservation and never publish', () => {
  const config = { tasks: 54, concurrency: 54, min_ms: 150, max_ms: 150, attempts: 1 }
  for (const fault of ['rate_limit', 'timeout', 'malformed_json']) {
    const row = trial({ [fault]: 1 }, config)[2]
    checkStats(row)
    assert.equal(row.cache_waits, 2 * (config.tasks / 3), 'two initial waiters per raw prompt')
    assert.equal(row.cache_hits + row.cache_saved_tokens + row.cache_coalesced_hits, 0)
    assert.equal(row.llm_calls, row.tasks, 'every waiter retains its one provider attempt')
    assert.deepEqual(row.faults, { [fault]: row.tasks })
    assert.equal(row.tokens > 0, fault === 'malformed_json')
    // Three waves per raw prompt. The last group starts at the 42nd
    // journal slot (third variant's first six producers, 2 ms per slot).
    assert.equal(row.wall_ms, 2 * (36 + 6) + 3 * config.max_ms)
  }
})

test('a failed owner hands over to a waiter with its own first-attempt draw', () => {
  const config = { tasks: 36, concurrency: 36, min_ms: 100, max_ms: 100, attempts: 1, recoveries: 0 }
  const rates = { worker_kill: 1, rate_limit: 0.5 }
  const kernel = trial(rates, config)[2]
  const failsAlone = (id) =>
    !!trial(rates, { ...config, tasks: 1, seed: benchmark.config.seed + id })[0].faults.rate_limit
  const completed = new Set()
  let failedOwners = 0
  let takeovers = 0
  let failures = 0
  for (const start of [0, 12, 24]) {
    for (let owner = start; owner < start + 6; owner++) {
      const site = owner % 6
      if (!failsAlone(owner)) {
        completed.add(site)
        continue
      }
      failedOwners++
      failures++
      // An earlier phrasing may now have a completed value. All takeovers
      // finish later than this first wave of simultaneous reservations.
      if (completed.has(site)) continue
      takeovers++
      failures += Number(failsAlone(owner + 6))
    }
  }
  assert.ok(takeovers > 0 && takeovers < failedOwners)
  assert.ok(failures < failedOwners + takeovers, 'a waiter succeeds after a failed producer')
  assert.equal(kernel.cache_waits, 18)
  assert.equal(kernel.cache_coalesced_hits, 18 - failedOwners)
  assert.equal(kernel.cache_hits - kernel.cache_coalesced_hits, failedOwners - takeovers)
  assert.equal(kernel.llm_calls, 18 + takeovers)
  assert.equal(kernel.faults.rate_limit, failures)
  assert.equal(kernel.faults.worker_kill, kernel.tasks - failures)
})

test('sibling cancellations release flights and do not revive cancelled waiters', () => {
  const config = { tasks: 72, concurrency: 256, min_ms: 200, max_ms: 400 }
  const rates = { worker_kill: 0.06 }
  const kernel = trial(rates, config)[2]
  checkStats(kernel)
  assert.equal(kernel.completed, kernel.tasks)
  assert.ok(kernel.recoveries > 0)
  assert.ok(kernel.cache_waits > kernel.cache_coalesced_hits)
  assert.ok(kernel.cache_lookups > 12 * kernel.tasks, 'cancelled calls still count as attempts')
  assert.equal(kernel.page_requests, 6 * kernel.tasks, 'resumes preserve prepared input')
  assert.deepEqual(kernel, trial(rates, config)[2])
})

test('the cold route promotes triage and uses the extraction tier for the watch list', () => {
  const kernel = trial(clean, { tasks: 1, budget: 1024 })[2]
  assert.equal(kernel.cache_hits, 0)
  assert.equal(kernel.fast_calls, 6)
  assert.equal(kernel.strong_calls, 6)
  const fastOutput = 36 + 31 + 38 + 38 + 34 + 48 // plan, probes, watch
  const strongOutput = 102 + 77 + 83 + 82 + 102 + 112
  assert.equal(kernel.output_tokens, fastOutput + strongOutput)
  // With every page resident the watch sees the ten earlier outputs and
  // their bracketed labels. Probe siblings see only the system and plan.
  const beforeWatch = kernel.output_tokens - 48 - 112
  const watch = 32 + beforeWatch + 40 + 23
  const probes = 4 * (32 + 36 + 3) + 34 + 40 + 41 + 37
  const fastInput = 32 + 25 + probes + watch
  const discount = (2500 - 150) * fastInput + (10000 - 600) * fastOutput
  assert.equal(Math.round((kernel.baseline_usd - kernel.cost_usd) * 1e9), discount)
})

test('oversized recalls use a temporary window without recording an L1 hit', () => {
  const narrow = trial(clean, { tasks: 1, budget: 64 })[2]
  const extra = trial(clean, { tasks: 1, budget: 65 })[2]
  assert.equal(narrow.page_hits + extra.page_hits, 0)
  assert.equal(extra.input_tokens - narrow.input_tokens, narrow.page_requests)
  assert.equal(extra.output_tokens, narrow.output_tokens)
})

test('size-adjusted retention skips a long write before displacing higher-valued probes', () => {
  // At this boundary triage fits after evicting plan and logs. One token
  // less would also displace capacity, so the entire eviction must abort.
  const keep = 32 + (31 + 4) + (38 + 4) + (34 + 4) // system, metrics, change, capacity
  const threshold = keep + 102 + 4
  const cold = (budget) => trial(clean, { tasks: 1, concurrency: 1, budget })[2]
  const bypass = cold(threshold - 1)
  const admitted = cold(threshold)
  assert.equal(bypass.page_hits, bypass.page_requests)
  assert.equal(admitted.page_hits, admitted.page_requests - 1)
  // Only impact sees triage before the logs recall replaces it. Bypassing
  // retains plan through watch, so five calls keep this otherwise lost page.
  const plan = 36 + 3
  const logs = 38 + 3
  const triage = 102 + 4
  assert.equal(bypass.input_tokens - admitted.input_tokens, 5 * plan + logs - triage)
})

test('zero-delay ties and concurrent mixed faults preserve bounded accounting across seeds', () => {
  const rates = {
    rate_limit: 0.18,
    timeout: 0.12,
    malformed_json: 0.1,
    tool_crash: 0.15,
    worker_kill: 0.12,
  }
  for (const seed of [0, 1, 2147480000]) {
    const config = { tasks: 48, concurrency: 48, seed, tool_ms: 0, backoff_ms: 0 }
    for (const delay of [0, 100]) {
      const rows = trial(rates, { ...config, min_ms: delay, max_ms: delay })
      rows.forEach(checkStats)
      const kernel = rows[2]
      assert.equal(kernel.cache_waits > 0, delay > 0)
      assert.ok(kernel.page_requests <= 6 * kernel.tasks)
      assert.ok(kernel.cache_lookups <= 12 * kernel.tasks * benchmark.config.attempts)
      assert.ok(kernel.tool_calls <= 8 * kernel.tasks * benchmark.config.attempts)
    }
  }
})
