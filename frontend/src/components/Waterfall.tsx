import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { CSSProperties, FocusEvent, KeyboardEvent, PointerEvent as ReactPointerEvent } from 'react'
import { createPortal } from 'react-dom'
import {
  ChartNoAxesGantt,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  GitFork,
  Maximize,
  Minus,
  Plus,
  RotateCcw,
  RotateCw,
  TriangleAlert,
  Zap,
} from 'lucide-react'
import type { Fault, JournalEvent, Span, Trace } from '../types'
import { duration, faultText, integer } from '../format'
import './Waterfall.css'

interface Props {
  trace: Trace
  selected: string
  onSelect: (step: string, seq?: number) => void
}

const flags = {
  'retry.scheduled': { title: '重试', icon: RotateCw, tone: 'retry' },
  'run.crashed': { title: '崩溃', icon: TriangleAlert, tone: 'error' },
  'run.recovered': { title: '恢复', icon: RotateCcw, tone: 'resumed' },
  'cache.hit': { title: '缓存命中', icon: Zap, tone: 'cache' },
  'step.inherited': { title: '继承', icon: GitFork, tone: 'inherited' },
}
type Flag = keyof typeof flags
const states = { ok: '完成', error: '失败', cancelled: '取消', running: '运行中', inherited: '继承' }
const kinds = { step: '步骤', tool: '工具', llm: '模型', retry: '重试等待', cache: '并发合并等待' }
const end = (s: Span) => s.start_ms + s.duration_ms
const sequence = (s: Span) =>
  s.kind === 'retry' || s.kind === 'cache' ? s.start_seq : (s.end_seq ?? s.start_seq)
const reason = (fault?: string | null) => fault && (faultText[fault as Fault] ?? fault)
const offset = (ms: number) => (ms < 1000 ? ms + ' ms' : ms / 1000 + ' s')

function tone(s: Span) {
  if (s.status === 'inherited' || s.status === 'cancelled') return s.status
  if (s.status === 'error') return 'error'
  if (s.kind === 'retry' || s.kind === 'tool' || s.kind === 'cache') return s.kind
  if (s.kind === 'step' && s.attempt > 1) return 'resumed'
  if (s.cached) return 'cache'
  return s.tier ?? 'pending'
}

function buildTimeline(trace: Trace) {
  const lanes = trace.spec.steps.map((step) => ({
    step,
    parents: [] as Span[],
    details: [] as Span[],
    events: new Map<Flag, JournalEvent[]>(),
  }))
  const byKey = new Map(lanes.map((lane) => [lane.step.key, lane]))
  const children = new Map<string, Span[]>()
  let total = Math.max(0, trace.updated_ms - trace.created_ms)
  for (const s of trace.spans) {
    total = Math.max(total, end(s))
    const lane = byKey.get(s.step)
    if (!lane) continue
    if (s.kind === 'step') lane.parents.push(s)
    else if (s.parent_id) {
      if (!children.has(s.parent_id)) children.set(s.parent_id, [])
      children.get(s.parent_id)!.push(s)
    }
  }
  for (const { parents, details } of lanes) {
    for (const s of parents) {
      if (parents.length > 1) details.push(s)
      details.push(...(children.get(s.span_id) ?? []))
    }
  }

  // Run events have no step key. A recovery belongs to the preceding crash,
  // or to the first resumed step after an unrecorded process loss.
  let crashed: string | undefined
  for (const e of trace.events) {
    total = Math.max(total, e.at_ms - trace.created_ms)
    if (!Object.hasOwn(flags, e.kind)) continue
    let key = e.step
    if (e.kind === 'run.crashed') {
      crashed = typeof e.payload.step === 'string' ? e.payload.step : undefined
      key = crashed ?? key
    }
    if (e.kind === 'run.recovered') {
      key =
        crashed ??
        trace.events.find((v) => v.seq_id > e.seq_id && v.kind === 'step.resumed')?.step ??
        null
      crashed = undefined
    }
    const events = key && byKey.get(key)?.events
    if (!events) continue
    const kind = e.kind as Flag
    if (!events.has(kind)) events.set(kind, [])
    events.get(kind)!.push(e)
  }
  return { lanes, children, total }
}

function ruler(total: number, width: number) {
  if (total === 0) return [0]
  const target = total / Math.max(1, Math.floor(width / 78))
  const unit = 10 ** Math.floor(Math.log10(target))
  const every = Math.max(1, [1, 2, 5, 10].find((n) => n * unit >= target)! * unit)
  const ticks = [0]
  for (let ms = every; ms < total && ((total - ms) * width) / total > 82; ms += every) ticks.push(ms)
  return [...ticks, total]
}

interface Tip {
  x: number
  y: number
  below: boolean
  title: string
  lines: string[]
}

function spanLines(s: Span) {
  return [
    offset(s.start_ms) + ' → ' + offset(end(s)) + '  ·  ' + duration(s.duration_ms),
    [
      states[s.status],
      s.tier,
      s.cached && '缓存命中',
      reason(s.fault),
      s.tokens > 0 && integer(s.tokens) + ' tokens',
    ]
      .filter(Boolean)
      .join('  ·  '),
    'Span ' + s.span_id + '  ·  #' + sequence(s),
  ]
}

export function Waterfall(props: Props) {
  return <Timeline key={props.trace.run_id} {...props} />
}

function Timeline({ trace, selected, onSelect }: Props) {
  const { lanes, children, total } = useMemo(() => buildTimeline(trace), [trace])
  const [open, setOpen] = useState<string[]>([])
  const [zoom, setZoom] = useState(1)
  const [width, setWidth] = useState(800)
  const [tip, setTip] = useState<Tip>()
  const view = useRef<HTMLDivElement>(null)
  const scale = useRef<HTMLDivElement>(null)
  const anchor = useRef<number | null>(null)
  const drag = useRef<{ x: number; left: number; moved: boolean } | null>(null)
  const expandable = lanes.filter((lane) => lane.details.length).map((lane) => lane.step.key)
  const expanded = expandable.length > 0 && expandable.every((key) => open.includes(key))
  const ticks = ruler(total, width)
  const pct = (ms: number) => (100 * ms) / (total || 1) + '%'
  const focus = lanes.find((lane) => lane.step.key === selected)?.parents.at(-1)
  const center = focus ? (focus.start_ms + focus.duration_ms / 2) / (total || 1) : 0.5

  useLayoutEffect(() => {
    const track = scale.current!
    const observer = new ResizeObserver(() => setWidth(track.clientWidth))
    observer.observe(track)
    return () => observer.disconnect()
  }, [])

  useLayoutEffect(() => {
    const viewport = view.current!
    const size = scale.current!.clientWidth
    viewport.scrollLeft = (anchor.current ?? center) * size - size / (2 * zoom)
    anchor.current = null
    const current = viewport.querySelector<HTMLElement>('.wf-current')
    if (current) {
      const top = current.offsetTop - 32
      const bottom = current.offsetTop + current.offsetHeight - viewport.clientHeight
      if (top < viewport.scrollTop) viewport.scrollTop = top
      else if (bottom > viewport.scrollTop) viewport.scrollTop = bottom
    }
  }, [zoom, selected, center])

  useEffect(() => {
    const clear = () => setTip(undefined)
    window.addEventListener('scroll', clear, true)
    window.addEventListener('resize', clear)
    return () => {
      window.removeEventListener('scroll', clear, true)
      window.removeEventListener('resize', clear)
    }
  }, [])

  function magnify(value: number) {
    if (value < 1 || value > 16 || value === zoom) return
    if (zoom > 1) anchor.current = view.current!.scrollLeft / scale.current!.clientWidth + 0.5 / zoom
    setTip(undefined)
    setZoom(value)
  }

  function pan(e: ReactPointerEvent<HTMLDivElement>) {
    const from = drag.current
    if (!from || !e.buttons) return
    if (!from.moved && Math.abs(e.clientX - from.x) > 4) {
      from.moved = true
      e.currentTarget.setPointerCapture(e.pointerId)
      setTip(undefined)
    }
    if (from.moved) e.currentTarget.scrollLeft = from.left + from.x - e.clientX
  }

  function keyboard(e: KeyboardEvent<HTMLDivElement>) {
    if (e.metaKey || e.ctrlKey || e.altKey) return
    const viewport = e.currentTarget
    switch (e.key) {
      case 'Escape':
        setTip(undefined)
        break
      case '0':
        magnify(1)
        break
      case '+':
      case '=':
        magnify(zoom * 2)
        break
      case '-':
        magnify(zoom / 2)
        break
      case 'ArrowRight':
      case 'ArrowLeft':
        viewport.scrollLeft += ((e.key === 'ArrowLeft' ? -1 : 1) * viewport.clientWidth) / 4
        break
      case 'ArrowDown':
      case 'ArrowUp': {
        const labels = [...viewport.querySelectorAll<HTMLButtonElement>('.wf-name')]
        const index = labels.findIndex((label) => label.closest('.wf-row')?.contains(e.target as Node))
        const next = index < 0 ? 0 : index + (e.key === 'ArrowDown' ? 1 : -1)
        labels[next]?.focus()
        break
      }
      default:
        return
    }
    e.preventDefault()
  }

  function inspect(title: string, lines: string[]) {
    function show(button: HTMLButtonElement) {
      const rect = button.getBoundingClientRect()
      const below = rect.top < 156
      const half = Math.min(158, innerWidth / 2)
      const x = Math.max(half, Math.min(innerWidth - half, rect.left + rect.width / 2))
      setTip({ x, y: below ? rect.bottom + 6 : rect.top - 6, below, title, lines })
    }
    return {
      'aria-label': title,
      'aria-description': lines.join('，'),
      onPointerEnter: (e: ReactPointerEvent<HTMLButtonElement>) => {
        if (e.pointerType === 'mouse' && !e.buttons) show(e.currentTarget)
      },
      onPointerLeave: () => setTip(undefined),
      onFocus: (e: FocusEvent<HTMLButtonElement>) => {
        if (e.currentTarget.matches(':focus-visible')) show(e.currentTarget)
      },
      onBlur: () => setTip(undefined),
    }
  }

  function bar(s: Span, detail: boolean) {
    const title = kinds[s.kind] + ' · ' + s.name + (s.attempt > 1 ? ' #' + s.attempt : '')
    const nested = detail ? [] : (children.get(s.span_id) ?? [])
    return (
      <button
        key={s.span_id}
        type="button"
        className={'wf-block wf-' + tone(s) + ' wf-state-' + s.status}
        style={{ left: pct(s.start_ms), width: pct(s.duration_ms) }}
        {...inspect(title, spanLines(s))}
        onClick={() => onSelect(s.step, sequence(s))}
      >
        <span className="wf-strip">
          {s.duration_ms > 0 &&
            nested.map((child) => (
              <span
                key={child.span_id}
                className={'wf-slice wf-' + tone(child)}
                style={{
                  left: ((child.start_ms - s.start_ms) / s.duration_ms) * 100 + '%',
                  width: (child.duration_ms / s.duration_ms) * 100 + '%',
                }}
              />
            ))}
        </span>
      </button>
    )
  }

  function eventButton(key: string, kind: Flag, events: JournalEvent[]) {
    const e = events.at(-1)!
    const { icon: Icon, tone, title } = flags[kind]
    const count = events.length > 1 ? ' ×' + events.length : ''
    return (
      <button
        key={kind}
        type="button"
        className={'wf-flag wf-' + tone}
        {...inspect(title + count, [
          offset(e.at_ms - trace.created_ms) + '  ·  #' + e.seq_id,
          [e.kind, reason(e.payload.reason)].filter(Boolean).join('  ·  '),
        ])}
        onClick={() => onSelect(key, e.seq_id)}
      >
        <Icon size={14} aria-hidden="true" />
        {events.length > 1 && events.length}
      </button>
    )
  }

  const visibleFlags = (Object.keys(flags) as Flag[]).filter((kind) =>
    lanes.some((l) => l.events.has(kind)),
  )
  const statuses = new Set(trace.spans.map((s) => s.status))
  return (
    <section className="wf-root" aria-label="执行时间线">
      <div className="wf-head">
        <div className="wf-title">
          <ChartNoAxesGantt size={18} aria-hidden="true" />
          <h3>执行时间线</h3>
          <span>
            {trace.spans.length} spans · {duration(total)}
          </span>
        </div>
        <div className="wf-tools">
          <button
            type="button"
            className="wf-expand"
            disabled={!expandable.length}
            onClick={() => setOpen(expanded ? [] : expandable)}
          >
            {expanded ? <ChevronsDownUp size={15} /> : <ChevronsUpDown size={15} />}
            {expanded ? '全部收起' : '全部展开'}
          </button>
          <div className="wf-zoom">
            <button
              type="button"
              aria-label="缩小时间线"
              title="缩小 (-)"
              disabled={zoom === 1}
              onClick={() => magnify(zoom / 2)}
            >
              <Minus size={14} />
            </button>
            <span aria-live="polite">{zoom}×</span>
            <button
              type="button"
              aria-label="放大时间线"
              title="放大 (+)"
              disabled={zoom === 16}
              onClick={() => magnify(zoom * 2)}
            >
              <Plus size={14} />
            </button>
          </div>
          <button
            type="button"
            className="wf-fit"
            aria-label="适应宽度"
            title="适应宽度 (0)"
            disabled={zoom === 1}
            onClick={() => magnify(1)}
          >
            <Maximize size={14} />
          </button>
        </div>
      </div>
      <div
        ref={view}
        className={'wf-viewport' + (zoom > 1 ? ' wf-zoomed' : '')}
        role="region"
        tabIndex={0}
        aria-label="步骤耗时图，上下键浏览步骤，左右键平移，使用加减键缩放"
        onKeyDown={keyboard}
        onPointerDown={(e) => {
          drag.current = null
          if (
            zoom > 1 &&
            e.pointerType === 'mouse' &&
            e.button === 0 &&
            (e.target as Element).closest('.wf-track')
          ) {
            drag.current = { x: e.clientX, left: e.currentTarget.scrollLeft, moved: false }
          }
        }}
        onPointerMove={pan}
        onPointerCancel={() => {
          drag.current = null
        }}
        onClickCapture={(e) => {
          if (drag.current?.moved && e.detail > 0) e.stopPropagation()
          drag.current = null
          setTip(undefined)
        }}
      >
        <div className="wf-sheet" style={{ '--wf-grow': zoom - 1 } as CSSProperties}>
          <div className="wf-guides" aria-hidden="true">
            {ticks.map((ms) => (
              <i key={ms} style={{ left: pct(ms) }} />
            ))}
          </div>
          <div className="wf-row wf-axis">
            <div className="wf-left">步骤名称</div>
            <div ref={scale} className="wf-track">
              {ticks.map((ms) => (
                <span key={ms} style={{ left: pct(ms) }}>
                  {offset(ms)}
                </span>
              ))}
            </div>
            <div className="wf-time" title="各次执行耗时之和，不含中断空档">
              耗时
            </div>
          </div>
          {lanes.map(({ step, parents, events, details }, index) => {
            const key = step.key
            const isOpen = open.includes(key)
            const current = key === selected
            const active = parents.reduce((sum, s) => sum + s.duration_ms, 0)
            const last = parents.at(-1)
            const lines = [
              step.agent + '  ·  ' + key,
              last
                ? [
                    states[last.status],
                    '执行 ' + duration(active),
                    last.tier,
                    parents.length > 1 && parents.length + ' 次尝试',
                  ]
                    .filter(Boolean)
                    .join('  ·  ')
                : '未执行',
              step.deps.length ? '依赖 ' + step.deps.join('、') : '无前置依赖',
            ]
            return (
              <Fragment key={key}>
                <div className={'wf-row' + (current ? ' wf-current' : '')}>
                  <div className="wf-left">
                    {details.length ? (
                      <button
                        type="button"
                        className="wf-toggle"
                        aria-expanded={isOpen}
                        aria-label={(isOpen ? '收起' : '展开') + step.label + ' 的子 span'}
                        onClick={() => setOpen(isOpen ? open.filter((k) => k !== key) : [...open, key])}
                      >
                        <ChevronRight size={14} />
                      </button>
                    ) : (
                      <span className="wf-toggle" />
                    )}
                    <button
                      type="button"
                      className="wf-name"
                      aria-pressed={current}
                      {...inspect(step.label, lines)}
                      onClick={() => onSelect(key)}
                    >
                      <span className="wf-index">{String(index + 1).padStart(2, '0')}</span>
                      <span className="wf-label">{step.label}</span>
                    </button>
                    {events.size > 0 && (
                      <span className="wf-flags">
                        {[...events].map(([kind, list]) => eventButton(key, kind, list))}
                      </span>
                    )}
                  </div>
                  <div className="wf-track">
                    {parents.map((s, i) => (
                      <Fragment key={s.span_id}>
                        {i > 0 && (
                          <span
                            className="wf-gap"
                            style={{
                              left: pct(end(parents[i - 1])),
                              width: pct(s.start_ms - end(parents[i - 1])),
                            }}
                          />
                        )}
                        {bar(s, false)}
                      </Fragment>
                    ))}
                  </div>
                  <div className="wf-time">{last ? duration(active) : '—'}</div>
                </div>
                {isOpen &&
                  details.map((s) => (
                    <div className="wf-row wf-detail" key={s.span_id}>
                      <div className="wf-left">
                        <button
                          type="button"
                          className="wf-name"
                          {...inspect(kinds[s.kind] + ' · ' + s.name, spanLines(s))}
                          onClick={() => onSelect(key, sequence(s))}
                        >
                          <i className={'wf-dot wf-' + tone(s)} />
                          <span className="wf-label">
                            {s.kind === 'step'
                              ? '第 ' + s.attempt + ' 次执行'
                              : kinds[s.kind] + ' · ' + s.name + (s.attempt > 1 ? ' #' + s.attempt : '')}
                          </span>
                        </button>
                      </div>
                      <div className="wf-track">{bar(s, true)}</div>
                      <div className="wf-time">{duration(s.duration_ms)}</div>
                    </div>
                  ))}
              </Fragment>
            )
          })}
        </div>
      </div>
      <div className="wf-key">
        <span>
          <i className="wf-dot wf-fast" />
          快速模型
        </span>
        <span>
          <i className="wf-dot wf-strong" />
          强模型
        </span>
        <span>
          <i className="wf-dot wf-tool" />
          工具
        </span>
        {statuses.has('error') && (
          <span>
            <i className="wf-dot wf-error" />
            失败
          </span>
        )}
        {statuses.has('running') && (
          <span>
            <i className="wf-dot wf-fast wf-striped" />
            运行中
          </span>
        )}
        {statuses.has('cancelled') && (
          <span>
            <i className="wf-dot wf-cancelled wf-striped" />
            取消
          </span>
        )}
        {visibleFlags.map((kind) => {
          const { title, icon: Icon, tone } = flags[kind]
          return (
            <span key={kind} className={'wf-' + tone}>
              <Icon size={13} />
              {title}
            </span>
          )
        })}
        {zoom > 1 && <span className="wf-hint">横向拖动或滚动</span>}
      </div>
      {tip &&
        createPortal(
          <div
            role="tooltip"
            className={'wf-tip' + (tip.below ? ' wf-below' : '')}
            style={{ left: tip.x, top: tip.y }}
          >
            <strong>{tip.title}</strong>
            {tip.lines.map((line, i) => (
              <span key={i}>{line}</span>
            ))}
          </div>,
          document.body,
        )}
    </section>
  )
}
