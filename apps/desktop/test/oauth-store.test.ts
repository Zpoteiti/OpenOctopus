/** Desktop OAuth secret store wiring: safeStorage encryption + graceful fallback. */

import { mkdtemp, readFile, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import type { PersistedOAuthEntry } from "@ovo/device-agent";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SafeStorageLike } from "../src/main/config-store";
import { createDesktopOAuthSecretStore } from "../src/main/oauth-store";

function fakeSafeStorage(): SafeStorageLike {
  return {
    isEncryptionAvailable: () => true,
    encryptString: (s) => Buffer.from(`enc:${s}`, "utf-8"),
    decryptString: (b) => {
      const raw = b.toString("utf-8");
      if (!raw.startsWith("enc:")) throw new Error("not encrypted");
      return raw.slice(4);
    },
  };
}

describe("desktop MCP OAuth secret store", () => {
  let dir: string;
  let filePath: string;

  beforeEach(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "ovo-desktop-oauth-"));
    filePath = path.join(dir, "mcp-oauth-tokens.json");
  });

  afterEach(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  it("encrypts tokens with safeStorage and leaks no plaintext to disk", async () => {
    const store = createDesktopOAuthSecretStore(fakeSafeStorage(), filePath);
    const data: Record<string, PersistedOAuthEntry> = {
      remote: {
        tokens: {
          access_token: "access-token-secret",
          token_type: "Bearer",
          refresh_token: "refresh-token-secret",
        },
        clientInformation: { client_id: "client-id", client_secret: "client-secret" },
        codeVerifier: "pkce-secret",
      },
    };
    await store.save(data);
    expect(((await stat(filePath)).mode & 0o777)).toBe(0o600);
    const raw = await readFile(filePath, "utf-8");
    for (const secret of [
      "access-token-secret",
      "refresh-token-secret",
      "client-secret",
      "pkce-secret",
    ]) {
      expect(raw).not.toContain(secret);
    }
    expect(await store.load()).toEqual(data);
  });

  it("falls back to a 0o600 plaintext file with a warning when safeStorage is unavailable", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const store = createDesktopOAuthSecretStore(null, filePath);
      expect(warn).toHaveBeenCalledTimes(1);
      const data: Record<string, PersistedOAuthEntry> = {
        local: { tokens: { access_token: "tok-secret-value", token_type: "Bearer" } },
      };
      await store.save(data);
      expect(((await stat(filePath)).mode & 0o777)).toBe(0o600);
      expect(await store.load()).toEqual(data);
      for (const call of warn.mock.calls) {
        expect(String(call[0])).not.toContain("tok-secret-value");
      }
    } finally {
      warn.mockRestore();
    }
  });

  it("uses plaintext fallback when safeStorage reports encryption unavailable", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const unavailable: SafeStorageLike = {
        isEncryptionAvailable: () => false,
        encryptString: () => {
          throw new Error("should not be called");
        },
        decryptString: () => {
          throw new Error("should not be called");
        },
      };
      const store = createDesktopOAuthSecretStore(unavailable, filePath);
      expect(warn).toHaveBeenCalledTimes(1);
      await store.save({ s: { codeVerifier: "verifier" } });
      expect(await store.load()).toEqual({ s: { codeVerifier: "verifier" } });
    } finally {
      warn.mockRestore();
    }
  });
});
