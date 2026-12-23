# -*- coding: utf-8 -*-
"""Tests for the embedded MCP server (api/mcp_server.py)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.mcp_server import create_mcp_router
from src.agent.tool_surface import ToolSurface
from src.agent.tools.registry import (
    ToolDefinition,
    ToolParameter,
    ToolPolicy,
    ToolRegistry,
)


def _surface() -> ToolSurface:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="get_realtime_quote",
            description="quote",
            parameters=[
                ToolParameter(
                    name="stock_code", type="string", description="code"
                )
            ],
            handler=lambda stock_code: {"stock_code": stock_code, "price": 10.0},
            category="data",
            policy=ToolPolicy.declared(
                read_only=True,
                permissions=["market_data:read"],
                scope_dimensions=["stock"],
            ),
        )
    )
    registry.register(
        ToolDefinition(
            name="get_portfolio_snapshot",
            description="holdings",
            parameters=[],
            handler=lambda: {"secret": True},
            category="data",
            policy=ToolPolicy.declared(
                read_only=True, permissions=["portfolio:read"]
            ),
        )
    )
    registry.register(
        ToolDefinition(
            name="trigger_analysis",
            description="write",
            parameters=[],
            handler=lambda: {"ok": True},
            category="action",
            policy=ToolPolicy.declared(read_only=False),
        )
    )
    return ToolSurface(registry)


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "test-token")
    app = FastAPI()
    app.include_router(create_mcp_router(surface_factory=_surface))
    return TestClient(app)


def _rpc(client, method, params=None, token="test-token", request_id=1):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params or {},
        },
        headers=headers,
    )


def test_disabled_without_token(monkeypatch):
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    app = FastAPI()
    app.include_router(create_mcp_router(surface_factory=_surface))
    response = _rpc(TestClient(app), "tools/list")
    assert response.status_code == 503


def test_requires_bearer_token(client):
    assert _rpc(client, "tools/list", token=None).status_code == 401
    assert _rpc(client, "tools/list", token="wrong").status_code == 401


def test_initialize_negotiates_protocol(client):
    response = _rpc(
        client, "initialize", {"protocolVersion": "2025-03-26"}
    )
    result = response.json()["result"]
    assert result["protocolVersion"] == "2025-03-26"
    assert result["serverInfo"]["name"] == "daily-stock-analysis"


def test_tools_list_is_read_only_whitelist(client):
    names = [t["name"] for t in _rpc(client, "tools/list").json()["result"]["tools"]]
    assert names == ["get_realtime_quote"]


def test_tools_call_executes_whitelisted_tool(client):
    response = _rpc(
        client,
        "tools/call",
        {"name": "get_realtime_quote", "arguments": {"stock_code": "600519"}},
    )
    result = response.json()["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["price"] == 10.0


def test_tools_call_rejects_non_whitelisted_tool(client):
    for name in ("get_portfolio_snapshot", "trigger_analysis", "nope"):
        result = _rpc(
            client, "tools/call", {"name": name, "arguments": {}}
        ).json()["result"]
        assert result["isError"] is True


def test_notification_returns_202(client):
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 202


def test_unknown_method(client):
    response = _rpc(client, "resources/list")
    assert response.json()["error"]["code"] == -32601
