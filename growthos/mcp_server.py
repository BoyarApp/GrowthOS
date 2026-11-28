"""Official MCP SDK transport over the same commands exposed by the REST API."""

from __future__ import annotations

import json
import logging

from fastapi import HTTPException
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import AnyHttpUrl, ValidationError

from growthos.auth import SCOPES, _throttle, authenticate_token, mcp_resource
from growthos.errors import DomainError
from growthos.operations import OPERATIONS


log = logging.getLogger(__name__)


class GrowthTokenVerifier(TokenVerifier):
    def __init__(self, runtime):
        self.runtime = runtime

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            principal = await authenticate_token(self.runtime, token, "mcp")
        except HTTPException:
            return None
        # OAuth tokens already have resource binding checked in authenticate_token.
        # Locally issued API credentials identify this service and cannot be used as
        # upstream provider tokens. Scopes remain restricted by active membership.
        return AccessToken(
            token=token,
            client_id=principal.actor_id,
            subject=principal.actor_id,
            scopes=sorted(SCOPES if "*" in principal.scopes else principal.scopes),
            resource=mcp_resource(self.runtime),
        )


def _error(code, message, details=None) -> CallToolResult:
    payload = {"error": {"code": code, "message": message, "details": details or {}}}
    return CallToolResult(
        isError=True, structuredContent=payload, content=[TextContent(type="text", text=json.dumps(payload))]
    )


class GrowthMCP(FastMCP):
    def __init__(self, runtime):
        self.runtime = runtime
        hosts = list(runtime.settings.allowed_hosts)
        hosts.extend(h + ":*" for h in hosts if ":" not in h and h != "*")
        super().__init__(
            name=runtime.settings.app_name,
            instructions=(
                "Operate authorized business marketing workspaces. The authenticated credential selects the workspace; "
                "never supply a tenant identifier to change access. Mutation tools enforce scopes, quotas and approvals. "
                "Long-running work returns a durable job identifier; use get_job_status/list_jobs to check progress. "
                "Successful queue submission is not proof of publication. Examine final publication receipts and verified "
                "payment evidence. External account connection may require a user to open an authorization URL."
            ),
            token_verifier=GrowthTokenVerifier(runtime),
            auth=AuthSettings(
                issuer_url=AnyHttpUrl(runtime.settings.public_base_url.rstrip("/")),
                resource_server_url=AnyHttpUrl(mcp_resource(runtime)),
                required_scopes=[],
            ),
            stateless_http=True,
            json_response=True,
            streamable_http_path="/mcp",
            max_request_body_size=runtime.settings.request_max_bytes,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=hosts,
                allowed_origins=list(runtime.settings.allowed_origins),
            ),
        )

    async def list_tools(self) -> list[Tool]:
        result = []
        for name, op in OPERATIONS.items():
            schema = op.schema.model_json_schema()
            result.append(
                Tool(
                    name=name,
                    description=op.description,
                    inputSchema=schema,
                    annotations=ToolAnnotations(
                        readOnlyHint=op.readonly,
                        destructiveHint=not op.readonly,
                        idempotentHint=op.readonly or "idempotency_key" in schema.get("properties", {}),
                        openWorldHint=op.background or op.scope == "marketing:execute",
                    ),
                    _meta={"required_scope": op.scope, "credits": op.credits, "background": op.background},
                )
            )
        return result

    async def call_tool(self, name: str, arguments: dict) -> dict | CallToolResult:
        token = get_access_token()
        if token is None:
            return _error("unauthorized", "Authentication is required")
        op = OPERATIONS.get(name)
        if op is None:
            return _error("unknown_tool", "The requested operation is unavailable")
        try:
            principal = await authenticate_token(self.runtime, token.token, "mcp")
            _throttle(
                self.runtime, "api", principal.tenant_id, self.runtime.settings.api_requests_per_minute, 60
            )
            principal.require(op.scope)
            parsed = op.schema.model_validate(arguments)
            # Import lazily to keep adapters independent of service construction.
            from growthos.service import Service

            context = self.get_context()
            return await Service(self.runtime).execute(
                principal,
                name,
                parsed.model_dump(mode="json"),
                request_id=str(context.request_id),
            )
        except HTTPException as exc:
            if exc.status_code == 429:
                return _error("rate_limited", "Workspace request limit reached; retry later")
            return _error(
                "unauthorized" if exc.status_code == 401 else "forbidden",
                "Access to this operation is denied",
            )
        except ValidationError as exc:
            fields = [
                {"field": ".".join(map(str, e["loc"])), "message": e["msg"]}
                for e in exc.errors(include_input=False)
            ]
            return _error(
                "invalid_arguments", "The arguments do not match the operation schema", {"fields": fields}
            )
        except DomainError as exc:
            return _error(exc.code, exc.message, exc.details)
        except Exception as exc:
            # Never echo an upstream exception (it may contain a URL or credential).
            log.error("MCP operation %s failed with %s", name, type(exc).__name__)
            return _error(
                "internal_error", "The operation could not be completed; inspect the server's redacted logs"
            )


def build_mcp_app(runtime):
    """Return (SDK server, ASGI app); the parent lifespan must enter session_manager.run().

    Mount the ASGI app at '/' after API routes. Its endpoint is exactly '/mcp'.
    This avoids an extra prefix and avoids redirects during OAuth discovery.
    """
    server = GrowthMCP(runtime)
    return server, server.streamable_http_app()
