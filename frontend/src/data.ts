import rawFleet from './data/fleet.json?raw'
import rawBenchmark from './data/benchmark.json?raw'
import type { Benchmark, Fleet, ForkRequest, Rates, Scenario, Trace, Policy } from './types'

export const recording: Fleet = JSON.parse(rawFleet)
export const benchmark: Benchmark = JSON.parse(rawBenchmark)
export const github = 'https://github.com/eason20050822/agentkernel-os'
export const localHost = ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)
const port = Number(new URLSearchParams(location.search).get('apiPort') || 8000)
export const apiRoot =
  'http://127.0.0.1:' + (Number.isInteger(port) && port > 0 && port < 65536 ? port : 8000) + '/api'
const traces = import.meta.glob<string>('./data/traces/*.json', { query: '?raw', import: 'default' })

export async function readTrace(id: string): Promise<Trace> {
  const loader = traces['./data/traces/' + id + '.json']
  if (!loader) throw new Error('找不到该次录制，请重新选择任务')
  return JSON.parse(await loader())
}

export class ApiError extends Error {
  readonly status: number
  constructor(status: number, detail: string) {
    super(detail)
    this.name = 'ApiError'
    this.status = status
  }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  if (!localHost) throw new Error('请先从本机工作台连接内核')
  const timeout = AbortSignal.timeout(12000)
  const response = await fetch(apiRoot + path, {
    ...init,
    headers: init.body ? { 'Content-Type': 'application/json' } : undefined,
    signal: init.signal ? AbortSignal.any([init.signal, timeout]) : timeout,
  })
  if (!response.ok) {
    const detail = (await response.json().catch(() => null))?.detail
    throw new ApiError(
      response.status,
      typeof detail === 'string' && detail.length < 160
        ? detail
        : '内核请求失败 · HTTP ' + response.status,
    )
  }
  return response.json()
}

export function startRun(params: {
  scenario: Scenario
  budget: number
  policy: Policy
  inject_demo: boolean
}) {
  return api<{ run_id: string }>('/runs', { method: 'POST', body: JSON.stringify(params) })
}

export function startFork(id: string, changes: ForkRequest) {
  return api<{ run_id: string }>('/runs/' + encodeURIComponent(id) + '/fork', {
    method: 'POST',
    body: JSON.stringify(changes),
  })
}

export interface BenchJob {
  benchmark_id: string
  status: 'running' | 'failed' | 'completed'
  done: number
  total: number
  phase: string
  result?: Benchmark
}

export function startBenchmark(rates: Rates) {
  return api<BenchJob>('/benchmarks', { method: 'POST', body: JSON.stringify({ rates }) })
}

export function downloadJSON(data: unknown, filename: string) {
  downloadJSONText(JSON.stringify(data, null, 2), filename)
}

// Export the archived numeric representation verbatim. Re-serializing a Python
// event with duration_ms=0.0 as 0 changes its journal digest.
export function downloadJSONText(content: string, filename: string) {
  const url = URL.createObjectURL(new Blob([content], { type: 'application/json' }))
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.append(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1500)
}
