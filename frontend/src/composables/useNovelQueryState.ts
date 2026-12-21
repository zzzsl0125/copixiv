import { computed } from 'vue'
import { useRoute, useRouter, type LocationQuery, type LocationQueryRaw } from 'vue-router'
import {
  activeSectionFor,
  DEFAULT_BROWSE_DEFAULTS,
  hasActiveStructuredQuery,
  SECTIONS,
  shelfToSectionDef,
  type BrowseDefaults,
  type SectionDef,
  type SectionId,
} from '../config'
import {
  isOrderBy,
  isOrderDirection,
  isViewFilter,
  type NovelFilters,
  type SearchHistory,
  type ViewFilter,
} from '../types'
import type { SourceShelfDef } from '../types/sources'
import { useNovelShellState } from './useNovelShellState'
import { useSources } from './useSources'
import { useSystem } from './useSystem'

export interface StructuredFilterScope {
  view?: ViewFilter
  source?: string
  series_id?: number
  author_id?: number
  tags?: string[]
  source_key?: string
  q?: string
  has_epub?: boolean
}

function readQueryString(value: LocationQuery[string]): string | null {
  if (typeof value === 'string') return value
  if (Array.isArray(value)) {
    const first = value[0]
    return typeof first === 'string' ? first : null
  }
  return null
}

function readQueryStringList(value: LocationQuery[string]): string[] {
  const raw = Array.isArray(value) ? value : value != null ? [value] : []
  const seen = new Set<string>()
  const out: string[] = []
  for (const item of raw) {
    if (typeof item !== 'string') continue
    const trimmed = item.trim()
    if (!trimmed || seen.has(trimmed)) continue
    seen.add(trimmed)
    out.push(trimmed)
  }
  return out
}

function parseNonNegInt(raw: string | null): number | undefined {
  if (raw === null) return undefined
  const trimmed = raw.trim()
  if (!trimmed || !/^\d+$/.test(trimmed)) return undefined
  const n = Number(trimmed)
  return Number.isSafeInteger(n) ? n : undefined
}

function parsePositiveInt(raw: string | null): number | undefined {
  const n = parseNonNegInt(raw)
  return n !== undefined && n > 0 ? n : undefined
}

function parseBoolParam(raw: string | null): boolean | undefined {
  if (raw === null) return undefined
  const lower = raw.trim().toLowerCase()
  if (lower === 'true' || lower === '1') return true
  if (lower === 'false' || lower === '0') return false
  return undefined
}

function normalizeScope(scope: StructuredFilterScope): Omit<
  NovelFilters,
  'order_by' | 'order_direction' | 'min_like' | 'min_text'
> {
  const view = scope.view && scope.view !== 'all' ? scope.view : undefined
  const source = scope.source?.trim() || undefined
  const source_key = scope.source_key?.trim() || undefined
  const q = scope.q ?? ''
  const seen = new Set<string>()
  const tags: string[] = []
  for (const t of scope.tags ?? []) {
    const cleaned = t.trim()
    if (!cleaned || seen.has(cleaned)) continue
    seen.add(cleaned)
    tags.push(cleaned)
  }
  return {
    ...(view ? { view } : {}),
    ...(source ? { source } : {}),
    ...(scope.series_id != null && scope.series_id > 0 ? { series_id: scope.series_id } : {}),
    ...(scope.author_id != null && scope.author_id > 0 ? { author_id: scope.author_id } : {}),
    tags,
    ...(source_key ? { source_key } : {}),
    q,
    ...(scope.has_epub !== undefined ? { has_epub: scope.has_epub } : {}),
  }
}

/** Resolve default ordering + thresholds for a structured filter scope. */
export function computeStructuredFilters(
  scope: StructuredFilterScope,
  extraShelves?: readonly SourceShelfDef[],
  browseDefaults?: BrowseDefaults,
): NovelFilters {
  const effectiveBrowse = browseDefaults ?? DEFAULT_BROWSE_DEFAULTS
  const base = normalizeScope(scope)

  if (!hasActiveStructuredQuery(base)) {
    return {
      ...base,
      order_by: effectiveBrowse.order_by,
      order_direction: SECTIONS.novels.order_direction,
      min_like: effectiveBrowse.min_like,
      min_text: effectiveBrowse.min_text,
    }
  }

  const trimmedQ = base.q.trim()
  const hasNarrowing = Boolean(
    base.series_id != null ||
      base.author_id != null ||
      base.tags.length > 0 ||
      base.source_key ||
      trimmedQ ||
      base.has_epub !== undefined,
  )

  // Pure personal view
  if (!hasNarrowing && base.view && !base.source) {
    const def = base.view === 'favourites' ? SECTIONS.favourites : SECTIONS.special_follow
    return {
      ...base,
      order_by: def.order_by,
      order_direction: def.order_direction,
      min_like: def.min_like,
      min_text: def.min_text,
    }
  }

  // Pure source shelf
  if (!hasNarrowing && base.source && !base.view) {
    const matchedShelf = extraShelves?.find((shelf) => shelf.source === base.source)
    if (matchedShelf) {
      const def = shelfToSectionDef(matchedShelf)
      return {
        ...base,
        order_by: def.order_by,
        order_direction: def.order_direction,
        min_like: def.min_like,
        min_text: def.min_text,
      }
    }
    if (base.source === 'local') {
      return {
        ...base,
        order_by: SECTIONS.uploads.order_by,
        order_direction: SECTIONS.uploads.order_direction,
        min_like: SECTIONS.uploads.min_like,
        min_text: SECTIONS.uploads.min_text,
      }
    }
    return {
      ...base,
      order_by: 'id',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    }
  }

  // Series drilldown → ascending chapter order
  if (base.series_id != null && !trimmedQ && base.tags.length === 0 && !base.source_key) {
    return {
      ...base,
      order_by: 'id',
      order_direction: 'ASC',
      min_like: 0,
      min_text: 0,
    }
  }

  // Author drilldown → newest first
  if (base.author_id != null && !trimmedQ && base.tags.length === 0 && !base.source_key) {
    return {
      ...base,
      order_by: 'id',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    }
  }

  // Direct external key / URL / 7+ digit ID lookup → newest first
  if (
    base.source_key ||
    /^\d{7,}$/.test(trimmedQ) ||
    /^https?:\/\//i.test(trimmedQ) ||
    /^(?:pixiv|esj|local):/i.test(trimmedQ)
  ) {
    return {
      ...base,
      order_by: 'id',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    }
  }

  return {
    ...base,
    order_by: 'like',
    order_direction: 'DESC',
    min_like: 0,
    min_text: 0,
  }
}

/** Convenience wrapper for free-text search queries. */
export function computeSearchFilters(
  q: string,
  extraShelves?: readonly SourceShelfDef[],
  browseDefaults?: BrowseDefaults,
): NovelFilters {
  return computeStructuredFilters({ q: q.trim() }, extraShelves, browseDefaults)
}

/**
 * Canonicalize `NovelFilters` into a minimal `LocationQueryRaw` object.
 * Keys equal to `computeStructuredFilters(filters)` defaults are omitted so `/`
 * and shelf/search URLs stay clean, while explicit overrides are preserved.
 */
export function buildNovelQuery(
  filters: NovelFilters,
  extraShelves?: readonly SourceShelfDef[],
  browseDefaults?: BrowseDefaults,
): LocationQueryRaw {
  const defaults = computeStructuredFilters(filters, extraShelves, browseDefaults)
  const query: LocationQueryRaw = {}

  if (defaults.view) query.view = defaults.view
  if (defaults.source) query.source = defaults.source
  if (defaults.series_id != null) query.series_id = String(defaults.series_id)
  if (defaults.author_id != null) query.author_id = String(defaults.author_id)
  if (defaults.tags.length > 0) query.tags = [...defaults.tags]
  if (defaults.source_key) query.source_key = defaults.source_key
  if (defaults.q.trim()) query.q = defaults.q.trim()
  if (defaults.has_epub !== undefined) query.has_epub = String(defaults.has_epub)

  if (filters.order_by !== defaults.order_by) query.order_by = filters.order_by
  if (filters.order_direction !== defaults.order_direction) {
    query.order_direction = filters.order_direction
  }
  if (filters.min_like !== undefined && filters.min_like !== defaults.min_like) {
    query.min_like = String(filters.min_like)
  }
  if (filters.min_text !== undefined && filters.min_text !== defaults.min_text) {
    query.min_text = String(filters.min_text)
  }
  return query
}

/** Derive validated `NovelFilters` from a raw `vue-router` query map. */
export function parseNovelQuery(
  query: LocationQuery,
  extraShelves?: readonly SourceShelfDef[],
  browseDefaults?: BrowseDefaults,
): NovelFilters {
  const rawView = readQueryString(query.view)
  const view = rawView && isViewFilter(rawView) && rawView !== 'all' ? rawView : undefined
  const source = readQueryString(query.source)?.trim() || undefined
  const series_id = parsePositiveInt(readQueryString(query.series_id))
  const author_id = parsePositiveInt(readQueryString(query.author_id))
  const tags = readQueryStringList(query.tags)
  const source_key = readQueryString(query.source_key)?.trim() || undefined
  const q = readQueryString(query.q) ?? ''
  const has_epub = parseBoolParam(readQueryString(query.has_epub))

  const defaults = computeStructuredFilters(
    { view, source, series_id, author_id, tags, source_key, q, has_epub },
    extraShelves,
    browseDefaults,
  )

  const rawOrderBy = readQueryString(query.order_by)
  const rawOrderDir = readQueryString(query.order_direction)
  const rawMinLike = parseNonNegInt(readQueryString(query.min_like))
  const rawMinText = parseNonNegInt(readQueryString(query.min_text))

  return {
    ...defaults,
    order_by: rawOrderBy !== null && isOrderBy(rawOrderBy) ? rawOrderBy : defaults.order_by,
    order_direction:
      rawOrderDir !== null && isOrderDirection(rawOrderDir)
        ? rawOrderDir
        : defaults.order_direction,
    min_like: rawMinLike ?? defaults.min_like,
    min_text: rawMinText ?? defaults.min_text,
  }
}

/** Deterministic serialized filter key (prevents spurious scroll-to-top on object identity churn). */
export function canonicalFilterKey(filters: NovelFilters): string {
  return JSON.stringify({
    view: filters.view ?? null,
    source: filters.source ?? null,
    series_id: filters.series_id ?? null,
    author_id: filters.author_id ?? null,
    tags: filters.tags,
    source_key: filters.source_key ?? null,
    q: filters.q.trim(),
    has_epub: filters.has_epub ?? null,
    order_by: filters.order_by,
    order_direction: filters.order_direction,
    min_like: filters.min_like ?? null,
    min_text: filters.min_text ?? null,
  })
}

function normalizeQueryEntry(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value
      .filter((v) => v !== undefined && v !== null && v !== '')
      .map((v) => String(v))
  }
  if (value === undefined || value === null || value === '') return []
  return [String(value)]
}

function queriesEqual(current: LocationQuery, next: LocationQueryRaw): boolean {
  const currentKeys = Object.keys(current).filter((k) => normalizeQueryEntry(current[k]).length > 0)
  const nextKeys = Object.keys(next).filter((k) => normalizeQueryEntry(next[k]).length > 0)
  if (currentKeys.length !== nextKeys.length) return false
  return nextKeys.every((k) => {
    const a = normalizeQueryEntry(current[k])
    const b = normalizeQueryEntry(next[k])
    return a.length === b.length && a.every((v, idx) => v === b[idx])
  })
}

export type FilterChipField =
  | 'view'
  | 'source'
  | 'series_id'
  | 'author_id'
  | 'source_key'
  | 'q'
  | 'has_epub'
  | 'tag'

export function useNovelQueryState() {
  const route = useRoute()
  const router = useRouter()
  const shell = useNovelShellState()
  const { shelves } = useSources()
  const { browseDefaults } = useSystem()

  const extraShelves = computed(() => shelves.value.map((entry) => entry.shelf))
  const filters = computed<NovelFilters>(() =>
    parseNovelQuery(route.query, extraShelves.value, browseDefaults.value),
  )
  const activeSection = computed<SectionId | null>(() => activeSectionFor(filters.value))

  async function commitFilters(next: NovelFilters) {
    const query = buildNovelQuery(next, extraShelves.value, browseDefaults.value)
    if (route.path === '/' && queriesEqual(route.query, query)) {
      shell.bumpRefreshNonce()
      return
    }
    await router.push({ path: '/', query })
  }

  async function navigateToSection(sectionId: SectionId) {
    if (sectionId === 'novels') {
      await commitFilters(computeStructuredFilters({}, extraShelves.value, browseDefaults.value))
      return
    }
    const def: SectionDef = SECTIONS[sectionId]
    await commitFilters(
      computeStructuredFilters(
        { view: def.view, source: def.source },
        extraShelves.value,
        browseDefaults.value,
      ),
    )
  }

  async function navigateToShelf(shelf: SourceShelfDef) {
    await commitFilters(
      computeStructuredFilters({ source: shelf.source }, extraShelves.value, browseDefaults.value),
    )
  }

  async function navigateSearch(q: string) {
    const cur = filters.value
    await commitFilters(
      computeStructuredFilters(
        {
          view: cur.view,
          source: cur.source,
          series_id: cur.series_id,
          author_id: cur.author_id,
          tags: cur.tags,
          source_key: cur.source_key,
          has_epub: cur.has_epub,
          q: q.trim(),
        },
        extraShelves.value,
        browseDefaults.value,
      ),
    )
  }

  async function updateFilters(patch: Partial<NovelFilters>) {
    await commitFilters({ ...filters.value, ...patch })
  }

  async function removeFilterChip(field: FilterChipField, value?: string) {
    const cur = filters.value
    const nextScope: StructuredFilterScope = {
      view: field === 'view' ? undefined : cur.view,
      source: field === 'source' ? undefined : cur.source,
      series_id: field === 'series_id' ? undefined : cur.series_id,
      author_id: field === 'author_id' ? undefined : cur.author_id,
      tags: field === 'tag' ? cur.tags.filter((t) => t !== value) : cur.tags,
      source_key: field === 'source_key' ? undefined : cur.source_key,
      q: field === 'q' ? '' : cur.q,
      has_epub: field === 'has_epub' ? undefined : cur.has_epub,
    }
    await commitFilters(computeStructuredFilters(nextScope, extraShelves.value, browseDefaults.value))
  }

  async function navigateCardSearch(type: string, value: string | number) {
    if (type === 'series' || type === 'series_id') {
      const id = Number(value)
      if (Number.isSafeInteger(id) && id > 0) {
        await commitFilters(
          computeStructuredFilters({ series_id: id }, extraShelves.value, browseDefaults.value),
        )
      }
      return
    }
    if (type === 'author' || type === 'author_id') {
      const id = Number(value)
      if (Number.isSafeInteger(id) && id > 0) {
        await commitFilters(
          computeStructuredFilters({ author_id: id }, extraShelves.value, browseDefaults.value),
        )
      }
      return
    }
    if (type === 'tag' || type === 'tags') {
      const tag = String(value).trim()
      if (!tag) return
      const cur = filters.value
      const nextTags = cur.tags.includes(tag) ? cur.tags : [...cur.tags, tag]
      await commitFilters(
        computeStructuredFilters(
          {
            view: cur.view,
            source: cur.source,
            author_id: cur.author_id,
            tags: nextTags,
            q: cur.q,
            has_epub: cur.has_epub,
          },
          extraShelves.value,
          browseDefaults.value,
        ),
      )
      return
    }
    await navigateSearch(String(value))
  }

  async function navigateHistoryItem(item: SearchHistory) {
    const val = item.value.trim()
    if (!val) return
    if (item.type === 'author_id') {
      const id = Number(val)
      if (Number.isSafeInteger(id) && id > 0) {
        await commitFilters(
          computeStructuredFilters({ author_id: id }, extraShelves.value, browseDefaults.value),
        )
        return
      }
    }
    if (item.type === 'series_id') {
      const id = Number(val)
      if (Number.isSafeInteger(id) && id > 0) {
        await commitFilters(
          computeStructuredFilters({ series_id: id }, extraShelves.value, browseDefaults.value),
        )
        return
      }
    }
    if (item.type === 'tags' || item.type === 'tag') {
      await commitFilters(
        computeStructuredFilters({ tags: [val] }, extraShelves.value, browseDefaults.value),
      )
      return
    }
    if (item.type === 'source') {
      await commitFilters(
        computeStructuredFilters({ source: val }, extraShelves.value, browseDefaults.value),
      )
      return
    }
    if (item.type === 'source_key') {
      await commitFilters(
        computeStructuredFilters({ source_key: val }, extraShelves.value, browseDefaults.value),
      )
      return
    }
    if (item.type === 'view' && isViewFilter(val) && val !== 'all') {
      await commitFilters(
        computeStructuredFilters({ view: val }, extraShelves.value, browseDefaults.value),
      )
      return
    }
    await commitFilters(
      computeStructuredFilters({ q: val }, extraShelves.value, browseDefaults.value),
    )
  }

  return {
    filters,
    activeSection,
    navigateToSection,
    navigateToShelf,
    navigateSearch,
    navigateHistoryItem,
    removeFilterChip,
    updateFilters,
    navigateCardSearch,
  }
}
