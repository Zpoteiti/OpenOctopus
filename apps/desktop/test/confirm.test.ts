/** Local confirmation dialog (400ms click-guard, 24s timeout, strict CSP). */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BrowserWindowConstructorOptions } from "electron";

import {
  CONFIRM_CSP,
  CONFIRM_TIMEOUT_MS,
  DANGEROUS_HOTKEYS,
  LocalConfirmManager,
  buildConfirmHtml,
  isDangerousHotkeyString,
  sanitizeConfirmArguments,
  shouldRequireLocalConfirm,
  type ConfirmWindowLike,
} from "../src/main/desktop/confirm";

type ClosedListener = (...args: unknown[]) => void;
type NavigateListener = (event: { preventDefault(): void }, url: string) => void;

class FakeConfirmWindow implements ConfirmWindowLike {
  options: BrowserWindowConstructorOptions;
  loadedUrl = "";
  destroyed = false;
  closed = false;
  showInactive = vi.fn();
  setAlwaysOnTop = vi.fn();
  setContentProtection = vi.fn();
  close = vi.fn(() => {
    this.closed = true;
    this.emit("closed");
  });
  destroy = vi.fn(() => {
    this.destroyed = true;
    this.emit("destroyed");
  });
  isDestroyed = vi.fn(() => this.destroyed);
  private closedListeners = new Map<string, ClosedListener[]>();
  private navigateListeners: NavigateListener[] = [];

  webContents = {
    on: (
      event: "will-navigate" | "will-frame-navigate",
      listener: NavigateListener,
    ) => {
      if (event === "will-navigate") this.navigateListeners.push(listener);
    },
  };

  constructor(options: BrowserWindowConstructorOptions) {
    this.options = options;
  }

  loadURL = vi.fn((url: string) => {
    this.loadedUrl = url;
    return Promise.resolve();
  });

  on(event: "closed" | "destroyed", listener: ClosedListener): void {
    const list = this.closedListeners.get(event) ?? [];
    list.push(listener);
    this.closedListeners.set(event, list);
  }

  emit(event: "closed" | "destroyed"): void {
    for (const listener of this.closedListeners.get(event) ?? []) listener();
  }

  emitNavigate(url: string): void {
    const event = { preventDefault: vi.fn() };
    for (const listener of this.navigateListeners) listener(event, url);
  }
}

function makeManager() {
  const windows: FakeConfirmWindow[] = [];
  const options: BrowserWindowConstructorOptions[] = [];
  const manager = new LocalConfirmManager({
    createWindow: (opts) => {
      options.push(opts);
      const win = new FakeConfirmWindow(opts);
      windows.push(win);
      return win;
    },
  });
  return { manager, windows, options };
}

describe("local confirmation dialog", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00.000Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("shows inactive, always-on-top floating, content-protected with strict CSP", async () => {
    const { manager, windows, options } = makeManager();
    const promise = manager.request({
      toolName: "device_exec",
      targetWindow: "Terminal — bash",
      arguments: { command: "rm -rf /tmp/demo", token: "super-secret" },
    });

    expect(windows).toHaveLength(1);
    const win = windows[0]!;
    expect(options[0]?.show).toBe(false);
    expect(win.showInactive).toHaveBeenCalledTimes(1);
    expect(win.setAlwaysOnTop).toHaveBeenCalledWith(true, "floating");
    expect(win.setContentProtection).toHaveBeenCalledWith(true);

    const html = decodeURIComponent(win.loadedUrl.split(",").slice(1).join(","));
    expect(html).toContain(
      `Content-Security-Policy" content="${CONFIRM_CSP}"`,
    );
    expect(CONFIRM_CSP).toBe(
      "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'",
    );
    expect(html).toContain("device_exec");
    expect(html).toContain("Terminal — bash");
    expect(html).toContain("rm -rf /tmp/demo");
    expect(html).toContain("[redacted]");
    expect(html).not.toContain("super-secret");
    // No free-text LLM rationale field is rendered.
    expect(html).not.toContain("rationale");

    manager.denyCurrent();
    await expect(promise).resolves.toEqual({ approved: false, reason: "denied" });
  });

  it("enforces the 400ms click-guard before approving", async () => {
    const { manager, windows } = makeManager();
    const promise = manager.request({ toolName: "device_exec", targetWindow: "Terminal" });
    const win = windows[0]!;

    // Premature programmatic approve (and early navigation) is rejected.
    expect(manager.approveCurrent()).toBe(false);
    win.emitNavigate("ovo-confirm://approve");
    expect(manager.hasActive()).toBe(true);

    vi.advanceTimersByTime(399);
    expect(manager.approveCurrent()).toBe(false);
    expect(manager.hasActive()).toBe(true);

    vi.advanceTimersByTime(1);
    expect(manager.approveCurrent()).toBe(true);
    await expect(promise).resolves.toEqual({ approved: true, reason: "approved" });
    expect(win.close).toHaveBeenCalled();
    expect(manager.hasActive()).toBe(false);
  });

  it("auto-denies with reason timeout after 24s", async () => {
    const { manager } = makeManager();
    const promise = manager.request({ toolName: "desktop_input_click", targetWindow: "Browser" });

    vi.advanceTimersByTime(CONFIRM_TIMEOUT_MS - 1);
    expect(manager.hasActive()).toBe(true);
    vi.advanceTimersByTime(1);
    await expect(promise).resolves.toEqual({ approved: false, reason: "timeout" });
    expect(manager.hasActive()).toBe(false);
  });

  it("resolves closed on window close/destroy and queues/dedupes overlaps", async () => {
    const { manager, windows } = makeManager();
    const first = manager.request({
      toolName: "device_exec",
      targetWindow: "A",
      arguments: { command: "ls" },
    });
    const duplicate = manager.request({
      toolName: "device_exec",
      targetWindow: "A",
      arguments: { command: "ls" },
    });
    expect(duplicate).toBe(first);
    expect(windows).toHaveLength(1);

    const second = manager.request({
      toolName: "desktop_fast_action",
      targetWindow: "B",
      arguments: { action: "lock" },
    });
    expect(windows).toHaveLength(1); // queued behind the active dialog
    expect(manager.getPendingCount()).toBe(2);

    windows[0]!.emitNavigate("ovo-confirm://deny");
    await expect(first).resolves.toEqual({ approved: false, reason: "denied" });
    expect(windows).toHaveLength(2); // next queued request now shown

    windows[1]!.emit("closed");
    await expect(second).resolves.toEqual({ approved: false, reason: "closed" });

    const third = manager.request({ toolName: "device_exec", targetWindow: "C" });
    expect(windows).toHaveLength(3);
    windows[2]!.emit("destroyed");
    await expect(third).resolves.toEqual({ approved: false, reason: "closed" });
  });

  it("destroy cancels active + queued requests as closed", async () => {
    const { manager, windows } = makeManager();
    const active = manager.request({ toolName: "device_exec", targetWindow: "A" });
    const queued = manager.request({ toolName: "device_exec", targetWindow: "B" });
    manager.destroy();
    await expect(active).resolves.toEqual({ approved: false, reason: "closed" });
    await expect(queued).resolves.toEqual({ approved: false, reason: "closed" });
    expect(windows[0]!.close).toHaveBeenCalled();
  });

  it("sanitizes and HTML-escapes arguments (no injection)", () => {
    const sanitized = sanitizeConfirmArguments({
      command: `"><img src=x onerror=alert(1)>`,
      password: "hunter2",
      nested: { api_key: "sk-secret" },
    });
    expect(sanitized).toContain('\\"'); // valid JSON escaped quote
    expect(sanitized).not.toContain("hunter2");
    expect(sanitized).not.toContain("sk-secret");
    expect(() => JSON.parse(sanitized)).not.toThrow();

    const html = buildConfirmHtml({
      toolName: `<script>alert(1)</script>`,
      targetWindow: `<b>win</b>`,
      arguments: { password: "hunter2" },
    });
    expect(html).not.toContain("<script>alert(1)</script>");
    expect(html).toContain("&lt;script&gt;alert(1)&lt;/script&gt;");
    expect(html).not.toContain("hunter2");
  });
});

describe("shouldRequireLocalConfirm", () => {
  it("always confirms dangerous hotkeys regardless of policy/user flags", () => {
    expect(isDangerousHotkeyString("Ctrl+Q")).toBe(true);
    expect(isDangerousHotkeyString("Alt+F4")).toBe(true);
    expect(isDangerousHotkeyString("Cmd+Q")).toBe(true);
    expect(isDangerousHotkeyString("Ctrl+Alt+Del")).toBe(true);
    expect(isDangerousHotkeyString("Cmd+Option+Esc")).toBe(true);
    expect(isDangerousHotkeyString("Ctrl+C")).toBe(false);

    for (const hotkey of DANGEROUS_HOTKEYS) {
      expect(
        shouldRequireLocalConfirm({
          toolName: "desktop_input_hotkey",
          isDangerousHotkey: isDangerousHotkeyString(hotkey),
          policyConfirmExecLocally: false,
          userConfirmExecLocally: false,
        }),
      ).toBe(true);
    }
    expect(
      shouldRequireLocalConfirm({
        toolName: "device_exec",
        isDangerousHotkey: true,
        policyConfirmExecLocally: false,
        userConfirmExecLocally: false,
      }),
    ).toBe(true);
  });

  it("confirms device_exec and mutating desktop tools only when policy/user asks", () => {
    expect(
      shouldRequireLocalConfirm({
        toolName: "device_exec",
        policyConfirmExecLocally: false,
        userConfirmExecLocally: false,
      }),
    ).toBe(false);
    expect(
      shouldRequireLocalConfirm({
        toolName: "device_exec",
        policyConfirmExecLocally: true,
        userConfirmExecLocally: false,
      }),
    ).toBe(true);
    expect(
      shouldRequireLocalConfirm({
        toolName: "device_exec",
        policyConfirmExecLocally: false,
        userConfirmExecLocally: true,
      }),
    ).toBe(true);

    for (const toolName of [
      "desktop_input_click",
      "desktop_input_type",
      "desktop_fast_action",
    ]) {
      expect(
        shouldRequireLocalConfirm({
          toolName,
          policyConfirmExecLocally: false,
          userConfirmExecLocally: false,
        }),
      ).toBe(false);
      expect(
        shouldRequireLocalConfirm({
          toolName,
          policyConfirmExecLocally: false,
          userConfirmExecLocally: true,
        }),
      ).toBe(true);
      expect(
        shouldRequireLocalConfirm({
          toolName,
          policyConfirmExecLocally: true,
          userConfirmExecLocally: false,
        }),
      ).toBe(true);
    }

    // Read-only / unrelated tools never require local confirmation.
    expect(
      shouldRequireLocalConfirm({
        toolName: "device_file_read",
        policyConfirmExecLocally: true,
        userConfirmExecLocally: true,
      }),
    ).toBe(false);
  });
});
