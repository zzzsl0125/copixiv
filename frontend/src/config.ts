import type { components } from './types/api.generated'
import type {
  NovelFilters,
  OrderBy,
  OrderDirection,
  ViewFilter,
} from './types/novels'

export const DEFAULT_MIN_LIKE = 500
export const DEFAULT_MIN_TEXT = 3000
export const DEFAULT_PAGE_SIZE = 30

export type BrowseOrderBy = components['schemas']['SystemConfigResponse']['default_order_by']

export interface BrowseDefaults {
  min_like: number
  min_text: number
  order_by: BrowseOrderBy
  page_size: number
}

export const DEFAULT_BROWSE_DEFAULTS: BrowseDefaults = {
  min_like: DEFAULT_MIN_LIKE,
  min_text: DEFAULT_MIN_TEXT,
  order_by: 'random',
  page_size: DEFAULT_PAGE_SIZE,
}

export interface SectionDef {
  view?: ViewFilter
  source?: string
  min_like: number
  min_text: number
  order_by: OrderBy
  order_direction: OrderDirection
}

export const SECTIONS = {
  novels: {
    min_like: DEFAULT_MIN_LIKE,
    min_text: DEFAULT_MIN_TEXT,
    order_by: 'random',
    order_direction: 'DESC',
  },
  favourites: {
    view: 'favourites',
    min_like: 0,
    min_text: 0,
    order_by: 'create_time',
    order_direction: 'DESC',
  },
  special_follow: {
    view: 'special_follow',
    min_like: 0,
    min_text: 0,
    order_by: 'create_time',
    order_direction: 'DESC',
  },
} satisfies Record<string, SectionDef>

export type SectionId = keyof typeof SECTIONS

export type NarrowingFilterFields = Pick<
  NovelFilters,
  | 'series_id'
  | 'author_id'
  | 'tags'
  | 'exclude_tags'
  | 'only_favourite_tags'
  | 'source_key'
  | 'q'
  | 'has_epub'
>

export type StructuredFilterFields = Pick<NovelFilters, 'view' | 'source'> & NarrowingFilterFields

/** True when any narrowing filter condition (beyond view/source) is active. */
export function hasNarrowingFilters(filters: NarrowingFilterFields): boolean {
  return Boolean(
    filters.series_id != null ||
      filters.author_id != null ||
      filters.tags.length > 0 ||
      filters.exclude_tags.length > 0 ||
      filters.only_favourite_tags ||
      filters.source_key ||
      filters.q.trim() ||
      filters.has_epub != null,
  )
}

/** True when any structured search/filter condition (besides browse thresholds and source) is active. */
export function hasActiveStructuredQuery(filters: StructuredFilterFields): boolean {
  return Boolean((filters.view && filters.view !== 'all') || hasNarrowingFilters(filters))
}

/** True when the current filter state is a pure personal view (regardless of orthogonal source filter). */
export function isPureShelfFilters(filters: StructuredFilterFields): boolean {
  if (hasNarrowingFilters(filters)) return false
  return filters.view === 'favourites' || filters.view === 'special_follow'
}

/** Resolve which static sidebar section matches the current structured filters. */
export function activeSectionFor(filters: StructuredFilterFields): SectionId | null {
  if (hasNarrowingFilters(filters)) return null
  const view = filters.view && filters.view !== 'all' ? filters.view : undefined
  if (!view) return 'novels'
  if (view === 'favourites') return 'favourites'
  if (view === 'special_follow') return 'special_follow'
  return null
}

/**
 * Personal shelves (`favourites` / `special_follow`) always bypass blocked-tag exclusion
 * (`exclude_blocked=false`), even when narrowing filters (such as tags or q) are active,
 * matching the settings help text ("个人书架不受影响").
 * Browse, source-filtered browse, and non-shelf search views return `undefined` so the backend
 * applies its system setting.
 */
export function shouldBypassBlockedTags(filters: StructuredFilterFields): false | undefined {
  return filters.view === 'favourites' || filters.view === 'special_follow' ? false : undefined
}
