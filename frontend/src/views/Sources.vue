<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { TabsList, TabsRoot, TabsTrigger } from 'reka-ui'
import { CheckCircle2, RefreshCw, Wifi, XCircle } from '@lucide/vue'
import { getApiErrorMessage } from '../api'
import { useSources, useSystem, useToast } from '../composables'
import type { SourceItem, SourceTestResult } from '../types'
import PageHeader from '../components/features/PageHeader.vue'
import SectionHeader from '../components/features/SectionHeader.vue'
import SourceSettingsCard from '../components/features/SourceSettingsCard.vue'
import SourceCredentialsSection from '../components/features/SourceCredentialsSection.vue'
import AppSwitch from '../components/ui/AppSwitch.vue'
import ErrorAlert from '../components/ui/ErrorAlert.vue'

defineOptions({ inheritAttrs: false })
defineEmits<{ (e: 'toggle-sidebar'): void }>()

const CAPABILITY_LABELS: Record<string, string> = {
  fetch_by_ref: '引用抓取',
  file_upload: '文件上传',
  sync_novel: '单篇同步',
  retry_failure: '失败重试',
  auth_pool: '凭据池',
  author_feed: '作者追更',
  lookup_entity: '实体查询',
  test_connection: '连接测试',
}

const route = useRoute()
const toast = useToast()
const { sources, loading, error, reload, updateConfig, testConnection, getBadge } = useSources()
const { systemConfig } = useSystem()
const globalProxySummary = computed(
  () => systemConfig.value?.global_proxy_url || '未设置（直连）',
)

const activeSourceKey = ref('')
const togglingEnabled = ref(false)
const testingSource = ref<string | null>(null)
const testResults = reactive<Record<string, SourceTestResult>>({})

const activeSource = computed<SourceItem | undefined>(() =>
  sources.value.find((item) => item.source === activeSourceKey.value),
)

watch(
  sources,
  (list) => {
    if (list.length === 0) {
      activeSourceKey.value = ''
      return
    }
    const querySource = typeof route.query.source === 'string' ? route.query.source : ''
    if (!activeSourceKey.value && querySource && list.some((s) => s.source === querySource)) {
      activeSourceKey.value = querySource
      return
    }
    if (!list.some((s) => s.source === activeSourceKey.value)) {
      activeSourceKey.value = list[0]!.source
    }
  },
  { immediate: true },
)

const activeCapabilities = computed(() => activeSource.value?.manifest.capabilities ?? [])
const supportsTestConnection = computed(() => activeCapabilities.value.includes('test_connection'))
const activeBadge = computed(() =>
  activeSource.value ? getBadge(activeSource.value.source) : null,
)
const activeTestResult = computed<SourceTestResult | undefined>(() =>
  activeSource.value ? testResults[activeSource.value.source] : undefined,
)
const activeKinds = computed(() => activeSource.value?.manifest.credential_kinds ?? [])

async function handleToggleEnabled(nextEnabled: boolean) {
  const item = activeSource.value
  if (!item || togglingEnabled.value) return
  togglingEnabled.value = true
  try {
    const updated = await updateConfig(item.source, { enabled: nextEnabled })
    toast.success(`${updated.manifest.display_name} 已${updated.enabled ? '启用' : '禁用'}`)
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '切换启用状态失败'))
  } finally {
    togglingEnabled.value = false
  }
}

async function handleTestConnection() {
  const item = activeSource.value
  if (!item || testingSource.value) return
  testingSource.value = item.source
  try {
    const res = await testConnection(item.source)
    testResults[item.source] = res
    if (res.ok) toast.success(res.message || `${item.manifest.display_name} 连接正常`)
    else toast.error(res.message || `${item.manifest.display_name} 连接失败`)
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '测试连接失败'))
  } finally {
    testingSource.value = null
  }
}

function handleSaveSourceConfigPatch(
  source: string,
  configPatch: Record<string, unknown>,
): Promise<SourceItem> {
  return updateConfig(source, { config: configPatch })
}
</script>

<template>
  <div class="flex-1 flex flex-col min-w-0 bg-gray-50">
    <PageHeader title="书源管理" @toggle-sidebar="$emit('toggle-sidebar')" />

    <main class="w-full max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6 flex-grow">
      <SectionHeader :show-refresh="true" :loading="loading" @refresh="void reload()">
        <template #left>
          <TabsRoot
            v-if="sources.length > 0"
            :model-value="activeSourceKey"
            @update:model-value="activeSourceKey = String($event)"
          >
            <TabsList class="-mb-[1px] flex space-x-6 overflow-x-auto" aria-label="书源列表">
              <TabsTrigger
                v-for="item in sources"
                :key="item.source"
                :value="item.source"
                :data-testid="`source-tab-${item.source}`"
                class="inline-flex items-center gap-2 whitespace-nowrap py-4 px-1 border-b-2 font-medium text-sm transition-colors cursor-pointer focus:outline-none data-[state=active]:border-blue-500 data-[state=active]:text-blue-600 border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300"
              >
                <span
                  class="inline-block w-2 h-2 rounded-full shrink-0"
                  :class="item.enabled ? 'bg-green-500' : 'bg-gray-300'"
                />
                <span>{{ item.manifest.display_name }}</span>
                <span
                  v-if="item.manifest.credential_kinds && item.manifest.credential_kinds.length > 0"
                  class="inline-flex items-center px-1.5 py-0.5 rounded-full text-xs font-medium bg-gray-100 text-gray-600"
                >
                  {{ item.credential_count }}
                </span>
              </TabsTrigger>
            </TabsList>
          </TabsRoot>
        </template>
      </SectionHeader>

      <ErrorAlert :message="error" :retryable="true" @retry="void reload()" />

      <div
        v-if="loading && sources.length === 0"
        class="bg-white rounded-lg shadow border border-gray-200 p-12 flex flex-col items-center justify-center text-gray-500"
      >
        <RefreshCw class="w-6 h-6 animate-spin text-blue-500 mb-2" />
        <span>正在加载书源...</span>
      </div>

      <div
        v-else-if="!loading && sources.length === 0 && !error"
        class="bg-white rounded-lg shadow border border-gray-200 p-12 text-center text-gray-500"
      >
        暂无已注册的书源
      </div>

      <div v-else-if="activeSource" class="space-y-6">
        <section class="bg-white rounded-lg shadow border border-gray-200 p-6" data-testid="source-header-card">
          <div class="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
            <div class="space-y-2">
              <div class="flex flex-wrap items-center gap-2.5">
                <h2 class="text-lg font-semibold text-gray-900">{{ activeSource.manifest.display_name }}</h2>
                <span v-if="activeBadge" class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium" :class="activeBadge.class">
                  {{ activeBadge.label }}
                </span>
                <span class="text-xs font-mono text-gray-400">{{ activeSource.source }}</span>
              </div>
              <div v-if="activeCapabilities.length > 0" class="flex flex-wrap gap-1.5">
                <span v-for="cap in activeCapabilities" :key="cap" class="inline-flex items-center px-2 py-0.5 rounded-md text-xs font-medium bg-slate-100 text-slate-700">
                  {{ CAPABILITY_LABELS[cap] ?? cap }}
                </span>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-4 shrink-0">
              <div class="flex items-center gap-2.5">
                <span class="text-sm font-medium text-gray-700">启用该书源</span>
                <AppSwitch
                  :model-value="activeSource.enabled"
                  :disabled="togglingEnabled"
                  aria-label="启用该书源"
                  data-testid="source-enabled-switch"
                  @update:model-value="void handleToggleEnabled($event)"
                />
              </div>
              <button
                v-if="supportsTestConnection"
                type="button"
                :disabled="testingSource === activeSource.source"
                data-testid="source-test-btn"
                class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-md border border-gray-300 bg-white text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50 cursor-pointer shadow-sm"
                @click="void handleTestConnection()"
              >
                <RefreshCw v-if="testingSource === activeSource.source" class="w-4 h-4 animate-spin text-blue-600" />
                <Wifi v-else class="w-4 h-4 text-gray-500" />
                <span>{{ testingSource === activeSource.source ? '测试中…' : '测试连接' }}</span>
              </button>
            </div>
          </div>

          <div
            v-if="activeTestResult"
            data-testid="source-test-result"
            class="mt-4 rounded-md border p-3 text-sm flex flex-wrap items-center justify-between gap-2"
            :class="activeTestResult.ok ? 'bg-green-50 border-green-200 text-green-800' : 'bg-red-50 border-red-200 text-red-800'"
          >
            <div class="flex items-center gap-2 min-w-0">
              <CheckCircle2 v-if="activeTestResult.ok" class="w-4 h-4 shrink-0 text-green-600" />
              <XCircle v-else class="w-4 h-4 shrink-0 text-red-600" />
              <span class="font-medium break-words">{{ activeTestResult.message || (activeTestResult.ok ? '连接成功' : '连接失败') }}</span>
              <span v-if="activeTestResult.account_summary" class="text-xs opacity-85">（{{ activeTestResult.account_summary }}）</span>
            </div>
            <span v-if="activeTestResult.latency_ms != null" class="text-xs font-mono opacity-80 shrink-0">
              {{ Math.round(activeTestResult.latency_ms) }} ms
            </span>
          </div>
        </section>

        <SourceSettingsCard
          v-if="['pixiv', 'esj', 'local'].includes(activeSource.source)"
          :source="activeSource"
          :global-proxy-summary="globalProxySummary"
          :save-config="handleSaveSourceConfigPatch"
        />

        <SourceCredentialsSection
          v-if="activeKinds.length > 0"
          :source="activeSource.source"
          :kinds="activeKinds"
        />
      </div>
    </main>
  </div>
</template>
