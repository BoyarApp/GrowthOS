# Publishing provider contracts

Verified against provider documentation on 2026-11-28. Contract tests exercise
documented responses using an injected HTTP transport. **They do not prove live
platform approval, uptime, account eligibility or successful real publication.**

## Common boundary

`growthos.providers` has no database or application-settings dependency. Pass a
`ProviderConfig` and, optionally, an `httpx.AsyncClient` or `MockTransport`. The
caller owns tenant authorization and persists every local operation, immutable
idempotency key, provider profile and provider remote ID before processing jobs.

- Post-Upload `Profile.id` is the **case-sensitive profile name**, not its UUID.
- Post for Me `Profile.id` is our opaque **external_id**, not a remote profile.
- `accepted` means the provider queued work; only explicit destination receipts
  establish `published`. `partial`, `unknown`, `failed`, and `cancelled` are distinct.
- Network failures, 5xx mutation failures and malformed mutation responses are
  ambiguous. The adapters do not retry or switch providers automatically.
- Cancellation is confirmed only by a positive provider result. A claim race is
  reconciled to the actual current status.
- Credentials and raw provider error bodies never appear in return values.
  Upstream payloads may include account access tokens and diagnostic secrets;
  normalizing an account/result explicitly drops them.
- The shared service must enforce provider-global rate limits and per-tenant
  publishing/X quotas. The adapter reports `retry_after` without sleeping.

## Post-Upload

Base: `https://api.post-upload.com`; `Authorization: ApiKey <secret>`. API keys
require 2FA to stay enabled. Provider workspace credentials must never be exposed
to customer browsers or agents.

| Operation | Provider path |
| --- | --- |
| Create profile | `POST /api/profiles`, JSON `name` |
| Account list | `GET /api/profiles/{name}/connected-accounts` |
| Branded connection URL | `POST /api/whitelabel/generate-jwt` |
| Disconnect | `DELETE /api/profiles/{name}/disconnect/{platform}` |
| Publish text | `POST /api/upload_text` |
| Publish images | `POST /api/upload_photos` |
| Publish video | `POST /api/upload` |
| Read status | `GET /api/upload/{id}/status` |
| Reconcile lost response | `GET /api/uploadposts/status?request_id=...` |
| Cancel schedule | `DELETE /api/schedule/{id}` |

Publication uses multipart fields `user`, `title`, repeated `platform[]`,
`request_id`, optional `schedule`, and `photo_urls[]`/`video_url`. Send the same
immutable `Idempotency-Key` header on every attempt of a single logical operation.
Provider idempotency expires after seven days; local history must not expire with
it. The lost-response lookup is a documented legacy endpoint and must be
revalidated when updating the adapter.

The adapter validates content support, common caption/image limits, required
TikTok privacy, required Pinterest board and required Reddit subreddit. Media
workers must additionally validate file format, bytes, aspect ratio and duration.
The capability table records provider constraints, which can be stricter than
the underlying platform; it is not a universal platform specification.

Branded connection pages require Professional or higher and cover OAuth
platforms only. Clients using Bluesky or credential-based destinations need the
provider's separate credential flow; the adapter rejects unsupported OAuth flows.
The service should not collect ordinary social account passwords.

### Completion webhooks

Advanced or higher supports webhooks. Configure the external account webhook via
`POST /api/webhooks/config`, retain its returned secret in deployment secrets, and
point it at the application's Post-Upload webhook receiver.

`X-Post-Upload-Signature` is `sha256=` plus HMAC-SHA256 of **raw received bytes**.
Verification precedes parsing/trusting any tenant or upload reference. There is
no signature timestamp/delivery-ID header. Persist a digest of authenticated raw
payloads (`webhook_fingerprint`) for deduplication; reconcile the recorded remote
publication before changing business state. Using only `upload_id + event` can
discard a later parent outcome after YouTube deferral.

Events: `upload.completed`, `upload.partial`, `upload.failed`,
`scheduled_post_published`, `test`. The provider retries 5xx/timeouts over roughly
24 hours; return 2xx only after durable receipt. A 4xx stops retries.

### Quotas

Documented limits: 300 API requests/minute/IP, 30 upload requests/minute/IP.
`Retry-After` controls retry scheduling. X has a separate workspace allowance;
HTTP 402 `X_ADDON_REQUIRED`/`X_MONTHLY_LIMIT_REACHED` is a quota event, not a
transport failure. Do not advertise unlimited X publishing.

### Primary sources

- https://docs.post-upload.com/api-reference/authentication
- https://docs.post-upload.com/api-reference/profiles
- https://docs.post-upload.com/api-reference/whitelabel
- https://docs.post-upload.com/api-reference/upload-text
- https://docs.post-upload.com/api-reference/upload-photos
- https://docs.post-upload.com/api-reference/upload-video
- https://docs.post-upload.com/api-reference/upload-history
- https://docs.post-upload.com/api-reference/scheduled-posts
- https://docs.post-upload.com/api-reference/webhooks
- https://post-upload.com/pricing

## Post for Me

Base: `https://api.postforme.dev/v1`; `Authorization: Bearer <secret>`. Some
marketing examples omit `/v1`; implementation uses the current resource guides
and the official generated SDK paths.

`POST /social-accounts/auth-url` uses the tenant's opaque `external_id`. Quickstart
uses managed credentials; its callback is configured in the provider dashboard.
The constructor's `callback_url` must match the requested callback. Do not use
`redirect_url_override` with managed credentials. A single connection call
targets a single platform. LinkedIn Quickstart must request the `organization`
connection type even for personal accounts.

`GET /social-accounts?external_id=...` is paginated. The adapter independently
checks each returned account's ownership and sanitizes credential fields. Before
posting or disconnecting, it checks the requested account belongs to the tenant.
When a user has several accounts on one platform, explicit account selection is
required.

`POST /social-posts` receives `caption`, `social_accounts`, optional media,
`scheduled_at`, and `external_id`. The latter is a lookup key; no publishing
idempotency guarantee has been verified. A timed-out mutation must be reconciled
through `GET /social-posts?external_id=...` and not automatically retried.

`GET /social-posts/{id}` status **processed does not mean published**. The adapter
reads paginated `/social-post-results?post_id=...` and verifies each expected
account has a `success` boolean result. The result's `platform_data` provides
native ID/URL. Missing, foreign, duplicate or incomplete results never establish
complete success.

`DELETE /social-posts/{id}` is allowed only for drafts/scheduled posts. A processed
publication cannot be cancelled with that endpoint. Disconnect uses
`POST /social-accounts/{id}/disconnect`.

### Webhook security

The documented verifier is **a shared secret header**,
`Post-For-Me-Webhook-Secret`; it is not a body HMAC. Configure via `POST /webhooks`
with `url` and `event_types`, store the returned secret. Authenticate before
parsing, persist an inbox record, acknowledge quickly, deduplicate and reconcile
the canonical resource before trusting publication/account state.

The documented default is 5 requests/second and 40 requests/minute. Handle 429
using `Retry-After`. Authorization through a second provider requires customers
to reconnect; a fallback adapter does not transfer existing OAuth credentials.

### Primary sources

- https://www.postforme.dev/developers
- https://www.postforme.dev/resources/your-first-post
- https://www.postforme.dev/resources/multi-user-applications
- https://www.postforme.dev/resources/linking-data-with-external-ids
- https://www.postforme.dev/resources/understanding-linkedin-connection-types
- https://www.postforme.dev/resources/handling-account-connection-redirects-and-webhooks
- https://www.postforme.dev/resources/scheduling-and-managing-the-post-lifecycle
- https://www.postforme.dev/resources/getting-post-results
- https://www.postforme.dev/resources/real-time-updates-with-webhooks
- https://www.postforme.dev/resources/understanding-api-rate-limits
- https://github.com/DayMoonDevelopment/post-for-me-go/blob/main/socialpostresult.go
- https://github.com/DayMoonDevelopment/post-for-me-go/blob/main/socialpost.go
- https://github.com/DayMoonDevelopment/post-for-me-go/blob/main/socialaccount.go

## Live acceptance test still needed

With operator-owned authorized accounts, execute connection, text/media
publication, receipt reconciliation, scheduled cancellation and disconnection.
Use an actual test post approved by the operator. Record remote URLs and provider
job IDs as evidence. Never substitute transport mocks for this live gate.
