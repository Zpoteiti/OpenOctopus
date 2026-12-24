/**
 * Shared model-provider panel (v2.1) — reused by BOTH Personal Settings
 * (BYOK) and Organizations (Org Models).
 *
 * Connections are split into 5 collapsible capability categories, each with
 * its own independent form:
 *   1. chat            — Configure LLM (expanded by default)
 *   2. voice_realtime  — Realtime Voice (Live Call)
 *   3. stt             — Speech-to-Text (STT)
 *   4. tts             — Text-to-Speech (TTS)
 *   5. fast_decision   — Fast Decision (Desktop GUI)
 *
 * Each section automatically submits `model_capabilities: [category]` — no
 * capability chip toggles. `vision` is never shown in the UI (DeepAgents
 * handles vision fallback automatically).
 *
 * Progressive disclosure per section:
 * - Built-in / `models.dev` catalog providers: ONLY an API key.
 * - `openai_compatible` (custom): voice/stt/tts show ONLY the 4 essential
 *   fields (label, base URL, model ID, API key); chat/fast_decision reveal
 *   the full OpenAI-compatible metadata set (context window, reasoning
 *   effort, pricing).
 */

import { useCallback, useEffect, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { filterCatalogModelsByCapability, normalizeModelCapabilities } from "../lib/modelPicker";
import type {
  ModelCapability,
  ModelCatalogProvider,
  ModelConfigTest,
  ModelConnection,
  ModelConnectionInput,
} from "../lib/types";
import { IconChevronDown, IconChevronRight, IconTrash } from "./Icons";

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

/** The 5 user-visible capability categories (never `vision`). */
const VISIBLE_CATEGORIES = [
  "chat",
  "voice_realtime",
  "stt",
  "tts",
  "fast_decision",
] as const;

type VisibleCategory = (typeof VISIBLE_CATEGORIES)[number];

function isVisibleCategory(value: ModelCapability | null | undefined): value is VisibleCategory {
  return typeof value === "string" && (VISIBLE_CATEGORIES as readonly string[]).includes(value);
}

/** Lean custom form: only label, base URL, model ID and API key. */
function isLeanCategory(category: VisibleCategory): boolean {
  return category === "voice_realtime" || category === "stt" || category === "tts";
}

function isCustomConnection(connection: ModelConnection): boolean {
  return connection.provider === "openai_compatible" || connection.provider === "custom";
}

function slugifyLabel(value: string): string {
  const slug = value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return slug || "custom";
}

function customMetaText(connection: ModelConnection): string {
  const parts: string[] = [];
  if (connection.context_window) parts.push(`${connection.context_window} ctx`);
  if (
    connection.reasoning_effort_levels &&
    connection.reasoning_effort_levels.length > 0
  ) {
    parts.push(connection.reasoning_effort_levels.join("/"));
  }
  const pricing: string[] = [];
  if (
    connection.cost_input_per_1m !== null &&
    connection.cost_input_per_1m !== undefined
  ) {
    pricing.push(`$${connection.cost_input_per_1m}/1M in`);
  }
  if (
    connection.cost_output_per_1m !== null &&
    connection.cost_output_per_1m !== undefined
  ) {
    pricing.push(`$${connection.cost_output_per_1m}/1M out`);
  }
  if (
    connection.cost_cache_read_per_1m !== null &&
    connection.cost_cache_read_per_1m !== undefined
  ) {
    pricing.push(`$${connection.cost_cache_read_per_1m} cr`);
  }
  if (
    connection.cost_cache_write_per_1m !== null &&
    connection.cost_cache_write_per_1m !== undefined
  ) {
    pricing.push(`$${connection.cost_cache_write_per_1m} cw`);
  }
  if (pricing.length > 0) parts.push(pricing.join(" / "));
  return parts.join(" · ");
}

type ConnectionEntry =
  | { kind: "single"; connection: ModelConnection }
  | {
      kind: "group";
      label: string;
      slug: string;
      connections: ModelConnection[];
    };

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
  /** Deep-link target category: auto-expands and scrolls the section into view. */
  initialCategory?: ModelCapability | null;
  /** Setup wizard: show only the chat (`Configure LLM`) category. */
  chatOnly?: boolean;
  /** When true, collapse all 5 capability sections initially (except any deep-linked initialCategory). */
  defaultCollapsed?: boolean;
}

export function ModelProviderPanel({
  scope,
  teamId,
  base,
  saveTestid,
  onChanged,
  initialCategory,
  chatOnly = false,
  defaultCollapsed = false,
}: ModelProviderPanelProps) {
  const { t } = useI18n();
  const [connections, setConnections] = useState<ModelConnection[]>([]);
  const [catalog, setCatalog] = useState<ModelCatalogProvider[]>([]);
  const [openSections, setOpenSections] = useState<Record<VisibleCategory, boolean>>(() => ({
    chat: chatOnly || (!defaultCollapsed) || (isVisibleCategory(initialCategory) && initialCategory === "chat"),
    voice_realtime: isVisibleCategory(initialCategory) && initialCategory === "voice_realtime",
    stt: isVisibleCategory(initialCategory) && initialCategory === "stt",
    tts: isVisibleCategory(initialCategory) && initialCategory === "tts",
    fast_decision: isVisibleCategory(initialCategory) && initialCategory === "fast_decision",
  }));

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

  // Deep-link: auto-expand the requested section and scroll it into view.
  useEffect(() => {
    if (!isVisibleCategory(initialCategory)) return;
    const category = initialCategory;
    setOpenSections((current) => (current[category] ? current : { ...current, [category]: true }));
    if (typeof document === "undefined") return;
    const target = document.querySelector(`[data-testid="${base}-section-${category}"]`) as
      | HTMLElement
      | null;
    target?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [initialCategory, base]);

  const toggleSection = (category: VisibleCategory) => {
    setOpenSections((current) => ({ ...current, [category]: !current[category] }));
  };

  const categories: readonly VisibleCategory[] = chatOnly
    ? ["chat"]
    : VISIBLE_CATEGORIES;

  return (
    <div data-testid={`${base}-panel`}>
      {categories.map((category) => {
        const count = connections.filter((connection) =>
          normalizeModelCapabilities(connection.model_capabilities).includes(category),
        ).length;
        const open = openSections[category];
        return (
          <section
            key={category}
            id={`${base}-section-${category}`}
            data-testid={`${base}-section-${category}`}
            className="ovo-inset mb-2 overflow-hidden"
          >
            <button
              type="button"
              data-testid={`${base}-section-toggle-${category}`}
              aria-expanded={open}
              aria-controls={`${base}-section-body-${category}`}
              onClick={() => toggleSection(category)}
              className="flex w-full cursor-pointer items-center gap-2 px-3 py-2 text-left"
            >
              <span className="shrink-0" style={{ color: "var(--ink-muted)" }}>
                {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
              </span>
              <span className="min-w-0 flex-1">
                <span className="flex items-center gap-2">
                  <span
                    className="text-xs font-semibold"
                    style={{ color: "var(--ink-primary)" }}
                  >
                    {t(`mp.section.${category}.title`)}
                  </span>
                  <span
                    className="ovo-badge"
                    data-testid={`${base}-section-count-${category}`}
                    style={{ fontSize: "10px", padding: "0.05rem 0.35rem" }}
                  >
                    {count}
                  </span>
                </span>
                <span
                  className="mt-0.5 block truncate text-[11px]"
                  style={{ color: "var(--ink-muted)" }}
                >
                  {t(`mp.section.${category}.desc`)}
                </span>
              </span>
            </button>
            {open && (
              <div id={`${base}-section-body-${category}`} className="px-3 pb-3">
                <CategoryModelSection
                  category={category}
                  scope={scope}
                  teamId={teamId}
                  base={base}
                  saveTestid={saveTestid}
                  catalog={catalog}
                  connections={connections}
                  onRefresh={refreshConnections}
                  onChanged={onChanged}
                />
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}

interface CategoryModelSectionProps {
  category: VisibleCategory;
  scope: "user" | "org";
  teamId?: string | null;
  base: string;
  saveTestid: string;
  catalog: ModelCatalogProvider[];
  connections: ModelConnection[];
  onRefresh: () => Promise<void>;
  onChanged?: () => Promise<void>;
}

function CategoryModelSection({
  category,
  scope,
  teamId,
  base,
  saveTestid,
  catalog,
  connections,
  onRefresh,
  onChanged,
}: CategoryModelSectionProps) {
  const { t } = useI18n();
  const isOrg = scope === "org";
  const lean = isLeanCategory(category);

  // Backward-compatible test ids: `chat` keeps the exact legacy ids; the
  // other categories append `-${category}` so expanded sections never collide.
  const tid = useCallback(
    (name: string) => (category === "chat" ? `${base}-${name}` : `${base}-${name}-${category}`),
    [base, category],
  );
  const saveTid = category === "chat" ? saveTestid : `${saveTestid}-${category}`;

  const [provider, setProvider] = useState<string>("openai");
  const [label, setLabel] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [modelName, setModelName] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [contextWindow, setContextWindow] = useState("");
  const [selectedEfforts, setSelectedEfforts] = useState<string[]>([]);
  const [costIn, setCostIn] = useState("");
  const [costOut, setCostOut] = useState("");
  const [costCacheRead, setCostCacheRead] = useState("");
  const [costCacheWrite, setCostCacheWrite] = useState("");
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>({});
  const [editingId, setEditingId] = useState<string | null>(null);

  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ModelConfigTest | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const rawBuiltinCatalog =
    catalog.length > 0
      ? catalog.filter((item) => item.id !== "openai_compatible" && item.id !== "custom")
      : [];
  const capabilityCatalog =
    rawBuiltinCatalog.length > 0 && category !== "chat"
      ? rawBuiltinCatalog.filter(
          (item) => filterCatalogModelsByCapability(item.models, category).length > 0,
        )
      : rawBuiltinCatalog;
  const builtinIds =
    rawBuiltinCatalog.length > 0
      ? (capabilityCatalog.length > 0 ? capabilityCatalog : rawBuiltinCatalog).map(
          (item) => item.id,
        )
      : [...BUILTIN_PROVIDERS];
  const providerOptions = [...builtinIds, "openai_compatible"];
  const isCustom = provider === "openai_compatible" || provider === "custom";
  const catalogEntry = catalog.find((item) => item.id === provider) ?? null;
  const categoryCatalogModels = catalogEntry
    ? filterCatalogModelsByCapability(catalogEntry.models, category)
    : [];
  const showBuiltInModelPicker = false;

  useEffect(() => {
    if (!editingId && !providerOptions.includes(provider)) {
      setProvider(providerOptions[0] ?? "openai_compatible");
    }
  }, [editingId, provider, providerOptions]);

  useEffect(() => {
    if (!showBuiltInModelPicker) return;
    if (!modelName || !categoryCatalogModels.some((m) => m.id === modelName)) {
      setModelName(categoryCatalogModels[0]?.id ?? "");
    }
  }, [showBuiltInModelPicker, categoryCatalogModels, modelName]);

  const labelFor = (id: string) => {
    const entry = catalog.find((item) => item.id === id);
    return entry?.label ?? id;
  };

  const sectionConnections = connections.filter((connection) =>
    normalizeModelCapabilities(connection.model_capabilities).includes(category),
  );

  const resetForm = () => {
    setEditingId(null);
    setLabel("");
    setBaseUrl("");
    setModelName("");
    setApiKey("");
    setContextWindow("");
    setSelectedEfforts([]);
    setCostIn("");
    setCostOut("");
    setCostCacheRead("");
    setCostCacheWrite("");
    setAdvancedOpen(false);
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
      connection.cost_cache_write_per_1m !== null &&
        connection.cost_cache_write_per_1m !== undefined
        ? String(connection.cost_cache_write_per_1m)
        : "",
    );
    const hasAdvancedValues =
      (connection.context_window !== null && connection.context_window !== undefined) ||
      Boolean(
        connection.reasoning_effort_levels &&
          connection.reasoning_effort_levels.length > 0,
      ) ||
      (connection.cost_input_per_1m !== null &&
        connection.cost_input_per_1m !== undefined) ||
      (connection.cost_output_per_1m !== null &&
        connection.cost_output_per_1m !== undefined) ||
      (connection.cost_cache_read_per_1m !== null &&
        connection.cost_cache_read_per_1m !== undefined) ||
      (connection.cost_cache_write_per_1m !== null &&
        connection.cost_cache_write_per_1m !== undefined);
    setAdvancedOpen(hasAdvancedValues);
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
      const capabilities: ModelCapability[] = [category];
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
            model_capabilities: capabilities,
          }
        : {
            name: labelFor(provider),
            provider,
            api_key: apiKey.trim() || null,
            default_model:
              category !== "chat"
                ? modelName.trim() || categoryCatalogModels[0]?.id || null
                : null,
            model_capabilities: capabilities,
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
              model_capabilities: capabilities,
            }
          : {
              name: labelFor(provider),
              default_model:
                category !== "chat"
                  ? modelName.trim() || categoryCatalogModels[0]?.id || null
                  : null,
              model_capabilities: capabilities,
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
      await onRefresh();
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
        model_name: isCustom
          ? modelName.trim()
          : (modelName.trim() || categoryCatalogModels[0]?.id || catalogEntry?.models[0]?.id || ""),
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
    await onRefresh();
    if (onChanged) await onChanged();
  };

  const connectionEntries: ConnectionEntry[] = [];
  const groupIndexByLabel = new Map<string, number>();
  for (const connection of sectionConnections) {
    if (!isCustomConnection(connection)) {
      connectionEntries.push({ kind: "single", connection });
      continue;
    }
    const label = connection.name.trim() || connection.provider;
    const existingIndex = groupIndexByLabel.get(label);
    if (existingIndex === undefined) {
      groupIndexByLabel.set(label, connectionEntries.length);
      connectionEntries.push({
        kind: "group",
        label,
        slug: slugifyLabel(label),
        connections: [connection],
      });
    } else {
      const entry = connectionEntries[existingIndex];
      if (entry.kind === "group") entry.connections.push(connection);
    }
  }

  const renderConnectionActions = (connection: ModelConnection) => (
    <div className="flex shrink-0 items-center gap-2">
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
    </div>
  );

  const renderFlatConnection = (connection: ModelConnection) => {
    const custom = isCustomConnection(connection);
    const extraCapabilities = normalizeModelCapabilities(connection.model_capabilities).filter(
      (capability) => capability !== category && capability !== "vision",
    );
    const meta = customMetaText(connection);
    return (
      <div
        key={connection.id}
        data-testid={`${scope}-connection-${connection.id}`}
        className="mb-1.5 flex items-start justify-between gap-3"
      >
        <div className="min-w-0 flex-1 flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="font-medium" style={{ color: "var(--ink-primary)" }}>
            {connection.name}
          </span>
          <span style={{ color: "var(--ink-muted)" }}>
            {connection.provider}
            {connection.default_model ? `/${connection.default_model}` : ""}
            {connection.api_key_masked ? ` · ${connection.api_key_masked}` : ""}
          </span>
          <span
            className="ovo-badge"
            data-testid={`${scope}-connection-kind-${connection.id}`}
          >
            {custom ? t("mp.customBadge") : t("mp.catalogBadge")}
          </span>
          {extraCapabilities.map((capability) => (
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
          {custom && meta && (
            <span className="text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
              {meta}
            </span>
          )}
        </div>
        {renderConnectionActions(connection)}
      </div>
    );
  };

  const renderGroupConnection = (
    connection: ModelConnection,
    showMaskedKey: boolean,
  ) => {
    const extraCapabilities = normalizeModelCapabilities(connection.model_capabilities).filter(
      (capability) => capability !== category && capability !== "vision",
    );
    const meta = customMetaText(connection);
    return (
      <div
        key={connection.id}
        data-testid={`${scope}-connection-${connection.id}`}
        className="mb-1.5 flex items-start justify-between gap-3 last:mb-0"
      >
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span
              className="truncate font-mono text-xs font-semibold"
              style={{ color: "var(--ink-primary)" }}
            >
              {connection.default_model || connection.provider}
            </span>
            <span
              data-testid={`${scope}-connection-kind-${connection.id}`}
              className="sr-only"
            >
              {t("mp.customBadge")}
            </span>
            {showMaskedKey && connection.api_key_masked && (
              <span
                className="font-mono text-[10.5px]"
                style={{ color: "var(--ink-muted)" }}
              >
                {connection.api_key_masked}
              </span>
            )}
            {extraCapabilities.map((capability) => (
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
          </div>
          {meta && (
            <div
              className="mt-0.5 truncate text-[10.5px]"
              style={{ color: "var(--ink-muted)" }}
            >
              {meta}
            </div>
          )}
        </div>
        {renderConnectionActions(connection)}
      </div>
    );
  };

  return (
    <div data-testid={`${base}-category-${category}`}>
      {/* -- provider selection -------------------------------------------------- */}
      <label htmlFor={tid("provider")} className="ovo-label">
        {t("settings.provider")}
      </label>
      <select
        id={tid("provider")}
        data-testid={tid("provider")}
        value={provider}
        disabled={editingId !== null}
        onChange={(event) => {
          setProvider(event.target.value);
          setAdvancedOpen(false);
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

      {/* -- built-in catalog disclosure: API key (+ capability-filtered model for non-chat) */}
      {!isCustom && (
        <div className="mt-2.5 max-w-md space-y-2.5">
          {showBuiltInModelPicker && (
            <div>
              <label htmlFor={tid("default-model")} className="ovo-label">
                {t("mp.defaultModel")}
              </label>
              <select
                id={tid("default-model")}
                data-testid={tid("default-model")}
                value={modelName || categoryCatalogModels[0]?.id || ""}
                onChange={(event) => setModelName(event.target.value)}
                className="ovo-input font-mono"
              >
                {categoryCatalogModels.map((model) => (
                  <option key={model.id} value={model.id}>
                    {model.name === model.id ? model.id : `${model.name} (${model.id})`}
                  </option>
                ))}
              </select>
              <p className="ovo-hint">{t("mp.defaultModelHint")}</p>
            </div>
          )}
          <div>
            <label htmlFor={tid("api-key")} className="ovo-label">
              {t("mp.builtInApiKey")}
            </label>
            <input
              id={tid("api-key")}
              data-testid={tid("api-key")}
              type="password"
              value={apiKey}
              onChange={(event) => setApiKey(event.target.value)}
              autoComplete="off"
              aria-describedby={tid("catalog-key-hint")}
              className="ovo-input"
            />
            <p id={tid("catalog-key-hint")} className="ovo-hint">
              {editingId ? t("mp.editingHint") : t("mp.catalogKeyHint")}
            </p>
          </div>
        </div>
      )}

      {/* -- custom OpenAI-compatible disclosure: ONLY when `custom` is selected - */}
      {isCustom && (
        <div className="mt-2.5 grid gap-2.5 sm:grid-cols-2">
          <div>
            <label htmlFor={tid("label")} className="ovo-label">
              {t("mp.customLabel")}
            </label>
            <input
              id={tid("label")}
              data-testid={tid("label")}
              value={label}
              onChange={(event) => setLabel(event.target.value)}
              className="ovo-input"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor={tid("base-url")} className="ovo-label">
              {t("mp.customBaseUrl")}
            </label>
            <input
              id={tid("base-url")}
              data-testid={tid("base-url")}
              value={baseUrl}
              onChange={(event) => setBaseUrl(event.target.value)}
              inputMode="url"
              className="ovo-input"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor={tid("model-id")} className="ovo-label">
              {t("mp.customModelId")}
            </label>
            <input
              id={tid("model-id")}
              data-testid={tid("model-id")}
              value={modelName}
              onChange={(event) => setModelName(event.target.value)}
              className="ovo-input font-mono"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor={tid("api-key")} className="ovo-label">
              {t("mp.customApiKey")}
            </label>
            <input
              id={tid("api-key")}
              data-testid={tid("api-key")}
              type="password"
              value={apiKey}
              onChange={(event) => setApiKey(event.target.value)}
              autoComplete="off"
              className="ovo-input"
            />
          </div>

          {!lean && (
            <>
              <div className="sm:col-span-2">
                <button
                  type="button"
                  data-testid={tid("advanced-toggle")}
                  aria-expanded={advancedOpen}
                  aria-controls={tid("advanced-fields")}
                  onClick={() => setAdvancedOpen((current) => !current)}
                  className="ovo-btn-ghost inline-flex items-center gap-1 text-xs"
                  style={{ padding: "0.2rem 0" }}
                >
                  {advancedOpen ? (
                    <IconChevronDown size={14} />
                  ) : (
                    <IconChevronRight size={14} />
                  )}
                  {t("mp.advancedOptions")}
                </button>
              </div>
              {advancedOpen && (
                <div
                  id={tid("advanced-fields")}
                  className="grid gap-2.5 sm:col-span-2 sm:grid-cols-2"
                >
                  <div>
                    <label htmlFor={tid("context-window")} className="ovo-label">
                      {t("mp.contextWindow")}
                    </label>
                    <input
                      id={tid("context-window")}
                      data-testid={tid("context-window")}
                      value={contextWindow}
                      onChange={(event) => setContextWindow(event.target.value)}
                      placeholder="128000"
                      inputMode="numeric"
                      className="ovo-input"
                      autoComplete="off"
                    />
                  </div>
                  <div className="sm:col-span-2">
                    <span id={tid("reasoning-label")} className="ovo-label">
                      {t("mp.reasoningEffort")}
                    </span>
                    <div
                      role="group"
                      aria-labelledby={tid("reasoning-label")}
                      data-testid={tid("reasoning")}
                      className="mt-1 flex flex-wrap gap-1.5"
                    >
                      {REASONING_EFFORT_LEVELS.map((level) => {
                        const active = selectedEfforts.includes(level);
                        return (
                          <button
                            key={level}
                            type="button"
                            data-testid={tid(`reasoning-${level}`)}
                            aria-pressed={active}
                            onClick={() => toggleEffort(level)}
                            className="cursor-pointer rounded-md px-2.5 py-1 text-xs font-medium transition-colors"
                            style={
                              active
                                ? {
                                    backgroundColor:
                                      "color-mix(in srgb, var(--accent) 18%, transparent)",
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
                    <label htmlFor={tid("cost-in")} className="ovo-label">
                      {t("mp.costIn")}
                    </label>
                    <input
                      id={tid("cost-in")}
                      data-testid={tid("cost-in")}
                      value={costIn}
                      onChange={(event) => setCostIn(event.target.value)}
                      inputMode="decimal"
                      className="ovo-input"
                      autoComplete="off"
                    />
                  </div>
                  <div>
                    <label htmlFor={tid("cost-out")} className="ovo-label">
                      {t("mp.costOut")}
                    </label>
                    <input
                      id={tid("cost-out")}
                      data-testid={tid("cost-out")}
                      value={costOut}
                      onChange={(event) => setCostOut(event.target.value)}
                      inputMode="decimal"
                      className="ovo-input"
                      autoComplete="off"
                    />
                  </div>
                  <div>
                    <label htmlFor={tid("cost-cache-read")} className="ovo-label">
                      {t("mp.costCacheRead")}
                    </label>
                    <input
                      id={tid("cost-cache-read")}
                      data-testid={tid("cost-cache-read")}
                      value={costCacheRead}
                      onChange={(event) => setCostCacheRead(event.target.value)}
                      inputMode="decimal"
                      className="ovo-input"
                      autoComplete="off"
                    />
                  </div>
                  <div>
                    <label htmlFor={tid("cost-cache-write")} className="ovo-label">
                      {t("mp.costCacheWrite")}
                    </label>
                    <input
                      id={tid("cost-cache-write")}
                      data-testid={tid("cost-cache-write")}
                      value={costCacheWrite}
                      onChange={(event) => setCostCacheWrite(event.target.value)}
                      inputMode="decimal"
                      className="ovo-input"
                      autoComplete="off"
                    />
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      )}

      {/* -- actions -------------------------------------------------------------- */}
      <div className="mt-2.5 flex flex-wrap items-center gap-2">
        <button
          type="button"
          data-testid={tid("test-connection")}
          disabled={testing}
          onClick={() => void testConnection()}
          className="ovo-btn text-xs"
        >
          {testing ? t("settings.testing") : t("settings.testConnection")}
        </button>
        <button
          type="button"
          data-testid={saveTid}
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
            data-testid={tid("edit-cancel")}
            onClick={resetForm}
            className="ovo-btn text-xs"
          >
            {t("common.cancel")}
          </button>
        )}
      </div>
      {testResult && (
        <div
          data-testid={tid("test-result")}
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
          data-testid={tid("test-error")}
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

      {/* -- connected providers in this category -------------------------------- */}
      <div className="mt-3">
        {sectionConnections.length === 0 && (
          <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
            {t("settings.noConnections")}
          </div>
        )}
        {connectionEntries.map((entry) => {
          if (entry.kind === "single") return renderFlatConnection(entry.connection);
          if (entry.connections.length === 1) {
            return renderFlatConnection(entry.connections[0]);
          }
          const expanded = expandedGroups[entry.label] ?? false;
          const maskedKeys = entry.connections.map((connection) =>
            (connection.api_key_masked ?? "").trim(),
          );
          const sharedMasked =
            maskedKeys.length > 0 &&
            maskedKeys[0].length > 0 &&
            maskedKeys.every((mask) => mask === maskedKeys[0])
              ? maskedKeys[0]
              : null;
          return (
            <div
              key={`group-${entry.label}`}
              data-testid={`${base}-custom-group-${category}-${entry.slug}`}
              className="mb-1.5 overflow-hidden rounded-lg"
              style={{
                border: "1px solid var(--border)",
                backgroundColor: "var(--bg-inset)",
              }}
            >
              <button
                type="button"
                data-testid={`${base}-custom-group-toggle-${category}-${entry.slug}`}
                aria-expanded={expanded}
                aria-controls={`${base}-custom-group-body-${category}-${entry.slug}`}
                onClick={() =>
                  setExpandedGroups((current) => ({
                    ...current,
                    [entry.label]: !(current[entry.label] ?? false),
                  }))
                }
                className="flex w-full cursor-pointer items-center gap-2 px-2.5 py-2 text-left"
              >
                <span className="shrink-0" style={{ color: "var(--ink-muted)" }}>
                  {expanded ? (
                    <IconChevronDown size={14} />
                  ) : (
                    <IconChevronRight size={14} />
                  )}
                </span>
                <span
                  className="min-w-0 flex-1 truncate text-xs font-semibold"
                  style={{ color: "var(--ink-primary)" }}
                >
                  {entry.label}
                </span>
                <span
                  className="ovo-badge shrink-0"
                  style={{ fontSize: "10px", padding: "0.05rem 0.35rem" }}
                >
                  {t("mp.customBadge")}
                </span>
                <span
                  className="ovo-badge shrink-0"
                  style={{ fontSize: "10px", padding: "0.05rem 0.35rem" }}
                >
                  {entry.connections.length}
                </span>
                {sharedMasked && (
                  <span
                    className="shrink-0 font-mono text-[10.5px]"
                    style={{ color: "var(--ink-muted)" }}
                  >
                    {sharedMasked}
                  </span>
                )}
              </button>
              {expanded && (
                <div
                  id={`${base}-custom-group-body-${category}-${entry.slug}`}
                  className="border-t px-2.5 py-2"
                  style={{ borderColor: "var(--border)" }}
                >
                  {entry.connections.map((connection) =>
                    renderGroupConnection(connection, sharedMasked === null),
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
