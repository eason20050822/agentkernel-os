import { ArrowDownToLine, ArrowUpRight, ChevronDown } from 'lucide-react'
import type Capture from '../../../../backend/chaos/outbox_failover.json'
import bytes from '../../../../backend/chaos/outbox_failover.json?raw'
import { downloadJSONText } from '../../data'
import { integer } from '../../format'
import { docs } from './data'

const study: typeof Capture = JSON.parse(bytes)
const { caught_up, stale, new_identity } = study.branches
const comparisons = [
  ['完整副本', caught_up],
  ['旧副本', stale],
  ['旧副本换标识', new_identity],
] as const

export function GatewayFailover() {
  return (
    <details className="ob-replica">
      <summary>
        <ChevronDown size={15} /> 网关切到旧副本，还能防双写吗？
      </summary>
      <div className="ob-measures">
        <div>
          <p>
            独立反例 · 种子 {study.seed}。原网关已入账 {caught_up.available} 单，旧副本只保留前{' '}
            {stale.available} 单。三组使用同一份 v3 内核快照，恢复前都没有本地支付回执。
          </p>
          <table className="ob-grid-table" aria-label="三种网关接管结果">
            <thead>
              <tr>
                <th scope="col">接管账本</th>
                <th scope="col">网关操作</th>
                <th scope="col">多扣</th>
                <th scope="col">挂起</th>
              </tr>
            </thead>
            <tbody>
              {comparisons.map(([name, branch]) => (
                <tr key={name}>
                  <th scope="row">{name}</th>
                  <td>{branch.operations}</td>
                  <td>{branch.duplicates}</td>
                  <td>{branch.held}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div>
          <h3>同一操作键，丢了去重记录</h3>
          <p>
            两个同标识副本都自动完成了 {stale.completed} 单。旧副本再次入账 {stale.duplicates} 笔，共{' '}
            {integer(stale.extra_cents)} 沙箱分。只统计接管后的新增入账，未重复计算复制的流水。
          </p>
          <p>
            显式更换账本标识后，请求摘要不再匹配，{new_identity.held}{' '}
            单全部挂起。内核无法自行发现同名网关丢失了历史。
          </p>
          <div className="actions">
            <button
              className="text-link"
              onClick={() => downloadJSONText(bytes, 'outbox_failover.json')}
            >
              <ArrowDownToLine size={14} /> 导出接管记录
            </button>
            <a
              className="text-link"
              href={docs + 'OUTBOX_PROTOCOL.md#gateway-failover'}
              target="_blank"
              rel="noreferrer"
            >
              复现反例 <ArrowUpRight size={14} />
            </a>
          </div>
        </div>
      </div>
    </details>
  )
}
