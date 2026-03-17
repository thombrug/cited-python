"""Local HTTP/MCP server for cited agents.

Serves installed agents over HTTP with both REST and MCP (JSON-RPC 2.0)
endpoints. Designed as a foreground process started by `cited serve`.

Endpoints:
    GET  /health              — Health check
    GET  /api/agents          — REST: list installed agents
    POST /api/agents/{slug}/run — REST: execute an installed agent
    GET  /api/mcp             — MCP server documentation
    POST /api/mcp             — MCP JSON-RPC 2.0 endpoint
    DELETE /api/mcp           — Session close
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Any
from pathlib import Path

from rich.console import Console

from . import __version__
from .registry import Registry, get_registry
from .runner import run_agent, ensure_installed, RunError
from .client import fetch_blueprint, search_agents as platform_search, AgentNotFoundError, PlatformError


MCP_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_PORT = 9090
DEFAULT_HOST = "127.0.0.1"

err_console = Console(stderr=True)

SERVER_INSTRUCTIONS = """\
Cited Agents Local Server — run science-backed AI agents locally.

## Quick Start
1. list_available_keys — See which API keys (SDKs) are configured.
2. list_installed_agents — See what agents are installed and ready.
3. run_agent — Execute an installed agent with JSON input.

## Installing New Agents
1. search_agents — Find agents on the platform catalog (requires network).
2. install_agent — Install an agent locally (requires network, one-time).
3. run_agent — Execute the installed agent (works offline after install).

## Agent I/O
Every agent reads JSON input and writes JSON output.
Use the agent's input_schema (visible in list_installed_agents) to construct valid input.

## API Keys
Stored API keys are automatically injected into agent environments.
Use list_available_keys to see configured SDKs.
"""

MCP_TOOLS = [
    {
        "name": "list_installed_agents",
        "description": "List all locally installed agents with their metadata, input/output schemas, and readiness status.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {
            "title": "List Installed Agents",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "run_agent",
        "description": "Execute a locally installed agent with JSON input. Returns the agent's JSON output. Stored API keys are injected automatically.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Agent slug (e.g. 'dfmea-agent')"},
                "input": {"type": "object", "description": "JSON input matching the agent's input_schema"},
                "skip_validation": {"type": "boolean", "description": "Skip input/output validation (default: false)"},
                "output_mode": {"type": "string", "description": "Output mode: 'data' (default) or 'full'"},
            },
            "required": ["slug", "input"],
        },
        "annotations": {
            "title": "Run Agent",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    },
    {
        "name": "search_agents",
        "description": "Search the Cited Agents platform catalog for agents. Auto-filters by your available SDK keys. Requires network.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "Search query (keywords, topic, DOI)"},
                "tag": {"type": "string", "description": "Filter by tag"},
                "limit": {"type": "number", "description": "Max results (default 10)"},
            },
        },
        "annotations": {
            "title": "Search Agents",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "install_agent",
        "description": "Install an agent from the platform to the local registry. One-time operation — after install, the agent works offline. Requires network.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Agent slug (e.g. 'dfmea-agent')"},
                "version": {"type": "string", "description": "Version to install (default: latest)"},
            },
            "required": ["slug"],
        },
        "annotations": {
            "title": "Install Agent",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "list_available_keys",
        "description": "List configured API keys and their SDKs. Never returns key values — only names and SDK types. Use this to know which SDKs are available before searching.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {
            "title": "List Available Keys",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


# ── HTTP Request Handler ─────────────────────────────────────────────────────

class AgentRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the local agent server."""

    server: AgentServer  # type hint for the server attribute

    def do_GET(self) -> None:
        if self.path == "/health":
            self._handle_health()
        elif self.path == "/api/mcp":
            self._handle_mcp_docs()
        elif self.path == "/api/agents" or self.path.startswith("/api/agents?"):
            self._handle_list_agents()
        else:
            self._send_error(404, "Not found")

    def do_POST(self) -> None:
        if self.path == "/api/mcp":
            body = self._read_json_body()
            if body is None:
                return
            self._handle_mcp_rpc(body)
        elif (m := re.match(r"^/api/agents/([a-z0-9-]+)/run$", self.path)):
            self._handle_run_agent_rest(m.group(1))
        else:
            self._send_error(404, "Not found")

    def do_DELETE(self) -> None:
        if self.path == "/api/mcp":
            self._send_json({}, 200)
        else:
            self._send_error(404, "Not found")

    # ── Route handlers ──────────────────────────────────────────────────────

    def _handle_health(self) -> None:
        agents = self.server.registry.list_all()
        sdks = self.server.registry.available_sdks()
        self._send_json({
            "status": "ok",
            "agents_installed": len(agents),
            "available_sdks": sdks,
        })

    def _handle_mcp_docs(self) -> None:
        self._send_json({
            "name": "cited-agents-local",
            "version": __version__,
            "description": "Local MCP server for Cited Agents. POST JSON-RPC 2.0 to this endpoint.",
            "tools": [{"name": t["name"], "description": t["description"]} for t in MCP_TOOLS],
            "instructions": SERVER_INSTRUCTIONS,
        })

    def _handle_list_agents(self) -> None:
        agents = self.server.registry.list_all()
        data = []
        for agent in agents:
            env = self.server.registry.get_env_for_agent(agent.slug)
            # Check which required env vars are satisfied
            spawn = agent.blueprint.get("spawn_protocol", {})
            required = set(spawn.get("required_env", []))
            runtime_env = agent.blueprint.get("runtime", {}).get("env", [])
            for v in runtime_env:
                if v.get("required"):
                    required.add(v["name"])
            satisfied = all(
                name in env or os.environ.get(name)
                for name in required
            )
            data.append({
                "slug": agent.slug,
                "version": agent.version,
                "title": agent.title,
                "description": agent.description,
                "status": agent.status,
                "ready": satisfied,
                "installed_at": agent.installed_at,
            })
        self._send_json({"agents": data, "count": len(data)})

    def _handle_run_agent_rest(self, slug: str) -> None:
        body = self._read_json_body()
        if body is None:
            return
        result = self._tool_run_agent({"slug": slug, "input": body})
        if result.get("isError"):
            self._send_error(400, result["content"][0]["text"])
        else:
            self._send_json(json.loads(result["content"][0]["text"]))

    # ── MCP JSON-RPC dispatch ───────────────────────────────────────────────

    def _handle_mcp_rpc(self, body: dict) -> None:
        method = body.get("method", "")
        req_id = body.get("id")

        if method == "initialize":
            response = self._mcp_initialize(body)
        elif method in ("notifications/initialized", "notifications/cancelled"):
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        elif method == "ping":
            response = {"jsonrpc": "2.0", "id": req_id, "result": {}}
        elif method == "tools/list":
            response = self._mcp_tools_list(body)
        elif method == "tools/call":
            response = self._mcp_tools_call(body)
        else:
            response = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }

        self._send_json(response)

    def _mcp_initialize(self, request: dict) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": request.get("id"),
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": "cited-agents-local",
                    "version": __version__,
                },
                "instructions": SERVER_INSTRUCTIONS,
            },
        }

    def _mcp_tools_list(self, request: dict) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": request.get("id"),
            "result": {"tools": MCP_TOOLS},
        }

    def _mcp_tools_call(self, request: dict) -> dict:
        params = request.get("params", {})
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})

        tool_map = {
            "list_installed_agents": self._tool_list_installed,
            "run_agent": self._tool_run_agent,
            "search_agents": self._tool_search_agents,
            "install_agent": self._tool_install_agent,
            "list_available_keys": self._tool_list_keys,
        }

        handler = tool_map.get(tool_name)
        if handler is None:
            result = {
                "content": [{"type": "text", "text": f"Unknown tool: {tool_name}"}],
                "isError": True,
            }
        else:
            result = handler(arguments)

        return {
            "jsonrpc": "2.0",
            "id": request.get("id"),
            "result": result,
        }

    # ── MCP Tool implementations ────────────────────────────────────────────

    def _tool_list_installed(self, args: dict) -> dict:
        agents = self.server.registry.list_all()
        if not agents:
            return {
                "content": [{"type": "text", "text": "No agents installed. Use install_agent to install one from the platform."}],
                "isError": False,
            }

        data = []
        for agent in agents:
            env = self.server.registry.get_env_for_agent(agent.slug)
            spawn = agent.blueprint.get("spawn_protocol", {})
            required = set(spawn.get("required_env", []))
            runtime_env = agent.blueprint.get("runtime", {}).get("env", [])
            for v in runtime_env:
                if v.get("required"):
                    required.add(v["name"])
            satisfied = all(
                name in env or os.environ.get(name)
                for name in required
            )
            data.append({
                "slug": agent.slug,
                "version": agent.version,
                "title": agent.title,
                "description": agent.description,
                "status": agent.status,
                "ready": satisfied,
                "input_schema": agent.blueprint.get("input_schema", {}),
                "output_schema": agent.blueprint.get("output_schema", {}),
                "examples": agent.blueprint.get("examples", []),
            })

        return {
            "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
            "isError": False,
        }

    def _tool_run_agent(self, args: dict) -> dict:
        slug = args.get("slug", "")
        input_data = args.get("input", {})

        agent = self.server.registry.get(slug)
        if not agent:
            return {
                "content": [{"type": "text", "text": f"Agent '{slug}' is not installed. Use install_agent first."}],
                "isError": True,
            }

        # Inject stored API keys into environment for the duration of the run
        stored_env = self.server.registry.get_env_for_agent(slug)
        old_env: dict[str, str | None] = {}
        for key, val in stored_env.items():
            old_env[key] = os.environ.get(key)
            os.environ[key] = val

        try:
            future = self.server.executor.submit(
                run_agent,
                slug,
                agent.version,
                input_data,
                agent.blueprint,
                skip_validation=args.get("skip_validation", False),
                output_mode=args.get("output_mode"),
            )
            output = future.result(timeout=660)
            return {
                "content": [{"type": "text", "text": json.dumps(output, indent=2)}],
                "isError": False,
            }
        except RunError as e:
            return {
                "content": [{"type": "text", "text": f"Agent error: {e}"}],
                "isError": True,
            }
        except Exception as e:
            return {
                "content": [{"type": "text", "text": f"Unexpected error: {e}"}],
                "isError": True,
            }
        finally:
            # Restore original environment
            for key, val in old_env.items():
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val

    def _tool_search_agents(self, args: dict) -> dict:
        query = args.get("q", "")
        tag = args.get("tag")
        limit = int(args.get("limit", 10))

        # Smart SDK filtering: check available keys
        available_sdks = self.server.registry.available_sdks()

        try:
            result = platform_search(query=query, tag=tag, limit=limit)
        except PlatformError as e:
            return {
                "content": [{"type": "text", "text": f"Search failed: {e.message}"}],
                "isError": True,
            }

        agents = result.get("data", [])

        if available_sdks and agents:
            # Partition results: compatible first, then alternatives
            compatible = [a for a in agents if a.get("sdk") in available_sdks]
            alternatives = [a for a in agents if a.get("sdk") not in available_sdks]

            if compatible:
                response_text = json.dumps({
                    "agents": compatible,
                    "total_results": result.get("total", 0),
                    "filtered_by_sdk": available_sdks,
                }, indent=2)
                if alternatives:
                    alt_sdks = sorted({a.get("sdk", "unknown") for a in alternatives})
                    response_text += f"\n\nNote: {len(alternatives)} additional agent(s) found using other SDKs ({', '.join(alt_sdks)}). Use search without SDK filter to see all."
                return {"content": [{"type": "text", "text": response_text}], "isError": False}
            elif alternatives:
                alt_sdks = sorted({a.get("sdk", "unknown") for a in alternatives})
                response_text = json.dumps({"agents": alternatives, "total_results": result.get("total", 0)}, indent=2)
                response_text += f"\n\nNo agents found for your configured SDKs ({', '.join(available_sdks)}). These agents use: {', '.join(alt_sdks)}. Consider adding a key with `cited keys set`."
                return {"content": [{"type": "text", "text": response_text}], "isError": False}

        return {
            "content": [{"type": "text", "text": json.dumps(result, indent=2)}],
            "isError": False,
        }

    def _tool_install_agent(self, args: dict) -> dict:
        slug = args.get("slug", "")
        version = args.get("version")

        try:
            blueprint = fetch_blueprint(slug, version)
        except AgentNotFoundError:
            return {
                "content": [{"type": "text", "text": f"Agent '{slug}' not found on the platform."}],
                "isError": True,
            }
        except PlatformError as e:
            return {
                "content": [{"type": "text", "text": f"Platform error: {e.message}"}],
                "isError": True,
            }

        spawn = blueprint.get("spawn_protocol", {})
        resolved_version = blueprint.get("version", version or "latest")
        content_hash = spawn.get("content_hash")

        try:
            cache_dir = ensure_installed(slug, resolved_version, content_hash, spawn, blueprint)
        except RunError as e:
            return {
                "content": [{"type": "text", "text": f"Install failed: {e}"}],
                "isError": True,
            }

        self.server.registry.register(slug, resolved_version, cache_dir, blueprint)

        # Check if required env vars are available
        required_env = spawn.get("required_env", [])
        missing = [name for name in required_env if not self.server.registry.get_key(name) and not os.environ.get(name)]

        msg = f"Installed {slug}@{resolved_version} successfully."
        if missing:
            msg += f"\n\nWarning: Missing API keys: {', '.join(missing)}. Store them with `cited keys set <name> <value>` before running."

        return {"content": [{"type": "text", "text": msg}], "isError": False}

    def _tool_list_keys(self, args: dict) -> dict:
        keys = self.server.registry.list_keys()
        if not keys:
            return {
                "content": [{"type": "text", "text": "No API keys configured. Use `cited keys set <name> <value>` to store keys."}],
                "isError": False,
            }

        data = [{"name": k.name, "sdk": k.sdk} for k in keys]
        return {
            "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
            "isError": False,
        }

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _read_json_body(self) -> dict | None:
        content_length = int(self.headers.get("Content-Length", 0))
        if content_length == 0:
            self._send_error(400, "Empty request body")
            return None
        try:
            raw = self.rfile.read(content_length)
            return json.loads(raw)
        except json.JSONDecodeError:
            self._send_error(400, "Invalid JSON")
            return None

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status: int, message: str) -> None:
        self._send_json({"error": message}, status)

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default HTTP logging — use rich console instead
        err_console.print(f"[dim]{args[0]} {args[1]} {args[2]}[/dim]")


# ── Server class ─────────────────────────────────────────────────────────────

class AgentServer(HTTPServer):
    """HTTP server with registry and thread pool."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        registry: Registry | None = None,
        max_workers: int = 4,
    ) -> None:
        super().__init__((host, port), AgentRequestHandler)
        self.registry = registry or get_registry()
        self.executor = ThreadPoolExecutor(max_workers=max_workers)

    def shutdown_gracefully(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.registry.close()
        threading.Thread(target=self.shutdown).start()


# ── Entry point ──────────────────────────────────────────────────────────────

def start_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    """Start the local agent server (blocking). Called by `cited serve`."""
    # Load stored API keys into the process environment
    registry = get_registry()
    keys = registry.list_keys()
    for key in keys:
        val = registry.get_key(key.name)
        if val and not os.environ.get(key.name):
            os.environ[key.name] = val

    agents = registry.list_all()
    sdks = registry.available_sdks()

    try:
        server = AgentServer(host=host, port=port, registry=registry)
    except OSError as e:
        err_console.print(f"[red]Cannot start server: {e}[/red]")
        err_console.print(f"[dim]Try a different port: cited serve --port 8080[/dim]")
        sys.exit(1)

    def signal_handler(signum: int, frame: Any) -> None:
        err_console.print("\n[yellow]Shutting down...[/yellow]")
        server.shutdown_gracefully()

    signal.signal(signal.SIGINT, signal_handler)
    try:
        signal.signal(signal.SIGTERM, signal_handler)
    except (OSError, ValueError):
        pass  # SIGTERM not available on Windows

    err_console.print(f"[bold green]Cited Agents server running[/bold green]")
    err_console.print(f"  HTTP:  http://{host}:{port}/api/agents")
    err_console.print(f"  MCP:   http://{host}:{port}/api/mcp")
    err_console.print(f"  Agents: {len(agents)} installed")
    if sdks:
        err_console.print(f"  SDKs:  {', '.join(sdks)}")
    err_console.print()
    err_console.print(f"[dim]Add to your MCP client config:[/dim]")
    err_console.print(f'  [cyan]{{"mcpServers": {{"cited-local": {{"url": "http://{host}:{port}/api/mcp"}}}}}}[/cyan]')
    err_console.print(f"\n[dim]Press Ctrl+C to stop[/dim]\n")

    server.serve_forever()
