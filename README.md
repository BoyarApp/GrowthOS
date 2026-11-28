# Growth OS

Standalone organic marketing infrastructure for **Steward, VUMYO, other MCP clients and API customers**. The service owns campaigns and background execution; an assistant or browser does not need to remain open.

**Interfaces:** typed REST/OpenAPI, official-SDK remote MCP at `/mcp`, Python SDK, PHP integration example, and a small account/approval portal. There is no separate frontend build or desktop application in this repository.

## Implemented

| Area | Executable behavior |
|---|---|
| Identity and tenants | Password accounts, scoped/revocable API keys, memberships, local OAuth authorization code + PKCE, trusted external JWT bindings, tenant isolation |
| Marketing intelligence | Brand memory, source-backed website audits/research, structured strategies/content/qualification, independent content review, optional managed AI or encrypted BYOK |
| Durable execution | Persistent jobs, atomic credit/cost reservations, leased workers, campaign scheduling, pause/cancel, restart recovery, bounded retry/reconciliation |
| Social publishing | Post-Upload and Post for Me adapters, customer authorization, exact-content approval, destination capabilities, scheduling, signed/secret-authenticated webhooks, canonical receipts, native export |
| Content and tools | Text/assets, real branded graphics, FFmpeg videos, configured generative images/speech, hosted landing pages/calculators/assessments and lead forms |
| Leads and consent | Lead qualification, mailbox-confirmed marketing consent, suppression/unsubscribe, approved SMTP messages and ambiguous-send protection |
| Growth and measurement | First-party tracking, signed signup attribution, partner opt-in directory, experiments, public grader, self-marketing campaign bootstrap and payment evidence |
| Billing | Hosted Stripe subscription/top-up checkout, verified webhooks, replay-safe grants, renewals, cancellations/refunds, test/live separation and operator revenue reporting |
| Operations | Alembic migrations, Docker Compose, standalone worker or Celery/Redis, health checks, configuration check, backup/restore scripts and security tests |

### Product defaults

- **$29/business/month**, configurable branding and prices, no per-seat meter.
- 600 monthly generation credits; 120 social publications; five connected accounts; separate small X allowance. Generation costs depend on operation and platform count. Paid activation is required for provider connections and automatic publishing.
- 25 trial credits for preview/audit workflows; no automatic overage purchases.
- Model names and provider credentials are configuration, not hardcoded secrets. Managed image/speech requires explicit model and rate configuration. Local template media works without AI keys.
- Post-Upload is the primary configured publishing adapter; Post for Me is an alternative. Switching providers requires the customer's connection and never blindly reposts uncertain submissions.

These are service entitlements, not an assertion of any vendor's current plan or pricing. Confirm your purchased provider capacities, X limits and resale terms before onboarding customers.

## Start locally

Requirements: Python 3.12+, `uv`, FFmpeg and DejaVu fonts. SQLite is supported for development; use PostgreSQL in production.

```sh
uv sync --frozen --extra dev
cp .env.example .env
uv run growthos migrate
uv run growthos create-account --email owner@example.com --name 'Example Business'
uv run growthos serve
```

The account command prompts for a password and returns an API credential once. Keep it secret. Open `http://localhost:8000/console` or connect your MCP client. Run the worker in another terminal:

```sh
uv run growthos worker
```

Missing integration settings return a configuration error; the service does not fabricate AI outputs, publication success or revenue. See [deployment and operations](docs/deployment.md) for production configuration, HTTPS, provider setup and Docker Compose.

## API and MCP

All command implementations live in `growthos/service.py`, with schemas/scopes in `growthos/operations.py`. REST and MCP call the same implementation. A request cannot select another tenant by submitting a tenant ID.

```sh
# Set GROWTHOS_API_TOKEN in your shell/secret manager, not in committed files.
curl http://localhost:8000/v1/tools/create_brand \
  -H "Authorization: Bearer $GROWTHOS_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"Example Business","website":"https://example.com","data":{"audience":"small service businesses"}}'
```

Generate content using the returned brand ID:

```json
{
  "brand_id": "<brand id>",
  "brief": "Introduce our useful free assessment without inventing customer results",
  "platforms": ["linkedin"],
  "idempotency_key": "campaign-one-content-one"
}
```

Send that to `POST /v1/tools/generate_content` or call the MCP tool `generate_content`. It returns a durable `job_id`; poll `GET /v1/jobs/{job_id}` or `get_job_status`. A client timeout does not cancel the job.

Explore the actual contract at `/docs`, `/openapi.json`, or authenticated `GET /v1/tools`. `GET /v1/campaigns/{id}` and `GET /v1/usage` provide convenient read endpoints. Other commands use `POST /v1/tools/{operation}` with their typed input schema.

### Publishing sequence

1. `connect_account` → customer OAuth → `sync_accounts`.
2. Generate or create an asset; `schedule_post` for the exact account/time.
3. Read the returned `approval_digest`; `approve_post` with that digest.
4. `publish_post` queues delivery. The worker rechecks account, campaign, tenant, quota and approval immediately before submitting.
5. Read `get_post`. `accepted` means the provider accepted work; only a canonical successful receipt means `published`. `unknown` requires reconciliation, not a blind retry.

Editing creates a new asset version and invalidates pending approvals. `pause_workspace`, `pause_campaign`, `cancel_post` and `disconnect_account` are actual controls. A pause cannot retract a side effect already accepted by an external system.

### Client integration

- [MCP authentication and connection guide](docs/mcp.md)
- [Steward, VUMYO, Python and PHP integration guide](docs/integrations.md)
- [Python REST client](integrations/growthos_client.py)
- [Official-SDK MCP client](integrations/steward_mcp.py)
- [VUMYO PHP adapter](integrations/vumyo/GrowthClient.php)

The examples are client integration code. This change does not modify or deploy an unseen Steward/VUMYO repository, create shared SSO credentials, or assert a successful live connection to those applications.

## Background architecture

```mermaid
flowchart TD
    S["Steward / MCP clients"] --> A["REST + remote MCP"]
    V["VUMYO / API clients"] --> A
    A --> D["Shared domain service"]
    D --> P["PostgreSQL jobs, credits, evidence"]
    W["Workers and scheduler"] <--> P
    W --> I["Configured AI and research"]
    W --> M["Local media and hosted assets"]
    W --> X["Authorized publishing / SMTP"]
```

PostgreSQL is the durable source of truth. Redis/Celery provides wake-ups, not the only copy of scheduled work. The database queue also runs through `growthos worker` without a broker. Media uses a persistent shared filesystem volume; multiple-host deployments must provide shared storage. The current implementation does not pretend to include an unused S3 or vector database adapter.

## Verification

```sh
scripts/verify.sh
# Full Linux gate: SQLite + real PostgreSQL, and real Redis/Celery with both databases.
scripts/verify.sh --all
```

The full gate installs pinned optional verification binaries, starts temporary PostgreSQL/Redis servers, runs the tests and stops the processes. Alternatively set `GROWTHOS_TEST_DATABASE_URL` to a disposable database for pytest. Tests cover concurrency, worker recovery, cross-tenant authorization, OAuth/MCP traffic, provider payloads and receipts, billing/refunds, consent, SSRF, artifact isolation and real media output. Actual Celery prefork execution verifies both queue routes, a rendered graphic, maintenance and credit settlement. Provider/model fixtures are test-only injections, not selectable fake production backends.

See [the implementation acceptance matrix](docs/acceptance.md) and [verification record](docs/verification.md) for the exact validation evidence and limits.

## Thirty-day self-growth challenge

Use the service as its own first tenant. [The executable self-growth playbook](docs/self-growth-playbook.md) covers useful previews, authorized community distribution, partner discovery, public tools, conversion and evidence. `growthos self-campaign` creates the supervised campaign. An operator-only internal entitlement supports self-marketing without inventing a subscription payment.

```sh
uv run growthos revenue-report --since 2026-11-28T00:00:00+05:30
```

Use your actual kickoff time. The report distinguishes collected cash from MRR, excludes test payments and internal accounts, subtracts refunds, preserves unattributed sales, and limits the experiment to 30 days. The target is at least $1,000; no revenue has been earned by running the repository's tests.

## Security and integration boundaries

Read [security](docs/security.md), [publishing contracts](docs/provider-contracts.md), [AI/research/media](docs/intelligence.md), and [billing](docs/billing.md). No social passwords, provider secrets, plaintext API keys or real customer data belong in this public repository.

Live activation requires operator-supplied credentials, appropriate provider/merchant accounts, customer OAuth, a verified email sender and hosting. The code supports those integrations and fails explicitly when they are absent. Software verification does not replace provider approval, real account publishing tests, production load measurement or the commercial experiment.
