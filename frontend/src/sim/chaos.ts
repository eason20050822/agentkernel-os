import type { Benchmark, Fault, Rates, RunnerStats } from '../types.ts'

/**
 * Pages-only estimates. No network, wall clock, recorded outcomes or mutable RNG.
 * The v1 workload omits SQLite, text generation, BM25 and the router's circuit
 * breaker. All three arms share the same random tape within this simulation.
 * The browser hash differs from Python's BLAKE2 draws.
 */
type Key = RunnerStats['key']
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
// of the three simulator prompts (including tool evidence, excluding context).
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
  { name: 'triage', stage: 2, tool: true, message: 25, strong: 102, fast: 80, importance: 0.9 },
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
  { name: 'watch', stage: 6, message: 23, strong: 70, importance: 0.45, recall: 'metrics' },
  { name: 'report', stage: 7, tool: true, message: 178, strong: 112, importance: 1, recall: 'capacity' },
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

type Usage = { input: number; output: number }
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
  cacheKey?: string
  pageTokens: number
  touched: number
  hits: number
}
type Job = {
  id: number
  stage: number
  steps: TaskStep[]
  recoveries: number
  paidReceipts: number
  clock: number
  resident: Set<TaskStep>
}
type Work = { job: Job; step: TaskStep }
type Event = { job: Job; at: number; finish: () => void }

// Whole-page approximation of importance eviction. A requested page takes
// precedence, while an ordinary write can bypass L1 when space is tight.
function admit(job: Job, page: TaskStep, budget: number, recall = false) {
  page.touched = ++job.clock
  if (job.resident.has(page)) {
    page.hits++
    return
  }
  const rank = (p: TaskStep) =>
    0.7 * p.spec.importance + 0.2 / (1 + job.clock - p.touched) + 0.025 * Math.min(4, p.hits)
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

function run(reference: Benchmark, rates: Rates, seed: number, key: Key) {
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
    tools = 0,
    duplicateLLM = 0,
    duplicateTools = 0,
    recoveries = 0
  let lookups = 0,
    hits = 0,
    pageRequests = 0,
    pageHits = 0
  let now = 0,
    journalFree = 0
  let ready: Work[] = [],
    pending: Event[] = []

  function after(job: Job, delay: number, finish: () => void) {
    pending.push({ job, at: now + delay, finish })
  }

  function enqueue(job: Job) {
    for (const step of job.steps) {
      if (step.spec.stage === job.stage && !step.done) ready.push({ job, step })
    }
  }

  function stop(job: Job, lost = false) {
    // In-flight calls count as attempts. Cancelled answers never arrive or bill.
    ready = ready.filter((w) => w.job !== job)
    pending = pending.filter((e) => e.job !== job)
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

  function model(job: Job, step: TaskStep, attempt: number) {
    if (kernel && step.hasAnswer) return commit(job, step)
    if (attempt > attempts) return stop(job)
    const n = ++step.llmAttempts
    const fast = kernel && step.spec.fast !== undefined
    const cacheKey = step.cacheKey!
    const cached = kernel ? cache.get(cacheKey) : undefined
    if (kernel) lookups++
    if (cached) hits++
    else llm++
    const fault = cached
      ? undefined
      : modelFaults.find((kind) => draw(seed + job.id, step.index, n, kind) < rates[kind])
    const width = Math.floor((config.max_ms - config.min_ms) / 2)
    const low = fast ? config.min_ms : config.max_ms - width
    const delay =
      fault === 'timeout'
        ? config.max_ms
        : low + Math.floor(draw(seed + job.id, step.index, n, 'latency') * (width + 1))
    after(job, cached ? 0 : delay, () => {
      const usage = cached ?? step.request!
      const tokens = usage.input + usage.output
      // Only malformed JSON errors have generated a billable reply. Prices
      // are nano-USD/token, as in kernel.router.DEFAULT_PRICES.
      if (!fault || fault === 'malformed_json') {
        const strong = 2500 * usage.input + 10000 * usage.output
        baseline += strong
        if (cached) saved += tokens
        else {
          input += usage.input
          output += usage.output
          cost += fast ? 150 * usage.input + 600 * usage.output : strong
        }
      }
      if (fault) return retry(job, fault, attempt, () => model(job, step, attempt + 1))
      if (step.hasAnswer) duplicateLLM++
      step.hasAnswer = true
      step.pageTokens = usage.output + 2 + Math.ceil(step.spec.name.length / 4)
      if (kernel && !cached) {
        cache.set(cacheKey, usage)
        job.paidReceipts += tokens
      }
      commit(job, step)
    })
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
      if (kernel && spec.recall) {
        const page = job.steps.find((s) => s.spec.name === spec.recall)!
        pageRequests++
        if (job.resident.has(page)) pageHits++
        admit(job, page, budget, true)
      }
      const ancestors = job.steps.filter((s) => s.spec.stage < job.stage)
      const context = kernel ? ancestors.filter((s) => job.resident.has(s)) : ancestors
      const variant = Math.floor((3 * job.id) / tasks)
      const probes = spec.name === 'triage' ? ancestors.filter((s) => s.spec.stage === 1) : []
      const evidence = probes.reduce((sum, s) => sum + s.pageTokens, 0)
      const contextSize = context.reduce((sum, s) => sum + s.pageTokens, systemTokens)
      const extra = variant === 0 ? 0 : 1
      step.request = {
        input: contextSize + spec.message + evidence + extra,
        output: (kernel ? (spec.fast ?? spec.strong) : spec.strong) + (variant === 1 ? 1 : 0),
      }
      // Three incident families × two sites. Ignore punctuation and allow a
      // polite prefix except on negation-sensitive prompts. Context is represented
      // by resident page identities and sizes.
      const distinct = variant === 1 && ['impact', 'verify', 'report'].includes(spec.name)
      const pages = context.map((p) => p.index + '-' + p.pageTokens).join(',')
      step.cacheKey = [job.id % 6, step.index, distinct, pages, evidence].join('/')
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
    enqueue({ id, stage: 0, steps, recoveries: 0, paidReceipts: 0, clock: 0, resident: new Set() })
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
    cache_lookups: lookups,
    cache_saved_tokens: saved,
    recoveries,
    replay_tokens: replay,
    replay_saving: kernel ? ratio(replay, tokens + replay) : null,
    page_hits: pageHits,
    page_requests: pageRequests,
    page_hit_rate: ratio(pageHits, pageRequests),
    llm_calls: llm,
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
): RunnerStats[] {
  const keys: Key[] = ['naive', 'retry', 'kernel']
  return keys.map((key) => run(reference, rates, seed, key))
}
