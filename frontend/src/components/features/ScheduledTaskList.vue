<script setup lang="ts">
import { computed } from 'vue'
import { Bell, BellOff, Edit, Play, Square, Trash2, Zap } from '@lucide/vue'
import DraggableTable, { type TableColumn } from './DraggableTable.vue'
import SourceBadge from '../ui/SourceBadge.vue'
import StatusBadgeButton from '../ui/StatusBadgeButton.vue'
import { formatCronZh } from '../../lib/cron'
import type { ScheduledTask } from '../../types'

const props = defineProps<{
  tasks: ScheduledTask[]
  loading: boolean
  runningIds?: ReadonlySet<number>
  methodSourceMap?: ReadonlyMap<string, string | null>
}>()

const emit = defineEmits<{
  edit: [task: ScheduledTask]
  delete: [id: number]
  toggle: [task: ScheduledTask]
  'toggle-notify': [task: ScheduledTask]
  run: [task: ScheduledTask]
  reorder: [tasks: ScheduledTask[]]
}>()

const columns: TableColumn[] = [
  { key: 'name', label: '名称' },
  { key: 'cron', label: '时间' },
  { key: 'status', label: '状态' },
  { key: 'notify', label: '通知' },
  { key: 'actions', label: '操作', align: 'right' },
]

const isRunning = (task: ScheduledTask) => props.runningIds?.has(task.id) ?? false

const hasMethodCatalog = computed(
  () => Boolean(props.methodSourceMap && props.methodSourceMap.size > 0),
)
const isRemovedMethod = (taskName: string): boolean =>
  hasMethodCatalog.value && !props.methodSourceMap!.has(taskName)
const taskSourceScope = (taskName: string): string | null =>
  props.methodSourceMap?.get(taskName) ?? null
</script>

<template>
  <div>
    <DraggableTable
      :items="tasks"
      :columns="columns"
      :loading="loading"
      empty-text="暂无计划任务"
      @reorder="emit('reorder', $event)"
    >
      <template #name="{ item: task }">
        <div class="text-sm font-medium text-gray-900">{{ task.name }}</div>
        <div class="flex items-center gap-2 mt-1">
          <span class="text-xs text-gray-500 font-mono">{{ task.task }}</span>
          <template v-if="hasMethodCatalog">
            <span
              v-if="isRemovedMethod(task.task)"
              class="px-1.5 py-0.5 text-[11px] leading-none font-medium rounded border bg-amber-50 text-amber-700 border-amber-200"
            >
              已移除
            </span>
            <SourceBadge
              v-else-if="taskSourceScope(task.task)"
              :source="taskSourceScope(task.task)!"
              variant="list"
              use-display-name
              suffix="专用"
            />
            <span
              v-else
              class="px-1.5 py-0.5 text-[11px] leading-none font-medium rounded border bg-gray-100 text-gray-700 border-gray-200"
            >
              通用
            </span>
          </template>
        </div>
      </template>
      <template #cron="{ item: task }">
        <div class="text-sm font-medium text-gray-900" :title="task.cron">
          {{ formatCronZh(task.cron) }}
        </div>
      </template>
      <template #status="{ item: task }">
        <StatusBadgeButton :active="task.is_enabled" @click="emit('toggle', task)">
          <template v-if="task.is_enabled"><Play class="w-3 h-3 mr-1" /> 已启用</template>
          <template v-else><Square class="w-3 h-3 mr-1" /> 已停用</template>
        </StatusBadgeButton>
      </template>
      <template #notify="{ item: task }">
        <StatusBadgeButton
          :active="task.notify"
          data-testid="toggle-task-notify"
          :aria-label="task.notify ? '关闭该任务通知' : '开启该任务通知'"
          :title="task.notify ? '完成后发送通知' : '完成后不发送通知'"
          @click="emit('toggle-notify', task)"
        >
          <template v-if="task.notify"><Bell class="w-3 h-3 mr-1" /> 通知</template>
          <template v-else><BellOff class="w-3 h-3 mr-1" /> 不通知</template>
        </StatusBadgeButton>
      </template>
      <template #actions="{ item: task }">
        <div class="flex items-center justify-end space-x-2">
          <button
            @click="emit('run', task)"
            :disabled="isRunning(task)"
            :title="isRunning(task) ? '入队中…' : '立即运行'"
            class="inline-flex items-center px-2.5 py-1.5 border border-orange-200 shadow-sm text-xs font-medium rounded text-orange-700 bg-orange-50 hover:bg-orange-100 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-orange-500 transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
          >
            <Zap class="w-4 h-4 mr-1" /> 运行
          </button>
          <button
            @click="emit('edit', task)"
            class="inline-flex items-center px-2.5 py-1.5 border border-blue-200 shadow-sm text-xs font-medium rounded text-blue-700 bg-blue-50 hover:bg-blue-100 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 transition-colors cursor-pointer"
            title="编辑"
          >
            <Edit class="w-4 h-4 mr-1" /> 编辑
          </button>
          <button
            @click="emit('delete', task.id)"
            class="inline-flex items-center px-2.5 py-1.5 border border-red-200 shadow-sm text-xs font-medium rounded text-red-700 bg-red-50 hover:bg-red-100 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-red-500 transition-colors cursor-pointer"
            title="删除"
          >
            <Trash2 class="w-4 h-4 mr-1" /> 删除
          </button>
        </div>
      </template>
    </DraggableTable>
  </div>
</template>
