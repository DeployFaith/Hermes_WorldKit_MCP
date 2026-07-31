from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import math
import re
import secrets
import uuid
from pathlib import Path
from typing import Any

import websockets
from websockets.asyncio.server import Server, ServerConnection

PROTOCOL_VERSION = 2
AUTH_DOMAIN = "worldkit-mcp-auth-v2"
ALLOWED_CAPABILITIES = frozenset(
    {"status", "capabilities", "scene_summary", "selected_nodes", "select_node"}
)
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43,}\Z")


class BridgeError(RuntimeError):
    """Transport-level failure with a stable code and originating request ID."""

    def __init__(self, code: str, message: str, request_id: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.request_id = request_id


class BridgeServer:
    """Mutually authenticated localhost WebSocket broker for one pinned Godot editor."""

    def __init__(
        self,
        token: str,
        project_root: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 6506,
        request_timeout: float = 5.0,
        authentication_timeout: float = 5.0,
        heartbeat_interval: float = 5.0,
        heartbeat_timeout: float = 15.0,
    ) -> None:
        if not _TOKEN_PATTERN.fullmatch(token):
            raise ValueError(
                "Bridge token must be URL-safe and at least as long as secrets.token_urlsafe(32)"
            )
        if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
            raise ValueError("Bridge port must be between 0 and 65535")
        self._validate_positive_timeout(request_timeout, "Request timeout")
        self._validate_positive_timeout(authentication_timeout, "Authentication timeout")
        self._validate_positive_timeout(heartbeat_interval, "Heartbeat interval")
        self._validate_positive_timeout(heartbeat_timeout, "Heartbeat timeout")

        self.token = token
        self.project_root = Path(project_root).expanduser().resolve()
        self.host = host
        self.port = port
        self.request_timeout = request_timeout
        self.authentication_timeout = authentication_timeout
        self.heartbeat_interval = heartbeat_interval
        self.heartbeat_timeout = heartbeat_timeout
        self.client_capabilities: list[str] = []
        self.client_name = ""
        self._server: Server | None = None
        self._client: ServerConnection | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._claim_lock = asyncio.Lock()
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._heartbeat_nonce = ""
        self._heartbeat_waiter: asyncio.Future[None] | None = None

    @property
    def connected(self) -> bool:
        """Return whether an authenticated editor client is connected."""
        return self._client is not None

    @property
    def uri(self) -> str:
        """Return the effective local WebSocket URI after startup."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"ws://{host}:{self.port}"

    async def start(self) -> None:
        """Start the bridge after enforcing a literal loopback bind address."""
        if self._server is not None:
            return
        if not self._is_loopback_host(self.host):
            raise ValueError(
                "WorldKit MCP WebSocket bridge must bind to literal loopback 127.0.0.1 or ::1"
            )
        self._server = await websockets.serve(
            self._handle_connection,
            self.host,
            self.port,
            ping_interval=None,
            max_size=64 * 1024,
        )
        sockets = self._server.sockets
        if sockets:
            self.port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        """Stop accepting clients and fail all in-flight requests."""
        async with self._claim_lock:
            client = self._client
            self._client = None
            heartbeat = self._heartbeat_task
            self._heartbeat_task = None
            self._heartbeat_nonce = ""
            waiter = self._heartbeat_waiter
            self._heartbeat_waiter = None
            self.client_capabilities = []
            self.client_name = ""
        if waiter is not None and not waiter.done():
            waiter.cancel()
        if heartbeat is not None:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close(code=1001, reason="Server stopping")
        self._fail_pending("BRIDGE_DISCONNECTED", "Godot editor bridge disconnected.")
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def status(self) -> dict[str, Any]:
        """Return local bridge state without requiring an editor round trip."""
        return {
            "connected": self.connected,
            "project_root": str(self.project_root),
            "client": self.client_name,
            "client_capabilities": list(self.client_capabilities),
            "websocket_uri": self.uri,
            "protocol_version": PROTOCOL_VERSION,
        }

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send one capability-authorized request and await its matching response."""
        request_id = str(uuid.uuid4())
        client = self._client
        if client is None:
            raise BridgeError(
                "BRIDGE_UNAVAILABLE",
                "No authenticated Godot editor bridge is connected.",
                request_id,
            )
        if method not in self.client_capabilities:
            raise BridgeError(
                "CAPABILITY_UNAVAILABLE",
                f"Authenticated editor did not grant the {method!r} capability.",
                request_id,
            )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[request_id] = future
        message = {
            "type": "request",
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "method": method,
            "params": params,
        }
        try:
            if self._client is not client:
                raise BridgeError(
                    "BRIDGE_DISCONNECTED",
                    "Godot editor bridge disconnected.",
                    request_id,
                )
            try:
                await client.send(json.dumps(message))
            except websockets.ConnectionClosed as error:
                raise BridgeError(
                    "BRIDGE_DISCONNECTED",
                    "Godot editor bridge disconnected.",
                    request_id,
                ) from error

            try:
                response = await asyncio.wait_for(future, timeout=self.request_timeout)
            except TimeoutError as error:
                if method == "select_node":
                    raise BridgeError(
                        "SELECTION_OUTCOME_UNKNOWN",
                        "Godot editor did not confirm selection before the timeout; "
                        "the selection outcome is unknown.",
                        request_id,
                    ) from error
                raise BridgeError(
                    "REQUEST_TIMEOUT",
                    f"Godot editor did not respond within {self.request_timeout:g} seconds.",
                    request_id,
                ) from error
            response_with_id = {**response, "request_id": request_id}
            if not response["ok"]:
                raise BridgeError(
                    response["code"],
                    response["message"],
                    request_id,
                )
            return response_with_id
        finally:
            if self._pending.get(request_id) is future:
                self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()

    async def _handle_connection(self, websocket: ServerConnection) -> None:
        if self._has_browser_origin(websocket):
            await websocket.close(code=4403, reason="Browser Origin connections are not allowed")
            return

        server_nonce = secrets.token_urlsafe(24)
        try:
            await websocket.send(
                json.dumps(
                    {
                        "type": "challenge",
                        "protocol_version": PROTOCOL_VERSION,
                        "server_nonce": server_nonce,
                    }
                )
            )
            raw_authenticate = await asyncio.wait_for(
                websocket.recv(), timeout=self.authentication_timeout
            )
        except TimeoutError:
            await websocket.close(code=4408, reason="Authentication deadline exceeded")
            return
        except websockets.ConnectionClosed:
            return

        try:
            authenticate = json.loads(raw_authenticate)
        except (json.JSONDecodeError, TypeError):
            await websocket.close(code=4400, reason="A valid authentication message is required")
            return
        if not isinstance(authenticate, dict) or authenticate.get("type") != "authenticate":
            await websocket.close(code=4400, reason="A valid authentication message is required")
            return
        if authenticate.get("protocol_version") != PROTOCOL_VERSION:
            await websocket.close(code=4406, reason="Unsupported protocol version")
            return

        client_nonce = authenticate.get("client_nonce")
        echoed_server_nonce = authenticate.get("server_nonce")
        supplied_proof = authenticate.get("proof")
        capabilities = authenticate.get("capabilities")
        client_name = authenticate.get("client")
        if (
            not isinstance(client_nonce, str)
            or not 16 <= len(client_nonce) <= 256
            or not isinstance(echoed_server_nonce, str)
            or not secrets.compare_digest(echoed_server_nonce, server_nonce)
            or not isinstance(supplied_proof, str)
            or len(supplied_proof) != 64
            or not isinstance(capabilities, list)
            or any(not isinstance(item, str) for item in capabilities)
            or len(capabilities) > len(ALLOWED_CAPABILITIES)
            or not set(capabilities).issubset(ALLOWED_CAPABILITIES)
            or len(set(capabilities)) != len(capabilities)
            or not isinstance(client_name, str)
            or not 1 <= len(client_name) <= 64
        ):
            await websocket.close(code=4400, reason="Malformed authentication message")
            return

        expected_proof = self._authentication_proof(
            "client", client_nonce, server_nonce
        )
        if not secrets.compare_digest(supplied_proof, expected_proof):
            await websocket.close(code=4401, reason="Authentication failed")
            return

        async with self._claim_lock:
            if self._client is not None:
                await websocket.close(code=4409, reason="An editor bridge is already connected")
                return
            self._client = websocket
            self.client_capabilities = list(capabilities)
            self.client_name = client_name

        try:
            await websocket.send(
                json.dumps(
                    {
                        "type": "authenticate_ack",
                        "ok": True,
                        "code": "CONNECTED",
                        "message": "Mutually authenticated editor bridge connected.",
                        "protocol_version": PROTOCOL_VERSION,
                        "client_nonce": client_nonce,
                        "server_nonce": server_nonce,
                        "proof": self._authentication_proof(
                            "server", client_nonce, server_nonce
                        ),
                    }
                )
            )
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(websocket))
            async for raw_message in websocket:
                if not await self._handle_message(websocket, raw_message):
                    break
        except websockets.ConnectionClosed:
            pass
        finally:
            await self._release_client(websocket)

    async def _handle_message(
        self, websocket: ServerConnection, raw_message: str | bytes
    ) -> bool:
        if self._client is not websocket:
            await websocket.close(code=4409, reason="Socket does not own the authenticated session")
            return False
        try:
            message = json.loads(raw_message)
        except (json.JSONDecodeError, TypeError):
            await self._reject_malformed_message(websocket, {}, "Malformed JSON message")
            return False
        if not isinstance(message, dict):
            await self._reject_malformed_message(websocket, {}, "Message must be an object")
            return False
        if message.get("protocol_version") != PROTOCOL_VERSION:
            await self._reject_malformed_message(
                websocket, message, "Unsupported response protocol version", close_code=4406
            )
            return False

        message_type = message.get("type")
        if message_type == "pong":
            nonce = message.get("nonce")
            waiter = self._heartbeat_waiter
            if (
                not isinstance(nonce, str)
                or not secrets.compare_digest(nonce, self._heartbeat_nonce)
                or waiter is None
                or waiter.done()
            ):
                await self._reject_malformed_message(websocket, message, "Invalid heartbeat pong")
                return False
            waiter.set_result(None)
            return True
        if message_type != "response":
            await self._reject_malformed_message(websocket, message, "Expected response envelope")
            return False

        request_id = message.get("request_id")
        valid_envelope = (
            isinstance(request_id, str)
            and bool(request_id)
            and isinstance(message.get("ok"), bool)
            and isinstance(message.get("code"), str)
            and bool(message.get("code"))
            and isinstance(message.get("message"), str)
            and isinstance(message.get("data"), dict)
        )
        if not valid_envelope:
            await self._reject_malformed_message(websocket, message, "Malformed response envelope")
            return False

        future = self._pending.get(request_id)
        if future is None:
            self._fail_pending(
                "MALFORMED_RESPONSE",
                "Response request ID does not match an in-flight request.",
            )
            await websocket.close(code=4400, reason="Unsolicited response request ID")
            return False
        if not future.done():
            future.set_result(
                {
                    "ok": message["ok"],
                    "code": message["code"],
                    "message": message["message"],
                    "data": message["data"],
                }
            )
        return True

    async def _reject_malformed_message(
        self,
        websocket: ServerConnection,
        message: dict[str, Any],
        reason: str,
        *,
        close_code: int = 4400,
    ) -> None:
        request_id = message.get("request_id")
        if isinstance(request_id, str):
            future = self._pending.get(request_id)
            if future is not None and not future.done():
                future.set_exception(
                    BridgeError("MALFORMED_RESPONSE", reason, request_id)
                )
        await websocket.close(code=close_code, reason=reason[:120])

    async def _heartbeat_loop(self, websocket: ServerConnection) -> None:
        try:
            while self._client is websocket:
                nonce = secrets.token_urlsafe(18)
                waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                self._heartbeat_nonce = nonce
                self._heartbeat_waiter = waiter
                await websocket.send(
                    json.dumps(
                        {
                            "type": "ping",
                            "protocol_version": PROTOCOL_VERSION,
                            "nonce": nonce,
                        }
                    )
                )
                try:
                    await asyncio.wait_for(waiter, timeout=self.heartbeat_timeout)
                except TimeoutError:
                    await websocket.close(code=4408, reason="Heartbeat timeout")
                    return
                await asyncio.sleep(self.heartbeat_interval)
        except (asyncio.CancelledError, websockets.ConnectionClosed):
            return
        finally:
            if self._heartbeat_waiter is not None and not self._heartbeat_waiter.done():
                self._heartbeat_waiter.cancel()
            self._heartbeat_waiter = None
            self._heartbeat_nonce = ""

    async def _release_client(self, websocket: ServerConnection) -> None:
        heartbeat: asyncio.Task[None] | None = None
        async with self._claim_lock:
            if self._client is websocket:
                self._client = None
                self.client_capabilities = []
                self.client_name = ""
                heartbeat = self._heartbeat_task
                self._heartbeat_task = None
        current = asyncio.current_task()
        if heartbeat is not None and heartbeat is not current:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        self._fail_pending("BRIDGE_DISCONNECTED", "Godot editor bridge disconnected.")

    def _authentication_proof(
        self, role: str, client_nonce: str, server_nonce: str
    ) -> str:
        canonical = "\n".join(
            (
                AUTH_DOMAIN,
                role,
                str(PROTOCOL_VERSION),
                str(self.project_root),
                client_nonce,
                server_nonce,
            )
        )
        return hmac.new(
            self.token.encode(), canonical.encode(), hashlib.sha256
        ).hexdigest()

    def _fail_pending(self, code: str, message: str) -> None:
        pending = self._pending
        self._pending = {}
        for request_id, future in pending.items():
            if not future.done():
                future.set_exception(BridgeError(code, message, request_id))

    @staticmethod
    def _has_browser_origin(websocket: ServerConnection) -> bool:
        request = websocket.request
        return bool(request is not None and request.headers.get_all("Origin"))

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        return host in {"127.0.0.1", "::1"}

    @staticmethod
    def _validate_positive_timeout(value: float, label: str) -> None:
        if not isinstance(value, int | float) or isinstance(value, bool):
            raise ValueError(f"{label} must be finite and greater than zero")
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{label} must be finite and greater than zero")
