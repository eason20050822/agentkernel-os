import { useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { KeyboardEvent, PointerEvent } from 'react'
import {
  ArrowRight,
  Ban,
  CircleCheck,
  CircleDashed,
  CircleX,
  GitFork,
  LoaderCircle,
  Maximize,
  Minus,
  Plus,
  Workflow,
} from 'lucide-react'
import { duration } from '../format'
import type { Span, Step, Trace } from '../types'
import './DagGraph.css'

interface Props {
  trace: Trace
  selected: string
  onSelect: (step: string, seq?: number) => void
}

const states = {
  ok: { text: '已完成', icon: CircleCheck },
  running: { text: '运行中', icon: LoaderCircle },
  inherited: { text: '已继承', icon: GitFork },
  error: { text: '失败', icon: CircleX },
  cancelled: { text: '已取消', icon: Ban },
  pending: { text: '未执行', icon: CircleDashed },
}
type State = Span['status'] | 'pending'
type Point = [number, number]
interface Vertex {
  step: Step
  index: number
  parents: Vertex[]
  children: Vertex[]
  rank: number
  row: number
  x: number
  y: number
}

// Rank by longest dependency path. The recorded step order need not be topological.
function topology(steps: Step[]) {
  const nodes: Vertex[] = steps.map((step, index) => ({
    step,
    index,
    parents: [],
    children: [],
    rank: -1,
    row: 0,
    x: 0,
    y: 0,
  }))
  const byKey = new Map(nodes.map((v) => [v.step.key, v]))
  for (const v of nodes) {
    for (const key of v.step.deps) {
      const parent = byKey.get(key)!
      parent.children.push(v)
      v.parents.push(parent)
    }
  }
  const layers: Vertex[][] = []
  const center = (v: Vertex) =>
    v.parents.reduce((total, p) => total + p.row, 0) / (v.parents.length || 1)
  for (;;) {
    const layer = nodes.filter((v) => v.rank < 0 && v.parents.every((p) => p.rank >= 0))
    if (!layer.length) break
    layer.sort((a, b) => center(a) - center(b))
    layer.forEach((v, i) => {
      v.rank = layers.length
      v.row = i
    })
    layers.push(layer)
  }
  return layers
}

function relatives(node: Vertex | undefined, direction: 'parents' | 'children') {
  const result = new Set(node?.[direction])
  for (const v of result) for (const other of v[direction]) result.add(other)
  return result
}

// Round an orthogonal route without overshooting a short segment at a port.
function wire(...points: Point[]) {
  const [x, y] = points[0]
  let path = 'M' + x + ',' + y
  for (let i = 1; i < points.length - 1; i++) {
    const [cx, cy] = points[i]
    const near = ([a, b]: Point) => {
      const f = Math.min(0.5, 10 / (Math.hypot(a - cx, b - cy) || 1))
      return [cx + (a - cx) * f, cy + (b - cy) * f]
    }
    path += ' L' + near(points[i - 1]) + ' Q' + [cx, cy] + ' ' + near(points[i + 1])
  }
  return path + ' L' + points.at(-1)
}

function curve(a: Point, b: Point, vertical: boolean) {
  const axis = vertical ? 1 : 0
  const mid = (a[axis] + b[axis]) / 2
  const c = [...a],
    d = [...b]
  c[axis] = d[axis] = mid
  return 'M' + a + ' C' + c + ' ' + d + ' ' + b
}

function layout(steps: Step[], available: number) {
  const layers = topology(steps)
  const nodes = layers.flat()
  const edges = nodes.flatMap((to) => to.parents.map((from) => ({ from, to })))
  const long = edges.filter((e) => e.to.rank > e.from.rank + 1)
  const pad = 22
  const mobile = available < 790
  const h = mobile ? 74 : 82
  const pitch = h + (mobile ? 34 : 24)
  let w: number, width: number, height: number
  let turn = layers.length
  const stacked = new Set<number>()
  const under = (a: Vertex, b: Vertex) =>
    (turn === layers.length || a.rank > turn) &&
    layers.slice(a.rank, b.rank + 1).every((layer) => layer.length === 1)

  if (mobile) {
    // A fork between individual steps can use a central feed and two return paths.
    // Keep dense bipartite layers in one row so no edge cuts through another node.
    layers.forEach((layer, i) => {
      if (
        layer.length > 2 &&
        layer.length <= 4 &&
        layers[i - 1]?.length === 1 &&
        layers[i + 1]?.length === 1 &&
        !long.some((e) => e.from.rank === i || e.to.rank === i)
      )
        stacked.add(i)
    })
    const side = 23 + Math.min(8, Math.max(0, long.length - 1)) * 6
    const columns = Math.max(2, ...layers.map((layer, i) => (stacked.has(i) ? 2 : layer.length)))
    w = Math.min(166, Math.max(120, Math.floor((available - 10 - 2 * side - 40) / 2)))
    width = 2 * side + columns * w + (columns - 1) * 40
    let y = pad + h / 2
    for (const layer of layers) {
      const count = stacked.has(layer[0].rank) ? 2 : layer.length
      for (const v of layer) {
        v.x = width / 2 + ((v.row % count) - (count - 1) / 2) * (w + 40)
        v.y = y + Math.floor(v.row / count) * pitch
      }
      y += Math.ceil(layer.length / count) * pitch
    }
    height = y - pitch + h / 2 + pad
  } else {
    // Fold a serial tail under the preceding ranks if a single row would crowd the text.
    const minimum = (count: number) => count * 122 + (count - 1) * 36 + pad * 2
    if (minimum(layers.length) > available) {
      for (let i = Math.floor(layers.length / 2); i < layers.length - 1; i++) {
        if (
          layers.slice(i).every((layer) => layer.length === 1) &&
          !long.some((e) => e.from.rank <= i && e.to.rank > i)
        ) {
          turn = i
          break
        }
      }
    }
    const columns = Math.max(1, Math.min(layers.length, turn + 1))
    const space = available - pad * 2
    w = Math.min(158, Math.max(122, Math.floor(space / (columns + 0.32 * (columns - 1)))))
    const gap = Math.min(82, Math.max(36, Math.floor((space - columns * w) / Math.max(1, columns - 1))))
    width = columns * w + (columns - 1) * gap + pad * 2
    const rows = Math.max(1, ...layers.map((layer) => layer.length))
    const topTracks = long.filter((e) => !under(e.from, e.to))
    const mid = pad + h / 2 + ((rows - 1) * pitch) / 2 + Math.min(10, topTracks.length) * 10
    const tailStart = 2 * turn - layers.length + 2
    const tailRows = Math.max(1, ...layers.slice(tailStart, turn + 1).map((layer) => layer.length))
    for (const v of nodes) {
      const back = v.rank > turn
      v.x = pad + w / 2 + (back ? 2 * turn + 1 - v.rank : v.rank) * (w + gap)
      v.y = mid + (back ? (tailRows + 1) / 2 : v.row - (layers[v.rank].length - 1) / 2) * pitch
    }
    height = Math.max(0, ...nodes.map((v) => v.y)) + h / 2 + pad
  }

  let topTrack = 0
  const routes = edges.map((edge) => {
    const { from: a, to: b } = edge
    const offset = (v: Vertex) =>
      (v.row - (layers[v.rank].length - 1) / 2) * Math.min(11, 44 / layers[v.rank].length)
    const skip = long.indexOf(edge)
    let path: string
    if (mobile) {
      const cx = width / 2
      const side = (v: Vertex) => (v.row % 2 ? 1 : -1)
      const outer = (v: Vertex) => v.x + (side(v) * w) / 2
      const track = (v: Vertex) => outer(v) + side(v) * (18 - 5 * Math.floor(v.row / 2))
      if (skip >= 0) {
        const x = width - 7 - (skip % 8) * 6
        const start = a.y + h / 2 + 12,
          end = b.y - h / 2 - 12
        path = wire(
          [a.x + 25, start - 12],
          [a.x + 25, start],
          [x, start],
          [x, end],
          [b.x + 25, end],
          [b.x + 25, end + 10],
        )
      } else if (stacked.has(b.rank)) {
        const x = cx + side(b) * (Math.floor(b.row / 2) ? 2 : 7)
        const top = a.y + h / 2
        path = wire([x, top], [x, b.y], [cx + side(b) * 18, b.y])
      } else if (stacked.has(a.rank)) {
        const x = track(a)
        const end = b.y - h / 2 - (a.row < 2 ? 14 : 21)
        const port = b.x + side(a) * (a.row < 2 ? 24 : 12)
        path = wire([outer(a), a.y], [x, a.y], [x, end], [port, end], [port, b.y - h / 2 - 2])
      } else {
        path = curve([a.x + offset(b) * 2, a.y + h / 2], [b.x + offset(a) * 2, b.y - h / 2 - 2], true)
      }
    } else if (skip >= 0) {
      const lane = (skip % 10) * 9
      if (under(a, b)) {
        const bottom = a.y + h / 2
        const y = bottom + 27 + lane
        height = Math.max(height, y + pad)
        path = wire([a.x, bottom], [a.x, y], [b.x, y], [b.x, bottom + 2])
      } else {
        const x = a.x + w / 2,
          end = b.x - w / 2
        const y = 12 + (topTrack++ % 10) * 9
        path = wire(
          [x, a.y - 22],
          [x + 14, a.y - 22],
          [x + 14, y],
          [end - 16, y],
          [end - 16, b.y - 22],
          [end - 2, b.y - 22],
        )
      }
    } else if (a.rank === turn) {
      path = wire([a.x, a.y + h / 2], [b.x, b.y - h / 2 - 2])
    } else {
      const dir = b.x > a.x ? 1 : -1
      path = curve(
        [a.x + (dir * w) / 2, a.y + offset(b)],
        [b.x - dir * (w / 2 + 2), b.y + offset(a)],
        false,
      )
    }
    return { ...edge, path }
  })
  return { nodes, routes, width, height, w, h }
}

function executions(spans: Span[]) {
  const steps = new Map<string, { last: Span; ms: number }>()
  for (const span of spans) {
    if (span.kind === 'step') {
      const previous = steps.get(span.step)
      steps.set(span.step, { last: span, ms: (previous?.ms ?? 0) + span.duration_ms })
    }
  }
  return steps
}

export function DagGraph({ trace, selected, onSelect }: Props) {
  const id = useId()
  const root = useRef<HTMLElement>(null)
  const view = useRef<HTMLDivElement>(null)
  const drag = useRef<{ x: number; y: number; moved: boolean } | null>(null)
  const [available, resize] = useState(1200)
  const [scale, setScale] = useState<number | null>(1)
  const scene = useMemo(() => layout(trace.spec.steps, available), [trace.spec.steps, available])
  const steps = useMemo(() => executions(trace.spans), [trace.spans])
  const { nodes, routes, width, height, w, h } = scene
  const current = nodes.find((v) => v.step.key === selected)
  const before = relatives(current, 'parents'),
    after = relatives(current, 'children')
  const state = (v: Vertex): State => steps.get(v.step.key)?.last.status ?? 'pending'
  const visible = new Set(nodes.map(state))
  const viewportHeight = Math.min(506, Math.max(250, height))
  const fit = Math.min(1, available / width, viewportHeight / height)
  const zoom = scale ?? fit
  const levels = [Math.min(fit, 0.5), 0.75, 1, 1.25, 1.5, 2, 2.5]
  const smaller = levels.findLast((n) => n < zoom - 0.001),
    larger = levels.find((n) => n > zoom + 0.001)

  useLayoutEffect(() => {
    const container = root.current!
    const measure = () => resize(container.clientWidth)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(container)
    return () => observer.disconnect()
  }, [])

  useLayoutEffect(() => {
    const viewport = view.current!
    const node = viewport.querySelector<HTMLButtonElement>('[aria-pressed=true]')
    if (!node) return
    const frame = viewport.getBoundingClientRect(),
      box = node.getBoundingClientRect()
    if (box.left < frame.left + 8 || box.right > frame.right - 8)
      viewport.scrollLeft += box.left + box.width / 2 - frame.left - frame.width / 2
    if (box.top < frame.top + 8 || box.bottom > frame.bottom - 8)
      viewport.scrollTop += box.top + box.height / 2 - frame.top - frame.height / 2
  }, [selected, zoom, available, trace.run_id])

  function pan(e: PointerEvent<HTMLDivElement>) {
    const start = drag.current
    if (!start || !e.buttons) return
    const el = e.currentTarget
    if (
      !start.moved &&
      Math.hypot(start.x - el.scrollLeft - e.clientX, start.y - el.scrollTop - e.clientY) > 4
    ) {
      start.moved = true
      el.setPointerCapture(e.pointerId)
    }
    if (start.moved) {
      el.scrollLeft = start.x - e.clientX
      el.scrollTop = start.y - e.clientY
    }
  }

  function keyboard(e: KeyboardEvent<HTMLDivElement>) {
    if (e.ctrlKey || e.metaKey || e.altKey) return
    const buttons = [...e.currentTarget.querySelectorAll<HTMLButtonElement>('.dg-node')]
    const v = nodes[buttons.indexOf(e.target as HTMLButtonElement)]
    switch (e.key) {
      case '+':
      case '=':
        if (larger) setScale(larger)
        break
      case '-':
        if (smaller) setScale(smaller)
        break
      case '0':
        setScale(null)
        break
      case 'Home':
        buttons[0]?.focus()
        break
      case 'End':
        buttons.at(-1)?.focus()
        break
      case 'ArrowLeft':
      case 'ArrowRight':
      case 'ArrowDown':
      case 'ArrowUp': {
        if (!v) {
          buttons[current ? nodes.indexOf(current) : 0]?.focus()
          break
        }
        const dx = Number(e.key === 'ArrowRight') - Number(e.key === 'ArrowLeft')
        const dy = Number(e.key === 'ArrowDown') - Number(e.key === 'ArrowUp')
        const distance = (u: Vertex) => {
          const x = u.x - v.x,
            y = u.y - v.y
          const forward = dx * x + dy * y
          return forward <= 0 ? Infinity : forward + 2 * Math.abs(dx * y - dy * x)
        }
        const next = nodes
          .filter((u) => isFinite(distance(u)))
          .sort((a, b) => distance(a) - distance(b))[0]
        if (next) buttons[nodes.indexOf(next)].focus()
        break
      }
      default:
        return
    }
    e.preventDefault()
  }

  const pannable = width * zoom > available || height * zoom > viewportHeight
  return (
    <section ref={root} className="dg-root" aria-label="步骤依赖图">
      <div className="dg-head">
        <div className="dg-title">
          <Workflow size={18} aria-hidden="true" />
          <h3>步骤依赖图</h3>
          <span>
            {nodes.length} 个步骤 · {routes.length} 条依赖
          </span>
        </div>
        <div className="dg-tools">
          <div className="dg-zoom">
            <button
              type="button"
              aria-label="缩小依赖图"
              title="缩小 (-)"
              disabled={!smaller}
              onClick={() => smaller && setScale(smaller)}
            >
              <Minus size={14} />
            </button>
            <button
              type="button"
              aria-label="恢复原始大小"
              title="恢复原始大小"
              onClick={() => setScale(1)}
            >
              {Math.round(zoom * 100)}%
            </button>
            <button
              type="button"
              aria-label="放大依赖图"
              title="放大 (+)"
              disabled={!larger}
              onClick={() => larger && setScale(larger)}
            >
              <Plus size={14} />
            </button>
          </div>
          <button
            type="button"
            className="dg-fit"
            aria-label="适应画布"
            title="适应画布 (0)"
            onClick={() => setScale(null)}
          >
            <Maximize size={14} />
          </button>
        </div>
      </div>
      <div
        ref={view}
        className={'dg-view' + (pannable ? ' dg-pan' : '')}
        style={{ height: viewportHeight + 2 }}
        role="region"
        aria-label="依赖图，方向键浏览步骤，回车选择，加减键缩放，数字 0 查看全图"
        tabIndex={0}
        onKeyDown={keyboard}
        onPointerDown={(e) => {
          drag.current = null
          if (pannable && e.pointerType === 'mouse' && e.button === 0) {
            drag.current = {
              x: e.clientX + e.currentTarget.scrollLeft,
              y: e.clientY + e.currentTarget.scrollTop,
              moved: false,
            }
          }
        }}
        onPointerMove={pan}
        onPointerCancel={() => {
          drag.current = null
        }}
        onClickCapture={(e) => {
          if (drag.current?.moved && e.detail > 0) e.stopPropagation()
          drag.current = null
        }}
      >
        <div className="dg-surface" style={{ width: width * zoom, height: height * zoom }}>
          <div
            className="dg-world"
            style={{ width, height, transform: 'translate(-50%, -50%) scale(' + zoom + ')' }}
          >
            <svg width={width} height={height} aria-hidden="true">
              <defs>
                {['up', 'down', 'other'].map((tone) => (
                  <marker
                    key={tone}
                    id={id + tone}
                    className={'dg-' + tone}
                    markerWidth="7"
                    markerHeight="8"
                    refX="7"
                    refY="4"
                    orient="auto"
                    markerUnits="userSpaceOnUse"
                  >
                    <path fill="var(--dg-link)" d="M0 0 7 4 0 8 1.5 4Z" />
                  </marker>
                ))}
              </defs>
              {routes.map(({ from, to, path }) => {
                const tone =
                  before.has(from) && (to === current || before.has(to))
                    ? 'up'
                    : after.has(to) && (from === current || after.has(from))
                      ? 'down'
                      : 'other'
                return (
                  <path
                    key={from.index + '-' + to.index}
                    d={path}
                    markerEnd={'url(#' + id + tone + ')'}
                    className={'dg-edge dg-' + tone + (state(to) === 'running' ? ' dg-flow' : '')}
                  />
                )
              })}
            </svg>
            {nodes.map((v) => {
              const { step } = v
              const execution = steps.get(step.key),
                last = execution?.last
              const status = state(v)
              const { text, icon: Icon } = states[status]
              const time = execution ? duration(execution.ms) : '—'
              const relation =
                v === current ? 'current' : before.has(v) ? 'up' : after.has(v) ? 'down' : 'other'
              const label = [
                step.label,
                step.agent,
                text,
                time,
                step.deps.length
                  ? '依赖 ' + v.parents.map((p) => p.step.label).join('、')
                  : '无前置依赖',
              ].join('，')
              return (
                <button
                  key={step.key}
                  type="button"
                  className={'dg-node dg-' + relation}
                  style={{ left: v.x - w / 2, top: v.y - h / 2, width: w, height: h }}
                  aria-pressed={v === current}
                  aria-label={label}
                  title={label}
                  onClick={() => onSelect(step.key, last?.end_seq ?? last?.start_seq)}
                >
                  <span className="dg-caption">
                    <span>{String(v.index + 1).padStart(2, '0')}</span>
                    <Icon className={'dg-' + status} size={14} aria-hidden="true" />
                  </span>
                  <strong>{step.label}</strong>
                  <span className="dg-detail">
                    <span>{step.agent}</span>
                    <span>{time}</span>
                  </span>
                </button>
              )
            })}
          </div>
        </div>
      </div>
      <div className="dg-legend">
        <span className="dg-up">
          <ArrowRight size={16} />
          上游依赖
        </span>
        <span className="dg-current">
          <i />
          当前步骤
        </span>
        <span className="dg-down">
          <ArrowRight size={16} />
          下游步骤
        </span>
        {Array.from(visible).map((key) => {
          const { text, icon: Icon } = states[key]
          return (
            <span key={key}>
              <Icon className={'dg-' + key} size={13} />
              {text}
            </span>
          )
        })}
        {pannable && <span className="dg-hint">拖动或滚动平移</span>}
      </div>
    </section>
  )
}
