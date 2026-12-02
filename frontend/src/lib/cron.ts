import cronstrue from 'cronstrue'
import 'cronstrue/locales/zh_CN'

type MinuteSpec =
  | { kind: 'every' }
  | { kind: 'step'; step: number }
  | { kind: 'list'; values: number[] }

type HourSpec =
  | { kind: 'every' }
  | { kind: 'step'; step: number }
  | { kind: 'range'; start: number; end: number; step: number }
  | { kind: 'list'; values: number[] }

type DomSpec =
  | { kind: 'every' }
  | { kind: 'step'; step: number }
  | { kind: 'specific'; text: string }

type MonthSpec =
  | { kind: 'every' }
  | { kind: 'step'; step: number }
  | { kind: 'specific'; text: string }

type DowSpec =
  | { kind: 'every' }
  | { kind: 'specific'; text: string }

const DOW_SHORT = ['日', '一', '二', '三', '四', '五', '六'] as const

const DOW_ALIASES: Readonly<Record<string, number>> = {
  SUN: 0,
  MON: 1,
  TUE: 2,
  WED: 3,
  THU: 4,
  FRI: 5,
  SAT: 6,
}

const MONTH_ALIASES: Readonly<Record<string, number>> = {
  JAN: 1,
  FEB: 2,
  MAR: 3,
  APR: 4,
  MAY: 5,
  JUN: 6,
  JUL: 7,
  AUG: 8,
  SEP: 9,
  OCT: 10,
  NOV: 11,
  DEC: 12,
}

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

function parseStrictInt(raw: string, min: number, max: number): number | null {
  if (!/^\d+$/.test(raw)) return null
  const val = Number(raw)
  return Number.isInteger(val) && val >= min && val <= max ? val : null
}

function parseStep(raw: string, maxStep: number): number | null {
  const match = /^\*\/(\d+)$/.exec(raw)
  if (!match) return null
  return parseStrictInt(match[1]!, 1, maxStep)
}

function parseUniqueSortedIntList(raw: string, min: number, max: number): number[] | null {
  const items = raw.split(',')
  const seen = new Set<number>()
  for (const item of items) {
    const val = parseStrictInt(item, min, max)
    if (val === null) return null
    seen.add(val)
  }
  return Array.from(seen).sort((a, b) => a - b)
}

function parseMinuteField(raw: string): MinuteSpec | null {
  if (raw === '*') return { kind: 'every' }
  const step = parseStep(raw, 59)
  if (step !== null) {
    return step === 1 ? { kind: 'every' } : { kind: 'step', step }
  }
  const values = parseUniqueSortedIntList(raw, 0, 59)
  return values ? { kind: 'list', values } : null
}

function parseHourField(raw: string): HourSpec | null {
  if (raw === '*') return { kind: 'every' }
  const step = parseStep(raw, 23)
  if (step !== null) {
    return step === 1 ? { kind: 'every' } : { kind: 'step', step }
  }
  const rangeMatch = /^(\d+)-(\d+)(?:\/(\d+))?$/.exec(raw)
  if (rangeMatch) {
    const start = parseStrictInt(rangeMatch[1]!, 0, 23)
    const end = parseStrictInt(rangeMatch[2]!, 0, 23)
    const rangeStep = rangeMatch[3] !== undefined ? parseStrictInt(rangeMatch[3], 1, 23) : 1
    if (start === null || end === null || rangeStep === null || start > end) return null
    if (start === 0 && end === 23) {
      return rangeStep === 1 ? { kind: 'every' } : { kind: 'step', step: rangeStep }
    }
    if (start === end && rangeStep === 1) {
      return { kind: 'list', values: [start] }
    }
    return { kind: 'range', start, end, step: rangeStep }
  }
  const values = parseUniqueSortedIntList(raw, 0, 23)
  return values ? { kind: 'list', values } : null
}

function formatTimePart(
  min: MinuteSpec,
  hour: HourSpec,
): { text: string; needsDailyPrefix: boolean } | null {
  if (hour.kind === 'every') {
    if (min.kind === 'every') return { text: '每分钟', needsDailyPrefix: false }
    if (min.kind === 'step') return { text: `每 ${min.step} 分钟`, needsDailyPrefix: false }
    if (min.values.length === 1 && min.values[0] === 0) {
      return { text: '每小时', needsDailyPrefix: false }
    }
    return { text: `每小时第 ${min.values.join('、')} 分`, needsDailyPrefix: false }
  }

  if (hour.kind === 'step') {
    if (min.kind !== 'list') return null
    if (min.values.length === 1 && min.values[0] === 0) {
      return { text: `每 ${hour.step} 小时`, needsDailyPrefix: false }
    }
    return { text: `每 ${hour.step} 小时第 ${min.values.join('、')} 分`, needsDailyPrefix: false }
  }

  if (hour.kind === 'range') {
    if (min.kind === 'every' && hour.step === 1) {
      return {
        text: `${pad2(hour.start)}:00–${pad2(hour.end)}:59 每分钟`,
        needsDailyPrefix: true,
      }
    }
    if (min.kind === 'step' && hour.step === 1) {
      return {
        text: `${pad2(hour.start)}:00–${pad2(hour.end)}:59 每 ${min.step} 分钟`,
        needsDailyPrefix: true,
      }
    }
    if (min.kind === 'list' && min.values.length === 1) {
      const m = min.values[0]!
      const interval = hour.step === 1 ? '每小时' : `每 ${hour.step} 小时`
      return {
        text: `${pad2(hour.start)}:${pad2(m)}–${pad2(hour.end)}:${pad2(m)} ${interval}`,
        needsDailyPrefix: true,
      }
    }
    return null
  }

  if (min.kind === 'every' && hour.values.length === 1) {
    const h = hour.values[0]!
    return { text: `${pad2(h)}:00–${pad2(h)}:59 每分钟`, needsDailyPrefix: true }
  }
  if (min.kind === 'step' && hour.values.length === 1) {
    const h = hour.values[0]!
    return { text: `${pad2(h)}:00–${pad2(h)}:59 每 ${min.step} 分钟`, needsDailyPrefix: true }
  }
  if (min.kind === 'list' && hour.values.length * min.values.length <= 6) {
    const times: string[] = []
    for (const h of hour.values) {
      for (const m of min.values) {
        times.push(`${pad2(h)}:${pad2(m)}`)
      }
    }
    return { text: times.join('、'), needsDailyPrefix: true }
  }
  return null
}

function parseDomField(raw: string): DomSpec | null {
  if (raw === '*') return { kind: 'every' }
  const step = parseStep(raw, 31)
  if (step !== null) {
    return step === 1 ? { kind: 'every' } : { kind: 'step', step }
  }
  const rangeMatch = /^(\d+)-(\d+)$/.exec(raw)
  if (rangeMatch) {
    const start = parseStrictInt(rangeMatch[1]!, 1, 31)
    const end = parseStrictInt(rangeMatch[2]!, 1, 31)
    if (start === null || end === null || start > end) return null
    return start === end
      ? { kind: 'specific', text: `${start} 日` }
      : { kind: 'specific', text: `${start} 至 ${end} 日` }
  }
  const values = parseUniqueSortedIntList(raw, 1, 31)
  return values ? { kind: 'specific', text: `${values.join('、')} 日` } : null
}

function parseMonthAtom(raw: string): number | null {
  const intVal = parseStrictInt(raw, 1, 12)
  if (intVal !== null) return intVal
  return MONTH_ALIASES[raw.toUpperCase()] ?? null
}

function parseMonthField(raw: string): MonthSpec | null {
  if (raw === '*') return { kind: 'every' }
  const step = parseStep(raw, 12)
  if (step !== null) {
    return step === 1 ? { kind: 'every' } : { kind: 'step', step }
  }
  if (!raw.includes(',') && raw.includes('-')) {
    const parts = raw.split('-')
    if (parts.length !== 2) return null
    const start = parseMonthAtom(parts[0]!)
    const end = parseMonthAtom(parts[1]!)
    if (start === null || end === null || start > end) return null
    if (start === 1 && end === 12) return { kind: 'every' }
    return start === end
      ? { kind: 'specific', text: `${start} 月` }
      : { kind: 'specific', text: `${start} 至 ${end} 月` }
  }
  const seen = new Set<number>()
  for (const item of raw.split(',')) {
    const val = parseMonthAtom(item)
    if (val === null) return null
    seen.add(val)
  }
  if (seen.size === 12) return { kind: 'every' }
  const values = Array.from(seen).sort((a, b) => a - b)
  return { kind: 'specific', text: `${values.join('、')} 月` }
}

function parseDowAtomRaw(raw: string): number | null {
  const intVal = parseStrictInt(raw, 0, 7)
  if (intVal !== null) return intVal
  return DOW_ALIASES[raw.toUpperCase()] ?? null
}

function parseDowRange(raw: string): { start: number; end: number } | null {
  const parts = raw.split('-')
  if (parts.length !== 2) return null
  const start = parseDowAtomRaw(parts[0]!)
  let end = parseDowAtomRaw(parts[1]!)
  if (start === null || end === null) return null
  if (parts[1]!.toUpperCase() === 'SUN' && start >= 1) {
    end = 7
  }
  if (start > end) return null
  return { start, end }
}

function isFullWeekRange(start: number, end: number): boolean {
  return (start === 0 && end >= 6) || (start === 1 && end === 7)
}

function parseDowField(raw: string): DowSpec | null {
  if (raw === '*') return { kind: 'every' }
  const step = parseStep(raw, 7)
  if (step !== null) {
    return step === 1 ? { kind: 'every' } : null
  }
  if (!raw.includes(',') && raw.includes('-')) {
    const range = parseDowRange(raw)
    if (!range) return null
    if (isFullWeekRange(range.start, range.end)) return { kind: 'every' }
    const s = range.start % 7
    const e = range.end % 7
    if (s === e) return { kind: 'specific', text: `每周${DOW_SHORT[s]!}` }
    return { kind: 'specific', text: `每周${DOW_SHORT[s]!}至周${DOW_SHORT[e]!}` }
  }

  const items = raw.split(',')
  if (!raw.includes('-')) {
    const seen = new Set<number>()
    for (const item of items) {
      const val = parseDowAtomRaw(item)
      if (val === null) return null
      seen.add(val % 7)
    }
    if (seen.size === 7) return { kind: 'every' }
    const days = Array.from(seen).sort((a, b) => (a === 0 ? 7 : a) - (b === 0 ? 7 : b))
    return {
      kind: 'specific',
      text: `每周${days.map((d) => DOW_SHORT[d]!).join('、')}`,
    }
  }

  const parts: string[] = []
  for (const item of items) {
    if (item.includes('-')) {
      const range = parseDowRange(item)
      if (!range) return null
      if (isFullWeekRange(range.start, range.end)) return { kind: 'every' }
      const s = range.start % 7
      const e = range.end % 7
      parts.push(s === e ? `周${DOW_SHORT[s]!}` : `周${DOW_SHORT[s]!}至周${DOW_SHORT[e]!}`)
    } else {
      const val = parseDowAtomRaw(item)
      if (val === null) return null
      parts.push(`周${DOW_SHORT[val % 7]!}`)
    }
  }
  return { kind: 'specific', text: `每${parts.join('、')}` }
}

function formatStandardCronZh(expr: string): string | null {
  const fields = expr.split(/\s+/)
  if (fields.length !== 5) return null

  const min = parseMinuteField(fields[0]!)
  const hour = parseHourField(fields[1]!)
  const dom = parseDomField(fields[2]!)
  const month = parseMonthField(fields[3]!)
  const dow = parseDowField(fields[4]!)
  if (!min || !hour || !dom || !month || !dow) return null

  const time = formatTimePart(min, hour)
  if (!time) return null

  // POSIX cron treats restricted DOM + restricted DOW as OR; fall back to cronstrue.
  if (dom.kind !== 'every' && dow.kind !== 'every') return null

  if (month.kind === 'every') {
    if (dom.kind === 'every' && dow.kind === 'every') {
      return time.needsDailyPrefix ? `每天 ${time.text}` : time.text
    }
    if (dom.kind === 'step') {
      return `每 ${dom.step} 天 ${time.text}`
    }
    if (dom.kind === 'specific') {
      return `每月 ${dom.text} ${time.text}`
    }
    if (dow.kind === 'specific') {
      return `${dow.text} ${time.text}`
    }
    return null
  }

  if (dom.kind === 'step') return null

  const monthPrefix = month.kind === 'step' ? `每 ${month.step} 个月` : `每年 ${month.text}`
  if (dom.kind === 'every' && dow.kind === 'every') {
    return time.needsDailyPrefix ? `${monthPrefix}每天 ${time.text}` : `${monthPrefix} ${time.text}`
  }
  if (dom.kind === 'specific') {
    return `${monthPrefix} ${dom.text} ${time.text}`
  }
  if (dow.kind === 'specific') {
    return `${monthPrefix}${dow.text} ${time.text}`
  }
  return null
}

/** Format a 5-field cron expression into natural Chinese, falling back to `cronstrue`. */
export function formatCronZh(expr: string): string {
  const trimmed = expr.trim()
  if (!trimmed) return ''

  const formatted = formatStandardCronZh(trimmed)
  if (formatted !== null) return formatted

  try {
    return cronstrue.toString(trimmed, {
      locale: 'zh_CN',
      use24HourTimeFormat: true,
    })
  } catch {
    return trimmed
  }
}
