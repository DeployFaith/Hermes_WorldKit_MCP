from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43,}\Z")


@dataclass(frozen=True, slots=True)
class Config:
    """Validated process configuration loaded from environment variables."""

    token: str
    project_root: Path
    host: str = "127.0.0.1"
    port: int = 6506
    request_timeout: float = 5.0

    @classmethod
    def from_env(cls) -> Config:
        """Load configuration while requiring a strong token and existing pinned root."""
        token = os.environ.get("WORLDKIT_MCP_TOKEN", "").strip()
        if not token:
            raise ValueError("WORLDKIT_MCP_TOKEN is required and must not be empty")
        if not _TOKEN_PATTERN.fullmatch(token):
            raise ValueError(
                "WORLDKIT_MCP_TOKEN must be URL-safe and at least as long as "
                "secrets.token_urlsafe(32)"
            )

        raw_root = os.environ.get("WORLDKIT_PROJECT_ROOT", "").strip()
        if not raw_root:
            raise ValueError("WORLDKIT_PROJECT_ROOT is required")
        project_root = Path(raw_root).expanduser().resolve()
        if not project_root.is_dir():
            raise ValueError("WORLDKIT_PROJECT_ROOT must name an existing directory")

        host = os.environ.get("WORLDKIT_MCP_WS_HOST", "127.0.0.1").strip()
        port = int(os.environ.get("WORLDKIT_MCP_WS_PORT", "6506"))
        timeout = float(os.environ.get("WORLDKIT_MCP_REQUEST_TIMEOUT", "5.0"))
        if not 0 <= port <= 65535:
            raise ValueError("WORLDKIT_MCP_WS_PORT must be between 0 and 65535")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError(
                "WORLDKIT_MCP_REQUEST_TIMEOUT must be finite and greater than zero"
            )

        return cls(
            token=token,
            project_root=project_root,
            host=host,
            port=port,
            request_timeout=timeout,
        )
