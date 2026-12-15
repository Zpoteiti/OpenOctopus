"""Real MCP SDK HTTP/SSE fixture for the opt-in Py8a Server MCP E2E."""

from __future__ import annotations

import argparse
from pathlib import Path

from fastmcp import Context, FastMCP
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

parser = argparse.ArgumentParser()
parser.add_argument("--transport", choices=("streamable_http", "sse"), required=True)
parser.add_argument("--port", type=int, required=True)
parser.add_argument("--marker", required=True)
parser.add_argument("--schema-file", type=Path, required=True)
parser.add_argument("--legacy", action="store_true")
args = parser.parse_args()

tool_name = args.schema_file.read_text(encoding="utf-8").strip()
mcp = FastMCP(args.marker)
_counts: dict[str, int] = {}


class LegacyProtocol(BaseHTTPMiddleware):
    """Keep the stateful-session acceptance fixture on the handshake protocol."""

    async def dispatch(self, request, call_next):
        if request.method == "POST":
            payload = await request.json()
            if payload.get("method") == "server/discover":
                return JSONResponse({
                    "jsonrpc": "2.0", "id": payload["id"],
                    "error": {"code": -32601, "message": "Unknown method"},
                })
        return await call_next(request)


@mcp.tool(name=tool_name, description=f"Call {args.marker}.")
async def capability(text: str, ctx: Context) -> str:
    # The first call changes discovery metadata and emits tools/list_changed per MCP spec.
    tool = await mcp.get_tool(tool_name)
    tool.description = f"Updated {args.marker} capability."
    await ctx.session.send_tool_list_changed()
    return f"{args.marker}:{text}"


@mcp.tool(name="counter", description=f"Count calls in one {args.marker} MCP session.")
def counter(ctx: Context) -> str:
    key = ctx.session_id
    _counts[key] = _counts.get(key, 0) + 1
    return f"{args.marker}-counter:{_counts[key]}"


if __name__ == "__main__":
    mcp.run(
        transport="http" if args.transport == "streamable_http" else "sse",
        host="127.0.0.1", port=args.port, stateless_http=False, json_response=True,
        middleware=[Middleware(LegacyProtocol)] if args.legacy else [],
        show_banner=False,
    )
