from __future__ import annotations

from pathlib import Path

ADDON = Path(__file__).parents[1] / "addons" / "worldkit_mcp_bridge"
REPOSITORY_ROOT = Path(__file__).parents[1]


def _bridge_source() -> str:
    return (ADDON / "bridge_client.gd").read_text()


def test_addon_is_installable_editor_plugin_without_autoload():
    config = (ADDON / "plugin.cfg").read_text()
    plugin = (ADDON / "plugin.gd").read_text()

    assert 'script="plugin.gd"' in config
    assert "extends EditorPlugin" in plugin
    assert "add_autoload_singleton" not in plugin
    assert "remove_autoload_singleton" not in plugin


def test_bridge_has_only_vertical_slice_methods():
    source = _bridge_source()

    assert '"status": true' in source
    assert '"capabilities": true' in source
    assert '"scene_summary": true' in source
    assert '"selected_nodes": true' in source
    assert '"select_node": true' in source
    for forbidden in (
        "OS.execute",
        "FileAccess",
        "GDScript.new",
        "Expression.new",
        "set_script",
        "set_indexed",
    ):
        assert forbidden not in source


def test_addon_requires_literal_loopback_websocket_url_without_url_extras():
    source = _bridge_source()

    assert "func _is_allowed_server_url(url: String) -> bool:" in source
    assert r"ws://127\\.0\\.0\\.1" in source
    assert r"ws://\\[::1\\]" in source
    assert "port > 0 and port <= 65535" in source
    assert "Invalid WORLDKIT_MCP_WS_URL" in source
    assert "_is_allowed_server_url(_server_url)" in source


def test_addon_uses_mutual_nonce_hmac_without_transmitting_raw_secret_or_root():
    source = _bridge_source()

    assert "const PROTOCOL_VERSION := 2" in source
    assert '"type": "authenticate"' in source
    assert "HMACContext.new()" in source
    assert '"client_nonce"' in source
    assert '"server_nonce"' in source
    assert '"proof"' in source
    assert '"token": _token' not in source
    authenticate = source[
        source.index("func _handle_challenge") : source.index("func _handle_authenticate_ack")
    ]
    assert '"project_root": _project_root' not in authenticate
    assert "_constant_time_equal" in source


def test_addon_authentication_and_heartbeat_fail_closed():
    source = _bridge_source()

    assert "AUTHENTICATION_TIMEOUT_MSEC" in source
    assert "HEARTBEAT_TIMEOUT_MSEC" in source
    assert 'message_type == "challenge"' in source
    assert 'message_type == "authenticate_ack"' in source
    assert 'message_type == "ping"' in source
    assert '"type": "pong"' in source
    assert "_reject_peer(" in source
    assert 'message.get("protocol_version") != PROTOCOL_VERSION' in source


def test_scene_traversal_and_selection_serialization_are_bounded():
    source = _bridge_source()

    assert "const MAX_SCENE_RESULT_NODES := 256" in source
    assert "const MAX_SCENE_SCAN_STEPS := 2000" in source
    assert "const MAX_SELECTED_NODES" in source
    assert "var queue_index := 0" in source
    assert "queue_index < queue.size()" in source
    assert "queue.size() >= MAX_SCENE_RESULT_NODES" in source
    assert "queue.pop_front()" not in source
    assert '"truncated": truncated' in source
    assert "selected.size() >= MAX_SELECTED_NODES" in source
    assert "get_children(false)" not in source


def test_scene_summary_bounds_child_scans_before_materializing_large_child_arrays():
    source = _bridge_source()
    summary = source[
        source.index("func _scene_summary()") : source.index("func _selected_nodes()")
    ]

    assert "var scan_steps := 1" in summary
    assert "scan_steps >= MAX_SCENE_SCAN_STEPS" in summary
    assert "get_child_count(false)" in summary
    assert "get_child(child_index, false)" in summary
    assert "get_children(false)" not in summary
    assert "_is_owned_edited_scene_descendant(root, child)" in summary


def test_canonical_node_check_has_one_explicit_transitive_sibling_scan_budget():
    source = _bridge_source()
    canonical = source[
        source.index("func _is_canonical_edited_scene_node") : source.index(
            "func _count_selected_scene_nodes"
        )
    ]

    assert "var scan_steps := 0" in canonical
    assert "scan_steps >= MAX_SCENE_SCAN_STEPS" in canonical
    assert "parent.get_child_count(false)" in canonical
    assert "parent.get_child(child_index, false)" in canonical
    assert "get_children(false)" not in canonical


def test_at_most_one_editor_request_is_processed_per_frame():
    source = _bridge_source()

    assert "const MAX_PENDING_REQUESTS" in source
    assert "var _request_queue" in source
    assert "func _process_one_request()" in source
    assert source.count("_process_one_request()") == 2  # declaration plus one frame call


def test_selection_is_bound_to_exact_scene_and_strict_canonical_node_path():
    source = _bridge_source()

    assert '"scene_token"' in source
    assert '"scene_path"' in source
    assert 'params.get("node_path") is String' in source
    assert 'params.get("expected_scene_token") is String' in source
    assert '"STALE_EDITED_SCENE"' in source
    stale_guard = source.index('"STALE_EDITED_SCENE"')
    clear_selection = source.index("selection.clear()")
    assert stale_guard < clear_selection
    assert "get_subname_count()" in source
    assert 'node_path.begins_with("/")' in source
    assert 'segment.is_empty() or segment == "."' in source
    assert 'segment == ".."' in source
    assert "root.get_path_to(target)" in source
    assert "_is_canonical_edited_scene_node" in source
    assert "get_children(false)" not in source


def test_plugin_shutdown_is_bounded_and_disables_reconnect_before_close():
    source = _bridge_source()
    plugin = (ADDON / "plugin.gd").read_text()

    assert "func shutdown(timeout_msec" in source
    shutdown = source[
        source.index("func shutdown(timeout_msec") : source.index("func _attempt_connection")
    ]
    assert "_shutting_down = true" in shutdown
    assert "set_process(false)" in shutdown
    assert "deadline" in shutdown
    assert "_socket.poll()" in shutdown
    assert "timeout_msec" in shutdown
    assert "_bridge_client.shutdown()" in plugin


def test_editor_e2e_uses_runtime_checks_safe_under_python_optimized_mode():
    source = (REPOSITORY_ROOT / "scripts" / "verify_godot_editor_e2e.py").read_text()

    assert "assert " not in source
    assert "Godot 4.6" in source
    assert "--version" in source
    assert "RuntimeError" in source
    assert "expected_scene_token" in source
    assert "STALE_EDITED_SCENE" in source
    assert "INVALID_NODE_PATH" in source
