// Worker entry for the OpenOctopus frontend deployment.
//
// /api/* and /health requests are proxied to the OpenOctopus server so the SPA
// can keep using same-origin relative paths (no CORS). Every other request is
// served from the static assets directory (see wrangler.jsonc).

const ORIGIN = "https://aliyun-ph.tail9bf13f.ts.net";

interface AssetsBinding {
	fetch(request: Request): Promise<Response>;
}

interface Env {
	ASSETS: AssetsBinding;
}

export default {
	async fetch(request: Request, env: Env): Promise<Response> {
		const url = new URL(request.url);
		const isApi = url.pathname === "/api" || url.pathname.startsWith("/api/");
		if (isApi || url.pathname === "/health") {
			const target = ORIGIN + url.pathname + url.search;
			return fetch(new Request(target, request));
		}
		return env.ASSETS.fetch(request);
	},
};