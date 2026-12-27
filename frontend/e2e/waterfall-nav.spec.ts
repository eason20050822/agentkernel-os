import type { Locator, Page } from '@playwright/test'
import { test, expect, fits } from './fixture'

const plot = (page: Page) => page.getByRole('region', { name: /步骤耗时图/ })
const zoom = (page: Page) => page.locator('.wf-zoom span')
const chosen = (page: Page) => page.locator('.wf-block[aria-current="true"]')
const journal = (page: Page, name: RegExp) => page.getByRole('button', { name })
const seq = async (row: Locator) => (await row.getByText(/^#\d+$/).innerText()).slice(1)

async function position(page: Page) {
  return plot(page).evaluate((viewport) => {
    const width = viewport.querySelector('.wf-axis .wf-track')!.getBoundingClientRect().width
    const visible = width - (viewport.scrollWidth - viewport.clientWidth)
    return { left: viewport.scrollLeft, visible, middle: (viewport.scrollLeft + visible / 2) / width }
  })
}

async function expectCentered(page: Page) {
  await expect
    .poll(() =>
      chosen(page).evaluate((bar) => {
        const row = bar.closest('.wf-row')!
        const left = row.querySelector('.wf-left')!.getBoundingClientRect().right
        const right = row.querySelector('.wf-time')!.getBoundingClientRect().left
        const box = bar.getBoundingClientRect()
        const viewport = row.closest('.wf-viewport')!
        const delta = (box.right + box.left - right - left) / 2
        const limit = viewport.scrollWidth - viewport.clientWidth
        // Calls close to the origin or the end cannot always be centered.
        const target = Math.max(0, Math.min(limit, viewport.scrollLeft + delta))
        return Math.abs(viewport.scrollLeft - target)
      }),
    )
    .toBeLessThan(3)
}

test.beforeEach(async ({ page }) => {
  await page.goto('./#/trace')
  await expect(plot(page)).toBeVisible()
})

test('失败调用按日志顺序循环，键盘浏览固定列时保持时间位置', async ({ page }) => {
  const errors = journal(page, /(?:llm\.failed|tool\.failed|worker\.killed) \w+$/)
  const ids = await Promise.all((await errors.all()).map(seq))
  expect(ids.length).toBeGreaterThan(1)
  const current = page.locator('.journal-row[aria-pressed=true]').getByText(/^#\d+$/)
  await plot(page).focus()
  for (const id of [...ids, ids[0]]) {
    await page.keyboard.press('n')
    await expect(current).toHaveText('#' + id)
    await expect(zoom(page)).not.toHaveText('1×')
    await expect(chosen(page)).toHaveClass(/wf-state-error/)
    await expectCentered(page)
    await expect(plot(page).locator('.wf-name:focus')).toBeInViewport()
  }
  await page.keyboard.press('Shift+n')
  await expect(current).toHaveText('#' + ids.at(-1))
  await page.keyboard.press('f')
  await expect(current).toHaveText('#' + ids.at(-1))
  await expectCentered(page)
  const labels = plot(page).locator('.wf-name')
  const before = await position(page)
  await page.keyboard.press('Home')
  await expect(labels.first()).toBeFocused()
  await page.keyboard.press('ArrowDown')
  await expect(labels.nth(1)).toBeFocused()
  await page.keyboard.press('ArrowUp')
  await expect(labels.first()).toBeFocused()
  await page.keyboard.press('End')
  await expect(labels.last()).toBeFocused()
  expect((await position(page)).left).toBe(before.left)
  await page.keyboard.press('0')
  await expect(zoom(page)).toHaveText('1×')
  await fits(page)
})

test('同一步骤的失败、重试与再次调用分别定位，双击和 F 聚焦对应子调用', async ({ page }) => {
  const failed = journal(page, /llm\.failed metrics$/)
  const retry = journal(page, /retry\.scheduled metrics$/).first()
  const resumed = journal(page, /llm\.started metrics$/).last()
  await failed.click()
  const row = plot(page).locator('.wf-detail.wf-selected')
  await expect(row.locator('.wf-block')).toHaveClass(/wf-state-error/)
  await row.locator('.wf-block').dblclick()
  await expect(zoom(page)).not.toHaveText('1×')
  await expectCentered(page)
  await retry.click()
  await expect(row.locator('.wf-block')).toHaveClass(/wf-retry/)
  await row.locator('.wf-name').press('f')
  await expectCentered(page)
  await resumed.click()
  await expect(row.locator('.wf-block')).not.toHaveClass(/wf-retry/)
  await expect(row.locator('.wf-block')).toHaveClass(/wf-state-ok/)
  await page.getByRole('button', { name: '聚焦所选调用' }).click()
  await expectCentered(page)
  expect(new URLSearchParams(new URL(page.url()).hash.split('?')[1]).get('seq')).toBe(await seq(resumed))
})

test('拖动不改选中事件，连续缩放与窗口变窄时保留平移后的中心', async ({ page }) => {
  await journal(page, /worker\.killed mitigation$/).click()
  await chosen(page).dblclick()
  await expectCentered(page)
  const initial = await position(page)
  const selection = page.url()
  const box = (await chosen(page).boundingBox())!
  const x = box.x + box.width / 2
  const y = box.y + box.height / 2
  await page.mouse.move(x, y)
  await page.mouse.down()
  await page.mouse.move(x - initial.visible / 5, y, { steps: 6 })
  await page.mouse.up()
  expect(page.url()).toBe(selection)
  const panned = await position(page)
  expect(panned.left).toBeGreaterThan(initial.left + initial.visible / 6)
  await plot(page).focus()
  for (const key of ['=', '=', '-']) {
    await page.keyboard.press(key)
    expect((await position(page)).middle).toBeCloseTo(panned.middle, 3)
  }
  await page.setViewportSize({ width: 375, height: 812 })
  await expect.poll(async () => (await position(page)).middle).toBeCloseTo(panned.middle, 3)
  const narrow = await position(page)
  await page.keyboard.press('ArrowLeft')
  expect(Math.abs(narrow.left - (await position(page)).left - narrow.visible / 4)).toBeLessThan(2)
  await page.keyboard.press('ArrowRight')
  await page.keyboard.press('0')
  await expect(zoom(page)).toHaveText('1×')
  expect((await position(page)).left).toBe(0)
  await fits(page)
})

test('Alt 加滚轮以指针下的时刻缩放，高倍率只绘制附近刻度', async ({ page }) => {
  const axis = plot(page).locator('.wf-axis .wf-track')
  const box = (await axis.boundingBox())!
  const x = Math.round(box.x + box.width / 3)
  const atPointer = async () => {
    const track = (await axis.boundingBox())!
    return (x - track.x) / track.width
  }
  const anchor = await atPointer()
  await page.mouse.move(x, box.y + box.height / 2)
  await page.keyboard.down('Alt')
  for (const factor of [2, 4, 8]) {
    await page.mouse.wheel(0, -100)
    await expect(zoom(page)).toHaveText(factor + '×')
    expect(await atPointer()).toBeCloseTo(anchor, 3)
  }
  await page.keyboard.up('Alt')
  await plot(page).focus()
  for (let i = 0; i < 8; i++) await page.keyboard.press('=')
  await expect(page.getByRole('button', { name: '放大时间线' })).toBeDisabled()
  expect(await axis.locator('span').count()).toBeLessThan(Math.ceil(box.width / 50) * 4 + 2)
  await page.keyboard.press('0')
  await expect(zoom(page)).toHaveText('1×')
})

test.describe('窄屏触控', () => {
  test.use({ viewport: { width: 375, height: 812 }, hasTouch: true })
  test('单击图例定位失败，聚焦和复位均可触控', async ({ page }) => {
    await page.getByRole('button', { name: '下一个失败调用' }).tap()
    await expect(chosen(page)).toHaveClass(/wf-state-error/)
    await expectCentered(page)
    await page.getByRole('button', { name: '适应宽度' }).tap()
    await expect(zoom(page)).toHaveText('1×')
    await page.getByRole('button', { name: '聚焦所选调用' }).tap()
    await expect(zoom(page)).not.toHaveText('1×')
    await expectCentered(page)
    await fits(page)
    await page.getByRole('button', { name: '适应宽度' }).tap()
    await expect.poll(() => plot(page).evaluate((el) => el.scrollWidth - el.clientWidth)).toBe(0)
    await fits(page)
  })
})
