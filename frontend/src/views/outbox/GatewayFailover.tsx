import { ArrowDownToLine, ArrowUpRight, ChevronDown } from 'lucide-react'
import type Capture from '../../../../backend/chaos/outbox_failover.json'
import bytes from '../../../../backend/chaos/outbox_failover.json?raw'
import type Backup from '../../../../backend/chaos/outbox_restore.json'
import backupBytes from '../../../../backend/chaos/outbox_restore.json?raw'
import { downloadJSONText } from '../../data'
import { integer } from '../../format'
import { docs } from './data'

const study: typeof Capture = JSON.parse(bytes)
const restore: typeof Backup = JSON.parse(backupBytes)
const { intact, old, advanced, checked } = restore.branches
const recoveries = [
  ['日志完整', intact],
  ['旧备份', old],
  ['先跑只读任务', advanced],
  ['加发包前核账', checked],
] as const
const { caught_up, stale, new_identity } = study.branches
const comparisons = [
  ['完整副本', caught_up],
  ['旧副本', stale],
  ['旧副本换标识', new_identity],
] as const

export function GatewayFailover() {
  return (
    <details className="ob-continuity ob-replica">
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
                  <td className={branch.duplicates ? 'ob-extra' : undefined}>{branch.duplicates}</td>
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

export function LocalRestore() {
  return (
    <details className="ob-continuity ob-restore">
      <summary>
        <ChevronDown size={15} /> 本地库回档后，代次更大就安全吗？
      </summary>
      <div className="ob-measures">
        <div>
          <p>
            独立反例 · 网关保留全部 {restore.original_orders} 笔入账。旧备份只有任务定义，缺少{' '}
            {old.missing} 条支付意图。四组都使用同一批订单和模拟模型。
          </p>
          <table className="ob-grid-table" aria-label="四种本地恢复结果">
            <thead>
              <tr>
                <th scope="col">本地恢复</th>
                <th scope="col">网关操作</th>
                <th scope="col">多扣</th>
                <th scope="col">完成</th>
              </tr>
            </thead>
            <tbody>
              {recoveries.map(([name, branch]) => (
                <tr key={name}>
                  <th scope="row">{name}</th>
                  <td>{branch.operations}</td>
                  <td className={branch.duplicates ? 'ob-extra' : undefined}>{branch.duplicates}</td>
                  <td>{branch.completed}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div>
          <h3>一次只读任务改变了支付结果</h3>
          <p>
            从旧备份按原顺序恢复，网关拒绝复用相同代次，{old.held} 单待审。先跑一次只读任务，新增{' '}
            {advanced.probe_events} 条事件，代次随之提高。支付全部完成，却多记了{' '}
            {integer(advanced.extra_cents)} 沙箱分。
          </p>
          <p>
            最后一组在支付调度前用独立流水核对操作键、代次与请求摘要。缺少意图，脚本阻止了{' '}
            {checked.blocked} 单启动。这一步需要可信、完整的外部记录。
          </p>
          <div className="actions">
            <button
              className="text-link"
              onClick={() => downloadJSONText(backupBytes, 'outbox_restore.json')}
            >
              <ArrowDownToLine size={14} /> 导出回档记录
            </button>
            <a
              className="text-link"
              href={docs + 'OUTBOX_PROTOCOL.md#local-restore'}
              target="_blank"
              rel="noreferrer"
            >
              核对回档证据 <ArrowUpRight size={14} />
            </a>
          </div>
        </div>
      </div>
    </details>
  )
}
