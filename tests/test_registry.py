"""Tests for cited_agents.registry module."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from cited_agents.registry import Registry, InstalledAgent, StoredKey


@pytest.fixture
def registry(tmp_path: Path) -> Registry:
    """Create a fresh registry in a temp directory."""
    return Registry(db_path=tmp_path / "test-registry.db")


@pytest.fixture
def sample_blueprint() -> dict:
    return {
        "slug": "test-agent",
        "title": "Test Agent",
        "description": "A test agent",
        "version": "1.0.0",
        "spawn_protocol": {"required_env": ["ANTHROPIC_API_KEY"]},
        "runtime": {"env": [{"name": "ANTHROPIC_API_KEY", "required": True}]},
    }


class TestAgentCRUD:
    def test_register_and_get(self, registry: Registry, sample_blueprint: dict) -> None:
        agent = registry.register("test-agent", "1.0.0", Path("/tmp/cache/test"), sample_blueprint)
        assert agent.slug == "test-agent"
        assert agent.version == "1.0.0"
        assert agent.title == "Test Agent"
        assert agent.status == "installed"

        fetched = registry.get("test-agent")
        assert fetched is not None
        assert fetched.slug == "test-agent"
        assert fetched.blueprint["title"] == "Test Agent"

    def test_register_upsert(self, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("test-agent", "1.0.0", Path("/tmp/v1"), sample_blueprint)

        updated_bp = {**sample_blueprint, "version": "2.0.0", "title": "Updated Agent"}
        registry.register("test-agent", "2.0.0", Path("/tmp/v2"), updated_bp)

        agent = registry.get("test-agent")
        assert agent is not None
        assert agent.version == "2.0.0"
        assert agent.title == "Updated Agent"
        assert Path(agent.cache_path) == Path("/tmp/v2")

    def test_unregister(self, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("test-agent", "1.0.0", Path("/tmp/cache"), sample_blueprint)
        assert registry.unregister("test-agent") is True
        assert registry.get("test-agent") is None

    def test_unregister_nonexistent(self, registry: Registry) -> None:
        assert registry.unregister("nonexistent") is False

    def test_list_all_empty(self, registry: Registry) -> None:
        assert registry.list_all() == []

    def test_list_all_multiple(self, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("agent-a", "1.0.0", Path("/a"), {**sample_blueprint, "slug": "agent-a", "title": "A"})
        registry.register("agent-b", "2.0.0", Path("/b"), {**sample_blueprint, "slug": "agent-b", "title": "B"})

        agents = registry.list_all()
        assert len(agents) == 2
        assert agents[0].slug == "agent-a"
        assert agents[1].slug == "agent-b"

    def test_update_status(self, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("test-agent", "1.0.0", Path("/tmp"), sample_blueprint)
        registry.update_status("test-agent", "broken")

        agent = registry.get("test-agent")
        assert agent is not None
        assert agent.status == "broken"

    def test_blueprint_roundtrip(self, registry: Registry, sample_blueprint: dict) -> None:
        """Verify blueprint JSON survives storage and retrieval."""
        registry.register("test-agent", "1.0.0", Path("/tmp"), sample_blueprint)
        agent = registry.get("test-agent")
        assert agent is not None
        assert agent.blueprint == sample_blueprint


class TestAPIKeys:
    def test_set_and_get_key(self, registry: Registry) -> None:
        registry.set_key("ANTHROPIC_API_KEY", "sk-test-123")
        assert registry.get_key("ANTHROPIC_API_KEY") == "sk-test-123"

    def test_auto_detect_sdk(self, registry: Registry) -> None:
        registry.set_key("ANTHROPIC_API_KEY", "sk-test")
        registry.set_key("OPENAI_API_KEY", "sk-openai")

        keys = registry.list_keys()
        sdk_map = {k.name: k.sdk for k in keys}
        assert sdk_map["ANTHROPIC_API_KEY"] == "anthropic"
        assert sdk_map["OPENAI_API_KEY"] == "openai"

    def test_explicit_sdk(self, registry: Registry) -> None:
        registry.set_key("CUSTOM_KEY", "val", sdk="custom")
        keys = registry.list_keys()
        assert keys[0].sdk == "custom"

    def test_remove_key(self, registry: Registry) -> None:
        registry.set_key("ANTHROPIC_API_KEY", "sk-test")
        assert registry.remove_key("ANTHROPIC_API_KEY") is True
        assert registry.get_key("ANTHROPIC_API_KEY") is None

    def test_remove_nonexistent(self, registry: Registry) -> None:
        assert registry.remove_key("NONEXISTENT") is False

    def test_list_keys_empty(self, registry: Registry) -> None:
        assert registry.list_keys() == []

    def test_list_keys_no_values(self, registry: Registry) -> None:
        """Ensure list_keys returns StoredKey without values."""
        registry.set_key("ANTHROPIC_API_KEY", "sk-secret")
        keys = registry.list_keys()
        assert len(keys) == 1
        assert isinstance(keys[0], StoredKey)
        assert not hasattr(keys[0], "value")

    def test_available_sdks(self, registry: Registry) -> None:
        registry.set_key("ANTHROPIC_API_KEY", "sk-1")
        registry.set_key("OPENAI_API_KEY", "sk-2")
        sdks = registry.available_sdks()
        assert "anthropic" in sdks
        assert "openai" in sdks

    def test_available_sdks_empty(self, registry: Registry) -> None:
        assert registry.available_sdks() == []

    def test_get_env_for_agent(self, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("test-agent", "1.0.0", Path("/tmp"), sample_blueprint)
        registry.set_key("ANTHROPIC_API_KEY", "sk-test")

        env = registry.get_env_for_agent("test-agent")
        assert env == {"ANTHROPIC_API_KEY": "sk-test"}

    def test_get_env_for_agent_missing_key(self, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("test-agent", "1.0.0", Path("/tmp"), sample_blueprint)
        # Don't set the key
        env = registry.get_env_for_agent("test-agent")
        assert env == {}

    def test_get_env_for_nonexistent_agent(self, registry: Registry) -> None:
        assert registry.get_env_for_agent("nonexistent") == {}


class TestThreadSafety:
    def test_concurrent_writes(self, registry: Registry, sample_blueprint: dict) -> None:
        """Verify concurrent writes don't corrupt the database."""
        errors: list[Exception] = []

        def register_agent(i: int) -> None:
            try:
                registry.register(
                    f"agent-{i}", "1.0.0", Path(f"/tmp/{i}"),
                    {**sample_blueprint, "slug": f"agent-{i}"},
                )
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=register_agent, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert len(registry.list_all()) == 10
