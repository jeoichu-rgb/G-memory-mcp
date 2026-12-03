"""Convert legacy URL-only MCP entries to Claude Code transport configs."""

from urllib.parse import urlsplit


def normalize_claude_mcp_server(config: dict) -> dict:
    """Fill a missing transport without changing explicit types or credentials.

    Older gateway configs store only a URL. Claude Code needs an explicit
    transport, and v2.1.150 cannot fall back from HTTP to legacy SSE. Infer SSE
    only from the endpoint path, never from a token or query string. Custom SSE
    endpoints must specify their type explicitly.
    """
    result = dict(config)
    if not result.get("type") and result.get("url"):
        path = urlsplit(result["url"]).path.rstrip("/")
        result["type"] = "sse" if path.endswith("/sse") else "http"
    return result
