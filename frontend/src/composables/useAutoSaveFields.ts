import { onUnmounted, reactive, ref } from 'vue'
import { getApiErrorMessage } from '../api'
import { useToast } from './useToast'

/** Blur an input or control on Enter key press to trigger its blur-save handler. */
export function blurOnEnter(event: KeyboardEvent): void {
  ;(event.target as HTMLElement | null)?.blur()
}

/** Parse raw input strings into a finite number when possible, preserving empty string. */
export function parseNumericDraft(raw: string): number | string {
  if (raw === '') return ''
  const n = Number(raw)
  return Number.isFinite(n) ? n : raw
}

/** Shared compact input/select border & focus styles with error highlighting. */
export function settingInputClass(hasError: boolean, extra = ''): string {
  const border = hasError
    ? 'border-red-500 focus:border-red-500 focus:ring-red-500'
    : 'border-gray-300 focus:border-blue-500 focus:ring-blue-500'
  return `block w-full rounded-md border px-3 py-1.5 text-sm shadow-sm focus:outline-none focus:ring-1 transition-colors ${border} ${extra}`.trim()
}

export type AutoSaveResult<T> =
  | { ok: true; data: T; stale: boolean }
  | { ok: false; stale: boolean }

export interface AutoSaveToastLike {
  error: (message: string) => unknown
}

/**
 * Shared per-field focus, saving spinner, ephemeral saved check, error border,
 * and toast-on-failure state machine for blur/change auto-save setting panels.
 */
export function useAutoSaveFields<K extends string = string>(options?: {
  savedDurationMs?: number
  toast?: AutoSaveToastLike
}) {
  const toast = options?.toast ?? useToast()
  const savedDurationMs = options?.savedDurationMs ?? 1800

  const focusedField = ref<K | null>(null)
  const savingFields = reactive<Record<string, boolean>>({})
  const savedFields = reactive<Record<string, boolean>>({})
  const fieldErrors = reactive<Record<string, string>>({})
  const savedTimers = new Map<string, ReturnType<typeof setTimeout>>()
  const generation = ref(0)

  function clearAllTimers(): void {
    for (const timer of savedTimers.values()) {
      clearTimeout(timer)
    }
    savedTimers.clear()
  }

  onUnmounted(clearAllTimers)

  function markSaved(field: K): void {
    savedFields[field] = true
    const prev = savedTimers.get(field)
    if (prev) clearTimeout(prev)
    savedTimers.set(
      field,
      setTimeout(() => {
        savedFields[field] = false
        savedTimers.delete(field)
      }, savedDurationMs),
    )
  }

  function clearError(field: K): void {
    if (fieldErrors[field]) {
      delete fieldErrors[field]
    }
  }

  function clearAllErrors(): void {
    for (const key of Object.keys(fieldErrors)) {
      delete fieldErrors[key]
    }
  }

  function setError(field: K, message: string, opts?: { notify?: boolean }): void {
    fieldErrors[field] = message
    if (opts?.notify !== false) {
      toast.error(message)
    }
  }

  function onFocus(field: K): void {
    focusedField.value = field
  }

  function onBlurFocus(field: K): void {
    if (focusedField.value === field) {
      focusedField.value = null
    }
  }

  function isFieldLocked(field: K): boolean {
    return (
      focusedField.value === field ||
      Boolean(fieldErrors[field]) ||
      Boolean(savingFields[field])
    )
  }

  function resetAllState(): void {
    generation.value += 1
    clearAllTimers()
    focusedField.value = null
    for (const key of Object.keys(savingFields)) delete savingFields[key]
    for (const key of Object.keys(savedFields)) delete savedFields[key]
    for (const key of Object.keys(fieldErrors)) delete fieldErrors[key]
  }

  async function runSave<T>(
    field: K,
    saveFn: () => Promise<T>,
    errorFallback: string,
  ): Promise<AutoSaveResult<T>> {
    const gen = generation.value
    savingFields[field] = true
    clearError(field)
    try {
      const data = await saveFn()
      const stale = gen !== generation.value
      if (!stale) {
        markSaved(field)
      }
      return { ok: true, data, stale }
    } catch (err: unknown) {
      const stale = gen !== generation.value
      if (!stale) {
        const msg = getApiErrorMessage(err, errorFallback)
        fieldErrors[field] = msg
        toast.error(msg)
      }
      return { ok: false, stale }
    } finally {
      if (gen === generation.value) {
        savingFields[field] = false
      }
    }
  }

  return {
    focusedField,
    savingFields,
    savedFields,
    fieldErrors,
    markSaved,
    setError,
    clearError,
    clearAllErrors,
    onFocus,
    onBlurFocus,
    isFieldLocked,
    resetAllState,
    runSave,
  }
}
