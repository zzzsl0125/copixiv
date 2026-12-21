<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { getApiErrorMessage } from '../../api'
import { isMaskedSecret, useToast } from '../../composables'
import type {
  CredentialFieldSpec,
  CredentialKindSpec,
  SourceCredential,
  SourceCredentialCreate,
  SourceCredentialUpdate,
} from '../../types'
import AppInput from '../ui/AppInput.vue'
import AppSwitch from '../ui/AppSwitch.vue'
import BaseModal from '../ui/BaseModal.vue'
import FormField from '../ui/FormField.vue'

interface CredentialFormState {
  id: number | null
  kind: string
  name: string
  valid: boolean
  secret: Record<string, string | boolean>
  maskedHints: Record<string, string>
  meta: Record<string, string | boolean>
}

const props = defineProps<{
  isOpen: boolean
  credential: SourceCredential | null
  kinds: CredentialKindSpec[]
  createCred: (body: SourceCredentialCreate) => Promise<SourceCredential>
  updateCred: (credId: number, body: SourceCredentialUpdate) => Promise<SourceCredential>
}>()

const emit = defineEmits<{ close: [] }>()

const toast = useToast()
const saving = ref(false)
const form = ref<CredentialFormState>({
  id: null,
  kind: '',
  name: '',
  valid: true,
  secret: {},
  maskedHints: {},
  meta: {},
})

function kindSpecFor(kind: string): CredentialKindSpec | undefined {
  return props.kinds.find((k) => k.kind === kind) ?? props.kinds[0]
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

const selectedKindSpec = computed(() => kindSpecFor(form.value.kind))
const modalMetaFields = computed(() => effectiveMetaFields(selectedKindSpec.value))

function buildFields(
  spec: CredentialKindSpec | undefined,
  existing?: SourceCredential | null,
): Pick<CredentialFormState, 'secret' | 'maskedHints' | 'meta'> {
  const secret: Record<string, string | boolean> = {}
  const maskedHints: Record<string, string> = {}
  const meta: Record<string, string | boolean> = {}

  for (const sf of spec?.secret_fields ?? []) {
    const val = existing?.secret?.[sf.key]
    if (sf.field_type === 'boolean') {
      secret[sf.key] = Boolean(val ?? sf.default ?? false)
    } else if (sf.field_type === 'secret') {
      secret[sf.key] = ''
      if (existing && val != null) maskedHints[sf.key] = String(val)
    } else {
      secret[sf.key] = existing && val != null ? String(val) : String(sf.default ?? '')
    }
  }
  for (const mf of effectiveMetaFields(spec)) {
    const val = existing?.meta?.[mf.key]
    meta[mf.key] =
      mf.field_type === 'boolean'
        ? Boolean(val ?? mf.default ?? false)
        : existing && val != null
          ? String(val)
          : String(mf.default ?? '')
  }
  return { secret, maskedHints, meta }
}

watch(
  () => [props.isOpen, props.credential] as const,
  ([open, cred]) => {
    if (!open) return
    if (cred) {
      const spec = kindSpecFor(cred.kind)
      form.value = {
        id: cred.id,
        kind: cred.kind,
        name: cred.name,
        valid: cred.valid,
        ...buildFields(spec, cred),
      }
    } else {
      const defaultKind = props.kinds[0]
      form.value = {
        id: null,
        kind: defaultKind?.kind ?? '',
        name: '',
        valid: true,
        ...buildFields(defaultKind),
      }
    }
  },
  { immediate: true },
)

function handleKindChange(nextKind: string) {
  if (form.value.id !== null) return
  form.value = { ...form.value, kind: nextKind, ...buildFields(kindSpecFor(nextKind)) }
}

function secretHint(sf: CredentialFieldSpec): string | undefined {
  if (form.value.id !== null && sf.field_type === 'secret') {
    return sf.description ? `${sf.description} · 留空则保留原值` : '留空则保留原值'
  }
  return sf.description || undefined
}

async function handleSave() {
  if (saving.value) return
  const trimmedName = form.value.name.trim()
  if (!trimmedName) {
    toast.error('凭据名称不能为空')
    return
  }

  const isEdit = form.value.id !== null
  const secretPayload: Record<string, unknown> = {}
  for (const sf of selectedKindSpec.value?.secret_fields ?? []) {
    const rawVal = form.value.secret[sf.key]
    if (sf.field_type === 'boolean') {
      secretPayload[sf.key] = Boolean(rawVal)
      continue
    }
    const text = String(rawVal ?? '').trim()
    if (sf.field_type === 'secret') {
      if (!isEdit) {
        if (sf.required && !text) {
          toast.error(`${sf.label}不能为空`)
          return
        }
        if (text) secretPayload[sf.key] = text
      } else if (text && !isMaskedSecret(text)) {
        secretPayload[sf.key] = text
      }
      continue
    }
    if (sf.required && !text) {
      toast.error(`${sf.label}不能为空`)
      return
    }
    if (text || isEdit) secretPayload[sf.key] = text
  }

  const metaPayload: Record<string, unknown> = {}
  for (const mf of modalMetaFields.value) {
    const rawVal = form.value.meta[mf.key]
    metaPayload[mf.key] =
      mf.field_type === 'boolean' ? Boolean(rawVal) : String(rawVal ?? '').trim()
  }

  saving.value = true
  try {
    if (isEdit && form.value.id !== null) {
      await props.updateCred(form.value.id, {
        name: trimmedName,
        valid: form.value.valid,
        meta: metaPayload,
        ...(Object.keys(secretPayload).length > 0 ? { secret: secretPayload } : {}),
      })
      toast.success('凭据已更新')
    } else {
      await props.createCred({
        name: trimmedName,
        kind: form.value.kind || undefined,
        secret: secretPayload,
        valid: form.value.valid,
        meta: metaPayload,
      })
      toast.success('凭据已添加')
    }
    emit('close')
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '保存凭据失败'))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <BaseModal
    :is-open="isOpen"
    :title="form.id !== null ? '编辑凭据' : '添加凭据'"
    :loading="saving"
    @close="emit('close')"
    @confirm="void handleSave()"
  >
    <FormField v-if="kinds.length > 1 && form.id === null" label="凭据类型" v-slot="{ id }">
      <select
        :id="id"
        :value="form.kind"
        class="mt-1 block w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-sm shadow-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
        @change="handleKindChange(($event.target as HTMLSelectElement).value)"
      >
        <option v-for="k in kinds" :key="k.kind" :value="k.kind">{{ k.label }}</option>
      </select>
    </FormField>

    <AppInput
      :model-value="form.name"
      label="名称"
      placeholder="例如 主账号 / 备用凭据"
      required
      @update:model-value="form.name = $event"
    />

    <template v-for="sf in selectedKindSpec?.secret_fields ?? []" :key="sf.key">
      <FormField v-if="sf.field_type === 'secret'" :label="sf.label" :hint="secretHint(sf)" v-slot="{ id }">
        <input
          :id="id"
          type="password"
          autocomplete="new-password"
          :required="form.id === null && sf.required"
          :placeholder="form.id !== null ? '留空保留原值' : (sf.placeholder || `请输入${sf.label}`)"
          :value="String(form.secret[sf.key] ?? '')"
          class="mt-1 block w-full rounded-md border border-gray-300 px-3 py-2 text-sm shadow-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
          @input="form.secret[sf.key] = ($event.target as HTMLInputElement).value"
        />
        <p v-if="form.id !== null && form.maskedHints[sf.key]" class="mt-1 text-xs text-gray-500 font-mono">
          当前：{{ form.maskedHints[sf.key] }}
        </p>
      </FormField>
      <div v-else-if="sf.field_type === 'boolean'" class="flex items-center justify-between py-1">
        <span class="text-sm font-medium text-gray-700">{{ sf.label }}</span>
        <AppSwitch :model-value="Boolean(form.secret[sf.key])" :aria-label="sf.label" @update:model-value="form.secret[sf.key] = $event" />
      </div>
      <AppInput
        v-else
        :model-value="String(form.secret[sf.key] ?? '')"
        :label="sf.label"
        :required="sf.required"
        :placeholder="sf.placeholder || undefined"
        @update:model-value="form.secret[sf.key] = $event"
      />
    </template>

    <template v-for="mf in modalMetaFields" :key="mf.key">
      <div v-if="mf.field_type === 'boolean'" class="flex items-center justify-between py-1">
        <div>
          <div class="text-sm font-medium text-gray-700">{{ mf.label }}</div>
          <p v-if="mf.description" class="text-xs text-gray-400">{{ mf.description }}</p>
        </div>
        <AppSwitch :model-value="Boolean(form.meta[mf.key])" :aria-label="mf.label" @update:model-value="form.meta[mf.key] = $event" />
      </div>
      <AppInput
        v-else
        :model-value="String(form.meta[mf.key] ?? '')"
        :label="mf.label"
        :required="mf.required"
        :placeholder="mf.placeholder || undefined"
        @update:model-value="form.meta[mf.key] = $event"
      />
    </template>

    <div class="flex items-center justify-between pt-2 border-t border-gray-100">
      <span class="text-sm font-medium text-gray-700">启用该凭据（有效）</span>
      <AppSwitch :model-value="form.valid" aria-label="启用该凭据" @update:model-value="form.valid = $event" />
    </div>
  </BaseModal>
</template>
