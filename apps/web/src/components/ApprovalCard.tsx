/**
 * Native HITL approval / question card.
 *
 * Renders the suspended tool call(s) with the team's allowed decision
 * vocabulary (approve / reject / edit / respond). When an action carries a
 * list of string options it doubles as a MULTI-SELECT question card: the
 * checked options travel with the decision payload.
 */

import { useMemo, useState } from "react";

import type { Approval } from "../lib/types";
import { useI18n } from "../lib/i18n";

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
      className="rounded-2xl border border-amber-300 bg-amber-50 p-4 shadow-sm dark:border-amber-700 dark:bg-amber-950"
    >
      <div className="mb-2 text-sm font-semibold text-amber-900 dark:text-amber-100">
        {t("chat.approvalRequired")}
      </div>

      <ul className="mb-3 space-y-2">
        {approval.actions.map((action, index) => (
          <li
            key={index}
            className="rounded-lg bg-white/70 p-2 font-mono text-xs text-slate-700 dark:bg-slate-900/60 dark:text-slate-200"
          >
            <div className="font-semibold">{String(action.name ?? "tool")}</div>
            <pre className="mt-1 whitespace-pre-wrap break-all">{JSON.stringify(action.args ?? action, null, 2)}</pre>
          </li>
        ))}
      </ul>

      {options.length > 0 && (
        <div className="mb-3" data-testid="approval-options">
          {options.map((option) => (
            <div key={`${option.actionName}.${option.field}`} className="mb-2">
              <div className="mb-1 text-xs font-medium text-amber-900 dark:text-amber-100">
                {option.field}
              </div>
              <div className="flex flex-wrap gap-2">
                {option.values.map((value) => {
                  const selected = (selectedOptions[option.field] ?? []).includes(value);
                  return (
                    <button
                      key={value}
                      type="button"
                      data-testid={`option-${value}`}
                      aria-pressed={selected}
                      onClick={() => toggleOption(option.field, value)}
                      className={
                        selected
                          ? "rounded-full bg-brand-600 px-3 py-1 text-xs text-white"
                          : "rounded-full bg-white px-3 py-1 text-xs text-slate-700 ring-1 ring-slate-300 dark:bg-slate-800 dark:text-slate-200 dark:ring-slate-600"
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
        <textarea
          data-testid="approval-response"
          value={responseText}
          onChange={(event) => setResponseText(event.target.value)}
          placeholder={t("chat.decisionPlaceholder")}
          className="mb-3 w-full rounded-lg border border-slate-300 bg-white p-2 text-sm dark:border-slate-600 dark:bg-slate-900"
          rows={2}
        />
      )}

      <div className="flex flex-wrap gap-2">
        {approval.allowed_decisions.map((decision) => (
          <button
            key={decision}
            type="button"
            data-testid={`decision-${decision}`}
            disabled={busy || pendingDecision !== null}
            onClick={() => void submit(decision)}
            className={
              decision === "approve"
                ? "rounded-lg bg-brand-600 px-4 py-1.5 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-50"
                : decision === "reject"
                  ? "rounded-lg bg-rose-600 px-4 py-1.5 text-sm font-medium text-white hover:bg-rose-700 disabled:opacity-50"
                  : "rounded-lg bg-white px-4 py-1.5 text-sm font-medium text-slate-700 ring-1 ring-slate-300 hover:bg-slate-50 disabled:opacity-50 dark:bg-slate-800 dark:text-slate-200 dark:ring-slate-600"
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