import { describe, expect, it } from 'vitest'
import { formatCronZh } from '../cron'

describe('formatCronZh', () => {
  it('formats daily schedules cleanly', () => {
    expect(formatCronZh('40 2 * * *')).toBe('每天 02:40')
    expect(formatCronZh('0 3 * * *')).toBe('每天 03:00')
    expect(formatCronZh('0 0 * * *')).toBe('每天 00:00')
    expect(formatCronZh('0 8,20 * * *')).toBe('每天 08:00、20:00')
    expect(formatCronZh('0,30 8 * * *')).toBe('每天 08:00、08:30')
  })

  it('formats weekly schedules with natural Chinese weekdays', () => {
    expect(formatCronZh('20 4 * * 1')).toBe('每周一 04:20')
    expect(formatCronZh('0 6 * * 6')).toBe('每周六 06:00')
    expect(formatCronZh('20 4 * * 0')).toBe('每周日 04:20')
    expect(formatCronZh('20 4 * * 7')).toBe('每周日 04:20')
    expect(formatCronZh('0 4 * * MON')).toBe('每周一 04:00')
    expect(formatCronZh('0 4 * * 1-5')).toBe('每周一至周五 04:00')
    expect(formatCronZh('0 4 * * 5-7')).toBe('每周五至周日 04:00')
    expect(formatCronZh('0 4 * * FRI-SUN')).toBe('每周五至周日 04:00')
    expect(formatCronZh('0 4 * * 1,3,5')).toBe('每周一、三、五 04:00')
    expect(formatCronZh('0 4 * * 0,6')).toBe('每周六、日 04:00')
    expect(formatCronZh('0 4 * * 1-3,5')).toBe('每周一至周三、周五 04:00')
    expect(formatCronZh('0 4 * * 0-6')).toBe('每天 04:00')
    expect(formatCronZh('0 4 * * 1-7')).toBe('每天 04:00')
  })

  it('formats monthly and day-interval schedules', () => {
    expect(formatCronZh('0 3 1 * *')).toBe('每月 1 日 03:00')
    expect(formatCronZh('15 10 15 * *')).toBe('每月 15 日 10:15')
    expect(formatCronZh('0 4 1,15 * *')).toBe('每月 1、15 日 04:00')
    expect(formatCronZh('0 4 1-5 * *')).toBe('每月 1 至 5 日 04:00')
    expect(formatCronZh('0 4 */2 * *')).toBe('每 2 天 04:00')
  })

  it('formats yearly and month-restricted schedules', () => {
    expect(formatCronZh('0 4 1 1 *')).toBe('每年 1 月 1 日 04:00')
    expect(formatCronZh('0 4 1 */3 *')).toBe('每 3 个月 1 日 04:00')
    expect(formatCronZh('0 4 * 6 *')).toBe('每年 6 月每天 04:00')
    expect(formatCronZh('*/5 * * 6 *')).toBe('每年 6 月 每 5 分钟')
    expect(formatCronZh('0 4 * 6 1')).toBe('每年 6 月每周一 04:00')
  })

  it('formats sub-day repeating and hour-range schedules', () => {
    expect(formatCronZh('* * * * *')).toBe('每分钟')
    expect(formatCronZh('*/5 * * * *')).toBe('每 5 分钟')
    expect(formatCronZh('0 * * * *')).toBe('每小时')
    expect(formatCronZh('30 * * * *')).toBe('每小时第 30 分')
    expect(formatCronZh('0 */2 * * *')).toBe('每 2 小时')
    expect(formatCronZh('15 */3 * * *')).toBe('每 3 小时第 15 分')
    expect(formatCronZh('0 9-17 * * 1-5')).toBe('每周一至周五 09:00–17:00 每小时')
    expect(formatCronZh('*/15 8-22 * * *')).toBe('每天 08:00–22:59 每 15 分钟')
    expect(formatCronZh('0 * * * 1')).toBe('每周一 每小时')
  })

  it('falls back to cronstrue for dual DOM+DOW constraints and preserves invalid inputs', () => {
    const dual = formatCronZh('0 4 1 * 1')
    expect(dual).toBeTruthy()
    expect(dual).not.toBe('0 4 1 * 1')
    expect(dual).not.toContain('NaN')

    expect(formatCronZh('')).toBe('')
    expect(formatCronZh('   ')).toBe('')
    expect(formatCronZh('invalid')).toBe('invalid')
    expect(formatCronZh('99 99 * * *')).toBe('99 99 * * *')
    expect(formatCronZh('*/0 * * * *')).toBe('*/0 * * * *')
    expect(formatCronZh('0 4 32 * *')).toBe('0 4 32 * *')
    expect(formatCronZh('0 4 * * 8')).toBe('0 4 * * 8')
  })
})
