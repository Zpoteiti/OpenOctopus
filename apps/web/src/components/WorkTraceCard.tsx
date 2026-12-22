/**
 * Collapsible work-trace card and Antigravity-style interleaved timeline
 * showing live or persisted reasoning, tool calls, resolved approvals, and
 * intermediate assistant prose.
 */

import { handleDesktopMarkdownLinkClick } from "../lib/cobrowserContext";
import { renderMarkdown } from "../lib/markdown";
import { useOptionalI18n } from "../lib/i18n";
import type { TimelineBlock, WorkTraceStep } from "../lib/types";
import { IconChevronRight, IconSpark } from "./Icons";

export function actionSummary(action: { name?: unknown; args?: unknown }): string {
  const args = action.args;
  if (!args || typeof args !== "object" || Array.isArray(args)) return "";
  const rec = args as Record<string, unknown>;
  for (const key of ["file_path", "path", "command", "url", "query", "target_device", "name"]) {
    const val = rec[key];
    if (typeof val === "string" && val.trim()) {
      const compact = val.trim().replace(/\s+/g, " ");
      return compact.length > 72 ? `${compact.slice(0, 72)}…` : compact;
    }
  }
  return "";
}

export function parseWorkTrace(raw: unknown): WorkTraceStep[] {
  if (!Array.isArray(raw)) return [];
  const out: WorkTraceStep[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    if (rec.kind === "reasoning" && typeof rec.text === "string" && rec.text.length > 0) {
      out.push({ kind: "reasoning", text: rec.text });
    } else if (rec.kind === "tool_call" && typeof rec.name === "string" && rec.name.length > 0) {
      out.push({
        kind: "tool_call",
        id: typeof rec.id === "string" ? rec.id : undefined,
        name: rec.name,
        args: rec.args,
        result: typeof rec.result === "string" ? rec.result : undefined,
        status: rec.status === "running" ? "running" : "done",
      });
    } else if (rec.kind === "approval" && typeof rec.decision === "string") {
      const rawActions = Array.isArray(rec.actions) ? rec.actions : [];
      out.push({
        kind: "approval",
        decision: rec.decision,
        actions: rawActions
          .filter((a): a is Record<string, unknown> => Boolean(a && typeof a === "object"))
          .map((a) => ({
            name: typeof a.name === "string" ? a.name : undefined,
            args: a.args,
          })),
      });
    }
  }
  return out;
}

export function parseTimeline(raw: unknown): TimelineBlock[] {
  if (!Array.isArray(raw)) return [];
  const out: TimelineBlock[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    if (rec.kind === "text" && typeof rec.text === "string") {
      if (rec.text.length > 0) out.push({ kind: "text", text: rec.text });
      continue;
    }
    const [step] = parseWorkTrace([item]);
    if (step) out.push(step);
  }
  return out;
}

export type TimelineSegment =
  | { kind: "work"; steps: WorkTraceStep[] }
  | { kind: "text"; text: string };

export function groupTimelineSegments(blocks: TimelineBlock[]): TimelineSegment[] {
  const segments: TimelineSegment[] = [];
  for (const block of blocks) {
    if (block.kind === "text") {
      if (!block.text) continue;
      const last = segments[segments.length - 1];
      if (last && last.kind === "text") last.text += block.text;
      else segments.push({ kind: "text", text: block.text });
    } else {
      const last = segments[segments.length - 1];
      if (last && last.kind === "work") last.steps.push(block);
      else segments.push({ kind: "work", steps: [block] });
    }
  }
  return segments;
}

function formatArgs(args: unknown): string {
  if (args === undefined || args === null) return "";
  if (typeof args === "string") return args;
  try {
    return JSON.stringify(args, null, 2);
  } catch {
    return String(args);
  }
}

function approvalBadgeTone(decision: string): { backgroundColor: string; color: string } {
  if (decision === "approve") return { backgroundColor: "var(--ok-soft)", color: "var(--ok)" };
  if (decision === "reject") return { backgroundColor: "var(--danger-soft)", color: "var(--danger)" };
  return { backgroundColor: "var(--warn-soft)", color: "var(--warn)" };
}

export function WorkTraceCard({
  steps,
  active,
  defaultOpen,
}: {
  steps: WorkTraceStep[];
  active: boolean;
  defaultOpen?: boolean;
}) {
  const { t } = useOptionalI18n();
  if (!active && steps.length === 0) return null;

  const hasReasoning = steps.some((step) => step.kind === "reasoning");
  const toolSteps = steps.filter((step) => step.kind === "tool_call");
  const approvalSteps = steps.filter((step) => step.kind === "approval");
  const runningTool = [...toolSteps].reverse().find((step) => step.status === "running");
  const lastStep = steps[steps.length - 1];

  let label: string;
  if (active) {
    if (runningTool) {
      label = t("chat.workingCalling").replace("{tool}", runningTool.name);
    } else if (lastStep?.kind === "reasoning") {
      label = t("chat.workingThinking");
    } else {
      label = t("chat.working");
    }
  } else if (hasReasoning && toolSteps.length > 0) {
    label = t("chat.workThoughtAndTools").replace("{count}", String(toolSteps.length));
  } else if (toolSteps.length > 0) {
    label = t("chat.workToolsUsed").replace("{count}", String(toolSteps.length));
  } else if (approvalSteps.length > 0 && !hasReasoning) {
    const first = approvalSteps[0];
    const statusKey =
      first.decision === "approve" || first.decision === "reject" || first.decision === "edit" || first.decision === "respond"
        ? first.decision
        : "pending";
    const firstAction = first.actions[0];
    const summary = firstAction ? actionSummary(firstAction) : "";
    const actionLabel = firstAction?.name ? ` · ${firstAction.name}${summary ? ` (${summary})` : ""}` : "";
    label = `${t(`approval.status.${statusKey}`)}${actionLabel}`;
  } else {
    label = t("chat.workThought");
  }

  return (
    <details
      className="ovo-work-trace"
      open={defaultOpen}
      data-testid={active ? "work-trace-live" : "work-trace-saved"}
    >
      <summary className="ovo-work-trace-summary">
        {active ? (
          <span className="ovo-work-dot" aria-hidden="true" />
        ) : (
          <IconSpark size={12} style={{ color: "var(--ink-muted)" }} />
        )}
        <span className="min-w-0 flex-1 truncate">{label}</span>
        {steps.length > 0 && (
          <IconChevronRight size={13} className="ovo-work-chevron" />
        )}
      </summary>
      {steps.length > 0 && (
        <div className="ovo-work-trace-body" data-testid="work-trace-body">
          {steps.map((step, index) => {
            if (step.kind === "reasoning") {
              return (
                <div key={`r-${index}`} className="ovo-work-reasoning">
                  {step.text}
                </div>
              );
            }
            if (step.kind === "approval") {
              const statusKey =
                step.decision === "approve" || step.decision === "reject" || step.decision === "edit" || step.decision === "respond"
                  ? step.decision
                  : "pending";
              const rejected = statusKey === "reject";
              return (
                <div
                  key={`a-${index}`}
                  className={`ovo-work-approval${rejected ? " ovo-work-approval-rejected" : ""}`}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="ovo-badge" style={approvalBadgeTone(statusKey)}>
                      {t(`approval.status.${statusKey}`)}
                    </span>
                    <span className="text-[11px]" style={{ color: "var(--ink-muted)" }}>
                      {step.actions.map((a) => a.name || "tool").join(", ")}
                    </span>
                  </div>
                  {step.actions.map((a, aIdx) => {
                    const sum = actionSummary(a);
                    return (
                      <div key={aIdx} className="truncate font-mono text-[11px]" style={{ color: "var(--ink-secondary)" }}>
                        {a.name || "tool"}
                        {sum ? ` · ${sum}` : ""}
                      </div>
                    );
                  })}
                </div>
              );
            }
            const formattedArgs = formatArgs(step.args);
            const showArgs = formattedArgs.length > 0 && formattedArgs !== "{}";
            const summary = actionSummary(step);
            return (
              <div key={`t-${step.id ?? index}-${index}`} className="ovo-work-tool">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-1.5">
                    <span className="shrink-0 font-mono text-[11px] font-semibold" style={{ color: "var(--ink-primary)" }}>
                      {step.name}
                    </span>
                    {summary && (
                      <span className="min-w-0 truncate font-mono text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                        {summary}
                      </span>
                    )}
                  </div>
                  <span
                    className="ovo-badge shrink-0"
                    style={
                      step.status === "running"
                        ? { backgroundColor: "var(--accent-soft)", color: "var(--accent-ink)" }
                        : { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
                    }
                  >
                    {step.status === "running" ? t("chat.workRunning") : t("chat.workDone")}
                  </span>
                </div>
                {showArgs && (
                  <div className="mt-1.5">
                    <div className="text-[10.5px] font-medium" style={{ color: "var(--ink-muted)" }}>
                      {t("chat.workArgs")}
                    </div>
                    <pre className="ovo-work-pre">{formattedArgs}</pre>
                  </div>
                )}
                {step.result && (
                  <div className="mt-1.5">
                    <div className="text-[10.5px] font-medium" style={{ color: "var(--ink-muted)" }}>
                      {t("chat.workResult")}
                    </div>
                    <pre className="ovo-work-pre">{step.result}</pre>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </details>
  );
}

export function InterleavedTimeline({
  blocks,
  active,
}: {
  blocks: TimelineBlock[];
  active: boolean;
}) {
  const segments = groupTimelineSegments(blocks);
  if (segments.length === 0) {
    return active ? <WorkTraceCard active steps={[]} /> : null;
  }
  return (
    <div className="space-y-2" data-testid={active ? "timeline-live" : "timeline-saved"}>
      {segments.map((seg, index) => {
        const isLast = index === segments.length - 1;
        if (seg.kind === "work") {
          return (
            <div key={`w-${index}`} style={{ maxWidth: "85%" }}>
              <WorkTraceCard active={active && isLast} steps={seg.steps} />
            </div>
          );
        }
        return (
          <div
            key={`x-${index}`}
            className="mr-auto"
            style={{
              maxWidth: "85%",
              backgroundColor: "var(--bg-surface)",
              border: "1px solid var(--border)",
              borderRadius: "14px 14px 14px 4px",
              color: "var(--ink-primary)",
            }}
          >
            {active && isLast ? (
              <div
                className="ovo-md whitespace-pre-wrap px-4 py-2.5"
                data-testid="streaming-text"
                style={{ color: "var(--ink-primary)" }}
              >
                {seg.text}
                <span
                  className="ml-1.5 inline-block h-1.5 w-1.5 animate-pulse rounded-full align-middle"
                  style={{ backgroundColor: "var(--accent)" }}
                />
              </div>
            ) : (
              <div
                className="ovo-md px-4 py-2.5"
                onClick={handleDesktopMarkdownLinkClick}
                dangerouslySetInnerHTML={{ __html: renderMarkdown(seg.text) }}
              />
            )}
          </div>
        );
      })}
      {active && segments[segments.length - 1]?.kind === "text" && (
        <div style={{ maxWidth: "85%" }}>
          <WorkTraceCard active steps={[]} />
        </div>
      )}
    </div>
  );
}
