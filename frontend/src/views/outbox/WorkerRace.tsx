import { useState } from 'react'
import { ChevronDown } from 'lucide-react'
import { integer } from '../../format'
import { grid } from './grid'

const races = grid.cohorts.ZOMBIE_STALE_WRITE.races
type Cut = 'request' | 'receipt'
type Evidence = (typeof races)[number]['v2' | 'v3'][Cut]

function Journal({ arm, order }: { arm: 'v2' | 'v3'; order: Evidence }) {
  return (
    <article aria-label={arm + ' 单笔流水'} className={'ob-account' + (arm === 'v2' ? ' red' : '')}>
      <header>
        <strong>
          {arm} · 累计 {integer(order.debited)} 分
        </strong>
        <span>网关最新 #{order.latest}</span>
      </header>
      <ol aria-label="按网关收到的顺序">
        {order.operations.map((op, i) => (
          <li key={i}>
            <span>
              {op.generation === 1 ? '旧' : '新'} Worker
              {op.token != null ? ' · 代次 ' + op.token : ''}
            </span>
            <code>
              {op.code} {op.outcome}
              {op.debit_id != null ? ' #' + op.debit_id : ''}
            </code>
          </li>
        ))}
      </ol>
      <footer>
        <span>
          内核接纳{order.attempt === 1 ? '旧' : '新'} Worker 的回执 #{order.accepted}
        </span>
        <strong>{order.accepted === order.latest ? '编号一致' : '编号不一致'}</strong>
      </footer>
    </article>
  )
}

export function WorkerRace({ index }: { index: number }) {
  const [cut, setCut] = useState<Cut>('request')
  const race = races[index]
  const sample = race.v3[cut]
  return (
    <section className="ob-race" aria-labelledby="ob-race-title">
      <header>
        <h4 id="ob-race-title">哪一端拦住了旧 Worker？</h4>
        <div className="segmented" role="group" aria-label="选择迟到位置">
          <button aria-pressed={cut === 'request'} onClick={() => setCut('request')}>
            旧请求迟到
          </button>
          <button aria-pressed={cut === 'receipt'} onClick={() => setCut('receipt')}>
            旧回执抢先
          </button>
        </div>
      </header>
      <p role="status">
        种子 {race.seed} · 订单 {sample.index} · {integer(sample.cents)} 分。
        {cut === 'request'
          ? 'v3 新 Worker 查到空账并取得执行许可。旧请求随后到达，网关拒绝了过期代次。'
          : '旧请求已入账，旧回执却在本地接管后抢先返回。v3 拒收旧回执，由新 Worker 查单回填。'}
      </p>
      <details>
        <summary>
          <ChevronDown size={15} /> 逐笔核对 v2 与 v3 的流水和回执
        </summary>
        <div className="ob-pair">
          <Journal arm="v2" order={race.v2[cut]} />
          <Journal arm="v3" order={sample} />
        </div>
        <p>
          取当前轮每种停顿位置编号最小的订单，按网关处理顺序排列。#
          是各自账本内的扣账编号，跨库不能按编号关联。切换上方轮次可核查其他订单。
        </p>
        <code>
          python -m scripts.inspect_outbox --window ZOMBIE_STALE_WRITE --seed {race.seed} --order{' '}
          {sample.index}
        </code>
      </details>
    </section>
  )
}
