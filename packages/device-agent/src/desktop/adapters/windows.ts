/**
 * Windows desktop adapter — PowerShell + inline C# Win32 helpers.
 *
 * Input events are synthesized with `SendInput` and tagged with
 * `dwExtraInfo = OUR_EVENT_TAG` (0x534b5944). Screen capture uses
 * `Graphics.CopyFromScreen`; the accessibility tree uses UIAutomation and
 * drops every element where `IsPassword == true`. All parameters travel via
 * environment variables (argv-only execFile, zero shell interpolation).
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
  errorResult,
  filterPasswordElements,
  okResult,
  parseJsonElements,
  parseJsonLoose,
  safeRun,
} from "./common";

const TAG_HEX = `0x${OUR_EVENT_TAG.toString(16).toUpperCase()}`;

export const WINDOWS_INPUT_CS = `
using System;
using System.Runtime.InteropServices;
public static class OvoInput {
  // OUR_EVENT_TAG = ${TAG_HEX} (${OUR_EVENT_TAG}) — identifies OVO synthesized input.
  public const ulong OvoEventTag = ${TAG_HEX};
  [StructLayout(LayoutKind.Sequential)] public struct MOUSEINPUT {
    public int dx; public int dy; public uint mouseData; public uint dwFlags; public uint time; public UIntPtr dwExtraInfo;
  }
  [StructLayout(LayoutKind.Sequential)] public struct KEYBDINPUT {
    public ushort wVk; public ushort wScan; public uint dwFlags; public uint time; public UIntPtr dwExtraInfo;
  }
  [StructLayout(LayoutKind.Explicit)] public struct INPUTUNION {
    [FieldOffset(0)] public MOUSEINPUT mi;
    [FieldOffset(0)] public KEYBDINPUT ki;
  }
  [StructLayout(LayoutKind.Sequential)] public struct INPUT {
    public uint type; public INPUTUNION u;
  }
  [DllImport("user32.dll", SetLastError=true)] static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);
  [DllImport("user32.dll")] static extern bool SetCursorPos(int X, int Y);
  [DllImport("user32.dll")] static extern int GetSystemMetrics(int nIndex);

  public static void Mouse(uint flags, uint data) {
    INPUT input = new INPUT();
    input.type = 0;
    input.u.mi.dx = 0; input.u.mi.dy = 0;
    input.u.mi.mouseData = data;
    input.u.mi.dwFlags = flags;
    input.u.mi.time = 0;
    input.u.mi.dwExtraInfo = (UIntPtr)OvoEventTag;
    SendInput(1, new INPUT[] { input }, Marshal.SizeOf(typeof(INPUT)));
  }
  public static void Move(int x, int y) { SetCursorPos(x, y); }
  public static int ScreenWidth() { return GetSystemMetrics(0); }
  public static int ScreenHeight() { return GetSystemMetrics(1); }
  public static void Key(ushort vk, bool down) {
    INPUT input = new INPUT();
    input.type = 1;
    input.u.ki.wVk = vk;
    input.u.ki.wScan = 0;
    input.u.ki.dwFlags = down ? 0u : 2u;
    input.u.ki.time = 0;
    input.u.ki.dwExtraInfo = (UIntPtr)OvoEventTag;
    SendInput(1, new INPUT[] { input }, Marshal.SizeOf(typeof(INPUT)));
  }
  public static void Unicode(char ch) {
    INPUT down = new INPUT(); down.type = 1;
    down.u.ki.wVk = 0; down.u.ki.wScan = ch; down.u.ki.dwFlags = 4u; down.u.ki.time = 0;
    down.u.ki.dwExtraInfo = (UIntPtr)OvoEventTag;
    INPUT up = down; up.u.ki.dwFlags = 4u | 2u;
    SendInput(2, new INPUT[] { down, up }, Marshal.SizeOf(typeof(INPUT)));
  }
}
`;

export const WINDOWS_CAPTURE_SCRIPT = `
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class OvoScreen {
  [DllImport("user32.dll")] public static extern int GetSystemMetrics(int nIndex);
}
'@
$x = 0; $y = 0
$w = [OvoScreen]::GetSystemMetrics(0)
$h = [OvoScreen]::GetSystemMetrics(1)
if ($env:OVO_REGION_W) {
  $x = [int]$env:OVO_REGION_X; $y = [int]$env:OVO_REGION_Y
  $w = [int]$env:OVO_REGION_W; $h = [int]$env:OVO_REGION_H
}
$bmp = New-Object System.Drawing.Bitmap($w, $h)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($x, $y, 0, 0, $bmp.Size)
$ms = New-Object System.IO.MemoryStream
$bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
$b64 = [Convert]::ToBase64String($ms.ToArray())
Write-Output (@{ imageBase64 = $b64; width = $w; height = $h } | ConvertTo-Json -Compress)
`;

export const WINDOWS_CLICK_SCRIPT = `
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
${WINDOWS_INPUT_CS}
'@
$sw = [OvoInput]::ScreenWidth(); $sh = [OvoInput]::ScreenHeight()
$px = [int][Math]::Round(([double]$env:OVO_CLICK_X / 1000.0) * $sw)
$py = [int][Math]::Round(([double]$env:OVO_CLICK_Y / 1000.0) * $sh)
[OvoInput]::Move($px, $py)
$downFlag = 0x0002; $upFlag = 0x0004
switch ($env:OVO_BUTTON) {
  'right' { $downFlag = 0x0008; $upFlag = 0x0010 }
  'middle' { $downFlag = 0x0020; $upFlag = 0x0040 }
}
$mods = @{}
if ($env:OVO_MODIFIERS) { $env:OVO_MODIFIERS.Split(',') | ForEach-Object { if ($_) { $mods[$_.Trim().ToLower()] = $true } } }
$vk = @{ ctrl = 0x11; shift = 0x10; alt = 0x12; cmd = 0x5B; meta = 0x5B; super = 0x5B; win = 0x5B }
foreach ($m in @('ctrl','shift','alt','cmd')) { if ($mods.ContainsKey($m)) { [OvoInput]::Key([uint16]$vk[$m], $true) } }
$repeat = 1; if ($env:OVO_DOUBLE -eq '1') { $repeat = 2 }
for ($i = 0; $i -lt $repeat; $i++) {
  [OvoInput]::Mouse([uint32]$downFlag, 0)
  [OvoInput]::Mouse([uint32]$upFlag, 0)
}
foreach ($m in @('cmd','alt','shift','ctrl')) { if ($mods.ContainsKey($m)) { [OvoInput]::Key([uint16]$vk[$m], $false) } }
Write-Output (@{ x = $px; y = $py; button = $env:OVO_BUTTON; double = ($repeat -gt 1) } | ConvertTo-Json -Compress)
`;

export const WINDOWS_SCROLL_SCRIPT = `
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
${WINDOWS_INPUT_CS}
'@
$sw = [OvoInput]::ScreenWidth(); $sh = [OvoInput]::ScreenHeight()
$px = [int][Math]::Round(([double]$env:OVO_CLICK_X / 1000.0) * $sw)
$py = [int][Math]::Round(([double]$env:OVO_CLICK_Y / 1000.0) * $sh)
[OvoInput]::Move($px, $py)
$dy = [int][Math]::Round([double]$env:OVO_DELTA_Y)
$dx = [int][Math]::Round([double]$env:OVO_DELTA_X)
if ($dy -ne 0) { [OvoInput]::Mouse(0x0800, [uint32]($dy * 120)) }
if ($dx -ne 0) { [OvoInput]::Mouse(0x01000, [uint32]($dx * 120)) }
Write-Output (@{ x = $px; y = $py; delta_x = $dx; delta_y = $dy } | ConvertTo-Json -Compress)
`;

export const WINDOWS_TYPE_SCRIPT = `
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
${WINDOWS_INPUT_CS}
'@
$text = $env:OVO_TEXT
foreach ($ch in $text.ToCharArray()) { [OvoInput]::Unicode($ch) }
if ($env:OVO_SUBMIT -eq '1') { [OvoInput]::Key(0x0D, $true); [OvoInput]::Key(0x0D, $false) }
Write-Output (@{ typed = $text.Length; submitted = ($env:OVO_SUBMIT -eq '1') } | ConvertTo-Json -Compress)
`;

export const WINDOWS_HOTKEY_SCRIPT = `
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
${WINDOWS_INPUT_CS}
'@
$keys = $env:OVO_KEYS.Split(',') | ForEach-Object { $_.Trim().ToLower() } | Where-Object { $_ }
$vk = @{
  ctrl = 0x11; control = 0x11; shift = 0x10; alt = 0x12; option = 0x12;
  cmd = 0x5B; command = 0x5B; meta = 0x5B; super = 0x5B; win = 0x5B;
  enter = 0x0D; return = 0x0D; esc = 0x1B; escape = 0x1B; tab = 0x09; space = 0x20;
  delete = 0x2E; del = 0x2E; backspace = 0x08;
  f1 = 0x70; f2 = 0x71; f3 = 0x72; f4 = 0x73; f5 = 0x74; f6 = 0x75;
  f7 = 0x76; f8 = 0x77; f9 = 0x78; f10 = 0x79; f11 = 0x7A; f12 = 0x7B
}
$codes = @()
foreach ($k in $keys) {
  if ($vk.ContainsKey($k)) { $codes += [uint16]$vk[$k] }
  elseif ($k.Length -eq 1) { $codes += [uint16][char]::ToUpper($k[0]) }
}
foreach ($code in $codes) { [OvoInput]::Key($code, $true) }
foreach ($code in ($codes | Select-Object -Reverse)) { [OvoInput]::Key($code, $false) }
Write-Output (@{ keys = $env:OVO_KEYS } | ConvertTo-Json -Compress)
`;

export const WINDOWS_ELEMENTS_SCRIPT = `
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$maxDepth = 8; if ($env:OVO_MAX_DEPTH) { $maxDepth = [int]$env:OVO_MAX_DEPTH }
$maxElements = 500; if ($env:OVO_MAX_ELEMENTS) { $maxElements = [int]$env:OVO_MAX_ELEMENTS }
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$out = New-Object System.Collections.ArrayList
function Walk($el, $depth) {
  if ($depth -gt $maxDepth -or $out.Count -ge $maxElements) { return }
  try {
    $info = $el.Current
    # Skip when IsPassword == true (secure password fields are never exposed).
    if ($info.IsPassword -eq $true) { return }
    $role = $info.ControlType.ProgrammaticName
    if ($role -match 'Password') { return }
    $rect = $info.BoundingRectangle
    [void]$out.Add(@{
      role = $role; name = $info.Name; isPassword = $info.IsPassword;
      x = [int]$rect.X; y = [int]$rect.Y; width = [int]$rect.Width; height = [int]$rect.Height
    })
    $child = $walker.GetFirstChild($el)
    while ($child -ne $null) { Walk $child ($depth + 1); $child = $walker.GetNextSibling($child) }
  } catch { }
}
Walk ([System.Windows.Automation.AutomationElement]::RootElement) 0
Write-Output (@{ elements = $out } | ConvertTo-Json -Depth 6 -Compress)
`;

export const WINDOWS_ACTIVE_WINDOW_SCRIPT = `
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class OvoFg {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr hWnd, StringBuilder text, int count);
}
'@
$h = [OvoFg]::GetForegroundWindow()
$sb = New-Object System.Text.StringBuilder 512
[void][OvoFg]::GetWindowText($h, $sb, 512)
Write-Output $sb.ToString()
`;

export class WindowsDesktopAdapter implements DesktopAdapter {
  readonly platform = "win32";

  private readonly runner: ExecRunner;
  private readonly fastPath: FastPath;

  constructor(execRunner: ExecRunner = defaultExecRunner) {
    this.runner = execRunner;
    this.fastPath = new FastPath("win32", execRunner);
  }

  async captureScreen(
    options: ScreenCaptureOptions,
  ): Promise<DesktopAdapterResult<{ imageBase64: string; mimeType: string; width: number; height: number }>> {
    const env: Record<string, string> = {};
    if (options.region) {
      env.OVO_REGION_X = String(Math.round(options.region.x));
      env.OVO_REGION_Y = String(Math.round(options.region.y));
      env.OVO_REGION_W = String(Math.round(options.region.width));
      env.OVO_REGION_H = String(Math.round(options.region.height));
    }
    const result = await this.runPowerShell(WINDOWS_CAPTURE_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "PowerShell screen capture unavailable");
    }
    const parsed = parseJsonLoose<{
      imageBase64?: string;
      width?: number;
      height?: number;
    }>(result.stdout);
    if (!parsed?.imageBase64) return adapterUnavailable("screen capture returned no image");
    return okResult({
      imageBase64: parsed.imageBase64,
      mimeType: "image/png",
      width: Number(parsed.width ?? 0),
      height: Number(parsed.height ?? 0),
    });
  }

  async getElements(
    options: ElementsOptions,
  ): Promise<DesktopAdapterResult<{ elements: DesktopElement[] }>> {
    const env: Record<string, string> = {
      OVO_MAX_DEPTH: String(Math.max(1, Math.min(32, Math.floor(options.max_depth ?? 8)))),
      OVO_MAX_ELEMENTS: String(Math.max(1, Math.min(5000, Math.floor(options.max_elements ?? 500)))),
    };
    const result = await this.runPowerShell(WINDOWS_ELEMENTS_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "UIAutomation unavailable");
    }
    const elements = parseJsonElements(result.stdout) ?? [];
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
    const result = await this.runPowerShell(WINDOWS_CLICK_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Win32 SendInput click unavailable");
    }
    return okResult(parseJsonLoose<Record<string, unknown>>(result.stdout) ?? {});
  }

  async scroll(input: ScrollInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const env: Record<string, string> = {
      OVO_CLICK_X: String(input.x),
      OVO_CLICK_Y: String(input.y),
      OVO_DELTA_X: String(input.delta_x ?? 0),
      OVO_DELTA_Y: String(input.delta_y),
    };
    const result = await this.runPowerShell(WINDOWS_SCROLL_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Win32 SendInput scroll unavailable");
    }
    return okResult(parseJsonLoose<Record<string, unknown>>(result.stdout) ?? {});
  }

  async typeText(input: TypeInput): Promise<DesktopAdapterResult<Record<string, unknown>>> {
    const env: Record<string, string> = {
      OVO_TEXT: input.text,
      OVO_SUBMIT: input.submit ? "1" : "0",
    };
    const result = await this.runPowerShell(WINDOWS_TYPE_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Win32 SendInput type unavailable");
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
    const result = await this.runPowerShell(WINDOWS_HOTKEY_SCRIPT, env);
    if (!result || result.code !== 0) {
      return adapterUnavailable(result?.stderr.trim() || "Win32 SendInput hotkey unavailable");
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
    const result = await this.runPowerShell(WINDOWS_ACTIVE_WINDOW_SCRIPT, {});
    if (!result || result.code !== 0) return null;
    const title = result.stdout.trim();
    return title.length > 0 ? title : null;
  }

  private runPowerShell(script: string, env: Record<string, string>) {
    const options: ExecFileOptions = {
      env: { ...process.env, ...env },
      timeoutMs: 20_000,
    };
    return safeRun(
      this.runner,
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
      options,
    );
  }
}

export { WindowsDesktopAdapter as WindowsAdapter };
