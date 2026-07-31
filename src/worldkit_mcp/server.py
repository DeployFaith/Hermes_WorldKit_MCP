from __future__ import annotations

import json
from typing import Any, Protocol, TypedDict, cast

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from worldkit_mcp.bridge import BridgeError

TOOL_NAMES = (
    "worldkit_status",
    "worldkit_capabilities",
    "worldkit_scene_summary",
    "worldkit_selected_nodes",
    "worldkit_select_node",
)
BRIDGE_METHODS = (
    "status",
    "capabilities",
    "scene_summary",
    "selected_nodes",
    "select_node",
)


class ToolResult(TypedDict):
    """Stable structured result envelope shared by all five tools."""

    ok: bool
    code: str
    message: str
    request_id: str
    data: dict[str, Any]


class Bridge(Protocol):
    connected: bool
    client_capabilities: list[str]

    def status(self) -> dict[str, Any]: ...

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]: ...


class ToolService:
    """Narrow, structured MCP facade over the editor bridge."""

    def __init__(self, bridge: Bridge) -> None:
        self.bridge = bridge

    async def worldkit_status(self) -> ToolResult:
        """Report whether the pinned WorldKit Godot editor bridge is connected."""
        return self._success("local", self.bridge.status())

    async def worldkit_capabilities(self) -> ToolResult:
        """List the safe WorldKit MCP tools and authenticated editor capabilities."""
        return self._success(
            "local",
            {
                "tools": list(TOOL_NAMES),
                "bridge_methods": list(BRIDGE_METHODS),
                "editor_capabilities": list(self.bridge.client_capabilities),
                "connected": self.bridge.connected,
            },
        )

    async def worldkit_scene_summary(self) -> ToolResult:
        """Summarize bounded nodes in the scene currently open for editing in Godot."""
        return await self._request("scene_summary", {})

    async def worldkit_selected_nodes(self) -> ToolResult:
        """List bounded selected nodes owned by the current edited scene."""
        return await self._request("selected_nodes", {})

    async def worldkit_select_node(
        self, node_path: str, expected_scene_token: str
    ) -> ToolResult:
        """Select a canonical relative node path only if the inspected scene token matches."""
        return await self._request(
            "select_node",
            {
                "node_path": node_path,
                "expected_scene_token": expected_scene_token,
            },
        )

    async def _request(self, method: str, params: dict[str, Any]) -> ToolResult:
        try:
            return cast(ToolResult, await self.bridge.request(method, params))
        except BridgeError as error:
            envelope: ToolResult = {
                "ok": False,
                "code": error.code,
                "message": error.message,
                "request_id": error.request_id,
                "data": {},
            }
            return cast(
                ToolResult,
                CallToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text=json.dumps(envelope, sort_keys=True),
                        )
                    ],
                    structuredContent=envelope,
                    isError=True,
                ),
            )

    @staticmethod
    def _success(request_id: str, data: dict[str, Any]) -> ToolResult:
        return {
            "ok": True,
            "code": "OK",
            "message": "Request completed.",
            "request_id": request_id,
            "data": data,
        }


def build_server(bridge: Bridge) -> FastMCP:
    """Build a FastMCP stdio server with exactly the vertical-slice allowlist."""
    service = ToolService(bridge)
    server = FastMCP("worldkit")
    read_annotations = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    selection_annotations = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    server.add_tool(
        service.worldkit_status,
        annotations=read_annotations,
        structured_output=True,
    )
    server.add_tool(
        service.worldkit_capabilities,
        annotations=read_annotations,
        structured_output=True,
    )
    server.add_tool(
        service.worldkit_scene_summary,
        annotations=read_annotations,
        structured_output=True,
    )
    server.add_tool(
        service.worldkit_selected_nodes,
        annotations=read_annotations,
        structured_output=True,
    )
    server.add_tool(
        service.worldkit_select_node,
        annotations=selection_annotations,
        structured_output=True,
    )
    return server
