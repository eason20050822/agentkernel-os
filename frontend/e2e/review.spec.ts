import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { expect, fits, test as baseTest } from './fixture'
import { executable } from './python'

interface HeldCase {
  api: string
  base: string
  id: string
  confirm: () => void
}

const test = baseTest.extend<{ order: HeldCase }>({
  order: async ({ request, page }, provide) => {
    const proc = spawn(executable, ['-X', 'utf8', '-m', 'scripts.serve_review_test'], {
      cwd: resolve('..'),
      stdio: ['pipe', 'pipe', 'inherit'],
      windowsHide: true,
    })
    const closed = once(proc, 'close')
    const lines = createInterface({ input: proc.stdout })
    try {
      const { value } = await lines[Symbol.asyncIterator]().next()
      expect(value).toMatch(/^\d+ 0$/)
      const [port, id] = String(value).split(' ')
      const api = 'http://127.0.0.1:' + port + '/api/runs/'
      const held = await (await request.get(api + id)).json()
      expect(held.status).toBe('AMBIGUOUS_SIDE_EFFECT')
      expect(held.state.steps.note?.completed).toBeUndefined()
      const base = './?local=1&apiPort=' + port
      await provide({ api, id, base, confirm: () => proc.stdin.write('confirm\n') })
    } finally {
      // The live fleet polls independently of the selected trace. Close this
      // client before its private API, keeping the console monitor active.
      try {
        await page.close()
      } finally {
        proc.stdin.end()
        lines.close()
        expect((await closed)[0]).toBe(0)
      }
    }
  },
})

test.skip(Boolean(process.env.AK_E2E_BASE || process.env.AK_STATIC_ONLY), 'Requires an isolated WAL')

test('待裁决阻断分叉，本地确认后自动刷新且只能重跑纯下游', async ({ page, request, order }) => {
  const { api, id, base, confirm } = order
  const claim = (await (await request.get(api + id)).json()).state.steps.pay.outbox
  const writes: string[] = []
  page.on('request', (req) => {
    if (req.method() === 'POST') writes.push(req.url())
  })
  await page.setViewportSize({ width: 375, height: 812 })
  await page.goto(base + '#/trace?run=' + id)
  await expect(page.locator('.trace-identity')).toContainText('副作用待裁决')
  await expect(page.getByText(/下游已暂停/)).toBeVisible()
  await expect(page.getByRole('button', { name: /取消运行|时间旅行/ })).toHaveCount(0)
  const queue = page.getByRole('region', { name: '待裁决的外部操作' })
  await expect(queue).toContainText('裁决代次 #' + claim.fencing_token)
  await queue.locator('summary').press('Enter')
  await expect(queue.locator('code')).toHaveText([
    claim.policy,
    claim.idempotency_key,
    claim.request_hash,
  ])
  await expect(queue.getByRole('button')).toHaveCount(0)
  await fits(page)
  await page.getByRole('link', { name: '查看挂起示例' }).click()
  await expect(page.locator('#ob-explainer')).toContainText('AMBIGUOUS_SIDE_EFFECT')
  await page.goto(base + '#/fork?run=' + id + '&step=pay')
  await expect(page.getByText(/待裁决任务须先核实回执/)).toBeVisible()
  await expect(page.getByLabel('分叉指令')).toHaveCount(0)
  await page.goto(base + '#/trace?run=' + id)
  await expect(page.locator('.trace-identity')).toContainText('副作用待裁决')

  // A process with local file access confirms the actual ledger receipt.
  // The open tab must observe it without reloading or issuing a write.
  confirm()
  await expect(page.locator('.trace-identity')).toContainText('已完成', { timeout: 15000 })
  await expect(page.getByText(/下游已暂停/)).toHaveCount(0)
  expect(writes).toEqual([])
  const run = await (await request.get(api + id)).json()
  const receipt = run.events.filter((e: { kind: string }) => e.kind === 'tool.completed')
  expect(receipt).toMatchObject([{ step: 'pay', payload: { source: 'manual' } }])
  await page.goto(base + '#/fork?run=' + id + '&step=pay')
  await expect(page.getByLabel('选择检查点')).toHaveValue('note')
  await expect(page.locator('option[value=pay]')).toBeDisabled()
  await fits(page)
  await page.setViewportSize({ width: 1440, height: 900 })
  await expect(page.locator('.fork-history-buttons button').first()).toBeDisabled()
  await page.getByLabel('分叉指令').fill('只改对账草稿')
  const fork = page.waitForResponse(
    (r) => r.url() === api + id + '/fork' && r.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '创建分支 B' }).click()
  const branch = (await (await fork).json()).run_id
  await expect(page.locator('.compare')).toContainText('本机执行')
  const result = await (await request.get(api + branch)).json()
  expect(result.status).toBe('completed')
  expect(result.events.filter((e: { step: string }) => e.step === 'pay')).toMatchObject([
    { kind: 'step.inherited' },
  ])
  expect(writes).toEqual([api + id + '/fork'])
})

test('已经请求取消的订单确认后保持取消，不重新执行下游', async ({ page, request, order }) => {
  const { api, id, base, confirm } = order
  const cancel = await request.post(api + id + '/cancel')
  expect((await cancel.json()).status).toBe('AMBIGUOUS_SIDE_EFFECT')
  await page.goto(base + '#/trace?run=' + id)
  const queue = page.getByRole('region', { name: '待裁决的外部操作' })
  await expect(queue).toContainText('已请求取消，确认回执后仍不会恢复运行')
  confirm()
  await expect(page.locator('.trace-identity')).toContainText('已取消', { timeout: 15000 })
  await expect(queue).toHaveCount(0)
  await expect(page.getByRole('button', { name: '时间旅行' })).toBeDisabled()
  const final = await (await request.get(api + id)).json()
  expect(final.events.at(-1).kind).toBe('run.cancelled')
  expect(final.events.some((e: { kind: string }) => e.kind === 'llm.started')).toBe(false)
  await fits(page)
})
