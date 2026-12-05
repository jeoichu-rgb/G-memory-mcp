"""Read-only Palace memory search for the OmniDimen Claude Code profile."""

import os

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("palace-search")


@mcp.tool()
async def search(keyword: str) -> str:
    """Search existing Palace memories by keyword."""
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.post(
            "http://127.0.0.1:3000/thunder-model/search",
            headers={"Authorization": "Bearer " + os.environ["PALACE_MODEL_BRIDGE_KEY"]},
            json={"keyword": keyword[:200]},
        )
        response.raise_for_status()
        return response.json().get("report") or "没有找到相关记忆。"


if __name__ == "__main__":
    mcp.run()
