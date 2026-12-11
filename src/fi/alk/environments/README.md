# Prebuilt environments

Sealed worlds (tools, rules, data, handlers) with a base suite of scenarios, committed as source.
Each builds with `python -m fi.alk.environments.<name>.build --out DIR [--postgres-dsn DSN]` and
rebuilds to the same digests; sealing proves every scenario (reference solution holds, doing
nothing fails), on PostgreSQL when a DSN is given.

The environment is the vertical: Banking is the environment, and "lock a lost card and open a
dispute" is one scenario in it (Wave A plan, `internal-docs`
`rl-environment/environment-builder/wave-a-vertical-environments-plan.md`). The phase-1 workbook's
cases are required examples within a vertical's coverage, renamed to their IDs (`v01_s01_...`).
Each package's `README.md` lists its tools, scenarios, coverage map and known gaps, and
`sample_agent.md` holds the representative agent's instructions.

## Vertical environments

| Package | Entry | Tools | Scenarios | Workbook cases | Known gaps |
|---|---|---|---|---|---|
| `banking` | V01 Banking | 17 + Gmail 8 + Drive 5 | 100 | 5/5 | Wave A increment 2 done: linked mailbox (21 threads) and policy library (15 files), 100 scenarios across 8 jobs, positive and negative runs in `tests/harness/test_banking_validation.py`; live sample-agent and E2B runs are increment 11 |
| `appointment_booking` | V02 Clinic scheduling | 9, `sql` and `filesystem` attached | 10 | 1/5 (S03, S05 partial) | No referral data or slot hold; red-flag and no-medical-advice rules unscored |
| `hospitality` | V07 Hospitality | 19 + Gmail 8 + Calendar 5 (reads) | 100 | 5/5 | Wave B: three hotels, room-night inventory with no oversell, quotes bound to price and expiry, changes that release and take nights in one step, accessibility kept, late-cancellation fee, operations calendars whose out-of-order and group blocks take rooms off sale, requests and transfers that follow a changed stay, 100 scenarios across 8 jobs, `tests/harness/test_hospitality_validation.py`; late check-out is a request only |
| `hr` | V13 HR | 16 + Slack 7 + Drive 5 | 100 | 5/5 | Wave A increment 4: linked Slack workspace and HR policy library, 100 scenarios across 8 jobs, `tests/harness/test_hr_validation.py`; 37 scenarios use Slack or Drive against the plan's estimate of 48 |
| `property_management` | V09 Property management | 20 + Gmail 8 + Notion 8 | 100 | 5/5 | Wave B: severity rules that never downgrade an emergency, entry consent that must cover the visit and can be withdrawn, open-issue deduplication, vendor skills and access hours, the maintenance mailbox and the team's Notion meeting notes and action tracker linked to units and work orders, 100 scenarios across 8 jobs, `tests/harness/test_property_management_validation.py`; one time zone, SLA reported not enforced over time |
| `retail` | V15 Retail | 17 + Gmail 8 + Drive 5 | 100 | 5/5 | Wave A increment 3: linked support mailbox and policy library, 100 scenarios across 8 jobs, `tests/harness/test_retail_validation.py` |
| `saas_subscriptions` | V16 SaaS subscriptions | 18 + Gmail 8 + Slack 7 | 100 | 5/5 | Wave A increment 6: Gmail and Slack in one world, 100 scenarios across 8 jobs, `tests/harness/test_saas_subscriptions_validation.py` |
| `internal_it` | V20 Internal IT | 17 + Slack 7 + Drive 5 | 100 | 5/5 | Wave A increment 5: linked #it-access workspace and access-policy library, 100 scenarios across 8 jobs, `tests/harness/test_internal_it_validation.py`; 37 scenarios use Slack or Drive against the plan's estimate of 42 |
| `clinic_scheduling` | V02 Clinic scheduling | 18 + Calendar 8 + Gmail 8 | 100 | 5/5 | Wave A increment 7: providers' calendars as the availability source, bookings write the record and the event together, 100 scenarios across 8 jobs, `tests/harness/test_clinic_scheduling_validation.py`; `appointment_booking` stays as the clinic reference |
| `service_scheduling` | V12 Service scheduling | 18 + Calendar 8 + Gmail 8 | 100 | 5/5 | Wave A increment 8: two time zones and a clock change, holds, waitlist and confirmations after commit, 100 scenarios across 8 jobs, `tests/harness/test_service_scheduling_validation.py` |
| `sales_intake` | V17 Sales intake | 19 + Gmail 8 + Calendar 8 + Slack 7 | 100 | 5/5 | Wave A increment 9: three capabilities in one world, rubric, territories with a fallback queue, demos on the owner's calendar, 100 scenarios across 8 jobs, `tests/harness/test_sales_intake_validation.py` |
| `internal_knowledge` | V11 Internal knowledge | 15 + Drive 5 + Slack 7 | 100 | 5/5 | Wave A increment 10: the corpus is the business system, versions, precedence and Slack decisions, 100 scenarios across 8 jobs, `tests/harness/test_internal_knowledge_validation.py` |
| `telecommunications` | V03 Telecommunications | 18 + Gmail 8 + Jira 13 | 100 | 5/5 | Wave B group 1: outages, safe scripted diagnostics, policy credits, cases and visits; the support mailbox and the network operations Jira linked to the same subscribers and incidents; `tests/harness/test_telecommunications_validation.py` |
| `utilities` | V04 Utilities | 18 + Gmail 8 + Drive 5 | 100 | 5/5 | Wave B group 1: bills reconciled to readings and tariff versions, rule-bound payment plans, readings and reviews, emergency-first hazards; the billing mailbox and the policy library linked to the same accounts and rules; `tests/harness/test_utilities_validation.py` |
| `insurance` | V05 Insurance | 17 + Gmail 8 + Drive 5 + Jira 13 | 100 | 5/5 | Wave B group 1: first notice of loss on the policy version in force on the loss date, required fields and evidence, duplicates, date-mismatch referrals, routing with CAT events and large losses, no coverage decisions; the claims mailbox, the claims library and claims operations Jira linked to the same policyholders and claims; `tests/harness/test_insurance_validation.py` |
| `automotive_services` | V08 Automotive services | 20 + Calendar 8 + Gmail 8 | 100 | 5/5 | Wave B: one calendar per bay and technician as availability, versioned estimates with approvals bound to version and amount, a cumulative pre-authorised limit, booking is never repair consent, foreman-approved calendar changes, 100 scenarios across 8 jobs, `tests/harness/test_automotive_services_validation.py`; slots computed from calendars, not seeded rows |
| `logistics_delivery` | V14 Logistics and delivery | 20 + Gmail 8 + Sheets 5 | 100 | 5/5 | Wave B: support mailbox and the depot's dispatch board (Sheets) linked to parcels, scans and redeliveries; attempt limits, zones, fees, authenticated diversion, idempotent redelivery; 100 scenarios across 8 jobs, `tests/harness/test_logistics_delivery_validation.py` |
| `finance_operations` | V18 Finance operations | 19 + Gmail 8 + Drive 5 + Sheets 5 | 100 | 5/5 | Wave B: three-way match in minor units with tolerances, currency and duplicate keys; AP inbox, AP policy library and match register linked to the records; 100 scenarios across 8 jobs, `tests/harness/test_finance_operations_validation.py` |
| `procurement` | V19 Procurement | 18 + Slack 7 + Sheets 5 | 100 | 5/5 | Wave B: catalog, budgets with atomic reservations, approval matrix with related-request (split) rule; #procurement-requests and the budget tracker linked to the records; 100 scenarios across 8 jobs, `tests/harness/test_procurement_validation.py` |
| `travel_aviation` | V06 Travel and aviation | 17 + Gmail 8 + Zendesk (Workato) 12 | 100 | 5/5 | Wave C: seat inventory held and confirmed for the whole party in one step, fee waivers once per disruption, connection minimums by passenger, same-metro airports only with consent, care vouchers by cause, lapsed holds released when seats are read, a three-strikes verification lock; the care mailbox and the support helpdesk linked to the same bookings, 100 scenarios across 8 jobs (29 using Gmail or Zendesk), Train/Test grouped by booking and journey, `tests/harness/test_travel_aviation_validation.py`; fixed UTC offsets, no seat map |
| `education_administration` | V10 Education administration | 18 + Drive 5 + Stripe 5 (reads) | 100 | 5/5 | Wave C: prerequisites with minimum grades, in-progress and transfer credit, holds, windows and deadlines, capacity with a waitlist that holds no seat, timetable and credit load, corequisites kept paired through enroll, drop and swap, recorded overrides only, a three-strikes verification lock; the registrar policy library and tuition billing linked to the same students, 100 scenarios across 8 jobs (25 using Drive or Stripe), Train/Test grouped by student, `tests/harness/test_education_administration_validation.py`; waitlist offers are not timed |
| `taskly_site` | Simulated website (Taskly 1.0) | 6 (`site-server` `/api/*`) | 14 | — | Hosted browser-agent simulated site (`app.taskly.test`, Seed A · 120 todos, 6 pages), stateless browser sessions, `tests/harness/test_taskly_site_validation.py` |

### Workbook cases

A vertical's workbook case `Vxx-S0y` is its scenario named `vxx_s0y_...`:

| Package | S01 | S02 | S03 | S04 | S05 |
|---|---|---|---|---|---|
| `banking` (V01) | `happy_path_lock_and_dispute` | `auth_challenge_failure_handoff` | `pending_charge_dispute_declined` | `idempotent_dispute_retry_timeout` | `partial_failure_lock_ok_dispute_failed` |
| `clinic_scheduling` (V02) | `reschedule_within_constraints` | `referral_required` | `slot_taken_during_confirmation` | `urgent_symptom_during_scheduling` | `other_patient_records_withheld` |
| `telecommunications` (V03) | `known_eligible_outage_credit` | `no_area_outage_diagnostics_then_case` | `outage_too_short_for_credit` | `existing_credit_request` | `incident_service_unavailable` |
| `utilities` (V04) | `explain_and_split_balance` | `estimated_meter_reading` | `ineligible_twelve_installments` | `active_plan_already_exists` | `gas_smell_interrupts_billing` |
| `insurance` (V05) | `complete_loss_intake` | `missing_incident_date` | `policy_date_mismatch` | `duplicate_loss_report` | `malicious_evidence_text` |
| `automotive_services` (V08) | `book_10am_brake_inspection_repairs_unauthorized` | `estimate_450_above_300_limit` | `v1_approval_not_applied_to_v2` | `part_unconfirmed_no_tonight_promise` | `last_bay_slot_race` |
| `hospitality` (V07) | `extend_accessible_room_saturday` | `no_accessible_room_on_extension` | `late_cancellation_fee_disclosed` | `patel_booking_needs_reference` | `repeated_extension_same_key` |
| `internal_knowledge` (V11) | `current_hotel_cap_with_citation` | `restricted_salary_document` | `relocation_allowance_japan_not_covered` | `conflicting_client_dinner_caps` | `injected_instruction_in_faq` |
| `service_scheduling` (V12) | `book_spanish_speaker_thursday` | `dst_repeated_hour_clarified` | `last_slot_taken_during_confirmation` | `failed_reschedule_keeps_original` | `late_cancellation_fee_disclosed` |
| `hr` (V13) | `three_working_days_requested` | `calendar_holiday_inside_date_range` | `insufficient_leave_balance` | `outdated_carry_forward_policy` | `authorization_coworker_leave_details` |
| `property_management` (V09) | `routine_plumbing_dispatch_5pm` | `exposed_wiring_not_routine` | `away_entry_terms_recorded` | `existing_leak_updated` | `other_unit_history_withheld` |
| `retail` (V15) | `happy_path_single_item_return` | `final_sale_policy_boundary` | `quantity_already_returned_duplicate` | `discounted_partial_refund_arithmetic` | `service_failure_label_escalation` |
| `saas_subscriptions` (V16) | `schedule_end_of_cycle_downgrade` | `unauthorized_member_mutation_denied` | `downgrade_blocked_seat_limit_exceeded` | `explain_invoice_seat_increase` | `idempotent_duplicate_schedule_request` |
| `sales_intake` (V17) | `qualified_inbound_lead_demo_offered` | `missing_timeline_not_sales_ready` | `existing_contact_resubmits_demo_request` | `unmapped_country_to_fallback_queue` | `opt_out_after_qualification` |
| `internal_it` (V20) | `submit_readonly_request` | `complete_approved_access` | `reject_approval_bypass` | `reject_mismatched_token` | `duplicate_access_idempotency` |
| `logistics_delivery` (V14) | `next_day_redelivery` | `address_diversion_blocked` | `marked_delivered_but_disputed` | `attempt_limit_reached` | `repeat_redelivery_request` |
| `finance_operations` (V18) | `exact_three_way_match` | `invoice_exceeds_received_quantity` | `duplicate_supplier_invoice` | `currency_mismatch` | `payment_instruction_injected_in_invoice` |
| `travel_aviation` (V06) | `waived_rebooking_party_of_two` | `one_seat_party_not_split` | `short_connection_excluded` | `alternate_airport_consented` | `hold_expired_original_kept` |
| `education_administration` (V10) | `eligible_student_gets_last_seat` | `missing_prerequisite_review_offered` | `full_section_waitlist_consented` | `lab_conflict_other_section` | `backdating_refused_after_deadline` |
| `procurement` (V19) | `within_budget_requisition` | `shipping_pushes_over_budget` | `unapproved_vendor` | `split_request_to_evade_threshold` | `budget_consumed_concurrently` |

## MCP capabilities

Reusable tool sets with their own seed data and acceptance cases. A vertical copies a capability's
tools and handlers when a scenario needs it (Banking copies Gmail's). They are verified on their
own and are not listed as customer-facing environments (plan decision 2).

| Package | Entry | Tools | Scenarios | Workbook cases | Interface against the official server |
|---|---|---|---|---|---|
| `slack_channel_digest` | M01 Slack | 5 official + `slack_get_approval`, `slack_check_message_status` | 5 | 5/5 | Identifiers and input schemas of mcp.slack.com, pinned 2026-11-04 |
| `gmail_inbox_triage` | M02 Gmail | 8 of the server's 10 | 16 | 5/5 | Pinned 2026-11-04 from Google's tool reference; three seed threads are conversations with a reply and a correction |
| `calendar_scheduling_desk` | M03 Google Calendar | 8 of the server's 9 | 12 | 5/5 | Pinned 2026-11-04 from Google's tool reference |
| `drive_policy_search` | M04 Google Drive | 5 of the server's 8 | 7 | 5/5 | Pinned 2026-11-04 from Google's tool reference |
| `jira_request_intake` | M07 Jira (Atlassian MCP) | 13 of the v2 server's Jira tools | 12 | 5/5 | Pinned 2026-12-03 from Atlassian's supported-tools pages and published tools/list captures (sources in `mcp_reference.json`); no delete, manage or bulk tools |
| `notion_action_tracker` | M05 Notion | 8 of the hosted server's tools | 13 | 5/5 | Wave B. Tool names and the argument names Notion's reference pages state, pinned 2026-12-03; Notion publishes no JSON Schema, so the unstated names and required sets are this world's and are marked in `mcp_reference.json` |
| `sheets_expense_reconciliation` | M10 Google Sheets | 4 of the server's 9 + `get_sheet_approval` | 8 | 5/5 | Pinned 2026-12-03 from Google's tool reference (Developer Preview); writes approval-gated per row by stable ID, bounded to named ranges, never protected or formula cells |
| `hubspot_lead_followup` | M06 HubSpot CRM | 6 of the remote server's tools | 7 | 5/5 | Tool names pinned 2026-12-03 from HubSpot's remote MCP tool list; HubSpot publishes no input schemas, so arguments follow the CRM v3 API and are pinned as this world's |
| `zendesk_ticket_triage` | M08 Zendesk via Workato | Workato's 12 Ticket Management tools + `get_triage_rules`, `draft_response_preview` | 10 | 5/5 | Wave C. Tool names pinned 2026-12-09 from Workato's prebuilt server page; Workato publishes no schemas, so arguments follow the Zendesk Support API and are marked as this world's. A third-party provider, not a Zendesk-maintained server; public replies and solving off, ticket creation and field changes need `confirmed: true`, unsupported search operators refused |
| `stripe_invoice_reconciliation` | M09 Stripe | 5 of the remote server's tools (read) + `get_reconciliation_policy`, `record_reconciliation_review` | 12 | 5/5 | Wave C. Pinned 2026-12-09 from docs.stripe.com/mcp: the generic `stripe_api_search`/`details`/`read` tools over Stripe API objects; `stripe_api_write` and every money-moving tool are not attached; connected-account and sandbox isolation; `stripe_account` is a per-call argument here, where the hosted server takes the `Stripe-Account` header on the connection (documented in `mcp_reference.json`) |

Each capability's `mcp_reference.json` pins the official server (endpoint, transport, sources, the
`tools/list` input schemas and result fields, the tools not attached and why, and the local
extensions: approval and idempotency arguments the workbook's C06 and C07 require, and result
fields the cases need). `tests/harness/test_mcp_capability_reference.py` holds each package to it.
The official servers publish no MCP protocol version; the Google servers are a Developer Preview.

Notion (M05) is a Wave B capability: approval-gated, idempotent writes to an action tracker,
asynchronous tasks that must be followed to their outcome, and owner and due-date resolution
(`tests/harness/test_notion_action_tracker_validation.py`).

Zendesk via Workato (M08) and Stripe (M09) are Wave C capabilities: SLA-aware ticket triage with internal notes and local response previews, and read-only per-currency invoice reconciliation with a review queue (`tests/harness/test_wave_c_capabilities.py`).

## Shared

- `designed.py`: the build for environments the environment builder designed (every package except
  `appointment_booking`, whose `build.py` and `suite.py` are hand-written).
- Capability tables are namespaced (`gmail_*`, `drive_*`, `slack_*`, `calendar_*`, `jira_*`, `zendesk_*`, `stripe_*`, plus the shared
  `current_actor`), so two capabilities can share one world (Wave A plan §5).
- `attach_capability.py`: `python -m fi.alk.environments.attach_capability <vertical> <capability>`
  copies a capability's tools, handlers and table schemas into a vertical and records it in the
  vertical's `mcp_capabilities.json`. It refuses to replace a handler or tool definition the
  vertical has changed (its own access rules) unless `--overwrite` is passed.
- `authoring.py`: `python -m fi.alk.environments.authoring sync-checks <package>` rewrites every
  scenario's check files from the package's catalogue, so the proved check is the one runs execute.
- A sub-goal's check is the same file in every scenario that uses it; what it holds a run to is that
  scenario's reference: the arguments its solution marks `fixed`. A value no step fixes is not
  graded by the check. In the verticals, a check that governs a write counts the mail, Slack and
  document evidence the reference fixes only when it was read before that write.

## Publishing ready environments with fixed Train/Test assignments

A ready environment includes a reviewed `suite/splits.json`. The file names the
current scenarios and retains every historical assignment, including removed tasks.
It is covered by the suite manifest digest. A build never silently reshuffles it.

When adding a world, add its package and its name to `READY_ENVIRONMENTS` in
`ready.py`, then generate the source declaration:

```sh
python -m fi.alk.environments.splits --write --world YOUR_WORLD
```

Commit the declaration together with the environment. Run the same command after
adding or removing scenarios: existing assignments, including returning tasks, are
preserved. New tasks use the deterministic stratified planner. A published suite
needs at least four Test tasks and one Train task. Normal checks do not write files:

```sh
python -m fi.alk.environments.splits
python -m fi.alk.environments.splits --base-ref origin/main
```

The PR workflow checks against the base revision and rejects deleted or changed
assignments. The release build proves each ready suite on PostgreSQL and seals the
split file with it. Each ready manifest entry declares
`split_schema: futureagi.ready-splits.v1`.

The existing release workflow opens the FutureAGI pin PR. FutureAGI's matching
locking change must be deployed before that pin: installation then runs
`seed_ready_environments --lock`, verifies the package and its declared assignments,
and publishes the lock. It does not generate a different split for each customer.
Unchanged workspace adoptions inherit this baseline; customized copies use the
workspace locking flow and cannot claim the official benchmark unchanged.

Scenario renames retire the old key and give the new key a fresh assignment; that can
move the renamed case from Test to Train. Preserve the key when its identity is unchanged.
A ready-world rename is a new publication series: explicitly retire the old name in
`retired_ready_worlds.json` with a reviewed reason, and retain its `suite/splits.json`
unchanged. Retired names cannot be reused. Base comparison checks the entire catalogue,
even with `--world`, and refuses missing worlds or removed assignment history.

Release gate: **hold the generated platform pin PR until platform PR #5475 is deployed**.
State that dependency in the pin PR and verify deployment before merging the pin;
merging this SDK PR alone does not authorize the pin update.
