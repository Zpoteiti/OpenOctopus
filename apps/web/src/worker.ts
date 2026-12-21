// Cloudflare Worker entry for the OpenOctopus v2 web client.
//
// The ovo-server origin owns these paths even when static assets are served
// from Cloudflare:
// - /api/*, /health, /ready: browser API & readiness probes
// - /install.sh and /install.ps1: generated pairing/installer scripts
// - /ws/*: device WebSocket upgrades (/ws/device)
// Everything else falls through to the built SPA in ./dist (single-origin).

interface FetcherBinding {
  fetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response>;
}

interface Env {
  ASSETS: FetcherBinding;
  /** Workers VPC HTTP Service binding to ovo-server (preferred private tunnel). */
  OVO_ORIGIN?: FetcherBinding;
  /** Fallback public base URL of the ovo-server origin (e.g. https://origin.example). */
  ORIGIN?: string;
}

export function isServerPath(pathname: string): boolean {
  return (
    pathname === "/api" ||
    pathname.startsWith("/api/") ||
    pathname === "/health" ||
    pathname === "/ready" ||
    pathname === "/install.sh" ||
    pathname === "/install.ps1" ||
    pathname === "/ws" ||
    pathname.startsWith("/ws/")
  );
}

function serverOrigin(value: string | undefined): string | null {
  if (!value) return null;
  try {
    const parsed = new URL(value.trim());
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    if (!isServerPath(url.pathname)) {
      return env.ASSETS.fetch(request);
    }

    if (env.OVO_ORIGIN) {
      const forwarded = new Request(
        `http://${url.host}${url.pathname}${url.search}`,
        request,
      );
      // Preserve the public browser origin for generated pairing commands and OAuth callbacks.
      forwarded.headers.set("X-Forwarded-Host", url.host);
      forwarded.headers.set("X-Forwarded-Proto", url.protocol.replace(":", ""));
      return env.OVO_ORIGIN.fetch(forwarded);
    }

    const origin = serverOrigin(env.ORIGIN);
    if (origin === null) {
      return new Response("OpenOctopus Server origin is not configured", {
        status: 503,
        headers: { "Content-Type": "text/plain; charset=utf-8" },
      });
    }

    const forwarded = new Request(origin + url.pathname + url.search, request);
    // Preserve the public browser origin for generated pairing commands and OAuth callbacks.
    forwarded.headers.set("X-Forwarded-Host", url.host);
    forwarded.headers.set("X-Forwarded-Proto", url.protocol.replace(":", ""));
    return fetch(forwarded);
  },
};
