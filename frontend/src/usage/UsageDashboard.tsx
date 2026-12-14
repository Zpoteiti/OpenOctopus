import {
  Activity,
  Award,
  BarChart3,
  Clock,
  Flame,
  Sparkles,
  Wrench,
  Zap,
} from 'lucide-react'
import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import type {
  CumulativeUsagePoint,
  DailyUsagePoint,
  UsageSummary,
  WeeklyUsagePoint,
} from '../api/types'
import { Card } from '../components/Page'
import { cn } from '../ui/cn'
import { cacheHitPercent, formatCompactTokens, formatDurationMs } from './format'

type ActivityTab = 'daily' | 'weekly' | 'cumulative'

interface HeatmapCell {
  key: string
  point: DailyUsagePoint | null
  level: 0 | 1 | 2 | 3 | 4
}

export function UsageDashboard({ usage }: { usage: UsageSummary }): ReactNode {
  const { i18n, t } = useTranslation()
  const locale = i18n.resolvedLanguage === 'zh-CN' ? 'zh-CN' : 'en'
  const [tab, setTab] = useState<ActivityTab>('daily')

  const reasoningLabel = useMemo(() => {
    if (!usage.most_used_reasoning_effort || usage.most_used_reasoning_share == null) return '—'
    const key = effortTranslationKey(usage.most_used_reasoning_effort)
    const name = key ? t(key) : usage.most_used_reasoning_effort
    const pct = Math.round(usage.most_used_reasoning_share * 100)
    return `${name} · ${pct}%`
  }, [t, usage.most_used_reasoning_effort, usage.most_used_reasoning_share])

  const sourceEntries = useMemo(() => (
    Object.entries(usage.source_tokens ?? {})
      .filter(([, tokens]) => tokens > 0)
      .sort((a, b) => b[1] - a[1])
  ), [usage.source_tokens])

  return (
    <div className="settings-stack">
      {/* KPI grid modeled after Codex mobile profile */}
      <section aria-label={t('usage.kpiSection')} className="space-y-3">
        <div className="grid grid-cols-2 gap-3">
          <KpiCard
            icon={<Zap className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />}
            label={t('usage.totalTokens')}
            value={formatCompactTokens(usage.total_tokens, locale)}
            title={usage.total_tokens.toLocaleString(locale)}
          />
          <KpiCard
            icon={<BarChart3 className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />}
            label={t('usage.peakDailyTokens')}
            value={formatCompactTokens(usage.peak_daily_tokens, locale)}
            title={usage.peak_daily_tokens.toLocaleString(locale)}
            sublabel={usage.peak_daily_date ?? undefined}
          />
          <KpiCard
            icon={<Flame className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />}
            label={t('usage.currentStreak')}
            value={t('usage.daysCount', { count: usage.current_streak_days })}
          />
          <KpiCard
            icon={<Award className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />}
            label={t('usage.longestStreak')}
            value={t('usage.daysCount', { count: usage.longest_streak_days })}
          />
        </div>

        <KpiCard
          icon={<Clock className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />}
          label={t('usage.longestTask')}
          value={formatDurationMs(usage.longest_task_ms)}
        />
      </section>

      {/* Token Activity Card (Daily heatmap / Weekly bar / Cumulative area) */}
      <Card
        title={t('usage.tokenActivity')}
        description={t('usage.timezoneNote', { timezone: usage.timezone })}
      >
        <div className="space-y-4">
          <div
            role="tablist"
            aria-label={t('usage.tokenActivity')}
            className="grid grid-cols-3 rounded-xl border border-[var(--border)] bg-[var(--surface-subtle)] p-1"
          >
            {(['daily', 'weekly', 'cumulative'] as const).map((item) => {
              const active = tab === item
              return (
                <button
                  key={item}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  onClick={() => setTab(item)}
                  className={cn(
                    'rounded-lg px-2 py-1.5 text-[12.5px] font-medium transition-colors sm:text-[13px]',
                    active
                      ? 'bg-[var(--surface)] text-[var(--ink)] shadow-[var(--shadow-sm)]'
                      : 'text-[var(--ink-secondary)] hover:text-[var(--ink)]',
                  )}
                >
                  {t(`usage.tab.${item}`)}
                </button>
              )
            })}
          </div>

          {tab === 'daily' ? <DailyHeatmap daily={usage.daily} locale={locale} /> : null}
          {tab === 'weekly' ? <WeeklyChart weekly={usage.weekly} locale={locale} /> : null}
          {tab === 'cumulative' ? <CumulativeChart cumulative={usage.cumulative} locale={locale} /> : null}
        </div>
      </Card>

      {/* Activity Insights Card */}
      <Card title={t('usage.activityInsights')}>
        <dl className="m-0 divide-y divide-[var(--border)]">
          <InsightRow
            icon={<Activity className="h-4 w-4 text-[var(--ink-muted)]" aria-hidden="true" />}
            label={t('usage.inputOutput')}
            value={`${formatCompactTokens(usage.input_tokens, locale)} / ${formatCompactTokens(usage.output_tokens, locale)}`}
          />
          <InsightRow
            icon={<Zap className="h-4 w-4 text-[var(--ink-muted)]" aria-hidden="true" />}
            label={t('usage.cacheHitRate')}
            value={cacheHitPercent(usage.input_tokens, usage.cache_read_tokens)}
          />
          <InsightRow
            icon={<Sparkles className="h-4 w-4 text-[var(--ink-muted)]" aria-hidden="true" />}
            label={t('usage.mostUsedReasoning')}
            value={reasoningLabel}
          />
          <InsightRow
            icon={<Wrench className="h-4 w-4 text-[var(--ink-muted)]" aria-hidden="true" />}
            label={t('usage.toolsUsed')}
            value={usage.distinct_tools_used.toLocaleString(locale)}
          />
          <InsightRow
            icon={<Wrench className="h-4 w-4 text-[var(--ink-muted)]" aria-hidden="true" />}
            label={t('usage.totalToolCalls')}
            value={usage.total_tool_calls.toLocaleString(locale)}
          />
          <InsightRow
            icon={<BarChart3 className="h-4 w-4 text-[var(--ink-muted)]" aria-hidden="true" />}
            label={t('usage.totalRequests')}
            value={usage.total_requests.toLocaleString(locale)}
            detail={sourceEntries.length ? (
              <div className="mt-1.5 flex flex-wrap justify-end gap-1.5">
                {sourceEntries.map(([sourceKey, tokens]) => (
                  <span
                    key={sourceKey}
                    className="rounded-md border border-[var(--border)] bg-[var(--sidebar)] px-2 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)]"
                  >
                    {t(`usage.source.${sourceKey}`, { defaultValue: sourceKey })} · {formatCompactTokens(tokens, locale)}
                  </span>
                ))}
              </div>
            ) : undefined}
          />
        </dl>
      </Card>
    </div>
  )
}

function KpiCard({
  icon,
  label,
  value,
  title,
  sublabel,
}: {
  icon: ReactNode
  label: string
  value: string
  title?: string
  sublabel?: string
}): ReactNode {
  return (
    <div className="rounded-2xl border border-[var(--border)] bg-[var(--surface)] px-4 py-3.5 shadow-[var(--shadow-sm)] sm:px-5 sm:py-4">
      <div className="flex items-baseline justify-between gap-2">
        <strong
          title={title}
          className="truncate text-[20px] font-semibold tracking-[-0.025em] text-[var(--ink)] tabular-nums sm:text-[23px]"
        >
          {value}
        </strong>
        {sublabel ? (
          <span className="shrink-0 font-mono text-[11px] text-[var(--ink-muted)]">
            {sublabel}
          </span>
        ) : null}
      </div>
      <div className="mt-1.5 flex items-center gap-1.5 text-[12.5px] text-[var(--ink-secondary)]">
        {icon}
        <span className="truncate">{label}</span>
      </div>
    </div>
  )
}

function InsightRow({
  icon,
  label,
  value,
  detail,
}: {
  icon: ReactNode
  label: string
  value: string
  detail?: ReactNode
}): ReactNode {
  return (
    <div className="flex items-start justify-between gap-4 py-3.5 first:pt-0 last:pb-0">
      <dt className="flex min-w-0 items-center gap-2.5 text-[13.5px] font-medium text-[var(--ink-secondary)]">
        {icon}
        <span className="truncate">{label}</span>
      </dt>
      <dd className="m-0 text-right">
        <strong className="block text-[13.5px] font-semibold text-[var(--ink)] tabular-nums">
          {value}
        </strong>
        {detail}
      </dd>
    </div>
  )
}

function DailyHeatmap({ daily, locale }: { daily: DailyUsagePoint[]; locale: string }): ReactNode {
  const { t } = useTranslation()
  const scrollRef = useRef<HTMLDivElement>(null)
  const latestActive = useMemo(() => {
    for (let i = daily.length - 1; i >= 0; i -= 1) {
      if (daily[i].total_tokens > 0 || daily[i].requests > 0) return daily[i]
    }
    return daily.at(-1) ?? null
  }, [daily])
  const [selectedDate, setSelectedDate] = useState<string | null>(null)
  const selected = useMemo(
    () => (selectedDate ? daily.find((pt) => pt.date === selectedDate) : undefined) ?? latestActive,
    [daily, latestActive, selectedDate],
  )

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollLeft = scrollRef.current.scrollWidth
    }
  }, [daily.length])

  const { columns, monthLabels } = useMemo(() => {
    const maxTokens = daily.reduce((best, item) => Math.max(best, item.total_tokens), 0)
    const cells: HeatmapCell[] = daily.map((point) => ({
      key: point.date,
      point,
      level: intensityLevel(point.total_tokens, maxTokens),
    }))
    while (cells.length % 7 !== 0) {
      cells.push({ key: `pad-${cells.length}`, point: null, level: 0 })
    }
    const cols: HeatmapCell[][] = []
    for (let idx = 0; idx < cells.length; idx += 7) {
      cols.push(cells.slice(idx, idx + 7))
    }
    const labels: Array<{ colIndex: number; label: string }> = []
    let lastMonth = ''
    cols.forEach((col, colIndex) => {
      const firstPoint = col.find((cell) => cell.point !== null)?.point
      if (!firstPoint) return
      const monthKey = firstPoint.date.slice(0, 7)
      if (monthKey !== lastMonth) {
        lastMonth = monthKey
        const parsed = new Date(`${firstPoint.date}T00:00:00Z`)
        const label = new Intl.DateTimeFormat(locale, { month: 'short', timeZone: 'UTC' }).format(parsed)
        if (!labels.length || colIndex - labels[labels.length - 1].colIndex >= 2) {
          labels.push({ colIndex, label })
        }
      }
    })
    return { columns: cols, monthLabels: labels }
  }, [daily, locale])

  const levelStyle = (level: 0 | 1 | 2 | 3 | 4, empty: boolean): string => {
    if (empty) return 'transparent'
    if (level === 0) return 'var(--surface-subtle)'
    if (level === 1) return 'color-mix(in srgb, var(--brand), transparent 72%)'
    if (level === 2) return 'color-mix(in srgb, var(--brand), transparent 48%)'
    if (level === 3) return 'color-mix(in srgb, var(--brand), transparent 22%)'
    return 'var(--brand)'
  }

  return (
    <div className="space-y-3">
      <div
        ref={scrollRef}
        className="overflow-x-auto pb-1"
        role="region"
        aria-label={t('usage.dailyHeatmap')}
      >
        <div className="inline-block min-w-full">
          <div
            className="grid grid-flow-col gap-1"
            style={{ gridTemplateColumns: `repeat(${Math.max(1, columns.length)}, minmax(12px, 1fr))` }}
          >
            {columns.map((col, colIndex) => (
              <div key={colIndex} className="grid grid-rows-7 gap-1">
                {col.map((cell) => {
                  const pt = cell.point
                  const isSelected = Boolean(pt && selected?.date === pt.date)
                  if (!pt) {
                    return <span key={cell.key} className="h-3 w-full min-w-[12px] rounded-[3px]" aria-hidden="true" />
                  }
                  return (
                    <button
                      key={cell.key}
                      type="button"
                      onMouseEnter={() => setSelectedDate(pt.date)}
                      onFocus={() => setSelectedDate(pt.date)}
                      onClick={() => setSelectedDate(pt.date)}
                      title={`${pt.date}: ${pt.total_tokens.toLocaleString(locale)}`}
                      aria-label={`${pt.date}: ${formatCompactTokens(pt.total_tokens, locale)}`}
                      className={cn(
                        'h-3 w-full min-w-[12px] rounded-[3px] border-0 p-0 transition-transform hover:scale-110',
                        isSelected && 'ring-2 ring-[var(--ink)] ring-offset-1 ring-offset-[var(--surface)]',
                      )}
                      style={{ backgroundColor: levelStyle(cell.level, false) }}
                    />
                  )
                })}
              </div>
            ))}
          </div>

          <div
            className="mt-2 grid grid-flow-col gap-1 text-[11px] text-[var(--ink-muted)]"
            style={{ gridTemplateColumns: `repeat(${Math.max(1, columns.length)}, minmax(12px, 1fr))` }}
            aria-hidden="true"
          >
            {columns.map((_, colIndex) => {
              const hit = monthLabels.find((item) => item.colIndex === colIndex)
              return (
                <span key={colIndex} className="whitespace-nowrap">
                  {hit ? hit.label : ''}
                </span>
              )
            })}
          </div>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border)] pt-2.5 text-[12px] text-[var(--ink-secondary)]">
        <div>
          {selected ? (
            <span className="tabular-nums">
              <strong className="font-mono font-medium text-[var(--ink)]">{selected.date}</strong>
              {' · '}
              {formatCompactTokens(selected.total_tokens, locale)}
              {' '}
              ({t('usage.requestsCount', { count: selected.requests })})
            </span>
          ) : null}
        </div>
        <div className="flex items-center gap-1 text-[11px] text-[var(--ink-muted)]">
          <span>{t('usage.less')}</span>
          {([0, 1, 2, 3, 4] as const).map((lvl) => (
            <span
              key={lvl}
              className="inline-block h-2.5 w-2.5 rounded-[2px]"
              style={{ backgroundColor: levelStyle(lvl, false) }}
              aria-hidden="true"
            />
          ))}
          <span>{t('usage.more')}</span>
        </div>
      </div>
    </div>
  )
}

function WeeklyChart({ weekly, locale }: { weekly: WeeklyUsagePoint[]; locale: string }): ReactNode {
  const { t } = useTranslation()
  const [selectedWeek, setSelectedWeek] = useState<string | null>(null)
  const selected = (selectedWeek ? weekly.find((pt) => pt.week_start === selectedWeek) : undefined) ?? weekly.at(-1) ?? null

  const maxTokens = Math.max(1, ...weekly.map((point) => point.total_tokens))
  const width = 560
  const height = 160
  const padY = 12
  const plotH = height - padY * 2
  const barStep = width / Math.max(1, weekly.length)
  const barWidth = Math.max(8, barStep * 0.62)

  return (
    <div className="space-y-3">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="h-40 w-full overflow-visible"
        role="img"
        aria-label={t('usage.tab.weekly')}
      >
        <line x1={0} y1={height - padY} x2={width} y2={height - padY} stroke="var(--border)" strokeWidth="1" />
        {weekly.map((point, index) => {
          const ratio = point.total_tokens > 0 ? Math.max(0.04, point.total_tokens / maxTokens) : 0
          const barHeight = ratio * plotH
          const x = index * barStep + (barStep - barWidth) / 2
          const y = height - padY - barHeight
          const isSelected = selected?.week_start === point.week_start
          return (
            <rect
              key={point.week_start}
              x={x}
              y={point.total_tokens > 0 ? y : height - padY - 2}
              width={barWidth}
              height={point.total_tokens > 0 ? barHeight : 2}
              rx={3}
              fill={point.total_tokens > 0 ? 'var(--brand)' : 'var(--surface-subtle)'}
              opacity={isSelected ? 1 : point.total_tokens > 0 ? 0.78 : 0.85}
              className="cursor-pointer transition-opacity hover:opacity-100"
              onMouseEnter={() => setSelectedWeek(point.week_start)}
              onClick={() => setSelectedWeek(point.week_start)}
            >
              <title>{`${point.week_start}: ${point.total_tokens.toLocaleString(locale)}`}</title>
            </rect>
          )
        })}
      </svg>

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border)] pt-2.5 text-[12px] text-[var(--ink-secondary)]">
        {selected ? (
          <span className="tabular-nums">
            <strong className="font-mono font-medium text-[var(--ink)]">{selected.week_start}</strong>
            {' · '}
            {formatCompactTokens(selected.total_tokens, locale)}
            {' · '}
            {t('usage.requestsCount', { count: selected.requests })}
          </span>
        ) : <span />}
        <span className="text-[11.5px] text-[var(--ink-muted)] tabular-nums">
          {t('usage.peakLabel', { value: formatCompactTokens(weekly.reduce((m, p) => Math.max(m, p.total_tokens), 0), locale) })}
        </span>
      </div>
    </div>
  )
}

function CumulativeChart({
  cumulative,
  locale,
}: {
  cumulative: CumulativeUsagePoint[]
  locale: string
}): ReactNode {
  const { t } = useTranslation()
  const gradientId = useId()
  const [selectedDate, setSelectedDate] = useState<string | null>(null)
  const selected = (selectedDate ? cumulative.find((pt) => pt.date === selectedDate) : undefined) ?? cumulative.at(-1) ?? null

  const width = 560
  const height = 160
  const padY = 14
  const plotH = height - padY * 2
  const maxTokens = Math.max(1, ...cumulative.map((point) => point.cumulative_tokens))
  const count = Math.max(1, cumulative.length - 1)

  const coords = cumulative.map((point, index) => {
    const x = cumulative.length === 1 ? width : (index / count) * width
    const y = height - padY - (point.cumulative_tokens / maxTokens) * plotH
    return { x, y, point }
  })

  const linePath = coords.map((pt, idx) => `${idx === 0 ? 'M' : 'L'}${pt.x.toFixed(1)},${pt.y.toFixed(1)}`).join(' ')
  const areaPath = coords.length
    ? `${linePath} L${coords[coords.length - 1].x.toFixed(1)},${(height - padY).toFixed(1)} L${coords[0].x.toFixed(1)},${(height - padY).toFixed(1)} Z`
    : ''

  return (
    <div className="space-y-3">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="h-40 w-full overflow-visible"
        role="img"
        aria-label={t('usage.tab.cumulative')}
      >
        <defs>
          <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--brand)" stopOpacity="0.32" />
            <stop offset="100%" stopColor="var(--brand)" stopOpacity="0.02" />
          </linearGradient>
        </defs>
        <line x1={0} y1={height - padY} x2={width} y2={height - padY} stroke="var(--border)" strokeWidth="1" />
        {areaPath ? <path d={areaPath} fill={`url(#${gradientId})`} /> : null}
        {linePath ? (
          <path d={linePath} fill="none" stroke="var(--brand)" strokeWidth="2.25" strokeLinecap="round" strokeLinejoin="round" />
        ) : null}
        {coords.map((pt) => {
          const isSelected = selected?.date === pt.point.date
          return (
            <circle
              key={pt.point.date}
              cx={pt.x}
              cy={pt.y}
              r={isSelected ? 4 : 6}
              fill={isSelected ? 'var(--brand)' : 'transparent'}
              className="cursor-pointer"
              onMouseEnter={() => setSelectedDate(pt.point.date)}
              onClick={() => setSelectedDate(pt.point.date)}
            >
              <title>{`${pt.point.date}: ${pt.point.cumulative_tokens.toLocaleString(locale)}`}</title>
            </circle>
          )
        })}
      </svg>

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border)] pt-2.5 text-[12px] text-[var(--ink-secondary)]">
        {selected ? (
          <span className="tabular-nums">
            <strong className="font-mono font-medium text-[var(--ink)]">{selected.date}</strong>
            {' · '}
            {formatCompactTokens(selected.cumulative_tokens, locale)}
          </span>
        ) : <span />}
        <span className="text-[11.5px] text-[var(--ink-muted)] tabular-nums">
          {formatCompactTokens(cumulative.at(-1)?.cumulative_tokens ?? 0, locale)}
        </span>
      </div>
    </div>
  )
}

function intensityLevel(tokens: number, maxTokens: number): 0 | 1 | 2 | 3 | 4 {
  if (tokens <= 0 || maxTokens <= 0) return 0
  const ratio = tokens / maxTokens
  if (ratio <= 0.25) return 1
  if (ratio <= 0.5) return 2
  if (ratio <= 0.75) return 3
  return 4
}

function effortTranslationKey(effort: string): string | null {
  switch (effort) {
    case 'off':
      return 'chat.effortOff'
    case 'low':
      return 'chat.effortLow'
    case 'medium':
      return 'chat.effortMedium'
    case 'high':
      return 'chat.effortHigh'
    case 'xhigh':
      return 'chat.effortXHigh'
    case 'max':
      return 'chat.effortMax'
    default:
      return null
  }
}
