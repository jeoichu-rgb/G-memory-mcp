#!/usr/bin/env python3
"""Verify MCP initialize, notification, paginated tools/list and optional call."""
import argparse
import json
import urllib.error
import urllib.request


def check(url, call_tool=None):
    session = None
    protocol = "2024-11-05"
    request_id = 0

    def request(method, params=None, notification=False):
        nonlocal session, protocol, request_id
        request_id += 1
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notification:
            payload["id"] = request_id
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": protocol}
        if session:
            headers["Mcp-Session-Id"] = session
        req = urllib.request.Request(url, json.dumps(payload).encode(), headers)
        with urllib.request.urlopen(req, timeout=15) as response:
            session = response.headers.get("Mcp-Session-Id", session)
            if notification:
                return None
            if "text/event-stream" in response.headers.get("Content-Type", ""):
                data = []
                for raw in response:
                    line = raw.decode().rstrip("\r\n")
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip())
                    elif not line and data:
                        message = json.loads("\n".join(data))
                        data = []
                        if message.get("id") == request_id:
                            break
                else:
                    raise RuntimeError("SSE ended without a JSON-RPC response")
            else:
                message = json.load(response)
            if message.get("id") != request_id or "result" not in message:
                raise RuntimeError(f"MCP {method} failed: {message.get('error', 'invalid response')}")
            return message["result"]

    try:
        result = request("initialize", {
            "protocolVersion": protocol, "capabilities": {},
            "clientInfo": {"name": "stock-http-check", "version": "1.0"},
        })
        protocol = result["protocolVersion"]
        request("notifications/initialized", notification=True)
        tools, cursors, cursor = [], set(), None
        while True:
            page = request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(page["tools"])
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if cursor in cursors:
                raise RuntimeError("Repeated tools/list cursor")
            cursors.add(cursor)
        if not tools:
            raise RuntimeError("MCP returned an empty tool list")
        print(f"MCP initialize OK; protocol={protocol}; tools/list OK ({len(tools)} tools)")
        if call_tool:
            result = request("tools/call", {"name": call_tool, "arguments": {}})
            if result.get("isError"):
                raise RuntimeError(f"tools/call {call_tool} returned isError")
            print(f"tools/call {call_tool} OK")
    finally:
        if session:
            req = urllib.request.Request(url, method="DELETE", headers={
                "Mcp-Session-Id": session, "MCP-Protocol-Version": protocol,
                "Accept": "application/json, text/event-stream",
            })
            try:
                with urllib.request.urlopen(req, timeout=5):
                    pass
            except (OSError, urllib.error.HTTPError):
                pass  # Some stateless servers do not implement DELETE.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--call-tool", help="Optional tool accepting empty arguments")
    args = parser.parse_args()
    try:
        check(args.url, args.call_tool)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        parser.exit(1, f"MCP check failed: {exc}\n")
