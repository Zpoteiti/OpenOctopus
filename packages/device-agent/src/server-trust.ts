/**
 * Server trust — lets a remote-control device prove it is talking to ITS server
 * BEFORE the WebSocket handshake sends a token or pairing code (M4 security
 * baseline). Zero dependencies beyond `node:crypto`.
 *
 * Two independent guarantees:
 *
 * 1. **Transport** (`validateServerUrl`): `https:`/`wss:` anywhere; plain
 *    `http:`/`ws:` only for a loopback host (a server on the same machine).
 *    Anything else is a credential leak over a wire anyone can read.
 * 2. **Identity** (`verifyServerIdentity`): Ed25519 challenge/response against
 *    `POST /api/v2/server/identity/challenge`. The server signs
 *    `ovo-server-identity-v1\n{nonce}\n{timestamp}\n{host}` with a key the
 *    client pins on first contact (TOFU) and requires on every later contact.
 *    A different key later means a MITM or a host replacement -> hard stop.
 *
 * The signed message, the fingerprint format and the SPKI prefix are mirrored
 * byte-for-byte by `apps/server/src/ovo_server/services/server_identity.py`.
 */

import { createHash, createPublicKey, randomBytes, verify, type KeyObject } from "node:crypto";

/** Domain-separation tag: first line of every signed challenge. */
export const SERVER_IDENTITY_CONTEXT = "ovo-server-identity-v1";
/** Server endpoint that signs a client-chosen nonce. */
export const SERVER_IDENTITY_CHALLENGE_PATH = "/api/v2/server/identity/challenge";
/** Accepted clock difference between device and server (seconds). */
export const SERVER_IDENTITY_MAX_CLOCK_SKEW_SECONDS = 300;
/** Raw Ed25519 public keys are always 32 bytes; signatures 64. */
export const ED25519_PUBLIC_KEY_BYTES = 32;
export const ED25519_SIGNATURE_BYTES = 64;

/** Random nonce length (32 bytes -> 64 hex characters; server accepts 16-128). */
const NONCE_BYTES = 32;
/** DER SPKI header for a raw Ed25519 public key: the 12-byte prefix + 32 raw bytes. */
const ED25519_SPKI_PREFIX = Buffer.from("302a300506032b6570032100", "hex");
/** Upper bound on the identity round-trip so a black-holed server cannot hang the cycle. */
const CHALLENGE_TIMEOUT_MS = 10_000;

/** Thrown when the server URL would send credentials over an untrusted transport. */
export class InsecureServerUrlError extends Error {
  readonly code = "insecure_server_url";

  constructor(message: string) {
    super(message);
    this.name = "InsecureServerUrlError";
  }
}

/** Thrown when the server cannot prove it is the server the device pinned. */
export class ServerIdentityMismatchError extends Error {
  readonly code = "server_identity_mismatch";

  constructor(message: string) {
    super(message);
    this.name = "ServerIdentityMismatchError";
  }
}

/** `127.0.0.1`, `localhost`, `[::1]` or `::1` — the only hosts allowed on plain http/ws. */
export function isLocalLoopbackHost(hostname: string): boolean {
  const host = hostname.trim().toLowerCase().replace(/^\[|\]$/g, "");
  return host === "127.0.0.1" || host === "localhost" || host === "::1";
}

/**
 * Parse and policy-check a server URL.
 *
 * `https:`/`wss:` are allowed for any host. `http:`/`ws:` are allowed only when
 * `allowInsecureLocal !== false` AND the host is loopback. URLs carrying
 * userinfo (`https://user:pass@host`) are rejected outright — credentials do not
 * belong in a stored server address. Throws `InsecureServerUrlError` otherwise.
 */
export function validateServerUrl(
  serverUrl: string,
  opts?: { allowInsecureLocal?: boolean },
): URL {
  let parsed: URL;
  try {
    parsed = new URL(serverUrl);
  } catch {
    throw new InsecureServerUrlError("Server URL is not a valid URL");
  }
  if (parsed.username || parsed.password) {
    throw new InsecureServerUrlError("Server URL must not contain embedded credentials");
  }
  const secure = parsed.protocol === "https:" || parsed.protocol === "wss:";
  if (secure) return parsed;

  const plain = parsed.protocol === "http:" || parsed.protocol === "ws:";
  if (!plain) {
    throw new InsecureServerUrlError(
      `Unsupported server protocol "${parsed.protocol}" (use https:// or wss://)`,
    );
  }
  const local = opts?.allowInsecureLocal !== false && isLocalLoopbackHost(parsed.hostname);
  if (!local) {
    throw new InsecureServerUrlError(
      `Refusing to send credentials to ${parsed.protocol}//${parsed.host} over an unencrypted ` +
        "connection (use https://, or set allowInsecureLocal for a loopback server)",
    );
  }
  return parsed;
}

/** `OVO-XXXX-XXXX-XXXX-XXXX`: first 8 bytes of SHA-256(public key), uppercase hex. */
export function computeServerFingerprint(publicKeyBytes: Buffer): string {
  if (publicKeyBytes.length !== ED25519_PUBLIC_KEY_BYTES) {
    throw new TypeError(
      `Ed25519 public key must be ${ED25519_PUBLIC_KEY_BYTES} bytes (got ${publicKeyBytes.length})`,
    );
  }
  const hex = createHash("sha256").update(publicKeyBytes).digest("hex").toUpperCase().slice(0, 16);
  return `OVO-${hex.slice(0, 4)}-${hex.slice(4, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}`;
}

/** The exact bytes the server signs for a challenge. */
export function serverChallengeMessage(
  nonce: string,
  timestamp: number,
  host: string,
): Buffer {
  return Buffer.from(`${SERVER_IDENTITY_CONTEXT}\n${nonce}\n${timestamp}\n${host}`, "utf8");
}

export interface VerifyServerIdentityOptions {
  /** HTTP(S) or WS(S) base URL of the server. */
  serverUrl: string;
  /** Key pinned on an earlier contact; any other key is a hard failure. */
  pinnedPublicKeyB64?: string | null;
  /** Fail (instead of "unsupported") when the server cannot prove its identity. */
  requireServerIdentity?: boolean;
  /** Injectable fetch (tests inject a fake; production uses the global). */
  fetchImpl?: typeof fetch;
  /** Passed through to `validateServerUrl` (default: loopback http is allowed). */
  allowInsecureLocal?: boolean;
}

export type ServerIdentityResult =
  | {
      verified: true;
      /** Standard base64 of the server's raw 32-byte Ed25519 public key. */
      publicKeyB64: string;
      fingerprint: string;
      /** True when no key was pinned before this successful verification. */
      newlyPinned: boolean;
    }
  | {
      /** The server predates identity verification (404/405/501) and nothing was pinned. */
      verified: false;
      unsupported: true;
    };

interface ChallengeEnvelope {
  algorithm?: unknown;
  public_key_b64?: unknown;
  fingerprint?: unknown;
  nonce?: unknown;
  timestamp?: unknown;
  host?: unknown;
  signature_b64?: unknown;
}

function decodeBase64(value: unknown, expectedBytes: number, field: string): Buffer {
  if (typeof value !== "string" || value.length === 0 || value.length > 256) {
    throw new ServerIdentityMismatchError(`Server identity response has an invalid ${field}`);
  }
  const decoded = Buffer.from(value, "base64");
  // Node's decoder silently skips junk; require the canonical re-encoding so a
  // mangled value can never alias a different key or signature.
  if (decoded.length !== expectedBytes || decoded.toString("base64") !== value) {
    throw new ServerIdentityMismatchError(
      `Server identity response has an invalid ${field} (expected ${expectedBytes} bytes)`,
    );
  }
  return decoded;
}

/**
 * Verify the server's identity with an Ed25519 challenge/response round-trip.
 *
 * Failure policy (always fail CLOSED once a key is pinned or identity is required):
 *
 * - 404/405/501: the server stopped supporting verification. Pinned -> mismatch
 *   (possible downgrade attack); required -> mismatch; otherwise `unsupported`.
 * - Any other non-OK status or a network error: pinned/required -> mismatch;
 *   otherwise `unsupported`.
 * - A 200 response that is malformed, stale (±300s), signed for another nonce or
 *   host, or by another key -> mismatch, in every mode.
 */
export async function verifyServerIdentity(
  opts: VerifyServerIdentityOptions,
): Promise<ServerIdentityResult> {
  const pinned = typeof opts.pinnedPublicKeyB64 === "string" && opts.pinnedPublicKeyB64
    ? opts.pinnedPublicKeyB64
    : null;
  const required = opts.requireServerIdentity === true;

  const url = validateServerUrl(opts.serverUrl, { allowInsecureLocal: opts.allowInsecureLocal });
  url.protocol = url.protocol === "wss:" ? "https:" : url.protocol === "ws:" ? "http:" : url.protocol;
  const origin = url.origin;
  const expectedHost = url.host;

  const fetchImpl = opts.fetchImpl ?? fetch;
  const nonce = randomBytes(NONCE_BYTES).toString("hex");

  let response: Response;
  try {
    response = await fetchImpl(`${origin}${SERVER_IDENTITY_CHALLENGE_PATH}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ nonce }),
      redirect: "error",
      signal: AbortSignal.timeout(CHALLENGE_TIMEOUT_MS),
    });
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    if (pinned) {
      throw new ServerIdentityMismatchError(
        `Server identity endpoint unreachable — cannot verify the pinned server key (${reason})`,
      );
    }
    if (required) {
      throw new ServerIdentityMismatchError(
        `Server identity endpoint required but unreachable (${reason})`,
      );
    }
    return { verified: false, unsupported: true };
  }

  if (response.status === 404 || response.status === 405 || response.status === 501) {
    if (pinned) {
      throw new ServerIdentityMismatchError(
        "Server stopped supporting identity verification (possible downgrade attack)",
      );
    }
    if (required) {
      throw new ServerIdentityMismatchError("Server identity endpoint required but missing");
    }
    return { verified: false, unsupported: true };
  }

  if (!response.ok) {
    const detail = `Server identity challenge failed (HTTP ${response.status})`;
    if (pinned || required) {
      throw new ServerIdentityMismatchError(detail);
    }
    return { verified: false, unsupported: true };
  }

  // From here on the server CLAIMS to support identity verification, so any
  // defect is treated as a mismatch regardless of pinning: an unverifiable 200
  // is exactly what an impostor would return.
  const envelope = await parseEnvelope(response);
  if (envelope.algorithm !== "ed25519") {
    throw new ServerIdentityMismatchError(
      `Unsupported server identity algorithm "${String(envelope.algorithm)}" (expected ed25519)`,
    );
  }
  if (envelope.nonce !== nonce) {
    throw new ServerIdentityMismatchError("Server identity response is for a different nonce");
  }
  if (typeof envelope.host !== "string" || envelope.host !== expectedHost) {
    throw new ServerIdentityMismatchError(
      `Server identity response was signed for host "${String(envelope.host)}" instead of "${expectedHost}"`,
    );
  }
  if (
    typeof envelope.timestamp !== "number" ||
    !Number.isInteger(envelope.timestamp) ||
    Math.abs(Math.floor(Date.now() / 1000) - envelope.timestamp) >
      SERVER_IDENTITY_MAX_CLOCK_SKEW_SECONDS
  ) {
    throw new ServerIdentityMismatchError("Server identity response timestamp is stale or invalid");
  }

  const rawPublicKey = decodeBase64(
    envelope.public_key_b64,
    ED25519_PUBLIC_KEY_BYTES,
    "public_key_b64",
  );
  const signature = decodeBase64(envelope.signature_b64, ED25519_SIGNATURE_BYTES, "signature_b64");
  const publicKeyB64 = rawPublicKey.toString("base64");

  const message = serverChallengeMessage(nonce, envelope.timestamp, envelope.host);
  if (!ed25519Verify(message, rawPublicKey, signature)) {
    throw new ServerIdentityMismatchError("Server identity signature is invalid");
  }

  const fingerprint = computeServerFingerprint(rawPublicKey);
  if (envelope.fingerprint !== fingerprint) {
    throw new ServerIdentityMismatchError("Server identity fingerprint does not match its key");
  }
  if (pinned && publicKeyB64 !== pinned) {
    throw new ServerIdentityMismatchError(
      "Server identity key mismatch — possible MITM or host replacement",
    );
  }

  return { verified: true, publicKeyB64, fingerprint, newlyPinned: pinned === null };
}

async function parseEnvelope(response: Response): Promise<ChallengeEnvelope> {
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    throw new ServerIdentityMismatchError("Server identity response is not valid JSON");
  }
  if (body === null || typeof body !== "object" || Array.isArray(body)) {
    throw new ServerIdentityMismatchError("Server identity response is not a JSON object");
  }
  return body as ChallengeEnvelope;
}

function ed25519Verify(message: Buffer, rawPublicKey: Buffer, signature: Buffer): boolean {
  let publicKey: KeyObject;
  try {
    publicKey = createPublicKey({
      key: Buffer.concat([ED25519_SPKI_PREFIX, rawPublicKey]),
      format: "der",
      type: "spki",
    });
  } catch {
    return false;
  }
  try {
    return verify(null, message, publicKey, signature);
  } catch {
    return false;
  }
}
