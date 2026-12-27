// Bundle the production replay for file:// without touching the normal dist build.
import assert from 'node:assert/strict'
import { mkdir, readFile, writeFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { build } from 'vite'

const root = resolve(import.meta.dirname, '..')
const dir = resolve(root, '../artifacts')
const { output } = await build({
  root,
  build: {
    write: false,
    copyPublicDir: false,
    assetsInlineLimit: Number.MAX_SAFE_INTEGER,
    modulePreload: false,
    cssCodeSplit: false,
    // Includes both React.lazy views and the JSON loaders from import.meta.glob.
    rolldownOptions: { output: { codeSplitting: false } },
  },
})

const entry = output.find((file) => file.type === 'chunk' && file.isEntry)
const styles = output.find((file) => file.fileName.endsWith('.css'))
const template = output.find((file) => file.fileName === 'index.html')
assert(
  entry && styles && template && output.length === 3,
  'Expected only HTML, one script and one stylesheet',
)
assert.deepEqual([...entry.imports, ...entry.dynamicImports], [], 'Unbundled JavaScript dependency')
assert.doesNotMatch(styles.source, /@import\b/i)
for (const [, url] of styles.source.matchAll(/url\(\s*["']?([^"')]+)/gi)) {
  assert.match(url, /^(data:|#)/i, 'Unbundled CSS dependency')
}

const icon = await readFile(resolve(root, 'public/kernel.svg'), 'base64')
// Prevent recorded text from changing the HTML tokenizer state. Replacement
// callbacks also preserve literal dollar sequences in React and the recordings.
const js = entry.code.replace(/<(?=\/?script\b|!--)/gi, '\\x3c')
const css = styles.source.replace(/<(?=\/style\b)/gi, '\\3c ')
const policy =
  "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; img-src data:; base-uri 'none'"
const tags = new Map([
  [
    './kernel.svg',
    '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,' + icon + '" />',
  ],
  ['./' + entry.fileName, '<script type="module">' + js + '</script>'],
  ['./' + styles.fileName, '<style>' + css + '</style>'],
])
const html = template.source
  .replace(
    '<head>',
    () => '<head>\n    <meta http-equiv="Content-Security-Policy" content="' + policy + '" />',
  )
  .replace(/<script\b[^>]*>\s*<\/script>|<link\b[^>]*>/gi, (tag) => {
    const path = tag.match(/\b(?:src|href)=["']([^"']+)["']/i)?.[1]
    const inline = tags.get(path)
    assert(inline, 'Unexpected dependency in index.html: ' + tag)
    tags.delete(path)
    return inline
  })
assert.equal(tags.size, 0, 'Missing script, stylesheet or favicon in index.html')

await mkdir(dir, { recursive: true })
const target = resolve(dir, 'AgentKernel-OS.html')
await writeFile(target, html)
console.log('Wrote %s (%d bytes)', target, Buffer.byteLength(html))
