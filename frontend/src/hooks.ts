import { useEffect, useState } from 'react'
import { api, apiRoot, readTrace, recording } from './data'
import type { ActivityEvent, Fleet, Mode, RunSummary, Sample, SchedulerInfo, Trace, View } from './types'

export type Navigate = (view: View, run?: string, step?: string, seq?: number) => void

function routeFromHash() {
  const [key, query] = location.hash.replace(/^#\/?/, '').split('?')
  const view: View = key === 'trace' || key === 'fork' || key === 'chaos' ? key : 'overview'
  const search = new URLSearchParams(query)
  return {
    view,
    run: search.get('run') ?? '',
    step: search.get('step') ?? '',
    seq: Number(search.get('seq')),
  }
}

export const go: Navigate = (view, run, step, seq) => {
  const search = new URLSearchParams()
  if (run) search.set('run', run)
  if (step) search.set('step', step)
  if (seq) search.set('seq', String(seq))
  location.hash = '/' + view + (search.size ? '?' + search.toString() : '')
}

export function useRoute() {
  const [route, setRoute] = useState(routeFromHash)
  useEffect(() => {
    const change = () => setRoute(routeFromHash())
    window.addEventListener('hashchange', change)
    return () => window.removeEventListener('hashchange', change)
  }, [])
  useEffect(() => {
    window.scrollTo({ top: 0 })
  }, [route.view, route.run])
  return route
}

interface RuntimeInfo {
  sample: Sample
  scheduler: SchedulerInfo
  log: ActivityEvent[]
  provider: string
}

export function useFleet(mode: Mode) {
  const [live, setLive] = useState<Fleet>()
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    if (mode !== 'live') return
    const controller = new AbortController()
    let timer = 0
    async function poll() {
      let delay = 540
      try {
        const init = { signal: controller.signal }
        const [state, runs] = await Promise.all([
          api<RuntimeInfo>('/runtime', init),
          api<RunSummary[]>('/runs', init),
        ])
        if (controller.signal.aborted) return
        setLive((prev) => ({
          provider: state.provider,
          scheduler: state.scheduler,
          log: state.log,
          runs,
          branches: {},
          samples: [...(prev?.samples ?? []).slice(-119), state.sample],
        }))
        setFailed(false)
        if (!state.sample.active_runs) delay = 1200
      } catch {
        if (controller.signal.aborted) return
        setFailed(true)
        delay = 3000
      }
      timer = window.setTimeout(poll, delay)
    }
    void poll()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [mode])
  return { fleet: mode === 'live' ? live : recording, failed: mode === 'live' && failed }
}

export function useTrace(mode: Mode, id: string) {
  const [trace, setTrace] = useState<Trace>()
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let events: EventSource | undefined
    let timer = 0
    let active = false
    let dirty = false
    setError('')
    setTrace(undefined)
    if (!id) return () => controller.abort()
    async function refresh() {
      if (active) {
        dirty = true
        return
      }
      active = true
      try {
        const data =
          mode === 'live'
            ? await api<Trace>('/runs/' + encodeURIComponent(id), { signal })
            : await readTrace(id)
        if (signal.aborted) return
        setTrace(data)
        setError('')
        const finished = ['completed', 'cancelled', 'failed'].includes(data.status)
        if (finished) {
          events?.close()
        } else if (!events && mode === 'live') {
          events = new EventSource(
            apiRoot + '/runs/' + encodeURIComponent(id) + '/events?after=' + data.head_seq,
          )
          events.onmessage = () => {
            if (!timer)
              timer = window.setTimeout(() => {
                timer = 0
                void refresh()
              }, 100)
          }
          events.addEventListener('end', () => {
            events?.close()
            void refresh()
          })
          events.onerror = () => {
            if (!timer)
              timer = window.setTimeout(() => {
                timer = 0
                void refresh()
              }, 1500)
          }
        }
      } catch (e) {
        if (!signal.aborted) setError(e instanceof Error ? e.message : '轨迹读取失败')
      } finally {
        active = false
        if (dirty && !signal.aborted) {
          dirty = false
          void refresh()
        }
      }
    }
    void refresh()
    return () => {
      controller.abort()
      events?.close()
      clearTimeout(timer)
    }
  }, [mode, id])
  return { trace: trace?.run_id === id ? trace : undefined, error }
}

export function useReplay(active: boolean) {
  const samples = recording.samples
  const origin = samples[0].at_ms
  const length = samples.at(-1)!.at_ms - origin
  const [at, setAt] = useState(Math.round(length * 0.67))
  const [playing, play] = useState(false)
  const [speed, setSpeed] = useState(1)
  useEffect(() => {
    if (!active || !playing) return
    let prev = performance.now()
    const tick = window.setInterval(() => {
      const now = performance.now()
      const dt = (now - prev) * speed
      prev = now
      setAt((t) => Math.min(length, t + dt))
    }, 50)
    return () => clearInterval(tick)
  }, [playing, active, speed, length])
  useEffect(() => {
    if (at >= length || !active) play(false)
  }, [at, length, active])
  const index = samples.findLastIndex((s) => s.at_ms <= origin + at)
  return {
    playing,
    speed,
    at,
    length,
    index: Math.max(0, index),
    setSpeed,
    toggle: () => {
      if (at >= length) setAt(0)
      play(!playing)
    },
    seek: (target: number) => {
      play(false)
      setAt(Math.max(0, Math.min(length, target)))
    },
  }
}
export type Replay = ReturnType<typeof useReplay>
