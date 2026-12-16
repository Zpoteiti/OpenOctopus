export function formatCompactTokens(value: number, locale = 'en'): string {
  const safe = Number.isFinite(value) && value > 0 ? value : 0
  if (safe < 1_000) return safe.toLocaleString(locale)
  if (safe < 1_000_000) return `${(safe / 1_000).toFixed(1)}K`
  if (safe < 1_000_000_000) return `${(safe / 1_000_000).toFixed(1)}M`
  return `${(safe / 1_000_000_000).toFixed(2)}B`
}

export function formatDurationMs(ms: number): string {
  const safe = Number.isFinite(ms) && ms > 0 ? Math.round(ms) : 0
  if (safe === 0) return '—'
  const totalSeconds = Math.max(1, Math.round(safe / 1000))
  const hours = Math.floor(totalSeconds / 3600)
  const minutes = Math.floor((totalSeconds % 3600) / 60)
  const seconds = totalSeconds % 60
  if (hours > 0) return `${hours}h ${minutes}m`
  if (minutes > 0) return `${minutes}m ${seconds}s`
  return `${seconds}s`
}

export function cacheHitPercent(inputTokens: number, cacheReadTokens: number): string {
  if (!Number.isFinite(inputTokens) || !Number.isFinite(cacheReadTokens) || inputTokens <= 0 || cacheReadTokens <= 0) {
    return '—'
  }
  const pct = Math.min(100, Math.max(0, (cacheReadTokens / inputTokens) * 100))
  return `${pct.toFixed(1)}%`
}
