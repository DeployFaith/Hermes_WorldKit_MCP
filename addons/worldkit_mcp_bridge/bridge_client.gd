@tool
extends Node
## Outbound, mutually authenticated WebSocket client for a narrow editor-operation allowlist.

signal authenticated
signal disconnected

const PROTOCOL_VERSION := 2
const AUTH_DOMAIN := "worldkit-mcp-auth-v2"
const DEFAULT_SERVER_URL := "ws://127.0.0.1:6506"
const RECONNECT_DELAY_MSEC := 2000
const AUTHENTICATION_TIMEOUT_MSEC := 5000
const HEARTBEAT_TIMEOUT_MSEC := 15000
const MAX_PACKETS_PER_FRAME := 32
const MAX_PENDING_REQUESTS := 64
const MAX_SCENE_RESULT_NODES := 256
const MAX_SCENE_SCAN_STEPS := 2000
const MAX_SELECTED_NODES := 256
const ALLOWED_METHODS := {
	"status": true,
	"capabilities": true,
	"scene_summary": true,
	"selected_nodes": true,
	"select_node": true,
}

var _editor_interface: EditorInterface
var _socket := WebSocketPeer.new()
var _server_url := DEFAULT_SERVER_URL
var _token := ""
var _project_root := ""
var _authenticated := false
var _authenticate_sent := false
var _server_nonce := ""
var _client_nonce := ""
var _authentication_deadline_msec := 0
var _last_server_message_msec := 0
var _next_reconnect_msec := 0
var _shutting_down := false
var _request_queue: Array[Dictionary] = []
var _request_queue_index := 0


func set_editor_interface(editor_interface: EditorInterface) -> void:
	_editor_interface = editor_interface


func _ready() -> void:
	_token = OS.get_environment("WORLDKIT_MCP_TOKEN").strip_edges()
	_server_url = OS.get_environment("WORLDKIT_MCP_WS_URL").strip_edges()
	if _server_url.is_empty():
		_server_url = DEFAULT_SERVER_URL
	_project_root = ProjectSettings.globalize_path("res://").simplify_path().trim_suffix("/")
	if not _is_strong_token(_token):
		push_error(
			"[WorldKit MCP] WORLDKIT_MCP_TOKEN must be generated with "
			+ "secrets.token_urlsafe(32); bridge disabled."
		)
		set_process(false)
		return
	if not _is_allowed_server_url(_server_url):
		push_error(
			"[WorldKit MCP] Invalid WORLDKIT_MCP_WS_URL; expected literal "
			+ "ws://127.0.0.1:port or ws://[::1]:port with no URL extras."
		)
		set_process(false)
		return
	_attempt_connection()


func _process(_delta: float) -> void:
	_socket.poll()
	var state := _socket.get_ready_state()
	var now := Time.get_ticks_msec()
	if state == WebSocketPeer.STATE_OPEN:
		if not _authenticated and now >= _authentication_deadline_msec:
			_reject_peer("Authentication deadline exceeded.", 4408)
			return
		if _authenticated and now - _last_server_message_msec >= HEARTBEAT_TIMEOUT_MSEC:
			_reject_peer("Server heartbeat deadline exceeded.", 4408)
			return
		var processed_packets := 0
		while (
			_socket.get_available_packet_count() > 0
			and processed_packets < MAX_PACKETS_PER_FRAME
		):
			_handle_packet(_socket.get_packet().get_string_from_utf8())
			processed_packets += 1
			if _socket.get_ready_state() != WebSocketPeer.STATE_OPEN:
				return
		_process_one_request()
		return
	if state == WebSocketPeer.STATE_CONNECTING and now >= _authentication_deadline_msec:
		_reject_peer("Connection or authentication deadline exceeded.", 4408)
		return
	if state == WebSocketPeer.STATE_CLOSED:
		if _authenticated:
			_authenticated = false
			disconnected.emit()
		_reset_authentication_state()
		if not _shutting_down and now >= _next_reconnect_msec:
			_attempt_connection()


func shutdown(timeout_msec: int = 100) -> void:
	_shutting_down = true
	set_process(false)
	_request_queue.clear()
	_request_queue_index = 0
	if _socket.get_ready_state() == WebSocketPeer.STATE_OPEN:
		_socket.close(1000, "Plugin disabled")
	var deadline := Time.get_ticks_msec() + maxi(timeout_msec, 0)
	while (
		_socket.get_ready_state() != WebSocketPeer.STATE_CLOSED
		and Time.get_ticks_msec() < deadline
	):
		_socket.poll()
		OS.delay_msec(1)
	# Dropping the final peer reference promptly tears down a socket that didn't close gracefully.
	if _socket.get_ready_state() != WebSocketPeer.STATE_CLOSED:
		_socket = WebSocketPeer.new()
	_authenticated = false
	_reset_authentication_state()


func _attempt_connection() -> void:
	if _shutting_down:
		return
	_socket = WebSocketPeer.new()
	_authenticated = false
	_reset_authentication_state()
	var now := Time.get_ticks_msec()
	_authentication_deadline_msec = now + AUTHENTICATION_TIMEOUT_MSEC
	_next_reconnect_msec = now + RECONNECT_DELAY_MSEC
	var error := _socket.connect_to_url(_server_url)
	if error != OK:
		push_warning("[WorldKit MCP] Could not connect to local bridge: %s" % error)


func _reset_authentication_state() -> void:
	_authenticate_sent = false
	_server_nonce = ""
	_client_nonce = ""
	_last_server_message_msec = 0
	_request_queue.clear()
	_request_queue_index = 0


func _handle_packet(raw_message: String) -> void:
	var parsed: Variant = JSON.parse_string(raw_message)
	if not parsed is Dictionary:
		_reject_peer("Malformed server message.", 4400)
		return
	var message: Dictionary = parsed
	if message.get("protocol_version") != PROTOCOL_VERSION:
		_reject_peer("Unsupported protocol version.", 4406)
		return
	_last_server_message_msec = Time.get_ticks_msec()
	var message_type: Variant = message.get("type")
	if not message_type is String:
		_reject_peer("Server message type must be a String.", 4400)
		return
	if message_type == "challenge":
		_handle_challenge(message)
		return
	if message_type == "authenticate_ack":
		_handle_authenticate_ack(message)
		return
	if message_type == "ping":
		_handle_ping(message)
		return
	if message_type == "request":
		_enqueue_request(message)
		return
	_reject_peer("Unexpected server message type.", 4400)


func _handle_challenge(message: Dictionary) -> void:
	if _authenticated or _authenticate_sent:
		_reject_peer("Unexpected authentication challenge.", 4400)
		return
	var raw_server_nonce: Variant = message.get("server_nonce")
	if not raw_server_nonce is String:
		_reject_peer("Challenge nonce must be a String.", 4400)
		return
	_server_nonce = raw_server_nonce
	if _server_nonce.length() < 16 or _server_nonce.length() > 256:
		_reject_peer("Challenge nonce length is invalid.", 4400)
		return
	_client_nonce = _random_nonce()
	var proof := _authentication_proof("client", _client_nonce, _server_nonce)
	if proof.is_empty():
		_reject_peer("Could not compute authentication proof.", 4400)
		return
	_authenticate_sent = true
	_send_json({
		"type": "authenticate",
		"protocol_version": PROTOCOL_VERSION,
		"client_nonce": _client_nonce,
		"server_nonce": _server_nonce,
		"proof": proof,
		"client": "godot-editor",
		"capabilities": ALLOWED_METHODS.keys(),
	})


func _handle_authenticate_ack(message: Dictionary) -> void:
	if _authenticated or not _authenticate_sent:
		_reject_peer("Unexpected authentication acknowledgement.", 4400)
		return
	if not message.get("ok") is bool or not bool(message.get("ok")):
		_reject_peer("Server rejected authentication.", 4401)
		return
	if (
		not message.get("client_nonce") is String
		or not message.get("server_nonce") is String
		or not message.get("proof") is String
	):
		_reject_peer("Malformed authentication acknowledgement.", 4400)
		return
	if not _constant_time_equal(message.get("client_nonce"), _client_nonce):
		_reject_peer("Authentication acknowledgement nonce mismatch.", 4401)
		return
	if not _constant_time_equal(message.get("server_nonce"), _server_nonce):
		_reject_peer("Authentication acknowledgement nonce mismatch.", 4401)
		return
	var expected_proof := _authentication_proof("server", _client_nonce, _server_nonce)
	if not _constant_time_equal(message.get("proof"), expected_proof):
		_reject_peer("Server authentication proof mismatch.", 4401)
		return
	_authenticated = true
	_last_server_message_msec = Time.get_ticks_msec()
	authenticated.emit()


func _handle_ping(message: Dictionary) -> void:
	if not _authenticated or not message.get("nonce") is String:
		_reject_peer("Malformed or premature heartbeat.", 4400)
		return
	_send_json({
		"type": "pong",
		"protocol_version": PROTOCOL_VERSION,
		"nonce": message.get("nonce"),
	})


func _enqueue_request(message: Dictionary) -> void:
	if not _authenticated:
		_reject_peer("Request arrived before authentication.", 4401)
		return
	if _request_queue.size() - _request_queue_index >= MAX_PENDING_REQUESTS:
		var raw_request_id: Variant = message.get("request_id")
		if raw_request_id is String and not raw_request_id.is_empty():
			_send_response(
				raw_request_id,
				_error("SERVER_BUSY", "Editor request queue is full; retry later.")
			)
		return
	_request_queue.append(message)


func _process_one_request() -> void:
	if _request_queue_index >= _request_queue.size():
		if not _request_queue.is_empty():
			_request_queue.clear()
			_request_queue_index = 0
		return
	var message := _request_queue[_request_queue_index]
	_request_queue_index += 1
	_handle_request(message)
	if _request_queue_index >= _request_queue.size():
		_request_queue.clear()
		_request_queue_index = 0


func _handle_request(message: Dictionary) -> void:
	var raw_request_id: Variant = message.get("request_id")
	var raw_method: Variant = message.get("method")
	var raw_params: Variant = message.get("params")
	if not raw_request_id is String or raw_request_id.is_empty():
		_reject_peer("Request ID must be a non-empty String.", 4400)
		return
	var request_id: String = raw_request_id
	if not raw_method is String:
		_send_response(request_id, _error("INVALID_REQUEST", "Method must be a String."))
		return
	var method: String = raw_method
	if not ALLOWED_METHODS.has(method):
		_send_response(request_id, _error("METHOD_NOT_ALLOWED", "Method is not allowlisted."))
		return
	if not raw_params is Dictionary:
		_send_response(request_id, _error("INVALID_PARAMS", "Request params must be an object."))
		return
	var params: Dictionary = raw_params
	var result: Dictionary
	match method:
		"status":
			result = _status()
		"capabilities":
			result = _capabilities()
		"scene_summary":
			result = _scene_summary()
		"selected_nodes":
			result = _selected_nodes()
		"select_node":
			if not params.get("node_path") is String:
				result = _error("INVALID_NODE_PATH", "node_path must be a String.")
			elif not params.get("expected_scene_token") is String:
				result = _error(
					"INVALID_SCENE_TOKEN", "expected_scene_token must be a String."
				)
			else:
				result = _select_node(
					params.get("node_path"), params.get("expected_scene_token")
				)
		_:
			result = _error("METHOD_NOT_ALLOWED", "Method is not allowlisted.")
	_send_response(request_id, result)


func _status() -> Dictionary:
	var root := _editor_interface.get_edited_scene_root()
	var scene_path := root.scene_file_path if root != null else ""
	var scene_token := _scene_token(root) if root != null else ""
	return _success({
		"editor_connected": true,
		"project_root": _project_root,
		"has_edited_scene": root != null,
		"edited_scene_path": scene_path,
		"scene_path": scene_path,
		"scene_token": scene_token,
		"selected_count": _count_selected_scene_nodes(root),
	})


func _capabilities() -> Dictionary:
	return _success({
		"protocol_version": PROTOCOL_VERSION,
		"methods": ALLOWED_METHODS.keys(),
		"selection_scope": "owned_non_internal_nodes_in_current_edited_scene",
		"max_scene_nodes": MAX_SCENE_RESULT_NODES,
		"max_scene_scan_steps": MAX_SCENE_SCAN_STEPS,
		"max_selected_nodes": MAX_SELECTED_NODES,
	})


func _scene_summary() -> Dictionary:
	var root := _editor_interface.get_edited_scene_root()
	if root == null:
		return _error("NO_EDITED_SCENE", "No scene is currently open for editing.")
	var nodes: Array[Dictionary] = []
	var queue: Array[Node] = [root]
	var queue_index := 0
	var scan_steps := 1
	var truncated := false
	while queue_index < queue.size() and nodes.size() < MAX_SCENE_RESULT_NODES:
		var node: Node = queue[queue_index]
		queue_index += 1
		nodes.append({
			"path": str(root.get_path_to(node)),
			"name": str(node.name),
			"type": node.get_class(),
			"child_count": 0,
			"child_count_truncated": false,
		})
		var eligible_children := 0
		var child_count := node.get_child_count(false)
		for child_index in range(child_count):
			if scan_steps >= MAX_SCENE_SCAN_STEPS:
				truncated = true
				nodes[nodes.size() - 1]["child_count_truncated"] = true
				break
			scan_steps += 1
			var child := node.get_child(child_index, false)
			if not _is_owned_edited_scene_descendant(root, child):
				continue
			eligible_children += 1
			if queue.size() >= MAX_SCENE_RESULT_NODES:
				truncated = true
				nodes[nodes.size() - 1]["child_count_truncated"] = true
				break
			queue.append(child)
		nodes[nodes.size() - 1]["child_count"] = eligible_children
	return _success({
		"scene_path": root.scene_file_path,
		"scene_token": _scene_token(root),
		"root_name": str(root.name),
		"node_count": nodes.size(),
		"truncated": truncated,
		"nodes": nodes,
	})


func _selected_nodes() -> Dictionary:
	var root := _editor_interface.get_edited_scene_root()
	if root == null:
		return _error("NO_EDITED_SCENE", "No scene is currently open for editing.")
	var candidates := _editor_interface.get_selection().get_selected_nodes()
	var selected: Array[Dictionary] = []
	var truncated := candidates.size() > MAX_SELECTED_NODES
	for index in range(mini(candidates.size(), MAX_SELECTED_NODES)):
		var candidate: Variant = candidates[index]
		if not candidate is Node:
			continue
		var node: Node = candidate
		if _is_canonical_edited_scene_node(root, node):
			selected.append({
				"path": str(root.get_path_to(node)),
				"name": str(node.name),
				"type": node.get_class(),
			})
		if selected.size() >= MAX_SELECTED_NODES:
			truncated = truncated or index + 1 < candidates.size()
			break
	return _success({
		"scene_path": root.scene_file_path,
		"scene_token": _scene_token(root),
		"nodes": selected,
		"count": selected.size(),
		"truncated": truncated,
	})


func _select_node(node_path: String, expected_scene_token: String) -> Dictionary:
	var root := _editor_interface.get_edited_scene_root()
	if root == null:
		return _error("NO_EDITED_SCENE", "No scene is currently open for editing.")
	if expected_scene_token.is_empty():
		return _error("INVALID_SCENE_TOKEN", "expected_scene_token must not be empty.")
	if expected_scene_token != _scene_token(root):
		return _error(
			"STALE_EDITED_SCENE",
			"The edited scene changed after inspection; inspect it again before selection."
		)
	var path_error := _validate_node_path(node_path)
	if not path_error.is_empty():
		return path_error
	var target: Node = root if node_path == "." else root.get_node_or_null(NodePath(node_path))
	if target == null:
		return _error("NODE_NOT_FOUND", "Node does not exist in the edited scene.")
	if not _is_canonical_edited_scene_node(root, target):
		return _error(
			"NODE_OUTSIDE_EDITED_SCENE",
			"Node is internal or is not owned by the current edited scene."
		)
	if str(root.get_path_to(target)) != node_path:
		return _error("INVALID_NODE_PATH", "node_path must use its canonical relative spelling.")
	var selection := _editor_interface.get_selection()
	selection.clear()
	selection.add_node(target)
	return _success({
		"scene_path": root.scene_file_path,
		"scene_token": _scene_token(root),
		"selected_path": str(root.get_path_to(target)),
		"selected_name": str(target.name),
		"selected_type": target.get_class(),
	})


func _validate_node_path(node_path: String) -> Dictionary:
	if node_path.is_empty():
		return _error("INVALID_NODE_PATH", "node_path must not be empty.")
	if node_path.begins_with("/"):
		return _error("NODE_OUTSIDE_EDITED_SCENE", "Absolute node paths are not allowed.")
	if node_path.contains("\\"):
		return _error("INVALID_NODE_PATH", "Backslash path separators are not canonical.")
	var parsed_path := NodePath(node_path)
	if parsed_path.get_subname_count() > 0:
		return _error("INVALID_NODE_PATH", "NodePath subnames are not allowed.")
	if node_path == ".":
		return {}
	for segment in node_path.split("/", true):
		if segment == "..":
			return _error("NODE_OUTSIDE_EDITED_SCENE", "Node path escapes the edited scene.")
		if segment.is_empty() or segment == ".":
			return _error(
				"INVALID_NODE_PATH", "node_path must use canonical non-empty components."
			)
	return {}


func _is_canonical_edited_scene_node(root: Node, node: Node) -> bool:
	if not _is_owned_edited_scene_descendant(root, node):
		return false
	if node == root:
		return true
	var scan_steps := 0
	var current := node
	while current != root:
		var parent := current.get_parent()
		if parent == null:
			return false
		var visible_child := false
		var child_count := parent.get_child_count(false)
		for child_index in range(child_count):
			if scan_steps >= MAX_SCENE_SCAN_STEPS:
				return false
			scan_steps += 1
			if parent.get_child(child_index, false) == current:
				visible_child = true
				break
		if not visible_child:
			return false
		current = parent
	return true


func _is_owned_edited_scene_descendant(root: Node, node: Node) -> bool:
	return node == root or (root.is_ancestor_of(node) and node.owner == root)


func _count_selected_scene_nodes(root: Node) -> int:
	if root == null:
		return 0
	var count := 0
	var candidates := _editor_interface.get_selection().get_selected_nodes()
	for index in range(mini(candidates.size(), MAX_SELECTED_NODES)):
		var candidate: Variant = candidates[index]
		if candidate is Node and _is_canonical_edited_scene_node(root, candidate):
			count += 1
	return count


func _scene_token(root: Node) -> String:
	var context := HashingContext.new()
	if context.start(HashingContext.HASH_SHA256) != OK:
		return ""
	var identity := "%s\n%s\n%s" % [_project_root, root.scene_file_path, root.get_instance_id()]
	if context.update(identity.to_utf8_buffer()) != OK:
		return ""
	return context.finish().hex_encode()


func _authentication_proof(role: String, client_nonce: String, server_nonce: String) -> String:
	var canonical := "\n".join(PackedStringArray([
		AUTH_DOMAIN,
		role,
		str(PROTOCOL_VERSION),
		_project_root,
		client_nonce,
		server_nonce,
	]))
	var hmac_context := HMACContext.new()
	if hmac_context.start(HashingContext.HASH_SHA256, _token.to_utf8_buffer()) != OK:
		return ""
	if hmac_context.update(canonical.to_utf8_buffer()) != OK:
		return ""
	return hmac_context.finish().hex_encode()


func _random_nonce() -> String:
	var crypto := Crypto.new()
	return Marshalls.raw_to_base64(crypto.generate_random_bytes(24)).replace("+", "-").replace("/", "_").trim_suffix("=")


func _constant_time_equal(left: String, right: String) -> bool:
	var left_bytes := left.to_utf8_buffer()
	var right_bytes := right.to_utf8_buffer()
	var difference := left_bytes.size() ^ right_bytes.size()
	var comparison_size := maxi(left_bytes.size(), right_bytes.size())
	for index in range(comparison_size):
		var left_byte := left_bytes[index] if index < left_bytes.size() else 0
		var right_byte := right_bytes[index] if index < right_bytes.size() else 0
		difference |= left_byte ^ right_byte
	return difference == 0


static func _is_strong_token(token: String) -> bool:
	var expression := RegEx.new()
	if expression.compile("^[A-Za-z0-9_-]{43,}$") != OK:
		return false
	return expression.search(token) != null


static func _is_allowed_server_url(url: String) -> bool:
	var expression := RegEx.new()
	if expression.compile("^(?:ws://127\\.0\\.0\\.1|ws://\\[::1\\]):([0-9]{1,5})$") != OK:
		return false
	var matched := expression.search(url)
	if matched == null:
		return false
	var port := matched.get_string(1).to_int()
	return port > 0 and port <= 65535


func _reject_peer(reason: String, close_code: int) -> void:
	_authenticated = false
	_reset_authentication_state()
	_next_reconnect_msec = Time.get_ticks_msec() + RECONNECT_DELAY_MSEC
	if _socket.get_ready_state() == WebSocketPeer.STATE_OPEN:
		_socket.close(close_code, reason.left(120))
	else:
		_socket = WebSocketPeer.new()
	push_warning("[WorldKit MCP] Closed bridge peer: %s" % reason)


func _send_response(request_id: String, result: Dictionary) -> void:
	_send_json({
		"type": "response",
		"protocol_version": PROTOCOL_VERSION,
		"request_id": request_id,
		"ok": result.get("ok", false),
		"code": result.get("code", "INTERNAL_ERROR"),
		"message": result.get("message", ""),
		"data": result.get("data", {}),
	})


func _send_json(message: Dictionary) -> void:
	if _socket.get_ready_state() == WebSocketPeer.STATE_OPEN:
		_socket.send_text(JSON.stringify(message))


func _success(data: Dictionary) -> Dictionary:
	return {
		"ok": true,
		"code": "OK",
		"message": "Request completed.",
		"data": data,
	}


func _error(code: String, message: String) -> Dictionary:
	return {
		"ok": false,
		"code": code,
		"message": message,
		"data": {},
	}
