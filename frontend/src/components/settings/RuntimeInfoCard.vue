<script setup lang="ts">
import { Server } from '@lucide/vue'
import type { SystemRuntimeInfo } from '../../types'
import HelpTooltip from '../ui/HelpTooltip.vue'
import SettingCard from '../ui/SettingCard.vue'

defineProps<{
  info: SystemRuntimeInfo
}>()
</script>

<template>
  <SettingCard title="运行环境" data-testid="settings-runtime-card">
    <template #icon>
      <Server class="w-4 h-4 text-gray-500" />
    </template>
    <template #title-extra>
      <HelpTooltip
        label="配置说明"
        text="以下为部署层只读参数，通过 config.yaml、COPIXIV_ 环境变量或 systemd 单元配置"
      />
    </template>

    <dl class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 text-xs">
      <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
        <dt class="text-gray-500 shrink-0">存储目录</dt>
        <dd class="font-mono text-gray-800 truncate" :title="info.download_dir">{{ info.download_dir }}</dd>
      </div>
      <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
        <dt class="text-gray-500 shrink-0">备份目录</dt>
        <dd class="font-mono text-gray-800 truncate" :title="info.backup_dir">{{ info.backup_dir }}</dd>
      </div>
      <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
        <dt class="text-gray-500 shrink-0">任务时区</dt>
        <dd class="font-mono text-gray-800 truncate">{{ info.cron_timezone }}</dd>
      </div>
      <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
        <dt class="text-gray-500 shrink-0">监听地址</dt>
        <dd class="font-mono text-gray-800 truncate">{{ info.bind_host }}:{{ info.port }}</dd>
      </div>
      <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
        <dt class="text-gray-500 shrink-0">允许访问网段</dt>
        <dd class="font-mono text-gray-800 truncate" :title="(info.allowed_cidrs ?? []).join(', ') || '无'">
          {{ (info.allowed_cidrs ?? []).join(', ') || '无' }}
        </dd>
      </div>
      <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
        <dt class="text-gray-500 shrink-0">已启用书源</dt>
        <dd class="font-medium text-gray-800 truncate" :title="(info.enabled_sources ?? []).join('、') || '无'">
          {{ (info.enabled_sources ?? []).join('、') || '无' }}
        </dd>
      </div>
      <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2 sm:col-span-2 lg:col-span-3">
        <dt class="text-gray-500 shrink-0">允许访问域名</dt>
        <dd class="font-mono text-gray-800 truncate" :title="(info.allowed_hosts ?? []).join(', ') || '仅本机/网段'">
          {{ (info.allowed_hosts ?? []).join(', ') || '仅本机/网段' }}
        </dd>
      </div>
    </dl>
  </SettingCard>
</template>
