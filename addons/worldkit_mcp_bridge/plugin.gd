@tool
extends EditorPlugin
## Optional WorldKit MCP editor bridge. This plugin does not register autoloads.

const BridgeClientScript := preload("res://addons/worldkit_mcp_bridge/bridge_client.gd")

var _bridge_client: Node


func _enter_tree() -> void:
	_bridge_client = BridgeClientScript.new()
	_bridge_client.name = "WorldKitMCPBridgeClient"
	_bridge_client.set_editor_interface(get_editor_interface())
	add_child(_bridge_client)


func _exit_tree() -> void:
	if _bridge_client != null:
		_bridge_client.shutdown()
		_bridge_client.queue_free()
		_bridge_client = null
