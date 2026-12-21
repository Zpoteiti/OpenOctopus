/**
 * Collapsible work-trace card showing live or persisted reasoning, tool calls
 * and tool result previews.
 */

import { useOptionalI18n } from "../lib/i18n";
import type { WorkTraceStep } from "../lib/types";
import { IconChevronRight, IconSpark } from "./Icons";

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
    }
  }
  return out;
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

export function WorkTraceCard({
  steps,
  active,
}: {
  steps: WorkTraceStep[];
  active: boolean;
}) {
  const { t } = useOptionalI18n();
  if (!active && steps.length === 0) return null;

  const hasReasoning = steps.some((step) => step.kind === "reasoning");
  const toolSteps = steps.filter((step) => step.kind === "tool_call");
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
  } else {
    label = t("chat.workThought");
  }

  return (
    <details
      className="ovo-work-trace"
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
            const formattedArgs = formatArgs(step.args);
            const showArgs = formattedArgs.length > 0 && formattedArgs !== "{}";
            return (
              <div key={`t-${step.id ?? index}-${index}`} className="ovo-work-tool">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-[11px] font-semibold" style={{ color: "var(--ink-primary)" }}>
                    {step.name}
                  </span>
                  <span
                    className="ovo-badge"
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
                    <div className="text-[10px] font-medium" style={{ color: "var(--ink-muted)" }}>
                      {t("chat.workArgs")}
                    </div>
                    <pre className="ovo-work-pre">{formattedArgs}</pre>
                  </div>
                )}
                {step.result && (
                  <div className="mt-1.5">
                    <div className="text-[10px] font-medium" style={{ color: "var(--ink-muted)" }}>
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
