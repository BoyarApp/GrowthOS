from contextlib import asynccontextmanager
import sys
from types import ModuleType

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest

from growthos.auth import create_user, issue_api_key
from growthos.auth_models import APIKey
from growthos.config import Settings
from growthos.db import Base
from growthos.mcp_server import build_mcp_app
from growthos.operations import OPERATIONS
from growthos.runtime import Runtime


@pytest.fixture
def mcp_setup(tmp_path):
    runtime = Runtime(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'mcp.db'}",
            asset_dir=tmp_path / "assets",
            public_base_url="http://testserver",
            allowed_hosts=["testserver"],
            allowed_origins=["http://testserver"],
        )
    )
    Base.metadata.create_all(runtime.engine)
    owner = create_user(
        runtime, email="mcp@example.com", password="correct MCP password long", business_name="MCP"
    )
    server, asgi = build_mcp_app(runtime)
    yield runtime, owner, server, asgi
    runtime.engine.dispose()


@asynccontextmanager
async def sdk_session(asgi, server, token):
    async with server.session_manager.run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=asgi), headers={"Authorization": "Bearer " + token}, timeout=30
        ) as client:
            async with streamable_http_client("http://testserver/mcp", http_client=client) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session


@pytest.mark.asyncio
async def test_mcp_sdk_discovery_uses_command_schemas_and_annotations(mcp_setup):
    runtime, owner, server, asgi = mcp_setup
    async with sdk_session(asgi, server, owner["access_token"]) as session:
        tools = (await session.list_tools()).tools
        assert {tool.name for tool in tools} == set(OPERATIONS)
        assert len(tools) >= 40
        by_name = {tool.name: tool for tool in tools}
        assert by_name["generate_content"].inputSchema["additionalProperties"] is False
        assert "idempotency_key" in by_name["generate_content"].inputSchema["required"]
        assert by_name["get_balance"].annotations.readOnlyHint is True
        assert by_name["publish_post"].annotations.readOnlyHint is False
        assert by_name["publish_post"].meta["required_scope"] == "marketing:execute"


@pytest.mark.asyncio
async def test_mcp_transport_unauthorized_host_and_origin_rejected(mcp_setup):
    _, owner, server, asgi = mcp_setup
    async with server.session_manager.run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=asgi), base_url="http://testserver"
        ) as client:
            response = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert response.status_code == 401
            assert "resource_metadata" in response.headers["www-authenticate"]
            auth = {
                "Authorization": "Bearer " + owner["access_token"],
                "Accept": "application/json, text/event-stream",
            }
            bad_origin = await client.post(
                "/mcp",
                headers={**auth, "Origin": "https://evil.example"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert bad_origin.status_code == 403
            bad_host = await client.post(
                "/mcp",
                headers={**auth, "Host": "evil.example"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert bad_host.status_code == 421


@pytest.mark.asyncio
async def test_mcp_calls_shared_service_with_server_derived_principal(mcp_setup, monkeypatch):
    runtime, owner, server, asgi = mcp_setup
    calls = []

    class CapturingService:
        def __init__(self, received_runtime):
            assert received_runtime is runtime

        async def execute(self, principal, name, args, request_id=None):
            calls.append((principal, name, args, request_id))
            return {"tenant_id": principal.tenant_id, "saved": True}

    # The transport contract is tested in isolation; end-to-end service tests use the real Service.
    module = ModuleType("growthos.service")
    module.Service = CapturingService
    monkeypatch.setitem(sys.modules, "growthos.service", module)
    async with sdk_session(asgi, server, owner["access_token"]) as session:
        result = await session.call_tool("create_brand", {"name": "MCP business"})
        assert result.isError is False
        assert result.structuredContent["tenant_id"] == owner["tenant_id"]
        assert calls[0][0].channel == "mcp"
        assert calls[0][0].tenant_id == owner["tenant_id"]
        assert calls[0][1] == "create_brand"
        assert calls[0][3] is not None
        forged = await session.call_tool(
            "create_brand", {"name": "MCP business", "tenant_id": "another-tenant"}
        )
        assert forged.isError is True
        assert forged.structuredContent["error"]["code"] == "invalid_arguments"
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_mcp_scoped_key_cannot_mutate_and_revocation_is_immediate(mcp_setup):
    runtime, owner, server, asgi = mcp_setup
    with runtime.session_factory() as db:
        key, raw = issue_api_key(db, runtime, owner["user_id"], owner["tenant_id"], scopes=["marketing:read"])
        db.commit()
        key_id = key.id
    async with sdk_session(asgi, server, raw) as session:
        result = await session.call_tool("create_brand", {"name": "Unauthorized"})
        assert result.isError is True
        assert result.structuredContent["error"]["code"] == "forbidden"
        with runtime.session_factory() as db:
            db.get(APIKey, key_id).revoked_at = 1
            db.commit()
        # Revocation applies even while the original MCP connection remains open.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=asgi), base_url="http://testserver"
        ) as client:
            response = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer " + raw},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 401


@pytest.mark.asyncio
async def test_main_application_mcp_and_rest_share_real_service_and_lifespan(mcp_setup):
    runtime, owner, _, _ = mcp_setup
    from growthos.app import create_app

    app = create_app(runtime)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer " + owner["access_token"]},
        ) as http:
            async with streamable_http_client("http://testserver/mcp", http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    created = await session.call_tool("create_brand", {"name": "Shared MCP workspace"})
                    assert created.isError is False
                    brand_id = created.structuredContent["id"]
                    listed = await http.post("/v1/tools/list_brands", json={})
                    assert listed.status_code == 200
                    assert listed.json()["items"][0]["id"] == brand_id
                    balance = await session.call_tool("get_balance", {})
                    rest_balance = await http.get("/v1/usage")
                    assert balance.structuredContent == rest_balance.json()
