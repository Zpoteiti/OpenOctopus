/**
 * IM channel manager (shared between Personal Settings and Organizations).
 *
 * - Personal mode: 1-to-1 private channels only (WeChat iLink) — group bots
 *   live in Organizations.
 * - Org mode: visual configuration forms for Discord / Telegram / Slack /
 *   WeCom with a copyable webhook URL and group-policy controls.
 *
 * Every connection row keeps the live management surface: enable toggle,
 * group policy, webhook URL copy, test send, delete and observed identities.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type {
  ChannelConnection,
  ChannelIdentity,
  PersonalWeChatQRStart,
  PersonalWeChatStatus,
} from "../lib/types";

export const ORG_KINDS = ["discord", "telegram", "slack", "wecom"] as const;

export type ChannelKind = (typeof ORG_KINDS)[number];

export function ChannelManager({
  teamId,
  channels,
  onChanged,
  personalOnly = false,
  initialKind,
}: {
  teamId: string;
  channels: ChannelConnection[];
  onChanged: () => Promise<void>;
  /** Personal mode restricts the platform to 1-to-1 private channels. */
  personalOnly?: boolean;
  /** Pre-selects a platform's config form (deep link `?kind=`). */
  initialKind?: ChannelKind;
}) {
  const { t } = useI18n();
  void t;
  if (personalOnly) {
    return <PersonalWeChatQrCard onChanged={onChanged} />;
  }
  return (
    <OrgChannelManager
      teamId={teamId}
      channels={channels}
      onChanged={onChanged}
      initialKind={initialKind}
    />
  );
}

function PersonalWeChatQrCard({ onChanged }: { onChanged: () => Promise<void> }) {
  const { t } = useI18n();
  const [status, setStatus] = useState<PersonalWeChatStatus>({ status: "disconnected" });
  const [qr, setQr] = useState<PersonalWeChatQRStart | null>(null);
  const [qrPhase, setQrPhase] = useState<"idle" | "wait" | "scaned" | "confirmed" | "expired">("idle");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const pollRef = useRef<number | null>(null);

  const stopPolling = useCallback(() => {
    if (pollRef.current !== null) {
      window.clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  const loadStatus = useCallback(async () => {
    try {
      const next = await api.getPersonalWeChatStatus();
      if (next?.status) setStatus(next);
    } catch {
      setStatus({ status: "disconnected" });
    }
  }, []);

  useEffect(() => {
    void loadStatus();
    return stopPolling;
  }, [loadStatus, stopPolling]);

  const startQr = async () => {
    stopPolling();
    setBusy(true);
    setError(null);
    try {
      const started = await api.startPersonalWeChatQR();
      setQr(started);
      setQrPhase("wait");
      const pollOnce = async () => {
        try {
          const result = await api.pollPersonalWeChatQR(started.session_id);
          setQrPhase(result.status);
          if (result.status === "confirmed") {
            stopPolling();
            setQr(null);
            if (result.connection) setStatus(result.connection);
            else await loadStatus();
            await onChanged();
          } else if (result.status === "expired") {
            stopPolling();
          }
        } catch (err) {
          stopPolling();
          setError(err instanceof Error ? err.message : String(err));
        }
      };
      pollRef.current = window.setInterval(() => void pollOnce(), 2000);
      // Kick off one poll immediately so responsive mocks/fast scans settle promptly.
      void pollOnce();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const disconnect = async () => {
    stopPolling();
    setBusy(true);
    setError(null);
    try {
      await api.disconnectPersonalWeChat();
      setQr(null);
      setQrPhase("idle");
      setStatus({ status: "disconnected" });
      await onChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const badgeText =
    status.status === "connected"
      ? t("wechat.connected")
      : status.status === "expired"
        ? t("wechat.expired")
        : t("wechat.disconnected");

  return (
    <div className="ovo-inset p-4" data-testid="wechat-qr-card">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("wechat.title")}
        </span>
        <span
          className={
            status.status === "connected"
              ? "ovo-badge ovo-badge-ok"
              : status.status === "expired"
                ? "ovo-badge ovo-badge-warn"
                : "ovo-badge"
          }
          data-testid="wechat-status-badge"
        >
          {badgeText}
        </span>
      </div>
      <p className="ovo-hint">{t("wechat.hint")}</p>
      {error && (
        <div className="mt-2 text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}

      {status.status === "connected" ? (
        <div className="mt-3 flex flex-wrap items-center gap-3 text-xs">
          {status.ilink_user_id && (
            <span className="font-mono" style={{ color: "var(--ink-secondary)" }}>
              {status.ilink_user_id}
            </span>
          )}
          <button
            type="button"
            data-testid="wechat-disconnect"
            disabled={busy}
            onClick={() => void disconnect()}
            className="ovo-btn ovo-btn-danger text-xs"
          >
            {t("wechat.disconnect")}
          </button>
        </div>
      ) : (
        <div className="mt-3 flex flex-col items-start gap-3">
          {!qr ? (
            <button
              type="button"
              data-testid="wechat-qr-start"
              disabled={busy}
              onClick={() => void startQr()}
              className="ovo-btn-primary text-xs"
            >
              {t("wechat.bindQr")}
            </button>
          ) : (
            <div className="flex flex-col items-start gap-2">
              <img
                src={qr.qrcode_data_uri}
                alt="WeChat QR code"
                data-testid="wechat-qr-image"
                className="h-44 w-44 rounded-lg bg-white p-1"
              />
              <div className="flex items-center gap-2 text-xs" style={{ color: "var(--ink-secondary)" }}>
                <span data-testid="wechat-qr-phase">
                  {qrPhase === "scaned"
                    ? t("wechat.scaned")
                    : qrPhase === "expired"
                      ? t("wechat.expired")
                      : t("wechat.scanning")}
                </span>
                <button
                  type="button"
                  data-testid="wechat-qr-refresh"
                  disabled={busy}
                  onClick={() => void startQr()}
                  className="ovo-btn text-xs"
                  style={{ padding: "0.15rem 0.5rem" }}
                >
                  {t("wechat.refreshQr")}
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function OrgChannelManager({
  teamId,
  channels,
  onChanged,
  initialKind,
}: {
  teamId: string;
  channels: ChannelConnection[];
  onChanged: () => Promise<void>;
  initialKind?: ChannelKind;
}) {
  const { t } = useI18n();
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  const kinds: readonly string[] = [...ORG_KINDS];

  // creation form state
  const [kind, setKind] = useState<ChannelKind>(() =>
    initialKind ? initialKind : ((kinds[0] ?? "wechat") as ChannelKind),
  );
  const [name, setName] = useState("");
  const [groupPolicy, setGroupPolicy] = useState("mention");
  const [credentials, setCredentials] = useState<Record<string, string>>({});
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [inviteLink, setInviteLink] = useState<string | null>(null);

  useEffect(() => {
    if (initialKind) {
      setKind(initialKind);
    }
  }, [initialKind]);

  const setCredential = (key: string, value: string) =>
    setCredentials((current) => ({ ...current, [key]: value }));

  const buildInviteLink = () => {
    const appId = (credentials["application_id"] ?? "").trim();
    if (!appId) return;
    setInviteLink(
      `https://discord.com/oauth2/authorize?client_id=${encodeURIComponent(appId)}&scope=bot%20applications.commands&permissions=2770`,
    );
  };

  const create = async () => {
    if (!name.trim()) return;
    setCreating(true);
    setCreateError(null);
    try {
      const cleanCredentials: Record<string, string> = {};
      for (const [key, value] of Object.entries(credentials)) {
        if (value.trim()) cleanCredentials[key] = value.trim();
      }
      await api.createChannel(teamId, {
        kind,
        name: name.trim(),
        group_policy: groupPolicy,
        credentials: cleanCredentials,
      });
      setName("");
      setCredentials({});
      setInviteLink(null);
      await onChanged();
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : String(err));
    } finally {
      setCreating(false);
    }
  };

  const credentialField = (
    testid: string,
    labelKey: string,
    credentialKey: string,
    hintKey?: string,
    type = "text",
  ) => (
    <div>
      <label htmlFor={`field-${testid}`} className="ovo-label">
        {t(labelKey)}
      </label>
      <input
        id={`field-${testid}`}
        data-testid={testid}
        type={type}
        value={credentials[credentialKey] ?? ""}
        onChange={(event) => setCredential(credentialKey, event.target.value)}
        autoComplete="off"
        aria-describedby={hintKey ? `hint-${testid}` : undefined}
        className="ovo-input"
      />
      {hintKey && (
        <p id={`hint-${testid}`} className="ovo-hint">
          {t(hintKey)}
        </p>
      )}
    </div>
  );

  return (
    <>
      {channels.length === 0 && (
        <div className="mb-3 text-xs" style={{ color: "var(--ink-muted)" }} data-testid="channels-empty">
          {t("channels.noChannels")}
        </div>
      )}

      {/* existing connections */}
      <div className="space-y-2" data-testid="channels-list">
        {channels.map((channel) => (
          <ChannelRow key={channel.id} channel={channel} teamId={teamId} onChanged={onChanged} />
        ))}
      </div>

      {/* visual configuration form */}
      <div className="ovo-inset mt-4 p-3.5" data-testid="channels-create-form">
        <div className="mb-2 text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("channels.create")}
        </div>
        <div className="grid gap-2.5 sm:grid-cols-2">
          <div>
            <label htmlFor="channels-kind-select" className="ovo-label">
              {t("channels.kind")}
            </label>
            <select
              id="channels-kind-select"
              data-testid="channels-kind-select"
              value={kind}
              onChange={(event) => {
                setKind(event.target.value as ChannelKind);
                setCredentials({});
                setInviteLink(null);
              }}
              className="ovo-input"
            >
              {kinds.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="channels-name" className="ovo-label">
              {t("channels.name")}
            </label>
            <input
              id="channels-name"
              data-testid="channels-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              aria-describedby="channels-name-hint"
              className="ovo-input"
            />
            <p id="channels-name-hint" className="ovo-hint">
              {t("channels.nameHint")}
            </p>
          </div>
          <div>
            <label htmlFor="channels-group-policy" className="ovo-label">
              {t("channels.groupPolicy")}
            </label>
            <select
              id="channels-group-policy"
              data-testid="channels-group-policy"
              value={groupPolicy}
              onChange={(event) => setGroupPolicy(event.target.value)}
              className="ovo-input"
            >
              <option value="mention">{t("channels.policy.mention")}</option>
              <option value="all">{t("channels.policy.all")}</option>
              <option value="ai_decides">{t("channels.policy.aiDecides")}</option>
            </select>
          </div>
          {kind === "discord" && (
            <>
              {credentialField("channels-discord-bot-token", "channels.discord.botToken", "bot_token", "channels.discord.hint", "password")}
              {credentialField("channels-discord-app-id", "channels.discord.appId", "application_id")}
              {credentialField("channels-discord-public-key", "channels.discord.publicKey", "public_key")}
            </>
          )}
          {kind === "telegram" && (
            <>
              {credentialField("channels-telegram-bot-token", "channels.telegram.botToken", "bot_token", "channels.telegram.hint", "password")}
              {credentialField("channels-telegram-secret-token", "channels.telegram.secretToken", "secret_token", undefined, "password")}
            </>
          )}
          {kind === "slack" && (
            <>
              {credentialField("channels-slack-bot-token", "channels.slack.botToken", "bot_token", "channels.slack.hint", "password")}
              {credentialField("channels-slack-signing-secret", "channels.slack.signingSecret", "signing_secret", undefined, "password")}
            </>
          )}
          {kind === "wecom" && (
            <>
              {credentialField("channels-wecom-corp-id", "channels.wecom.corpId", "corp_id", "channels.wecom.hint")}
              {credentialField("channels-wecom-agent-id", "channels.wecom.agentId", "agent_id")}
              {credentialField("channels-wecom-secret", "channels.wecom.secret", "secret", undefined, "password")}
              {credentialField("channels-wecom-token", "channels.wecom.token", "callback_token", undefined, "password")}
              {credentialField("channels-wecom-aes-key", "channels.wecom.encodingAesKey", "encoding_aeskey", undefined, "password")}
            </>
          )}

        </div>

        {/* callback URL + platform-specific guidance */}
        <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
          <span style={{ color: "var(--ink-muted)" }}>{t("channels.webhookUrl")}:</span>
          <code
            className="break-all rounded-md px-1.5 py-0.5"
            style={{ backgroundColor: "var(--bg-subtle)", border: "1px solid var(--border)", color: "var(--ink-secondary)" }}
            data-testid="channels-webhook-url"
          >
            {origin}/api/v2/channels/in/&lt;connection-id&gt;/webhook
          </code>
          <button
            type="button"
            data-testid="channels-webhook-url-copy"
            onClick={() => {
              const url = `${origin}/api/v2/channels/in/<connection-id>/webhook`;
              void navigator.clipboard?.writeText(url).catch(() => undefined);
            }}
            className="ovo-btn text-xs"
            style={{ padding: "0.1rem 0.45rem" }}
          >
            {t("automations.copyUrl")}
          </button>
        </div>
        <p className="ovo-hint">{t("channels.dmGuidance")}</p>

        {kind === "discord" && (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <button
              type="button"
              data-testid="channels-build-invite"
              onClick={buildInviteLink}
              className="ovo-btn text-xs"
            >
              {t("channels.buildInvite")}
            </button>
            {inviteLink && (
              <code
                className="min-w-0 flex-1 break-all rounded-md px-1.5 py-0.5"
                style={{ backgroundColor: "var(--bg-subtle)", border: "1px solid var(--border)", color: "var(--accent-ink)" }}
                data-testid="channels-invite-link"
              >
                {inviteLink}
              </code>
            )}
          </div>
        )}

        {createError && (
          <div className="mt-2 text-xs" style={{ color: "var(--danger)" }}>
            {createError}
          </div>
        )}

        <button
          type="button"
          data-testid="channels-create"
          disabled={creating || !name.trim()}
          onClick={() => void create()}
          className="ovo-btn-primary mt-3 text-xs"
        >
          {t("channels.create")}
        </button>
      </div>
    </>
  );
}

function ChannelRow({
  channel,
  teamId,
  onChanged,
}: {
  channel: ChannelConnection;
  teamId: string;
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [chatId, setChatId] = useState("");
  const [messageText, setMessageText] = useState("");
  const [sendState, setSendState] = useState<"idle" | "busy" | "sent" | "failed">("idle");
  const [identities, setIdentities] = useState<ChannelIdentity[] | null>(null);
  const [identitiesOpen, setIdentitiesOpen] = useState(false);

  const toggleEnabled = async () => {
    await api.updateChannel(teamId, channel.id, { enabled: !channel.enabled });
    await onChanged();
  };

  const changePolicy = async (policy: string) => {
    await api.updateChannel(teamId, channel.id, { group_policy: policy });
    await onChanged();
  };

  const testSend = async () => {
    if (!chatId.trim() || !messageText.trim()) return;
    setSendState("busy");
    try {
      await api.sendChannelOutbound(teamId, channel.id, chatId.trim(), messageText.trim());
      setSendState("sent");
      setMessageText("");
    } catch {
      setSendState("failed");
    }
  };

  const remove = async () => {
    await api.deleteChannel(teamId, channel.id);
    await onChanged();
  };

  const loadIdentities = async () => {
    const next = !identitiesOpen;
    setIdentitiesOpen(next);
    if (next && identities === null) {
      try {
        const list = await api.listChannelIdentities(teamId, channel.id);
        setIdentities(Array.isArray(list) ? list : []);
      } catch {
        setIdentities([]);
      }
    }
  };

  return (
    <div data-testid={`channel-${channel.id}`} className="ovo-inset p-3">
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className="ovo-badge ovo-badge-accent">{channel.kind}</span>
        <span className="font-medium" style={{ color: "var(--ink-primary)" }}>
          {channel.name}
        </span>
        <span
          className="ovo-badge"
          data-testid={`channel-status-${channel.id}`}
          style={
            channel.enabled
              ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
              : { backgroundColor: "var(--warn-soft)", color: "var(--warn)" }
          }
        >
          {channel.enabled ? t("channels.enable") : t("channels.disabled")}
        </span>
        {!channel.credentials_set && (
          <span className="ovo-badge" style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}>
            {t("channels.credentialsMissing")}
          </span>
        )}
        <span style={{ color: "var(--ink-muted)" }}>
          {channel.last_inbound_at
            ? `${t("channels.lastInbound")}: ${new Date(channel.last_inbound_at).toLocaleString()}`
            : t("channels.noInbound")}
        </span>

        <label className="ml-auto flex items-center gap-1.5" style={{ color: "var(--ink-secondary)" }}>
          <input
            type="checkbox"
            data-testid={`channel-enabled-${channel.id}`}
            checked={channel.enabled}
            onChange={() => void toggleEnabled()}
          />
          {t("automations.enabled")}
        </label>
        <select
          aria-label={`${channel.name} ${t("channels.groupPolicy")}`}
          data-testid={`channel-policy-${channel.id}`}
          value={channel.group_policy}
          onChange={(event) => void changePolicy(event.target.value)}
          className="ovo-input text-xs"
          style={{ width: "auto", padding: "0.15rem 0.4rem" }}
        >
          <option value="mention">{t("channels.policy.mention")}</option>
          <option value="all">{t("channels.policy.all")}</option>
          <option value="ai_decides">{t("channels.policy.aiDecides")}</option>
        </select>
        <button
          type="button"
          data-testid={`channel-delete-${channel.id}`}
          onClick={() => void remove()}
          className="ovo-btn-ghost ovo-btn-danger text-xs"
          style={{ padding: "0.15rem 0.5rem" }}
        >
          {t("common.delete")}
        </button>
      </div>

      <div
        className="mt-1.5 flex flex-wrap items-center gap-1.5 text-xs"
        style={{ color: "var(--ink-muted)" }}
      >
        <span>{t("channels.webhookUrl")}:</span>
        <code
          className="min-w-0 break-all rounded-md px-1.5 py-0.5"
          style={{
            backgroundColor: "var(--bg-surface)",
            border: "1px solid var(--border)",
            color: "var(--ink-secondary)",
          }}
          data-testid={`channel-webhook-url-${channel.id}`}
        >
          {`${typeof window !== "undefined" ? window.location.origin : ""}/api/v2/channels/in/${channel.id}/webhook`}
        </code>
        <button
          type="button"
          data-testid={`channel-webhook-url-copy-${channel.id}`}
          onClick={() => {
            const url = `${window.location.origin}/api/v2/channels/in/${channel.id}/webhook`;
            void navigator.clipboard?.writeText(url).catch(() => undefined);
          }}
          className="ovo-btn text-xs"
          style={{ padding: "0.1rem 0.45rem" }}
        >
          {t("automations.copyUrl")}
        </button>
      </div>

      <div className="mt-2 flex flex-wrap items-center gap-2">
        <button
          type="button"
          data-testid={`channel-test-send-toggle-${channel.id}`}
          onClick={() => setSendState("idle")}
          className="ovo-btn text-xs"
          style={{ padding: "0.15rem 0.55rem" }}
        >
          {t("channels.testSend")}
        </button>
        {identitiesOpen === false && sendState === "idle" && (
          <button
            type="button"
            data-testid={`channel-identities-${channel.id}`}
            onClick={() => void loadIdentities()}
            className="ovo-btn-ghost text-xs"
            style={{ padding: "0.15rem 0.55rem" }}
          >
            {t("channels.identities")}
          </button>
        )}
      </div>

      {identitiesOpen && identities !== null && (
        <div className="mt-1.5 space-y-1" data-testid={`channel-identity-list-${channel.id}`}>
          {identities.length === 0 ? (
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("channels.noIdentities")}
            </div>
          ) : (
            identities.map((identity) => (
              <div key={identity.id} className="text-xs" style={{ color: "var(--ink-secondary)" }}>
                <span className="font-medium" style={{ color: "var(--ink-primary)" }}>
                  {identity.display_name}
                </span>{" "}
                <span className="font-mono">{identity.external_id}</span>
                {identity.is_group && <span className="ml-1 ovo-badge">group</span>}
              </div>
            ))
          )}
        </div>
      )}

      {sendState !== "idle" && (
        <div className="mt-2 flex flex-wrap items-center gap-1.5">
          <input
            aria-label={t("channels.chatId")}
            data-testid={`channel-chat-id-${channel.id}`}
            value={chatId}
            onChange={(event) => setChatId(event.target.value)}
            placeholder={t("channels.chatId")}
            className="ovo-input text-xs"
            style={{ width: "9rem", padding: "0.2rem 0.5rem" }}
          />
          <input
            aria-label={t("channels.messageText")}
            data-testid={`channel-text-${channel.id}`}
            value={messageText}
            onChange={(event) => setMessageText(event.target.value)}
            placeholder={t("channels.messageText")}
            className="ovo-input text-xs"
            style={{ flex: 1, minWidth: "8rem", padding: "0.2rem 0.5rem" }}
          />
          <button
            type="button"
            data-testid={`channel-send-${channel.id}`}
            disabled={sendState === "busy" || !chatId.trim() || !messageText.trim()}
            onClick={() => void testSend()}
            className="ovo-btn-primary text-xs"
            style={{ padding: "0.2rem 0.6rem" }}
          >
            {t("channels.send")}
          </button>
          {sendState === "sent" && (
            <span data-testid={`channel-send-status-${channel.id}`} style={{ color: "var(--ok)" }}>
              {t("channels.sent")}
            </span>
          )}
          {sendState === "failed" && (
            <span data-testid={`channel-send-status-${channel.id}`} style={{ color: "var(--danger)" }}>
              {t("channels.sendFailed")}
            </span>
          )}
        </div>
      )}
    </div>
  );
}