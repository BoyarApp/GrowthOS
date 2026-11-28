"""Exercise the mounted application through real HTTP and the official MCP client."""

import asyncio
from contextlib import asynccontextmanager
import socket

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest
import uvicorn

from growthos.app import create_app
from growthos.config import Settings
from growthos.db import Base
from growthos.models import Job
from growthos.operations import OPERATIONS
from growthos.runtime import Runtime


@asynccontextmanager
async def application_on_loopback(tmp_path):
    # Bind before choosing settings so the port cannot be taken between startup
    # and the test. Both server and client run in this process/network namespace.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    listener.setblocking(False)
    base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    runtime = Runtime(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'mcp-http.db'}",
            asset_dir=tmp_path / "assets",
            public_base_url=base_url,
            allowed_hosts=["127.0.0.1"],
            allowed_origins=[base_url],
            external_actions_enabled=False,
        )
    )
    Base.metadata.create_all(runtime.engine)
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(runtime),
            lifespan="on",
            log_level="error",
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=3,
        )
    )
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if serving.done():
                    await serving
                    raise AssertionError("The full application stopped before becoming ready")
                await asyncio.sleep(0.01)
        yield runtime, base_url
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serving, timeout=5)
        finally:
            listener.close()
            runtime.engine.dispose()


@pytest.mark.asyncio
async def test_full_application_http_mcp_authentication_domain_and_durable_job(tmp_path):
    async with application_on_loopback(tmp_path) as (runtime, base_url):
        async with httpx.AsyncClient(base_url=base_url, timeout=10, trust_env=False) as public:
            assert (await public.get("/health/ready")).status_code == 200
            unauthorized = await public.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert unauthorized.status_code == 401
            assert "resource_metadata" in unauthorized.headers["www-authenticate"]
            signed_up = await public.post(
                "/v1/auth/signup",
                json={
                    "email": "http-client@example.com",
                    "password": "a-long-loopback-test-password",
                    "business_name": "Real HTTP workspace",
                },
            )
            assert signed_up.status_code == 201, signed_up.text
            owner = signed_up.json()

        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=10,
            trust_env=False,
            headers={"Authorization": "Bearer " + owner["access_token"]},
        ) as http:
            async with streamable_http_client(base_url + "/mcp", http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    initialized = await session.initialize()
                    assert initialized.serverInfo.name == runtime.settings.app_name
                    listed = await session.list_tools()
                    assert {tool.name for tool in listed.tools} == set(OPERATIONS)
                    brand = await session.call_tool("create_brand", {"name": "Created over real MCP HTTP"})
                    assert brand.isError is False
                    brand_id = brand.structuredContent["id"]
                    parameters = {
                        "brand_id": brand_id,
                        "brief": "A useful organic launch post",
                        "idempotency_key": "http-sdk-durable-generation",
                    }
                    result = await session.call_tool("generate_content", parameters)
                    assert result.isError is False
                    queued = result.structuredContent
                    assert queued["status"] == "queued"
                    assert queued["job_id"]
                    assert queued["reserved_credits"] > 0
                    repeated = await session.call_tool("generate_content", parameters)
                    assert repeated.isError is False
                    assert repeated.structuredContent["job_id"] == queued["job_id"]

            # The client connection has closed; a new request and a new database
            # session still find the same queued job. No provider or AI call occurs.
            status = await http.get(queued["status_url"])
            assert status.status_code == 200
            assert status.json()["id"] == queued["job_id"]
            assert status.json()["status"] == "queued"
            brands = await http.post("/v1/tools/list_brands", json={})
            assert brands.status_code == 200
            assert brands.json()["items"][0]["id"] == brand_id
            with runtime.session_factory() as db:
                persisted = db.get(Job, queued["job_id"])
                assert persisted.tenant_id == owner["tenant_id"]
                assert persisted.operation == "generate_content"
                assert persisted.payload["brand_id"] == brand_id
                assert persisted.status == "queued"
