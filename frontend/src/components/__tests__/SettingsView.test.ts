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
    exclude_blocked_tag_novels: true,
    telegram_enabled: false,
    telegram_bot_token: '',
    telegram_bot_token_configured: false,
    telegram_chat_id: '',
    default_min_like: 500,
    default_min_text: 3000,
    default_order_by: 'random',
    default_page_size: 30,
    runtime_info: {
      download_dir: 'download',
      backup_dir: 'backups',
      cron_timezone: 'Asia/Shanghai',
      api_key_enabled: false,
      inheriting_proxy_sources: ['Pixiv'],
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
          download_dir: '/data/novels',
          backup_dir: '/data/backups',
          cron_timezone: 'Asia/Tokyo',
          api_key_enabled: true,
          inheriting_proxy_sources: ['Pixiv', 'ESJZone'],
        },
      }),
    )

    expect(wrapper.find('[data-testid="settings-proxy-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-telegram-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-preferences-card"]').exists()).toBe(true)
    expect(wrapper.find('button[type="submit"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('保存代理设置')
    expect(wrapper.text()).not.toContain('保存通知设置')
    expect(wrapper.text()).not.toContain('保存偏好设置')
    expect(wrapper.text()).not.toContain('修改后移开焦点或切换即自动保存并热生效')
    expect(wrapper.find('button[aria-label="刷新"]').exists()).toBe(false)

    const tooltips = wrapper.findAll('[role="tooltip"]')
    expect(tooltips.length).toBeGreaterThanOrEqual(9)

    const runtimeCard = wrapper.get('[data-testid="settings-runtime-card"]')
    expect(runtimeCard.text()).toContain('/data/novels')
    expect(runtimeCard.text()).toContain('/data/backups')
    expect(runtimeCard.text()).toContain('Asia/Tokyo')
    expect(runtimeCard.text()).toContain('已开启')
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

    wrapper.unmount()
  })

  it('BatchDownloadModal allows saving edited naming template as system default', async () => {
    const initial = makeConfig()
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
