import { readFileSync } from 'node:fs'
import { expect, liveBase, test } from './fixture'
import type { Trace } from '../src/types'

test.skip(
  Boolean(process.env.AK_E2E_BASE || process.env.AK_STATIC_ONLY),
  'Only the loopback console connects to an API',
)

const fleet = JSON.parse(readFileSync('src/data/fleet.json', 'utf8'))
const id: string = fleet.runs[0].run_id
const trace: Trace = JSON.parse(readFileSync('src/data/traces/' + id + '.json', 'utf8'))
const url = liveBase + '#/trace?run=' + id

test('首次读取和事件流先后断开，按新快照游标重连，丢弃已关闭连接的迟到事件', async ({ page }) => {
  // Keep real fleet polling. The trace transport alone is controlled so we can
  // reproduce a rejected GET and an orphaned EventSource on all three engines.
  await page.addInitScript((run) => {
    const original = window.fetch.bind(window)
    const path = '/api/runs/' + run.run_id
    const log = { reads: 0, cursors: [] as number[], closed: 0 }
    Object.assign(window, { streamLog: log })
    window.fetch = async (input, init) => {
      if (typeof input !== 'string' || !input.endsWith(path)) return original(input, init)
      const index = ++log.reads
      if (index === 1) throw new TypeError('Connection interrupted')
      if (index > 3) return Response.json(run)
      const events = run.events.slice(0, index - 5)
      return Response.json({
        ...run,
        events,
        head_seq: events.at(-1)!.seq_id,
        state: { ...run.state, status: 'running' },
        status: 'running',
      })
    }
    class ControlledStream extends EventTarget {
      onerror?: () => void
      constructor(url: string) {
        super()
        log.cursors.push(Number(new URL(url).searchParams.get('after')))
        const first = log.cursors.length === 1
        setTimeout(() => {
          if (first) this.onerror?.()
          else this.dispatchEvent(new Event('end'))
        }, 50)
      }
      close() {
        log.closed++
        // Both callbacks were queued before close(). Neither may trigger a GET.
        setTimeout(() => {
          this.onerror?.()
          this.dispatchEvent(new Event('end'))
        }, 5)
      }
    }
    Object.assign(window, { EventSource: ControlledStream })
  }, trace)
  await page.goto(url)
  await expect(page.getByRole('status').filter({ hasText: '轨迹连接中断' })).toBeVisible()
  await expect(page.locator('.trace-identity')).toContainText('已完成')
  await expect(page.getByText('轨迹连接中断', { exact: false })).toHaveCount(0)
  const streamLog = () => page.evaluate(() => Reflect.get(window, 'streamLog'))
  // A stray retry would fire at 500 ms. Observe one complete retry window.
  await expect.poll(streamLog).toMatchObject({ closed: 2 })
  await page.waitForTimeout(600)
  expect(await streamLog()).toEqual({
    reads: 4,
    cursors: [trace.events.at(-4)!.seq_id, trace.events.at(-3)!.seq_id],
    closed: 2,
  })
})

test('不存在的本机轨迹只读取一次，响应错误不反复发请求', async ({ page }) => {
  await page.addInitScript((path) => {
    const original = window.fetch.bind(window)
    let reads = 0
    window.fetch = async (input, init) => {
      if (typeof input !== 'string' || !input.endsWith(path)) return original(input, init)
      Object.assign(window, { missingReads: ++reads })
      return Response.json({ detail: '已移除该运行记录' }, { status: 404 })
    }
  }, '/api/runs/' + id)
  await page.goto(url)
  await expect(page.getByText('已移除该运行记录')).toBeVisible()
  await page.waitForTimeout(700)
  expect(await page.evaluate(() => Reflect.get(window, 'missingReads'))).toBe(1)
  await expect(page.getByRole('button', { name: '切换任务' })).toBeEnabled()
})
