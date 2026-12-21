<script setup lang="ts">
import { ref, watch } from 'vue'
import { Globe, RotateCcw, Save } from '@lucide/vue'
import { getApiErrorMessage } from '../../api'
import { useToast } from '../../composables'
import type { SystemConfig, SystemConfigUpdate } from '../../types'
import SettingCard from '../ui/SettingCard.vue'
import SettingRow from '../ui/SettingRow.vue'

const props = defineProps<{
  config: SystemConfig
  save: (patch: SystemConfigUpdate) => Promise<SystemConfig>
}>()

const toast = useToast()
const proxyUrl = ref('')
const saving = ref(false)
const formError = ref('')

function syncFromProps() {
  proxyUrl.value = props.config.global_proxy_url
  formError.value = ''
}

watch(() => props.config.global_proxy_url, syncFromProps, { immediate: true })

async function handleSave() {
  if (saving.value) return
  const raw = proxyUrl.value.trim()
  if (raw && /\s/.test(raw)) {
    formError.value = '全局代理地址不能包含空白字符'
    return
  }
  formError.value = ''
  saving.value = true
  try {
    await props.save({ global_proxy_url: raw })
    toast.success('全局代理设置已保存')
  } catch (err: unknown) {
    formError.value = getApiErrorMessage(err, '保存全局代理失败')
    toast.error(formError.value)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <SettingCard title="网络与代理" data-testid="settings-proxy-card">
    <template #icon>
      <Globe class="w-4 h-4 text-blue-600" />
    </template>
    <template #actions>
      <div class="flex flex-wrap items-center gap-2">
        <span
          v-if="(config.runtime_info.inheriting_proxy_sources ?? []).length > 0"
          class="text-xs text-gray-500 mr-1"
        >
          跟随全局：{{ (config.runtime_info.inheriting_proxy_sources ?? []).join('、') }}
        </span>
        <router-link to="/sources" class="text-xs text-blue-600 hover:underline font-medium mr-1">
          书源管理 →
        </router-link>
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
          data-testid="save-proxy-btn"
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

    <SettingRow
      label="全局代理地址"
      for-id="setting-global-proxy"
      help="支持 HTTP / HTTPS 代理（如 http://127.0.0.1:7890），留空表示直连"
    >
      <input
        id="setting-global-proxy"
        v-model="proxyUrl"
        type="text"
        data-testid="input-global-proxy"
        placeholder="例如 http://127.0.0.1:7890（留空则直连）"
        class="block w-full px-3 py-1.5 text-sm font-mono border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500"
      />
    </SettingRow>
  </SettingCard>
</template>
