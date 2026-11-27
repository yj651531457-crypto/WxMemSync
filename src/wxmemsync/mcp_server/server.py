# -*- coding: utf-8 -*-
"""Zero-dependency stdio JSON-RPC 2.0 MCP Server for WxMemSync."""
from __future__ import annotations

import argparse
import io
import json
import os
import sys

from .tools import TOOL_SCHEMAS, MemoryToolkit

PROTOCOL_VERSION = "2024-11-05"


class MCPStdioServer:
    """Handles MCP JSON-RPC 2.0 requests strictly over stdin/stdout (logs to stderr)."""

    def __init__(self, bootstrap_path: str):
        self.toolkit = MemoryToolkit(bootstrap_path)

    def _call_tool(self, name: str, args: dict) -> dict:
        fn_map = {
            "list_sessions": self.toolkit.list_sessions,
            "search_messages": self.toolkit.search_messages,
            "get_message_context": self.toolkit.get_message_context,
            "get_session_timeline": self.toolkit.get_session_timeline,
            "get_file_record": self.toolkit.get_file_record,
            "get_sync_status": self.toolkit.get_sync_status,
        }
        fn = fn_map.get(name)
        if fn is None:
            raise KeyError(f"Unknown tool: {name}")
        return fn(**(args or {}))

    def handle_message(self, req: dict) -> dict | None:
        req_id = req.get("id")
        method = req.get("method") or ""
        params = req.get("params") or {}

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        try:
            if method == "initialize":
                client_proto = params.get("protocolVersion") or PROTOCOL_VERSION
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "wxmemsync", "version": "1.0.0"},
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_SCHEMAS}}
            if method == "tools/call":
                name = params.get("name") or ""
                arguments = params.get("arguments") or {}
                try:
                    data = self._call_tool(name, arguments)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(data, ensure_ascii=False, indent=2),
                                }
                            ],
                            "isError": False,
                        },
                    }
                except Exception as exc:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Error: {exc}"}],
                            "isError": True,
                        },
                    }
            if req_id is None:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            if req_id is None:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def serve(self, stdin=None, stdout=None) -> int:
        in_stream = stdin or io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        out_stream = stdout or io.TextIOWrapper(
            sys.stdout.buffer, encoding="utf-8", errors="replace", write_through=True
        )
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                sys.stderr.write(f"[wxmemsync-mcp] invalid JSON: {exc}\n")
                sys.stderr.flush()
                continue
            resp = self.handle_message(req)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="WxMemSync stdio MCP Server")
    ap.add_argument(
        "--bootstrap",
        default=os.environ.get("WXMEM_BOOTSTRAP") or os.path.join(os.getcwd(), "local_bootstrap.json"),
    )
    args = ap.parse_args(argv)
    return MCPStdioServer(args.bootstrap).serve()


if __name__ == "__main__":
    sys.exit(main())
