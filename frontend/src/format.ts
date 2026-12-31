import type { Fault, Policy, Scenario, Status } from './types'

export const integer = (n: number) => new Intl.NumberFormat('en-US').format(Math.round(n))
export const percent = (ratio: number | null, digits = 1) =>
  ratio == null ? '—' : (ratio * 100).toFixed(digits) + '%'
export const duration = (ms: number) =>
  ms >= 1000 ? (ms / 1000).toFixed(2) + ' s' : ms > 0 && ms < 1 ? '<1 ms' : Math.round(ms) + ' ms'
export const money = (nano: number, decimals = 4) => '$' + (nano / 1e9).toFixed(decimals)
export const tokens = (value: { input_tokens: number; output_tokens: number }) =>
  value.input_tokens + value.output_tokens
export const timeOf = (ms: number, millis = false) => {
  const date = new Date(ms)
  const hhmmss = [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((n) => String(n).padStart(2, '0'))
    .join(':')
  return hhmmss + (millis ? '.' + String(date.getMilliseconds()).padStart(3, '0') : '')
}
export const scenarios: Record<Scenario, string> = {
  gateway: '支付网关延迟突增',
  inference: '推理服务请求排队',
  warehouse: '数据仓库同步延迟',
}
export const statusText: Record<Status, string> = {
  pending: '排队中',
  running: '运行中',
  completed: '已完成',
  failed: '失败',
  crashed: '已中断',
  cancelled: '已取消',
  AMBIGUOUS_SIDE_EFFECT: '副作用待裁决',
}
export const faultText: Record<Fault, string> = {
  rate_limit: '429 限流',
  timeout: '504 超时',
  malformed_json: 'JSON 格式错误',
  tool_crash: '工具崩溃',
  worker_kill: '工作进程中断',
}
export const policyText: Record<Policy, string> = {
  fifo: 'FIFO',
  lru: 'LRU',
  importance: '重要性加权',
}
