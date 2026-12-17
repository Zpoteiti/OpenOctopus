// Worker entry for the OpenOctopus frontend deployment.
//
// The Server owns these paths even when the browser app is served from
// Cloudflare:
// - /api/* and /health: browser API requests
// - /install.sh and /install.ps1: generated pairing/install scripts
// - /ws/*: Client device WebSocket upgrades (/ws/device)
// All other requests are served from the static assets directory (see
// wrangler.jsonc), which keeps the SPA same-origin (no CORS needed).

export const ORIGIN = "https://aliyun-ph.tail9bf13f.ts.net";

interface AssetsBinding {
	fetch(request: Request): Promise<Response>;
}

interface Env {
	ASSETS: AssetsBinding;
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

export default {
	async fetch(request: Request, env: Env): Promise<Response> {
		const url = new URL(request.url);
		if (isServerPath(url.pathname)) {
			const target = ORIGIN + url.pathname + url.search;
			return fetch(new Request(target, request));
		}
		return env.ASSETS.fetch(request);
	},
};
