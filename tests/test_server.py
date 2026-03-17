"""Tests for cited_agents.server module."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

import httpx
import pytest

from cited_agents.registry import Registry
from cited_agents.server import AgentServer


@pytest.fixture
def registry(tmp_path: Path) -> Registry:
    """Create a fresh registry."""
    return Registry(db_path=tmp_path / "test-server.db")


@pytest.fixture
def sample_blueprint() -> dict:
    return {
        "slug": "test-agent",
        "title": "Test Agent",
        "description": "A test agent",
        "version": "1.0.0",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        "output_schema": {"type": "object", "properties": {"result": {"type": "string"}}},
        "examples": [{"label": "Test", "input": {"q": "hello"}}],
        "spawn_protocol": {"run": "echo test", "required_env": ["ANTHROPIC_API_KEY"]},
        "runtime": {"env": [{"name": "ANTHROPIC_API_KEY", "required": True}]},
    }


@pytest.fixture
def server(registry: Registry) -> AgentServer:
    """Start an AgentServer on an ephemeral port in a background thread."""
    srv = AgentServer(host="127.0.0.1", port=0, registry=registry, max_workers=2)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.1)  # Wait for server to start
    yield srv
    srv.shutdown()
    thread.join(timeout=2)


@pytest.fixture
def base_url(server: AgentServer) -> str:
    """Get the base URL of the test server."""
    host, port = server.server_address
    return f"http://{host}:{port}"


class TestHealthEndpoint:
    def test_health(self, base_url: str) -> None:
        resp = httpx.get(f"{base_url}/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["agents_installed"] == 0


class TestRESTEndpoints:
    def test_get_agents_empty(self, base_url: str) -> None:
        resp = httpx.get(f"{base_url}/api/agents")
        assert resp.status_code == 200
        data = resp.json()
        assert data["agents"] == []
        assert data["count"] == 0

    def test_get_agents_with_agent(self, base_url: str, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("test-agent", "1.0.0", Path("/tmp/test"), sample_blueprint)
        resp = httpx.get(f"{base_url}/api/agents")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 1
        assert data["agents"][0]["slug"] == "test-agent"
        assert data["agents"][0]["ready"] is False  # No API key stored

    def test_not_found(self, base_url: str) -> None:
        resp = httpx.get(f"{base_url}/api/nonexistent")
        assert resp.status_code == 404


class TestMCPProtocol:
    def _rpc(self, base_url: str, method: str, params: dict | None = None, req_id: int = 1) -> httpx.Response:
        body: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params:
            body["params"] = params
        return httpx.post(f"{base_url}/api/mcp", json=body)

    def test_initialize(self, base_url: str) -> None:
        resp = self._rpc(base_url, "initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test"},
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["result"]["protocolVersion"] == "2025-03-26"
        assert "cited-agents-local" in data["result"]["serverInfo"]["name"]

    def test_tools_list(self, base_url: str) -> None:
        resp = self._rpc(base_url, "tools/list")
        assert resp.status_code == 200
        tools = resp.json()["result"]["tools"]
        assert len(tools) == 5
        names = {t["name"] for t in tools}
        assert names == {"list_installed_agents", "run_agent", "search_agents", "install_agent", "list_available_keys"}

    def test_ping(self, base_url: str) -> None:
        resp = self._rpc(base_url, "ping")
        assert resp.status_code == 200
        assert resp.json()["result"] == {}

    def test_notification_returns_202(self, base_url: str) -> None:
        body = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        resp = httpx.post(f"{base_url}/api/mcp", json=body)
        assert resp.status_code == 202

    def test_unknown_method(self, base_url: str) -> None:
        resp = self._rpc(base_url, "nonexistent/method")
        assert resp.status_code == 200
        assert "error" in resp.json()
        assert resp.json()["error"]["code"] == -32601

    def test_mcp_docs_get(self, base_url: str) -> None:
        resp = httpx.get(f"{base_url}/api/mcp")
        assert resp.status_code == 200
        data = resp.json()
        assert "tools" in data
        assert data["name"] == "cited-agents-local"

    def test_delete_mcp(self, base_url: str) -> None:
        resp = httpx.delete(f"{base_url}/api/mcp")
        assert resp.status_code == 200


class TestToolListInstalled:
    def _call_tool(self, base_url: str, name: str, args: dict | None = None) -> dict:
        resp = httpx.post(f"{base_url}/api/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args or {}},
        })
        return resp.json()["result"]

    def test_empty_registry(self, base_url: str) -> None:
        result = self._call_tool(base_url, "list_installed_agents")
        assert result["isError"] is False
        assert "No agents installed" in result["content"][0]["text"]

    def test_with_agent(self, base_url: str, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("test-agent", "1.0.0", Path("/tmp/test"), sample_blueprint)
        result = self._call_tool(base_url, "list_installed_agents")
        assert result["isError"] is False
        data = json.loads(result["content"][0]["text"])
        assert len(data) == 1
        assert data[0]["slug"] == "test-agent"
        assert "input_schema" in data[0]


class TestToolRunAgent:
    def _call_tool(self, base_url: str, name: str, args: dict) -> dict:
        resp = httpx.post(f"{base_url}/api/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })
        return resp.json()["result"]

    def test_not_installed(self, base_url: str) -> None:
        result = self._call_tool(base_url, "run_agent", {"slug": "nonexistent", "input": {}})
        assert result["isError"] is True
        assert "not installed" in result["content"][0]["text"]

    @patch("cited_agents.server.run_agent")
    def test_successful_run(self, mock_run: MagicMock, base_url: str, registry: Registry, sample_blueprint: dict) -> None:
        registry.register("test-agent", "1.0.0", Path("/tmp/test"), sample_blueprint)
        mock_run.return_value = {"result": "success"}

        result = self._call_tool(base_url, "run_agent", {"slug": "test-agent", "input": {"q": "test"}})
        assert result["isError"] is False
        output = json.loads(result["content"][0]["text"])
        assert output["result"] == "success"


class TestToolSearchAgents:
    def _call_tool(self, base_url: str, name: str, args: dict) -> dict:
        resp = httpx.post(f"{base_url}/api/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })
        return resp.json()["result"]

    @patch("cited_agents.server.platform_search")
    def test_search_proxy(self, mock_search: MagicMock, base_url: str) -> None:
        mock_search.return_value = {"data": [{"slug": "test-agent", "title": "Test"}], "total": 1}
        result = self._call_tool(base_url, "search_agents", {"q": "test"})
        assert result["isError"] is False
        mock_search.assert_called_once()

    @patch("cited_agents.server.platform_search")
    def test_search_network_error(self, mock_search: MagicMock, base_url: str) -> None:
        mock_search.side_effect = PlatformError(500, "Server error")
        result = self._call_tool(base_url, "search_agents", {"q": "test"})
        assert result["isError"] is True
        assert "Search failed" in result["content"][0]["text"]


class TestToolInstallAgent:
    def _call_tool(self, base_url: str, name: str, args: dict) -> dict:
        resp = httpx.post(f"{base_url}/api/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })
        return resp.json()["result"]

    @patch("cited_agents.server.ensure_installed")
    @patch("cited_agents.server.fetch_blueprint")
    def test_successful_install(self, mock_fetch: MagicMock, mock_install: MagicMock, base_url: str, sample_blueprint: dict) -> None:
        mock_fetch.return_value = sample_blueprint
        mock_install.return_value = Path("/tmp/cache/test")

        result = self._call_tool(base_url, "install_agent", {"slug": "test-agent"})
        assert result["isError"] is False
        assert "Installed test-agent" in result["content"][0]["text"]

    @patch("cited_agents.server.fetch_blueprint")
    def test_agent_not_found(self, mock_fetch: MagicMock, base_url: str) -> None:
        mock_fetch.side_effect = AgentNotFoundError(404, "Not found")
        result = self._call_tool(base_url, "install_agent", {"slug": "nonexistent"})
        assert result["isError"] is True
        assert "not found" in result["content"][0]["text"]


class TestToolListKeys:
    def _call_tool(self, base_url: str, name: str, args: dict | None = None) -> dict:
        resp = httpx.post(f"{base_url}/api/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args or {}},
        })
        return resp.json()["result"]

    def test_no_keys(self, base_url: str) -> None:
        result = self._call_tool(base_url, "list_available_keys")
        assert result["isError"] is False
        assert "No API keys" in result["content"][0]["text"]

    def test_with_keys(self, base_url: str, registry: Registry) -> None:
        registry.set_key("ANTHROPIC_API_KEY", "sk-test")
        result = self._call_tool(base_url, "list_available_keys")
        assert result["isError"] is False
        data = json.loads(result["content"][0]["text"])
        assert len(data) == 1
        assert data[0]["name"] == "ANTHROPIC_API_KEY"
        assert data[0]["sdk"] == "anthropic"
        # Ensure value is NOT exposed
        assert "sk-test" not in result["content"][0]["text"]


# Import PlatformError and AgentNotFoundError for the mock side_effects
from cited_agents.client import PlatformError, AgentNotFoundError
