import { text } from 'node:stream/consumers'
import { test, expect, fits } from './fixture'

test.beforeEach(async ({ page }) => {
  await page.goto('./#/trace')
  await expect(page.getByRole('heading', { name: '执行追踪', level: 1 })).toBeVisible()
})

test('静态火焰图支持缩放、展开子调用和复位', async ({ page }) => {
  await expect(page.getByRole('button', { name: '选择数据来源' })).toHaveText('静态回放')
  const timeline = page.getByRole('region', { name: '执行时间线' })
  const viewport = timeline.getByRole('region', { name: /步骤耗时图/ })
  const overflow = () => viewport.evaluate((el) => el.scrollWidth - el.clientWidth)
  await timeline.getByRole('button', { name: '放大时间线' }).click()
  await expect(timeline.getByText('2×')).toBeVisible()
  await expect.poll(overflow).toBeGreaterThan(0)
  await timeline.getByRole('button', { name: '全部展开' }).click()
  await expect(timeline.getByText('第 2 次执行')).toBeVisible()
  await expect(timeline.getByRole('button', { name: /收起评估回滚/, expanded: true })).toBeVisible()
  await timeline.getByRole('button', { name: '全部收起' }).click()
  await expect(timeline.getByText('第 2 次执行')).toHaveCount(0)
  await timeline.getByRole('button', { name: '适应宽度' }).click()
  await expect.poll(overflow).toBe(0)
  expect((await page.requests()).some((r) => new URL(r.url()).pathname.startsWith('/api/'))).toBe(false)
  await fits(page)
})

test('崩溃标记定位事件，刷新深链后仍可从原步骤检查点分叉', async ({ page }) => {
  await page.getByRole('button', { name: '制定排查计划', exact: true }).click()
  await expect(page.getByRole('heading', { name: /制定排查计划 plan/ })).toBeVisible()
  await page.getByRole('button', { name: '崩溃' }).click()
  const crash = page.getByRole('button', { name: /run\.crashed runtime$/, pressed: true })
  const inspector = page.getByRole('complementary')
  await page.getByRole('heading', { name: '最终输出' }).scrollIntoViewIfNeeded()
  await expect(crash).toBeInViewport()
  const seq = await crash.getByText(/^#\d+$/).innerText()
  const query = new URLSearchParams(new URL(page.url()).hash.split('?')[1])
  expect(query.get('step')).toBe('mitigation')
  expect(query.get('seq')).toBe(seq.slice(1))
  const start = page.getByRole('button', { name: /step\.started mitigation$/ })
  const checkpoint = 'CP ' + (await start.getByText(/^#\d+$/).innerText())
  await expect(inspector.getByText(checkpoint, { exact: true })).toBeVisible()
  await page.reload()
  await expect(crash).toBeVisible()
  await inspector.getByText('事件 ' + seq + ' · run.crashed').click()
  expect(JSON.parse(await inspector.locator('pre').innerText())).toMatchObject({
    run_id: query.get('run'),
    seq_id: Number(seq.slice(1)),
    kind: 'run.crashed',
    payload: { step: 'mitigation' },
  })
  await inspector.getByRole('button', { name: '从此处分叉' }).click()
  await expect(page.getByRole('heading', { name: '评估回滚 ' + checkpoint })).toBeVisible()
})

test('异常、当前步骤和全部事件筛选与所选日志联动', async ({ page }) => {
  const started = page.getByRole('button', { name: /step\.started metrics$/ })
  const killed = page.getByRole('button', { name: /worker\.killed mitigation$/ })
  await page.getByRole('button', { name: '异常', exact: true }).click()
  await expect(started).toHaveCount(0)
  await expect(killed).toBeVisible()
  await page.getByRole('button', { name: /llm\.failed metrics$/ }).click()
  await expect(page.getByRole('heading', { name: /对比延迟 metrics/ })).toBeVisible()
  await page.getByRole('button', { name: '当前步骤' }).click()
  await expect(started).toBeVisible()
  await expect(killed).toHaveCount(0)
  await expect(page.getByRole('button', { name: /llm\.failed metrics$/, pressed: true })).toBeVisible()
  await page.getByRole('button', { name: '全部', exact: true }).click()
  await expect(killed).toBeVisible()
  await expect(started).toBeVisible()
})

test('DAG 选中步骤后同步检查器、日志和火焰图', async ({ page }) => {
  await page.getByRole('button', { name: 'DAG' }).click()
  const graph = page.getByRole('region', { name: '步骤依赖图' })
  const node = graph.getByRole('button', { name: /^分析原因，/ })
  await node.click()
  await expect(node).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByRole('heading', { name: /分析原因 triage/ })).toBeVisible()
  await expect(
    page.getByRole('button', { name: /step\.completed triage$/, pressed: true }),
  ).toBeVisible()
  await page.getByRole('button', { name: '火焰图' }).click()
  await expect(page.getByRole('button', { name: '分析原因', exact: true, pressed: true })).toBeVisible()
})

test('下载的 Chrome Trace 包含线程和耗时事件，并省略指令及输出', async ({ page }) => {
  const id = await page.getByRole('button', { name: '复制运行 ID' }).getAttribute('title')
  await page.getByRole('button', { name: '导出追踪' }).click()
  const pending = page.waitForEvent('download')
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Chrome Trace/ })
    .click()
  const file = await pending
  expect(file.suggestedFilename()).toBe(id + '.trace.json')
  const raw = await text(await file.createReadStream())
  const trace = JSON.parse(raw)
  expect(trace.displayTimeUnit).toBe('ms')
  expect(trace.traceEvents).toEqual(
    expect.arrayContaining([
      expect.objectContaining({ ph: 'M', name: 'thread_name' }),
      expect.objectContaining({
        ph: 'X',
        cat: 'step',
        ts: expect.any(Number),
        dur: expect.any(Number),
        args: expect.objectContaining({ step: 'mitigation', status: 'error' }),
      }),
    ]),
  )
  expect(raw).not.toMatch(/"(prompt|output)"\s*:/)
})

test.describe('375px 触屏', () => {
  test.use({ viewport: { width: 375, height: 812 }, hasTouch: true })
  test('筛选并切换任务后可查看新轨迹和依赖图', async ({ page }) => {
    await fits(page)
    await page.getByRole('button', { name: /支付网关延迟突增/ }).tap()
    const picker = page.getByRole('dialog', { name: '选择运行记录' })
    await picker.getByRole('textbox', { name: '筛选任务' }).fill('推理服务')
    await expect(picker.getByRole('button', { name: /支付网关/ })).toHaveCount(0)
    await picker
      .getByRole('button', { name: /推理服务请求排队/ })
      .first()
      .tap()
    await expect(picker).toBeHidden()
    await page.getByRole('button', { name: '拆分首包耗时', exact: true }).tap()
    await expect(page.getByRole('heading', { name: /拆分首包耗时 metrics/ })).toBeVisible()
    await fits(page)
    await page.getByRole('button', { name: 'DAG' }).tap()
    await expect(page.getByRole('button', { name: /^拆分首包耗时，/, pressed: true })).toBeInViewport()
    await fits(page)
  })
})
