<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RotateCcw, Save, SlidersHorizontal } from '@lucide/vue'
import { getApiErrorMessage } from '../../api'
import type { BrowseOrderBy } from '../../config'
import { useToast } from '../../composables'
import {
  formatLikeTiersInput,
  formatTextTiersInput,
  formatTierLabel,
  parseLikeTiersInput,
  parseTextTiersInput,
  resolveLikeTiers,
  resolveTextTiers,
} from '../../lib/filterTiers'
import { INPUT_CLS } from '../../lib/ui'
import type { SystemConfig, SystemConfigUpdate } from '../../types'
import AppSwitch from '../ui/AppSwitch.vue'
import SettingCard from '../ui/SettingCard.vue'
import SettingRow from '../ui/SettingRow.vue'

const props = defineProps<{
  config: SystemConfig
  save: (patch: SystemConfigUpdate) => Promise<SystemConfig>
}>()

const toast = useToast()
const inputCls = INPUT_CLS

const excludeBlocked = ref(true)
const defaultOrderBy = ref<BrowseOrderBy>('random')
const likeTiersText = ref('')
const textTiersText = ref('')
const defaultPageSize = ref(30)
const searchHistoryLimit = ref(50)

const togglingBlocked = ref(false)
const saving = ref(false)
const formError = ref('')

function syncFormFields() {
  defaultOrderBy.value = props.config.default_order_by
  likeTiersText.value = formatLikeTiersInput(
    resolveLikeTiers(props.config),
    props.config.default_min_like,
  )
  textTiersText.value = formatTextTiersInput(
    resolveTextTiers(props.config),
    props.config.default_min_text,
  )
  defaultPageSize.value = props.config.default_page_size
  searchHistoryLimit.value = props.config.search_history_limit
  formError.value = ''
}

function syncFromProps() {
  excludeBlocked.value = props.config.exclude_blocked_tag_novels
  syncFormFields()
}

// Keep the instant-effect switch and buffered form fields synced independently
// so toggling exclude_blocked_tag_novels (or saving another card) never wipes unsaved edits.
watch(
  () => props.config.exclude_blocked_tag_novels,
  (next) => {
    excludeBlocked.value = next
  },
  { immediate: true },
)

watch(
  [
    () => props.config.default_order_by,
    () => JSON.stringify(resolveLikeTiers(props.config)),
    () => props.config.default_min_like,
    () => JSON.stringify(resolveTextTiers(props.config)),
    () => props.config.default_min_text,
    () => props.config.default_page_size,
    () => props.config.search_history_limit,
  ],
  syncFormFields,
  { immediate: true },
)

const likeTiersPreview = computed(() => {
  const parsed = parseLikeTiersInput(likeTiersText.value)
  if (typeof parsed !== 'string') return parsed
  return {
    tiers: [...resolveLikeTiers(props.config)],
    defaultValue: props.config.default_min_like,
  }
})

async function handleToggleExcludeBlocked(next: boolean) {
  if (togglingBlocked.value) return
  const prev = excludeBlocked.value
  excludeBlocked.value = next
  togglingBlocked.value = true
  try {
    await props.save({ exclude_blocked_tag_novels: next })
    toast.success(next ? '已开启厌恶标签排除' : '已关闭厌恶标签排除')
  } catch (err: unknown) {
    excludeBlocked.value = prev
    toast.error(getApiErrorMessage(err, '切换排除开关失败'))
  } finally {
    togglingBlocked.value = false
  }
}

async function handleSave() {
  if (saving.value) return
  formError.value = ''
  const parsedLike = parseLikeTiersInput(likeTiersText.value)
  if (typeof parsedLike === 'string') {
    formError.value = parsedLike
    return
  }
  const parsedText = parseTextTiersInput(textTiersText.value)
  if (typeof parsedText === 'string') {
    formError.value = parsedText
    return
  }
  const pageSize = Number(defaultPageSize.value)
  if (!Number.isInteger(pageSize) || pageSize < 10 || pageSize > 100) {
    formError.value = '每页加载数量必须在 10 ~ 100 之间'
    return
  }
  const historyLimit = Number(searchHistoryLimit.value)
  if (!Number.isInteger(historyLimit) || historyLimit < 10 || historyLimit > 200) {
    formError.value = '搜索历史保留条数必须在 10 ~ 200 之间'
    return
  }

  saving.value = true
  try {
    await props.save({
      default_order_by: defaultOrderBy.value,
      like_filter_tiers: parsedLike.tiers,
      default_min_like: parsedLike.defaultValue,
      text_filter_tiers: parsedText.tiers,
      default_min_text: parsedText.defaultValue,
      default_page_size: pageSize,
      search_history_limit: historyLimit,
    })
    toast.success('浏览偏好已保存')
  } catch (err: unknown) {
    formError.value = getApiErrorMessage(err, '保存浏览偏好失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <SettingCard title="浏览偏好" data-testid="settings-preferences-card">
    <template #icon>
      <SlidersHorizontal class="w-4 h-4 text-emerald-600" />
    </template>
    <template #actions>
      <div class="flex items-center gap-2">
        <button
          type="button"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-gray-300 bg-white text-xs font-medium text-gray-600 hover:bg-gray-50 cursor-pointer"
          :disabled="saving"
          @click="syncFromProps"
        >
          <RotateCcw class="w-3.5 h-3.5" /> 重置
        </button>
        <button
          type="button"
          data-testid="save-preferences-btn"
          class="inline-flex items-center gap-1 px-3 py-1 rounded-md bg-blue-600 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50 cursor-pointer"
          :disabled="saving"
          @click="void handleSave()"
        >
          <Save class="w-3.5 h-3.5" /> {{ saving ? '保存中…' : '保存' }}
        </button>
      </div>
    </template>

    <p v-if="formError" class="mb-3 text-xs text-red-600 bg-red-50 border border-red-200 rounded px-3 py-2">
      {{ formError }}
    </p>

    <div class="divide-y divide-gray-100">
      <SettingRow
        label="排除厌恶标签小说"
        layout="switch"
        help="即时生效：在「随机发现」与搜索结果中隐藏含厌恶标签的作品（个人书架不受影响）"
      >
        <AppSwitch
          :model-value="excludeBlocked"
          :disabled="togglingBlocked"
          data-testid="switch-exclude-blocked"
          aria-label="排除厌恶标签小说"
          @update:model-value="void handleToggleExcludeBlocked($event)"
        />
      </SettingRow>

      <SettingRow label="随机发现默认排序" for-id="setting-default-order-by">
        <select
          id="setting-default-order-by"
          v-model="defaultOrderBy"
          data-testid="select-default-order-by"
          :class="`${inputCls} bg-white sm:max-w-xs sm:ml-auto`"
        >
          <option value="random">随机排序</option>
          <option value="like">按点赞降序</option>
          <option value="create_time">按发布时间降序</option>
        </select>
      </SettingRow>

      <SettingRow label="点赞档位" for-id="setting-like-filter-tiers" layout="top" help="格式：*500:#bbf7d0, 2500:#fef08a, 5000:#fecaca（* 表示默认档）">
        <div class="flex-1 min-w-0 space-y-1.5">
          <input
            id="setting-like-filter-tiers"
            v-model="likeTiersText"
            type="text"
            data-testid="input-like-filter-tiers"
            :class="`${inputCls} font-mono text-xs`"
          />
          <div v-if="likeTiersPreview.tiers.length > 0" class="flex flex-wrap items-center gap-1.5">
            <span
              v-for="tier in likeTiersPreview.tiers"
              :key="tier.value"
              class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded border bg-white text-[11px] font-medium tabular-nums"
              :class="tier.value === likeTiersPreview.defaultValue ? 'border-gray-400 text-gray-900' : 'border-gray-200 text-gray-700'"
            >
              <span class="w-3 h-3 rounded-xs border border-black/10 shrink-0" :style="{ backgroundColor: tier.color }" />
              <span>{{ formatTierLabel(tier.value) }} ({{ tier.color }})</span>
              <span v-if="tier.value === likeTiersPreview.defaultValue" class="text-gray-500">· 默认</span>
            </span>
          </div>
        </div>
      </SettingRow>

      <SettingRow label="字数档位" for-id="setting-text-filter-tiers" help="逗号分隔 1 ~ 4 个正整数，* 表示默认档">
        <input
          id="setting-text-filter-tiers"
          v-model="textTiersText"
          type="text"
          data-testid="input-text-filter-tiers"
          :class="`${inputCls} font-mono text-xs`"
        />
      </SettingRow>

      <SettingRow label="每页加载数量" for-id="setting-default-page-size" help="取值范围 10 ~ 100">
        <input
          id="setting-default-page-size"
          v-model.number="defaultPageSize"
          type="number"
          min="10"
          max="100"
          data-testid="input-default-page-size"
          :class="`${inputCls} sm:max-w-xs sm:ml-auto`"
        />
      </SettingRow>

      <SettingRow label="搜索历史保留条数" for-id="setting-search-history-limit" help="取值范围 10 ~ 200">
        <input
          id="setting-search-history-limit"
          v-model.number="searchHistoryLimit"
          type="number"
          min="10"
          max="200"
          data-testid="input-search-history-limit"
          :class="`${inputCls} sm:max-w-xs sm:ml-auto`"
        />
      </SettingRow>
    </div>
  </SettingCard>
</template>
