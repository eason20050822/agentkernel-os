// Regenerate the README from the built replay, without a running API.
import { chromium, expect } from '@playwright/test'
import { mkdir } from 'node:fs/promises'
import { resolve } from 'node:path'
import { preview } from 'vite'

const dir = resolve('../docs/images')
await mkdir(dir, { recursive: true })
const server = await preview({
  preview: { host: '127.0.0.1', port: 4371, open: false, strictPort: true },
})
let browser
try {
  browser = await chromium.launch({ args: ['--disable-lcd-text'] })
  const issues = new Set()
  for (const [name, view] of Object.entries({
    overview: 'overview',
    timeline: 'trace',
    fork: 'fork',
    chaos: 'chaos',
    'real-llm': 'chaos?evidence=7b',
    outbox: 'outbox',
    mobile: 'trace',
  })) {
    if (process.argv.length > 2 && !process.argv.slice(2).includes(name)) continue
    const mobile = name === 'mobile'
    const page = await browser.newPage({
      viewport: mobile ? { width: 375, height: 812 } : { width: 1440, height: 900 },
      deviceScaleFactor: 2,
      locale: 'zh-CN',
      timezoneId: 'Asia/Shanghai',
      reducedMotion: 'reduce',
    })
    page.setDefaultTimeout(7000)
    page.on('console', (entry) => {
      if (['warning', 'error'].includes(entry.type())) issues.add(entry.text())
    })
    page.on('pageerror', (error) => issues.add(error.message))
    page.on('response', (res) => {
      if (res.status() >= 400 || new URL(res.url()).pathname.startsWith('/api/')) issues.add(res.url())
    })
    await page.goto(server.resolvedUrls.local[0] + '#/' + view)
    await page.locator('main h1').first().waitFor()
    if (view === 'fork') {
      await page.getByRole('button', { name: '创建分支 B' }).click()
      await page.getByRole('heading', { name: /分支对比.*后端实跑录制/ }).waitFor()
    }
    if (view === 'trace') await page.getByRole('region', { name: '执行时间线' }).waitFor()
    if (view === 'chaos') await expect(page.locator('.bench-ledger tbody tr')).toHaveCount(3)
    if (name === 'real-llm') await expect(page.locator('.proof-steps li')).toHaveCount(6)
    if (name === 'outbox') {
      await expect(page.locator('.ob-account')).toHaveCount(2)
      await expect(page.locator('.ob-rounds')).toBeVisible()
    }
    await page.evaluate(async () => {
      await document.fonts.ready
      window.scrollTo(0, 0)
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    })
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
    ).toBeTruthy()
    await page.screenshot({
      path: resolve(dir, name + '.png'),
      fullPage: !mobile,
      animations: 'disabled',
    })
    await page.close()
    console.log('Captured ' + name)
  }
  expect([...issues]).toEqual([])
} finally {
  await browser?.close()
  await server.close()
}
