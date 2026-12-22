/**
 * Selective local Chrome/Chromium cookie import dialog (desktop only).
 *
 * Privacy/consent baseline:
 * - Only non-secret domain counts come over IPC during discovery.
 * - Import is impossible until the user checks the explicit consent checkbox
 *   AND selects at least one domain.
 * - Imported metadata holds domains only (never cookie values).
 */

import { useCallback, useEffect, useMemo, useState } from "react";

import { useI18n } from "../lib/i18n";
import type {
  CookieImportClearResultOut,
  CookieImportProfileInfoOut,
  CookieImportRunResultOut,
  DesktopApi,
} from "../lib/desktop";
import { ModalDialog } from "./ModalDialog";

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export function CoBrowserImportModal({
  open,
  api,
  onClose,
}: {
  open: boolean;
  api: DesktopApi;
  onClose: () => void;
}) {
  const { t } = useI18n();
  const [profiles, setProfiles] = useState<CookieImportProfileInfoOut[]>([]);
  const [importedDomains, setImportedDomains] = useState<string[]>([]);
  const [profileId, setProfileId] = useState("");
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [query, setQuery] = useState("");
  const [consent, setConsent] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<CookieImportRunResultOut | null>(null);
  const [clearResult, setClearResult] = useState<CookieImportClearResultOut | null>(null);

  const loadProfiles = useCallback(async () => {
    const discover = api.cobrowserImportDiscover;
    if (!discover) {
      setProfiles([]);
      setLoadError(t("cobrowser.import.unavailable"));
      return;
    }
    setLoading(true);
    setLoadError(null);
    try {
      const response = await discover();
      const nextProfiles = response?.profiles ?? [];
      setProfiles(nextProfiles);
      setImportedDomains(response?.imported?.domains ?? []);
      setProfileId((current) => {
        if (current && nextProfiles.some((profile) => profile.id === current)) {
          return current;
        }
        return (
          nextProfiles.find((profile) => profile.importable)?.id ??
          nextProfiles[0]?.id ??
          ""
        );
      });
    } catch (error) {
      setProfiles([]);
      setLoadError(errorText(error, t("cobrowser.import.loadError")));
    } finally {
      setLoading(false);
    }
  }, [api, t]);

  useEffect(() => {
    if (!open) return;
    setSelected(new Set());
    setQuery("");
    setConsent(false);
    setResult(null);
    setClearResult(null);
    setProfileId("");
    void loadProfiles();
  }, [open, loadProfiles]);

  useEffect(() => {
    setSelected(new Set());
  }, [profileId]);

  const profile = useMemo(
    () => profiles.find((item) => item.id === profileId) ?? null,
    [profiles, profileId],
  );

  const domains = useMemo(() => profile?.domains ?? [], [profile]);
  const filteredDomains = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return domains;
    return domains.filter((item) => item.domain.toLowerCase().includes(needle));
  }, [domains, query]);

  const toggleDomain = (domain: string) => {
    setSelected((previous) => {
      const next = new Set(previous);
      if (next.has(domain)) next.delete(domain);
      else next.add(domain);
      return next;
    });
  };

  const selectAll = () => {
    setSelected((previous) => {
      const next = new Set(previous);
      for (const item of filteredDomains) next.add(item.domain);
      return next;
    });
  };

  const clearSelection = () => {
    setSelected(new Set());
  };

  const canSubmit = Boolean(profile && consent && selected.size > 0 && !busy);

  const handleImport = async () => {
    if (!profile || !canSubmit) return;
    const importCookies = api.cobrowserImportCookies;
    if (!importCookies) {
      setResult({
        ok: false,
        imported: 0,
        skipped: 0,
        skippedExpired: 0,
        skippedV20: 0,
        failed: 0,
        importedDomains: [],
        error: t("cobrowser.import.unavailable"),
      });
      return;
    }
    setBusy(true);
    setResult(null);
    setClearResult(null);
    try {
      const response = await importCookies({
        profileId: profile.id,
        domains: [...selected],
        consent,
      });
      setResult(response);
      if (response.importedDomains.length > 0) {
        setImportedDomains((previous) =>
          [...new Set([...previous, ...response.importedDomains])].sort(),
        );
      }
    } catch (error) {
      setResult({
        ok: false,
        imported: 0,
        skipped: 0,
        skippedExpired: 0,
        skippedV20: 0,
        failed: 0,
        importedDomains: [],
        error: errorText(error, t("cobrowser.import.loadError")),
      });
    } finally {
      setBusy(false);
    }
  };

  const handleClear = async (scope: "imported" | "all") => {
    const clear = api.cobrowserImportClear;
    if (!clear) return;
    setBusy(true);
    setClearResult(null);
    try {
      const response = await clear(scope);
      setClearResult(response);
      if (response.ok) setImportedDomains([]);
    } catch (error) {
      setClearResult({
        ok: false,
        removed: 0,
        error: errorText(error, t("cobrowser.import.loadError")),
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <ModalDialog
      open={open}
      title={t("cobrowser.import.title")}
      onClose={onClose}
      closeLabel={t("common.close")}
      wide
      testId="cobrowser-import-modal"
    >
      <div className="flex flex-col gap-3 text-xs">
        {loading ? (
          <div data-testid="cobrowser-import-loading" style={{ color: "var(--ink-muted)" }}>
            {t("cobrowser.import.loading")}
          </div>
        ) : null}

        {loadError ? (
          <div
            role="alert"
            data-testid="cobrowser-import-error"
            className="rounded-md px-3 py-2"
            style={{ backgroundColor: "var(--warn-soft)", color: "var(--ink-primary)" }}
          >
            {loadError}
          </div>
        ) : null}

        {!loading && !loadError && profiles.length === 0 ? (
          <div data-testid="cobrowser-import-empty" style={{ color: "var(--ink-muted)" }}>
            {t("cobrowser.import.noProfiles")}
          </div>
        ) : null}

        {profiles.length > 0 ? (
          <label className="flex flex-col gap-1">
            <span style={{ color: "var(--ink-secondary)" }}>
              {t("cobrowser.import.profileLabel")}
            </span>
            <select
              data-testid="cobrowser-import-profile"
              value={profileId}
              onChange={(event) => setProfileId(event.target.value)}
              className="ovo-input ovo-input-sm"
            >
              {profiles.map((item) => (
                <option key={item.id} value={item.id}>
                  {`${item.browserName} · ${item.profileName} (${item.cookieCount})`}
                </option>
              ))}
            </select>
          </label>
        ) : null}

        {profile?.warning ? (
          <div
            role="status"
            data-testid="cobrowser-import-warning"
            className="rounded-md px-3 py-2"
            style={{
              backgroundColor: "var(--warn-soft)",
              color: "var(--ink-primary)",
              border: "1px solid var(--border)",
            }}
          >
            {profile.warning}
          </div>
        ) : null}

        {profile ? (
          <>
            <div className="flex items-center gap-2">
              <input
                type="text"
                data-testid="cobrowser-import-search"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder={t("cobrowser.import.searchPlaceholder")}
                aria-label={t("cobrowser.import.searchPlaceholder")}
                className="ovo-input ovo-input-sm min-w-0 flex-1"
              />
              <button
                type="button"
                data-testid="cobrowser-import-select-all"
                onClick={selectAll}
                className="ovo-btn-ghost shrink-0 text-xs"
              >
                {t("cobrowser.import.selectAll")}
              </button>
              <button
                type="button"
                data-testid="cobrowser-import-clear-selection"
                onClick={clearSelection}
                className="ovo-btn-ghost shrink-0 text-xs"
              >
                {t("cobrowser.import.clearSelection")}
              </button>
            </div>

            <div
              data-testid="cobrowser-import-domains"
              className="max-h-56 overflow-y-auto rounded-md p-2"
              style={{ border: "1px solid var(--border)" }}
            >
              {filteredDomains.length === 0 ? (
                <div
                  data-testid="cobrowser-import-no-domains"
                  style={{ color: "var(--ink-muted)" }}
                >
                  {query.trim()
                    ? t("cobrowser.import.noMatches")
                    : t("cobrowser.import.noDomains")}
                </div>
              ) : (
                filteredDomains.map((item) => (
                  <label
                    key={item.domain}
                    data-testid={`cobrowser-import-domain-${item.domain}`}
                    className="flex cursor-pointer items-center gap-2 py-0.5"
                  >
                    <input
                      type="checkbox"
                      checked={selected.has(item.domain)}
                      onChange={() => toggleDomain(item.domain)}
                    />
                    <span className="min-w-0 flex-1 truncate">{item.domain}</span>
                    <span style={{ color: "var(--ink-muted)" }}>{item.count}</span>
                  </label>
                ))
              )}
            </div>

            <label className="flex items-start gap-2">
              <input
                type="checkbox"
                data-testid="cobrowser-import-consent"
                checked={consent}
                onChange={(event) => setConsent(event.target.checked)}
              />
              <span>{t("cobrowser.import.consentLabel")}</span>
            </label>

            <div className="flex items-center justify-between gap-2">
              <span data-testid="cobrowser-import-selected-count" style={{ color: "var(--ink-muted)" }}>
                {`${selected.size} / ${domains.length}`}
              </span>
              <button
                type="button"
                data-testid="cobrowser-import-submit"
                disabled={!canSubmit}
                onClick={() => void handleImport()}
                className="ovo-btn-primary text-xs"
              >
                {busy ? t("cobrowser.import.importing") : t("cobrowser.import.submit")}
              </button>
            </div>

            {result ? (
              <div
                role="status"
                data-testid="cobrowser-import-result"
                className="rounded-md p-2"
                style={{
                  backgroundColor: "var(--bg-canvas)",
                  border: "1px solid var(--border)",
                }}
              >
                {result.ok ? (
                  <div>
                    {t("cobrowser.import.resultSummary")
                      .replace("{imported}", String(result.imported))
                      .replace("{skipped}", String(result.skipped))
                      .replace("{skippedV20}", String(result.skippedV20))
                      .replace("{failed}", String(result.failed))}
                  </div>
                ) : (
                  <div>
                    {t("cobrowser.import.failed")}: {result.error ?? "unknown_error"}
                  </div>
                )}
                {result.warning ? (
                  <div data-testid="cobrowser-import-result-warning" className="mt-1">
                    {result.warning}
                  </div>
                ) : null}
              </div>
            ) : null}
          </>
        ) : null}

        <div
          className="mt-2 flex flex-col gap-2"
          style={{ borderTop: "1px solid var(--border)", paddingTop: "0.5rem" }}
        >
          <div className="font-medium" style={{ color: "var(--ink-primary)" }}>
            {t("cobrowser.import.importedTitle")}
          </div>
          <div data-testid="cobrowser-imported-domains" className="flex flex-wrap gap-1">
            {importedDomains.length === 0 ? (
              <span style={{ color: "var(--ink-muted)" }}>
                {t("cobrowser.import.importedNone")}
              </span>
            ) : (
              importedDomains.map((domain) => (
                <span
                  key={domain}
                  className="rounded px-1.5 py-0.5"
                  style={{
                    backgroundColor: "var(--accent-soft)",
                    color: "var(--accent-ink)",
                  }}
                >
                  {domain}
                </span>
              ))
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              data-testid="cobrowser-import-clear-imported"
              disabled={busy}
              onClick={() => void handleClear("imported")}
              className="ovo-btn-ghost text-xs"
            >
              {t("cobrowser.import.clearImported")}
            </button>
            <button
              type="button"
              data-testid="cobrowser-import-clear-all"
              disabled={busy}
              onClick={() => void handleClear("all")}
              className="ovo-btn-ghost text-xs"
            >
              {t("cobrowser.import.clearAll")}
            </button>
          </div>
          {clearResult ? (
            <div role="status" data-testid="cobrowser-import-clear-result">
              {clearResult.ok
                ? t("cobrowser.import.clearedSummary").replace(
                    "{removed}",
                    String(clearResult.removed),
                  )
                : (clearResult.error ?? "unknown_error")}
            </div>
          ) : null}
        </div>
      </div>
    </ModalDialog>
  );
}
