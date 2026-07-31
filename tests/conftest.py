from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import websockets
from websockets.asyncio.client import ClientConnection

from worldkit_mcp.bridge import BridgeServer

PROTOCOL_VERSION = 2
TEST_TOKEN = "A" * 43
DEFAULT_CAPABILITIES = (
    "status",
    "capabilities",
    "scene_summary",
    "selected_nodes",
    "select_node",
)
MessageHandler = Callable[[dict[str, Any], ClientConnection], Awaitable[dict[str, Any] | None]]


def authentication_proof(
    token: str,
    role: str,
    project_root: Path,
    client_nonce: str,
    server_nonce: str,
) -> str:
    canonical = "\n".join(
        (
            "worldkit-mcp-auth-v2",
            role,
            str(PROTOCOL_VERSION),
            str(project_root.expanduser().resolve()),
            client_nonce,
            server_nonce,
        )
    )
    return hmac.new(token.encode(), canonical.encode(), hashlib.sha256).hexdigest()


class FakeGodotClient:
    def __init__(
        self,
        uri: str,
        token: str,
        project_root: Path,
        handler: MessageHandler,
        *,
        capabilities: Sequence[str] = DEFAULT_CAPABILITIES,
    ) -> None:
        self.uri = uri
        self.token = token
        self.project_root = project_root
        self.handler = handler
        self.capabilities = list(capabilities)
        self.websocket: ClientConnection | None = None
        self.task: asyncio.Task[None] | None = None
        self.challenge: dict[str, Any] | None = None
        self.auth_ack: dict[str, Any] | None = None
        self.authenticate_message: dict[str, Any] | None = None

    async def connect(self) -> None:
        self.websocket = await websockets.connect(self.uri)
        self.challenge = json.loads(await self.websocket.recv())
        if self.challenge.get("type") != "challenge":
            raise RuntimeError(f"Expected authentication challenge, got {self.challenge!r}")
        if self.challenge.get("protocol_version") != PROTOCOL_VERSION:
            raise RuntimeError(f"Unsupported challenge version: {self.challenge!r}")
        server_nonce = self.challenge.get("server_nonce")
        if not isinstance(server_nonce, str) or not server_nonce:
            raise RuntimeError(f"Invalid server nonce: {self.challenge!r}")
        client_nonce = secrets.token_urlsafe(24)
        self.authenticate_message = {
            "type": "authenticate",
            "protocol_version": PROTOCOL_VERSION,
            "client_nonce": client_nonce,
            "server_nonce": server_nonce,
            "proof": authentication_proof(
                self.token,
                "client",
                self.project_root,
                client_nonce,
                server_nonce,
            ),
            "client": "godot-editor",
            "capabilities": self.capabilities,
        }
        await self.websocket.send(json.dumps(self.authenticate_message))
        self.auth_ack = json.loads(await self.websocket.recv())
        if self.auth_ack.get("type") != "authenticate_ack" or not self.auth_ack.get("ok"):
            raise RuntimeError(f"Authentication rejected: {self.auth_ack!r}")
        expected_server_proof = authentication_proof(
            self.token,
            "server",
            self.project_root,
            client_nonce,
            server_nonce,
        )
        if not hmac.compare_digest(str(self.auth_ack.get("proof", "")), expected_server_proof):
            raise RuntimeError("Server authentication proof did not match")
        self.task = asyncio.create_task(self._serve())

    async def _serve(self) -> None:
        if self.websocket is None:
            raise RuntimeError("Fake client was not connected")
        try:
            async for raw in self.websocket:
                message = json.loads(raw)
                if message.get("type") == "ping":
                    await self.websocket.send(
                        json.dumps(
                            {
                                "type": "pong",
                                "protocol_version": PROTOCOL_VERSION,
                                "nonce": message.get("nonce"),
                            }
                        )
                    )
                    continue
                response = await self.handler(message, self.websocket)
                if response is not None:
                    await self.websocket.send(json.dumps(response))
        except websockets.ConnectionClosed:
            return

    async def close(self) -> None:
        if self.websocket is not None:
            await self.websocket.close()
        if self.task is not None:
            await self.task


@pytest.fixture
async def bridge(tmp_path: Path):
    server = BridgeServer(
        token=TEST_TOKEN,
        project_root=tmp_path,
        host="127.0.0.1",
        port=0,
        request_timeout=0.05,
    )
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
async def responding_client(bridge: BridgeServer, tmp_path: Path):
    async def handler(message: dict[str, Any], _websocket: ClientConnection):
        method = message["method"]
        request_id = message["request_id"]
        if method == "select_node" and message["params"]["node_path"].startswith("../"):
            return {
                "type": "response",
                "protocol_version": PROTOCOL_VERSION,
                "request_id": request_id,
                "ok": False,
                "code": "NODE_OUTSIDE_EDITED_SCENE",
                "message": "Node path escapes the edited scene.",
                "data": {},
            }
        return {
            "type": "response",
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "ok": True,
            "code": "OK",
            "message": "Request completed.",
            "data": {"method": method, **message["params"]},
        }

    client = FakeGodotClient(bridge.uri, TEST_TOKEN, tmp_path, handler)
    await client.connect()
    try:
        yield client
    finally:
        await client.close()
