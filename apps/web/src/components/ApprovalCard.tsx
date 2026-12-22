/**
 * Native HITL approval / question card.
 *
 * Renders the suspended tool call(s) with the team's allowed decision
 * vocabulary (approve / reject / edit / respond). When an action carries a
 * list of string options it doubles as a MULTI-SELECT question card: the
 * checked options travel with the decision payload.
 *
 * Design: one bordered surface with an amber accent rail, structured action
 * rows whose raw arguments live in a collapsible drawer, and crisp
 * multi-select chips.
 */

import { useMemo, useState } from "react";

import type { Approval } from "../lib/types";
import { useI18n } from "../lib/i18n";
import { IconShield } from "./Icons";
import { actionSummary } from "./WorkTraceCard";

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string");
}

function optionFields(action: Record<string, unknown>): Array<[string, string[]]> {
  // The tool call carries its parameters under `args` (HITL action shape);
  // fall back to the top level for bare argument objects.
  const rawArgs = action.args;
  const source: Record<string, unknown> =
    rawArgs !== null && typeof rawArgs === "object" && !Array.isArray(rawArgs)
      ? (rawArgs as Record<string, unknown>)
      : action;
  const found: Array<[string, string[]]> = [];
  for (const [key, value] of Object.entries(source)) {
    if (isStringArray(value) && value.length > 0) found.push([key, value]);
  }
  return found;
}

export function ApprovalCard({
  approval,
  onDecision,
  busy,
}: {
  approval: Approval;
  onDecision: (decision: string, message?: string) => Promise<void> | void;
  busy?: boolean;
}) {
  const { t } = useI18n();
  const [pendingDecision, setPendingDecision] = useState<string | null>(null);
  const [responseText, setResponseText] = useState("");
  const [selectedOptions, setSelectedOptions] = useState<Record<string, string[]>>({});

  const options = useMemo(
    () =>
      approval.actions.flatMap((action) =>
        optionFields(action).map(([field, values]) => ({
          actionName: String(action.name ?? "tool"),
          field,
          values,
        })),
      ),
    [approval.actions],
  );

  const toggleOption = (field: string, value: string) => {
    setSelectedOptions((current) => {
      const selected = current[field] ?? [];
      const next = selected.includes(value)
        ? selected.filter((item) => item !== value)
        : [...selected, value];
      return { ...current, [field]: next };
    });
  };

  const submit = async (decision: string) => {
    const selections = Object.entries(selectedOptions).flatMap(([field, values]) =>
      values.length > 0 ? [`${field}=${values.join(",")}`] : [],
    );
    const message = [responseText.trim(), ...selections].filter(Boolean).join(" | ");
    setPendingDecision(decision);
    try {
      await onDecision(decision, message || undefined);
    } finally {
      setPendingDecision(null);
      setResponseText("");
      setSelectedOptions({});
    }
  };

  const decisionLabel: Record<string, string> = {
    approve: t("chat.approve"),
    reject: t("chat.reject"),
    edit: t("chat.edit"),
    respond: t("chat.respond"),
  };

  return (
    <div
      data-testid="approval-card"
      className="ovo-panel overflow-hidden"
      style={{ borderLeft: "3px solid var(--warn)" }}
    >
      <div className="flex items-center gap-2 px-4 pt-3">
        <IconShield size={16} style={{ color: "var(--warn)" }} />
        <span className="text-[13px] font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("chat.approvalRequired")}
        </span>
      </div>

      <ul className="mt-2 space-y-2 px-4">
        {approval.actions.map((action, index) => {
          const summary = actionSummary(action);
          return (
            <li
              key={index}
              className="ovo-inset px-3 py-2"
            >
              <div className="flex min-w-0 items-center gap-2">
                <span className="shrink-0 font-mono text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
                  {String(action.name ?? "tool")}
                </span>
                {summary && (
                  <span className="min-w-0 truncate font-mono text-[11px]" style={{ color: "var(--ink-muted)" }}>
                    {summary}
                  </span>
                )}
              </div>
              <details className="mt-1">
                <summary
                  className="cursor-pointer select-none text-[11px]"
                  style={{ color: "var(--ink-muted)" }}
                >
                  {t("approval.rawArgs")}
                </summary>
                <pre
                  className="mt-1 overflow-x-auto whitespace-pre-wrap break-all text-[11px]"
                  style={{ color: "var(--code-ink)" }}
                >
                  {JSON.stringify(action.args ?? action, null, 2)}
                </pre>
              </details>
            </li>
          );
        })}
      </ul>

      {options.length > 0 && (
        <div className="mt-3 px-4" data-testid="approval-options">
          {options.map((option) => (
            <div key={`${option.actionName}.${option.field}`} className="mb-2">
              <div
                className="mb-1 text-xs font-medium"
                style={{ color: "var(--ink-secondary)" }}
              >
                {option.field}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {option.values.map((value) => {
                  const selected = (selectedOptions[option.field] ?? []).includes(value);
                  return (
                    <button
                      key={value}
                      type="button"
                      data-testid={`option-${value}`}
                      aria-pressed={selected}
                      onClick={() => toggleOption(option.field, value)}
                      className="rounded-full px-3 py-1 text-xs font-medium transition-colors"
                      style={
                        selected
                          ? {
                              backgroundColor: "var(--accent)",
                              color: "#06231f",
                              border: "1px solid transparent",
                            }
                          : {
                              backgroundColor: "var(--bg-subtle)",
                              color: "var(--ink-secondary)",
                              border: "1px solid var(--border-strong)",
                            }
                      }
                    >
                      {value}
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
        </div>
      )}

      {(approval.allowed_decisions.includes("respond") ||
        approval.allowed_decisions.includes("edit")) && (
        <div className="mt-3 px-4">
          <textarea
            data-testid="approval-response"
            value={responseText}
            onChange={(event) => setResponseText(event.target.value)}
            placeholder={t("chat.decisionPlaceholder")}
            aria-label={t("chat.decisionPlaceholder")}
            className="ovo-input"
            rows={2}
          />
        </div>
      )}

      <div className="flex flex-wrap gap-2 px-4 py-3">
        {approval.allowed_decisions.map((decision) => (
          <button
            key={decision}
            type="button"
            data-testid={`decision-${decision}`}
            disabled={busy || pendingDecision !== null}
            onClick={() => void submit(decision)}
            className={
              decision === "approve"
                ? "ovo-btn-primary"
                : decision === "reject"
                  ? "ovo-btn ovo-btn-danger"
                  : "ovo-btn"
            }
          >
            {decisionLabel[decision] ?? decision}
            {pendingDecision === decision ? " …" : ""}
          </button>
        ))}
      </div>
    </div>
  );
}