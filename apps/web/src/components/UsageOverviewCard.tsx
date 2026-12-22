/**
 * Strata-style Usage Overview & 26-week Activity Heatmap card.
 *
 * Reused in:
 * - Observability -> Usage tab (personal, org aggregate, or member drilldown)
 * - Organizations -> Members tab (click any member -> org-billed usage dialog)
 * - Chat empty state (compact personal card above the composer)
 */

import { useEffect, useMemo, useState } from "react";

import { api } from "../lib/api";
import { useOptionalI18n } from "../lib/i18n";
import type { UsageHeatmapDay, UsageOverview, UsageRange } from "../lib/types";

function formatCompactTokens(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return "0";
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(value >= 10_000_000 ? 1 : 2)}M`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(value >= 100_000 ? 0 : 1)}k`;
  return String(Math.round(value));
}

function formatPeakHour(hour: number | null): string {
  if (hour === null || hour === undefined || hour < 0 || hour > 23) return "—";
  const period = hour >= 12 ? "PM" : "AM";
  const h12 = hour % 12 === 0 ? 12 : hour % 12;
  return `${h12}:00 ${period}`;
}

function formatUsd(value: number): string {
  return `$${value.toFixed(value >= 1 ? 2 : 4)}`;
}

function shortDate(iso: string): string {
  const parts = iso.split("-");
  if (parts.length !== 3) return iso;
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const m = Number(parts[1]) - 1;
  const d = Number(parts[2]);
  return `${months[m] ?? parts[1]} ${d}`;
}

function heatLevel(tokens: number, maxTokens: number): 0 | 1 | 2 | 3 | 4 {
  if (tokens <= 0 || maxTokens <= 0) return 0;
  const ratio = tokens / maxTokens;
  if (ratio <= 0.25) return 1;
  if (ratio <= 0.5) return 2;
  if (ratio <= 0.75) return 3;
  return 4;
}

export function UsageOverviewCard({
  scope,
  teamId,
  targetUserId,
  compact = false,
  onData,
}: {
  scope: "me" | "org";
  teamId?: string | null;
  targetUserId?: string | null;
  compact?: boolean;
  onData?: (data: UsageOverview) => void;
}) {
  const { t } = useOptionalI18n();
  const [innerTab, setInnerTab] = useState<"overview" | "models">("overview");
  const [range, setRange] = useState<UsageRange>("all");
  const [data, setData] = useState<UsageOverview | null>(null);
  const [loading, setLoading] = useState(false);

  const tzOffset = useMemo(() => -new Date().getTimezoneOffset(), []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    const req =
      scope === "org" && teamId
        ? api.getOrgUsageOverview(teamId, range, tzOffset, targetUserId ?? undefined)
        : api.getMyUsageOverview(range, tzOffset);
    void req
      .then((res) => {
        if (cancelled) return;
        if (res && Array.isArray(res.heatmap)) {
          setData(res);
          onData?.(res);
        } else {
          setData(null);
        }
      })
      .catch(() => {
        if (!cancelled) setData(null);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [scope, teamId, targetUserId, range, tzOffset, onData]);

  // Build 26 columns × 7 rows for the heatmap grid.
  const { weeks, maxTokens } = useMemo(() => {
    const days: UsageHeatmapDay[] = data?.heatmap ?? [];
    let maxT = 0;
    for (const day of days) {
      if (day.tokens > maxT) maxT = day.tokens;
    }
    const cols: UsageHeatmapDay[][] = [];
    for (let i = 0; i < days.length; i += 7) {
      cols.push(days.slice(i, i + 7));
    }
    return { weeks: cols, maxTokens: maxT };
  }, [data]);

  const maxModelTokens = useMemo(() => {
    let m = 0;
    for (const row of data?.models ?? []) {
      if (row.total_tokens > m) m = row.total_tokens;
    }
    return m;
  }, [data]);

  const tile = (label: string, value: string, smallText = false) => (
    <div
      className="rounded-xl px-3.5 py-2.5"
      style={{
        backgroundColor: "var(--bg-sidebar)",
        border: "1px solid var(--border)",
      }}
    >
      <div className="text-[11px] font-medium" style={{ color: "var(--ink-muted)" }}>
        {label}
      </div>
      <div
        className={
          smallText
            ? "mt-1 line-clamp-2 break-words text-[13px] font-bold leading-snug"
            : "mt-1 text-lg font-bold tracking-tight"
        }
        style={{ color: "var(--ink-primary)" }}
        title={smallText ? value : undefined}
      >
        {value}
      </div>
    </div>
  );

  const rangeBtn = (key: UsageRange, label: string) => (
    <button
      type="button"
      data-testid={`usage-range-${key}`}
      aria-pressed={range === key}
      onClick={() => setRange(key)}
      className="rounded-lg px-2.5 py-1 text-[11px] font-semibold transition-colors"
      style={
        range === key
          ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
          : { color: "var(--ink-muted)" }
      }
    >
      {label}
    </button>
  );

  return (
    <section
      data-testid="usage-overview-card"
      className={compact ? "rounded-2xl p-4" : "rounded-2xl p-5"}
      style={{
        backgroundColor: "var(--bg-surface)",
        border: "1px solid var(--border)",
      }}
    >
      {/* Top bar: Overview / Models + All / 30d / 7d */}
      <div className="mb-3.5 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1" role="tablist" aria-label={t("usage.overview")}>
          <button
            type="button"
            role="tab"
            aria-selected={innerTab === "overview"}
            data-testid="usage-card-tab-overview"
            onClick={() => setInnerTab("overview")}
            className="rounded-lg px-3 py-1 text-xs font-semibold transition-colors"
            style={
              innerTab === "overview"
                ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
                : { color: "var(--ink-muted)" }
            }
          >
            {t("usage.overview")}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={innerTab === "models"}
            data-testid="usage-card-tab-models"
            onClick={() => setInnerTab("models")}
            className="rounded-lg px-3 py-1 text-xs font-semibold transition-colors"
            style={
              innerTab === "models"
                ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
                : { color: "var(--ink-muted)" }
            }
          >
            {t("usage.models")}
          </button>
        </div>

        <div className="flex items-center gap-0.5" role="group" aria-label={t("usage.range")}>
          {rangeBtn("all", t("usage.range.all"))}
          {rangeBtn("30d", t("usage.range.30d"))}
          {rangeBtn("7d", t("usage.range.7d"))}
        </div>
      </div>

      {innerTab === "overview" ? (
        <>
          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3">
            {tile(t("usage.metric.sessions"), data ? String(data.sessions) : loading ? "…" : "0")}
            {tile(t("usage.metric.messages"), data ? String(data.messages) : loading ? "…" : "0")}
            {tile(
              t("usage.metric.totalTokens"),
              data ? formatCompactTokens(data.total_tokens) : loading ? "…" : "0",
            )}
            {tile(
              t("usage.metric.activeDays"),
              data ? String(data.active_days) : loading ? "…" : "0",
            )}
            {tile(
              t("usage.metric.peakHour"),
              data ? formatPeakHour(data.peak_hour) : loading ? "…" : "—",
            )}
            {tile(
              t("usage.metric.favoriteModel"),
              data?.favorite_model ?? (loading ? "…" : "—"),
              true,
            )}
          </div>

          {/* 26-week activity heatmap */}
          <div className="mt-4">
            <div
              className="overflow-x-auto pb-1"
              data-testid="usage-heatmap"
              aria-label={t("usage.heatmapLabel")}
            >
              <div className="inline-flex gap-[3px]">
                {weeks.length > 0
                  ? weeks.map((week, wIdx) => (
                      <div key={wIdx} className="flex flex-col gap-[3px]">
                        {week.map((day) => {
                          const lvl = heatLevel(day.tokens, maxTokens);
                          return (
                            <span
                              key={day.date}
                              data-date={day.date}
                              data-level={lvl}
                              title={`${day.date}: ${day.calls} ${t("usage.calls")}, ${formatCompactTokens(day.tokens)} tokens`}
                              className={`block h-[11px] w-[11px] rounded-[3px] ovo-heat-${lvl}`}
                            />
                          );
                        })}
                      </div>
                    ))
                  : Array.from({ length: 26 }).map((_, wIdx) => (
                      <div key={wIdx} className="flex flex-col gap-[3px]">
                        {Array.from({ length: 7 }).map((__, dIdx) => (
                          <span
                            key={dIdx}
                            className="block h-[11px] w-[11px] rounded-[3px] ovo-heat-0"
                          />
                        ))}
                      </div>
                    ))}
              </div>
            </div>
            <div
              className="mt-1.5 flex items-center justify-between text-[10.5px]"
              style={{ color: "var(--ink-muted)" }}
            >
              <span>
                {data?.heatmap_start && data?.heatmap_end
                  ? `${shortDate(data.heatmap_start)} – ${shortDate(data.heatmap_end)}`
                  : ""}
              </span>
              <span className="flex items-center gap-1">
                <span>{t("usage.less")}</span>
                {[0, 1, 2, 3, 4].map((lvl) => (
                  <span
                    key={lvl}
                    aria-hidden
                    className={`inline-block h-[9px] w-[9px] rounded-[2px] ovo-heat-${lvl}`}
                  />
                ))}
                <span>{t("usage.more")}</span>
              </span>
            </div>
          </div>
        </>
      ) : (
        <div className="space-y-2" data-testid="usage-models-list">
          {(data?.models ?? []).length === 0 ? (
            <div className="py-6 text-center text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("usage.empty")}
            </div>
          ) : (
            (data?.models ?? []).map((row) => {
              const pct = maxModelTokens > 0 ? Math.max(4, Math.round((row.total_tokens / maxModelTokens) * 100)) : 0;
              return (
                <div
                  key={`${row.provider}/${row.model_name}`}
                  className="rounded-lg px-3 py-2"
                  style={{ backgroundColor: "var(--bg-sidebar)", border: "1px solid var(--border)" }}
                >
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="min-w-0 truncate font-mono font-medium" style={{ color: "var(--ink-primary)" }}>
                      {row.model_name}
                      <span className="ml-1.5 text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                        {row.provider}
                      </span>
                    </span>
                    <span className="shrink-0 text-[11px]" style={{ color: "var(--ink-secondary)" }}>
                      {formatCompactTokens(row.total_tokens)} tok · {row.calls} · {formatUsd(row.estimated_cost_usd)}
                    </span>
                  </div>
                  <div
                    className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full"
                    style={{ backgroundColor: "var(--bg-subtle)" }}
                  >
                    <div
                      className="h-full rounded-full"
                      style={{ width: `${pct}%`, backgroundColor: "#10b981" }}
                    />
                  </div>
                </div>
              );
            })
          )}
        </div>
      )}
    </section>
  );
}
