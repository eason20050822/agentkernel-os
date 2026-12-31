// Audit the built replay only. Exit 0 for no axe violations, 1 for violations, 2 for an incomplete run.
import { chromium, expect } from '@playwright/test'
import { access, mkdir, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'
import { preview } from 'vite'

const root = fileURLToPath(new URL('..', import.meta.url))
const tags = ['wcag2a', 'wcag2aa', 'wcag21aa']
const viewports = [
  { width: 1440, height: 900 },
  { width: 375, height: 812 },
]
const ready = {
  overview: '.event-row',
  trace: '.wf-name',
  fork: '.fork-input textarea',
  chaos: '.bench-ledger tbody tr:nth-child(3)',
  'chaos?evidence=7b': '.proof-steps .retained',
  outbox: '.ob-rounds',
}

function counts(items, key) {
  return Object.fromEntries(
    Object.entries(Object.groupBy(items, key)).map(([name, group]) => [name, group.length]),
  )
}

async function settle(page) {
  await page.evaluate(async () => {
    await document.fonts.ready
    await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))
  })
}

async function audit(page, route, report) {
  const width = page.viewportSize().width
  const button = (name) => page.getByRole('button', { name, exact: true })
  const first = (selector) => page.locator(selector).first()
  const key = (name) => page.keyboard.press(name)

  // Scope interaction scans to the changed UI. Counts are occurrences across states and widths.
  async function scan(state, selector = null) {
    await settle(page)
    const result = await page.evaluate(
      async ({ selector, tags }) => {
        const scope = selector ? document.querySelector(selector) : document
        if (!scope) throw new Error('Missing audit scope ' + selector)
        const { violations, incomplete, passes } = await window.axe.run(scope, {
          runOnly: { type: 'tag', values: tags },
          resultTypes: ['violations', 'incomplete'],
        })
        return { passedRules: passes.length, violations, incomplete }
      },
      { selector, tags },
    )
    report.scans.push({ width, route, state, selector, ...result })
    const label = width + 'px ' + state
    const pending = result.incomplete.reduce((count, rule) => count + rule.nodes.length, 0)
    if (!selector || result.violations.length || pending)
      console.log(label + ' | ' + result.passedRules + ' rules passed, ' + pending + ' nodes for review')
    for (const rule of result.violations) {
      for (const node of rule.nodes) {
        console.log('  ' + [node.impact, rule.id, node.target.join(' '), node.failureSummary].join(' '))
      }
    }
  }

  // A failed focus expectation is a review prompt, separate from axe rule impacts.
  async function focusCheck(action, expected) {
    await settle(page)
    const { ok, current } = await page.evaluate((expected) => {
      const el = document.activeElement
      return { ok: el.matches(expected), current: el.cloneNode().outerHTML.slice(0, 180) }
    }, expected)
    report.focusChecks.push({ width, route, action, expected, current, ok })
    if (!ok) console.warn('  Review focus after ' + action + ' at ' + width + 'px, found ' + current)
    return ok
  }

  async function hover(state, selector) {
    await first(selector).hover()
    await scan(state, selector)
    await page.mouse.move(0, 0)
  }

  await scan(route)
  await hover(route + '/primary-hover', '.btn.primary')
  if (route === 'outbox') {
    await button('不可查且不幂等').press('Enter')
    await expect(page.locator('#ob-explainer')).toContainText('AMBIGUOUS_SIDE_EFFECT')
    await focusCheck('switch upstream capability', '.ob-policies button[aria-pressed=true]')
    await page.locator('.ob-audit summary').press('Enter')
    await scan('outbox/manual-review', '.ob-study')
    await page.locator('.ob-select select').selectOption('ZOMBIE_STALE_WRITE')
    await button('v3 − Retry').press('Enter')
    await page.locator('.ob-paired summary').press('Enter')
    await page.locator('.ob-method summary').press('Enter')
    await page.locator('.ob-replica summary').press('Enter')
    await focusCheck('inspect gateway failover', '.ob-replica summary')
    await page.locator('.ob-restore summary').press('Enter')
    await focusCheck('inspect local rollback', '.ob-restore summary')
    await scan('outbox/paired-cohorts', '.ob-grid')
    const slider = page.getByRole('slider', { name: '查看配对轮次' })
    await slider.press('Home')
    await slider.press('ArrowRight')
    await expect(slider).toHaveValue('1')
    await focusCheck('inspect a paired round', '.ob-plot input')
    await page.locator('.ob-race summary').press('Enter')
    await button('旧回执抢先').press('Enter')
    await focusCheck('inspect a stale receipt', '.ob-race button[aria-pressed=true]')
    await button('放大小差值').press('Enter')
    await focusCheck('toggle symmetric log', '.ob-zoom')
    await expect(button('放大小差值')).toHaveAttribute('aria-pressed', 'true')
    await scan('outbox/rounds', '.ob-rounds')
    await button('支持幂等').press('Enter')
    await expect(button('支持幂等')).toHaveAttribute('aria-pressed', 'true')
    await expect(page.locator('.ob-flow')).toContainText('REPLAY')
    const step = page.locator('.ob-flow button').nth(1)
    await step.press('Enter')
    await expect(step).toBeFocused()
    await expect(step).toHaveAttribute('aria-pressed', 'true')
    await focusCheck('inspect cut', '.ob-flow button[aria-pressed=true]')
    await scan('outbox/ledger-barrier', '.ob-study')
  }
  if (route === 'overview') {
    await key('Tab')
    if (await focusCheck('first Tab', '.skip-to')) {
      await key('Enter')
      await focusCheck('skip link', 'main')
    }
    await button('使用指南').press('Enter')
    await page.getByRole('dialog').waitFor()
    await key('Escape')
    await page.getByRole('dialog').waitFor({ state: 'hidden' })
    await focusCheck('dismiss help', '.help-btn')
    await hover('overview/event-hover', '.event-row')
    const legend = page.locator('.trend-legend button')
    for (const index of [0, 1]) {
      await legend.nth(index).press('Enter')
      await expect(legend.nth(index)).toHaveAttribute('aria-pressed', 'false')
      await scan('overview/series-' + (index + 1) + '-hidden', '.trend-legend')
    }
  }
  if (route === 'trace') {
    await first('.wf-viewport').press('ArrowDown')
    await focusCheck('timeline ArrowDown', '.wf-name')
    await button('DAG').press('Enter')
    await page.getByRole('region', { name: '步骤依赖图', exact: true }).waitFor()
    await scan('dag')
    await first('.dg-view').press('ArrowDown')
    await focusCheck('DAG ArrowDown', '.dg-node')
    // A parallel step exposes inactive siblings that don't exist in the initial selection.
    await page.locator('.dg-node').nth(1).press('Enter')
    await first('.dg-node.dg-other').waitFor()
    await scan('dag/parallel-step', '.dg-root')
    await hover('dag/sibling-hover', '.dg-node.dg-other')
  }
  if (route === 'chaos?evidence=7b') {
    const receipt = page.locator('.proof-steps button').nth(3)
    await receipt.press('Enter')
    await expect(receipt).toHaveAttribute('aria-expanded', 'true')
    await scan('7b/receipt', '#proof-receipt')
    await receipt.press('Enter')
    await button('占槽').press('Enter')
    await expect(button('占槽')).toHaveAttribute('aria-pressed', 'true')
    await scan('7b/held', '.proof-slot')
    await first('.proof-meta summary').press('Enter')
    await focusCheck('7B provenance', '.proof-meta summary')
    await scan('7b/metadata', '.proof-meta')
  }
  if (route === 'fork') {
    await button('创建分支 B').press('Enter')
    await page.getByRole('heading', { name: /分支对比.*后端实跑录制/ }).waitFor()
    await scan('fork-compare')
    await focusCheck('create branch', '.compare h2')
    await button('修改参数').press('Enter')
    await first(ready.fork).waitFor()
    await focusCheck('edit branch', '.fork-input button[type=submit]')
  }
}

async function main() {
  const { values } = parseArgs({ options: { json: { type: 'string' }, help: { type: 'boolean' } } })
  if (values.help) {
    console.log('node scripts/audit-accessibility.mjs [--json FILE]')
    console.log('Run after npm run build. AXE_CORE_PATH can point to a separate axe.min.js.')
    console.log('Exit 0 for no axe violations, 1 for violations, 2 for an incomplete run.')
    return
  }
  const axe = process.env.AXE_CORE_PATH || createRequire(import.meta.url).resolve('axe-core/axe.min.js')
  await access(axe)
  await access(resolve(root, 'dist/index.html'))
  const server = await preview({
    root,
    configFile: false,
    appType: 'mpa',
    preview: { host: '127.0.0.1', port: 0, strictPort: true, open: false, cors: false },
  })
  let browser
  const report = { tags, viewports, scans: [], focusChecks: [] }
  try {
    const origin = 'http://127.0.0.1:' + server.httpServer.address().port
    browser = await chromium.launch()
    report.chromium = browser.version()
    for (const viewport of viewports) {
      for (const [route, selector] of Object.entries(ready)) {
        const page = await browser.newPage({
          viewport,
          locale: 'zh-CN',
          timezoneId: 'Asia/Shanghai',
          reducedMotion: 'reduce',
        })
        try {
          page.setDefaultTimeout(8000)
          await page.goto(origin + '/#/' + route)
          await page.locator('main h1').waitFor()
          await page.locator(selector).first().waitFor()
          await expect(page.getByRole('button', { name: '选择数据来源' })).toHaveText('静态回放')
          await page.addScriptTag({ path: axe })
          report.axe ??= await page.evaluate(() => window.axe.version)
          await audit(page, route, report)
        } finally {
          await page.close()
        }
      }
    }
  } finally {
    await Promise.all([browser?.close(), server.close()])
  }
  const findings = report.scans.flatMap((s) => s.violations.flatMap((v) => v.nodes))
  const pending = report.scans.flatMap((s) => s.incomplete.flatMap((v) => v.nodes))
  const summary = {
    documents: report.scans.filter((s) => !s.selector).length,
    interactions: report.scans.filter((s) => s.selector).length,
    violationNodes: findings.length,
    byImpact: counts(findings, (n) => n.impact),
    incompleteNodes: pending.length,
    reviewReasons: counts(pending, (n) => n.any[0]?.data?.messageKey ?? 'other'),
    focusChecks: report.focusChecks.length,
    focusReview: report.focusChecks.filter((c) => !c.ok).length,
  }
  console.log('axe ' + report.axe, summary)
  if (values.json) {
    const file = resolve(values.json)
    await mkdir(dirname(file), { recursive: true })
    await writeFile(file, JSON.stringify({ summary, ...report }, null, 2) + '\n')
  }
  if (findings.length) process.exitCode = 1
}

main().catch((error) => {
  console.error(error)
  process.exitCode = 2
})
