/**
 * Configurable stdio MCP server used by the local `mcp.json` tests.
 * `MCP_TEST_LABEL` changes tool output so reload reconnect behavior is
 * observable.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

const label = process.env.MCP_TEST_LABEL ?? "local";
const server = new McpServer({ name: `config-test-${label}`, version: "0.1.0" });

server.registerTool(
  "echo_text",
  {
    description: `Echo text back from the ${label} server.`,
    inputSchema: { text: z.string() },
  },
  async ({ text }) => ({
    content: [{ type: "text", text: JSON.stringify({ echo: text, label }) }],
  }),
);

server.registerTool(
  "add_numbers",
  {
    description: `Add two numbers in the ${label} server.`,
    inputSchema: { a: z.number(), b: z.number() },
  },
  async ({ a, b }) => ({
    content: [{ type: "text", text: JSON.stringify({ sum: a + b, label }) }],
  }),
);

const transport = new StdioServerTransport();
await server.connect(transport);
