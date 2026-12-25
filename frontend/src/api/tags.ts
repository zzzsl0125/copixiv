import { apiClient, unwrap, unwrapVoid } from './client'
import type { components } from '../types/api.generated'
import type {
  ListTagsParams,
  SuggestTagAliasesOptions,
  TagAlias,
  TagAliasSuggestList,
  TagListResponse,
  TagPreference,
  TagPreferenceKind,
} from '../types/tags'

export const tagsApi = {
  async listTags(params: ListTagsParams = {}, signal?: AbortSignal): Promise<TagListResponse> {
    const res = await apiClient.GET('/api/tags', {
      params: {
        query: {
          q: params.q || undefined,
          limit: params.limit,
          offset: params.offset,
          sort: params.sort,
        },
      },
      signal,
    })
    return unwrap(res, '加载标签列表失败')
  },
}

export const tagPreferenceApi = {
  async getTagPreferences(signal?: AbortSignal): Promise<TagPreference[]> {
    const res = await apiClient.GET('/api/tag-preferences', { signal })
    return unwrap(res, '加载标签偏好失败')
  },

  async setTagPreference(
    tag: string,
    preference: components['schemas']['TagPreferenceCreate']['preference'],
    sortIndex?: number,
  ): Promise<TagPreference> {
    const body: components['schemas']['TagPreferenceCreate'] =
      sortIndex !== undefined ? { tag, preference, sort_index: sortIndex } : { tag, preference }
    const res = await apiClient.POST('/api/tag-preferences', { body })
    return unwrap(res, '添加标签偏好失败')
  },

  async updateTagPreference(
    prefId: number,
    preference: TagPreferenceKind,
  ): Promise<TagPreference> {
    const res = await apiClient.PATCH('/api/tag-preferences/{pref_id}', {
      params: { path: { pref_id: prefId } },
      body: { preference },
    })
    return unwrap(res, '更新标签偏好失败')
  },

  async deleteTagPreference(prefId: number): Promise<void> {
    const res = await apiClient.DELETE('/api/tag-preferences/{pref_id}', {
      params: { path: { pref_id: prefId } },
    })
    unwrapVoid(res, '删除标签偏好失败')
  },

  async reorderTagPreferences(tagIds: number[]): Promise<unknown> {
    const res = await apiClient.POST('/api/tag-preferences/reorder', { body: tagIds })
    return unwrap(res, '标签排序失败')
  },
}

export const tagAliasApi = {
  async getTagAliases(signal?: AbortSignal): Promise<TagAlias[]> {
    const res = await apiClient.GET('/api/tag-aliases', { signal })
    return unwrap(res, '加载标签别名失败')
  },

  async suggestTagAliases(
    limit = 5,
    offset = 0,
    targetTag?: string,
    signalOrOptions?: AbortSignal | SuggestTagAliasesOptions,
  ): Promise<TagAliasSuggestList> {
    const opts: SuggestTagAliasesOptions =
      signalOrOptions && 'aborted' in signalOrOptions
        ? { signal: signalOrOptions }
        : (signalOrOptions ?? {})

    const res = await apiClient.GET('/api/tag-aliases/suggest', {
      params: {
        query: {
          limit,
          offset,
          target_tag: targetTag || undefined,
          ...(opts.afterTag ? { after_tag: opts.afterTag } : {}),
          ...(opts.excludeTargets && opts.excludeTargets.length > 0
            ? { exclude_targets: opts.excludeTargets }
            : {}),
        },
      },
      signal: opts.signal,
    })
    return unwrap(res, '获取别名建议失败')
  },

  async createTagAliasesBatch(sources: string[], target: string): Promise<TagAlias[]> {
    const res = await apiClient.POST('/api/tag-aliases/batch', {
      body: { sources, target },
    })
    return unwrap(res, '创建标签别名失败')
  },

  async replaceTagAliasGroup(
    oldTarget: string,
    target: string,
    sources: string[],
  ): Promise<TagAlias[]> {
    const res = await apiClient.PUT('/api/tag-aliases/groups', {
      body: { old_target: oldTarget, target, sources },
    })
    return unwrap(res, '更新标签别名失败')
  },

  async deleteTagAliasGroup(target: string): Promise<void> {
    const res = await apiClient.DELETE('/api/tag-aliases/groups', {
      params: { query: { target } },
    })
    unwrapVoid(res, '删除标签别名失败')
  },
}
