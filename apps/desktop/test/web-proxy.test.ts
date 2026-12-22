/**
 * Local desktop web proxy — static serving, SPA fallback, traversal guard,
 * reverse proxy headers/body forwarding, SSE streaming, and upstream errors.
 */

import { get as httpGet, createServer, type IncomingMessage, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { startLocalWebProxy } from "../src/main/web-proxy";

interface UpstreamHandle {
  url: string;
  close(): Promise<void>;
}

async function startUpstream(
  handler: (req: IncomingMessage, res: ServerResponse, body: string) => void,
): Promise<UpstreamHandle> {
  const server = createServer((req, res) => {
    let body = "";
    req.setEncoding("utf8");
    req.on("data", (chunk: string) => {
      body += chunk;
    });
    req.on("end", () => handler(req, res, body));
  });
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
  });
  const port = (server.address() as AddressInfo).port;
  return {
    url: `http://127.0.0.1:${port}`,
    close: () =>
      new Promise<void>((resolve, reject) => {
        server.close((error) => (error ? reject(error) : resolve()));
        server.closeAllConnections?.();
      }),
  };
}

function httpGetPath(
  url: string,
  path: string,
): Promise<{ status: number; body: string; headers: Record<string, string | string[] | undefined> }> {
  return new Promise((resolve, reject) => {
    const req = httpGet(
      {
        hostname: "127.0.0.1",
        port: Number(new URL(url).port),
        path,
        method: "GET",
      },
      (res) => {
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk: string) => {
          body += chunk;
        });
        res.on("end", () =>
          resolve({
            status: res.statusCode ?? 0,
            body,
            headers: res.headers,
          }),
        );
        res.on("error", reject);
      },
    );
    req.on("error", reject);
  });
}

function withTimeout<T>(promise: Promise<T>, ms: number, label: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`timeout: ${label}`)), ms);
    promise.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        clearTimeout(timer);
        reject(error);
      },
    );
  });
}

let tempDir: string;
let webDistDir: string;

beforeEach(() => {
  tempDir = mkdtempSync(join(tmpdir(), "ovo-web-proxy-test-"));
  webDistDir = join(tempDir, "web-dist");
  mkdirSync(join(webDistDir, "assets"), { recursive: true });
  writeFileSync(
    join(webDistDir, "index.html"),
    "<!doctype html><html><body><div id=\"root\">SPA</div></body></html>",
  );
  writeFileSync(join(webDistDir, "app.js"), "console.log('ovo');");
  writeFileSync(join(webDistDir, "style.css"), "body { color: red; }");
  writeFileSync(join(webDistDir, "logo.svg"), "<svg></svg>");
  writeFileSync(join(webDistDir, "assets", "data.json"), "{\"ok\":true}");
  writeFileSync(join(tempDir, "secret.txt"), "TOP-SECRET-OUTSIDE-DIST");
});

afterEach(() => {
  rmSync(tempDir, { recursive: true, force: true });
});

describe("startLocalWebProxy — static files", () => {
  it("binds loopback 127.0.0.1 on an ephemeral port and serves static assets", async () => {
    const proxy = await startLocalWebProxy({
      webDistDir,
      getTargetServerUrl: () => "http://127.0.0.1:9",
    });
    try {
      expect(proxy.url).toBe(`http://127.0.0.1:${proxy.port}`);
      expect(proxy.port).toBeGreaterThan(0);

      const root = await fetch(`${proxy.url}/`);
      expect(root.status).toBe(200);
      expect(root.headers.get("content-type")).toContain("text/html");
      expect(await root.text()).toContain("SPA");

      const js = await fetch(`${proxy.url}/app.js`);
      expect(js.status).toBe(200);
      expect(js.headers.get("content-type")).toContain("javascript");
      expect(await js.text()).toContain("console.log");

      const css = await fetch(`${proxy.url}/style.css`);
      expect(css.headers.get("content-type")).toContain("text/css");

      const svg = await fetch(`${proxy.url}/logo.svg`);
      expect(svg.headers.get("content-type")).toContain("image/svg+xml");

      const json = await fetch(`${proxy.url}/assets/data.json`);
      expect(json.headers.get("content-type")).toContain("application/json");
      expect(await json.json()).toEqual({ ok: true });
    } finally {
      await proxy.close();
    }
  });

  it("falls back to index.html for SPA routes", async () => {
    const proxy = await startLocalWebProxy({
      webDistDir,
      getTargetServerUrl: () => "http://127.0.0.1:9",
    });
    try {
      const route = await fetch(`${proxy.url}/settings/devices?tab=1`);
      expect(route.status).toBe(200);
      expect(route.headers.get("content-type")).toContain("text/html");
      expect(await route.text()).toContain("SPA");
    } finally {
      await proxy.close();
    }
  });

  it("rejects path traversal attempts with 403", async () => {
    const proxy = await startLocalWebProxy({
      webDistDir,
      getTargetServerUrl: () => "http://127.0.0.1:9",
    });
    try {
      for (const path of [
        "/../secret.txt",
        "/%2e%2e/secret.txt",
        "/..%2fsecret.txt",
        "/assets/../../secret.txt",
      ]) {
        const response = await httpGetPath(proxy.url, path);
        expect(response.status).toBe(403);
        expect(response.body).not.toContain("TOP-SECRET-OUTSIDE-DIST");
      }
    } finally {
      await proxy.close();
    }
  });
});

describe("startLocalWebProxy — reverse proxy", () => {
  it("forwards /api/*, /health, /ready with headers, query, body, and upstream status", async () => {
    const upstream = await startUpstream((req, res, body) => {
      if (req.url === "/api/v2/status") {
        res.writeHead(418, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ teapot: true }));
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          method: req.method,
          url: req.url,
          host: req.headers.host,
          origin: req.headers.origin,
          referer: req.headers.referer,
          authorization: req.headers.authorization,
          contentType: req.headers["content-type"],
          body,
        }),
      );
    });
    const proxy = await startLocalWebProxy({
      webDistDir,
      getTargetServerUrl: () => upstream.url,
    });
    try {
      const getResponse = await fetch(`${proxy.url}/api/v2/things?q=1`, {
        headers: {
          Authorization: "Bearer test-token",
          "Content-Type": "application/json",
          Origin: proxy.url,
          Referer: `${proxy.url}/#/chat`,
        },
      });
      expect(getResponse.status).toBe(200);
      const getJson = (await getResponse.json()) as Record<string, unknown>;
      expect(getJson.method).toBe("GET");
      expect(getJson.url).toBe("/api/v2/things?q=1");
      expect(getJson.authorization).toBe("Bearer test-token");
      expect(getJson.contentType).toBe("application/json");
      expect(getJson.host).toBe(new URL(upstream.url).host);
      expect(getJson.origin).toBe(new URL(upstream.url).origin);
      expect(getJson.referer).toBe(`${new URL(upstream.url).origin}/#/chat`);

      const postResponse = await fetch(`${proxy.url}/api/v2/echo`, {
        method: "POST",
        headers: { "Content-Type": "text/plain", Authorization: "Bearer post-token" },
        body: "hello-body",
      });
      const postJson = (await postResponse.json()) as Record<string, unknown>;
      expect(postJson.method).toBe("POST");
      expect(postJson.body).toBe("hello-body");
      expect(postJson.authorization).toBe("Bearer post-token");

      const health = await fetch(`${proxy.url}/health`);
      const healthJson = (await health.json()) as Record<string, unknown>;
      expect(healthJson.url).toBe("/health");

      const ready = await fetch(`${proxy.url}/ready`);
      const readyJson = (await ready.json()) as Record<string, unknown>;
      expect(readyJson.url).toBe("/ready");

      const teapot = await fetch(`${proxy.url}/api/v2/status`);
      expect(teapot.status).toBe(418);
      expect(await teapot.json()).toEqual({ teapot: true });
    } finally {
      await proxy.close();
      await upstream.close();
    }
  });

  it("streams SSE chunk-by-chunk through /api/v2 without buffering", async () => {
      const holder: { sendSecond: (() => void) | null } = { sendSecond: null };
    const upstream = await startUpstream((_req, res) => {
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
      });
      res.write("data: first\n\n");
      holder.sendSecond = () => {
        res.write("data: second\n\n");
        res.end();
      };
    });
    const proxy = await startLocalWebProxy({
      webDistDir,
      getTargetServerUrl: () => upstream.url,
    });
    try {
      let received = "";
      let sawFirst: (() => void) | null = null;
      const firstChunk = new Promise<void>((resolve) => {
        sawFirst = resolve;
      });
      const finished = new Promise<void>((resolve, reject) => {
        const req = httpGet(`${proxy.url}/api/v2/stream`, (res) => {
          expect(res.statusCode).toBe(200);
          expect(res.headers["content-type"]).toContain("text/event-stream");
          res.setEncoding("utf8");
          res.on("data", (chunk: string) => {
            received += chunk;
            if (received.includes("data: first")) sawFirst?.();
          });
          res.on("end", () => resolve());
          res.on("error", reject);
        });
        req.on("error", reject);
      });

      await withTimeout(firstChunk, 4000, "first SSE chunk should arrive before upstream closes");
      expect(received).toContain("data: first");
      holder.sendSecond?.();
      await withTimeout(finished, 4000, "SSE stream should finish");
      expect(received).toContain("data: second");
    } finally {
      await proxy.close();
      await upstream.close();
    }
  });

  it("returns 502 JSON on upstream connection errors", async () => {
    const dead = await startUpstream((_req, res) => res.end("ok"));
    await dead.close();
    const proxy = await startLocalWebProxy({
      webDistDir,
      getTargetServerUrl: () => dead.url,
    });
    try {
      const response = await fetch(`${proxy.url}/api/v2/unreachable`);
      expect(response.status).toBe(502);
      const json = (await response.json()) as Record<string, unknown>;
      expect(json.error).toBe("proxy_error");
      expect(typeof json.message).toBe("string");
    } finally {
      await proxy.close();
    }
  });

  it("returns 502 JSON when the target URL is invalid", async () => {
    const proxy = await startLocalWebProxy({
      webDistDir,
      getTargetServerUrl: () => "not a valid url",
    });
    try {
      const response = await fetch(`${proxy.url}/api/v2/x`);
      expect(response.status).toBe(502);
      const json = (await response.json()) as Record<string, unknown>;
      expect(json.error).toBe("proxy_error");
    } finally {
      await proxy.close();
    }
  });
});
