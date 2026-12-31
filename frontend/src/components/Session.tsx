import { useState } from 'react'
import {
  ArrowUpRight,
  Check,
  ChevronDown,
  Database,
  Gauge,
  Layers3,
  Play,
  Search,
  Server,
  Zap,
} from 'lucide-react'
import { github, localHost, recording, startRun } from '../data'
import { duration, policyText, scenarios, statusText, timeOf } from '../format'
import { go } from '../hooks'
import type { Mode, Policy, RunSummary, Scenario, View } from '../types'
import { Modal } from './Modal'

export function changeMode(mode: Mode) {
  const target = new URL(location.href)
  if (mode === 'live') target.searchParams.set('local', '1')
  else target.searchParams.delete('local')
  target.hash = '/overview'
  location.assign(target.href)
}

export function ModeDialog({ mode, onClose }: { mode: Mode; onClose: () => void }) {
  return (
    <Modal title="选择数据来源" onClose={onClose}>
      <div className="stack">
        <button
          type="button"
          className="choice"
          aria-pressed={mode === 'replay'}
          onClick={() => (mode === 'replay' ? onClose() : changeMode('replay'))}
        >
          <Database />
          <span>
            <strong>静态回放</strong>
            <small>查看 15 个模拟器任务、3 条分叉，以及独立的 7B 推理归档。无需密钥或服务。</small>
          </span>
          {mode === 'replay' && <Check />}
        </button>
        <button
          type="button"
          className="choice"
          aria-pressed={mode === 'live'}
          onClick={() =>
            mode === 'live'
              ? onClose()
              : localHost
                ? changeMode('live')
                : location.assign('http://127.0.0.1:5173/?local=1#/overview')
          }
        >
          <Server />
          <span>
            <strong>本机内核</strong>
            <small>连接 FastAPI，实时执行工作流、分叉和混沌压测。</small>
          </span>
          {mode === 'live' ? <Check /> : <ArrowUpRight />}
        </button>
        <p>在项目目录运行以下命令即可打开本机控制台。默认使用免费模拟器。</p>
        <pre>powershell -ExecutionPolicy Bypass -File .\start_local.ps1</pre>
        <a href={github + '#readme'} className="text-link" target="_blank" rel="noreferrer">
          安装与启动说明 <ArrowUpRight size={14} />
        </a>
      </div>
    </Modal>
  )
}

export function StartDialog({ onClose, provider }: { onClose: () => void; provider: string }) {
  const [scenario, select] = useState<Scenario>('gateway')
  const [policy, setPolicy] = useState<Policy>('importance')
  const [budget, setBudget] = useState(256)
  const [inject, setInject] = useState(true)
  const [submitting, submit] = useState(false)
  const [error, setError] = useState('')
  const paid = !provider.startsWith('sim')
  return (
    <Modal title="新建运行" onClose={onClose}>
      <form
        className="stack"
        onSubmit={async (event) => {
          event.preventDefault()
          if (submitting) return
          submit(true)
          try {
            const { run_id } = await startRun({ scenario, policy, budget, inject_demo: inject })
            go('trace', run_id)
            onClose()
          } catch (e) {
            setError(e instanceof Error ? e.message : '任务启动失败')
            submit(false)
          }
        }}
      >
        <div className="grid gap-2">
          {(Object.keys(scenarios) as Scenario[]).map((key, i) => {
            const Icon = [Gauge, Zap, Layers3][i]
            return (
              <button
                key={key}
                type="button"
                className="choice"
                aria-pressed={key === scenario}
                onClick={() => select(key)}
              >
                <Icon />
                <span>
                  <strong>{scenarios[key]}</strong>
                </span>
                {key === scenario && <Check />}
              </button>
            )
          })}
        </div>
        <div className="grid grid-cols-2 gap-3">
          <label className="field">
            <span>置换策略</span>
            <select
              className="control"
              value={policy}
              onChange={(e) => setPolicy(e.target.value as Policy)}
            >
              {Object.entries(policyText).map(([key, name]) => (
                <option key={key} value={key}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>上下文预算</span>
            <select
              className="control"
              value={budget}
              onChange={(e) => setBudget(Number(e.target.value))}
            >
              {[96, 128, 256, 512, 4096, 8192].map((value) => (
                <option key={value} value={value}>
                  {value} tok
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="grid gap-2">
          <label className="toggle">
            <input type="checkbox" checked={inject} onChange={(e) => setInject(e.target.checked)} />
            注入演示故障
          </label>
          <p>
            {inject
              ? '在指标采集、工具汇总和处置步骤分别注入一次限流、工具崩溃和工作进程中断。'
              : '只执行原始的 12 步任务图。'}
          </p>
        </div>
        {paid && <div className="ink-amber small">当前使用真实模型池，执行任务可能产生费用。</div>}
        {error && (
          <div role="alert" className="problem">
            {error}
          </div>
        )}
        <div className="modal-foot">
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button type="submit" disabled={submitting} className="btn primary">
            <Play />
            {submitting ? '正在提交' : '启动运行'}
          </button>
        </div>
      </form>
    </Modal>
  )
}

export function PickRun({
  runs,
  current,
  view,
  onClose,
}: {
  runs: RunSummary[]
  current?: string
  view: View
  onClose: () => void
}) {
  const [query, filter] = useState('')
  const shown = runs.filter((r) =>
    (r.title + ' ' + r.run_id).toLowerCase().includes(query.trim().toLowerCase()),
  )
  return (
    <Modal title="选择运行记录" onClose={onClose}>
      <div className="relative">
        <Search size={16} className="absolute top-3.5 left-3 text-muted" />
        <input
          className="control search-run"
          aria-label="筛选任务"
          placeholder="输入任务名称或运行 ID"
          value={query}
          onChange={(e) => filter(e.target.value)}
        />
      </div>
      <div className="run-list">
        {shown.map((r) => (
          <button
            type="button"
            className="choice"
            key={r.run_id}
            aria-pressed={current === r.run_id}
            onClick={() => {
              go(view, r.run_id)
              onClose()
            }}
          >
            <span>
              <strong>
                {r.title} {r.parent_id && <span className="tag violet">Fork</span>}
              </strong>
              <small className="mono">
                {r.run_id.slice(0, 8)} · {timeOf(r.created_ms)} · {duration(r.updated_ms - r.created_ms)}
              </small>
            </span>
            <small className={r.status === 'completed' ? 'ink-mint' : 'muted'}>
              {statusText[r.status]}
            </small>
            {r.run_id === current && <Check />}
          </button>
        ))}
        {!shown.length && <p className="py-4 text-center">没有匹配的任务</p>}
      </div>
    </Modal>
  )
}

export function RunButton({ run, open }: { run?: RunSummary; open: () => void }) {
  return (
    <button type="button" className="btn current-run" onClick={open}>
      <span className="truncate">{run?.title ?? '选择运行'}</span>
      {run && <span className="mono muted small">{run.run_id.slice(0, 7)}</span>}
      <ChevronDown />
    </button>
  )
}

export function Help({ mode, onClose }: { mode: Mode; onClose: () => void }) {
  const example = recording.runs[0]
  return (
    <Modal title="从一次故障开始" onClose={onClose}>
      <div className="stack">
        <p>
          <strong>01 · 定位中断</strong>
          <br />
          打开支付网关的执行追踪，在时间线上选择处置步骤。工作进程中断前，工具与模型的回执已经写入
          SQLite。
        </p>
        <p>
          <strong>02 · 回到提交前</strong>
          <br />
          进入时间旅行，选择「提交处置建议」。查看新分支能否把小流量回滚改为只读核查，并比较新产生的费用。
        </p>
        <p>
          <strong>03 · 放大故障</strong>
          <br />
          在混沌实验室调整五类故障。
          {mode === 'replay'
            ? '自定义参数使用浏览器推演，原始基准来自本地实跑。'
            : '本机压测始终使用独立的免费模拟器。'}
        </p>
        <p>
          <strong>04 · 核对真实推理</strong>
          <br />
          在混沌实验室打开「真实 7B
          强杀续传实证」，点击第四步对照原文和分叉。这里使用固定归档，不会向模型发请求。
        </p>
        <p>
          <strong>05 · 核对网关账本</strong>
          <br />
          在「副作用围栏」切换三种上游能力。先看进程被杀时的本地回执，再对照恢复后的入账次数和待裁决队列。
        </p>
        <div className="modal-foot">
          <a
            className="btn"
            href={github + '/blob/main/docs/ARCHITECTURE_AND_WALKTHROUGH.md'}
            target="_blank"
            rel="noreferrer"
          >
            架构导读
            <ArrowUpRight />
          </a>
          <button
            className="btn primary"
            onClick={() => {
              go('trace', mode === 'replay' ? example.run_id : undefined, 'mitigation')
              onClose()
            }}
          >
            查看追踪
          </button>
        </div>
      </div>
    </Modal>
  )
}
