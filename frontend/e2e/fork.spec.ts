import { json } from 'node:stream/consumers'
import type { Page } from '@playwright/test'
import type { Trace } from '../src/types'
import { test, expect, fits } from './fixture'

interface Comparison {
  source: 'recorded' | 'projection'
  original: Trace
  branch: Trace
}

async function exportComparison(page: Page) {
  const pending = page.waitForEvent('download')
  await page.getByRole('button', { name: '导出分支对比' }).click()
  const download = await pending
  expect(download.suggestedFilename()).toMatch(/^fork-.*\.json$/)
  return (await json(await download.createReadStream())) as Comparison
}

async function pickRun(page: Page, title: string, index = 0) {
  await page.getByRole('button', { name: '支付网关延迟突增' }).click()
  const picker = page.getByRole('dialog', { name: '选择运行记录' })
  await picker.getByRole('textbox', { name: '筛选任务' }).fill(title)
  await picker.getByRole('button', { name: title }).nth(index).click()
}

const create = (page: Page) => page.getByRole('button', { name: '创建分支 B' }).click()
const prompt = (page: Page) => page.getByRole('textbox', { name: '分叉指令' })
const fault = (page: Page) => page.getByRole('combobox', { name: '注入一次故障' })
const output = (page: Page, letter: 'A' | 'B') =>
  page.locator('.compare .branch-' + letter + ' .diff-text')
const checkpoint = (page: Page, name: string) =>
  page.getByRole('complementary').getByRole('button', { name })

test.beforeEach(async ({ page }) => {
  await page.goto('./#/fork')
  await expect(page.getByRole('heading', { name: '时间旅行' })).toBeVisible()
})

test.afterEach(async ({ page }) => {
  const urls = (await page.requests()).map((request) => request.url())
  expect(urls.filter((url) => new URL(url).pathname.startsWith('/api/'))).toEqual([])
})

// The first run of each scenario has a recorded child in the replay bundle.
for (const [title, instruction] of [
  ['支付网关延迟突增', '只读核对新旧版本'],
  ['推理服务请求排队', '观察排队长度'],
  ['数据仓库同步延迟', '核对分区位点与幂等条件'],
]) {
  test('录制分支保留实际执行和超时重试记录 · ' + title, async ({ page }) => {
    await pickRun(page, title)
    await expect(prompt(page)).toHaveValue(new RegExp(instruction))
    await expect(page.getByRole('button', { name: 'Fast', pressed: true })).toBeVisible()
    await expect(fault(page)).toHaveValue('timeout')
    await create(page)

    await expect(page.getByRole('heading', { name: /分支对比.*后端实跑录制/ })).toBeVisible()
    await expect(output(page, 'B').locator('mark').filter({ hasText: instruction })).toBeVisible()
    await expect(output(page, 'B')).toContainText('暂不变更')
    const { source, original, branch } = await exportComparison(page)
    expect(source).toBe('recorded')
    expect(original.title).toBe(title)
    expect(branch).toMatchObject({
      parent_id: original.run_id,
      fork_step: 'report',
      status: 'completed',
    })
    expect(branch.run_id).not.toBe(original.run_id)
    expect(branch.events.some((e) => e.kind.startsWith('memory.'))).toBe(true)
    expect(branch.events.filter((e) => e.kind === 'retry.scheduled')).toMatchObject([
      { step: 'report', payload: { phase: 'llm', reason: 'timeout' } },
    ])
    const receipt = branch.events.find((e) => e.kind === 'llm.completed' && e.step === 'report')
    expect(receipt?.payload).toMatchObject({ tier: 'fast', attempt: 2 })
    await expect(output(page, 'B')).toHaveText(receipt!.payload.output!)
  })
}

test('切换计费范围只影响 A，展开逐步差异区分继承与改写', async ({ page }) => {
  await create(page)
  const { original, branch } = await exportComparison(page)
  const cut = original.state.steps.report.start!
  expect(branch.fork_seq).toBe(cut)
  const cost = (letter: 'A' | 'B') => page.locator('.compare .branch-' + letter + ' .branch-cost strong')
  function bill(trace: Trace, from = 0) {
    const events = trace.events.filter((e) => e.seq_id >= from)
    const tokens = events.reduce((n, e) => n + e.input_tokens + e.output_tokens, 0)
    const nano = events.reduce((n, e) => n + e.cost_nano, 0)
    return [tokens.toLocaleString('en-US'), '$' + (nano / 1e9).toFixed(6), /\d/]
  }
  const suffix = page.getByRole('button', { name: '从检查点起' })
  await expect(suffix).toHaveAttribute('aria-pressed', 'true')
  await expect(cost('A')).toHaveText(bill(original, cut))
  await expect(cost('B')).toHaveText(bill(branch))
  await page.getByRole('button', { name: '整条分支' }).click()
  await expect(suffix).toHaveAttribute('aria-pressed', 'false')
  await expect(cost('A')).toHaveText(bill(original))
  await expect(cost('B')).toHaveText(bill(branch))
  await suffix.click()
  await expect(cost('A')).toHaveText(bill(original, cut))

  const inherited = page.getByRole('button', { name: /制定排查计划.*继承/ })
  await inherited.click()
  await expect(inherited).toHaveAttribute('aria-expanded', 'true')
  await expect(page.locator('.compare-row .diff-text')).toHaveCount(2)
  await expect(page.locator('.compare-row mark')).toHaveCount(0)
  await inherited.click()
  await page.getByRole('button', { name: /提交处置建议.*有变化/ }).click()
  await expect(
    page.locator('.compare-row .branch-A mark').filter({ hasText: '小流量回滚' }),
  ).toBeVisible()
  await expect(page.locator('.compare-row .branch-B mark').filter({ hasText: '暂不变更' })).toBeVisible()
  await fits(page)
})

test('单独编辑指令切换至推演，导出不改写 A，载入录制参数可复现原分叉', async ({ page }) => {
  await create(page)
  const baseline = await exportComparison(page)
  await page.getByRole('button', { name: '修改参数' }).click()
  await prompt(page).fill('   ')
  await expect(page.getByRole('button', { name: '创建分支 B' })).toBeDisabled()
  const instruction = '先列出异常时段的样本数量'
  await prompt(page).fill(instruction)
  await expect(page.getByText('浏览器推演', { exact: true })).toBeVisible()
  await create(page)
  await expect(page.getByRole('heading', { name: /分支对比.*浏览器推演/ })).toBeVisible()
  await expect(output(page, 'B')).toContainText(instruction)
  await expect(output(page, 'A')).not.toContainText(instruction)
  const edited = await exportComparison(page)
  expect(edited.source).toBe('projection')
  expect(edited.original).toEqual(baseline.original)
  expect(edited.branch.spec.steps.find((s) => s.key === 'report')?.prompt).toBe(instruction)
  await page.getByRole('button', { name: '修改参数' }).click()
  await expect(prompt(page)).toHaveValue(instruction)
  await page.getByRole('button', { name: '载入录制参数' }).click()
  await create(page)
  expect(await exportComparison(page)).toEqual(baseline)
})

test('覆盖工具证据并注入一次崩溃，重试后使用指定模型，换检查点清除结果和参数', async ({ page }) => {
  await checkpoint(page, '核对发布').click()
  await page.getByRole('button', { name: 'Strong' }).click()
  await fault(page).selectOption({ label: '工具崩溃' })
  const override = page.getByRole('checkbox', { name: '覆盖工具返回' })
  await override.check()
  const tool = page.getByRole('textbox', { name: '新工具返回' })
  await expect(tool).toHaveValue(/发布/)
  const replacement = '最近两周未发布，连接池配置不变'
  await tool.fill(replacement)
  await create(page)
  await expect(output(page, 'B')).toContainText(replacement)
  await expect(output(page, 'B')).toContainText('暂无回滚依据')
  await expect(output(page, 'A')).not.toContainText(replacement)
  const { original, branch } = await exportComparison(page)
  expect(branch.fork_seq).toBe(original.state.steps.change.start)
  expect(branch.spec.steps.find((s) => s.key === 'change')).toMatchObject({
    tier: 'strong',
    tool_result: replacement,
  })
  expect(JSON.stringify(original)).not.toContain(replacement)
  const events = branch.events.filter((e) => e.step === 'change')
  expect(events.filter((e) => e.kind === 'retry.scheduled')).toMatchObject([
    { payload: { phase: 'tool', reason: 'tool_crash' } },
  ])
  expect(events.find((e) => e.kind === 'tool.completed')?.payload).toMatchObject({
    output: replacement,
    attempt: 2,
  })
  expect(events.find((e) => e.kind === 'llm.completed')?.payload.tier).toBe('strong')

  await checkpoint(page, '制定排查计划').click()
  await expect(page.getByRole('heading', { name: /制定排查计划/ })).toBeVisible()
  await expect(page.getByRole('heading', { name: /分支对比/ })).toHaveCount(0)
  await expect(prompt(page)).toHaveValue(original.spec.steps.find((s) => s.key === 'plan')!.prompt)
  await expect(page.getByRole('button', { name: '自动', pressed: true })).toBeVisible()
  await expect(fault(page)).toHaveValue('')
  await expect(fault(page).getByRole('option', { name: '工具崩溃' })).toHaveCount(0)
  await expect(override).toHaveCount(0)
  await checkpoint(page, '核对发布').click()
  await expect(override).toBeVisible()
  await expect(override).not.toBeChecked()
  await expect(tool).toHaveCount(0)
})

test('同名任务未预录分叉时，还原参数后复用原结果且无新增费用', async ({ page }) => {
  await pickRun(page, '支付网关延迟突增', 1)
  await expect(page.getByText('浏览器推演', { exact: true })).toBeVisible()
  const initial = await prompt(page).inputValue()
  await prompt(page).fill('只读核对恢复指标')
  await page.getByRole('button', { name: 'Fast' }).click()
  await fault(page).selectOption({ label: '429 限流' })
  await page.getByRole('checkbox', { name: '覆盖工具返回' }).check()
  await page.getByRole('button', { name: '还原' }).click()
  await expect(prompt(page)).toHaveValue(initial)
  await expect(page.getByRole('button', { name: '自动', pressed: true })).toBeVisible()
  await expect(fault(page)).toHaveValue('')
  await expect(page.getByRole('checkbox', { name: '覆盖工具返回' })).not.toBeChecked()
  await expect(page.getByRole('button', { name: '载入录制参数' })).toHaveCount(0)
  await create(page)
  await expect(page.getByRole('button', { name: /提交处置建议.*相同/ })).toBeVisible()
  await expect(output(page, 'B')).toHaveText(await output(page, 'A').innerText())
  await expect(page.locator('.compare mark')).toHaveCount(0)
  const { source, branch } = await exportComparison(page)
  expect(source).toBe('projection')
  expect(branch.state).toMatchObject({ cost_nano: 0, input_tokens: 0, output_tokens: 0 })
  expect(branch.events.some((e) => e.kind === 'cache.hit' && e.step === 'report')).toBe(true)
})

test('375px 下拉切换检查点，可在工作进程恢复后展开差异', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  const select = page.getByRole('combobox', { name: '选择检查点' })
  await select.selectOption('plan')
  await expect(page.getByRole('heading', { name: /制定排查计划/ })).toBeVisible()
  await prompt(page).fill('只读核对高峰样本')
  await fault(page).selectOption({ label: '工作进程中断' })
  await fits(page)
  await create(page)
  await expect(output(page, 'B')).toContainText('只读核对高峰样本')
  const row = page.getByRole('button', { name: /制定排查计划.*有变化/ })
  await row.click()
  await expect(row).toHaveAttribute('aria-expanded', 'true')
  await fits(page)
  const { branch } = await exportComparison(page)
  expect(branch.state.recoveries).toBe(1)
  expect(branch.events.filter((e) => e.step === 'plan' && e.kind === 'llm.completed')).toHaveLength(1)
  await select.selectOption('report')
  await expect(page.getByText('后端实跑录制', { exact: true })).toBeVisible()
  await fits(page)
})
