/** JSON contracts shared by server traces, the flight recorder and the browser. */
export type Tier = 'fast' | 'strong'
export type Policy = 'fifo' | 'lru' | 'importance'
export type Fault = 'rate_limit' | 'timeout' | 'malformed_json' | 'tool_crash' | 'worker_kill'
export type Rates = Record<Fault, number>
export type Scenario = 'gateway' | 'inference' | 'warehouse'
export type Status =
  'pending' | 'running' | 'crashed' | 'completed' | 'failed' | 'cancelled' | 'AMBIGUOUS_SIDE_EFFECT'
export type View = 'overview' | 'trace' | 'fork' | 'chaos' | 'outbox'
export type SideEffect = 'idempotent' | 'queryable' | 'non_idempotent'
export type Mode = 'replay' | 'live'

export interface Step {
  key: string
  label: string
  agent: string
  deps: string[]
  prompt: string
  priority: number
  tool: 'read' | 'verify' | 'aggregate' | 'payment' | 'external' | null
  side_effect?: SideEffect
  evidence: string
  tool_result: string | null
  tier: Tier | null
  importance: number
  recall: string
}

export interface RunSpec {
  title: string
  steps: Step[]
  system: string
  budget: number
  policy: Policy
  seed: number
  rates: Rates
  cache_scope: string
  injections: { step: string; fault: Fault | 'bad_gateway'; attempt: number }[]
}

export interface ForkRequest {
  step: string
  prompt?: string
  tier?: Tier | 'auto'
  tool_result?: string
  fault?: Fault
}

export interface RunSummary {
  run_id: string
  title: string
  parent_id: string | null
  fork_step: string | null
  status: Status
  created_ms: number
  updated_ms: number
  head_seq: number
  scenario?: Scenario
}

export interface MemoryStats {
  budget: number
  l1_pages: number
  l1_tokens: number
  l2_pages: number
  l2_tokens: number
  l2_original_tokens: number
  l3_pages: number
  hits: number
  misses: number
  faults: number
  evictions: number
  swap_ins: number
  swap_outs: number
}

export interface Usage {
  input_tokens: number
  output_tokens: number
  cost_nano: number
  baseline_nano: number
  saved_tokens: number
}

export interface EventPayload {
  output?: string
  context?: string
  tool_result?: string
  tier?: Tier
  model?: string
  cached?: boolean
  similarity?: number | null
  reason?: string
  label?: string
  attempt?: number
  memory?: MemoryStats
  key?: string
  replay_tokens?: number
  reused_llm?: number
  reused_tools?: number
  [field: string]: unknown
}

export interface JournalEvent extends Usage {
  at_ms: number
  seq_id: number
  run_id: string
  kind: string
  step: string | null
  duration_ms: number
  state_hash: string
  prev_hash: string
  event_hash: string
  payload: EventPayload
}

export interface Span {
  span_id: string
  trace_id: string
  parent_id: string | null
  step: string
  kind: 'step' | 'tool' | 'llm' | 'retry' | 'cache'
  name: string
  status: 'ok' | 'error' | 'cancelled' | 'running' | 'inherited'
  start_ms: number
  duration_ms: number
  start_seq: number
  end_seq: number | null
  attempt: number
  tier: Tier | null
  tokens: number
  cost_nano: number
  cached: boolean
  fault: string | null
}

export interface RunState extends Usage {
  status: Status
  recoveries: number
  stop_after_review?: { terminal: 'run.cancelled' | 'run.failed' }
  steps: Record<
    string,
    {
      start?: number
      completed?: number
      tool?: number
      llm?: number
      outbox?: {
        phase: string
        policy: SideEffect
        fencing_token: number
        idempotency_key: string
        request_hash: string
      }
    }
  >
}

export interface Trace extends RunSummary {
  spec: RunSpec
  state: RunState
  head_hash: string
  fork_seq: number | null
  events: JournalEvent[]
  spans: Span[]
}

export interface Sample {
  at_ms: number
  seq: number
  running: number
  parked?: number
  ready: number
  active_runs: number
  bucket: number
  tokens_per_s: number
  steps_per_s: number
  submitted: number
  planned_steps: number
  completed: number
  failed: number
  steps: number
  retries: number
  recoveries: number
  llm_calls: number
  cache_hits: number
  fast: number
  strong: number
  billable_tokens: number
  saved_tokens: number
  replay_tokens: number
  cost_nano: number
  baseline_nano: number
  memory: MemoryStats
}

export interface ActivityEvent {
  at_ms: number
  seq_id: number
  run_id: string
  kind: string
  step: string | null
  tier: Tier | null
  reason: string | null
  duration_ms: number
  tokens: number
}

export interface SchedulerInfo {
  concurrency: number
  max_parked?: number
  rate: number
  burst: number
}
export interface Fleet {
  scheduler: SchedulerInfo
  log: ActivityEvent[]
  provider: string
  samples: Sample[]
  runs: RunSummary[]
  branches: Record<string, { run_id: string; request: ForkRequest }>
}

export interface RunnerStats {
  key: 'naive' | 'retry' | 'kernel'
  label: string
  tasks: number
  completed: number
  survival: number
  latency_ms: { p50: number; p95: number; success_p50: number | null; success_p95: number | null }
  wall_ms: number
  throughput: number
  tokens: number
  cost_usd: number
  baseline_usd: number
  cost_per_success_usd: number | null
  cost_saving: number | null
  cache_hit_rate: number | null
  cache_hits: number
  cache_lookups: number
  cache_saved_tokens: number
  cache_waits?: number
  cache_coalesced_hits?: number
  fast_calls?: number
  strong_calls?: number
  recoveries: number
  replay_tokens: number
  replay_saving: number | null
  page_hit_rate: number | null
  llm_calls: number
  tool_calls: number
  duplicate_llm: number
  duplicate_tools: number
  faults: Partial<Rates>
}

export interface MemoryBench {
  policy: Policy
  steps: number
  trials: number
  budget: number
  probes: number
  hit_rate: number
  recall_rate: number
  l1_residency_rate: number
  retention_rate: number
  retained: number
  visible_rate?: number
  report_probes: number
  report_visible?: number
  evictions: number
  faults: number
  compression_ratio: number
  p50_ms: number
  p95_ms: number
}

export interface Benchmark {
  version: string
  generated_at: string
  config: { tasks: number; seed: number; concurrency: number; rates: Rates }
  steps: number
  runners: RunnerStats[]
  vmm: MemoryBench[]
  audit: {
    verified_runs: number
    event_count: number
    archive_rows: number
    sqlite_check: string
    peak_running: number
    peak_parked?: number
    max_parked?: number
    slot_yields?: number
    cache: {
      exact_hits: number
      semantic_hits: number
      coalesced_hits?: number
      misses: number
      threshold: number
    }
  }
}
