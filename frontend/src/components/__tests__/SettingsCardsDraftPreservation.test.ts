import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { SourceItem, SystemConfig } from '../../types'

const mocks = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  confirm: vi.fn(),
}))

vi.mock('../../composables', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../composables')>()
  return {
    ...actual,
    useToast: () => ({
      success: mocks.toastSuccess,
      error: mocks.toastError,
      info: vi.fn(),
      warning: vi.fn(),
    }),
    useConfirm: () => ({ confirm: mocks.confirm }),
  }
})

import BrowsePreferencesCard from '../settings/BrowsePreferencesCard.vue'
import ExportCrawlSettingsCard from '../settings/ExportCrawlSettingsCard.vue'
import TelegramSettingsCard from '../settings/TelegramSettingsCard.vue'
import SourceSettingsCard from '../features/SourceSettingsCard.vue'

function makeConfig(overrides: Partial<SystemConfig> = {}): SystemConfig {
  return {
    global_proxy_url: '',
    telegram_enabled: false,
    telegram_bot_token: '****1234',
    telegram_bot_token_configured: true,
    telegram_chat_id: '10001',
    exclude_blocked_tag_novels: true,
    default_order_by: 'random',
    like_filter_tiers: [
      { value: 500, color: '#bbf7d0' },
      { value: 2500, color: '#fef08a' },
    ],
    default_min_like: 500,
    text_filter_tiers: [3000, 10000],
    default_min_text: 3000,
    default_page_size: 30,
    search_history_limit: 50,
    batch_download_naming: '{author_name}/{series_name}/#{series_index}_{title}_{id}',
    default_export_format: 'txt',
    export_retention_hours: 24,
    failed_max_retries: 3,
    author_update_cooldown_hours: 23,
    default_task_timeout_sec: 1800,
    runtime_info: {
      data_dir: '/data',
      download_dir: '/dl',
      exports_dir: '/exports',
      backup_dir: '/bk',
      cron_timezone: 'Asia/Shanghai',
      bind_host: '127.0.0.1',
      port: 9000,
      allowed_cidrs: [],
      allowed_hosts: [],
      enabled_sources: ['pixiv'],
      inheriting_proxy_sources: ['pixiv'],
    },
    ...overrides,
  }
}

function makeSource(overrides: Partial<SourceItem> = {}): SourceItem {
  return {
    source: 'pixiv',
    enabled: true,
    credential_count: 1,
    valid_credential_count: 1,
    config: {
      fold_series: false,
      max_concurrency: 5,
      min_interval: 2,
      cooling_duration: 120,
      task_timeout_sec: 1800,
      proxy_mode: 'inherit',
      proxy_url: '',
    },
    manifest: {
      source: 'pixiv',
      display_name: 'Pixiv',
      badge_label: 'Pixiv',
      badge_class: 'bg-blue-100 text-blue-700',
      enabled_by_default: true,
      capabilities: [],
      credential_kinds: [],
      allow_proxy_config: true,
    },
    ...overrides,
  }
}

describe('Settings cards draft preservation & confirmations', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.confirm.mockResolvedValue(true)
  })

  it('BrowsePreferencesCard preserves unsaved form edits when exclude_blocked_tag_novels toggles', async () => {
    const cfg = makeConfig()
    const save = vi.fn().mockResolvedValue(makeConfig({ exclude_blocked_tag_novels: false }))
    const wrapper = mount(BrowsePreferencesCard, {
      props: { config: cfg, save },
    })

    const pageSizeInput = wrapper.get('[data-testid="input-default-page-size"]')
    await pageSizeInput.setValue('60')
    expect((pageSizeInput.element as HTMLInputElement).value).toBe('60')

    await wrapper.setProps({ config: makeConfig({ exclude_blocked_tag_novels: false }) })
    await flushPromises()
    expect((pageSizeInput.element as HTMLInputElement).value).toBe('60')
  })

  it('ExportCrawlSettingsCard preserves unsaved edits when unrelated config fields change', async () => {
    const cfg = makeConfig()
    const save = vi.fn().mockRejectedValue(new Error('后端拒收'))
    const wrapper = mount(ExportCrawlSettingsCard, {
      props: { config: cfg, save },
    })

    const namingInput = wrapper.get('[data-testid="input-batch-naming"]')
    await namingInput.setValue('{title}_{id}')

    await wrapper.setProps({ config: makeConfig({ global_proxy_url: 'http://127.0.0.1:7890' }) })
    await flushPromises()
    expect((namingInput.element as HTMLInputElement).value).toBe('{title}_{id}')

    // Save failure renders inline error without duplicating a toast error.
    await wrapper.get('[data-testid="save-export-crawl-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('后端拒收')
    expect(mocks.toastError).not.toHaveBeenCalled()
  })

  it('TelegramSettingsCard preserves unsaved token/chatId on switch toggle and confirms before clearing token', async () => {
    const cfg = makeConfig()
    const save = vi.fn().mockResolvedValue(cfg)
    const testTelegram = vi.fn()
    const wrapper = mount(TelegramSettingsCard, {
      props: { config: cfg, save, testTelegram, testing: false },
    })

    const tokenInput = wrapper.get('[data-testid="input-telegram-token"]')
    const chatInput = wrapper.get('[data-testid="input-telegram-chat-id"]')
    await tokenInput.setValue('new-secret-token')
    await chatInput.setValue('99999')

    await wrapper.setProps({ config: makeConfig({ telegram_enabled: true }) })
    await flushPromises()
    expect((tokenInput.element as HTMLInputElement).value).toBe('new-secret-token')
    expect((chatInput.element as HTMLInputElement).value).toBe('99999')

    mocks.confirm.mockResolvedValueOnce(false)
    await wrapper.get('[data-testid="clear-telegram-token-btn"]').trigger('click')
    await flushPromises()
    expect(mocks.confirm).toHaveBeenCalledTimes(1)
    expect(save).not.toHaveBeenCalled()

    mocks.confirm.mockResolvedValueOnce(true)
    await wrapper.get('[data-testid="clear-telegram-token-btn"]').trigger('click')
    await flushPromises()
    expect(save).toHaveBeenCalledWith({ clear_telegram_bot_token: true })
  })

  it('SourceSettingsCard preserves unsaved draft when source object identity refreshes with same config', async () => {
    const saveConfig = vi.fn()
    const wrapper = mount(SourceSettingsCard, {
      props: {
        source: makeSource({ enabled: true }),
        globalProxySummary: '未设置',
        saveConfig,
      },
      global: { stubs: { 'router-link': true } },
    })

    const concInput = wrapper.get('[data-testid="source-input-max_concurrency"]')
    await concInput.setValue('12')

    await wrapper.setProps({ source: makeSource({ enabled: false }) })
    await flushPromises()
    expect((concInput.element as HTMLInputElement).value).toBe('12')
  })
})
