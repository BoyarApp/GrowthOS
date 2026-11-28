"""Small async REST SDK; pass a credential for the selected business workspace."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx


class GrowthOSError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        self.status, self.code, self.details = status, code, details or {}
        super().__init__(message)


class GrowthOSClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 30,
        transport: httpx.AsyncBaseTransport | None = None,
        allow_http: bool = False,
    ):
        parsed = urlsplit(base_url)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
            raise ValueError("Use a service URL without credentials, query or fragment")
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and (allow_http or parsed.hostname in {"localhost", "127.0.0.1", "::1"})
        ):
            raise ValueError("Remote services require HTTPS; allow_http is for local testing only")
        if not token or "\n" in token or "\r" in token:
            raise ValueError("A bearer credential is required")
        self.http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            transport=transport,
            headers={"Authorization": "Bearer " + token, "User-Agent": "growthos-python-client/1"},
            timeout=timeout,
            follow_redirects=False,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.http.aclose()

    async def call(self, operation: str, arguments: dict[str, Any] | None = None) -> dict:
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,79}", operation):
            raise ValueError("Invalid operation name")
        response = await self.http.post(f"/v1/tools/{operation}", json=arguments or {})
        try:
            result = response.json()
        except ValueError as exc:
            raise GrowthOSError(
                response.status_code, "invalid_response", "The server returned a non-JSON response"
            ) from exc
        if not response.is_success:
            error = result.get("error", {}) if isinstance(result, dict) else {}
            if not isinstance(error, dict):
                error = {}
            raise GrowthOSError(
                response.status_code,
                error.get("code", "request_failed"),
                error.get("message", "Growth OS rejected the operation"),
                error.get("details"),
            )
        return result

    async def get_balance(self) -> dict:
        return await self.call("get_balance")

    async def create_brand(self, name: str, website: str | None = None, data: dict | None = None) -> dict:
        return await self.call("create_brand", {"name": name, "website": website, "data": data or {}})

    async def generate_content(
        self, brand_id: str, brief: str, *, platforms=None, language="en", idempotency_key: str | None = None
    ) -> dict:
        # Return the key so callers can safely repeat the same intended request if needed.
        key = idempotency_key or str(uuid4())
        result = await self.call(
            "generate_content",
            {
                "brand_id": brand_id,
                "brief": brief,
                "platforms": platforms or [],
                "language": language,
                "idempotency_key": key,
            },
        )
        return {**result, "idempotency_key": key}

    async def wait_for_job(self, job_id: str, *, timeout: float = 300, poll_interval: float = 2) -> dict:
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("Timeout and polling interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            job = await self.call("get_job_status", {"id": job_id})
            if job["status"] in {"succeeded", "failed", "cancelled", "needs_input", "unknown"}:
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Job {job_id} continues on the server; keep this ID to resume polling")
            await asyncio.sleep(min(poll_interval, remaining))

    async def close(self):
        await self.http.aclose()
