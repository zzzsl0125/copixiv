import { nextTick } from 'vue'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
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

function makePixivSource(configOverrides: Record<string, unknown> = {}): SourceItem {
  return {
    source: 'pixiv',
    enabled: true,
    config: {
      proxy_mode: 'inherit',
      proxy_url: '',
      min_interval: 2,
      fold_series: false,
      ...configOverrides,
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
      epub_policy: 'strict_placeholders',
      allow_proxy_config: true,
      enabled_by_default: true,
      shelf: null,
      credential_kinds: [
        {
          kind: 'refresh_token',
          label: 'Refresh Token',
          secret_fields: [],
          meta_fields: [],
          supports_reorder: true,
          unique_meta_flags: [],
        },
      ],
      settings_schema: [
        {
          key: 'proxy_mode',
          label: '代理模式',
          field_type: 'select',
          default: 'inherit',
          description: '',
          options: [
            { value: 'inherit', label: '跟随全局代理' },
            { value: 'direct', label: '直连（不使用代理）' },
            { value: 'custom', label: '自定义代理' },
          ],
        },
        {
          key: 'proxy_url',
          label: '自定义代理地址',
          field_type: 'string',
          default: '',
          description: '例如 http://127.0.0.1:7890',
          visible_when: { proxy_mode: 'custom' },
        },
        {
          key: 'min_interval',
          label: '单账号请求最小间隔（秒）',
          field_type: 'number',
          default: 2,
          min_value: 0.5,
          max_value: 60,
          description: '',
        },
        {
          key: 'fold_series',
          label: '将系列折叠显示',
          field_type: 'boolean',
          default: false,
          description: '开启后同系列章节合并展示',
        },
      ],
    },
  }
}

function makeEsjSource(configOverrides: Record<string, unknown> = {}): SourceItem {
  return {
    source: 'esj',
    enabled: true,
    config: {
      base_url: 'https://www.esjzone.cc',
      proxy_mode: 'direct',
      proxy_url: '',
      chapter_passwords: {},
      download_images: true,
      ...configOverrides,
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
      epub_policy: 'best_effort_external',
      allow_proxy_config: true,
      enabled_by_default: false,
      shelf: null,
      credential_kinds: [],
      settings_schema: [
        {
          key: 'base_url',
          label: '站点域名地址',
          field_type: 'string',
          default: 'https://www.esjzone.cc',
          description: '支持站点域名轮换',
        },
        {
          key: 'proxy_mode',
          label: '代理模式',
          field_type: 'select',
          default: 'direct',
          description: '',
          options: [
            { value: 'inherit', label: '跟随全局代理' },
            { value: 'direct', label: '直连（不使用代理）' },
            { value: 'custom', label: '自定义代理' },
          ],
        },
        {
          key: 'proxy_url',
          label: '自定义代理地址',
          field_type: 'string',
          default: '',
          description: '例如 http://127.0.0.1:7890',
          visible_when: { proxy_mode: 'custom' },
        },
        {
          key: 'chapter_passwords',
          label: '章节密码表',
          field_type: 'key_value',
          default: {},
          description: '按 book_id/chapter_id → book_id → * 顺序匹配锁定章节密码',
        },
        {
          key: 'download_images',
          label: '下载正文插图与封面',
          field_type: 'boolean',
          default: true,
          description: '',
        },
      ],
    },
  }
}

function makeSystemConfig(globalProxy = 'http://127.0.0.1:7890'): SystemConfig {
  return {
    global_proxy_url: globalProxy,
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
    epub_stale_days: 7,
    runtime_info: {
      download_dir: 'download',
      backup_dir: 'backups',
      cron_timezone: 'Asia/Shanghai',
      api_key_enabled: false,
      inheriting_proxy_sources: ['Pixiv'],
      allowed_hosts: ['*'],
      enabled_sources: ['Pixiv', 'Local'],
    },
  }
}

async function mountSources(initialSources: SourceItem[]) {
  let currentSources = initialSources.map((s) => ({ ...s, config: { ...s.config } }))
  mocks.listSources.mockImplementation(async () => currentSources)
  mocks.listCredentials.mockResolvedValue([])
  mocks.getSystemConfig.mockResolvedValue(makeSystemConfig())
  mocks.updateSourceConfig.mockImplementation(async (sourceName, body) => {
    const patch = (body.config as Record<string, unknown> | undefined) ?? {}
    const updatedList = currentSources.map((item) =>
      item.source === sourceName
        ? { ...item, config: { ...item.config, ...patch } }
        : item,
    )
    currentSources = updatedList
    return updatedList.find((item) => item.source === sourceName)!
  })

  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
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
    global: {
      plugins: [[VueQueryPlugin, { queryClient }], router],
      stubs: {
        PageHeader: { template: '<div />' },
      },
    },
  })
  await flushPromises()
  await nextTick()
  return { wrapper, queryClient, router }
}

async function switchSourceTab(wrapper: VueWrapper, source: string) {
  await wrapper.get(`[data-testid="source-tab-${source}"]`).trigger('mousedown', { button: 0 })
  await nextTick()
  await flushPromises()
  await nextTick()
}

describe('Sources parameter settings (compact auto-save + tooltips)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders compact card without save/reset buttons, shows HelpTooltip hints and header proxy summary', async () => {
    const { wrapper } = await mountSources([makePixivSource(), makeEsjSource()])

    const section = wrapper.get('[data-testid="source-settings-section"]')
    expect(section.find('button[type="submit"]').exists()).toBe(false)
    expect(section.find('[data-testid="source-save-config-btn"]').exists()).toBe(false)
    expect(section.text()).not.toContain('保存配置')
    expect(section.text()).not.toContain('恢复')

    const proxyHint = section.get('[data-testid="inherit-global-proxy-hint"]')
    expect(proxyHint.text()).toContain('http://127.0.0.1:7890')

    const tooltipTexts = section.findAll('[role="tooltip"]').map((n) => n.text())
    expect(tooltipTexts.some((t) => t.includes('0.5 ~ 60'))).toBe(true)
    expect(tooltipTexts.some((t) => t.includes('合并展示'))).toBe(true)

    wrapper.unmount()
  })

  it('immediately auto-saves boolean switches and rolls back on failure', async () => {
    const { wrapper } = await mountSources([makePixivSource({ fold_series: false })])

    const sw = wrapper.get('[data-testid="source-switch-fold_series"]')
    expect(sw.attributes('aria-checked')).toBe('false')

    await sw.trigger('click')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledWith('pixiv', {
      config: { fold_series: true },
    })
    expect(sw.attributes('aria-checked')).toBe('true')
    expect(wrapper.find('[data-testid="saved-source-fold_series"]').exists()).toBe(true)

    mocks.updateSourceConfig.mockRejectedValueOnce(new Error('服务繁忙'))
    await sw.trigger('click')
    await flushPromises()
    expect(mocks.toast.error).toHaveBeenCalledWith('服务繁忙')
    expect(sw.attributes('aria-checked')).toBe('true')

    wrapper.unmount()
  })

  it('validates and auto-saves number fields on blur/Enter and reverts on Esc', async () => {
    const { wrapper } = await mountSources([makePixivSource({ min_interval: 2 })])
    const input = wrapper.get('[data-testid="source-input-min_interval"]')

    // Unchanged blur does not save
    await input.trigger('focus')
    await input.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).not.toHaveBeenCalled()

    // Esc reverts edited value cleanly without saving
    await input.trigger('focus')
    await input.setValue('15')
    await input.trigger('keydown.esc')
    await input.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).not.toHaveBeenCalled()
    expect((input.element as HTMLInputElement).value).toBe('2')

    // Out-of-range highlights error border and skips API
    await input.trigger('focus')
    await input.setValue('0.1')
    await input.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).not.toHaveBeenCalled()
    expect(mocks.toast.error).toHaveBeenCalledWith(expect.stringContaining('不能小于 0.5'))
    expect(input.classes()).toContain('border-red-500')

    // Valid value saves on Enter -> blur and clears error border
    await input.trigger('focus')
    await input.setValue('3.5')
    await input.trigger('keydown.enter')
    await input.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(1)
    expect(mocks.updateSourceConfig).toHaveBeenCalledWith('pixiv', {
      config: { min_interval: 3.5 },
    })
    expect(input.classes()).not.toContain('border-red-500')
    expect(wrapper.find('[data-testid="saved-source-min_interval"]').exists()).toBe(true)

    wrapper.unmount()
  })

  it('trims and auto-saves string fields on blur and adopts server-normalized value', async () => {
    const { wrapper } = await mountSources([makePixivSource(), makeEsjSource()])
    await switchSourceTab(wrapper, 'esj')

    const baseUrlInput = wrapper.get('[data-testid="source-input-base_url"]')

    // Esc reverts without saving
    await baseUrlInput.trigger('focus')
    await baseUrlInput.setValue('https://example.org')
    await baseUrlInput.trigger('keydown.esc')
    await baseUrlInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).not.toHaveBeenCalled()
    expect((baseUrlInput.element as HTMLInputElement).value).toBe('https://www.esjzone.cc')

    // Override mock once to return normalized URL (stripped trailing slash)
    mocks.updateSourceConfig.mockResolvedValueOnce(
      makeEsjSource({ base_url: 'https://www.esjzone.one' }),
    )
    await baseUrlInput.trigger('focus')
    await baseUrlInput.setValue('  https://www.esjzone.one/  ')
    await baseUrlInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledWith('esj', {
      config: { base_url: 'https://www.esjzone.one/' },
    })
    expect((baseUrlInput.element as HTMLInputElement).value).toBe('https://www.esjzone.one')
    expect(wrapper.find('[data-testid="saved-source-base_url"]').exists()).toBe(true)

    wrapper.unmount()
  })

  it('handles coupled proxy_mode and proxy_url transitions cleanly without invalid intermediate saves', async () => {
    const { wrapper } = await mountSources([
      makePixivSource({ proxy_mode: 'inherit', proxy_url: '' }),
    ])

    const modeSelect = wrapper.get('[data-testid="source-select-proxy_mode"]')

    // inherit -> direct saves immediately and hides header inherit hint
    await modeSelect.setValue('direct')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledWith('pixiv', {
      config: { proxy_mode: 'direct' },
    })
    expect(wrapper.find('[data-testid="inherit-global-proxy-hint"]').exists()).toBe(false)

    // direct -> custom when proxy_url is empty reveals proxy_url WITHOUT calling API
    await modeSelect.setValue('custom')
    await nextTick()
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(1)
    const proxyUrlInput = wrapper.get('[data-testid="source-input-proxy_url"]')

    // Esc in pending empty proxy_url reverts proxy_mode back to server value without calling API
    await proxyUrlInput.trigger('focus')
    await proxyUrlInput.trigger('keydown.esc')
    await proxyUrlInput.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(1)
    expect((modeSelect.element as HTMLSelectElement).value).toBe('direct')
    expect(wrapper.find('[data-testid="source-input-proxy_url"]').exists()).toBe(false)

    // Switch back to custom, type URL and blur -> saves both proxy_mode and proxy_url
    await modeSelect.setValue('custom')
    await nextTick()
    const urlInput2 = wrapper.get('[data-testid="source-input-proxy_url"]')
    await urlInput2.trigger('focus')
    await urlInput2.setValue('http://127.0.0.1:8888')
    await urlInput2.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(2)
    expect(mocks.updateSourceConfig).toHaveBeenLastCalledWith('pixiv', {
      config: { proxy_mode: 'custom', proxy_url: 'http://127.0.0.1:8888' },
    })

    // While server is already in custom mode, clearing proxy_url shows validation error on blur
    await urlInput2.trigger('focus')
    await urlInput2.setValue('')
    await urlInput2.trigger('blur')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(2)
    expect(mocks.toast.error).toHaveBeenCalledWith('自定义代理模式下必须填写代理地址')
    expect(urlInput2.classes()).toContain('border-red-500')

    // Restoring draft URL & switching to direct saves direct, then back to custom saves with existing URL
    await urlInput2.trigger('focus')
    await urlInput2.trigger('keydown.esc')
    await modeSelect.setValue('direct')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(3)
    expect(mocks.updateSourceConfig).toHaveBeenLastCalledWith('pixiv', {
      config: { proxy_mode: 'direct' },
    })

    await modeSelect.setValue('custom')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(4)
    expect(mocks.updateSourceConfig).toHaveBeenLastCalledWith('pixiv', {
      config: { proxy_mode: 'custom', proxy_url: 'http://127.0.0.1:8888' },
    })

    wrapper.unmount()
  })

  it('auto-saves key_value rows only when leaving container and deletes entries immediately', async () => {
    const { wrapper } = await mountSources([
      makePixivSource(),
      makeEsjSource({ chapter_passwords: { '99/1': 'oldpw' } }),
    ])
    await switchSourceTab(wrapper, 'esj')

    // Adding a blank row does not call API
    await wrapper.get('[data-testid="source-kv-add-chapter_passwords"]').trigger('click')
    await nextTick()
    expect(mocks.updateSourceConfig).not.toHaveBeenCalled()

    const newKeyInput = wrapper.get('[data-testid="source-kv-key-chapter_passwords-1"]')
    const newValInput = wrapper.get('[data-testid="source-kv-val-chapter_passwords-1"]')

    // Moving focus from key input to value input inside same container does NOT save/error
    await newKeyInput.trigger('focus')
    await newKeyInput.setValue('100/1004')
    await newKeyInput.trigger('blur', { relatedTarget: newValInput.element })
    await flushPromises()
    expect(mocks.updateSourceConfig).not.toHaveBeenCalled()

    // Filling value and blurring outside saves full cleaned map
    await newValInput.trigger('focus')
    await newValInput.setValue('secret')
    await newValInput.trigger('blur', { relatedTarget: null })
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(1)
    expect(mocks.updateSourceConfig).toHaveBeenCalledWith('esj', {
      config: {
        chapter_passwords: {
          '99/1': 'oldpw',
          '100/1004': 'secret',
        },
      },
    })

    // Empty key with non-empty value flags error and blocks save
    await wrapper.get('[data-testid="source-kv-add-chapter_passwords"]').trigger('click')
    await nextTick()
    const badValInput = wrapper.get('[data-testid="source-kv-val-chapter_passwords-2"]')
    await badValInput.trigger('focus')
    await badValInput.setValue('orphan')
    await badValInput.trigger('blur', { relatedTarget: null })
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(1)
    expect(mocks.toast.error).toHaveBeenCalledWith('章节密码表中存在空键名')
    expect(badValInput.classes()).toContain('border-red-500')

    // Removing the broken row clears error & reconciles without extra payload; removing a saved row commits immediately
    await wrapper.get('[data-testid="source-kv-remove-chapter_passwords-2"]').trigger('click')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(1)

    await wrapper.get('[data-testid="source-kv-remove-chapter_passwords-0"]').trigger('click')
    await flushPromises()
    expect(mocks.updateSourceConfig).toHaveBeenCalledTimes(2)
    expect(mocks.updateSourceConfig).toHaveBeenLastCalledWith('esj', {
      config: {
        chapter_passwords: {
          '100/1004': 'secret',
        },
      },
    })

    wrapper.unmount()
  })

  it('resets validation error and saved indicators cleanly when switching source tabs', async () => {
    const { wrapper } = await mountSources([
      makePixivSource({ min_interval: 2 }),
      makeEsjSource({ base_url: 'https://www.esjzone.cc' }),
    ])

    const intervalInput = wrapper.get('[data-testid="source-input-min_interval"]')
    await intervalInput.trigger('focus')
    await intervalInput.setValue('999')
    await intervalInput.trigger('blur')
    await flushPromises()
    expect(intervalInput.classes()).toContain('border-red-500')

    // Switch to ESJ tab, then back to Pixiv tab -> old validation error is gone
    await switchSourceTab(wrapper, 'esj')
    expect(wrapper.find('[data-testid="source-input-base_url"]').exists()).toBe(true)

    await switchSourceTab(wrapper, 'pixiv')
    const restoredInput = wrapper.get('[data-testid="source-input-min_interval"]')
    expect(restoredInput.classes()).not.toContain('border-red-500')
    expect((restoredInput.element as HTMLInputElement).value).toBe('2')

    wrapper.unmount()
  })
})
