import { useState } from 'react'
import {
  Ban,
  CheckCircle2,
  ChevronDown,
  CirclePause,
  ClipboardList,
  Cpu,
  Database,
  FileCheck2,
  ReceiptText,
  Repeat2,
  SearchCheck,
  ServerCrash,
  ShieldCheck,
  TriangleAlert,
} from 'lucide-react'
import { integer } from '../../format'
import type { SideEffect } from '../../types'
import { policies, policyKeys, record, sample, type Sample } from './data'

const explanations = {
  queryable: 'v2 找不到本地回执，再扣一次。v3 用原键查账，取回第一次的回执。',
  idempotent: '两边都重发了一次。上游识别同一个键，返回已存在的回执，两边都只扣一次。',
  non_idempotent: '上游没有去重和查账能力。v3 停在第 4 步，等人核实，后续通知草稿也不会生成。',
}

function LedgerCard({ run }: { run: Sample }) {
  const held = run.review_count > 0
  const doubled = run.duplicate_debits > 0
  const lookup = run.queries > 0
  const version = run.arm === 'v3' ? 'v3 · 副作用围栏' : 'v2 · 缺回执重试'
  const outcome = doubled ? '重复扣账' : held ? '待裁决' : '仅扣一次'
  const tone = doubled ? 'red' : held ? 'amber' : 'mint'
  const Icon = doubled ? TriangleAlert : held ? CirclePause : ShieldCheck
  const last = run.operations.at(-1)
  const finalLine = doubled
    ? '重发后再次入账'
    : held
      ? '停止重发'
      : lookup
        ? '查询命中原单'
        : last === 'REPLAYED'
          ? '上游返回原单'
          : '已入账'
  return (
    <article className={'ob-account ' + tone} aria-label={run.arm + ' 恢复结果'}>
      <header>
        <h3>{version}</h3>
        <span className={'tag ' + tone}>
          <Icon size={14} />
          {outcome}
        </span>
      </header>
      <div className="ob-balance">
        <strong>{integer(run.debited_cents)}</strong>
        <span>分 · {run.debits} 笔入账</span>
      </div>
      <div className="ob-entries" role="group" aria-label="上游扣账记录">
        {run.ledger.debits.map((debit) => (
          <span key={debit.id}>
            <ReceiptText size={15} />
            <b>#{debit.id}</b>
            {integer(debit.cents)} 分
          </span>
        ))}
        {run.debits === 1 && <span className="ob-no-entry">{held ? '没有再发送' : '没有新扣账'}</span>}
      </div>
      <footer>
        <span>{finalLine}</span>
        <span>
          执行 {run.executes} · 查询 {run.queries} · 完成 {run.completed_steps}/{record.steps.length} 步
        </span>
      </footer>
    </article>
  )
}

// Keep the four controls mounted through hash navigation. Replacing the
// focused button while switching policy would return keyboard focus to body.
const positions = ['intent', 'gateway', 'recovery', 'result'] as const

function FencePath({ run, policy }: { run: Sample; policy: SideEffect }) {
  const [selection, setSelection] = useState<Partial<Record<SideEffect, number>>>({})
  const stage = selection[policy] ?? 2
  const { kill, resume } = run.workers
  const held = run.review_count > 0
  const entry = run.ledger.orders[0]
  const first = run.intent_seq[0]
  const next = run.intent_seq[1]
  const stages = [
    {
      tag: 'INTENT',
      label: '准备意图',
      icon: ClipboardList,
      title: '#' + first + ' · INTENT_PREPARED',
      note: '请求摘要和代次在一次 WAL 事务中写好。提交成功后，工具才有发送许可。',
      fact: 'Idempotency-Key · ' + entry.key,
    },
    {
      tag: 'UPSTREAM',
      label: '网关入账',
      icon: Database,
      title: '网关已入账，本地仍缺回执',
      note:
        '代理扣住响应。只读连接看到 ' +
        kill.ledger_before.debits.length +
        ' 笔入账、' +
        kill.local_before.tool_receipts.length +
        ' 张本地工具回执，父进程随即终止 Worker。',
      fact: 'PID ' + kill.pid + ' · ' + kill.method + ' · ' + run.kill_gap_ms.toFixed(3) + ' ms',
    },
    held
      ? {
          tag: 'AMBIGUOUS',
          label: '转人工裁决',
          icon: CirclePause,
          title: 'AMBIGUOUS_SIDE_EFFECT',
          note: '意图已提交，无法证明外部是否执行。撤销旧许可，把订单放进人工队列，不再发请求。',
          fact: '队列代次 #' + run.decision_seq + ' · 待核实 ' + run.review_count + ' 单',
        }
      : run.queries
        ? {
            tag: 'RECONCILE',
            label: '查询原单',
            icon: SearchCheck,
            title: '新 Worker 先对账',
            note: '沿用同一个操作键，换用更高代次。网关查到原单并返回回执，恢复阶段没有新的扣账请求。',
            fact: 'X-Fencing-Token · ' + first + ' → ' + next,
          }
        : {
            tag: 'REPLAY',
            label: '同键重放',
            icon: Repeat2,
            title: '新 Worker 用同一键取回回执',
            note: '网关在扣账时持久化了去重记录。即便第二次执行请求已经到达，仍会返回第一次的回执。',
            fact: 'X-Fencing-Token · ' + first + ' → ' + next,
          },
    held
      ? {
          tag: 'BLOCKED',
          label: '阻断下游',
          icon: Ban,
          title: '等待独立证据',
          note: '确认原回执后才可继续。已取消的任务不会恢复。补偿需在外部完成，内核不会自动退款。',
          fact: '已完成 ' + run.completed_steps + ' 步 · 恢复期模型请求 0 次',
        }
      : {
          tag: 'COMMITTED',
          label: '提交回执',
          icon: FileCheck2,
          title: '#' + run.decision_seq + ' · tool.completed',
          note: '校验操作键、摘要和代次。把工具回执与已提交状态原子写入本地，再执行核对与通知草稿。',
          fact: 'PID ' + resume.pid + ' · ' + run.source + ' · ' + run.completed_steps + ' 步完成',
        },
  ]
  const selected = stages[stage]
  return (
    <div className={'ob-path' + (held ? ' held' : '')}>
      <h3 className="ob-flow-title">
        v3 状态流转 <span>选择节点查看证据</span>
      </h3>
      <ol className="ob-flow" aria-label="v3 状态流转">
        {stages.map(({ tag, label, icon: Icon }, index) => (
          <li key={positions[index]}>
            <button
              type="button"
              aria-pressed={stage === index}
              aria-controls="ob-explainer"
              onClick={() => setSelection((before) => ({ ...before, [policy]: index }))}
            >
              <Icon size={20} />
              <span>
                <b>{label}</b>
                <small>{tag}</small>
              </span>
            </button>
            {index === 1 && (
              <span className="ob-cut">
                <ServerCrash size={15} />
                强杀
              </span>
            )}
          </li>
        ))}
      </ol>
      <div id="ob-explainer" className="ob-explain" aria-live="polite" aria-atomic="true">
        <div>
          <strong>{selected.title}</strong>
          <p>{selected.note}</p>
        </div>
        <code>{selected.fact}</code>
      </div>
    </div>
  )
}

function Audit({ runs }: { runs: Sample[] }) {
  return (
    <details className="ob-audit">
      <summary>
        <ChevronDown size={16} /> 核对 HTTP 与本地 WAL <span>原始观测</span>
      </summary>
      <div className="ob-pair">
        {runs.map((run) => {
          const { kill, resume } = run.workers
          return (
            <div key={run.arm}>
              <h3>
                {run.arm} · PID {kill.pid} → {resume.pid}
              </h3>
              <p>
                强杀时 · #{run.cut_seq} {kill.local_before.last_event.kind} · 本地工具回执{' '}
                {kill.local_before.tool_receipts.length} 张
              </p>
              <p>
                网关已入账 {kill.ledger_before.debits.length} 笔 · 代理收到响应后{' '}
                {run.kill_gap_ms.toFixed(3)} ms 强杀
              </p>
              <p>
                操作键 <code>{run.ledger.orders[0].key}</code>
              </p>
              <ol>
                {run.payment_proxy.map((req, i) => (
                  <li key={req.seq}>
                    <code>
                      {req.generation === 1 ? '中断前' : '恢复后'} · POST /{req.action}
                      {'X-Fencing-Token' in req.headers && ' · #' + req.headers['X-Fencing-Token']}
                    </code>
                    <span>
                      {req.status} · {run.operations[i]} ·{' '}
                      {req.delivery === 'withheld' ? '响应被拦截' : '响应交付'}
                    </span>
                  </li>
                ))}
              </ol>
              <p>
                恢复事件 #{run.recover_seq} → {run.review_count ? '待裁决' : '本地回执'} #
                {run.decision_seq}
              </p>
              <p>
                模型 POST {run.model_posts} 次 · 前三步重复 {run.repeated_prefix} 次 · 重启{' '}
                {run.restart_ms.toFixed(1)} ms
              </p>
              <p>首次支付请求 SHA-256</p>
              <code className="ob-hash">{run.payment_proxy[0].request_sha256}</code>
              <p>末事件哈希</p>
              <code className="ob-hash">{run.local.head_hash}</code>
            </div>
          )
        })}
      </div>
      <p>
        代理拦住首次成功响应，父进程核对两份 WAL
        后才强杀。重启计时包含新进程启动和后续推理，挂起时计到入队。每种组合各跑一次。
      </p>
    </details>
  )
}

export function OrderReplay({
  policy,
  onPolicy,
}: {
  policy: SideEffect
  onPolicy: (p: SideEffect) => void
}) {
  const v2 = sample(policy, 'v2')
  const v3 = sample(policy, 'v3')
  return (
    <section className="panel ob-study" aria-labelledby="ob-orders">
      <header className="ob-heading">
        <div>
          <h2 id="ob-orders" className="panel-title">
            <Cpu /> 本机 7B 强杀实证
            <span className="tag violet">只读回放</span>
          </h2>
          <p>
            Qwen2.5-Coder 7B · {record.summary.kills} 次进程强杀 · 沙箱订单{' '}
            {integer(record.summary.amount_cents)} 分，无真实资金流转
          </p>
        </div>
        <div className="segmented ob-policies" role="group" aria-label="上游能力">
          {policyKeys.map((p) => (
            <button key={p} aria-pressed={policy === p} onClick={() => onPolicy(p)}>
              {policies[p]}
            </button>
          ))}
        </div>
      </header>
      <div className="ob-pair">
        <LedgerCard run={v2} />
        <LedgerCard run={v3} />
      </div>
      <div className="ob-outcome" role="status">
        <CheckCircle2 size={16} />
        {explanations[policy]}
      </div>
      <FencePath run={v3} policy={policy} />
      <Audit runs={[v2, v3]} />
    </section>
  )
}
