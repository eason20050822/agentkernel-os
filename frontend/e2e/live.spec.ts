import { randomUUID } from 'node:crypto'
import { apiPort, expect, fits, liveBase, test } from './fixture'

test.skip(
  Boolean(process.env.AK_E2E_BASE || process.env.AK_STATIC_ONLY),
  'Requires the isolated local API',
)

test('本机新建任务，通过 SSE 恢复，再从检查点创建真实分支', async ({ page }) => {
  const requests: string[] = []
  const firstReads = new Map<string, Promise<{ status: string }>>()
  page.on('request', (req) => {
    if (req.resourceType() === 'eventsource') requests.push(req.url())
  })
  page.on('response', (res) => {
    const id = new URL(res.url()).pathname.match(/^\/api\/runs\/([^/]+)$/)?.[1]
    if (id && res.request().method() === 'GET' && !firstReads.has(id)) {
      firstReads.set(id, res.json())
    }
  })
  await page.goto(liveBase + '#/overview')
  await page.getByRole('button', { name: '新建运行' }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: /推理服务/ }).click()
  await dialog.getByLabel('置换策略').selectOption('lru')
  await dialog.getByLabel('上下文预算').selectOption('128')
  await dialog.getByRole('button', { name: '启动运行' }).click()
  await expect(page.locator('.current-run')).toContainText('推理服务')
  await expect(page.locator('.trace-identity')).toContainText('已完成')
  await expect(page.locator('.trace-values')).toContainText('恢复次数1')
  const id = new URLSearchParams(new URL(page.url()).hash.split('?')[1]).get('run')
  expect(id).toBeTruthy()
  expect(requests.some((url) => url.includes('/' + id + '/events?after='))).toBeTruthy()
  await page.getByRole('link', { name: '时间旅行' }).click()
  await page.getByLabel('分叉指令').fill('暂缓回退，观察显存水位')
  await page.getByRole('button', { name: 'Fast', exact: true }).click()
  await page.getByLabel('注入一次故障').selectOption('worker_kill')
  await page.getByRole('button', { name: '创建分支 B' }).click()
  await expect(page.locator('.compare')).toContainText('本机执行')
  await expect(page.locator('.branch-B .diff-text').first()).toContainText('暂不变更')
  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: '导出分支对比' }).click(),
  ])
  const { original, branch } = JSON.parse(
    await (await import('node:fs/promises')).readFile(await download.path(), 'utf8'),
  )
  expect(original.run_id).toBe(id)
  expect(original.spec.policy).toBe('lru')
  expect(original.spec.budget).toBe(128)
  expect(branch.parent_id).toBe(id)
  // A single-step fork can finish before the first GET. The client deliberately
  // skips opening an SSE connection when it already has the terminal snapshot.
  const initial = await firstReads.get(branch.run_id)
  expect(initial).toBeDefined()
  if (initial?.status !== 'completed') {
    expect(requests.some((url) => url.includes('/' + branch.run_id + '/events?after='))).toBeTruthy()
  }
  expect(branch.state.recoveries).toBe(1)
  expect(branch.status).toBe('completed')
  expect(branch.events.filter((e: { kind: string }) => e.kind === 'step.inherited')).toHaveLength(11)
  await fits(page)
})

test('本机可取消运行并回到持久化历史', async ({ page, request }) => {
  // All browsers share one live API. Use an isolated, serial workload so an
  // earlier browser's hot demo cache cannot finish this run before the click.
  const runs = 'http://127.0.0.1:' + apiPort + '/api/runs'
  const launch = await request.post(runs, {
    data: {
      title: '取消与恢复验证',
      cache_scope: 'cancel-' + randomUUID(),
      steps: Array.from({ length: 48 }, (_, i) => ({
        key: 'probe' + i,
        agent: 'observer',
        label: '采样 ' + i,
        prompt: '检查第 ' + i + ' 个时间窗',
        deps: i === 0 ? [] : ['probe' + (i - 1)],
      })),
    },
  })
  expect(launch.status()).toBe(202)
  const { run_id: id } = await launch.json()
  await page.goto(liveBase + '#/trace?run=' + id)
  const cancelled = page.waitForResponse(
    (r) => r.url() === runs + '/' + id + '/cancel' && r.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '取消运行' }).click()
  expect(await (await cancelled).json()).toEqual({ run_id: id, status: 'cancelled' })
  await expect(page.locator('.trace-identity')).toContainText('已取消')
  await page.reload()
  await expect(page.locator('.trace-identity')).toContainText('已取消')
  const stored = await (await request.get(runs + '/' + id)).json()
  expect(stored.events.at(-1).kind).toBe('run.cancelled')
})

test('本机压测生成新的三组实测和 WAL 审计', async ({ page }) => {
  test.setTimeout(120000)
  await page.goto(liveBase + '#/chaos')
  await page.getByRole('button', { name: '无故障' }).click()
  const result = page.waitForResponse(
    async (res) => {
      if (!res.url().includes('/api/benchmarks/') || res.status() !== 200) return false
      return (await res.json()).status === 'completed'
    },
    { timeout: 105000 },
  )
  await page.getByRole('button', { name: '启动 100 任务压测' }).click()
  await expect(page.locator('.bench-control .btn.primary')).toBeDisabled()
  const data = (await (await result).json()).result
  await expect(page.locator('.architecture-bench')).toContainText('本机实测')
  expect(data.audit.verified_runs).toBe(100)
  expect(data.audit.sqlite_check).toBe('ok')
  expect(data.runners.map((r: { completed: number }) => r.completed)).toEqual([100, 100, 100])
  await expect(page.locator('.bench-ledger tbody tr')).toHaveCount(3)
})
