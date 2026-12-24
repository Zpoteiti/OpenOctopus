/**
 * Devices page (v2.1): a clean "Add device" card with the ONE-LINE installer
 * (Linux/macOS `curl … | bash -s -- --code …`, Windows PowerShell), a live
 * 10-minute pairing countdown and the 3-step explanation (auto OS & arch
 * detection, Linux Desktop GUI with automatic headless systemd fallback,
 * single-use 10-minute pairing code).
 *
 * The registry lists the invoker union (`api.listMyDevices` — personal + org
 * devices — falling back to the team device list), with capability switches
 * and the 3-tier sharing panel (Viewer / Editor / Owner transfer).
 *
 * `?add=1` on /devices auto-highlights the Add-device card (Devices popover
 * "+ Connect device" CTA).
 */

import { useCallback, useEffect, useState } from "react";

import { DesktopControlCard } from "../components/DesktopControlCard";
import { IconCheck, IconCopy, IconPlus, IconRefresh } from "../components/Icons";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { buildModelPickerGroups } from "../lib/modelPicker";
import type {
  AvailableModelsResponse,
  Device,
  ModelCapability,
  PairingCode,
  ResourceShare,
} from "../lib/types";
import { useTeams } from "../state/teams";

const CAPABILITY_KEYS = [
  "allow_exec",
  "allow_file_write",
  "allow_web_fetch",
  "allow_browser",
  "allow_screen",
  "allow_input",
] as const;

type CapabilityKey = (typeof CAPABILITY_KEYS)[number];

function capabilityLabelKey(key: CapabilityKey): string {
  switch (key) {
    case "allow_exec":
      return "devices.allowExec";
    case "allow_file_write":
      return "devices.allowFileWrite";
    case "allow_web_fetch":
      return "devices.allowWebFetch";
    case "allow_browser":
      return "devices.allowBrowser";
    case "allow_screen":
      return "devices.allowScreen";
    case "allow_input":
      return "devices.allowInput";
  }
}


/** Reads the hash query so `?add=1` works under HashRouter. */
function readAddParam(): boolean {
  try {
    const hash = window.location.hash ?? "";
    const queryIndex = hash.indexOf("?");
    if (queryIndex === -1) return false;
    return new URLSearchParams(hash.slice(queryIndex + 1)).get("add") === "1";
  } catch {
    return false;
  }
}

function formatCountdown(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

export function DevicesPage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const [devices, setDevices] = useState<Device[]>([]);
  const [pairingCode, setPairingCode] = useState<PairingCode | null>(null);
  const [sharingOpen, setSharingOpen] = useState<Record<string, boolean>>({});
  const [error, setError] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [refreshingCode, setRefreshingCode] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const [addParam] = useState<boolean>(readAddParam);
  const [availableModels, setAvailableModels] = useState<AvailableModelsResponse | null>(null);
  const [modelsLoaded, setModelsLoaded] = useState(false);

  // Invoker union: personal + org devices via /me/devices, falling back to
  // the team registry when that endpoint is unavailable or fails.
  const refresh = useCallback(async () => {
    if (!activeTeam) return;
    let mine: Device[] | null = null;
    try {
      const list = await api.listMyDevices();
      mine = Array.isArray(list) ? list : [];
    } catch {
      mine = null;
    }
    let teamDevices: Device[] = [];
    try {
      teamDevices = await api.listDevices(activeTeam.id);
    } catch (err) {
      if (mine === null) {
        setError(err instanceof Error ? err.message : String(err));
      }
    }
    const byId = new Map<string, Device>();
    for (const device of mine ?? []) byId.set(device.id, device);
    // The team row wins on conflicts: it carries the team context updates need.
    for (const device of teamDevices) byId.set(device.id, device);
    setDevices([...byId.values()]);
    if (mine !== null || teamDevices.length > 0) setError(null);
  }, [activeTeam]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // Model readiness: best-effort — failure or unmocked endpoints degrade
  // silently to `modelsLoaded = false` so device controls stay untouched.
  useEffect(() => {
    let cancelled = false;
    const loadModels = async () => {
      try {
        const result = await api.getAvailableModels();
        if (cancelled) return;
        if (result && Array.isArray(result.org) && Array.isArray(result.personal)) {
          setAvailableModels(result);
          setModelsLoaded(true);
        } else {
          setAvailableModels(null);
          setModelsLoaded(false);
        }
      } catch {
        if (!cancelled) {
          setAvailableModels(null);
          setModelsLoaded(false);
        }
      }
    };
    void loadModels();
    return () => {
      cancelled = true;
    };
  }, []);

  const hasCapability = (capability: ModelCapability): boolean =>
    modelsLoaded &&
    buildModelPickerGroups(
      availableModels,
      [],
      { orgFallback: "", personalFallback: "" },
      { capability },
    ).length > 0;
  const hasChat = hasCapability("chat");
  const hasFastDecision = hasCapability("fast_decision");
  const hasRealtimeVoice = hasCapability("voice_realtime");
  const hasStt = hasCapability("stt");

  // Auto-mint a fresh pairing code once on mount so the copyable command never
  // contains the literal `<CODE>` placeholder.
  useEffect(() => {
    if (!activeTeam || pairingCode) return;
    void generatePairingCode();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTeam]);

  // Live pairing countdown (1s tick while a code exists).
  useEffect(() => {
    if (!pairingCode) return undefined;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [pairingCode]);

  const generatePairingCode = async () => {
    if (!activeTeam) return;
    setRefreshingCode(true);
    try {
      setPairingCode(await api.createPairingCode(activeTeam.id));
      setNow(Date.now());
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRefreshingCode(false);
    }
  };

  const toggleCapability = async (device: Device, key: CapabilityKey) => {
    const teamId = device.team_id || activeTeam?.id;
    if (!teamId) return;
    await api.updateDevice(teamId, device.id, { [key]: !device[key] });
    await refresh();
  };

  const copyText = async (text: string, key: string) => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // Clipboard unavailable (insecure context): select-and-copy fallback.
      const textarea = document.createElement("textarea");
      textarea.value = text;
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      document.body.removeChild(textarea);
    }
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((current) => (current === key ? null : current)), 1500);
  };

  const origin = typeof window !== "undefined" ? window.location.origin : "";
  const hostname = typeof window !== "undefined" ? window.location.hostname : "";
  const isDevChannel =
    hostname.startsWith("dev.") ||
    hostname === "localhost" ||
    hostname === "127.0.0.1";
  const releaseChannelUrl = isDevChannel
    ? "https://github.com/Zpoteiti/OpenOctopus/releases"
    : "https://github.com/Zpoteiti/OpenOctopus/releases/latest";
  const code = pairingCode?.code ?? "<CODE>";
  const linuxCommand = `curl -fsSL ${origin}/install.sh | bash -s -- --code ${code}`;
  const activeCommand = linuxCommand;

  const remainingMs = pairingCode ? new Date(pairingCode.expires_at).getTime() - now : 0;
  const pairingExpired = Boolean(pairingCode) && remainingMs <= 0;

  return (
    <div className="h-full overflow-auto" data-testid="devices-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        {/* Add-device card: clean, auto-highlighted via ?add=1 */}
        <section
          data-testid="add-device-panel"
          className="ovo-panel mb-4 p-4"
          style={
            addParam
              ? { borderLeft: "3px solid var(--accent)", boxShadow: "0 0 0 1px var(--accent-ring)" }
              : { borderLeft: "3px solid var(--border-strong)" }
          }
        >
          <div className="mb-1 flex flex-wrap items-center justify-between gap-2">
            <span className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
              {t("devices.addDevice")}
            </span>
            <button
              type="button"
              data-testid="new-pairing-code"
              onClick={() => void generatePairingCode()}
              className="ovo-btn text-xs"
              style={{ padding: "0.2rem 0.6rem" }}
            >
              <IconPlus size={13} />
              {t("devices.newPairingCode")}
            </button>
          </div>

          {pairingCode && !pairingExpired && (
            <div className="ovo-inset mb-3 flex flex-wrap items-center gap-2 px-3 py-2">
              <span className="text-xs" style={{ color: "var(--ink-secondary)" }}>
                {t("devices.pairingCode")}
              </span>
              <code
                className="font-mono text-sm font-bold"
                data-testid="pairing-code-value"
                style={{ color: "var(--accent-ink)" }}
              >
                {pairingCode.code}
              </code>
              <button
                type="button"
                data-testid="pairing-code-copy"
                onClick={() => void copyText(pairingCode.code, "pairing")}
                className="ovo-btn text-xs"
                style={{ padding: "0.15rem 0.5rem" }}
              >
                {copiedKey === "pairing" ? <IconCheck size={12} /> : <IconCopy size={12} />}
                {copiedKey === "pairing" ? t("tokens.copied") : t("devices.copyCode")}
              </button>
              <button
                type="button"
                data-testid="pairing-code-refresh"
                disabled={refreshingCode}
                onClick={() => void generatePairingCode()}
                className="ovo-btn text-xs"
                style={{ padding: "0.15rem 0.5rem" }}
              >
                <IconRefresh size={12} className={refreshingCode ? "animate-spin" : undefined} />
                {t("devices.refreshCode")}
              </button>
              <span
                className="w-full text-[11px]"
                data-testid="pairing-countdown"
                style={{ color: "var(--ink-muted)" }}
              >
                {t("devices.pairingExpires").replace(
                  "{time}",
                  formatCountdown(remainingMs),
                )}{" "}
                — {t("devices.pairingHint")}
              </span>
            </div>
          )}
          {pairingExpired && (
            <div
              className="ovo-inset mb-3 flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
              data-testid="pairing-countdown"
              style={{ color: "var(--warn)" }}
            >
              <span>{t("devices.pairingExpired")}</span>
              <button
                type="button"
                data-testid="pairing-code-refresh-expired"
                disabled={refreshingCode}
                onClick={() => void generatePairingCode()}
                className="ovo-btn text-xs"
                style={{ padding: "0.15rem 0.5rem" }}
              >
                <IconRefresh size={12} className={refreshingCode ? "animate-spin" : undefined} />
                {t("devices.refreshCode")}
              </button>
            </div>
          )}

          {/* Desktop GUI direct release downloads (Windows / macOS / Linux) */}
          <div className="ovo-inset mb-3 p-3" data-testid="device-desktop-downloads">
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
                  Desktop GUI Client (Recommended)
                </div>
                <div className="text-[11px]" style={{ color: "var(--ink-muted)" }}>
                  Install the desktop app for Co-Browser, screen &amp; input control, then paste the pairing code above.
                </div>
              </div>
              <span
                className="rounded-full px-2 py-0.5 text-[10.5px] font-medium"
                style={{
                  backgroundColor: "var(--accent-soft)",
                  color: "var(--accent-ink)",
                }}
                data-testid="device-release-channel"
              >
                {isDevChannel ? "Dev / Pre-release" : "Stable Release"}
              </span>
            </div>
            <div className="flex flex-wrap gap-2">
              <a
                href={releaseChannelUrl}
                target="_blank"
                rel="noreferrer"
                data-testid="device-download-windows"
                className="ovo-btn-primary text-xs"
                style={{ padding: "0.28rem 0.7rem", textDecoration: "none" }}
              >
                Windows (.exe)
              </a>
              <a
                href={releaseChannelUrl}
                target="_blank"
                rel="noreferrer"
                data-testid="device-download-macos"
                className="ovo-btn text-xs"
                style={{ padding: "0.28rem 0.7rem", textDecoration: "none" }}
              >
                macOS (.dmg)
              </a>
              <a
                href={releaseChannelUrl}
                target="_blank"
                rel="noreferrer"
                data-testid="device-download-linux"
                className="ovo-btn text-xs"
                style={{ padding: "0.28rem 0.7rem", textDecoration: "none" }}
              >
                Linux (.AppImage / .deb)
              </a>
            </div>
          </div>

          {/* Linux Headless CLI (servers / VPS) */}
          <div className="mb-1.5 flex items-center justify-between gap-2">
            <span className="text-xs font-medium" style={{ color: "var(--ink-secondary)" }}>
              Linux Headless CLI (Servers / VPS)
            </span>
          </div>
          <div className="ovo-inset flex items-start gap-2 px-3 py-2">
            <pre
              data-testid="device-command"
              className="min-w-0 flex-1 overflow-x-auto whitespace-pre-wrap break-all font-mono text-xs"
              style={{ color: "var(--code-ink)" }}
            >
              {activeCommand}
            </pre>
            <button
              type="button"
              data-testid="device-command-copy"
              onClick={() => void copyText(activeCommand, "command")}
              className="ovo-btn shrink-0 text-xs"
              style={{ padding: "0.15rem 0.5rem" }}
            >
              {copiedKey === "command" ? <IconCheck size={12} /> : <IconCopy size={12} />}
              {copiedKey === "command" ? t("tokens.copied") : t("devices.copyCommand")}
            </button>
          </div>

          <ol
            className="mt-2.5 space-y-1 pl-4 text-[11.5px]"
            style={{ color: "var(--ink-secondary)", listStyle: "decimal" }}
          >
            <li>{t("devices.installStep1")}</li>
            <li>{t("devices.installStep2")}</li>
            <li>{t("devices.installStep3")}</li>
          </ol>

          <details
            data-testid="devices-manual-paste"
            className="ovo-inset mt-3 px-3 py-2 text-xs"
          >
            <summary className="cursor-pointer font-medium" style={{ color: "var(--ink-secondary)" }}>
              {t("devices.manualTitle")}
            </summary>
            <div className="mt-2.5 grid gap-2 sm:grid-cols-2">
              <div>
                <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("devices.manualServerUrl")}
                </div>
                <div className="flex items-center gap-1.5">
                  <code className="min-w-0 flex-1 truncate font-mono" style={{ color: "var(--code-ink)" }}>
                    {origin}
                  </code>
                  <button
                    type="button"
                    data-testid="devices-copy-server-url"
                    onClick={() => void copyText(origin, "server-url")}
                    className="ovo-btn shrink-0 text-xs"
                    style={{ padding: "0.15rem 0.5rem" }}
                  >
                    {copiedKey === "server-url" ? <IconCheck size={12} /> : <IconCopy size={12} />}
                    {copiedKey === "server-url" ? t("tokens.copied") : t("devices.copy")}
                  </button>
                </div>
              </div>
              <div>
                <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("devices.manualPairingCode")}
                </div>
                <div className="flex items-center gap-1.5">
                  <code className="min-w-0 flex-1 truncate font-mono" style={{ color: "var(--accent-ink)" }}>
                    {pairingCode?.code ?? "—"}
                  </code>
                  <button
                    type="button"
                    data-testid="devices-copy-pairing-code"
                    disabled={!pairingCode}
                    onClick={() => pairingCode && void copyText(pairingCode.code, "manual-code")}
                    className="ovo-btn shrink-0 text-xs"
                    style={{ padding: "0.15rem 0.5rem" }}
                  >
                    {copiedKey === "manual-code" ? <IconCheck size={12} /> : <IconCopy size={12} />}
                    {copiedKey === "manual-code" ? t("tokens.copied") : t("devices.copy")}
                  </button>
                  <button
                    type="button"
                    data-testid="devices-refresh-pairing-code"
                    disabled={refreshingCode}
                    onClick={() => void generatePairingCode()}
                    className="ovo-btn shrink-0 text-xs"
                    style={{ padding: "0.15rem 0.5rem" }}
                  >
                    <IconRefresh size={12} className={refreshingCode ? "animate-spin" : undefined} />
                    {t("devices.refreshCode")}
                  </button>
                </div>
              </div>
            </div>
            <p className="ovo-hint mt-2">{t("devices.manualHint")}</p>
          </details>
        </section>

        {error && (
          <div className="mb-3 text-sm" style={{ color: "var(--danger)" }}>
            {error}
          </div>
        )}

        {/* Registry: invoker union with capability switches + 3-tier sharing */}
        <div className="space-y-2.5">
          {devices.map((device) => {
            const desktopNeedsModel = modelsLoaded && !hasChat && !hasFastDecision;
            const showFastDecisionTip =
              modelsLoaded &&
              hasChat &&
              !hasFastDecision &&
              (Boolean(device.allow_screen) || Boolean(device.allow_input));
            return (
              <div
                key={device.id}
                data-testid={`device-${device.id}`}
                className="ovo-panel p-3.5"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span
                    className="h-2 w-2 rounded-full"
                    style={{
                      backgroundColor: device.online ? "var(--ok)" : "var(--ink-muted)",
                    }}
                  />
                  <span className="text-sm font-medium" style={{ color: "var(--ink-primary)" }}>
                    {device.display_name ?? device.name}
                  </span>
                  <span className="ovo-badge">{device.platform}</span>
                  <span className="ml-auto text-[11px]" style={{ color: "var(--ink-muted)" }}>
                    {device.last_seen_at
                      ? `${t("devices.lastSeen")}: ${new Date(device.last_seen_at).toLocaleString()}`
                      : t("devices.neverSeen")}
                  </span>
                </div>
                <div className="mt-2.5 flex flex-wrap items-center gap-3">
                  {CAPABILITY_KEYS.map((key) => {
                    const native = key === "allow_screen" || key === "allow_input";
                    const disabled = native && desktopNeedsModel;
                    return (
                      <label
                        key={key}
                        className={`flex items-center gap-1.5 text-xs${disabled ? " opacity-50" : ""}`}
                        style={{
                          color: native
                            ? disabled
                              ? "var(--ink-muted)"
                              : "var(--warn)"
                            : "var(--ink-secondary)",
                        }}
                        title={disabled ? t("devices.desktopControlNeedsModel") : undefined}
                      >
                        <input
                          type="checkbox"
                          data-testid={`capability-${device.id}-${key}`}
                          checked={Boolean(device[key])}
                          disabled={disabled}
                          title={disabled ? t("devices.desktopControlNeedsModel") : undefined}
                          onChange={() => void toggleCapability(device, key)}
                        />
                        {t(capabilityLabelKey(key))}
                      </label>
                    );
                  })}
                  <div className="ml-auto flex items-center gap-2">
                    <button
                      type="button"
                      data-testid={`share-toggle-${device.id}`}
                      onClick={() => setSharingOpen((current) => ({ ...current, [device.id]: !current[device.id] }))}
                      className="ovo-btn text-xs"
                      style={{ padding: "0.15rem 0.55rem" }}
                    >
                      {t("devices.sharing")}
                    </button>
                    <button
                      type="button"
                      data-testid={`delete-device-${device.id}`}
                      onClick={async () => {
                        const teamId = device.team_id || activeTeam?.id;
                        if (!teamId) return;
                        await api.deleteDevice(teamId, device.id);
                        await refresh();
                      }}
                      className="ovo-btn-ghost ovo-btn-danger text-xs"
                      style={{ padding: "0.15rem 0.55rem" }}
                    >
                      {t("common.delete")}
                    </button>
                  </div>
                </div>

                {desktopNeedsModel && (
                  <div
                    data-testid={`device-desktop-model-hint-${device.id}`}
                    className="mt-2 text-[11px]"
                    style={{ color: "var(--ink-muted)" }}
                  >
                    {t("devices.desktopControlNeedsModel")}{" "}
                    <a
                      href="#/settings?modelCategory=fast_decision"
                      className="no-underline"
                      style={{ color: "var(--accent-ink)" }}
                    >
                      {t("devices.configure")}
                    </a>
                  </div>
                )}

                {(device.allow_screen || device.allow_input) && (
                  <div
                    data-testid={`device-native-warning-${device.id}`}
                    role="note"
                    className="mt-2.5 rounded-md px-3 py-2 text-xs"
                    style={{
                      backgroundColor: "var(--warn-soft)",
                      border: "1px solid var(--warn)",
                      color: "var(--warn)",
                    }}
                  >
                    {t("devices.nativeWarning")}
                  </div>
                )}

                {showFastDecisionTip && (
                  <div
                    data-testid={`device-fast-decision-tip-${device.id}`}
                    className="mt-2 text-[11px]"
                    style={{ color: "var(--ink-muted)" }}
                  >
                    {t("devices.desktopControlUsesChat")}{" "}
                    <a
                      href="#/settings?modelCategory=fast_decision"
                      className="no-underline"
                      style={{ color: "var(--accent-ink)" }}
                    >
                      {t("devices.configure")}
                    </a>
                  </div>
                )}

                {sharingOpen[device.id] && (
                  <DeviceSharingPanel device={device} onShared={refresh} />
                )}
              </div>
            );
          })}
        </div>

        {/* Compact model readiness strip — only once the model list loaded. */}
        {modelsLoaded && (
          <div
            data-testid="devices-model-readiness"
            className="ovo-panel mt-3 mb-4 flex flex-wrap items-center gap-x-5 gap-y-2 px-3.5 py-2.5 text-xs"
            style={{ color: "var(--ink-muted)" }}
          >
            <span data-testid="readiness-desktop" className="flex items-center gap-1.5">
              <span className="font-medium" style={{ color: "var(--ink-secondary)" }}>
                {t("devices.readiness.desktopGui")}
              </span>
              {hasFastDecision ? (
                <span className="flex items-center gap-1.5">
                  <span
                    aria-hidden
                    className="h-1.5 w-1.5 rounded-full"
                    style={{ backgroundColor: "var(--ok)" }}
                  />
                  {t("devices.readiness.ready")}
                </span>
              ) : hasChat ? (
                <a
                  href="#/settings?modelCategory=fast_decision"
                  data-testid="readiness-desktop-link"
                  className="no-underline"
                  style={{ color: "var(--ink-muted)" }}
                >
                  {t("devices.readiness.usesChat")}
                </a>
              ) : (
                <a
                  href="#/settings?modelCategory=fast_decision"
                  data-testid="readiness-desktop-link"
                  className="no-underline"
                  style={{ color: "var(--ink-muted)" }}
                >
                  {t("devices.readiness.needsModel")}
                </a>
              )}
            </span>
            <span data-testid="readiness-realtime" className="flex items-center gap-1.5">
              <span className="font-medium" style={{ color: "var(--ink-secondary)" }}>
                {t("devices.readiness.liveCall")}
              </span>
              {hasRealtimeVoice ? (
                <span className="flex items-center gap-1.5">
                  <span
                    aria-hidden
                    className="h-1.5 w-1.5 rounded-full"
                    style={{ backgroundColor: "var(--ok)" }}
                  />
                  {t("devices.readiness.ready")}
                </span>
              ) : (
                <a
                  href="#/settings?modelCategory=voice_realtime"
                  data-testid="readiness-realtime-link"
                  className="no-underline"
                  style={{ color: "var(--ink-muted)" }}
                >
                  {t("devices.readiness.needsRealtime")}
                </a>
              )}
            </span>
            <span data-testid="readiness-stt" className="flex items-center gap-1.5">
              <span className="font-medium" style={{ color: "var(--ink-secondary)" }}>
                {t("devices.readiness.voiceInput")}
              </span>
              {hasStt ? (
                <span className="flex items-center gap-1.5">
                  <span
                    aria-hidden
                    className="h-1.5 w-1.5 rounded-full"
                    style={{ backgroundColor: "var(--ok)" }}
                  />
                  {t("devices.readiness.ready")}
                </span>
              ) : (
                <a
                  href="#/settings?modelCategory=stt"
                  data-testid="readiness-stt-link"
                  className="no-underline"
                  style={{ color: "var(--ink-muted)" }}
                >
                  {t("devices.readiness.needsStt")}
                </a>
              )}
            </span>
          </div>
        )}

        {/* Electron desktop only: local native-control safety card. */}
        <DesktopControlCard />
      </div>
    </div>
  );
}

// -- per-device 3-tier sharing (Viewer / Editor / Owner transfer) ------------------

function DeviceSharingPanel({ device, onShared }: { device: Device; onShared: () => Promise<void> }) {
  const { t } = useI18n();
  const [shares, setShares] = useState<ResourceShare[] | null>(null);
  const [granteeId, setGranteeId] = useState("");
  const [role, setRole] = useState<"viewer" | "editor">("viewer");
  const [transferTo, setTransferTo] = useState("");
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setShares(await api.listDeviceShares(device.id));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setShares([]);
    }
  }, [device.id]);

  useEffect(() => {
    void load();
  }, [load]);

  const grant = async () => {
    if (!granteeId.trim()) return;
    setError(null);
    try {
      await api.shareDevice(device.id, {
        grantee_type: "user",
        grantee_id: granteeId.trim(),
        role,
      });
      setGranteeId("");
      await load();
      await onShared();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const revoke = async (shareId: string) => {
    try {
      await api.deleteDeviceShare(device.id, shareId);
      await load();
      await onShared();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const transfer = async () => {
    if (!transferTo.trim()) return;
    setError(null);
    try {
      await api.transferDevice(device.id, transferTo.trim());
      setTransferTo("");
      await load();
      await onShared();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <div data-testid={`share-panel-${device.id}`} className="ovo-inset mt-3 p-3">
      <div className="mb-2 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
        {t("devices.shareWith")}
      </div>
      <p className="mb-2 text-[11px]" style={{ color: "var(--ink-muted)" }}>
        {t("devices.shareHint")}
      </p>

      <div className="flex flex-wrap items-end gap-2">
        <div className="min-w-0 flex-1">
          <label htmlFor={`share-user-${device.id}`} className="ovo-label">
            {t("devices.shareUserId")}
          </label>
          <input
            id={`share-user-${device.id}`}
            data-testid={`share-user-${device.id}`}
            value={granteeId}
            onChange={(event) => setGranteeId(event.target.value)}
            className="ovo-input"
          />
        </div>
        <div>
          <label htmlFor={`share-role-${device.id}`} className="ovo-label">
            {t("devices.shareRole")}
          </label>
          <select
            id={`share-role-${device.id}`}
            data-testid={`share-role-${device.id}`}
            value={role}
            onChange={(event) => setRole(event.target.value as "viewer" | "editor")}
            className="ovo-input"
            style={{ width: "auto" }}
          >
            <option value="viewer">{t("devices.role.viewer")}</option>
            <option value="editor">{t("devices.role.editor")}</option>
          </select>
        </div>
        <button
          type="button"
          data-testid={`share-grant-${device.id}`}
          disabled={!granteeId.trim()}
          onClick={() => void grant()}
          className="ovo-btn-primary text-xs"
        >
          {t("devices.shareGrant")}
        </button>
      </div>

      <div className="mt-3 space-y-1" data-testid={`share-list-${device.id}`}>
        {shares === null ? (
          <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
            {t("common.loading")}
          </div>
        ) : shares.length === 0 ? (
          <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
            {t("devices.noShares")}
          </div>
        ) : (
          shares.map((share) => (
            <div
              key={share.id}
              data-testid={`share-row-${share.id}`}
              className="flex flex-wrap items-center gap-2 text-xs"
              style={{ color: "var(--ink-secondary)" }}
            >
              <span className="font-mono">{share.grantee_id}</span>
              <span className="ovo-badge">{share.role}</span>
              <button
                type="button"
                data-testid={`share-revoke-${share.id}`}
                onClick={() => void revoke(share.id)}
                className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
                style={{ padding: "0.1rem 0.45rem" }}
              >
                {t("devices.shareRevoke")}
              </button>
            </div>
          ))
        )}
      </div>

      <div className="mt-3 flex flex-wrap items-end gap-2" style={{ borderTop: "1px solid var(--border)", paddingTop: "0.75rem" }}>
        <div className="min-w-0 flex-1">
          <label htmlFor={`transfer-user-${device.id}`} className="ovo-label">
            {t("devices.transferTitle")} — {t("devices.transferTo")}
          </label>
          <input
            id={`transfer-user-${device.id}`}
            data-testid={`transfer-user-${device.id}`}
            value={transferTo}
            onChange={(event) => setTransferTo(event.target.value)}
            className="ovo-input"
          />
        </div>
        <button
          type="button"
          data-testid={`transfer-device-${device.id}`}
          disabled={!transferTo.trim()}
          onClick={() => void transfer()}
          className="ovo-btn text-xs"
        >
          {t("devices.transfer")}
        </button>
      </div>

      {error && (
        <div className="mt-2 text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}
    </div>
  );
}