import { readFile } from 'node:fs/promises'
import grid from '../../backend/chaos/outbox_results.json' with { type: 'json' }
import replicas from '../../backend/chaos/outbox_failover.json' with { type: 'json' }
import restore from '../../backend/chaos/outbox_restore.json' with { type: 'json' }
import study from '../../backend/chaos/real_llm_outbox.json' with { type: 'json' }
import { expect, fits, test } from './fixture'

const integer = (value: number) => value.toLocaleString('en-US')
const base = './#/outbox'
for (const width of [1440, 375, 320]) {
  test.describe('副作用围栏 ' + width, () => {
    test.use({ viewport: { width, height: width > 600 ? 900 : 812 }, hasTouch: width < 600 })
    test('同一笔订单切换三种契约，核对真实上游与恢复路径', async ({ page }) => {
      await page.goto('./#/overview')
      const tab = page.getByRole('link', { name: '副作用围栏', exact: true })
      if (width < 600) await tab.tap()
      else await tab.press('Enter')
      await expect(page.getByRole('heading', { name: '副作用围栏与崩溃窗口实验室' })).toBeVisible()
      await expect(tab).toHaveAttribute('aria-current', 'page')
      const controls = page.getByRole('group', { name: '上游能力' })
      const inspect = page.locator('#ob-explainer')
      const flow = page.locator('.ob-flow button')
      await expect(flow).toHaveCount(4)
      await expect(inspect).toContainText('先对账')
      const q = study.summary.comparisons.queryable
      await expect(page.locator('.ob-balance strong')).toHaveText(
        [q.v2, q.v3].map((r) => integer(r.debited_cents)),
      )
      await expect(page.locator('.ob-entries svg')).toHaveCount(q.v2.debits + q.v3.debits)
      for (const [index, expected] of [
        'INTENT_PREPARED',
        study.summary.method,
        'X-Fencing-Token',
        'tool.completed',
      ].entries()) {
        await flow.nth(index).press('Enter')
        await expect(inspect).toContainText(expected)
        await expect(flow.nth(index)).toHaveAttribute('aria-pressed', 'true')
      }
      await page.locator('.ob-audit summary').click()
      await expect(page.locator('.ob-audit')).toContainText('POST /reconcile')
      await expect(page.locator('.ob-audit')).toContainText('响应被拦截')
      await expect(page.locator('.ob-audit')).toContainText(q.v3.kill_gap_ms.toFixed(3) + ' ms')
      await expect(page.locator('.ob-audit')).toContainText('POST /reconcile · #' + q.v3.intent_seq[1])
      await fits(page)
      await controls.getByText('支持幂等').click()
      await expect(page.locator('.ob-flow')).toContainText('REPLAY')
      await expect(page.locator('.ob-entries svg')).toHaveCount(2)
      await expect(page.locator('.ob-audit')).not.toContainText('POST /reconcile')
      await controls.getByText('不可查且不幂等').click()
      await expect(inspect).toContainText('AMBIGUOUS_SIDE_EFFECT')
      await expect(page.getByRole('article', { name: 'v3 恢复结果' })).toContainText('完成 3/6 步')
      await flow.last().click()
      await expect(inspect).toContainText('不会自动退款')
      await fits(page)
      await page.reload()
      await expect(inspect).toContainText('AMBIGUOUS_SIDE_EFFECT')
      await page.goBack()
      await expect(page.locator('.ob-flow')).toContainText('REPLAY')
    })

    test('网关丢失历史时单列反例，保留重复入账金额和显式换标识的代价', async ({ page }) => {
      await page.goto(base)
      const summary = page.locator('.ob-replica summary')
      await summary.press('Enter')
      const table = page.getByRole('table', { name: '三种网关接管结果' })
      await expect(table).toBeVisible()
      const { caught_up, stale, new_identity } = replicas.branches
      await expect(table.locator('tbody td')).toHaveText(
        [caught_up, stale, new_identity].flatMap((r) =>
          [r.operations, r.duplicates, r.held].map(String),
        ),
      )
      await expect(page.locator('.ob-replica')).toContainText(integer(stale.extra_cents) + ' 沙箱分')
      await expect(page.getByRole('link', { name: '复现反例' })).toHaveAttribute(
        'href',
        /OUTBOX_PROTOCOL.md#gateway-failover$/,
      )
      await fits(page)
      await summary.press('Enter')
      await expect(table).toBeHidden()
    })

    test('本地回档与接管分开核对，区分代次复用、重复入账和启动前阻断', async ({ page }) => {
      await page.goto(base)
      const summary = page.locator('.ob-restore summary')
      await summary.press('Enter')
      await expect(summary).toBeFocused()
      const table = page.getByRole('table', { name: '四种本地恢复结果' })
      const { intact, old, advanced, checked } = restore.branches
      await expect(table.locator('tbody td')).toHaveText(
        [intact, old, advanced, checked].flatMap((r) =>
          [r.operations, r.duplicates, r.completed].map(String),
        ),
      )
      await expect(table.locator('.ob-extra')).toHaveText(String(advanced.duplicates))
      const content = page.locator('.ob-restore')
      await expect(content).toContainText(integer(advanced.extra_cents) + ' 沙箱分')
      await expect(content).toContainText(checked.blocked + ' 单启动')
      await expect(content.getByRole('link', { name: '核对回档证据' })).toHaveAttribute(
        'href',
        /OUTBOX_PROTOCOL.md#local-restore$/,
      )
      await fits(page)
      await summary.press('Enter')
      await expect(table).toBeHidden()
    })

    test('六种负载的每列计数和配对区间均来自同一份逐单归档', async ({ page }) => {
      await page.goto(base + '?policy=__proto__&window=missing')
      await expect(page.getByRole('button', { name: '可查询', exact: true })).toHaveAttribute(
        'aria-pressed',
        'true',
      )
      const select = page.getByRole('combobox', { name: '故障窗口', exact: true })
      await expect(select.locator('option')).toHaveCount(grid.design.cohorts.length)
      const table = page.getByRole('table', { name: '三组沙箱账本与耗时指标' })
      const rows = table.locator('tbody tr')
      await page.locator('.ob-paired summary').click()
      await page.locator('.ob-method summary').click()
      const fmt = (value: number) => (value > 0 ? '+' : '') + value.toFixed(2)
      for (const [key, data] of Object.entries(grid.cohorts)) {
        await select.selectOption(key)
        const arms = [data.arms.standard, data.arms.v2, data.arms.v3]
        await expect(rows.nth(0).locator('td')).toHaveText(arms.map((r) => integer(r.duplicates)))
        await expect(rows.nth(1).locator('td')).toHaveText(arms.map((r) => integer(r.overwrites)))
        await expect(rows.nth(6).locator('td')).toHaveText(
          arms.map((r) => r.completion_pct.toFixed(2) + '%'),
        )
        await expect(rows.nth(7).locator('td')).toHaveText(
          arms.map((r) => (r.p95_ms == null ? '—' : r.p95_ms.toFixed(2))),
        )
        for (const [name, pair] of [
          ['v2', data.paired.v2],
          ['Retry', data.paired.standard],
        ] as const) {
          const metric = pair.p95_ms ?? pair.decision_p95_ms
          await page.getByRole('button', { name: 'v3 − ' + name }).click()
          await expect(page.locator('.ob-estimate')).toContainText(fmt(metric.delta))
          await expect(page.locator('.ob-interval')).toContainText(
            '[' + fmt(metric.low) + ', ' + fmt(metric.high) + ']',
          )
          const extra = data.batch_origin_ms?.paired[name === 'Retry' ? 'standard' : 'v2']
          const queue = page.locator('.ob-paired dl div').filter({ hasText: '含排队 P95' })
          if (extra) {
            await expect(queue).toContainText(
              fmt(extra.delta) + ' [' + fmt(extra.low) + ', ' + fmt(extra.high) + ']',
            )
          } else {
            await expect(queue).toHaveCount(0)
          }
        }
        await fits(page)
      }
      await select.selectOption('PREPARED_NO_SEND')
      await expect(page.locator('.ob-finding')).toContainText('没有共同自动完成样本')
      await expect(page.locator('.ob-estimate')).toContainText('判定 P95')
      await expect(page.locator('.ob-paired')).toContainText('此处只计到入队')
      await expect(page).toHaveURL(/window=PREPARED_NO_SEND/)
    })
  })
}

test('按同一种子读一整轮对照，保留慢轮与未发包反例', async ({ page }) => {
  await page.goto(base)
  const range = page.getByRole('slider', { name: '查看配对轮次' })
  const table = page.getByRole('table', { name: '选中种子的耗时与账本' })
  const group = grid.cohorts.AFTER_UPSTREAM_BEFORE_LOCAL_COMMIT
  const data = group.rounds
  const check = async (i: number, arm: 'standard' | 'v2') => {
    await expect(range).toHaveValue(String(i))
    await expect(range).toHaveAttribute('aria-valuetext', new RegExp(String(data.seeds[i])))
    await expect(table.locator('tbody td')).toHaveText(
      ([arm, 'v3'] as const).flatMap((k) => {
        const row = data[k]
        return [(row.time_us[i] / 1000).toFixed(3), String(row.duplicates[i]), String(row.held[i])]
      }),
    )
  }
  await check(0, 'v2')
  await range.press('ArrowRight')
  await check(1, 'v2')
  await range.press('End')
  await check(data.seeds.length - 1, 'v2')
  const peak = data.seeds.indexOf(group.sensitivity.max_abs_gap_seed)
  await page.getByRole('button', { name: '定位最大绝对差' }).click()
  await check(peak, 'v2')
  await page.getByRole('button', { name: 'v3 − Retry' }).click()
  await check(peak, 'standard')
  await page.getByRole('combobox', { name: '故障窗口', exact: true }).selectOption('PREPARED_NO_SEND')
  await expect(range).toHaveAttribute('aria-valuetext', /判定 P95/)
  await expect(table.locator('tbody tr').last().locator('td').last()).toHaveText(
    String(grid.design.tasks),
  )
  await fits(page)
})

test('放大细小的 P95 差值仍能逐根核对原始配对，慢轮不截断', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await page.goto(base)
  const zoom = page.getByRole('button', { name: '放大小差值' })
  const slider = page.getByRole('slider', { name: '查看配对轮次' })
  const chart = page.locator('.ob-plot svg')
  const rows = grid.cohorts.AFTER_UPSTREAM_BEFORE_LOCAL_COMMIT.rounds
  const gaps = rows.v3.time_us.map((us, i) => us - rows.v2.time_us[i])
  const peak = Math.max(...gaps.map(Math.abs))
  const values = () =>
    chart.locator('rect').evaluateAll((bars) =>
      bars.slice(1, -1).map((bar) => ({
        y: Number(bar.getAttribute('y')),
        height: Number(bar.getAttribute('height')),
      })),
    )
  await expect(zoom).toHaveAttribute('aria-pressed', 'false')
  const initial = await values()
  await zoom.press('Enter')
  await expect(zoom).toBeFocused()
  await expect(zoom).toHaveAttribute('aria-pressed', 'true')
  await expect(page.locator('.ob-rounds')).toContainText('对称对数刻度')
  const scaled = await values()
  expect(scaled).toHaveLength(rows.seeds.length)
  for (const [i, gap] of gaps.entries()) {
    const height = (Math.log1p(Math.abs(gap) / 1000) / Math.log1p(peak / 1000)) * 46
    expect(initial[i].height).toBeCloseTo((Math.abs(gap) / peak) * 46, 5)
    expect(scaled[i].height).toBeCloseTo(height, 5)
    expect(scaled[i].y).toBeCloseTo(gap < 0 ? 50 : 50 - height, 5)
  }
  const index = gaps.findIndex((gap) => gap < 0)
  expect(index).toBeGreaterThanOrEqual(0)
  const width = await chart.evaluate((el) => el.getBoundingClientRect().width)
  await chart.click({ position: { x: ((index + 0.5) * width) / gaps.length, y: 50 } })
  await expect(slider).toBeFocused()
  await expect(slider).toHaveValue(String(index))
  const text = await slider.getAttribute('aria-valuetext')
  expect(text).toContain((gaps[index] / 1000).toFixed(3))
  await zoom.press('Space')
  await expect(zoom).toHaveAttribute('aria-pressed', 'false')
  expect(await values()).toEqual(initial)
  expect(await slider.getAttribute('aria-valuetext')).toEqual(text)
  await fits(page)
})

test('按轮区分上游拒收迟到写和内核拒收旧回执', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await page.goto(base + '?window=ZOMBIE_STALE_WRITE')
  const range = page.getByRole('slider', { name: '查看配对轮次' })
  const cases = grid.cohorts.ZOMBIE_STALE_WRITE.races
  const proof = page.locator('.ob-race')
  await proof.locator('summary').press('Enter')
  for (const i of [0, cases.length - 1]) {
    await range.press(i === 0 ? 'Home' : 'End')
    for (const [label, cut] of [
      ['旧请求迟到', 'request'],
      ['旧回执抢先', 'receipt'],
    ] as const) {
      await proof.getByRole('button', { name: label }).press('Enter')
      const sample = cases[i]
      await expect(proof).toContainText('--seed ' + sample.seed + ' --order ' + sample.v3[cut].index)
      for (const arm of ['v2', 'v3'] as const) {
        const order = sample[arm][cut]
        const ledger = proof.getByRole('article', { name: arm + ' 单笔流水' })
        await expect(ledger).toBeVisible()
        await expect(ledger.locator('li code')).toHaveText(
          order.operations.map(
            (op) => op.code + ' ' + op.outcome + (op.debit_id == null ? '' : ' #' + op.debit_id),
          ),
        )
        await expect(ledger).toContainText('网关最新 #' + order.latest)
        await expect(ledger).toContainText('回执 #' + order.accepted)
        await expect(ledger).toContainText(arm === 'v2' ? '编号不一致' : '编号一致')
      }
      await fits(page)
    }
  }
  await page.getByRole('combobox', { name: '故障窗口', exact: true }).selectOption('CLEAN')
  await expect(proof).toHaveCount(0)
})

test('键盘切换和前进后退保留焦点，各契约独立记住正在查看的步骤', async ({ page }) => {
  await page.goto(base)
  const flow = page.locator('.ob-flow button')
  await flow.first().press('Enter')
  await page.getByRole('button', { name: '支持幂等', exact: true }).press('Enter')
  await expect(flow.nth(2)).toContainText('REPLAY')
  await flow.nth(2).press('Enter')
  await expect(flow.nth(2)).toBeFocused()
  await page.goBack()
  await expect(flow.nth(2)).toContainText('RECONCILE')
  await expect(flow.nth(2)).toBeFocused()
  await expect(flow.first()).toHaveAttribute('aria-pressed', 'true')
  await page.goForward()
  await expect(flow.nth(2)).toBeFocused()
  await expect(flow.nth(2)).toHaveAttribute('aria-pressed', 'true')
})

test('浏览器导出保留数字表示、事件摘要和归档原始字节', async ({ page }) => {
  await page.goto(base)
  await page.locator('.ob-replica summary').click()
  await page.locator('.ob-restore summary').click()
  for (const [label, name] of [
    ['导出实机记录', 'real_llm_outbox.json'],
    ['导出接管记录', 'outbox_failover.json'],
    ['导出回档记录', 'outbox_restore.json'],
    ['导出对照汇总', 'outbox_results.json'],
  ]) {
    const pending = page.waitForEvent('download')
    await page.getByRole('button', { name: label, exact: true }).click()
    const file = await pending
    expect(file.suggestedFilename()).toBe(name)
    const disk = await readFile('../backend/chaos/' + name)
    const exported = await readFile(await file.path())
    expect(exported.equals(disk)).toBe(true)
  }
})
