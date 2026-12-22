/**
 * Linux desktop adapter — Hyprland / wlroots Wayland / X11 + AT-SPI.
 *
 * Every external call is an argv array through the injected `ExecRunner`
 * (`hyprctl`, `grim`, `wtype`, `ydotool`, `import`, `scrot`, `xdotool`,
 * `xprop`, `python3`). Missing display servers/helpers degrade cleanly to
 * `{ ok: false, error: "adapter_unavailable", reason }`.
 */

import {
  denormalizePoint,
  type ClickInput,
  type DesktopAdapter,
  type DesktopAdapterResult,
  type DesktopElement,
  type ElementsOptions,
  type ExecRunner,
  type FastActionInput,
  type HotkeyInput,
  type ScrollInput,
  type ScreenCaptureOptions,
  type TypeInput,
  defaultExecRunner,
} from "../types";
import { FastPath } from "../fast-path";
import {
  adapterUnavailable,
  captureToTempFile,
  errorResult,
  okResult,
  parseJsonElements,
  parseJsonLoose,
  safeRun,
} from "./common";

export type LinuxBackend = "hyprland" | "wayland" | "x11";

export interface LinuxAdapterOptions {
  backend?: LinuxBackend | "auto";
  env?: NodeJS.ProcessEnv;
}

/** AT-SPI tree reader: traverses the accessibility tree and drops every
 *  password/secure field before serializing JSON. */
export const LINUX_ATSPI_SCRIPT = `
import json, sys
import gi
gi.require_version('Atspi', '2.0')
from gi.repository import Atspi

max_depth = int(sys.argv[1]) if len(sys.argv) > 1 else 8
max_elements = int(sys.argv[2]) if len(sys.argv) > 2 else 500
out = []

def walk(node, depth):
    if depth > max_depth or len(out) >= max_elements:
        return
    try:
        role = node.get_role_name() or ''
        lower = role.strip().lower()
        if lower in ('password text', 'password') or 'password' in lower:
            return
        try:
            name = node.get_name() or ''
        except Exception:
            name = ''
        if 'password' in name.lower() and 'field' in lower:
            return
        item = {'role': role, 'name': name, 'depth': depth}
        try:
            comp = node.get_component_iface()
            if comp:
                ext = comp.get_extents(Atspi.CoordType.SCREEN)
                item.update({'x': ext.x, 'y': ext.y, 'width': ext.width, 'height': ext.height})
        except Exception:
            pass
        out.append(item)
        count = node.get_child_count()
        for i in range(min(count, 200)):
            child = node.get_child(i)
            if child is not None:
                walk(child, depth + 1)
    except Exception:
        return

desktop = Atspi.get_desktop(0)
for i in range(min(desktop.get_child_count(), 100)):
    app = desktop.get_child(i)
    if app is not None:
        walk(app, 0)
print(json.dumps({'elements': out}))
`;

export class LinuxDesktopAdapter implements DesktopAdapter {
  readonly platform = "linux";

  private readonly runner: ExecRunner;
  private readonly options: LinuxAdapterOptions;
  private readonly fastPath: FastPath;
  private backendPromise: Promise<LinuxBackend | null> | null = null;
  private screenSizeCache: { width: number; height: number } | null = null;
  private lastCaptureSize: { width: number; height: number } | null = null;

  constructor(execRunner: ExecRunner = defaultExecRunner, options: LinuxAdapterOptions = {}) {
    this.runner = execRunner;
    this.options = options;
    this.fastPath = new FastPath("linux", execRunner);
  }

  async captureScreen(
    options: ScreenCaptureOptions,
  ): Promise<DesktopAdapterResult<{ imageBase64: string; mimeType: string; width: number; height: number }>> {
    const backend = await this.resolveBackend();
    if (!backend) return adapterUnavailable("no Linux display server detected");
    const region = options.region;
    let captured: Awaited<ReturnType<typeof captureToTempFile>> = null;

    if (backend === "hyprland" || backend === "wayland") {
      captured = await captureToTempFile(this.runner, "grim", (file) =>
        region
          ? ["-g", `${region.x},${region.y} ${region.width}x${region.height}`, file]
          : [file],
      );
      if (!captured && backend === "wayland") {
        captured = await captureToTempFile(this.runner, "gnome-screenshot", (file) => ["-f", file]);
      }
    } else {
      captured = await captureToTempFile(this.runner, "import", (file) => [
        "-window",
        "root",
        ...(region ? ["-crop", `${region.width}x${region.height}+${region.x}+${region.y}`] : []),
        file,
      ]);
      if (!captured) {
        captured = await captureToTempFile(this.runner, "scrot", (file) => [
          ...(region ? ["-a", `${region.x},${region.y},${region.width},${region.height}`] : []),
          file,
        ]);
      }
    }
    if (!captured) {
      return adapterUnavailable("screen capture helper unavailable (grim/import/scrot)");
    }
    if (captured.width > 0 && captured.height > 0) {
      this.lastCaptureSize = { width: captured.width, height: captured.height };
    }
    return okResult(captured);
  }

  async getElements(
    options: ElementsOptions,
  ): Promise<DesktopAdapterResult<{ elements: DesktopElement[] }>> {
    const maxDepth = Math.max(1, Math.min(32, Math.floor(options.max_depth ?? 8)));
    const maxElements = Math.max(1, Math.min(5000, Math.floor(options.max_elements ?? 500)));
    const result = await safeRun(
      this.runner,
      "python3",
      ["-c", LINUX_ATSPI_SCRIPT, String(maxDepth), String(maxElements)],
      { timeoutMs: 20_000 },
    );
    if (!result || result.code !== 0) {
      return adapterUnavailable("AT-SPI helper unavailable (python3 + gi Atspi)");
    }
    const elements = parseJsonElements(result.stdout);
    if (!elements) return adapterUnavailable("AT-SPI helper returned invalid JSON");
    return okResult({ elements });
  }

  async click(input: ClickInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const backend = await this.resolveBackend();
    if (!backend) return adapterUnavailable("no Linux display server detected");
    const size = await this.getScreenSize(backend);
    const point = denormalizePoint(input.x, input.y, size.width, size.height);
    const button = input.button ?? "left";
    const repeat = input.double ? 2 : 1;

    if (backend === "x11") {
      const move = await safeRun(this.runner, "xdotool", [
        "mousemove",
        "--sync",
        String(point.x),
        String(point.y),
      ]);
      if (!move || move.code !== 0) return adapterUnavailable("xdotool unavailable");
      const modifiers = (input.modifiers ?? []).map(linuxX11KeyName).filter(Boolean);
      for (const mod of modifiers) {
        const down = await safeRun(this.runner, "xdotool", ["keydown", mod]);
        if (!down || down.code !== 0) return adapterUnavailable(`xdotool keydown ${mod} failed`);
      }
      const buttonNumber = button === "right" ? "3" : button === "middle" ? "2" : "1";
      const clicked = await safeRun(this.runner, "xdotool", [
        "click",
        "--repeat",
        String(repeat),
        buttonNumber,
      ]);
      for (const mod of [...modifiers].reverse()) {
        await safeRun(this.runner, "xdotool", ["keyup", mod]);
      }
      if (!clicked || clicked.code !== 0) return adapterUnavailable("xdotool click failed");
      return okResult({ x: point.x, y: point.y, button, double: Boolean(input.double) });
    }

    const move = await safeRun(this.runner, "ydotool", [
      "mousemove",
      "--absolute",
      "-x",
      String(point.x),
      "-y",
      String(point.y),
    ]);
    if (!move || move.code !== 0) return adapterUnavailable("ydotool unavailable");
    const modCodes = (input.modifiers ?? []).map(linuxEvdevKeyCode).filter((code) => code > 0);
    if (modCodes.length > 0) {
      const pressArgs = modCodes.map((code) => `${code}:1`);
      const releaseArgs = [...modCodes].reverse().map((code) => `${code}:0`);
      await safeRun(this.runner, "ydotool", ["key", ...pressArgs]);
      const clicked = await safeRun(this.runner, "ydotool", [
        "click",
        "--repeat",
        String(repeat),
        ydotoolButtonCode(button),
      ]);
      await safeRun(this.runner, "ydotool", ["key", ...releaseArgs]);
      if (!clicked || clicked.code !== 0) return adapterUnavailable("ydotool click failed");
    } else {
      const clicked = await safeRun(this.runner, "ydotool", [
        "click",
        "--repeat",
        String(repeat),
        ydotoolButtonCode(button),
      ]);
      if (!clicked || clicked.code !== 0) return adapterUnavailable("ydotool click failed");
    }
    return okResult({ x: point.x, y: point.y, button, double: Boolean(input.double) });
  }

  async scroll(input: ScrollInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const backend = await this.resolveBackend();
    if (!backend) return adapterUnavailable("no Linux display server detected");
    const size = await this.getScreenSize(backend);
    const point = denormalizePoint(input.x, input.y, size.width, size.height);
    if (backend === "x11") {
      const move = await safeRun(this.runner, "xdotool", [
        "mousemove",
        "--sync",
        String(point.x),
        String(point.y),
      ]);
      if (!move || move.code !== 0) return adapterUnavailable("xdotool unavailable");
      const stepsY = clampSteps(input.delta_y);
      const stepsX = clampSteps(input.delta_x ?? 0);
      if (stepsY !== 0) {
        const button = stepsY > 0 ? "5" : "4";
        const result = await safeRun(this.runner, "xdotool", [
          "click",
          "--repeat",
          String(Math.abs(stepsY)),
          button,
        ]);
        if (!result || result.code !== 0) return adapterUnavailable("xdotool scroll failed");
      }
      if (stepsX !== 0) {
        const button = stepsX > 0 ? "7" : "6";
        const result = await safeRun(this.runner, "xdotool", [
          "click",
          "--repeat",
          String(Math.abs(stepsX)),
          button,
        ]);
        if (!result || result.code !== 0) return adapterUnavailable("xdotool scroll failed");
      }
      return okResult({ x: point.x, y: point.y, delta_x: stepsX, delta_y: stepsY });
    }
    const move = await safeRun(this.runner, "ydotool", [
      "mousemove",
      "--absolute",
      "-x",
      String(point.x),
      "-y",
      String(point.y),
    ]);
    if (!move || move.code !== 0) return adapterUnavailable("ydotool unavailable");
    const stepsY = clampSteps(input.delta_y);
    const stepsX = clampSteps(input.delta_x ?? 0);
    if (stepsY !== 0) {
      const result = await safeRun(this.runner, "ydotool", [
        "click",
        "--repeat",
        String(Math.abs(stepsY)),
        stepsY > 0 ? "0xC1" : "0xC0",
      ]);
      if (!result || result.code !== 0) return adapterUnavailable("ydotool scroll failed");
    }
    if (stepsX !== 0) {
      const result = await safeRun(this.runner, "ydotool", [
        "click",
        "--repeat",
        String(Math.abs(stepsX)),
        stepsX > 0 ? "0xC1" : "0xC0",
      ]);
      if (!result || result.code !== 0) return adapterUnavailable("ydotool scroll failed");
    }
    return okResult({ x: point.x, y: point.y, delta_x: stepsX, delta_y: stepsY });
  }

  async typeText(input: TypeInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const backend = await this.resolveBackend();
    if (!backend) return adapterUnavailable("no Linux display server detected");
    if (input.text.length > 0) {
      if (backend === "x11") {
        const result = await safeRun(this.runner, "xdotool", [
          "type",
          "--delay",
          "12",
          "--",
          input.text,
        ]);
        if (!result || result.code !== 0) return adapterUnavailable("xdotool type failed");
      } else {
        let result = await safeRun(this.runner, "wtype", ["--", input.text]);
        if (!result || result.code !== 0) {
          result = await safeRun(this.runner, "ydotool", ["type", "--", input.text]);
        }
        if (!result || result.code !== 0) return adapterUnavailable("wtype/ydotool unavailable");
      }
    }
    if (input.submit) {
      if (backend === "x11") {
        const result = await safeRun(this.runner, "xdotool", ["key", "Return"]);
        if (!result || result.code !== 0) return adapterUnavailable("xdotool submit failed");
      } else {
        let result = await safeRun(this.runner, "wtype", ["-k", "Return"]);
        if (!result || result.code !== 0) {
          result = await safeRun(this.runner, "ydotool", ["key", "28:1", "28:0"]);
        }
        if (!result || result.code !== 0) return adapterUnavailable("wtype/ydotool submit failed");
      }
    }
    return okResult({ typed: input.text.length, submitted: Boolean(input.submit) });
  }

  async hotkey(input: HotkeyInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const backend = await this.resolveBackend();
    if (!backend) return adapterUnavailable("no Linux display server detected");
    if (!Array.isArray(input.keys) || input.keys.length === 0) {
      return errorResult("adapter_unavailable", "hotkey keys must not be empty");
    }
    if (backend === "x11") {
      const combo = input.keys.map(linuxX11KeyName).filter(Boolean).join("+");
      const result = await safeRun(this.runner, "xdotool", ["key", "--clearmodifiers", combo]);
      if (!result || result.code !== 0) return adapterUnavailable("xdotool hotkey failed");
      return okResult({ keys: input.keys, combo });
    }
    const mods: string[] = [];
    let key = "";
    for (const raw of input.keys) {
      const name = raw.trim().toLowerCase();
      const mod = wtypeModifier(name);
      if (mod) mods.push(mod);
      else key = wtypeKeyName(raw);
    }
    if (!key) key = "Return";
    const args = [
      ...mods.flatMap((mod) => ["-M", mod]),
      "-k",
      key,
      ...[...mods].reverse().flatMap((mod) => ["-m", mod]),
    ];
    const result = await safeRun(this.runner, "wtype", args);
    if (!result || result.code !== 0) return adapterUnavailable("wtype hotkey failed");
    return okResult({ keys: input.keys });
  }

  async fastAction(input: FastActionInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const result = await this.fastPath.execute(input.action, input.target);
    if (!result.ok) {
      return {
        ok: false,
        error: typeof result.error === "string" ? result.error : "adapter_unavailable",
        ...(typeof result.reason === "string" ? { reason: result.reason } : {}),
      };
    }
    return okResult({
      action: result.action,
      ...(typeof result.target === "string" ? { target: result.target } : {}),
    });
  }

  async getActiveWindowTitle(): Promise<string | null> {
    const backend = await this.resolveBackend();
    if (!backend) return null;
    if (backend === "hyprland") {
      const result = await safeRun(this.runner, "hyprctl", ["activewindow", "-j"]);
      if (!result || result.code !== 0) return null;
      const parsed = parseJsonLoose<Record<string, unknown>>(result.stdout);
      return typeof parsed?.title === "string" ? parsed.title : null;
    }
    if (backend === "x11") {
      const result = await safeRun(this.runner, "xdotool", [
        "getactivewindow",
        "getwindowname",
      ]);
      if (!result || result.code !== 0) return null;
      const title = result.stdout.trim();
      return title.length > 0 ? title : null;
    }
    const hypr = await safeRun(this.runner, "hyprctl", ["activewindow", "-j"]);
    if (hypr && hypr.code === 0) {
      const parsed = parseJsonLoose<Record<string, unknown>>(hypr.stdout);
      if (typeof parsed?.title === "string") return parsed.title;
    }
    return null;
  }

  private resolveBackend(): Promise<LinuxBackend | null> {
    if (this.backendPromise) return this.backendPromise;
    this.backendPromise = this.detectBackend();
    return this.backendPromise;
  }

  private async detectBackend(): Promise<LinuxBackend | null> {
    const configured = this.options.backend;
    if (configured && configured !== "auto") return configured;
    const env = this.options.env ?? process.env;
    if (env.HYPRLAND_INSTANCE_SIGNATURE) return "hyprland";
    if (env.WAYLAND_DISPLAY) return "wayland";
    if (env.DISPLAY) return "x11";
    const probes: Array<[string, string[], LinuxBackend]> = [
      ["hyprctl", ["version"], "hyprland"],
      ["xdotool", ["--version"], "x11"],
      ["grim", ["--version"], "wayland"],
    ];
    for (const [command, args, backend] of probes) {
      const result = await safeRun(this.runner, command, args);
      if (result && result.code === 0) return backend;
    }
    return null;
  }

  private async getScreenSize(backend: LinuxBackend): Promise<{ width: number; height: number }> {
    if (this.screenSizeCache) return this.screenSizeCache;
    if (backend === "x11") {
      const geometry = await safeRun(this.runner, "xdotool", ["getdisplaygeometry"]);
      if (geometry && geometry.code === 0) {
        const match = /(\d+)\s+(\d+)/.exec(geometry.stdout.trim());
        if (match) {
          const size = { width: Number(match[1]), height: Number(match[2]) };
          if (size.width > 0 && size.height > 0) {
            this.screenSizeCache = size;
            return size;
          }
        }
      }
    }
    if (backend === "hyprland") {
      const monitors = await safeRun(this.runner, "hyprctl", ["monitors", "-j"]);
      if (monitors && monitors.code === 0) {
        const parsed = parseJsonLoose<Array<Record<string, unknown>>>(monitors.stdout);
        if (Array.isArray(parsed) && parsed.length > 0) {
          const focused = parsed.find((m) => m.focused === true) ?? parsed[0]!;
          const width = Number(focused.width ?? 0);
          const height = Number(focused.height ?? 0);
          if (width > 0 && height > 0) {
            const size = { width, height };
            this.screenSizeCache = size;
            return size;
          }
        }
      }
    }
    if (this.lastCaptureSize) return this.lastCaptureSize;
    const fallback = { width: 1920, height: 1080 };
    this.screenSizeCache = fallback;
    return fallback;
  }
}

function clampSteps(value: number): number {
  if (!Number.isFinite(value)) return 0;
  const steps = Math.trunc(value);
  return Math.max(-50, Math.min(50, steps));
}

function linuxX11KeyName(key: string): string {
  const lower = key.trim().toLowerCase();
  switch (lower) {
    case "control":
    case "ctl":
      return "ctrl";
    case "command":
    case "cmd":
    case "meta":
    case "super":
    case "win":
    case "windows":
      return "super";
    case "option":
    case "opt":
      return "alt";
    case "escape":
    case "esc":
      return "Escape";
    case "return":
    case "enter":
      return "Return";
    case "delete":
    case "del":
      return "Delete";
    case "space":
      return "space";
    case "tab":
      return "Tab";
    default:
      return lower;
  }
}

function wtypeModifier(key: string): string | null {
  switch (key) {
    case "ctrl":
    case "control":
    case "ctl":
      return "ctrl";
    case "shift":
      return "shift";
    case "alt":
    case "option":
    case "opt":
      return "alt";
    case "cmd":
    case "command":
    case "meta":
    case "super":
    case "win":
    case "windows":
      return "logo";
    default:
      return null;
  }
}

function wtypeKeyName(key: string): string {
  const lower = key.trim().toLowerCase();
  switch (lower) {
    case "escape":
    case "esc":
      return "Escape";
    case "return":
    case "enter":
      return "Return";
    case "delete":
    case "del":
      return "Delete";
    case "space":
      return "space";
    case "tab":
      return "Tab";
    case "backspace":
      return "BackSpace";
    default:
      return lower;
  }
}

function linuxEvdevKeyCode(key: string): number {
  switch (key.trim().toLowerCase()) {
    case "ctrl":
    case "control":
      return 29;
    case "shift":
      return 42;
    case "alt":
    case "option":
      return 56;
    case "cmd":
    case "command":
    case "meta":
    case "super":
    case "win":
      return 125;
    default:
      return 0;
  }
}

function ydotoolButtonCode(button: NonNullable<ClickInput["button"]>): string {
  if (button === "right") return "0xC1";
  if (button === "middle") return "0xC2";
  return "0xC0";
}

export { LinuxDesktopAdapter as LinuxAdapter };
