import { existsSync } from 'node:fs'
import { resolve } from 'node:path'

const venv = process.platform === 'win32' ? '../.venv/Scripts/python.exe' : '../.venv/bin/python'
export const executable = process.env.AK_PYTHON || (existsSync(venv) ? resolve(venv) : 'python')
