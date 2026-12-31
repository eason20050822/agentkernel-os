import { lazy, Suspense } from 'react'
import { ArrowDownToLine, ArrowUpRight } from 'lucide-react'
import { docs, navigate, saveStudy, selection } from './outbox/data'
import { OrderReplay } from './outbox/OrderReplay'
import './outbox/outbox.css'

// The paired measurements are a second archive. The six-process study
// remains readable while the below-the-fold table and chart load.
const GridStudy = lazy(() => import('./outbox/GridStudy'))

export default function OutboxLab({ query }: { query: string }) {
  const { policy, scenario } = selection(query)
  return (
    <div className="outbox">
      <header className="title-row">
        <div className="page-title">
          <h1>副作用围栏与崩溃窗口实验室</h1>
          <span className="kicker">Study v3</span>
        </div>
        <div className="actions">
          <a
            className="btn ghost"
            href={docs + 'REAL_LLM_RECOVERY_REPORT.md#study-v3'}
            target="_blank"
            rel="noreferrer"
          >
            实机报告 <ArrowUpRight />
          </a>
          <button className="btn primary" onClick={saveStudy}>
            <ArrowDownToLine /> 导出实机记录
          </button>
        </div>
      </header>
      <div className="stack">
        <OrderReplay policy={policy} onPolicy={(next) => navigate(next, scenario)} />
        <Suspense
          fallback={
            <div className="panel ob-grid" role="status">
              正在读取逐轮对照…
            </div>
          }
        >
          <GridStudy scenario={scenario} onScenario={(next) => navigate(policy, next)} />
        </Suspense>
      </div>
    </div>
  )
}
