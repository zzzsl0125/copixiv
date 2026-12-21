import { nextTick } from 'vue'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { SystemConfig } from '../../types'

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn<() => Promise<SystemConfig>>(),
  updateConfig: vi.fn<(patch: Record<string, unknown>) => Promise<SystemConfig>>(),
  testTelegram: vi.fn(),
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
    novelApi: {
      ...actual.novelApi,
      batchExportPreview: vi.fn(async () => ({ path: 'preview/{id}.txt' })),
    },
    systemApi: {
      ...actual.systemApi,
      getConfig: mocks.getConfig,
      updateConfig: mocks.updateConfig,
      testTelegram: mocks.testTelegram,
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

import BatchDownloadModal from '../features/BatchDownloadModal.vue'
import Settings from '../../views/Settings.vue'

function makeConfig(overrides: Partial<SystemConfig> = {}): SystemConfig {
  return {
    global_proxy_url: '',
    batch_download_naming: '{author_name}/{series_name}/#{series_index}_{title}_{id}',
    default_export_format: 'txt',
    export_retention_hours: 24,
    exclude_blocked_tag_novels: true,
    telegram_enabled: false,
    telegram_bot_token: '',
    telegram_bot_token_configured: false,
    telegram_chat_id: '',
    default_min_like: 500,
    default_min_text: 3000,
    like_filter_tiers: [
      { value: 500, color: '#bbf7d0' },
      { value: 2500, color: '#fef08a' },
      { value: 5000, color: '#fecaca' },
    ],
    text_filter_tiers: [3000, 10000, 30000],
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
      allowed_cidrs: ['127.0.0.0/8', '::1/128'],
      inheriting_proxy_sources: ['Pixiv'],
      allowed_hosts: ['*'],
      enabled_sources: ['Pixiv', 'Local'],
    },
    ...overrides,
  }
}

async function mountSettings(initialCfg: SystemConfig) {
  mocks.getConfig.mockResolvedValue(initialCfg)
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  })
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/settings', component: Settings },
      { path: '/sources', component: { template: '<div />' } },
    ],
  })
  await router.push('/settings')
  await router.isReady()

  const wrapper = mount(Settings, {
    global: {
      plugins: [[VueQueryPlugin, { queryClient }], router],
    },
  })
  await flushPromises()
  await nextTick()
  return { wrapper, queryClient, router }
}

describe('Settings view (compact auto-save + tooltips)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders compact single-row cards without explicit save buttons and exposes HelpTooltip hints', async () => {
    const { wrapper } = await mountSettings(
      makeConfig({
        runtime_info: {
          data_dir: '/data',
          download_dir: '/data/novels',
          backup_dir: '/data/backups',
          exports_dir: '/data/exports',
          cron_timezone: 'Asia/Tokyo',
          bind_host: '0.0.0.0',
          port: 9090,
          allowed_cidrs: ['127.0.0.0/8', '10.126.126.0/24'],
          inheriting_proxy_sources: ['Pixiv', 'ESJZone'],
          allowed_hosts: ['reader.example.com'],
          enabled_sources: ['Pixiv', 'ESJZone', 'Local'],
        },
      }),
    )

    expect(wrapper.find('[data-testid="settings-proxy-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-telegram-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-preferences-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-export-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-crawl-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-runtime-card"]').exists()).toBe(true)
    expect(wrapper.find('button[type="submit"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('保存代理设置')
    expect(wrapper.text()).not.toContain('保存通知设置')
    expect(wrapper.text()).not.toContain('保存偏好设置')
    expect(wrapper.text()).not.toContain('修改后移开焦点或切换即自动保存并热生效')
    expect(wrapper.find('button[aria-label="刷新"]').exists()).toBe(false)

    const tooltips = wrapper.findAll('[role="tooltip"]')
    expect(tooltips.length).toBeGreaterThanOrEqual(15)

    const runtimeCard = wrapper.get('[data-testid="settings-runtime-card"]')
    expect(runtimeCard.text()).toContain('/data/novels')
    expect(runtimeCard.text()).toContain('/data/backups')
    expect(runtimeCard.text()).toContain('Asia/Tokyo')
    expect(runtimeCard.text()).toContain('0.0.0.0:9090')
    expect(runtimeCard.text()).toContain('10.126.126.0/24')
    expect(runtimeCard.text()).toContain('Pixiv、ESJZone、Local')
    expect(runtimeCard.text()).toContain('reader.example.com')
    expect(wrapper.get('[data-testid="settings-proxy-card"]').text()).toContain('Pixiv、ESJZone')

    wrapper.unmount()
  })

  it('auto-saves proxy on blur and Enter, ignores unchanged blur, and reverts on Esc', async () => {
    const { wrapper } = await mountSettings(makeConfig())
    const proxyInput = wrapper.get('[data-testid="input-global-proxy"]')

    // Blur without edits does not fire API request
    await proxyInput.trigger('focus')
    await proxyInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).not.toHaveBeenCalled()

    // Esc reverts draft without firing API request
    await proxyInput.trigger('focus')
    await proxyInput.setValue('127.0.0.1:9999')
    await proxyInput.trigger('keydown.esc')
    await proxyInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).not.toHaveBeenCalled()
    expect((proxyInput.element as HTMLInputElement).value).toBe('')

    // Enter blurs and saves changed value
    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({ global_proxy_url: 'http://127.0.0.1:7890' }),
    )
    await proxyInput.trigger('focus')
    await proxyInput.setValue('127.0.0.1:7890')
    await proxyInput.trigger('keydown.enter')
    await proxyInput.trigger('blur')
    await flushPromises()

    expect(mocks.updateConfig).toHaveBeenCalledTimes(1)
    expect(mocks.updateConfig).toHaveBeenCalledWith({
      global_proxy_url: '127.0.0.1:7890',
    })
    expect((proxyInput.element as HTMLInputElement).value).toBe('http://127.0.0.1:7890')
    expect(wrapper.find('[data-testid="saved-global_proxy_url"]').exists()).toBe(true)

    wrapper.unmount()
  })

  it('auto-saves Telegram switch/inputs, clears token immediately, and displays test result banner', async () => {
    const initial = makeConfig({
      telegram_enabled: false,
      telegram_bot_token: '****9876',
      telegram_bot_token_configured: true,
      telegram_chat_id: '555666',
    })
    const { wrapper } = await mountSettings(initial)

    const tokenInput = wrapper.get('[data-testid="input-telegram-token"]')
    expect((tokenInput.element as HTMLInputElement).value).toBe('')
    expect(tokenInput.attributes('placeholder')).toContain('****9876')

    // Blur empty token preserves stored secret (no API call)
    await tokenInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).not.toHaveBeenCalled()

    // Switch immediately saves telegram_enabled
    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({
        ...initial,
        telegram_enabled: true,
      }),
    )
    await wrapper.get('[data-testid="switch-telegram-enabled"]').trigger('click')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenCalledWith({ telegram_enabled: true })

    // Updating Chat ID on blur saves immediately
    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({
        ...initial,
        telegram_enabled: true,
        telegram_chat_id: '777888',
      }),
    )
    const chatIdInput = wrapper.get('[data-testid="input-telegram-chat-id"]')
    await chatIdInput.setValue('777888')
    await chatIdInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenCalledWith({ telegram_chat_id: '777888' })

    // Clear token button immediately clears stored secret
    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({
        ...initial,
        telegram_enabled: true,
        telegram_chat_id: '777888',
        telegram_bot_token: '',
        telegram_bot_token_configured: false,
      }),
    )
    await wrapper.get('[data-testid="clear-telegram-token-btn"]').trigger('click')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenCalledWith({ clear_telegram_bot_token: true })
    expect(wrapper.find('[data-testid="clear-telegram-token-btn"]').exists()).toBe(false)

    // Test Telegram notification button displays success/error banner
    mocks.testTelegram.mockResolvedValueOnce({
      ok: true,
      message: 'Telegram 测试通知发送成功',
      latency_ms: 42,
    })
    await wrapper.get('[data-testid="test-telegram-btn"]').trigger('click')
    await flushPromises()

    const banner = wrapper.get('[data-testid="telegram-test-result"]')
    expect(banner.text()).toContain('Telegram 测试通知发送成功')
    expect(banner.text()).toContain('42 ms')
    expect(banner.classes()).toContain('bg-green-50')

    mocks.testTelegram.mockResolvedValueOnce({
      ok: false,
      message: '发送失败：Unauthorized',
      latency_ms: 15,
    })
    await wrapper.get('[data-testid="test-telegram-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="telegram-test-result"]').classes()).toContain('bg-red-50')
    expect(wrapper.get('[data-testid="telegram-test-result"]').text()).toContain('Unauthorized')

    wrapper.unmount()
  })

  it('validates and auto-saves browse and export preferences on blur/change', async () => {
    const { wrapper } = await mountSettings(makeConfig())

    // Missing {id} highlights error border and skips API
    const namingInput = wrapper.get('[data-testid="input-batch-naming"]')
    await namingInput.setValue('{author_name}/{title}')
    await namingInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).not.toHaveBeenCalled()
    expect(mocks.toast.error).toHaveBeenCalledWith(expect.stringContaining('{id}'))
    expect(namingInput.classes()).toContain('border-red-500')

    // Valid naming saves on blur and clears error border
    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({ batch_download_naming: 'custom/{id}_{title}' }),
    )
    await namingInput.setValue('custom/{id}_{title}')
    await namingInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenCalledWith({
      batch_download_naming: 'custom/{id}_{title}',
    })
    expect(namingInput.classes()).not.toContain('border-red-500')

    // Reset button restores built-in template
    mocks.updateConfig.mockResolvedValueOnce(makeConfig())
    await wrapper.get('[data-testid="reset-batch-naming-btn"]').trigger('click')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({
      batch_download_naming: '{author_name}/{series_name}/#{series_index}_{title}_{id}',
    })

    // Select & numeric fields save cleanly with range guard
    const pageSizeInput = wrapper.get('[data-testid="input-default-page-size"]')
    await pageSizeInput.setValue('5')
    await pageSizeInput.trigger('blur')
    await flushPromises()
    expect(mocks.toast.error).toHaveBeenCalledWith(expect.stringContaining('10 ~ 100'))
    expect(pageSizeInput.classes()).toContain('border-red-500')

    mocks.updateConfig.mockResolvedValueOnce(makeConfig({ default_page_size: 40 }))
    await pageSizeInput.setValue('40')
    await pageSizeInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({ default_page_size: 40 })

    mocks.updateConfig.mockResolvedValueOnce(makeConfig({ default_order_by: 'like', default_page_size: 40 }))
    await wrapper.get('[data-testid="select-default-order-by"]').setValue('like')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({ default_order_by: 'like' })

    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({ exclude_blocked_tag_novels: false, default_order_by: 'like', default_page_size: 40 }),
    )
    await wrapper.get('[data-testid="switch-exclude-blocked"]').trigger('click')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({ exclude_blocked_tag_novels: false })

    // New modular card controls: search history limit, export format, failed retries bounds
    const historyInput = wrapper.get('[data-testid="input-search-history-limit"]')
    mocks.updateConfig.mockResolvedValueOnce(makeConfig({ search_history_limit: 120 }))
    await historyInput.setValue('120')
    await historyInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({ search_history_limit: 120 })

    mocks.updateConfig.mockResolvedValueOnce(makeConfig({ default_export_format: 'prefer_epub' }))
    await wrapper.get('[data-testid="select-default-export-format"]').setValue('prefer_epub')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({ default_export_format: 'prefer_epub' })

    const retriesInput = wrapper.get('[data-testid="input-failed-max-retries"]')
    await retriesInput.setValue('25')
    await retriesInput.trigger('blur')
    await flushPromises()
    expect(mocks.toast.error).toHaveBeenCalledWith(expect.stringContaining('1 ~ 20'))
    expect(retriesInput.classes()).toContain('border-red-500')

    mocks.updateConfig.mockResolvedValueOnce(makeConfig({ failed_max_retries: 5 }))
    await retriesInput.setValue('5')
    await retriesInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({ failed_max_retries: 5 })

    wrapper.unmount()
  })

  it('validates and auto-saves inline-* filter tiers, previews swatches, and syncs default_min_*', async () => {
    const { wrapper } = await mountSettings(makeConfig())

    expect(wrapper.find('[data-testid="select-default-min-like"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="select-default-min-text"]').exists()).toBe(false)

    const likeInput = wrapper.get('[data-testid="input-like-filter-tiers"]')
    const textInput = wrapper.get('[data-testid="input-text-filter-tiers"]')

    expect((likeInput.element as HTMLInputElement).value).toBe(
      '*500:#bbf7d0, 2500:#fef08a, 5000:#fecaca',
    )
    expect((textInput.element as HTMLInputElement).value).toBe('*3000, 10000, 30000')
    expect(wrapper.get('[data-testid="like-tiers-preview"]').text()).toContain('500 (#bbf7d0)')
    expect(wrapper.get('[data-testid="like-tiers-preview"]').text()).toContain('默认')

    // Validation rejects empty, invalid hex color, and multiple * markers
    await likeInput.setValue('   ')
    await likeInput.trigger('blur')
    await flushPromises()
    expect(likeInput.classes()).toContain('border-red-500')
    expect(mocks.toast.error).toHaveBeenCalledWith(expect.stringContaining('不能为空'))

    await likeInput.setValue('500:notacolor')
    await likeInput.trigger('blur')
    await flushPromises()
    expect(likeInput.classes()).toContain('border-red-500')

    await likeInput.setValue('*500:#bbf7d0, *2500:#fef08a')
    await likeInput.trigger('blur')
    await flushPromises()
    expect(likeInput.classes()).toContain('border-red-500')
    expect(mocks.toast.error).toHaveBeenCalledWith(expect.stringContaining('最多只能用 * 标记一个'))

    // Moving * to another tier saves both tiers and default_min_like in one request
    mocks.updateConfig.mockResolvedValueOnce(makeConfig({ default_min_like: 2500 }))
    await likeInput.setValue('500:#bbf7d0, *2500:#fef08a, 5000:#fecaca')
    await likeInput.trigger('blur')
    await flushPromises()
    await nextTick()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({
      like_filter_tiers: [
        { value: 500, color: '#bbf7d0' },
        { value: 2500, color: '#fef08a' },
        { value: 5000, color: '#fecaca' },
      ],
      default_min_like: 2500,
    })
    expect((likeInput.element as HTMLInputElement).value).toBe(
      '500:#bbf7d0, *2500:#fef08a, 5000:#fecaca',
    )

    // Removing * completely (plus unsorted + Chinese punctuation + #RGB) saves default_min_like=0
    const nextLikeTiers = [
      { value: 1000, color: '#aabbcc' },
      { value: 4000, color: '#112233' },
    ]
    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({
        like_filter_tiers: nextLikeTiers,
        default_min_like: 0,
      }),
    )
    await likeInput.setValue('4000：#112233，1000：#ABC')
    await nextTick()
    expect(wrapper.get('[data-testid="like-tiers-preview"]').text()).toContain('1.0k (#aabbcc)')
    expect(wrapper.get('[data-testid="like-tiers-preview"]').text()).not.toContain('默认')
    await likeInput.trigger('blur')
    await flushPromises()
    await nextTick()

    expect(mocks.updateConfig).toHaveBeenLastCalledWith({
      like_filter_tiers: nextLikeTiers,
      default_min_like: 0,
    })
    expect(likeInput.classes()).not.toContain('border-red-500')
    expect((likeInput.element as HTMLInputElement).value).toBe('1000:#aabbcc, 4000:#112233')

    // Text tiers: rejects empty and multiple * markers
    await textInput.setValue('')
    await textInput.trigger('blur')
    await flushPromises()
    expect(textInput.classes()).toContain('border-red-500')

    await textInput.setValue('*3000, *10000')
    await textInput.trigger('blur')
    await flushPromises()
    expect(textInput.classes()).toContain('border-red-500')
    expect(mocks.toast.error).toHaveBeenCalledWith(expect.stringContaining('最多只能用 * 标记一个'))

    // Moving * and removing * on text tiers
    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({
        like_filter_tiers: nextLikeTiers,
        text_filter_tiers: [5000, 15000],
        default_min_like: 0,
        default_min_text: 15000,
      }),
    )
    await textInput.setValue('*15000，5000')
    await textInput.trigger('blur')
    await flushPromises()
    await nextTick()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({
      text_filter_tiers: [5000, 15000],
      default_min_text: 15000,
    })
    expect((textInput.element as HTMLInputElement).value).toBe('5000, *15000')

    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({
        like_filter_tiers: nextLikeTiers,
        text_filter_tiers: [5000, 15000],
        default_min_like: 0,
        default_min_text: 0,
      }),
    )
    await textInput.setValue('15000, 5000')
    await textInput.trigger('blur')
    await flushPromises()
    await nextTick()
    expect(mocks.updateConfig).toHaveBeenLastCalledWith({
      text_filter_tiers: [5000, 15000],
      default_min_text: 0,
    })
    expect(textInput.classes()).not.toContain('border-red-500')
    expect((textInput.element as HTMLInputElement).value).toBe('5000, 15000')

    wrapper.unmount()
  })

  it('BatchDownloadModal initializes formatMode from system default_export_format and allows saving default naming', async () => {
    const initial = makeConfig({ default_export_format: 'prefer_epub' })
    mocks.getConfig.mockResolvedValue(initial)
    mocks.updateConfig.mockResolvedValueOnce(
      makeConfig({ batch_download_naming: 'custom/{id}_{title}' }),
    )
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    const wrapper = mount(BatchDownloadModal, {
      props: {
        isOpen: true,
        novelIds: [1],
      },
      global: {
        plugins: [[VueQueryPlugin, { queryClient }]],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    await nextTick()

    const checkedRadio = wrapper.find('[role="radio"][aria-checked="true"]')
    expect(checkedRadio.exists()).toBe(true)
    expect(checkedRadio.attributes('value')).toBe('prefer_epub')

    expect(wrapper.find('[data-testid="save-default-naming-btn"]').exists()).toBe(false)

    const input = wrapper.findAll('input[type="text"]')[1]!
    await input.setValue('custom/{id}_{title}')
    await nextTick()

    const saveDefaultBtn = wrapper.get('[data-testid="save-default-naming-btn"]')
    await saveDefaultBtn.trigger('click')
    await flushPromises()

    expect(mocks.updateConfig).toHaveBeenCalledWith({
      batch_download_naming: 'custom/{id}_{title}',
    })
    expect(mocks.toast.success).toHaveBeenCalledWith('已保存为默认批量导出命名规则')
    wrapper.unmount()
  })
})
