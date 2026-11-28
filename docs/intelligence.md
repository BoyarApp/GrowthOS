# Marketing intelligence, research and asset generation

The intelligence package contains executable operations shared by the REST service,
remote MCP server and background jobs. It does not own tenant membership or payment
authorization. The application layer must authenticate the caller, reserve usage,
select the tenant's server-owned configuration and persist artifact ownership before
calling it.

## Configuration

`EngineConfig` selects the operator-managed OpenAI-compatible endpoint and model.
`base_url` includes its API prefix, for example a configured `/v1` prefix. Model names
are deliberately configurable. Managed text generation uses `POST chat/completions`
with JSON-object output, followed by local Pydantic validation. The configured provider
must support this contract. The same adapter can use a tenant's encrypted BYOK secret
or an explicitly configured local compatible inference server.

Fields:

| Field | Purpose |
|---|---|
| `base_url`, `api_key`, `model` | Server-selected text inference endpoint, secret and model |
| `image_model` | Optional model implementing `POST images/generations` with base64 image output |
| `speech_model`, `speech_voice` | Optional `POST audio/speech` model returning MP3 |
| `image_unit_cost_usd`, `speech_cost_per_million_chars` | Operator-verified media budget rates; managed paid media is disabled when unset |
| `require_cost_configuration` | Enforce known media rates and positive token rates when a managed budget is active; BYOK records explicitly unknown provider cost |
| `max_cost_usd` | Optional per-job managed allowance, supplied from the atomic tenant cost reservation |
| `allow_private_inference` | Permit an operator-configured HTTP local inference server; disabled by default |
| `asset_dir` | Tenant-specific artifact directory, or storage behind enforced ownership records |
| `public_asset_base_url` | Server-controlled public or signed artifact origin |
| `input_cost_per_million`, `output_cost_per_million` | Operator-verified accounting rates; zero is reported as unconfigured |
| `max_output_tokens`, `max_input_chars` | Context and generation limits |
| `max_response_bytes` | Bounded text source and inference response size |
| `request_timeout_seconds` | Finite network timeout |
| `max_research_sources` | Maximum authorized sources per research run |
| `ffmpeg_executable` | Media worker executable; no shell command interpolation |

The provider URL is configuration, **not a parameter accepted from a model or a
public generation request**. Credentials are never represented in the config's
`repr` or returned in errors. HTTP client redirects and environment proxies are
disabled. A missing provider/model produces `IntegrationUnavailable`. There is no
template or mock fallback pretending to be an AI-generated result.

Private inference is a deployment option rather than an entitlement to unlimited
compute. The same credit reservation and workload limits apply.

## Public Python interface

```python
engine = MarketingEngine(config, transport=None, resolver=None)
await engine.audit(url)
await engine.research(sources, query)
engine.rank_opportunities(items, objective)
engine.estimate(task, payload)
await engine.generate(task, payload)
await engine.create_preview(brand)
engine.render_graphic(spec)
await engine.generate_image(spec)
await engine.synthesize_speech(text)
await engine.render_video(spec)
engine.build_page(spec)
```

All outputs are JSON-serializable. `transport` and `resolver` are injection points for
contract/security tests, not client-facing inputs. Errors expose a safe `code` and a
`retryable` flag. Inference transport errors are **not automatically retried** because
the provider may have completed and charged an ambiguous request.

## Evidence-backed research

`audit(url)` retrieves robots policy and one public HTML page. It reports the actual
title, description, headings, language, image-alt presence, canonical link and
structured-data presence. Its score is the percentage of eight observable checks,
not a prediction of ranking, website traffic or sales. Script-only content is not
rendered. The result includes content hash, retrieval time, URL and HTTP status.

`research(sources, query)` scans only registered, authorized sources. Each source is:

```json
{
  "url": "https://customer-approved.example/feed.xml",
  "kind": "rss",
  "authorized": true,
  "permission_basis": "Business-owned public feed"
}
```

RSS, Atom and HTML page content are supported. Missing source permission produces a
source error rather than silently crawling it. Relevance matching, source errors and
coverage limitations accompany results. This is not comprehensive internet search,
social listening access or a source of proprietary keyword-volume metrics.

`rank_opportunities` accepts evidenced research results and produces an explained
ranking based on topic relevance, explicit intent phrases and provenance. Entries
without a source URL, hash and retrieval timestamp are excluded. The score is a
heuristic, not a probability that a person will buy. Outreach still requires the
application's permission checks and recipient consent/rules.

### Network protections

- HTTP(S), ports 80/443, no URL credentials or ambient cookies.
- Block local, private, link-local, reserved, multicast and IPv4-mapped private IPs.
- Validate **all** DNS answers, not just the selected one.
- Connect to the validated IP while preserving the original HTTP Host and TLS SNI.
- Revalidate every redirect with a strict hop limit and timeout.
- Bound advertised and decompressed response size.
- Respect robots exclusions; fail explicitly if policy cannot be safely determined.
- Block scraping of restricted social services; use authorized integrations or exports.
- Reject XML entity/document type declarations in feeds.

## Structured model tasks

| Task | Validated output |
|---|---|
| `strategy`, `optimize_strategy` | Positioning, audience, testable hypotheses, dated calendar, assumptions and risks; advertising budget must equal zero |
| `content`, `article`, `reply` | Title, body, channel, CTA, evidence URLs and review notes |
| `preview` | Business summary, observed findings, up to three posts and seven-day plan |
| `qualify_lead` | Bounded score, rationale, confidence and a constrained next action |
| `video_script` | Bounded scene text, narration and duration |
| `partnership` | Fit score, rationale, collaboration and draft message |
| `review_content` | A separate model check of the exact draft against brand facts and evidence before autonomous publication |

Business pages, brand data and user-supplied source excerpts are explicitly untrusted
context inside the model prompt. Generation has no tools or authority to publish,
send messages, execute code or incur additional actions. Extra output fields,
incomplete outputs, unsupported evidence URLs and schema violations are rejected.
Generation results require review by the application workflow. These measures reduce
prompt injection exposure; they do not make arbitrary model statements factual.

Token usage comes from the provider when available and is explicitly marked as
reported or missing. Dollar cost is an estimate from configured rates, not a payment
record. `estimate` uses the UTF-8 byte length of the complete system/user context,
including the output schema, a 1,024-token protocol allowance, and the configured
maximum output tokens. This deliberately generous bound is not a billing quote.
Generative image and speech usage record images/characters separately and use the
operator's configured unit/character rate.

Managed jobs first reserve money atomically at the tenant level. The engine receives
that job's `max_cost_usd` and reserves a conservative estimate **before every provider
request**. Its cumulative settled estimates plus pending request bounds cannot exceed
the allowance. This also prevents concurrent requests on one engine from reusing the
same allowance. A request that would exceed it raises `BudgetExceeded` with code
`budget_exceeded` without calling the provider. Successful, complete provider usage
replaces the reservation with a token-based estimate. Missing usage or an ambiguous
transport/response failure retains the conservative estimate; the engine never reports
such an estimate as an actual invoice charge. Usage includes `estimated_cost_basis`.
No automatic retry is performed for an unknown provider outcome.

These limits depend on accurate operator-configured prices and a compatible provider
honoring its output limits. A provider reporting usage beyond the request bound causes
an explicit error and records the larger reported estimate for investigation; external
billing cannot be guaranteed by a client-side budget calculation. BYOK does not consume
the platform's monetary allowance, while credit/workload/context limits still apply.

## Deterministic graphics and video

`render_graphic` creates both an editable, escaped SVG and a real RGB PNG or JPEG suitable
for publishing. It accepts title, subtitle, brand, CTA, strict hexadecimal colors
and one of square (1080×1080), portrait (720×1280), landscape (1200×630). Text that
does not fit is rejected instead of silently disappearing off the canvas. It does
not download arbitrary logos, fonts or executable SVG.

`render_video` creates a genuine H.264 MP4 from 1–8 branded scenes, each 2–15 seconds,
with a total of at most 60 seconds. It executes FFmpeg with an argument list and
server-generated manifest paths. A bounded process timeout kills stalled work and
temporary files are cleaned. By default it is a silent slideshow and says so. Set
`narration` with a configured speech model to generate MP3 narration and mux AAC
audio into the video. It is not an avatar, lip-sync or generative-video system.

Image generation is available through a configured compatible model. Returned
base64 bytes must decode to a bounded valid JPEG or PNG. Speech output must be MP3.
No live paid inference test has been performed without authorized provider credentials.

## Hosted acquisition templates

`build_page` supports three safe types:

- Landing page with CTA and optional server-controlled lead form.
- Calculator: ROI arithmetic, staffing markup or customer/revenue budget.
- Self-assessment checklist with 1–10 customer-supplied questions.

Text and attributes are escaped. CTA schemes are restricted. Lead forms submit only
to a local server endpoint and carry the application-supplied token. Calculator
JavaScript is a fixed template: no `eval`, arbitrary formulas, generated code or
untrusted scripts. The output embeds a CSP restricting scripts to the exact hash of
the fixed program. The hosting route must additionally set `frame-ancestors` and
appropriate anti-sniffing headers, and enforce public/private ownership.

The hosting layer owns spam/rate controls, consent records, suppression and data
retention. Creating a form does not authorize sending marketing messages to its
submitter beyond their recorded consent.

## Local verification

```bash
.venv/bin/python -m pytest tests/test_intelligence.py -q
.venv/bin/ruff check growthos/intelligence tests/test_intelligence.py
```

Tests cover safe fetching/redirects, all-address DNS pinning and SNI, robots denial,
source authorization, XML entities, schema/evidence boundaries, redacted provider
errors, real PNG and FFmpeg MP4 generation, hosted-template injection and cost
accounting. Provider HTTP calls are contract fixtures, not live acceptance claims.
FFmpeg and Pillow must be installed for production media workers.

## Durable application integration

`growthos.marketing_jobs.compute_marketing(runtime, job)` takes a tenant-owned snapshot
and performs network/computation work without database mutations. It rechecks ownership,
brand and campaign membership, source permission and standing authorization at execution.
Secrets are decrypted into the engine configuration only. Generated files live under
`asset_dir/{tenant_id}/{job_id}`; returned asset records contain relative storage keys,
hashes and exact file lists rather than server paths.

`persist_marketing(db, job, result)` runs inside the root worker's final transaction.
It rejects paused/cancelled campaigns, withdrawn account authorization, changed campaign
policies/strategy and changed brand versions. The campaign settings/authorization digest
also prevents an old destination privacy/board choice from retaining automatic approval
after the user changes it during generation. Assets, provenance, opportunities,
qualifications and usage settle together. Already-consumed inference estimates survive
finalization rejection even though the assets and publications are not persisted.
It does not send an email or publish a post. Preview generation includes the actual audit
when the website was not previously audited, the exact number of model-generated drafts,
a real graphic and a hosted page; it never fabricates a fixed count of posts.

Campaign cycles research permitted sources, use observed event counts and prior drafts,
rotate selected social accounts, generate adapted content and run a separate model review.
After every four completed cycles, observed campaign events can trigger a strategy
revision; absent observed events, the engine does not invent performance evidence.
Supervised campaigns always leave publication drafts. Autonomous mode requires a current
standing authorization, `require_review:false`, a passing review without issues, and a
still-connected account listed in the campaign policy. It then creates an exact approved
digest and a durable `publish` job. Publication workers perform a fresh permission, credit,
subscription and account check before external execution. A model review is a quality gate,
not proof that model-generated factual claims are correct.

Policy `account_options` stores explicit provider choices under selected account IDs.
Values are bounded strings or booleans from a constrained option allowlist; arbitrary
provider request objects are not accepted. Required choices such as a Pinterest board
or TikTok privacy level are never guessed by the model. Missing choices keep publication
drafts with `requires_input` review metadata. Instagram campaign graphics use JPEG;
TikTok and YouTube campaign media use a genuine template MP4.
