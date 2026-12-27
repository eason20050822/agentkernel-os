import { defineConfig } from '@playwright/test'
import { existsSync } from 'node:fs'
import { resolve } from 'node:path'

const web = Number(process.env.AK_WEB_PORT || 4187)
const api = Number(process.env.AK_API_PORT || 8117)
const supplied = process.env.AK_E2E_BASE
const python = process.platform === 'win32' ? '../.venv/Scripts/python.exe' : '../.venv/bin/python'
const executable = process.env.AK_PYTHON || (existsSync(python) ? resolve(python) : 'python')
const engines = process.env.AK_ALL_BROWSERS
  ? (['chromium', 'firefox', 'webkit'] as const)
  : (['chromium'] as const)

export default defineConfig({
  testDir: './e2e',
  timeout: 35000,
  expect: { timeout: 8000 },
  fullyParallel: false,
  workers: 2,
  outputDir: 'test-results/' + web,
  reporter: [['list']],
  use: {
    baseURL: supplied || 'http://127.0.0.1:' + web + '/',
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: engines.map((browserName) => ({ name: browserName, use: { browserName } })),
  webServer: supplied
    ? undefined
    : [
        {
          command:
            'node node_modules/vite/bin/vite.js preview --strictPort --host 127.0.0.1 --port ' + web,
          url: 'http://127.0.0.1:' + web + '/',
          timeout: 30000,
        },
        ...(!process.env.AK_STATIC_ONLY
          ? [
              {
                command: '"' + executable + '" -X utf8 -m scripts.serve_test ' + api,
                cwd: resolve('..'),
                url: 'http://127.0.0.1:' + api + '/api/health',
                timeout: 30000,
              },
            ]
          : []),
      ],
})
