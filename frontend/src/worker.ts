// Worker entry for the OpenOctopus frontend deployment.
//
// The Server owns these paths even when the browser app is served from
// Cloudflare:
// - /api/* and /health: browser API requests
// - /install.sh and /install.ps1: generated pairing/install scripts
// - /ws/*: Client device WebSocket upgrades (/ws/device)
// All other requests are served from the static assets directory (see
// wrangler.jsonc), which keeps the SPA same-origin (no CORS needed).
//
// The Server origin comes from the Worker environment (ORIGIN) instead of
// source code so a personal hostname never ships in the repository or the
// client bundle. A missing value fails closed with a clear 503.

interface AssetsBinding {
	fetch(request: Request): Promise<Response>;
}

interface Env {
	ASSETS: AssetsBinding;
	/** Public base URL of the OpenOctopus Server (for example https://octopus.example.com). */
	ORIGIN?: string;
}

export function isServerPath(pathname: string): boolean {
	return (
		pathname === "/api" ||
		pathname.startsWith("/api/") ||
		pathname === "/health" ||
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

		const origin = serverOrigin(env.ORIGIN);
		if (origin === null) {
			return new Response("OpenOctopus Server origin is not configured", {
				status: 503,
				headers: { "Content-Type": "text/plain; charset=utf-8" },
			});
		}

		const forwarded = new Request(origin + url.pathname + url.search, request);
		// Keep the original browser origin available to the Server so generated
		// pairing commands and OAuth callbacks use the public entry point even
		// though the Worker connects to the Server through its own hostname.
		forwarded.headers.set("X-Forwarded-Host", url.host);
		forwarded.headers.set("X-Forwarded-Proto", url.protocol.replace(":", ""));
		return fetch(forwarded);
	},
};
