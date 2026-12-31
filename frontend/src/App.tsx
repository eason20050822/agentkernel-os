import { lazy, Suspense, useEffect, useState } from 'react'
import {
  ArrowUpRight,
  ChartNoAxesGantt,
  ChevronDown,
  CircleHelp,
  Database,
  FlaskConical,
  GitFork,
  LayoutDashboard,
  LoaderCircle,
  Plus,
  RadioTower,
  ServerOff,
  ShieldCheck,
  Workflow,
} from 'lucide-react'
import { github, localHost } from './data'
import { go, useFleet, useReplay, useRoute, useTrace } from './hooks'
import type { Mode, View } from './types'
import { Help, ModeDialog, PickRun, StartDialog } from './components/Session'
import { Overview } from './views/Overview'
import './shell.css'

const TraceView = lazy(() => import('./views/TraceView').then((m) => ({ default: m.TraceView })))
const ForkLab = lazy(() => import('./views/ForkLab').then((m) => ({ default: m.ForkLab })))
const ChaosLab = lazy(() => import('./views/ChaosLab').then((m) => ({ default: m.ChaosLab })))
const OutboxLab = lazy(() => import('./views/OutboxLab'))

const tabs = [
  { key: 'overview', title: '内核总览', icon: LayoutDashboard },
  { key: 'trace', title: '执行追踪', icon: ChartNoAxesGantt },
  { key: 'fork', title: '时间旅行', icon: GitFork },
  { key: 'chaos', title: '混沌实验室', icon: FlaskConical },
  { key: 'outbox', title: '副作用围栏', icon: ShieldCheck },
] as const
type Dialog = 'mode' | 'pick' | 'help' | 'start' | null

export default function App() {
  const mode: Mode =
    localHost && new URLSearchParams(location.search).get('local') === '1' ? 'live' : 'replay'
  const route = useRoute()
  const { fleet, failed } = useFleet(mode)
  const time = useReplay(mode === 'replay' && route.view === 'overview')
  const [modal, open] = useState<Dialog>(null)
  const [lastId, setLastId] = useState('')
  useEffect(() => {
    if (route.run) setLastId(route.run)
  }, [route.run])
  const view = route.view
  const isTask = view === 'fork' || view === 'trace'
  const id = route.run || lastId || fleet?.runs[0]?.run_id || ''
  const { trace, error, reconnecting } = useTrace(mode, isTask ? id : '')
  const close = () => open(null)
  const pick = () => open('pick')
  const start = () => open(mode === 'live' ? 'start' : 'pick')
  const href = (target: View) => {
    const params = new URLSearchParams()
    if (target === 'trace' || target === 'fork') {
      if (id) params.set('run', id)
      if (isTask && route.step) params.set('step', route.step)
    }
    return '#/' + target + (params.size ? '?' + params : '')
  }
  useEffect(() => {
    const title = route.evidence ? '真实 7B 强杀续传实证' : tabs.find((item) => item.key === view)!.title
    document.title = title + ' · AgentKernel OS'
  }, [view, route.evidence])

  return (
    <>
      <a
        href="#content"
        className="skip-to"
        onClick={(e) => {
          e.preventDefault()
          document.getElementById('content')?.focus()
        }}
      >
        跳到内容
      </a>
      <header className="topbar">
        <div className="layout mast">
          <a className="brand" href="#/overview" aria-label="AgentKernel OS 首页">
            <svg viewBox="0 0 38 38" width="35" height="35" fill="none" aria-hidden="true">
              <path
                d="m3 24.5 16 8.6 16-8.6M3 18l16 8.6L35 18"
                stroke="currentColor"
                strokeWidth="2.6"
                strokeLinejoin="round"
              />
              <path
                fillRule="evenodd"
                d="M2 11.9 19 3l17 8.9L19 21 2 11.9Zm11.7.1 5.3 2.8 5.3-2.8L19 9.2 13.7 12Z"
                fill="currentColor"
              />
            </svg>
            <span>AgentKernel</span>
            <b>OS</b>
          </a>
          <nav className="main-nav" aria-label="主导航">
            {tabs.map(({ key, title, icon: Icon }) => (
              <a key={key} href={href(key)} aria-current={key === view ? 'page' : undefined}>
                <Icon size={17} />
                {title}
              </a>
            ))}
          </nav>
          <div className="top-tools">
            <button
              className={'mode-switch ' + (failed ? 'is-failed' : '')}
              onClick={() => open('mode')}
              aria-label="选择数据来源"
            >
              {mode === 'replay' ? <Database size={14} /> : <RadioTower size={14} />}
              {mode === 'replay' ? '静态回放' : failed ? '连接中断' : '本机内核'}
              <ChevronDown size={14} />
            </button>
            <div className="vrule" />
            <a
              className="repo-link"
              href={github}
              target="_blank"
              rel="noreferrer"
              aria-label="GitHub 仓库"
            >
              GitHub
              <ArrowUpRight size={14} />
            </a>
            <button
              className="icon-btn ghost help-btn"
              title="使用指南"
              aria-label="使用指南"
              onClick={() => open('help')}
            >
              <CircleHelp />
            </button>
          </div>
        </div>
      </header>
      <main id="content" tabIndex={-1} className="layout content">
        {failed && (
          <div className="failure-note" role="alert">
            <ServerOff size={18} />
            本机内核未连接，正在重试。<button onClick={() => open('mode')}>查看启动说明</button>
          </div>
        )}
        {isTask && !failed && reconnecting && (
          <div className="failure-note" role="status">
            <ServerOff size={18} />
            轨迹连接中断，正在从最近的事件继续同步。
          </div>
        )}
        <Suspense
          fallback={
            <div className="empty">
              <LoaderCircle className="spin" />
              正在加载面板
            </div>
          }
        >
          {view === 'overview' && fleet && (
            <Overview mode={mode} fleet={fleet} time={time} onStart={start} />
          )}
          {view === 'chaos' && <ChaosLab mode={mode} showEvidence={route.evidence} />}
          {view === 'outbox' && <OutboxLab query={route.query} />}
          {view !== 'chaos' && view !== 'outbox' && !fleet && !failed && (
            <div className="empty">
              <LoaderCircle className="spin" />
              正在连接本机内核
            </div>
          )}
          {isTask && fleet && !id && (
            <div className="panel empty">
              <Workflow />
              <strong>还没有运行记录</strong>
              <p>启动一个任务，观察它从调度到提交的全过程。</p>
              <button className="btn primary" onClick={start}>
                <Plus />
                新建运行
              </button>
            </div>
          )}
          {isTask &&
            id &&
            !trace &&
            (error ? (
              <div className="panel empty">
                <strong>无法载入轨迹</strong>
                <p>{error}</p>
                <button className="btn" onClick={pick}>
                  切换任务
                </button>
              </div>
            ) : (
              <div className="empty">
                <LoaderCircle className="spin" />
                读取事件日志
              </div>
            ))}
          {view === 'trace' && trace && (
            <TraceView
              key={trace.run_id}
              mode={mode}
              trace={trace}
              step={route.step}
              seq={route.seq}
              onPick={pick}
            />
          )}
          {view === 'fork' && trace && (
            <ForkLab key={trace.run_id} mode={mode} trace={trace} step={route.step} onPick={pick} />
          )}
        </Suspense>
      </main>
      <footer className="layout page-foot">
        <span>
          AgentKernel OS <b>·</b>{' '}
          {view === 'outbox'
            ? '7B 强杀与沙箱账本归档'
            : route.evidence
              ? '本机 7B 推理归档'
              : mode === 'replay'
                ? '模拟器实测回放'
                : fleet?.provider.startsWith('sim')
                  ? '本机模拟器'
                  : '本机服务'}
        </span>
        <button onClick={() => go('chaos')}>基准与方法</button>
      </footer>
      {modal === 'mode' && <ModeDialog mode={mode} onClose={close} />}
      {modal === 'pick' && fleet && (
        <PickRun
          runs={fleet.runs}
          current={isTask ? id : undefined}
          view={view === 'fork' ? 'fork' : 'trace'}
          onClose={close}
        />
      )}
      {modal === 'help' && <Help mode={mode} onClose={close} />}
      {modal === 'start' && fleet && <StartDialog provider={fleet.provider} onClose={close} />}
    </>
  )
}
