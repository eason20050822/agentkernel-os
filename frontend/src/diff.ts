type Part = { text: string; changed: boolean }

const maxDepth = 8
const words = new Intl.Segmenter('zh-CN', { granularity: 'word' })
const graphemes = new Intl.Segmenter('zh-CN', { granularity: 'grapheme' })
const clusters = (text: string) => Array.from(graphemes.segment(text), (s) => s.segment)

function tokenize(text: string) {
  const tokens: string[] = []
  for (const { segment } of words.segment(text)) {
    // ICU sometimes keeps a whole numeric list or a filename in one word.
    // Preserve dotted versions, decimals and grouped thousands as single values.
    if (/^\d[\d.,，;；]*[a-z]*$/i.test(segment)) {
      const numbers = /\d{1,3}(?:,\d{3})+(?!\d)(?:\.\d+)*|\d+(?:\.\d+)*|[a-z]+|./gi
      for (const match of segment.matchAll(numbers)) tokens.push(match[0])
    } else if (/^\w+(?:\.[a-z]\w*)+$/i.test(segment)) {
      for (const token of segment.split(/(\.)/)) tokens.push(token)
    } else if (segment.includes('\u20e3')) {
      // Adjacent keycap emoji can be grouped as a numeric word.
      for (const token of clusters(segment)) tokens.push(token)
    } else tokens.push(segment)
  }
  return tokens
}

// Short aligned edits can share just a unit, field name or path separator.
// Don't break up wholesale rewrites based only on spaces or punctuation.
function countPointEdits(a: string[], b: string[]) {
  if (a.length < 3 || a.length !== b.length) return 0
  let anchored = true,
    meaningfulGaps = true,
    valuesOnly = true
  let span = 0,
    edits = 0
  for (let i = 0; i < a.length; i++) {
    if (a[i] === b[i]) {
      if (/[\r\n]/.test(a[i])) meaningfulGaps = false
      anchored ||= /[^\s\p{P}]|[/\\]/u.test(a[i])
      span = 0
    } else {
      if (!span) {
        edits++
        meaningfulGaps &&= anchored
        anchored = false
      }
      span++
      // A Chinese verb may be segmented as two single characters.
      if (span > 2 || (span === 2 && !/^\p{Script=Han}{4}$/u.test(a[i - 1] + a[i] + b[i - 1] + b[i])))
        return 0
      valuesOnly &&=
        /[\d\p{Extended_Pictographic}]/u.test(a[i]) && /[\d\p{Extended_Pictographic}]/u.test(b[i])
    }
  }
  return valuesOnly || meaningfulGaps ? edits : 0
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
      // Equal repeated phrases split near the middle, keeping both halves within the depth budget.
      const left = i + 1 - size
      const centered =
        size === best.size &&
        shift === best.left - best.right &&
        Math.abs(2 * left + size - a.length) < Math.abs(2 * best.left + size - a.length)
      if (score > best.score || (score === best.score && (size > best.size || centered))) {
        best = { left, right: j + 1 - size, size, score }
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

  function compare(a: string[], b: string[], depth: number): void {
    const edits = depth && countPointEdits(a, b)
    if (edits > 1) {
      // Keep the same mark budget as the recursive path. Merge excess edits in the middle.
      const perSide = 2 ** (depth - 1)
      let seen = 0
      a.forEach((value, i) => {
        const changed = value !== b[i]
        if (changed && (!i || a[i - 1] === b[i - 1])) seen++
        emit(value, b[i], changed || (seen >= perSide && edits - seen > perSide))
      })
      return
    }
    const match = depth && a.length && b.length && commonBlock(a, b)
    if (!match || !match.size) {
      const left = a.join(''),
        right = b.join('')
      // ICU may group a short connector with the following Chinese word on just one side.
      if (
        depth &&
        a.length + b.length > 2 &&
        left.length <= 16 &&
        right.length <= 16 &&
        /^\p{Script=Han}+$/u.test(left) &&
        /^\p{Script=Han}+$/u.test(right)
      ) {
        const x = clusters(left),
          y = clusters(right)
        if (x.length > a.length || y.length > b.length) return compareEdges(x, y, depth - 1)
      }
      // A pasted unbroken string can be one enormous token. Only peel its matching edges.
      if (a.length === 1 && b.length === 1 && Math.min(left.length, right.length) > 128 && depth) {
        return compareEdges(clusters(left), clusters(right), 0)
      }
      emit(left, right, true)
      return
    }
    const { left, right, size } = match
    compare(a.slice(0, left), b.slice(0, right), depth - 1)
    const shared = a.slice(left, left + size).join('')
    emit(shared, shared, false)
    compare(a.slice(left + size), b.slice(right + size), depth - 1)
  }

  function compareEdges(a: string[], b: string[], depth: number) {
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
    compare(a.slice(start, endA), b.slice(start, endB), depth)
    emit(suffix, suffix, false)
  }
  if (before.replace(/\s+/g, '') === after.replace(/\s+/g, '')) {
    // Match whitespace runs at their original text positions, including CRLF as a cluster.
    const a = clusters(before),
      b = clusters(after)
    let i = 0,
      j = 0,
      edits = 0
    while (i < a.length || j < b.length) {
      if (a[i] === b[j]) {
        emit(a[i++], b[j++], false)
        continue
      }
      const left = i,
        right = j
      while (i < a.length && /^\s+$/.test(a[i])) i++
      while (j < b.length && /^\s+$/.test(b[j])) j++
      // Removing whitespace can also join graphemes. Keep any such cluster intact.
      if ((i === left && j === right) || ++edits >= 2 ** maxDepth) {
        compareEdges(a.slice(left), b.slice(right), 0)
        break
      }
      compareEdges(a.slice(left, i), b.slice(right, j), 0)
    }
  } else compareEdges(tokenize(before), tokenize(after), maxDepth)
  return result
}
