import { readFile } from 'node:fs/promises'
import { test, expect, fits } from './fixture'
import archive from '../../backend/chaos/real_llm_recovery.json' with { type: 'json' }

const report = '真实 7B 强杀续传实证'
const { recovery, hold, lend } = archive.summary

for (const width of [1440, 375, 320]) {
  test.describe('7B 推理记录 ' + width, () => {
    test.use({ viewport: { width, height: width === 1440 ? 900 : 812 }, hasTouch: width < 600 })
    test('从固定实证卡核对恢复、两条时间线、应用链接与完整日志', async ({ page }) => {
      await page.goto('./#/chaos')
      const card = page.getByRole('link', { name: new RegExp(report) })
      await expect(card).toContainText(recovery.restart_saved_s.toFixed(2) + ' s')
      await fits(page)
      const preset = page.getByRole('button', { name: '高强度', exact: true })
      await preset.click()
      if (width < 600) await card.tap()
      else await card.press('Enter')
      await expect(page.getByRole('heading', { name: report })).toBeVisible()
      await expect(page).toHaveURL(/#\/chaos\?evidence=7b$/)
      await expect(page.locator('.page-foot')).toContainText('本机 7B 推理归档')
      await expect(page.locator('.proof-steps li')).toHaveCount(6)
      await expect(page.locator('.proof-steps .retained')).toHaveCount(3)
      await expect(page.locator('.proof-metrics')).toContainText(recovery.prefix_http_s.toFixed(2))
      await expect(page.locator('.proof-metrics')).toContainText(
        String(recovery.prompt_tokens + recovery.completion_tokens),
      )
      const receipt = page.locator('#proof-receipt')
      const step = page.locator('.proof-steps button')
      await step.nth(2).click()
      await expect(receipt).toContainText(archive.proxy[2].output)
      await expect(receipt).toContainText('WAL #' + archive.workers.kill.receipts[2].seq)
      await expect(receipt).not.toContainText('分叉')
      await step.nth(3).click()
      await expect(receipt).toContainText(archive.proxy[3].output)
      await expect(receipt).toContainText(archive.proxy.find((r) => r.stage === 'fork')!.output)
      await fits(page)
      await step.nth(3).click()
      await expect(receipt).toBeHidden()
      const slots = page.getByRole('region', { name: '同键单飞计时' })
      for (const [label, group] of [
        ['占槽', hold],
        ['让槽', lend],
      ] as const) {
        const toggle = slots.getByRole('button', { name: label, exact: true })
        await toggle.click()
        await expect(toggle).toHaveAttribute('aria-pressed', 'true')
        await expect(slots.locator('.proof-track b')).toHaveText(
          group.timeline.map((r) => r.start_s.toFixed(2) + ' – ' + r.end_s.toFixed(2)),
        )
        await expect(slots).toContainText(group.independent_finished_first + '/2')
      }
      const apps = page.getByRole('region', { name: '应用接入' })
      for (const file of ['durable_deepresearch_dag', 'durable_sql_pipeline_dag']) {
        const link = apps.getByRole('link').filter({ hasText: 'python -m examples.' + file })
        await expect(link).toHaveAttribute(
          'href',
          'https://github.com/eason20050822/agentkernel-os/blob/main/examples/' + file + '.py',
        )
      }
      await page.locator('.proof-meta summary').click()
      await expect(page.getByText(archive.engine.sha256)).toBeVisible()
      await fits(page)
      const pending = page.waitForEvent('download')
      await page.getByRole('button', { name: '导出证据' }).click()
      const file = await pending
      expect(file.suggestedFilename()).toBe('real_llm_recovery.json')
      expect(JSON.parse(await readFile(await file.path(), 'utf8'))).toEqual(archive)
      await page.locator('main').getByRole('link', { name: '混沌实验室' }).click()
      await expect(card).toBeVisible()
      await expect(preset).toHaveAttribute('aria-pressed', 'true')
    })
  })
}
