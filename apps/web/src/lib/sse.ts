/**
 * Zero-polling SSE client for the NATS-backed session event stream.
 *
 * EventSource cannot carry an Authorization header, so we stream the response
 * body with `fetch` instead — same wire format (`data: {...}\n\n` frames),
 * bearer auth, and exponential-backoff reconnect on transport failure.
 */

import { sseHeaders } from "./api";
import type { SessionEvent } from "./types";

export interface SseClientOptions {
  url: string;
  onEvent: (event: SessionEvent) => void;
  /** Invoked when the stream drops; the client reconnects automatically. */
  onDrop?: (error: unknown) => void;
  /** Invoked once the stream is (re-)established. */
  onOpen?: () => void;
}

export class SseClient {
  private readonly options: SseClientOptions;
  private controller: AbortController | null = null;
  private closed = false;
  private reconnectAttempt = 0;

  constructor(options: SseClientOptions) {
    this.options = options;
  }

  async start(): Promise<void> {
    this.closed = false;
    await this._run();
  }

  close(): void {
    this.closed = true;
    this.controller?.abort();
    this.controller = null;
  }

  private async _run(): Promise<void> {
    while (!this.closed) {
      this.controller = new AbortController();
      try {
        const response = await fetch(this.options.url, {
          headers: sseHeaders(),
          signal: this.controller.signal,
        });
        if (response.status === 401 || response.status === 403 || response.status === 404) {
          this.closed = true;
          this.options.onDrop?.(new Error(`SSE fatal status (${response.status})`));
          return;
        }
        if (!response.ok || !response.body) {
          throw new Error(`SSE connect failed (${response.status})`);
        }
        this.reconnectAttempt = 0;
        this.options.onOpen?.();
        await this._consume(response.body);
        // Stream ended server-side: fall through to reconnect.
        if (this.closed) return;
      } catch (error) {
        if (this.closed) return;
        this.options.onDrop?.(error);
      }
      if (this.closed) return;
      // Exponential backoff: 0.5s, 1s, 2s, 4s … capped at 10s.
      const delayMs = Math.min(500 * 2 ** this.reconnectAttempt, 10_000);
      this.reconnectAttempt += 1;
      await new Promise<void>((resolve) => {
        const timer = setTimeout(resolve, delayMs);
        this.controller?.signal.addEventListener(
          "abort",
          () => {
            clearTimeout(timer);
            resolve();
          },
          { once: true },
        );
      });
    }
  }

  private async _consume(body: ReadableStream<Uint8Array>): Promise<void> {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    try {
      while (!this.closed) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        // Normalize CRLF and cap buffer; SSE frames are separated by a blank line.
        buffer = buffer.replace(/\r\n/g, "\n");
        let boundary = buffer.indexOf("\n\n");
        while (boundary !== -1) {
          const frame = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          const dataLines = frame
            .split("\n")
            .filter((line) => line.startsWith("data:"))
            .map((line) => line.slice(5).trimStart());
          if (dataLines.length > 0) {
            try {
              this.options.onEvent(JSON.parse(dataLines.join("\n")) as SessionEvent);
            } catch {
              // Malformed frame: skip without killing the stream.
            }
          }
          boundary = buffer.indexOf("\n\n");
        }
      }
    } finally {
      reader.releaseLock();
    }
  }
}