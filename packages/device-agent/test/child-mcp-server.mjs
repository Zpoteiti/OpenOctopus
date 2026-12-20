/**
 * Minimal stdio MCP child server used by DeviceMcpManager mount tests —
 * stands in for Freefall (`freefall mcp`) without bundling any source.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

const server = new McpServer({ name: "child-demo", version: "0.1.0" });

server.registerTool(
  "child_echo",
  { description: "Echo text back.", inputSchema: { text: z.string() } },
  async ({ text }) => ({
    content: [{ type: "text", text: JSON.stringify({ echo: text }) }],
  }),
);

server.registerTool(
  "freefall_click",
  {
    description: "Click at coordinates (Freefall stand-in).",
    inputSchema: { x: z.number(), y: z.number() },
  },
  async ({ x, y }) => ({
    content: [{ type: "text", text: JSON.stringify({ clicked: { x, y }, engine: "freefall-demo" }) }],
  }),
);

const transport = new StdioServerTransport();
await server.connect(transport);