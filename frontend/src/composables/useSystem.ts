import { computed } from 'vue'
import { type QueryClient, useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { getApiErrorMessage, queryKeys, systemApi } from '../api'
import { DEFAULT_BROWSE_DEFAULTS, type BrowseDefaults } from '../config'
import {
  DEFAULT_LIKE_TIERS,
  DEFAULT_TEXT_TIERS,
  resolveLikeTiers,
  resolveTextTiers,
} from '../lib/filterTiers'
import type {
  LikeFilterTier,
  SystemConfig,
  SystemConfigUpdate,
  TelegramTestRequest,
  TelegramTestResponse,
} from '../types'

function tryUseQueryClient(): QueryClient | null {
  try {
    return useQueryClient()
  } catch {
    return null
  }
}

/** Resolve discovery browse defaults from loaded system config, falling back to built-in constants. */
export function resolveBrowseDefaults(config: SystemConfig | null | undefined): BrowseDefaults {
  if (!config) return DEFAULT_BROWSE_DEFAULTS
  return {
    min_like: config.default_min_like ?? DEFAULT_BROWSE_DEFAULTS.min_like,
    min_text: config.default_min_text ?? DEFAULT_BROWSE_DEFAULTS.min_text,
    order_by: config.default_order_by ?? DEFAULT_BROWSE_DEFAULTS.order_by,
    page_size: config.default_page_size ?? DEFAULT_BROWSE_DEFAULTS.page_size,
  }
}

export function useSystem() {
  const queryClient = tryUseQueryClient()

  if (!queryClient) {
    return {
      systemConfig: computed<SystemConfig | null>(() => null),
      browseDefaults: computed<BrowseDefaults>(() => DEFAULT_BROWSE_DEFAULTS),
      defaultExportFormat: computed<'txt' | 'prefer_epub'>(() => 'txt'),
      likeTiers: computed<readonly LikeFilterTier[]>(() => DEFAULT_LIKE_TIERS),
      textTiers: computed<readonly number[]>(() => DEFAULT_TEXT_TIERS),
      isReady: computed(() => true),
      loading: computed(() => false),
      error: computed<string | null>(() => null),
      reload: async (): Promise<SystemConfig | null> => null,
      updateConfig: async (_patch: SystemConfigUpdate): Promise<SystemConfig> => {
        throw new Error('VueQueryPlugin is required to update system config')
      },
      isUpdatingConfig: computed(() => false),
      testTelegram: async (_body?: TelegramTestRequest): Promise<TelegramTestResponse> => {
        throw new Error('VueQueryPlugin is required to test Telegram notification')
      },
      isTestingTelegram: computed(() => false),
    }
  }

  const query = useQuery({
    queryKey: queryKeys.systemConfig(),
    queryFn: ({ signal }) => systemApi.getConfig(signal),
    staleTime: 5 * 60_000,
    retry: false,
  })

  const systemConfig = computed<SystemConfig | null>(() => query.data.value ?? null)
  const browseDefaults = computed<BrowseDefaults>(() => resolveBrowseDefaults(systemConfig.value))
  const defaultExportFormat = computed<'txt' | 'prefer_epub'>(
    () => systemConfig.value?.default_export_format ?? 'txt',
  )
  const likeTiers = computed<readonly LikeFilterTier[]>(() => resolveLikeTiers(systemConfig.value))
  const textTiers = computed<readonly number[]>(() => resolveTextTiers(systemConfig.value))
  const isReady = computed(() => !query.isPending.value)
  const loading = computed(() => query.isPending.value)
  const error = computed<string | null>(() =>
    query.error.value ? getApiErrorMessage(query.error.value, '获取系统配置失败') : null,
  )

  const updateConfigMutation = useMutation({
    mutationFn: (patch: SystemConfigUpdate) => systemApi.updateConfig(patch),
    onSuccess: (updated) => {
      queryClient.setQueryData(queryKeys.systemConfig(), updated)
      void queryClient.invalidateQueries({ queryKey: queryKeys.novelsAll() })
      void queryClient.invalidateQueries({ queryKey: queryKeys.sources() })
    },
  })

  const testTelegramMutation = useMutation({
    mutationFn: (body: TelegramTestRequest = {}) => systemApi.testTelegram(body),
  })

  const updateConfig = (patch: SystemConfigUpdate) => updateConfigMutation.mutateAsync(patch)
  const testTelegram = (body: TelegramTestRequest = {}) => testTelegramMutation.mutateAsync(body)
  const reload = async (): Promise<SystemConfig | null> => {
    const res = await query.refetch()
    return res.data ?? null
  }

  return {
    systemConfig,
    browseDefaults,
    defaultExportFormat,
    likeTiers,
    textTiers,
    isReady,
    loading,
    error,
    reload,
    updateConfig,
    isUpdatingConfig: computed(() => updateConfigMutation.isPending.value),
    testTelegram,
    isTestingTelegram: computed(() => testTelegramMutation.isPending.value),
  }
}
