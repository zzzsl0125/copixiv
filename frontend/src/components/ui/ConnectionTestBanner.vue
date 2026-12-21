<script setup lang="ts">
import { CheckCircle2, XCircle } from '@lucide/vue'

withDefaults(
  defineProps<{
    ok: boolean
    message: string
    detail?: string | null
    latencyMs?: number | null
    compact?: boolean
    testId?: string
  }>(),
  {
    detail: null,
    latencyMs: null,
    compact: false,
  },
)
</script>

<template>
  <div
    :data-testid="testId"
    class="rounded-md border flex flex-wrap items-center justify-between gap-2"
    :class="[
      compact ? 'mt-3 px-3 py-2 text-xs' : 'mt-4 p-3 text-sm',
      ok
        ? 'bg-green-50 border-green-200 text-green-800'
        : 'bg-red-50 border-red-200 text-red-800',
    ]"
  >
    <div class="flex items-center gap-2 min-w-0">
      <CheckCircle2
        v-if="ok"
        class="shrink-0 text-green-600"
        :class="compact ? 'w-3.5 h-3.5' : 'w-4 h-4'"
      />
      <XCircle
        v-else
        class="shrink-0 text-red-600"
        :class="compact ? 'w-3.5 h-3.5' : 'w-4 h-4'"
      />
      <span class="font-medium break-words">
        {{ message || (ok ? '连接成功' : '连接失败') }}
      </span>
      <span v-if="detail" class="text-xs opacity-85">
        （{{ detail }}）
      </span>
    </div>
    <span v-if="latencyMs != null" class="text-xs font-mono opacity-80 shrink-0">
      {{ Math.round(latencyMs) }} ms
    </span>
  </div>
</template>
