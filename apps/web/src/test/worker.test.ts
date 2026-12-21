// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest";

import worker, { isServerPath } from "../worker";

describe("isServerPath", () => {
  it("routes API, probes, installer scripts, and WebSockets to origin", () => {
    for (const path of [
      "/api",
      "/api/v2/auth/me",
      "/health",
      "/ready",
      "/install.sh",
      "/install.ps1",
      "/ws",
      "/ws/device",
    ]) {
      expect(isServerPath(path), path).toBe(true);
    }
  });

  it("keeps static assets and SPA routes on ASSETS", () => {
    for (const path of ["/", "/chat", "/assets/index.js", "/devices", "/healthy"]) {
      expect(isServerPath(path), path).toBe(false);
    }
  });
});

describe("worker.fetch", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("serves non-server paths from ASSETS", async () => {
    const assetResponse = new Response("<html>spa</html>", { status: 200 });
    const assetsFetch = vi.fn().mockResolvedValue(assetResponse);
    const fetchSpy = vi.spyOn(globalThis, "fetch");

    const res = await worker.fetch(
      new Request("https://openoctopus.example/chat"),
      { ASSETS: { fetch: assetsFetch }, ORIGIN: "https://origin.example" },
    );

    expect(res).toBe(assetResponse);
    expect(assetsFetch).toHaveBeenCalledTimes(1);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("fails closed with 503 when ORIGIN is missing or invalid", async () => {
    const assetsFetch = vi.fn();
    for (const origin of [undefined, "", "not-a-url", "ftp://origin.example"]) {
      const res = await worker.fetch(
        new Request("https://openoctopus.example/api/v2/auth/me"),
        { ASSETS: { fetch: assetsFetch }, ORIGIN: origin },
      );
      expect(res.status).toBe(503);
    }
    expect(assetsFetch).not.toHaveBeenCalled();
  });

  it("routes server paths via OVO_ORIGIN VPC binding over http:// and prefers it over ORIGIN", async () => {
    const upstream = new Response(JSON.stringify({ status: "ready" }), { status: 200 });
    const vpcFetch = vi.fn().mockResolvedValue(upstream);
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const assetsFetch = vi.fn();

    const res = await worker.fetch(
      new Request("https://openoctopus.example/ready?full=1"),
      {
        ASSETS: { fetch: assetsFetch },
        OVO_ORIGIN: { fetch: vpcFetch },
        ORIGIN: "https://fallback.example",
      },
    );

    expect(res).toBe(upstream);
    expect(assetsFetch).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(vpcFetch).toHaveBeenCalledTimes(1);
    const forwarded = vpcFetch.mock.calls[0][0] as Request;
    expect(forwarded.url).toBe("http://openoctopus.example/ready?full=1");
    expect(forwarded.headers.get("X-Forwarded-Host")).toBe("openoctopus.example");
    expect(forwarded.headers.get("X-Forwarded-Proto")).toBe("https");
  });

  it("forwards server paths to ORIGIN with X-Forwarded-* headers", async () => {
    const upstream = new Response(JSON.stringify({ status: "ok" }), { status: 200 });
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(upstream);
    const assetsFetch = vi.fn();

    const res = await worker.fetch(
      new Request("https://openoctopus.example/ready?full=1"),
      { ASSETS: { fetch: assetsFetch }, ORIGIN: "https://origin.example/" },
    );

    expect(res).toBe(upstream);
    expect(assetsFetch).not.toHaveBeenCalled();
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const forwarded = fetchSpy.mock.calls[0][0] as Request;
    expect(forwarded.url).toBe("https://origin.example/ready?full=1");
    expect(forwarded.headers.get("X-Forwarded-Host")).toBe("openoctopus.example");
    expect(forwarded.headers.get("X-Forwarded-Proto")).toBe("https");
  });
});
