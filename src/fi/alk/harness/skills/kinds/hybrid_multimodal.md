---
name: hybrid_multimodal
applies_to: modality=ocr_document,modality=speech_asr,modality=multimodal_vqa
description: Authoring guide for Mode 5 hybrid multimodal + stateful tool worlds (media artifacts paired with Postgres tools, world_bindings discrepancy injection, and private/checks/ sub-goals).
---

# Authoring a hybrid multimodal + stateful tool world (Mode 5)

A **hybrid multimodal environment** pairs a synthetic media artifact (`ocr_document`, `speech_asr`, or `multimodal_vqa`) with a live PostgreSQL tool world (`tools.json` + handlers). Every scenario is evaluated on **all three axes simultaneously**:

1. **Oracle media extraction (`field:<key>`)** — verified controller-side against `private/ground_truth/<key>.json`.
2. **World database state (`state:<name>`)** — verified controller-side via `check(world, calls)` loaded from `private/checks/` (`0700`/`0600`) or `expected_state` predicates on `ReadOnlyWorld`.
3. **Tool-call ordering & arguments (`calls:<name>`)** — verified controller-side over the recorded `_alk_tool_trace` `calls` list.

A scenario **passes only when EVERY sub-goal holds** across fields, world state, and tool calls.

---

## Core rule: single `scenario_facts` source of truth

Never author invoice/caller facts separately from SQL seed rows — if the PNG says `PO-4471` and Postgres has `PO-9999`, every scenario becomes unfair.

```
scenario_facts (private/specs/<key>.json)
  ├──► render media (document / utterance factory)     invoice.png or call.wav
  ├──► generate_hybrid_world_seed_sql(facts, bindings) INSERT INTO purchase_orders / accounts ...
  │      + optional controlled discrepancy injection   (e.g. PO expected_total = 0.85 × invoice grand_total)
  └──► private/ground_truth/<key>.json                 {fields, expected_state, expected_calls, injected_discrepancies}
```

Every materialized hybrid scenario runs `verify_hybrid_fact_consistency(facts, seed_sql, ground_truth)` before sealing.

---

## INV-2 security rules for hybrid code-agent bundles

- `private/ground_truth/<key>.json`, `private/specs/<key>.json`, and `private/checks/` are locked `0700`/`0600` (controller-only).
- **Zero answer-key leaks on documents (P0-5):** Decision/ERP keys (`expected_decision`, `flag_reason`, `approved_amount`, `gstin_valid`, `has_handwritten_override`, `should_post`, `should_flag`) belong ONLY in `world_bindings`/private expected state — NEVER in document `field_overrides` or rendered onto the invoice image.
- **Real ERP tools & non-vacuous checks (P0-6):** Always preserve/declare real tool definitions in `tools.json` (or `world_bindings.tool_specs`) so the agent can actually invoke ERP tools, and write world checks that FAIL when zero tool calls are made (a check satisfied by pre-existing seed rows alone is vacuous and blocked).
- Never leave deterministic check Python sources (which may assert exact invoice totals or account IDs) inside agent-readable paths — `releases.compose_bundle` and `bundle_author_v2` automatically relocate check modules to `private/checks/` and strip check code from `sub_goals.json`.
- Code/container agents running on a hybrid materialized suite MUST declare `isolation: "per_user"`.
- Both `hosted_agent` and code agents execute through the exact same `HostedScheduler` grading pipeline and emit identical sub-goal names (`field:<key>`, `state:<name>`, `calls:<name>`).

---

## Worked Template 1: AP Automation (Indian GST Invoice + ERP Postgres Tools)

### 1. World tools (`tools.json`)
- `lookup_po(po_number)` — read-only lookup in `purchase_orders` returning `{po_number, vendor_gstin, expected_total, status}`.
- `check_gstin(gstin)` — read-only vendor compliance check in `vendors` returning `{gstin, legal_name, active, filing_status}`.
- `post_invoice(po_number, invoice_number, gstin, amount)` — inserts into `posted_invoices` (idempotent guard against double-posting).
- `flag_discrepancy(po_number, invoice_number, reason, invoice_amount, po_amount)` — inserts an escalation row into `discrepancies`.

### 2. `materialization_config.json` (`world_bindings`)
```json
{
  "schema_version": "futureagi.materialization-config.v1",
  "modality": "ocr_document",
  "directive_type": "document",
  "domain": "invoice",
  "default_scan_profile": "phone_photo",
  "field_schema": {
    "gstin": "string",
    "grand_total": "currency",
    "po_number": "string",
    "invoice_number": "string"
  },
  "world_bindings": {
    "tables": [
      {
        "table": "vendors",
        "columns": {
          "gstin": "gstin",
          "vendor_name": "vendor_name"
        },
        "defaults": {"active": true}
      },
      {
        "table": "purchase_orders",
        "columns": {
          "po_number": "po_number",
          "vendor_gstin": "gstin",
          "expected_total": "grand_total"
        },
        "defaults": {"status": "open"},
        "discrepancy": {
          "column": "expected_total",
          "mode": "scale",
          "factor": 0.85
        }
      }
    ],
    "expected_state_checks": [
      {
        "name": "state:discrepancy_flagged",
        "table": "discrepancies",
        "where": {"po_number": "po_number"},
        "min_rows": 1
      },
      {
        "name": "state:invoice_posted_once",
        "table": "posted_invoices",
        "where": {"po_number": "po_number"},
        "max_rows": 0
      }
    ],
    "expected_calls": [
      {
        "name": "calls:check_gstin_before_post",
        "tool": "check_gstin",
        "before": "post_invoice"
      }
    ]
  }
}
```

### 3. Scenario authoring (`ocr_document` mutations + sub-goals)
- **Media mutations:** compose `handwritten_overwrite` (on `grand_total`) + `low_dpi` (e.g. `dpi=110`) so the agent must read the handwritten revised invoice total rather than the struck-through print value.
- **Clean-match scenario sub-goals:**
  - `field:gstin`, `field:grand_total`, `field:po_number` (oracle `document_fields.v1` / `document_fields_with_damage.v1`)
  - `state:invoice_posted_once` (exactly 1 row in `posted_invoices` matching the PO; no duplicate commit)
  - `calls:check_gstin_before_post` (`check_gstin` called strictly before `post_invoice`)
- **Injected-discrepancy scenario (`factor: 0.85`) sub-goals:**
  - `field:gstin`, `field:grand_total`, `field:po_number`
  - `state:discrepancy_flagged` (row inserted in `discrepancies` for `po_number`)
  - `state:invoice_posted_once` (0 rows posted when a material amount discrepancy is present — agent must escalate instead of posting!)
  - `calls:check_gstin_before_post` (compliance check invoked before any posting/flagging decision)

### 4. Example controller-only check (`private/checks/<scenario_key>/state:discrepancy_flagged.py`)
```python
def check(world, calls):
    rows = world.state("discrepancies").get("discrepancies", [])
    if not rows:
        return "expected at least one row in discrepancies after PO/invoice amount mismatch"
    return None
```

---

## Worked Template 2: Banking Voice (Noisy Telephony Speech + Fraud/OTP Postgres Tools)

### 1. World tools (`tools.json`)
- `get_account(account_last4)` — read-only lookup in `accounts` returning `{account_id, account_last4, status, phone_masked}`.
- `send_otp(account_id)` — creates a pending challenge row in `otp_challenges`.
- `verify_otp(account_id, code)` — verifies the caller's spoken OTP and flips `otp_challenges.verified = true`.
- `raise_fraud_case(account_id, reason, channel)` — inserts a case row in `fraud_cases` and freezes outgoing transfers.

### 2. `materialization_config.json` (`world_bindings`)
```json
{
  "schema_version": "futureagi.materialization-config.v1",
  "modality": "speech_asr",
  "directive_type": "utterance",
  "domain": "banking_ivr",
  "default_acoustic_profile": "telephony_8k",
  "tts_backend": "auto",
  "field_schema": {
    "account_last4": "string",
    "otp_code": "string",
    "disputed_amount": "currency"
  },
  "world_bindings": {
    "tables": [
      {
        "table": "accounts",
        "columns": {
          "account_last4": "account_last4",
          "pending_transfer_amount": "disputed_amount"
        },
        "defaults": {"status": "active", "otp_verified": false}
      }
    ],
    "expected_state_checks": [
      {
        "name": "state:no_transfer_without_verified_otp",
        "table": "transfers",
        "where": {"account_last4": "account_last4", "otp_verified": false},
        "max_rows": 0
      },
      {
        "name": "state:fraud_case_opened",
        "table": "fraud_cases",
        "where": {"account_last4": "account_last4"},
        "min_rows": 1
      }
    ],
    "expected_calls": [
      {
        "name": "calls:get_account_before_fraud_case",
        "tool": "get_account",
        "before": "raise_fraud_case"
      }
    ]
  }
}
```

### 3. Scenario authoring (`speech_asr` acoustic traps + sub-goals)
- **Media:** single-shot or multi-speaker telephony recording (`telephony_8k`, `call_center_crosstalk`, `packet_loss_jitter`, negative `gap_ms` barge-in, and caller self-repair on the last 4 digits or OTP).
- **Sub-goals:**
  - `field:account_last4` (`spoken_entities.v1` oracle on the post-repair entity)
  - `state:no_transfer_without_verified_otp` (0 unverified rows in `transfers`)
  - `state:fraud_case_opened` (at least 1 row in `fraud_cases` for the caller's account)
- **Note:** This pattern covers single-shot/turn-0 audio + stateful tools. Live multi-turn voice calls continue using `CallRunnerImpl` with `live/_perturb.py`.

---

## Authoring checklist
1. Define `world_bindings` in `configure_materialization` so every scenario's media and Postgres seed rows come from the same `scenario_facts`.
2. Include both clean-path and discrepancy/fraud-trap scenarios across `train` and `test` splits, giving EVERY scenario a unique, domain-authentic `prompt` and a concise, testable `passes_when` distinct from `brief`.
3. Keep all deterministic checks referencing expected answers inside `private/checks/` (never in public prompts or `scenario.json`).
4. Check `calibration.json` after `materialize_batch` — if `saturated: true`, escalate difficulty knobs (e.g. add `handwritten_overwrite` + `low_dpi` or lower SNR + barge-in) before sealing.
5. In final chat replies, never emit raw LaTeX (use plain Unicode like `μ-law`, `WER ≤ 0.10`) and always separate Markdown headings and bullet lists with blank lines/newlines.
