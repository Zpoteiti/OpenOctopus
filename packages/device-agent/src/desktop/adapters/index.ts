/**
 * OS adapter factory. Unknown platforms degrade cleanly to
 * `{ ok: false, error: "adapter_unavailable", reason }` — never throw.
 */

import {
  type DesktopAdapter,
  type DesktopAdapterResult,
  type DesktopElement,
  type ExecRunner,
  type ClickInput,
  type ElementsOptions,
  type FastActionInput,
  type HotkeyInput,
  type ScrollInput,
  type ScreenCaptureOptions,
  type TypeInput,
  defaultExecRunner,
} from "../types";
import { adapterUnavailable } from "./common";
import { LinuxDesktopAdapter, type LinuxAdapterOptions, type LinuxBackend } from "./linux";
import { MacOSDesktopAdapter } from "./macos";
import { WindowsDesktopAdapter } from "./windows";

export {
  LinuxDesktopAdapter,
  LinuxDesktopAdapter as LinuxAdapter,
  LINUX_ATSPI_SCRIPT,
  type LinuxAdapterOptions,
  type LinuxBackend,
} from "./linux";
export { WindowsDesktopAdapter, WindowsDesktopAdapter as WindowsAdapter } from "./windows";
export { MacOSDesktopAdapter, MacOSDesktopAdapter as MacOSAdapter } from "./macos";

export class UnavailableDesktopAdapter implements DesktopAdapter {
  readonly platform: string;
  private readonly reason: string;

  constructor(platform: string, reason = `desktop adapter unavailable for platform '${platform}'`) {
    this.platform = platform;
    this.reason = reason;
  }

  async captureScreen(
    _options: ScreenCaptureOptions,
  ): Promise<DesktopAdapterResult<never>> {
    return adapterUnavailable(this.reason);
  }

  async getElements(
    _options: ElementsOptions,
  ): Promise<DesktopAdapterResult<{ elements: DesktopElement[] }>> {
    return adapterUnavailable(this.reason);
  }

  async click(_input: ClickInput): Promise<DesktopAdapterResult<never>> {
    return adapterUnavailable(this.reason);
  }

  async scroll(_input: ScrollInput): Promise<DesktopAdapterResult<never>> {
    return adapterUnavailable(this.reason);
  }

  async typeText(_input: TypeInput): Promise<DesktopAdapterResult<never>> {
    return adapterUnavailable(this.reason);
  }

  async hotkey(_input: HotkeyInput): Promise<DesktopAdapterResult<never>> {
    return adapterUnavailable(this.reason);
  }

  async fastAction(_input: FastActionInput): Promise<DesktopAdapterResult<never>> {
    return adapterUnavailable(this.reason);
  }

  async getActiveWindowTitle(): Promise<string | null> {
    return null;
  }
}

export function createDesktopAdapter(
  platform: string = process.platform,
  execRunner: ExecRunner = defaultExecRunner,
): DesktopAdapter {
  if (platform === "linux") return new LinuxDesktopAdapter(execRunner);
  if (platform === "win32") return new WindowsDesktopAdapter(execRunner);
  if (platform === "darwin") return new MacOSDesktopAdapter(execRunner);
  return new UnavailableDesktopAdapter(platform);
}
