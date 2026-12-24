/**
 * Local confirmation dialog (M4 desktop shell) — Opensky-inspired local
 * approval for dangerous hotkeys and exec / mutating desktop actions.
 *
 * Security / UX properties:
 * - Strict CSP inline HTML data URL (no external resources, no remote code).
 * - 400ms click-guard: the Approve button is disabled and programmatic early
 *   approval is rejected for the first 400ms (double-click / key-repeat safe).
 * - 24s countdown auto-deny resolves `{ approved: false, reason: "timeout" }`.
 * - Shows exact toolName, targetWindow and sanitized arguments JSON — NEVER
 *   free-text LLM rationale.
 * - Overlapping requests are deduplicated / queued; close/destroy resolves
 *   `{ approved: false, reason: "closed" }`.
 *
 * Electron is injected through a window factory so everything is headlessly
 * unit-testable (fake timers cover the click-guard and timeout).
 */

import type { BrowserWindowConstructorOptions } from "electron";

export const CONFIRM_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'";
export const CONFIRM_CLICK_GUARD_MS = 400;
export const CONFIRM_TIMEOUT_MS = 24_000;
export const CONFIRM_APPROVE_URL = "https://ovo-confirm.invalid/approve";
export const CONFIRM_DENY_URL = "https://ovo-confirm.invalid/deny";
const MAX_ARGUMENTS_CHARS = 4000;

export interface LocalConfirmRequest {
  toolName: string;
  targetWindow?: string | null;
  arguments?: unknown;
  /** True when the action is a dangerous system hotkey (always confirms). */
  isDangerousHotkey?: boolean;
  /** True when the target control label is high-risk (Send/Delete/Pay/Submit/etc.). */
  isRiskyControl?: boolean;
}

export type LocalConfirmReason = "approved" | "denied" | "timeout" | "closed";

export interface LocalConfirmResult {
  approved: boolean;
  reason: LocalConfirmReason;
}

/** Minimal structural subset of Electron BrowserWindow used by the dialog. */
export interface ConfirmWindowLike {
  loadURL(url: string): Promise<unknown> | void;
  showInactive(): void;
  setAlwaysOnTop(flag: boolean, level?: string): void;
  setContentProtection(enable: boolean): void;
  close(): void;
  destroy(): void;
  isDestroyed(): boolean;
  on(
    event: "closed" | "destroyed",
    listener: (...args: unknown[]) => void,
  ): void;
  webContents: {
    on(
      event: "will-navigate" | "will-frame-navigate",
      listener: (event: { preventDefault(): void }, url: string) => void,
    ): void;
  };
}

export type ConfirmWindowFactory = (
  options: BrowserWindowConstructorOptions,
) => ConfirmWindowLike;

const SENSITIVE_KEY_RE =
  /(token|secret|password|passwd|authorization|cookie|credential|api[-_]?key)/i;

/** Serialize arguments as sanitized, valid JSON (redacting secret-ish keys). */
export function sanitizeConfirmArguments(value: unknown): string {
  const seen = new WeakSet<object>();
  let sanitized: unknown;
  try {
    const serialized = JSON.stringify(value ?? {}, (key, val: unknown) => {
      if (key && SENSITIVE_KEY_RE.test(key)) return "[redacted]";
      if (val && typeof val === "object") {
        if (seen.has(val as object)) return "[circular]";
        seen.add(val as object);
      }
      return val;
    });
    sanitized = serialized === undefined ? {} : JSON.parse(serialized);
  } catch {
    sanitized = {};
  }
  const json = JSON.stringify(sanitized ?? {}, null, 2);
  if (json.length <= MAX_ARGUMENTS_CHARS) return json;
  return JSON.stringify({
    truncated: true,
    preview: json.slice(0, MAX_ARGUMENTS_CHARS),
  });
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeJsonLiteral(value: unknown): string {
  return JSON.stringify(value).replace(/[<>&\u2028\u2029]/g, (char) => {
    return `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`;
  });
}

export function buildConfirmWindowOptions(
  width = 500,
  height = 430,
): BrowserWindowConstructorOptions {
  return {
    width,
    height,
    show: false,
    frame: false,
    resizable: false,
    minimizable: false,
    maximizable: false,
    skipTaskbar: true,
    alwaysOnTop: true,
    backgroundColor: "#0e1113",
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      devTools: false,
      spellcheck: false,
    },
  };
}

export interface BuildConfirmHtmlOptions {
  clickGuardMs?: number;
  timeoutMs?: number;
}

/** Build the strict-CSP inline HTML for one confirmation request. */
export function buildConfirmHtml(
  request: LocalConfirmRequest,
  options: BuildConfirmHtmlOptions = {},
): string {
  const clickGuardMs = Math.max(0, options.clickGuardMs ?? CONFIRM_CLICK_GUARD_MS);
  const timeoutMs = Math.max(0, options.timeoutMs ?? CONFIRM_TIMEOUT_MS);
  const timeoutSeconds = Math.ceil(timeoutMs / 1000);
  const toolName = escapeHtml(String(request.toolName ?? ""));
  const targetWindow = escapeHtml(
    typeof request.targetWindow === "string" && request.targetWindow
      ? request.targetWindow
      : "(未指定窗口)",
  );
  const argsJson = escapeHtml(sanitizeConfirmArguments(request.arguments));

  return `<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<meta http-equiv="Content-Security-Policy" content="${CONFIRM_CSP}" />
<style>
  :root { color-scheme: dark; }
  html, body {
    margin: 0;
    padding: 0;
    background: #0e1113;
    color: #f8fafc;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    -webkit-user-select: none;
    user-select: none;
  }
  .wrap {
    box-sizing: border-box;
    padding: 20px 22px;
    display: flex;
    flex-direction: column;
    gap: 12px;
    border: 1px solid rgba(20, 184, 166, 0.45);
    border-radius: 16px;
    min-height: 100vh;
    background: linear-gradient(180deg, rgba(17, 24, 28, 0.98), rgba(9, 12, 14, 0.98));
  }
  h1 { margin: 0; font-size: 15px; font-weight: 700; letter-spacing: 0.01em; }
  .sub { font-size: 12px; color: #94a3b8; line-height: 1.5; }
  .field { display: flex; flex-direction: column; gap: 4px; }
  .label { font-size: 10px; text-transform: uppercase; letter-spacing: 0.08em; color: #64748b; }
  .value {
    font-size: 12px;
    color: #e2e8f0;
    word-break: break-all;
    background: rgba(15, 23, 42, 0.65);
    border: 1px solid rgba(148, 163, 184, 0.18);
    border-radius: 8px;
    padding: 6px 8px;
  }
  pre.value {
    margin: 0;
    max-height: 120px;
    overflow: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11px;
    white-space: pre-wrap;
    -webkit-user-select: text;
    user-select: text;
  }
  .footer { display: flex; align-items: center; gap: 10px; margin-top: auto; }
  .countdown { font-size: 11px; color: #94a3b8; flex: 1 1 auto; }
  button {
    border-radius: 10px;
    padding: 9px 14px;
    font-size: 12px;
    font-weight: 700;
    cursor: pointer;
    border: 1px solid transparent;
  }
  #deny {
    background: rgba(51, 65, 85, 0.75);
    color: #e2e8f0;
    border-color: rgba(148, 163, 184, 0.3);
  }
  #approve {
    background: #14b8a6;
    color: #042f2e;
  }
  #approve:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }
</style>
</head>
<body>
  <div class="wrap">
    <h1>OvO 请求在本机执行操作</h1>
    <div class="sub">请核对工具、目标窗口与参数。此窗口只显示结构化信息，不显示模型自由文本理由。</div>
    <div class="field">
      <span class="label">Tool</span>
      <div class="value" id="tool-name">${toolName}</div>
    </div>
    <div class="field">
      <span class="label">Target window</span>
      <div class="value" id="target-window">${targetWindow}</div>
    </div>
    <div class="field">
      <span class="label">Arguments</span>
      <pre class="value" id="arguments">${argsJson}</pre>
    </div>
    <div class="footer">
      <span class="countdown" id="countdown">${timeoutSeconds}s 后自动拒绝</span>
      <button id="deny" type="button">拒绝</button>
      <button id="approve" type="button" disabled>批准</button>
    </div>
  </div>
  <script>
  (function () {
    var approve = document.getElementById("approve");
    var deny = document.getElementById("deny");
    var countdown = document.getElementById("countdown");
    var remaining = ${timeoutSeconds};
    if (countdown) countdown.textContent = remaining + "s 后自动拒绝";
    setTimeout(function () {
      if (approve) {
        approve.disabled = false;
        approve.removeAttribute("aria-disabled");
      }
    }, ${clickGuardMs});
    if (approve) {
      approve.addEventListener("click", function () {
        if (approve.disabled) return;
        location.href = ${safeJsonLiteral(CONFIRM_APPROVE_URL)};
      });
    }
    if (deny) {
      deny.addEventListener("click", function () {
        location.href = ${safeJsonLiteral(CONFIRM_DENY_URL)};
      });
    }
    var timer = setInterval(function () {
      remaining -= 1;
      if (remaining < 0) remaining = 0;
      if (countdown) countdown.textContent = remaining + "s 后自动拒绝";
      if (remaining <= 0) clearInterval(timer);
    }, 1000);
  })();
  </script>
</body>
</html>`;
}

export function buildConfirmDataUrl(
  request: LocalConfirmRequest,
  options: BuildConfirmHtmlOptions = {},
): string {
  return `data:text/html;charset=utf-8,${encodeURIComponent(buildConfirmHtml(request, options))}`;
}

// -- Confirmation policy (pure) -------------------------------------------------

export const DANGEROUS_HOTKEYS = [
  "Ctrl+Q",
  "Alt+F4",
  "Cmd+Q",
  "Ctrl+Alt+Del",
  "Cmd+Option+Esc",
] as const;

const DANGEROUS_HOTKEY_SET = new Set([
  "ctrl+q",
  "alt+f4",
  "cmd+q",
  "ctrl+alt+del",
  "cmd+alt+esc",
]);

/** Normalize + check whether a hotkey string is one of the dangerous set. */
export function isDangerousHotkeyString(hotkey: string | null | undefined): boolean {
  if (typeof hotkey !== "string" || !hotkey.trim()) return false;
  const normalized = hotkey
    .trim()
    .replace(/\s+/g, "")
    .replace(/control/gi, "ctrl")
    .replace(/command|meta|super|win/gi, "cmd")
    .replace(/option/gi, "alt")
    .replace(/delete/gi, "del")
    .toLowerCase();
  return DANGEROUS_HOTKEY_SET.has(normalized);
}

const RISKY_CONTROL_LABEL_RE =
  /(?:\b(?:send|delete|remove|erase|wipe|format|pay|purchase|checkout|transfer|submit|publish|unsubscribe|revoke|shutdown|reboot|terminate)\b|(?:发送|删除|移除|清空|格式化|支付|付款|转账|结算|提交|发布|注销|关机|重启|终止|确认支付))/i;

/** True when a UI control label represents a high-risk action (always confirms). */
export function isRiskyControlLabel(label: string | null | undefined): boolean {
  if (typeof label !== "string" || !label.trim()) return false;
  return RISKY_CONTROL_LABEL_RE.test(label);
}

export interface LocalConfirmPolicyInput {
  toolName: string;
  isDangerousHotkey?: boolean;
  isRiskyControl?: boolean;
  policyConfirmExecLocally?: boolean;
  userConfirmExecLocally?: boolean;
}

/**
 * Decide whether an action requires the local confirmation dialog.
 * - Dangerous hotkeys and risky control names (Send/Delete/Pay/Submit/etc.) ALWAYS confirm.
 * - `policyConfirmExecLocally` OR `userConfirmExecLocally` confirms
 *   `device_exec` and mutating desktop tools (`desktop_input_*`,
 *   `desktop_fast_action`).
 */
export function shouldRequireLocalConfirm(input: LocalConfirmPolicyInput): boolean {
  if (
    input.isDangerousHotkey === true ||
    input.isRiskyControl === true ||
    isDangerousHotkeyString(input.toolName)
  ) {
    return true;
  }
  const toolName = typeof input.toolName === "string" ? input.toolName : "";
  const confirmable =
    toolName === "device_exec" ||
    toolName === "desktop_fast_action" ||
    toolName.startsWith("desktop_input_");
  if (!confirmable) return false;
  return (
    input.policyConfirmExecLocally === true ||
    input.userConfirmExecLocally === true
  );
}

// -- Dialog queue / manager -----------------------------------------------------

export interface LocalConfirmManagerOptions {
  createWindow?: ConfirmWindowFactory;
  windowFactory?: ConfirmWindowFactory;
  clickGuardMs?: number;
  timeoutMs?: number;
  now?: () => number;
}

interface PendingConfirm {
  request: LocalConfirmRequest;
  key: string;
  promise: Promise<LocalConfirmResult>;
  resolve: (result: LocalConfirmResult) => void;
}

interface ActiveConfirm extends PendingConfirm {
  window: ConfirmWindowLike;
  shownAt: number;
  timer: ReturnType<typeof setTimeout>;
  settled: boolean;
}

export function confirmRequestKey(request: LocalConfirmRequest): string {
  return JSON.stringify([
    String(request.toolName ?? ""),
    typeof request.targetWindow === "string" ? request.targetWindow : "",
    sanitizeConfirmArguments(request.arguments),
    request.isDangerousHotkey === true,
  ]);
}

export class LocalConfirmManager {
  private readonly createWindow: ConfirmWindowFactory;
  private readonly clickGuardMs: number;
  private readonly timeoutMs: number;
  private readonly now: () => number;
  private readonly queue: PendingConfirm[] = [];
  private readonly byKey = new Map<string, PendingConfirm>();
  private active: ActiveConfirm | null = null;
  private destroyed = false;

  constructor(options: LocalConfirmManagerOptions) {
    const factory = options.createWindow ?? options.windowFactory;
    if (!factory) throw new Error("LocalConfirmManager requires a window factory");
    this.createWindow = factory;
    this.clickGuardMs = Math.max(
      0,
      options.clickGuardMs ?? CONFIRM_CLICK_GUARD_MS,
    );
    this.timeoutMs = Math.max(0, options.timeoutMs ?? CONFIRM_TIMEOUT_MS);
    this.now = options.now ?? (() => Date.now());
  }

  /** Ask the local human; resolves approved/denied/timeout/closed. */
  request(request: LocalConfirmRequest): Promise<LocalConfirmResult> {
    const normalized: LocalConfirmRequest = {
      toolName: String(request?.toolName ?? ""),
      targetWindow:
        typeof request?.targetWindow === "string" ? request.targetWindow : null,
      arguments: request?.arguments,
      isDangerousHotkey: request?.isDangerousHotkey === true,
    };
    const key = confirmRequestKey(normalized);
    if (this.destroyed) {
      return Promise.resolve({ approved: false, reason: "closed" });
    }
    const existing = this.byKey.get(key);
    if (existing) return existing.promise;

    let resolveFn: (result: LocalConfirmResult) => void = () => undefined;
    const promise = new Promise<LocalConfirmResult>((resolve) => {
      resolveFn = resolve;
    });
    const pending: PendingConfirm = {
      request: normalized,
      key,
      promise,
      resolve: resolveFn,
    };
    this.byKey.set(key, pending);
    this.queue.push(pending);
    this.pump();
    return promise;
  }

  /** True when a dialog is currently visible (queue may still be non-empty). */
  hasActive(): boolean {
    return this.active !== null;
  }

  getPendingCount(): number {
    return this.queue.length + (this.active ? 1 : 0);
  }

  getActiveRequest(): LocalConfirmRequest | null {
    return this.active ? this.active.request : null;
  }

  /** Programmatic approve (also used by the window navigation handler). */
  approveCurrent(): boolean {
    const active = this.active;
    if (!active || active.settled) return false;
    if (this.now() - active.shownAt < this.clickGuardMs) {
      // Click-guard: ignore accidental double-click / key-repeat approvals.
      return false;
    }
    this.finish(active, { approved: true, reason: "approved" });
    return true;
  }

  denyCurrent(): boolean {
    const active = this.active;
    if (!active || active.settled) return false;
    this.finish(active, { approved: false, reason: "denied" });
    return true;
  }

  closeCurrent(): boolean {
    const active = this.active;
    if (!active || active.settled) return false;
    this.finish(active, { approved: false, reason: "closed" });
    return true;
  }

  approve(): boolean {
    return this.approveCurrent();
  }

  deny(): boolean {
    return this.denyCurrent();
  }

  close(): boolean {
    return this.closeCurrent();
  }

  /** Cancel the active dialog and every queued request (all resolve closed). */
  destroy(): void {
    this.destroyed = true;
    const active = this.active;
    if (active) {
      this.finish(active, { approved: false, reason: "closed" }, false);
    }
    const queued = this.queue.splice(0, this.queue.length);
    for (const pending of queued) {
      this.byKey.delete(pending.key);
      pending.resolve({ approved: false, reason: "closed" });
    }
    this.active = null;
  }

  private pump(): void {
    if (this.destroyed || this.active || this.queue.length === 0) return;
    const pending = this.queue.shift();
    if (!pending) return;

    const win = this.createWindow(buildConfirmWindowOptions());
    win.setAlwaysOnTop(true, "floating");
    win.setContentProtection(true);

    const active: ActiveConfirm = {
      ...pending,
      window: win,
      shownAt: this.now(),
      timer: setTimeout(() => {
        this.finish(active, { approved: false, reason: "timeout" });
      }, this.timeoutMs),
      settled: false,
    };
    this.active = active;

    win.on("closed", () => {
      this.finish(active, { approved: false, reason: "closed" });
    });
    win.on("destroyed", () => {
      this.finish(active, { approved: false, reason: "closed" });
    });
    win.webContents.on("will-navigate", (event, url) => {
      event.preventDefault();
      this.handleNavigation(active, url);
    });

    const dataUrl = buildConfirmDataUrl(pending.request, {
      clickGuardMs: this.clickGuardMs,
      timeoutMs: this.timeoutMs,
    });
    try {
      const loaded = win.loadURL(dataUrl);
      if (loaded && typeof (loaded as Promise<unknown>).catch === "function") {
        void (loaded as Promise<unknown>).catch(() => {
          this.finish(active, { approved: false, reason: "closed" });
        });
      }
      win.showInactive();
    } catch {
      this.finish(active, { approved: false, reason: "closed" });
    }
  }

  private handleNavigation(active: ActiveConfirm, url: string): void {
    if (active.settled) return;
    let action = "";
    try {
      const parsed = new URL(url);
      if (parsed.protocol === "ovo-confirm:") {
        action = parsed.hostname || parsed.pathname.replace(/^\/+/, "");
      } else if (parsed.hostname === "ovo-confirm.invalid") {
        action = parsed.pathname.replace(/^\/+/, "");
      }
    } catch {
      // Fall through with an empty action (unknown navigation is ignored).
    }
    if (action === "approve") {
      this.approveCurrent();
    } else if (action === "deny") {
      this.denyCurrent();
    }
  }

  private finish(
    active: ActiveConfirm,
    result: LocalConfirmResult,
    pumpNext = true,
  ): void {
    if (active.settled) return;
    active.settled = true;
    clearTimeout(active.timer);
    if (this.active === active) this.active = null;
    this.byKey.delete(active.key);
    try {
      if (!active.window.isDestroyed()) active.window.close();
    } catch {
      // Window already gone.
    }
    active.resolve(result);
    if (pumpNext) this.pump();
  }
}

export { LocalConfirmManager as LocalConfirmDialog };
export { LocalConfirmManager as LocalConfirmController };
