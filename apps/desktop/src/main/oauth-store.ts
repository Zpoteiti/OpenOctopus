/**
 * Desktop OAuth secret store wiring — injects Electron `safeStorage` into
 * the shared `EncryptedOAuthSecretStore`. Pure/injectable so tests can run
 * without a display or OS keyring.
 *
 * When the OS keyring is unavailable, tokens fall back to a plaintext
 * 0o600 file (matching `config-store.ts`'s degraded mode) with a warning.
 * Tokens are never logged.
 */

import {
  EncryptedOAuthSecretStore,
  FileOAuthSecretStore,
  type OAuthSecretStore,
} from "@ovo/device-agent";

import type { SafeStorageLike } from "./config-store";

export function createDesktopOAuthSecretStore(
  safeStorage: SafeStorageLike | null,
  filePath: string,
): OAuthSecretStore {
  if (!safeStorage || !safeStorage.isEncryptionAvailable()) {
    console.warn(
      "[ovo-desktop] safeStorage unavailable — MCP OAuth tokens stored in plaintext (mode 0600)",
    );
    return new FileOAuthSecretStore(filePath);
  }
  return new EncryptedOAuthSecretStore(filePath, {
    encrypt: (plain) => safeStorage.encryptString(plain).toString("base64"),
    decrypt: (cipher) => safeStorage.decryptString(Buffer.from(cipher, "base64")),
  });
}
