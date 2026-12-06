<script setup lang="ts">
import { blurOnEnter, parseNumericDraft, settingInputClass } from '../../composables'
import SettingRow from './SettingRow.vue'

defineProps<{
  label: string
  forId: string
  help: string
  helpLabel?: string
  min: number
  max: number
  modelValue: number | string
  inputTestId?: string
  savedTestId?: string
  saving?: boolean
  saved?: boolean
  hasError?: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: number | string]
  focus: []
  blur: []
  esc: [event: KeyboardEvent]
}>()
</script>

<template>
  <SettingRow
    :label="label"
    :for-id="forId"
    :help="help"
    :help-label="helpLabel"
    :saving="saving"
    :saved="saved"
    :saved-test-id="savedTestId"
  >
    <input
      :id="forId"
      type="number"
      :min="min"
      :max="max"
      :data-testid="inputTestId"
      :value="modelValue"
      :class="settingInputClass(Boolean(hasError), 'sm:max-w-xs sm:ml-auto')"
      @focus="emit('focus')"
      @input="emit('update:modelValue', parseNumericDraft(($event.target as HTMLInputElement).value))"
      @blur="emit('blur')"
      @keydown.enter.prevent="blurOnEnter"
      @keydown.esc.prevent="emit('esc', $event)"
    />
  </SettingRow>
</template>
