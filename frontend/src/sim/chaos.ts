import type { Benchmark, Fault, Rates, RunnerStats, Tier } from '../types.ts'

/**
 * Pages-only estimates. No network, wall clock, recorded outcomes or mutable RNG.
 * The v2 drill models in-flight reservations, whole-page retention and the
 * preferred tiers for these prompts. It omits SQLite, text generation, BM25,
 * cache expiry/eviction and circuit breakers. All arms share a logical random
 * tape within this simulation. Its hash differs from Python's BLAKE2 draws.
 */
type Key = RunnerStats['key']
export type ChaosEstimate = RunnerStats & {
  input_tokens: number
  output_tokens: number
  cache_waits: number
  cache_coalesced_hits: number
  fast_calls: number
  strong_calls: number
  page_hits: number
  page_requests: number
}

type Profile = {
  name: string
  stage: number
  priority?: number
  tool?: boolean
  message: number
  strong: number
  fast?: number
  importance: number
  recall?: string
}

// Each stage is a barrier in workflows.scenario. Siblings share ancestors, never
// each other's answers. Message and reply sizes approximate the mean token counts
// of the three simulator prompts (aggregate evidence is added at runtime).
// A fast size marks the preferred tier under the v2 router's 0.50 threshold.
// Triage crosses it at routing depth 1 with one tool. The deep "列出" watch
// prompt is extraction-only, so its score is capped at 0.45 in all three drills.
const workflow: Profile[] = [
  { name: 'plan', stage: 0, message: 25, strong: 49, fast: 36, importance: 0.2 },
  {
    name: 'metrics',
    stage: 1,
    priority: 10,
    tool: true,
    message: 34,
    strong: 50,
    fast: 31,
    importance: 0.98,
  },
  {
    name: 'logs',
    stage: 1,
    priority: 6,
    tool: true,
    message: 40,
    strong: 57,
    fast: 38,
    importance: 0.7,
  },
  {
    name: 'change',
    stage: 1,
    priority: 9,
    tool: true,
    message: 41,
    strong: 57,
    fast: 38,
    importance: 1,
  },
  {
    name: 'capacity',
    stage: 1,
    priority: 8,
    tool: true,
    message: 37,
    strong: 53,
    fast: 34,
    importance: 0.95,
  },
  { name: 'triage', stage: 2, tool: true, message: 25, strong: 102, importance: 0.9 },
  { name: 'impact', stage: 3, message: 22, strong: 77, importance: 0.45, recall: 'metrics' },
  { name: 'countercheck', stage: 3, message: 23, strong: 83, importance: 0.6, recall: 'logs' },
  {
    name: 'verify',
    stage: 4,
    tool: true,
    message: 33,
    strong: 82,
    importance: 0.65,
    recall: 'capacity',
  },
  {
    name: 'mitigation',
    stage: 5,
    tool: true,
    message: 42,
    strong: 102,
    importance: 1,
    recall: 'change',
  },
  { name: 'watch', stage: 6, message: 23, strong: 70, fast: 48, importance: 0.45, recall: 'metrics' },
  { name: 'report', stage: 7, tool: true, message: 27, strong: 112, importance: 1, recall: 'capacity' },
]
const systemTokens = 32
const modelFaults: Fault[] = ['rate_limit', 'timeout', 'malformed_json']
const channel = {
  rate_limit: 1,
  timeout: 2,
  malformed_json: 3,
  tool_crash: 4,
  worker_kill: 5,
  latency: 6,
}

// Hash logical coordinates, so skips and cancellations cannot desynchronize arms.
function draw(seed: number, step: number, attempt: number, kind: keyof typeof channel) {
  let x = Math.imul(seed, 0x9e3779b1) ^ Math.imul(step + 1, 0x85ebca77)
  x ^= Math.imul(attempt, 0xc2b2ae3d) ^ Math.imul(channel[kind], 0x27d4eb2f)
  x = Math.imul(x ^ (x >>> 16), 0x7feb352d)
  x = Math.imul(x ^ (x >>> 15), 0x846ca68b)
  return ((x ^ (x >>> 16)) >>> 0) / 2 ** 32
}

type Usage = { input: number; output: number; tier: Tier }
type TaskStep = {
  index: number
  spec: Profile
  toolAttempts: number
  llmAttempts: number
  commits: number
  hasTool: boolean
  hasAnswer: boolean
  done: boolean
  request?: Usage
  scope?: string
  pageTokens: number
  touched: number
  hits: number
}
type Job = {
  id: number
  variant: number
  stage: number
  steps: TaskStep[]
  recoveries: number
  paidReceipts: number
  clock: number
  resident: Set<TaskStep>
}
type Work = { job: Job; step: TaskStep }
type Event = { job: Job; at: number; finish: () => void; cancel?: () => void }
type Flight = { at: number; waiters: Event[]; result?: Usage }

function headerTokens(step: TaskStep) {
  return 2 + Math.ceil(step.spec.name.length / 4)
}

// Whole-page approximation of importance eviction. A requested page takes
// precedence, while an ordinary write can bypass L1 when space is tight.
function admit(job: Job, page: TaskStep, budget: number, recall = false) {
  page.touched = ++job.clock
  if (job.resident.has(page)) {
    page.hits++
    return
  }
  // A swap-in creates a fresh frame. Match VMM.retention, with the system
  // pin outside the ranking and stable admission order breaking equal scores.
  page.hits = 0
  const rank = (p: TaskStep) => {
    const value =
      p.spec.importance + 0.08 / (1 + job.clock - p.touched) + (0.18 * Math.min(4, p.hits)) / 4
    return value / Math.max(1, (6 * p.pageTokens) / budget) ** 0.15
  }
  const pages = [...job.resident].sort((a, b) => rank(a) - rank(b))
  let size = systemTokens + page.pageTokens + pages.reduce((sum, p) => sum + p.pageTokens, 0)
  const victims: TaskStep[] = []
  for (const p of pages) {
    if (size <= budget) break
    if (!recall && rank(page) < rank(p)) return
    victims.push(p)
    size -= p.pageTokens
  }
  if (size > budget) return
  for (const p of victims) job.resident.delete(p)
  job.resident.add(page)
}

function ratio(a: number, b: number) {
  return b ? Number((a / b).toFixed(6)) : null
}

function percentile(sorted: number[], fraction: number) {
  return sorted[Math.ceil(sorted.length * fraction) - 1] ?? null
}

function run(reference: Benchmark, rates: Rates, seed: number, key: Key): ChaosEstimate {
  const config = {
    min_ms: 20,
    max_ms: 50,
    tool_ms: 3,
    backoff_ms: 4,
    attempts: 4,
    recoveries: 4,
    budget: 256,
    ...reference.config,
  }
  const { tasks, concurrency, budget } = config
  const kernel = key === 'kernel'
  const attempts = key === 'naive' ? 1 : config.attempts
  const recoveryLimit = key === 'naive' ? 0 : config.recoveries
  const cache = new Map<string, Usage>()
  const flights = new Map<string, Flight>()
  const faults: Partial<Rates> = {}
  const latency: number[] = [],
    success: number[] = []
  let input = 0,
    output = 0,
    cost = 0,
    baseline = 0,
    saved = 0,
    replay = 0
  let llm = 0,
    fastCalls = 0,
    tools = 0,
    duplicateLLM = 0,
    duplicateTools = 0,
    recoveries = 0
  let lookups = 0,
    hits = 0,
    waits = 0,
    coalesced = 0,
    pageRequests = 0,
    pageHits = 0
  let now = 0,
    journalFree = 0
  let ready: Work[] = [],
    pending: Event[] = []

  function after(job: Job, delay: number, finish: () => void): Event {
    const event = { job, at: now + delay, finish }
    pending.push(event)
    return event
  }

  function release(flightKey: string, result?: Usage) {
    const flight = flights.get(flightKey)!
    flights.delete(flightKey)
    flight.result = result
    // Cancelled waiters have already left the scheduler. Waking a flight
    // changes only deadlines and can never re-enqueue a stopped sibling.
    for (const waiter of flight.waiters) waiter.at = now
  }

  function enqueue(job: Job) {
    for (const step of job.steps) {
      if (step.spec.stage === job.stage && !step.done) ready.push({ job, step })
    }
  }

  function stop(job: Job, lost = false) {
    // In-flight calls count as attempts. Cancelled answers never arrive or bill.
    ready = ready.filter((w) => w.job !== job)
    pending = pending.filter((event) => {
      if (event.job !== job) return true
      event.cancel?.()
      return false
    })
    if (!lost || job.recoveries >= recoveryLimit) {
      latency.push(now)
      return
    }
    job.recoveries++
    recoveries++
    if (kernel) {
      replay += job.paidReceipts
    } else {
      job.stage = 0
      for (const step of job.steps) step.done = false
    }
    enqueue(job)
  }

  function commit(job: Job, step: TaskStep) {
    if (draw(seed + job.id, step.index, ++step.commits, 'worker_kill') < rates.worker_kill) {
      faults.worker_kill = (faults.worker_kill ?? 0) + 1
      return stop(job, true)
    }
    step.done = true
    if (kernel) admit(job, step, budget)
    if (job.steps.some((s) => s.spec.stage === job.stage && !s.done)) return
    job.stage++
    if (job.stage > workflow[workflow.length - 1].stage) {
      latency.push(now)
      success.push(now)
    } else enqueue(job)
  }

  function retry(job: Job, fault: Fault, attempt: number, again: () => void) {
    faults[fault] = (faults[fault] ?? 0) + 1
    if (attempt >= attempts) return stop(job)
    after(job, Math.min(1000, config.backoff_ms * 2 ** (attempt - 1)), again)
  }

  function account(usage: Usage, cached: boolean) {
    // Nano-USD/token from kernel.router.DEFAULT_PRICES. A hit keeps the
    // original receipt's strong-price denominator and saves the entire call.
    const strong = 2500 * usage.input + 10000 * usage.output
    baseline += strong
    if (cached) saved += usage.input + usage.output
    else {
      input += usage.input
      output += usage.output
      cost += usage.tier === 'fast' ? 150 * usage.input + 600 * usage.output : strong
    }
  }

  function receive(step: TaskStep, usage: Usage) {
    if (step.hasAnswer) duplicateLLM++
    step.hasAnswer = true
    step.pageTokens = usage.output + headerTokens(step)
  }

  function reuse(job: Job, step: TaskStep, usage: Usage, shared: boolean) {
    step.llmAttempts++
    lookups++
    hits++
    if (shared) coalesced++
    account(usage, true)
    receive(step, usage)
    after(job, 0, () => commit(job, step))
  }

  function model(job: Job, step: TaskStep, attempt: number, waited = false) {
    if (kernel && step.hasAnswer) return commit(job, step)
    if (attempt > attempts) return stop(job)
    const usage = step.request!
    const fast = usage.tier === 'fast'
    // Only byte-identical prompts may join a flight. The three fixed
    // phrasings differ by an outer 请 or trailing 。. On completed values
    // punctuation normalizes away and a courtesy variant can match softly.
    const flightKey = step.scope + '/' + job.variant
    const plainKey = step.scope + '/0'
    const politeKey = step.scope + '/1'
    const cacheKey = job.variant === 1 ? politeKey : plainKey
    if (kernel) {
      const owner = flights.get(flightKey)
      if (owner) {
        if (!waited) waits++
        // A waiter occupies a slot through the owner's deadline. FIFO ties
        // resolve the owner first. Cancellation can advance this deadline.
        // Re-election spends neither a retry nor a fault draw.
        const waiter = after(job, owner.at - now, () => {
          if (owner.result) reuse(job, step, owner.result, true)
          else model(job, step, attempt, true)
        })
        owner.waiters.push(waiter)
        return
      }
      const cached = cache.get(cacheKey) ?? cache.get(job.variant === 1 ? plainKey : politeKey)
      if (cached) return reuse(job, step, cached, false)
      lookups++
    }
    const n = ++step.llmAttempts
    llm++
    if (fast) fastCalls++
    const fault = modelFaults.find((kind) => draw(seed + job.id, step.index, n, kind) < rates[kind])
    const width = Math.floor((config.max_ms - config.min_ms) / 2)
    const low = fast ? config.min_ms : config.max_ms - width
    const delay =
      fault === 'timeout'
        ? config.max_ms
        : low + Math.floor(draw(seed + job.id, step.index, n, 'latency') * (width + 1))
    const event = after(job, delay, () => {
      if (!fault || fault === 'malformed_json') account(usage, false)
      if (fault) {
        if (kernel) release(flightKey)
        return retry(job, fault, attempt, () => model(job, step, attempt + 1))
      }
      receive(step, usage)
      if (kernel) {
        // Publish at the durable model receipt, before a possible worker
        // loss at the separate step checkpoint. Only the producer paid.
        cache.set(cacheKey, usage)
        job.paidReceipts += usage.input + usage.output
        release(flightKey, usage)
      }
      commit(job, step)
    })
    if (kernel) {
      flights.set(flightKey, { at: event.at, waiters: [] })
      event.cancel = () => release(flightKey)
    }
  }

  function tool(job: Job, step: TaskStep, attempt: number) {
    if (!step.spec.tool || (kernel && step.hasTool)) {
      return model(job, step, kernel ? step.llmAttempts + 1 : 1)
    }
    if (attempt > attempts) return stop(job)
    tools++
    const crash = draw(seed + job.id, step.index, ++step.toolAttempts, 'tool_crash') < rates.tool_crash
    after(job, config.tool_ms, () => {
      if (crash) return retry(job, 'tool_crash', attempt, () => tool(job, step, attempt + 1))
      if (step.hasTool) duplicateTools++
      step.hasTool = true
      model(job, step, kernel ? step.llmAttempts + 1 : 1)
    })
  }

  function start({ job, step }: Work) {
    const spec = step.spec
    if (!kernel || !step.request) {
      let excerpt: TaskStep | undefined
      if (kernel && spec.recall) {
        const page = job.steps.find((s) => s.spec.name === spec.recall)!
        pageRequests++
        if (job.resident.has(page)) pageHits++
        admit(job, page, budget, true)
        if (!job.resident.has(page)) excerpt = page
      }
      const ancestors = job.steps.filter((s) => s.spec.stage < job.stage)
      const context = ancestors.filter((s) => !kernel || job.resident.has(s))
      // If the requested page cannot fit beside the system pin, approximate
      // the temporary excerpt by filling the remaining window for this call.
      const contextSize = excerpt ? budget : context.reduce((sum, s) => sum + s.pageTokens, systemTokens)
      const aggregate = ancestors.filter(
        (s) =>
          (spec.name === 'triage' && s.spec.stage === 1) ||
          (spec.name === 'report' && (s.spec.name === 'mitigation' || s.spec.name === 'watch')),
      )
      // Tools.aggregate clips each reply to 90 characters. Use tokens as a
      // proxy for the predominantly Chinese text and keep its source label.
      const evidence = aggregate.reduce(
        (sum, s) => sum + Math.min(s.pageTokens, 90 + headerTokens(s)),
        0,
      )
      const fastOutput = kernel ? spec.fast : undefined
      step.request = {
        tier: fastOutput === undefined ? 'strong' : 'fast',
        input: contextSize + spec.message + evidence + Number(job.variant !== 0),
        output: (fastOutput ?? spec.strong) + Number(job.variant === 1),
      }
      if (kernel) {
        // Three incident families × two sites. Source identities and sizes
        // stand in for the actual page and tool strings in the version key.
        const describe = (pages: TaskStep[]) => pages.map((p) => p.index + '-' + p.pageTokens).join(',')
        const pages = excerpt ? 'excerpt-' + describe([excerpt]) : describe(context)
        step.scope = [job.id % 6, step.index, step.request.tier, pages, describe(aggregate)].join('/')
      }
    }
    tool(job, step, kernel ? step.toolAttempts + 1 : 1)
  }

  for (let id = 0; id < tasks; id++) {
    const steps = workflow.map((spec, index) => ({
      index,
      spec,
      toolAttempts: 0,
      llmAttempts: 0,
      commits: 0,
      hasTool: false,
      hasAnswer: false,
      done: false,
      pageTokens: 0,
      touched: 0,
      hits: 0,
    }))
    enqueue({
      id,
      variant: Math.floor((3 * id) / tasks),
      stage: 0,
      steps,
      recoveries: 0,
      paidReceipts: 0,
      clock: 0,
      resident: new Set(),
    })
  }

  // Every occupied scheduler slot has one outstanding event, including backoff.
  // All jobs arrive at t=0. Stable ties preserve FIFO within a priority level.
  while (ready.length || pending.length) {
    while (ready.length && pending.length < concurrency) {
      let best = 0
      for (let i = 1; i < ready.length; i++) {
        if ((ready[i].step.spec.priority ?? 0) > (ready[best].step.spec.priority ?? 0)) best = i
      }
      const [work] = ready.splice(best, 1)
      // One shared journal lane approximates synchronous persistence work.
      if (kernel) journalFree = Math.max(now, journalFree) + 2
      after(work.job, kernel ? journalFree - now : 0, () => start(work))
    }
    let next = 0
    for (let i = 1; i < pending.length; i++) {
      if (pending[i].at < pending[next].at) next = i
    }
    const [event] = pending.splice(next, 1)
    now = event.at
    event.finish()
  }

  latency.sort((a, b) => a - b)
  success.sort((a, b) => a - b)
  const completed = success.length
  const tokens = input + output
  return {
    key,
    label: reference.runners.find((r) => r.key === key)?.label ?? key,
    tasks,
    completed,
    survival: ratio(completed, tasks) ?? 0,
    latency_ms: {
      p50: percentile(latency, 0.5) ?? 0,
      p95: percentile(latency, 0.95) ?? 0,
      success_p50: percentile(success, 0.5),
      success_p95: percentile(success, 0.95),
    },
    wall_ms: now,
    throughput: ratio(completed * 1000, now) ?? 0,
    tokens,
    input_tokens: input,
    output_tokens: output,
    cost_usd: cost / 1e9,
    baseline_usd: baseline / 1e9,
    cost_per_success_usd: completed ? Number((cost / 1e9 / completed).toFixed(9)) : null,
    cost_saving: ratio(baseline - cost, baseline),
    cache_hit_rate: ratio(hits, lookups),
    cache_hits: hits,
    cache_waits: waits,
    cache_coalesced_hits: coalesced,
    cache_lookups: lookups,
    cache_saved_tokens: saved,
    recoveries,
    replay_tokens: replay,
    replay_saving: kernel ? ratio(replay, tokens + replay) : null,
    page_hits: pageHits,
    page_requests: pageRequests,
    page_hit_rate: ratio(pageHits, pageRequests),
    llm_calls: llm,
    fast_calls: fastCalls,
    strong_calls: llm - fastCalls,
    tool_calls: tools,
    duplicate_llm: duplicateLLM,
    duplicate_tools: duplicateTools,
    faults,
  }
}

export function simulateChaos(
  reference: Benchmark,
  rates: Rates,
  seed = reference.config.seed,
): ChaosEstimate[] {
  const keys: Key[] = ['naive', 'retry', 'kernel']
  return keys.map((key) => run(reference, rates, seed, key))
}
