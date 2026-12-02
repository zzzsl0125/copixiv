<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { Plus, SlidersHorizontal, Trash2 } from '@lucide/vue'
import {
  blurOnEnter,
  parseNumericDraft,
  settingInputClass,
  useAutoSaveFields,
  useToast,
} from '../../composables'
import type { SettingFieldSpec, SourceItem } from '../../types'
import AppSwitch from '../ui/AppSwitch.vue'
import SettingCard from '../ui/SettingCard.vue'
import SettingRow from '../ui/SettingRow.vue'

interface KeyValueRow {
  rowId: number
  key: string
  value: string
}

const props = defineProps<{
  source: SourceItem
  globalProxySummary: string
  saveConfig: (source: string, configPatch: Record<string, unknown>) => Promise<SourceItem>
}>()

const toast = useToast()

const {
  savingFields,
  savedFields,
  fieldErrors,
  setError,
  clearError,
  onFocus,
  onBlurFocus,
  isFieldLocked,
  resetAllState,
  runSave,
} = useAutoSaveFields<string>({ toast })

let nextKvRowId = 1
const configDraft = ref<Record<string, unknown>>({})
const kvRowsByField = ref<Record<string, KeyValueRow[]>>({})

const settingsSchema = computed<SettingFieldSpec[]>(
  () => props.source.manifest.settings_schema ?? [],
)

function fieldInputId(key: string): string {
  return `source-setting-${props.source.source}-${key}`
}

function serverValueFor(field: SettingFieldSpec, item: SourceItem): unknown {
  return field.key in item.config ? item.config[field.key] : field.default
}

function buildKvRows(rawVal: unknown): KeyValueRow[] {
  const record =
    rawVal && typeof rawVal === 'object' && !Array.isArray(rawVal)
      ? (rawVal as Record<string, unknown>)
      : {}
  return Object.entries(record).map(([k, v]) => ({
    rowId: nextKvRowId++,
    key: k,
    value: typeof v === 'string' ? v : String(v ?? ''),
  }))
}

function syncSingleFieldDraft(field: SettingFieldSpec, item: SourceItem): void {
  const rawVal = serverValueFor(field, item)
  if (field.field_type === 'key_value') {
    const rows = buildKvRows(rawVal)
    kvRowsByField.value = { ...kvRowsByField.value, [field.key]: rows }
    configDraft.value = {
      ...configDraft.value,
      [field.key]: Object.fromEntries(rows.map((r) => [r.key, r.value])),
    }
  } else if (field.field_type === 'boolean') {
    configDraft.value = { ...configDraft.value, [field.key]: Boolean(rawVal) }
  } else if (field.field_type === 'number') {
    configDraft.value = {
      ...configDraft.value,
      [field.key]: typeof rawVal === 'number' ? rawVal : (rawVal ?? ''),
    }
  } else {
    configDraft.value = {
      ...configDraft.value,
      [field.key]: typeof rawVal === 'string' ? rawVal : String(rawVal ?? ''),
    }
  }
}

function syncAllDraftsFromSource(item: SourceItem): void {
  const nextDraft: Record<string, unknown> = {}
  const nextKvRows: Record<string, KeyValueRow[]> = {}
  const schema = item.manifest.settings_schema ?? []

  for (const field of schema) {
    const rawVal = serverValueFor(field, item)
    if (field.field_type === 'key_value') {
      const rows = buildKvRows(rawVal)
      nextKvRows[field.key] = rows
      nextDraft[field.key] = Object.fromEntries(rows.map((r) => [r.key, r.value]))
    } else if (field.field_type === 'boolean') {
      nextDraft[field.key] = Boolean(rawVal)
    } else if (field.field_type === 'number') {
      nextDraft[field.key] = typeof rawVal === 'number' ? rawVal : (rawVal ?? '')
    } else {
      nextDraft[field.key] = typeof rawVal === 'string' ? rawVal : String(rawVal ?? '')
    }
  }

  configDraft.value = nextDraft
  kvRowsByField.value = nextKvRows
}

const isPendingCustomProxy = computed(
  () =>
    String(configDraft.value.proxy_mode ?? '') === 'custom' &&
    String(props.source.config.proxy_mode ?? '') !== 'custom',
)

watch(
  () => [props.source.source, props.source.config] as const,
  ([nextSource], prev) => {
    const prevSource = prev?.[0]
    if (nextSource !== prevSource) {
      resetAllState()
      syncAllDraftsFromSource(props.source)
      return
    }
    for (const field of settingsSchema.value) {
      if (isFieldLocked(field.key)) continue
      if (field.key === 'proxy_mode' && isPendingCustomProxy.value) continue
      syncSingleFieldDraft(field, props.source)
    }
  },
  { immediate: true, deep: true },
)

function isFieldVisible(field: SettingFieldSpec, draft: Record<string, unknown>): boolean {
  if (!field.visible_when) return true
  return Object.entries(field.visible_when).every(([depKey, expected]) => {
    const actual = draft[depKey]
    return Array.isArray(expected) ? expected.includes(actual) : actual === expected
  })
}

const visibleSettingsFields = computed<SettingFieldSpec[]>(() =>
  settingsSchema.value.filter((field) => isFieldVisible(field, configDraft.value)),
)

const showInheritProxyHint = computed(
  () =>
    settingsSchema.value.some((field) => field.key === 'proxy_mode') &&
    String(configDraft.value.proxy_mode ?? '') === 'inherit',
)

function setConfigValue(key: string, value: unknown): void {
  configDraft.value = { ...configDraft.value, [key]: value }
}

function numberFieldHint(field: SettingFieldSpec): string | undefined {
  const parts: string[] = []
  if (field.description) parts.push(field.description)
  if (field.min_value != null && field.max_value != null) {
    parts.push(`取值范围：${field.min_value} ~ ${field.max_value}`)
  } else if (field.min_value != null) {
    parts.push(`最小值：${field.min_value}`)
  } else if (field.max_value != null) {
    parts.push(`最大值：${field.max_value}`)
  }
  return parts.length > 0 ? parts.join(' · ') : undefined
}

function stringFieldPlaceholder(field: SettingFieldSpec): string {
  if (field.key === 'proxy_url') {
    return isPendingCustomProxy.value
      ? '例如 http://127.0.0.1:7890（填写并移开焦点后生效）'
      : '例如 http://127.0.0.1:7890'
  }
  if (field.key === 'base_url') {
    return String(field.default ?? '') || '例如 https://www.esjzone.cc'
  }
  return ''
}

function stringFieldExtraClass(field: SettingFieldSpec): string {
  const parts = ['sm:max-w-lg sm:ml-auto']
  if (field.key === 'proxy_url' || field.key === 'base_url') {
    parts.push('font-mono')
  }
  if (field.key === 'proxy_url' && isPendingCustomProxy.value && !fieldErrors.proxy_url) {
    parts.push('!border-amber-400')
  }
  return parts.join(' ')
}

async function commitFieldPatch(
  fieldKey: string,
  patch: Record<string, unknown>,
  errorFallback: string,
  syncKeys: string[] = [fieldKey],
): Promise<{ ok: boolean; stale: boolean; data?: SourceItem }> {
  const targetSource = props.source.source
  const res = await runSave(fieldKey, () => props.saveConfig(targetSource, patch), errorFallback)
  if (!res.ok) return { ok: false, stale: res.stale }
  if (!res.stale) {
    for (const key of syncKeys) {
      const spec = settingsSchema.value.find((f) => f.key === key)
      if (spec) syncSingleFieldDraft(spec, res.data)
    }
  }
  return { ok: true, stale: res.stale, data: res.data }
}

function revertFieldAndBlur(field: SettingFieldSpec, event: KeyboardEvent): void {
  clearError(field.key)
  syncSingleFieldDraft(field, props.source)
  if (field.key === 'proxy_url' && isPendingCustomProxy.value) {
    const proxyModeSpec = settingsSchema.value.find((f) => f.key === 'proxy_mode')
    if (proxyModeSpec) syncSingleFieldDraft(proxyModeSpec, props.source)
  }
  onBlurFocus(field.key)
  blurOnEnter(event)
}

async function handleToggleBoolean(field: SettingFieldSpec, next: boolean): Promise<void> {
  if (savingFields[field.key]) return
  const prev = Boolean(configDraft.value[field.key])
  setConfigValue(field.key, next)
  const res = await commitFieldPatch(
    field.key,
    { [field.key]: next },
    `保存${field.label}失败`,
  )
  if (!res.ok && !res.stale) {
    setConfigValue(field.key, prev)
  }
}

async function handleSelectChange(field: SettingFieldSpec, next: string): Promise<void> {
  if (savingFields[field.key]) return
  const prev = String(configDraft.value[field.key] ?? '')

  if (field.key === 'proxy_mode') {
    if (next === 'custom') {
      const existingUrl = String(configDraft.value.proxy_url ?? '').trim()
      if (!existingUrl) {
        clearError('proxy_mode')
        clearError('proxy_url')
        setConfigValue('proxy_mode', 'custom')
        await nextTick()
        document.getElementById(fieldInputId('proxy_url'))?.focus()
        return
      }
      setConfigValue('proxy_mode', 'custom')
      const res = await commitFieldPatch(
        'proxy_mode',
        { proxy_mode: 'custom', proxy_url: existingUrl },
        '保存代理模式失败',
        ['proxy_mode', 'proxy_url'],
      )
      if (!res.ok && !res.stale) {
        setConfigValue('proxy_mode', prev)
      }
      return
    }

    clearError('proxy_url')
    const serverMode = String(serverValueFor(field, props.source) ?? '')
    if (next === serverMode) {
      clearError('proxy_mode')
      setConfigValue('proxy_mode', serverMode)
      return
    }
    setConfigValue('proxy_mode', next)
    const res = await commitFieldPatch('proxy_mode', { proxy_mode: next }, '保存代理模式失败')
    if (!res.ok && !res.stale) {
      setConfigValue('proxy_mode', prev)
    }
    return
  }

  const serverVal = String(serverValueFor(field, props.source) ?? '')
  if (next === serverVal) {
    clearError(field.key)
    setConfigValue(field.key, serverVal)
    return
  }
  setConfigValue(field.key, next)
  const res = await commitFieldPatch(
    field.key,
    { [field.key]: next },
    `保存${field.label}失败`,
  )
  if (!res.ok && !res.stale) {
    setConfigValue(field.key, prev)
  }
}

async function saveNumberFieldOnBlur(field: SettingFieldSpec): Promise<void> {
  onBlurFocus(field.key)
  if (savingFields[field.key]) return
  const raw = configDraft.value[field.key]
  const num = typeof raw === 'number' ? raw : Number(String(raw ?? '').trim())
  if (raw === '' || raw == null || !Number.isFinite(num)) {
    setError(field.key, `${field.label}必须是有效数字`)
    return
  }
  if (field.min_value != null && num < field.min_value) {
    setError(field.key, `${field.label}不能小于 ${field.min_value}`)
    return
  }
  if (field.max_value != null && num > field.max_value) {
    setError(field.key, `${field.label}不能大于 ${field.max_value}`)
    return
  }
  const serverRaw = serverValueFor(field, props.source)
  const serverNum = Number(serverRaw)
  if (Number.isFinite(serverNum) && num === serverNum) {
    clearError(field.key)
    setConfigValue(field.key, serverRaw)
    return
  }
  await commitFieldPatch(field.key, { [field.key]: num }, `保存${field.label}失败`)
}

async function saveStringFieldOnBlur(field: SettingFieldSpec): Promise<void> {
  onBlurFocus(field.key)
  if (savingFields[field.key]) return
  const trimmed = String(configDraft.value[field.key] ?? '').trim()

  if (field.key === 'proxy_url' && String(configDraft.value.proxy_mode ?? '') === 'custom') {
    const serverMode = String(props.source.config.proxy_mode ?? '')
    const serverUrl = String(serverValueFor(field, props.source) ?? '').trim()
    if (!trimmed) {
      if (serverMode === 'custom') {
        setError('proxy_url', '自定义代理模式下必须填写代理地址')
      } else {
        clearError('proxy_url')
      }
      return
    }
    if (trimmed === serverUrl && serverMode === 'custom') {
      clearError('proxy_url')
      setConfigValue('proxy_url', serverValueFor(field, props.source))
      return
    }
    await commitFieldPatch(
      'proxy_url',
      { proxy_mode: 'custom', proxy_url: trimmed },
      '保存自定义代理失败',
      ['proxy_mode', 'proxy_url'],
    )
    return
  }

  const serverRaw = String(serverValueFor(field, props.source) ?? '')
  if (trimmed === serverRaw.trim()) {
    clearError(field.key)
    setConfigValue(field.key, serverRaw)
    return
  }
  await commitFieldPatch(field.key, { [field.key]: trimmed }, `保存${field.label}失败`)
}

function addKvRow(fieldKey: string): void {
  const existing = kvRowsByField.value[fieldKey] ?? []
  kvRowsByField.value = {
    ...kvRowsByField.value,
    [fieldKey]: [...existing, { rowId: nextKvRowId++, key: '', value: '' }],
  }
}

function updateKvRow(fieldKey: string, rowId: number, part: 'key' | 'value', val: string): void {
  const existing = kvRowsByField.value[fieldKey] ?? []
  kvRowsByField.value = {
    ...kvRowsByField.value,
    [fieldKey]: existing.map((row) => (row.rowId === rowId ? { ...row, [part]: val } : row)),
  }
}

function recordsEqual(a: Record<string, string>, b: Record<string, unknown>): boolean {
  const aKeys = Object.keys(a)
  const bKeys = Object.keys(b)
  if (aKeys.length !== bKeys.length) return false
  return aKeys.every((k) => k in b && a[k] === String(b[k] ?? ''))
}

async function saveKeyValueField(field: SettingFieldSpec): Promise<void> {
  if (savingFields[field.key]) return
  const rows = kvRowsByField.value[field.key] ?? []
  const map: Record<string, string> = {}
  for (const row of rows) {
    const cleanedKey = row.key.trim()
    if (!cleanedKey && !row.value) continue
    if (!cleanedKey) {
      setError(field.key, `${field.label}中存在空键名`)
      return
    }
    map[cleanedKey] = row.value
  }

  const rawServer = serverValueFor(field, props.source)
  const serverRecord =
    rawServer && typeof rawServer === 'object' && !Array.isArray(rawServer)
      ? (rawServer as Record<string, unknown>)
      : {}

  if (recordsEqual(map, serverRecord)) {
    clearError(field.key)
    syncSingleFieldDraft(field, props.source)
    return
  }

  await commitFieldPatch(field.key, { [field.key]: map }, `保存${field.label}失败`)
}

async function handleKvInputBlur(field: SettingFieldSpec, event: FocusEvent): Promise<void> {
  const currentTarget = event.currentTarget as HTMLElement | null
  const container = currentTarget?.closest('[data-kv-container]')
  const nextTarget = event.relatedTarget as Node | null
  if (nextTarget && container?.contains(nextTarget)) {
    return
  }
  onBlurFocus(field.key)
  await saveKeyValueField(field)
}

async function handleRemoveKvRow(field: SettingFieldSpec, rowId: number): Promise<void> {
  const existing = kvRowsByField.value[field.key] ?? []
  kvRowsByField.value = {
    ...kvRowsByField.value,
    [field.key]: existing.filter((row) => row.rowId !== rowId),
  }
  onBlurFocus(field.key)
  await saveKeyValueField(field)
}
</script>

<template>
  <SettingCard title="参数配置" data-testid="source-settings-section">
    <template #icon>
      <SlidersHorizontal class="w-4 h-4 text-blue-600" />
    </template>
    <template v-if="showInheritProxyHint" #actions>
      <div
        data-testid="inherit-global-proxy-hint"
        class="flex flex-wrap items-center gap-2 text-xs text-gray-500"
      >
        <span>
          当前全局代理：<code class="bg-gray-100 px-1 rounded font-mono">{{ globalProxySummary }}</code>
        </span>
        <router-link
          to="/settings"
          class="text-blue-600 hover:text-blue-700 hover:underline font-medium"
        >
          去系统设置修改 →
        </router-link>
      </div>
    </template>

    <div class="divide-y divide-gray-100">
      <template v-for="field in visibleSettingsFields" :key="field.key">
        <!-- boolean -->
        <SettingRow
          v-if="field.field_type === 'boolean'"
          :label="field.label"
          layout="switch"
          :help="field.description || undefined"
          :saving="savingFields[field.key]"
          :saved="savedFields[field.key]"
          :saved-test-id="`saved-source-${field.key}`"
        >
          <AppSwitch
            :model-value="Boolean(configDraft[field.key])"
            :aria-label="field.label"
            :data-testid="`source-switch-${field.key}`"
            @update:model-value="void handleToggleBoolean(field, $event)"
          />
        </SettingRow>

        <!-- select -->
        <SettingRow
          v-else-if="field.field_type === 'select'"
          :label="field.label"
          :for-id="fieldInputId(field.key)"
          :help="field.description || undefined"
          :saving="savingFields[field.key]"
          :saved="savedFields[field.key]"
          :saved-test-id="`saved-source-${field.key}`"
        >
          <select
            :id="fieldInputId(field.key)"
            :value="String(configDraft[field.key] ?? '')"
            :data-testid="`source-select-${field.key}`"
            :class="settingInputClass(Boolean(fieldErrors[field.key]), 'bg-white sm:max-w-xs sm:ml-auto')"
            @change="void handleSelectChange(field, ($event.target as HTMLSelectElement).value)"
          >
            <option
              v-for="opt in field.options ?? []"
              :key="opt.value"
              :value="opt.value"
            >
              {{ opt.label }}
            </option>
          </select>
        </SettingRow>

        <!-- number -->
        <SettingRow
          v-else-if="field.field_type === 'number'"
          :label="field.label"
          :for-id="fieldInputId(field.key)"
          :help="numberFieldHint(field)"
          :saving="savingFields[field.key]"
          :saved="savedFields[field.key]"
          :saved-test-id="`saved-source-${field.key}`"
        >
          <input
            :id="fieldInputId(field.key)"
            type="number"
            step="any"
            :min="field.min_value ?? undefined"
            :max="field.max_value ?? undefined"
            :value="configDraft[field.key] ?? ''"
            :data-testid="`source-input-${field.key}`"
            :class="settingInputClass(Boolean(fieldErrors[field.key]), 'sm:max-w-xs sm:ml-auto')"
            @focus="onFocus(field.key)"
            @input="setConfigValue(field.key, parseNumericDraft(($event.target as HTMLInputElement).value))"
            @blur="void saveNumberFieldOnBlur(field)"
            @keydown.enter.prevent="blurOnEnter"
            @keydown.esc.prevent="revertFieldAndBlur(field, $event)"
          />
        </SettingRow>

        <!-- key_value -->
        <SettingRow
          v-else-if="field.field_type === 'key_value'"
          :label="field.label"
          layout="top"
          :help="field.description || undefined"
          :saving="savingFields[field.key]"
          :saved="savedFields[field.key]"
          :saved-test-id="`saved-source-${field.key}`"
        >
          <div
            :data-kv-container="field.key"
            :data-testid="`source-kv-${field.key}`"
            class="w-full sm:max-w-xl sm:ml-auto space-y-1.5"
          >
            <div
              v-for="(row, idx) in kvRowsByField[field.key] ?? []"
              :key="row.rowId"
              class="flex items-center gap-2"
            >
              <input
                type="text"
                :value="row.key"
                placeholder="键（如 book_id/chapter_id 或 *）"
                aria-label="键"
                :data-testid="`source-kv-key-${field.key}-${idx}`"
                :class="settingInputClass(Boolean(fieldErrors[field.key]), 'font-mono flex-1 min-w-0')"
                @focus="onFocus(field.key)"
                @input="updateKvRow(field.key, row.rowId, 'key', ($event.target as HTMLInputElement).value)"
                @blur="void handleKvInputBlur(field, $event)"
                @keydown.enter.prevent="blurOnEnter"
                @keydown.esc.prevent="revertFieldAndBlur(field, $event)"
              />
              <input
                type="text"
                :value="row.value"
                placeholder="值"
                aria-label="值"
                :data-testid="`source-kv-val-${field.key}-${idx}`"
                :class="settingInputClass(Boolean(fieldErrors[field.key]), 'flex-1 min-w-0')"
                @focus="onFocus(field.key)"
                @input="updateKvRow(field.key, row.rowId, 'value', ($event.target as HTMLInputElement).value)"
                @blur="void handleKvInputBlur(field, $event)"
                @keydown.enter.prevent="blurOnEnter"
                @keydown.esc.prevent="revertFieldAndBlur(field, $event)"
              />
              <button
                type="button"
                class="p-1.5 text-gray-400 hover:text-red-600 rounded hover:bg-red-50 transition-colors cursor-pointer shrink-0"
                aria-label="删除条目"
                title="删除条目"
                :data-testid="`source-kv-remove-${field.key}-${idx}`"
                @click="void handleRemoveKvRow(field, row.rowId)"
              >
                <Trash2 class="w-4 h-4" />
              </button>
            </div>
            <button
              type="button"
              :data-testid="`source-kv-add-${field.key}`"
              class="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-dashed border-gray-300 text-xs font-medium text-gray-600 hover:border-blue-400 hover:text-blue-600 transition-colors cursor-pointer"
              @click="addKvRow(field.key)"
            >
              <Plus class="w-3.5 h-3.5" />
              添加条目
            </button>
          </div>
        </SettingRow>

        <!-- string -->
        <SettingRow
          v-else
          :label="field.label"
          :for-id="fieldInputId(field.key)"
          :help="field.description || undefined"
          :saving="savingFields[field.key]"
          :saved="savedFields[field.key]"
          :saved-test-id="`saved-source-${field.key}`"
        >
          <input
            :id="fieldInputId(field.key)"
            type="text"
            :value="String(configDraft[field.key] ?? '')"
            :placeholder="stringFieldPlaceholder(field)"
            :data-testid="`source-input-${field.key}`"
            :class="settingInputClass(Boolean(fieldErrors[field.key]), stringFieldExtraClass(field))"
            @focus="onFocus(field.key)"
            @input="setConfigValue(field.key, ($event.target as HTMLInputElement).value)"
            @blur="void saveStringFieldOnBlur(field)"
            @keydown.enter.prevent="blurOnEnter"
            @keydown.esc.prevent="revertFieldAndBlur(field, $event)"
          />
        </SettingRow>
      </template>
    </div>
  </SettingCard>
</template>
