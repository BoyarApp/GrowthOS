"""Contract tests use documented remote envelopes, never live customer accounts."""

import hashlib
import hmac
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from growthos.providers import (
    PostForMeProvider,
    PostUploadProvider,
    ProviderConfig,
    ProviderError,
    PublishRequest,
    webhook_fingerprint,
)


def multipart(request):
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content
    )
    pairs = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        pairs.setdefault(name, []).append(part.get_content())
    return pairs


def publishing_request(**values):
    return PublishRequest(
        **(
            {
                "profile_id": "tenant-alpha",
                "platforms": ("linkedin",),
                "text": "A useful product announcement.",
                "idempotency_key": "operation-123",
            }
            | values
        )
    )


@pytest.mark.asyncio
async def test_postupload_publish_is_accepted_not_published_and_sends_idempotency():
    seen = []

    def handle(request):
        seen.append(request)
        assert request.url == "https://api.post-upload.com/api/upload_text"
        assert request.headers["authorization"] == "ApiKey never-log-this"
        assert request.headers["idempotency-key"] == "operation-123"
        fields = multipart(request)
        assert fields["user"] == ["tenant-alpha"]
        assert fields["platform[]"] == ["linkedin"]
        assert fields["request_id"] == ["operation-123"]
        return httpx.Response(
            201, json={"success": True, "data": {"upload_id": "upl_one", "platforms": {"linkedin": "queued"}}}
        )

    async with PostUploadProvider(
        ProviderConfig("never-log-this"), transport=httpx.MockTransport(handle)
    ) as provider:
        result = await provider.publish(publishing_request())
    assert result.state == "accepted"
    assert result.remote_id == "upl_one"
    assert len(seen) == 1
    assert "never-log-this" not in repr(result)


@pytest.mark.asyncio
async def test_postupload_image_and_schedule_contract():
    when = datetime.now(UTC) + timedelta(days=1)

    def handle(request):
        assert request.url.path == "/api/upload_photos"
        fields = multipart(request)
        assert fields["photo_urls[]"] == [
            "https://assets.example.com/one.jpg",
            "https://assets.example.com/two.jpg",
        ]
        assert fields["platform[]"] == ["instagram", "facebook"]
        assert fields["schedule"] == [when.isoformat()]
        return httpx.Response(
            202,
            json={
                "success": True,
                "data": {"upload_id": "upl_two", "platforms": {"instagram": "queued", "facebook": "queued"}},
            },
        )

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        result = await provider.publish(
            publishing_request(
                platforms=("instagram", "facebook"),
                media_urls=("https://assets.example.com/one.jpg", "https://assets.example.com/two.jpg"),
                publish_at=when,
            )
        )
    assert result.state == "accepted"
    assert len(result.receipts) == 2


@pytest.mark.asyncio
async def test_postupload_video_contract_and_required_tiktok_privacy():
    seen = []

    def handle(request):
        seen.append(request)
        assert request.url.path == "/api/upload"
        fields = multipart(request)
        assert fields["video_url"] == ["https://assets.example.com/clip.mp4"]
        assert fields["privacy_level"] == ["SELF_ONLY"]
        assert fields["is_aigc"] == ["true"]
        return httpx.Response(
            201, json={"data": {"upload_id": "upl_video", "platforms": {"tiktok": "queued"}}}
        )

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        with pytest.raises(ProviderError, match="REQUIRED_PLATFORM_OPTION"):
            await provider.publish(
                publishing_request(platforms=("tiktok",), media_urls=("https://assets.example.com/clip.mp4",))
            )
        assert not seen
        result = await provider.publish(
            publishing_request(
                platforms=("tiktok",),
                media_urls=("https://assets.example.com/clip.mp4",),
                options={"privacy_level": "SELF_ONLY", "is_aigc": True},
            )
        )
        assert result.state == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values,code",
    [
        ({"platforms": ("instagram",)}, "UNSUPPORTED_CONTENT_TYPE"),
        ({"media_urls": ("https://127.0.0.1/private.jpg",)}, "INVALID_PUBLIC_URL"),
        ({"media_urls": ("https://user:secret@assets.example.com/private.jpg",)}, "INVALID_PUBLIC_URL"),
        ({"publish_at": datetime(2030, 1, 1)}, "TIMEZONE_REQUIRED"),
        ({"platforms": ("linkedin", "linkedin")}, "INVALID_DESTINATIONS"),
        ({"account_ids": ("tenant-other:linkedin",)}, "ACCOUNT_PROFILE_MISMATCH"),
        ({"options": {"user": "tenant-other"}}, "UNSUPPORTED_PUBLISH_OPTION"),
        (
            {"media_urls": ("https://assets.example.com/1.jpg", "https://assets.example.com/2.jpg")},
            "TOO_MANY_PHOTOS",
        ),
    ],
)
async def test_invalid_publication_never_reaches_provider(values, code):
    def handle(_):
        pytest.fail("No provider call is permitted for invalid input")

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        with pytest.raises(ProviderError, match=code):
            await provider.publish(publishing_request(**values))


@pytest.mark.asyncio
async def test_postupload_durable_profile_and_restricted_connection_link():
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path == "/api/profiles":
            return httpx.Response(
                201, json={"success": True, "profile": {"id": "uuid-provider", "name": "tenant-alpha"}}
            )
        assert request.url.path == "/api/whitelabel/generate-jwt"
        data = json.loads(request.content)
        assert data["username"] == "tenant-alpha"
        assert data["expires_in_hours"] == 1
        assert data["allow_replace"] is False
        return httpx.Response(
            200,
            json={
                "success": True,
                "access_url": "https://post-upload.com/connect/abc?jwt=private",
                "expires_at": "2026-11-29T00:00:00Z",
            },
        )

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        profile = await provider.create_profile("tenant-alpha")
        assert profile.id == "tenant-alpha"
        result = await provider.connection_link(profile.id, ("linkedin",), "https://app.example.com/connect")
        assert result.url.endswith("jwt=private")
        assert "private" not in repr(result)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_postupload_account_list_never_returns_provider_secrets():
    def handle(_):
        return httpx.Response(
            200,
            json={
                "linkedin": {
                    "connected": True,
                    "username": "company",
                    "access_token": "forbidden-token",
                    "needs_reauth": False,
                },
                "instagram": {"connected": False},
            },
        )

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        accounts = await provider.list_accounts("tenant-alpha")
    assert len(accounts) == 1
    assert accounts[0].id == "tenant-alpha:linkedin"
    assert "forbidden-token" not in json.dumps([asdict(account) for account in accounts])


@pytest.mark.asyncio
async def test_partial_publication_and_cancel_claim_race_are_not_success():
    def handle(request):
        if request.method == "DELETE":
            return httpx.Response(409, json={"code": "UPLOAD_ALREADY_CLAIMED"})
        return httpx.Response(
            200,
            json={
                "upload_id": "upl_one",
                "status": "partial",
                "platforms": {"linkedin": "completed", "x": "failed"},
                "platform_post_ids": {"linkedin": "post-123"},
                "platform_errors": {
                    "x": {"error_code": "X_MONTHLY_LIMIT_REACHED", "error": "possibly secret response"}
                },
            },
        )

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        result = await provider.cancel("upl_one")
    assert result.state == "partial"
    assert result.receipts[0].state == "published"
    assert result.receipts[1].error_code == "X_MONTHLY_LIMIT_REACHED"
    assert "possibly secret" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "server_error", "invalid_json", "redirect"])
async def test_mutation_unknown_outcome_is_never_retried(failure):
    seen = []

    def handle(request):
        seen.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("response lost; Authorization: secret", request=request)
        if failure == "server_error":
            return httpx.Response(503, text="secret upstream details")
        if failure == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.example.com/steal"})
        return httpx.Response(201, text="invalid JSON secret")

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        result = await provider.publish(publishing_request())
    assert result.state == "unknown"
    assert len(seen) == 1
    assert "secret" not in repr(result)


@pytest.mark.asyncio
async def test_rate_limit_returns_retry_after_and_does_not_wait_or_repost():
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(
            429,
            headers={"Retry-After": "45"},
            json={"error_code": "UPLOAD_RATE_LIMIT", "error": "private details"},
        )

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        with pytest.raises(ProviderError) as caught:
            await provider.publish(publishing_request())
    assert caught.value.retry_after == 45
    assert caught.value.retryable is True
    assert caught.value.ambiguous is False
    assert len(seen) == 1
    assert "private details" not in str(caught.value)


@pytest.mark.asyncio
async def test_postupload_request_id_reconciliation_uses_documented_lookup():
    def handle(request):
        assert request.url.path == "/api/uploadposts/status"
        assert request.url.params["request_id"] == "operation-123"
        return httpx.Response(
            200,
            json={"upload_id": "upl_existing", "status": "completed", "platforms": {"linkedin": "completed"}},
        )

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        assert (await provider.reconcile("operation-123")).state == "published"


def test_postupload_webhook_raw_body_signature_and_payload_deduplication():
    provider = PostUploadProvider(ProviderConfig("key", webhook_secret="webhook-private"))
    raw = b'{"event":"upload.completed", "upload_id":"upl_one"}'
    signature = "sha256=" + hmac.new(b"webhook-private", raw, hashlib.sha256).hexdigest()
    assert provider.verify_webhook(raw, {"X-Post-Upload-Signature": signature})
    assert not provider.verify_webhook(raw + b" ", {"X-Post-Upload-Signature": signature})
    assert not provider.verify_webhook(raw, {})
    assert webhook_fingerprint(raw) == webhook_fingerprint(raw)
    assert webhook_fingerprint(raw) != webhook_fingerprint(raw.replace(b"completed", b"partial"))
    assert "webhook-private" not in repr(provider.config)


@pytest.mark.asyncio
async def test_postforme_connection_uses_managed_linkedin_credentials_and_tenant_id():
    def handle(request):
        assert request.url.path == "/v1/social-accounts/auth-url"
        body = json.loads(request.content)
        assert body["external_id"] == "tenant-alpha"
        assert body["platform_data"]["linkedin"]["connection_type"] == "organization"
        assert "redirect_url_override" not in body
        return httpx.Response(
            200, json={"url": "https://app.postforme.dev/connect/private", "platform": "linkedin"}
        )

    async with PostForMeProvider(
        ProviderConfig("key", callback_url="https://app.example.com/connect"),
        transport=httpx.MockTransport(handle),
    ) as provider:
        link = await provider.connection_link(
            "tenant-alpha", ("linkedin",), "https://app.example.com/connect"
        )
        assert link.platforms == ("linkedin",)
        with pytest.raises(ProviderError, match="PROVIDER_CALLBACK_NOT_CONFIGURED"):
            await provider.connection_link("tenant-alpha", ("linkedin",), "https://evil.example.com/connect")


@pytest.mark.asyncio
async def test_postforme_cannot_publish_another_tenants_account():
    paths = []

    def handle(request):
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "acct-own",
                        "external_id": "tenant-alpha",
                        "platform": "linkedin",
                        "status": "connected",
                        "access_token": "never-expose",
                    }
                ],
                "meta": {"total": 1},
            },
        )

    async with PostForMeProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        with pytest.raises(ProviderError, match="ACCOUNT_PROFILE_MISMATCH"):
            await provider.publish(publishing_request(account_ids=("acct-other",)))
    assert paths == ["/v1/social-accounts"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_error", ["timeout", "rate_limit", "server_error"])
async def test_postforme_successful_post_then_failed_read_retains_identity_without_repost(read_error):
    mutations = []

    def handle(request):
        if request.url.path == "/v1/social-accounts":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "acct-own",
                            "external_id": "tenant-alpha",
                            "platform": "linkedin",
                            "status": "connected",
                        }
                    ],
                    "meta": {"total": 1},
                },
            )
        if request.method == "POST":
            mutations.append(request)
            return httpx.Response(201, json={"id": "sp_existing", "status": "processed"})
        if read_error == "timeout":
            raise httpx.ReadTimeout("private upstream body", request=request)
        return httpx.Response(
            429 if read_error == "rate_limit" else 503, json={"code": "UPSTREAM_UNAVAILABLE"}
        )

    async with PostForMeProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        result = await provider.publish(publishing_request(account_ids=("acct-own",)))
    assert result.remote_id == "sp_existing" and result.state == "unknown"
    assert len(mutations) == 1 and "private upstream body" not in repr(result)


@pytest.mark.asyncio
async def test_postforme_rejects_provider_external_id_filter_failure():
    def handle(_):
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "acct-other",
                        "external_id": "tenant-other",
                        "platform": "linkedin",
                        "status": "connected",
                    }
                ],
                "meta": {"total": 1},
            },
        )

    async with PostForMeProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        with pytest.raises(ProviderError, match="ACCOUNT_PROFILE_MISMATCH"):
            await provider.list_accounts("tenant-alpha")


@pytest.mark.asyncio
async def test_postforme_publish_payload_and_ambiguous_response_no_duplicate_retry():
    posts = []

    def handle(request):
        if request.url.path == "/v1/social-accounts":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "acct-own",
                            "external_id": "tenant-alpha",
                            "platform": "linkedin",
                            "status": "connected",
                        }
                    ],
                    "meta": {"total": 1},
                },
            )
        posts.append(request)
        assert request.url.path == "/v1/social-posts"
        assert json.loads(request.content)["social_accounts"] == ["acct-own"]
        assert json.loads(request.content)["external_id"] == "operation-123"
        raise httpx.ReadTimeout("unknown outcome", request=request)

    async with PostForMeProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        result = await provider.publish(publishing_request())
    assert result.state == "unknown"
    assert len(posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "successes,expected",
    [([True, True], "published"), ([True, False], "partial"), ([False, False], "failed"), ([], "unknown")],
)
async def test_postforme_processed_does_not_mean_success(successes, expected):
    def handle(request):
        if request.url.path == "/v1/social-posts/post-one":
            return httpx.Response(
                200,
                json={
                    "id": "post-one",
                    "status": "processed",
                    "social_accounts": [{"id": "account-0"}, {"id": "account-1"}],
                },
            )
        assert request.url.path == "/v1/social-post-results"
        assert request.url.params["post_id"] == "post-one"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": f"result-{i}",
                        "post_id": "post-one",
                        "social_account_id": f"account-{i}",
                        "success": value,
                        "error": "secret details",
                        "platform_data": {"id": f"native-{i}", "url": "https://example.com/post"},
                    }
                    for i, value in enumerate(successes)
                ],
                "meta": {"total": len(successes)},
            },
        )

    async with PostForMeProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        result = await provider.status("post-one")
    assert result.state == expected
    assert "secret details" not in repr(result)


@pytest.mark.asyncio
async def test_postforme_cancellation_requires_confirmed_remote_success():
    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"id": "post-one", "status": "scheduled"})
        assert request.method == "DELETE"
        return httpx.Response(200, json={"success": True})

    async with PostForMeProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        assert (await provider.cancel("post-one")).state == "cancelled"


def test_postforme_webhook_uses_shared_secret_not_invented_hmac():
    provider = PostForMeProvider(ProviderConfig("key", webhook_secret="header-secret"))
    assert provider.verify_webhook(b"{}", {"Post-For-Me-Webhook-Secret": "header-secret"})
    assert not provider.verify_webhook(b"{}", {"Post-For-Me-Webhook-Secret": "wrong"})
    assert not provider.verify_webhook(b"{}", {"X-Post-Upload-Signature": "sha256=anything"})


def test_provider_secret_repr_and_unencrypted_transport_are_rejected():
    config = ProviderConfig("secret-key", webhook_secret="secret-hook")
    assert "secret-key" not in repr(config)
    assert "secret-hook" not in repr(config)
    with pytest.raises(ProviderError, match="INVALID_PROVIDER_BASE_URL"):
        PostUploadProvider(ProviderConfig("secret-key", base_url="http://api.post-upload.com"))


@pytest.mark.asyncio
async def test_postupload_disconnect_rejects_mismatched_resource_before_revocation():
    calls = []

    def handle(request):
        calls.append(request)
        assert request.method == "DELETE"
        assert request.url.path == "/api/profiles/tenant-alpha/disconnect/linkedin"
        return httpx.Response(200, json={"success": True, "revoked_at_platform": True})

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        with pytest.raises(ProviderError, match="ACCOUNT_PROFILE_MISMATCH"):
            await provider.disconnect("tenant-alpha", "linkedin", "tenant-other:linkedin")
        assert not calls
        assert await provider.disconnect("tenant-alpha", "linkedin", "tenant-alpha:linkedin")


@pytest.mark.asyncio
async def test_postforme_disconnect_verifies_tenant_and_platform():
    revocations = []

    def handle(request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "acct-own",
                            "external_id": "tenant-alpha",
                            "platform": "linkedin",
                            "status": "connected",
                        }
                    ],
                    "meta": {"total": 1},
                },
            )
        revocations.append(request)
        assert request.url.path == "/v1/social-accounts/acct-own/disconnect"
        return httpx.Response(
            200, json={"id": "acct-own", "status": "disconnected", "access_token": "must-not-return"}
        )

    async with PostForMeProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        with pytest.raises(ProviderError, match="ACCOUNT_PROFILE_MISMATCH"):
            await provider.disconnect("tenant-alpha", "facebook", "acct-own")
        assert not revocations
        assert await provider.disconnect("tenant-alpha", "linkedin", "acct-own")


@pytest.mark.asyncio
async def test_postforme_pagination_stays_on_trusted_origin():
    offsets = []

    def handle(request):
        assert request.url.host == "api.postforme.dev"
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        size = 100 if offset == 0 else 1
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": f"account-{offset + i}",
                        "external_id": "tenant-alpha",
                        "platform": "linkedin",
                        "status": "connected",
                    }
                    for i in range(size)
                ],
                "meta": {
                    "total": 101,
                    "next": "https://untrusted.example.com/steal" if offset == 0 else None,
                },
            },
        )

    async with PostForMeProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        accounts = await provider.list_accounts("tenant-alpha")
    assert len(accounts) == 101
    assert offsets == [0, 100]


@pytest.mark.asyncio
async def test_completed_without_destination_evidence_is_unknown():
    def handle(_):
        return httpx.Response(200, json={"upload_id": "upl_one", "status": "completed"})

    async with PostUploadProvider(ProviderConfig("key"), transport=httpx.MockTransport(handle)) as provider:
        assert (await provider.status("upl_one")).state == "unknown"
