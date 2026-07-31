from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from typing import Any

import pytest
import websockets
from conftest import (
    PROTOCOL_VERSION,
    TEST_TOKEN,
    FakeGodotClient,
    authentication_proof,
)

from worldkit_mcp.bridge import BridgeError, BridgeServer


async def _open_authentication(
    uri: str,
    token: str,
    project_root: Path,
    *,
    origin: str | None = None,
    protocol_version: int = PROTOCOL_VERSION,
):
    websocket = await websockets.connect(uri, origin=origin)
    challenge = json.loads(await websocket.recv())
    server_nonce = challenge["server_nonce"]
    client_nonce = "client-nonce-for-focused-test"
    authenticate = {
        "type": "authenticate",
        "protocol_version": protocol_version,
        "client_nonce": client_nonce,
        "server_nonce": server_nonce,
        "proof": authentication_proof(
            token,
            "client",
            project_root,
            client_nonce,
            server_nonce,
        ),
        "client": "godot-editor",
        "capabilities": [
            "status",
            "capabilities",
            "scene_summary",
            "selected_nodes",
            "select_node",
        ],
    }
    await websocket.send(json.dumps(authenticate))
    return websocket, challenge, authenticate


async def test_authenticated_fake_client_round_trip(bridge: BridgeServer, responding_client):
    response = await bridge.request("scene_summary", {})

    assert response["ok"] is True
    assert response["code"] == "OK"
    assert response["request_id"]
    assert response["data"] == {"method": "scene_summary"}


async def test_authentication_never_transmits_raw_token_or_project_root(
    bridge: BridgeServer,
    responding_client: FakeGodotClient,
    tmp_path: Path,
):
    assert responding_client.challenge is not None
    assert responding_client.authenticate_message is not None
    assert responding_client.auth_ack is not None
    wire = json.dumps(
        [
            responding_client.challenge,
            responding_client.authenticate_message,
            responding_client.auth_ack,
        ]
    )

    assert TEST_TOKEN not in wire
    assert str(tmp_path) not in wire
    assert '"proof"' in wire
    assert '"client_nonce"' in wire
    assert '"server_nonce"' in wire


async def test_authentication_rejects_wrong_proof(bridge: BridgeServer, tmp_path: Path):
    websocket, _, _ = await _open_authentication(bridge.uri, "B" * 43, tmp_path)

    with pytest.raises(websockets.ConnectionClosed) as exc:
        await websocket.recv()

    assert exc.value.rcvd is not None
    assert exc.value.rcvd.code == 4401


async def test_project_root_mismatch_is_indistinguishable_from_bad_secret(
    bridge: BridgeServer, tmp_path: Path
):
    other_root = tmp_path / "other"
    other_root.mkdir()
    websocket, _, _ = await _open_authentication(bridge.uri, TEST_TOKEN, other_root)

    with pytest.raises(websockets.ConnectionClosed) as exc:
        await websocket.recv()

    assert exc.value.rcvd is not None
    assert exc.value.rcvd.code == 4401
    assert bridge.connected is False


async def test_authentication_rejects_wrong_protocol_version(
    bridge: BridgeServer, tmp_path: Path
):
    websocket, _, _ = await _open_authentication(
        bridge.uri,
        TEST_TOKEN,
        tmp_path,
        protocol_version=PROTOCOL_VERSION + 1,
    )

    with pytest.raises(websockets.ConnectionClosed) as exc:
        await websocket.recv()

    assert exc.value.rcvd is not None
    assert exc.value.rcvd.code == 4406


async def test_browser_origin_is_rejected(bridge: BridgeServer, tmp_path: Path):
    websocket = await websockets.connect(bridge.uri, origin="http://127.0.0.1:8080")

    with pytest.raises(websockets.ConnectionClosed) as exc:
        await websocket.recv()

    assert exc.value.rcvd is not None
    assert exc.value.rcvd.code == 4403
    assert bridge.connected is False


async def test_simultaneous_authenticated_handshakes_claim_exactly_one_client(
    bridge: BridgeServer, tmp_path: Path
):
    first, _, _ = await _open_authentication(bridge.uri, TEST_TOKEN, tmp_path)
    second, _, _ = await _open_authentication(bridge.uri, TEST_TOKEN, tmp_path)

    outcomes = await asyncio.gather(first.recv(), second.recv(), return_exceptions=True)
    acknowledgements = [
        json.loads(value)
        for value in outcomes
        if isinstance(value, str) and json.loads(value).get("code") == "CONNECTED"
    ]
    rejections = [
        value
        for value in outcomes
        if isinstance(value, websockets.ConnectionClosed)
        and value.rcvd is not None
        and value.rcvd.code == 4409
    ]

    assert len(acknowledgements) == 1
    assert len(rejections) == 1
    assert bridge.connected is True
    await first.close()
    await second.close()


async def test_request_timeout_has_stable_code(bridge: BridgeServer, tmp_path: Path):
    async def ignore_requests(message, _websocket):
        return None

    client = FakeGodotClient(bridge.uri, TEST_TOKEN, tmp_path, ignore_requests)
    await client.connect()
    try:
        with pytest.raises(BridgeError) as exc:
            await bridge.request("scene_summary", {})
    finally:
        await client.close()

    assert exc.value.code == "REQUEST_TIMEOUT"
    assert exc.value.request_id


async def test_selection_timeout_reports_outcome_unknown(bridge: BridgeServer, tmp_path: Path):
    async def ignore_requests(message, _websocket):
        return None

    client = FakeGodotClient(bridge.uri, TEST_TOKEN, tmp_path, ignore_requests)
    await client.connect()
    try:
        with pytest.raises(BridgeError) as exc:
            await bridge.request(
                "select_node",
                {"node_path": "District", "expected_scene_token": "scene-token"},
            )
    finally:
        await client.close()

    assert exc.value.code == "SELECTION_OUTCOME_UNKNOWN"


async def test_caller_cancellation_always_cleans_pending_request(
    bridge: BridgeServer, tmp_path: Path
):
    request_seen = asyncio.Event()

    async def ignore_requests(message, _websocket):
        request_seen.set()
        return None

    client = FakeGodotClient(bridge.uri, TEST_TOKEN, tmp_path, ignore_requests)
    await client.connect()
    task = asyncio.create_task(bridge.request("scene_summary", {}))
    await asyncio.wait_for(request_seen.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert bridge._pending == {}
    await client.close()


@pytest.mark.parametrize(
    "response",
    [
        {"type": "response", "protocol_version": PROTOCOL_VERSION + 1},
        {"type": "not-a-response", "protocol_version": PROTOCOL_VERSION},
        {
            "type": "response",
            "protocol_version": PROTOCOL_VERSION,
            "ok": "yes",
            "code": "OK",
            "message": "bad ok type",
            "data": {},
        },
    ],
    ids=("wrong-version", "wrong-type", "malformed-envelope"),
)
async def test_invalid_response_envelopes_fail_closed(
    bridge: BridgeServer,
    tmp_path: Path,
    response: dict[str, Any],
):
    async def invalid_response(message, _websocket):
        return {"request_id": message["request_id"], **response}

    client = FakeGodotClient(bridge.uri, TEST_TOKEN, tmp_path, invalid_response)
    await client.connect()
    with pytest.raises(BridgeError) as exc:
        await bridge.request("scene_summary", {})

    assert exc.value.code == "MALFORMED_RESPONSE"
    assert bridge._pending == {}
    await client.close()


async def test_unsolicited_response_id_fails_all_pending_requests_closed(
    bridge: BridgeServer, tmp_path: Path
):
    async def unsolicited_response(_message, _websocket):
        return {
            "type": "response",
            "protocol_version": PROTOCOL_VERSION,
            "request_id": "not-the-issued-request-id",
            "ok": True,
            "code": "OK",
            "message": "Unsolicited response.",
            "data": {},
        }

    client = FakeGodotClient(bridge.uri, TEST_TOKEN, tmp_path, unsolicited_response)
    await client.connect()
    with pytest.raises(BridgeError) as exc:
        await bridge.request("scene_summary", {})

    assert exc.value.code == "MALFORMED_RESPONSE"
    assert bridge._pending == {}
    await client.close()


async def test_bridge_methods_are_gated_by_authenticated_capabilities(
    bridge: BridgeServer, tmp_path: Path
):
    request_seen = asyncio.Event()

    async def handler(message, _websocket):
        request_seen.set()
        return None

    client = FakeGodotClient(
        bridge.uri,
        TEST_TOKEN,
        tmp_path,
        handler,
        capabilities=("status",),
    )
    await client.connect()
    try:
        with pytest.raises(BridgeError) as exc:
            await bridge.request("scene_summary", {})
    finally:
        await client.close()

    assert exc.value.code == "CAPABILITY_UNAVAILABLE"
    assert request_seen.is_set() is False


async def test_disconnect_fails_pending_request(bridge: BridgeServer, tmp_path: Path):
    async def disconnect_on_request(message, websocket):
        await websocket.close()
        return None

    client = FakeGodotClient(bridge.uri, TEST_TOKEN, tmp_path, disconnect_on_request)
    await client.connect()

    with pytest.raises(BridgeError) as exc:
        await bridge.request("selected_nodes", {})

    await client.close()
    assert exc.value.code == "BRIDGE_DISCONNECTED"
    assert exc.value.request_id


@pytest.mark.parametrize("host", ["0.0.0.0", "localhost", "127.0.0.2", "::ffff:127.0.0.1"])
async def test_server_refuses_non_literal_loopback_bind(tmp_path: Path, host: str):
    server = BridgeServer(TEST_TOKEN, tmp_path, host=host, port=0)

    with pytest.raises(ValueError, match="loopback"):
        await server.start()


@pytest.mark.parametrize("timeout", [0.0, -1.0, math.inf, -math.inf, math.nan])
def test_request_timeout_must_be_finite_and_positive(tmp_path: Path, timeout: float):
    with pytest.raises(ValueError, match="finite and greater than zero"):
        BridgeServer(TEST_TOKEN, tmp_path, request_timeout=timeout)


def test_bridge_requires_token_urlsafe_32_strength(tmp_path: Path):
    with pytest.raises(ValueError, match=r"token_urlsafe\(32\)"):
        BridgeServer("too-short", tmp_path)


async def test_application_heartbeat_keeps_responsive_client_connected(tmp_path: Path):
    server = BridgeServer(
        TEST_TOKEN,
        tmp_path,
        port=0,
        heartbeat_interval=0.01,
        heartbeat_timeout=0.05,
    )
    await server.start()

    async def handler(message, _websocket):
        return None

    client = FakeGodotClient(server.uri, TEST_TOKEN, tmp_path, handler)
    await client.connect()
    await asyncio.sleep(0.08)

    assert server.connected is True
    await client.close()
    await server.stop()


async def test_silent_authenticated_peer_is_closed_by_heartbeat(tmp_path: Path):
    server = BridgeServer(
        TEST_TOKEN,
        tmp_path,
        port=0,
        heartbeat_interval=0.01,
        heartbeat_timeout=0.03,
    )
    await server.start()
    websocket, _, _ = await _open_authentication(server.uri, TEST_TOKEN, tmp_path)
    ack = json.loads(await websocket.recv())
    assert ack["code"] == "CONNECTED"

    with pytest.raises(websockets.ConnectionClosed) as exc:
        while True:
            await websocket.recv()

    assert exc.value.rcvd is not None
    assert exc.value.rcvd.code == 4408
    await server.stop()


async def test_stop_is_idempotent(bridge: BridgeServer):
    await bridge.stop()
    await bridge.stop()
    await asyncio.sleep(0)
