/**
 * General formatting and browser-download helpers.
 * Note: search queries use structured query params (`q`, `tags`, `author_id`,
 * `series_id`, `source_key`, `view`, `source`) instead of a semicolon DSL.
 */

/** Format a number: 10000+ displays as x.xw */
export function formatNumber(num?: number): string {
  if (!num) return '0'
  if (num >= 10000) return (num / 10000).toFixed(1) + 'w'
  return num.toString()
}

/**
 * Format an ISO timestamp as `YYYY-MM-DD` in the browser's local timezone.
 * Bare `YYYY-MM-DD` strings are returned unchanged to avoid UTC shift.
 */
export function formatLocalDate(iso?: string | null): string {
  if (!iso) return ''
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) return iso
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

/**
 * Trigger a browser download by navigating to a URL that is served with
 * `Content-Disposition: attachment`. Unlike blob: object URLs, a real
 * server URL works in in-app browsers / WebViews that lack blob-download
 * support, and the suggested filename comes from the server's header
 * (e.g. the novel title) instead of a random object-URL id.
 */
export function downloadUrl(url: string): void {
  const a = document.createElement('a')
  a.href = url
  a.target = '_blank'
  a.rel = 'noopener'
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
}
