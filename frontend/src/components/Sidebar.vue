<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  CalendarClock,
  Clock,
  Compass,
  FileText,
  Heart,
  Library,
  ListChecks,
  RotateCcw,
  Shuffle,
  SlidersHorizontal,
  Star,
  Tags,
} from '@lucide/vue'
import type { SectionId } from '../config'
import type { NovelFilters } from '../types'
import type { SourceShelfDef } from '../types/sources'
import { useNovelQueryState, useNovelShellState, useSystem } from '../composables'
import { useSources } from '../composables/useSources'
import { buildLikeFilterOptions, buildTextFilterOptions } from '../lib/filterTiers'
import { getShelfIcon } from './icons/sourceIcons'
import SidebarNavGroup from './ui/SidebarNavGroup.vue'
import SteppedFilterBar from './ui/SteppedFilterBar.vue'

defineProps<{
  isOpen: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
}>()

const route = useRoute()
const router = useRouter()
const { filters, activeSection, navigateToSection, navigateToShelf, updateFilters } =
  useNovelQueryState()
const { isBatchMode, isInCollectionView, enterBatchMode, toggleBatchMode } = useNovelShellState()
const { shelves } = useSources()
const { likeTiers, textTiers } = useSystem()

const browseExpanded = ref(true)
const shelvesExpanded = ref(true)
const configExpanded = ref(false)
const otherExpanded = ref(false)

const isNovelsRoute = computed(() => route.path === '/')
const currentKeyword = computed(() => filters.value.keyword.trim())

const isBrowseRouteActive = computed(
  () =>
    isNovelsRoute.value &&
    (activeSection.value === 'novels' ||
      activeSection.value === 'favourites' ||
      activeSection.value === 'special_follow'),
)
const isShelfRouteActive = computed(
  () =>
    isNovelsRoute.value &&
    shelves.value.some((entry) => currentKeyword.value === entry.shelf.keyword.trim()),
)
const CONFIG_PATHS = new Set(['/sources', '/tasks', '/tag-management', '/settings'])
const isConfigRouteActive = computed(() => CONFIG_PATHS.has(route.path))
const isOtherActive = computed(
  () => route.path === '/failed-novels' || (isNovelsRoute.value && isBatchMode.value),
)

const minLikeOptions = computed(() => buildLikeFilterOptions(likeTiers.value))
const minTextOptions = computed(() => buildTextFilterOptions(textTiers.value))

const handleSectionClick = (section: SectionId) => {
  void navigateToSection(section)
  emit('close')
}

const handleDynamicShelfClick = (shelf: SourceShelfDef) => {
  void navigateToShelf(shelf)
  emit('close')
}

const updateFilter = <K extends keyof NovelFilters>(key: K, value: NovelFilters[K]) => {
  void updateFilters({ [key]: value })
}

const handleSortFieldClick = (field: 'like' | 'id' | 'random') => {
  if (field === 'random') {
    if (!isInCollectionView.value) {
      updateFilter('order_by', 'random')
    }
    return
  }
  if (filters.value.order_by === field) {
    const nextDir = filters.value.order_direction === 'ASC' ? 'DESC' : 'ASC'
    updateFilter('order_direction', nextDir)
    return
  }
  updateFilter('order_by', field)
}

const toggleSortDirection = () => {
  if (filters.value.order_by === 'random') return
  const nextDir = filters.value.order_direction === 'ASC' ? 'DESC' : 'ASC'
  updateFilter('order_direction', nextDir)
}

/**
 * 批量操作：与「阅览」一栏按钮一致——不在小说页时先跳回 '/'。
 * 离页点击只进不退，留在小说页时切换开关。
 */
const handleBatchClick = () => {
  if (route.path !== '/') {
    void router.push('/')
    if (!isBatchMode.value) enterBatchMode()
  } else {
    toggleBatchMode()
  }
  emit('close')
}

const navItemClass = (isActive: boolean) => [
  'group flex items-center justify-center px-3 py-1.5 text-sm font-medium text-gray-700 hover:text-gray-900 hover:bg-gray-50 rounded-md transition-colors',
  isActive ? 'bg-gray-100 text-gray-900' : '',
]
const navIconClass = 'mr-3 h-4.5 w-4.5 text-gray-400 group-hover:text-gray-500 shrink-0'
</script>

<template>
  <div
    v-if="isOpen"
    class="fixed inset-0 bg-gray-900/30 z-20 md:hidden transition-opacity"
    @click="$emit('close')"
  ></div>

  <div
    :class="[
      isOpen ? 'translate-x-0' : '-translate-x-full',
      'fixed inset-y-0 left-0 z-30 w-72 bg-white shadow-xl transform transition-transform duration-300 ease-in-out md:translate-x-0 md:sticky md:top-0 md:h-screen md:shrink-0 flex flex-col',
    ]"
  >
    <div class="flex-1 overflow-y-auto px-6 py-5">
      <nav class="space-y-1 mb-5">
        <!-- 阅览（默认展开） -->
        <SidebarNavGroup
          v-model="browseExpanded"
          title="阅览"
          toggle-test-id="nav-group-browse-toggle"
          :has-active-child="isBrowseRouteActive"
          first
        >
          <button
            type="button"
            :class="[navItemClass(isNovelsRoute && activeSection === 'novels'), 'w-full']"
            data-testid="nav-novels"
            @click="handleSectionClick('novels')"
          >
            <Compass :class="navIconClass" /> 随机发现
          </button>
          <button
            type="button"
            :class="[navItemClass(isNovelsRoute && activeSection === 'favourites'), 'w-full']"
            data-testid="nav-favourites"
            @click="handleSectionClick('favourites')"
          >
            <Heart :class="navIconClass" /> 我的收藏
          </button>
          <button
            type="button"
            :class="[navItemClass(isNovelsRoute && activeSection === 'special_follow'), 'w-full']"
            data-testid="nav-special-follow"
            @click="handleSectionClick('special_follow')"
          >
            <Star :class="navIconClass" /> 特别关注
          </button>
        </SidebarNavGroup>

        <!-- 书架（默认展开） -->
        <SidebarNavGroup
          v-if="shelves.length > 0"
          v-model="shelvesExpanded"
          title="书架"
          toggle-test-id="nav-group-shelves-toggle"
          :has-active-child="isShelfRouteActive"
        >
          <button
            v-for="entry in shelves"
            :key="entry.source"
            type="button"
            :class="[
              navItemClass(isNovelsRoute && currentKeyword === entry.shelf.keyword.trim()),
              'w-full',
            ]"
            :data-testid="`nav-shelf-${entry.source}`"
            @click="handleDynamicShelfClick(entry.shelf)"
          >
            <component :is="getShelfIcon(entry.shelf.icon, entry.source)" :class="navIconClass" />
            {{ entry.shelf.label || entry.displayName }}
          </button>
        </SidebarNavGroup>

        <!-- 配置（默认折叠） -->
        <SidebarNavGroup
          v-model="configExpanded"
          title="配置"
          toggle-test-id="nav-group-config-toggle"
          :has-active-child="isConfigRouteActive"
        >
          <router-link
            to="/sources"
            :class="navItemClass(route.path === '/sources')"
            data-testid="nav-sources"
            @click="$emit('close')"
          >
            <Library :class="navIconClass" /> 书源管理
          </router-link>
          <router-link
            to="/tasks"
            :class="navItemClass(route.path === '/tasks')"
            @click="$emit('close')"
          >
            <CalendarClock :class="navIconClass" /> 任务管理
          </router-link>
          <router-link
            to="/tag-management"
            :class="navItemClass(route.path === '/tag-management')"
            @click="$emit('close')"
          >
            <Tags :class="navIconClass" /> 标签管理
          </router-link>
          <router-link
            to="/settings"
            :class="navItemClass(route.path === '/settings')"
            data-testid="nav-settings"
            @click="$emit('close')"
          >
            <SlidersHorizontal :class="navIconClass" /> 其他设置
          </router-link>
        </SidebarNavGroup>

        <!-- 其他（默认折叠） -->
        <SidebarNavGroup
          v-model="otherExpanded"
          title="其他"
          toggle-test-id="nav-group-other-toggle"
          :has-active-child="isOtherActive"
        >
          <router-link
            to="/failed-novels"
            :class="navItemClass(route.path === '/failed-novels')"
            @click="$emit('close')"
          >
            <AlertTriangle :class="navIconClass" />
            失败记录
          </router-link>
          <button
            type="button"
            data-testid="nav-batch-mode"
            class="group w-full flex items-center justify-center px-3 py-1.5 text-sm font-medium rounded-md transition-colors cursor-pointer"
            :class="
              isNovelsRoute && isBatchMode
                ? 'bg-blue-500 text-white'
                : 'text-gray-700 hover:text-gray-900 hover:bg-gray-50'
            "
            @click="handleBatchClick"
          >
            <ListChecks
              class="mr-3 h-4.5 w-4.5 shrink-0"
              :class="
                isNovelsRoute && isBatchMode ? 'text-white' : 'text-gray-400 group-hover:text-gray-500'
              "
            />
            批量操作
          </button>
        </SidebarNavGroup>
      </nav>

      <!-- 排序 & 筛选 -->
      <template v-if="isNovelsRoute">
        <div class="my-4 border-t border-gray-200"></div>

        <!-- 排序 -->
        <div class="mb-5 space-y-2.5">
          <div class="flex items-center justify-between gap-2">
            <h3 class="text-xs font-semibold text-gray-500 uppercase tracking-wider">排序</h3>
            <div class="flex items-center gap-1.5">
              <button
                type="button"
                data-testid="sort-direction-toggle"
                :disabled="filters.order_by === 'random'"
                class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border border-gray-200 bg-gray-50 text-xs font-medium text-gray-600 hover:bg-gray-100 hover:text-gray-900 disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer transition-colors"
                :title="filters.order_direction === 'ASC' ? '切换为降序' : '切换为升序'"
                @click="toggleSortDirection"
              >
                <ArrowUp v-if="filters.order_direction === 'ASC'" class="w-3 h-3" />
                <ArrowDown v-else class="w-3 h-3" />
                <span>{{ filters.order_direction === 'ASC' ? '升序' : '降序' }}</span>
              </button>
              <button
                type="button"
                data-testid="filter-reset-btn"
                class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border border-gray-200 bg-white text-xs font-medium text-gray-600 hover:bg-gray-100 hover:text-gray-900 cursor-pointer transition-colors"
                title="恢复随机发现默认排序与筛选"
                @click="handleSectionClick('novels')"
              >
                <RotateCcw class="w-3 h-3" />
                <span>重置</span>
              </button>
            </div>
          </div>

          <div
            class="bg-gray-100/90 p-1 rounded-lg grid grid-cols-3 gap-0.5"
            role="group"
            aria-label="排序方式"
          >
            <button
              type="button"
              data-testid="sort-by-like"
              class="inline-flex items-center justify-center gap-1.5 py-1.5 rounded-md text-xs transition-all cursor-pointer"
              :class="
                filters.order_by === 'like'
                  ? 'bg-white text-gray-900 shadow-xs font-semibold'
                  : 'text-gray-600 hover:text-gray-900 font-medium'
              "
              @click="handleSortFieldClick('like')"
            >
              <Heart class="w-3.5 h-3.5" />
              <span>点赞</span>
            </button>
            <button
              type="button"
              data-testid="sort-by-id"
              class="inline-flex items-center justify-center gap-1.5 py-1.5 rounded-md text-xs transition-all cursor-pointer"
              :class="
                filters.order_by === 'id'
                  ? 'bg-white text-gray-900 shadow-xs font-semibold'
                  : 'text-gray-600 hover:text-gray-900 font-medium'
              "
              @click="handleSortFieldClick('id')"
            >
              <Clock class="w-3.5 h-3.5" />
              <span>时间</span>
            </button>
            <button
              type="button"
              data-testid="sort-by-random"
              :disabled="isInCollectionView"
              class="inline-flex items-center justify-center gap-1.5 py-1.5 rounded-md text-xs transition-all cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
              :class="
                filters.order_by === 'random'
                  ? 'bg-white text-gray-900 shadow-xs font-semibold'
                  : 'text-gray-600 hover:text-gray-900 font-medium'
              "
              @click="handleSortFieldClick('random')"
            >
              <Shuffle class="w-3.5 h-3.5" />
              <span>随机</span>
            </button>
          </div>
        </div>

        <!-- 筛选（最低点赞优先于最低字数） -->
        <h3 class="text-xs font-semibold text-gray-500 uppercase tracking-wider mb-2.5">筛选</h3>
        <div class="space-y-4">
          <SteppedFilterBar
            label="最低点赞"
            test-id="filter-min-like"
            :model-value="filters.min_like"
            :options="minLikeOptions"
            @update:model-value="updateFilter('min_like', $event)"
          >
            <template #icon>
              <Heart class="w-3.5 h-3.5 text-gray-400" />
            </template>
          </SteppedFilterBar>

          <SteppedFilterBar
            label="最低字数"
            test-id="filter-min-text"
            :model-value="filters.min_text"
            :options="minTextOptions"
            @update:model-value="updateFilter('min_text', $event)"
          >
            <template #icon>
              <FileText class="w-3.5 h-3.5 text-gray-400" />
            </template>
          </SteppedFilterBar>
        </div>
      </template>
    </div>
  </div>
</template>
