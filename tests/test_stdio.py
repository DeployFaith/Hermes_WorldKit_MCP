from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

from conftest import PROTOCOL_VERSION, TEST_TOKEN, FakeGodotClient
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from websockets.asyncio.client import ClientConnection

from worldkit_mcp.server import TOOL_NAMES


def _free_local_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _parameters(executable: Path, project_root: Path, port: int) -> StdioServerParameters:
    return StdioServerParameters(
        command=str(executable),
        args=[],
        env={
            "WORLDKIT_MCP_TOKEN": TEST_TOKEN,
            "WORLDKIT_PROJECT_ROOT": str(project_root),
            "WORLDKIT_MCP_WS_PORT": str(port),
        },
    )


async def test_real_stdio_server_lists_and_calls_tools(tmp_path: Path):
    executable = Path(__file__).parents[1] / ".venv" / "bin" / "worldkit-mcp"
    parameters = _parameters(executable, tmp_path, 0)

    async with stdio_client(parameters) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            listed = await session.list_tools()
            status = await session.call_tool("worldkit_status", {})
            unavailable = await session.call_tool("worldkit_scene_summary", {})

    assert {tool.name for tool in listed.tools} == set(TOOL_NAMES)
    assert status.isError is False
    assert status.structuredContent is not None
    assert status.structuredContent["ok"] is True
    assert status.structuredContent["data"]["connected"] is False
    assert unavailable.isError is True
    assert unavailable.structuredContent is not None
    assert unavailable.structuredContent["code"] == "BRIDGE_UNAVAILABLE"


async def test_real_stdio_tool_round_trip_through_fake_godot(tmp_path: Path):
    executable = Path(__file__).parents[1] / ".venv" / "bin" / "worldkit-mcp"
    port = _free_local_port()
    parameters = _parameters(executable, tmp_path, port)

    async def handler(
        message: dict[str, Any], _websocket: ClientConnection
    ) -> dict[str, Any]:
        return {
            "type": "response",
            "protocol_version": PROTOCOL_VERSION,
            "request_id": message["request_id"],
            "ok": True,
            "code": "OK",
            "message": "Request completed.",
            "data": {
                "scene_path": "res://world.tscn",
                "scene_token": "scene-token",
                "node_count": 2,
            },
        }

    async with stdio_client(parameters) as (reader, writer):
        client = FakeGodotClient(f"ws://127.0.0.1:{port}", TEST_TOKEN, tmp_path, handler)
        for attempt in range(20):
            try:
                await client.connect()
                break
            except OSError:
                if attempt == 19:
                    raise
                await asyncio.sleep(0.05)
        try:
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                result = await session.call_tool("worldkit_scene_summary", {})
        finally:
            await client.close()

    assert result.isError is False
    assert result.structuredContent is not None
    assert result.structuredContent["ok"] is True
    assert result.structuredContent["data"] == {
        "scene_path": "res://world.tscn",
        "scene_token": "scene-token",
        "node_count": 2,
    }
