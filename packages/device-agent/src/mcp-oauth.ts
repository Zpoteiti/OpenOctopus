/**
 * Device-side Loopback OAuth 2.1 (RFC 8252) for remote MCP servers.
 *
 * Built strictly on the official `@modelcontextprotocol/sdk` auth interfaces
 * (`OAuthClientProvider`) — the SDK handles discovery, dynamic client
 * registration, PKCE and token exchange/refresh. This module only provides:
 *
 * - persistent token/client-information storage (`FileOAuthSecretStore`,
 *   `EncryptedOAuthSecretStore`; local files are 0o600 and written atomically),
 * - an ephemeral loopback callback listener on `127.0.0.1:0`, and
 * - a `DeviceOAuthClientProvider` bridging the SDK to the local store.
 *
 * Tokens and client secrets are never logged.
 */

import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { randomBytes } from "node:crypto";
import { mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

import type { OAuthClientProvider } from "@modelcontextprotocol/sdk/client/auth.js";
import type {
  OAuthClientInformationMixed,
  OAuthClientMetadata,
  OAuthTokens,
} from "@modelcontextprotocol/sdk/shared/auth.js";

import { defaultOAuthTokensPath } from "./mcp-config";

/** Stored per-server OAuth state (never projected into public server info). */
export interface PersistedOAuthEntry {
  clientInformation?: OAuthClientInformationMixed;
  tokens?: OAuthTokens;
  codeVerifier?: string;
  updatedAt?: string;
}

export interface OAuthSecretStore {
  load(): Promise<Record<string, PersistedOAuthEntry>>;
  save(data: Record<string, PersistedOAuthEntry>): Promise<void>;
}

/** Sentinel thrown when an interactive redirect is required at startup. */
export class AuthRequiredError extends Error {
  constructor(message = "MCP server requires OAuth authorization") {
    super(message);
    this.name = "AuthRequiredError";
  }
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function writeSecretFileAtomic(filePath: string, payload: string): void {
  mkdirSync(dirname(filePath), { recursive: true });
  const tempPath = `${filePath}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
  try {
    writeFileSync(tempPath, payload, { encoding: "utf-8", mode: 0o600 });
    renameSync(tempPath, filePath);
  } catch (error) {
    rmSync(tempPath, { force: true });
    throw error;
  }
}

/** Plain JSON store at `~/.openoctopus/mcp-oauth-tokens.json` (mode 0o600). */
export class FileOAuthSecretStore implements OAuthSecretStore {
  readonly filePath: string;

  constructor(filePath = defaultOAuthTokensPath()) {
    this.filePath = filePath;
  }

  async load(): Promise<Record<string, PersistedOAuthEntry>> {
    let text: string;
    try {
      text = readFileSync(this.filePath, "utf-8");
    } catch {
      return {};
    }
    if (text.trim().length === 0) return {};
    try {
      const parsed: unknown = JSON.parse(text);
      if (!isPlainObject(parsed)) return {};
      return parsed as Record<string, PersistedOAuthEntry>;
    } catch {
      return {};
    }
  }

  async save(data: Record<string, PersistedOAuthEntry>): Promise<void> {
    writeSecretFileAtomic(this.filePath, `${JSON.stringify(data, null, 2)}\n`);
  }
}

export interface OAuthEncryptionCodec {
  encrypt(plain: string): string;
  decrypt(cipher: string): string;
}

/**
 * Encrypted OAuth store for Desktop: the injected codec is backed by Electron
 * `safeStorage` (OS keyring). Falls back gracefully to `{}` when the file is
 * missing or cannot be decrypted (for example after a keyring change).
 */
export class EncryptedOAuthSecretStore implements OAuthSecretStore {
  readonly filePath: string;
  private readonly codec: OAuthEncryptionCodec;

  constructor(filePath: string, codec: OAuthEncryptionCodec) {
    this.filePath = filePath;
    this.codec = codec;
  }

  async load(): Promise<Record<string, PersistedOAuthEntry>> {
    let raw: string;
    try {
      raw = readFileSync(this.filePath, "utf-8");
    } catch {
      return {};
    }
    if (raw.trim().length === 0) return {};
    try {
      let ciphertext = raw.trim();
      try {
        const parsed: unknown = JSON.parse(raw);
        if (isPlainObject(parsed) && typeof parsed.ciphertext === "string") {
          ciphertext = parsed.ciphertext;
        } else if (typeof parsed === "string") {
          ciphertext = parsed;
        }
      } catch {
        // Raw ciphertext (legacy / non-JSON envelope) is accepted as-is.
      }
      const plain = this.codec.decrypt(ciphertext);
      const parsedPlain: unknown = JSON.parse(plain);
      if (!isPlainObject(parsedPlain)) return {};
      return parsedPlain as Record<string, PersistedOAuthEntry>;
    } catch {
      return {};
    }
  }

  async save(data: Record<string, PersistedOAuthEntry>): Promise<void> {
    const ciphertext = this.codec.encrypt(JSON.stringify(data));
    const envelope = JSON.stringify({ version: 1, ciphertext }, null, 2);
    writeSecretFileAtomic(this.filePath, `${envelope}\n`);
  }
}

function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function renderCallbackPage(title: string, message: string, ok: boolean): string {
  const accent = ok ? "#14b8a6" : "#f97316";
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${escapeHtml(title)}</title>
<style>
  html, body { height: 100%; margin: 0; }
  body {
    background: #0e1113;
    color: #e6edf3;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    display: flex;
    align-items: center;
    justify-content: center;
  }
  main {
    max-width: 520px;
    padding: 32px 36px;
    border: 1px solid #232a2f;
    border-radius: 14px;
    background: #14191c;
    box-shadow: 0 20px 60px rgba(0, 0, 0, 0.45);
  }
  h1 { margin: 0 0 12px; font-size: 20px; color: ${accent}; }
  p { margin: 0; line-height: 1.55; color: #b6c2cc; white-space: pre-wrap; word-break: break-word; }
</style>
</head>
<body>
<main>
<h1>${escapeHtml(title)}</h1>
<p>${escapeHtml(message)}</p>
</main>
</body>
</html>`;
}

interface CallbackResult {
  code: string;
  state?: string;
}

interface Waiter {
  expectedState?: string;
  resolve: (result: CallbackResult) => void;
  reject: (error: Error) => void;
  timer: ReturnType<typeof setTimeout>;
  settled: boolean;
}

/**
 * RFC 8252 ephemeral loopback redirect listener.
 *
 * Binds strictly to 127.0.0.1 port 0 and exposes the exact redirect URL that
 * must be registered with the authorization server for this flow.
 */
export class LoopbackCallbackServer {
  private readonly server: Server;
  private readonly listenPromise: Promise<void>;
  private port: number | null = null;
  private waiter: Waiter | null = null;
  private earlyResult: { result?: CallbackResult; error?: Error } | null = null;
  private closed = false;
  private closePromise: Promise<void> | null = null;

  constructor() {
    this.server = createServer((req, res) => {
      this.handleRequest(req, res);
    });
    this.listenPromise = new Promise<void>((resolve, reject) => {
      const onError = (error: Error) => reject(error);
      this.server.once("error", onError);
      this.server.listen(0, "127.0.0.1", () => {
        this.server.removeListener("error", onError);
        const address = this.server.address();
        if (address && typeof address === "object") {
          this.port = address.port;
        }
        resolve();
      });
    });
    // Avoid an unhandled rejection if the ephemeral bind fails before start().
    this.listenPromise.catch(() => undefined);
  }

  /** Resolve once the listener is bound; safe to call multiple times. */
  async start(): Promise<void> {
    await this.listenPromise;
  }

  /** Alias for `start()` (Node http.Server naming). */
  async listen(): Promise<void> {
    await this.start();
  }

  get redirectUrl(): string {
    if (this.port === null) {
      throw new Error("Loopback callback server is not listening yet; call start() first");
    }
    return `http://127.0.0.1:${this.port}/callback`;
  }

  waitForCallback(
    expectedState?: string,
    timeoutMs = 180_000,
  ): Promise<{ code: string; state?: string }> {
    const promise = this.runWaitForCallback(expectedState, timeoutMs);
    // Mark the returned promise as handled internally so a rejection that
    // lands between an HTTP response completing and a caller's `await` (or a
    // `finally { close() }` race) never surfaces as an unhandled rejection.
    promise.catch(() => undefined);
    return promise;
  }

  private async runWaitForCallback(
    expectedState?: string,
    timeoutMs = 180_000,
  ): Promise<{ code: string; state?: string }> {
    await this.start();
    if (this.closed) {
      throw new Error("Loopback callback server is closed");
    }
    if (this.earlyResult) {
      const early = this.earlyResult;
      this.earlyResult = null;
      if (early.error) throw early.error;
      if (!early.result) throw new Error("OAuth callback failed");
      if (expectedState !== undefined && early.result.state !== expectedState) {
        throw new Error("OAuth state mismatch");
      }
      return { code: early.result.code, state: early.result.state };
    }
    if (this.waiter) {
      throw new Error("Another OAuth callback is already pending");
    }

    try {
      return await new Promise<CallbackResult>((resolve, reject) => {
        const timer = setTimeout(() => {
          if (!this.waiter || this.waiter.settled) return;
          this.settleWaiter(
            undefined,
            new Error(`OAuth callback timed out after ${timeoutMs}ms`),
          );
        }, timeoutMs);
        timer.unref?.();
        this.waiter = {
          expectedState,
          resolve,
          reject,
          timer,
          settled: false,
        };
      });
    } finally {
      await this.close();
    }
  }

  async close(): Promise<void> {
    if (this.closePromise) return this.closePromise;
    this.closed = true;
    if (this.waiter && !this.waiter.settled) {
      this.settleWaiter(undefined, new Error("Loopback callback server closed"));
    }
    this.closePromise = (async () => {
      try {
        await this.listenPromise;
      } catch {
        return;
      }
      if (!this.server.listening) return;
      await new Promise<void>((resolve) => {
        this.server.close(() => resolve());
        this.server.closeAllConnections?.();
      });
    })();
    return this.closePromise;
  }

  private settleWaiter(result?: CallbackResult, error?: Error): void {
    const waiter = this.waiter;
    if (!waiter || waiter.settled) return;
    waiter.settled = true;
    clearTimeout(waiter.timer);
    this.waiter = null;
    if (error) waiter.reject(error);
    else if (result) waiter.resolve(result);
  }

  private respond(res: ServerResponse, status: number, html: string, onDone: () => void): void {
    res.statusCode = status;
    res.setHeader("Content-Type", "text/html; charset=utf-8");
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("Connection", "close");
    res.end(html, onDone);
  }

  private handleRequest(req: IncomingMessage, res: ServerResponse): void {
    if (req.method !== "GET") {
      this.respond(
        res,
        405,
        renderCallbackPage("Method not allowed", "Use GET for the OAuth callback.", false),
        () => undefined,
      );
      return;
    }
    let url: URL;
    try {
      url = new URL(req.url ?? "/", "http://127.0.0.1");
    } catch {
      this.respond(
        res,
        400,
        renderCallbackPage("Invalid request", "Malformed callback URL.", false),
        () => undefined,
      );
      return;
    }
    if (url.pathname !== "/callback") {
      this.respond(
        res,
        404,
        renderCallbackPage("Not found", "Unknown callback path.", false),
        () => undefined,
      );
      return;
    }

    const params = url.searchParams;
    const state = params.get("state") ?? undefined;

    const fail = (status: number, title: string, message: string, error: Error): void => {
      const deliver = () => {
        if (this.waiter && !this.waiter.settled) {
          this.settleWaiter(undefined, error);
        } else if (!this.waiter) {
          this.earlyResult = { error };
        }
      };
      this.respond(res, status, renderCallbackPage(title, message, false), deliver);
    };

    if (params.has("error")) {
      const errorCode = params.get("error") ?? "authorization_error";
      const description = params.get("error_description") ?? "";
      const message = description
        ? `The authorization server returned: ${errorCode} (${description})`
        : `The authorization server returned: ${errorCode}`;
      fail(
        400,
        "Authorization failed",
        message,
        new Error(`OAuth authorization error: ${errorCode}${description ? ` (${description})` : ""}`),
      );
      return;
    }

    const waiter = this.waiter;
    if (waiter && waiter.expectedState !== undefined && state !== waiter.expectedState) {
      fail(
        400,
        "Authorization failed",
        "The OAuth state parameter did not match this authorization request.",
        new Error("OAuth state mismatch"),
      );
      return;
    }

    const code = params.get("code");
    if (!code) {
      fail(
        400,
        "Authorization failed",
        "The callback did not include an authorization code.",
        new Error("OAuth callback missing authorization code"),
      );
      return;
    }

    const result: CallbackResult = { code, ...(state !== undefined ? { state } : {}) };
    const deliver = () => {
      if (this.waiter && !this.waiter.settled) {
        this.settleWaiter(result);
      } else if (!this.waiter) {
        this.earlyResult = { result };
      }
    };
    this.respond(
      res,
      200,
      renderCallbackPage(
        "Authorization complete",
        "OpenOctopus can now close this tab and continue connecting to your MCP server.",
        true,
      ),
      deliver,
    );
  }
}

export interface DeviceOAuthClientProviderOptions {
  serverKey: string;
  serverName: string;
  redirectUrl: string;
  store: OAuthSecretStore;
  openUrl?: (url: string) => void | Promise<void>;
  onAuthUrl?: (url: string) => void;
}

export class DeviceOAuthClientProvider implements OAuthClientProvider {
  private readonly serverKey: string;
  private readonly serverName: string;
  private readonly _redirectUrl: string;
  private readonly store: OAuthSecretStore;
  private readonly openUrl?: (url: string) => void | Promise<void>;
  private readonly onAuthUrl?: (url: string) => void;
  private cachedState: string | null = null;

  constructor(options: DeviceOAuthClientProviderOptions) {
    this.serverKey = options.serverKey;
    this.serverName = options.serverName;
    this._redirectUrl = options.redirectUrl;
    this.store = options.store;
    this.openUrl = options.openUrl;
    this.onAuthUrl = options.onAuthUrl;
  }

  get redirectUrl(): string {
    return this._redirectUrl;
  }

  get clientMetadata(): OAuthClientMetadata {
    return {
      redirect_uris: [this._redirectUrl],
      grant_types: ["authorization_code", "refresh_token"],
      response_types: ["code"],
      token_endpoint_auth_method: "none",
      client_name: "OpenOctopus Device Agent",
    };
  }

  async clientInformation(): Promise<OAuthClientInformationMixed | undefined> {
    const all = await this.store.load();
    return all[this.serverKey]?.clientInformation;
  }

  async saveClientInformation(clientInformation: OAuthClientInformationMixed): Promise<void> {
    await this.updateEntry((entry) => ({ ...entry, clientInformation }));
  }

  async tokens(): Promise<OAuthTokens | undefined> {
    const all = await this.store.load();
    return all[this.serverKey]?.tokens;
  }

  async saveTokens(tokens: OAuthTokens): Promise<void> {
    await this.updateEntry((entry) => ({ ...entry, tokens }));
  }

  async redirectToAuthorization(authorizationUrl: URL): Promise<void> {
    const url = authorizationUrl.toString();
    this.onAuthUrl?.(url);
    if (this.openUrl) {
      await this.openUrl(url);
    }
  }

  async saveCodeVerifier(codeVerifier: string): Promise<void> {
    await this.updateEntry((entry) => ({ ...entry, codeVerifier }));
  }

  async codeVerifier(): Promise<string> {
    const all = await this.store.load();
    const verifier = all[this.serverKey]?.codeVerifier;
    if (!verifier) {
      throw new Error(`missing PKCE code verifier for MCP server "${this.serverName}"`);
    }
    return verifier;
  }

  state(): string {
    if (!this.cachedState) {
      this.cachedState = randomBytes(24).toString("base64url");
    }
    return this.cachedState;
  }

  private async updateEntry(
    mutate: (entry: PersistedOAuthEntry) => PersistedOAuthEntry,
  ): Promise<void> {
    const all = await this.store.load();
    const current = all[this.serverKey] ?? {};
    const next: PersistedOAuthEntry = {
      ...mutate(current),
      updatedAt: new Date().toISOString(),
    };
    all[this.serverKey] = next;
    await this.store.save(all);
  }
}
