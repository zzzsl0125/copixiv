<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useDebounceFn } from '@vueuse/core'
import { Download, Plus, Search, X } from '@lucide/vue'
import { getApiErrorMessage, isAbortError, novelApi } from '../../api'
import { useSources, useToast } from '../../composables'
import FormField from '../ui/FormField.vue'

export interface EntityOption {
  id: number
  name: string
  source: string
  sourceKey: string
  novelCount: number
}

const props = withDefaults(
  defineProps<{
    kind: 'author' | 'series'
    modelValue: number | null
    initialName?: string | null
    label: string
    placeholder?: string
    disabled?: boolean
    allowUnlink?: boolean
    unlinked?: boolean
    unlinkLabel?: string
    emptyNote?: string
    unlinkNote?: string
    inputTestId?: string
    unlinkTestId?: string
  }>(),
  {
    initialName: null,
    placeholder: '搜索名称、ID 或外部键…',
    disabled: false,
    allowUnlink: false,
    unlinked: false,
    unlinkLabel: '解除关联',
    emptyNote: '',
    unlinkNote: '',
    inputTestId: undefined,
    unlinkTestId: undefined,
  },
)

const emit = defineEmits<{
  'update:modelValue': [value: number | null]
  'update:unlinked': [value: boolean]
  'selected-name': [name: string | null]
}>()

const toast = useToast()
const { getSource } = useSources()
const entityLabel = computed(() => (props.kind === 'author' ? '作者' : '系列'))
const canImportPixiv = computed(() => {
  const pixiv = getSource('pixiv')
  return Boolean(pixiv?.enabled && pixiv.manifest.capabilities?.includes('lookup_entity'))
})

const queryText = ref('')
const selectedLabel = ref<string | null>(null)
const options = ref<EntityOption[]>([])
const dropdownOpen = ref(false)
const searching = ref(false)
const actionBusy = ref(false)
let abortCtrl: AbortController | null = null

const isDisabled = computed(() => props.disabled || (props.allowUnlink && props.unlinked))

watch(
  () => [props.modelValue, props.initialName] as const,
  ([id, name]) => {
    if (id != null) {
      selectedLabel.value = name ? `${name} (#${id})` : `#${id}`
      queryText.value = ''
    } else {
      selectedLabel.value = null
    }
  },
  { immediate: true },
)

async function runSearch(raw: string): Promise<void> {
  const q = raw.trim()
  abortCtrl?.abort()
  if (!q) {
    options.value = []
    searching.value = false
    return
  }
  const ctrl = new AbortController()
  abortCtrl = ctrl
  searching.value = true
  try {
    if (props.kind === 'author') {
      const items = await novelApi.searchAuthors(q, { limit: 15, signal: ctrl.signal })
      options.value = items.map((i) => ({
        id: i.author_id,
        name: i.author_name || `作者 #${i.author_id}`,
        source: i.source,
        sourceKey: i.source_key,
        novelCount: i.novel_count,
      }))
    } else {
      const items = await novelApi.searchSeries(q, { limit: 15, signal: ctrl.signal })
      options.value = items.map((i) => ({
        id: i.series_id,
        name: i.series_name || `系列 #${i.series_id}`,
        source: i.source,
        sourceKey: i.source_key,
        novelCount: i.novel_count,
      }))
    }
  } catch (err: unknown) {
    if (!isAbortError(err)) options.value = []
  } finally {
    if (abortCtrl === ctrl) searching.value = false
  }
}

const debouncedSearch = useDebounceFn((q: string) => void runSearch(q), 200)

function handleInput(val: string): void {
  queryText.value = val
  dropdownOpen.value = true
  if (val.trim()) {
    void debouncedSearch(val)
  } else {
    options.value = []
  }
}

function selectOption(opt: EntityOption): void {
  selectedLabel.value = `${opt.name} (#${opt.id})`
  queryText.value = ''
  options.value = []
  dropdownOpen.value = false
  emit('update:modelValue', opt.id)
  emit('selected-name', opt.name)
}

function clearSelection(): void {
  selectedLabel.value = null
  queryText.value = ''
  options.value = []
  emit('update:modelValue', null)
  emit('selected-name', null)
}

const trimmedQuery = computed(() => queryText.value.trim())
const isPositiveIntQuery = computed(() => /^[1-9]\d*$/.test(trimmedQuery.value))

async function handleCreateLocal(): Promise<void> {
  if (!trimmedQuery.value || actionBusy.value) return
  actionBusy.value = true
  try {
    if (props.kind === 'author') {
      const created = await novelApi.createLocalAuthor(trimmedQuery.value)
      selectOption({
        id: created.author_id,
        name: created.author_name || trimmedQuery.value,
        source: created.source,
        sourceKey: created.source_key,
        novelCount: created.novel_count,
      })
    } else {
      const created = await novelApi.createLocalSeries(trimmedQuery.value)
      selectOption({
        id: created.series_id,
        name: created.series_name || trimmedQuery.value,
        source: created.source,
        sourceKey: created.source_key,
        novelCount: created.novel_count,
      })
    }
    toast.success(`已创建本地${entityLabel.value}`)
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, `创建本地${entityLabel.value}失败`))
  } finally {
    actionBusy.value = false
  }
}

async function handleImportPixiv(): Promise<void> {
  if (!canImportPixiv.value || !isPositiveIntQuery.value || actionBusy.value) return
  const extId = Number(trimmedQuery.value)
  actionBusy.value = true
  try {
    if (props.kind === 'author') {
      const imported = await novelApi.importPixivAuthor(extId)
      selectOption({
        id: imported.author_id,
        name: imported.author_name || `Pixiv #${extId}`,
        source: imported.source,
        sourceKey: imported.source_key,
        novelCount: imported.novel_count,
      })
    } else {
      const imported = await novelApi.importPixivSeries(extId)
      selectOption({
        id: imported.series_id,
        name: imported.series_name || `Pixiv 系列 #${extId}`,
        source: imported.source,
        sourceKey: imported.source_key,
        novelCount: imported.novel_count,
      })
    }
    toast.success(`已导入 Pixiv ${entityLabel.value}`)
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, `导入 Pixiv ${entityLabel.value}失败`))
  } finally {
    actionBusy.value = false
  }
}

function handleBlur(): void {
  window.setTimeout(() => {
    dropdownOpen.value = false
  }, 150)
}

onBeforeUnmount(() => abortCtrl?.abort())
</script>

<template>
  <FormField :label="label" class="relative">
    <template #default="{ id }">
      <div class="mt-1 space-y-1.5">
        <div
          v-if="selectedLabel && !isDisabled"
          class="flex items-center justify-between gap-2 px-3 py-2 text-sm bg-blue-50 border border-blue-200 rounded-md text-blue-900"
        >
          <span class="truncate">{{ selectedLabel }}</span>
          <button
            type="button"
            class="text-blue-600 hover:text-blue-900 shrink-0 cursor-pointer"
            :aria-label="`清除已选${entityLabel}`"
            @click="clearSelection"
          >
            <X class="w-4 h-4" />
          </button>
        </div>

        <div v-else class="relative">
          <Search class="w-4 h-4 text-gray-400 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
          <input
            :id="id"
            :value="queryText"
            type="text"
            autocomplete="off"
            :disabled="isDisabled"
            :placeholder="placeholder"
            :data-testid="inputTestId"
            class="block w-full pl-8 pr-3 py-2 border border-gray-300 rounded-md shadow-sm text-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 disabled:bg-gray-100 disabled:text-gray-500 disabled:cursor-not-allowed"
            @focus="dropdownOpen = true"
            @blur="handleBlur"
            @input="handleInput(($event.target as HTMLInputElement).value)"
            @keydown.esc.prevent="dropdownOpen = false"
          />

          <div
            v-if="dropdownOpen && !isDisabled && trimmedQuery"
            class="absolute z-30 mt-1 w-full bg-white border border-gray-200 rounded-md shadow-lg max-h-60 overflow-y-auto text-xs"
          >
            <div v-if="searching" class="px-3 py-2 text-gray-400">搜索中…</div>
            <template v-else>
              <button
                v-for="opt in options"
                :key="opt.id"
                type="button"
                class="w-full text-left px-3 py-2 hover:bg-blue-50 flex items-center justify-between gap-2 cursor-pointer"
                @mousedown.prevent="selectOption(opt)"
              >
                <span class="truncate font-medium text-gray-900">{{ opt.name }}</span>
                <span class="shrink-0 text-gray-500 font-mono">
                  {{ opt.source }}:{{ opt.sourceKey || opt.id }} · {{ opt.novelCount }}篇
                </span>
              </button>
              <div v-if="options.length === 0" class="px-3 py-2 text-gray-400">
                未找到匹配的本地记录
              </div>
              <div class="border-t border-gray-100 p-1.5 flex flex-col gap-1 bg-gray-50">
                <button
                  type="button"
                  :disabled="actionBusy"
                  class="w-full inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded text-blue-700 hover:bg-blue-100 font-medium cursor-pointer disabled:opacity-50"
                  @mousedown.prevent="void handleCreateLocal()"
                >
                  <Plus class="w-3.5 h-3.5" /> 新建本地{{ entityLabel }}「{{ trimmedQuery }}」
                </button>
                <button
                  v-if="isPositiveIntQuery && canImportPixiv"
                  type="button"
                  :disabled="actionBusy"
                  class="w-full inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded text-indigo-700 hover:bg-indigo-100 font-medium cursor-pointer disabled:opacity-50"
                  @mousedown.prevent="void handleImportPixiv()"
                >
                  <Download class="w-3.5 h-3.5" /> 导入 Pixiv {{ kind === 'author' ? 'UID' : '系列' }} {{ trimmedQuery }}
                </button>
              </div>
            </template>
          </div>
        </div>

        <label v-if="allowUnlink && !disabled" class="inline-flex items-center gap-1.5 text-xs text-gray-600 cursor-pointer">
          <input
            type="checkbox"
            :checked="unlinked"
            :data-testid="unlinkTestId"
            class="rounded border-gray-300 text-blue-600 focus:ring-blue-500"
            @change="emit('update:unlinked', ($event.target as HTMLInputElement).checked)"
          />
          <span>{{ unlinkLabel }}</span>
        </label>

        <p v-if="allowUnlink && unlinked && unlinkNote" class="text-xs text-amber-700">{{ unlinkNote }}</p>
        <p v-else-if="modelValue == null && emptyNote" class="text-xs text-gray-400">{{ emptyNote }}</p>
      </div>
    </template>
  </FormField>
</template>
