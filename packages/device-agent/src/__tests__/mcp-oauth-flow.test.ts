/**
 * End-to-end loopback OAuth 2.1 authorization against a real (test) remote
 * Streamable HTTP MCP server + OAuth 2.1 authorization server, using the
 * official SDK transports/auth orchestration through DeviceMcpManager.
 */

import { randomUUID } from "node:crypto";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";
import { z } from "zod";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { CommandExecutor } from "../command-executor";
import { FileExecutor } from "../file-executor";
import { saveMcpConfig } from "../mcp-config";
import { DeviceMcpManager } from "../mcp-manager";
import { FileOAuthSecretStore } from "../mcp-oauth";

async function readBody(req: IncomingMessage): Promise<string> {
  const chunks: Buffer[] = [];
  for await (const chunk of req) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
  }
  return Buffer.concat(chunks).toString("utf-8");
}

async function readJson(req: IncomingMessage): Promise<Record<string, unknown>> {
  const raw = await readBody(req);
  if (!raw.trim()) return {};
  const parsed: unknown = JSON.parse(raw);
  return typeof parsed === "object" && parsed !== null
    ? (parsed as Record<string, unknown>)
    : {};
}

function sendJson(res: ServerResponse, status: number, payload: unknown): void {
  const body = JSON.stringify(payload);
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.end(body);
}

interface FakeOAuthMcpServer {
  base: string;
  close: () => Promise<void>;
}

async function startFakeOAuthMcpServer(): Promise<FakeOAuthMcpServer> {
  const mcp = new McpServer({ name: "remote-oauth-test", version: "0.1.0" });
  mcp.registerTool(
    "remote_echo",
    {
      description: "Echo text from the remote OAuth-protected server.",
      inputSchema: { text: z.string() },
    },
    async ({ text }) => ({
      content: [{ type: "text", text: JSON.stringify({ echo: text, remote: true }) }],
    }),
  );
  const transport = new StreamableHTTPServerTransport({
    sessionIdGenerator: () => randomUUID(),
  });
  await mcp.connect(transport);

  let base = "";
  const httpServer = createServer((req, res) => {
    void (async () => {
      const url = new URL(req.url ?? "/", base || "http://127.0.0.1");
      if (url.pathname.startsWith("/.well-known/oauth-protected-resource")) {
        sendJson(res, 200, {
          resource: `${base}/mcp`,
          authorization_servers: [base],
        });
        return;
      }
      if (url.pathname === "/.well-known/oauth-authorization-server") {
        sendJson(res, 200, {
          issuer: base,
          authorization_endpoint: `${base}/authorize`,
          token_endpoint: `${base}/token`,
          registration_endpoint: `${base}/register`,
          response_types_supported: ["code"],
          grant_types_supported: ["authorization_code", "refresh_token"],
          token_endpoint_auth_methods_supported: ["none"],
          code_challenge_methods_supported: ["S256"],
        });
        return;
      }
      if (url.pathname === "/register" && req.method === "POST") {
        const body = await readJson(req);
        sendJson(res, 201, {
          ...body,
          client_id: "device-test-client",
          client_id_issued_at: Math.floor(Date.now() / 1000),
        });
        return;
      }
      if (url.pathname === "/token" && req.method === "POST") {
        const params = new URLSearchParams(await readBody(req));
        const grant = params.get("grant_type");
        if (
          grant === "authorization_code" &&
          params.get("code") === "test-auth-code" &&
          Boolean(params.get("code_verifier"))
        ) {
          sendJson(res, 200, {
            access_token: "valid-access-token",
            token_type: "Bearer",
            expires_in: 3600,
            refresh_token: "valid-refresh-token",
          });
          return;
        }
        if (grant === "refresh_token") {
          sendJson(res, 200, {
            access_token: "valid-access-token",
            token_type: "Bearer",
            expires_in: 3600,
            refresh_token: "valid-refresh-token",
          });
          return;
        }
        sendJson(res, 400, { error: "invalid_grant" });
        return;
      }
      if (url.pathname === "/mcp") {
        const authorization = req.headers.authorization ?? "";
        if (authorization !== "Bearer valid-access-token") {
          res.statusCode = 401;
          res.setHeader(
            "WWW-Authenticate",
            `Bearer resource_metadata="${base}/.well-known/oauth-protected-resource"`,
          );
          res.end();
          return;
        }
        if (req.method === "POST") {
          const parsed = await readJson(req);
          await transport.handleRequest(req, res, parsed);
          return;
        }
        await transport.handleRequest(req, res);
        return;
      }
      res.statusCode = 404;
      res.end();
    })().catch((error: unknown) => {
      if (!res.headersSent) {
        res.statusCode = 500;
      }
      res.end(error instanceof Error ? error.message : "server error");
    });
  });
  await new Promise<void>((resolve) => httpServer.listen(0, "127.0.0.1", () => resolve()));
  const address = httpServer.address();
  if (!address || typeof address === "string") {
    throw new Error("fake OAuth MCP server failed to bind");
  }
  base = `http://127.0.0.1:${address.port}`;
  return {
    base,
    close: async () => {
      await transport.close().catch(() => undefined);
      await mcp.close().catch(() => undefined);
      await new Promise<void>((resolve) => {
        httpServer.close(() => resolve());
        httpServer.closeAllConnections?.();
      });
    },
  };
}

describe("authorizeServer loopback OAuth 2.1 end-to-end", () => {
  let root: string;
  let configPath: string;
  let tokensPath: string;
  let fake: FakeOAuthMcpServer;
  let manager: DeviceMcpManager;

  beforeEach(async () => {
    root = await mkdtemp(path.join(tmpdir(), "ovo-oauth-flow-"));
    configPath = path.join(root, "mcp.json");
    tokensPath = path.join(root, "mcp-oauth-tokens.json");
    fake = await startFakeOAuthMcpServer();
    manager = new DeviceMcpManager({
      fileExecutor: new FileExecutor(root),
      commandExecutor: new CommandExecutor(root),
      mcpConfigPath: configPath,
      oauthSecretStore: new FileOAuthSecretStore(tokensPath),
      openExternalUrl: async (url) => {
        // Simulate the user approving in the browser: the authorization
        // server redirects to the loopback redirect_uri with code + state.
        const authUrl = new URL(url);
        const state = authUrl.searchParams.get("state") ?? "";
        const redirectUri = authUrl.searchParams.get("redirect_uri") ?? "";
        await fetch(
          `${redirectUri}?code=test-auth-code&state=${encodeURIComponent(state)}`,
        );
      },
    });
  });

  afterEach(async () => {
    await manager.closeAll();
    await fake.close();
    await rm(root, { recursive: true, force: true });
  });

  it("initial startup marks auth_required without hanging, then authorizeServer connects and persists tokens", async () => {
    saveMcpConfig(configPath, {
      mcpServers: {
        remote: { url: `${fake.base}/mcp`, oauth: true },
      },
    });

    // Non-interactive startup must never hang on redirect: status auth_required.
    await manager.loadFromConfig();
    const before = manager.listLocalServers().servers[0]!;
    expect(before.status).toBe("auth_required");
    expect(before.transport).toBe("http");
    expect(before.toolCount).toBe(0);
    expect(before.authUrl).toContain("state=");
    expect(JSON.stringify(manager.listLocalServers())).not.toContain("valid-access-token");

    const result = await manager.authorizeServer("remote", 10_000);
    expect(result.ok).toBe(true);
    expect(result.status).toBe("connected");
    expect(result.tools).toEqual(["remote_echo"]);

    const afterAuth = manager.listLocalServers().servers[0]!;
    expect(afterAuth.status).toBe("connected");
    expect(afterAuth.toolCount).toBe(1);
    expect(afterAuth.tools[0]).toMatchObject({
      name: "remote_echo",
      qualified_name: "remote__remote_echo",
    });
    expect(await manager.callTool("remote__remote_echo", { text: "hi" })).toEqual({
      echo: "hi",
      remote: true,
    });

    // Tokens persisted in the secret store (never in LocalServerInfo).
    const store = new FileOAuthSecretStore(tokensPath);
    const persisted = await store.load();
    expect(persisted.remote?.tokens?.access_token).toBe("valid-access-token");
    expect(persisted.remote?.clientInformation?.client_id).toBe("device-test-client");
    expect(JSON.stringify(manager.listLocalServers())).not.toContain("valid-access-token");

    // Reloading mcp.json reuses persisted tokens non-interactively.
    await manager.loadFromConfig();
    const reloaded = manager.listLocalServers().servers[0]!;
    expect(reloaded.status).toBe("connected");
    expect(reloaded.toolCount).toBe(1);
  });
});
