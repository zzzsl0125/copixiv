import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import SearchHistoryPopup from '../features/SearchHistoryPopup.vue'
import type { SearchHistory } from '../../types'

function makeItem(id: number, type: string, value: string, display_value?: string): SearchHistory {
  return { id, type, value, display_value: display_value ?? value, timestamp: '2026-01-01T00:00:00Z' }
}

describe('SearchHistoryPopup', () => {
  it('renders 外部键 badge for source_key and active v3 labels', () => {
    const wrapper = mount(SearchHistoryPopup, {
      props: {
        show: true,
        history: [
          makeItem(1, 'keyword', '星空'),
          makeItem(2, 'source_key', '12345678'),
          makeItem(3, 'tags', '百合'),
          makeItem(4, 'author_id', '42', 'Alice'),
          makeItem(5, 'series_id', '7', 'MySeries'),
          makeItem(6, 'source', 'esj'),
        ],
      },
    })

    const items = wrapper.findAll('li')
    expect(items).toHaveLength(6)
    expect(items[0]!.find('span.bg-gray-200').exists()).toBe(false)
    expect(items[1]!.find('span.bg-gray-200').text()).toBe('外部键')
    expect(items[2]!.find('span.bg-gray-200').text()).toBe('标签')
    expect(items[3]!.find('span.bg-gray-200').text()).toBe('作者 ID')
    expect(items[4]!.find('span.bg-gray-200').text()).toBe('系列 ID')
    expect(items[5]!.find('span.bg-gray-200').text()).toBe('书源')
  })

  it('does not retain dead v2 DSL labels', () => {
    const wrapper = mount(SearchHistoryPopup, {
      props: {
        show: true,
        history: [
          makeItem(1, 'author_name', 'Bob'),
          makeItem(2, 'has_epub', 'true'),
          makeItem(3, 'series_index', '2'),
        ],
      },
    })

    const badges = wrapper.findAll('span.bg-gray-200').map((el) => el.text())
    expect(badges).toEqual(['author_name', 'has_epub', 'series_index'])
  })
})
