/**
 * Searchable, favoritable model picker popover inspired by OpenCode.
 *
 * - Closed trigger displays only the active model name.
 * - Popover mounts its list lazily only when open (zero DOM cost while closed).
 * - Favorites pin to the top and persist in `localStorage`.
 * - 3-level collapsible hierarchy: Owner (`Personal` / `org_name`) -> Provider -> Model.
 * - Providers collapse cleanly and slice to 15 items by default when not searching.
 * - Uses native Popover API + CSS Anchor Positioning (`@supports`-gated), with
 *   a viewport-safe `getBoundingClientRect()` fallback for browsers without it.
 */

import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";

import { useI18n } from "../lib/i18n";
import { normalizeModelCapabilities } from "../lib/modelPicker";
import type { ModelCapability } from "../lib/types";
import { IconCheck, IconChevronDown, IconChevronRight, IconClose, IconSearch, IconStar } from "./Icons";

export interface ModelPickerOption {
  value: string;
  modelId: string;
  modelLabel: string;
  providerLabel: string;
  ownerLabel: string;
  scope: "org" | "personal";
  /** Capability tags (missing/empty defaults to `["chat"]`). */
  capabilities?: ModelCapability[];
}

export interface ModelPickerGroup {
  id: string;
  providerLabel: string;
  ownerLabel: string;
  scope: "org" | "personal";
  options: ModelPickerOption[];
}

const FAVORITES_STORAGE_KEY = "ovo.favorite_models.v1";
const INITIAL_PER_PROVIDER = 15;
const MAX_SEARCH_ROWS = 200;

type PopoverEl = HTMLDivElement & {
  showPopover?: () => void;
  hidePopover?: () => void;
};

function loadFavorites(): Set<string> {
  try {
    const raw = localStorage.getItem(FAVORITES_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.filter((item): item is string => typeof item === "string"));
  } catch {
    return new Set();
  }
}

function saveFavorites(favorites: Set<string>): void {
  try {
    localStorage.setItem(FAVORITES_STORAGE_KEY, JSON.stringify([...favorites]));
  } catch {
    // Storage unavailable — keep favorites in memory for this session.
  }
}

function matchesTokens(option: ModelPickerOption, tokens: string[]): boolean {
  if (tokens.length === 0) return true;
  const haystack =
    `${option.modelLabel} ${option.modelId} ${option.providerLabel} ${option.ownerLabel}`.toLowerCase();
  return tokens.every((token) => haystack.includes(token));
}

function supportsAnchorPositioning(): boolean {
  return (
    typeof CSS !== "undefined" &&
    typeof CSS.supports === "function" &&
    CSS.supports("position-area: block-start")
  );
}

interface FlatRow {
  key: string;
  option: ModelPickerOption;
}

export function ModelPicker({
  groups,
  value,
  onChange,
  favorites: controlledFavorites,
  onToggleFavorite,
  triggerTestId = "chat-model",
  popoverTestId = "chat-model-popover",
  ariaLabel,
  allowEmpty = false,
  emptyLabel,
  compact = false,
  capability,
}: {
  groups: ModelPickerGroup[];
  value: string;
  onChange: (value: string) => void;
  favorites?: string[];
  onToggleFavorite?: (value: string) => void;
  triggerTestId?: string;
  popoverTestId?: string;
  ariaLabel?: string;
  allowEmpty?: boolean;
  emptyLabel?: string;
  compact?: boolean;
  /** Optional capability filter (missing/empty capabilities count as `["chat"]`). */
  capability?: ModelCapability;
}) {
  const { t } = useI18n();
  const effectiveAriaLabel = ariaLabel ?? t("chat.model");
  const effectiveEmptyLabel = emptyLabel ?? t("chat.model");
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const panelId = `ovo-mp-panel-${uid}`;
  const anchorName = `--ovo-mp-${uid}`;

  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [localFavorites, setLocalFavorites] = useState<Set<string>>(() => loadFavorites());
  const favorites = useMemo(
    () => (controlledFavorites !== undefined ? new Set(controlledFavorites) : localFavorites),
    [controlledFavorites, localFavorites],
  );
  const [collapsedOwners, setCollapsedOwners] = useState<Set<string>>(() => new Set());
  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(() => new Set());
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(() => new Set());
  const [highlightIndex, setHighlightIndex] = useState(0);
  const [fallbackStyle, setFallbackStyle] = useState<CSSProperties | null>(null);

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const panelRef = useRef<PopoverEl | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const rowRefs = useRef<Map<string, HTMLDivElement>>(new Map());

  const hasAnchorCss = useMemo(() => supportsAnchorPositioning(), []);

  const effectiveGroups = useMemo(() => {
    if (!capability) return groups;
    return groups
      .map((group) => ({
        ...group,
        options: group.options.filter((opt) =>
          normalizeModelCapabilities(opt.capabilities).includes(capability),
        ),
      }))
      .filter((group) => group.options.length > 0);
  }, [groups, capability]);

  const allOptions = useMemo(
    () => effectiveGroups.flatMap((group) => group.options),
    [effectiveGroups],
  );

  const selectedOption = useMemo(() => {
    if (allowEmpty && !value) return null;
    const found = allOptions.find((opt) => opt.value === value);
    if (found) return found;
    return allowEmpty ? null : (allOptions[0] ?? null);
  }, [allOptions, allowEmpty, value]);

  const triggerLabel = useMemo(() => {
    if (selectedOption) return selectedOption.modelLabel;
    if (allowEmpty) {
      if (!value) return effectiveEmptyLabel;
      const sep = value.indexOf("::");
      return sep >= 0 ? value.slice(sep + 2) || value : value;
    }
    return t("chat.model");
  }, [allowEmpty, effectiveEmptyLabel, selectedOption, t, value]);

  const tokens = useMemo(
    () => query.trim().toLowerCase().split(/\s+/).filter(Boolean),
    [query],
  );
  const isSearching = tokens.length > 0;
  const showEmptyOption =
    allowEmpty &&
    (!isSearching ||
      tokens.every((token) => effectiveEmptyLabel.toLowerCase().includes(token)));

  // Compute filtered favorites and 3-level owner -> provider -> model slices only when open.
  const viewData = useMemo(() => {
    type ProviderSection = {
      group: ModelPickerGroup;
      totalMatches: number;
      visibleOptions: ModelPickerOption[];
      hiddenCount: number;
    };
    type OwnerSection = {
      key: string;
      scope: "org" | "personal";
      label: string;
      totalMatches: number;
      providers: ProviderSection[];
    };

    if (!open) {
      return {
        favoriteRows: [] as ModelPickerOption[],
        ownerSections: [] as OwnerSection[],
        flatRows: [] as FlatRow[],
        totalMatches: 0,
      };
    }

    const matchingFavorites: ModelPickerOption[] = [];
    const seenFavs = new Set<string>();
    const groupMatches: Array<{ group: ModelPickerGroup; options: ModelPickerOption[] }> = [];
    let totalMatches = 0;

    for (const group of effectiveGroups) {
      const matched = isSearching
        ? group.options.filter((opt) => matchesTokens(opt, tokens))
        : group.options;
      if (matched.length === 0) continue;
      totalMatches += matched.length;
      groupMatches.push({ group, options: matched });
      for (const opt of matched) {
        if (favorites.has(opt.value) && !seenFavs.has(opt.value)) {
          seenFavs.add(opt.value);
          matchingFavorites.push(opt);
        }
      }
    }

    // Group matched providers under Level-1 owner sections (Personal first, then orgs).
    const ownerBuckets = new Map<
      string,
      {
        key: string;
        scope: "org" | "personal";
        label: string;
        items: Array<{ group: ModelPickerGroup; options: ModelPickerOption[] }>;
        totalMatches: number;
      }
    >();
    for (const entry of groupMatches) {
      const isPersonal = entry.group.scope === "personal";
      const ownerKey = isPersonal ? "personal" : `org::${entry.group.ownerLabel}`;
      const ownerLabel = isPersonal ? t("usage.scope.personal") : entry.group.ownerLabel;
      let bucket = ownerBuckets.get(ownerKey);
      if (!bucket) {
        bucket = {
          key: ownerKey,
          scope: entry.group.scope,
          label: ownerLabel,
          items: [],
          totalMatches: 0,
        };
        ownerBuckets.set(ownerKey, bucket);
      }
      bucket.items.push(entry);
      bucket.totalMatches += entry.options.length;
    }

    const orderedBuckets = [...ownerBuckets.values()].sort((a, b) => {
      if (a.scope === b.scope) return 0;
      return a.scope === "personal" ? -1 : 1;
    });

    let remainingSearchBudget = isSearching ? MAX_SEARCH_ROWS : Number.POSITIVE_INFINITY;
    const favoriteRows = matchingFavorites.slice(0, remainingSearchBudget);
    remainingSearchBudget -= favoriteRows.length;

    const ownerSections: OwnerSection[] = [];
    const flatRows: FlatRow[] = [];
    for (const opt of favoriteRows) {
      flatRows.push({ key: `fav::${opt.value}`, option: opt });
    }

    for (const bucket of orderedBuckets) {
      const ownerCollapsed = !isSearching && collapsedOwners.has(bucket.key);
      if (ownerCollapsed) {
        ownerSections.push({
          key: bucket.key,
          scope: bucket.scope,
          label: bucket.label,
          totalMatches: bucket.totalMatches,
          providers: [],
        });
        continue;
      }

      const providers: ProviderSection[] = [];
      for (const { group, options } of bucket.items) {
        const isCollapsed = !isSearching && collapsedGroups.has(group.id);
        if (isCollapsed) {
          providers.push({
            group,
            totalMatches: options.length,
            visibleOptions: [],
            hiddenCount: 0,
          });
          continue;
        }

        let visible: ModelPickerOption[];
        if (isSearching) {
          if (remainingSearchBudget <= 0) {
            providers.push({
              group,
              totalMatches: options.length,
              visibleOptions: [],
              hiddenCount: options.length,
            });
            continue;
          }
          visible = options.slice(0, remainingSearchBudget);
          remainingSearchBudget -= visible.length;
        } else if (expandedGroups.has(group.id) || options.length <= INITIAL_PER_PROVIDER) {
          visible = options;
        } else {
          const initial = options.slice(0, INITIAL_PER_PROVIDER);
          const selectedInGroup = options.find((opt) => opt.value === value);
          if (selectedInGroup && !initial.some((opt) => opt.value === selectedInGroup.value)) {
            visible = [...options.slice(0, INITIAL_PER_PROVIDER - 1), selectedInGroup];
          } else {
            visible = initial;
          }
        }

        providers.push({
          group,
          totalMatches: options.length,
          visibleOptions: visible,
          hiddenCount: Math.max(0, options.length - visible.length),
        });
        for (const opt of visible) {
          flatRows.push({ key: `grp::${group.id}::${opt.value}`, option: opt });
        }
      }

      ownerSections.push({
        key: bucket.key,
        scope: bucket.scope,
        label: bucket.label,
        totalMatches: bucket.totalMatches,
        providers,
      });
    }

    return { favoriteRows, ownerSections, flatRows, totalMatches };
  }, [
    open,
    effectiveGroups,
    isSearching,
    tokens,
    favorites,
    collapsedOwners,
    collapsedGroups,
    expandedGroups,
    value,
    t,
  ]);

  const closePopover = useCallback((returnFocus = false) => {
    const panel = panelRef.current;
    if (panel && typeof panel.hidePopover === "function") {
      try {
        if (panel.matches(":popover-open")) {
          panel.hidePopover();
        }
      } catch {
        // Ignore engines without :popover-open selector support.
      }
    }
    setOpen(false);
    setQuery("");
    if (returnFocus) {
      triggerRef.current?.focus();
    }
  }, []);

  const selectOption = useCallback(
    (opt: ModelPickerOption) => {
      onChange(opt.value);
      closePopover(true);
    },
    [onChange, closePopover],
  );

  const toggleFavorite = useCallback(
    (optValue: string) => {
      if (onToggleFavorite) {
        onToggleFavorite(optValue);
        return;
      }
      setLocalFavorites((prev) => {
        const next = new Set(prev);
        if (next.has(optValue)) next.delete(optValue);
        else next.add(optValue);
        saveFavorites(next);
        return next;
      });
    },
    [onToggleFavorite],
  );

  const toggleOwnerCollapsed = useCallback((ownerKey: string) => {
    setCollapsedOwners((prev) => {
      const next = new Set(prev);
      if (next.has(ownerKey)) next.delete(ownerKey);
      else next.add(ownerKey);
      return next;
    });
  }, []);

  const toggleGroupCollapsed = useCallback((groupId: string) => {
    setCollapsedGroups((prev) => {
      const next = new Set(prev);
      if (next.has(groupId)) next.delete(groupId);
      else next.add(groupId);
      return next;
    });
  }, []);

  const expandGroup = useCallback((groupId: string) => {
    setExpandedGroups((prev) => {
      const next = new Set(prev);
      next.add(groupId);
      return next;
    });
  }, []);

  // Reset highlight whenever search query changes or popover opens.
  useEffect(() => {
    if (!open) return;
    if (isSearching) {
      setHighlightIndex(0);
      return;
    }
    const currentIndex = viewData.flatRows.findIndex((row) => row.option.value === value);
    setHighlightIndex(currentIndex >= 0 ? currentIndex : 0);
    // Intentionally scoped to open/search transitions so starring items doesn't jump selection.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, query]);

  // Promote to top layer, position fallback when CSS Anchor Positioning is absent, and focus search.
  useLayoutEffect(() => {
    if (!open) {
      setFallbackStyle(null);
      return;
    }
    const panel = panelRef.current;
    const trigger = triggerRef.current;
    if (!panel || !trigger) return;

    if (typeof panel.showPopover === "function") {
      try {
        if (!panel.matches(":popover-open")) {
          panel.showPopover();
        }
      } catch {
        // Ignore if already open or unsupported in the current environment.
      }
    }

    const updateFallbackPosition = () => {
      if (hasAnchorCss) return;
      const rect = trigger.getBoundingClientRect();
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const width = Math.min(vw - 24, 372);
      const preferredMax = Math.min(vh * 0.68, 420);
      const left = Math.max(8, Math.min(rect.left, vw - width - 8));
      const spaceAbove = rect.top;
      const spaceBelow = vh - rect.bottom;
      const openAbove = spaceAbove >= 220 || spaceAbove >= spaceBelow;

      if (openAbove) {
        setFallbackStyle({
          position: "fixed",
          inset: "auto",
          margin: 0,
          left: `${Math.round(left)}px`,
          bottom: `${Math.round(vh - rect.top + 6)}px`,
          width: `${Math.round(width)}px`,
          maxHeight: `${Math.max(160, Math.round(Math.min(preferredMax, spaceAbove - 14)))}px`,
          transformOrigin: "bottom left",
        });
      } else {
        setFallbackStyle({
          position: "fixed",
          inset: "auto",
          margin: 0,
          left: `${Math.round(left)}px`,
          top: `${Math.round(rect.bottom + 6)}px`,
          width: `${Math.round(width)}px`,
          maxHeight: `${Math.max(160, Math.round(Math.min(preferredMax, spaceBelow - 14)))}px`,
          transformOrigin: "top left",
        });
      }
    };

    updateFallbackPosition();
    searchInputRef.current?.focus();

    const onToggle = (event: Event) => {
      const toggleEvent = event as Event & { newState?: string };
      if (toggleEvent.newState === "closed") {
        setOpen(false);
        setQuery("");
      }
    };
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (panel.contains(target) || trigger.contains(target)) return;
      closePopover(false);
    };
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      if (searchInputRef.current && searchInputRef.current.value.trim().length > 0) {
        setQuery("");
      } else {
        closePopover(true);
      }
    };

    panel.addEventListener("toggle", onToggle);
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    if (!hasAnchorCss) {
      window.addEventListener("resize", updateFallbackPosition);
      window.addEventListener("scroll", updateFallbackPosition, true);
    }

    return () => {
      panel.removeEventListener("toggle", onToggle);
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
      if (!hasAnchorCss) {
        window.removeEventListener("resize", updateFallbackPosition);
        window.removeEventListener("scroll", updateFallbackPosition, true);
      }
    };
  }, [open, hasAnchorCss, closePopover]);

  const scrollHighlightedRow = useCallback((index: number) => {
    const row = viewData.flatRows[index];
    if (!row) return;
    rowRefs.current.get(row.key)?.scrollIntoView?.({ block: "nearest" });
  }, [viewData.flatRows]);

  const handleSearchKeyDown = (event: ReactKeyboardEvent<HTMLInputElement>) => {
    const count = viewData.flatRows.length;
    if (event.key === "ArrowDown" && count > 0) {
      event.preventDefault();
      const next = (highlightIndex + 1) % count;
      setHighlightIndex(next);
      scrollHighlightedRow(next);
    } else if (event.key === "ArrowUp" && count > 0) {
      event.preventDefault();
      const next = (highlightIndex - 1 + count) % count;
      setHighlightIndex(next);
      scrollHighlightedRow(next);
    } else if (event.key === "Enter" && count > 0) {
      event.preventDefault();
      const chosen = viewData.flatRows[Math.min(highlightIndex, count - 1)];
      if (chosen) selectOption(chosen.option);
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (query.trim().length > 0) {
        setQuery("");
      } else {
        closePopover(true);
      }
    }
  };

  let runningIndex = 0;

  const renderRow = (
    rowKey: string,
    opt: ModelPickerOption,
    showProviderMeta: boolean,
    deferRender: boolean,
  ) => {
    const idx = runningIndex++;
    const isSelected = opt.value === value;
    const isHighlighted = idx === highlightIndex;
    const isFav = favorites.has(opt.value);

    return (
      <div
        key={rowKey}
        ref={(node) => {
          if (node) rowRefs.current.set(rowKey, node);
          else rowRefs.current.delete(rowKey);
        }}
        className={deferRender ? "ovo-model-row ovo-model-row-deferred" : "ovo-model-row"}
        data-selected={isSelected ? "true" : undefined}
        data-highlighted={isHighlighted ? "true" : undefined}
        onMouseEnter={() => setHighlightIndex(idx)}
      >
        <button
          type="button"
          data-testid={`chat-model-fav-${opt.value}`}
          aria-pressed={isFav}
          aria-label={isFav ? t("chat.modelRemoveFavorite") : t("chat.modelAddFavorite")}
          title={isFav ? t("chat.modelRemoveFavorite") : t("chat.modelAddFavorite")}
          className="ovo-model-star"
          onClick={() => toggleFavorite(opt.value)}
        >
          <IconStar size={13} filled={isFav} />
        </button>
        <button
          type="button"
          data-testid={`chat-model-option-${opt.value}`}
          aria-current={isSelected ? "true" : undefined}
          className="ovo-model-item-btn"
          onClick={() => selectOption(opt)}
        >
          <span className="truncate">{opt.modelLabel}</span>
          {showProviderMeta && (
            <span className="shrink-0 text-[11px]" style={{ color: "var(--ink-muted)" }}>
              {opt.providerLabel}
            </span>
          )}
          {isSelected && (
            <span className="ml-auto shrink-0" style={{ color: "var(--accent-ink)" }}>
              <IconCheck size={14} />
            </span>
          )}
        </button>
      </div>
    );
  };

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        data-testid={triggerTestId}
        aria-label={effectiveAriaLabel}
        aria-expanded={open}
        aria-controls={panelId}
        className={compact ? "ovo-model-trigger ovo-model-trigger-compact" : "ovo-model-trigger"}
        style={hasAnchorCss ? ({ anchorName } as CSSProperties) : undefined}
        onClick={() => {
          if (open) closePopover(false);
          else setOpen(true);
        }}
      >
        <span className="truncate">{triggerLabel}</span>
        <IconChevronDown
          size={13}
          className={open ? "rotate-180 transition-transform" : "transition-transform"}
          style={{ color: "var(--ink-muted)" }}
        />
      </button>

      {open && (
        <div
          id={panelId}
          ref={panelRef}
          data-testid={popoverTestId}
          role="dialog"
          aria-label={effectiveAriaLabel}
          {...({ popover: "auto" } as Record<string, unknown>)}
          className="ovo-model-popover"
          style={
            hasAnchorCss
              ? ({ positionAnchor: anchorName } as CSSProperties)
              : (fallbackStyle ?? undefined)
          }
        >
          <div className="ovo-model-search-row">
            <IconSearch size={14} style={{ color: "var(--ink-muted)" }} />
            <input
              ref={searchInputRef}
              type="search"
              data-testid="chat-model-search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              onKeyDown={handleSearchKeyDown}
              placeholder={t("chat.modelSearchPlaceholder")}
              aria-label={t("chat.modelSearchPlaceholder")}
              className="ovo-model-search-input"
              autoComplete="off"
              spellCheck={false}
            />
            {viewData.totalMatches > 0 && (
              <span className="ovo-model-count" aria-live="polite">
                {viewData.totalMatches}
              </span>
            )}
            {query.length > 0 && (
              <button
                type="button"
                aria-label={t("chat.modelClearSearch")}
                onClick={() => {
                  setQuery("");
                  searchInputRef.current?.focus();
                }}
                className="ovo-model-clear-btn"
              >
                <IconClose size={13} />
              </button>
            )}
          </div>

          <div className="ovo-model-list">
            {showEmptyOption && (
              <div className="ovo-model-section">
                <div
                  className="ovo-model-row"
                  data-selected={!value ? "true" : undefined}
                >
                  <button
                    type="button"
                    data-testid={`${triggerTestId}-option-default`}
                    aria-current={!value ? "true" : undefined}
                    className="ovo-model-item-btn"
                    onClick={() => {
                      onChange("");
                      closePopover(true);
                    }}
                  >
                    <span className="truncate">{effectiveEmptyLabel}</span>
                    {!value && (
                      <span className="ml-auto shrink-0" style={{ color: "var(--accent-ink)" }}>
                        <IconCheck size={14} />
                      </span>
                    )}
                  </button>
                </div>
              </div>
            )}
            {viewData.totalMatches === 0 && !showEmptyOption ? (
              <div className="ovo-model-empty">
                <p>{t("chat.modelNoMatches")}</p>
                {isSearching && (
                  <button
                    type="button"
                    className="ovo-btn mt-2 text-xs"
                    onClick={() => {
                      setQuery("");
                      searchInputRef.current?.focus();
                    }}
                  >
                    {t("chat.modelClearSearch")}
                  </button>
                )}
              </div>
            ) : (
              <>
                {viewData.favoriteRows.length > 0 && (
                  <section data-testid="chat-model-favorites-group" className="ovo-model-section">
                    <div className="ovo-model-section-static-header">
                      <span className="flex items-center gap-1.5">
                        <span style={{ color: "var(--warn)" }}>
                          <IconStar size={12} filled />
                        </span>
                        <span>{t("chat.modelFavorites")}</span>
                      </span>
                      <span className="ovo-model-count">{viewData.favoriteRows.length}</span>
                    </div>
                    <div className="space-y-0.5">
                      {viewData.favoriteRows.map((opt, idx) =>
                        renderRow(`fav::${opt.value}`, opt, true, idx >= 18),
                      )}
                    </div>
                  </section>
                )}

                {viewData.ownerSections.map((owner) => {
                  const ownerCollapsed = !isSearching && collapsedOwners.has(owner.key);
                  return (
                    <section key={owner.key} className="ovo-model-section">
                      <button
                        type="button"
                        data-testid={`chat-model-owner-${owner.key}`}
                        aria-expanded={!ownerCollapsed}
                        className="ovo-model-owner-header"
                        onClick={() => toggleOwnerCollapsed(owner.key)}
                      >
                        <span className="flex min-w-0 items-center gap-1.5">
                          {ownerCollapsed ? (
                            <IconChevronRight size={13} style={{ color: "var(--ink-muted)" }} />
                          ) : (
                            <IconChevronDown size={13} style={{ color: "var(--ink-muted)" }} />
                          )}
                          <span className="truncate">{owner.label}</span>
                          {owner.scope === "org" && (
                            <span className="ovo-model-org-pill">org</span>
                          )}
                        </span>
                        <span className="ovo-model-count">{owner.totalMatches}</span>
                      </button>

                      {!ownerCollapsed && owner.providers.length > 0 && (
                        <div
                          className="ml-2 mt-0.5 space-y-1 border-l pl-2"
                          style={{ borderColor: "var(--border)" }}
                        >
                          {owner.providers.map((section) => {
                            const isCollapsed = !isSearching && collapsedGroups.has(section.group.id);
                            return (
                              <div key={section.group.id}>
                                <button
                                  type="button"
                                  data-testid={`chat-model-group-${section.group.id}`}
                                  aria-expanded={!isCollapsed}
                                  className="ovo-model-section-header"
                                  onClick={() => toggleGroupCollapsed(section.group.id)}
                                >
                                  <span className="flex min-w-0 items-center gap-1.5">
                                    {isCollapsed ? (
                                      <IconChevronRight size={12} style={{ color: "var(--ink-muted)" }} />
                                    ) : (
                                      <IconChevronDown size={12} style={{ color: "var(--ink-muted)" }} />
                                    )}
                                    <span className="truncate">{section.group.providerLabel}</span>
                                  </span>
                                  <span className="ovo-model-count">{section.totalMatches}</span>
                                </button>

                                {!isCollapsed && section.visibleOptions.length > 0 && (
                                  <div className="space-y-0.5 pl-2">
                                    {section.visibleOptions.map((opt, idx) =>
                                      renderRow(
                                        `grp::${section.group.id}::${opt.value}`,
                                        opt,
                                        false,
                                        idx >= 18,
                                      ),
                                    )}
                                    {section.hiddenCount > 0 && !isSearching && (
                                      <button
                                        type="button"
                                        data-testid={`chat-model-more-${section.group.id}`}
                                        className="ovo-model-more-btn"
                                        onClick={() => expandGroup(section.group.id)}
                                      >
                                        {t("chat.modelShowMore").replace(
                                          "{count}",
                                          String(section.totalMatches),
                                        )}
                                      </button>
                                    )}
                                  </div>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </section>
                  );
                })}
              </>
            )}
          </div>

          <div className="ovo-model-footer">{t("chat.modelKeyHint")}</div>
        </div>
      )}
    </>
  );
}
