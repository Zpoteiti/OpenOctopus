/**
 * Shared model-provider panel (v2.1) — reused by BOTH Personal Settings
 * (BYOK) and Organizations (Org Models) so the progressive-disclosure rule
 * is identical everywhere:
 *
 * - **Built-in / `models.dev` catalog providers** (openai, anthropic, google,
 *   openrouter, siliconflow, deepseek): ONLY an API key (+ an optional
 *   default-model dropdown sourced from the catalog) plus Test Connection
 *   and Save. Provider label, Base URL, Context window, Reasoning effort and
 *   Pricing $/1M are COMPLETELY HIDDEN — the label defaults to the provider
 *   display name and the metadata auto-fills from models.dev.
 * - **`custom` OpenAI-compatible providers** (local strata, vLLM, Ollama,
 *   LiteLLM): ONLY when `custom` is selected, reveal Provider label, Base
 *   URL, Model ID, API key (optional for local endpoints) and optional
 *   metadata (Context window, Reasoning effort, Pricing $/1M in/out).
 *
 * Connected providers render as clean rows: masked key, catalog/custom
 * badge, metadata summary (custom only), Test Connection and Delete.
 */

import { useCallback, useEffect, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type {
  ModelCatalogProvider,
  ModelConfigTest,
  ModelConnection,
  ModelConnectionInput,
} from "../lib/types";
import { IconTrash } from "./Icons";

const BUILTIN_PROVIDERS = [
  "openai",
  "anthropic",
  "google",
  "openrouter",
  "siliconflow",
  "deepseek",
] as const;

export interface ModelProviderPanelProps {
  /** "user" = personal BYOK; "org" = organization model pool. */
  scope: "user" | "org";
  /** Required for scope="org" (the organization id). */
  teamId?: string | null;
  /** Test-id prefix so the personal and org panels never collide. */
  base: string;
  /** Test-id of the save button (e.g. "model-save-personal"). */
  saveTestid: string;
  /** Invoked after any mutation so the parent can resync. */
  onChanged?: () => Promise<void>;
}

export function ModelProviderPanel({ scope, teamId, base, saveTestid, onChanged }: ModelProviderPanelProps) {
  const { t } = useI18n();
  const [connections, setConnections] = useState<ModelConnection[]>([]);
  const [catalog, setCatalog] = useState<ModelCatalogProvider[]>([]);

  // Form state (shared by both disclosure modes).
  const [provider, setProvider] = useState<string>("openai");
  const [label, setLabel] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [modelName, setModelName] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [contextWindow, setContextWindow] = useState("");
  const [supportsReasoning, setSupportsReasoning] = useState(false);
  const [costIn, setCostIn] = useState("");
  const [costOut, setCostOut] = useState("");

  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ModelConfigTest | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const isOrg = scope === "org";

  const refreshConnections = useCallback(async () => {
    try {
      if (isOrg) {
        if (!teamId || typeof api.listOrgModelConnections !== "function") return;
        const list = await api.listOrgModelConnections(teamId);
        setConnections(Array.isArray(list) ? list : []);
      } else {
        if (typeof api.listMyModelConnections !== "function") return;
        const list = await api.listMyModelConnections();
        setConnections(Array.isArray(list) ? list : []);
      }
    } catch {
      // Non-fatal: the list simply stays empty.
    }
  }, [isOrg, teamId]);

  useEffect(() => {
    void refreshConnections();
    // Catalog: graceful — absent endpoint leaves preset dropdowns hidden.
    const loadCatalog = async () => {
      if (typeof api.getModelCatalog !== "function") return;
      try {
        const result = await api.getModelCatalog();
        setCatalog(Array.isArray(result?.providers) ? result.providers : []);
      } catch {
        // Non-fatal.
      }
    };
    void loadCatalog();
  }, [refreshConnections]);

  // Provider options: catalog-backed built-ins first, then ONE custom
  // OpenAI-compatible option (`openai_compatible`, matching backend catalog).
  const rawBuiltinIds = catalog.length > 0 ? catalog.map((item) => item.id) : [...BUILTIN_PROVIDERS];
  const builtinIds = rawBuiltinIds.filter((id) => id !== "openai_compatible" && id !== "custom");
  const providerOptions = [...builtinIds, "openai_compatible"];
  const isCustom = provider === "openai_compatible" || provider === "custom";
  const catalogEntry = catalog.find((item) => item.id === provider) ?? null;

  const labelFor = (id: string) => {
    const entry = catalog.find((item) => item.id === id);
    return entry?.label ?? id;
  };

  const resetForm = () => {
    setLabel("");
    setBaseUrl("");
    setModelName("");
    setApiKey("");
    setContextWindow("");
    setSupportsReasoning(false);
    setCostIn("");
    setCostOut("");
  };

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const input: ModelConnectionInput = isCustom
        ? {
            name: label.trim() || "openai_compatible",
            provider: "openai_compatible",
            api_key: apiKey.trim() || null,
            base_url: baseUrl.trim() || null,
            default_model: modelName.trim() || null,
            context_window: contextWindow.trim() ? Number(contextWindow.trim()) : null,
            supports_reasoning: supportsReasoning,
            cost_input_per_1m: costIn.trim() ? Number(costIn.trim()) : null,
            cost_output_per_1m: costOut.trim() ? Number(costOut.trim()) : null,
          }
        : {
            name: labelFor(provider),
            provider,
            api_key: apiKey.trim() || null,
            default_model: modelName.trim() || null,
          };
      if (isOrg && teamId) {
        await api.createOrgModelConnection(teamId, input);
      } else {
        await api.createMyModelConnection(input);
      }
      resetForm();
      await refreshConnections();
      if (onChanged) await onChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const testConnection = async () => {
    setTesting(true);
    setTestResult(null);
    setTestError(null);
    try {
      const payload: Record<string, unknown> = {
        provider: isCustom ? "openai_compatible" : provider,
        model_name: modelName.trim() || (isCustom ? "" : (catalogEntry?.models[0]?.id ?? "")),
      };
      if (apiKey.trim()) payload.api_key = apiKey.trim();
      if (baseUrl.trim()) payload.base_url = baseUrl.trim();
      if (isOrg && teamId) payload.team_id = teamId;
      const result = await api.testModelConfig(payload);
      setTestResult(result);
    } catch (err) {
      setTestError(err instanceof Error ? err.message : String(err));
    } finally {
      setTesting(false);
    }
  };

  const testSavedConnection = async (connection: ModelConnection) => {
    setTesting(true);
    setTestResult(null);
    setTestError(null);
    try {
      const payload: Record<string, unknown> = {
        provider: connection.provider,
        model_name: connection.default_model ?? "",
      };
      if (connection.base_url) payload.base_url = connection.base_url;
      if (isOrg && teamId) payload.team_id = teamId;
      const result = await api.testModelConfig(payload);
      setTestResult(result);
    } catch (err) {
      setTestError(err instanceof Error ? err.message : String(err));
    } finally {
      setTesting(false);
    }
  };

  const removeConnection = async (connectionId: string) => {
    if (isOrg && teamId) {
      await api.deleteOrgModelConnection(teamId, connectionId);
    } else {
      await api.deleteMyModelConnection(connectionId);
    }
    await refreshConnections();
    if (onChanged) await onChanged();
  };

  return (
    <div data-testid={`${base}-panel`}>
      {/* -- provider selection -------------------------------------------------- */}
      <label htmlFor={`${base}-provider`} className="ovo-label">
        {t("settings.provider")}
      </label>
      <select
        id={`${base}-provider`}
        data-testid={`${base}-provider`}
        value={provider}
        onChange={(event) => {
          setProvider(event.target.value);
          setTestResult(null);
          setTestError(null);
        }}
        className="ovo-input"
        style={{ maxWidth: "22rem" }}
      >
        {providerOptions.map((id) => (
          <option key={id} value={id}>
            {id === "openai_compatible" ? t("settings.presetCustom") : labelFor(id)}
          </option>
        ))}
      </select>

      {/* -- built-in / models.dev disclosure: ONLY API key + default model ------ */}
      {!isCustom && (
        <div className="mt-2.5 grid gap-2.5 sm:grid-cols-2">
          <div>
            <label htmlFor={`${base}-model-name`} className="ovo-label">
              {t("mp.defaultModel")}
            </label>
            {catalogEntry && catalogEntry.models.length > 0 ? (
              <select
                id={`${base}-model-name`}
                data-testid={`${base}-model-name`}
                value={modelName}
                onChange={(event) => setModelName(event.target.value)}
                className="ovo-input"
              >
                <option value="" />
                {catalogEntry.models.map((model) => (
                  <option key={model.id} value={model.id}>
                    {model.name}
                  </option>
                ))}
              </select>
            ) : (
              <input
                id={`${base}-model-name`}
                data-testid={`${base}-model-name`}
                value={modelName}
                onChange={(event) => setModelName(event.target.value)}
                className="ovo-input"
                autoComplete="off"
              />
            )}
          </div>
          <div>
            <label htmlFor={`${base}-api-key`} className="ovo-label">
              {t("mp.builtInApiKey")}
            </label>
            <input
              id={`${base}-api-key`}
              data-testid={`${base}-api-key`}
              type="password"
              value={apiKey}
              onChange={(event) => setApiKey(event.target.value)}
              autoComplete="off"
              className="ovo-input"
            />
          </div>
        </div>
      )}

      {/* -- custom OpenAI-compatible disclosure: ONLY when `custom` is selected - */}
      {isCustom && (
        <div className="mt-2.5 grid gap-2.5 sm:grid-cols-2">
          <div>
            <label htmlFor={`${base}-label`} className="ovo-label">
              {t("mp.customLabel")}
            </label>
            <input
              id={`${base}-label`}
              data-testid={`${base}-label`}
              value={label}
              onChange={(event) => setLabel(event.target.value)}
              className="ovo-input"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor={`${base}-base-url`} className="ovo-label">
              {t("mp.customBaseUrl")}
            </label>
            <input
              id={`${base}-base-url`}
              data-testid={`${base}-base-url`}
              value={baseUrl}
              onChange={(event) => setBaseUrl(event.target.value)}
              inputMode="url"
              className="ovo-input"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor={`${base}-model-id`} className="ovo-label">
              {t("mp.customModelId")}
            </label>
            <input
              id={`${base}-model-id`}
              data-testid={`${base}-model-id`}
              value={modelName}
              onChange={(event) => setModelName(event.target.value)}
              className="ovo-input font-mono"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor={`${base}-api-key`} className="ovo-label">
              {t("mp.customApiKey")}
            </label>
            <input
              id={`${base}-api-key`}
              data-testid={`${base}-api-key`}
              type="password"
              value={apiKey}
              onChange={(event) => setApiKey(event.target.value)}
              autoComplete="off"
              className="ovo-input"
            />
          </div>
          <div>
            <label htmlFor={`${base}-context-window`} className="ovo-label">
              {t("mp.contextWindow")}
            </label>
            <input
              id={`${base}-context-window`}
              data-testid={`${base}-context-window`}
              value={contextWindow}
              onChange={(event) => setContextWindow(event.target.value)}
              placeholder="128000"
              inputMode="numeric"
              aria-describedby={`${base}-context-window-hint`}
              className="ovo-input"
              autoComplete="off"
            />
            <p id={`${base}-context-window-hint`} className="ovo-hint">
              {t("mp.contextWindowHint")}
            </p>
          </div>
          <div>
            <label htmlFor={`${base}-reasoning`} className="ovo-label">
              {t("mp.reasoningEffort")}
            </label>
            <select
              id={`${base}-reasoning`}
              data-testid={`${base}-reasoning`}
              value={supportsReasoning ? "yes" : "no"}
              onChange={(event) => setSupportsReasoning(event.target.value === "yes")}
              className="ovo-input"
            >
              <option value="no">{t("mcp.auth.none")}</option>
              <option value="yes">{t("mp.reasoningEffort")}</option>
            </select>
          </div>
          <div>
            <label htmlFor={`${base}-cost-in`} className="ovo-label">
              {t("mp.costIn")}
            </label>
            <input
              id={`${base}-cost-in`}
              data-testid={`${base}-cost-in`}
              value={costIn}
              onChange={(event) => setCostIn(event.target.value)}
              inputMode="decimal"
              className="ovo-input"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor={`${base}-cost-out`} className="ovo-label">
              {t("mp.costOut")}
            </label>
            <input
              id={`${base}-cost-out`}
              data-testid={`${base}-cost-out`}
              value={costOut}
              onChange={(event) => setCostOut(event.target.value)}
              inputMode="decimal"
              className="ovo-input"
              autoComplete="off"
            />
          </div>
        </div>
      )}

      {/* -- actions -------------------------------------------------------------- */}
      <div className="mt-2.5 flex flex-wrap items-center gap-2">
        <button
          type="button"
          data-testid={saveTestid}
          disabled={
            busy ||
            (isCustom
              ? !(label.trim() && baseUrl.trim() && modelName.trim())
              : !(apiKey.trim() || modelName.trim()))
          }
          onClick={() => void save()}
          className="ovo-btn-primary text-xs"
        >
          {t("common.save")}
        </button>
        <button
          type="button"
          data-testid={`${base}-test-connection`}
          disabled={testing}
          onClick={() => void testConnection()}
          className="ovo-btn text-xs"
        >
          {testing ? t("settings.testing") : t("settings.testConnection")}
        </button>
      </div>
      {testResult && (
        <div
          data-testid={`${base}-test-result`}
          className="ovo-panel mt-2 px-2.5 py-1.5 text-xs"
          style={{ borderLeft: "3px solid var(--ok)", color: "var(--ink-secondary)" }}
        >
          {t("settings.testOk")}: {testResult.provider}/{testResult.model_name}
          {testResult.latency_ms !== null && ` · ${testResult.latency_ms}ms`}
          {testResult.reply_preview && (
            <span className="ml-1" style={{ color: "var(--ink-muted)" }}>
              — {testResult.reply_preview}
            </span>
          )}
        </div>
      )}
      {testError && (
        <div
          data-testid={`${base}-test-error`}
          className="ovo-panel mt-2 px-2.5 py-1.5 text-xs"
          style={{ borderLeft: "3px solid var(--danger)", color: "var(--ink-secondary)" }}
        >
          {t("settings.testFailed")}: {testError}
        </div>
      )}
      {error && (
        <div className="mt-2 text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}

      {/* -- connected providers -------------------------------------------------- */}
      <div className="mt-3">
        {connections.length === 0 && (
          <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
            {t("settings.noConnections")}
          </div>
        )}
        {connections.map((connection) => {
          const custom = connection.provider === "openai_compatible" || connection.provider === "custom";
          return (
            <div
              key={connection.id}
              data-testid={`${scope}-connection-${connection.id}`}
              className="mb-1 flex flex-wrap items-center gap-2 text-xs"
            >
              <span className="font-medium" style={{ color: "var(--ink-primary)" }}>
                {connection.name}
              </span>
              <span style={{ color: "var(--ink-muted)" }}>
                {connection.provider}
                {connection.default_model ? `/${connection.default_model}` : ""}
                {connection.api_key_masked ? ` · ${connection.api_key_masked}` : ""}
              </span>
              <span className="ovo-badge" data-testid={`${scope}-connection-kind-${connection.id}`}>
                {custom ? t("mp.customBadge") : t("mp.catalogBadge")}
              </span>
              {connection.is_default && (
                <span className="ovo-badge ovo-badge-accent">default</span>
              )}
              {custom && (
                <span className="text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                  {connection.context_window ? `${connection.context_window} ctx` : ""}
                  {connection.cost_input_per_1m !== null && connection.cost_input_per_1m !== undefined
                    ? ` · $${connection.cost_input_per_1m}/1M in`
                    : ""}
                  {connection.cost_output_per_1m !== null && connection.cost_output_per_1m !== undefined
                    ? ` / $${connection.cost_output_per_1m}/1M out`
                    : ""}
                </span>
              )}
              <span className="ml-auto flex items-center gap-1">
                <button
                  type="button"
                  data-testid={`${scope}-connection-test-${connection.id}`}
                  disabled={testing}
                  onClick={() => void testSavedConnection(connection)}
                  className="ovo-btn-ghost text-xs"
                  style={{ padding: "0.1rem 0.4rem" }}
                >
                  {t("settings.testConnection")}
                </button>
                <button
                  type="button"
                  data-testid={`${scope}-connection-delete-${connection.id}`}
                  aria-label={`${t("common.delete")} ${connection.name}`}
                  onClick={() => void removeConnection(connection.id)}
                  className="ovo-btn-ghost ovo-btn-danger text-xs"
                  style={{ padding: "0.1rem 0.4rem" }}
                >
                  <IconTrash size={12} />
                </button>
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}