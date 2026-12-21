import { describe, expect, it } from 'vitest'
import {
  FILTER_TIERS_MAX_COUNT,
  FILTER_TIERS_MIN_COUNT,
  LIKE_TIER_MAX_VALUE,
  TEXT_TIER_MAX_VALUE,
  buildLikeFilterOptions,
  buildTextFilterOptions,
  formatLikeTiersInput,
  formatTextTiersInput,
  formatTierLabel,
  hexToRgba,
  matchLikeTier,
  normalizeHexColor,
  parseLikeTiersInput,
  parseTextTiersInput,
  parseTiersInput,
} from '../filterTiers'

describe('filterTiers parsing & helpers', () => {
  describe('parseTiersInput generic helper', () => {
    it('supports custom minCount/maxCount, sorts ascending, and returns null defaultValue when unmarked', () => {
      const result = parseTiersInput<{ value: number; tag: string }>(' 30:c , 10:a ', {
        minCount: 2,
        maxCount: 3,
        emptyError: 'empty',
        countError: (min, max) => `count ${min}-${max}`,
        parseItem: (token) => {
          const [v, tag] = token.split(':')
          const num = Number(v)
          if (!Number.isInteger(num) || !tag) return { error: `bad ${token}` }
          return { value: num, tag }
        },
      })
      expect(result).toEqual({
        tiers: [
          { value: 10, tag: 'a' },
          { value: 30, tag: 'c' },
        ],
        defaultValue: null,
      })

      expect(
        parseTiersInput('10:a', {
          minCount: 2,
          maxCount: 3,
          emptyError: 'empty',
          countError: (min, max) => `count ${min}-${max}`,
          parseItem: () => ({ value: 10, tag: 'a' }),
        }),
      ).toEqual({ error: 'count 2-3' })
    })

    it('passes stripped token and rawItem to parseItem and rejects duplicate or multiple default markers', () => {
      const seenPairs: Array<[string, string]> = []
      const res = parseTiersInput(' ＊100:x ', {
        emptyError: 'empty',
        countError: () => 'count',
        parseItem: (token, rawItem) => {
          seenPairs.push([token, rawItem])
          return { value: 100 }
        },
      })
      expect(seenPairs).toEqual([['100:x', '＊100:x']])
      expect(res).toEqual({ tiers: [{ value: 100 }], defaultValue: 100 })

      expect(
        parseTiersInput('*10, *20', {
          emptyError: 'empty',
          countError: () => 'count',
          parseItem: (t) => ({ value: Number(t) }),
        }),
      ).toEqual({ error: '最多只能用 * 标记一个默认档位' })

      expect(
        parseTiersInput('10, 10', {
          emptyError: 'empty',
          countError: () => 'count',
          parseItem: (t) => ({ value: Number(t) }),
        }),
      ).toEqual({ error: '档位阈值不能重复：10' })
    })
  })

  describe('parseLikeTiersInput', () => {
    it('parses single and multiple tiers, sorts ascending, normalizes colors, and preserves default marker', () => {
      expect(parseLikeTiersInput('500:#bbf7d0')).toEqual({
        tiers: [{ value: 500, color: '#bbf7d0' }],
        defaultValue: 0,
      })

      expect(parseLikeTiersInput('*500:#ABC, 5000:#FECACA, 2500:#F0A')).toEqual({
        tiers: [
          { value: 500, color: '#aabbcc' },
          { value: 2500, color: '#ff00aa' },
          { value: 5000, color: '#fecaca' },
        ],
        defaultValue: 500,
      })

      // Full-width punctuation and trailing comma
      expect(parseLikeTiersInput(' 5000：#112233 ， ＊1000：#abc ， ')).toEqual({
        tiers: [
          { value: 1000, color: '#aabbcc' },
          { value: 5000, color: '#112233' },
        ],
        defaultValue: 1000,
      })

      expect(parseLikeTiersInput(`${LIKE_TIER_MAX_VALUE}:#fff`)).toEqual({
        tiers: [{ value: LIKE_TIER_MAX_VALUE, color: '#ffffff' }],
        defaultValue: 0,
      })
    })

    it('rejects empty input and tier counts outside bounds', () => {
      expect(parseLikeTiersInput('')).toContain('不能为空')
      expect(parseLikeTiersInput('   ')).toContain('不能为空')
      expect(parseLikeTiersInput(', ,')).toBe(
        `点赞档位数量必须在 ${FILTER_TIERS_MIN_COUNT} ~ ${FILTER_TIERS_MAX_COUNT} 之间`,
      )
      expect(parseLikeTiersInput('1:#111, 2:#222, 3:#333, 4:#444, 5:#555')).toBe(
        `点赞档位数量必须在 ${FILTER_TIERS_MIN_COUNT} ~ ${FILTER_TIERS_MAX_COUNT} 之间`,
      )
    })

    it('rejects multiple * markers and duplicate thresholds', () => {
      expect(parseLikeTiersInput('*500:#bbf7d0, *2500:#fef08a')).toBe(
        '点赞档位最多只能用 * 标记一个默认档位',
      )
      expect(parseLikeTiersInput('＊500:#bbf7d0, *bad')).toBe(
        '点赞档位最多只能用 * 标记一个默认档位',
      )
      expect(parseLikeTiersInput('500:#bbf7d0, 500:#fecaca')).toBe(
        '点赞档位阈值不能重复：500',
      )
    })

    it('rejects malformed tokens, invalid thresholds, and invalid hex colors', () => {
      expect(parseLikeTiersInput('500')).toContain('点赞档位格式错误「500」')
      expect(parseLikeTiersInput('*500')).toContain('点赞档位格式错误「*500」')
      expect(parseLikeTiersInput('*')).toContain('点赞档位格式错误「*」')
      expect(parseLikeTiersInput('500:#abc:#def')).toContain('点赞档位格式错误')

      expect(parseLikeTiersInput('abc:#bbf7d0')).toContain('必须是正整数')
      expect(parseLikeTiersInput('-10:#bbf7d0')).toContain('必须是正整数')
      expect(parseLikeTiersInput('12.5:#bbf7d0')).toContain('必须是正整数')
      expect(parseLikeTiersInput('0:#bbf7d0')).toContain(`必须在 1 ~ ${LIKE_TIER_MAX_VALUE} 之间`)
      expect(parseLikeTiersInput(`${LIKE_TIER_MAX_VALUE + 1}:#bbf7d0`)).toContain(
        `必须在 1 ~ ${LIKE_TIER_MAX_VALUE} 之间`,
      )

      expect(parseLikeTiersInput('500:')).toContain('颜色格式无效「(空)」')
      expect(parseLikeTiersInput('500:red')).toContain('颜色格式无效「red」')
      expect(parseLikeTiersInput('500:#12')).toContain('颜色格式无效「#12」')
      expect(parseLikeTiersInput('500:#12345')).toContain('颜色格式无效「#12345」')
      expect(parseLikeTiersInput('500:#gggggg')).toContain('颜色格式无效「#gggggg」')
    })
  })

  describe('parseTextTiersInput', () => {
    it('parses single and multiple tiers, sorts ascending, and handles * marker', () => {
      expect(parseTextTiersInput('3000')).toEqual({
        tiers: [3000],
        defaultValue: 0,
      })

      expect(parseTextTiersInput('30000, *3000, 10000')).toEqual({
        tiers: [3000, 10000, 30000],
        defaultValue: 3000,
      })

      expect(parseTextTiersInput(`＊15000， 5000， ${TEXT_TIER_MAX_VALUE}`)).toEqual({
        tiers: [5000, 15000, TEXT_TIER_MAX_VALUE],
        defaultValue: 15000,
      })
    })

    it('rejects empty input and tier counts outside bounds', () => {
      expect(parseTextTiersInput('')).toContain('不能为空')
      expect(parseTextTiersInput('   ')).toContain('不能为空')
      expect(parseTextTiersInput('，,')).toBe(
        `字数档位数量必须在 ${FILTER_TIERS_MIN_COUNT} ~ ${FILTER_TIERS_MAX_COUNT} 之间`,
      )
      expect(parseTextTiersInput('1, 2, 3, 4, 5')).toBe(
        `字数档位数量必须在 ${FILTER_TIERS_MIN_COUNT} ~ ${FILTER_TIERS_MAX_COUNT} 之间`,
      )
    })

    it('rejects multiple * markers, duplicates, and malformed numbers', () => {
      expect(parseTextTiersInput('*3000, *10000')).toBe(
        '字数档位最多只能用 * 标记一个默认档位',
      )
      expect(parseTextTiersInput('3000, 3000')).toBe('字数档位阈值不能重复：3000')
      expect(parseTextTiersInput('*')).toContain('必须是正整数')
      expect(parseTextTiersInput('abc')).toContain('必须是正整数')
      expect(parseTextTiersInput('-500')).toContain('必须是正整数')
      expect(parseTextTiersInput('3000.5')).toContain('必须是正整数')
      expect(parseTextTiersInput('0')).toContain(`必须在 1 ~ ${TEXT_TIER_MAX_VALUE} 之间`)
      expect(parseTextTiersInput(`${TEXT_TIER_MAX_VALUE + 1}`)).toContain(
        `必须在 1 ~ ${TEXT_TIER_MAX_VALUE} 之间`,
      )
    })
  })

  describe('tier formatting and matching utilities', () => {
    it('formats labels, colors, inputs, stepped options, and matches highest satisfied like tier', () => {
      expect(formatTierLabel(0)).toBe('不限')
      expect(formatTierLabel(500)).toBe('500')
      expect(formatTierLabel(2500)).toBe('2.5k')
      expect(formatTierLabel(1_500_000)).toBe('1.5M')

      expect(normalizeHexColor(' #AbC ')).toBe('#aabbcc')
      expect(normalizeHexColor('bad')).toBeNull()
      expect(hexToRgba('#abc', 0.5)).toBe('rgba(170, 187, 204, 0.5)')
      expect(hexToRgba('invalid', 0.25)).toBe('rgba(0, 0, 0, 0.25)')

      const likeTiers = [
        { value: 2500, color: '#fef08a' },
        { value: 500, color: '#bbf7d0' },
      ]
      expect(matchLikeTier(499, likeTiers)).toBeNull()
      expect(matchLikeTier(500, likeTiers)).toEqual({ value: 500, color: '#bbf7d0' })
      expect(matchLikeTier(3000, likeTiers)).toEqual({ value: 2500, color: '#fef08a' })

      expect(buildLikeFilterOptions(likeTiers)).toEqual([
        { value: 0, label: '不限' },
        { value: 500, label: '500', waterColor: '#bbf7d0' },
        { value: 2500, label: '2.5k', waterColor: '#fef08a' },
      ])
      expect(buildTextFilterOptions([10000, 3000])).toEqual([
        { value: 0, label: '不限' },
        { value: 3000, label: '3.0k' },
        { value: 10000, label: '10.0k' },
      ])

      expect(formatLikeTiersInput(likeTiers, 500)).toBe('2500:#fef08a, *500:#bbf7d0')
      expect(formatTextTiersInput([3000, 10000], 10000)).toBe('3000, *10000')
    })
  })
})
