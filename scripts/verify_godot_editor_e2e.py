from __future__ import annotations

import asyncio
import os
import secrets
import shutil
import signal
import tempfile
from pathlib import Path

from worldkit_mcp.bridge import BridgeError, BridgeServer

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ADDON = REPOSITORY_ROOT / "addons" / "worldkit_mcp_bridge"


def _godot_binary() -> str:
    configured = os.environ.get("WORLDKIT_GODOT_BIN", "").strip()
    if configured:
        return configured
    discovered = shutil.which("godot")
    if discovered:
        return discovered
    local = Path.home() / ".local" / "bin" / "godot"
    if local.is_file():
        return str(local)
    raise RuntimeError("Godot was not found; set WORLDKIT_GODOT_BIN to a Godot 4.6 executable")


async def _verify_godot_version(godot_binary: str) -> None:
    process = await asyncio.create_subprocess_exec(
        godot_binary,
        "--version",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output_bytes, _ = await process.communicate()
    output = output_bytes.decode(errors="replace").strip()
    if process.returncode != 0:
        raise RuntimeError(f"Could not verify Godot version: {output}")
    if not output.startswith("4.6"):
        raise RuntimeError(f"Godot 4.6 is required; found: {output}")


def _require(condition: object, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


async def _expect_bridge_error(
    bridge: BridgeServer,
    method: str,
    params: dict[str, object],
    expected_code: str,
) -> BridgeError:
    try:
        await bridge.request(method, params)
    except BridgeError as error:
        if error.code != expected_code:
            raise RuntimeError(
                f"Expected {expected_code} from {method}, got {error.code}: {error.message}"
            ) from error
        return error
    raise RuntimeError(f"Expected {expected_code} from {method}, but the request succeeded")


async def _wait_for_bridge(bridge: BridgeServer, process: asyncio.subprocess.Process) -> None:
    for _ in range(300):
        if bridge.connected:
            return
        if process.returncode is not None:
            break
        await asyncio.sleep(0.1)
    output = await process.stdout.read() if process.stdout is not None else b""
    raise RuntimeError(
        "Godot editor bridge did not connect. Godot output:\n"
        + output.decode(errors="replace")
    )


def _create_disposable_project(raw_directory: str) -> Path:
    project_root = Path(raw_directory).resolve()
    addon_target = project_root / "addons" / "worldkit_mcp_bridge"
    addon_target.parent.mkdir(parents=True)
    shutil.copytree(SOURCE_ADDON, addon_target)
    (project_root / "project.godot").write_text(
        '[application]\nconfig/name="WorldKit MCP Godot E2E"\n'
        'run/main_scene="res://main.tscn"\n\n'
        '[editor_plugins]\n'
        'enabled=PackedStringArray("res://addons/worldkit_mcp_bridge/plugin.cfg")\n\n'
        '[rendering]\nrenderer/rendering_method="gl_compatibility"\n'
        'renderer/rendering_method.mobile="gl_compatibility"\n',
        encoding="utf-8",
    )
    scene_lines = [
        "[gd_scene format=3]",
        "",
        '[node name="World" type="Node"]',
        "",
        '[node name="District" type="Node3D" parent="."]',
        "",
        '[node name="Building" type="Node3D" parent="District"]',
    ]
    for index in range(2_005):
        scene_lines.extend(
            ["", f'[node name="Wide{index:04d}" type="Node3D" parent="."]']
        )
    (project_root / "main.tscn").write_text(
        "\n".join(scene_lines) + "\n", encoding="utf-8"
    )
    return project_root


async def _wait_for_scene(
    bridge: BridgeServer, process: asyncio.subprocess.Process
) -> dict[str, object]:
    last_status: dict[str, object] = {}
    for _ in range(300):
        if process.returncode is not None:
            break
        response = await bridge.request("status", {})
        last_status = response
        data = response.get("data", {})
        if response.get("ok") and isinstance(data, dict) and data.get("has_edited_scene"):
            return response
        await asyncio.sleep(0.1)
    raise RuntimeError(f"Godot connected but did not open the fixture scene: {last_status}")


async def main() -> None:
    godot_binary = _godot_binary()
    await _verify_godot_version(godot_binary)
    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory(prefix="worldkit-mcp-godot-e2e-") as raw_directory:
        project_root = _create_disposable_project(raw_directory)

        bridge = BridgeServer(token, project_root, port=0, request_timeout=10.0)
        await bridge.start()
        environment = os.environ.copy()
        environment["WORLDKIT_MCP_TOKEN"] = token
        environment["WORLDKIT_MCP_WS_URL"] = bridge.uri
        process = await asyncio.create_subprocess_exec(
            godot_binary,
            "--headless",
            "--editor",
            "--path",
            str(project_root),
            "res://main.tscn",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=environment,
        )
        try:
            await _wait_for_bridge(bridge, process)
            status = await _wait_for_scene(bridge, process)
            summary = await bridge.request("scene_summary", {})
            selected_before = await bridge.request("selected_nodes", {})
            scene_token = summary["data"].get("scene_token", "")
            selected = await bridge.request(
                "select_node",
                {
                    "node_path": "District/Building",
                    "expected_scene_token": scene_token,
                },
            )
            selected_after = await bridge.request("selected_nodes", {})
            escaped = await _expect_bridge_error(
                bridge,
                "select_node",
                {"node_path": "../Outside", "expected_scene_token": scene_token},
                "NODE_OUTSIDE_EDITED_SCENE",
            )
            stale = await _expect_bridge_error(
                bridge,
                "select_node",
                {"node_path": "District", "expected_scene_token": "stale-scene-token"},
                "STALE_EDITED_SCENE",
            )
            invalid = await _expect_bridge_error(
                bridge,
                "select_node",
                {"node_path": "District:position", "expected_scene_token": scene_token},
                "INVALID_NODE_PATH",
            )

            _require(status["ok"] and status["data"]["has_edited_scene"], "Status failed")
            _require(summary["ok"], f"Scene summary failed: {summary}")
            _require(
                summary["data"]["node_count"] == 256,
                f"Wide scene summary exceeded or missed its node bound: {summary}",
            )
            _require(
                summary["data"]["truncated"] is True,
                f"Wide scene summary did not report truncation: {summary}",
            )
            _require(bool(scene_token), f"Scene token was missing: {summary}")
            _require(selected_before["ok"], f"Initial selection failed: {selected_before}")
            _require(selected["ok"], f"Selection failed: {selected}")
            _require(
                selected["data"]["selected_path"] == "District/Building",
                f"Wrong selected path: {selected}",
            )
            _require(
                selected_after["ok"] and selected_after["data"]["count"] == 1,
                f"Selection readback failed: {selected_after}",
            )
            _require(
                selected_after["data"]["nodes"][0]["path"] == "District/Building",
                f"Wrong selection readback: {selected_after}",
            )
            print("WORLDKIT_MCP_GODOT_EDITOR_E2E_PASS")
            print(
                "status=OK "
                f"nodes={summary['data']['node_count']} "
                f"selected={selected_after['data']['nodes'][0]['path']} "
                f"escape={escaped.code} stale={stale.code} invalid={invalid.code}"
            )
        finally:
            if process.returncode is None:
                process.send_signal(signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.wait(), timeout=10)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            output = await process.stdout.read() if process.stdout is not None else b""
            diagnostics = [
                line
                for line in output.decode(errors="replace").splitlines()
                if "ERROR:" in line or "SCRIPT ERROR:" in line
            ]
            await bridge.stop()
            if diagnostics:
                raise RuntimeError("Godot diagnostics:\n" + "\n".join(diagnostics))


if __name__ == "__main__":
    asyncio.run(main())
