"""Post for Me Quickstart adapter.

Quickstart's callback is configured in its project dashboard. This adapter does
not use redirect_url_override, which requires the customer's own app approvals.
"""

from __future__ import annotations

import hmac
from datetime import UTC
from typing import Any, Mapping
from urllib.parse import quote

from .base import (
    ConnectionLink,
    Profile,
    ProviderClient,
    ProviderError,
    PublishRequest,
    PublishResult,
    Receipt,
    SocialAccount,
    safe_identifier,
    safe_public_url,
    validate_request,
)
from .capabilities import POST_FOR_ME_CAPABILITIES


class PostForMeProvider(ProviderClient):
    name = "post_for_me"
    default_base_url = "https://api.postforme.dev/v1"
    capabilities = POST_FOR_ME_CAPABILITIES

    @property
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.config.api_key}"}

    async def create_profile(self, name: str) -> Profile:
        # This provider uses external_id rather than a remotely created profile.
        if not name or len(name) > 100 or any(c in name for c in "\r\n"):
            raise ProviderError("INVALID_PROFILE_NAME")
        return Profile(id=name, name=name)

    async def connection_link(
        self, profile_id: str, platforms: tuple[str, ...], redirect_url: str
    ) -> ConnectionLink:
        safe_public_url(redirect_url)
        if len(platforms) != 1 or platforms[0] not in POST_FOR_ME_CAPABILITIES:
            raise ProviderError("ONE_SUPPORTED_PLATFORM_REQUIRED")
        platform = platforms[0]
        if not POST_FOR_ME_CAPABILITIES[platform].oauth:
            raise ProviderError("PLATFORM_REQUIRES_CREDENTIALS")
        if not self.config.callback_url or redirect_url != self.config.callback_url:
            raise ProviderError("PROVIDER_CALLBACK_NOT_CONFIGURED")
        payload: dict[str, Any] = {
            "platform": platform,
            "external_id": profile_id,
            "permissions": ["posts", "feeds"],
        }
        if platform == "linkedin":
            payload["platform_data"] = {"linkedin": {"connection_type": "organization"}}
        if platform == "instagram":
            payload["platform_data"] = {"instagram": {"connection_type": "instagram"}}
        body = await self._request("POST", "/social-accounts/auth-url", json=payload)
        url = body.get("url")
        if not isinstance(url, str):
            raise ProviderError("INVALID_PROVIDER_RESPONSE")
        safe_public_url(url)
        return ConnectionLink(url=url, platforms=tuple(platforms))

    async def _pages(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(100):
            body = await self._request("GET", path, params=params | {"limit": 100, "offset": page * 100})
            rows = body.get("data")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ProviderError("INVALID_PROVIDER_RESPONSE")
            for row in rows:
                identifier = safe_identifier(row.get("id"))
                if not identifier or identifier in seen:
                    raise ProviderError("INVALID_PROVIDER_PAGINATION")
                seen.add(identifier)
                result.append(row)
            metadata = body.get("meta") or {}
            if not isinstance(metadata, dict):
                raise ProviderError("INVALID_PROVIDER_RESPONSE")
            total = metadata.get("total")
            if not rows or isinstance(total, (int, float)) and len(result) >= total:
                return result
            if len(rows) < 100 and not metadata.get("next"):
                return result
        raise ProviderError("PROVIDER_PAGINATION_LIMIT")

    async def list_accounts(self, profile_id: str) -> list[SocialAccount]:
        rows = await self._pages("/social-accounts", {"external_id": profile_id})
        result = []
        for row in rows:
            # Treat filter failure as a provider boundary failure, not broad access.
            if row.get("external_id") != profile_id:
                raise ProviderError("ACCOUNT_PROFILE_MISMATCH")
            platform = row.get("platform")
            if platform not in POST_FOR_ME_CAPABILITIES:
                continue
            result.append(
                SocialAccount(
                    id=str(row["id"]),
                    platform=platform,
                    profile_id=profile_id,
                    status="connected" if row.get("status") == "connected" else "disconnected",
                    username=row.get("username") if isinstance(row.get("username"), str) else None,
                )
            )
        return result

    async def disconnect(self, profile_id: str, platform: str, account_id: str | None = None) -> bool:
        accounts = await self.list_accounts(profile_id)
        matches = [
            account
            for account in accounts
            if account.platform == platform and (account_id is None or account.id == account_id)
        ]
        if len(matches) != 1:
            raise ProviderError("ACCOUNT_PROFILE_MISMATCH")
        account_id = matches[0].id
        result = await self._request("POST", f"/social-accounts/{quote(account_id, safe='')}/disconnect")
        return result.get("id") == account_id and result.get("status") == "disconnected"

    async def publish(self, request: PublishRequest) -> PublishResult:
        kind = validate_request(request)
        for platform in request.platforms:
            capability = POST_FOR_ME_CAPABILITIES.get(platform)
            if capability is None or kind not in capability.content_types:
                raise ProviderError("UNSUPPORTED_CONTENT_TYPE")
        if set(request.options) - {"platform_configurations"}:
            raise ProviderError("UNSUPPORTED_PUBLISH_OPTION")
        available = await self.list_accounts(request.profile_id)
        by_id = {account.id: account for account in available if account.status == "connected"}
        selected = list(request.account_ids)
        if not selected:
            for platform in request.platforms:
                matches = [
                    account.id
                    for account in available
                    if account.platform == platform and account.status == "connected"
                ]
                if len(matches) != 1:
                    raise ProviderError("EXPLICIT_ACCOUNT_SELECTION_REQUIRED")
                selected.extend(matches)
        if any(identifier not in by_id for identifier in selected):
            raise ProviderError("ACCOUNT_PROFILE_MISMATCH")
        if {by_id[identifier].platform for identifier in selected} != set(request.platforms):
            raise ProviderError("ACCOUNT_PLATFORM_MISMATCH")
        payload: dict[str, Any] = {
            "caption": request.text,
            "social_accounts": selected,
            "external_id": request.idempotency_key,
        }
        if request.media_urls:
            payload["media"] = [{"url": url} for url in request.media_urls]
        if request.publish_at:
            payload["scheduled_at"] = request.publish_at.astimezone(UTC).isoformat()
        configs = request.options.get("platform_configurations", {})
        if not isinstance(configs, dict) or set(configs) - set(request.platforms):
            raise ProviderError("INVALID_PLATFORM_CONFIGURATIONS")
        if any(not isinstance(value, dict) for value in configs.values()):
            raise ProviderError("INVALID_PLATFORM_CONFIGURATIONS")
        configs = {key: dict(value) for key, value in configs.items()}
        if request.title:
            for platform in request.platforms:
                if platform in {"youtube", "pinterest", "tiktok"}:
                    configs[platform] = configs.get(platform, {}) | {"title": request.title}
        if configs:
            payload["platform_configurations"] = configs
        try:
            body = await self._request("POST", "/social-posts", json=payload)
        except ProviderError as exc:
            if exc.ambiguous:
                return PublishResult(None, "unknown", provider_status=exc.code, retry_after=exc.retry_after)
            raise
        remote_id = safe_identifier(body.get("id"))
        if not remote_id:
            return PublishResult(None, "unknown", provider_status="MISSING_POST_ID")
        status = body.get("status")
        if status == "processed":
            try:
                return await self.status(remote_id)
            except ProviderError as exc:
                # The POST succeeded. A follow-up GET failure must preserve
                # its remote ID and must never become a retryable new POST.
                return PublishResult(
                    remote_id, "unknown", provider_status=exc.code, retry_after=exc.retry_after
                )
        return PublishResult(
            remote_id,
            "accepted" if status in {"draft", "scheduled", "processing"} else "unknown",
            receipts=tuple(Receipt(identifier, "accepted") for identifier in selected),
            provider_status=status if status in {"draft", "scheduled", "processing"} else "unknown",
        )

    async def status(self, remote_id: str) -> PublishResult:
        post = await self._request("GET", f"/social-posts/{quote(remote_id, safe='')}")
        if post.get("id") != remote_id:
            raise ProviderError("PROVIDER_RESOURCE_MISMATCH")
        raw_status = post.get("status")
        if raw_status not in {"draft", "scheduled", "processing", "processed"}:
            return PublishResult(remote_id, "unknown")
        rows = await self._pages("/social-post-results", {"post_id": remote_id})
        expected = {
            row.get("id") if isinstance(row, dict) else row
            for row in post.get("social_accounts", [])
            if isinstance(row, (dict, str))
        }
        receipts = []
        for row in rows:
            if row.get("post_id") != remote_id:
                raise ProviderError("PROVIDER_RESOURCE_MISMATCH")
            destination = safe_identifier(row.get("social_account_id"))
            if not destination or destination not in expected:
                raise ProviderError("PROVIDER_ACCOUNT_MISMATCH")
            data = row.get("platform_data") or {}
            if not isinstance(data, dict):
                data = {}
            url = data.get("url")
            if isinstance(url, str):
                try:
                    safe_public_url(url)
                except ProviderError:
                    url = None
            else:
                url = None
            success = row.get("success")
            state = "published" if success is True else "failed" if success is False else "unknown"
            receipts.append(
                Receipt(
                    destination,
                    state,
                    safe_identifier(data.get("id")),
                    url,
                    "PUBLICATION_FAILED" if success is False else None,
                )
            )
        if len({receipt.destination for receipt in receipts}) != len(receipts):
            return PublishResult(remote_id, "unknown", tuple(receipts), raw_status)
        if raw_status != "processed":
            overall = "accepted"
        elif (
            not expected
            or {receipt.destination for receipt in receipts} != expected
            or any(receipt.state == "unknown" for receipt in receipts)
        ):
            overall = "unknown"
        elif all(receipt.state == "published" for receipt in receipts):
            overall = "published"
        elif any(receipt.state == "published" for receipt in receipts):
            overall = "partial"
        else:
            overall = "failed"
        return PublishResult(remote_id, overall, tuple(receipts), raw_status)

    async def reconcile(self, idempotency_key: str) -> PublishResult:
        # external_id is a lookup key, NOT a documented server idempotency lock.
        rows = await self._pages("/social-posts", {"external_id": idempotency_key})
        if len(rows) != 1 or rows[0].get("external_id") != idempotency_key:
            return PublishResult(None, "unknown", provider_status="RECONCILIATION_INCONCLUSIVE")
        return await self.status(str(rows[0]["id"]))

    async def cancel(self, remote_id: str) -> PublishResult:
        post = await self._request("GET", f"/social-posts/{quote(remote_id, safe='')}")
        if post.get("id") != remote_id:
            raise ProviderError("PROVIDER_RESOURCE_MISMATCH")
        if post.get("status") not in {"draft", "scheduled"}:
            return await self.status(remote_id)
        try:
            body = await self._request("DELETE", f"/social-posts/{quote(remote_id, safe='')}")
        except ProviderError as exc:
            if exc.status_code == 409:
                return await self.status(remote_id)
            if exc.ambiguous:
                return PublishResult(remote_id, "unknown", provider_status=exc.code)
            raise
        # OpenAPI DeleteEntityResponse has a success boolean.
        return PublishResult(remote_id, "cancelled" if body.get("success") is True else "unknown")

    def verify_webhook(self, raw: bytes, headers: Mapping[str, str]) -> bool:
        secret = self.config.webhook_secret
        if not secret or len(raw) > 2_000_000:
            return False
        provided = {key.lower(): value for key, value in headers.items()}.get(
            "post-for-me-webhook-secret", ""
        )
        # This provider authenticates with a shared secret header, not a body HMAC.
        # The caller must persist/dedupe the event and fetch canonical post status.
        return hmac.compare_digest(secret.encode(), provided.encode())
