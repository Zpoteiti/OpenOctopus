/**
 * Local desktop web proxy: serves the shared apps/web static build from a
 * loopback-only HTTP server and reverse-proxies API traffic to the configured
 * OvO server.
 *
 * Why: loading the desktop UI over `http://127.0.0.1:<port>` (instead of
 * `file://`) gives a normal secure-ish web origin for relative `/api/v2`
 * requests + streaming SSE, while still keeping the renderer sandboxed
 * (contextIsolation + no nodeIntegration + sandbox).
 *
 * Pure Node (`http.createServer` bound strictly to 127.0.0.1 port 0) so it is
 * unit-testable without Electron.
 */

import { createReadStream, existsSync, statSync } from "node:fs";
import {
  createServer,
  request as httpRequest,
  type IncomingMessage,
  type ServerResponse,
} from "node:http";
import { request as httpsRequest } from "node:https";
import type { AddressInfo } from "node:net";
import { extname, resolve, sep } from "node:path";

export interface LocalWebProxyOptions {
  webDistDir: string;
  getTargetServerUrl: () => string;
}

export interface LocalWebProxy {
  url: string;
  port: number;
  close(): Promise<void>;
}

const MIME_TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".json": "application/json; charset=utf-8",
  ".ico": "image/x-icon",
  ".map": "application/json; charset=utf-8",
};

function sendJson(
  res: ServerResponse,
  status: number,
  body: Record<string, unknown>,
): void {
  if (res.headersSent) {
    res.end();
    return;
  }
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(payload),
  });
  res.end(payload);
}

function isProxiedPath(rawPath: string): boolean {
  return (
    rawPath === "/health" ||
    rawPath === "/ready" ||
    rawPath === "/api" ||
    rawPath.startsWith("/api/")
  );
}

function serveStatic(
  req: IncomingMessage,
  res: ServerResponse,
  rawPath: string,
  webDistDir: string,
): void {
  const root = resolve(webDistDir);

  let decoded: string;
  try {
    decoded = decodeURIComponent(rawPath);
  } catch {
    sendJson(res, 400, { error: "bad_request", message: "invalid URL encoding" });
    return;
  }
  if (decoded.includes("\0")) {
    sendJson(res, 403, { error: "forbidden", message: "invalid path" });
    return;
  }

  const rel = decoded.replace(/^\/+/, "");
  let candidate = resolve(root, rel);
  if (candidate === root) {
    candidate = resolve(root, "index.html");
  }
  if (!candidate.startsWith(root + sep)) {
    sendJson(res, 403, { error: "forbidden", message: "path traversal rejected" });
    return;
  }

  let filePath: string | null = null;
  try {
    const stat = statSync(candidate);
    if (stat.isFile()) {
      filePath = candidate;
    } else if (stat.isDirectory()) {
      const indexCandidate = resolve(candidate, "index.html");
      if (indexCandidate.startsWith(root + sep) && existsSync(indexCandidate)) {
        filePath = indexCandidate;
      }
    }
  } catch {
    filePath = null;
  }

  // SPA fallback for non-API, non-file routes.
  if (!filePath) {
    const fallback = resolve(root, "index.html");
    if (existsSync(fallback)) filePath = fallback;
  }
  if (!filePath) {
    sendJson(res, 404, { error: "not_found", message: "file not found" });
    return;
  }

  let size = 0;
  try {
    size = statSync(filePath).size;
  } catch {
    sendJson(res, 404, { error: "not_found", message: "file not found" });
    return;
  }
  const ext = extname(filePath).toLowerCase();
  const contentType = MIME_TYPES[ext] ?? "application/octet-stream";
  res.writeHead(200, {
    "Content-Type": contentType,
    "Content-Length": size,
  });
  if (req.method === "HEAD") {
    res.end();
    return;
  }
  const stream = createReadStream(filePath);
  stream.on("error", () => {
    if (!res.headersSent) {
      sendJson(res, 500, { error: "read_error", message: "failed to read file" });
    } else {
      res.destroy();
    }
  });
  stream.pipe(res);
}

function proxyRequest(
  req: IncomingMessage,
  res: ServerResponse,
  rawUrl: string,
  options: LocalWebProxyOptions,
): void {
  let target: URL;
  try {
    target = new URL(options.getTargetServerUrl());
  } catch (error) {
    sendJson(res, 502, {
      error: "proxy_error",
      message: error instanceof Error ? error.message : "invalid target server URL",
    });
    return;
  }

  const isHttps = target.protocol === "https:";
  const headers: Record<string, string | string[] | undefined> = {
    ...req.headers,
  };
  // Set upstream Host explicitly and rewrite loopback Origin/Referer so
  // Cloudflare Workers / FastAPI origin checks see the target origin.
  headers.host = target.host;
  if (
    typeof headers.origin === "string" &&
    headers.origin.startsWith("http://127.0.0.1:")
  ) {
    headers.origin = target.origin;
  }
  if (
    typeof headers.referer === "string" &&
    headers.referer.startsWith("http://127.0.0.1:")
  ) {
    try {
      const refUrl = new URL(headers.referer);
      headers.referer = `${target.origin}${refUrl.pathname}${refUrl.search}${refUrl.hash}`;
    } catch {
      headers.referer = target.origin;
    }
  }

  const requestFn = isHttps ? httpsRequest : httpRequest;
  const proxyReq = requestFn(
    {
      protocol: target.protocol,
      hostname: target.hostname,
      port: target.port || (isHttps ? 443 : 80),
      method: req.method,
      path: rawUrl,
      headers,
    },
    (proxyRes) => {
      res.writeHead(proxyRes.statusCode ?? 502, proxyRes.headers);
      if (typeof res.flushHeaders === "function") res.flushHeaders();
      // Pipe directly: SSE (`text/event-stream`) streams chunk-by-chunk with
      // zero buffering.
      proxyRes.pipe(res);
      proxyRes.on("error", () => {
        res.destroy();
      });
    },
  );

  proxyReq.on("error", (error) => {
    if (!res.headersSent) {
      sendJson(res, 502, {
        error: "proxy_error",
        message: error instanceof Error ? error.message : "upstream error",
      });
    } else {
      res.destroy();
    }
  });

  req.on("aborted", () => {
    proxyReq.destroy();
  });
  res.on("close", () => {
    if (!res.writableEnded) proxyReq.destroy();
  });

  req.pipe(proxyReq);
}

export async function startLocalWebProxy(
  options: LocalWebProxyOptions,
): Promise<LocalWebProxy> {
  const server = createServer((req, res) => {
    try {
      const rawUrl = req.url ?? "/";
      const queryIndex = rawUrl.indexOf("?");
      const rawPath = queryIndex >= 0 ? rawUrl.slice(0, queryIndex) : rawUrl;

      if (isProxiedPath(rawPath)) {
        proxyRequest(req, res, rawUrl, options);
        return;
      }

      if (req.method !== "GET" && req.method !== "HEAD") {
        sendJson(res, 405, { error: "method_not_allowed", message: "method not allowed" });
        return;
      }
      serveStatic(req, res, rawPath, options.webDistDir);
    } catch (error) {
      sendJson(res, 500, {
        error: "internal_error",
        message: error instanceof Error ? error.message : "internal error",
      });
    }
  });

  await new Promise<void>((resolveListen, rejectListen) => {
    server.once("error", rejectListen);
    server.listen(0, "127.0.0.1", () => {
      server.removeListener("error", rejectListen);
      resolveListen();
    });
  });

  const address = server.address() as AddressInfo | null;
  if (!address || typeof address === "string") {
    await new Promise<void>((resolveClose) => server.close(() => resolveClose()));
    throw new Error("failed to bind local web proxy");
  }

  const port = address.port;
  let closed = false;
  return {
    url: `http://127.0.0.1:${port}`,
    port,
    close: () => {
      if (closed) return Promise.resolve();
      closed = true;
      return new Promise<void>((resolveClose, rejectClose) => {
        server.close((error) => {
          if (error) rejectClose(error);
          else resolveClose();
        });
        server.closeAllConnections?.();
      });
    },
  };
}
