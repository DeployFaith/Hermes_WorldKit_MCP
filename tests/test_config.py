from __future__ import annotations

import math
from pathlib import Path

import pytest
from conftest import TEST_TOKEN

from worldkit_mcp.config import Config


def _valid_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WORLDKIT_MCP_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("WORLDKIT_PROJECT_ROOT", str(tmp_path))


def test_config_requires_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("WORLDKIT_MCP_TOKEN", raising=False)
    monkeypatch.setenv("WORLDKIT_PROJECT_ROOT", str(tmp_path))

    with pytest.raises(ValueError, match="WORLDKIT_MCP_TOKEN"):
        Config.from_env()


@pytest.mark.parametrize("token", ["short", "A" * 42, "A" * 42 + "!"])
def test_config_requires_token_urlsafe_32_strength(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    token: str,
):
    monkeypatch.setenv("WORLDKIT_MCP_TOKEN", token)
    monkeypatch.setenv("WORLDKIT_PROJECT_ROOT", str(tmp_path))

    with pytest.raises(ValueError, match="token_urlsafe\(32\)"):
        Config.from_env()


def test_config_requires_existing_project_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("WORLDKIT_MCP_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("WORLDKIT_PROJECT_ROOT", str(tmp_path / "missing"))

    with pytest.raises(ValueError, match="WORLDKIT_PROJECT_ROOT"):
        Config.from_env()


def test_config_canonicalizes_project_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _valid_environment(monkeypatch, tmp_path)

    config = Config.from_env()

    assert config.project_root == tmp_path.resolve()
    assert config.host == "127.0.0.1"


@pytest.mark.parametrize("timeout", ["0", "-1", "inf", "-inf", "nan"])
def test_config_requires_finite_positive_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    timeout: str,
):
    _valid_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("WORLDKIT_MCP_REQUEST_TIMEOUT", timeout)

    with pytest.raises(ValueError, match="finite and greater than zero"):
        Config.from_env()


@pytest.mark.parametrize("port", ["-1", "65536"])
def test_config_rejects_port_outside_bind_range(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    port: str,
):
    _valid_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("WORLDKIT_MCP_WS_PORT", port)

    with pytest.raises(ValueError, match="between 0 and 65535"):
        Config.from_env()


def test_config_accepts_port_zero_as_ephemeral_bind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _valid_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("WORLDKIT_MCP_WS_PORT", "0")

    assert Config.from_env().port == 0


def test_positive_finite_timeout_control(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _valid_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("WORLDKIT_MCP_REQUEST_TIMEOUT", "0.125")

    assert math.isclose(Config.from_env().request_timeout, 0.125)
