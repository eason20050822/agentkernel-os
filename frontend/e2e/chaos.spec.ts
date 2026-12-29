import type { Locator, Page } from '@playwright/test'
import { readFile } from 'node:fs/promises'
import { test, expect, fits } from './fixture'
import type published from '../src/data/tuning.json'
import type { Benchmark, Rates } from '../src/types'

const faults = {
  rate_limit: '429 限流',
  timeout: '504 超时',
  malformed_json: 'JSON 格式错误',
  tool_crash: '工具崩溃',
  worker_kill: '工作进程中断',
}
const keys = Object.keys(faults) as (keyof Rates)[]
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const slider = (page: Page, key: keyof Rates) =>
  page.getByRole('slider', { name: faults[key], exact: true })
const pct = (n: number | null, places = 1) => (n === null ? '—' : (100 * n).toFixed(places) + '%')
const elapsed = (n: number) =>
  n >= 1000 ? (n / 1000).toFixed(2) + ' s' : n > 0 && n < 1 ? '<1 ms' : Math.round(n) + ' ms'
type Result = Pick<Benchmark, 'config' | 'runners'>

async function download(page: Page, source: 'measured'): Promise<Benchmark>
async function download(page: Page, source: 'estimate'): Promise<Result>
async function download(page: Page, source: 'measured' | 'estimate') {
  const pending = page.waitForEvent('download')
  await button(page, '导出结果').click()
  const file = await pending
  expect(file.suggestedFilename()).toBe('chaos-' + source + '.json')
  const data = JSON.parse(await readFile(await file.path(), 'utf8'))
  if (source === 'measured') {
    expect(data).toEqual(JSON.parse(await readFile('src/data/benchmark.json', 'utf8')))
  }
  if (source === 'estimate') {
    expect(data.source).toBe('browser simulation')
    expect(data.limitations).toMatch(/Memory benchmark excluded/i)
    expect(data).not.toHaveProperty('vmm')
    expect(data).not.toHaveProperty('audit')
  }
  return data
}

async function checkControls(page: Page, rates: Rates) {
  await expect(page.getByRole('slider')).toHaveCount(keys.length)
  for (const key of keys) {
    const input = slider(page, key)
    const shown = Number((rates[key] * 100).toFixed(1)) + '%'
    await expect(input).toHaveValue(String(rates[key]))
    await expect(input).toHaveAttribute('aria-valuetext', shown)
    await expect(page.locator('.fault-row').filter({ has: input }).locator('b')).toHaveText(shown)
  }
}

async function checkBars(chart: Locator, values: (number | null)[]) {
  // Recharts only draws labels for non-zero bars. The accessible label covers every value.
  const visible = values.filter((n) => n !== null && n !== 0).map((n) => pct(n))
  await expect(chart.locator('svg')).toBeVisible()
  await expect(chart.locator('.recharts-label')).toHaveText(visible)
}

async function checkResults(page: Page, { config, runners }: Result) {
  expect(runners.map((r) => r.key)).toEqual(['naive', 'retry', 'kernel'])
  const names = { naive: 'Naive', retry: 'Retry', kernel: 'Kernel' }
  const chart = page.locator('.architecture-bench').getByRole('img')
  await expect(chart).toHaveAttribute(
    'aria-label',
    runners
      .map((r) => `${names[r.key]} 任务生存率 ${pct(r.survival)} 综合费用节省 ${pct(r.cost_saving)}`)
      .join('；'),
  )
  await checkBars(chart, [...runners.map((r) => r.survival), ...runners.map((r) => r.cost_saving)])
  const kernel = runners[2]
  await expect(page.locator('.bench-facts b')).toHaveText([
    `${kernel.completed} / ${config.tasks}`,
    pct(kernel.cost_saving),
    pct(kernel.cache_hit_rate),
    `${kernel.duplicate_llm + kernel.duplicate_tools} 次`,
  ])
  const ledger = page.locator('.bench-ledger')
  await expect(ledger.locator('thead th')).toHaveText([
    '架构',
    '完成率',
    'P50',
    'P95',
    '成功 / 秒',
    '总 Token',
    '单次成功费用',
    '恢复次数',
    '重复模型 / 工具',
  ])
  await expect(ledger.locator('tbody tr')).toHaveCount(runners.length)
  await expect(ledger.locator('.bench-caption')).toContainText(
    `避免重算 ${kernel.replay_tokens.toLocaleString('en-US')} tokens。缓存另节省 ${kernel.cache_saved_tokens.toLocaleString('en-US')} tokens`,
  )
  for (const r of runners) {
    expect(r.tasks).toBe(config.tasks)
    expect(r.survival).toBeCloseTo(r.completed / r.tasks, 5)
    const row = ledger
      .getByRole('row')
      .filter({ has: page.getByRole('rowheader', { name: r.label, exact: true }) })
    await expect(row.getByRole('cell')).toHaveText([
      pct(r.survival, 0),
      elapsed(r.latency_ms.p50),
      elapsed(r.latency_ms.p95),
      r.throughput.toFixed(2),
      r.tokens.toLocaleString('en-US'),
      r.cost_per_success_usd === null ? '—' : '$' + r.cost_per_success_usd.toFixed(5),
      String(r.recoveries),
      `${r.duplicate_llm} / ${r.duplicate_tools}`,
    ])
  }
}

async function checkMemory(page: Page, data: Benchmark) {
  const memory = page.locator('.bench-memory')
  const policies = { fifo: 'FIFO', lru: 'LRU', importance: '重要性加权' }
  expect(data.vmm.map((row) => row.policy).sort()).toEqual(Object.keys(policies).sort())
  await expect(memory.getByRole('img')).toHaveAttribute(
    'aria-label',
    data.vmm
      .map(
        (row) =>
          `${policies[row.policy]} L1 驻留率 ${pct(row.l1_residency_rate)} 关键事实召回率 ${pct(row.recall_rate)}`,
      )
      .join('；'),
  )
  await checkBars(memory.getByRole('img'), [
    ...data.vmm.map((row) => row.l1_residency_rate),
    ...data.vmm.map((row) => row.recall_rate),
  ])
  await expect(memory.locator('tbody tr > *')).toHaveText(
    data.vmm.flatMap((row) => [
      policies[row.policy],
      String(row.evictions),
      String(row.faults),
      row.compression_ratio.toFixed(2) + '×',
      row.p95_ms.toFixed(3) + ' ms',
    ]),
  )
}

async function simulate(page: Page) {
  await button(page, '运行浏览器推演').click()
  await expect(page.locator('.architecture-bench .tag')).toContainText('浏览器推演')
  await expect(page.getByText(/参数已变更/)).toBeHidden()
  const result = await download(page, 'estimate')
  await checkControls(page, result.config.rates)
  await checkResults(page, result)
  return result
}

test.beforeEach(async ({ page }) => {
  await page.goto('./#/chaos')
  await expect(page.getByRole('heading', { name: '混沌实验室' })).toBeVisible()
  await expect(button(page, '标准')).toHaveAttribute('aria-pressed', 'true')
})

for (const width of [375, 1440]) {
  test('公开调优数据与归档一致 ' + width + 'px', async ({ page }) => {
    await page.setViewportSize({ width, height: width === 375 ? 812 : 900 })
    const evidence = page.getByRole('region', { name: '版本与调度对照' })
    const tuning: typeof published = JSON.parse(await readFile('src/data/tuning.json', 'utf8'))
    const values = [tuning.standard, tuning.tuning, tuning.holdout]
    await expect(evidence.locator('dd')).toHaveText(
      values.flatMap((row) => [
        elapsed(row.success_p95.baseline).replace(' s', '') + ' → ' + elapsed(row.success_p95.candidate),
        row.success_p95.median_delta_pct.toFixed(1) + '%',
        row.llm_calls.baseline + ' → ' + row.llm_calls.candidate,
        '$' + row.cost_usd.baseline.toFixed(4) + ' → $' + row.cost_usd.candidate.toFixed(4),
      ]),
    )
    await expect(evidence).toContainText('模型调用共 ' + tuning.holdout.duplicate_llm + ' 次')
    await page.evaluate(() => document.fonts.ready)
    await fits(page)
    expect(await evidence.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
  })
}

test('实测导出与三组账本、架构图及独立内存对照一致', async ({ page }) => {
  const data = await download(page, 'measured')
  await expect(page.locator('.architecture-bench .tag')).toHaveText(
    `内核实测 · ${data.config.tasks} 任务`,
  )
  await checkControls(page, data.config.rates)
  await checkResults(page, data)
  await expect(page.getByText(/P50 .* P95 包含排队与失败任务/)).toBeVisible()
  await checkMemory(page, data)
  await fits(page)
})

test('五个滑块各自更新，运行前保留实测，运行后只导出本地推演', async ({ page }) => {
  const apiCalls: string[] = []
  page.on('request', (request) => {
    if (new URL(request.url()).pathname.startsWith('/api/')) apiCalls.push(request.url())
  })
  const original = await download(page, 'measured')
  const rates = {
    rate_limit: 0.005,
    timeout: 0.015,
    malformed_json: 0.025,
    tool_crash: 0.035,
    worker_kill: 0.045,
  }
  await button(page, '无故障').click()
  for (const key of keys) await slider(page, key).fill(String(rates[key]))
  await checkControls(page, rates)
  await expect(page.locator('.bench-control [aria-pressed=true]')).toHaveCount(0)
  await expect(page.getByText(/参数已变更/)).toBeVisible()
  expect(await download(page, 'measured')).toEqual(original)
  const result = await simulate(page)
  expect(result.config).toEqual({ ...original.config, rates })
  expect(apiCalls).toEqual([])
})

test('高强度推演不改变独立对照，标准预设只改参数，恢复实测还原整份报告', async ({ page }) => {
  const original = await download(page, 'measured')
  await button(page, '高强度').click()
  await expect(button(page, '高强度')).toHaveAttribute('aria-pressed', 'true')
  const result = await simulate(page)
  for (const key of keys) expect(result.config.rates[key]).toBeGreaterThan(original.config.rates[key])
  await checkMemory(page, original)
  await button(page, '标准').click()
  await checkControls(page, original.config.rates)
  await expect(page.getByText(/参数已变更/)).toBeVisible()
  expect(await download(page, 'estimate')).toEqual(result)
  await button(page, '高强度').click()
  await button(page, '恢复实测').click()
  await expect(button(page, '标准')).toHaveAttribute('aria-pressed', 'true')
  await checkControls(page, original.config.rates)
  await expect(page.locator('.architecture-bench .tag')).toContainText('内核实测')
  await expect(page.getByText(/参数已变更/)).toBeHidden()
  await checkResults(page, original)
  expect(await download(page, 'measured')).toEqual(original)
})

test('无故障时三组全部完成且没有恢复或重复调用', async ({ page }) => {
  await button(page, '无故障').click()
  await expect(button(page, '无故障')).toHaveAttribute('aria-pressed', 'true')
  const { config, runners } = await simulate(page)
  for (const key of keys) expect(config.rates[key]).toBe(0)
  for (const runner of runners) {
    expect(runner.completed).toBe(config.tasks)
    expect(runner.recoveries + runner.duplicate_llm + runner.duplicate_tools).toBe(0)
  }
})

test('全部故障 100% 时无成功任务，无分母的费用与节省率显示为空值', async ({ page }) => {
  for (const key of keys) await slider(page, key).press('End')
  const { config, runners } = await simulate(page)
  for (const key of keys) expect(config.rates[key]).toBe(1)
  for (const row of runners) {
    expect(row).toMatchObject({
      completed: 0,
      throughput: 0,
      cost_per_success_usd: null,
      cost_saving: null,
    })
    expect(row.latency_ms).toMatchObject({ success_p50: null, success_p95: null })
  }
  await expect(page.getByRole('main')).not.toContainText(/NaN|Infinity|undefined/)
})

test('375px 下可运行推演、横滚账本并从两个入口查看评测方法', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await button(page, '无故障').click()
  await simulate(page)
  await fits(page)
  const last = page.getByRole('columnheader', { name: '重复模型 / 工具' })
  await last.scrollIntoViewIfNeeded()
  await expect(last).toBeInViewport({ ratio: 0.95 })
  const modal = page.getByRole('dialog', { name: '如何阅读对照结果' })
  await button(page, '评测方法').click()
  await expect(modal).toContainText('单次成功费用还包含失败任务产生的费用')
  await expect(modal).toContainText('不执行真实数据库')
  await expect(modal.getByRole('link', { name: '查看完整报告' })).toHaveAttribute(
    'href',
    /\/docs\/CHAOS_BENCHMARK_REPORT\.md$/,
  )
  await page.keyboard.press('Escape')
  await expect(modal).toBeHidden()
  await button(page, '了解计量口径与实测限制').click()
  await expect(modal).toBeVisible()
  await modal.getByRole('button', { name: '关闭' }).click()
  await expect(modal).toBeHidden()
  await fits(page)
})
