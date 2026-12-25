import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  uploadFiles: vi.fn(),
  listTags: vi.fn(),
  toastSuccess: vi.fn(),
  toastInfo: vi.fn(),
  toastWarning: vi.fn(),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    libraryApi: {
      ...actual.libraryApi,
      uploadFiles: mocks.uploadFiles,
    },
    tagsApi: {
      ...actual.tagsApi,
      listTags: mocks.listTags,
    },
  }
})

vi.mock('../../composables', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../composables')>()
  return {
    ...actual,
    useToast: () => ({
      success: mocks.toastSuccess,
      info: mocks.toastInfo,
      warning: mocks.toastWarning,
      error: vi.fn(),
    }),
    useSources: () => ({
      getSource: () => undefined,
    }),
  }
})

import UploadModal from '../features/UploadModal.vue'

function attachFiles(inputEl: HTMLInputElement, files: File[]) {
  Object.defineProperty(inputEl, 'files', {
    value: files,
    configurable: true,
  })
}

describe('UploadModal preset tags', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.listTags.mockResolvedValue({ items: [], total: 0 })
    mocks.uploadFiles.mockResolvedValue({
      created: 1,
      duplicate: 0,
      failed: 0,
      results: [{ filename: 'book.txt', status: 'created', title: 'Book', novel_id: 1 }],
    })
  })

  it('sends preset tags to libraryApi.uploadFiles, preserves them on upload-more, and resets on modal reopen', async () => {
    const wrapper = mount(UploadModal, {
      props: { isOpen: true },
      global: { stubs: { teleport: true } },
    })

    // Open preset tags section and add two tags
    await wrapper.get('[data-testid="upload-preset-tags-toggle"]').trigger('click')
    await nextTick()
    const tagInput = wrapper.get('[data-testid="upload-preset-tags-input"]')
    await tagInput.setValue('sci-fi sf, original')
    await tagInput.trigger('keydown', { key: 'Enter' })
    await nextTick()

    expect(wrapper.get('[data-testid="upload-preset-tags"]').text()).toContain('sci-fi sf')
    expect(wrapper.get('[data-testid="upload-preset-tags"]').text()).toContain('original')

    // Pick a file and submit upload
    const fileInput = wrapper.get('[data-testid="upload-file-input"]')
    const file = new File(['hello'], 'book.txt', { type: 'text/plain' })
    attachFiles(fileInput.element as HTMLInputElement, [file])
    await fileInput.trigger('change')
    await nextTick()

    await wrapper.get('[data-testid="base-modal"] form').trigger('submit')
    await flushPromises()

    expect(mocks.uploadFiles).toHaveBeenCalledWith(
      [file],
      expect.any(Function),
      null,
      ['sci-fi sf', 'original'],
    )

    // Clicking "继续上传其他文件" preserves preset tags
    await wrapper.get('[data-testid="upload-more"]').trigger('click')
    await nextTick()
    expect(wrapper.get('[data-testid="upload-preset-tags"]').text()).toContain('sci-fi sf')

    // Reopening the modal resets preset tags cleanly
    await wrapper.setProps({ isOpen: false })
    await wrapper.setProps({ isOpen: true })
    await nextTick()
    expect(wrapper.get('[data-testid="upload-preset-tags-toggle"]').text()).toContain('+ 预设标签')
    wrapper.unmount()
  })
})
