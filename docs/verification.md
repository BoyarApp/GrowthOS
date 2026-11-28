# Verification record

Verified on **28 November 2026** for the standalone implementation on
`feat/standalone-marketing-service`. All application code was frozen before the
final run; this record documents its observed results. Verification ran locally,
without GitHub Actions, live vendor credentials, paid requests, social posts,
external email, or real customer payments.

## Reproduce the complete local gate

From the repository root on Linux, with Python 3.12+, `uv`, FFmpeg and DejaVu fonts:

```sh
scripts/verify.sh --all
uv build
```

The verification dependency extra pins the development PostgreSQL/Redis binary
packages. The helpers create temporary databases, broker data and assets, use
loopback TCP, and stop their subprocesses afterward. They do not use an existing
production database or broker. The PostgreSQL pytest adapter isolates each test
schema; migration tests also explicitly forbid fallback to application settings.

## Final observed results

| Gate | Result |
| --- | --- |
| Frozen dependency synchronization | Passed; 72 installed packages checked |
| Ruff lint | Passed |
| Ruff formatting | Passed; 60 Python files |
| Complete SQLite pytest run | **239 passed, 7 skipped**, 18.62 seconds |
| Complete PostgreSQL 16.2 pytest run | **246 passed**, 38.90 seconds |
| Actual Redis/Celery execution with SQLite | Passed |
| Actual Redis/Celery execution with PostgreSQL | Passed |
| Source distribution and Python wheel | Built successfully with `uv build` |
| Python compilation | Passed for application and integration modules |
| Shell script syntax | Passed |
| Compose YAML parsing | Passed; seven services resolved |
| Git whitespace/error check | Passed |

The seven SQLite skips are four PostgreSQL concurrency cases and three
PostgreSQL migration cases. All run and pass in the PostgreSQL invocation.
Durations describe this local run and are not throughput benchmarks.

Both pytest invocations emitted one existing FastMCP/Pydantic warning about the
SDK's `lifespan` settings annotation. It did not prevent application startup,
HTTP/MCP traffic, or shutdown; those paths were exercised. It has not been
silenced by changing installed third-party files.

## What the tests establish

| Area | Exercised behavior |
| --- | --- |
| API/MCP | 66 shared typed domain operations; official SDK initialization and tool discovery against the full FastAPI app over real HTTP; authenticated command execution |
| Durable jobs | Idempotent job creation, client-disconnect persistence, leased claims, recovery after submission, finalization, cancellation, accounting and quota concurrency |
| Authorization | Scoped/revocable keys, cross-tenant denial, membership changes, trusted JWT validation, OAuth PKCE and replay defenses, workspace deletion |
| Publishing | Provider request/response contracts, exact-content approvals, account ownership, signed/secret-authenticated receipts, canonical reconciliation, terminal-state protection, ambiguous-outcome handling |
| Billing | Price validation, concurrent checkout without locks across HTTP, signed intake, duplicate/concurrent grants, invoice/subscription ordering, cancellation, refunds and debt |
| Revenue evidence | Test/internal exclusion from paying-subscriber MRR, current paid-period evidence, provider-event time windows, subscription cash separated from credit sales, refunds and unattributed cohorts |
| Intelligence | DNS-pinned retrieval, robots/redirect/size restrictions, provenance, structured output/evidence validation, managed cost reservation and BYOK isolation |
| Campaigns | Supervised drafts, bounded autonomous approval, independent content review, stale brand/policy rejection, pause and scope rechecks before persistence/publication |
| Media | Actual SVG, PNG, JPEG and FFmpeg H.264 output; hosted templates, escaping, artifact ownership and browser content isolation |
| Consent | Mailbox verification through a controlled SMTP fixture, suppression/unsubscribe, exact-message approval, prevention of automatic resend after uncertain delivery |
| Migrations | Frozen-history upgrade, no schema drift, data preservation on repeated upgrade, disposable downgrade and re-upgrade on both database dialects |
| Runtime operations | Client cleanup in the correct event loop, bounded/fair maintenance, budget exhaustion isolated by workspace, explicit reverse-proxy trust, lease/task timeout alignment |

Provider and model HTTP responses are injected contract fixtures. The SMTP
fixture records delivery locally. These tests do not establish that a real
vendor accepted the operator's account, charged an invoice, or published a post.

## Actual broker and rendering evidence

`scripts/verify_celery.py` and its `--postgres` mode used **Redis 6.2.14** over
TCP and **Celery 5.7.0** in a real prefork worker subprocess. Each run verified:

- `growthos.run_one` serialized to the `jobs` queue and `growthos.tick` to the
  `maintenance` queue.
- A durable graphics job completed in one attempt, with exactly one credit
  reservation and one settlement.
- Maintenance completed an expired campaign.
- The PNG decoded successfully and both artifact hashes matched their records.
- Remaining AI cost reservation and actual AI cost were zero for this local
  template-rendering job; external actions remained disabled.

| Generated verification artifact | Bytes | SHA-256 |
| --- | ---: | --- |
| PNG | 25,271 | `a54011ab59fd8f51971025a21018c46fd3116e845b230a2bd4b2607c2813f297` |
| Editable SVG | 640 | `040dfad2d642418b9dfeae04fdd47bc08ff5267e413e8f93030f1b353a366850` |

The helpers submit actual Celery tasks directly. They do not claim a prolonged
Beat run, a broker-outage exercise, or process-kill redelivery testing. Durable
database recovery and competing claims are separately covered by pytest.

## Remaining external validation boundaries

- Docker was unavailable in this workspace. The container image was not built
  or started; Dockerfile/Compose were reviewed and Compose YAML was parsed.
  Compose targets PostgreSQL 16 and Redis 7, while the local broker helper used
  the bundled Redis 6.2.14 executable.
- PHP was unavailable. The VUMYO PHP client was reviewed but not executed.
  Python REST and MCP client contracts were executed.
- No live AI request, social OAuth connection/publication, Stripe merchant
  checkout/payment/refund, or external SMTP delivery was performed.
- No existing Steward or VUMYO installation was modified. This repository
  supplies their service contract and integration clients.
- HTTPS ingress, production load, real backups/restores, and the 30-day customer
  acquisition experiment require an actual configured deployment. No revenue
  or production outcome is inferred from these tests.

Use [deployment.md](deployment.md) for activation, [acceptance.md](acceptance.md)
for the capability matrix, and [self-growth-playbook.md](self-growth-playbook.md)
for the measurable commercial experiment.
