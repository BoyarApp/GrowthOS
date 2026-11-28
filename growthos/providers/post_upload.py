"""Post-Upload's documented API, including safe asynchronous reconciliation."""

from __future__ import annotations

import hashlib
import hmac
import re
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
    safe_code,
    safe_identifier,
    safe_public_url,
    validate_request,
)
from .capabilities import POST_UPLOAD_CAPABILITIES

_STATE_MAP = {
    "queued": "accepted",
    "processing": "accepted",
    "scheduled": "accepted",
    "pending": "accepted",
    "deferred": "accepted",
    "completed": "published",
    "partial": "partial",
    "failed": "failed",
    "cancelled": "cancelled",
}

_OPTIONS = {
    "first_comment",
    "privacy_level",
    "disable_comment",
    "disable_duet",
    "disable_stitch",
    "brand_content_toggle",
    "brand_organic_toggle",
    "is_aigc",
    "youtube_privacy",
    "youtube_category",
    "youtube_tags",
    "youtube_playlist_id",
    "youtube_thumbnail_url",
    "youtube_self_declared_made_for_kids",
    "youtube_embeddable",
    "youtube_license",
    "youtube_contains_synthetic_media",
    "pinterest_board_id",
    "pinterest_link",
    "pinterest_alt_text",
    "reddit_subreddit",
    "reddit_title",
    "reddit_body",
    "reddit_link_url",
    "linkedin_article_url",
    "linkedin_visibility",
    "facebook_link",
    "auto_add_music",
    "photo_cover_index",
    "instagram_media_type",
}
for _platform in POST_UPLOAD_CAPABILITIES:
    _OPTIONS.update({_platform + "_title", _platform + "_description", _platform + "_first_comment"})


class PostUploadProvider(ProviderClient):
    name = "post_upload"
    default_base_url = "https://api.post-upload.com"
    capabilities = POST_UPLOAD_CAPABILITIES

    @property
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"ApiKey {self.config.api_key}"}

    async def create_profile(self, name: str) -> Profile:
        if not re.fullmatch(r"[A-Za-z0-9_@-]{3,50}", name):
            raise ProviderError("INVALID_PROFILE_NAME")
        try:
            body = await self._request("POST", "/api/profiles", json={"name": name})
        except ProviderError as exc:
            if exc.status_code != 409:
                raise
            # Reconcile an earlier create rather than requiring duplicate profiles.
            body = {"profile": await self._request("GET", f"/api/profiles/{quote(name, safe='')}")}
        profile = body.get("profile")
        if not isinstance(profile, dict) or profile.get("name") != name:
            raise ProviderError("INVALID_PROVIDER_RESPONSE")
        # Upload and connection APIs address NAME, not the provider UUID.
        return Profile(id=name, name=name)

    async def connection_link(
        self, profile_id: str, platforms: tuple[str, ...], redirect_url: str
    ) -> ConnectionLink:
        safe_public_url(redirect_url)
        if not platforms or any(
            p not in POST_UPLOAD_CAPABILITIES or not POST_UPLOAD_CAPABILITIES[p].oauth for p in platforms
        ):
            raise ProviderError("UNSUPPORTED_OAUTH_PLATFORM")
        if self.config.callback_url and redirect_url != self.config.callback_url:
            raise ProviderError("CALLBACK_URL_MISMATCH")
        body = await self._request(
            "POST",
            "/api/whitelabel/generate-jwt",
            json={
                "username": profile_id,
                "platforms": list(platforms),
                "expires_in_hours": 1,
                "redirect_url": redirect_url,
                "show_calendar": False,
                "allow_replace": False,
            },
        )
        url = body.get("access_url")
        if not isinstance(url, str):
            raise ProviderError("INVALID_PROVIDER_RESPONSE")
        safe_public_url(url)
        return ConnectionLink(url=url, expires_at=body.get("expires_at"), platforms=tuple(platforms))

    async def list_accounts(self, profile_id: str) -> list[SocialAccount]:
        body = await self._request("GET", f"/api/profiles/{quote(profile_id, safe='')}/connected-accounts")
        result = []
        for platform, data in body.items():
            if (
                platform not in POST_UPLOAD_CAPABILITIES
                or not isinstance(data, dict)
                or not data.get("connected")
            ):
                continue
            result.append(
                SocialAccount(
                    id=f"{profile_id}:{platform}",
                    platform=platform,
                    profile_id=profile_id,
                    status="needs_reauth" if data.get("needs_reauth") else "connected",
                    username=data.get("username") if isinstance(data.get("username"), str) else None,
                )
            )
        return result

    async def disconnect(self, profile_id: str, platform: str, account_id: str | None = None) -> bool:
        if platform not in POST_UPLOAD_CAPABILITIES:
            raise ProviderError("UNSUPPORTED_PLATFORM")
        if account_id is not None and account_id != f"{profile_id}:{platform}":
            raise ProviderError("ACCOUNT_PROFILE_MISMATCH")
        body = await self._request(
            "DELETE", f"/api/profiles/{quote(profile_id, safe='')}/disconnect/{platform}"
        )
        return body.get("success") is True

    def _fields(self, request: PublishRequest) -> tuple[str, list[tuple[str, tuple[None, str]]]]:
        kind = validate_request(request)
        if len(request.text) > 5000 or len(request.title) > 5000:
            raise ProviderError("CAPTION_TOO_LONG")
        if kind == "image" and len(request.media_urls) > 10:
            raise ProviderError("TOO_MANY_PHOTOS")
        if any(k not in _OPTIONS for k in request.options):
            raise ProviderError("UNSUPPORTED_PUBLISH_OPTION")
        for platform in request.platforms:
            capability = POST_UPLOAD_CAPABILITIES.get(platform)
            if capability is None or kind not in capability.content_types:
                raise ProviderError("UNSUPPORTED_CONTENT_TYPE")
            if capability.caption_limit and len(request.text) > capability.caption_limit:
                raise ProviderError("CAPTION_TOO_LONG")
            if (
                kind == "image"
                and capability.image_limit
                and len(request.media_urls) > capability.image_limit
            ):
                raise ProviderError("TOO_MANY_PHOTOS")
            if any(not request.options.get(option) for option in capability.required_options):
                raise ProviderError("REQUIRED_PLATFORM_OPTION")
            if platform == "x" and kind != "text" and len(request.text) > 280:
                raise ProviderError("X_CAPTION_TOO_LONG")
            if request.account_ids and f"{request.profile_id}:{platform}" not in request.account_ids:
                raise ProviderError("ACCOUNT_PROFILE_MISMATCH")
        caption = request.text if kind != "video" else request.title or request.text
        values = [
            ("user", request.profile_id),
            ("title", caption),
            ("request_id", request.idempotency_key),
            ("async_upload", "true"),
        ]
        values.extend(("platform[]", platform) for platform in request.platforms)
        if kind == "video":
            values.extend([("video_url", request.media_urls[0]), ("description", request.text)])
        elif kind == "image":
            values.extend(("photo_urls[]", url) for url in request.media_urls)
        if request.publish_at:
            values.append(("schedule", request.publish_at.astimezone(UTC).isoformat()))
        for key, value in request.options.items():
            if not isinstance(value, (str, int, float, bool)) or isinstance(value, str) and len(value) > 5000:
                raise ProviderError("INVALID_PUBLISH_OPTION")
            if key.endswith(("_url", "_link")):
                safe_public_url(str(value))
            values.append((key, str(value).lower() if isinstance(value, bool) else str(value)))
        endpoint = {"text": "/api/upload_text", "image": "/api/upload_photos", "video": "/api/upload"}[kind]
        return endpoint, [(key, (None, value)) for key, value in values]

    async def publish(self, request: PublishRequest) -> PublishResult:
        endpoint, fields = self._fields(request)
        try:
            body = await self._request(
                "POST", endpoint, files=fields, headers={"Idempotency-Key": request.idempotency_key}
            )
        except ProviderError as exc:
            if exc.ambiguous:
                return PublishResult(None, "unknown", provider_status=exc.code, retry_after=exc.retry_after)
            raise
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        remote_id = safe_identifier(data.get("upload_id") or body.get("upload_id"))
        if not remote_id:
            return PublishResult(
                None, "unknown", provider_status=safe_code(body.get("error_code")) or "MISSING_UPLOAD_ID"
            )
        return self._normalize(data | {"upload_id": remote_id}, default_status="queued")

    @staticmethod
    def _normalize(body: dict[str, Any], *, default_status: str = "unknown") -> PublishResult:
        raw_status = body.get("status", default_status)
        platform_states = body.get("platform_statuses", body.get("platforms", {}))
        platform_ids = body.get("platform_post_ids", {})
        platform_urls = body.get("platform_post_urls", {})
        errors = body.get("platform_errors") or {}
        receipts = []
        if isinstance(platform_states, dict):
            for destination, state in platform_states.items():
                err = errors.get(destination, {}) if isinstance(errors, dict) else {}
                url = platform_urls.get(destination) if isinstance(platform_urls, dict) else None
                if isinstance(url, str):
                    try:
                        safe_public_url(url)
                    except ProviderError:
                        url = None
                else:
                    url = None
                receipts.append(
                    Receipt(
                        destination=str(destination),
                        state=_STATE_MAP.get(state, "unknown") if isinstance(state, str) else "unknown",
                        post_id=safe_identifier(platform_ids.get(destination))
                        if isinstance(platform_ids, dict)
                        else None,
                        url=url,
                        error_code=safe_code(err.get("error_code")) if isinstance(err, dict) else None,
                    )
                )
        state = _STATE_MAP.get(raw_status, "unknown") if isinstance(raw_status, str) else "unknown"
        if state == "published" and (not receipts or any(r.state != "published" for r in receipts)):
            state = "unknown"
        return PublishResult(
            remote_id=safe_identifier(body.get("upload_id") or body.get("id")),
            state=state,
            receipts=tuple(receipts),
            provider_status=raw_status
            if isinstance(raw_status, str) and raw_status in _STATE_MAP
            else "unknown",
        )

    async def status(self, remote_id: str) -> PublishResult:
        body = await self._request("GET", f"/api/upload/{quote(remote_id, safe='')}/status")
        result = self._normalize(body)
        if result.remote_id != remote_id:
            raise ProviderError("PROVIDER_RESOURCE_MISMATCH")
        return result

    async def reconcile(self, idempotency_key: str) -> PublishResult:
        # Documented compatibility endpoint is needed when the HTTP response was lost.
        body = await self._request("GET", "/api/uploadposts/status", params={"request_id": idempotency_key})
        if isinstance(body.get("data"), dict):
            body = body["data"]
        return self._normalize(body)

    async def cancel(self, remote_id: str) -> PublishResult:
        try:
            body = await self._request("DELETE", f"/api/schedule/{quote(remote_id, safe='')}")
        except ProviderError as exc:
            if exc.status_code == 409:
                return await self.status(remote_id)
            if exc.ambiguous:
                return PublishResult(remote_id, "unknown", provider_status=exc.code)
            raise
        return PublishResult(remote_id, "cancelled" if body.get("success") is True else "unknown")

    def verify_webhook(self, raw: bytes, headers: Mapping[str, str]) -> bool:
        secret = self.config.webhook_secret
        if not secret or len(raw) > 2_000_000:
            return False
        signature = {key.lower(): value for key, value in headers.items()}.get("x-post-upload-signature", "")
        if not re.fullmatch(r"sha256=[a-f0-9]{64}", signature):
            return False
        expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)
