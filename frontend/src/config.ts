import type { components } from './types/api.generated'
import {
  isOrderBy,
  isOrderDirection,
  type NovelFilters,
  type OrderBy,
  type OrderDirection,
  type ViewFilter,
} from './types/novels'
import type { SourceShelfDef } from './types/sources'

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

/** Convert a backend `SourceShelfDef` into a validated structured `SectionDef`. */
export function shelfToSectionDef(shelf: SourceShelfDef): SectionDef {
  return {
    source: shelf.source,
    min_like: shelf.min_like,
    min_text: shelf.min_text,
    order_by: isOrderBy(shelf.order_by) ? shelf.order_by : 'create_time',
    order_direction: isOrderDirection(shelf.order_direction) ? shelf.order_direction : 'DESC',
  }
}

export type NarrowingFilterFields = Pick<
  NovelFilters,
  'series_id' | 'author_id' | 'tags' | 'source_key' | 'q' | 'has_epub'
>

export type StructuredFilterFields = Pick<NovelFilters, 'view' | 'source'> & NarrowingFilterFields

/** True when any narrowing filter condition (beyond view/source shelf) is active. */
export function hasNarrowingFilters(filters: NarrowingFilterFields): boolean {
  return Boolean(
    filters.series_id != null ||
      filters.author_id != null ||
      filters.tags.length > 0 ||
      filters.source_key ||
      filters.q.trim() ||
      filters.has_epub != null,
  )
}

/** True when any structured search/filter condition (besides browse thresholds) is active. */
export function hasActiveStructuredQuery(filters: StructuredFilterFields): boolean {
  return Boolean((filters.view && filters.view !== 'all') || filters.source || hasNarrowingFilters(filters))
}

/** True when the current filter state is a pure personal view or pure source shelf. */
export function isPureShelfFilters(filters: StructuredFilterFields): boolean {
  if (hasNarrowingFilters(filters)) return false
  const hasPersonalView = filters.view === 'favourites' || filters.view === 'special_follow'
  const hasSource = Boolean(filters.source)
  return (hasPersonalView && !hasSource) || (!hasPersonalView && hasSource)
}

/** Resolve which static sidebar section matches the current structured filters. */
export function activeSectionFor(filters: StructuredFilterFields): SectionId | null {
  if (hasNarrowingFilters(filters)) return null
  const view = filters.view && filters.view !== 'all' ? filters.view : undefined
  if (!view && !filters.source) return 'novels'
  if (view === 'favourites' && !filters.source) return 'favourites'
  if (view === 'special_follow' && !filters.source) return 'special_follow'
  return null
}

/**
 * Pure personal/source shelves bypass blocked-tag exclusion (`exclude_blocked=false`);
 * browse and search views return `undefined` so the backend applies its system setting.
 */
export function shouldBypassBlockedTags(filters: StructuredFilterFields): false | undefined {
  return isPureShelfFilters(filters) ? false : undefined
}
