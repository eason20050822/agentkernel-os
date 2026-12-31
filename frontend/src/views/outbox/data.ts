import type { SideEffect } from '../../types'
import type Study from '../../../../backend/chaos/real_llm_outbox.json'
import type Results from '../../../../backend/chaos/outbox_results.json'
import rawStudy from '../../../../backend/chaos/real_llm_outbox.json?raw'
import { downloadJSONText, github } from '../../data'

// Both builds read the published bytes. Keep originals for export, including
// the JSON number representation used by the Python event hash chain.
export const record: typeof Study = JSON.parse(rawStudy)
export const saveStudy = () => downloadJSONText(rawStudy, 'real_llm_outbox.json')
export const docs = github + '/blob/main/docs/'

export const policies: Record<SideEffect, string> = {
  queryable: '可查询',
  idempotent: '支持幂等',
  non_idempotent: '不可查且不幂等',
}
export const policyKeys = Object.keys(policies) as SideEffect[]
export const scenarios = {
  AFTER_UPSTREAM_BEFORE_LOCAL_COMMIT: '已扣账，回执未提交',
  QUERY_ONLY: '已扣账，全部可查',
  ZOMBIE_STALE_WRITE: '幽灵 Worker 迟到',
  BEFORE_OUTBOX_COMMIT: '准备事务提交前中断',
  PREPARED_NO_SEND: '已准备，尚未发包',
  CLEAN: '无故障对照',
} satisfies Record<keyof typeof Results.cohorts, string>
export type Scenario = keyof typeof scenarios
export const scenarioKeys = Object.keys(scenarios) as Scenario[]
export type Arm = 'v2' | 'v3'
export function sample(policy: SideEffect, arm: Arm) {
  const evidence = record.cases.find((c) => c.policy === policy && c.arm === arm)!
  return { ...evidence, ...record.summary.comparisons[policy][arm] }
}
export type Sample = ReturnType<typeof sample>

export function selection(query: string) {
  const params = new URLSearchParams(query)
  const policy = policyKeys.find((k) => params.get('policy') === k) ?? 'queryable'
  const scenario = scenarioKeys.find((k) => params.get('window') === k) ?? scenarioKeys[0]
  return { policy, scenario }
}

export function navigate(policy: SideEffect, scenario: Scenario) {
  const q = new URLSearchParams()
  if (policy !== 'queryable') q.set('policy', policy)
  if (scenario !== scenarioKeys[0]) q.set('window', scenario)
  location.hash = '/outbox' + (q.size ? '?' + q : '')
}
