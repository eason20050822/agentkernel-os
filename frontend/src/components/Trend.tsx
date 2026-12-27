import { useId, useState, type PointerEvent } from 'react'
import { ChevronDown, Pause, Play, RotateCcw } from 'lucide-react'
import { integer, timeOf } from '../format'
import type { Replay } from '../hooks'
import type { Mode, Sample, SchedulerInfo } from '../types'

type Point = [number, number]

/** Interpolate only between observed samples, with no overshoot at a local maximum. */
function path(points: Point[]) {
  return points
    .map(([x, y], i) => {
      if (!i) return 'M' + x + ' ' + y
      const [x0, y0] = points[i - 1]
      const width = (x - x0) / 2.5
      return 'C' + (x0 + width) + ' ' + y0 + ' ' + (x - width) + ' ' + y + ' ' + x + ' ' + y
    })
    .join('')
}

export function Spark({ values, color }: { values: number[]; color: string }) {
  const uid = useId().replaceAll(':', '')
  const sample = values.filter((_, i) => i % 2 === (values.length - 1) % 2)
  const low = Math.min(...values)
  const range = Math.max(0.000001, Math.max(...values) - low)
  const points: Point[] = sample.map((v, i) => [
    2 + (96 * i) / Math.max(sample.length - 1, 1),
    34 - 28 * ((v - low) / range),
  ])
  if (points.length < 2) return null
  const d = path(points)
  return (
    <svg viewBox="0 0 102 39" className="spark" aria-hidden="true" preserveAspectRatio="none">
      <defs>
        <linearGradient id={uid} x1="0" y1="0" x2="0" y2="1">
          <stop stopColor={color} stopOpacity=".28" />
          <stop offset="1" stopColor={color} stopOpacity=".015" />
        </linearGradient>
      </defs>
      <path d={d + 'L98 39H2Z'} fill={'url(#' + uid + ')'} />
      <path
        d={d}
        stroke={color}
        strokeWidth="1.6"
        fill="none"
        vectorEffect="non-scaling-stroke"
        strokeLinejoin="round"
      />
      <circle cx={98} cy={points.at(-1)![1]} r="2.5" fill={color} />
    </svg>
  )
}

function frame(ms: number) {
  return (ms / 1000).toFixed(2) + 's'
}

function Transport({ time }: { time: Replay }) {
  return (
    <div className="transport">
      <button
        className="transport-play"
        type="button"
        onClick={time.toggle}
        aria-label={time.playing ? '暂停回放' : '播放回放'}
      >
        {time.playing ? <Pause size={14} fill="currentColor" /> : <Play size={14} fill="currentColor" />}
      </button>
      <button
        className="transport-reset"
        type="button"
        title="回到开始"
        aria-label="回到开始"
        onClick={() => time.seek(0)}
      >
        <RotateCcw size={15} />
      </button>
      <span className="mono transport-at">{frame(time.at)}</span>
      <input
        className="replay-slider"
        type="range"
        step="1"
        min="0"
        max={time.length}
        value={Math.round(time.at)}
        aria-label="回放进度"
        aria-valuetext={frame(time.at)}
        style={{
          background:
            'linear-gradient(to right,var(--mint) ' +
            (100 * time.at) / time.length +
            '%,#2d3c50 ' +
            (100 * time.at) / time.length +
            '%)',
        }}
        onChange={(e) => time.seek(Number(e.target.value))}
      />
      <span className="mono muted">{frame(time.length)}</span>
      <label className="speed-select">
        <select
          aria-label="回放速度"
          value={time.speed}
          onChange={(e) => time.setSpeed(Number(e.target.value))}
        >
          {[0.25, 0.5, 1, 2, 4].map((rate) => (
            <option key={rate} value={rate}>
              {rate}×
            </option>
          ))}
        </select>
        <ChevronDown size={12} />
      </label>
    </div>
  )
}

const W = 900,
  H = 215
const SCALE = [0, 0.25, 0.5, 0.75, 1]

export function Trend({
  mode,
  samples,
  time,
  scheduler,
}: {
  mode: Mode
  samples: Sample[]
  time: Replay
  scheduler: SchedulerInfo
}) {
  const [hover, setHover] = useState<number>()
  const [range, setRange] = useState(0)
  const [show, setShow] = useState([true, true])
  const live = mode === 'live'
  const base = samples[0].at_ms
  const end = samples.at(-1)!.at_ms - base
  const t = live ? end : time.at
  const length = Math.max(1, range === 0 ? end : Math.min(end, range))
  const start = Math.max(0, Math.min(t - length * 0.72, end - length))
  const current = samples[live ? samples.length - 1 : time.index]
  const visible = samples.filter((s) => s.at_ms - base >= start && s.at_ms - base <= start + length)
  const ceil = Math.max(400, Math.ceil(Math.max(1, ...visible.map((s) => s.tokens_per_s)) / 400) * 400)
  const norm = (s: Sample) => Math.max(0, Math.min(1, (s.at_ms - base - start) / length))
  const x = (s: Sample) => norm(s) * W
  const y = (v: number, max: number) => H * (1 - v / max)
  const metrics = [
    { key: 'tokens_per_s' as const, color: 'var(--mint)', title: '吞吐量', max: ceil, unit: 'tok/s' },
    {
      key: 'running' as const,
      color: 'var(--violet)',
      title: '并发槽位',
      max: scheduler.concurrency,
      unit: '槽',
    },
  ]
  const active =
    hover == null
      ? current
      : visible.reduce(
          (best, s) => (Math.abs(norm(s) - hover) < Math.abs(norm(best) - hover) ? s : best),
          current,
        )
  const cursor = x(active)
  const xRatio = (e: PointerEvent<HTMLDivElement>) => {
    const { left, width } = e.currentTarget.getBoundingClientRect()
    return Math.max(0, Math.min(1, (e.clientX - left) / width))
  }
  function toggle(index: number) {
    const next = [...show]
    next[index] = !next[index]
    if (next.every((value) => !value)) next[1 - index] = true
    setShow(next)
  }
  return (
    <section className="panel trend">
      <header className="panel-head">
        <h2 className="panel-title">调度负载</h2>
        <div className="segmented chart-period">
          {[0, 5000, 2000].map((ms) => (
            <button type="button" key={ms} onClick={() => setRange(ms)} aria-pressed={ms === range}>
              {ms ? ms / 1000 + 's' : live ? '近期' : '全程'}
            </button>
          ))}
        </div>
      </header>
      <div className="trend-legend">
        {metrics.map(({ key, title, color, unit }, i) => (
          <button
            key={key}
            type="button"
            aria-pressed={show[i]}
            style={{ color }}
            onClick={() => toggle(i)}
          >
            <i />
            <span>{title}</span>
            <b className="mono">{integer(active[key])}</b>
            <small>{unit}</small>
          </button>
        ))}
      </div>
      <div className="graph-wrap">
        <div
          className={'trend-plot' + (live ? '' : ' seekable')}
          onPointerMove={(e) => setHover(xRatio(e))}
          onPointerLeave={() => setHover(undefined)}
          onPointerUp={(e) => {
            if (!live) time.seek(start + xRatio(e) * length)
          }}
          role="img"
          aria-label={'吞吐量 ' + current.tokens_per_s + ' tok/s，运行中 ' + current.running + ' 个节点'}
        >
          {SCALE.map((f) => (
            <div key={f} className="trend-grid" style={{ bottom: f * 100 + '%' }}>
              <span>{integer(f * ceil)}</span>
              <span>{+(f * scheduler.concurrency).toFixed(1)}</span>
            </div>
          ))}
          <svg
            viewBox={'0 0 ' + W + ' ' + H}
            preserveAspectRatio="none"
            className="plot-lines"
            aria-hidden
          >
            <defs>
              <clipPath id="past">
                <rect x="0" y="-4" height={H + 8} width={x(current) + 1} />
              </clipPath>
              {metrics.map((m) => (
                <linearGradient key={m.key} id={'fill' + m.key} x1="0" x2="0" y1="0" y2="1">
                  <stop
                    offset="0"
                    stopColor={m.color}
                    stopOpacity={m.key === 'running' ? '.16' : '.35'}
                  />
                  <stop offset="1" stopColor={m.color} stopOpacity=".01" />
                </linearGradient>
              ))}
            </defs>
            {metrics.map(({ key, color, max }, i) => {
              if (!show[i] || visible.length < 2) return null
              const coords: Point[] = visible.map((s) => [x(s), y(s[key], max)])
              const d = path(coords)
              return (
                <g key={key}>
                  <path
                    d={d}
                    fill="none"
                    stroke={color}
                    opacity=".3"
                    strokeWidth="1.5"
                    strokeDasharray="4 5"
                    vectorEffect="non-scaling-stroke"
                  />
                  <g clipPath="url(#past)">
                    <path
                      d={d + 'L' + coords.at(-1)![0] + ' ' + H + 'H' + coords[0][0] + 'Z'}
                      fill={'url(#fill' + key + ')'}
                    />
                    <path
                      d={d}
                      stroke={color}
                      fill="none"
                      strokeWidth={i === 0 ? 2.2 : 1.8}
                      strokeLinejoin="round"
                      vectorEffect="non-scaling-stroke"
                    />
                  </g>
                </g>
              )
            })}
          </svg>
          <div className="plot-cursor" style={{ left: (cursor / W) * 100 + '%' }}>
            {metrics.map(
              ({ key, color, max }, i) =>
                show[i] && <i key={key} style={{ bottom: (100 * active[key]) / max + '%', color }} />,
            )}
            {hover != null && (
              <div className={'hover-card' + (hover > 0.58 ? ' left' : '')}>
                <b>{timeOf(active.at_ms, true)}</b>
                {metrics.map(({ key, color, title, unit }) => (
                  <div key={key}>
                    <span style={{ color }}>{title}</span> {integer(active[key])} {unit}
                  </div>
                ))}
                <div>就绪队列 {active.ready}</div>
              </div>
            )}
          </div>
          {SCALE.map((f) => (
            <span key={f} className="x-mark" style={{ left: f * 100 + '%' }}>
              {live
                ? timeOf(base + start + f * length)
                : +(Math.round((start + f * length) / 100) / 10).toFixed(1) + 's'}
            </span>
          ))}
        </div>
      </div>
      {!live ? (
        <Transport time={time} />
      ) : (
        <div className="trend-live chipline">
          <i className="dot ink-mint" />
          本机采样 <span className="mono ml-auto">{timeOf(current.at_ms, true)}</span>
        </div>
      )}
    </section>
  )
}
