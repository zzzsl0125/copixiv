import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  GET: vi.fn(),
  POST: vi.fn(),
  PATCH: vi.fn(),
  PUT: vi.fn(),
  DELETE: vi.fn(),
  uploadWithProgress: vi.fn(),
}))

vi.mock('../client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../client')>()
  return {
    ...actual,
    apiClient: {
      GET: mocks.GET,
      POST: mocks.POST,
      PATCH: mocks.PATCH,
      PUT: mocks.PUT,
      DELETE: mocks.DELETE,
    },
    uploadWithProgress: mocks.uploadWithProgress,
  }
})

import { tagAliasApi, tagPreferenceApi, tagsApi } from '../tags'
import { libraryApi } from '../library'

describe('tagsApi, tagPreferenceApi, tagAliasApi, libraryApi', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('setTagPreference omits sort_index unless explicitly passed', async () => {
    mocks.POST.mockResolvedValue({
      data: { id: 1, tag: 'sci-fi', preference: 'favourite', sort_index: 5, reference_count: 10 },
      error: undefined,
      response: new Response(null, { status: 200 }),
    })

    await tagPreferenceApi.setTagPreference('sci-fi', 'favourite')
    expect(mocks.POST).toHaveBeenNthCalledWith(1, '/api/tag-preferences', {
      body: { tag: 'sci-fi', preference: 'favourite' },
    })

    await tagPreferenceApi.setTagPreference('sci-fi', 'favourite', 3)
    expect(mocks.POST).toHaveBeenNthCalledWith(2, '/api/tag-preferences', {
      body: { tag: 'sci-fi', preference: 'favourite', sort_index: 3 },
    })
  })

  it('updateTagPreference sends PATCH /api/tag-preferences/{pref_id}', async () => {
    mocks.PATCH.mockResolvedValue({
      data: { id: 7, tag: 'ntr', preference: 'blocked', sort_index: 2, reference_count: 4 },
      error: undefined,
      response: new Response(null, { status: 200 }),
    })

    const res = await tagPreferenceApi.updateTagPreference(7, 'blocked')
    expect(res.preference).toBe('blocked')
    expect(mocks.PATCH).toHaveBeenCalledWith('/api/tag-preferences/{pref_id}', {
      params: { path: { pref_id: 7 } },
      body: { preference: 'blocked' },
    })
  })

  it('tagsApi.listTags calls GET /api/tags with query params and signal', async () => {
    const ctrl = new AbortController()
    mocks.GET.mockResolvedValue({
      data: {
        items: [{ name: 'sci-fi', reference_count: 12, preference: 'favourite', alias_count: 1 }],
        total: 1,
      },
      error: undefined,
      response: new Response(null, { status: 200 }),
    })

    const res = await tagsApi.listTags({ q: 'sci', limit: 12, offset: 0, sort: 'count' }, ctrl.signal)
    expect(res.total).toBe(1)
    expect(mocks.GET).toHaveBeenCalledWith('/api/tags', {
      params: {
        query: { q: 'sci', limit: 12, offset: 0, sort: 'count' },
      },
      signal: ctrl.signal,
    })
  })

  it('suggestTagAliases forwards afterTag and excludeTargets', async () => {
    mocks.GET.mockResolvedValue({
      data: { items: [], next_cursor: null, next_after_tag: null },
      error: undefined,
      response: new Response(null, { status: 200 }),
    })

    await tagAliasApi.suggestTagAliases(5, 0, undefined, {
      afterTag: 'alpha',
      excludeTargets: ['skip1', 'skip2'],
    })
    expect(mocks.GET).toHaveBeenCalledWith('/api/tag-aliases/suggest', {
      params: {
        query: {
          limit: 5,
          offset: 0,
          target_tag: undefined,
          after_tag: 'alpha',
          exclude_targets: ['skip1', 'skip2'],
        },
      },
      signal: undefined,
    })
  })

  it('libraryApi.uploadFiles appends comma-joined tags when provided and omits when empty', async () => {
    mocks.uploadWithProgress.mockResolvedValue({ created: 1, duplicate: 0, failed: 0, results: [] })
    const file = new File(['abc'], 'a.txt', { type: 'text/plain' })

    await libraryApi.uploadFiles([file], undefined, 10, ['sci-fi sf', 'original'])
    const formWithTags = mocks.uploadWithProgress.mock.calls[0]![1] as FormData
    expect(formWithTags.get('author_id')).toBe('10')
    expect(formWithTags.get('tags')).toBe('sci-fi sf,original')

    await libraryApi.uploadFiles([file], undefined, null, [])
    const formWithoutTags = mocks.uploadWithProgress.mock.calls[1]![1] as FormData
    expect(formWithoutTags.get('tags')).toBeNull()
  })
})
