# The product is its first customer

The commercial experiment is **$1,000 in collected subscription revenue in 30 days**, with a $29 monthly subscription and no paid advertising. Thirty-five first payments yield $1,015 gross; the operating target is 40 payments/$1,160 to allow some refunds. This is a target, not achieved revenue or a guarantee.

## Bootstrap through the same service

1. Migrate, create an operator-owned workspace, and use `grant-internal-plan --tenant <id> --days 30` to give that workspace internal entitlements. This creates **no payment**. Internal accounts are excluded from the subscriber revenue report.
2. Supply configured AI/publishing credentials and real business facts; connect authorized social accounts. Other clients use exactly the same `connect_account`/`sync_accounts` operations.
3. Set `GROWTHOS_API_TOKEN` to a scoped workspace key. Run `growthos self-campaign --website <your real website>`; this creates a supervised draft campaign with the target and prohibited claims recorded in brand memory.
4. Add authorized sources using `create_source`. Create a campaign with actual `account_ids`, `source_ids` and a credit budget. Use `create_strategy` and inspect the job output.
5. Review the proposed policy. `start_campaign` with `authorize:true` records standing permission for the selected scope. Default supervised campaigns create publication drafts requiring exact approval; explicitly autonomous campaigns still run an independent content review and per-platform capability checks.
6. Workers run without an open Steward window. `list_jobs`, `list_posts`, `get_performance`, `get_balance`, and the emergency pause remain available from any authorized client.

## First-month acquisition workload

Concentrate on small service businesses and agencies that can buy without enterprise procurement. Staffing agencies can use the founder's existing recruitment audience, but record it as **inherited**. No assumed reach or conversion rate is recorded as evidence.

| Channel | Planned activated previews | Planned first payments |
|---|---:|---:|
| Existing community, where the owner may legitimately publish | 150 | 15 |
| Source-backed buyer opportunities | 100 | 10 |
| Agencies and complementary businesses | 100 | 10 |
| Public grader, useful tools and organic discovery | 50 | 5 |

These are workload/conversion hypotheses. At 5% conversion, 700 activated previews are needed for 35 customers; at 2%, 1,750. A generated preview is not an activated preview. Record activation only when a genuine prospect uses it.

### Reusable workflows

- **Preview:** `create_brand` → `analyze_brand` → `create_preview` → review evidence and hosted preview → `create_tracking_link` → authorized distribution. Never email an imported list without consent.
- **Social:** campaign cycle → content/review → `schedule_post` → inspect `approval_digest` → `approve_post` → `publish_post` → canonical provider receipt. Mark manual posts separately.
- **Partner:** `research_market` using permitted sources or `discover_partners` among explicitly opted-in businesses → prepare a useful co-marketing proposal. An agent cannot silently share customer lists.
- **Public tools:** `create_marketing_tool` builds a safe calculator or assessment; `create_landing_page` adds a customer-specific offer. Forms create leads; marketing permission requires mailbox confirmation.
- **Conversion:** qualify inbound enquiries → provide useful product evidence → hosted checkout → signature-verified paid invoice. Checkout redirects and test payments do not count as revenue.
- **Learning:** `get_performance` → `optimize_strategy` → review proposed changes. An optimization suggestion does not silently expand the approved destination list, budget or permission scope.

## Evidence and corrective decisions

Record a UTC kickoff and run `growthos revenue-report --since <kickoff-with-offset>`. Its window is at most 30 days and uses signed provider event time, so delayed webhook processing cannot move an old sale into the experiment. It separates overall cash from subscription cash; credit-pack sales do not satisfy the subscription target. Refunds reflect the latest known state of those payments. Current subscriber/MRR figures require matching live, unrefunded paid-period evidence and exclude test/internal accounts. Test payments and signed acquisition cohorts remain separate. Tracking reports are attribution observations, not causal lift.

| Checkpoint | Target | If behind |
|---|---:|---|
| Day 7 | 5 paid businesses | Interview activated prospects and revise the offer/first-use workflow |
| Day 14 | 15 | Concentrate on the best-converting segment and real partnerships |
| Day 21 | 27 | Repair activation drop-offs; reduce low-intent content production |
| Day 30 | 40 | Publish actual paid, refunded, cost and intervention evidence, including failures |

Every human sales conversation, native post, customer onboarding session and inherited-audience placement remains part of the operating record. Human assistance must not be relabeled autonomous acquisition. No fake followers, fabricated testimonials, guaranteed revenue or paid advertisement purchases are part of the experiment.

## Launch dependencies

The repository supplies the executable service, campaign workflows, adapters, tests and reporting. Running the commercial experiment requires hosting, customer-authorized social accounts, active provider/merchant accounts, configured model rates/keys and actual prospects. Provider permissions and business results are not created by passing software tests.
