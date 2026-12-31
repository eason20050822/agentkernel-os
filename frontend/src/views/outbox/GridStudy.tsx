import { useState } from 'react'
import { ArrowDownToLine, ArrowUpRight, ChevronDown, FlaskConical, Scale } from 'lucide-react'
import { RoundChart } from './RoundChart'
import { GatewayFailover, LocalRestore } from './GatewayFailover'
import { integer } from '../../format'
import { docs, scenarioKeys, scenarios, type Scenario } from './data'
import { grid, saveGrid } from './grid'

type Cohort = (typeof grid.cohorts)[Scenario]
type Arm = Cohort['arms'][keyof Cohort['arms']]
type Interval = { low: number; delta: number; high: number } | null
const arms = ['standard', 'v2', 'v3'] as const
const names = { standard: 'Retry', v2: 'v2', v3: 'v3' }
const ms = (n: number | null) => (n == null ? '—' : n.toFixed(2))
const percent = (n: number | null) => (n == null ? '—' : n.toFixed(2) + '%')
const sign = (n: number) => (n > 0 ? '+' : '') + n.toFixed(2)

function angle(key: Scenario, cohort: Cohort) {
  const { v2, v3 } = cohort.arms
  switch (key) {
    case 'AFTER_UPSTREAM_BEFORE_LOCAL_COMMIT':
      return (
        'v3 通过查询取回 ' +
        integer(v3.reconciled) +
        ' 张回执，另有 ' +
        integer(v3.held) +
        ' 笔高危订单进入人工队列。'
      )
    case 'ZOMBIE_STALE_WRITE':
      return (
        '网关拒绝 ' +
        integer(v3.remote_rejections) +
        ' 个迟到请求，内核拒收 ' +
        integer(v3.local_rejections) +
        ' 张过期回执。v2 有 ' +
        integer(v2.old_local_receipts) +
        ' 张旧回执抢先提交。'
      )
    case 'PREPARED_NO_SEND':
      return (
        '观察员确认尚未发包。恢复方无法查账，仍挂起 ' +
        integer(v3.held_without_debit) +
        ' 单。此组没有共同自动完成样本。'
      )
    case 'BEFORE_OUTBOX_COMMIT':
      return '准备事务回滚，未对外发送。恢复后仍可首次执行，v3 完成 ' + integer(v3.completed) + ' 单。'
    case 'QUERY_ONLY':
      return '全部可查，没有提前挂起带来的负载变化。用这组比较取回原回执与直接重发的耗时。'
    case 'CLEAN':
      return '不注入中断。比较准备意图、校验代次和提交回执的常规开销。'
  }
}

function Results({ data }: { data: Cohort }) {
  const rows: [string, (r: Arm) => string][] = [
    ['重复入账', (r) => integer(r.duplicates)],
    ['幽灵覆盖', (r) => integer(r.overwrites)],
    ['自动调和率', (r) => percent(r.reconcile_pct)],
    ['高危挂起率', (r) => percent(r.risk_hold_pct)],
    ['挂起精确率', (r) => percent(r.hold_precision_pct)],
    ['未扣账挂起', (r) => integer(r.held_without_debit)],
    ['自动完成率', (r) => percent(r.completion_pct)],
    ['共同 P95 · ms', (r) => ms(r.p95_ms)],
    ['判定 P95 · ms', (r) => ms(r.decision_p95_ms)],
  ]
  return (
    <table className="ob-grid-table ob-primary" aria-label="三组沙箱账本与耗时指标">
      <thead>
        <tr>
          <th scope="col">指标</th>
          {arms.map((a) => (
            <th key={a} scope="col">
              {names[a]}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map(([label, cell]) => (
          <tr key={label}>
            <th scope="row">{label}</th>
            {arms.map((a) => (
              <td key={a}>{cell(data.arms[a])}</td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function Estimate({ ci, decision }: { ci: Exclude<Interval, null>; decision: boolean }) {
  const extent = Math.max(Math.abs(ci.low), Math.abs(ci.high), Math.abs(ci.delta), 0.01) * 1.15
  const x = (n: number) => 50 + 50 * (n / extent) + '%'
  const crosses = ci.low <= 0 && ci.high >= 0
  return (
    <>
      <div className="ob-estimate">
        <span>{decision ? '判定 P95 差值' : '共同 P95 开销'}</span>
        <strong>
          {sign(ci.delta)} <small>ms</small>
        </strong>
      </div>
      <div className="ob-whisker" aria-hidden="true">
        <div className="ob-axis">
          <span style={{ left: x(ci.low), right: x(-ci.high) }} />
          <i style={{ left: x(ci.delta) }} />
        </div>
        <div>
          <span>{decision ? '更早判定' : '更快'}</span>
          <span>0 ms</span>
          <span>{decision ? '更晚判定' : '更慢'}</span>
        </div>
      </div>
      <p className="ob-interval">
        95% CI{' '}
        <b>
          [{sign(ci.low)}, {sign(ci.high)}] ms
        </b>
      </p>
      <p>
        {decision
          ? 'v3 全部转人工。此处只计到入队，不能用它推断任务完成速度。'
          : crosses
            ? '区间包含零，无法判断哪组更快。'
            : ci.low > 0
              ? '区间在零的右侧，这一组 v3 更慢。'
              : '区间在零的左侧，这一组 v3 更快。'}
      </p>
    </>
  )
}

type Baseline = 'v2' | 'standard'
function Paired({
  data,
  baseline,
  setBaseline,
}: {
  data: Cohort
  baseline: Baseline
  setBaseline: (value: Baseline) => void
}) {
  const d = data.paired[baseline]
  const primary = d.p95_ms ?? d.decision_p95_ms
  const contrasts: [string, Interval][] = [
    ['重复入账 / 百单', d.duplicates],
    ['幽灵覆盖 / 百单', d.overwrites],
    ['采纳旧回执 / 百单', d.old_local_receipts],
    ['未扣账挂起 / 百单', d.held_without_debit],
    ['自动调和 · 百分点', d.reconcile_pct],
    ['高危挂起 · 百分点', d.risk_hold_pct],
    ['挂起精确率 · 百分点', d.hold_precision_pct],
    ['自动完成 · 百分点', d.completion_pct],
    ['共同 P95 · %', d.p95_change_pct],
    ['判定 P95 · ms', d.decision_p95_ms],
    ['含排队 P95 · ms（补充）', data.batch_origin_ms?.paired[baseline] ?? null],
  ]
  return (
    <div className="ob-paired">
      <header>
        <h3>
          <Scale size={16} /> 配对差值
        </h3>
        <div role="group" aria-label="对照基线" className="segmented">
          {(['v2', 'standard'] as const).map((b) => (
            <button key={b} aria-pressed={baseline === b} onClick={() => setBaseline(b)}>
              v3 − {names[b]}
            </button>
          ))}
        </div>
      </header>
      <div aria-live="polite" aria-atomic="true">
        <Estimate ci={primary} decision={d.p95_ms === null} />
      </div>
      <details>
        <summary>
          <ChevronDown size={15} /> 其他配对差与 95% 区间
        </summary>
        <dl>
          {contrasts.map(
            ([label, v]) =>
              v !== null && (
                <div key={label}>
                  <dt>{label}</dt>
                  <dd>
                    {sign(v.delta)} [{sign(v.low)}, {sign(v.high)}]
                  </dd>
                </div>
              ),
          )}
        </dl>
      </details>
    </div>
  )
}

export default function GridStudy({
  scenario,
  onScenario,
}: {
  scenario: Scenario
  onScenario: (s: Scenario) => void
}) {
  const [baseline, setBaseline] = useState<Baseline>('v2')
  const data = grid.cohorts[scenario]
  const { design } = grid
  return (
    <section className="panel ob-grid" aria-labelledby="ob-compare">
      <header className="ob-heading">
        <div>
          <h2 className="panel-title" id="ob-compare">
            <FlaskConical /> {design.tasks} 单崩溃窗口对照
            <span className="tag">模拟模型</span>
          </h2>
          <p>
            独立 SQLite 账本 · 每组 {design.rounds} 轮，合计 {integer(data.arms.v3.orders)} 单 ·{' '}
            {design.slots} 个并发名额
          </p>
        </div>
        <label className="ob-select">
          <span>故障窗口</span>
          <select
            className="control"
            value={scenario}
            onChange={(e) => onScenario(e.target.value as Scenario)}
          >
            {scenarioKeys.map((s) => (
              <option key={s} value={s}>
                {scenarios[s]}
              </option>
            ))}
          </select>
        </label>
      </header>
      <p className="ob-finding" role="status">
        {angle(scenario, data)}
      </p>
      <div className="ob-measures">
        <Results data={data} />
        <Paired data={data} baseline={baseline} setBaseline={setBaseline} />
      </div>
      <RoundChart scenario={scenario} baseline={baseline} />
      <GatewayFailover />
      <LocalRestore />
      <div className="ob-method">
        <details>
          <summary>
            <ChevronDown size={15} /> 查看分母与计时方法
          </summary>
          <p>
            Retry 是
            Standard-Retry。额外扣账按上游入账行数统计。幽灵覆盖指迟到的旧请求把较新的回执替换掉。上面的单笔
            7B 实验与本表独立。
          </p>
          <p>
            自动调和率看已扣且可查的订单中，有多少通过查询回填。高危挂起率看已扣又不支持查询与幂等的订单中，有多少被拦下。挂起精确率看所有挂起中有多少属于此类高危订单。无分母用“—”表示。
          </p>
          <p>
            本窗口三组共同计时样本各 {integer(data.arms.v3.common)} 单，按故障点与能力事先确定。判定 P95
            含全部订单，计到完成或进入队列，不含人工等待。时间从入场开始，报告每轮最近秩 P95 的均值。
          </p>
          {data.batch_origin_ms && (
            <p>
              事后补算入场前等待。按相同订单，从整批提交起到退出的 P95 均值为 Retry{' '}
              {ms(data.batch_origin_ms.means.standard)} ms、v2 {ms(data.batch_origin_ms.means.v2)} ms、
              v3 {ms(data.batch_origin_ms.means.v3)} ms。提前挂起会改变其他订单的排队时间。
            </p>
          )}
          <p>
            差值按同一轮配对。以整轮为单位重采样 {integer(design.bootstrap_resamples)}{' '}
            次，保留全部慢轮。每轮先算差再平均，区间描述本机波动。
          </p>
          <p>
            另外两组实验单独统计。查看
            <a
              className="text-link"
              href={docs + 'OUTBOX_REPLICATION.md'}
              target="_blank"
              rel="noreferrer"
            >
              新种子延迟复核 <ArrowUpRight size={13} />
            </a>
            和
            <a
              className="text-link"
              href={docs + 'OUTBOX_PROTOCOL.md#batch-kill'}
              target="_blank"
              rel="noreferrer"
            >
              连续两次进程强杀 <ArrowUpRight size={13} />
            </a>
            。
          </p>
        </details>
        <div className="actions">
          <button className="text-link" onClick={saveGrid}>
            <ArrowDownToLine size={14} /> 导出对照汇总
          </button>
          <a
            className="text-link"
            href={docs + 'OUTBOX_BENCHMARK_REPORT.md'}
            target="_blank"
            rel="noreferrer"
          >
            完整报告 <ArrowUpRight size={14} />
          </a>
        </div>
      </div>
    </section>
  )
}
