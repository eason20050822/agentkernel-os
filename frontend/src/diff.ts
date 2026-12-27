type Part = { text: string; changed: boolean }

const words = new Intl.Segmenter('zh-CN', { granularity: 'word' })

function tokenize(text: string) {
  const tokens: string[] = []
  for (const { segment } of words.segment(text)) {
    const measure = /^(\d+(?:[.,]\d+)*)([a-z]+)$/i.exec(segment)
    if (measure) tokens.push(measure[1], measure[2])
    else tokens.push(segment)
  }
  return tokens
}

// First and last occurrences vote for likely alignments, even after a long insertion.
// Cap the number of scans per level without allocating a quadratic edit matrix.
function alignments(a: string[], b: string[]) {
  const positions = new Map<string, [number, number]>()
  b.forEach((word, j) => positions.set(word, [positions.get(word)?.[0] ?? j, j]))
  const votes = new Map<number, number>()
  a.forEach((word, i) => {
    for (const j of positions.get(word) ?? []) {
      const shift = i - j
      votes.set(shift, (votes.get(shift) ?? 0) + 1)
    }
  })
  return [...votes].sort(([x, p], [y, q]) => q - p || Math.abs(x) - Math.abs(y)).slice(0, 64)
}

// Prefer continuous phrases over scattered matches of single characters.
function commonBlock(a: string[], b: string[]) {
  const weights = a.map((t) => (/[\r\n]/.test(t) ? 3 : /^[\s\p{P}]+$/u.test(t) ? 0 : t.length))
  let best = { left: 0, right: 0, size: 0, score: Math.max(a.length, b.length) <= 8 ? 2 : 3 }
  for (const [shift] of alignments(a, b)) {
    let size = 0,
      score = 0
    for (let i = Math.max(shift, 0), j = i - shift; i < a.length && j < b.length; i++, j++) {
      if (a[i] !== b[j]) {
        size = score = 0
        continue
      }
      size++
      score += weights[i]
      if (score > best.score || (score === best.score && size > best.size)) {
        best = { left: i + 1 - size, right: j + 1 - size, size, score }
      }
    }
  }
  return best
}

function append(parts: Part[], text: string, changed: boolean) {
  if (!text) return
  const last = parts.at(-1)
  if (last?.changed === changed) last.text += text
  else parts.push({ text, changed })
}

/** Plain text for the two columns. Render each part as a text node. */
export function diffText(before: string, after: string) {
  const result = { before: [] as Part[], after: [] as Part[] }
  function emit(left: string, right: string, changed: boolean) {
    append(result.before, left, changed)
    append(result.after, right, changed)
  }
  if (before === after || !before || !after) {
    emit(before, after, before !== after)
    return result
  }

  function compare(a: string[], b: string[], depth: number) {
    const match = depth && a.length && b.length && commonBlock(a, b)
    if (!match || !match.size) {
      emit(a.join(''), b.join(''), true)
      return
    }
    const { left, right, size } = match
    compare(a.slice(0, left), b.slice(0, right), depth - 1)
    const shared = a.slice(left, left + size).join('')
    emit(shared, shared, false)
    compare(a.slice(left + size), b.slice(right + size), depth - 1)
  }

  const a = tokenize(before),
    b = tokenize(after)
  let start = 0,
    endA = a.length,
    endB = b.length
  while (start < endA && a[start] === b[start]) start++
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA--
    endB--
  }
  const prefix = a.slice(0, start).join(''),
    suffix = a.slice(endA).join('')
  emit(prefix, prefix, false)
  compare(a.slice(start, endA), b.slice(start, endB), 8)
  emit(suffix, suffix, false)
  return result
}
