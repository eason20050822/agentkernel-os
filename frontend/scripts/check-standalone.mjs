// Run after standalone.mjs. This deliberately never starts a server or runs a build.
import { chromium, expect, firefox, webkit } from '@playwright/test'
import { access } from 'node:fs/promises'
import fleet from '../src/data/fleet.json' with { type: 'json' }

const file = new URL('../../artifacts/AgentKernel-OS.html', import.meta.url)
await access(file)
const engines = process.env.AK_ALL_BROWSERS ? [chromium, firefox, webkit] : [chromium]
const recordings = [...fleet.runs, ...Object.values(fleet.branches)]

function monitor(page) {
  const issues = []
  page.on('console', (msg) => {
    if (['warning', 'error'].includes(msg.type())) issues.push(msg.text())
  })
  page.on('pageerror', (error) => issues.push(error.message))
  page.on('requestfailed', (req) =>
    issues.push(req.failure()?.errorText + ' ' + req.url().slice(0, 160)),
  )
  page.on('websocket', (socket) => issues.push(socket.url()))
  page.on('request', (req) => {
    // Reject sibling files as well as HTTP requests, even if the browser can read them.
    if (req.resourceType() === 'document' && req.url().split('#')[0] === file.href) return
    if (!req.url().startsWith('data:')) issues.push(req.resourceType() + ' ' + req.url().slice(0, 160))
  })
  return issues
}

async function check(page, mobile) {
  const activate = (locator) => (mobile ? locator.tap() : locator.click())
  const button = (name) => page.getByRole('button', { name, exact: true })
  const navigate = (name) => activate(page.getByRole('link', { name, exact: true }))
  const fits = async () => {
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
    expect(overflow).toBeLessThanOrEqual(1)
  }

  await page.goto(file.href)
  await expect(button('选择数据来源')).toHaveText('静态回放')
  await expect(
    page.locator('script[src], link[rel="stylesheet"], link[rel="modulepreload"]'),
  ).toHaveCount(0)
  await expect(page.locator('nav svg').first()).toBeVisible()
  const assets = await page.evaluate(async () => {
    const icon = new Image()
    icon.src = document.querySelector('link[rel="icon"]').href
    await icon.decode()
    const fonts = await Promise.all([...document.fonts].map((font) => font.load()))
    return { online: navigator.onLine, icon: icon.src, fonts: fonts.map((font) => font.family) }
  })
  expect(assets.online).toBe(false)
  expect(assets.icon).toMatch(/^data:image\/svg\+xml;base64,/)
  expect(assets.fonts).toEqual(expect.arrayContaining(['Manrope Variable', 'IBM Plex Mono']))

  const progress = page.getByRole('slider', { name: '回放进度' })
  await activate(button('回到开始'))
  await expect(progress).toHaveValue('0')
  await activate(button('播放回放').first())
  await expect(progress).not.toHaveValue('0')
  await expect(page.locator('.event-row').first()).toBeVisible()
  await fits()

  await navigate('执行追踪')
  const timeline = page.getByRole('region', { name: '执行时间线' })
  await activate(button('放大时间线'))
  await expect(timeline.getByText('2×')).toBeVisible()
  await activate(button('全部展开'))
  await expect(timeline.getByText('第 2 次执行')).toBeVisible()
  await activate(button('适应宽度'))
  await fits()

  await navigate('时间旅行')
  await activate(button('创建分支 B'))
  await expect(page.getByRole('heading', { name: /分支对比.*后端实跑录制/ })).toBeVisible()
  await activate(button('修改参数'))
  const prompt = '只读核对离线回放样本'
  await page.getByRole('textbox', { name: '分叉指令' }).fill(prompt)
  await activate(button('创建分支 B'))
  await expect(page.getByRole('heading', { name: /分支对比.*浏览器推演/ })).toBeVisible()
  await expect(page.locator('.compare .branch-B .diff-text')).toContainText(prompt)
  await fits()

  await navigate('混沌实验室')
  const source = page.locator('.architecture-bench .tag')
  await expect(source).toContainText('内核实测')
  await activate(button('高强度'))
  await activate(button('运行浏览器推演'))
  await expect(source).toContainText('浏览器推演')
  await expect(page.locator('.bench-ledger tbody tr')).toHaveCount(3)
  await expect(page.locator('.architecture-bench svg.recharts-surface')).toBeVisible()
  await fits()

  await activate(page.getByRole('link', { name: /真实 7B 强杀续传实证/ }))
  await expect(page.locator('.proof-steps li')).toHaveCount(6)
  await expect(page.locator('.proof-apps code')).toHaveCount(2)
  await activate(page.locator('.proof-steps button').nth(3))
  await expect(page.locator('#proof-receipt')).toContainText('case:decision:llm')
  await expect(page.locator('#proof-receipt')).toContainText('分叉 · 代理')
  await activate(page.locator('.proof-steps button').nth(3))
  await activate(button('占槽'))
  await expect(page.locator('.proof-slot .proof-note')).toContainText('0/2')
  await activate(button('让槽'))
  await expect(page.locator('.proof-slot .proof-note')).toContainText('2/2')
  await activate(page.locator('.proof-meta summary'))
  await expect(page.locator('.proof-meta code').first()).toHaveText(/^[a-f0-9]{64}$/)
  await fits()

  // Exercise every lazy JSON loader, including recorded child traces outside the picker.
  if (!mobile) {
    for (const { run_id } of recordings) {
      await page.goto(file.href + '#/trace?run=' + encodeURIComponent(run_id))
      await expect(button('复制运行 ID')).toHaveAttribute('title', run_id)
      await expect(timeline).toBeVisible()
    }
  }
}

for (const engine of engines) {
  const browser = await engine.launch()
  try {
    for (const width of [1440, 375]) {
      const mobile = width === 375
      const page = await browser.newPage({
        viewport: { width, height: mobile ? 812 : 900 },
        hasTouch: mobile,
        offline: true,
        locale: 'zh-CN',
        reducedMotion: 'reduce',
      })
      page.setDefaultTimeout(8000)
      const issues = monitor(page)
      const label = engine.name() + ' ' + width + 'px'
      try {
        await check(page, mobile)
      } finally {
        await page.close()
        expect(issues, label + ' console, runtime or dependency errors').toEqual([])
      }
      console.log(
        label + ' passed offline' + (mobile ? ' (touch)' : ' (' + recordings.length + ' traces)'),
      )
    }
  } finally {
    await browser.close()
  }
}
