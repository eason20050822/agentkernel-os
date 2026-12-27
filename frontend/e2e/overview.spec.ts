import { expect, fits, test } from './fixture'

test('首页使用实际采样，在起点、播放和终点保持账目一致', async ({ page }) => {
  await page.goto('./#/overview')
  await expect(page.getByRole('heading', { name: '内核总览' })).toBeVisible()
  await fits(page)
  const slider = page.getByRole('slider', { name: '回放进度' })
  const throughput = page.locator('.kpi').nth(1)
  await page.getByRole('button', { name: '回到开始' }).click()
  await expect(slider).toHaveValue('0')
  await expect(throughput).toContainText('已计量 0 tokens')
  await expect(page.locator('.event-row')).toHaveCount(0)
  await page.getByLabel('回放速度').selectOption('4')
  await page.locator('.title-row').getByRole('button', { name: '播放回放' }).click()
  await expect(page.locator('.event-row').first()).toBeVisible()
  await expect(page.locator('.overview-audit')).toContainText('已完成 15 / 15 个任务')
  await expect(page.getByRole('button', { name: '重新播放' })).toBeVisible()
  await expect(throughput).not.toContainText('已计量 0 tokens')
  await expect(slider).toHaveValue(String(await slider.getAttribute('max')))
  await fits(page)
  const scroller = page.locator('.event-rows')
  expect(
    await scroller.evaluate((el) => el.scrollHeight > el.clientHeight && el.clientHeight < 420),
  ).toBeTruthy()
})

test('回放支持键盘、时间窗、图例及内存说明', async ({ page }) => {
  await page.goto('./')
  const slider = page.getByRole('slider', { name: '回放进度' })
  await slider.press('End')
  await page.getByRole('button', { name: '2s', exact: true }).click()
  await expect(page.getByRole('button', { name: '2s', exact: true })).toHaveAttribute(
    'aria-pressed',
    'true',
  )
  const series = page.locator('.trend-legend > button')
  await series.first().click()
  await expect(series.first()).toHaveAttribute('aria-pressed', 'false')
  await series.last().click()
  await expect(series.first()).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('button', { name: '分页详情' }).click()
  await expect(page.getByRole('dialog')).toContainText('已归档 180 个步骤')
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).not.toBeVisible()
})

test('故障事件链接在刷新后仍指向相同的原始记录', async ({ page }) => {
  await page.goto('./#/overview')
  await page.getByLabel('筛选事件').selectOption('fault')
  const event = page.locator('.event-row').first()
  const op = await event.locator('.event-op').innerText()
  await event.click()
  await expect(page).toHaveURL(/#\/trace\?run=.+seq=\d+/)
  const seq = new URLSearchParams(new URL(page.url()).hash.split('?')[1]).get('seq')
  for (const reload of [false, true]) {
    if (reload) await page.reload()
    const selected = page.locator('.journal-row[aria-pressed=true]')
    await expect(selected).toContainText('#' + seq)
    await expect(selected).toContainText(op)
    await expect(page.locator('.event-json')).toContainText(op)
  }
})

test('帮助、数据来源提示和任务筛选通过可用入口到达追踪', async ({ page }) => {
  await page.goto('./')
  await page.getByRole('button', { name: '使用指南' }).click()
  await expect(page.getByRole('dialog')).toContainText('定位中断')
  await page.getByRole('button', { name: '关闭' }).click()
  await page.getByRole('button', { name: '选择数据来源' }).click()
  await expect(page.getByRole('dialog')).toContainText('start_local.ps1')
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: '选择任务' }).click()
  const filter = page.getByRole('textbox', { name: '筛选任务' })
  await filter.fill('no-such-record')
  await expect(page.getByText('没有匹配的任务')).toBeVisible()
  await filter.fill('数据仓库')
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /数据仓库/ })
    .first()
    .click()
  await expect(page.locator('.current-run')).toContainText('数据仓库同步延迟')
})

for (const width of [320, 375, 768, 1024, 1366, 1920]) {
  test('总览自适应 ' + width + 'px', async ({ page }) => {
    await page.setViewportSize({ width, height: 812 })
    await page.goto('./')
    await expect(page.locator('.kpi')).toHaveCount(4)
    await page.evaluate(() => document.fonts.ready)
    await fits(page)
    await expect(page.locator('.event-panel')).toBeVisible()
    await expect(page.getByRole('button', { name: '分页详情' })).toBeVisible()
    const overflow = await page
      .locator('.kpi, .event-row:first-child, .memory-layer, .panel-head')
      .evaluateAll((els) =>
        els.filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => el.className),
      )
    expect(overflow).toEqual([])
  })
}
