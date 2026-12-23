# -*- coding: utf-8 -*-
"""Embedded MCP (Model Context Protocol) server over Streamable HTTP.

Exposes the existing agent tool registry at ``POST /mcp`` so external MCP
clients (Muse, Claude Code, Cursor, ...) can call DSA's read-only data /
analysis tools without a separate sidecar service.

Design notes:
- Stateless JSON-RPC 2.0 transport (no SSE stream, no session ids); this is
  the stateless mode of the MCP Streamable HTTP transport. ``GET /mcp``
  returns 405 because the server never initiates messages.
- Disabled unless ``MCP_BEARER_TOKEN`` is set in the environment. When set,
  every request must carry ``Authorization: Bearer <token>``; the admin
  session cookie used by the Web UI is intentionally not accepted here.
- Phase 1 whitelist: only tools whose declared policy is ``read_only`` are
  listed/callable, minus ``get_portfolio_snapshot`` (private holdings).
  Triggering analysis, portfolio and system-config surfaces stay Web-only.
- Tool execution goes through :class:`src.agent.tool_surface.ToolSurface`,
  reusing its argument validation, stock-scope guard, redaction and audit.
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)

MCP_TOKEN_ENV = "MCP_BEARER_TOKEN"
SERVER_NAME = "daily-stock-analysis"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

# Read-only by policy but still private / out of scope for phase 1.
_EXCLUDED_TOOLS = frozenset({"get_portfolio_snapshot"})


def _configured_token() -> str:
    return os.environ.get(MCP_TOKEN_ENV, "").strip()


def _is_authorized(request: Request, expected_token: str) -> bool:
    header = request.headers.get("authorization", "")
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not presented.strip():
        return False
    return hmac.compare_digest(presented.strip(), expected_token)


def _default_surface():
    """Build a ToolSurface over the shared agent tool registry (lazy)."""
    from src.agent.factory import get_tool_registry
    from src.agent.tool_surface import ToolSurface

    return ToolSurface(get_tool_registry())


def _allowed_tools(surface) -> list[dict]:
    """MCP descriptors for whitelisted (read-only, non-private) tools."""
    allowed = []
    for descriptor in surface.list_tools(format="public"):
        if descriptor["name"] in _EXCLUDED_TOOLS:
            continue
        if descriptor.get("policy", {}).get("read_only") is not True:
            continue
        allowed.append(
            {
                "name": descriptor["name"],
                "description": descriptor["description"],
                "inputSchema": descriptor["parameters"],
                "annotations": {"readOnlyHint": True},
            }
        )
    return allowed


def _result(request_id: Any, result: dict) -> JSONResponse:
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": request_id, "result": result}
    )


def _error(request_id: Any, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        },
    )


def _call_tool(surface, params: dict) -> dict:
    """Execute one whitelisted tool and shape the MCP CallToolResult."""
    name = params.get("name")
    arguments = params.get("arguments") or {}
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return {
            "content": [{"type": "text", "text": "Invalid tools/call params."}],
            "isError": True,
        }
    if name not in {tool["name"] for tool in _allowed_tools(surface)}:
        return {
            "content": [
                {"type": "text", "text": f"Tool not available via MCP: {name}"}
            ],
            "isError": True,
        }

    from src.agent.tools.execution import ToolAccessContext

    stock_scope = None
    stock_code = arguments.get("stock_code")
    if isinstance(stock_code, str) and stock_code.strip():
        from src.agent.stock_scope import StockScope

        code = stock_code.strip()
        stock_scope = StockScope(expected_stock_code=code, allowed_stock_codes={code})

    outcome = surface.execute_tool(
        name,
        arguments,
        ToolAccessContext(
            stock_scope=stock_scope,
            backend="mcp",
            redact_result=True,
            max_result_bytes=1_048_576,
        ),
    )
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": outcome.get("result_text", "")}],
        "isError": not outcome.get("ok", False),
    }
    if outcome.get("ok") and isinstance(outcome.get("result"), (dict, list)):
        result["structuredContent"] = (
            outcome["result"]
            if isinstance(outcome["result"], dict)
            else {"items": outcome["result"]}
        )
    return result


def create_mcp_router(
    surface_factory: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    """Create the ``/mcp`` router; ``surface_factory`` is injectable for tests."""
    router = APIRouter(tags=["MCP"])
    factory = surface_factory or _default_surface

    @router.post("/mcp", include_in_schema=False)
    async def mcp_endpoint(request: Request):
        token = _configured_token()
        if not token:
            return _error(
                None,
                -32000,
                f"MCP is not enabled; set {MCP_TOKEN_ENV} to enable it.",
                status=503,
            )
        if not _is_authorized(request, token):
            response = _error(None, -32001, "Unauthorized", status=401)
            response.headers["WWW-Authenticate"] = "Bearer"
            return response

        try:
            payload = await request.json()
        except Exception:
            return _error(None, -32700, "Parse error", status=400)
        if not isinstance(payload, dict):
            return _error(None, -32600, "Invalid Request", status=400)

        method = payload.get("method")
        request_id = payload.get("id")
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        # Notifications (no id) need no response body.
        if request_id is None:
            return Response(status_code=202)

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = (
                requested
                if requested in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return _result(
                request_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "Read-only stock data/analysis tools from "
                        "daily_stock_analysis. Portfolio, config and "
                        "analysis-triggering actions are not exposed."
                    ),
                },
            )
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            surface = await run_in_threadpool(factory)
            return _result(request_id, {"tools": _allowed_tools(surface)})
        if method == "tools/call":
            surface = await run_in_threadpool(factory)
            outcome = await run_in_threadpool(_call_tool, surface, params)
            return _result(request_id, outcome)
        return _error(request_id, -32601, f"Method not found: {method}")

    @router.get("/mcp", include_in_schema=False)
    async def mcp_stream_unsupported():
        # Stateless mode: the server never opens an SSE stream.
        return _error(None, -32000, "SSE stream not supported", status=405)

    return router
