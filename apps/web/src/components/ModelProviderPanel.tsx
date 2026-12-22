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
import { normalizeModelCapabilities } from "../lib/modelPicker";
import type {
  ModelCapability,
  ModelCatalogProvider,
  ModelConfigTest,
  ModelConnection,
  ModelConnectionInput,
} from "../lib/types";
import { IconTrash } from "./Icons";

const BUILTIN_PROVIDERS = [
  "openai",
  "anthropic",
  "google_genai",
  "openrouter",
  "deepseek",
  "siliconflow",
] as const;

const REASONING_EFFORT_LEVELS = [
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
  "ultra",
] as const;

const MODEL_CAPABILITIES: ModelCapability[] = [
  "chat",
  "vision",
  "voice_realtime",
  "stt",
  "tts",
  "fast_decision",
];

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
  const [selectedEfforts, setSelectedEfforts] = useState<string[]>([]);
  const [selectedCapabilities, setSelectedCapabilities] = useState<ModelCapability[]>(["chat"]);
  const [costIn, setCostIn] = useState("");
  const [costOut, setCostOut] = useState("");
  const [costCacheRead, setCostCacheRead] = useState("");
  const [costCacheWrite, setCostCacheWrite] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);

  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ModelConfigTest | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const isOrg = scope === "org";

  const refreshConnections = useCallback(async () => {
    try {
      if (isOrg) {
        if (!teamId) return;
        const list = await api.listOrgModelConnections(teamId);
        setConnections(Array.isArray(list) ? list : []);
      } else {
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
    setEditingId(null);
    setLabel("");
    setBaseUrl("");
    setModelName("");
    setApiKey("");
    setContextWindow("");
    setSelectedEfforts([]);
    setSelectedCapabilities(["chat"]);
    setCostIn("");
    setCostOut("");
    setCostCacheRead("");
    setCostCacheWrite("");
  };

  const startEdit = (connection: ModelConnection) => {
    setEditingId(connection.id);
    setProvider(connection.provider === "custom" ? "openai_compatible" : connection.provider);
    setLabel(connection.name);
    setBaseUrl(connection.base_url ?? "");
    setModelName(connection.default_model ?? "");
    setApiKey("");
    setContextWindow(connection.context_window ? String(connection.context_window) : "");
    setSelectedEfforts(connection.reasoning_effort_levels ?? []);
    setSelectedCapabilities(normalizeModelCapabilities(connection.model_capabilities));
    setCostIn(
      connection.cost_input_per_1m !== null && connection.cost_input_per_1m !== undefined
        ? String(connection.cost_input_per_1m)
        : "",
    );
    setCostOut(
      connection.cost_output_per_1m !== null && connection.cost_output_per_1m !== undefined
        ? String(connection.cost_output_per_1m)
        : "",
    );
    setCostCacheRead(
      connection.cost_cache_read_per_1m !== null && connection.cost_cache_read_per_1m !== undefined
        ? String(connection.cost_cache_read_per_1m)
        : "",
    );
    setCostCacheWrite(
      connection.cost_cache_write_per_1m !== null && connection.cost_cache_write_per_1m !== undefined
        ? String(connection.cost_cache_write_per_1m)
        : "",
    );
    setError(null);
    setTestResult(null);
    setTestError(null);
  };

  const toggleEffort = (level: string) => {
    setSelectedEfforts((current) => {
      if (current.includes(level)) {
        return current.filter((item) => item !== level);
      }
      const next = new Set([...current, level]);
      return REASONING_EFFORT_LEVELS.filter((item) => next.has(item));
    });
  };

  const toggleCapability = (capability: ModelCapability) => {
    setSelectedCapabilities((current) => {
      if (current.includes(capability)) {
        return current.filter((item) => item !== capability);
      }
      const next = new Set([...current, capability]);
      return MODEL_CAPABILITIES.filter((item) => next.has(item));
    });
  };

  const parseOptionalNumber = (raw: string): number | null => {
    const trimmed = raw.trim();
    if (!trimmed) return null;
    const value = Number(trimmed);
    return Number.isFinite(value) ? value : null;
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
            context_window: parseOptionalNumber(contextWindow),
            supports_reasoning: selectedEfforts.length > 0,
            reasoning_effort_levels: selectedEfforts.length > 0 ? selectedEfforts : null,
            cost_input_per_1m: parseOptionalNumber(costIn),
            cost_output_per_1m: parseOptionalNumber(costOut),
            cost_cache_read_per_1m: parseOptionalNumber(costCacheRead),
            cost_cache_write_per_1m: parseOptionalNumber(costCacheWrite),
            model_capabilities: selectedCapabilities,
          }
        : {
            name: labelFor(provider),
            provider,
            api_key: apiKey.trim() || null,
            default_model: null,
            model_capabilities: selectedCapabilities,
          };
      if (editingId) {
        const patch: Partial<ModelConnectionInput> = isCustom
          ? {
              name: label.trim() || "openai_compatible",
              base_url: baseUrl.trim() || null,
              default_model: modelName.trim() || null,
              context_window: parseOptionalNumber(contextWindow),
              supports_reasoning: selectedEfforts.length > 0,
              reasoning_effort_levels: selectedEfforts.length > 0 ? selectedEfforts : null,
              cost_input_per_1m: parseOptionalNumber(costIn),
              cost_output_per_1m: parseOptionalNumber(costOut),
              cost_cache_read_per_1m: parseOptionalNumber(costCacheRead),
              cost_cache_write_per_1m: parseOptionalNumber(costCacheWrite),
              model_capabilities: selectedCapabilities,
            }
          : {
              name: labelFor(provider),
              model_capabilities: selectedCapabilities,
            };
        if (apiKey.trim()) patch.api_key = apiKey.trim();
        if (isOrg && teamId) {
          await api.updateOrgModelConnection(teamId, editingId, patch);
        } else {
          await api.updateMyModelConnection(editingId, patch);
        }
      } else if (isOrg && teamId) {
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
        model_name: isCustom ? modelName.trim() : (catalogEntry?.models[0]?.id ?? ""),
      };
      if (editingId && !apiKey.trim()) payload.connection_id = editingId;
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
      const entry = catalog.find((item) => item.id === connection.provider);
      const payload: Record<string, unknown> = {
        connection_id: connection.id,
        provider: connection.provider,
        model_name: connection.default_model ?? entry?.models[0]?.id ?? "",
      };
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
        disabled={editingId !== null}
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

      {/* -- built-in / models.dev disclosure: ONLY API key ----------------------- */}
      {!isCustom && (
        <div className="mt-2.5 max-w-md">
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
            aria-describedby={`${base}-catalog-key-hint`}
            className="ovo-input"
          />
          <p id={`${base}-catalog-key-hint`} className="ovo-hint">
            {editingId ? t("mp.editingHint") : t("mp.catalogKeyHint")}
          </p>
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
              className="ovo-input"
              autoComplete="off"
            />
          </div>
          <div className="sm:col-span-2">
            <span id={`${base}-reasoning-label`} className="ovo-label">
              {t("mp.reasoningEffort")}
            </span>
            <div
              role="group"
              aria-labelledby={`${base}-reasoning-label`}
              data-testid={`${base}-reasoning`}
              className="mt-1 flex flex-wrap gap-1.5"
            >
              {REASONING_EFFORT_LEVELS.map((level) => {
                const active = selectedEfforts.includes(level);
                return (
                  <button
                    key={level}
                    type="button"
                    data-testid={`${base}-reasoning-${level}`}
                    aria-pressed={active}
                    onClick={() => toggleEffort(level)}
                    className="cursor-pointer rounded-md px-2.5 py-1 text-xs font-medium transition-colors"
                    style={
                      active
                        ? {
                            backgroundColor: "color-mix(in srgb, var(--accent) 18%, transparent)",
                            border: "1px solid var(--accent)",
                            color: "var(--accent-ink)",
                          }
                        : {
                            backgroundColor: "var(--bg-inset)",
                            border: "1px solid var(--border)",
                            color: "var(--ink-muted)",
                          }
                    }
                  >
                    {level}
                  </button>
                );
              })}
            </div>
            <p className="ovo-hint">{t("mp.reasoningHint")}</p>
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
          <div>
            <label htmlFor={`${base}-cost-cache-read`} className="ovo-label">
              {t("mp.costCacheRead")}
            </label>
            <input
              id={`${base}-cost-cache-read`}
              data-testid={`${base}-cost-cache-read`}
              value={costCacheRead}
              onChange={(event) => setCostCacheRead(event.target.value)}
              inputMode="decimal"
              className="ovo-input"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor={`${base}-cost-cache-write`} className="ovo-label">
              {t("mp.costCacheWrite")}
            </label>
            <input
              id={`${base}-cost-cache-write`}
              data-testid={`${base}-cost-cache-write`}
              value={costCacheWrite}
              onChange={(event) => setCostCacheWrite(event.target.value)}
              inputMode="decimal"
              className="ovo-input"
              autoComplete="off"
            />
          </div>
        </div>
      )}

      {/* -- capability tags ------------------------------------------------------- */}
      <div className="mt-2.5">
        <span id={`${base}-capabilities-label`} className="ovo-label">
          {t("mp.capabilities")}
        </span>
        <div
          role="group"
          aria-labelledby={`${base}-capabilities-label`}
          data-testid={`${base}-capabilities`}
          className="mt-1 flex flex-wrap gap-1.5"
        >
          {MODEL_CAPABILITIES.map((capability) => {
            const active = selectedCapabilities.includes(capability);
            return (
              <button
                key={capability}
                type="button"
                data-testid={`${base}-capability-${capability}`}
                aria-pressed={active}
                onClick={() => toggleCapability(capability)}
                className="cursor-pointer rounded-md px-2.5 py-1 text-xs font-medium transition-colors"
                style={
                  active
                    ? {
                        backgroundColor: "color-mix(in srgb, var(--accent) 18%, transparent)",
                        border: "1px solid var(--accent)",
                        color: "var(--accent-ink)",
                      }
                    : {
                        backgroundColor: "var(--bg-inset)",
                        border: "1px solid var(--border)",
                        color: "var(--ink-muted)",
                      }
                }
              >
                {t(`capability.${capability}`)}
              </button>
            );
          })}
        </div>
        <p className="ovo-hint">{t("mp.capabilitiesHint")}</p>
      </div>

      {/* -- actions -------------------------------------------------------------- */}
      <div className="mt-2.5 flex flex-wrap items-center gap-2">
        <button
          type="button"
          data-testid={`${base}-test-connection`}
          disabled={testing}
          onClick={() => void testConnection()}
          className="ovo-btn text-xs"
        >
          {testing ? t("settings.testing") : t("settings.testConnection")}
        </button>
        <button
          type="button"
          data-testid={saveTestid}
          disabled={
            busy ||
            (isCustom
              ? !(label.trim() && baseUrl.trim() && modelName.trim())
              : !editingId && !apiKey.trim())
          }
          onClick={() => void save()}
          className="ovo-btn-primary text-xs"
        >
          {editingId ? t("mp.update") : t("common.save")}
        </button>
        {editingId && (
          <button
            type="button"
            data-testid={`${base}-edit-cancel`}
            onClick={resetForm}
            className="ovo-btn text-xs"
          >
            {t("common.cancel")}
          </button>
        )}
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
              {normalizeModelCapabilities(connection.model_capabilities).map((capability) => (
                <span
                  key={capability}
                  className="ovo-badge"
                  data-testid={`${scope}-connection-capability-${connection.id}-${capability}`}
                  style={{ fontSize: "10px", padding: "0.05rem 0.35rem" }}
                >
                  {t(`capability.${capability}`)}
                </span>
              ))}
              {connection.is_default && (
                <span className="ovo-badge ovo-badge-accent">default</span>
              )}
              {custom && (
                <span className="text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                  {connection.context_window ? `${connection.context_window} ctx` : ""}
                  {connection.reasoning_effort_levels && connection.reasoning_effort_levels.length > 0
                    ? ` · ${connection.reasoning_effort_levels.join("/")}`
                    : ""}
                  {connection.cost_input_per_1m !== null && connection.cost_input_per_1m !== undefined
                    ? ` · $${connection.cost_input_per_1m}/1M in`
                    : ""}
                  {connection.cost_output_per_1m !== null && connection.cost_output_per_1m !== undefined
                    ? ` / $${connection.cost_output_per_1m}/1M out`
                    : ""}
                  {connection.cost_cache_read_per_1m !== null &&
                  connection.cost_cache_read_per_1m !== undefined
                    ? ` · $${connection.cost_cache_read_per_1m} cr`
                    : ""}
                  {connection.cost_cache_write_per_1m !== null &&
                  connection.cost_cache_write_per_1m !== undefined
                    ? ` / $${connection.cost_cache_write_per_1m} cw`
                    : ""}
                </span>
              )}
              <span className="ml-auto flex items-center gap-1">
                <button
                  type="button"
                  data-testid={`${scope}-connection-edit-${connection.id}`}
                  onClick={() => startEdit(connection)}
                  className="ovo-btn-ghost text-xs"
                  style={{ padding: "0.1rem 0.4rem" }}
                >
                  {t("mp.edit")}
                </button>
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