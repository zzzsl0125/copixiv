import type { SteppedOption } from '../components/ui/SteppedFilterBar.vue'
import type { LikeFilterTier, SystemConfig } from '../types'

export const FILTER_TIERS_MIN_COUNT = 1
export const FILTER_TIERS_MAX_COUNT = 4
export const LIKE_TIER_MAX_VALUE = 1_000_000
export const TEXT_TIER_MAX_VALUE = 10_000_000

export const DEFAULT_LIKE_TIERS: readonly LikeFilterTier[] = [
  { value: 500, color: '#bbf7d0' },
  { value: 2500, color: '#fef08a' },
  { value: 5000, color: '#fecaca' },
]

export const DEFAULT_TEXT_TIERS: readonly number[] = [3000, 10000, 30000]

export interface ParsedLikeTiers {
  tiers: LikeFilterTier[]
  defaultValue: number
}

export interface ParsedTextTiers {
  tiers: number[]
  defaultValue: number
}

const HEX_COLOR_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/
const POSITIVE_INT_TOKEN_RE = /^\d+$/

export function formatTierLabel(value: number): string {
  if (value <= 0) return '不限'
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`
  if (value >= 1000) return `${(value / 1000).toFixed(1)}k`
  return String(value)
}

export function normalizeHexColor(raw: string): string | null {
  const cleaned = raw.trim()
  if (!HEX_COLOR_RE.test(cleaned)) return null
  if (cleaned.length === 4) {
    return `#${cleaned[1]!}${cleaned[1]!}${cleaned[2]!}${cleaned[2]!}${cleaned[3]!}${cleaned[3]!}`.toLowerCase()
  }
  return cleaned.toLowerCase()
}

export function hexToRgba(hex: string, alpha: number): string {
  const normalized = normalizeHexColor(hex)
  if (!normalized) return `rgba(0, 0, 0, ${alpha})`
  const r = Number.parseInt(normalized.slice(1, 3), 16)
  const g = Number.parseInt(normalized.slice(3, 5), 16)
  const b = Number.parseInt(normalized.slice(5, 7), 16)
  return `rgba(${r}, ${g}, ${b}, ${alpha})`
}

export function resolveLikeTiers(
  config: SystemConfig | null | undefined,
): readonly LikeFilterTier[] {
  const tiers = config?.like_filter_tiers
  return tiers && tiers.length > 0 ? tiers : DEFAULT_LIKE_TIERS
}

export function resolveTextTiers(config: SystemConfig | null | undefined): readonly number[] {
  const tiers = config?.text_filter_tiers
  return tiers && tiers.length > 0 ? tiers : DEFAULT_TEXT_TIERS
}

export function matchLikeTier(
  likes: number,
  tiers: readonly LikeFilterTier[],
): LikeFilterTier | null {
  let matched: LikeFilterTier | null = null
  for (const tier of tiers) {
    if (likes >= tier.value && (!matched || tier.value > matched.value)) {
      matched = tier
    }
  }
  return matched
}

export function buildLikeFilterOptions(tiers: readonly LikeFilterTier[]): SteppedOption[] {
  const sorted = [...tiers].sort((a, b) => a.value - b.value)
  return [
    { value: 0, label: '不限' },
    ...sorted.map((tier) => ({
      value: tier.value,
      label: formatTierLabel(tier.value),
      waterColor: tier.color,
    })),
  ]
}

export function buildTextFilterOptions(tiers: readonly number[]): SteppedOption[] {
  const sorted = [...tiers].sort((a, b) => a - b)
  return [
    { value: 0, label: '不限' },
    ...sorted.map((value) => ({
      value,
      label: formatTierLabel(value),
    })),
  ]
}

export function formatLikeTiersInput(
  tiers: readonly LikeFilterTier[],
  defaultValue = 0,
): string {
  return tiers
    .map((t) => `${defaultValue > 0 && t.value === defaultValue ? '*' : ''}${t.value}:${t.color}`)
    .join(', ')
}

export function formatTextTiersInput(
  tiers: readonly number[],
  defaultValue = 0,
): string {
  return tiers
    .map((v) => `${defaultValue > 0 && v === defaultValue ? '*' : ''}${v}`)
    .join(', ')
}

function stripDefaultStar(token: string): { isDefault: boolean; body: string } {
  const trimmed = token.trim()
  if (trimmed.startsWith('*') || trimmed.startsWith('＊')) {
    return { isDefault: true, body: trimmed.slice(1).trim() }
  }
  return { isDefault: false, body: trimmed }
}

function parsePositiveIntToken(
  token: string,
  label: string,
  maxValue: number,
): number | string {
  if (!POSITIVE_INT_TOKEN_RE.test(token)) {
    return `${label}必须是正整数（如 500）`
  }
  const num = Number(token)
  if (!Number.isSafeInteger(num) || num < 1 || num > maxValue) {
    return `${label}必须在 1 ~ ${maxValue} 之间`
  }
  return num
}

function isTierParseError(res: object): res is { error: string } {
  return 'error' in res && typeof (res as { error?: unknown }).error === 'string'
}

export interface ParseTiersOptions<T extends { value: number }> {
  minCount?: number
  maxCount?: number
  emptyError: string
  countError: (min: number, max: number) => string
  multipleDefaultError?: string
  duplicateError?: (value: number) => string
  parseItem: (token: string, rawItem: string) => T | { error: string }
}

export function parseTiersInput<T extends { value: number }>(
  raw: string,
  opts: ParseTiersOptions<T>,
): { tiers: T[]; defaultValue: number | null } | { error: string } {
  const minCount = opts.minCount ?? FILTER_TIERS_MIN_COUNT
  const maxCount = opts.maxCount ?? FILTER_TIERS_MAX_COUNT
  const trimmed = raw.trim()
  if (!trimmed) {
    return { error: opts.emptyError }
  }
  const tokens = trimmed
    .split(/[,，]/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (tokens.length < minCount || tokens.length > maxCount) {
    return { error: opts.countError(minCount, maxCount) }
  }

  const parsed: T[] = []
  const seen = new Set<number>()
  let defaultValue: number | null = null

  for (const rawItem of tokens) {
    const { isDefault, body } = stripDefaultStar(rawItem)
    if (isDefault && defaultValue !== null) {
      return { error: opts.multipleDefaultError ?? '最多只能用 * 标记一个默认档位' }
    }
    const item = opts.parseItem(body, rawItem)
    if (isTierParseError(item)) {
      return { error: item.error }
    }
    if (seen.has(item.value)) {
      return {
        error: opts.duplicateError
          ? opts.duplicateError(item.value)
          : `档位阈值不能重复：${item.value}`,
      }
    }
    seen.add(item.value)
    if (isDefault) defaultValue = item.value
    parsed.push(item)
  }

  return {
    tiers: parsed.sort((a, b) => a.value - b.value),
    defaultValue,
  }
}

export function parseLikeTiersInput(raw: string): ParsedLikeTiers | string {
  const result = parseTiersInput<LikeFilterTier>(raw, {
    emptyError: '点赞档位不能为空，格式如 *500:#bbf7d0, 2500:#fef08a, 5000:#fecaca',
    countError: (min, max) => `点赞档位数量必须在 ${min} ~ ${max} 之间`,
    multipleDefaultError: '点赞档位最多只能用 * 标记一个默认档位',
    duplicateError: (val) => `点赞档位阈值不能重复：${val}`,
    parseItem: (token, rawItem) => {
      const parts = token.split(/[:：]/)
      if (parts.length !== 2) {
        return { error: `点赞档位格式错误「${rawItem}」，请使用 阈值:颜色（如 *500:#bbf7d0）` }
      }
      const val = parsePositiveIntToken(parts[0]!.trim(), '点赞档位阈值', LIKE_TIER_MAX_VALUE)
      if (typeof val === 'string') return { error: val }
      const color = normalizeHexColor(parts[1]!)
      if (!color) {
        return { error: `颜色格式无效「${parts[1]!.trim() || '(空)'}」，请使用 #RGB 或 #RRGGBB` }
      }
      return { value: val, color }
    },
  })
  if ('error' in result) return result.error
  return {
    tiers: result.tiers,
    defaultValue: result.defaultValue ?? 0,
  }
}

export function parseTextTiersInput(raw: string): ParsedTextTiers | string {
  const result = parseTiersInput<{ value: number }>(raw, {
    emptyError: '字数档位不能为空，格式如 *3000, 10000, 30000',
    countError: (min, max) => `字数档位数量必须在 ${min} ~ ${max} 之间`,
    multipleDefaultError: '字数档位最多只能用 * 标记一个默认档位',
    duplicateError: (val) => `字数档位阈值不能重复：${val}`,
    parseItem: (token) => {
      const val = parsePositiveIntToken(token, '字数档位阈值', TEXT_TIER_MAX_VALUE)
      if (typeof val === 'string') return { error: val }
      return { value: val }
    },
  })
  if ('error' in result) return result.error
  return {
    tiers: result.tiers.map((t) => t.value),
    defaultValue: result.defaultValue ?? 0,
  }
}
