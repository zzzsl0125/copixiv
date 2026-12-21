import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import SearchHistoryPopup from '../features/SearchHistoryPopup.vue'
import type { SearchHistory } from '../../types'

function makeHistoryItem(
  id: number,
  type: string,
  value: string,
  displayValue: string | null = null,
): SearchHistory {
  return {
    id,
    type,
    value,
    display_value: displayValue,
    timestamp: '2026-05-01T12:00:00Z',
  }
}

describe('SearchHistoryPopup', () => {
  it('renders Chinese type badges for all supported DSL fields and hides badge for keyword', () => {
    const cases: Array<[string, string]> = [
      ['author', '作者'],
      ['author_name', '作者'],
      ['author_id', '作者 ID'],
      ['series', '系列'],
      ['series_name', '系列'],
      ['series_id', '系列 ID'],
      ['tag', '标签'],
      ['tags', '标签'],
      ['title', '标题'],
      ['id', 'ID'],
      ['source', '书源'],
      ['is_favourite', '收藏'],
      ['is_special_follow', '特别关注'],
      ['has_epub', 'EPUB'],
      ['like', '点赞'],
      ['view', '浏览'],
      ['text', '字数'],
      ['create_time', '日期'],
      ['series_index', '章节号'],
    ]

    const history: SearchHistory[] = [
      ...cases.map(([type], idx) => makeHistoryItem(idx + 1, type, `val-${type}`)),
      makeHistoryItem(100, 'keyword', '奇幻冒险'),
      makeHistoryItem(101, 'custom_field', 'xyz'),
    ]

    const wrapper = mount(SearchHistoryPopup, {
      props: {
        show: true,
        history,
      },
    })

    const rows = wrapper.findAll('li[role="button"]')
    expect(rows).toHaveLength(cases.length + 2)

    cases.forEach(([type, expectedLabel], idx) => {
      const row = rows[idx]!
      const badge = row.find('span.bg-gray-200')
      expect(badge.exists(), `missing badge for ${type}`).toBe(true)
      expect(badge.text()).toBe(expectedLabel)
      expect(badge.classes()).toContain('shrink-0')
      expect(row.find('div.min-w-0').exists()).toBe(true)
      expect(row.find('span.truncate').text()).toBe(`val-${type}`)
    })

    // keyword row omits type badge
    const keywordRow = rows[cases.length]!
    expect(keywordRow.find('span.bg-gray-200').exists()).toBe(false)
    expect(keywordRow.find('span.truncate').text()).toBe('奇幻冒险')

    // unknown type falls back to raw item.type
    const fallbackRow = rows[cases.length + 1]!
    expect(fallbackRow.find('span.bg-gray-200').text()).toBe('custom_field')
  })

  it('prefers display_value and emits select-item, delete-item, and clear-all without bubbling', async () => {
    const item = makeHistoryItem(7, 'author_id', '42', '示例作者')
    const wrapper = mount(SearchHistoryPopup, {
      props: {
        show: true,
        history: [item],
      },
    })

    const row = wrapper.get('li[role="button"]')
    expect(row.find('span.truncate').text()).toBe('示例作者')

    await row.trigger('click')
    await row.trigger('keydown.enter')
    await row.trigger('keydown.space')
    expect(wrapper.emitted('select-item')).toEqual([[item], [item], [item]])

    const deleteBtn = row.get('button[aria-label="删除搜索历史：示例作者"]')
    await deleteBtn.trigger('click')
    expect(wrapper.emitted('delete-item')).toEqual([[7]])
    // Click on delete button must not bubble up to select-item
    expect(wrapper.emitted('select-item')).toHaveLength(3)

    await wrapper.get('button').trigger('click')
    expect(wrapper.emitted('clear-all')).toEqual([[]])
  })

  it('stays hidden when show is false or history is empty', () => {
    const hiddenWrapper = mount(SearchHistoryPopup, {
      props: {
        show: false,
        history: [makeHistoryItem(1, 'keyword', 'abc')],
      },
    })
    expect(hiddenWrapper.html()).toBe('<!--v-if-->')

    const emptyWrapper = mount(SearchHistoryPopup, {
      props: {
        show: true,
        history: [],
      },
    })
    expect(emptyWrapper.html()).toBe('<!--v-if-->')
  })
})
