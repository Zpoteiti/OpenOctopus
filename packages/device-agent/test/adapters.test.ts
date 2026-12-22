import { writeFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import {
  LinuxDesktopAdapter,
  MacOSDesktopAdapter,
  WindowsDesktopAdapter,
  createDesktopAdapter,
  OUR_EVENT_TAG,
} from "../src/desktop";
import { MACOS_CLICK_SCRIPT, MACOS_ELEMENTS_SCRIPT } from "../src/desktop/adapters/macos";
import { WINDOWS_CLICK_SCRIPT, WINDOWS_ELEMENTS_SCRIPT } from "../src/desktop/adapters/windows";

function fakePng(width: number, height: number): Buffer {
  const buffer = Buffer.alloc(24);
  Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]).copy(buffer, 0);
  buffer.write("IHDR", 12, "ascii");
  buffer.writeUInt32BE(width, 16);
  buffer.writeUInt32BE(height, 20);
  return buffer;
}

interface Call {
  command: string;
  args: string[];
  env?: NodeJS.ProcessEnv;
}

describe("LinuxDesktopAdapter", () => {
  it("drives X11 with argv-only xdotool/import and safe capture", async () => {
    const calls: Call[] = [];
    const runner = async (command: string, args: string[], options?: { env?: NodeJS.ProcessEnv }) => {
      calls.push({ command, args, env: options?.env });
      if (command === "xdotool" && args[0] === "getdisplaygeometry") {
        return { stdout: "1920 1080\n", stderr: "", code: 0 };
      }
      if (command === "import") {
        writeFileSync(args[args.length - 1]!, fakePng(800, 600));
      }
      return { stdout: "", stderr: "", code: 0 };
    };
    const adapter = new LinuxDesktopAdapter(runner, { backend: "x11", env: {} });

    const capture = await adapter.captureScreen({});
    expect(capture.ok).toBe(true);
    expect(capture.data).toMatchObject({ mimeType: "image/png", width: 800, height: 600 });
    expect(capture.data?.imageBase64).toBe(fakePng(800, 600).toString("base64"));
    expect(calls.find((call) => call.command === "import")?.args).toEqual([
      "-window",
      "root",
      expect.stringMatching(/screen\.png$/),
    ]);

    const click = await adapter.click({ x: 500, y: 500, button: "right", double: true, modifiers: ["ctrl"] });
    expect(click.ok).toBe(true);
    expect(calls.some((call) => call.command === "xdotool" && call.args.join(" ") === "mousemove --sync 960 540")).toBe(true);
    expect(calls.some((call) => call.command === "xdotool" && call.args.join(" ") === "click --repeat 2 3")).toBe(true);
    expect(calls.some((call) => call.args.join(" ") === "keydown ctrl")).toBe(true);
    expect(calls.some((call) => call.args.join(" ") === "keyup ctrl")).toBe(true);

    const scroll = await adapter.scroll({ x: 500, y: 500, delta_y: 3 });
    expect(scroll.ok).toBe(true);
    expect(calls.some((call) => call.args.join(" ") === "click --repeat 3 5")).toBe(true);

    const typed = await adapter.typeText({ text: "hello", submit: true });
    expect(typed.ok).toBe(true);
    expect(calls.some((call) => call.command === "xdotool" && call.args[0] === "type")).toBe(true);
    expect(calls.some((call) => call.args.join(" ") === "key Return")).toBe(true);

    const hotkey = await adapter.hotkey({ keys: ["Ctrl", "Q"] });
    expect(hotkey.ok).toBe(true);
    expect(calls.some((call) => call.args.join(" ") === "key --clearmodifiers ctrl+q")).toBe(true);
  });

  it("auto-detects Hyprland and uses hyprctl/grim/ydotool/wtype", async () => {
    const calls: Call[] = [];
    const runner = async (command: string, args: string[]) => {
      calls.push({ command, args });
      if (command === "hyprctl" && args[0] === "monitors") {
        return {
          stdout: JSON.stringify([{ focused: true, width: 2560, height: 1440 }]),
          stderr: "",
          code: 0,
        };
      }
      if (command === "hyprctl" && args[0] === "activewindow") {
        return { stdout: JSON.stringify({ title: "Terminal", fullscreen: 0 }), stderr: "", code: 0 };
      }
      if (command === "grim") {
        writeFileSync(args[args.length - 1]!, fakePng(2560, 1440));
      }
      return { stdout: "", stderr: "", code: 0 };
    };
    const adapter = new LinuxDesktopAdapter(runner, { backend: "hyprland", env: {} });
    expect(await adapter.getActiveWindowTitle()).toBe("Terminal");

    const capture = await adapter.captureScreen({ region: { x: 10, y: 20, width: 300, height: 200 } });
    expect(capture.ok).toBe(true);
    expect(calls.find((call) => call.command === "grim")?.args).toEqual([
      "-g",
      "10,20 300x200",
      expect.stringMatching(/screen\.png$/),
    ]);

    const click = await adapter.click({ x: 500, y: 500 });
    expect(click.ok).toBe(true);
    expect(calls.some((call) => call.command === "ydotool" && call.args.join(" ") === "mousemove --absolute -x 1280 -y 720")).toBe(true);
    expect(calls.some((call) => call.command === "ydotool" && call.args.join(" ") === "click --repeat 1 0xC0")).toBe(true);

    const typed = await adapter.typeText({ text: "hello" });
    expect(typed.ok).toBe(true);
    expect(calls.find((call) => call.command === "wtype")?.args).toEqual(["--", "hello"]);

    const hotkey = await adapter.hotkey({ keys: ["Ctrl", "Q"] });
    expect(hotkey.ok).toBe(true);
    expect(calls.some((call) => call.command === "wtype" && call.args.join(" ") === "-M ctrl -k q -m ctrl")).toBe(true);
  });

  it("reads AT-SPI elements via python3 argv and strictly filters password fields", async () => {
    const calls: Call[] = [];
    const runner = async (command: string, args: string[]) => {
      calls.push({ command, args });
      return {
        stdout: JSON.stringify({
          elements: [
            { role: "push button", name: "OK" },
            { role: "password text", name: "Password" },
            { role: "entry", name: "Username" },
            { role: "AXSecureTextField", name: "Secret" },
            {
              role: "panel",
              name: "Login",
              children: [
                { role: "password text", name: "Nested password" },
                { role: "entry", name: "Email" },
              ],
            },
          ],
        }),
        stderr: "",
        code: 0,
      };
    };
    const adapter = new LinuxDesktopAdapter(runner, { backend: "x11", env: {} });
    const result = await adapter.getElements({ max_depth: 5, max_elements: 20 });
    expect(result.ok).toBe(true);
    const elements = result.data?.elements ?? [];
    expect(elements.map((element) => element.name)).toEqual(["OK", "Username", "Login"]);
    expect((elements[2]?.children as Array<{ name: string }>).map((child) => child.name)).toEqual([
      "Email",
    ]);
    expect(JSON.stringify(elements)).not.toContain("Password");
    expect(JSON.stringify(elements)).not.toContain("Secret");
    const pythonCall = calls.find((call) => call.command === "python3");
    expect(pythonCall?.args[0]).toBe("-c");
    expect(pythonCall?.args[1]).toContain("password text");
    expect(pythonCall?.args.slice(2)).toEqual(["5", "20"]);
  });

  it("degrades cleanly when helpers or display servers are missing", async () => {
    const failingRunner = async () => ({ stdout: "", stderr: "missing", code: 127 });
    const adapter = new LinuxDesktopAdapter(failingRunner, { backend: "x11", env: {} });
    expect(await adapter.captureScreen({})).toMatchObject({
      ok: false,
      error: "adapter_unavailable",
    });
    expect(await adapter.getElements({})).toMatchObject({
      ok: false,
      error: "adapter_unavailable",
    });
    expect(await adapter.getActiveWindowTitle()).toBeNull();
  });
});

describe("WindowsDesktopAdapter", () => {
  it("captures via CopyFromScreen and tags SendInput with OUR_EVENT_TAG", async () => {
    const calls: Call[] = [];
    const png = fakePng(1024, 768);
    const runner = async (command: string, args: string[], options?: { env?: NodeJS.ProcessEnv }) => {
      calls.push({ command, args, env: options?.env });
      const script = args[args.length - 1] ?? "";
      if (script.includes("CopyFromScreen")) {
        return {
          stdout: JSON.stringify({
            imageBase64: png.toString("base64"),
            width: 1024,
            height: 768,
          }),
          stderr: "",
          code: 0,
        };
      }
      return { stdout: JSON.stringify({ x: 100, y: 200 }), stderr: "", code: 0 };
    };
    const adapter = new WindowsDesktopAdapter(runner);

    const capture = await adapter.captureScreen({
      region: { x: 5, y: 6, width: 300, height: 200 },
    });
    expect(capture.ok).toBe(true);
    expect(capture.data?.imageBase64).toBe(png.toString("base64"));
    const captureCall = calls[0]!;
    expect(captureCall.command).toBe("powershell.exe");
    expect(captureCall.args.join("\n")).toContain("CopyFromScreen");
    expect(captureCall.env?.OVO_REGION_X).toBe("5");
    expect(captureCall.env?.OVO_REGION_W).toBe("300");

    const click = await adapter.click({
      x: 100,
      y: 200,
      button: "right",
      double: true,
      modifiers: ["ctrl", "shift"],
    });
    expect(click.ok).toBe(true);
    const clickCall = calls[1]!;
    const clickScript = clickCall.args[clickCall.args.length - 1]!;
    expect(clickScript).toContain("SendInput");
    expect(clickScript).toContain("dwExtraInfo");
    expect(clickScript.toUpperCase()).toContain(`0X${OUR_EVENT_TAG.toString(16).toUpperCase()}`);
    expect(clickCall.env).toMatchObject({
      OVO_CLICK_X: "100",
      OVO_CLICK_Y: "200",
      OVO_BUTTON: "right",
      OVO_DOUBLE: "1",
      OVO_MODIFIERS: "ctrl,shift",
    });

    const hotkey = await adapter.hotkey({ keys: ["Ctrl", "Q"] });
    expect(hotkey.ok).toBe(true);
    const hotkeyScript = calls[2]!.args[calls[2]!.args.length - 1]!;
    expect(hotkeyScript).toContain("dwExtraInfo");
    expect(hotkeyScript.toUpperCase()).toContain(`0X${OUR_EVENT_TAG.toString(16).toUpperCase()}`);
  });

  it("filters UIAutomation elements where IsPassword == true", async () => {
    const calls: Call[] = [];
    const runner = async (command: string, args: string[]) => {
      calls.push({ command, args });
      return {
        stdout: JSON.stringify({
          elements: [
            { role: "ControlType.Edit", name: "Password", isPassword: true },
            { role: "ControlType.Button", name: "Sign in", isPassword: false },
            { role: "ControlType.Edit", name: "Username", isPassword: false },
          ],
        }),
        stderr: "",
        code: 0,
      };
    };
    const adapter = new WindowsDesktopAdapter(runner);
    const result = await adapter.getElements({ max_depth: 4, max_elements: 100 });
    expect(result.ok).toBe(true);
    expect(result.data?.elements.map((element) => element.name)).toEqual(["Sign in", "Username"]);
    const script = calls[0]!.args[calls[0]!.args.length - 1]!;
    expect(script).toContain("IsPassword");
    expect(script).toContain("IsPassword == true");
    expect(WINDOWS_ELEMENTS_SCRIPT).toContain("IsPassword == true");
    expect(WINDOWS_CLICK_SCRIPT).toContain("dwExtraInfo");
  });
});

describe("MacOSDesktopAdapter", () => {
  it("uses screencapture and tags Quartz CGEvent with OUR_EVENT_TAG", async () => {
    const calls: Call[] = [];
    const runner = async (command: string, args: string[], options?: { env?: NodeJS.ProcessEnv }) => {
      calls.push({ command, args, env: options?.env });
      if (command === "screencapture") {
        writeFileSync(args[args.length - 1]!, fakePng(1440, 900));
        return { stdout: "", stderr: "", code: 0 };
      }
      return { stdout: JSON.stringify({ x: 720, y: 450 }), stderr: "", code: 0 };
    };
    const adapter = new MacOSDesktopAdapter(runner);

    const capture = await adapter.captureScreen({});
    expect(capture.ok).toBe(true);
    expect(capture.data).toMatchObject({ mimeType: "image/png", width: 1440, height: 900 });
    expect(calls[0]?.command).toBe("screencapture");
    expect(calls[0]?.args.slice(0, 4)).toEqual(["-x", "-t", "png", expect.stringMatching(/screen\.png$/)]);

    const click = await adapter.click({ x: 500, y: 500, button: "left" });
    expect(click.ok).toBe(true);
    const clickCall = calls[1]!;
    expect(clickCall.command).toBe("osascript");
    expect(clickCall.args.slice(0, 3)).toEqual(["-l", "JavaScript", "-e"]);
    const clickScript = clickCall.args[3]!;
    expect(clickScript).toContain("CGEventCreateMouseEvent");
    expect(clickScript).toContain("kCGEventSourceUserData");
    expect(clickScript).toContain("CGEventPost");
    expect(clickScript.toUpperCase()).toContain(`0X${OUR_EVENT_TAG.toString(16).toUpperCase()}`);
    expect(clickCall.env).toMatchObject({ OVO_CLICK_X: "500", OVO_CLICK_Y: "500" });

    await adapter.typeText({ text: "hi", submit: true });
    const typeScript = calls[2]!.args[3]!;
    expect(typeScript).toContain("CGEventKeyboardSetUnicodeString");
    expect(typeScript).toContain("kCGEventSourceUserData");
    expect(calls[2]?.env).toMatchObject({ OVO_TEXT: "hi", OVO_SUBMIT: "1" });
    expect(MACOS_CLICK_SCRIPT).toContain("kCGEventSourceUserData");
  });

  it("filters AXSecureTextField from the Accessibility tree", async () => {
    const calls: Call[] = [];
    const runner = async (command: string, args: string[], options?: { env?: NodeJS.ProcessEnv }) => {
      calls.push({ command, args, env: options?.env });
      return {
        stdout: JSON.stringify({
          elements: [
            { role: "AXSecureTextField", name: "Password" },
            { role: "AXButton", name: "OK" },
            { role: "AXTextField", name: "Search" },
          ],
        }),
        stderr: "",
        code: 0,
      };
    };
    const adapter = new MacOSDesktopAdapter(runner);
    const result = await adapter.getElements({ max_depth: 6, max_elements: 50 });
    expect(result.ok).toBe(true);
    expect(result.data?.elements.map((element) => element.name)).toEqual(["OK", "Search"]);
    const script = calls[0]!.args[3]!;
    expect(script).toContain("AXUIElement");
    expect(script).toContain("AXSecureTextField");
    expect(calls[0]?.env).toMatchObject({ OVO_MAX_DEPTH: "6", OVO_MAX_ELEMENTS: "50" });
    expect(MACOS_ELEMENTS_SCRIPT).toContain("AXSecureTextField");
  });
});

describe("createDesktopAdapter", () => {
  it("creates platform adapters and a clean unavailable fallback", async () => {
    expect(createDesktopAdapter("linux").platform).toBe("linux");
    expect(createDesktopAdapter("win32").platform).toBe("win32");
    expect(createDesktopAdapter("darwin").platform).toBe("darwin");

    const unknown = createDesktopAdapter("plan9");
    expect(unknown.platform).toBe("plan9");
    expect(await unknown.captureScreen({})).toMatchObject({
      ok: false,
      error: "adapter_unavailable",
    });
    expect(await unknown.getElements({})).toMatchObject({
      ok: false,
      error: "adapter_unavailable",
    });
    expect(await unknown.click({ x: 1, y: 2 })).toMatchObject({
      ok: false,
      error: "adapter_unavailable",
    });
    expect(await unknown.getActiveWindowTitle()).toBeNull();
  });
});
