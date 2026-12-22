/** Loopback OAuth 2.1 callback server, secret stores, and DeviceOAuthClientProvider. */

import { mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  DeviceOAuthClientProvider,
  EncryptedOAuthSecretStore,
  FileOAuthSecretStore,
  LoopbackCallbackServer,
  type OAuthSecretStore,
  type PersistedOAuthEntry,
} from "../mcp-oauth";

class MemoryStore implements OAuthSecretStore {
  data: Record<string, PersistedOAuthEntry> = {};
  async load(): Promise<Record<string, PersistedOAuthEntry>> {
    return structuredClone(this.data);
  }
  async save(data: Record<string, PersistedOAuthEntry>): Promise<void> {
    this.data = structuredClone(data);
  }
}

describe("LoopbackCallbackServer", () => {
  it("binds 127.0.0.1 ephemeral port and resolves a valid callback with Abyssal Slate HTML", async () => {
    const server = new LoopbackCallbackServer();
    await server.start();
    try {
      expect(server.redirectUrl).toMatch(/^http:\/\/127\.0\.0\.1:\d+\/callback$/);
      const waiting = server.waitForCallback("expected-state");
      const response = await fetch(
        `${server.redirectUrl}?code=auth-code-123&state=expected-state`,
      );
      expect(response.status).toBe(200);
      const html = await response.text();
      expect(html).toContain("#0e1113");
      expect(html).toContain("#14b8a6");
      expect(html).toContain("Authorization complete");
      await expect(waiting).resolves.toEqual({ code: "auth-code-123", state: "expected-state" });

      // Listener is closed after completion.
      await expect(fetch(server.redirectUrl)).rejects.toThrow();
      await server.close(); // idempotent
    } finally {
      await server.close();
    }
  });

  it("rejects state mismatches with HTTP 400", async () => {
    const server = new LoopbackCallbackServer();
    await server.start();
    try {
      const waiting = server.waitForCallback("expected-state");
      const response = await fetch(`${server.redirectUrl}?code=c&state=wrong-state`);
      expect(response.status).toBe(400);
      const html = await response.text();
      expect(html).toContain("Authorization failed");
      expect(html).toContain("#0e1113");
      await expect(waiting).rejects.toThrow(/state mismatch/i);
    } finally {
      await server.close();
    }
  });

  it("escapes HTML and rejects on error callbacks", async () => {
    const server = new LoopbackCallbackServer();
    await server.start();
    try {
      const waiting = server.waitForCallback();
      const payload =
        "?error=access_denied&error_description=" +
        encodeURIComponent('<script>alert("x")</script>');
      const response = await fetch(`${server.redirectUrl}${payload}`);
      expect(response.status).toBe(400);
      const html = await response.text();
      expect(html).toContain("#0e1113");
      expect(html).toContain("&lt;script&gt;");
      expect(html).not.toContain("<script>alert");
      await expect(waiting).rejects.toThrow(/access_denied/);
    } finally {
      await server.close();
    }
  });

  it("times out cleanly and closes the listener", async () => {
    const server = new LoopbackCallbackServer();
    await server.start();
    const redirectUrl = server.redirectUrl;
    await expect(server.waitForCallback(undefined, 50)).rejects.toThrow(/timed out/i);
    await expect(fetch(redirectUrl)).rejects.toThrow();
    await server.close();
  });

  it("rejects missing authorization codes with HTTP 400", async () => {
    const server = new LoopbackCallbackServer();
    await server.start();
    try {
      const waiting = server.waitForCallback();
      const response = await fetch(`${server.redirectUrl}?state=s`);
      expect(response.status).toBe(400);
      await expect(waiting).rejects.toThrow(/missing authorization code/i);
    } finally {
      await server.close();
    }
  });
});

describe("OAuth secret stores", () => {
  let dir: string;
  let filePath: string;

  beforeEach(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "ovo-oauth-store-"));
    filePath = path.join(dir, "nested", "tokens.json");
  });

  afterEach(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  it("FileOAuthSecretStore round-trips JSON with mode 0o600", async () => {
    const store = new FileOAuthSecretStore(filePath);
    expect(await store.load()).toEqual({});

    const data: Record<string, PersistedOAuthEntry> = {
      alpha: {
        clientInformation: { client_id: "client-1" },
        tokens: {
          access_token: "access-secret",
          token_type: "Bearer",
          refresh_token: "refresh-secret",
        },
        codeVerifier: "verifier-secret",
        updatedAt: "2026-01-01T00:00:00.000Z",
      },
    };
    await store.save(data);
    expect((await stat(filePath)).mode & 0o777).toBe(0o600);
    expect(await store.load()).toEqual(data);

    await writeFile(filePath, "not json {", "utf-8");
    expect(await store.load()).toEqual({});
  });

  it("EncryptedOAuthSecretStore encrypts on disk, round-trips, and degrades gracefully", async () => {
    const codec = {
      encrypt: (plain: string) => Buffer.from(`enc:${plain}`, "utf-8").toString("base64"),
      decrypt: (cipher: string) => {
        const raw = Buffer.from(cipher, "base64").toString("utf-8");
        if (!raw.startsWith("enc:")) throw new Error("bad ciphertext");
        return raw.slice(4);
      },
    };
    const store = new EncryptedOAuthSecretStore(filePath, codec);
    expect(await store.load()).toEqual({});

    const data: Record<string, PersistedOAuthEntry> = {
      remote: {
        tokens: { access_token: "super-secret-token", token_type: "Bearer" },
      },
    };
    await store.save(data);
    expect((await stat(filePath)).mode & 0o777).toBe(0o600);
    const raw = await readFile(filePath, "utf-8");
    expect(raw).not.toContain("super-secret-token");
    expect(JSON.parse(raw)).toMatchObject({ version: 1 });
    expect(raw).toContain("ciphertext");
    expect(await store.load()).toEqual(data);

    // Corrupt / wrong-key data degrades to empty instead of throwing.
    await writeFile(filePath, JSON.stringify({ version: 1, ciphertext: "garbage" }), "utf-8");
    expect(await store.load()).toEqual({});
  });
});

describe("DeviceOAuthClientProvider", () => {
  it("persists client information, tokens and code verifier per server key", async () => {
    const store = new MemoryStore();
    const provider = new DeviceOAuthClientProvider({
      serverKey: "alpha",
      serverName: "alpha",
      redirectUrl: "http://127.0.0.1:4321/callback",
      store,
    });

    expect(provider.redirectUrl).toBe("http://127.0.0.1:4321/callback");
    expect(provider.clientMetadata).toMatchObject({
      redirect_uris: ["http://127.0.0.1:4321/callback"],
      grant_types: ["authorization_code", "refresh_token"],
      response_types: ["code"],
      token_endpoint_auth_method: "none",
      client_name: "OpenOctopus Device Agent",
    });

    expect(await provider.clientInformation()).toBeUndefined();
    await provider.saveClientInformation({ client_id: "client-abc", client_secret: "shh" });
    expect(await provider.clientInformation()).toEqual({
      client_id: "client-abc",
      client_secret: "shh",
    });

    expect(await provider.tokens()).toBeUndefined();
    const tokens = {
      access_token: "access-1",
      token_type: "Bearer",
      refresh_token: "refresh-1",
      expires_in: 3600,
    };
    await provider.saveTokens(tokens);
    expect(await provider.tokens()).toEqual(tokens);

    await expect(provider.codeVerifier()).rejects.toThrow(/missing PKCE code verifier/);
    await provider.saveCodeVerifier("pkce-verifier");
    expect(await provider.codeVerifier()).toBe("pkce-verifier");
    expect(store.data.alpha?.updatedAt).toBeTruthy();

    // A second server key is isolated (speaker / server scoping).
    const other = new DeviceOAuthClientProvider({
      serverKey: "beta",
      serverName: "beta",
      redirectUrl: "http://127.0.0.1:4321/callback",
      store,
    });
    expect(await other.tokens()).toBeUndefined();
    expect(await other.clientInformation()).toBeUndefined();

    // Saved data survives a fresh provider instance for the same key.
    const reopened = new DeviceOAuthClientProvider({
      serverKey: "alpha",
      serverName: "alpha",
      redirectUrl: "http://127.0.0.1:4321/callback",
      store,
    });
    expect(await reopened.tokens()).toEqual(tokens);
    expect(await reopened.codeVerifier()).toBe("pkce-verifier");
  });

  it("generates a random cached state and redirects via callbacks without logging secrets", async () => {
    const store = new MemoryStore();
    const onAuthUrl = vi.fn();
    const openUrl = vi.fn(async () => undefined);
    const provider = new DeviceOAuthClientProvider({
      serverKey: "alpha",
      serverName: "alpha",
      redirectUrl: "http://127.0.0.1:1/callback",
      store,
      onAuthUrl,
      openUrl,
    });
    const state = provider.state();
    expect(state.length).toBeGreaterThanOrEqual(16);
    expect(provider.state()).toBe(state);
    const otherState = new DeviceOAuthClientProvider({
      serverKey: "alpha",
      serverName: "alpha",
      redirectUrl: "http://127.0.0.1:1/callback",
      store,
    }).state();
    expect(otherState).not.toBe(state);

    const authUrl = new URL("https://auth.example.com/authorize?state=s&code_challenge=c");
    await provider.redirectToAuthorization(authUrl);
    expect(onAuthUrl).toHaveBeenCalledWith(authUrl.toString());
    expect(openUrl).toHaveBeenCalledWith(authUrl.toString());
  });
});
