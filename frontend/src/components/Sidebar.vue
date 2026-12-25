<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  CalendarClock,
  ChevronDown,
  ChevronUp,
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
import { queryKeys, tagPreferenceApi } from '../api'
import type { SectionId } from '../config'
import type { NovelFilters, OrderBy } from '../types'
import { useNovelQueryState, useNovelShellState, useSystem } from '../composables'
import { useSources } from '../composables/useSources'
import { buildLikeFilterOptions, buildTextFilterOptions } from '../lib/filterTiers'
import SegmentedControl, { type SegmentedOption } from './ui/SegmentedControl.vue'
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
const {
  filters,
  activeSection,
  navigateToSection,
  updateFilters,
  resetSidebarFilters,
  toggleTagFilter,
  toggleOnlyFavouriteTags,
  hasCustomSidebarFilters,
} = useNovelQueryState()
const { isBatchMode, isInCollectionView, enterBatchMode, toggleBatchMode } = useNovelShellState()
const { enabledSources } = useSources()
const { likeTiers, textTiers } = useSystem()

const browseExpanded = ref(true)
const configExpanded = ref(true)
const otherExpanded = ref(true)

const isNovelsRoute = computed(() => route.path === '/')

const FAV_TAGS_COLLAPSED_LIMIT = 12
const favTagsExpanded = ref(false)

const tagPrefsQuery = useQuery({
  queryKey: queryKeys.tagPreferences(),
  queryFn: ({ signal }) => tagPreferenceApi.getTagPreferences(signal),
  staleTime: 60_000,
  enabled: isNovelsRoute,
})

const favouriteTags = computed(() =>
  (tagPrefsQuery.data.value ?? [])
    .filter((p) => p.preference === 'favourite')
    .slice()
    .sort((a, b) => a.sort_index - b.sort_index || a.id - b.id),
)

const visibleFavouriteTags = computed(() =>
  favTagsExpanded.value
    ? favouriteTags.value
    : favouriteTags.value.slice(0, FAV_TAGS_COLLAPSED_LIMIT),
)

const activeTagLowerSet = computed(
  () => new Set(filters.value.tags.map((t) => t.toLowerCase())),
)

const isFavTagActive = (tag: string) => activeTagLowerSet.value.has(tag.toLowerCase())

const isBrowseRouteActive = computed(
  () =>
    isNovelsRoute.value &&
    (activeSection.value === 'novels' ||
      activeSection.value === 'favourites' ||
      activeSection.value === 'special_follow'),
)
const CONFIG_PATHS = new Set(['/sources', '/tasks', '/tag-management', '/settings'])
const isConfigRouteActive = computed(() => CONFIG_PATHS.has(route.path))
const isOtherActive = computed(
  () => route.path === '/failed-novels' || (isNovelsRoute.value && isBatchMode.value),
)

const minLikeOptions = computed(() => buildLikeFilterOptions(likeTiers.value))
const minTextOptions = computed(() => buildTextFilterOptions(textTiers.value))
const sortOptions = computed<readonly SegmentedOption<OrderBy>[]>(() => [
  { value: 'like', label: '点赞', icon: Heart, testId: 'sort-by-like' },
  { value: 'create_time', label: '时间', icon: Clock, testId: 'sort-by-time' },
  {
    value: 'random',
    label: '随机',
    icon: Shuffle,
    disabled: isInCollectionView.value,
    testId: 'sort-by-random',
  },
])
const sourceOptions = computed<readonly SegmentedOption<string>[]>(() => [
  { value: '', label: '全部', testId: 'filter-source-all', title: '全部书源' },
  ...enabledSources.value.map((item) => ({
    value: item.source,
    label: item.manifest.shelf?.label || item.manifest.badge_label || item.manifest.display_name,
    testId: `filter-source-${item.source}`,
    title: item.manifest.display_name,
  })),
])

const handleSectionClick = (section: SectionId) => {
  void navigateToSection(section)
  emit('close')
}

const updateFilter = <K extends keyof NovelFilters>(key: K, value: NovelFilters[K]) => {
  void updateFilters({ [key]: value })
}

const handleSourceChange = (val: string) => {
  updateFilter('source', val || undefined)
}

const handleSortFieldClick = (field: 'like' | 'create_time' | 'random') => {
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

        <!-- 配置（默认展开） -->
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

        <!-- 其他（默认展开） -->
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

        <div class="space-y-4">
          <!-- 排序方式 -->
          <div class="space-y-1.5">
            <div class="flex items-center justify-between gap-2 text-xs">
              <span class="inline-flex items-center gap-1.5 font-medium text-gray-700">
                <ArrowUpDown class="w-3.5 h-3.5 text-gray-400" />
                <span>排序方式</span>
              </span>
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
            </div>

            <SegmentedControl
              :model-value="filters.order_by"
              :options="sortOptions"
              aria-label="排序方式"
              @select="handleSortFieldClick($event as 'like' | 'create_time' | 'random')"
            />
          </div>

          <!-- 最低点赞 -->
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

          <!-- 最低字数 -->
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

          <!-- 书源 -->
          <div v-if="sourceOptions.length > 2" class="space-y-1.5">
            <div class="flex items-center text-xs">
              <span class="inline-flex items-center gap-1.5 font-medium text-gray-700">
                <Library class="w-3.5 h-3.5 text-gray-400" />
                <span>书源</span>
              </span>
            </div>

            <SegmentedControl
              :model-value="filters.source ?? ''"
              :options="sourceOptions"
              aria-label="书源筛选"
              test-id="filter-source"
              @update:model-value="handleSourceChange"
            />
          </div>

          <!-- 喜爱标签 -->
          <div v-if="favouriteTags.length > 0" class="space-y-1.5" data-testid="sidebar-fav-tags-section">
            <div class="flex items-center justify-between gap-2 text-xs">
              <span class="inline-flex items-center gap-1.5 font-medium text-gray-700">
                <Tags class="w-3.5 h-3.5 text-gray-400" />
                <span>喜爱标签</span>
              </span>
              <button
                type="button"
                data-testid="filter-only-fav-tags"
                :aria-pressed="Boolean(filters.only_favourite_tags)"
                class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-xs font-medium cursor-pointer transition-colors"
                :class="
                  filters.only_favourite_tags
                    ? 'bg-blue-500 text-white border-blue-500 hover:bg-blue-600'
                    : 'bg-gray-50 text-gray-600 border-gray-200 hover:bg-gray-100 hover:text-gray-900'
                "
                title="仅显示包含至少一个喜爱标签的小说"
                @click="void toggleOnlyFavouriteTags()"
              >
                <span>仅看喜爱</span>
              </button>
            </div>

            <div class="flex flex-wrap gap-1.5" data-testid="sidebar-fav-tags">
              <button
                v-for="pref in visibleFavouriteTags"
                :key="pref.id"
                type="button"
                :data-testid="`sidebar-fav-tag-${pref.tag}`"
                :aria-pressed="isFavTagActive(pref.tag)"
                class="inline-flex items-center px-2 py-0.5 rounded-md border text-xs font-medium cursor-pointer transition-colors max-w-full truncate"
                :class="
                  isFavTagActive(pref.tag)
                    ? 'bg-blue-500 text-white border-blue-500 hover:bg-blue-600'
                    : 'bg-blue-50 text-blue-700 border-blue-200 hover:bg-blue-100'
                "
                :title="isFavTagActive(pref.tag) ? `取消标签筛选：${pref.tag}` : `按标签筛选：${pref.tag}`"
                @click="void toggleTagFilter(pref.tag)"
              >
                <span class="truncate">{{ pref.tag }}</span>
              </button>
            </div>

            <button
              v-if="favouriteTags.length > FAV_TAGS_COLLAPSED_LIMIT"
              type="button"
              data-testid="sidebar-fav-tags-toggle"
              class="inline-flex items-center gap-1 text-xs text-gray-500 hover:text-gray-800 cursor-pointer transition-colors"
              @click="favTagsExpanded = !favTagsExpanded"
            >
              <ChevronUp v-if="favTagsExpanded" class="w-3.5 h-3.5" />
              <ChevronDown v-else class="w-3.5 h-3.5" />
              <span>{{ favTagsExpanded ? '收起' : `展开全部 (${favouriteTags.length})` }}</span>
            </button>
          </div>
        </div>

        <button
          type="button"
          data-testid="filter-reset-btn"
          :disabled="!hasCustomSidebarFilters"
          class="mt-4 w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-md border border-gray-200 bg-white text-xs font-medium text-gray-600 hover:bg-gray-100 hover:text-gray-900 disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer transition-colors"
          title="恢复当前视图的默认排序与筛选"
          @click="void resetSidebarFilters()"
        >
          <RotateCcw class="w-3.5 h-3.5" />
          <span>重置排序与筛选</span>
        </button>
      </template>
    </div>
  </div>
</template>
