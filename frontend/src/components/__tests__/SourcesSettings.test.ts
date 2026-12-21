import { nextTick } from 'vue'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { SourceCredential, SourceItem, SystemConfig } from '../../types'

const mocks = vi.hoisted(() => ({
  listSources: vi.fn<() => Promise<SourceItem[]>>(),
  updateSourceConfig: vi.fn<
    (source: string, body: Record<string, unknown>) => Promise<SourceItem>
  >(),
  listCredentials: vi.fn<() => Promise<SourceCredential[]>>(),
  getSystemConfig: vi.fn<() => Promise<SystemConfig>>(),
  toast: {
    error: vi.fn(),
    success: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
  },
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    sourceApi: {
      ...actual.sourceApi,
      list: mocks.listSources,
      updateConfig: mocks.updateSourceConfig,
      listCredentials: mocks.listCredentials,
    },
    systemApi: {
      ...actual.systemApi,
      getConfig: mocks.getSystemConfig,
    },
  }
})

vi.mock('../../composables', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../composables')>()
  return {
    ...actual,
    useToast: () => mocks.toast,
  }
})

import Sources from '../../views/Sources.vue'

function makePixivSource(): SourceItem {
  return {
    source: 'pixiv',
    enabled: true,
    config: {
      fold_series: false,
      max_concurrency: 5,
      min_interval: 2,
      cooling_duration: 120,
      task_timeout_sec: 1800,
      proxy_mode: 'inherit',
      proxy_url: '',
    },
    credential_count: 1,
    valid_credential_count: 1,
    manifest: {
      source: 'pixiv',
      display_name: 'Pixiv',
      badge_label: '',
      badge_class: '',
      capabilities: ['fetch_by_ref', 'sync_novel', 'auth_pool', 'test_connection'],
      editable_fields: ['series_index', 'tags', 'create_time'],
      allow_proxy_config: true,
      enabled_by_default: true,
      shelf: null,
      credential_kinds: [],
    },
  }
}

function makeEsjSource(): SourceItem {
  return {
    source: 'esj',
    enabled: true,
    config: {
      base_url: 'https://www.esjzone.cc',
      fold_series: true,
      download_images: true,
      request_interval_sec: 1,
      task_timeout_sec: 7200,
      proxy_mode: 'direct',
      proxy_url: '',
      chapter_passwords: {},
    },
    credential_count: 0,
    valid_credential_count: 0,
    manifest: {
      source: 'esj',
      display_name: 'ESJZone',
      badge_label: 'ESJ',
      badge_class: 'bg-indigo-100 text-indigo-800',
      capabilities: ['fetch_by_ref', 'sync_novel'],
      editable_fields: ['series_index', 'tags', 'create_time'],
      allow_proxy_config: true,
      enabled_by_default: false,
      shelf: null,
      credential_kinds: [],
    },
  }
}

function makeSystemConfig(): SystemConfig {
  return {
    global_proxy_url: 'http://127.0.0.1:7890',
    batch_download_naming: '{id}',
    default_export_format: 'txt',
    export_retention_hours: 24,
    exclude_blocked_tag_novels: true,
    telegram_enabled: false,
    telegram_bot_token: '',
    telegram_bot_token_configured: false,
    telegram_chat_id: '',
    default_min_like: 500,
    default_min_text: 3000,
    like_filter_tiers: [{ value: 500, color: '#bbf7d0' }],
    text_filter_tiers: [3000],
    default_order_by: 'random',
    default_page_size: 30,
    search_history_limit: 50,
    failed_max_retries: 3,
    author_update_cooldown_hours: 23,
    default_task_timeout_sec: 1800,
    runtime_info: {
      data_dir: './runtime',
      download_dir: './runtime/download',
      backup_dir: './runtime/backups',
      exports_dir: './runtime/exports',
      cron_timezone: 'Asia/Shanghai',
      bind_host: '127.0.0.1',
      port: 9000,
      allowed_cidrs: ['127.0.0.0/8'],
      inheriting_proxy_sources: ['Pixiv'],
      allowed_hosts: ['*'],
      enabled_sources: ['Pixiv', 'ESJZone'],
    },
  }
}

describe('Sources typed settings card (v3)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('saves typed Pixiv and ESJ settings via explicit save button without settings_schema', async () => {
    const sources = [makePixivSource(), makeEsjSource()]
    mocks.listSources.mockResolvedValue(sources)
    mocks.listCredentials.mockResolvedValue([])
    mocks.getSystemConfig.mockResolvedValue(makeSystemConfig())
    mocks.updateSourceConfig.mockImplementation(async (name, body) => {
      const target = sources.find((s) => s.source === name)!
      return { ...target, config: { ...target.config, ...(body.config as Record<string, unknown>) } }
    })

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/sources', component: Sources },
        { path: '/settings', component: { template: '<div />' } },
      ],
    })
    await router.push('/sources')
    await router.isReady()

    const wrapper = mount(Sources, {
      global: { plugins: [[VueQueryPlugin, { queryClient }], router] },
    })
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="inherit-global-proxy-hint"]').exists()).toBe(true)
    await wrapper.get('[data-testid="source-input-min_interval"]').setValue('3.5')
    await wrapper.get('[data-testid="save-source-config-btn"]').trigger('click')
    await flushPromises()

    expect(mocks.updateSourceConfig).toHaveBeenCalledWith(
      'pixiv',
      expect.objectContaining({
        config: expect.objectContaining({ min_interval: 3.5, proxy_mode: 'inherit' }),
      }),
    )

    wrapper.unmount()
  })
})
