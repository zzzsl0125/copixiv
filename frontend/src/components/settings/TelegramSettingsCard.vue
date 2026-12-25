<script setup lang="ts">
import { ref, watch } from 'vue'
import { Bell, CheckCircle2, RefreshCw, RotateCcw, Save, Send, XCircle } from '@lucide/vue'
import { getApiErrorMessage } from '../../api'
import { useConfirm, useToast } from '../../composables'
import { INPUT_CLS } from '../../lib/ui'
import type {
  SystemConfig,
  SystemConfigUpdate,
  TelegramTestRequest,
  TelegramTestResponse,
} from '../../types'
import AppSwitch from '../ui/AppSwitch.vue'
import SettingCard from '../ui/SettingCard.vue'
import SettingRow from '../ui/SettingRow.vue'

const props = defineProps<{
  config: SystemConfig
  save: (patch: SystemConfigUpdate) => Promise<SystemConfig>
  testTelegram: (body?: TelegramTestRequest) => Promise<TelegramTestResponse>
  testing: boolean
}>()

const toast = useToast()
const { confirm } = useConfirm()
const enabled = ref(false)
const botToken = ref('')
const chatId = ref('')
const saving = ref(false)
const toggling = ref(false)
const formError = ref('')
const testResult = ref<TelegramTestResponse | null>(null)

function syncFromProps() {
  enabled.value = props.config.telegram_enabled
  botToken.value = ''
  chatId.value = props.config.telegram_chat_id
  formError.value = ''
}

// Sync switch, chat ID, and token independently so toggling the switch or clearing
// the token never wipes unsaved edits in the other fields.
watch(
  () => props.config.telegram_enabled,
  (next) => {
    enabled.value = next
  },
  { immediate: true },
)

watch(
  () => props.config.telegram_chat_id,
  (next) => {
    chatId.value = next
    formError.value = ''
  },
  { immediate: true },
)

watch(
  () => props.config.telegram_bot_token_configured,
  () => {
    botToken.value = ''
    formError.value = ''
  },
  { immediate: true },
)

async function handleToggleEnabled(next: boolean) {
  if (toggling.value) return
  const prev = enabled.value
  enabled.value = next
  toggling.value = true
  try {
    await props.save({ telegram_enabled: next })
    toast.success(next ? '已启用 Telegram 通知' : '已关闭 Telegram 通知')
  } catch (err: unknown) {
    enabled.value = prev
    toast.error(getApiErrorMessage(err, '切换通知开关失败'))
  } finally {
    toggling.value = false
  }
}

async function handleSave() {
  if (saving.value) return
  formError.value = ''
  const patch: SystemConfigUpdate = {
    telegram_chat_id: chatId.value.trim(),
  }
  if (botToken.value !== '') {
    const trimmedToken = botToken.value.trim()
    if (!trimmedToken) {
      formError.value = 'Telegram Bot Token 不能为空白'
      return
    }
    patch.telegram_bot_token = trimmedToken
  }
  saving.value = true
  try {
    await props.save(patch)
    botToken.value = ''
    toast.success('Telegram 通知配置已保存')
  } catch (err: unknown) {
    formError.value = getApiErrorMessage(err, '保存 Telegram 配置失败')
  } finally {
    saving.value = false
  }
}

async function handleClearToken() {
  if (saving.value) return
  const confirmed = await confirm({
    title: '清除 Bot Token',
    description: '确定要清除已保存的 Telegram Bot Token 吗？清除后将无法发送通知。',
    confirmText: '确认清除',
    variant: 'danger',
  })
  if (!confirmed) return
  saving.value = true
  try {
    await props.save({ clear_telegram_bot_token: true })
    botToken.value = ''
    toast.success('已清除 Bot Token')
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '清除 Bot Token 失败'))
  } finally {
    saving.value = false
  }
}

async function handleTest() {
  if (props.testing) return
  try {
    const res = await props.testTelegram({
      bot_token: botToken.value.trim() || undefined,
      chat_id: chatId.value.trim() || undefined,
    })
    testResult.value = res
  } catch (err: unknown) {
    const message = getApiErrorMessage(err, '测试通知发送失败')
    testResult.value = { ok: false, message, latency_ms: null }
  }
}
</script>

<template>
  <SettingCard title="消息通知（Telegram）" data-testid="settings-telegram-card">
    <template #icon>
      <Bell class="w-4 h-4 text-indigo-600" />
    </template>
    <template #title-extra>
      <span
        class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium"
        :class="config.telegram_enabled ? 'bg-green-100 text-green-800' : 'bg-gray-100 text-gray-600'"
      >
        {{ config.telegram_enabled ? '已启用' : '未启用' }}
      </span>
    </template>
    <template #actions>
      <div class="flex flex-wrap items-center gap-2">
        <button
          type="button"
          :disabled="testing"
          data-testid="test-telegram-btn"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-gray-300 bg-white text-xs font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50 cursor-pointer"
          @click="void handleTest()"
        >
          <RefreshCw v-if="testing" class="w-3.5 h-3.5 animate-spin text-blue-600" />
          <Send v-else class="w-3.5 h-3.5 text-gray-500" />
          {{ testing ? '发送中…' : '测试通知' }}
        </button>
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
          data-testid="save-telegram-btn"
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
        label="通知渠道总开关"
        layout="switch"
        help="即时生效：全局启用或关闭 Telegram 消息推送"
      >
        <AppSwitch
          :model-value="enabled"
          :disabled="toggling"
          data-testid="switch-telegram-enabled"
          aria-label="通知渠道总开关"
          @update:model-value="void handleToggleEnabled($event)"
        />
      </SettingRow>

      <SettingRow label="Bot Token" for-id="setting-telegram-token" help="留空不修改已保存凭据">
        <div class="flex items-center gap-2 w-full">
          <input
            id="setting-telegram-token"
            v-model="botToken"
            type="password"
            autocomplete="new-password"
            data-testid="input-telegram-token"
            :placeholder="
              config.telegram_bot_token_configured
                ? `已配置（${config.telegram_bot_token}），输入新值覆盖`
                : '例如 123456:ABC-DEF...'
            "
            :class="`${INPUT_CLS} font-mono`"
          />
          <button
            v-if="config.telegram_bot_token_configured"
            type="button"
            data-testid="clear-telegram-token-btn"
            :disabled="saving"
            class="px-2 py-1 rounded text-xs font-medium text-red-600 hover:bg-red-50 border border-red-200 shrink-0 cursor-pointer"
            @click="void handleClearToken()"
          >
            清除
          </button>
        </div>
      </SettingRow>

      <SettingRow label="Chat ID" for-id="setting-telegram-chat-id" help="接收通知的用户、群组或频道 ID">
        <input
          id="setting-telegram-chat-id"
          v-model="chatId"
          type="text"
          data-testid="input-telegram-chat-id"
          placeholder="例如 5947378292"
          :class="`${INPUT_CLS} font-mono`"
        />
      </SettingRow>
    </div>

    <div
      v-if="testResult"
      data-testid="telegram-test-result"
      class="mt-3 rounded-md border px-3 py-2 text-xs flex flex-wrap items-center justify-between gap-2"
      :class="testResult.ok ? 'bg-green-50 border-green-200 text-green-800' : 'bg-red-50 border-red-200 text-red-800'"
    >
      <div class="flex items-center gap-1.5 min-w-0">
        <CheckCircle2 v-if="testResult.ok" class="w-3.5 h-3.5 shrink-0 text-green-600" />
        <XCircle v-else class="w-3.5 h-3.5 shrink-0 text-red-600" />
        <span class="break-all">{{ testResult.message }}</span>
      </div>
      <span v-if="testResult.latency_ms != null" class="font-mono opacity-80 shrink-0">
        {{ testResult.latency_ms }} ms
      </span>
    </div>
  </SettingCard>
</template>
