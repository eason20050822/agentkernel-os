import type { JournalEvent, Trace } from './types'

export const finalStatus = (trace: Trace) => ['completed', 'failed', 'cancelled'].includes(trace.status)
// Mirror EventStore.fork. The snapshot immediately before this start must
// already contain every write, including independent in-flight siblings.
export function safeCheckpoint(trace: Trace, step: string): boolean {
  const start = trace.state.steps[step]?.start
  if (!start) return false
  return trace.spec.steps.every((node) => {
    if (!node.side_effect) return true
    const done = trace.state.steps[node.key]?.completed
    return done !== undefined && done < start
  })
}
export const spanDuration = (trace: Trace, step: string) =>
  trace.spans
    .filter((s) => s.kind === 'step' && s.step === step)
    .reduce((sum, s) => sum + s.duration_ms, 0)
export const outputOf = (trace: Trace, step: string) =>
  trace.events.find(
    (e) => e.step === step && (e.kind === 'step.completed' || e.kind === 'step.inherited'),
  )?.payload.output
export const finalOutput = (trace: Trace) => {
  const deps = new Set(trace.spec.steps.flatMap((step) => step.deps))
  return trace.spec.steps
    .filter((step) => !deps.has(step.key))
    .map((step) => outputOf(trace, step.key))
    .filter(Boolean)
    .join('\n')
}
export function eventStep(trace: Trace, e?: JournalEvent) {
  if (!e) return ''
  if (e.step) return e.step
  if (typeof e.payload.step === 'string') return e.payload.step
  return trace.events.findLast((x) => x.step && x.seq_id <= e.seq_id)?.step ?? ''
}
export const charge = (trace: Trace, key: string) =>
  trace.events.reduce(
    (v, e) => {
      if (e.step === key) {
        v.cost_nano += e.cost_nano
        v.tokens += e.input_tokens + e.output_tokens
      }
      return v
    },
    { cost_nano: 0, tokens: 0 },
  )
export const isIssue = (e: JournalEvent) =>
  /\.(failed|killed|crashed|recovered|resumed|open|suspended)$/.test(e.kind) ||
  ['retry.scheduled', 'AMBIGUOUS_SIDE_EFFECT'].includes(e.kind)

export function chromeTrace(trace: Trace) {
  const lane = new Map(trace.spec.steps.map((step, i) => [step.key, i + 1]))
  return {
    displayTimeUnit: 'ms',
    traceEvents: [
      ...trace.spec.steps.map((step) => ({
        ph: 'M',
        name: 'thread_name',
        pid: 1,
        tid: lane.get(step.key),
        args: { name: step.label },
      })),
      ...trace.spans.map((span) => ({
        ph: 'X',
        name: span.name,
        cat: span.kind,
        pid: 1,
        tid: lane.get(span.step),
        ts: Math.round(span.start_ms * 1000),
        dur: Math.round(span.duration_ms * 1000),
        args: {
          trace_id: span.trace_id,
          span_id: span.span_id,
          step: span.step,
          status: span.status,
          attempt: span.attempt,
          tokens: span.tokens,
          cost_nano: span.cost_nano,
          tier: span.tier,
          cached: span.cached,
          fault: span.fault,
        },
      })),
    ],
  }
}
