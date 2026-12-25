import { apiClient, buildApiUrl, unwrap, unwrapVoid } from './client'
import type { components } from '../types/api.generated'
import type {
  AuthorSearchItem,
  BatchMetadataRequest,
  BatchMetadataResult,
  BatchOperation,
  BatchOperationResult,
  BatchScope,
  FormatMode,
  GetNovelsParams,
  MatchIdsResult,
  Novel,
  NovelCountResult,
  NovelIdsResponse,
  NovelListResult,
  NovelsByIdsResponse,
  NovelUpdatePayload,
  OrderDirection,
  SelectionKey,
  SeriesSearchItem,
  SeriesUpdatePayload,
  SortableOrderBy,
  SortIdsResponse,
} from '../types'

function buildFilterQuery(params: GetNovelsParams) {
  return {
    view: params.view,
    source: params.source,
    series_id: params.series_id,
    author_id: params.author_id,
    tags: params.tags && params.tags.length > 0 ? params.tags : undefined,
    exclude_tags:
      params.exclude_tags && params.exclude_tags.length > 0 ? params.exclude_tags : undefined,
    only_favourite_tags: params.only_favourite_tags || undefined,
    source_key: params.source_key || undefined,
    q: params.q || undefined,
    min_like: params.min_like,
    min_text: params.min_text,
    has_epub: params.has_epub,
    exclude_blocked: params.exclude_blocked,
  }
}

export const novelApi = {
  async getNovels(params: GetNovelsParams, signal?: AbortSignal): Promise<NovelListResult> {
    const res = await apiClient.GET('/api/novels', {
      params: {
        query: {
          ...buildFilterQuery(params),
          only_blocked: params.only_blocked,
          order_by: params.order_by,
          order_direction: params.order_direction,
          cursor: params.cursor ? JSON.stringify(params.cursor) : undefined,
          per_page: params.per_page,
        },
      },
      signal,
    })
    return unwrap(res, '获取小说列表失败')
  },

  async toggleFavourite(novelId: number): Promise<void> {
    const res = await apiClient.POST('/api/novels/{novel_id}/favourite', {
      params: { path: { novel_id: novelId } },
    })
    unwrapVoid(res, '操作收藏失败')
  },

  async toggleSpecialFollow(authorId: number): Promise<void> {
    const res = await apiClient.POST('/api/novels/author/{author_id}/follow', {
      params: { path: { author_id: authorId } },
    })
    unwrapVoid(res, '操作特别关注失败')
  },

  async updateNovel(novelId: number, payload: NovelUpdatePayload): Promise<Novel> {
    const res = await apiClient.PATCH('/api/novels/{novel_id}', {
      params: { path: { novel_id: novelId } },
      body: payload,
    })
    return unwrap(res, '保存小说信息失败')
  },

  async syncNovel(novelId: number): Promise<Novel> {
    const res = await apiClient.POST('/api/novels/{novel_id}/sync', {
      params: { path: { novel_id: novelId } },
    })
    return unwrap(res, '同步小说元数据失败')
  },

  async replaceNovelContent(novelId: number, file: File): Promise<Novel> {
    const res = await apiClient.PUT('/api/novels/{novel_id}/content', {
      params: { path: { novel_id: novelId } },
      body: { file: file as unknown as string },
      bodySerializer: () => {
        const form = new FormData()
        form.append('file', file)
        return form
      },
    })
    return unwrap(res, '替换正文失败')
  },

  async unlockNovelBody(novelId: number): Promise<Novel> {
    const res = await apiClient.DELETE('/api/novels/{novel_id}/content-lock', {
      params: { path: { novel_id: novelId } },
    })
    return unwrap(res, '解除正文锁定失败')
  },

  async deleteNovel(novelId: number): Promise<void> {
    const res = await apiClient.DELETE('/api/novels/{novel_id}', {
      params: { path: { novel_id: novelId } },
    })
    unwrapVoid(res, '删除小说失败')
  },

  async searchAuthors(
    q: string,
    options?: { source?: string; limit?: number; signal?: AbortSignal },
  ): Promise<AuthorSearchItem[]> {
    const res = await apiClient.GET('/api/novels/author/search', {
      params: {
        query: {
          q,
          source: options?.source,
          limit: options?.limit,
        },
      },
      signal: options?.signal,
    })
    return unwrap(res, '搜索作者失败')
  },

  async createLocalAuthor(authorName: string): Promise<AuthorSearchItem> {
    const res = await apiClient.POST('/api/novels/author', {
      body: { author_name: authorName },
    })
    return unwrap(res, '新建本地作者失败')
  },

  async importPixivAuthor(pixivUid: number): Promise<AuthorSearchItem> {
    const res = await apiClient.POST('/api/novels/author/import-pixiv', {
      body: { pixiv_uid: pixivUid },
    })
    return unwrap(res, '导入 Pixiv 作者失败')
  },

  async searchSeries(
    q: string,
    options?: { source?: string; limit?: number; signal?: AbortSignal },
  ): Promise<SeriesSearchItem[]> {
    const res = await apiClient.GET('/api/novels/series/search', {
      params: {
        query: {
          q,
          source: options?.source,
          limit: options?.limit,
        },
      },
      signal: options?.signal,
    })
    return unwrap(res, '搜索系列失败')
  },

  async createLocalSeries(
    seriesName: string,
    authorId?: number | null,
  ): Promise<SeriesSearchItem> {
    const res = await apiClient.POST('/api/novels/series', {
      body: { series_name: seriesName, author_id: authorId ?? null },
    })
    return unwrap(res, '新建本地系列失败')
  },

  async importPixivSeries(pixivSeriesId: number): Promise<SeriesSearchItem> {
    const res = await apiClient.POST('/api/novels/series/import-pixiv', {
      body: { pixiv_series_id: pixivSeriesId },
    })
    return unwrap(res, '导入 Pixiv 系列失败')
  },

  downloadUrl(novelId: number, format?: 'txt' | 'epub' | 'prefer_epub'): string {
    return buildApiUrl(
      format ? `/novels/${novelId}/download?format=${format}` : `/novels/${novelId}/download`,
    )
  },

  seriesDownloadUrl(seriesId: number, format?: 'txt' | 'epub' | 'prefer_epub'): string {
    return buildApiUrl(
      format
        ? `/novels/series/${seriesId}/download?format=${format}`
        : `/novels/series/${seriesId}/download`,
    )
  },

  async toggleSeriesFavourite(seriesId: number): Promise<void> {
    const res = await apiClient.POST('/api/novels/series/{series_id}/favourite', {
      params: { path: { series_id: seriesId } },
    })
    unwrapVoid(res, '操作系列收藏失败')
  },

  async updateSeries(seriesId: number, payload: SeriesUpdatePayload): Promise<Novel> {
    const res = await apiClient.PATCH('/api/novels/series/{series_id}', {
      params: { path: { series_id: seriesId } },
      body: payload,
    })
    return unwrap(res, '保存系列信息失败')
  },

  async syncSeries(seriesId: number): Promise<Novel> {
    const res = await apiClient.POST('/api/novels/series/{series_id}/sync', {
      params: { path: { series_id: seriesId } },
    })
    return unwrap(res, '同步系列元数据失败')
  },

  async deleteSeries(seriesId: number): Promise<void> {
    const res = await apiClient.DELETE('/api/novels/series/{series_id}', {
      params: { path: { series_id: seriesId } },
    })
    unwrapVoid(res, '删除系列失败')
  },

  async countNovels(params: GetNovelsParams, signal?: AbortSignal): Promise<NovelCountResult> {
    const res = await apiClient.GET('/api/novels/count', {
      params: { query: buildFilterQuery(params) },
      signal,
    })
    return unwrap(res, '统计小说数量失败')
  },

  async batchOperation(params: {
    operation: BatchOperation
    scope: BatchScope
    tags?: string[]
  }): Promise<BatchOperationResult> {
    const res = await apiClient.POST('/api/novels/batch', {
      body: {
        operation: params.operation,
        scope: params.scope,
        tags: params.tags ?? [],
      },
    })
    return unwrap(res, '批量操作失败')
  },

  async batchMetadata(params: BatchMetadataRequest): Promise<BatchMetadataResult> {
    const res = await apiClient.POST('/api/novels/batch-metadata', { body: params })
    return unwrap(res, '批量修改元数据失败')
  },

  async getNovelIds(params: GetNovelsParams, signal?: AbortSignal): Promise<NovelIdsResponse> {
    const res = await apiClient.GET('/api/novels/ids', {
      params: { query: buildFilterQuery(params) },
      signal,
    })
    return unwrap(res, '获取匹配 ID 列表失败')
  },

  async sortNovelIds(
    scope: { novel_ids?: number[]; series_ids?: number[] },
    orderBy: SortableOrderBy,
    orderDirection: OrderDirection,
    signal?: AbortSignal,
  ): Promise<SortIdsResponse> {
    const res = await apiClient.POST('/api/novels/sort-ids', {
      body: {
        novel_ids: scope.novel_ids ?? [],
        series_ids: scope.series_ids ?? [],
        order_by: orderBy,
        order_direction: orderDirection,
      },
      signal,
    })
    return unwrap(res, '排序失败')
  },

  async getNovelsByIds(
    params: { novel_ids?: number[]; series_ids?: number[]; items?: SelectionKey[] },
    signal?: AbortSignal,
  ): Promise<NovelsByIdsResponse> {
    const res = await apiClient.POST('/api/novels/by-ids', {
      body: {
        novel_ids: params.novel_ids ?? [],
        series_ids: params.series_ids ?? [],
        items: params.items ?? null,
      },
      signal,
    })
    return unwrap(res, '获取小说详情失败')
  },

  async matchNovelIds(
    params: GetNovelsParams & { novel_ids?: number[]; series_ids?: number[] },
  ): Promise<MatchIdsResult> {
    const res = await apiClient.POST('/api/novels/match-ids', {
      body: {
        novel_ids: params.novel_ids ?? [],
        series_ids: params.series_ids ?? [],
        view: params.view ?? null,
        source: params.source ?? null,
        series_id: params.series_id ?? null,
        author_id: params.author_id ?? null,
        tags: params.tags ?? [],
        exclude_tags: params.exclude_tags ?? [],
        only_favourite_tags: params.only_favourite_tags ?? false,
        source_key: params.source_key ?? null,
        q: params.q ?? null,
        min_like: params.min_like ?? null,
        min_text: params.min_text ?? null,
        has_epub: params.has_epub ?? null,
        exclude_blocked: params.exclude_blocked ?? null,
      },
    })
    return unwrap(res, '匹配选中范围失败')
  },

  async batchExportPreview(
    params: {
      novel_ids?: number[]
      series_ids?: number[]
      format_mode?: FormatMode | null
      naming_template?: string
      merge_series?: boolean
    },
    signal?: AbortSignal,
  ): Promise<components['schemas']['BatchExportPreviewResponse']> {
    const res = await apiClient.POST('/api/novels/batch-export/preview', {
      body: {
        novel_ids: params.novel_ids ?? [],
        series_ids: params.series_ids ?? [],
        format_mode: params.format_mode ?? null,
        naming_template: params.naming_template,
        merge_series: params.merge_series ?? true,
      },
      signal,
    })
    return unwrap(res, '预览失败')
  },

  async submitBatchExport(params: {
    novel_ids?: number[]
    series_ids?: number[]
    format_mode?: FormatMode | null
    zip_name?: string
    naming_template?: string
    merge_series?: boolean
  }): Promise<components['schemas']['BatchExportResponse']> {
    const res = await apiClient.POST('/api/novels/batch-export', {
      body: {
        novel_ids: params.novel_ids ?? [],
        series_ids: params.series_ids ?? [],
        format_mode: params.format_mode ?? null,
        zip_name: params.zip_name,
        naming_template: params.naming_template,
        merge_series: params.merge_series ?? true,
      },
    })
    return unwrap(res, '提交导出任务失败')
  },

  exportDownloadUrl(taskId: number): string {
    return buildApiUrl(`/novels/export/${taskId}/download`)
  },
}
