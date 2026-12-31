import { useEffect, useRef, useState } from 'react'
import {
  ArrowUpRight,
  ChartNoAxesGantt,
  Check,
  ChevronRight,
  Copy,
  Download,
  GitFork,
  ListTree,
  Network,
  OctagonX,
  ScrollText,
} from 'lucide-react'
import { api, downloadJSON, github } from '../data'
import { duration, integer, money, statusText, timeOf, tokens } from '../format'
import { go } from '../hooks'
import {
  charge,
  chromeTrace,
  eventStep,
  finalOutput,
  finalStatus,
  isIssue,
  outputOf,
  safeCheckpoint,
} from '../traceUtils'
import { DagGraph } from '../components/DagGraph'
import { RunButton } from '../components/Session'
import { Waterfall } from '../components/Waterfall'
import { Modal } from '../components/Modal'
import type { JournalEvent, Mode, Trace } from '../types'
import './trace.css'

type Props = { mode: Mode; trace: Trace; step: string; seq: number; onPick: () => void }
function Journal({
  trace,
  selected,
  event,
  onSelect,
}: {
  trace: Trace
  selected: string
  event?: JournalEvent
  onSelect: (key: string, seq?: number) => void
}) {
  const [filter, setFilter] = useState('all')
  const logRef = useRef<HTMLDivElement>(null)
  const activeRef = useRef<HTMLButtonElement>(null)
  const show = (item: JournalEvent) =>
    filter === 'all' || (filter === 'step' ? eventStep(trace, item) === selected : isIssue(item))
  const filtered = trace.events.filter(show)
  useEffect(() => {
    const element = activeRef.current
    const scroller = logRef.current
    if (!scroller || !element) return
    const top = element.offsetTop
    if (
      top < scroller.scrollTop ||
      top + element.clientHeight > scroller.scrollTop + scroller.clientHeight
    )
      scroller.scrollTop = top - scroller.clientHeight * 0.38
  }, [event?.seq_id, filter])
  return (
    <div className="panel journal">
      <header className="panel-head">
        <h2 className="panel-title">
          <ScrollText />
          事件日志 <span className="tag">{filtered.length}</span>
        </h2>
        <div className="segmented">
          {[
            ['all', '全部'],
            ['step', '当前步骤'],
            ['issue', '异常'],
          ].map(([k, t]) => (
            <button type="button" key={k} onClick={() => setFilter(k)} aria-pressed={filter === k}>
              {t}
            </button>
          ))}
        </div>
      </header>
      <div className="journal-scroll" ref={logRef}>
        {filtered.map((e) => {
          const active = e.seq_id === event?.seq_id
          return (
            <button
              className="journal-row"
              key={e.seq_id}
              ref={active ? activeRef : undefined}
              aria-pressed={active}
              onClick={() => onSelect(eventStep(trace, e) || selected, e.seq_id)}
            >
              <span>#{e.seq_id}</span>
              <time>{timeOf(e.at_ms, true)}</time>
              <b className={isIssue(e) ? 'ink-amber' : e.kind.startsWith('memory') ? 'ink-violet' : ''}>
                {e.kind}
              </b>
              <span>{e.step ?? 'runtime'}</span>
              <ChevronRight size={14} />
            </button>
          )
        })}
        {!filtered.length && <p className="below py-8 text-center">没有匹配的事件</p>}
      </div>
    </div>
  )
}

function Inspector({
  trace,
  selected,
  event,
}: {
  trace: Trace
  selected: string
  event?: JournalEvent
}) {
  const node = trace.spec.steps.find((step) => step.key === selected)!
  const state = trace.state.steps[selected]
  const receipt = trace.events.find((e) => e.seq_id === state?.llm)
  const result = outputOf(trace, selected)
  const usage = charge(trace, selected)
  const tool = trace.events.find((e) => e.seq_id === state?.tool)
  return (
    <aside className="panel inspector">
      <header className="panel-head">
        <h2 className="panel-title">
          <ListTree />
          {node.label} <span className="tag">{node.key}</span>
        </h2>
        <button
          className="btn compact"
          disabled={!safeCheckpoint(trace, selected) || !finalStatus(trace)}
          onClick={() => go('fork', trace.run_id, selected)}
        >
          <GitFork />
          从此处分叉
        </button>
      </header>
      <div className="inspect-body">
        <div className="inspect-badges">
          {state?.start && <span className="tag mint">CP #{state.start}</span>}
          {receipt?.payload.tier && <span className="tag">{receipt.payload.tier}</span>}
          {receipt?.payload.cached && <span className="tag violet">缓存命中</span>}
          <span>{usage.tokens} tok</span>
          <span>{money(usage.cost_nano, 6)}</span>
        </div>
        <div className="inspect-pair">
          <small>指令</small>
          <p>{node.prompt}</p>
        </div>
        {tool && (
          <div className="inspect-pair">
            <small>工具返回</small>
            <p>{tool.payload.output}</p>
          </div>
        )}
        <div className="inspect-pair">
          <small>输出</small>
          <p>{result || '此步骤尚未提交输出。'}</p>
        </div>
        {event && (
          <details className="event-json" key={event.seq_id}>
            <summary>
              <ChevronRight size={14} />
              事件 #{event.seq_id} · {event.kind}
            </summary>
            <pre>{JSON.stringify(event, null, 2)}</pre>
          </details>
        )}
      </div>
    </aside>
  )
}

function ReviewQueue({ trace }: { trace: Trace }) {
  const held = trace.spec.steps.flatMap((step) => {
    const item = trace.state.steps[step.key]?.outbox
    return item?.phase === 'AMBIGUOUS_SIDE_EFFECT' ? [{ step, item }] : []
  })
  const stop = trace.state.stop_after_review?.terminal
  return (
    <section className="panel trace-review" aria-label="待裁决的外部操作">
      <header>
        <h2>{held.length} 项外部操作待核实</h2>
        <a
          className="text-link"
          href={github + '/blob/main/examples/README.md#outbox'}
          target="_blank"
          rel="noreferrer"
        >
          本机裁决步骤 <ArrowUpRight size={14} />
        </a>
      </header>
      <p role="status">
        下游已暂停。请先核对上游原始流水，再从本机队列读取最新代次并登记裁决。
        {stop && (
          <strong>
            {stop === 'run.cancelled' ? '已请求取消' : '任务已失败'}，确认回执后仍不会恢复运行。
          </strong>
        )}
      </p>
      <div className="review-items">
        {held.map(({ step, item }) => (
          <details key={step.key}>
            <summary>
              {step.label} · {step.key}
              <span>
                裁决代次{' '}
                {Number.isSafeInteger(item.fencing_token) ? '#' + item.fencing_token : '请在本机查阅'}
              </span>
            </summary>
            工具契约 <code>{item.policy}</code>
            操作键 <code>{item.idempotency_key}</code>
            请求摘要 <code>{item.request_hash}</code>
          </details>
        ))}
      </div>
    </section>
  )
}

export function TraceView({ mode, trace, step, seq, onPick }: Props) {
  const [map, setMap] = useState(false)
  const [exportOpen, setExport] = useState(false)
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState('')
  const stopped = finalStatus(trace)
  const held = trace.status === 'AMBIGUOUS_SIDE_EFFECT'
  const explicit = trace.events.find((e) => e.seq_id === seq)
  const fallback =
    eventStep(trace, explicit) ||
    trace.events.find((e) => e.kind === 'worker.killed')?.step ||
    trace.events.findLast((e) => e.step)?.step ||
    trace.spec.steps[0].key
  const selected = trace.spec.steps.some((s) => s.key === step) ? step : fallback
  const event =
    explicit ||
    trace.events.find((e) => e.step === selected && e.kind === 'worker.killed') ||
    trace.events.findLast((e) => e.step === selected)
  const complete = Object.values(trace.state.steps).filter((s) => s.completed).length
  const choose = (key: string, id?: number) => go('trace', trace.run_id, key, id)
  async function copy() {
    try {
      await navigator.clipboard.writeText(trace.run_id)
      setCopied(true)
      setTimeout(() => setCopied(false), 1400)
    } catch {
      setError('复制权限受限，可直接选中 ID 复制。')
    }
  }
  async function stop() {
    try {
      await api('/runs/' + encodeURIComponent(trace.run_id) + '/cancel', { method: 'POST' })
    } catch {
      setError('未能取消任务，请检查内核连接。')
    }
  }
  return (
    <>
      <header className="title-row">
        <div className="page-title">
          <h1>执行追踪</h1>
          <span className="kicker">Execution trace</span>
        </div>
        <div className="actions">
          <RunButton run={trace} open={onPick} />
          <button
            className="icon-btn"
            title="导出追踪"
            aria-label="导出追踪"
            onClick={() => setExport(true)}
          >
            <Download />
          </button>
          {held ? (
            <a className="btn" href="#/outbox?policy=non_idempotent">
              查看挂起示例
            </a>
          ) : stopped ? (
            <button
              className="btn primary"
              disabled={!trace.spec.steps.some((s) => safeCheckpoint(trace, s.key))}
              onClick={() =>
                go('fork', trace.run_id, safeCheckpoint(trace, selected) ? selected : undefined)
              }
            >
              <GitFork />
              时间旅行
            </button>
          ) : (
            mode === 'live' && (
              <button className="btn danger" onClick={stop}>
                <OctagonX />
                取消运行
              </button>
            )
          )}
        </div>
      </header>
      <div className="stack">
        {error && (
          <div role="alert" className="problem">
            {error}
          </div>
        )}
        {held && <ReviewQueue trace={trace} />}
        <section className="panel trace-summary">
          <div className="trace-identity">
            <span className={'tag ' + (trace.status === 'completed' ? 'mint' : 'amber')}>
              <i className="dot" />
              {statusText[trace.status]}
            </span>
            <button className="trace-copy" title={trace.run_id} onClick={copy} aria-label="复制运行 ID">
              {copied ? '已复制' : trace.run_id.slice(0, 10)}{' '}
              {copied ? <Check size={13} /> : <Copy size={13} />}
            </button>
          </div>
          <div className="trace-values">
            <div>
              <small>任务步骤</small>
              <b>
                {complete} / {trace.spec.steps.length}
              </b>
            </div>
            <div>
              <small>总耗时</small>
              <b>{duration(trace.updated_ms - trace.created_ms)}</b>
            </div>
            <div>
              <small>计费 Token</small>
              <b>{integer(tokens(trace.state))}</b>
            </div>
            <div>
              <small>估算费用</small>
              <b>{money(trace.state.cost_nano, 5)}</b>
            </div>
            <div>
              <small>恢复次数</small>
              <b>{trace.state.recoveries}</b>
            </div>
          </div>
          <div className="segmented">
            <button aria-pressed={!map} onClick={() => setMap(false)}>
              <ChartNoAxesGantt />
              火焰图
            </button>
            <button aria-pressed={map} onClick={() => setMap(true)}>
              <Network />
              DAG
            </button>
          </div>
        </section>
        <section className="panel">
          {map ? (
            <DagGraph trace={trace} selected={selected} onSelect={choose} />
          ) : (
            <Waterfall trace={trace} selected={selected} selectedSeq={seq} onSelect={choose} />
          )}
        </section>
        <div className="trace-bottom">
          <Journal trace={trace} selected={selected} event={event} onSelect={choose} />
          <Inspector trace={trace} selected={selected} event={event} />
        </div>
        {finalOutput(trace) && (
          <section className="panel trace-result">
            <h2 className="panel-title">最终输出</h2>
            <p>{finalOutput(trace)}</p>
          </section>
        )}
      </div>
      {exportOpen && (
        <Modal title="导出追踪" onClose={() => setExport(false)}>
          <div className="stack">
            <button
              className="choice"
              onClick={() => {
                downloadJSON(chromeTrace(trace), trace.run_id + '.trace.json')
                setExport(false)
              }}
            >
              <ChartNoAxesGantt />
              <span>
                <strong>Chrome Trace</strong>
                <small>在 Perfetto 中打开时间线。文件不包含指令和模型输出。</small>
              </span>
              <Download />
            </button>
            <button
              className="choice"
              onClick={() => {
                downloadJSON(trace, trace.run_id + '.json')
                setExport(false)
              }}
            >
              <ScrollText />
              <span>
                <strong>完整运行记录</strong>
                <small>含任务图、事件、工具返回和提示词。分享前请检查敏感内容。</small>
              </span>
              <Download />
            </button>
          </div>
        </Modal>
      )}
    </>
  )
}
