export { useNovels } from './useNovels'
export {
  useNovelQueryState,
  parseNovelQuery,
  buildNovelQuery,
  computeStructuredFilters,
  computeSearchFilters,
  canonicalFilterKey,
  type StructuredFilterScope,
  type FilterChipField,
} from './useNovelQueryState'
export {
  useProvideNovelShellState,
  useNovelShellState,
  type NovelShellState,
} from './useNovelShellState'
export { useSystem } from './useSystem'
export {
  useAutoSaveFields,
  blurOnEnter,
  parseNumericDraft,
  settingInputClass,
  type AutoSaveResult,
  type AutoSaveToastLike,
} from './useAutoSaveFields'
export {
  useSources,
  useSourceCredentials,
  sourceBadgeFor,
  isMaskedSecret,
  type DynamicShelfEntry,
  type SourceBadge,
} from './useSources'
export {
  useVirtualMasonry,
  MASONRY_GAP_PX,
  MASONRY_ESTIMATE_HEIGHT,
  type UseVirtualMasonryOptions,
} from './useVirtualMasonry'
export { useToast } from './useToast'
export { useConfirm, type ConfirmOptions } from './useConfirm'
export { useBatchMode, type BatchMode, type UseBatchModeOptions } from './useBatchMode'
export {
  useIdLookup,
  parseIdInput,
  formatIdLookupHint,
  ID_LOOKUP_DEBOUNCE_MS,
  type IdLookup,
  type IdLookupHint,
} from './useIdLookup'
