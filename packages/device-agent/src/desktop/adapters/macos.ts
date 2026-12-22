/**
 * macOS desktop adapter — `screencapture` + JXA/Quartz `CGEvent` + Accessibility.
 *
 * Quartz input events carry `kCGEventSourceUserData = OUR_EVENT_TAG`
 * (0x534b5944). The AXUIElement tree reader drops every `AXSecureTextField`
 * before returning JSON. All user-controlled values travel through
 * environment variables (argv-only `osascript`, zero shell interpolation).
 */

import {
  OUR_EVENT_TAG,
  type ClickInput,
  type DesktopAdapter,
  type DesktopAdapterResult,
  type DesktopElement,
  type ElementsOptions,
  type ExecFileOptions,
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
  filterPasswordElements,
  okResult,
  parseJsonElements,
  parseJsonLoose,
  safeRun,
} from "./common";

const TAG_HEX = `0x${OUR_EVENT_TAG.toString(16).toUpperCase()}`;

const ENV_READER = `
function env(name, fallback) {
  const value = $.NSProcessInfo.processInfo.environment.objectForKey(name);
  return value && !value.isNil() ? ObjC.unwrap(value) : fallback;
}
`;

export const MACOS_ELEMENTS_SCRIPT = `
ObjC.import('AppKit');
ObjC.import('ApplicationServices');
${ENV_READER}
const maxDepth = parseInt(env('OVO_MAX_DEPTH', '8'), 10);
const maxElements = parseInt(env('OVO_MAX_ELEMENTS', '500'), 10);
const out = [];
function attr(el, name) {
  const ref = Ref();
  const err = $.AXUIElementCopyAttributeValue(el, $(name), ref);
  if (err !== 0) return null;
  return ref[0];
}
function walk(el, depth) {
  if (!el || depth > maxDepth || out.length >= maxElements) return;
  const role = ObjC.unwrap(attr(el, 'AXRole')) || '';
  if (role === 'AXSecureTextField' || /password/i.test(role)) return;
  const title = ObjC.unwrap(attr(el, 'AXTitle')) || '';
  const value = ObjC.unwrap(attr(el, 'AXValue')) || '';
  if (typeof value === 'string' && value.toLowerCase().includes('axsecuretextfield')) return;
  out.push({ role: role, name: title, value: value, depth: depth });
  const children = attr(el, 'AXChildren');
  if (children) {
    const count = $.CFArrayGetCount(children);
    for (let i = 0; i < count; i++) {
      const child = $.CFArrayGetValueAtIndex(children, i);
      walk(child, depth + 1);
    }
  }
}
const app = $.NSWorkspace.sharedWorkspace.frontmostApplication;
if (app && !app.isNil()) {
  const pid = app.processIdentifier;
  const axApp = $.AXUIElementCreateApplication(pid);
  walk(axApp, 0);
}
JSON.stringify({ elements: out });
`;

export const MACOS_CLICK_SCRIPT = `
ObjC.import('AppKit');
ObjC.import('CoreGraphics');
${ENV_READER}
// OUR_EVENT_TAG = ${TAG_HEX} (${OUR_EVENT_TAG}); field kCGEventSourceUserData = 42.
const OVO_EVENT_TAG = ${OUR_EVENT_TAG};
const K_CG_EVENT_SOURCE_USER_DATA = 42; // kCGEventSourceUserData
const x = parseFloat(env('OVO_CLICK_X', '0'));
const y = parseFloat(env('OVO_CLICK_Y', '0'));
const frame = $.NSScreen.mainScreen.frame;
const px = Math.round((x / 1000) * frame.size.width);
const py = Math.round((y / 1000) * frame.size.height);
const button = env('OVO_BUTTON', 'left');
const repeat = env('OVO_DOUBLE', '0') === '1' ? 2 : 1;
let downType = $.kCGEventLeftMouseDown;
let upType = $.kCGEventLeftMouseUp;
let buttonCode = $.kCGMouseButtonLeft;
if (button === 'right') { downType = $.kCGEventRightMouseDown; upType = $.kCGEventRightMouseUp; buttonCode = $.kCGMouseButtonRight; }
if (button === 'middle') { downType = $.kCGEventOtherMouseDown; upType = $.kCGEventOtherMouseUp; buttonCode = $.kCGMouseButtonCenter; }
function post(type, point) {
  const ev = $.CGEventCreateMouseEvent(null, type, point, buttonCode);
  $.CGEventSetIntegerValueField(ev, K_CG_EVENT_SOURCE_USER_DATA, OVO_EVENT_TAG);
  $.CGEventPost($.kCGHIDEventTap, ev);
}
const point = $.CGPointMake(px, py);
post($.kCGEventMouseMoved, point);
for (let i = 0; i < repeat; i++) { post(downType, point); post(upType, point); }
JSON.stringify({ x: px, y: py, button: button, double: repeat > 1 });
`;

export const MACOS_SCROLL_SCRIPT = `
ObjC.import('CoreGraphics');
${ENV_READER}
// OUR_EVENT_TAG = ${TAG_HEX}; kCGEventSourceUserData = 42.
const OVO_EVENT_TAG = ${OUR_EVENT_TAG};
const K_CG_EVENT_SOURCE_USER_DATA = 42; // kCGEventSourceUserData
const dx = Math.round(parseFloat(env('OVO_DELTA_X', '0')));
const dy = Math.round(parseFloat(env('OVO_DELTA_Y', '0')));
const ev = $.CGEventCreateScrollWheelEvent(null, $.kCGScrollEventUnitLine, 2, dy, dx);
$.CGEventSetIntegerValueField(ev, K_CG_EVENT_SOURCE_USER_DATA, OVO_EVENT_TAG);
$.CGEventPost($.kCGHIDEventTap, ev);
JSON.stringify({ delta_x: dx, delta_y: dy });
`;

export const MACOS_TYPE_SCRIPT = `
ObjC.import('CoreGraphics');
${ENV_READER}
// OUR_EVENT_TAG = ${TAG_HEX}; kCGEventSourceUserData = 42.
const OVO_EVENT_TAG = ${OUR_EVENT_TAG};
const K_CG_EVENT_SOURCE_USER_DATA = 42; // kCGEventSourceUserData
const text = env('OVO_TEXT', '');
for (let i = 0; i < text.length; i++) {
  const down = $.CGEventCreateKeyboardEvent(null, 0, true);
  $.CGEventKeyboardSetUnicodeString(down, 1, text.charCodeAt(i));
  $.CGEventSetIntegerValueField(down, K_CG_EVENT_SOURCE_USER_DATA, OVO_EVENT_TAG);
  $.CGEventPost($.kCGHIDEventTap, down);
  const up = $.CGEventCreateKeyboardEvent(null, 0, false);
  $.CGEventKeyboardSetUnicodeString(up, 1, text.charCodeAt(i));
  $.CGEventSetIntegerValueField(up, K_CG_EVENT_SOURCE_USER_DATA, OVO_EVENT_TAG);
  $.CGEventPost($.kCGHIDEventTap, up);
}
if (env('OVO_SUBMIT', '0') === '1') {
  const kd = $.CGEventCreateKeyboardEvent(null, 36, true);
  $.CGEventSetIntegerValueField(kd, K_CG_EVENT_SOURCE_USER_DATA, OVO_EVENT_TAG);
  $.CGEventPost($.kCGHIDEventTap, kd);
  const ku = $.CGEventCreateKeyboardEvent(null, 36, false);
  $.CGEventSetIntegerValueField(ku, K_CG_EVENT_SOURCE_USER_DATA, OVO_EVENT_TAG);
  $.CGEventPost($.kCGHIDEventTap, ku);
}
JSON.stringify({ typed: text.length, submitted: env('OVO_SUBMIT', '0') === '1' });
`;

export const MACOS_HOTKEY_SCRIPT = `
ObjC.import('CoreGraphics');
${ENV_READER}
// OUR_EVENT_TAG = ${TAG_HEX}; kCGEventSourceUserData = 42.
const OVO_EVENT_TAG = ${OUR_EVENT_TAG};
const K_CG_EVENT_SOURCE_USER_DATA = 42; // kCGEventSourceUserData
const keyCodes = {
  a:0,s:1,d:2,f:3,h:4,g:5,z:6,x:7,c:8,v:9,b:11,q:12,w:13,e:14,r:15,y:16,t:17,
  '1':18,'2':19,'3':20,'4':21,'6':22,'5':23,'=':24,'9':25,'7':26,'-':27,'8':28,'0':29,
  ']':30,o:31,u:32,'[':33,i:34,p:35,l:37,j:38,"'":39,k:40,';':41,'\\\\':42,',':43,'/':44,
  n:45,m:46,'.':47,tab:48,space:49,backspace:51,esc:53,escape:53,enter:36,return:36,delete:117,del:117
};
const flags = { ctrl: 1 << 18, control: 1 << 18, alt: 1 << 19, option: 1 << 19, shift: 1 << 17, cmd: 1 << 20, command: 1 << 20, meta: 1 << 20 };
const keys = env('OVO_KEYS', '').split(',').map(function(k) { return k.trim().toLowerCase(); }).filter(Boolean);
let flagMask = 0;
let code = 0;
for (let i = 0; i < keys.length; i++) {
  const k = keys[i];
  if (flags[k]) { flagMask |= flags[k]; continue; }
  if (keyCodes[k] !== undefined) code = keyCodes[k];
  else if (k.length === 1) code = keyCodes[k] || 0;
}
const down = $.CGEventCreateKeyboardEvent(null, code, true);
$.CGEventSetFlags(down, flagMask);
$.CGEventSetIntegerValueField(down, K_CG_EVENT_SOURCE_USER_DATA, OVO_EVENT_TAG);
$.CGEventPost($.kCGHIDEventTap, down);
const up = $.CGEventCreateKeyboardEvent(null, code, false);
$.CGEventSetFlags(up, flagMask);
$.CGEventSetIntegerValueField(up, K_CG_EVENT_SOURCE_USER_DATA, OVO_EVENT_TAG);
$.CGEventPost($.kCGHIDEventTap, up);
JSON.stringify({ keys: keys });
`;

export class MacOSDesktopAdapter implements DesktopAdapter {
  readonly platform = "darwin";

  private readonly runner: ExecRunner;
  private readonly fastPath: FastPath;

  constructor(execRunner: ExecRunner = defaultExecRunner) {
    this.runner = execRunner;
    this.fastPath = new FastPath("darwin", execRunner);
  }

  async captureScreen(
    options: ScreenCaptureOptions,
  ): Promise<DesktopAdapterResult<{ imageBase64: string; mimeType: string; width: number; height: number }>> {
    const region = options.region;
    const captured = await captureToTempFile(this.runner, "screencapture", (file) => [
      "-x",
      "-t",
      "png",
      ...(region
        ? ["-R", `${Math.round(region.x)},${Math.round(region.y)},${Math.round(region.width)},${Math.round(region.height)}`]
        : []),
      file,
    ]);
    if (!captured) return adapterUnavailable("screencapture unavailable or screen recording denied");
    return okResult(captured);
  }

  async getElements(
    options: ElementsOptions,
  ): Promise<DesktopAdapterResult<{ elements: DesktopElement[] }>> {
    const env: Record<string, string> = {
      OVO_MAX_DEPTH: String(Math.max(1, Math.min(32, Math.floor(options.max_depth ?? 8)))),
      OVO_MAX_ELEMENTS: String(Math.max(1, Math.min(5000, Math.floor(options.max_elements ?? 500)))),
    };
    const result = await this.runJxa(MACOS_ELEMENTS_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Accessibility (AXUIElement) unavailable");
    }
    const elements = parseJsonElements(result.stdout);
    if (!elements) return adapterUnavailable("Accessibility returned invalid JSON");
    return okResult({ elements: filterPasswordElements(elements) });
  }

  async click(input: ClickInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const env: Record<string, string> = {
      OVO_CLICK_X: String(input.x),
      OVO_CLICK_Y: String(input.y),
      OVO_BUTTON: input.button ?? "left",
      OVO_DOUBLE: input.double ? "1" : "0",
      OVO_MODIFIERS: (input.modifiers ?? []).join(","),
    };
    const result = await this.runJxa(MACOS_CLICK_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Quartz CGEvent click unavailable");
    }
    return okResult(parseJsonLoose<Record<string, unknown>>(result.stdout) ?? {});
  }

  async scroll(input: ScrollInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const env: Record<string, string> = {
      OVO_DELTA_X: String(input.delta_x ?? 0),
      OVO_DELTA_Y: String(input.delta_y),
    };
    const result = await this.runJxa(MACOS_SCROLL_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Quartz CGEvent scroll unavailable");
    }
    return okResult(parseJsonLoose<Record<string, unknown>>(result.stdout) ?? {});
  }

  async typeText(input: TypeInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const env: Record<string, string> = {
      OVO_TEXT: input.text,
      OVO_SUBMIT: input.submit ? "1" : "0",
    };
    const result = await this.runJxa(MACOS_TYPE_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Quartz CGEvent type unavailable");
    }
    return okResult(
      parseJsonLoose<Record<string, unknown>>(result.stdout) ?? {
        typed: input.text.length,
        submitted: Boolean(input.submit),
      },
    );
  }

  async hotkey(input: HotkeyInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    if (!Array.isArray(input.keys) || input.keys.length === 0) {
      return errorResult("adapter_unavailable", "hotkey keys must not be empty");
    }
    const env: Record<string, string> = { OVO_KEYS: input.keys.join(",") };
    const result = await this.runJxa(MACOS_HOTKEY_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Quartz CGEvent hotkey unavailable");
    }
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
    const result = await safeRun(this.runner, "osascript", [
      "-e",
      'tell application "System Events" to get name of first process whose frontmost is true',
    ]);
    if (!result || result.code !== 0) return null;
    const title = result.stdout.trim();
    return title.length > 0 ? title : null;
  }

  private runJxa(script: string, env: Record<string, string>) {
    const options: ExecFileOptions = {
      env: { ...process.env, ...env },
      timeoutMs: 20_000,
    };
    return safeRun(this.runner, "osascript", ["-l", "JavaScript", "-e", script], options);
  }
}

export { MacOSDesktopAdapter as MacOSAdapter };
