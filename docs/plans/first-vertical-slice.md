# First vertical slice

- [x] Define a separate optional control-plane boundary.
- [x] Prove authenticated, root-pinned WebSocket connection with a fake Godot client.
- [x] Prove request IDs, success/error envelopes, timeout, and disconnect behavior.
- [x] Expose five narrow FastMCP tools with strict-client-friendly schemas.
- [x] Implement the Godot 4.6 EditorPlugin outbound client and edited-scene-only selection.
- [x] Run Python suite, schema/import checks, lint, and Godot 4.6 editor loading.
- [x] Prove the real optional plugin through a disposable headless-editor E2E: mutual authentication, bounded wide-scene inspection, selection, readback, and path/scene rejection lanes.

The slice is intentionally read-mostly. Its only editor mutation is changing the editor selection to an already existing node inside the currently edited scene.

The automated E2E uses a real headless Godot 4.6 editor and the production plugin/bridge chain. It does not prove visible UI rendering and does not replace WorldKit's eventual human editor/gameplay manual-QA gate.
