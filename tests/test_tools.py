from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult

from worldkit_mcp.bridge import BridgeError
from worldkit_mcp.server import BRIDGE_METHODS, TOOL_NAMES, ToolService, build_server


class StubBridge:
    def __init__(self) -> None:
        self.connected = True
        self.project_root = "/tmp/worldkit"
        self.client_capabilities = list(BRIDGE_METHODS)
        self.last_request: tuple[str, dict[str, Any]] | None = None

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "project_root": self.project_root,
            "client": "godot-editor",
        }

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.last_request = (method, params)
        if method == "scene_summary":
            raise BridgeError("REQUEST_TIMEOUT", "Timed out.", "req-9")
        return {
            "ok": True,
            "code": "OK",
            "message": "Request completed.",
            "request_id": "req-1",
            "data": {"method": method, **params},
        }


def _contains_anyof(value: Any) -> bool:
    if isinstance(value, dict):
        return "anyOf" in value or any(_contains_anyof(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_anyof(item) for item in value)
    return False


async def test_fastmcp_lists_exact_tools_with_strict_contracts_and_annotations():
    server = build_server(StubBridge())

    assert isinstance(server, FastMCP)
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == set(TOOL_NAMES)
    for tool in tools:
        assert tool.description
        assert tool.outputSchema is not None
        assert tool.outputSchema["type"] == "object"
        assert set(tool.outputSchema["required"]) == {
            "ok",
            "code",
            "message",
            "request_id",
            "data",
        }
        assert tool.annotations is not None
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is False
        assert not _contains_anyof(tool.inputSchema)
        assert not _contains_anyof(tool.outputSchema)

    select_tool = next(tool for tool in tools if tool.name == "worldkit_select_node")
    assert select_tool.inputSchema["required"] == ["node_path", "expected_scene_token"]
    assert select_tool.inputSchema["properties"]["node_path"]["type"] == "string"
    assert select_tool.inputSchema["properties"]["expected_scene_token"]["type"] == "string"
    assert select_tool.annotations.readOnlyHint is False

    read_tools = [tool for tool in tools if tool.name != "worldkit_select_node"]
    assert all(tool.annotations is not None for tool in read_tools)
    assert all(tool.annotations.readOnlyHint is True for tool in read_tools if tool.annotations)


async def test_status_is_structured_even_when_bridge_is_disconnected():
    bridge = StubBridge()
    bridge.connected = False
    service = ToolService(bridge)

    result = await service.worldkit_status()

    assert result["ok"] is True
    assert result["code"] == "OK"
    assert result["data"]["connected"] is False
    assert result["request_id"] == "local"


async def test_bridge_error_becomes_sdk_native_tool_error_with_structured_code():
    service = ToolService(StubBridge())

    result = await service.worldkit_scene_summary()

    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert result.structuredContent == {
        "ok": False,
        "code": "REQUEST_TIMEOUT",
        "message": "Timed out.",
        "request_id": "req-9",
        "data": {},
    }


async def test_select_node_forwards_path_and_exact_scene_token():
    bridge = StubBridge()
    service = ToolService(bridge)

    result = await service.worldkit_select_node("District/Building/Door", "scene-123")

    assert result["ok"] is True
    assert bridge.last_request == (
        "select_node",
        {
            "node_path": "District/Building/Door",
            "expected_scene_token": "scene-123",
        },
    )


async def test_selection_scope_error_is_preserved_as_native_error(bridge, responding_client):
    service = ToolService(bridge)

    result = await service.worldkit_select_node("../OtherScene/Secret", "scene-token")

    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert result.structuredContent is not None
    assert result.structuredContent["code"] == "NODE_OUTSIDE_EDITED_SCENE"
    assert result.structuredContent["request_id"]
