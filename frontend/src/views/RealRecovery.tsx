import { useState } from 'react'
import {
  ArrowDownToLine,
  ArrowLeft,
  ArrowRight,
  ArrowUpRight,
  Cpu,
  Database,
  GitFork,
  Layers,
  Library,
  Timer,
} from 'lucide-react'
import record from '../../../backend/chaos/real_llm_recovery.json'
import { downloadJSON, github } from '../data'
import './real-recovery.css'

const { recovery, fork, lend, hold } = record.summary
const firstRun = record.proxy.filter((r) => r.stage === 'kill' || r.stage === 'resume')
const scale = Math.max(...[...lend.timeline, ...hold.timeline].map((row) => row.end_s))
const seconds = (s: number) => s.toFixed(2) + ' s'
const source = github + '/blob/main/'

function Receipts() {
  const [selected, select] = useState<number | null>(null)
  const item = selected == null ? null : firstRun[selected]
  const receipt = record.runs.case.events.find(
    (e) => e.kind === 'llm.completed' && 'key' in e && e.key === item?.key,
  )
  const forked =
    selected != null && selected >= 3
      ? record.proxy.filter((r) => r.stage === 'fork')[selected - 3]
      : null
  return (
    <>
      <ol className="proof-steps" aria-label="六步回执">
        {firstRun.map((r, i) => (
          <li key={r.key} className={i < 3 ? 'retained' : ''}>
            <button
              aria-expanded={selected === i}
              aria-controls="proof-receipt"
              onClick={() => select(selected === i ? null : i)}
            >
              <span>
                0{i + 1} · {record.steps[i].label}{' '}
                <span aria-hidden="true">{selected === i ? '−' : '+'}</span>
              </span>
              <strong>{i < 3 ? '已提交' : '恢复后执行'}</strong>
              <small>
                {seconds((r.end_us - r.start_us) / 1e6)} · {r.prompt_tokens + r.completion_tokens} Token
              </small>
            </button>
          </li>
        ))}
      </ol>
      <div id="proof-receipt" hidden={!item} aria-live="polite">
        {item && receipt && (
          <div className="proof-body">
            <strong>
              代理 #{item.id} · WAL #{receipt.seq} · HTTP {item.status}
            </strong>
            <code>{item.key}</code>
            <small>
              输入 {item.prompt_tokens} · 输出 {item.completion_tokens} Token
            </small>
            <p>{item.user}</p>
            <strong>原运行 · 模型原文</strong>
            <p>{item.output}</p>
            {forked && (
              <>
                <strong>分叉 · 代理 #{forked.id} · 模型原文</strong>
                <p>{forked.output}</p>
              </>
            )}
          </div>
        )}
      </div>
    </>
  )
}

function SlotTimeline() {
  const [lending, setLending] = useState(true)
  const arm = lending ? lend : hold
  return (
    <section className="panel proof-slot" aria-label="同键单飞计时">
      <header className="panel-head">
        <h2 className="panel-title">
          <Timer />
          两槽处理十个请求
        </h2>
        <div className="segmented" role="group" aria-label="调度方式">
          <button aria-pressed={!lending} onClick={() => setLending(false)}>
            占槽
          </button>
          <button aria-pressed={lending} onClick={() => setLending(true)}>
            让槽
          </button>
        </div>
      </header>
      <p className="proof-desc">
        8 个相同的排障请求先入队，随后提交两个独立短问题。横轴从组内首个 HTTP 请求开始，单位为秒。
      </p>
      <div className="proof-plot">
        {arm.timeline.map(({ start_s, end_s }, i) => (
          <div key={i} className="proof-track">
            <span>{['共享推理', '索引问题', 'DNS 问题'][i]}</span>
            <div aria-hidden="true">
              <i
                style={{
                  left: (start_s / scale) * 100 + '%',
                  width: ((end_s - start_s) / scale) * 100 + '%',
                }}
              />
            </div>
            <b>
              {start_s.toFixed(2)} – {end_s.toFixed(2)}
            </b>
          </div>
        ))}
      </div>
      <p className="proof-note" aria-live="polite">
        {lending ? '让槽' : '占槽'}组共 {arm.total_http} 次 HTTP，同键仅 {arm.shared_http} 次推理。
        {arm.coalesced} 个等待者合流，累计让槽 {arm.slot_yields} 次，{arm.independent_finished_first}/2
        个独立请求在共享推理结束前完成。
      </p>
    </section>
  )
}

function EvidenceLink() {
  return (
    <a href="#/chaos?evidence=7b" className="panel evidence-link">
      <Cpu aria-hidden="true" />
      <span>
        <strong>真实 7B 强杀续传实证</strong>
        <small>Qwen2.5-Coder · 固定实测，独立于模拟压测</small>
      </span>
      <span className="evidence-fact">
        前三步重复请求 <b>{recovery.duplicate_prefix_requests}</b>
      </span>
      <span className="evidence-fact">
        续传少等 <b>{recovery.restart_saved_s.toFixed(2)} s</b>
      </span>
      <span className="evidence-go">
        报告与应用接入 <ArrowRight size={16} />
      </span>
    </a>
  )
}

export default function RealRecovery({ compact = false }: { compact?: boolean }) {
  if (compact) return <EvidenceLink />
  const { kill, resume } = record.workers
  return (
    <>
      <header className="title-row">
        <div className="page-title">
          <h1>真实 7B 强杀续传实证</h1>
          <span className="tag mint">固定实测</span>
        </div>
        <div className="actions">
          <a className="btn ghost" href="#/chaos">
            <ArrowLeft />
            混沌实验室
          </a>
          <button className="btn primary" onClick={() => downloadJSON(record, 'real_llm_recovery.json')}>
            <ArrowDownToLine />
            导出证据
          </button>
        </div>
      </header>
      <div className="stack proof">
        <section className="panel" aria-label="真实推理与断点恢复">
          <header className="panel-head">
            <h2 className="panel-title">
              <Cpu />
              Qwen2.5-Coder 7B · Q4_K_M
            </h2>
            <a
              className="text-link"
              href={source + 'docs/REAL_LLM_RECOVERY_REPORT.md#study-v2'}
              target="_blank"
              rel="noreferrer"
            >
              完整报告 <ArrowUpRight size={14} />
            </a>
          </header>
          <p className="proof-desc">
            {record.engine.device} · {record.started_utc.slice(0, 10)} ·
            本机实跑归档。事故输入为演练数据，页面只读取记录。
          </p>
          <dl className="proof-metrics">
            <div>
              <dt>前三步重复请求</dt>
              <dd>
                {recovery.duplicate_prefix_requests} 次<small>独立代理按操作键计数</small>
              </dd>
            </div>
            <div>
              <dt>续传少等</dt>
              <dd>
                {seconds(recovery.restart_saved_s)}
                <small>
                  从头 {seconds(recovery.fresh_wall_s)} → 恢复 {seconds(recovery.resume_wall_s)}
                </small>
              </dd>
            </div>
            <div>
              <dt>前三步 HTTP 耗时</dt>
              <dd>
                {seconds(recovery.prefix_http_s)}
                <small>与重启差值分开计量</small>
              </dd>
            </div>
            <div>
              <dt>复用 Token</dt>
              <dd>
                {recovery.prompt_tokens + recovery.completion_tokens}
                <small>
                  输入 {recovery.prompt_tokens} · 输出 {recovery.completion_tokens}
                </small>
              </dd>
            </div>
          </dl>
          <Receipts />
          <p className="proof-note">
            第 4 步的工具回执已提交，模型请求尚未发出。父进程用 {kill.method} 终止 Worker {kill.pid}
            ，新进程 {resume.pid} 从 WAL 恢复。另一个窗口见
            <a className="ink-mint underline" href="#/outbox">
              网关已扣账、本地缺回执的强杀对照
            </a>
            。
          </p>
        </section>
        <div className="proof-pair">
          <SlotTimeline />
          <section className="panel" aria-label="真实分叉">
            <header className="panel-head">
              <h2 className="panel-title">
                <GitFork />
                从第 4 步分叉
              </h2>
              <span className="tag violet">#{fork.cut_seq}</span>
            </header>
            <p className="proof-desc">只改「拟定方案」的提示词，保持前三步上下文与父任务一致。</p>
            <blockquote>{record.fork_prompt}</blockquote>
            <p className="proof-note">
              继承 {fork.inherited.length} 步，重跑 {fork.rerun.length} 步，代理记录 {fork.http}{' '}
              次新请求。父任务内容未变，{record.integrity.replays} 条运行链已回放核验。
            </p>
          </section>
        </div>
        <section className="panel" aria-label="应用接入">
          <header className="panel-head">
            <h2 className="panel-title">
              <Layers />
              应用接入
            </h2>
            <a
              className="text-link"
              href={source + 'examples/README.md'}
              target="_blank"
              rel="noreferrer"
            >
              分层架构与接口 <ArrowUpRight size={14} />
            </a>
          </header>
          <p className="proof-desc">
            应用定义任务图与工具，内核负责调度、回执和恢复。以下两个示例使用离线模板，在仓库根目录运行即可。
          </p>
          <div className="proof-apps">
            <a href={source + 'examples/durable_deepresearch_dag.py'} target="_blank" rel="noreferrer">
              <strong>
                <Library size={16} />
                多路研究与补查 <ArrowUpRight size={14} />
              </strong>
              <span>并行查档 → 年份冲突补查 → 恢复与分叉</span>
              <code>python -m examples.durable_deepresearch_dag</code>
            </a>
            <a href={source + 'examples/durable_sql_pipeline_dag.py'} target="_blank" rel="noreferrer">
              <strong>
                <Database size={16} />
                只读 SQL 归因 <ArrowUpRight size={14} />
              </strong>
              <span>总额 → 渠道贡献 → 差额对账与熔断</span>
              <code>python -m examples.durable_sql_pipeline_dag</code>
            </a>
          </div>
        </section>
        <details className="panel proof-meta">
          <summary>模型摘要与复现命令</summary>
          <p>GGUF SHA-256</p>
          <code>{record.engine.sha256}</code>
          <p>
            {record.engine.build} · 本地只读核对 {record.proxy.length} 条代理记录
          </p>
          <code>python -m scripts.run_real_llm_recovery --verify</code>
        </details>
      </div>
    </>
  )
}
