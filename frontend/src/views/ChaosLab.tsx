import { lazy, useEffect, useMemo, useState } from 'react'
import {
  ArrowDownToLine,
  BookOpen,
  Boxes,
  Braces,
  CircleAlert,
  Clock3,
  Cpu,
  FlaskConical,
  Gauge,
  Info,
  LoaderCircle,
  Play,
  RotateCcw,
  ServerCrash,
  SlidersHorizontal,
  Wrench,
} from 'lucide-react'
import {
  Bar,
  BarChart,
  CartesianGrid,
  LabelList,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { api, benchmark, downloadJSON, github, startBenchmark, type BenchJob } from '../data'
import tuning from '../data/tuning.json'
import { Modal } from '../components/Modal'
import { duration, faultText, integer, percent, policyText } from '../format'
import { simulateChaos } from '../sim/chaos'
import type { Benchmark, Mode, Rates, RunnerStats } from '../types'
import './chaos.css'

const RealRecovery = lazy(() => import('./RealRecovery'))
const normal = benchmark.config.rates
const faultItems = [
  { key: 'rate_limit', icon: Gauge },
  { key: 'timeout', icon: Clock3 },
  { key: 'malformed_json', icon: Braces },
  { key: 'tool_crash', icon: Wrench },
  { key: 'worker_kill', icon: ServerCrash },
] as const
const quiet: Rates = { rate_limit: 0, timeout: 0, malformed_json: 0, tool_crash: 0, worker_kill: 0 }
const severe: Rates = {
  rate_limit: 0.18,
  timeout: 0.12,
  malformed_json: 0.1,
  tool_crash: 0.15,
  worker_kill: 0.12,
}
const sources = { measured: '内核实测', estimate: '浏览器推演', local: '本机实测' }
const phases: Record<string, string> = {
  naive: '直接执行',
  retry: '标准重试',
  kernel: '内核运行',
  memory: '内存对照',
}
const same = (a: Rates, b: Rates) => faultItems.every(({ key }) => a[key] === b[key])
const displayRate = (n: number) => Number((100 * n).toFixed(1)) + '%'
const runnerNames = { naive: 'Naive', retry: 'Retry', kernel: 'Kernel' }
const dollars = (n: number | null) => (n == null ? '—' : '$' + n.toFixed(5))
const label = (n: unknown) => (n == null ? '—' : Number(n).toFixed(1) + '%')

function BenchChart({
  rows,
  series,
}: {
  rows: Record<string, string | number | null>[]
  series: { key: string; name: string; color: string }[]
}) {
  return (
    <div
      className="bench-plot"
      role="img"
      aria-label={rows
        .map(
          (row) =>
            String(row.name) + ' ' + series.map((s) => s.name + ' ' + label(row[s.key])).join(' '),
        )
        .join('；')}
    >
      <ResponsiveContainer
        width="100%"
        height="100%"
        minWidth={0}
        initialDimension={{ width: 500, height: 210 }}
      >
        <BarChart
          data={rows}
          margin={{ left: 0, right: 5, top: 20, bottom: 0 }}
          barGap={6}
          barCategoryGap="18%"
        >
          <CartesianGrid stroke="#293549" strokeDasharray="4 5" vertical={false} />
          <XAxis
            dataKey="name"
            tickLine={false}
            axisLine={false}
            tick={{ fontSize: 12, fill: '#aec0d5' }}
            dy={5}
          />
          <YAxis
            width={42}
            ticks={[0, 25, 50, 75, 100]}
            domain={[0, 100]}
            tickFormatter={(v) => v + '%'}
            tickLine={false}
            axisLine={false}
            tick={{ fontSize: 11, fill: '#8499b2' }}
          />
          <Tooltip
            cursor={{ fill: '#94a3b80d' }}
            contentStyle={{
              background: '#101c2b',
              border: '1px solid #314258',
              borderRadius: 8,
              fontSize: 12,
            }}
            formatter={(v) => label(v)}
            isAnimationActive={false}
          />
          {series.map((s) => (
            <Bar
              key={s.key}
              dataKey={s.key}
              name={s.name}
              maxBarSize={50}
              radius={[5, 5, 0, 0]}
              fill={s.color}
              isAnimationActive={false}
            >
              <LabelList position="top" formatter={label} fill="#c9d8e9" fontSize={11} />
            </Bar>
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

function Legend({ series }: { series: { color: string; name: string }[] }) {
  return (
    <div className="bench-legend">
      {series.map((item) => (
        <span key={item.name}>
          <i style={{ background: item.color }} />
          {item.name}
        </span>
      ))}
    </div>
  )
}
const comparisonSeries = [
  { key: 'survival', name: '任务生存率', color: '#3ed6b4' },
  { key: 'saving', name: '综合费用节省', color: '#9885f3' },
]
const memorySeries = [
  { key: 'l1', name: 'L1 驻留率', color: '#5597ef' },
  { key: 'recall', name: '关键事实召回率', color: '#3ed6b4' },
]

function Architecture({ data, source }: { data: Benchmark; source: keyof typeof sources }) {
  const kernel = data.runners[2]
  return (
    <section className="panel architecture-bench">
      <header className="panel-head">
        <h2 className="panel-title">
          <Boxes />
          架构对照
        </h2>
        <span className={'tag ' + (source === 'estimate' ? 'amber' : 'mint')}>
          {sources[source]} · {data.config.tasks} 任务
        </span>
      </header>
      <div className="bench-facts">
        <div>
          <small>内核完成</small>
          <b className="ink-mint">
            {kernel.completed} <em>/ {kernel.tasks}</em>
          </b>
        </div>
        <div>
          <small>综合节省</small>
          <b>{percent(kernel.cost_saving)}</b>
        </div>
        <div>
          <small>缓存命中</small>
          <b>{percent(kernel.cache_hit_rate)}</b>
        </div>
        <div>
          <small>重复调用</small>
          <b>
            {kernel.duplicate_llm + kernel.duplicate_tools} <em>次</em>
          </b>
        </div>
      </div>
      <Legend series={comparisonSeries} />
      <BenchChart
        series={comparisonSeries}
        rows={data.runners.map((r) => ({
          name: runnerNames[r.key],
          survival: r.survival * 100,
          saving: r.cost_saving == null ? null : r.cost_saving * 100,
        }))}
      />
      <p className="below bench-caption">
        {source === 'estimate'
          ? '浏览器采用离散事件推演，使用平均 token 数和估计的写入耗时，不会调用后端。'
          : '本机模拟器 · 每任务 ' +
            data.steps +
            ' 个步骤 · 并发上限 ' +
            data.config.concurrency +
            ' · 种子 ' +
            data.config.seed}
      </p>
    </section>
  )
}

function CacheBreakdown({
  kernel,
  cache,
}: {
  kernel: RunnerStats
  cache?: Benchmark['audit']['cache']
}) {
  const merged = cache?.coalesced_hits ?? kernel.cache_coalesced_hits ?? 0
  const segments = [
    ...(cache
      ? [
          { name: '精确命中', value: cache.exact_hits, color: '#3ed6b4' },
          { name: '相似命中', value: cache.semantic_hits, color: '#60a5fa' },
        ]
      : [{ name: '已有缓存', value: kernel.cache_hits - merged, color: '#3ed6b4' }]),
    { name: '并发合并', value: merged, color: '#ad95ff' },
    { name: '未命中', value: kernel.cache_lookups - kernel.cache_hits, color: '#7286a2' },
  ]
  return (
    <div className="cache-account">
      <div className="cache-scale">
        <strong>内核缓存</strong>
        <span className="mono">
          {integer(kernel.cache_hits)} / {integer(kernel.cache_lookups)}
        </span>
        <div className="cache-stack" aria-hidden="true">
          {segments.map(({ name, value, color }) => (
            <i
              key={name}
              style={{ width: (value / (kernel.cache_lookups || 1)) * 100 + '%', background: color }}
            />
          ))}
        </div>
      </div>
      <dl>
        {segments.map(({ name, value, color }) => (
          <div key={name}>
            <dt>
              <i style={{ background: color }} />
              {name}
            </dt>
            <dd>{integer(value)}</dd>
          </div>
        ))}
      </dl>
      <p className="below">
        {cache
          ? '相似匹配阈值 ' + cache.threshold.toFixed(2) + '。合并只计等待后成功复用的请求。'
          : '推演中有 ' + integer(kernel.cache_waits ?? 0) + ' 次等待。等待失败后会重新查找。'}
        模型调用 {integer(kernel.llm_calls)} 次
        {kernel.fast_calls != null && kernel.strong_calls != null
          ? '（Fast ' + integer(kernel.fast_calls) + '，Strong ' + integer(kernel.strong_calls) + '）'
          : ''}
        。
      </p>
    </div>
  )
}

function BenchTable({
  runners,
  cache,
}: {
  runners: RunnerStats[]
  cache?: Benchmark['audit']['cache']
}) {
  return (
    <section className="panel bench-ledger">
      <div className="panel-head">
        <h2 className="panel-title">运行账本</h2>
        <span className="small muted">P50 / P95 包含排队与失败任务</span>
      </div>
      <div
        className="bench-table-wrap"
        tabIndex={0}
        role="region"
        aria-label="运行账本，左右滚动查看全部指标"
      >
        <table>
          <thead>
            <tr>
              <th>架构</th>
              <th>完成率</th>
              <th>P50</th>
              <th>P95</th>
              <th>成功 / 秒</th>
              <th>总 Token</th>
              <th>单次成功费用</th>
              <th>恢复次数</th>
              <th>重复模型 / 工具</th>
            </tr>
          </thead>
          <tbody>
            {runners.map((r) => (
              <tr key={r.key}>
                <th>{r.label}</th>
                <td>{percent(r.survival, 0)}</td>
                <td>{duration(r.latency_ms.p50)}</td>
                <td>{duration(r.latency_ms.p95)}</td>
                <td>{r.throughput.toFixed(2)}</td>
                <td>{integer(r.tokens)}</td>
                <td>{dollars(r.cost_per_success_usd)}</td>
                <td>{r.recoveries}</td>
                <td>
                  {r.duplicate_llm} / {r.duplicate_tools}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="below bench-caption">
        内核恢复时复用了已有回执，估计避免重算 {integer(runners[2].replay_tokens)} tokens。缓存另节省{' '}
        {integer(runners[2].cache_saved_tokens)} tokens。
      </p>
      <CacheBreakdown kernel={runners[2]} cache={cache} />
    </section>
  )
}

function MemoryComparison({ data }: { data: Benchmark }) {
  const rows = data.vmm
  const weighted = rows.find((row) => row.policy === 'importance')
  return (
    <section className="panel bench-memory">
      <header className="panel-head">
        <h2 className="panel-title">
          <Cpu />
          上下文置换策略
        </h2>
        <span className="tag mint">
          独立实测 · {rows[0].steps} 步 × {rows[0].trials} 轮
        </span>
      </header>
      <div className="bench-memory-body">
        <div>
          <Legend series={memorySeries} />
          <BenchChart
            series={memorySeries}
            rows={rows.map((r) => ({
              name: policyText[r.policy],
              l1: r.l1_residency_rate * 100,
              recall: r.recall_rate * 100,
            }))}
          />
        </div>
        <div className="bench-memory-values">
          <div className="bench-table-wrap" tabIndex={0} role="region" aria-label="置换策略明细">
            <table>
              <thead>
                <tr>
                  <th>策略</th>
                  <th>驱逐</th>
                  <th>缺页</th>
                  <th>压缩倍数</th>
                  <th>P95</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.policy}>
                    <th>{policyText[r.policy]}</th>
                    <td>{r.evictions}</td>
                    <td>{r.faults}</td>
                    <td>{r.compression_ratio.toFixed(2)}×</td>
                    <td>{r.p95_ms?.toFixed(3)} ms</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="below">
            每种策略使用相同的 {rows[0].budget} token 工作窗，核对 {rows[0].probes}{' '}
            次检索。召回按第一名的页 ID 与答案共同判定。此对照独立于故障滑块。
          </p>
          {weighted && weighted.visible_rate != null && (
            <p className="window-evidence">
              <strong>重要性加权</strong>
              <span>
                整页留在 L1{' '}
                <b>
                  {weighted.retained}/{weighted.probes}
                </b>
              </span>
              <span>
                超长页摘录可见{' '}
                <b>
                  {weighted.report_visible}/{weighted.report_probes}
                </b>
              </span>
              <span>
                最终答案可见 <b>{percent(weighted.visible_rate)}</b>
              </span>
            </p>
          )}
        </div>
      </div>
    </section>
  )
}

function PairedBenchmarks() {
  const rows = [
    ['标准负载', 'v1 → v2', tuning.standard],
    ['高延迟调优', '占槽 → 让槽与合流', tuning.tuning],
    ['独立复测', '仅调整等待上限 0 → ' + tuning.holdout.cap, tuning.holdout],
  ] as const
  const signed = (n: number) => (n > 0 ? '+' : '') + n.toFixed(1) + '%'
  const seconds = (n: number) => (n / 1000).toFixed(2)
  return (
    <section className="panel paired-bench" aria-label="版本与调度对照">
      <header className="panel-head">
        <h2 className="panel-title">
          <Gauge />
          版本与调度对照
        </h2>
        <span className="tag mint">固定实测</span>
      </header>
      <div className="paired-runs">
        {rows.map(([label, detail, row]) => (
          <div key={label}>
            <h3>
              {label} · {row.pairs} 对
            </h3>
            <p>{detail}</p>
            <dl>
              <div>
                <dt>成功 P95</dt>
                <dd>
                  {seconds(row.success_p95.baseline)} → {seconds(row.success_p95.candidate)} s
                </dd>
              </div>
              <div>
                <dt>配对变化</dt>
                <dd>{signed(row.success_p95.median_delta_pct)}</dd>
              </div>
              <div>
                <dt>模型调用</dt>
                <dd>
                  {row.llm_calls.baseline} → {row.llm_calls.candidate}
                </dd>
              </div>
              <div>
                <dt>模拟费用</dt>
                <dd>
                  ${row.cost_usd.baseline.toFixed(4)} → ${row.cost_usd.candidate.toFixed(4)}
                </dd>
              </div>
            </dl>
          </div>
        ))}
      </div>
      <p className="bench-caption">
        每组提交 100 个任务，取各批中位数。配对变化先按相同种子计算，再取中位数。
        独立复测两侧均启用合流，重复成功的模型调用共 {tuning.holdout.duplicate_llm} 次。
        让槽提高了吞吐，也增加了部分新调用。此处数据不随滑块改变。
      </p>
    </section>
  )
}

export function ChaosLab({ mode, showEvidence }: { mode: Mode; showEvidence: boolean }) {
  const [rates, setRates] = useState<Rates>(normal)
  const [data, setData] = useState(benchmark)
  const [source, setSource] = useState<keyof typeof sources>('measured')
  const [job, setJob] = useState<BenchJob>()
  const [running, setRunning] = useState(false)
  const [error, setError] = useState('')
  const [method, setMethod] = useState(false)
  const changed = !same(data.config.rates, rates)
  const live = mode === 'live'
  const pct = useMemo(
    () => (job ? Math.floor((Object.keys(phases).indexOf(job.phase) + job.done / job.total) * 25) : 0),
    [job],
  )
  useEffect(() => {
    if (!job || job.status !== 'running') return
    const timer = setTimeout(async () => {
      try {
        const fresh = await api<BenchJob>('/benchmarks/' + job.benchmark_id)
        setJob(fresh)
        if (fresh.status === 'completed' && fresh.result) {
          setData(fresh.result)
          setSource('local')
          setRunning(false)
        } else if (fresh.status === 'failed') {
          setError('压测失败，请检查本机服务日志。')
          setRunning(false)
        }
      } catch {
        setError('无法获取压测进度，请检查服务连接。')
        setRunning(false)
      }
    }, 450)
    return () => clearTimeout(timer)
  }, [job])
  async function run() {
    if (running) return
    setError('')
    setRunning(true)
    if (live) {
      try {
        setJob(await startBenchmark(rates))
      } catch (e) {
        setError(e instanceof Error ? e.message : '启动失败')
        setRunning(false)
      }
    } else {
      const results = simulateChaos(benchmark, rates)
      setData({ ...benchmark, config: { ...benchmark.config, rates }, runners: results })
      setSource('estimate')
      setRunning(false)
    }
  }
  function reset() {
    setError('')
    setRates(normal)
    setSource('measured')
    setData(benchmark)
    setJob(undefined)
  }
  function download() {
    const report =
      source === 'estimate'
        ? {
            source: 'browser simulation',
            config: data.config,
            runners: data.runners,
            limitations: 'Projected figures. No SQLite or model calls. Memory benchmark excluded.',
          }
        : data
    downloadJSON(report, 'chaos-' + source + '.json')
  }
  // Keep the lab mounted so the fixed report cannot reset sliders or a live benchmark.
  if (showEvidence) return <RealRecovery />
  return (
    <>
      <header className="title-row">
        <div className="page-title">
          <h1>混沌实验室</h1>
          <span className="kicker">Chaos engineering</span>
        </div>
        <div className="actions">
          <button className="btn ghost" onClick={() => setMethod(true)}>
            <BookOpen />
            评测方法
          </button>
          <button className="btn" onClick={download}>
            <ArrowDownToLine />
            导出结果
          </button>
        </div>
      </header>
      <div className="stack">
        <div className="chaos-top">
          <section className="panel bench-control">
            <header className="panel-head">
              <h2 className="panel-title">
                <SlidersHorizontal />
                故障注入
              </h2>
              <button className="text-link" disabled={running} onClick={reset}>
                <RotateCcw size={13} />
                恢复实测
              </button>
            </header>
            <div className="segmented">
              {[
                [quiet, '无故障'],
                [normal, '标准'],
                [severe, '高强度'],
              ].map(([value, title]) => (
                <button
                  key={title as string}
                  disabled={running}
                  aria-pressed={same(value as Rates, rates)}
                  onClick={() => setRates(value as Rates)}
                >
                  {title as string}
                </button>
              ))}
            </div>
            <div className="rates">
              {faultItems.map(({ key, icon: Icon }) => (
                <label className="fault-row" key={key}>
                  <span>
                    <Icon size={15} />
                    {faultText[key]}
                    <b>{displayRate(rates[key])}</b>
                  </span>
                  <input
                    type="range"
                    className="range"
                    min="0"
                    max="1"
                    step="0.005"
                    value={rates[key]}
                    aria-label={faultText[key]}
                    aria-valuetext={displayRate(rates[key])}
                    disabled={running}
                    onChange={(e) => setRates({ ...rates, [key]: Number(e.target.value) })}
                  />
                </label>
              ))}
            </div>
            {error && (
              <div className="problem" role="alert">
                {error}
              </div>
            )}
            <button className="btn primary" disabled={running} onClick={run}>
              {running ? (
                <>
                  <LoaderCircle className="spin" />
                  {job ? phases[job.phase] + ' ' + pct + '%' : '启动中'}
                </>
              ) : live ? (
                <>
                  <Play />
                  启动 100 任务压测
                </>
              ) : (
                <>
                  <FlaskConical />
                  运行浏览器推演
                </>
              )}
            </button>
            <p className="below">
              {changed ? (
                <>
                  <CircleAlert />
                  参数已变更，请运行后查看新结果。
                </>
              ) : live ? (
                '独立模拟器运行，不使用真实模型额度。'
              ) : (
                '静态模式下，自定义参数只用于本地推演。'
              )}
            </p>
          </section>
          <Architecture data={data} source={source} />
        </div>
        <RealRecovery compact />
        <BenchTable
          runners={data.runners}
          cache={source === 'estimate' ? undefined : data.audit.cache}
        />
        <MemoryComparison data={data} />
        <PairedBenchmarks />
        <button className="text-link justify-self-start" onClick={() => setMethod(true)}>
          <Info size={14} /> 了解计量口径与实测限制
        </button>
      </div>
      {method && (
        <Modal title="如何阅读对照结果" onClose={() => setMethod(false)}>
          <div className="stack">
            <p>
              <strong>同一批工作流</strong>
              <br />
              三组使用相同的逻辑故障种子。Naive 遇错即停，Retry 使用指数退避且崩溃后从头执行，Kernel
              复用持久化回执并启用内存、路由和缓存。不同路径接触到的故障次数会有差异。
            </p>
            <p>
              <strong>费用与延迟</strong>
              <br />
              全部费用按示例单价估算。综合节省率以同量全 Strong
              加缓存命中的假定费用为基准。单次成功费用还包含失败任务产生的费用。任务提前失败也会缩短延迟。
            </p>
            <p>
              <strong>实测与推演</strong>
              <br />
              默认基准在本机用模拟器、SQLite 和实际异步调度执行。自定义浏览器推演使用独立随机序列和平均
              token，不执行真实数据库、熔断与推理。切换本机模式可重新采样。
            </p>
            <a
              className="text-link"
              href={github + '/blob/main/docs/CHAOS_BENCHMARK_REPORT.md'}
              target="_blank"
              rel="noreferrer"
            >
              查看完整报告 <BookOpen size={14} />
            </a>
          </div>
        </Modal>
      )}
    </>
  )
}
