<script setup lang="ts">
import { computed, ref } from 'vue'
import { KeyRound, Plus, RefreshCw } from '@lucide/vue'
import { getApiErrorMessage } from '../../api'
import { useConfirm, useSourceCredentials, useToast } from '../../composables'
import type { CredentialFieldSpec, CredentialKindSpec, SourceCredential } from '../../types'
import DraggableTable, { type TableColumn } from './DraggableTable.vue'
import SourceCredentialModal from './SourceCredentialModal.vue'
import ErrorAlert from '../ui/ErrorAlert.vue'
import StatusBadgeButton from '../ui/StatusBadgeButton.vue'

const props = defineProps<{
  source: string
  kinds: CredentialKindSpec[]
}>()

const toast = useToast()
const { confirm } = useConfirm()

const {
  credentials,
  loading,
  error,
  reload,
  create,
  update,
  remove,
  reorder,
} = useSourceCredentials(() => props.source, { enabled: () => props.kinds.length > 0 })

const validCount = computed(() => credentials.value.filter((c) => c.valid).length)
const supportsReorder = computed(() => props.kinds.some((k) => k.supports_reorder))
const mutatingId = ref<number | null>(null)
const modalOpen = ref(false)
const editingCred = ref<SourceCredential | null>(null)

function kindSpecFor(kind: string): CredentialKindSpec | undefined {
  return props.kinds.find((k) => k.kind === kind) ?? props.kinds[0]
}

function kindLabel(kind: string): string {
  return kindSpecFor(kind)?.label ?? kind
}

function effectiveMetaFields(spec: CredentialKindSpec | undefined): CredentialFieldSpec[] {
  if (!spec) return []
  const fields = [...(spec.meta_fields ?? [])]
  const seen = new Set(fields.map((f) => f.key))
  for (const flag of spec.unique_meta_flags ?? []) {
    if (!seen.has(flag)) {
      seen.add(flag)
      fields.push({
        key: flag,
        label: flag,
        field_type: 'boolean',
        required: false,
        default: false,
        placeholder: '',
        description: '',
      })
    }
  }
  return fields
}

const booleanMetaFieldsFor = (kind: string) =>
  effectiveMetaFields(kindSpecFor(kind)).filter((f) => f.field_type === 'boolean')
const textMetaFieldsFor = (kind: string) =>
  effectiveMetaFields(kindSpecFor(kind)).filter((f) => f.field_type !== 'boolean')
const isUniqueMetaFlag = (kind: string, key: string) =>
  (kindSpecFor(kind)?.unique_meta_flags ?? []).includes(key)

const hasAnyMeta = computed(() => props.kinds.some((k) => effectiveMetaFields(k).length > 0))

const columns = computed<TableColumn[]>(() => {
  const cols: TableColumn[] = [{ key: 'name', label: '名称' }]
  if (props.kinds.length > 1) cols.push({ key: 'kind', label: '类型' })
  cols.push({ key: 'secret', label: '凭据', tdClass: 'text-sm text-gray-500 max-w-xs truncate' })
  if (hasAnyMeta.value) cols.push({ key: 'meta', label: '属性标记' })
  cols.push({ key: 'valid', label: '状态' })
  cols.push({ key: 'actions', label: '操作', align: 'right' })
  return cols
})

function formatSecretSummary(cred: SourceCredential): string {
  const entries = Object.entries(cred.secret ?? {})
  if (entries.length === 0) return '—'
  const labelMap = new Map((kindSpecFor(cred.kind)?.secret_fields ?? []).map((f) => [f.key, f.label]))
  return entries
    .map(([k, v]) => (entries.length === 1 ? String(v ?? '****') : `${labelMap.get(k) ?? k}: ${String(v ?? '')}`))
    .join(' · ')
}

async function handleToggleValid(cred: SourceCredential) {
  if (mutatingId.value !== null) return
  mutatingId.value = cred.id
  try {
    await update(cred.id, { valid: !cred.valid })
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '更新状态失败'))
  } finally {
    mutatingId.value = null
  }
}

async function handleToggleMeta(cred: SourceCredential, metaKey: string) {
  if (mutatingId.value !== null) return
  mutatingId.value = cred.id
  try {
    await update(cred.id, { meta: { ...cred.meta, [metaKey]: !cred.meta?.[metaKey] } })
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '更新属性失败'))
  } finally {
    mutatingId.value = null
  }
}

async function handleReorder(items: SourceCredential[]) {
  try {
    await reorder(items)
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '排序保存失败'))
  }
}

async function handleDelete(cred: SourceCredential) {
  const confirmed = await confirm({
    title: '删除凭据',
    description: `确定要删除凭据「${cred.name}」吗？`,
    confirmText: '确认删除',
    variant: 'danger',
  })
  if (!confirmed) return
  try {
    await remove(cred.id)
    toast.success('凭据已删除')
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '删除凭据失败'))
  }
}

function openModal(cred?: SourceCredential) {
  editingCred.value = cred ?? null
  modalOpen.value = true
}
</script>

<template>
  <section class="space-y-4" data-testid="source-credentials-section">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-2">
        <KeyRound class="w-5 h-5 text-gray-500" />
        <h3 class="text-base font-semibold text-gray-900">凭据池</h3>
        <span class="text-xs text-gray-500">共 {{ credentials.length }} 个，有效 {{ validCount }} 个</span>
      </div>
      <div class="flex items-center gap-2">
        <button
          type="button"
          class="p-2 text-gray-500 hover:text-blue-600 rounded-full hover:bg-gray-100 cursor-pointer"
          title="刷新凭据"
          aria-label="刷新凭据"
          @click="void reload()"
        >
          <RefreshCw class="w-4 h-4" :class="{ 'animate-spin': loading }" />
        </button>
        <button
          type="button"
          data-testid="add-credential-btn"
          class="inline-flex items-center gap-1.5 px-4 py-2 bg-blue-600 text-white rounded-md hover:bg-blue-700 shadow-sm text-sm font-medium whitespace-nowrap cursor-pointer"
          @click="openModal()"
        >
          <Plus class="w-4 h-4" /> 添加凭据
        </button>
      </div>
    </div>

    <ErrorAlert :message="error" :retryable="true" @retry="void reload()" />

    <DraggableTable
      :items="credentials"
      :columns="columns"
      :loading="loading"
      :disabled="!supportsReorder"
      empty-text="暂无凭据，点击右上角「添加凭据」创建"
      @reorder="void handleReorder($event)"
    >
      <template #name="{ item: cred }">
        <span class="text-sm font-medium text-gray-900">{{ cred.name }}</span>
      </template>
      <template #kind="{ item: cred }">
        <span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-slate-100 text-slate-700">
          {{ kindLabel(cred.kind) }}
        </span>
      </template>
      <template #secret="{ item: cred }">
        <span :title="formatSecretSummary(cred)" class="font-mono text-xs text-gray-600">
          {{ formatSecretSummary(cred) }}
        </span>
      </template>
      <template #meta="{ item: cred }">
        <div class="flex flex-wrap items-center gap-1.5">
          <StatusBadgeButton
            v-for="mf in booleanMetaFieldsFor(cred.kind)"
            :key="mf.key"
            :active="Boolean(cred.meta?.[mf.key])"
            :active-theme="isUniqueMetaFlag(cred.kind, mf.key) ? 'purple' : 'yellow'"
            inactive-theme="gray"
            :disabled="mutatingId === cred.id"
            @click="void handleToggleMeta(cred, mf.key)"
          >
            {{ mf.label }}：{{ cred.meta?.[mf.key] ? '是' : '否' }}
          </StatusBadgeButton>
          <span v-for="sf in textMetaFieldsFor(cred.kind)" :key="sf.key" class="text-xs text-gray-600">
            {{ sf.label }}: {{ cred.meta?.[sf.key] ?? '—' }}
          </span>
        </div>
      </template>
      <template #valid="{ item: cred }">
        <StatusBadgeButton
          :active="cred.valid"
          active-theme="green"
          inactive-theme="red"
          :disabled="mutatingId === cred.id"
          @click="void handleToggleValid(cred)"
        >
          {{ cred.valid ? '有效' : '无效' }}
        </StatusBadgeButton>
      </template>
      <template #actions="{ item: cred }">
        <button type="button" class="text-indigo-600 hover:text-indigo-900 mr-3 text-sm font-medium cursor-pointer" @click="openModal(cred)">
          编辑
        </button>
        <button type="button" class="text-red-600 hover:text-red-900 text-sm font-medium cursor-pointer" @click="void handleDelete(cred)">
          删除
        </button>
      </template>
    </DraggableTable>

    <SourceCredentialModal
      :is-open="modalOpen"
      :credential="editingCred"
      :kinds="kinds"
      :create-cred="create"
      :update-cred="update"
      @close="modalOpen = false"
    />
  </section>
</template>
