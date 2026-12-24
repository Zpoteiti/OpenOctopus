/**
 * Shared helpers for expanding model connections against the catalog and
 * grouping them into the 3-level ModelPicker structure (`Owner -> Provider -> Model`).
 */

import type { ModelPickerGroup } from "../components/ModelPicker";
import type {
  AvailableModelsResponse,
  ModelCapability,
  ModelCatalogProvider,
  ModelCatalogSpec,
  ModelConnection,
} from "./types";

export interface ExpandedModelItem {
  modelId: string;
  modelLabel: string;
  providerLabel: string;
}

/** Missing/empty capability tags default to `["chat"]` for backward compatibility. */
export function normalizeModelCapabilities(
  capabilities?: ModelCapability[] | null,
): ModelCapability[] {
  if (Array.isArray(capabilities) && capabilities.length > 0) return capabilities;
  return ["chat"];
}

/** Filter a catalog provider's models by capability (treating untagged specs as `["chat"]`). */
export function filterCatalogModelsByCapability(
  models: ModelCatalogSpec[],
  capability?: ModelCapability,
): ModelCatalogSpec[] {
  if (!capability) return models;
  const matched = models.filter((model) =>
    normalizeModelCapabilities(model.capabilities).includes(capability),
  );
  if (matched.length > 0) return matched;
  // Any chat model can serve as a fallback for `fast_decision` when a provider has
  // no dedicated lightweight/mini/flash tier tagged.
  if (capability === "fast_decision") {
    return models.filter((model) =>
      normalizeModelCapabilities(model.capabilities).includes("chat"),
    );
  }
  return [];
}

export function modelsForConnection(
  connection: ModelConnection,
  catalogProviders: ModelCatalogProvider[],
  filter?: { capability?: ModelCapability },
): ExpandedModelItem[] {
  const isCustomConn =
    connection.provider === "openai_compatible" || connection.provider === "custom";
  const fallback: ExpandedModelItem[] = [
    {
      modelId: connection.default_model ?? "",
      modelLabel: connection.default_model || connection.provider,
      providerLabel: connection.name,
    },
  ];
  if (isCustomConn) return fallback;
  const catalogEntry = catalogProviders.find(
    (item) => item.id === connection.provider || item.label === connection.provider,
  );
  if (!catalogEntry || catalogEntry.models.length === 0) return fallback;
  const allowed =
    connection.allowed_models && connection.allowed_models.length > 0
      ? new Set(connection.allowed_models)
      : null;
  let filtered = allowed
    ? catalogEntry.models.filter((model) => allowed.has(model.id))
    : catalogEntry.models;
  if (filter?.capability) {
    filtered = filterCatalogModelsByCapability(filtered, filter.capability);
  }
  if (filtered.length === 0) return fallback;

  // Put the connection's configured `default_model` first if present in the filtered list.
  const defaultId = connection.default_model?.trim();
  const ordered =
    defaultId && filtered.some((m) => m.id === defaultId)
      ? [
          ...filtered.filter((m) => m.id === defaultId),
          ...filtered.filter((m) => m.id !== defaultId),
        ]
      : filtered;

  return ordered.map((model) => ({
    modelId: model.id,
    modelLabel: model.name,
    providerLabel: connection.name,
  }));
}

export function buildModelPickerGroups(
  available: AvailableModelsResponse | null,
  catalogProviders: ModelCatalogProvider[],
  labels: { orgFallback: string; personalFallback: string },
  filter?: { capability?: ModelCapability },
): ModelPickerGroup[] {
  if (!available) return [];
  const result: ModelPickerGroup[] = [];
  const byKey = new Map<string, ModelPickerGroup>();
  const seenValues = new Map<string, Set<string>>();
  const push = (
    connection: ModelConnection,
    scope: "org" | "personal",
    fallbackOwner: string,
  ) => {
    const capabilities = normalizeModelCapabilities(connection.model_capabilities);
    if (filter?.capability && !capabilities.includes(filter.capability)) return;
    const ownerLabel = connection.owner_name?.trim() || fallbackOwner;
    const providerLabel = connection.name;
    const options = modelsForConnection(connection, catalogProviders, filter).map((item) => ({
      value: `${connection.id}::${item.modelId}`,
      modelId: item.modelId,
      modelLabel: item.modelLabel,
      providerLabel: item.providerLabel,
      ownerLabel,
      scope,
      capabilities,
    }));
    if (options.length === 0) return;
    const key = `${scope}\0${ownerLabel}\0${providerLabel.trim().toLowerCase()}`;
    let group = byKey.get(key);
    if (!group) {
      group = {
        id: connection.id,
        providerLabel,
        ownerLabel,
        scope,
        options: [],
      };
      byKey.set(key, group);
      seenValues.set(key, new Set());
      result.push(group);
    }
    const seen = seenValues.get(key)!;
    for (const opt of options) {
      if (seen.has(opt.value)) continue;
      seen.add(opt.value);
      group.options.push(opt);
    }
  };
  for (const connection of available.org ?? []) push(connection, "org", labels.orgFallback);
  for (const connection of available.personal ?? []) {
    push(connection, "personal", labels.personalFallback);
  }
  return result;
}
