/** Offline Router.choose for the default rate card and healthy model pools. */
import type { Tier } from '../types.ts'

const threshold = 0.5
// Python's \b and \w include Unicode letters and digits. Keep English verbs
// embedded in identifiers or quoted text out of the instruction classifier.
const quoted = /“[^”]*”|「[^」]*」|"[^"]*"|(?<![\p{L}\p{N}_])'[^']*'(?![\p{L}\p{N}_])|`[^`]*`/gu
const wordStart = String.raw`(?<![\p{L}\p{N}_])`
const wordEnd = String.raw`(?![\p{L}\p{N}_])`
const reason = new RegExp(
  '是否|能否|应该|可否|可以.{0,24}吗|能.{0,32}吗|判断|决策|评估|风险|给出.{0,10}条件|' +
    '如果|假设|若(?!干)|推断|逻辑推理|推理出|推导|反事实|因果|为什么|为何|归因|瓶颈|根因|' +
    '权衡|规划|设计|安排|确保|制定.{0,12}(?:方案|计划|策略)|最优|最短|推演|' +
    `${wordStart}(?:should|would|can we|could we|whether|what if|if|suppos(?:e|ing)|had we|without|` +
    'safe to|decide|assess|weigh|evaluate|justify|infer|indirectly|deduce|trace|' +
    'why|reason through|root cause|caus(?:al|ality)|reconcile|trade-?offs?|prioriti[sz]e|' +
    `plan|design|strategy|schedule|optimi[sz]e|recommend|propose)${wordEnd}`,
  'iu',
)
const extract = new RegExp(
  String.raw`^(?:请|麻烦|帮我|please\s+)?(?:只|仅|原样|逐字|直接|用一句话|一句话)?(?:` +
    '列出|查出|抽取|摘[录出]|提取|复述|转述|抄[写录下出]|翻译|转写|朗读|读取|格式化|' +
    '简述|概括|改写|换个说法|.{0,24}(?:只需|仅需|只要)(?:提取|列出|摘录|查找|显示)|' +
    '(?:从|把|将|用).{0,64}(?:摘出|提取|替换为|转成|转换成|转述|简述|改成|改写|翻译)|' +
    '(?:copy|repeat|quote|transcribe|translate|format|reformat|lowercase|uppercase|' +
    'give (?:only|just)|find the|summari[sz]e|convert|extract|return|read|print|list|' +
    `render|restate|reword|paraphrase|say)${wordEnd})`,
  'iu',
)
const givenAnd = new RegExp(`${wordStart}(?:given|based on)${wordEnd}.*${wordStart}and${wordEnd}`, 'iu')

function classify(chars: string[]) {
  const head = chars.slice(0, 512).join('').trim().split('\n', 1)[0].replace(quoted, '…')
  const clues = /[?？]$/u.test(head) && (/[,，;；。].*[,，;；。]/u.test(head) || givenAnd.test(head))
  if (reason.test(head) || clues) return 'reason'
  return extract.test(head) ? 'extract' : 'general'
}

// toFixed rounds exact midpoint ties up. Python rounds them to even.
// A binary float can be an exact decimal midpoint only at odd / 2^(digits+1).
function fixed(n: number, digits: number) {
  const scale = 10 ** digits
  if (Number.isInteger(n * 2 ** (digits + 1)) && (n * scale) % 2 === 0.5)
    n = Math.floor(n * scale) / scale
  return n.toFixed(digits)
}

export function previewRoute(prompt: string, depth = 0, tools = 0, override: Tier | null = null) {
  if (![depth, tools].every((n) => Number.isInteger(n) && n >= 0)) {
    throw new RangeError('路由深度和工具数量应为非负整数')
  }
  if (override != null && override !== 'fast' && override !== 'strong') {
    throw new RangeError('未知模型档位')
  }
  const chars = [...prompt]
  const sample = chars.slice(0, 4096)
  const counts = new Map<string, number>()
  for (const ch of sample) counts.set(ch, (counts.get(ch) ?? 0) + 1)
  let entropy = 0
  for (const n of counts.values()) {
    const p = n / sample.length
    entropy -= p * Math.log2(p)
  }
  const d = 0.2 * Math.min(depth, 3)
  const t = 0.15 * Math.min(tools, 4)
  const length = 0.4 * Math.min(chars.length / 2048, 1)
  const diversity = 0.25 * Math.min(entropy / 6, 1)
  const intent = classify(sample)
  let value = Math.min(1, d + t + length + diversity)
  if (intent === 'reason') value = Math.max(value, 0.6 + 0.2 * value)
  if (intent === 'extract' && tools <= 1) value = Math.min(value, 0.45)
  const score = Number(fixed(value, 6))
  const tier: Tier = override ?? (score >= threshold ? 'strong' : 'fast')
  const features = [
    `depth=${depth}(+${fixed(d, 2)})`,
    `tools=${tools}(+${fixed(t, 2)})`,
    `chars=${chars.length}(+${fixed(length, 2)})`,
    `entropy=${fixed(entropy, 2)}(+${fixed(diversity, 2)})`,
    `intent=${intent}`,
    `score=${score.toFixed(6)}`,
    `threshold=${threshold}`,
  ]
  if (override) features.push(`override=${override}`)
  return { tier, score, reason: features.join(', ') }
}
