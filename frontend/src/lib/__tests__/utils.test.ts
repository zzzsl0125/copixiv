import { afterEach, describe, expect, it, vi } from 'vitest'
import { downloadUrl, formatLocalDate, formatNumber } from '../utils'

describe('formatNumber', () => {
  it('formats undefined, zero, below 10k, and 10k+ values', () => {
    expect(formatNumber(undefined)).toBe('0')
    expect(formatNumber(0)).toBe('0')
    expect(formatNumber(42)).toBe('42')
    expect(formatNumber(9999)).toBe('9999')
    expect(formatNumber(10000)).toBe('1.0w')
    expect(formatNumber(12345)).toBe('1.2w')
  })
})

describe('formatLocalDate', () => {
  it('handles empty, bare date, invalid, and UTC ISO timestamps in local timezone', () => {
    expect(formatLocalDate(undefined)).toBe('')
    expect(formatLocalDate(null)).toBe('')
    expect(formatLocalDate('')).toBe('')
    expect(formatLocalDate('2026-10-19')).toBe('2026-10-19')
    expect(formatLocalDate('not-a-date-string')).toBe('not-a-date')

    const utcIso = '2026-12-23T22:08:26Z'
    const d = new Date(utcIso)
    const expected = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
    expect(formatLocalDate(utcIso)).toBe(expected)
  })
})

describe('downloadUrl', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('downloadUrl clicks a new-tab anchor with noopener and cleans up DOM', () => {
    let clickedHref = ''
    let clickedTarget = ''
    let clickedRel = ''
    let attachedDuringClick = false

    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) {
        clickedHref = this.href
        clickedTarget = this.target
        clickedRel = this.rel
        attachedDuringClick = document.body.contains(this)
      })

    downloadUrl('/api/novels/1/download?format=epub')

    expect(clickSpy).toHaveBeenCalledTimes(1)
    expect(attachedDuringClick).toBe(true)
    expect(clickedHref).toContain('/api/novels/1/download?format=epub')
    expect(clickedTarget).toBe('_blank')
    expect(clickedRel).toBe('noopener')
    expect(document.body.querySelectorAll('a')).toHaveLength(0)
  })
})
