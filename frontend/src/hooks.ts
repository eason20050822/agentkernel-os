import { useEffect, useState } from 'react'
import { api, ApiError, apiRoot, readTrace, recording } from './data'
import { finalStatus } from './traceUtils'
import type { ActivityEvent, Fleet, Mode, RunSummary, Sample, SchedulerInfo, Trace, View } from './types'

export type Navigate = (view: View, run?: string, step?: string, seq?: number) => void

function routeFromHash() {
  const [key, query] = location.hash.replace(/^#\/?/, '').split('?')
  const view: View =
    key === 'trace' || key === 'fork' || key === 'chaos' || key === 'outbox' ? key : 'overview'
  const search = new URLSearchParams(query)
  return {
    view,
    query: query ?? '',
    evidence: view === 'chaos' && search.get('evidence') === '7b',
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
  }, [route.view, route.run, route.evidence])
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
  const [reconnecting, setReconnecting] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    const path = '/runs/' + encodeURIComponent(id)
    let events: EventSource | undefined
    let timer = 0
    let watchdog = 0
    let active = false
    let dirty = false
    let stopped = false
    let failures = 0
    setError('')
    setReconnecting(false)
    setTrace(undefined)
    if (!id) return () => controller.abort()

    function closeStream() {
      const current = events
      events = undefined
      current?.close()
      clearTimeout(watchdog)
    }
    function stop() {
      stopped = true
      closeStream()
      clearTimeout(timer)
    }
    function schedule(ms: number) {
      // One pending read per run. A burst of spans should not starve the timer.
      if (stopped || timer) return
      timer = window.setTimeout(() => {
        timer = 0
        void refresh()
      }, ms)
    }
    function retry() {
      closeStream()
      setReconnecting(true)
      schedule(Math.min(5000, 500 * 2 ** Math.min(failures++, 4)))
    }
    function follow(head: number) {
      // The journal snapshot is authoritative. Ignore any queued events from
      // a stale connection and resume after the newest *read* sequence.
      if (!events) {
        const stream = new EventSource(apiRoot + path + '/events?after=' + head)
        events = stream
        stream.onmessage = () => {
          if (events === stream) schedule(100)
        }
        stream.addEventListener('end', () => {
          if (events !== stream) return
          closeStream()
          clearTimeout(timer)
          timer = 0
          void refresh()
        })
        stream.onerror = () => {
          if (events === stream) retry()
        }
      }
      // Some proxies silently drop an idle stream. A slow read-only fallback
      // prevents a completed or cancelled run from staying live forever.
      clearTimeout(watchdog)
      watchdog = window.setTimeout(() => schedule(0), 5000)
    }

    async function refresh() {
      if (stopped) return
      if (active) {
        dirty = true
        return
      }
      active = true
      try {
        const data = mode === 'live' ? await api<Trace>(path, { signal }) : await readTrace(id)
        if (stopped) return
        setTrace(data)
        setError('')
        setReconnecting(false)
        failures = 0
        if (mode === 'replay' || finalStatus(data)) stop()
        else if (data.status === 'AMBIGUOUS_SIDE_EFFECT') {
          // A held run ends its stream but it can resume after local review.
          closeStream()
          schedule(5000)
        } else follow(data.head_seq)
      } catch (e) {
        if (stopped) return
        const permanent = e instanceof ApiError && e.status < 500 && ![408, 429].includes(e.status)
        if (mode === 'live' && !permanent) {
          retry()
        } else {
          stop()
          setReconnecting(false)
          setError(e instanceof Error ? e.message : '轨迹读取失败')
        }
      } finally {
        active = false
        if (dirty && !stopped) {
          dirty = false
          schedule(0)
        }
      }
    }
    void refresh()
    return () => {
      stop()
      controller.abort()
    }
  }, [mode, id])
  return { trace: trace?.run_id === id ? trace : undefined, error, reconnecting }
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
