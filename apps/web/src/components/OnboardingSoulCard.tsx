/**
 * Inline, optional, skippable onboarding card for choosing OvO's name and
 * persona. Writes personal SOUL.md through the onboarding complete endpoint.
 */

import { useState, type FormEvent } from "react";

import { useI18n } from "../lib/i18n";
import { IconSpark } from "./Icons";

export interface OnboardingSoulValues {
  assistantName: string;
  personaNotes: string;
  skipped: boolean;
}

export function OnboardingSoulCard({
  busy = false,
  onSubmit,
}: {
  busy?: boolean;
  onSubmit: (values: OnboardingSoulValues) => Promise<void> | void;
}) {
  const { t } = useI18n();
  const [assistantName, setAssistantName] = useState("");
  const [personaNotes, setPersonaNotes] = useState("");

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    void onSubmit({ assistantName, personaNotes, skipped: false });
  };

  return (
    <section
      data-testid="onboarding-soul-card"
      aria-label={t("onboarding.soul.title")}
      className="ovo-panel px-4 py-3"
      style={{ borderLeft: "3px solid var(--accent)" }}
    >
      <div className="flex items-start gap-2">
        <span
          className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-md"
          style={{ backgroundColor: "var(--bg-subtle)", color: "var(--accent-ink)" }}
        >
          <IconSpark size={14} />
        </span>
        <div className="min-w-0 flex-1">
          <div
            className="text-sm font-semibold"
            style={{ color: "var(--ink-primary)" }}
          >
            {t("onboarding.soul.title")}
          </div>
          <p className="mt-1 text-xs" style={{ color: "var(--ink-secondary)" }}>
            {t("onboarding.soul.body")}
          </p>
        </div>
      </div>

      <form className="mt-3 space-y-2.5" onSubmit={handleSubmit}>
        <div>
          <label htmlFor="onboarding-soul-name" className="ovo-label">
            {t("onboarding.soul.nameLabel")}
          </label>
          <input
            id="onboarding-soul-name"
            data-testid="onboarding-soul-name"
            type="text"
            maxLength={64}
            value={assistantName}
            onChange={(event) => setAssistantName(event.target.value)}
            placeholder={t("onboarding.soul.namePlaceholder")}
            className="ovo-input"
            disabled={busy}
          />
        </div>
        <div>
          <label htmlFor="onboarding-soul-notes" className="ovo-label">
            {t("onboarding.soul.personaLabel")}
          </label>
          <textarea
            id="onboarding-soul-notes"
            data-testid="onboarding-soul-notes"
            maxLength={1000}
            rows={2}
            value={personaNotes}
            onChange={(event) => setPersonaNotes(event.target.value)}
            placeholder={t("onboarding.soul.personaPlaceholder")}
            className="ovo-input resize-none"
            disabled={busy}
          />
        </div>
        <p className="ovo-hint" style={{ marginTop: 0 }}>
          {t("onboarding.soul.note")}
        </p>
        <div className="flex flex-wrap gap-2">
          <button
            type="submit"
            data-testid="onboarding-soul-save"
            disabled={busy}
            className="ovo-btn-primary"
          >
            {t("onboarding.soul.save")}
          </button>
          <button
            type="button"
            data-testid="onboarding-soul-skip"
            disabled={busy}
            onClick={() => {
              if (busy) return;
              void onSubmit({ assistantName: "", personaNotes: "", skipped: true });
            }}
            className="ovo-btn-ghost"
          >
            {t("onboarding.soul.skip")}
          </button>
        </div>
      </form>
    </section>
  );
}
