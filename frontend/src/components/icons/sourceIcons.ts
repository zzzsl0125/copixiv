import type { Component } from 'vue'
import { BookMarked, BookOpen, Globe, HardDrive, Sparkles, Upload } from '@lucide/vue'
import IconPixiv from './IconPixiv.vue'

export const SHELF_ICONS: Record<string, Component> = {
  pixiv: IconPixiv,
  'hard-drive': HardDrive,
  'book-marked': BookMarked,
  sparkles: Sparkles,
  globe: Globe,
  upload: Upload,
  book: BookOpen,
}

const SOURCE_FALLBACK_ICONS: Record<string, Component> = {
  pixiv: IconPixiv,
  local: HardDrive,
  esj: BookMarked,
}

export function getShelfIcon(icon?: string | null, source?: string | null): Component {
  if (icon && icon in SHELF_ICONS) {
    return SHELF_ICONS[icon]!
  }
  if (source && source in SOURCE_FALLBACK_ICONS) {
    return SOURCE_FALLBACK_ICONS[source]!
  }
  return BookOpen
}
