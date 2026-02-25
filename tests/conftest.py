"""Shared pytest fixtures for cited CLI tests."""

from __future__ import annotations

import pytest
from pathlib import Path
from unittest.mock import patch

from cited_agents.config import Config


@pytest.fixture
def tmp_config(tmp_path: Path) -> Config:
    """Config with cache_dir pointing to a temporary directory."""
    config = Config(
        api_url="https://test.citedagents.com",
        cache_dir=tmp_path / ".cited-agents",
    )
    config.ensure_dirs()
    return config


@pytest.fixture
def mock_config(tmp_config: Config):
    """Patch get_config() to return the tmp_config."""
    with patch("cited_agents.cache.get_config", return_value=tmp_config):
        yield tmp_config


@pytest.fixture
def sample_blueprint() -> dict:
    """A complete blueprint dict matching AgentBlueprint structure."""
    return {
        "agent_id": "uuid-123",
        "slug": "dfmea-agent",
        "title": "Design FMEA Agent",
        "description": "Runs FMEA analysis",
        "version": "1.0.0",
        "github_url": "https://github.com/thombrug/dfmea-agent",
        "commit_hash": "abc123",
        "github_tree_url": "https://github.com/thombrug/dfmea-agent/tree/abc123",
        "license": "MIT",
        "entrypoint": "src/main.py",
        "dependencies": {"python": ["anthropic>=0.40.0"]},
        "input_schema": {
            "type": "object",
            "properties": {
                "system_name": {"type": "string", "description": "System name"},
            },
            "required": ["system_name"],
        },
        "output_schema": {
            "type": "object",
            "properties": {
                "result": {"type": "string", "description": "Result"},
            },
        },
        "references": [{"type": "doi", "id": "10.3390/su12010077"}],
        "files": [],
        "construction_instructions": ["1. Clone..."],
        "spawn_protocol": {
            "install": "pip install 'dfmea-agent @ https://example.com/agent.whl'",
            "run": "dfmea-agent",
            "stdin": "json",
            "stdout": "json",
            "required_env": ["ANTHROPIC_API_KEY"],
            "content_hash": "sha256:abcdef123456",
            "package_url": "https://example.com/agent.whl",
            "fallback": {
                "install": "git clone https://github.com/thombrug/dfmea-agent agent && cd agent && git checkout abc123 && pip install anthropic>=0.40.0",
                "run": "python src/main.py",
            },
        },
        "runtime": {
            "env": [
                {"name": "ANTHROPIC_API_KEY", "required": True, "description": "API key"},
            ],
        },
        "examples": [
            {"label": "Brake System", "input": {"system_name": "Brake"}},
        ],
    }


@pytest.fixture
def sample_input_schema() -> dict:
    """JSON Schema for agent input."""
    return {
        "type": "object",
        "properties": {
            "system_name": {"type": "string", "description": "System name"},
            "components": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "function": {"type": "string"},
                    },
                    "required": ["name", "function"],
                },
            },
        },
        "required": ["system_name"],
    }
