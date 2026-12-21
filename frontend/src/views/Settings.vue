<script setup lang="ts">
import { RefreshCw } from '@lucide/vue'
import { useSystem } from '../composables'
import PageHeader from '../components/features/PageHeader.vue'
import ErrorAlert from '../components/ui/ErrorAlert.vue'
import ProxySettingsCard from '../components/settings/ProxySettingsCard.vue'
import TelegramSettingsCard from '../components/settings/TelegramSettingsCard.vue'
import BrowsePreferencesCard from '../components/settings/BrowsePreferencesCard.vue'
import ExportCrawlSettingsCard from '../components/settings/ExportCrawlSettingsCard.vue'
import RuntimeInfoCard from '../components/settings/RuntimeInfoCard.vue'

defineOptions({ inheritAttrs: false })
defineEmits<{ (e: 'toggle-sidebar'): void }>()

const {
  systemConfig,
  loading,
  error,
  reload,
  updateConfig,
  testTelegram,
  isTestingTelegram,
} = useSystem()
</script>

<template>
  <div class="flex-1 flex flex-col min-w-0 bg-gray-50">
    <PageHeader title="其他设置" @toggle-sidebar="$emit('toggle-sidebar')" />

    <main class="w-full max-w-4xl mx-auto px-4 sm:px-6 py-5 flex-grow">
      <ErrorAlert :message="error" :retryable="true" @retry="void reload()" />

      <div
        v-if="loading && !systemConfig"
        class="bg-white rounded-lg shadow border border-gray-200 p-10 flex flex-col items-center justify-center text-gray-500"
      >
        <RefreshCw class="w-6 h-6 animate-spin text-blue-500 mb-2" />
        <span>正在加载设置...</span>
      </div>

      <div v-else-if="systemConfig" class="space-y-4">
        <ProxySettingsCard :config="systemConfig" :save="updateConfig" />
        <TelegramSettingsCard
          :config="systemConfig"
          :save="updateConfig"
          :test-telegram="testTelegram"
          :testing="isTestingTelegram"
        />
        <BrowsePreferencesCard :config="systemConfig" :save="updateConfig" />
        <ExportCrawlSettingsCard :config="systemConfig" :save="updateConfig" />
        <RuntimeInfoCard :info="systemConfig.runtime_info" />
      </div>
    </main>
  </div>
</template>
