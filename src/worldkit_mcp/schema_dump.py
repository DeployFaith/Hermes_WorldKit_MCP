from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from worldkit_mcp.bridge import BridgeServer
from worldkit_mcp.server import build_server


async def dump_schemas() -> list[dict[str, Any]]:
    """Build the server and return serializable generated tool metadata."""
    bridge = BridgeServer("schema-only-token-00000000000000000000000000", Path.cwd(), port=0)
    tools = await build_server(bridge).list_tools()
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.inputSchema,
            "outputSchema": tool.outputSchema,
        }
        for tool in tools
    ]


def main() -> None:
    """Print generated FastMCP tool schemas for strict-client review."""
    print(json.dumps(asyncio.run(dump_schemas()), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
