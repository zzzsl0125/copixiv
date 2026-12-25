import type { GetNovelsParams, OrderBy, OrderDirection } from '../types'
import type { ListTagsParams } from '../types/tags'

export const queryKeys = {
  systemConfig: () => ['system', 'config'] as const,
  sources: () => ['sources'] as const,
  sourceCredentials: (source: string) => ['sources', source, 'credentials'] as const,
  tagsAll: () => ['tags'] as const,
  tagsList: (params: ListTagsParams = {}) => ['tags', 'list', params] as const,
  tagPreferences: () => ['tag-preferences'] as const,
  tagAliases: () => ['tag-aliases'] as const,
  searchHistory: () => ['search-history'] as const,
  tasksScheduled: () => ['tasks', 'scheduled'] as const,
  tasksMethods: () => ['tasks', 'methods'] as const,
  tasksHistory: () => ['tasks', 'history'] as const,
  failedNovels: () => ['failed-novels'] as const,
  novelsAll: () => ['novels'] as const,
  novelsList: (
    params: Omit<GetNovelsParams, 'cursor' | 'per_page'>,
    refreshNonce = 0,
  ) => ['novels', 'list', params, refreshNonce] as const,
  novelsCount: (params: Omit<GetNovelsParams, 'cursor' | 'per_page'>) =>
    ['novels', 'count', params] as const,
  selectedOrder: (sessionId: number, orderBy: OrderBy, orderDir: OrderDirection) =>
    ['novels', 'selected-order', sessionId, orderBy, orderDir] as const,
  selectedPages: (
    sessionId: number,
    orderBy: OrderBy,
    orderDir: OrderDirection,
    pageSize: number,
  ) => ['novels', 'selected-pages', sessionId, orderBy, orderDir, pageSize] as const,
}
