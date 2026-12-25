import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import type {
  NovelListResult,
  SourceFetchResponse,
  SourceItem,
  SourceShelfDef,
} from '../../types'
import { queryKeys } from '../../api'

const mocks = vi.hoisted(() => ({
  fetchRefs: vi.fn<() => Promise<SourceFetchResponse>>(),
  listSources: vi.fn<() => Promise<SourceItem[]>>(),
  getNovels: vi.fn<() => Promise<NovelListResult>>(),
  getTagPreferences: vi.fn(),
  getSystemConfig: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  toastInfo: vi.fn(),
}))

vi.mock('../../api/sources', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/sources')>()
  return {
    ...actual,
    sourceApi: {
      ...actual.sourceApi,
      list: mocks.listSources,
      fetchRefs: mocks.fetchRefs,
    },
  }
})

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    sourceApi: {
      ...actual.sourceApi,
      list: mocks.listSources,
      fetchRefs: mocks.fetchRefs,
    },
    novelApi: {
      ...actual.novelApi,
      getNovels: mocks.getNovels,
    },
    tagPreferenceApi: {
      ...actual.tagPreferenceApi,
      getTagPreferences: mocks.getTagPreferences,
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
    useToast: () => ({
      show: vi.fn(),
      success: mocks.toastSuccess,
      error: mocks.toastError,
      info: mocks.toastInfo,
      warning: vi.fn(),
    }),
  }
})

import {
  hasSourceSettingsCard,
  useNovelShellState,
  useProvideNovelShellState,
} from '../../composables'
import Novels from '../../views/Novels.vue'
import Sidebar from '../Sidebar.vue'
import NovelModalsHost from '../features/NovelModalsHost.vue'
import SourceSettingsCard from '../features/SourceSettingsCard.vue'
import SourceShelfBar from '../features/SourceShelfBar.vue'

function makeShelf(
  source: string,
  label: string,
  overrides: Partial<SourceShelfDef> = {},
): SourceShelfDef {
  return {
    source,
    label,
    icon: source === 'local' ? 'hard-drive' : 'book-marked',
    intake_action: 'none',
    intake_placeholder: '',
    intake_button_text: '',
    ...overrides,
  }
}

function makeSource(
  source: string,
  overrides: {
    enabled?: boolean
    display_name?: string
    capabilities?: string[]
    allow_proxy_config?: boolean
    config?: Record<string, unknown>
    shelf?: SourceShelfDef | null
  } = {},
): SourceItem {
  return {
    source,
    enabled: overrides.enabled ?? true,
    config: overrides.config ?? {},
    credential_count: 0,
    valid_credential_count: 0,
    manifest: {
      source,
      display_name: overrides.display_name ?? source.toUpperCase(),
      badge_label: source === 'pixiv' ? '' : source.toUpperCase(),
      badge_class: '',
      allow_proxy_config: overrides.allow_proxy_config ?? false,
      enabled_by_default: true,
      capabilities: overrides.capabilities ?? [],
      editable_fields: [],
      credential_kinds: [],
      shelf: overrides.shelf ?? null,
    },
  }
}

const LOCAL_SOURCE = makeSource('local', {
  display_name: '本地上传',
  capabilities: ['file_upload'],
  shelf: makeShelf('local', '本地', {
    intake_action: 'file_upload',
    intake_button_text: '上传本地书',
  }),
})

const ESJ_SOURCE = makeSource('esj', {
  display_name: 'ESJZone',
  capabilities: ['fetch_by_ref'],
  allow_proxy_config: true,
  shelf: makeShelf('esj', 'ESJ', {
    intake_action: 'ref_fetch',
    intake_placeholder: '粘贴 ESJ URL 或 ID',
    intake_button_text: '抓取',
  }),
})

const PASSIVE_SOURCE = makeSource('passive', {
  display_name: '只读书源',
  shelf: makeShelf('passive', '只读', {
    intake_action: 'none',
  }),
})

function createTestRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/sources', component: { template: '<div />' } },
      { path: '/tasks', component: { template: '<div />' } },
      { path: '/tag-management', component: { template: '<div />' } },
      { path: '/settings', component: { template: '<div />' } },
      { path: '/failed-novels', component: { template: '<div />' } },
    ],
  })
}

async function mountWithShell<T extends object>(
  component: T,
  options: {
    url?: string
    sources?: SourceItem[]
    props?: Record<string, unknown>
    stubs?: Record<string, boolean>
  } = {},
) {
  mocks.listSources.mockResolvedValue(options.sources ?? [])
  mocks.getNovels.mockResolvedValue({ novels: [], cursor: null, has_excluded: false })
  mocks.getTagPreferences.mockResolvedValue([])
  mocks.getSystemConfig.mockResolvedValue({
    default_min_like: 500,
    default_min_text: 3000,
    default_order_by: 'random',
    default_page_size: 30,
  })

  const router = createTestRouter()
  await router.push(options.url ?? '/')
  await router.isReady()

  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })

  let shell!: ReturnType<typeof useNovelShellState>
  const Host = defineComponent({
    setup() {
      shell = useProvideNovelShellState()
      return () => h(component as never, options.props)
    },
  })

  const wrapper = mount(Host, {
    global: {
      plugins: [router, [VueQueryPlugin, { queryClient }]],
      stubs: {
        teleport: true,
        ...options.stubs,
      },
    },
  })

  await flushPromises()
  return { wrapper, router, queryClient, shell }
}

describe('SourceShelfBar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('emits upload for file_upload intake action', async () => {
    const wrapper = mount(SourceShelfBar, {
      props: {
        source: 'local',
        displayName: '本地上传',
        shelf: LOCAL_SOURCE.manifest.shelf!,
      },
    })

    const btn = wrapper.get('[data-testid="shelf-bar-upload"]')
    expect(btn.text()).toContain('上传本地书')
    await btn.trigger('click')
    expect(wrapper.emitted('upload')).toHaveLength(1)
    wrapper.unmount()
  })

  it('parses multi-ref input and calls sourceApi.fetchRefs for ref_fetch intake action', async () => {
    mocks.fetchRefs.mockResolvedValue({
      task_id: 42,
      source: 'esj',
      ref_count: 3,
    })

    const wrapper = mount(SourceShelfBar, {
      props: {
        source: 'esj',
        displayName: 'ESJZone',
        shelf: ESJ_SOURCE.manifest.shelf!,
      },
    })

    const submit = wrapper.get('[data-testid="shelf-bar-ref-submit"]')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)

    const input = wrapper.get('[data-testid="shelf-bar-ref-input"]')
    await input.setValue('https://www.esjzone.cc/detail/1.html, 2，3\n')
    expect((submit.element as HTMLButtonElement).disabled).toBe(false)
    expect(submit.text()).toContain('(3)')

    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(mocks.fetchRefs).toHaveBeenCalledWith({
      source: 'esj',
      refs: ['https://www.esjzone.cc/detail/1.html', '2', '3'],
    })
    expect(mocks.toastSuccess).toHaveBeenCalledWith('已提交 ESJ 抓取任务 #42（共 3 条）')
    expect(wrapper.emitted('fetched')).toEqual([
      [{ task_id: 42, source: 'esj', ref_count: 3 }],
    ])
    expect((input.element as HTMLTextAreaElement).value).toBe('')
    wrapper.unmount()
  })
})

describe('Novels view source intake integration', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal('scrollTo', vi.fn())
  })

  it('renders SourceShelfBar only when source filter matches an intake shelf and wires UploadModal', async () => {
    const sources = [LOCAL_SOURCE, ESJ_SOURCE, PASSIVE_SOURCE]
    const { wrapper, router, queryClient, shell } = await mountWithShell(Novels, {
      url: '/',
      sources,
      stubs: {
        NovelModalsHost: true,
        AliasSuggestModal: true,
      },
    })

    expect(wrapper.find('[data-testid="source-shelf-bar"]').exists()).toBe(false)

    // Passive shelf with intake_action === 'none' does not render SourceShelfBar
    await router.push('/?source=passive')
    await flushPromises()
    expect(wrapper.find('[data-testid="source-shelf-bar"]').exists()).toBe(false)

    // Active local shelf renders SourceShelfBar and opens UploadModal
    await router.push('/?source=local')
    await flushPromises()
    expect(wrapper.find('[data-testid="source-shelf-bar"]').exists()).toBe(true)

    const host = wrapper.findComponent(NovelModalsHost)
    expect(host.props('uploadOpen')).toBe(false)

    await wrapper.get('[data-testid="shelf-bar-upload"]').trigger('click')
    await flushPromises()
    expect(shell.uploadModalOpen.value).toBe(true)
    expect(host.props('uploadOpen')).toBe(true)

    // Close upload resets shell state
    host.vm.$emit('close-upload')
    await flushPromises()
    expect(shell.uploadModalOpen.value).toBe(false)
    expect(host.props('uploadOpen')).toBe(false)

    // Uploaded event invalidates novels and shows summary toast
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')
    host.vm.$emit('uploaded', { created: 2, duplicate: 1, failed: 0 })
    await flushPromises()
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: queryKeys.novelsAll() })
    expect(mocks.toastSuccess).toHaveBeenCalledWith('上传完成：新增 2 本，重复 1 本')

    // Zero created/duplicate skips toast & invalidation
    invalidateSpy.mockClear()
    mocks.toastSuccess.mockClear()
    host.vm.$emit('uploaded', { created: 0, duplicate: 0, failed: 1 })
    await flushPromises()
    expect(invalidateSpy).not.toHaveBeenCalled()
    expect(mocks.toastSuccess).not.toHaveBeenCalled()

    // Hides SourceShelfBar in batch mode
    shell.enterBatchMode()
    await flushPromises()
    expect(wrapper.find('[data-testid="source-shelf-bar"]').exists()).toBe(false)

    wrapper.unmount()
  })
})

describe('Sidebar upload local entry', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('hides nav-upload-local when no local/file_upload source is enabled', async () => {
    const { wrapper } = await mountWithShell(Sidebar, {
      url: '/',
      sources: [ESJ_SOURCE],
      props: { isOpen: true },
    })
    expect(wrapper.find('[data-testid="nav-upload-local"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows nav-upload-local when local or file_upload source is enabled, navigates home, and opens upload modal', async () => {
    const { wrapper, router, shell } = await mountWithShell(Sidebar, {
      url: '/settings',
      sources: [ESJ_SOURCE, LOCAL_SOURCE],
      props: { isOpen: true },
    })

    const btn = wrapper.get('[data-testid="nav-upload-local"]')
    expect(btn.text()).toContain('上传本地书')

    await btn.trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.path).toBe('/')
    expect(shell.uploadModalOpen.value).toBe(true)
    expect(wrapper.findComponent(Sidebar).emitted('close')).toHaveLength(1)

    wrapper.unmount()
  })
})

describe('hasSourceSettingsCard & SourceSettingsCard validation', () => {
  it('matches built-in source keys or sources allowing proxy config', () => {
    expect(hasSourceSettingsCard(makeSource('pixiv'))).toBe(true)
    expect(hasSourceSettingsCard(makeSource('esj'))).toBe(true)
    expect(hasSourceSettingsCard(makeSource('local'))).toBe(true)
    expect(hasSourceSettingsCard(makeSource('custom', { allow_proxy_config: true }))).toBe(true)
    expect(hasSourceSettingsCard(makeSource('custom', { allow_proxy_config: false }))).toBe(false)
  })

  it('documents chapter_passwords key patterns and validates empty base_url and duplicate keys', async () => {
    const saveConfig = vi.fn()
    const wrapper = mount(SourceSettingsCard, {
      props: {
        source: makeSource('esj', {
          allow_proxy_config: true,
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
        }),
        globalProxySummary: '未设置',
        saveConfig,
      },
      global: { stubs: { 'router-link': true } },
    })

    expect(wrapper.text()).toContain('键格式为 book_id/chapter_id、book_id/* 或 *')

    // Rejects blank base_url
    await wrapper.get('[data-testid="source-input-base_url"]').setValue('   ')
    await wrapper.get('[data-testid="save-source-config-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('站点域名不能为空')
    expect(saveConfig).not.toHaveBeenCalled()

    // Rejects duplicate chapter_passwords keys
    await wrapper.get('[data-testid="source-input-base_url"]').setValue('https://www.esjzone.cc')
    await wrapper.get('[data-testid="source-kv-add-chapter_passwords"]').trigger('click')
    await wrapper.get('[data-testid="source-kv-add-chapter_passwords"]').trigger('click')
    await wrapper.get('[data-testid="source-kv-key-chapter_passwords-0"]').setValue('123/*')
    await wrapper.get('[data-testid="source-kv-val-chapter_passwords-0"]').setValue('pw1')
    await wrapper.get('[data-testid="source-kv-key-chapter_passwords-1"]').setValue('123/*')
    await wrapper.get('[data-testid="source-kv-val-chapter_passwords-1"]').setValue('pw2')
    await wrapper.get('[data-testid="save-source-config-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('章节密码表中存在重复键名：123/*')
    expect(saveConfig).not.toHaveBeenCalled()

    wrapper.unmount()
  })
})
