/** Browser-only estimate for the recorded drills. No network, eval or journal writes. */
import type {
  EventPayload,
  ForkRequest,
  JournalEvent,
  RunSpec,
  RunState,
  Span,
  Step,
  Tier,
  Trace,
  Usage,
} from '../types.ts'
import { previewRoute } from './route.ts'

// Simulator timing midpoints from scripts/export_demo.py, in milliseconds.
const latency = { fast: 268, strong: 463, tool: 36, timeout: 560, backoff: 40 }
const zero: Usage = {
  input_tokens: 0,
  output_tokens: 0,
  cost_nano: 0,
  baseline_nano: 0,
  saved_tokens: 0,
}
const tokens = (s: string) => s.match(/[A-Za-z0-9_]{1,4}|[^\sA-Za-z0-9_]/gu)?.length ?? 0

function bill(tier: Tier, input: number, output: number, cached: boolean): Usage {
  const baseline_nano = input * 2500 + output * 10000
  if (cached) return { ...zero, baseline_nano, saved_tokens: input + output }
  return {
    ...zero,
    baseline_nano,
    input_tokens: input,
    output_tokens: output,
    cost_nano: tier === 'strong' ? baseline_nano : input * 150 + output * 600,
  }
}

function forkSpec(parent: RunSpec, request: ForkRequest): RunSpec {
  const spec = structuredClone(parent)
  const selected = spec.steps.find((s) => s.key === request.step)
  if (!selected) throw new Error('找不到所选步骤')
  if (!selected.tool && (request.tool_result != null || request.fault === 'tool_crash')) {
    throw new Error('此步骤没有工具，无法修改工具返回或注入工具崩溃')
  }
  if (request.prompt != null) {
    selected.prompt = request.prompt.trim()
    if (!selected.prompt || [...selected.prompt].length > 4096)
      throw new Error('提示词长度应为 1 至 4096 个字符')
  }
  if (request.tool_result != null) {
    if ([...request.tool_result].length > 4096) throw new Error('工具返回最多 4096 个字符')
    selected.tool_result = request.tool_result
  }
  if (request.tier) selected.tier = request.tier === 'auto' ? null : request.tier
  spec.injections = request.fault ? [{ step: selected.key, fault: request.fault, attempt: 1 }] : []
  return spec
}

function toolResult(step: Step, outputs: Map<string, string>): string {
  if (step.tool_result != null) return step.tool_result
  if (step.tool === 'read') return step.evidence
  if (step.tool === 'verify') return `已收齐 ${step.deps.length} 项依赖。${step.evidence}`
  if (step.tool !== 'aggregate') return ''
  const pages = step.deps.map((k) => `[${k}] ${[...outputs.get(k)!].slice(0, 90).join('')}`)
  return [step.evidence, ...pages].filter(Boolean).join('\n')
}

type Frame = {
  key: string
  text: string
  size: number
  importance: number
  loaded: number
  touched: number
  hits: number
}

// The exported drills recall by exact page key. We model whole pages only,
// without free-text BM25, oversized excerpts or the archive's storage costs.
function previewMemory(spec: RunSpec) {
  const { budget, policy, system } = spec
  const capacity = budget - tokens(system)
  if (capacity < 0) throw new Error('系统提示超过上下文预算')
  const archive = new Map<string, Frame>()
  const resident = new Map<string, Frame>()
  const changes: (EventPayload & { kind: string })[] = []
  let clock = 0

  function note(kind: string, page: Frame, fields: EventPayload = {}) {
    changes.push({ kind, key: 'step.' + page.key, tokens: page.size, ...fields })
  }
  function rank(f: Frame) {
    if (policy === 'fifo') return f.loaded
    if (policy === 'lru') return f.touched
    const utility = f.importance + 0.08 / (1 + clock - f.touched) + (0.18 * Math.min(f.hits, 4)) / 4
    return utility / Math.max(1, (6 * f.size) / budget) ** 0.15
  }

  // Plan all victims first. Rejected or oversized writes leave L1 intact.
  function admit(page: Frame, recalled = false) {
    const pages = [...resident.values()]
    let excess = pages.reduce((n, p) => n + p.size, page.size - capacity)
    if (excess > 0) {
      if (!recalled && policy === 'importance') pages.push(page)
      pages.sort((a, b) => rank(a) - rank(b) || a.loaded - b.loaded)
      const victims: Frame[] = []
      for (const p of pages) {
        if (page === p) return false
        victims.push(p)
        excess -= p.size
        if (excess <= 0) break
      }
      if (excess > 0) return false
      for (const p of victims) {
        resident.delete(p.key)
        note('evict', p, { policy })
        note('swap_out', p, { source: 'l1', target: 'l2' })
      }
    }
    resident.set(page.key, page)
    return true
  }

  function put(step: Step, output: string) {
    const text = `[${step.key}] ${output}`
    const page = {
      key: step.key,
      text,
      size: tokens(text),
      importance: step.importance,
      loaded: ++clock,
      touched: clock,
      hits: 0,
    }
    archive.set(step.key, page)
    if (!admit(page)) note('swap_out', page, { source: 'input', target: 'l2' })
  }

  function recall(query: string, ancestors: Set<string>) {
    if (!query) return []
    const key = query.trim().toLowerCase()
    const page = ancestors.has(key) && archive.get(key)
    if (!page) {
      changes.push({ kind: 'miss', key: '' })
      return []
    }
    clock++
    if (resident.has(key)) {
      page.touched = clock
      page.hits++
      note('hit', page, { source: 'l1' })
    } else {
      note('fault', page, { source: 'l3', target: 'l1' })
      page.loaded = page.touched = clock
      page.hits = 0
      if (admit(page, true)) note('swap_in', page, { source: 'l3', target: 'l1' })
    }
    return ['step.' + key]
  }

  function context(ancestors: Set<string>, focus?: string) {
    // Only the preview's final review reserves room for the edited ancestor.
    // This temporary inclusion does not affect residency or future recalls.
    const edit = focus && ancestors.has(focus) ? archive.get(focus) : undefined
    const extra = edit && edit.size <= capacity ? edit : undefined
    const lines = [system]
    let free = capacity - (extra?.size ?? 0)
    for (const { key } of spec.steps) {
      if (!ancestors.has(key)) continue
      const page = resident.get(key)
      if (key === extra?.key) lines.push(extra.text)
      else if (page && page.size <= free) {
        lines.push(page.text)
        free -= page.size
      }
    }
    return lines.join('\n')
  }

  // Inherited receipts omit their original reads. Save just the residency
  // metadata at the cut for nested previews, never a second copy of the text.
  function snapshot() {
    return {
      clock,
      frames: [...resident.values()].map(({ key, loaded, touched, hits }) => ({
        key,
        loaded,
        touched,
        hits,
      })),
    }
  }

  function restore(saved: ReturnType<typeof snapshot>) {
    clock = saved.clock
    resident.clear()
    for (const { key, loaded, touched, hits } of saved.frames) {
      const page = archive.get(key)
      if (page) resident.set(key, Object.assign(page, { loaded, touched, hits }))
    }
  }

  return { put, recall, context, snapshot, restore, drain: () => changes.splice(0) }
}

const pool = {
  check: '核对池上限与获取连接的等待时间',
  countercheck: '按版本比较连接等待，排除流量突增和慢查询',
  mitigate: '先查慢查询和数据库余量，必要时限制并发',
  revert: '若仅新版获取连接变慢，先小流量回滚，再决定是否扩大范围',
  monitor: '复测 P95 和连接池占用',
}
const queue = {
  check: '拆分排队与推理耗时，核对批量和并发上限',
  countercheck: '按实例对比显存余量、批量和请求长度',
  mitigate: '先限制低优先级请求，按可用显存分批扩容',
  revert: '若原批量能缩短排队且显存有余量，再分批回退',
  monitor: '复测排队时长和首包延迟',
}
const sync = {
  check: '对比源端和目标端水位，定位滞后分区',
  countercheck: '核对分区位点，区分上游断流和下游写入慢',
  mitigate: '先核对断点和幂等性，再补跑受影响分区',
  revert: '若仅新配置写入受阻，先在一个滞后分区验证回退效果',
  monitor: '复核同步延迟和两端行数',
}

const labels = new Map(
  Object.entries({ metrics: '指标', change: '变更', capacity: '容量', logs: '日志' }),
)
const watch = /复测|恢复|监控|观察|验收|缓解|追平/
const hold =
  /(勿|禁止|避免|不|别|无需|暂缓|不要|不得|暂停|无法)(自动|直接|执行|立即|做|建议|允许|支持|能)?(回滚|回退|变更|补跑|切回)|只读|仅观察|只观察/
const unchanged =
  /(无|没有|未|取消)[^，。]{0,8}(发布|上线|变更|调整|部署|改动|降低|修改)|不变|已回滚|已回退|已撤销|保持原|未改|无关|未生效|无记录|未知|不明|待查/
const changed = /发布|上线|下调|调低|调高|缩小|缩减|改为|调整|升级|切换|启用|部署|变更|v\d+\./i

function brief(text: string, limit = 52): string {
  const chars = [
    ...text
      .replace(/\s+/g, ' ')
      .replace(/^[ 。；]+|[ 。；]+$/g, '')
      .replaceAll('「', '“')
      .replaceAll('」', '”'),
  ]
  if (chars.length <= limit) return chars.join('')
  return chars.slice(0, limit / 2).join('') + '…' + chars.slice(1 - limit / 2).join('')
}

type Fact = { label: string; value: string }

// Generated answers quote observations. Never turn the preceding prompt or a
// previous agent's advice into a new observation, even for truncated aggregates.
function observations(step: Step, context: string, tool: string, focus?: string): Fact[] {
  const facts: Fact[] = []
  const order =
    step.agent === 'critic'
      ? ['日志', '容量', '变更', '指标', '记录']
      : step.agent === 'commander'
        ? ['指标', '变更', '容量', '记录', '日志']
        : step.agent === 'metrics' && watch.test(step.prompt)
          ? ['指标', '容量', '日志', '变更', '记录']
          : ['指标', '变更', '容量', '日志', '记录']
  const page = /^\[([\w.-]+)\]\s*(.+)$/
  const lines = tool.replace(/^已收齐 \d+ 项依赖。?/, '').split(/\r?\n/)
  // Submitting a prefilled aggregate unchanged must preserve its structure.
  const pages = lines.filter((line) => page.test(line))
  const plain = lines.filter((line) => !page.test(line))
  const add = (label: string, value: string) => {
    if (value && !facts.some((f) => f.value === value)) facts.push({ label, value })
  }
  for (const line of [...pages, ...context.split('\n').reverse()]) {
    const match = page.exec(line)
    if (!match || ['system', 'planner'].includes(match[1])) continue
    const quotes = [...match[2].matchAll(/(指标|变更|容量|日志|记录)「([^」]+)」/gu)]
    if (!quotes.length && !match[2].includes('｜')) add(labels.get(match[1]) ?? '记录', brief(match[2]))
    for (const [, label, value] of quotes) add(label, brief(value))
  }
  const rank = (f: Fact) => (f.value === focus ? -1 : order.indexOf(f.label))
  facts.sort((a, b) => rank(a) - rank(b))
  const direct = brief(plain.join(' '))
  if (direct) facts.unshift({ label: labels.get(step.agent) ?? '记录', value: direct })
  return facts
}

function answer(
  step: Step,
  tier: Tier,
  context: string,
  tool: string,
  guide: typeof pool,
  edit?: ForkRequest,
): string {
  const strong = tier === 'strong'
  const title = brief(step.prompt, 24)
  if (step.agent === 'planner')
    return `${title}｜${guide.check}${strong ? '，再比对变更前后的异常样本' : ''}。`
  const facts = observations(step, context, tool, brief(edit?.tool_result ?? ''))
  if (!facts.length)
    return `${title}｜缺少观测证据，${strong ? '先补采告警时段的指标和变更记录' : '暂无法判断'}。`

  if (step.agent === 'commander') {
    const decision = /是否(?:需要)?(回滚|回退|补跑)/.exec(step.prompt)?.[1]
    const heading =
      decision && !(edit?.step === step.key && edit.prompt) ? decision + '建议' : brief(step.prompt, 20)
    const paused = [step.prompt, tool, context, edit?.prompt ?? '', edit?.tool_result ?? ''].some((s) =>
      hold.test(s),
    )
    const release = facts.find((f) => f.label === '变更')?.value ?? ''
    const deployed = changed.test(release) && !unchanged.test(release)
    // A late verification can contradict an earlier deployment observation.
    // Keep the two sources visible but withhold rollout advice until reconciled.
    const contrary = edit?.tool_result ?? ''
    const conflict =
      deployed && unchanged.test(contrary) && /发布|上线|变更|部署|回滚|回退/.test(contrary)
    let action = guide.mitigate
    if (conflict) action = '变更记录相互矛盾，暂不变更，先核对发布时间和生效范围'
    else if (paused) action = '暂不变更，' + guide.countercheck
    else if (deployed) action = guide.revert
    else if (decision === '回滚' || decision === '回退')
      action = `暂无${decision}依据。${guide.mitigate}`
    else if (guide === sync && facts.some((f) => f.value.includes('幂等')))
      action = '确认后只补跑滞后分区'
    const selected = facts
      .slice(0, strong ? 4 : 2)
      .filter(
        (f) =>
          (!paused && !conflict && deployed) ||
          f.label !== '记录' ||
          !/可.{0,16}(切回|试验|回滚|回退)/.test(f.value),
      )
    const instruction =
      edit?.prompt && edit.step !== step.key ? `复核要求「${brief(edit.prompt, 24)}」。` : ''
    const evidence = selected.map((f) => f.value + '。').join('')
    return `${heading}｜${evidence}${instruction}${action}。${strong ? guide.monitor + '。' : ''}`
  }

  let limit = tool.trim() || !strong ? 1 : 2
  let advice = strong ? guide.check : ''
  if (step.agent === 'triage') {
    limit = strong ? 3 : 2
    advice = facts[0].label === '记录' ? '先在小范围验证，记录处置前后的差异' : guide.check
  } else if (step.agent === 'critic') {
    limit = strong ? 2 : 1
    advice = /^已收齐 \d+ 项依赖/.test(tool) ? '现有记录仍需同期对照才能判定因果' : guide.countercheck
  } else if (step.agent === 'metrics' && !tool.trim()) {
    advice = watch.test(step.prompt) ? guide.monitor : '按时段和实例拆分样本，核实影响范围'
  }
  const quotes = facts
    .slice(0, limit)
    .map((f) => `${f.label}「${f.value}」`)
    .join('，')
  return `${title}｜${quotes}${advice ? '。' + advice + '。' : ''}`
}

// Fold after sorting. Independent probes start together, so assigning receipt
// numbers in spec order would misrepresent the input checkpoints.
function projectState(events: JournalEvent[], origin: number) {
  const state: RunState = { ...zero, steps: Object.create(null), status: 'completed', recoveries: 0 }
  const spans: Span[] = []
  let replayTokens = 0,
    tools = 0,
    calls = 0
  events.sort((a, b) => a.at_ms - b.at_ms)
  for (const [index, e] of events.entries()) {
    e.seq_id = index + 1
    for (const field of Object.keys(zero) as (keyof Usage)[]) state[field] += e[field]
    if (e.kind === 'run.recovered') {
      state.recoveries++
      const completed = Object.keys(state.steps).filter((k) => state.steps[k].completed != null)
      Object.assign(e.payload, {
        completed,
        reused_llm: calls,
        reused_tools: tools,
        replay_tokens: replayTokens,
      })
    }
    if (!e.step) continue
    const info = (state.steps[e.step] ??= {})
    if (e.kind === 'step.started') info.start = e.seq_id
    if (e.kind === 'tool.completed') {
      info.tool = e.seq_id
      tools++
    }
    if (e.kind === 'llm.completed') {
      info.llm = e.seq_id
      calls++
      replayTokens += e.input_tokens + e.output_tokens
    }
    if (e.kind !== 'step.completed' && e.kind !== 'step.inherited') continue
    info.completed = e.seq_id
    const inherited = e.kind === 'step.inherited'
    spans.push({
      span_id: `preview-${e.step}`,
      trace_id: e.run_id,
      parent_id: null,
      step: e.step,
      kind: 'step',
      name: e.payload.label ?? e.step,
      status: inherited ? 'inherited' : 'ok',
      start_ms: e.at_ms - origin - e.duration_ms,
      duration_ms: e.duration_ms,
      start_seq: info.start ?? e.seq_id,
      end_seq: e.seq_id,
      attempt: inherited ? 0 : 1,
      tier: e.payload.tier ?? null,
      tokens: 0,
      cost_nano: 0,
      cached: !!e.payload.cached,
      fault: null,
    })
  }
  spans.sort((a, b) => a.start_seq - b.start_seq)
  return { state, spans }
}

/**
 * Preview a recorded drill from the selected input checkpoint. Assume the
 * parent's exact model requests are warm. Ignore random faults, queueing and
 * background traffic. The timeline is local to this preview and has no hashes.
 */
export function projectFork(parent: Trace, request: ForkRequest): Trace {
  if (!['completed', 'failed', 'cancelled'].includes(parent.status)) throw new Error('请等待父任务结束')
  const spec = forkSpec(parent.spec, request)
  const starts = new Map(parent.events.filter((e) => e.kind === 'step.started').map((e) => [e.step, e]))
  const originals = new Map(
    parent.events
      .filter((e) => e.kind === 'step.completed' || e.kind === 'step.inherited')
      .map((e) => [e.step, e]),
  )
  const cut = starts.get(request.step)?.seq_id
  if (!cut) throw new Error('所选步骤没有输入检查点')
  for (const step of spec.steps) {
    if (!step.side_effect) continue
    const done = originals.get(step.key)
    if (!done || done.seq_id >= cut) throw new Error('此检查点会重新执行外部写操作')
  }
  const target = spec.steps.find((s) => s.key === request.step)!
  const prompt =
    target.prompt !== parent.spec.steps.find((s) => s.key === request.step)?.prompt
      ? target.prompt
      : undefined
  const toolEdit =
    request.tool_result === originals.get(target.key)?.payload.tool_result
      ? undefined
      : request.tool_result
  const edit =
    prompt || toolEdit != null ? { step: target.key, prompt, tool_result: toolEdit } : undefined
  const guide = spec.title.includes('同步') ? sync : spec.title.includes('推理') ? queue : pool
  const run_id = `preview-${request.step}-${parent.run_id}`
  const created_ms = parent.updated_ms
  const branch = {
    title: parent.title,
    parent_id: parent.run_id,
    fork_step: request.step,
    fork_seq: cut,
  }
  const events: JournalEvent[] = []
  const outputs = new Map<string, string>()
  const memory = previewMemory(spec)
  const steps = new Map(spec.steps.map((step) => [step.key, step]))
  const depths = new Map<string, number>()
  function topology(step: Step) {
    const ancestors = new Set(step.deps)
    for (const key of ancestors) {
      for (const dep of steps.get(key)!.deps) ancestors.add(dep)
    }
    const level = 1 + Math.max(-1, ...step.deps.map((key) => depths.get(key)!))
    depths.set(step.key, level)
    return { ancestors, depth: Math.max(0, level - 1) }
  }
  let now = created_ms
  function emit(
    kind: string,
    step: string | null,
    payload: EventPayload,
    duration_ms = 0,
    usage = zero,
  ) {
    events.push({
      kind,
      step,
      payload,
      duration_ms,
      ...usage,
      run_id,
      at_ms: now,
      seq_id: 0,
      state_hash: '',
      prev_hash: '',
      event_hash: '',
    })
  }

  function transitions(key: string) {
    for (const change of memory.drain()) emit('memory.' + change.kind, key, change)
  }

  // Replay only the prefix. Stored future contexts/outputs are compared for
  // exact cache hits below, never used to select pages or compose answers.
  const created: EventPayload = { ...branch, estimated: true }
  emit('run.created', null, created)
  const saved = parent.events[0]?.payload.preview_memory as
    ReturnType<typeof memory.snapshot> | undefined
  for (const source of parent.events) {
    if (source.seq_id >= cut) break
    if (source.kind === 'run.started' && saved) memory.restore(saved)
    const key = source.step
    if (!key) continue
    const step = steps.get(key)!
    if (source.kind === 'step.started') memory.recall(step.recall, topology(step).ancestors)
    if (source.kind !== 'step.completed' && source.kind !== 'step.inherited') continue
    if (!depths.has(key)) topology(step)
    const { agent, label, model, tier, cached, output, tool_result } = source.payload
    emit('step.inherited', key, {
      agent,
      label,
      model,
      tier,
      cached,
      output,
      tool_result,
      inherited_from: parent.run_id,
      source_seq: source.seq_id,
    })
    outputs.set(key, output!)
    memory.put(step, output!)
  }
  memory.drain()
  created.preview_memory = memory.snapshot()
  emit('run.started', null, { inherited: outputs.size })

  function startStep(step: Step, start: number) {
    const { key, deps, agent, label, priority, tool } = step
    const { ancestors, depth } = topology(step)
    now = start
    const before = originals.get(key)?.payload
    const reportEdit =
      agent === 'commander' && edit && (edit.step === key || ancestors.has(edit.step)) ? edit : undefined
    const recalled = memory.recall(step.recall, ancestors)
    const context = memory.context(ancestors, reportEdit?.step)
    const tool_result = toolResult(step, outputs)
    const fault = key === request.step ? request.fault : undefined
    const route = previewRoute(step.prompt, depth, Number(tool != null), step.tier)
    const { tier } = route
    const output = answer(step, tier, context, tool_result, guide, reportEdit)
    const modelFault = fault === 'timeout' || fault === 'rate_limit' || fault === 'malformed_json'
    const cached =
      !modelFault &&
      before?.tier === tier &&
      (key !== request.step || !prompt) &&
      before.tool_result === tool_result &&
      context === starts.get(key)?.payload.context &&
      output === before.output
    const input = tokens(context) + tokens(`[${agent}] ${step.prompt}\n\n工具证据\n${tool_result}`)
    const usage = bill(tier, input, tokens(output), cached)
    const model = `sim-${tier}`

    emit('step.started', key, { agent, label, deps, priority, context, recalled })
    transitions(key)
    if (tool) {
      const attempt = fault === 'tool_crash' ? 2 : 1
      if (attempt === 2) {
        emit('tool.started', key, { tool, attempt: 1 })
        now += latency.tool
        emit('tool.failed', key, { reason: fault, attempt: 1 }, latency.tool)
        emit('retry.scheduled', key, {
          phase: 'tool',
          reason: fault,
          attempt: 1,
          delay_ms: latency.backoff,
        })
        now += latency.backoff
      }
      emit('tool.started', key, { tool, attempt })
      now += latency.tool
      emit(
        'tool.completed',
        key,
        { tool, attempt, output: tool_result, overridden: step.tool_result != null },
        latency.tool,
      )
    }

    if (modelFault) {
      const delay = fault === 'timeout' ? latency.timeout : latency[tier]
      emit('llm.started', key, { ...route, attempt: 1 })
      now += delay
      emit(
        'llm.failed',
        key,
        { ...route, attempt: 1, reason: fault },
        delay,
        fault === 'malformed_json' ? usage : zero,
      )
      emit('retry.scheduled', key, {
        phase: 'llm',
        reason: fault,
        attempt: 1,
        delay_ms: latency.backoff,
      })
      now += latency.backoff
    }
    const attempt = modelFault ? 2 : 1
    emit('llm.started', key, { ...route, attempt })
    if (cached) emit('cache.hit', key, { similarity: 1 })
    const delay = cached ? 1 : latency[tier]
    now += delay
    emit(
      'llm.completed',
      key,
      { ...route, attempt, model, cached, output, similarity: cached ? 1 : null },
      delay,
      usage,
    )
    emit('commit.started', key, { attempt: 1 })
    if (fault === 'worker_kill') {
      emit('worker.killed', key, { attempt: 1, reason: fault })
      emit('run.crashed', null, { step: key, reason: fault })
      emit('run.recovered', null, {})
      emit('step.resumed', key, { reuse_tool: !!tool, reuse_llm: true })
      emit('commit.started', key, { attempt: 2 })
      now++
    }
    return { step, start, end: now, payload: { agent, label, tier, model, cached, output, tool_result } }
  }

  // A computed receipt is still in flight until its commit time. In particular,
  // it cannot evict a page while a parallel probe is preparing its input.
  const pending = new Set(spec.steps.filter((s) => !outputs.has(s.key)))
  const running: ReturnType<typeof startStep>[] = []
  while (pending.size || running.length) {
    const start = now
    const ready = [...pending].filter((s) => s.deps.every((key) => outputs.has(key)))
    for (const step of ready.sort((a, b) => b.priority - a.priority)) {
      running.push(startStep(step, start))
      pending.delete(step)
    }
    if (!running.length) throw new Error('步骤依赖无法满足')
    running.sort((a, b) => a.end - b.end)
    now = running[0].end
    while (running[0]?.end === now) {
      const { step, start, payload } = running.shift()!
      outputs.set(step.key, payload.output)
      memory.put(step, payload.output)
      transitions(step.key)
      emit('step.completed', step.key, payload, now - start)
    }
  }
  emit('run.completed', null, { steps: outputs.size })
  return {
    ...branch,
    run_id,
    created_ms,
    updated_ms: now,
    status: 'completed',
    scenario: parent.scenario,
    head_seq: events.length,
    head_hash: '',
    spec,
    events,
    ...projectState(events, created_ms),
  }
}
