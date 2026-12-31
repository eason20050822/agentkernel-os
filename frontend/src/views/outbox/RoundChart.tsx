import { useRef, useState } from 'react'
import { Crosshair, ZoomIn } from 'lucide-react'
import type { Scenario } from './data'
import { grid } from './grid'
import { WorkerRace } from './WorkerRace'

type Baseline = 'standard' | 'v2'
const names = { v2: 'v2', standard: 'Retry' }
const signed = (us: number) => (us > 0 ? '+' : '') + (us / 1000).toFixed(3)

// Each mark is one intact pair. Keep absolute times in integer microseconds
// until formatting, and use the same zero and scale in both directions.
export function RoundChart({ scenario, baseline }: { scenario: Scenario; baseline: Baseline }) {
  const rows = grid.cohorts[scenario].rounds
  const [index, setIndex] = useState(0)
  const [magnify, setMagnify] = useState(false)
  const slider = useRef<HTMLInputElement>(null)
  const count = rows.seeds.length
  const times = rows[baseline].time_us
  const gaps = rows.v3.time_us.map((t, i) => t - times[i])
  const peak = gaps.reduce((big, g, i) => (Math.abs(g) > Math.abs(gaps[big]) ? i : big), 0)
  const extent = Math.max(Math.abs(gaps[peak]), 1)
  // A single slow round can compress dozens of bars below one pixel.
  // The optional symmetric log scale keeps the peak and the original readings.
  const scale = (us: number) => (magnify ? Math.sign(us) * Math.log1p(Math.abs(us) / 1000) : us)
  const limit = scale(extent)
  const half = magnify ? Math.expm1(limit / 2) : extent / 2000
  const name = names[baseline]
  const decision = rows.metric === 'decision_p95_us'
  const label = (decision ? '判定' : '共同') + ' P95'
  const gap = signed(gaps[index]) + ' ms'
  return (
    <section className="ob-rounds" aria-labelledby="ob-rounds-title">
      <header>
        <h3 id="ob-rounds-title">
          {count} 轮{label}差值 · v3 − {name}
        </h3>
        <div className="actions">
          <button
            type="button"
            className="btn ghost ob-zoom"
            aria-pressed={magnify}
            onClick={() => setMagnify((value) => !value)}
          >
            <ZoomIn size={15} /> 放大小差值
          </button>
          <button type="button" className="btn ghost" onClick={() => setIndex(peak)}>
            <Crosshair size={15} /> 定位最大绝对差
          </button>
        </div>
      </header>
      <div className="ob-series">
        <div>
          <div className="ob-round-axis" aria-hidden="true">
            <small>+{(extent / 1000).toFixed(2)}</small>
            <small>+{half.toFixed(2)}</small>
            <small>0 ms</small>
            <small>−{half.toFixed(2)}</small>
            <small>−{(extent / 1000).toFixed(2)}</small>
          </div>
          <div className="ob-plot">
            <svg
              viewBox={'0 0 ' + count + ' 100'}
              preserveAspectRatio="none"
              aria-hidden="true"
              onClick={(e) => {
                const { left, width } = e.currentTarget.getBoundingClientRect()
                const column = Math.floor(((e.clientX - left) / width) * count)
                setIndex(Math.max(0, Math.min(count - 1, column)))
                slider.current?.focus({ preventScroll: true })
              }}
            >
              <rect x={index} width="1" height="100" fill="#96bbff36" />
              {[27, 73].map((y) => (
                <line
                  key={y}
                  x1="0"
                  x2={count}
                  y1={y}
                  y2={y}
                  stroke="var(--line)"
                  strokeDasharray="3 5"
                  vectorEffect="non-scaling-stroke"
                />
              ))}
              <line x1="0" x2={count} y1="50" y2="50" stroke="var(--wire)" strokeWidth="1" />
              {gaps.map((us, i) => {
                const dy = (scale(us) / limit) * 46
                return (
                  <rect
                    key={rows.seeds[i]}
                    x={i + 0.16}
                    y={50 - Math.max(0, dy)}
                    width="0.68"
                    height={Math.abs(dy)}
                    fill={us > 0 ? 'var(--amber)' : 'var(--mint)'}
                  />
                )
              })}
              <rect x={index + 0.05} width="0.9" height="3" fill="var(--blue)" />
            </svg>
            <input
              ref={slider}
              aria-label="查看配对轮次"
              type="range"
              min={0}
              max={count - 1}
              step={1}
              value={index}
              aria-valuetext={'种子 ' + rows.seeds[index] + '，' + label + ' 差值 ' + gap}
              onChange={(e) => setIndex(e.currentTarget.valueAsNumber)}
            />
          </div>
        </div>
        <div className="ob-batch">
          <div>
            <span>种子 {rows.seeds[index]}</span>
            <strong>{gap}</strong>
          </div>
          <table aria-label="选中种子的耗时与账本">
            <thead>
              <tr>
                <th scope="col">各 {grid.design.tasks} 单</th>
                <th scope="col">P95 · ms</th>
                <th scope="col">重复</th>
                <th scope="col">挂起</th>
              </tr>
            </thead>
            <tbody>
              {([baseline, 'v3'] as const).map((arm) => (
                <tr key={arm}>
                  <th scope="row">{arm === 'v3' ? 'v3' : name}</th>
                  <td>{(rows[arm].time_us[index] / 1000).toFixed(3)}</td>
                  <td>{rows[arm].duplicates[index]}</td>
                  <td>{rows[arm].held[index]}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p>{decision ? '含挂起，计时到入队为止' : '共同计时样本各 ' + rows.common[index] + ' 单'}</p>
        </div>
      </div>
      <p>
        {magnify ? '对称对数刻度（基准 1 ms），保留全部慢轮。' : '线性刻度。'}
        点选柱子、拖动滑块或按方向键查看。按种子编号从小到大排列，零线上方表示 v3{' '}
        {decision ? '更晚判定' : '更慢'}
        ，共 {gaps.filter((g) => g > 0).length} 轮。
      </p>
      {scenario === 'ZOMBIE_STALE_WRITE' && <WorkerRace index={index} />}
    </section>
  )
}
