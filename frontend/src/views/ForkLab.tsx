import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import {
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  Download,
  GitBranch,
  GitFork,
  GitMerge,
  GitPullRequest,
  History,
  LoaderCircle,
  RotateCcw,
  Settings2,
} from 'lucide-react'
import { downloadJSON, readTrace, recording, startFork } from '../data'
import { duration, faultText, integer, money, statusText, tokens } from '../format'
import { go, useTrace } from '../hooks'
import { charge, finalOutput, finalStatus, outputOf, safeCheckpoint, spanDuration } from '../traceUtils'
import { RunButton } from '../components/Session'
import { projectFork } from '../sim/fork'
import { diffText } from '../diff'
import type { Fault, ForkRequest, Mode, Step, Trace } from '../types'
import './fork.css'

interface Props {
  mode: Mode
  trace: Trace
  step: string
  onPick: () => void
}
type Source = 'recorded' | 'projection' | 'live'
const sourceLabels: Record<Source, string> = {
  recorded: '后端实跑录制',
  projection: '浏览器推演',
  live: '本机执行',
}

function PathList({ trace, selected }: { trace: Trace; selected: Step }) {
  return (
    <aside className="panel fork-history">
      <header className="panel-head">
        <h2 className="panel-title">
          <History />
          输入检查点
        </h2>
        <span className="tag">
          {trace.spec.steps.filter((s) => safeCheckpoint(trace, s.key)).length}
        </span>
      </header>
      <div className="fork-history-buttons">
        {trace.spec.steps.map((item, i) => {
          const state = trace.state.steps[item.key]
          const active = selected.key === item.key
          const safe = safeCheckpoint(trace, item.key)
          return (
            <button
              type="button"
              key={item.key}
              aria-pressed={active}
              onClick={() => go('fork', trace.run_id, item.key)}
              disabled={!safe}
              title={
                state?.start && !safe
                  ? '此处会重新执行外部写操作'
                  : state?.start
                    ? 'CP #' + state.start
                    : state?.completed
                      ? '继承的步骤没有独立检查点'
                      : '此步骤尚未调度'
              }
            >
              <span className="fork-number">{String(i + 1).padStart(2, '0')}</span>
              <span className="fork-step-label">
                <b>{item.label}</b>
                <small>
                  {state?.start ? '#' + state.start : state?.completed ? '继承' : '未开始'} ·{' '}
                  {item.agent}
                </small>
              </span>
              <small>{state?.start ? duration(spanDuration(trace, item.key)) : '—'}</small>
            </button>
          )
        })}
      </div>
      <label className="fork-history-mobile">
        <select
          className="control"
          aria-label="选择检查点"
          value={selected.key}
          onChange={(e) => go('fork', trace.run_id, e.target.value)}
        >
          {trace.spec.steps.map((item) => (
            <option key={item.key} value={item.key} disabled={!safeCheckpoint(trace, item.key)}>
              {item.label} · #{trace.state.steps[item.key]?.start ?? '—'}
            </option>
          ))}
        </select>
      </label>
    </aside>
  )
}

function BranchHead({ letter, title, extra }: { letter: 'A' | 'B'; title: string; extra?: ReactNode }) {
  return (
    <div className={'branch-head branch-' + letter}>
      <span>
        <GitBranch size={17} />
        Branch {letter}
      </span>
      <b>{title}</b>
      {extra}
    </div>
  )
}

function Cost({ trace, cut = 0 }: { trace: Trace; cut?: number }) {
  const included = trace.events.filter((e) => e.seq_id >= cut)
  const count = included.reduce((sum, e) => sum + tokens(e), 0)
  const nano = included.reduce((sum, e) => sum + e.cost_nano, 0)
  const time = Math.max(0, trace.updated_ms - (included[0]?.at_ms ?? trace.created_ms))
  return (
    <div className="branch-cost">
      <div>
        <small>计费 Token</small>
        <strong>{integer(count)}</strong>
      </div>
      <div>
        <small>估算费用</small>
        <strong>{money(nano, 6)}</strong>
      </div>
      <div>
        <small>耗时</small>
        <strong>{duration(time)}</strong>
      </div>
    </div>
  )
}

function Diff({ value }: { value: { changed: boolean; text: string }[] }) {
  return (
    <p className="diff-text">
      {value.map((piece, i) => (piece.changed ? <mark key={i}>{piece.text}</mark> : piece.text))}
    </p>
  )
}

function RowDetails({ a, b, step }: { a: Trace; b: Trace; step: Step }) {
  const [visible, setVisible] = useState(false)
  const inherited = Boolean(b.state.steps[step.key]?.completed && !b.state.steps[step.key]?.start)
  const outA = outputOf(a, step.key) || '未完成'
  const outB = outputOf(b, step.key) || '未完成'
  const diff = useMemo(() => (visible ? diffText(outA, outB) : null), [visible, outA, outB])
  return (
    <div className="compare-row">
      <button type="button" onClick={() => setVisible(!visible)} aria-expanded={visible}>
        <span>
          <ChevronDown size={14} />
          {step.label}
        </span>
        {[a, b].map((t) => {
          const usage = charge(t, step.key)
          return (
            <span className="step-cost" key={t.run_id}>
              <b>{integer(usage.tokens)} tok</b>
              <small>{duration(spanDuration(t, step.key))}</small>
            </span>
          )
        })}
        <span className={'tag ' + (inherited ? '' : outA === outB ? 'mint' : 'violet')}>
          {inherited ? '继承' : outA === outB ? '相同' : '有变化'}
        </span>
      </button>
      {diff && (
        <div className="two-branches">
          <div className="branch-A">
            <Diff value={diff.before} />
          </div>
          <div className="branch-B">
            <Diff value={diff.after} />
          </div>
        </div>
      )}
    </div>
  )
}

function Comparison({ a, b, source, edit }: { a: Trace; b: Trace; source: Source; edit: () => void }) {
  const [suffix, setSuffix] = useState(true)
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    window.scrollTo({ top: 0 })
    heading.current?.focus({ preventScroll: true })
  }, [])
  const fallback = (t: Trace) => finalOutput(t) || '未生成最终输出 · ' + statusText[t.status]
  const diff = useMemo(() => diffText(fallback(a), fallback(b)), [a, b])
  return (
    <div className="stack">
      <section className="panel compare">
        <header className="panel-head">
          <h2 className="panel-title" ref={heading} tabIndex={-1}>
            <GitMerge />
            分支对比
            <span className={'tag ' + (source === 'projection' ? 'amber' : 'mint')}>
              {sourceLabels[source]}
            </span>
          </h2>
          <button type="button" className="btn compact" onClick={edit}>
            <Settings2 />
            修改参数
          </button>
        </header>
        <div className="cost-toggle">
          <span>高亮标记最终输出中的差异</span>
          <div className="segmented">
            <button aria-pressed={suffix} onClick={() => setSuffix(true)}>
              从检查点起
            </button>
            <button aria-pressed={!suffix} onClick={() => setSuffix(false)}>
              整条分支
            </button>
          </div>
        </div>
        <div className="two-branches">
          <div className="branch-A">
            <BranchHead letter="A" title="原始执行" />
            <Cost trace={a} cut={suffix ? (b.fork_seq ?? 0) : 0} />
            <Diff value={diff.before} />
          </div>
          <div className="branch-B">
            <BranchHead letter="B" title={statusText[b.status]} />
            <Cost trace={b} />
            <Diff value={diff.after} />
          </div>
        </div>
        <div className="compare-note">
          <p className="below">
            {suffix
              ? 'A 只统计检查点之后的事件，B 只计本次新增执行。'
              : 'A 包括全部历史费用，B 的继承步骤不产生新费用。'}
            {source === 'projection'
              ? '浏览器按录制的上下文、模拟延迟中值和故障参数估算，不含实际排队。'
              : ''}
          </p>
          <button
            className="icon-btn"
            onClick={() =>
              downloadJSON({ source, original: a, branch: b }, 'fork-' + a.run_id.slice(0, 8) + '.json')
            }
            title="导出分支对比"
            aria-label="导出分支对比"
          >
            <Download />
          </button>
        </div>
      </section>
      <section className="panel compare-table">
        <div className="panel-head">
          <h2 className="panel-title">逐步差异</h2>
          <button className="text-link" onClick={() => go('trace', a.run_id, b.fork_step ?? undefined)}>
            查看原轨迹 <ArrowRight size={14} />
          </button>
        </div>
        <div className="compare-columns">
          <span>步骤</span>
          <span>Branch A</span>
          <span>Branch B</span>
          <span>输出</span>
        </div>
        {a.spec.steps.map((s) => (
          <RowDetails key={s.key} step={s} a={a} b={b} />
        ))}
      </section>
    </div>
  )
}

function OriginalValue({ title, text }: { title: string; text: string }) {
  return (
    <div className="original-field">
      <small>{title}</small>
      {text.length > 360 || text.split('\n').length > 10 ? (
        <p className="long-original" role="region" tabIndex={0} aria-label={title}>
          {text}
        </p>
      ) : (
        <p>{text}</p>
      )}
    </div>
  )
}

function Editor({ trace, step, mode }: { trace: Trace; step: Step; mode: Mode }) {
  const preset = mode === 'replay' ? recording.branches[trace.run_id] : undefined
  const sample = preset?.request.step === step.key ? preset.request : undefined
  const cp = trace.state.steps[step.key].start!
  const inherited = trace.events.filter(
    (e) => e.seq_id < cp && ['step.completed', 'step.inherited'].includes(e.kind),
  ).length
  const originalTool =
    trace.events.find((e) => e.seq_id === trace.state.steps[step.key].tool)?.payload.output ??
    step.evidence
  const oldModel = trace.events.find((e) => e.seq_id === trace.state.steps[step.key].llm)?.payload.tier
  const [prompt, setPrompt] = useState(sample?.prompt ?? step.prompt)
  const [tier, setTier] = useState<ForkRequest['tier']>(sample?.tier ?? step.tier ?? 'auto')
  const [fault, setFault] = useState<Fault | ''>(sample?.fault ?? '')
  const [override, setOverride] = useState(false)
  const [tool, setTool] = useState(originalTool)
  const [running, setRunning] = useState(false)
  const [result, setResult] = useState<Trace>()
  const submit = useRef<HTMLButtonElement>(null)
  const restoreFocus = useRef(false)
  useEffect(() => {
    if (!result && restoreFocus.current) {
      submit.current?.focus()
      restoreFocus.current = false
    }
  }, [result])
  const [liveId, setLiveId] = useState('')
  const [error, setError] = useState('')
  const live = useTrace('live', liveId)
  const exact = Boolean(
    sample &&
    sample.prompt === prompt.trim() &&
    sample.tier === tier &&
    sample.fault === fault &&
    !override,
  )
  const source: Source = mode === 'live' ? 'live' : exact ? 'recorded' : 'projection'
  useEffect(() => {
    if (live.trace && finalStatus(live.trace)) {
      setResult(live.trace)
      setRunning(false)
    }
    if (live.error) {
      setRunning(false)
      setError(live.error)
    }
  }, [live.trace, live.error])
  function reset(template?: ForkRequest) {
    setPrompt(template?.prompt ?? step.prompt)
    setTier(template?.tier ?? step.tier ?? 'auto')
    setFault(template?.fault ?? '')
    setOverride(false)
    setTool(originalTool)
    setError('')
  }
  async function run() {
    if (!prompt.trim() || running) return
    setRunning(true)
    setError('')
    try {
      const req: ForkRequest = { step: step.key, prompt: prompt.trim(), tier }
      if (override) req.tool_result = tool
      if (fault) req.fault = fault
      if (mode === 'live') {
        const response = await startFork(trace.run_id, req)
        setLiveId(response.run_id)
      } else {
        const branch = exact && preset ? await readTrace(preset.run_id) : projectFork(trace, req)
        setResult(branch)
        setRunning(false)
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : '分叉失败')
      setRunning(false)
    }
  }
  if (result)
    return (
      <Comparison
        a={trace}
        b={result}
        source={source}
        edit={() => {
          restoreFocus.current = true
          setLiveId('')
          setResult(undefined)
        }}
      />
    )
  return (
    <section className="panel fork-editor">
      <div className="fork-cut">
        <div className="cut-icon">
          <GitFork />
        </div>
        <div>
          <h2>
            {step.label} <span className="tag">CP #{cp}</span>
          </h2>
          <p>复用已完成的 {inherited} 步，从此处执行分支 B。在途节点将重新调度。</p>
        </div>
      </div>
      <div className="two-branches">
        <div className="branch-A">
          <BranchHead letter="A" title="原始执行" />
          <div className="fork-input">
            <OriginalValue title="原始指令" text={step.prompt} />
            <div className="original-field">
              <small>模型档位</small>
              <p>
                <span className={'tag ' + (oldModel === 'strong' ? 'violet' : 'mint')}>
                  {oldModel === 'strong' ? 'Strong' : oldModel === 'fast' ? 'Fast' : '未调用'}
                </span>
              </p>
            </div>
            {step.tool && (
              <OriginalValue title={'工具返回 · ' + step.tool} text={originalTool || '无'} />
            )}
            <OriginalValue title="步骤输出" text={outputOf(trace, step.key) ?? '步骤未完成'} />
          </div>
        </div>
        <div className="branch-B">
          <BranchHead
            letter="B"
            title="分叉参数"
            extra={
              <button
                title="恢复原始参数"
                className="text-link ml-auto"
                disabled={running}
                onClick={() => reset()}
              >
                <RotateCcw size={13} />
                还原
              </button>
            }
          />
          <form
            className="fork-input"
            onSubmit={(e) => {
              e.preventDefault()
              void run()
            }}
          >
            <label className="field">
              <span>修改指令</span>
              <textarea
                aria-label="分叉指令"
                disabled={running}
                className="control"
                rows={3}
                maxLength={4096}
                required
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
              />
            </label>
            <div className="field">
              <span>模型档位</span>
              <div className="segmented">
                {(['auto', 'fast', 'strong'] as const).map((choice, i) => (
                  <button
                    key={choice}
                    type="button"
                    disabled={running}
                    aria-pressed={tier === choice}
                    onClick={() => setTier(choice)}
                  >
                    {['自动', 'Fast', 'Strong'][i]}
                  </button>
                ))}
              </div>
            </div>
            <label className="field">
              <span>注入一次故障</span>
              <select
                className="control"
                value={fault}
                disabled={running}
                onChange={(e) => setFault(e.target.value as Fault | '')}
              >
                <option value="">不注入</option>
                {Object.entries(faultText)
                  .filter(([k]) => k !== 'tool_crash' || step.tool)
                  .map(([k, label]) => (
                    <option value={k} key={k}>
                      {label}
                    </option>
                  ))}
              </select>
            </label>
            {step.tool && (
              <label className="toggle">
                <input
                  type="checkbox"
                  checked={override}
                  disabled={running}
                  onChange={(e) => setOverride(e.target.checked)}
                />
                覆盖工具返回
              </label>
            )}
            {step.tool && override && (
              <textarea
                className="control"
                rows={3}
                aria-label="新工具返回"
                disabled={running}
                maxLength={4096}
                value={tool}
                onChange={(e) => setTool(e.target.value)}
              />
            )}
            {error && (
              <div role="alert" className="problem">
                {error}
              </div>
            )}
            <button
              ref={submit}
              className="btn primary"
              type="submit"
              disabled={!prompt.trim() || running}
            >
              {running ? (
                <>
                  <LoaderCircle className="spin" />
                  {live.reconnecting ? '正在重新连接' : '正在执行'}{' '}
                  {!live.reconnecting && live.trace?.status === 'running'
                    ? '· ' +
                      Object.values(live.trace.state.steps).filter((s) => s.completed).length +
                      ' 步已完成'
                    : ''}
                </>
              ) : (
                <>
                  <GitPullRequest />
                  创建分支 B
                </>
              )}
            </button>
            <div className="fork-origin">
              <span className={'tag ' + (source === 'projection' ? 'amber' : 'mint')}>
                {sourceLabels[source]}
              </span>
              {sample && !exact && (
                <button
                  className="text-link"
                  type="button"
                  disabled={running}
                  onClick={() => reset(sample)}
                >
                  载入录制参数
                </button>
              )}
              {source === 'projection' && <p>自定义分支在浏览器估算，耗时与费用仅作演示。</p>}
              {exact && <p>与已录制的参数一致，载入实际执行结果。</p>}
              {source === 'live' && <p>将使用本机当前配置的模型池执行新任务。</p>}
            </div>
          </form>
        </div>
      </div>
    </section>
  )
}

export function ForkLab({ mode, trace, step, onPick }: Props) {
  const available = trace.spec.steps.filter((s) => safeCheckpoint(trace, s.key))
  const selected = available.find((s) => s.key === step) ?? available.at(-1)
  return (
    <>
      <header className="title-row">
        <div className="page-title">
          <h1>时间旅行</h1>
          <span className="kicker">Time travel</span>
        </div>
        <div className="actions">
          <button className="btn ghost" onClick={() => go('trace', trace.run_id, step)}>
            <ArrowLeft />
            原始轨迹
          </button>
          <RunButton run={trace} open={onPick} />
        </div>
      </header>
      {!selected || !finalStatus(trace) ? (
        <div className="panel empty">
          <GitFork />
          <strong>暂无可用的输入检查点</strong>
          <p>
            {trace.spec.steps.some((s) => s.side_effect)
              ? '仅允许从全部外部写操作已完成的检查点分叉。待裁决任务须先核实回执。'
              : '任务结束后即可选择已调度的步骤。'}
          </p>
          <button className="btn" onClick={onPick}>
            切换任务
          </button>
        </div>
      ) : (
        <div className="fork-layout">
          <PathList trace={trace} selected={selected} />
          <Editor key={selected.key} trace={trace} step={selected} mode={mode} />
        </div>
      )}
    </>
  )
}
