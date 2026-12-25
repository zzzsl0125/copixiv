import { computed, toValue, type Component, type MaybeRefOrGetter } from 'vue'
import { type QueryClient, useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { getApiErrorMessage, queryKeys, sourceApi } from '../api'
import { getShelfIcon } from '../components/icons/sourceIcons'
import type {
  SourceConfigUpdate,
  SourceCredential,
  SourceCredentialCreate,
  SourceCredentialUpdate,
  SourceItem,
  SourceManifest,
  SourceShelfDef,
  SourceTestResult,
} from '../types'

export interface SourceBadge {
  label: string
  class: string
  title: string
}

export interface SourceMeta {
  source: string
  displayName: string
  badgeLabel: string
  badgeClass: string
  icon: Component
  hideCardBadge: boolean
  title: string
}

export interface DynamicShelfEntry {
  source: string
  displayName: string
  shelf: SourceShelfDef
}

/** Sources with dedicated typed settings forms inside SourceSettingsCard. */
export const CONFIGURED_SOURCE_KEYS = ['pixiv', 'esj', 'local'] as const
export type ConfiguredSourceKey = (typeof CONFIGURED_SOURCE_KEYS)[number]
const CONFIGURED_SOURCE_KEY_SET: ReadonlySet<string> = new Set(CONFIGURED_SOURCE_KEYS)

/**
 * Whether a source should render SourceSettingsCard (dedicated form or generic proxy section).
 */
export function hasSourceSettingsCard(item: SourceItem): boolean {
  return (
    CONFIGURED_SOURCE_KEY_SET.has(item.source) ||
    Boolean(item.manifest.allow_proxy_config)
  )
}

/** Backend masks secret fields as ``****`` (<=4 chars) or ``****`` + last 4 chars. */
export const isMaskedSecret = (value: string): boolean =>
  value === '****' || /^\*{4}.{4}$/.test(value)

function tryUseQueryClient(): QueryClient | null {
  try {
    return useQueryClient()
  } catch {
    return null
  }
}

interface ColdLoadSourceDefault {
  displayName: string
  badgeLabel: string
  badgeClass: string
  iconName: string
  hideCardBadge: boolean
}

const COLD_LOAD_SOURCE_DEFAULTS: Record<string, ColdLoadSourceDefault> = {
  pixiv: {
    displayName: 'Pixiv',
    badgeLabel: 'Pixiv',
    badgeClass: 'bg-blue-100 text-blue-800',
    iconName: 'pixiv',
    hideCardBadge: true,
  },
  local: {
    displayName: '本地上传',
    badgeLabel: '本地',
    badgeClass: 'bg-amber-100 text-amber-800',
    iconName: 'hard-drive',
    hideCardBadge: false,
  },
  esj: {
    displayName: 'ESJZone',
    badgeLabel: 'ESJ',
    badgeClass: 'bg-indigo-100 text-indigo-800',
    iconName: 'book-marked',
    hideCardBadge: false,
  },
}

/**
 * Resolve complete source display metadata (display name, badge, icon, card visibility)
 * from loaded source manifests, falling back to cold-load defaults before `/api/sources` settles.
 */
export function sourceMetaFor(
  source: string,
  items?: readonly SourceItem[],
): SourceMeta {
  const matched = items?.find((item) => item.source === source)
  const fallback = COLD_LOAD_SOURCE_DEFAULTS[source]
  if (matched) {
    const m = matched.manifest
    const displayName = m.display_name
    return {
      source,
      displayName,
      badgeLabel: m.badge_label || displayName || source.toUpperCase(),
      badgeClass: m.badge_class || fallback?.badgeClass || 'bg-gray-100 text-gray-700',
      icon: getShelfIcon(m.shelf?.icon ?? fallback?.iconName ?? null, source),
      hideCardBadge: !m.badge_label,
      title: `${displayName}（source=${source}）`,
    }
  }
  if (fallback) {
    return {
      source,
      displayName: fallback.displayName,
      badgeLabel: fallback.badgeLabel,
      badgeClass: fallback.badgeClass,
      icon: getShelfIcon(fallback.iconName, source),
      hideCardBadge: fallback.hideCardBadge,
      title: `${fallback.displayName}（source=${source}）`,
    }
  }
  return {
    source,
    displayName: source,
    badgeLabel: source.toUpperCase(),
    badgeClass: 'bg-gray-100 text-gray-700',
    icon: getShelfIcon(null, source),
    hideCardBadge: false,
    title: `source=${source}`,
  }
}

/**
 * Resolve display badge metadata for a novel/entity source from loaded source
 * manifests, falling back to known cold-load defaults before `/api/sources` settles.
 */
export function sourceBadgeFor(
  source: string,
  items?: readonly SourceItem[],
): SourceBadge | null {
  if (!source) return null
  const meta = sourceMetaFor(source, items)
  if (meta.hideCardBadge || !meta.badgeLabel) return null
  return {
    label: meta.badgeLabel,
    class: meta.badgeClass,
    title: meta.title,
  }
}

export function useSources() {
  const queryClient = tryUseQueryClient()

  if (!queryClient) {
    const emptySources = computed<SourceItem[]>(() => [])
    return {
      sources: emptySources,
      enabledSources: emptySources,
      shelves: computed<DynamicShelfEntry[]>(() => []),
      loading: computed(() => false),
      error: computed<string | null>(() => null),
      reload: async (): Promise<SourceItem[]> => [],
      updateConfig: async (
        _source: string,
        _body: SourceConfigUpdate,
      ): Promise<SourceItem> => {
        throw new Error('VueQueryPlugin is required to update source config')
      },
      testConnection: async (_source: string): Promise<SourceTestResult> => {
        throw new Error('VueQueryPlugin is required to test source connection')
      },
      getSource: (_source: string): SourceItem | undefined => undefined,
      getManifest: (_source: string): SourceManifest | undefined => undefined,
      getBadge: (source: string): SourceBadge | null => sourceBadgeFor(source),
      getSourceMeta: (source: string): SourceMeta => sourceMetaFor(source),
    }
  }

  const query = useQuery({
    queryKey: queryKeys.sources(),
    queryFn: ({ signal }) => sourceApi.list(signal),
    staleTime: 30_000,
  })

  const sources = computed<SourceItem[]>(() => query.data.value ?? [])
  const enabledSources = computed<SourceItem[]>(() =>
    sources.value.filter((item) => item.enabled),
  )
  const shelves = computed<DynamicShelfEntry[]>(() =>
    enabledSources.value
      .filter(
        (
          item,
        ): item is SourceItem & {
          manifest: SourceManifest & { shelf: SourceShelfDef }
        } => item.manifest.shelf != null,
      )
      .map((item) => ({
        source: item.source,
        displayName: item.manifest.display_name,
        shelf: item.manifest.shelf,
      })),
  )

  const loading = computed(() => query.isPending.value)
  const error = computed<string | null>(() =>
    query.error.value ? getApiErrorMessage(query.error.value, '获取书源列表失败') : null,
  )

  const getSource = (source: string): SourceItem | undefined =>
    sources.value.find((item) => item.source === source)

  const getManifest = (source: string): SourceManifest | undefined =>
    getSource(source)?.manifest

  const getBadge = (source: string): SourceBadge | null =>
    sourceBadgeFor(source, sources.value)

  const getSourceMeta = (source: string): SourceMeta =>
    sourceMetaFor(source, sources.value)

  const updateConfigMutation = useMutation({
    mutationFn: ({ source, body }: { source: string; body: SourceConfigUpdate }) =>
      sourceApi.updateConfig(source, body),
    onSuccess: (updated) => {
      queryClient.setQueryData<SourceItem[]>(queryKeys.sources(), (prev) =>
        prev
          ? prev.map((item) => (item.source === updated.source ? updated : item))
          : [updated],
      )
      void queryClient.invalidateQueries({ queryKey: queryKeys.sources() })
      void queryClient.invalidateQueries({ queryKey: queryKeys.novelsAll() })
      void queryClient.invalidateQueries({ queryKey: queryKeys.systemConfig() })
    },
  })

  const testMutation = useMutation({
    mutationFn: (source: string) => sourceApi.testConnection(source),
  })

  return {
    sources,
    enabledSources,
    shelves,
    loading,
    error,
    reload: async (): Promise<SourceItem[]> => (await query.refetch()).data ?? [],
    updateConfig: (source: string, body: SourceConfigUpdate): Promise<SourceItem> =>
      updateConfigMutation.mutateAsync({ source, body }),
    testConnection: (source: string): Promise<SourceTestResult> =>
      testMutation.mutateAsync(source),
    getSource,
    getManifest,
    getBadge,
    getSourceMeta,
  }
}

function applyCredentialOrder(
  previous: SourceCredential[] | undefined,
  itemsOrIds: SourceCredential[] | number[],
): SourceCredential[] | undefined {
  if (itemsOrIds.length === 0) return []
  if (typeof itemsOrIds[0] !== 'number') {
    return itemsOrIds as SourceCredential[]
  }
  if (!previous) return previous
  const byId = new Map(previous.map((item) => [item.id, item]))
  return (itemsOrIds as number[])
    .map((id) => byId.get(id))
    .filter((item): item is SourceCredential => item !== undefined)
}

export function useSourceCredentials(
  source: MaybeRefOrGetter<string>,
  options?: { enabled?: MaybeRefOrGetter<boolean> },
) {
  const queryClient = tryUseQueryClient()
  const sourceKey = computed(() => toValue(source))

  if (!queryClient) {
    return {
      credentials: computed<SourceCredential[]>(() => []),
      loading: computed(() => false),
      error: computed<string | null>(() => null),
      reload: async (): Promise<SourceCredential[]> => [],
      create: async (_body: SourceCredentialCreate): Promise<SourceCredential> => {
        throw new Error('VueQueryPlugin is required to create source credentials')
      },
      update: async (
        _credId: number,
        _body: SourceCredentialUpdate,
      ): Promise<SourceCredential> => {
        throw new Error('VueQueryPlugin is required to update source credentials')
      },
      remove: async (_credId: number): Promise<void> => {
        throw new Error('VueQueryPlugin is required to delete source credentials')
      },
      reorder: async (_itemsOrIds: SourceCredential[] | number[]): Promise<void> => {
        throw new Error('VueQueryPlugin is required to reorder source credentials')
      },
    }
  }

  const queryEnabled = computed(
    () =>
      Boolean(sourceKey.value) &&
      (options?.enabled === undefined || Boolean(toValue(options.enabled))),
  )

  const query = useQuery({
    queryKey: computed(() => queryKeys.sourceCredentials(sourceKey.value)),
    queryFn: ({ signal }) => sourceApi.listCredentials(sourceKey.value, signal),
    enabled: queryEnabled,
  })

  const credentials = computed<SourceCredential[]>(() => query.data.value ?? [])
  const loading = computed(() => query.isPending.value)
  const error = computed<string | null>(() =>
    query.error.value ? getApiErrorMessage(query.error.value, '获取凭据列表失败') : null,
  )

  const invalidate = (targetSource: string) => {
    void queryClient.invalidateQueries({
      queryKey: queryKeys.sourceCredentials(targetSource),
    })
    void queryClient.invalidateQueries({ queryKey: queryKeys.sources() })
  }

  const createMutation = useMutation({
    mutationFn: ({ target, body }: { target: string; body: SourceCredentialCreate }) =>
      sourceApi.createCredential(target, body),
    onSuccess: (_data, { target }) => invalidate(target),
  })

  const updateMutation = useMutation({
    mutationFn: ({
      target,
      credId,
      body,
    }: {
      target: string
      credId: number
      body: SourceCredentialUpdate
    }) => sourceApi.updateCredential(target, credId, body),
    onSuccess: (_data, { target }) => invalidate(target),
  })

  const removeMutation = useMutation({
    mutationFn: ({ target, credId }: { target: string; credId: number }) =>
      sourceApi.deleteCredential(target, credId),
    onSuccess: (_data, { target }) => invalidate(target),
  })

  const reorderMutation = useMutation({
    mutationFn: ({
      target,
      itemsOrIds,
    }: {
      target: string
      itemsOrIds: SourceCredential[] | number[]
    }) =>
      sourceApi.reorderCredentials(
        target,
        itemsOrIds.map((item) => (typeof item === 'number' ? item : item.id)),
      ),
    onMutate: async ({ target, itemsOrIds }) => {
      const key = queryKeys.sourceCredentials(target)
      await queryClient.cancelQueries({ queryKey: key })
      const previous = queryClient.getQueryData<SourceCredential[]>(key)
      const next = applyCredentialOrder(previous, itemsOrIds)
      if (next !== undefined) {
        queryClient.setQueryData(key, next)
      }
      return { target, previous }
    },
    onError: (_err, _vars, ctx) => {
      if (ctx?.previous !== undefined) {
        queryClient.setQueryData(
          queryKeys.sourceCredentials(ctx.target),
          ctx.previous,
        )
      }
    },
    onSettled: (_data, _err, { target }) => invalidate(target),
  })

  return {
    credentials,
    loading,
    error,
    reload: async (): Promise<SourceCredential[]> => (await query.refetch()).data ?? [],
    create: (body: SourceCredentialCreate): Promise<SourceCredential> =>
      createMutation.mutateAsync({ target: sourceKey.value, body }),
    update: (credId: number, body: SourceCredentialUpdate): Promise<SourceCredential> =>
      updateMutation.mutateAsync({ target: sourceKey.value, credId, body }),
    remove: (credId: number): Promise<void> =>
      removeMutation.mutateAsync({ target: sourceKey.value, credId }),
    reorder: (itemsOrIds: SourceCredential[] | number[]): Promise<void> =>
      reorderMutation.mutateAsync({ target: sourceKey.value, itemsOrIds }),
  }
}
