/**
 * Shared fakes for device-agent unit tests: a controllable WebSocket that
 * satisfies `WebSocketLike` (no network, no Electron).
 */

import type { WebSocketLike } from "../src/agent";

type Listener = (...args: never[]) => void;

export class FakeWebSocket implements WebSocketLike {
  readonly url: string;
  readonly sent: string[] = [];
  closed = false;

  private readonly listeners: Record<string, Listener[]> = {
    open: [],
    message: [],
    close: [],
    error: [],
  };

  constructor(url: string) {
    this.url = url;
    // Fire "open" asynchronously, exactly like a real socket handshake.
    queueMicrotask(() => {
      for (const listener of this.listeners.open) listener();
    });
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    if (this.closed) return;
    this.closed = true;
    for (const listener of this.listeners.close) listener();
  }

  on(type: "open" | "message" | "close" | "error", listener: Listener): void {
    this.listeners[type].push(listener);
  }

  // -- test helpers --------------------------------------------------------------

  receive(frame: Record<string, unknown>): void {
    const payload = JSON.stringify(frame);
    for (const listener of this.listeners.message) listener(payload as never);
  }

  frames(): Array<Record<string, unknown>> {
    return this.sent.map((raw) => JSON.parse(raw) as Record<string, unknown>);
  }

  responses(): Array<Record<string, unknown>> {
    return this.frames().filter((frame) => frame.type === "rpc.response");
  }

  heartbeats(): number {
    return this.frames().filter((frame) => frame.type === "heartbeat").length;
  }
}

export const PAIRED_FRAME = {
  type: "paired",
  device_id: "11111111-2222-3333-4444-555555555555",
  team_id: "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
  name: "test-device",
  platform: "linux-test",
  capabilities: {
    allow_exec: true,
    allow_file_write: true,
    allow_web_fetch: true,
    allow_browser: true,
  },
};