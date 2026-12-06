/** System & search history types — thin aliases over the generated schemas. */
import type { components } from './api.generated'

type S = components['schemas']

export type LikeFilterTier = S['LikeFilterTierSchema']
export type SystemConfig = S['SystemConfigResponse']
export type SystemConfigUpdate = S['SystemConfigUpdate']
export type SystemRuntimeInfo = S['SystemRuntimeInfo']
export type TelegramTestRequest = S['TelegramTestRequest']
export type TelegramTestResponse = S['TelegramTestResponse']
export type SearchHistory = S['SearchHistoryResponse']
