# Deployment and operations

## Services

The API and MCP adapter share one domain service. PostgreSQL owns jobs, campaign state, credentials, credits and the webhook inbox. Redis/Celery wakes workers; losing a broker message does not discard a scheduled database job. Run one beat scheduler, a worker for the `jobs` queue, and a worker for the `maintenance` queue, as configured in Compose. Separate queues keep long generation jobs from blocking receipts and scheduling. Each execution task claims one job; maintenance alternates webhook and publication lookups within a 30-second default budget. Stale broker wake-ups expire while the database work remains durable. PostgreSQL row locks, conditional leases and idempotency prevent duplicate claims. Use the standalone `growthos worker` process for smaller installations if you do not need Celery; it alternates maintenance and one job.

No frontend build, GPU, Postiz installation or Steward installation is required. FFmpeg and a DejaVu font are required for local videos/graphics. Media is stored in a shared persistent volume, with tenant directories and opaque public asset capabilities. For multiple hosts, mount a shared durable filesystem at `GROWTHOS_ASSET_DIR`; the current adapter uses the filesystem, not an undeclared S3 dependency.

## Local installation

```sh
uv sync --frozen --extra dev
cp .env.example .env
uv run growthos migrate
uv run growthos create-account --email owner@example.com --name 'Example Business'
uv run growthos serve
```

The account command prompts for a password and prints its one-time integration credential. Keep it in your secret manager. In a second terminal run `uv run growthos worker`. Local defaults use SQLite for development; production validation is performed separately with PostgreSQL. No unconfigured paid or social operation is simulated as successful.

## Production configuration

Use PostgreSQL and HTTPS. Set `GROWTHOS_ENVIRONMENT=production`, the canonical `GROWTHOS_PUBLIC_BASE_URL`, explicit allowed hosts/origins, a random authentication secret of at least 32 characters, and a Fernet encryption key. Generate these locally and store them in your deployment secret manager. Preserve the encryption key across deployments and restores; changing it without a migration makes stored BYOK credentials unreadable.

Set `POSTGRES_PASSWORD` in `.env` for Compose. Use a generated hexadecimal password, or properly URL-encode special characters when constructing a database URI. The database and Redis are not published to the host. API is exposed on loopback for a TLS reverse proxy.

```sh
docker compose up --build -d
docker compose logs migrate api worker maintenance scheduler
```

The migration service must finish before API/workers/scheduler start. The container runs as a non-root user. Terminate TLS with your existing ingress and preserve `Host`. Set `GROWTHOS_TRUSTED_PROXY_IPS` to a JSON list containing only the actual proxy IP addresses or CIDR ranges; for a local non-container proxy this may be `["127.0.0.1"]`. In Compose use the real proxy address/subnet observed by the API container. Empty (the default) ignores forwarded headers; wildcard and all-address ranges are rejected. Correct proxy configuration lets request throttles see the originating client without trusting arbitrary forwarded headers. `/health/live` tests the process; `/health/ready` checks database access and migrated tables.

The default job timeout is 240 seconds, the Celery hard limit 260 seconds, and the database lease 300 seconds. Settings reject a lease shorter than the timeout plus 30 seconds. Compose allows 330 seconds for job-worker shutdown and 150 seconds for maintenance. Adjust shutdown grace if you increase timeouts. Provider HTTP clients are cached per runtime and closed before that runtime's event loop exits.

### Required integration configuration

| Integration | Configuration and check |
|---|---|
| Managed text AI | Base URL, secret key, model, current input/output rates; run a low-cost authorized request |
| Optional generative image/speech | Explicit model and rate settings; disabled if managed pricing is missing |
| Post-Upload | Workspace API key, provider plan/permissions, webhook secret, canonical callback URL; keep provider 2FA enabled |
| Post for Me | Optional separate key and callback registration; tokens are not portable between providers |
| Stripe | Activated merchant account, recurring USD price, webhook signing secret; optional credit top-up price; explicit test/live mode |
| SMTP | Authenticated sender, STARTTLS, username/password; verify domain and deliverability |
| Shared identity | Trusted issuer/audience/JWKS and server-owned identity bindings; never trust arbitrary tenant JWT claims |

Enable `GROWTHOS_EXTERNAL_ACTIONS_ENABLED=true` only after the operator intentionally enables external execution. Customer approval and subscription checks still apply. Leave it false during development. Connecting social OAuth is not campaign approval.

### Provider receipts

Post-Upload webhook: `/webhooks/post-upload`; Post for Me: `/webhooks/post-for-me`; Stripe: `/webhooks/stripe`. Preserve raw request bytes. Publication receipts are reconciled against canonical provider state. A valid signature alone never allows a sender to choose a tenant. Unknown results back off, then await operator action; they do not trigger blind retries through another provider. Retry a canonical lookup with `reconcile_post` when needed.

Use `growthos check-config` for redacted configuration presence. It does not contact vendors or assert commercial approval.

## Validation commands

```sh
scripts/verify.sh
# Full local gate: both database suites, then actual Redis/Celery with each database.
# Optional development binaries are pinned in the verification dependency group.
scripts/verify.sh --all
```

The full gate runs on Linux using temporary PostgreSQL and Redis servers and cleans them up. You can also supply `POSTGRES_BIN` or `REDIS_SERVER_BIN` to use existing server executables. Alternatively supply `GROWTHOS_TEST_DATABASE_URL` pointing at a **disposable** PostgreSQL database for pytest. Tests create/drop isolated schemas. Never use production credentials for testing. The test suite covers OAuth, MCP protocol traffic, provider contracts, billing/refunds/replays, job recovery, concurrent accounting, cross-tenant denial, consent, SSRF and real media rendering. The broker helper submits actual serialized tasks through Redis to a Celery prefork worker and checks durable completion and media hashes; it does not simulate a long-running Beat service or broker outage. Verification does not post to real accounts or charge customers.

## Recovery

- `pause_workspace` is the customer emergency stop. `GROWTHOS_GLOBAL_PAUSE=true` is the operator stop; already submitted side effects still require reconciliation.
- A dead worker's lease expires; another worker can claim the job. If submission might have happened, it reconciles rather than sends again.
- Failed configuration/model jobs retain structured errors and release unused credit reservations. Actual or conservatively uncertain provider costs remain counted.
- Revoked accounts cannot be used by queued jobs. Provider token reauthorization must use the affected customer's authorization flow.
- Capture database and assets with `scripts/backup.sh`. Restore only into an empty deployment with `scripts/restore.sh ... --confirm-empty-target`; preserve the original encryption key separately. Retest readiness and account access before switching traffic.
- Database schema changes use Alembic. Do not run production `create_all`, erase a database, or force migration state to bypass an error.

## Capacity and operational limits

Start with a CPU VM, persistent storage and backups. Benchmark provider/model throughput before increasing concurrency. Use explicit monthly budgets, per-tenant API throttles, bounded input/output sizes and provider quotas. X is separately metered; current provider pricing and API approvals must be reconfirmed with the vendor before promising allowances to customers. No unlimited AI or unlimited X assumption is encoded.

The app exports redacted job/accounting records for diagnostics. Do not enable HTTP wire logging of headers, OAuth callback URLs, message bodies or secrets. Financial reports are operator commands; ordinary workspace owners cannot inspect other subscribers.
