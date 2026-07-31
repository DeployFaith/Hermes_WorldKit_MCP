from __future__ import annotations

import asyncio
import sys

from worldkit_mcp.bridge import BridgeServer
from worldkit_mcp.config import Config
from worldkit_mcp.server import build_server


async def run(config: Config) -> None:
    """Run the localhost editor bridge alongside FastMCP's stdio transport."""
    bridge = BridgeServer(
        token=config.token,
        project_root=config.project_root,
        host=config.host,
        port=config.port,
        request_timeout=config.request_timeout,
    )
    await bridge.start()
    server = build_server(bridge)
    try:
        await server.run_stdio_async()
    finally:
        await bridge.stop()


def main() -> None:
    """Validate environment configuration and start the WorldKit MCP process."""
    try:
        config = Config.from_env()
    except (ValueError, TypeError) as error:
        print(f"worldkit-mcp configuration error: {error}", file=sys.stderr)
        raise SystemExit(2) from error
    asyncio.run(run(config))


if __name__ == "__main__":
    main()
