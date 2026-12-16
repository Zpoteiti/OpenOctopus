import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it } from 'vitest'

import type { UsageSummary } from '../api/types'
import i18n from '../i18n'
import { cacheHitPercent } from './format'
import { UsageDashboard } from './UsageDashboard'

const sampleUsage: UsageSummary = {
  user_id: 'user-1',
  user_name: 'Alice',
  user_email: 'alice@example.com',
  timezone: 'Asia/Shanghai',
  total_tokens: 1_500_000,
  input_tokens: 1_200_000,
  output_tokens: 300_000,
  cache_read_tokens: 600_000,
  cache_write_tokens: 50_000,
  total_requests: 120,
  peak_daily_tokens: 92_200,
  peak_daily_date: '2026-12-10',
  current_streak_days: 8,
  longest_streak_days: 14,
  longest_task_ms: (6 * 3600 + 42 * 60) * 1000,
  most_used_reasoning_effort: 'xhigh',
  most_used_reasoning_share: 0.7,
  distinct_tools_used: 18,
  total_tool_calls: 74,
  source_tokens: {
    chat: 1_300_000,
    cron: 200_000,
  },
  daily: [
    { date: '2026-12-08', total_tokens: 10_000, input_tokens: 8_000, output_tokens: 2_000, cache_read_tokens: 4_000, requests: 3 },
    { date: '2026-12-09', total_tokens: 40_000, input_tokens: 32_000, output_tokens: 8_000, cache_read_tokens: 16_000, requests: 9 },
    { date: '2026-12-10', total_tokens: 92_200, input_tokens: 72_200, output_tokens: 20_000, cache_read_tokens: 36_000, requests: 21 },
  ],
  weekly: [
    { week_start: '2026-12-06', total_tokens: 142_200, input_tokens: 112_200, output_tokens: 30_000, requests: 33 },
  ],
  cumulative: [
    { date: '2026-12-08', cumulative_tokens: 1_367_800 },
    { date: '2026-12-09', cumulative_tokens: 1_407_800 },
    { date: '2026-12-10', cumulative_tokens: 1_500_000 },
  ],
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
})

describe('UsageDashboard', () => {
  it('renders KPI cards, switches activity tabs, and displays insights', async () => {
    render(<UsageDashboard usage={sampleUsage} />)
    const user = userEvent.setup()

    expect(screen.getByText('1.5M')).toBeInTheDocument()
    expect(screen.getByText('92.2K')).toBeInTheDocument()
    expect(screen.getByText('8 days')).toBeInTheDocument()
    expect(screen.getByText('14 days')).toBeInTheDocument()
    expect(screen.getByText('6h 42m')).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Daily token activity heatmap' })).toBeInTheDocument()
    expect(screen.getByText('Extra high · 70%')).toBeInTheDocument()
    expect(screen.getByText('18')).toBeInTheDocument()
    expect(screen.getByText('74')).toBeInTheDocument()
    expect(screen.getByText('50.0%')).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: 'Weekly' }))
    expect(screen.getByRole('img', { name: 'Weekly' })).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: 'Cumulative' }))
    expect(screen.getByRole('img', { name: 'Cumulative' })).toBeInTheDocument()
  })

  it('handles zero usage gracefully without NaN or broken formatting', () => {
    render(
      <UsageDashboard
        usage={{
          ...sampleUsage,
          total_tokens: 0,
          input_tokens: 0,
          output_tokens: 0,
          cache_read_tokens: 0,
          cache_write_tokens: 0,
          total_requests: 0,
          peak_daily_tokens: 0,
          peak_daily_date: null,
          current_streak_days: 0,
          longest_streak_days: 0,
          longest_task_ms: 0,
          most_used_reasoning_effort: null,
          most_used_reasoning_share: null,
          distinct_tools_used: 0,
          total_tool_calls: 0,
          source_tokens: {},
          daily: [{ date: '2026-12-10', total_tokens: 0, input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, requests: 0 }],
          weekly: [{ week_start: '2026-12-06', total_tokens: 0, input_tokens: 0, output_tokens: 0, requests: 0 }],
          cumulative: [{ date: '2026-12-10', cumulative_tokens: 0 }],
        }}
      />,
    )

    expect(screen.getAllByText('0 days', { selector: 'strong' })).toHaveLength(2)
    expect(screen.getAllByText('—').length).toBeGreaterThanOrEqual(2)
  })

  it('computes cache hit rate from input_tokens without double-counting cache reads', () => {
    expect(cacheHitPercent(25_442_205, 25_286_266)).toBe('99.4%')
    expect(cacheHitPercent(100, 150)).toBe('100.0%')
    expect(cacheHitPercent(0, 100)).toBe('—')
    expect(cacheHitPercent(100, 0)).toBe('—')
  })
})
