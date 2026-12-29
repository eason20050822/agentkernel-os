import { useState } from 'react'
import {
  ArrowUpRight,
  Check,
  ChevronRight,
  CircleDollarSign,
  Cpu,
  DatabaseZap,
  Gauge,
  HardDrive,
  Layers3,
  ListFilter,
  MemoryStick,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Search,
  Server,
  TerminalSquare,
  Zap,
} from 'lucide-react'
import type { ActivityEvent, Fleet, Mode, Sample } from '../types'
import { duration, integer, money, percent, timeOf } from '../format'
import { go, type Replay } from '../hooks'
import { Spark, Trend } from '../components/Trend'
import { Modal } from '../components/Modal'
import './overview.css'

function Kpis({ fleet, index }: { fleet: Fleet; index: number }) {
  const series = fleet.samples.slice(Math.max(0, index - 36), index + 1)
  const current = series.at(-1)!
  const scheduler = fleet.scheduler
  const saved = (s: Sample) => s.baseline_nano - s.cost_nano
  const hits = (s: Sample) => (s.llm_calls ? s.cache_hits / s.llm_calls : 0)
  const items = [
    {
      icon: Cpu,
      label: '并发槽位',
      value: current.running,
      unit: '/ ' + scheduler.concurrency,
      note: current.parked
        ? '就绪 ' + current.ready + ' · 等待缓存 ' + current.parked + ' · 活跃 ' + current.active_runs
        : '就绪队列 ' + current.ready + ' · 活跃任务 ' + current.active_runs,
      color: 'var(--mint)',
      values: series.map((s) => s.running),
    },
    {
      icon: Zap,
      label: 'Token 吞吐量',
      value: integer(current.tokens_per_s),
      unit: 'tok/s',
      note: '已计量 ' + integer(current.billable_tokens) + ' tokens',
      color: 'var(--blue)',
      values: series.map((s) => s.tokens_per_s),
    },
    {
      icon: DatabaseZap,
      label: '语义缓存命中率',
      value: percent(hits(current)),
      unit: '',
      note: '命中 ' + current.cache_hits + ' / ' + current.llm_calls + ' 次查询',
      color: 'var(--violet)',
      values: series.map(hits),
    },
    {
      icon: CircleDollarSign,
      label: '累计节省费用',
      value: money(saved(current)),
      unit: '',
      note:
        '较全量 Strong 节省 ' +
        percent(current.baseline_nano ? saved(current) / current.baseline_nano : 0),
      color: 'var(--amber)',
      values: series.map(saved),
    },
  ]
  return (
    <div className="kpi-grid">
      {items.map(({ icon: Icon, label, value, unit, note, color, values }) => (
        <article className="panel kpi" key={label}>
          <h2>
            <Icon size={16} style={{ color }} />
            {label}
          </h2>
          <div className="kpi-data">
            <div>
              <strong>{value}</strong>
              {unit && <span>{unit}</span>}
            </div>
            <Spark values={values} color={color} />
          </div>
          <p>{note}</p>
        </article>
      ))}
    </div>
  )
}

export function Segments({ ratio, count = 36 }: { ratio: number; count?: number }) {
  return (
    <span className="segments" aria-hidden>
      {Array.from({ length: count }, (_, i) => (
        <i key={i} className={i < Math.round(ratio * count) ? 'filled' : ''} />
      ))}
    </span>
  )
}

function MemoryCard({ sample }: { sample: Sample }) {
  const [show, setShow] = useState(false)
  const mem = sample.memory
  const pages = [
    {
      id: 'L1',
      title: '工作上下文',
      color: 'var(--mint)',
      icon: MemoryStick,
      fill: mem.l1_tokens / (mem.budget || 1),
      value: integer(mem.l1_tokens),
      max: integer(mem.budget),
      unit: 'tok',
    },
    {
      id: 'L2',
      title: '召回页池',
      color: 'var(--blue)',
      icon: Layers3,
      fill: mem.l2_tokens / (mem.l2_original_tokens || 1),
      value: integer(mem.l2_tokens),
      max: integer(mem.l2_original_tokens),
      unit: 'tok',
    },
    {
      id: 'L3',
      title: '冷归档',
      color: 'var(--violet)',
      icon: HardDrive,
      fill: mem.l3_pages / (sample.planned_steps || 1),
      value: integer(mem.l3_pages),
      max: integer(sample.planned_steps),
      unit: '页',
    },
  ]
  return (
    <section className="panel memory-panel">
      <div className="panel-head">
        <h2 className="panel-title">上下文虚拟内存</h2>
        <button className="text-link" onClick={() => setShow(true)}>
          分页详情 <ChevronRight size={14} />
        </button>
      </div>
      <div className="memory-layers">
        {pages.map(({ id, title, color, value, max, unit, fill, icon: Icon }) => (
          <div key={id} className="memory-layer" style={{ color }}>
            <div className="mem-label">
              <span>
                <Icon size={15} />
                {id}
              </span>{' '}
              <strong>{title}</strong>
              <div className="mem-quantity">
                <b>{value}</b> / {max} {unit}
              </div>
            </div>
            <Segments ratio={fill} />
          </div>
        ))}
      </div>
      <div className="mem-foot">
        <div>
          换出 <b>{integer(mem.swap_outs)}</b>
        </div>
        <i />
        <div>
          换入 <b>{integer(mem.swap_ins)}</b>
        </div>
        <i />
        <div>
          缺页 <b>{integer(mem.faults)}</b>
        </div>
      </div>
      {show && (
        <Modal title="分页与压缩" onClose={() => setShow(false)}>
          <div className="stack">
            <p>各层按已提交的任务快照汇总。点击回放进度可查看其他时刻的状态。</p>
            <p>
              <strong className="ink-mint">L1 · 工作上下文</strong>
              <br />
              当前 {mem.l1_pages} 页，计 {integer(mem.l1_tokens)} / {integer(mem.budget)}{' '}
              token。系统页始终驻留。此处的预算只约束工作窗，不包含新指令和工具输入。
            </p>
            <p>
              <strong>L2 · 召回页池</strong>
              <br />
              {mem.l2_pages} 个换出页的摘要占用 {integer(mem.l2_tokens)} token，原文共{' '}
              {integer(mem.l2_original_tokens)} token。压缩倍数{' '}
              {mem.l2_tokens ? (mem.l2_original_tokens / mem.l2_tokens).toFixed(2) + '×' : '—'}，驱逐了{' '}
              {mem.evictions} 页。
            </p>
            <p>
              <strong>L3 · 冷归档</strong>
              <br />
              已归档 {mem.l3_pages} 个步骤的原文，本批次已提交的任务共计划 {sample.planned_steps}{' '}
              步。此进度表示归档覆盖度，SQLite 没有预设页数上限。
            </p>
            <p>
              L1 命中 {mem.hits} 次，缺页 {mem.faults} 次，无匹配 {mem.misses} 次。换出计数包括直接送入
              L2 的页。
            </p>
            <div className="modal-foot">
              <button className="btn primary" onClick={() => go('chaos')}>
                对比三种置换策略 <ArrowUpRight />
              </button>
            </div>
          </div>
        </Modal>
      )}
    </section>
  )
}

const EVENTS: Record<string, [string, string]> = {
  'run.created': ['任务入队', 'blue'],
  'run.completed': ['任务完成', 'mint'],
  'run.failed': ['任务失败', 'red'],
  'run.crashed': ['进程中断', 'red'],
  'run.recovered': ['断点恢复', 'mint'],
  'run.cancelled': ['已取消', 'amber'],
  'tool.failed': ['工具异常', 'red'],
  'llm.failed': ['模型异常', 'amber'],
  'llm.completed': ['推理完成', 'blue'],
  'cache.hit': ['缓存命中', 'violet'],
  'cache.wait': ['并发合并', 'violet'],
  'memory.excerpt': ['证据摘录', 'blue'],
  'memory.swap_in': ['内存换入', 'violet'],
  'step.completed': ['步骤提交', 'mint'],
}
const isFault = (e: ActivityEvent) => /failed|crashed|recovered/.test(e.kind)

function EventFeed({ log, seq }: { log: ActivityEvent[]; seq: number }) {
  const [filter, select] = useState('all')
  const [limit, setLimit] = useState(60)
  const entries = log
    .filter(
      (e) =>
        e.seq_id <= seq &&
        (filter === 'all' || (filter === 'fault' ? isFault(e) : e.kind.startsWith(filter))),
    )
    .reverse()
  return (
    <section className="panel event-panel">
      <div className="panel-head">
        <h2 className="panel-title">
          <TerminalSquare />
          事件流 <span className="event-count">#{integer(seq)}</span>
        </h2>
        <label className="log-filter">
          <ListFilter size={14} />
          <select
            aria-label="筛选事件"
            value={filter}
            onChange={(e) => {
              select(e.target.value)
              setLimit(60)
            }}
          >
            <option value="all">全部事件</option>
            <option value="fault">故障恢复</option>
            <option value="memory.">内存换入</option>
            <option value="cache.">缓存命中</option>
            <option value="llm.">模型调用</option>
          </select>
        </label>
      </div>
      <div className="event-rows" key={filter}>
        {entries.slice(0, limit).map((e) => {
          const [label, color] = EVENTS[e.kind] ?? [e.kind, 'blue']
          return (
            <button
              className="event-row"
              key={e.seq_id}
              onClick={() => go('trace', e.run_id, e.step ?? undefined, e.seq_id)}
            >
              <time>{timeOf(e.at_ms, true)}</time>
              <span className={'event-tag ink-' + color}>
                <i className="dot" />
                {label}
              </span>
              <span className="event-op">{e.kind}</span>
              <span className="event-step">{e.step || 'runtime'}</span>
              <span className="event-id">{e.run_id.slice(0, 7)}</span>
              <span className="event-duration">{e.duration_ms ? duration(e.duration_ms) : '—'}</span>
              <ChevronRight size={14} />
            </button>
          )
        })}
        {entries.length > limit && (
          <button
            className="text-link justify-center p-3 w-full"
            onClick={() => setLimit((n) => n + 100)}
          >
            载入更早的事件
          </button>
        )}
        {!entries.length && <div className="no-log">此时段没有匹配的事件</div>}
      </div>
    </section>
  )
}

function Routing({ sample, scheduler }: { sample: Sample; scheduler: Fleet['scheduler'] }) {
  const total = sample.fast + sample.strong
  const slices = [
    { name: 'Fast', value: sample.fast, fill: '#39dfba' },
    { name: 'Strong', value: sample.strong, fill: '#9784fa' },
  ]
  return (
    <section className="panel route-panel">
      <header className="panel-head">
        <h2 className="panel-title">模型路由分布</h2>
        <span className="chipline">
          <span className="dot ink-mint" />
          双模型池
        </span>
      </header>
      <div className="route-main">
        <div
          className="route-donut"
          role="img"
          aria-label={'Fast ' + sample.fast + ' 次，Strong ' + sample.strong + ' 次'}
        >
          <svg width="126" height="126" viewBox="0 0 126 126" aria-hidden="true">
            <circle cx="63" cy="63" r="51" stroke="#253246" fill="none" strokeWidth="12" />
            {slices.map((s, i) => {
              if (!s.value) return null
              const part = (100 * s.value) / total
              const gap = total === s.value ? 0 : Math.min(1, part * 0.08)
              return (
                <circle
                  key={s.name}
                  cx="63"
                  cy="63"
                  r="51"
                  stroke={s.fill}
                  strokeWidth="12"
                  fill="none"
                  pathLength="100"
                  transform="rotate(-90 63 63)"
                  strokeDasharray={part - gap + ' 100'}
                  strokeDashoffset={-(i ? 100 - part : 0) - gap / 2}
                />
              )
            })}
          </svg>
          <div className="route-total">
            <b>{integer(total)}</b>
            <span>路由次数</span>
          </div>
        </div>
        <div className="route-details">
          {slices.map((s) => (
            <div className="route-item" key={s.name}>
              <div>
                <i className="dot" style={{ background: s.fill }} />
                {s.name} <small>{s.name === 'Fast' ? '快速' : '推理'}</small>
              </div>
              <b>{percent(total ? s.value / total : 0)}</b>
            </div>
          ))}
          <div className="route-saved">
            <span>缓存节省</span>
            <strong>{integer(sample.saved_tokens)} tok</strong>
          </div>
        </div>
      </div>
      <div className="bucket">
        <div className="flex items-center justify-between">
          <span>
            <Gauge size={15} />
            令牌桶水位
          </span>
          <span className="mono">
            <b>{sample.bucket.toFixed(1)}</b> / {scheduler.burst}
          </span>
        </div>
        <div className="bucket-bar">
          <i style={{ width: percent(sample.bucket / scheduler.burst) }} />
        </div>
        <p>
          补充速率 {scheduler.rate} / s <span>调度重试 {sample.retries} 次</span>
        </p>
      </div>
    </section>
  )
}

export function Overview({
  mode,
  fleet,
  time,
  onStart,
}: {
  mode: Mode
  fleet: Fleet
  time: Replay
  onStart: () => void
}) {
  const replay = mode === 'replay'
  const index = replay ? time.index : fleet.samples.length - 1
  const sample = fleet.samples[index]
  return (
    <div className="overview">
      <header className="title-row">
        <div className="page-title">
          <h1>内核总览</h1>
          <span className="kicker">Kernel Telemetry</span>
        </div>
        <div className="actions">
          {replay ? (
            <button className="btn" onClick={onStart}>
              <Search />
              选择任务
            </button>
          ) : (
            <span className="chipline">
              <Server size={15} />
              {fleet.provider.startsWith('sim') ? '本机模拟器' : '真实模型池'}
            </span>
          )}
          {replay ? (
            <button className="btn primary" onClick={time.toggle}>
              {time.playing ? (
                <Pause fill="currentColor" />
              ) : time.at >= time.length ? (
                <RotateCcw />
              ) : (
                <Play fill="currentColor" />
              )}
              {time.playing ? '暂停回放' : time.at >= time.length ? '重新播放' : '播放回放'}
            </button>
          ) : (
            <button className="btn primary" onClick={onStart}>
              <Plus />
              新建运行
            </button>
          )}
        </div>
      </header>
      <div className="stack">
        <Kpis fleet={fleet} index={index} />
        <div className="overview-split">
          <Trend mode={mode} samples={fleet.samples} scheduler={fleet.scheduler} time={time} />
          <MemoryCard sample={sample} />
          <EventFeed log={fleet.log} seq={sample.seq} />
          <Routing sample={sample} scheduler={fleet.scheduler} />
        </div>
        <div className="overview-audit">
          <span>
            <Check size={14} />
            已完成 {sample.completed} / {sample.submitted} 个任务
          </span>
          <span>断点恢复 {sample.recoveries} 次</span>
          <span>估计避免重算 {integer(sample.replay_tokens)} tokens</span>
          <button className="text-link" onClick={() => go('trace', fleet.runs[0]?.run_id)}>
            打开追踪 <ArrowUpRight size={14} />
          </button>
        </div>
      </div>
    </div>
  )
}
