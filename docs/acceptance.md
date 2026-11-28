# Delivery acceptance and evidence boundaries

The delivery is the standalone marketing service in this repository: one application
layer exposed by REST and remote MCP, with durable cloud jobs and minimal web pages.
Steward and VUMYO remain separate clients. This checklist distinguishes executable
code from the production-account tests that require customer/operator credentials.

Do not label a provider operation successful because it was queued. Do not label
the commercial experiment successful because local tests passed.

## Core engineering acceptance

| Capability | Implementation / local evidence | Production-account acceptance |
|---|---|---|
| Standalone API and common command catalog | `operations.py`, `service.py`, `app.py`; typed operations shared with MCP | Deploy behind HTTPS and verify documented OpenAPI |
| Tenant-scoped keys and permissions | `auth.py`, `auth_models.py`, `test_auth.py` | Create/revoke separate business credentials and verify isolation |
| Remote MCP with real SDK transport | `mcp_server.py`, `test_mcp.py`, `integrations/steward_mcp.py` | Connect the actual installed Steward/MCP host |
| OAuth and identity binding | `auth.py`, `docs/mcp.md` | Verify callback allowlist, issuer/audience and the deployed SSO setup |
| Persistent autonomous campaigns | `worker.py`, `marketing_jobs.py`, campaign-to-publisher worker test | Run a permitted campaign with the chat client closed |
| Credit reservations and settlement | `accounting.py`, transactional marketing-job tests | Confirm configured model/media rates against provider invoices |
| Account connection and publishing | `providers/`, provider contract tests | Authorize the operator's real account and publish an explicit test |
| Ambiguous publication recovery | Provider normalization and worker reconciliation | Confirm actual delivery receipts, cancellation and webhook signatures |
| Default supervised execution | Content digests, campaign approval and regression tests | Review a draft; changed content must invalidate approval |
| Optional autonomous execution | Standing campaign permission, independent model review, scoped account policy | Authorize a bounded campaign and observe only permitted destinations |
| Managed AI and BYOK | `intelligence/engine.py`, encrypted `Secret`, contract tests | Supply an approved provider/model; test charge and structured output |
| Public website audit | DNS-pinned crawler, observable checks, retrieval hashes | Audit a business-owned page and review actual evidence |
| Authorized source intelligence | RSS/Atom/HTML source registry and provenance tests | Confirm source rights and current content before running |
| Marketing strategy/content/lead qualification | Schema-validated model outputs and lifecycle tests | Review provider-generated outputs for factual and brand quality |
| Branded graphics | Actual SVG and PNG/JPEG byte validation | Inspect target-network upload rendition |
| Short videos | Real local FFmpeg H.264 output test | Verify permitted video account requirements and duration |
| Optional generative images/narration | Configured API contracts, byte validation and media-rate guards | Supply media model credentials/rates and review actual outputs |
| Landing pages, calculators, assessments | Escaped templates, fixed scripts, CSP and artifact ownership | Open deployed public link and submit the opt-in form |
| Personalized preview | Website evidence, exact generated drafts, graphic and hosted page tests | Test a real business preview and measure activation |
| CRM and consent | Lead records, qualification, suppression and exact-message approval | Verify SMTP sender domain and actual opt-in/unsubscribe flow |
| Tracking/experiments/revenue attribution | First-party events, deterministic variants, signed payment records | Verify real live payment, refund and referral attribution |
| Business recommendations | Voluntary network profile and tenant-safe matching | Enroll willing partners; do not fabricate a populated network |
| Steward/VUMYO integration artifacts | Runnable SDK/MCP/PHP clients and documentation | Install in those separate products and verify production identity |

## Marketing research and media tests

`tests/test_intelligence.py` checks public-only networking, all-address DNS validation,
redirect protection, TLS SNI/Host pinning, bounded decompression, robots exclusions,
restricted social-source rejection and XML entity protection. It tests schema output,
evidence URL checks, missing integration failures, consumed-cost accounting, real PNG,
JPEG and H.264 generation, HTML/JavaScript injection protection, and invalid media limits.

`tests/test_marketing_jobs.py` exercises the actual database/service/worker path for:

- Content output and credit settlement in one successful finalization transaction.
- Failed generation releasing unspent credits without creating fake output.
- Worker-time tenant ownership checks and stale-brand rejection.
- Website audit provenance and source-based opportunity deduplication.
- Preview assets backed by real files and public-token metadata.
- Local lead form routing and safe calculator generation.
- Supervised campaign drafts, failed review blocking autopost, and authorized autopost.
- Campaign generation through the publishing worker with a contract provider fixture.
- Pause while work is in progress and no later unauthorized publication.
- BYOK secret redaction and separately identified provider billing responsibility.
- Qualification without silently upgrading a prospect's consent.
- Required platform options: missing Pinterest board remains a draft; Instagram
  graphics use JPEG for the primary provider's documented requirements.

Provider fixtures are deliberately test-only. They are not exposed as a production
"demo AI" mode and never count as successful live provider verification.

## Thirty-day commercial experiment

The accepted offer is **$29 per business per month**. Thirty-five first monthly
payments equal **$1,015 gross collected subscriptions**; forty equal **$1,160**.
These are arithmetic targets, not forecasts, measured revenue or proof of profit.

The thirty-day clock starts at the agreed project kickoff and **includes development
and activation time**. HTTPS deployment, functioning checkout, configured model cost
limits, verified account connection and a permitted publishing test are early critical
path tasks; delays must be reported, not hidden by restarting the clock. Source all
public assertions from recorded evidence. Keep these acquisition cohorts separate:

1. Existing relationships or inherited communities.
2. Opportunities discovered by this service.
3. Independent organic discovery, partners and referrals.

The existing community size is user-provided context, not an experimentally verified
audience or a conversion guarantee. Do not use it to infer reach or sales.

Count only signed, live-mode payment events as verified subscription revenue. Show
refunds, test payments, operating costs and human intervention separately. An arbitrary
client `conversion` event cannot create verified revenue. Attribution measures observed
paths; controlled comparison is needed to claim incremental lift.

## External activation is not silently completed

No code change can create social-account authorization, approve a merchant account,
prove a third-party provider's real uptime or produce thirty days of customer outcomes.
Missing credentials fail explicitly. The delivery report must list which live tests were
actually performed; unperformed tests remain external acceptance items, not green checks.

The server disables external actions by default. Enable them only in a configured
deployment with the operator's authorization. Internal test fixtures never post, email,
charge customers or manufacture marketing results.
