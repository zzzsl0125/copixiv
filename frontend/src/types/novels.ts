/** Novel domain types — thin aliases over generated OpenAPI schemas plus client query state. */
import type { components } from './api.generated'

type S = components['schemas']

export type Novel = S['NovelBase']
export type NovelListResult = S['NovelListResponse']
export type NovelUpdatePayload = S['NovelUpdateRequest']
export type SeriesUpdatePayload = S['SeriesUpdateRequest']

export type AuthorLookup = S['AuthorLookupResponse']
export type SeriesLookup = S['SeriesLookupResponse']
export type AuthorSearchItem = S['AuthorSearchItem']
export type SeriesSearchItem = S['SeriesSearchItem']
export type AuthorCreateRequest = S['AuthorCreateRequest']
export type AuthorImportPixivRequest = S['AuthorImportPixivRequest']
export type SeriesCreateRequest = S['SeriesCreateRequest']
export type SeriesImportPixivRequest = S['SeriesImportPixivRequest']

export type NovelCountResult = S['NovelCountResponse']

export type BatchScope = S['BatchScope']
export type BatchOperation = S['BatchOperationRequest']['operation']
export type BatchOperationResult = S['BatchOperationResponse']

export type BatchMetadataRequest = S['BatchMetadataRequest']
export type BatchMetadataResult = S['BatchMetadataResponse']

export type SelectionKey = S['SelectionKey']
export type NovelIdsResponse = S['NovelIdsResponse']
export type SortIdsResponse = S['SortIdsResponse']
export type NovelsByIdsResponse = S['NovelsByIdsResponse']
export type MatchIdsResult = S['MatchIdsResponse']

export type ViewFilter = 'all' | 'favourites' | 'special_follow'
export type OrderBy = S['OrderBy']
export type OrderDirection = S['OrderDirection']
export type SortableOrderBy = S['SortableOrderBy']
export type FormatMode = S['FormatMode']

const ORDER_BY_VALUES: readonly OrderBy[] = ['id', 'like', 'view', 'text', 'create_time', 'random']
const VIEW_VALUES: readonly ViewFilter[] = ['all', 'favourites', 'special_follow']

export function isOrderBy(value: string): value is OrderBy {
  return (ORDER_BY_VALUES as readonly string[]).includes(value)
}

export function isOrderDirection(value: string): value is OrderDirection {
  return value === 'ASC' || value === 'DESC'
}

export function isViewFilter(value: string): value is ViewFilter {
  return (VIEW_VALUES as readonly string[]).includes(value)
}

export function cardToSelectionKey(
  card: Pick<Novel, 'id' | 'is_series' | 'series_id'> | SelectionKey,
): SelectionKey {
  if ('kind' in card) return card
  if (card.is_series && card.series_id != null) {
    return { kind: 'series', id: card.series_id }
  }
  return { kind: 'novel', id: card.id }
}

export function selectionKeyString(key: SelectionKey): string {
  return `${key.kind}:${key.id}`
}

export interface NovelFilters {
  view?: ViewFilter
  source?: string
  series_id?: number
  author_id?: number
  tags: string[]
  source_key?: string
  q: string
  has_epub?: boolean
  order_by: OrderBy
  order_direction: OrderDirection
  min_like?: number
  min_text?: number
}

export interface GetNovelsParams {
  view?: ViewFilter
  source?: string
  series_id?: number
  author_id?: number
  tags?: string[]
  source_key?: string
  q?: string
  has_epub?: boolean
  order_by?: OrderBy
  order_direction?: OrderDirection
  cursor?: Record<string, unknown>
  per_page?: number
  min_like?: number
  min_text?: number
  /** 排除厌恶标签小说：true/undefined → 排除；false → 本次不排除 */
  exclude_blocked?: boolean
  /** 仅返回被厌恶标签排除的小说 */
  only_blocked?: boolean
}
