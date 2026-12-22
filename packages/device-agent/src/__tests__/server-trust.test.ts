/**
 * Server trust (M4): URL transport policy, fingerprint format, Ed25519
 * challenge/response against a fake signing server, every rejection path, and
 * the DeviceAgent halting cleanly on a mismatch without opening a socket.
 */

import { createHash, generateKeyPairSync, sign } from "node:crypto";
import type { KeyObject } from "node:crypto";

import { afterEach, describe, expect, it, vi } from "vitest";

import { DeviceAgent, type DeviceAgentStatus } from "../agent";
import {
  InsecureServerUrlError,
  SERVER_IDENTITY_CHALLENGE_PATH,
  SERVER_IDENTITY_CONTEXT,
  ServerIdentityMismatchError,
  computeServerFingerprint,
  isLocalLoopbackHost,
  serverChallengeMessage,
  validateServerUrl,
  verifyServerIdentity,
} from "../server-trust";
import { FakeWebSocket, PAIRED_FRAME } from "../../test/fake-ws";

// -- fake signing server -----------------------------------------------------------

function rawPublicKey(key: KeyObject): Buffer {
  // SPKI DER for Ed25519 = 12-byte header + 32 raw bytes.
  return key.export({ type: "spki", format: "der" }).subarray(-32);
}

interface FakeServerOptions {
  privateKey?: KeyObject;
  status?: number;
  /** Mutate the envelope AFTER signing (simulates a tampered response). */
  mutate?: (envelope: Record<string, unknown>) => Record<string, unknown>;
  /** Change what the server legitimately SIGNS (stale or misrouted responses). */
  signed?: { timestamp?: number; host?: string };
  throwNetworkError?: boolean;
  body?: string;
}

function makeServer(options: FakeServerOptions = {}) {
  const pair = generateKeyPairSync("ed25519");
  const privateKey = options.privateKey ?? pair.privateKey;
  const calls: Array<{ url: string; init: RequestInit | undefined }> = [];

  const fetchImpl: typeof fetch = async (input, init) => {
    calls.push({ url: String(input), init });
    if (options.throwNetworkError) throw new TypeError("fetch failed");
    if (options.status !== undefined) {
      return new Response(JSON.stringify({ detail: "Not Found" }), { status: options.status });
    }
    if (options.body !== undefined) {
      return new Response(options.body, { status: 200 });
    }
    const { nonce } = JSON.parse(String(init?.body)) as { nonce: string };
    const host = options.signed?.host ?? new URL(String(input)).host;
    const timestamp = options.signed?.timestamp ?? Math.floor(Date.now() / 1000);
    const message = serverChallengeMessage(nonce, timestamp, host);
    const signature = sign(null, message, privateKey);
    let envelope: Record<string, unknown> = {
      algorithm: "ed25519",
      public_key_b64: rawPublicKey(pair.publicKey).toString("base64"),
      fingerprint: computeServerFingerprint(rawPublicKey(pair.publicKey)),
      nonce,
      timestamp,
      host,
      signature_b64: signature.toString("base64"),
    };
    if (options.mutate) envelope = options.mutate(envelope);
    return new Response(JSON.stringify(envelope), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  };

  return { fetchImpl, calls, publicKeyB64: rawPublicKey(pair.publicKey).toString("base64") };
}

async function expectMismatch(promise: Promise<unknown>, message: string): Promise<void> {
  await expect(promise).rejects.toMatchObject({
    name: "ServerIdentityMismatchError",
    code: "server_identity_mismatch",
    message: expect.stringContaining(message),
  });
}

afterEach(() => {
  vi.restoreAllMocks();
});

// -- transport policy ----------------------------------------------------------------

describe("validateServerUrl", () => {
  it("accepts https/wss for any host", () => {
    expect(validateServerUrl("https://cloud.example.com").protocol).toBe("https:");
    expect(validateServerUrl("wss://cloud.example.com:8443/api").protocol).toBe("wss:");
  });

  it("accepts http/ws only for loopback hosts", () => {
    expect(validateServerUrl("http://127.0.0.1:8090").hostname).toBe("127.0.0.1");
    expect(validateServerUrl("http://localhost:8090").hostname).toBe("localhost");
    expect(validateServerUrl("ws://[::1]:8090").hostname).toBe("[::1]");
    expect(validateServerUrl("http://LOCALHOST:8090").hostname).toBe("localhost");
  });

  it("rejects non-local http/ws and unsupported protocols", () => {
    for (const url of [
      "http://cloud.example.com",
      "ws://cloud.example.com:8090",
      "http://192.168.1.10:8090",
      "http://0.0.0.0:8090",
      "http://127.0.0.1.evil.example",
      "ftp://127.0.0.1",
      "file:///etc/passwd",
      "not a url",
      "http://user:secret@127.0.0.1:8090",
    ]) {
      let error: unknown;
      try {
        validateServerUrl(url);
      } catch (caught) {
        error = caught;
      }
      expect(error, url).toBeInstanceOf(InsecureServerUrlError);
      expect((error as InsecureServerUrlError).code).toBe("insecure_server_url");
      // The rejected value is never echoed back (it could carry a token).
      expect((error as InsecureServerUrlError).message).not.toContain("secret");
    }
  });

  it("honours allowInsecureLocal=false even for loopback", () => {
    expect(() =>
      validateServerUrl("http://127.0.0.1:8090", { allowInsecureLocal: false }),
    ).toThrow(InsecureServerUrlError);
    expect(() =>
      validateServerUrl("http://127.0.0.1:8090", { allowInsecureLocal: true }),
    ).not.toThrow();
    expect(() => validateServerUrl("https://127.0.0.1:8090", { allowInsecureLocal: false })).not.toThrow();
  });

  it("isLocalLoopbackHost matches exactly the loopback spellings", () => {
    for (const host of ["127.0.0.1", "localhost", "[::1]", "::1", "LOCALHOST", " localhost "]) {
      expect(isLocalLoopbackHost(host), host).toBe(true);
    }
    for (const host of ["127.0.0.2", "0.0.0.0", "localhost.evil.example", "example.com", "::"]) {
      expect(isLocalLoopbackHost(host), host).toBe(false);
    }
  });
});

// -- fingerprint ----------------------------------------------------------------------

describe("computeServerFingerprint", () => {
  it("formats OVO-XXXX-XXXX-XXXX-XXXX from the first 8 bytes of SHA-256", () => {
    const key = Buffer.from(Array.from({ length: 32 }, (_, index) => index));
    const hex = createHash("sha256").update(key).digest("hex").toUpperCase().slice(0, 16);
    const expected = `OVO-${hex.slice(0, 4)}-${hex.slice(4, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}`;
    expect(computeServerFingerprint(key)).toBe(expected);
    expect(computeServerFingerprint(key)).toMatch(/^OVO-[0-9A-F]{4}(-[0-9A-F]{4}){3}$/);
    expect(computeServerFingerprint(Buffer.alloc(32))).not.toBe(expected);
  });

  it("rejects keys that are not 32 bytes", () => {
    expect(() => computeServerFingerprint(Buffer.alloc(31))).toThrow(TypeError);
  });
});

// -- challenge / response -------------------------------------------------------------

describe("verifyServerIdentity", () => {
  it("verifies a genuine Ed25519 challenge and pins on first contact (TOFU)", async () => {
    const server = makeServer();
    const result = await verifyServerIdentity({
      serverUrl: "https://cloud.example.com:8443",
      fetchImpl: server.fetchImpl,
    });
    expect(result).toEqual({
      verified: true,
      publicKeyB64: server.publicKeyB64,
      fingerprint: computeServerFingerprint(Buffer.from(server.publicKeyB64, "base64")),
      newlyPinned: true,
    });

    // Exactly one POST to the challenge endpoint carrying a 64-hex-char nonce.
    expect(server.calls).toHaveLength(1);
    const call = server.calls[0]!;
    expect(call.url).toBe(`https://cloud.example.com:8443${SERVER_IDENTITY_CHALLENGE_PATH}`);
    expect(call.init?.method).toBe("POST");
    expect(JSON.parse(String(call.init?.body))).toEqual({ nonce: expect.stringMatching(/^[0-9a-f]{64}$/) });
    expect(String(call.init?.body)).not.toContain(SERVER_IDENTITY_CONTEXT);
  });

  it("uses a fresh nonce on every call and reports newlyPinned=false when a key is pinned", async () => {
    const server = makeServer();
    await verifyServerIdentity({ serverUrl: "https://cloud.example.com", fetchImpl: server.fetchImpl });
    const second = await verifyServerIdentity({
      serverUrl: "https://cloud.example.com",
      pinnedPublicKeyB64: server.publicKeyB64,
      fetchImpl: server.fetchImpl,
    });
    expect(second).toMatchObject({ verified: true, newlyPinned: false });
    const nonces = server.calls.map((call) => (JSON.parse(String(call.init?.body)) as { nonce: string }).nonce);
    expect(nonces[0]).not.toBe(nonces[1]);
  });

  it("converts ws(s):// server URLs to http(s):// for the challenge", async () => {
    const server = makeServer();
    await verifyServerIdentity({ serverUrl: "wss://cloud.example.com/x?y=1#z", fetchImpl: server.fetchImpl });
    expect(server.calls[0]!.url).toBe(`https://cloud.example.com${SERVER_IDENTITY_CHALLENGE_PATH}`);

    server.calls.length = 0;
    const result = await verifyServerIdentity({ serverUrl: "ws://127.0.0.1:8090", fetchImpl: server.fetchImpl });
    expect(server.calls[0]!.url).toBe(`http://127.0.0.1:8090${SERVER_IDENTITY_CHALLENGE_PATH}`);
    expect(result.verified).toBe(true);
  });

  it("refuses to challenge a server on an insecure transport", async () => {
    const server = makeServer();
    await expect(
      verifyServerIdentity({ serverUrl: "http://cloud.example.com", fetchImpl: server.fetchImpl }),
    ).rejects.toBeInstanceOf(InsecureServerUrlError);
    expect(server.calls).toHaveLength(0);
  });

  it("rejects a different key than the pinned one (possible MITM)", async () => {
    const honest = makeServer();
    const impostor = makeServer();
    await expect(
      verifyServerIdentity({
        serverUrl: "https://cloud.example.com",
        pinnedPublicKeyB64: honest.publicKeyB64,
        fetchImpl: impostor.fetchImpl,
      }),
    ).rejects.toMatchObject({
      code: "server_identity_mismatch",
      message: expect.stringContaining("possible MITM or host replacement"),
    });
  });

  it("rejects a signature not made by the presented key", async () => {
    // The envelope advertises the server's key A but is signed by key B.

    // Any post-signature tampering is rejected by the signature check.
    const tampered = makeServer({
      mutate: (envelope) => ({ ...envelope, timestamp: Number(envelope.timestamp) - 1 }),
    });
    await expectMismatch(
      verifyServerIdentity({ serverUrl: "https://cloud.example.com", fetchImpl: tampered.fetchImpl }),
      "signature is invalid",
    );
    const { privateKey: impostorKey } = generateKeyPairSync("ed25519");
    const server = makeServer({ privateKey: impostorKey });
    await expectMismatch(
      verifyServerIdentity({ serverUrl: "https://cloud.example.com", fetchImpl: server.fetchImpl }),
      "signature is invalid",
    );
  });

  it("rejects a replayed response: nonce mismatch, stale timestamp, foreign host", async () => {
    const base = { serverUrl: "https://cloud.example.com" };

    const wrongNonce = makeServer({ mutate: (envelope) => ({ ...envelope, nonce: "f".repeat(64) }) });
    await expectMismatch(
      verifyServerIdentity({ ...base, fetchImpl: wrongNonce.fetchImpl }),
      "different nonce",
    );

    // Genuinely signed by the server, but too old (a captured response).
    const stale = makeServer({ signed: { timestamp: Math.floor(Date.now() / 1000) - 301 } });
    await expectMismatch(
      verifyServerIdentity({ ...base, fetchImpl: stale.fetchImpl }),
      "stale",
    );
    const future = makeServer({ signed: { timestamp: Math.floor(Date.now() / 1000) + 301 } });
    await expectMismatch(
      verifyServerIdentity({ ...base, fetchImpl: future.fetchImpl }),
      "stale",
    );

    // Genuinely signed, but for a different host than the one we reached.
    const foreignHost = makeServer({ signed: { host: "evil.example" } });
    await expectMismatch(
      verifyServerIdentity({ ...base, fetchImpl: foreignHost.fetchImpl }),
      'signed for host "evil.example"',
    );

    // A timestamp at exactly the skew limit is still accepted.
    const edge = makeServer({ signed: { timestamp: Math.floor(Date.now() / 1000) - 300 } });
    expect((await verifyServerIdentity({ ...base, fetchImpl: edge.fetchImpl })).verified).toBe(true);
  });

  it("rejects malformed envelopes", async () => {
    const base = { serverUrl: "https://cloud.example.com" };
    const cases: Array<{ mutate: (envelope: Record<string, unknown>) => Record<string, unknown>; message: string }> = [
      { mutate: (envelope) => ({ ...envelope, algorithm: "rsa" }), message: "Unsupported server identity algorithm" },
      { mutate: (envelope) => ({ ...envelope, fingerprint: "OVO-AAAA-AAAA-AAAA-AAAA" }), message: "fingerprint" },
      { mutate: (envelope) => ({ ...envelope, public_key_b64: Buffer.alloc(31).toString("base64") }), message: "public_key_b64" },
      { mutate: (envelope) => ({ ...envelope, public_key_b64: "not base64!" }), message: "public_key_b64" },
      { mutate: (envelope) => ({ ...envelope, signature_b64: Buffer.alloc(63).toString("base64") }), message: "signature_b64" },
      { mutate: (envelope) => ({ ...envelope, timestamp: "1700000000" }), message: "timestamp" },
      { mutate: (envelope) => ({ ...envelope, timestamp: 1.5 }), message: "timestamp" },
      { mutate: () => ({}), message: "algorithm" },
    ];
    for (const { mutate, message } of cases) {
      const server = makeServer({ mutate });
      await expectMismatch(verifyServerIdentity({ ...base, fetchImpl: server.fetchImpl }), message);
    }

    const notJson = makeServer({ body: "<html>portal</html>" });
    await expectMismatch(
      verifyServerIdentity({ ...base, fetchImpl: notJson.fetchImpl }),
      "not valid JSON",
    );
    const array = makeServer({ body: "[]" });
    await expectMismatch(verifyServerIdentity({ ...base, fetchImpl: array.fetchImpl }), "not a JSON object");
  });

  it("treats a missing identity endpoint as a downgrade once a key is pinned", async () => {
    for (const status of [404, 405, 501]) {
      const legacy = makeServer({ status });
      const base = { serverUrl: "https://cloud.example.com", fetchImpl: legacy.fetchImpl };

      // Pinned: the server "stopped supporting" verification -> hard failure.
      await expectMismatch(
        verifyServerIdentity({ ...base, pinnedPublicKeyB64: makeServer().publicKeyB64 }),
        "possible downgrade attack",
      );
      // Required by policy: missing endpoint is a hard failure.
      await expectMismatch(
        verifyServerIdentity({ ...base, requireServerIdentity: true }),
        "required but missing",
      );
      // Legacy server, nothing pinned yet: tolerated, reported as unsupported.
      expect(await verifyServerIdentity(base)).toEqual({ verified: false, unsupported: true });
    }
  });

  it("treats other HTTP errors and network failures the same way", async () => {
    const base = { serverUrl: "https://cloud.example.com" };

    const broken = makeServer({ status: 500 });
    expect(await verifyServerIdentity({ ...base, fetchImpl: broken.fetchImpl })).toEqual({
      verified: false,
      unsupported: true,
    });
    await expectMismatch(
      verifyServerIdentity({ ...base, requireServerIdentity: true, fetchImpl: broken.fetchImpl }),
      "HTTP 500",
    );
    await expectMismatch(
      verifyServerIdentity({
        ...base,
        pinnedPublicKeyB64: makeServer().publicKeyB64,
        fetchImpl: broken.fetchImpl,
      }),
      "HTTP 500",
    );

    const offline = makeServer({ throwNetworkError: true });
    expect(await verifyServerIdentity({ ...base, fetchImpl: offline.fetchImpl })).toEqual({
      verified: false,
      unsupported: true,
    });
    await expectMismatch(
      verifyServerIdentity({ ...base, requireServerIdentity: true, fetchImpl: offline.fetchImpl }),
      "required but unreachable",
    );
    await expectMismatch(
      verifyServerIdentity({
        ...base,
        pinnedPublicKeyB64: makeServer().publicKeyB64,
        fetchImpl: offline.fetchImpl,
      }),
      "cannot verify the pinned server key",
    );
  });
});

// -- DeviceAgent integration ------------------------------------------------------------

describe("DeviceAgent server trust", () => {
  function makeAgentOptions(
    fakes: FakeWebSocket[],
    overrides: Record<string, unknown>,
  ): Record<string, unknown> {
    return {
      serverUrl: "https://cloud.example.com",
      token: "ovo_pat_secret_token",
      pairingCode: "CODE0001",
      deviceName: "unit-test-device",
      platform: "linux-test",
      fileRoot: process.cwd(),
      reconnectBaseMs: 10,
      reconnectMaxMs: 20,
      wsFactory: (url: string) => {
        const fake = new FakeWebSocket(url);
        fakes.push(fake);
        return fake;
      },
      ...overrides,
    };
  }

  it("verifies identity first, pins the key, then opens the socket", async () => {
    const server = makeServer();
    const fakes: FakeWebSocket[] = [];
    const pinned = vi.fn();
    const agent = new DeviceAgent(
      makeAgentOptions(fakes, {
        identityFetch: server.fetchImpl,
        requireServerIdentity: true,
        onServerIdentityPinned: pinned,
      }) as never,
    );
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    expect(server.calls).toHaveLength(1);
    expect(pinned).toHaveBeenCalledTimes(1);
    expect(pinned).toHaveBeenCalledWith({
      publicKeyB64: server.publicKeyB64,
      fingerprint: computeServerFingerprint(Buffer.from(server.publicKeyB64, "base64")),
    });

    fakes[0]!.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));

    // The socket only carries the credential URL once identity is proven.
    expect(fakes[0]!.url).toContain("token=ovo_pat_secret_token");
    agent.stop();
    await cycle;
  });

  it("halts on identity mismatch without ever calling wsFactory (no credentials sent)", async () => {
    const impostor = makeServer();
    const fakes: FakeWebSocket[] = [];
    const statuses: Array<[DeviceAgentStatus, string | undefined]> = [];
    const agent = new DeviceAgent(
      makeAgentOptions(fakes, {
        identityFetch: impostor.fetchImpl,
        serverPublicKey: makeServer().publicKeyB64, // pinned to a DIFFERENT key
        onStatusChange: (status: DeviceAgentStatus, detail?: string) => statuses.push([status, detail]),
      }) as never,
    );

    await agent.start(); // resolves instead of looping on reconnects
    expect(fakes).toHaveLength(0);
    expect(impostor.calls).toHaveLength(1);
    expect(agent.status).toBe("error");
    const error = statuses.find(([status]) => status === "error");
    expect(error?.[1]).toMatch(/^server_identity_mismatch: .*possible MITM/);
    expect(JSON.stringify(statuses)).not.toContain("ovo_pat_secret_token");

    // Providing a pairing code must NOT revive a halted agent.
    agent.setPairingCode("CODE0002");
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(fakes).toHaveLength(0);
    expect(agent.status).toBe("error");
  });

  it("halts on a downgrade (404) when a key is pinned, and when identity is required", async () => {
    for (const overrides of [
      { serverPublicKey: makeServer().publicKeyB64 },
      { requireServerIdentity: true },
    ]) {
      const legacy = makeServer({ status: 404 });
      const fakes: FakeWebSocket[] = [];
      const agent = new DeviceAgent(
        makeAgentOptions(fakes, { ...overrides, identityFetch: legacy.fetchImpl }) as never,
      );
      await agent.start();
      expect(fakes).toHaveLength(0);
      expect(agent.status).toBe("error");
    }
  });

  it("halts on an insecure server URL before any network call", async () => {
    const fakes: FakeWebSocket[] = [];
    const fetchSpy = vi.fn();
    const statuses: Array<[DeviceAgentStatus, string | undefined]> = [];
    const agent = new DeviceAgent(
      makeAgentOptions(fakes, {
        serverUrl: "http://example.test",
        requireServerIdentity: true,
        identityFetch: fetchSpy as unknown as typeof fetch,
        onStatusChange: (status: DeviceAgentStatus, detail?: string) => statuses.push([status, detail]),
      }) as never,
    );
    await agent.start();
    expect(fakes).toHaveLength(0);
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(agent.status).toBe("error");
    expect(statuses.find(([status]) => status === "error")?.[1]).toMatch(
      /^insecure_server_url: /,
    );
  });

  it("does not contact the identity endpoint when a wsFactory is injected without trust options", async () => {
    // Backward compatibility for existing unit tests that inject a fake socket.
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const fakes: FakeWebSocket[] = [];
    const agent = new DeviceAgent(
      makeAgentOptions(fakes, { serverUrl: "http://example.test" }) as never,
    );
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    expect(fetchSpy).not.toHaveBeenCalled();
    agent.stop();
    await cycle;
  });

  it("requires identity by default when no wsFactory is injected (production path)", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const agent = new DeviceAgent(
      makeAgentOptions([], {
        wsFactory: undefined,
        serverUrl: "http://example.test",
      }) as never,
    );
    await agent.start();
    expect(agent.status).toBe("error");
    // Rejected on transport policy alone — nothing was sent anywhere.
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});
