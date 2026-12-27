import { expect, test as base, type Page } from '@playwright/test'

export { expect }
export const apiPort = Number(process.env.AK_API_PORT || 8117)
export const liveBase = './?local=1&apiPort=' + apiPort
export const test = base.extend<{ monitor: void }>({
  monitor: [
    async ({ page }, use) => {
      const errors: string[] = []
      page.on('pageerror', (error) => errors.push(error.message))
      page.on('console', (msg) => {
        if (msg.type() === 'error' || msg.type() === 'warning') errors.push(msg.text())
      })
      page.on('response', (res) => {
        if (res.status() >= 400) errors.push(res.status() + ' ' + res.url())
      })
      await use()
      expect(errors, 'No console warnings, exceptions, or failed HTTP responses').toEqual([])
    },
    { auto: true },
  ],
})

export async function fits(page: Page) {
  const measure = await page.evaluate(() => ({
    width: document.documentElement.scrollWidth,
    screen: document.documentElement.clientWidth,
    height: document.documentElement.scrollHeight,
  }))
  expect(measure.width).toBeLessThanOrEqual(measure.screen + 1)
  expect(measure.height).toBeLessThan(4000)
}
