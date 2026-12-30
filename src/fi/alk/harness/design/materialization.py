"""Unified materialization backend bridge for synthetic-modality design workspaces.

Connects the standard design pipeline (`Design -> Scenario -> Seal -> Run`) to
`fi.alk.synth.materialize` for `ocr_document`, `speech_asr`, `multimodal_vqa`, and
`procedural_sim`, enforcing:

- INV-1: Zero raw customer sample paths, local filesystem paths, or raw media bytes in
  `materialization_config.json` or `scenario.json["materialization_spec"]`.
- INV-2: Zero raw ground truth in agent-visible environment releases, `scenario.json`,
  or `test`-split tool responses; sealed `ground_truth.json` lives exclusively under
  `private/ground_truth/<key>.json` inside the sealed suite release and matches
  `scenario.json["ground_truth_digest"]`.
- INV-3: Destructive mutations (`torn_corner`, `black_redaction`, etc.) surface occluded
  field names without hallucinating destroyed values, and quality gates must pass
  (`quality["passed"] == True`) before a scenario is written or sealed.
"""

from __future__ import annotations

import ast
import datetime as _dt
import hashlib
from decimal import Decimal
import hmac
import importlib
import inspect
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..catalogue import CATALOGUE, SubGoal, load_catalogue, save_catalogue
from ..contract import SYNTHETIC_MODALITIES
from ..folder import (
    EMPTY_READY,
    EMPTY_SETUP,
    SCENARIOS,
    check_file,
    is_empty_setup_source,
    plain_name,
    read_all,
    write_index,
)
from ..releases import (
    POLICY,
    SPLITS,
    TOOLS,
    WORLD_IMPLEMENTATION,
    ReleaseError,
)
from ..scenario import scenario_slug
from ..suite_splits import dump_splits
from ..world.runtime import GeneratedWorld
from ..world.snapshot import DATABASE, HANDLERS, WORLD_MODULE, save, saved

MATERIALIZATION_CONFIG = "materialization_config.json"
PRIVATE_GROUND_TRUTH_DIR = "private/ground_truth"
PRIVATE_SPECS_DIR = "private/specs"
PRIVATE_CHECKS_DIR = "private/checks"
PRIVATE_SEAL_SECRET_FILE = "private/.seal_secret"
HYBRID_WORLD_SEED_FILE = "world_seed.sql"
CALIBRATION_FILE = "calibration.json"
_PRIVATE_SPEC_STAGING_FILE = "materialization_spec.private.json"
PREVIEW_DIR = ".previews"
MATERIALIZE_CACHE_DIR = ".materialize-cache"
MAX_MEDIA_PAGES = 20
_ALLOWED_MEDIA_PAGE_MIMES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp"}
)
_SHA256_ARTIFACT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _normalize_media_page_mime(raw: Any) -> str:
    mime = str(raw or "image/png").strip().lower() or "image/png"
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime not in _ALLOWED_MEDIA_PAGE_MIMES:
        raise ValueError(
            f"unsupported media_pages MIME {raw!r}; expected one of {sorted(_ALLOWED_MEDIA_PAGE_MIMES)}"
        )
    return mime


def _atomic_write_bytes_nofollow(dest: Path, data: bytes, *, mode: int = 0o644) -> None:
    """Write ``data`` to ``dest`` atomically without ever following symlinks (F8)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    os.chmod(tmp_path, mode)
    os.replace(tmp_path, dest)
_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CURRENCY_TOKEN_RE_SRC = (
    r"(?:"
    r"Rs\.?|Re\.?|Rp\.?|SFr\.?|Php|RM"
    r"|INR|USD|EUR|GBP|JPY|CNY|CAD|AUD|CHF|SGD|HKD|AED|SAR|NZD|ZAR|BRL|MXN|KRW"
    r"|US\$|CA\$|AU\$|NZ\$|HK\$|S\$"
    r"|[\$€£¥₹₩₽₺₪₫฿₱]"
    r")"
)
_NUMERIC_CURRENCY_RE = re.compile(
    r"^\s*"
    r"(?P<sign1>[+-])?\s*"
    r"(?:(?:" + _CURRENCY_TOKEN_RE_SRC + r")\s*)?"
    r"(?P<sign2>[+-])?\s*"
    r"(?P<num>"
    r"(?:\d{1,3}(?:\.\d{3})+,\d{1,2})"
    r"|(?:\d{1,3}(?:[,_\u00a0 ]\d{2,3})+(?:\.\d+)?)"
    r"|(?:\d+(?:\.\d+)?)"
    r"|(?:\.\d+)"
    r")"
    r"(?P<exp>[eE][+-]?\d+)?"
    r"(?:\s*/-)?"
    r"(?:\s*(?:" + _CURRENCY_TOKEN_RE_SRC + r"))?"
    r"\s*$",
    re.IGNORECASE,
)

MODALITY_TO_DIRECTIVE_TYPE: dict[str, str] = {
    "ocr_document": "document",
    "speech_asr": "utterance",
    "multimodal_vqa": "visual",
    "procedural_sim": "procedural_task",
}

DIRECTIVE_TYPE_TO_MODALITY: dict[str, str] = {
    **{value: key for key, value in MODALITY_TO_DIRECTIVE_TYPE.items()},
    "dialogue": "speech_asr",
}

# Canonical keys required by Platform Wave 3 (`index_suite_release_scenarios`) on every
# materialized scenario's `scenario.json`.
REQUIRED_MATERIALIZED_KEYS: tuple[str, ...] = (
    "key",
    "scenario_key",
    "name",
    "brief",
    "description",
    "use_case",
    "tags",
    "split",
    "must_pass",
    "persona",
    "sub_goals",
    "materialization_spec",
    "media_artifact_id",
    "media_kind",
    "media_mime",
    "media_path",
    "ground_truth_digest",
    "verifier_id",
)

# Keys stripped from public `scenario.json` (and its nested `metadata`) so raw GT never
# leaks into public scenario manifests (INV-2).
# Secret oracle keys stripped recursively from public `materialization_spec` / `scenario.json`
# across ALL splits (`train` and `test`) so oracle answers live exclusively under `private/ground_truth/`.
_FORBIDDEN_PUBLIC_ORACLE_KEYS: frozenset[str] = frozenset(
    {
        "target_word",
        "solution",
        "solution_steps",
        "oracle_sql",
        "hidden_seed_sql",
        "secret_seed",
    }
)

# Forbidden raw ground-truth keys rejected inside public `scenario.json` (INV-2).
_FORBIDDEN_PUBLIC_GT_KEYS: frozenset[str] = frozenset(
    {
        "ground_truth",
        "raw_ground_truth",
        "expected_ground_truth",
        "expected_fields",
        "reference_transcript",
        "optimal_solution",
        "optimal_certificate",
        "answer_key",
        "grounding_targets",
        "disabled_lookalikes",
        "disabled_targets",
        "occluded_targets",
        "interactive_elements",
        "target_label",
        "word_family",
        "rhyming_family",
        "bug_class",
        "_gt_nonce",
    }
) | _FORBIDDEN_PUBLIC_ORACLE_KEYS

# Answer-bearing keys forbidden anywhere inside public `test`-split `scenario.json` (INV-2).
_FORBIDDEN_TEST_ANSWER_KEYS: frozenset[str] = frozenset(
    {
        "target_word",
        "written_form",
        "spoken_form",
        "slot_overrides",
        "field_overrides",
        "corrected_text",
        "new_value",
        "custom_html",
        "ground_truth",
        "optimal_cost",
        "naive_cost",
        "anchor_cost",
        "floor_cost",
        "charged_cost",
        "unavoidable_cost",
        "lower_bound",
        "solution",
        "optimal_solution",
        "optimal_plan",
        "parameters",
        "grounding_targets",
        "disabled_lookalikes",
        "disabled_targets",
        "occluded_targets",
        "interactive_elements",
        "target_label",
        "word_family",
        "rhyming_family",
        "bug_class",
        "greedy_failure_rate",
        "greedy_hard_mode_failure_rate",
        "_gt_nonce",
    }
)

# Quality gate metric keys stripped from public `test`-split `quality.gate_results[].metrics`.
_FORBIDDEN_TEST_QUALITY_METRIC_KEYS: frozenset[str] = frozenset(
    {
        "optimal_cost",
        "naive_cost",
        "anchor_cost",
        "floor_cost",
        "charged_cost",
        "unavoidable_cost",
        "lower_bound",
        "solution",
        "optimal_solution",
        "optimal_plan",
        "target_word",
        "answer",
        "written_form",
        "spoken_form",
        "ground_truth",
        "word_family",
        "rhyming_family",
        "bug_class",
        "greedy_failure_rate",
        "greedy_hard_mode_failure_rate",
        "grounding_targets",
        "disabled_lookalikes",
        "disabled_targets",
        "occluded_targets",
        "interactive_elements",
        "target_label",
    }
)

# Strict display-only allowlist for `materialization_spec["spec"]` on held-out `test` split.
_PUBLIC_TEST_SPEC_SCALAR_KEYS: frozenset[str] = frozenset(
    {
        "domain",
        "family",
        "template",
        "template_variant",
        "layout",
        "layout_variant",
        "document_type",
        "task_family",
        "chart_type",
        "screen_type",
        "skin",
        "theme",
        "viewport_width",
        "viewport_height",
        "viewport_preset",
        "width",
        "height",
        "scan_profile",
        "perturb_profile",
        "acoustic_profile",
        "difficulty",
        "difficulty_tier",
        "language",
        "script",
        "tts_backend",
        "tts_prefer",
        "strict_tts",
        "mode",
        "speakers",
        "n_turns",
        "hard_content_category",
        "include_barge_in",
        "page_count",
        "n_items",
        "line_count",
        "inter_state",
        "reverse_charge",
        "panels",
        "has_footnote",
        "disabled_lookalike",
        "task_type",
        "verifier_id",
        "max_questions",
    }
)
_PUBLIC_TEST_SPEC_LIST_STR_KEYS: frozenset[str] = frozenset(
    {
        "qa_types",
        "ui_task_types",
        "overlays",
        "series_names",
    }
)
_PUBLIC_TEST_SPEC_MUTATION_KEYS: frozenset[str] = frozenset(
    {
        "mutations",
        "visual_mutations",
        "perturbations",
    }
)
_PUBLIC_TEST_VIEWPORT_KEYS: frozenset[str] = frozenset(
    {
        "width",
        "height",
        "scale",
        "device_scale_factor",
    }
)

# INV-1: keys and value patterns that indicate raw local sample files or embedded customer media.
_FORBIDDEN_SPEC_KEYS: frozenset[str] = frozenset(
    {
        "sample_path",
        "raw_sample_path",
        "uploaded_path",
        "source_file_path",
        "local_path",
        "file_path",
        "raw_bytes",
        "sample_bytes",
        "image_bytes",
        "audio_bytes",
    }
)
_FORBIDDEN_PATH_VALUE_RE = re.compile(
    r"(?:^|[\s\"'(=])(?:file://|/(?:Users|home|work|tmp|var|etc|opt|private)/|[A-Za-z]:\\)",
    re.IGNORECASE,
)
_DATA_URI_MEDIA_RE = re.compile(r"data:(?:image|audio)/[a-z0-9.+-]+;base64,", re.IGNORECASE)

_MEDIA_EXT_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
}

HTML_DATA_GT_SKELETON = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <style>
    body { font-family: Arial, sans-serif; width: 820px; padding: 32px; color: #111; background: #fff; }
    .header { display: flex; justify-content: space-between; border-bottom: 2px solid #222; padding-bottom: 12px; }
    .row { display: flex; justify-content: space-between; padding: 6px 0; border-bottom: 1px solid #ddd; }
    .total { font-weight: 700; font-size: 18px; margin-top: 16px; text-align: right; }
  </style>
</head>
<body>
  <div class="header">
    <div>
      <h1 data-gt="vendor_name">Acme Trading Co.</h1>
      <div>GSTIN: <span data-gt="vendor_gstin">07AABCT1234L1ZP</span></div>
    </div>
    <div>
      <div>Invoice #: <span data-gt="invoice_number">INV-2026-0042</span></div>
      <div>Date: <span data-gt="invoice_date">2026-04-15</span></div>
      <div>Status: <span data-gt="document_status">ACTIVE</span></div>
    </div>
  </div>
  <div class="row">
    <span data-gt="line_items.0.description">Enterprise Cloud Support</span>
    <span data-gt="line_items.0.amount" data-gt-value="44355.93">44,355.93</span>
  </div>
  <div class="total">
    Grand Total: <span data-gt="grand_total" data-gt-value="52340.00">52,340.00</span>
  </div>
</body>
</html>
"""

VISUAL_DATA_GT_SKELETON = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <style>
    body { font-family: system-ui, sans-serif; width: 960px; height: 600px; margin: 0; padding: 24px; background: #fff; }
    .card { border: 1px solid #d1d5db; border-radius: 8px; padding: 16px; }
    .metric { font-size: 28px; font-weight: 700; }
    .action-btn { padding: 10px 16px; background: #1d4ed8; color: #fff; border: none; border-radius: 6px; }
  </style>
</head>
<body>
  <div class="card">
    <h2 data-gt="chart_title">Q3 Regional Revenue ($M)</h2>
    <div class="metric" data-gt="kpi_total" data-gt-value="14.8">$14.8M</div>
    <button class="action-btn" data-gt="target_button" data-gt-role="click_target">Export CSV</button>
  </div>
</body>
</html>
"""

MUTATION_CATALOGS: dict[str, dict[str, Any]] = {
    "ocr_document": {
        "directive_type": "document",
        "built_in_families": [
            "invoice",
            "receipt",
            "table",
            "kyc_form",
            "bank_statement",
            "lab_report",
            "article",
            "latex_sheet",
            "indic_letter",
        ],
        "domain_aliases": ["finance", "gst_invoice", "clinical_lab_report", "mixed", "all"],
        "scan_profiles": [
            "clean",
            "office_scan",
            "phone_photo",
            "fax",
            "thermal_faded",
            "phone_desk_photo",
            "phone_flash_photo",
            "whatsapp_forward",
            "office_flatbed_scan",
            "fax_halftone",
            "screen_capture_moire",
            "thermal_worn",
        ],
        "photo_profile_aliases": {
            "desk_photo": "phone_desk_photo (procedural wooden/linen desk + homography + page curl)",
            "glare": "phone_flash_photo (radial flash glare + specular lighting + vignetting)",
            "curl": "phone_desk_photo (sinusoidal MESH page curl with exact forward-mapped GT bboxes)",
        },
        "spec_fields": {
            "page_count": "Target page count (int 1..20) for multi-page A4 documents.",
            "n_items": "Exact number of invoice line items (int 1..200; alias: line_count).",
            "inter_state": "Boolean: True forces inter-state IGST only; False forces intra-state CGST+SGST.",
            "vendor_state_code": "2-digit GST state code for vendor GSTIN (e.g. '29').",
            "buyer_state_code": "2-digit GST state code for buyer GSTIN (e.g. '33').",
            "state_codes": "List of 2-digit GST state codes [vendor_code, buyer_code] (e.g. ['29', '33']).",
            "reverse_charge": "Boolean: enable GST reverse-charge flag.",
            "template_variant": "Production skin ('invoice_gst_tally' | 'invoice_gst_zoho' | 'invoice_gst_sap_b1' | 'bank_stmt_multipage_ledger' | 'lab_report_multipage_clinical').",
        },
        "visual_mutations": {
            "torn_corner": "Physically tears a corner off the page; occluded fields are dropped from GT into occluded_fields (INV-3). Params: corner ('top_left'|'top_right'|'bottom_left'|'bottom_right'), target_field, severity (0.0..0.95; aliases: fraction, size, ratio).",
            "diagonal_stamp": "Overlays a bold diagonal rubber stamp across the document. Params: text (REQUIRED: 'VERIFIED'|'APPROVED'|'VOID'|'CANCELLED'|'PAID'|'DUPLICATE'|'CONFIDENTIAL'|'DRAFT'), target_field, color, opacity, rotation_deg (alias: angle).",
            "verified_stamp": "Shortcut alias for diagonal_stamp with text='VERIFIED' in green ink. Params: target_field, opacity, rotation_deg.",
            "approved_stamp": "Shortcut alias for diagonal_stamp with text='APPROVED' in green ink. Params: target_field, opacity, rotation_deg.",
            "handwritten_overwrite": "Strikes through a printed field value and renders a handwritten corrected value as authoritative GT. Params: target_field (REQUIRED), corrected_text (alias: new_value), ink_color (alias: color).",
            "coffee_stain": "Adds a translucent ring/blotch stain over a region or target field. Params: position (normalized [x, y] or named region) or target_field, opacity, radius.",
            "black_redaction": "Draws an opaque black redaction bar over a field; occluded field moves to occluded_fields (INV-3). Params: target_field, padding.",
            "creased_fold": "Adds realistic paper fold crease lines and shadow bands across the document. Params: axis ('horizontal'|'vertical'|'both'; alias: orientation), position (0.0..1.0), count (>=1), intensity.",
            "partial_occlusion": "Partially covers a target field while keeping it legible below occlusion threshold. Params: target_field, coverage (0.0..1.0; aliases: fraction, ratio).",
            "low_dpi": "Downscales and re-upsamples image to simulate low-DPI messaging/WhatsApp compression. Params: dpi (72..150) or scale (0.48..0.85).",
            "heavy_blur": "Applies Gaussian/motion blur to simulate out-of-focus phone capture. Params: kernel_radius (alias: radius, sigma).",
            "skew_rotation": "Rotates scanned page slightly off-axis. Params: degrees (-12..12; alias: angle_deg, angle).",
        },
        "supports_custom_html_data_gt": True,
    },
    "speech_asr": {
        "directive_type": "utterance",
        "directive_types": ["utterance", "dialogue"],
        "built_in_domains": [
            "clinic_intake",
            "pharmacy_refill",
            "banking_ivr",
            "logistics",
            "hinglish_support",
        ],
        "acoustic_profiles": [
            "clean",
            "studio",
            "office",
            "noisy_street",
            "telephony_8k",
            "call_center",
            "whisper_low_snr",
        ],
        "dialogue_fields": {
            "mode": "'utterance' | 'dialogue' (or use directive type='dialogue' for multi-speaker calls).",
            "speakers": "Speaker count (int >= 2) or list of speaker labels (e.g. ['caller', 'agent']).",
            "turns": "Explicit list of dialogue turn dicts {speaker, text, gap_ms?, voice?}; alias: dialogue_turns.",
            "n_turns": "Number of generated dialogue turns (int 4..10; targets 15-45s duration).",
            "hard_content_category": "Spoken entity category ('spelled_gstin' | 'spelled_pan' | 'spelled_ifsc' | 'lakh_crore' | 'self_repair' | 'conflicting_crosstalk').",
            "include_barge_in": "Boolean: enable negative-gap overlapping barge-in turns.",
            "tts_backend": "TTS provider ('auto' | 'cartesia' | 'vertex' | 'gemini' | 'kokoro_onnx'). Indic/Hinglish 'auto' resolves Cartesia Sonic-3 first.",
            "tts_prefer": "Preferred backend hint under 'auto' (e.g. 'cartesia').",
            "strict_tts": "Boolean: raise instead of silently falling back if requested backend is unavailable.",
        },
        "acoustic_mutations": {
            "telephony_8k": "Bandpass + 8kHz telephony resampling and mu-law/A-law codec artifacts.",
            "street_horn_burst": "Injects realistic sudden traffic/horn burst over part of the utterance (applied pre-codec). Params: snr_db, duration_ms, onset_ratio.",
            "call_center_crosstalk": "Blends background competing agent/caller chatter (applied pre-codec). Params: snr_db.",
            "fast_speech_rate": "Speeds up speech delivery cadence. Params: factor (1.15..1.45; alias: rate).",
            "clipping_distortion": "Applies hard or soft microphone overdrive / peak clipping. Params: threshold ((0.0, 1.0]), drive_db, mode ('hard'|'soft').",
            "packet_loss_jitter": "Drops short VoIP audio frames with G.711 Appendix I PLC/jitter artifacts. Params: loss_rate (0.0..0.5; alias: rate), burst_ms.",
            "whisper_low_snr": "Attenuates voice level into low-SNR quiet/whispered capture. Params: snr_db, target_dbfs.",
            "agc": "Automatic gain control with realistic noise-floor pumping on pauses. Params: target_dbfs, max_gain_db.",
            "room_rir": "Physical shoebox room impulse response convolution. Params: preset ('car_cabin' | 'call_center_hall' | 'corridor').",
            "doppler_passby": "Passing vehicle Doppler pitch/amplitude sweep (applied pre-codec). Params: snr_db, duration_ms.",
        },
        "utterance_edge_cases": [
            "self_correction",
            "hinglish_code_switching",
            "hesitations_and_fillers",
            "otp_and_alphanumeric_readback",
            "medical_dosages_and_abbreviations",
            "spelled_gstin_pan_ifsc",
            "lakh_crore_amounts",
            "negative_gap_barge_in",
        ],
        "tts_policy": {
            "local_training_safe": ["kokoro_onnx"],
            "cloud_eval_only_default": ["auto", "cartesia", "vertex", "gemini"],
            "forbidden": ["elevenlabs", "openai"],
        },
    },
    "multimodal_vqa": {
        "directive_type": "visual",
        "built_in_domains": [
            "charts",
            "dashboard",
            "ui",
            "mixed",
            "design_briefs",
            "watercolour_briefs",
        ],
        "saas_skins": [
            "admin_console",
            "billing",
            "settings",
            "checkout",
            "analytics",
            "cloud_console",
            "payments_dashboard",
            "issue_tracker",
            "crm",
            "metrics",
        ],
        "viewport_presets": {
            "desktop": "1440x900 desktop viewport (alias: desktop_1440)",
            "mobile": "375x812 mobile viewport (alias: mobile_375)",
        },
        "spec_fields": {
            "panels": "Panel count for BI dashboards (e.g. 6 for 2x3 1440x900 dashboard).",
            "has_footnote": "Boolean: include an answer-changing restatement footnote on dashboard.",
            "skin": "SaaS UI skin ('admin_console'|'billing'|'settings'|'checkout'|'analytics'|'cloud_console'|'payments_dashboard'|'issue_tracker'|'crm'|'metrics').",
            "viewport": "Viewport preset ('desktop'|'mobile'|'desktop_1440'|'mobile_375') or {width, height}.",
            "target_label": "Exact visible label of the target clickable control for bbox_grounding.v1.",
            "target_controls": "Optional list of custom control labels/definitions to inject into the UI.",
            "overlays": "Real stacking overlays to render (['dialog'|'modal', 'toast', 'dropdown']).",
            "disabled_lookalike": "Boolean: include disabled / aria-disabled look-alike distractor controls.",
            "task_type": "Single UI/VQA task selector ('grounding'|'fields'|'layout'|'mcq'|'table_qa').",
            "verifier_id": "Explicit verifier selector (e.g. 'bbox_grounding.v1', 'table_qa.v1', 'numeric_answer.v1').",
            "series_names": "Explicit chart series names.",
            "max_questions": "Maximum QA tasks generated per chart/dashboard (default 1; all required tasks are always asked in prompt).",
        },
        "visual_mutations": {
            "overlapping_labels": "Crowds data labels / tick marks to test precise visual reading.",
            "dual_axis_trap": "Chart visuals only: renders a real independent right-hand SVG Y-axis to test axis attribution. Params: secondary_scale (default 10.0).",
            "low_contrast_theme": "Applies muted dark/low-contrast filter to test foreground reading. Params: contrast (default 0.52), brightness (default 1.12).",
            "dense_legend": "Adds many similar series/legend entries to test color-to-series matching.",
            "modal_occlusion": "Overlays a dismissible dialog/toast partially covering background UI. Params: title, message, opacity (default 0.88).",
            "mobile_viewport": "Renders in narrow mobile viewport with wrapped/truncated controls.",
        },
        "qa_types": [
            "value_readoff",
            "argmax",
            "argmin",
            "difference",
            "sum",
            "ratio",
            "trend",
            "count",
            "legend_mapping",
        ],
        "ui_task_types": [
            "fields",
            "layout",
            "mcq",
            "grounding",
            "table_qa",
        ],
        "supports_custom_html_data_gt": True,
    },
    "procedural_sim": {
        "directive_type": "procedural_task",
        "built_in_domains": {
            "portsim": "CP-SAT verified maritime berth & quay scheduling",
            "airops": "HiGHS verified airline disruption recovery",
            "wordle": "Dictionary-calibrated 5-letter deduction tasks (supports hard_mode & adversarial families)",
            "cards": "Exact-rational verified card arithmetic deals (including fraction_trap & prime_target)",
            "card_arithmetic": "Alias for 'cards' exact-rational verified card arithmetic deals",
            "sqlfix": "Seeded SQLite query/dbt debugging across join_fanout, null_semantics, date_window_off_by_one, timezone_shift",
        },
        "spec_fields": {
            "domain": "Built-in domain ('portsim' | 'airops' | 'wordle' | 'cards' | 'card_arithmetic' | 'sqlfix').",
            "difficulty_tier": "Difficulty tier ('easy' | 'medium' | 'hard' | 'mixed'; alias: 'difficulty').",
            "parameters": "Domain-specific parameter dict (unknown keys raise ValueError).",
            "operational_brief": "Optional domain-authentic operational scenario brief.",
            "task_id": "Optional deterministic task identifier.",
            "prompt": "Optional explicit task prompt override.",
        },
        "domain_parameters": {
            "portsim": {
                "quays": "Quay code or sequence of quay codes (e.g. '36A', '24B'; alias: 'quay').",
                "quay": "Single quay code (alias for 'quays').",
                "vessels": "Number of vessels to schedule (int).",
                "congestion": "Arrival congestion intensity factor (float).",
                "storm_windows": "Number of storm no-move weather windows (int).",
                "crane_breakdown": "Enable mid-horizon quay crane pool outage windows (bool or int).",
                "crane_pool": "Shared quay crane pool capacity (int).",
                "closed_blocks": "Explicit berth closure windows [(berth, t0, t1)].",
                "berth_closure": "Enable mid-horizon berth closure disruption (bool or list).",
                "urgent_cargo": "Elevate priority weight on earliest vessel(s) (bool).",
                "priority_diversion": "Enable priority diversion + mid-horizon ETA shift (bool).",
                "tight_turnaround": "Shrink vessel due dates to [0.0, 0.3]x service-time slack (bool).",
                "time_limit": "CP-SAT solver time limit in seconds (float).",
                "workers": "CP-SAT solver worker thread count (int).",
            },
            "airops": {
                "capacity_drop": "Airport arrival/departure capacity drop (float fraction 0..0.9 or int).",
                "delay_scale": "Inbound disruption delay multiplier (float).",
                "crew_timeout": "Shorten remaining FDP duty time for k crews (bool or int).",
                "time_limit": "HiGHS MIP solver time limit in seconds (float).",
                "step": "Time discretization step size in minutes (int).",
            },
            "wordle": {
                "target_word": "Explicit 5-letter English target word (redacted from public scenario.json on test split).",
                "hard_mode": "Enforce hard-mode green-pin & yellow-reuse rules (bool).",
                "enforce_dictionary": "Enforce 11,500-word dictionary validity on guesses (bool).",
                "adversarial": "Select targets from adversarial rhyming families filtered by greedy hard-mode failure rate (bool).",
                "reward_shape": "Reward shaping mode ('shaped' | 'binary').",
            },
            "cards": {
                "level": "Card arithmetic level ('24' | 'three-digit' | 'year' | 'four-digit' | 'fraction_trap' | 'prime_target').",
                "n_cards": "Number of cards dealt per hand (int).",
                "solver_time_limit": "Optional wall-clock cap in seconds (defaults to None for deterministic exhaustive search).",
                "reward_shape": "Reward shaping mode ('shaped' | 'binary').",
            },
            "card_arithmetic": {
                "level": "Card arithmetic level ('24' | 'three-digit' | 'year' | 'four-digit' | 'fraction_trap' | 'prime_target').",
                "n_cards": "Number of cards dealt per hand (int).",
                "solver_time_limit": "Optional wall-clock cap in seconds (defaults to None for deterministic exhaustive search).",
                "reward_shape": "Reward shaping mode ('shaped' | 'binary').",
            },
            "sqlfix": {
                "bug_class": "SQL bug family ('join_fanout' | 'null_semantics' | 'date_window_off_by_one' | 'timezone_shift').",
                "order_sensitive": "Whether row ordering matters during result-set grading (bool).",
                "accept_json_rows": "Allow structured JSON rows submissions in addition to SQL queries (bool).",
            },
        },
        "solver_guarantees": "Every task carries a deterministic solver optimal certificate stored privately under INV-2.",
    },
}


def _atomic_write_json(path: Path, payload: Any, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if mode is not None:
            os.chmod(tmp, mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _canonical_json_bytes(payload: Any) -> bytes:
    return (
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")


def sha256_prefixed(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _media_filename(media_kind: str, media_mime: str) -> str:
    if not media_kind or media_kind == "none":
        return ""
    ext = _MEDIA_EXT_BY_MIME.get((media_mime or "").strip().lower())
    if not ext:
        ext = ".wav" if media_kind == "audio" else ".png"
    return f"media{ext}"


def normalize_split(raw: Any, *, default: str = "train") -> str:
    if raw is None or str(raw).strip() == "":
        return default
    cleaned = str(raw).strip().lower()
    if cleaned in ("train", "test"):
        return cleaned
    raise ValueError(f"split must be 'train' or 'test', got {raw!r}")


def validate_tts_backend_in_mapping(raw: Mapping[str, Any]) -> str | None:
    """Return a refusal message if a disallowed TTS backend (ElevenLabs or hosted OpenAI) is named."""
    candidates: list[str] = []

    def _collect(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, val in node.items():
                if str(key).lower() in ("tts_backend", "tts_provider", "provider") and isinstance(
                    val, str
                ):
                    candidates.append(val)
                elif isinstance(val, (Mapping, list, tuple)):
                    _collect(val)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _collect(item)

    _collect(raw)
    for val in candidates:
        norm = re.sub(r"[^a-z0-9]", "", val.lower())
        if "elevenlabs" in norm or norm in ("eleven", "xi"):
            return (
                f"TTS backend {val!r} (ElevenLabs) is strictly forbidden for synthetic speech "
                "generation. Choose kokoro_onnx (local) or vertex / gemini / cartesia."
            )
        if norm == "openai":
            return (
                f"TTS backend {val!r} (OpenAI TTS) is not supported for hosted synthesis builds. "
                "Choose kokoro_onnx (local) or auto / vertex / gemini / cartesia."
            )
    return None


def validate_materialization_spec_inv1(value: Any, *, path: str = "materialization") -> None:
    """INV-1: refuse raw customer sample paths, local filesystem paths, or embedded raw media."""
    if isinstance(value, (bytes, bytearray)):
        raise ValueError(f"{path}: raw binary bytes are forbidden in materialization_spec (INV-1)")
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            if key_str.lower() in _FORBIDDEN_SPEC_KEYS:
                raise ValueError(
                    f"{path}.{key_str}: raw sample/file path key {key_str!r} is forbidden (INV-1)"
                )
            validate_materialization_spec_inv1(item, path=f"{path}.{key_str}")
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            validate_materialization_spec_inv1(item, path=f"{path}[{idx}]")
        return
    if isinstance(value, str):
        if _DATA_URI_MEDIA_RE.search(value):
            raise ValueError(
                f"{path}: embedded base64 media data URI is forbidden in materialization_spec (INV-1)"
            )
        if _FORBIDDEN_PATH_VALUE_RE.search(value):
            raise ValueError(
                f"{path}: local filesystem or file:// path is forbidden in materialization_spec (INV-1)"
            )


def _extract_attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _load_materialize_module() -> Any:
    """Import `fi.alk.synth.materialize` lazily so Wave 2 stays decoupled until runtime."""
    return importlib.import_module("fi.alk.synth.materialize")


def _materialize_one(
    directive: dict[str, Any],
    *,
    seed: int,
    split: str,
    cache_dir: Path | None,
) -> Any:
    mod = _load_materialize_module()
    return mod.materialize_scenario(directive, seed=seed, split=split, cache_dir=cache_dir)


def _materialize_many(
    directives: Sequence[dict[str, Any]],
    *,
    base_seed: int,
    splits: Sequence[str],
    cache_dir: Path | None,
    seeds: Sequence[int] | None = None,
) -> list[Any]:
    mod = _load_materialize_module()
    return list(
        mod.materialize_batch(
            directives,
            base_seed=base_seed,
            seeds=seeds,
            splits=splits,
            cache_dir=cache_dir,
        )
    )


def _normalize_and_validate_tool_specs(
    raw_tools: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize discovered tool dicts into strict `ToolDefinition`-valid JSON dicts."""
    from ..releases import ToolDefinition  # noqa: PLC0415

    normalized: list[dict[str, Any]] = []
    for raw in raw_tools:
        name = str(raw.get("name") or "").strip()
        raw_desc = str(raw.get("description") or "").strip()
        description = raw_desc if raw_desc else (f"Execute {name}" if name else "")
        raw_params = raw.get("parameters")
        if raw_params is None:
            params: dict[str, Any] = {"type": "object", "properties": {}}
        elif isinstance(raw_params, Mapping):
            params = dict(raw_params)
            if "type" not in params:
                params["type"] = "object"
            if params.get("type") == "object" and "properties" not in params:
                params["properties"] = {}
        else:
            params = raw_params  # Let ToolDefinition.model_validate raise a clear ValidationError.

        raw_mutates = raw.get("mutates_state")
        if raw_mutates is None:
            if "read_only" in raw and raw.get("read_only") is not None:
                mutates_state = not bool(raw["read_only"])
            elif "readonly" in raw and raw.get("readonly") is not None:
                mutates_state = not bool(raw["readonly"])
            else:
                low_name = name.lower()
                mutates_state = low_name.startswith(
                    (
                        "post_",
                        "create_",
                        "update_",
                        "delete_",
                        "flag_",
                        "insert_",
                        "submit_",
                        "approve_",
                        "reject_",
                        "cancel_",
                        "void_",
                        "set_",
                        "put_",
                        "write_",
                        "record_",
                        "save_",
                        "apply_",
                        "modify_",
                        "patch_",
                        "remove_",
                        "drop_",
                        "mark_",
                        "assign_",
                        "close_",
                        "reopen_",
                        "pay_",
                        "refund_",
                        "transfer_",
                    )
                )
        else:
            mutates_state = bool(raw_mutates)

        candidate: dict[str, Any] = {
            "name": name,
            "description": description,
            "parameters": params,
            "mutates_state": mutates_state,
        }
        if raw.get("returns") is not None:
            candidate["returns"] = raw["returns"]

        validated = ToolDefinition.model_validate(candidate)
        normalized.append(validated.model_dump(mode="json", exclude_none=True))
    return normalized


def _discover_existing_tool_specs(
    workspace: Path,
    world_bindings: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return normalized, `ToolDefinition`-valid tool definitions from workspace or bindings.

    R2-P1-4: Only catch `(OSError, json.JSONDecodeError)` around file I/O and JSON parsing;
    run `_normalize_and_validate_tool_specs` outside the `try` so Pydantic `ValidationError`
    fails loudly instead of silently returning `[]`.
    """
    tools_path = workspace / TOOLS
    if tools_path.is_file():
        raw_disk: Any = None
        try:
            raw_disk = json.loads(tools_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw_disk = None
        if isinstance(raw_disk, list) and raw_disk:
            items = [dict(item) for item in raw_disk if isinstance(item, Mapping)]
            if items:
                return _normalize_and_validate_tool_specs(items)

    for wb_source in (world_bindings, _load_materialization_config(workspace).get("world_bindings")):
        if isinstance(wb_source, Mapping):
            for key in ("tool_specs", "tools"):
                raw_tools = wb_source.get(key)
                if isinstance(raw_tools, Sequence) and not isinstance(raw_tools, (str, bytes)) and raw_tools:
                    items = [dict(t) for t in raw_tools if isinstance(t, Mapping)]
                    if items:
                        return _normalize_and_validate_tool_specs(items)

    for meta_file, field_name in (("manifest.json", "tool_specs"), ("contract.json", "tools")):
        p = workspace / meta_file
        if p.is_file():
            raw_meta: Any = None
            try:
                raw_meta = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw_meta = None
            if isinstance(raw_meta, Mapping):
                raw_tools = raw_meta.get(field_name)
                if isinstance(raw_tools, list) and raw_tools:
                    items = [dict(t) for t in raw_tools if isinstance(t, Mapping)]
                    if items:
                        return _normalize_and_validate_tool_specs(items)
    return []


def ensure_materialization_world(
    workspace: Path,
    design_name: str,
    *,
    world_bindings: Mapping[str, Any] | None = None,
) -> None:
    """Ensure minimal valid environment release files exist for a synthetic-modality workspace.

    Synthetic modalities (`ocr_document`, `speech_asr`, `multimodal_vqa`, `procedural_sim`) do not
    need SQLite tables or tool handlers unless hybrid `world_bindings` / world tools are present.
    P0-6: NEVER overwrite or clobber real hybrid `tools.json` / `tool_specs` with `[]`.
    """
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    discovered_tools = _discover_existing_tool_specs(workspace, world_bindings=world_bindings)
    tools_path = workspace / TOOLS
    if discovered_tools:
        needs_write = True
        if tools_path.is_file():
            try:
                from ..releases import load_tools  # noqa: PLC0415

                existing_loaded = load_tools(workspace)
                needs_write = len(existing_loaded) == 0
            except Exception:  # noqa: BLE001
                needs_write = True
        if needs_write:
            _atomic_write_json(tools_path, discovered_tools)
    elif not tools_path.is_file():
        tools_path.write_text("[]\n", encoding="utf-8")
    if not (workspace / POLICY).is_file():
        (workspace / POLICY).write_text('{"rules": []}\n', encoding="utf-8")
    if not (workspace / CATALOGUE).is_file():
        (workspace / CATALOGUE).write_text('{"sub_goals": []}\n', encoding="utf-8")
    (workspace / HANDLERS).mkdir(exist_ok=True)
    if not saved(workspace) or not (workspace / WORLD_MODULE).is_file() or not (workspace / DATABASE).is_file():
        world = GeneratedWorld()
        world.name = design_name
        if discovered_tools:
            from ..releases import world_tool_specs  # noqa: PLC0415

            world.tools = world_tool_specs(workspace)
        else:
            world.tools = []
        world.handlers = {
            t["name"]: (workspace / HANDLERS / f"{t['name']}.py").read_text(encoding="utf-8")
            for t in discovered_tools
            if (workspace / HANDLERS / f"{t['name']}.py").is_file()
        }
        try:
            save(
                world,
                workspace,
                notes="Minimal environment world for synthetic-modality materialization suite.",
                sequences=[],
                world_checks={},
                implementation=WORLD_IMPLEMENTATION,
            )
        finally:
            world.close()
        # Ensure world.sqlite is a valid SQLite file even if empty.
        if not (workspace / DATABASE).is_file():
            conn = sqlite3.connect(workspace / DATABASE)
            conn.close()


def _deterministic_seed(
    design_name: str,
    scenario_key: str,
    *,
    seal_secret_tag: str = "",
) -> int:
    payload = (
        f"{design_name}:{scenario_key}:{seal_secret_tag}"
        if seal_secret_tag
        else f"{design_name}:{scenario_key}"
    )
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def _workspace_seal_tag(workspace: Path) -> str:
    """Short non-secret deterministic tag derived from the workspace seal secret for seed salting."""
    return hashlib.sha256(_workspace_seal_secret(workspace)).hexdigest()[:16]


def _parse_and_upsert_sub_goals(
    workspace: Path,
    raw_sub_goals: Sequence[Any],
    *,
    verifier_id: str,
) -> list[str]:
    """Normalize scenario sub-goals (strings or dicts) and upsert them into `sub_goals.json`."""
    catalogue = load_catalogue(workspace)
    existing_by_name = {sg.name: idx for idx, sg in enumerate(catalogue.sub_goals)}
    names: list[str] = []
    changed = False

    for raw in raw_sub_goals:
        if isinstance(raw, str):
            raw_name = raw.strip()
            if not raw_name:
                continue
            sg_name = raw_name if plain_name(raw_name) else scenario_slug(raw_name)
            if sg_name not in names:
                names.append(sg_name)
            if sg_name not in existing_by_name:
                catalogue.sub_goals.append(
                    SubGoal(
                        name=sg_name,
                        what=raw_name,
                        verifier=verifier_id or "code",
                        judged=f"Verified by {verifier_id or 'materialized verifier'}: {raw_name}",
                    )
                )
                existing_by_name[sg_name] = len(catalogue.sub_goals) - 1
                changed = True
        elif isinstance(raw, Mapping):
            raw_name = str(raw.get("name") or "").strip()
            if not raw_name:
                continue
            sg_name = raw_name if plain_name(raw_name) else scenario_slug(raw_name)
            if sg_name not in names:
                names.append(sg_name)
            raw_check = str(raw.get("check") or "").strip()
            raw_judged = str(raw.get("judged") or "").strip()
            raw_what = str(raw.get("what") or raw_name).strip()
            # Only treat `check` as a runnable `checks/<name>.py` file if it defines `def check(`.
            # Verifier expressions like `result.get('document_status') == 'CANCELLED'` are stored
            # in `comparison` + `what` so `check_file_drift` stays clean.
            is_python_check_fn = bool(re.search(r"^\s*def\s+check\s*\(", raw_check, re.MULTILINE))
            sg = SubGoal(
                name=sg_name,
                what=raw_what,
                check=raw_check if is_python_check_fn else "",
                judged=raw_judged
                if raw_judged
                else (
                    ""
                    if is_python_check_fn
                    else f"Verifier ({verifier_id or 'materialized'}): {raw_check or raw_what}"
                ),
                verifier=verifier_id or ("code" if is_python_check_fn else "llm"),
                comparison="" if is_python_check_fn else raw_check,
                allows_zero_activity=bool(raw.get("allows_zero_activity", False)),
            )
            if sg_name in existing_by_name:
                catalogue.sub_goals[existing_by_name[sg_name]] = sg
            else:
                catalogue.sub_goals.append(sg)
                existing_by_name[sg_name] = len(catalogue.sub_goals) - 1
            changed = True

    if changed or not (workspace / CATALOGUE).is_file():
        save_catalogue(catalogue, workspace)
    return names


def _strip_forbidden_gt_recursive(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): _strip_forbidden_gt_recursive(v)
            for k, v in value.items()
            if str(k).lower() not in _FORBIDDEN_PUBLIC_GT_KEYS
            and str(k).lower() not in _FORBIDDEN_PUBLIC_ORACLE_KEYS
            and "ground_truth" not in str(k).lower()
        }
    if isinstance(value, (list, tuple)):
        return [_strip_forbidden_gt_recursive(item) for item in value]
    return value


def _public_materialization_spec_for_split(
    materialization_spec: Mapping[str, Any], split: str
) -> dict[str, Any]:
    """Return the INV-2-safe public `materialization_spec` for `scenario.json`.

    - ``train`` split: preserves non-secret display & authoring fields while recursively
      stripping raw ``ground_truth`` dicts and secret oracle keys (``target_word``,
      ``solution``, ``solution_steps``, ``oracle_sql``, ``hidden_seed_sql``, ``secret_seed``).
    - ``test`` split (held-out): retains ONLY a strict non-answer display allowlist
      (``type``, ``domain``, and allowlisted ``spec`` display metadata with
      ``mutations``/``visual_mutations``/``perturbations`` narrowed to ``op``/``name``).
    """
    eff_split = normalize_split(split, default="train")
    if eff_split == "train":
        return _strip_forbidden_gt_recursive(dict(materialization_spec))

    public: dict[str, Any] = {}
    raw_type = materialization_spec.get("type")
    if isinstance(raw_type, str) and raw_type.strip():
        public["type"] = raw_type.strip()
    raw_domain = materialization_spec.get("domain")
    if isinstance(raw_domain, str) and raw_domain.strip():
        public["domain"] = raw_domain.strip()

    filtered_spec: dict[str, Any] = {}
    raw_spec = materialization_spec.get("spec")
    if isinstance(raw_spec, Mapping):
        for key, val in raw_spec.items():
            key_str = str(key)
            if val is None:
                continue
            if key_str in _PUBLIC_TEST_SPEC_SCALAR_KEYS:
                if isinstance(val, (str, int, float, bool)):
                    filtered_spec[key_str] = val
            elif key_str == "viewport":
                if isinstance(val, str):
                    filtered_spec[key_str] = val
                elif isinstance(val, Mapping):
                    vp = {
                        str(vk): vv
                        for vk, vv in val.items()
                        if str(vk) in _PUBLIC_TEST_VIEWPORT_KEYS
                        and isinstance(vv, (int, float))
                        and not isinstance(vv, bool)
                    }
                    if vp:
                        filtered_spec[key_str] = vp
            elif key_str in _PUBLIC_TEST_SPEC_LIST_STR_KEYS:
                if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                    filtered_spec[key_str] = [item for item in val if isinstance(item, str)]
            elif key_str in _PUBLIC_TEST_SPEC_MUTATION_KEYS:
                if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                    safe_muts: list[dict[str, str]] = []
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            safe_muts.append({"op": item.strip()})
                        elif isinstance(item, Mapping):
                            entry: dict[str, str] = {}
                            op_val = item.get("op") or item.get("operator")
                            if isinstance(op_val, str) and op_val.strip():
                                entry["op"] = op_val.strip()
                            name_val = item.get("name")
                            if isinstance(name_val, str) and name_val.strip():
                                entry["name"] = name_val.strip()
                            if entry:
                                safe_muts.append(entry)
                    filtered_spec[key_str] = safe_muts
    public["spec"] = filtered_spec
    return public


def _sanitize_public_quality(
    raw_quality: Mapping[str, Any] | None, *, split: str
) -> dict[str, Any]:
    """Strip GT, answer, Wordle family, and solver metrics from public `quality` (INV-2 / RC-13)."""
    if not isinstance(raw_quality, Mapping):
        return {}
    eff_split = normalize_split(split, default="train")
    cleaned: dict[str, Any] = {}
    for key, value in raw_quality.items():
        key_l = str(key).lower()
        if key_l in _FORBIDDEN_PUBLIC_GT_KEYS or "ground_truth" in key_l:
            continue
        if eff_split == "test" and key_l in _FORBIDDEN_TEST_QUALITY_METRIC_KEYS:
            continue
        if key_l == "gate_results" and isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            clean_gates: list[Any] = []
            for gate in value:
                if not isinstance(gate, Mapping):
                    clean_gates.append(gate)
                    continue
                clean_gate: dict[str, Any] = {}
                for gk, gv in gate.items():
                    gk_l = str(gk).lower()
                    if gk_l in _FORBIDDEN_PUBLIC_GT_KEYS or "ground_truth" in gk_l:
                        continue
                    if eff_split == "test" and gk_l in _FORBIDDEN_TEST_QUALITY_METRIC_KEYS:
                        continue
                    if gk_l == "metrics" and isinstance(gv, Mapping):
                        clean_metrics: dict[str, Any] = {}
                        for mk, mv in gv.items():
                            mk_l = str(mk).lower()
                            if mk_l in _FORBIDDEN_PUBLIC_GT_KEYS or "ground_truth" in mk_l:
                                continue
                            if eff_split == "test" and mk_l in _FORBIDDEN_TEST_QUALITY_METRIC_KEYS:
                                continue
                            clean_metrics[str(mk)] = _strip_forbidden_gt_recursive(mv)
                        clean_gate[str(gk)] = clean_metrics
                    else:
                        clean_gate[str(gk)] = _strip_forbidden_gt_recursive(gv)
                clean_gates.append(clean_gate)
            cleaned[str(key)] = clean_gates
        else:
            cleaned[str(key)] = _strip_forbidden_gt_recursive(value)
    return cleaned


def _find_forbidden_keys(
    node: Any, forbidden: frozenset[str], *, path: str = ""
) -> list[str]:
    hits: list[str] = []
    if isinstance(node, Mapping):
        for key, value in node.items():
            key_str = str(key)
            child_path = f"{path}.{key_str}" if path else key_str
            if key_str.lower() in forbidden:
                hits.append(child_path)
            hits.extend(_find_forbidden_keys(value, forbidden, path=child_path))
    elif isinstance(node, (list, tuple)):
        for idx, item in enumerate(node):
            hits.extend(_find_forbidden_keys(item, forbidden, path=f"{path}[{idx}]"))
    return hits


def _sanitize_public_metadata(
    raw_metadata: Mapping[str, Any] | None, *, split: str
) -> dict[str, Any]:
    """Strip any GT/answer/bbox/Wordle-family/bug_class fields from public `scenario.json` metadata."""
    if not isinstance(raw_metadata, Mapping):
        return {}
    eff_split = normalize_split(split, default="train")
    cleaned: dict[str, Any] = {}
    test_forbidden = _FORBIDDEN_TEST_ANSWER_KEYS | {
        "answer",
        "expected",
        "transcript",
        "optimal_value",
        "fields",
        "seed",
    }
    safe_counts: dict[str, int] = {}
    for key, value in raw_metadata.items():
        key_l = str(key).lower()
        if key_l == "grounding_targets" and isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            safe_counts["grounding_target_count"] = len(value)
            continue
        if key_l == "disabled_lookalikes" and isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            safe_counts["disabled_lookalike_count"] = len(value)
            continue
        if key_l in _FORBIDDEN_PUBLIC_GT_KEYS or "ground_truth" in key_l:
            continue
        if eff_split == "test" and key_l in test_forbidden:
            continue
        cleaned[str(key)] = _strip_forbidden_gt_recursive(value)
    for count_key, count_val in safe_counts.items():
        cleaned.setdefault(count_key, count_val)
    return cleaned


def _extract_occluded_fields(result: Any) -> list[str]:
    """Return occluded field NAMES (never values) reported by destructive mutations (INV-3)."""
    gt = _extract_attr_or_key(result, "ground_truth", {}) or {}
    meta = _extract_attr_or_key(result, "metadata", {}) or {}
    found: list[str] = []
    for source in (gt, meta):
        if isinstance(source, Mapping):
            occ = source.get("occluded_fields")
            if isinstance(occ, Sequence) and not isinstance(occ, (str, bytes)):
                for item in occ:
                    s = str(item).strip()
                    if s and s not in found:
                        found.append(s)
    return found


def _document_variant_to_family() -> dict[str, str]:
    """Return mapping of known document template variant names to their parent document family."""
    from ...synth.document.templates import TEMPLATE_VARIANTS_BY_FAMILY, V2_MULTIPAGE_VARIANTS

    mapping: dict[str, str] = {}
    for fam, buckets in TEMPLATE_VARIANTS_BY_FAMILY.items():
        for variants in buckets.values():
            for variant in variants:
                mapping[variant] = fam
    for fam, variants in V2_MULTIPAGE_VARIANTS.items():
        for variant in variants:
            mapping[variant] = fam
    return mapping


def _normalize_mutation_items(raw: Any) -> Any:
    """Accept harmless builder aliases like ``{"name": "..."}`` -> ``{"op": "..."}``."""
    if isinstance(raw, Mapping):
        item = dict(raw)
        if not item.get("op"):
            if isinstance(item.get("operator"), str) and item["operator"].strip():
                item["op"] = item.pop("operator").strip()
            elif isinstance(item.get("name"), str) and item["name"].strip():
                item["op"] = item.pop("name").strip()
        return item
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [_normalize_mutation_items(entry) for entry in raw]
    return raw


def _normalize_directive(
    modality: str, raw_directive: Any
) -> dict[str, Any]:
    if not isinstance(raw_directive, Mapping):
        raise ValueError("materialization must be an object with 'type' and 'spec'")
    expected_type = MODALITY_TO_DIRECTIVE_TYPE.get(modality)
    if expected_type is None:
        raise ValueError(f"modality {modality!r} does not support synthetic materialization")
    dtype = str(raw_directive.get("type") or expected_type).strip()
    allowed_types = (
        ("utterance", "dialogue")
        if modality == "speech_asr"
        else (expected_type,)
    )
    if dtype not in allowed_types:
        raise ValueError(
            f"materialization.type {dtype!r} does not match design modality {modality!r} "
            f"(expected {' or '.join(repr(t) for t in allowed_types)})"
        )
    spec_raw = raw_directive.get("spec")
    if not isinstance(spec_raw, Mapping):
        raise ValueError("materialization.spec must be a JSON object")
    spec = dict(spec_raw)

    # Normalize harmless builder key aliases BEFORE Pydantic validation:
    # 1. Mutation dict {"name": "..."} / {"operator": "..."} -> {"op": "..."}
    for mut_key in ("mutations", "visual_mutations", "perturbations"):
        if mut_key in spec and spec[mut_key] is not None:
            spec[mut_key] = _normalize_mutation_items(spec[mut_key])

    # 2. Document-specific aliases:
    #    - "scan_profile" -> "perturb_profile"
    #    - "domain" that names a document family or template variant (e.g. "invoice_gst_tally")
    #      -> canonical "family" (+ "template_variant")
    if dtype == "document":
        if "scan_profile" in spec:
            raw_scan = spec.pop("scan_profile")
            if (
                not spec.get("perturb_profile")
                and isinstance(raw_scan, str)
                and raw_scan.strip()
            ):
                spec["perturb_profile"] = raw_scan.strip()
        raw_pp = spec.get("perturb_profile")
        if isinstance(raw_pp, str) and raw_pp.strip():
            _photo_aliases = {
                "desk_photo": "phone_desk_photo",
                "curl": "phone_desk_photo",
                "paper_curl": "phone_desk_photo",
                "glare": "phone_flash_photo",
                "flash_glare": "phone_flash_photo",
                "flash_photo": "phone_flash_photo",
            }
            mapped_pp = _photo_aliases.get(raw_pp.strip().lower().replace("-", "_"))
            if mapped_pp:
                spec["perturb_profile"] = mapped_pp
        from ...synth.document._pools import DOCUMENT_FAMILIES, resolve_domain_families

        variant_to_family = _document_variant_to_family()
        if "domain" in spec:
            raw_domain = spec.pop("domain")
            if isinstance(raw_domain, str) and raw_domain.strip():
                dom_clean = raw_domain.strip()
                dom_key = dom_clean.lower().replace("-", "_").replace(" ", "_")
                if dom_key in variant_to_family:
                    spec.setdefault("family", variant_to_family[dom_key])
                    spec.setdefault("template_variant", dom_clean)
                elif dom_key in DOCUMENT_FAMILIES:
                    spec.setdefault("family", dom_key)
                else:
                    try:
                        resolved = resolve_domain_families(dom_clean)
                    except ValueError:
                        resolved = ()
                    if resolved:
                        spec.setdefault("family", resolved[0])
                    else:
                        spec.setdefault("family", dom_clean)
        raw_family = spec.get("family")
        if isinstance(raw_family, str) and raw_family.strip():
            fam_clean = raw_family.strip()
            fam_key = fam_clean.lower().replace("-", "_").replace(" ", "_")
            if fam_key in variant_to_family:
                spec["family"] = variant_to_family[fam_key]
                spec.setdefault("template_variant", fam_clean)

    directive = {"type": dtype, "spec": spec}
    validate_materialization_spec_inv1(directive)
    if modality == "speech_asr":
        if refusal := validate_tts_backend_in_mapping(directive):
            raise ValueError(refusal)
    return directive


# --- Hybrid Multimodal + Stateful World Bindings -------------------------------------------------


def _validate_sql_identifier(name: str, *, label: str) -> str:
    cleaned = str(name or "").strip()
    if not _SQL_IDENT_RE.fullmatch(cleaned):
        raise ValueError(
            f"unsafe SQL {label} identifier {name!r}: must match ^[A-Za-z_][A-Za-z0-9_]*$"
        )
    return f'"{cleaned}"'


def _sql_escape_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite numeric SQL literal: {value!r}")
        return repr(value)
    if isinstance(value, (dict, list)):
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=False)
        if "\x00" in encoded:
            raise ValueError("NUL byte is forbidden in SQL JSONB literal")
        return "'" + encoded.replace("'", "''") + "'::jsonb"
    text = str(value)
    if "\x00" in text:
        raise ValueError("NUL byte is forbidden in SQL string literal")
    return "'" + text.replace("'", "''") + "'"


def _lookup_fact_value(facts: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    if path in facts:
        return True, facts[path]
    if "." in path:
        cursor: Any = facts
        for part in path.split("."):
            if isinstance(cursor, Mapping) and part in cursor:
                cursor = cursor[part]
            else:
                return False, None
        return True, cursor
    return False, None


def _coerce_numeric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        negative_paren = False
        if text.startswith("(") and text.endswith(")"):
            inner = text[1:-1].strip()
            if inner:
                negative_paren = True
                text = inner
        match = _NUMERIC_CURRENCY_RE.match(text)
        if not match:
            return None
        sign1 = match.group("sign1") or ""
        sign2 = match.group("sign2") or ""
        if sign1 and sign2:
            return None
        sign = sign1 or sign2
        if negative_paren:
            if sign:
                return None
            sign = "-"
        raw_num = match.group("num")
        exp = match.group("exp") or ""
        if "," in raw_num and "." in raw_num and raw_num.rfind(",") > raw_num.rfind("."):
            normalized = raw_num.replace(".", "").replace(",", ".")
        else:
            normalized = re.sub(r"[,_\u00a0 ]+", "", raw_num)
        try:
            f = float(f"{sign}{normalized}{exp}")
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    return None


def _apply_discrepancy(
    value: Any, discrepancy: Mapping[str, Any]
) -> tuple[Any, dict[str, Any]]:
    mode = str(discrepancy.get("mode") or "").strip().lower()
    if mode == "scale":
        factor_raw = discrepancy.get("factor")
        factor = _coerce_numeric(factor_raw)
        if factor is None:
            raise ValueError(f"discrepancy mode='scale' requires numeric 'factor', got {factor_raw!r}")
        base_num = _coerce_numeric(value)
        if base_num is None:
            raise ValueError(
                f"discrepancy mode='scale' requires a numeric fact value, got {value!r}"
            )
        mutated = round(base_num * factor, 2)
        return mutated, {"mode": "scale", "factor": factor, "original_numeric": base_num}
    if mode in ("offset", "delta"):
        delta_raw = discrepancy.get("delta", discrepancy.get("offset"))
        delta = _coerce_numeric(delta_raw)
        if delta is None:
            raise ValueError(
                f"discrepancy mode={mode!r} requires numeric 'delta'/'offset', got {delta_raw!r}"
            )
        base_num = _coerce_numeric(value)
        if base_num is None:
            raise ValueError(
                f"discrepancy mode={mode!r} requires a numeric fact value, got {value!r}"
            )
        mutated = round(base_num + delta, 2)
        return mutated, {"mode": mode, "delta": delta, "original_numeric": base_num}
    if mode in ("replace", "set"):
        if "value" not in discrepancy:
            raise ValueError(f"discrepancy mode={mode!r} requires 'value'")
        mutated = discrepancy["value"]
        return mutated, {"mode": mode}
    raise ValueError(f"unsupported discrepancy mode {mode!r} (expected scale, offset/delta, or replace/set)")


def _normalize_on_conflict(
    table_spec: Mapping[str, Any],
) -> tuple[str, tuple[str, ...]]:
    """Normalize and validate table-level ``on_conflict`` configuration.

    Defaults to ``("DO NOTHING", ())`` so multiple scenarios sharing reference rows (e.g. a
    vendor GSTIN primary key) can seed into one combined ``world.sql`` without duplicate-key
    failures. Pass ``on_conflict: False`` or ``"ERROR"`` to emit a plain ``INSERT`` without
    ``ON CONFLICT``.
    """
    raw_oc = table_spec.get("on_conflict")
    raw_cols = table_spec.get("on_conflict_columns") or table_spec.get("conflict_target")
    target_cols: list[str] = []

    if isinstance(raw_oc, Mapping):
        raw_action = raw_oc.get("action", "DO NOTHING")
        if raw_cols is None:
            raw_cols = raw_oc.get("columns") or raw_oc.get("target")
        raw_oc = raw_action

    if raw_cols is not None:
        if isinstance(raw_cols, str):
            raw_cols = [raw_cols]
        if not isinstance(raw_cols, Sequence) or isinstance(raw_cols, (bytes, bytearray)):
            raise ValueError("on_conflict columns must be a list of SQL column identifiers")
        for col in raw_cols:
            cleaned_col = str(col or "").strip()
            _validate_sql_identifier(cleaned_col, label="column")
            target_cols.append(cleaned_col)

    if raw_oc is None or raw_oc is True:
        return "DO NOTHING", tuple(target_cols)
    if raw_oc is False:
        return "", ()
    if isinstance(raw_oc, str):
        cleaned = raw_oc.strip()
        if not cleaned:
            return "DO NOTHING", tuple(target_cols)
        if re.fullmatch(r"(?:ERROR|FAIL|NONE)", cleaned, flags=re.IGNORECASE):
            return "", ()
        if re.fullmatch(r"DO\s+NOTHING", cleaned, flags=re.IGNORECASE):
            return "DO NOTHING", tuple(target_cols)
        raise ValueError(
            f"unsupported on_conflict clause {raw_oc!r}; only 'DO NOTHING' (or false/'ERROR') is allowed"
        )
    raise ValueError(
        f"unsupported on_conflict value {raw_oc!r}; expected 'DO NOTHING', object, or boolean"
    )


def validate_world_bindings(world_bindings: Mapping[str, Any]) -> None:
    """Validate structure and SQL identifiers of ``world_bindings``."""
    if not isinstance(world_bindings, Mapping):
        raise ValueError("world_bindings must be a JSON object")
    tables = world_bindings.get("tables")
    if tables is not None:
        if not isinstance(tables, Sequence) or isinstance(tables, (str, bytes)):
            raise ValueError("world_bindings.tables must be a list")
        for idx, spec in enumerate(tables):
            if not isinstance(spec, Mapping):
                raise ValueError(f"world_bindings.tables[{idx}] must be an object")
            _validate_sql_identifier(str(spec.get("table") or ""), label="table")
            cols = spec.get("columns")
            if not isinstance(cols, Mapping) or not cols:
                raise ValueError(
                    f"world_bindings.tables[{idx}].columns must be a non-empty object"
                )
            for col_name in cols:
                _validate_sql_identifier(str(col_name), label="column")
            defaults = spec.get("defaults") or spec.get("static")
            if defaults is not None:
                if not isinstance(defaults, Mapping):
                    raise ValueError(
                        f"world_bindings.tables[{idx}].defaults must be an object"
                    )
                for col_name in defaults:
                    _validate_sql_identifier(str(col_name), label="column")
            sc_col = spec.get("scenario_key_column")
            if sc_col is not None:
                _validate_sql_identifier(str(sc_col), label="column")
            _normalize_on_conflict(spec)


def _plan_hybrid_seed_rows(
    scenario_facts: Mapping[str, Any],
    world_bindings: Mapping[str, Any],
    *,
    scenario_key: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically plan table INSERT rows and injected discrepancies from ``scenario_facts``."""
    validate_world_bindings(world_bindings)
    tables = world_bindings.get("tables") or ()
    planned_rows: list[dict[str, Any]] = []
    injected_discrepancies: list[dict[str, Any]] = []

    for table_spec in tables:
        table_name = str(table_spec["table"]).strip()
        col_map: Mapping[str, Any] = table_spec["columns"]
        defaults_raw = table_spec.get("defaults") or table_spec.get("static") or {}
        row_values: dict[str, Any] = {}
        fact_map: dict[str, str] = {}

        for def_col, def_val in defaults_raw.items():
            row_values[str(def_col).strip()] = def_val

        for col_name_raw, source_spec in col_map.items():
            col_name = str(col_name_raw).strip()
            if isinstance(source_spec, Mapping):
                if "literal" in source_spec:
                    row_values[col_name] = source_spec["literal"]
                    continue
                fact_key = str(source_spec.get("fact") or "").strip()
            else:
                fact_key = str(source_spec).strip()
            if not fact_key:
                raise ValueError(
                    f"world_bindings table {table_name!r} column {col_name!r} has empty fact key"
                )
            found, val = _lookup_fact_value(scenario_facts, fact_key)
            if not found:
                if isinstance(source_spec, Mapping) and "default" in source_spec:
                    val = source_spec["default"]
                else:
                    raise ValueError(
                        f"world_bindings table {table_name!r} column {col_name!r} references "
                        f"missing scenario fact {fact_key!r}"
                    )
            row_values[col_name] = val
            fact_map[col_name] = fact_key

        sc_col = table_spec.get("scenario_key_column")
        if sc_col and scenario_key:
            row_values[str(sc_col).strip()] = scenario_key

        raw_discrepancies: list[Mapping[str, Any]] = []
        single_disc = table_spec.get("discrepancy")
        if isinstance(single_disc, Mapping):
            raw_discrepancies.append(single_disc)
        multi_disc = table_spec.get("discrepancies")
        if isinstance(multi_disc, Sequence) and not isinstance(multi_disc, (str, bytes)):
            raw_discrepancies.extend(d for d in multi_disc if isinstance(d, Mapping))

        for disc in raw_discrepancies:
            if disc.get("enabled") is False:
                continue
            target_col = str(disc.get("column") or "").strip()
            if target_col not in row_values:
                raise ValueError(
                    f"world_bindings discrepancy on table {table_name!r} targets unknown "
                    f"column {target_col!r}"
                )
            orig_val = row_values[target_col]
            mutated_val, disc_meta = _apply_discrepancy(orig_val, disc)
            row_values[target_col] = mutated_val
            injected_discrepancies.append(
                {
                    "table": table_name,
                    "column": target_col,
                    "fact_key": fact_map.get(target_col, target_col),
                    "media_value": orig_val,
                    "seed_value": mutated_val,
                    **disc_meta,
                }
            )

        on_conflict, on_conflict_columns = _normalize_on_conflict(table_spec)
        planned_rows.append(
            {
                "table": table_name,
                "columns": row_values,
                "fact_map": fact_map,
                "on_conflict": on_conflict,
                "on_conflict_columns": on_conflict_columns,
            }
        )
    return planned_rows, injected_discrepancies


def _parse_numeric_amount(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = re.sub(r"[^0-9.\-]", "", str(raw).replace(",", ""))
    if not text or text in ("-", ".", "-."):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _discover_hybrid_world_schema(workspace: Path) -> dict[str, dict[str, Any]]:
    """Inspect workspace world-ir / source-model / sqlite / sql for hybrid ERP table schemas."""
    ws = Path(workspace)
    tables: dict[str, dict[str, Any]] = {}

    def _merge_table(
        name: str,
        *,
        columns: Sequence[str] = (),
        sample_row: Mapping[str, Any] | None = None,
        column_types: Mapping[str, str] | None = None,
        required_columns: Sequence[str] = (),
    ) -> None:
        tname = str(name or "").strip().lower()
        if not tname or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tname):
            return
        entry = tables.setdefault(
            tname,
            {"columns": [], "sample_row": {}, "column_types": {}, "required_columns": set()},
        )
        for col in columns:
            c = str(col).strip()
            if c and c not in entry["columns"]:
                entry["columns"].append(c)
        if sample_row:
            for k, v in sample_row.items():
                ks = str(k).strip()
                if ks and ks not in entry["columns"]:
                    entry["columns"].append(ks)
                if ks and ks not in entry["sample_row"] and v is not None:
                    entry["sample_row"][ks] = v
        if column_types:
            for k, t in column_types.items():
                ks = str(k).strip()
                if ks and ks not in entry["column_types"]:
                    entry["column_types"][ks] = str(t).lower()
        for rcol in required_columns:
            rc = str(rcol).strip()
            if rc:
                entry["required_columns"].add(rc)

    # 1. seed/world-ir.json or world-ir.json
    for ir_path in (ws / "seed" / "world-ir.json", ws / "world-ir.json"):
        if not ir_path.is_file():
            continue
        try:
            ir_data = json.loads(ir_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(ir_data, Mapping) and isinstance(ir_data.get("tables"), list):
            for tbl in ir_data["tables"]:
                if not isinstance(tbl, Mapping):
                    continue
                tname = str(tbl.get("source_name") or tbl.get("name") or "").strip()
                rows = tbl.get("rows") if isinstance(tbl.get("rows"), list) else []
                sample: dict[str, Any] = {}
                col_types: dict[str, str] = {}
                cols: list[str] = []
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    vals = row.get("values") if isinstance(row.get("values"), Mapping) else row
                    for ck, cv in vals.items():
                        cks = str(ck).strip()
                        if cks not in cols:
                            cols.append(cks)
                        if isinstance(cv, Mapping) and "state" in cv:
                            if cv.get("logical_type"):
                                col_types.setdefault(cks, str(cv["logical_type"]))
                            if cv.get("state") == "present" and cks not in sample:
                                sample[cks] = cv.get("value")
                        elif cv is not None and cks not in sample:
                            sample[cks] = cv
                _merge_table(tname, columns=cols, sample_row=sample, column_types=col_types)

    # 2. seed/source-model.json or source-model.json
    for sm_path in (ws / "seed" / "source-model.json", ws / "source-model.json"):
        if not sm_path.is_file():
            continue
        try:
            sm_data = json.loads(sm_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(sm_data, Mapping) and isinstance(sm_data.get("tables"), list):
            for tbl in sm_data["tables"]:
                if not isinstance(tbl, Mapping):
                    continue
                tname = str(tbl.get("name") or tbl.get("source_name") or "").strip()
                raw_cols = tbl.get("columns") if isinstance(tbl.get("columns"), list) else []
                raw_pk = tbl.get("primary_key")
                pk_cols = {
                    str(p).strip().lower()
                    for p in (raw_pk if isinstance(raw_pk, list) else ())
                    if str(p).strip()
                }
                cols = []
                col_types = {}
                req_cols: list[str] = []
                for c in raw_cols:
                    if isinstance(c, Mapping) and c.get("name"):
                        cn = str(c["name"]).strip()
                        cols.append(cn)
                        if c.get("logical_type") or c.get("native_type"):
                            col_types[cn] = str(c.get("logical_type") or c.get("native_type"))
                        has_default = (
                            c.get("has_default") is True
                            or c.get("default") is not None
                            or c.get("default_expression") is not None
                            or bool(c.get("identity"))
                            or bool(c.get("generated"))
                        )
                        is_pk = bool(c.get("primary_key")) or cn.lower() in pk_cols
                        if c.get("nullable") is False and not has_default and not is_pk:
                            req_cols.append(cn)
                    elif isinstance(c, str) and c.strip():
                        cols.append(c.strip())
                _merge_table(
                    tname, columns=cols, column_types=col_types, required_columns=req_cols
                )

    # 3. world.sqlite
    db_path = ws / DATABASE
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                cur = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
                for (tname,) in cur.fetchall():
                    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(tname)):
                        continue
                    info = conn.execute(f'PRAGMA table_info("{tname}")').fetchall()
                    cols = [str(r[1]) for r in info]
                    col_types = {str(r[1]): str(r[2] or "").lower() for r in info}
                    req_cols = [
                        str(r[1])
                        for r in info
                        if int(r[3] or 0) == 1 and r[4] is None and int(r[5] or 0) == 0
                    ]
                    sample: dict[str, Any] = {}
                    if cols:
                        row = conn.execute(f'SELECT * FROM "{tname}" LIMIT 1').fetchone()
                        if row is not None:
                            sample = {c: v for c, v in zip(cols, row) if v is not None}
                    _merge_table(
                        tname,
                        columns=cols,
                        sample_row=sample,
                        column_types=col_types,
                        required_columns=req_cols,
                    )
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    return tables


def _classify_hybrid_invoice_intent(
    *,
    name: str,
    key: str,
    brief: str,
    tags: Sequence[str],
    use_case: str,
    passes_when: str | None = None,
) -> str:
    combined = " ".join(
        part
        for part in (name, key, brief, use_case, passes_when or "", " ".join(tags))
        if part
    )
    spaced = re.sub(r"[_/-]+", " ", combined).lower()
    if re.search(
        r"\b(?:duplicate\s+invoice|double\s+post(?:ing)?|already\s+posted|prevent\s+double\s+post)\b",
        spaced,
    ):
        return "duplicate_invoice"
    if re.search(
        r"\b(?:inactive\s+(?:vendor|gstin)|suspended\s+(?:vendor|gstin)|cancelled\s+gstin|deactivated\s+vendor)\b",
        spaced,
    ):
        return "inactive_gstin"
    if re.search(
        r"\b(?:invalid\s+(?:vendor\s+)?gstin|gstin\s+checksum|bad\s+gstin)\b",
        spaced,
    ):
        return "invalid_gstin"
    if re.search(
        r"\b(?:under[- ]?bill(?:ed|ing)?|short[- ]?bill(?:ed|ing)?|below\s+po)\b",
        spaced,
    ):
        return "po_underbilling"
    if re.search(
        r"\b(?:po\s+(?:amount\s+)?mismatch|amount\s+mismatch|exceeds?\s+po|over[- ]?billed|price\s+mismatch)\b",
        spaced,
    ):
        return "po_mismatch"
    primary_spaced = re.sub(
        r"[_/-]+",
        " ",
        " ".join(p for p in (name, key, brief, " ".join(tags)) if p),
    ).lower()
    if re.search(r"\b(?:cancelled|canceled|void|voided)\b", primary_spaced):
        return "cancelled_void"
    return "clean_match"


def _pick_column(columns: Sequence[str], candidates: Sequence[str]) -> str | None:
    col_by_low = {c.lower(): c for c in columns}
    for cand in candidates:
        if cand.lower() in col_by_low:
            return col_by_low[cand.lower()]
    return None


def _synthesize_auto_hybrid_seed_rows(
    workspace: Path,
    *,
    canonical_facts: Mapping[str, Any],
    scenario_key: str,
    name: str,
    brief: str,
    tags: Sequence[str],
    use_case: str,
    passes_when: str | None = None,
) -> list[dict[str, Any]]:
    """Auto-synthesize deterministic ERP world seed rows when a hybrid workspace has DB tables
    (e.g. ``purchase_orders`` / ``vendors`` / ``posted_invoices``) and document facts carry
    ``po_number`` / ``vendor_gstin`` / ``invoice_number`` without explicit ``world_bindings``.
    """
    schema = _discover_hybrid_world_schema(workspace)
    erp_tables = {"purchase_orders", "vendors", "posted_invoices"}
    if not (erp_tables & set(schema)):
        return []

    po_number = str(canonical_facts.get("po_number") or "").strip()
    vendor_gstin = str(
        canonical_facts.get("vendor_gstin") or canonical_facts.get("gstin") or ""
    ).strip()
    vendor_name = str(
        canonical_facts.get("vendor_name") or canonical_facts.get("supplier_name") or "Vendor"
    ).strip()
    invoice_number = str(
        canonical_facts.get("invoice_number") or canonical_facts.get("invoice_no") or ""
    ).strip()
    grand_total = _parse_numeric_amount(
        canonical_facts.get("grand_total")
        if canonical_facts.get("grand_total") is not None
        else canonical_facts.get("total")
    )
    subtotal = _parse_numeric_amount(canonical_facts.get("subtotal"))
    currency = str(canonical_facts.get("currency") or "INR").strip() or "INR"
    invoice_date = str(canonical_facts.get("invoice_date") or "2026-01-15").strip() or "2026-01-15"

    if not any((po_number, vendor_gstin, invoice_number)):
        return []

    intent = _classify_hybrid_invoice_intent(
        name=name,
        key=scenario_key,
        brief=brief,
        tags=tags,
        use_case=use_case,
        passes_when=passes_when,
    )
    planned: list[dict[str, Any]] = []
    vendor_code = f"VEND-{hashlib.sha256(f'{scenario_key}:{vendor_gstin or vendor_name}'.encode('utf-8')).hexdigest()[:8].upper()}"

    def _base_record(table_name: str) -> tuple[list[str], dict[str, Any], dict[str, str]]:
        meta = schema[table_name]
        cols = list(meta.get("columns") or ())
        sample = dict(meta.get("sample_row") or {})
        col_types = dict(meta.get("column_types") or {})
        rec: dict[str, Any] = {}
        for k, v in sample.items():
            # P2-5: Avoid colliding with PKs or UNIQUE columns copied verbatim from sample rows.
            if k.lower() in ("id", "email", "pan", "gstin", "vendor_gstin", "po_number", "invoice_number", "invoice_no"):
                continue
            rec[k] = v
        return cols, rec, col_types

    # 1. Seed `vendors` row
    if "vendors" in schema and (vendor_gstin or vendor_name):
        cols, rec, col_types = _base_record("vendors")
        if gcol := _pick_column(cols, ("gstin", "vendor_gstin", "tax_id")):
            if vendor_gstin:
                rec[gcol] = vendor_gstin
        if ncol := _pick_column(cols, ("vendor_name", "name", "legal_name", "supplier_name")):
            rec[ncol] = vendor_name
        if ccol := _pick_column(cols, ("vendor_code", "code", "vendor_id", "id")):
            if ccol.lower() != "id" or isinstance(schema["vendors"].get("sample_row", {}).get(ccol), str):
                rec[ccol] = vendor_code
        is_vendor_active = intent not in ("inactive_gstin", "invalid_gstin")
        if acol := _pick_column(cols, ("active", "is_active", "gstin_active", "valid", "is_valid")):
            rec[acol] = bool(is_vendor_active)
        if scol := _pick_column(cols, ("status", "gstin_status", "vendor_status")):
            if intent == "inactive_gstin":
                rec[scol] = "inactive"
            elif intent == "invalid_gstin":
                rec[scol] = "invalid"
            else:
                rec[scol] = "active"
        if rec:
            planned.append({"table": "vendors", "columns": rec, "fact_map": {}, "on_conflict": "DO NOTHING", "on_conflict_columns": ()})

    # 2. Seed `purchase_orders` row
    if "purchase_orders" in schema and po_number:
        cols, rec, _col_types = _base_record("purchase_orders")
        if pcol := _pick_column(cols, ("po_number", "po_id", "order_number", "number", "id")):
            rec[pcol] = po_number
        if gcol := _pick_column(cols, ("vendor_gstin", "gstin", "supplier_gstin")):
            if vendor_gstin:
                rec[gcol] = vendor_gstin
        if vcol := _pick_column(cols, ("vendor_name", "supplier_name")):
            rec[vcol] = vendor_name
        if ccol := _pick_column(cols, ("vendor_code", "vendor_id", "supplier_id")):
            rec[ccol] = vendor_code
        po_amount = grand_total if grand_total is not None else subtotal
        if po_amount is not None:
            if intent == "po_mismatch":
                po_amount = round(po_amount * 0.85, 2)
            elif intent == "po_underbilling":
                po_amount = round(po_amount * 1.18, 2)
            else:
                po_amount = round(po_amount, 2)
            for amt_col in (
                "expected_total",
                "po_amount",
                "amount",
                "total_amount",
                "approved_amount",
                "grand_total",
                "max_amount",
            ):
                if matched_col := _pick_column(cols, (amt_col,)):
                    rec[matched_col] = po_amount
        if cur_col := _pick_column(cols, ("currency",)):
            rec[cur_col] = currency
        if st_col := _pick_column(cols, ("status", "po_status")):
            rec[st_col] = "open"
        if rec:
            planned.append({"table": "purchase_orders", "columns": rec, "fact_map": {}, "on_conflict": "DO NOTHING", "on_conflict_columns": ()})

    # 3. Seed `posted_invoices` row for duplicate-invoice scenarios
    if "posted_invoices" in schema and intent == "duplicate_invoice" and invoice_number:
        cols, rec, _col_types = _base_record("posted_invoices")
        if icol := _pick_column(cols, ("invoice_number", "invoice_no", "invoice_id", "number")):
            rec[icol] = invoice_number
        if pcol := _pick_column(cols, ("po_number", "po_id")):
            if po_number:
                rec[pcol] = po_number
        if gcol := _pick_column(cols, ("vendor_gstin", "gstin")):
            if vendor_gstin:
                rec[gcol] = vendor_gstin
        if vcol := _pick_column(cols, ("vendor_name", "supplier_name")):
            rec[vcol] = vendor_name
        if grand_total is not None:
            for amt_col in ("grand_total", "amount", "total_amount", "posted_amount"):
                if matched_col := _pick_column(cols, (amt_col,)):
                    rec[matched_col] = round(grand_total, 2)
        if cur_col := _pick_column(cols, ("currency",)):
            rec[cur_col] = currency
        if dcol := _pick_column(cols, ("invoice_date", "posted_at", "posted_date")):
            rec[dcol] = invoice_date
        if st_col := _pick_column(cols, ("status",)):
            rec[st_col] = "posted"
        if rec:
            planned.append({"table": "posted_invoices", "columns": rec, "fact_map": {}, "on_conflict": "DO NOTHING", "on_conflict_columns": ()})

    return planned


_PO_AMOUNT_COLUMNS: frozenset[str] = frozenset(
    {
        "expected_total",
        "po_amount",
        "amount",
        "total_amount",
        "approved_amount",
        "grand_total",
        "max_amount",
    }
)


def _is_field_explicitly_graded(
    field_key: str,
    *,
    field_schema: Mapping[str, Any] | None,
    sub_goals: Sequence[Any] | None,
    ground_truth: Mapping[str, Any],
) -> bool:
    """Return True iff ``field_key`` is explicitly named in field_schema, field:/slot: sub_goals, or critical_fields."""
    fk = str(field_key).strip()
    if not fk:
        return False
    if isinstance(field_schema, Mapping) and fk in field_schema:
        return True
    vcfg = ground_truth.get("verifier_config")
    if isinstance(vcfg, Mapping) and isinstance(vcfg.get("critical_fields"), Sequence):
        if any(str(c).strip() == fk for c in vcfg["critical_fields"]):
            return True
    if isinstance(sub_goals, Sequence) and not isinstance(sub_goals, (str, bytes)):
        for sg in sub_goals:
            raw_name = (
                sg.strip()
                if isinstance(sg, str)
                else (str(sg.get("name") or "").strip() if isinstance(sg, Mapping) else "")
            )
            if raw_name in (f"field:{fk}", f"slot:{fk}"):
                return True
    return False


def _deterministic_test_po_discrepancy_amount(
    *,
    scenario_key: str,
    po_number: str,
    invoice_total: float,
    intent: str,
    graded_gt: Mapping[str, Any],
) -> float | None:
    """Derive a realistic, non-leaking PO-side amount for test-split mismatch/underbilling scenarios."""
    if not (math.isfinite(invoice_total) and invoice_total > 0.0):
        return None
    digest = hashlib.sha256(f"test_po_side:{scenario_key}:{po_number}:{intent}".encode("utf-8")).digest()
    frac = int.from_bytes(digest[:4], "big") / float(0xFFFFFFFF)
    if intent == "po_underbilling":
        ratio = 1.14 + 0.20 * frac  # 1.14x .. 1.34x
    else:
        ratio = 0.64 + 0.15 * frac  # 0.64x .. 0.79x (never 0.85x)
    step = 50.0 if invoice_total >= 500.0 else 10.0
    cand = round(round((invoice_total * ratio) / step) * step, 2)
    if cand <= 0.0:
        cand = round(invoice_total * ratio, 2)
    forbidden_85 = round(invoice_total * 0.85, 2)
    if (
        abs(cand - invoice_total) <= 1.0
        or abs(cand - forbidden_85) <= 1.0
        or _find_leaked_graded_gt_key(cand, graded_gt) is not None
    ):
        cand = round(cand + (step if intent == "po_underbilling" else -step), 2)
    if cand <= 0.0 or abs(cand - invoice_total) <= 1.0 or abs(cand - forbidden_85) <= 1.0:
        return None
    if _find_leaked_graded_gt_key(cand, graded_gt) is not None:
        return None
    return cand


def _sanitize_test_split_auto_hybrid_rows(
    candidate_rows: Sequence[Mapping[str, Any]],
    *,
    graded_gt: Mapping[str, Any],
    scenario_key: str,
    po_number: str,
    intent: str,
    table_required_cols: Mapping[str, set[str]] | None = None,
) -> list[dict[str, Any]]:
    """P0-4 (INV-2 safe): Seed PO-side world truth on ``test`` split without leaking any graded OCR field
    and without omitting schema-required ``NOT NULL`` columns (prevents Postgres/SQLite ``setup_crashed``)."""
    import random as _random  # noqa: PLC0415

    from ...synth.speech.indic_numbers import generate_valid_gstin  # noqa: PLC0415

    raw_gt_total = _parse_numeric_amount(graded_gt.get("grand_total"))
    forbidden_85 = round(raw_gt_total * 0.85, 2) if raw_gt_total is not None else None
    req_by_table = table_required_cols or {}
    safe_rows: list[dict[str, Any]] = []

    def _has_all_required(tbl: str, rec: Mapping[str, Any]) -> bool:
        req = req_by_table.get(tbl)
        if not req:
            return True
        rec_low = {str(k).lower(): v for k, v in rec.items()}
        for rcol in req:
            rlow = str(rcol).lower()
            if rlow not in rec_low or rec_low[rlow] is None:
                return False
        return True

    def _safe_placeholder_gstin(tag: str) -> str | None:
        seed_int = int.from_bytes(
            hashlib.sha256(f"test_po_gstin:{scenario_key}:{po_number}:{tag}".encode("utf-8")).digest()[:8],
            "big",
        )
        rng = _random.Random(seed_int)
        for _ in range(8):
            cand = generate_valid_gstin(rng)
            if _find_leaked_graded_gt_key(cand, graded_gt) is None:
                return cand
        return None

    for row in candidate_rows:
        table = str(row.get("table") or "").strip().lower()
        cols = row.get("columns") if isinstance(row.get("columns"), Mapping) else {}
        if not table or not cols:
            continue

        if table == "purchase_orders":
            # Never emit a purchase_orders row if po_number itself is a graded held-out OCR field.
            po_col_name = next((c for c in cols if c.lower() in ("po_number", "po_id", "order_number")), None)
            if po_col_name is None or _find_leaked_graded_gt_key(cols[po_col_name], graded_gt) is not None:
                continue
            sanitized_cols: dict[str, Any] = {}
            test_po_amt = (
                _deterministic_test_po_discrepancy_amount(
                    scenario_key=scenario_key,
                    po_number=po_number or str(cols[po_col_name]),
                    invoice_total=raw_gt_total,
                    intent=intent,
                    graded_gt=graded_gt,
                )
                if intent in ("po_mismatch", "po_underbilling", "cancelled_void")
                and raw_gt_total is not None
                else None
            )
            req_cols_low = {str(c).lower() for c in req_by_table.get(table, ())}
            for col_k, col_v in cols.items():
                col_low = col_k.lower()
                is_amt_col = col_low in _PO_AMOUNT_COLUMNS
                leaks_val = _find_leaked_graded_gt_key(col_v, graded_gt) is not None
                if (
                    not leaks_val
                    and forbidden_85 is not None
                    and isinstance(col_v, (int, float))
                    and not isinstance(col_v, bool)
                    and abs(float(col_v) - forbidden_85) <= 0.02
                ):
                    leaks_val = True
                if is_amt_col:
                    if test_po_amt is not None:
                        sanitized_cols[col_k] = test_po_amt
                    elif not leaks_val:
                        sanitized_cols[col_k] = col_v
                    continue
                if not leaks_val:
                    sanitized_cols[col_k] = col_v
                    continue
                # Fill safe non-leaking ERP placeholders for NOT NULL vendor metadata stripped by INV-2.
                if col_low in req_cols_low:
                    if col_low in ("vendor_name", "supplier_name", "vendor"):
                        placeholder_name = "Registered ERP Supplier"
                        if _find_leaked_graded_gt_key(placeholder_name, graded_gt) is None:
                            sanitized_cols[col_k] = placeholder_name
                    elif col_low in ("vendor_gstin", "gstin", "tax_id"):
                        placeholder_gstin = _safe_placeholder_gstin(col_low)
                        if placeholder_gstin is not None:
                            sanitized_cols[col_k] = placeholder_gstin
            if po_col_name in sanitized_cols and _has_all_required(table, sanitized_cols):
                safe_rows.append({**dict(row), "columns": sanitized_cols})
            continue

        if table == "vendors":
            sanitized_v: dict[str, Any] = {}
            for col_k, col_v in cols.items():
                if _find_leaked_graded_gt_key(col_v, graded_gt) is None:
                    sanitized_v[col_k] = col_v
            has_vendor_id = any(
                c.lower() in ("vendor_code", "code", "vendor_id", "gstin", "vendor_gstin", "tax_id")
                for c in sanitized_v
            )
            if has_vendor_id and _has_all_required(table, sanitized_v):
                safe_rows.append({**dict(row), "columns": sanitized_v})
            continue

        # Other tables (e.g. posted_invoices): keep only if zero columns leak graded GT and all NOT NULL cols present.
        leaks_any = any(
            _find_leaked_graded_gt_key(val, graded_gt) is not None
            for val in cols.values()
        )
        if not leaks_any and forbidden_85 is not None:
            leaks_any = any(
                isinstance(val, (int, float))
                and not isinstance(val, bool)
                and abs(float(val) - forbidden_85) <= 0.02
                for val in cols.values()
            )
        if not leaks_any and _has_all_required(table, cols):
            safe_rows.append(dict(row))

    return safe_rows


def _coerce_setup_primitive(val: Any) -> Any:
    """Coerce values to safe Python literals before repr() in generated setup.py (P2-5)."""
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, Decimal):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, (_dt.datetime, _dt.date)):
        return val.isoformat()
    if isinstance(val, Mapping):
        return {str(k): _coerce_setup_primitive(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_coerce_setup_primitive(v) for v in val]
    return str(val)


def _render_hybrid_setup_py(planned_rows: Sequence[Mapping[str, Any]]) -> str:
    """Render deterministic ``setup.py`` code seeding planned rows via the standard ALK World API."""
    if not planned_rows:
        return EMPTY_SETUP
    entries: list[tuple[str, dict[str, Any]]] = []
    for row in planned_rows:
        table = str(row.get("table") or "").strip()
        cols = row.get("columns")
        if not table or not isinstance(cols, Mapping) or not cols:
            continue
        entries.append(
            (table, {str(k): _coerce_setup_primitive(cols[k]) for k in sorted(cols)})
        )
    if not entries:
        return EMPTY_SETUP
    rows_literal = repr(entries)
    return (
        "def setup(world):\n"
        '    """Seed deterministic scenario world rows matching materialized media."""\n'
        f"    _rows = {rows_literal}\n"
        "    _snapshot = world.state() or {}\n"
        "    _key_candidates = (\n"
        '        "po_number",\n'
        '        "invoice_number",\n'
        '        "invoice_no",\n'
        '        "vendor_gstin",\n'
        '        "gstin",\n'
        '        "vendor_code",\n'
        '        "po_id",\n'
        '        "id",\n'
        "    )\n"
        "    for _table, _record in _rows:\n"
        "        _held = _snapshot.get(_table, []) if isinstance(_snapshot, dict) else []\n"
        "        _existing = list(_held.values()) if isinstance(_held, dict) else list(_held or [])\n"
        "        _key_col = next((c for c in _key_candidates if c in _record), None)\n"
        "        _matched = (\n"
        "            _key_col is not None\n"
        "            and any(isinstance(r, dict) and r.get(_key_col) == _record[_key_col] for r in _existing)\n"
        "        )\n"
        "        if _matched:\n"
        "            _updates = {k: v for k, v in _record.items() if k != _key_col}\n"
        "            if _updates:\n"
        "                world.change(_table, _record[_key_col], _updates, by=_key_col)\n"
        "        else:\n"
        "            world.put(_table, dict(_record))\n"
    )


def generate_hybrid_world_seed_sql(
    scenario_facts: Mapping[str, Any],
    world_bindings: Mapping[str, Any],
    *,
    scenario_key: str | None = None,
) -> str:
    """Generate deterministic, safely SQL-escaped ``INSERT INTO`` rows from ``scenario_facts``."""
    planned_rows, _ = _plan_hybrid_seed_rows(
        scenario_facts, world_bindings, scenario_key=scenario_key
    )
    if not planned_rows:
        return ""
    lines: list[str] = []
    if scenario_key:
        safe_comment_key = re.sub(r"[^A-Za-z0-9_.:-]", "_", str(scenario_key))
        lines.append(f"-- hybrid_world_seed scenario={safe_comment_key}")
    for row in planned_rows:
        quoted_table = _validate_sql_identifier(row["table"], label="table")
        cols = sorted(row["columns"].keys())
        quoted_cols = ", ".join(_validate_sql_identifier(c, label="column") for c in cols)
        escaped_vals = ", ".join(_sql_escape_literal(row["columns"][c]) for c in cols)
        stmt = f"INSERT INTO {quoted_table} ({quoted_cols}) VALUES ({escaped_vals})"
        on_conflict = row["on_conflict"]
        on_conflict_cols: tuple[str, ...] = row.get("on_conflict_columns", ())
        if on_conflict:
            if not re.fullmatch(r"DO\s+NOTHING", on_conflict, flags=re.IGNORECASE):
                raise ValueError(
                    f"unsupported on_conflict clause {on_conflict!r}; only 'DO NOTHING' is allowed"
                )
            if on_conflict_cols:
                quoted_target = ", ".join(
                    _validate_sql_identifier(c, label="column") for c in on_conflict_cols
                )
                stmt += f" ON CONFLICT ({quoted_target}) DO NOTHING"
            else:
                stmt += " ON CONFLICT DO NOTHING"
        lines.append(stmt + ";")
    return "\n".join(lines) + "\n"


def _split_sql_values(raw_values: str) -> list[Any]:
    """Parse a comma-separated SQL VALUES list emitted by ``generate_hybrid_world_seed_sql``."""
    items: list[str] = []
    buf: list[str] = []
    in_quote = False
    i = 0
    n = len(raw_values)
    while i < n:
        ch = raw_values[i]
        if in_quote:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and raw_values[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_quote = False
            i += 1
            continue
        if ch == "'":
            in_quote = True
            buf.append(ch)
        elif ch == ",":
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    if buf or raw_values.strip():
        items.append("".join(buf).strip())

    parsed: list[Any] = []
    for token in items:
        upper = token.upper()
        if upper == "NULL":
            parsed.append(None)
        elif upper == "TRUE":
            parsed.append(True)
        elif upper == "FALSE":
            parsed.append(False)
        elif token.startswith("'") and token.lower().endswith(("'::jsonb", "'::json")):
            suffix_len = len("'::jsonb") if token.lower().endswith("'::jsonb") else len("'::json")
            inner = token[1:-suffix_len].replace("''", "'")
            try:
                parsed.append(json.loads(inner))
            except ValueError:
                parsed.append(inner)
        elif token.startswith("'") and token.endswith("'"):
            parsed.append(token[1:-1].replace("''", "'"))
        else:
            try:
                parsed.append(int(token))
            except ValueError:
                try:
                    parsed.append(float(token))
                except ValueError:
                    parsed.append(token)
    return parsed


_INSERT_PREFIX_RE = re.compile(
    r'^\s*INSERT\s+INTO\s+"([^"]+)"\s*\(([^)]+)\)\s*VALUES\s*\(',
    re.IGNORECASE | re.DOTALL,
)
_INSERT_TRAILER_RE = re.compile(
    r"^\s*(?:ON\s+CONFLICT\s*(?:\([^)]+\)\s*)?DO\s+NOTHING)?\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _split_sql_statements(seed_sql: str) -> list[str]:
    """Split SQL into statements using quote- and comment-aware scanning (safe with multi-line strings)."""
    statements: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    in_comment = False
    i = 0
    n = len(seed_sql)
    while i < n:
        ch = seed_sql[i]
        if in_comment:
            if ch in ("\n", "\r"):
                in_comment = False
                buf.append("\n")
                if ch == "\r" and i + 1 < n and seed_sql[i + 1] == "\n":
                    i += 2
                    continue
            i += 1
            continue
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and seed_sql[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == '"':
                if i + 1 < n and seed_sql[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if ch == "-" and i + 1 < n and seed_sql[i + 1] == "-":
            in_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
        elif ch == '"':
            in_double = True
            buf.append(ch)
        elif ch == ";":
            buf.append(ch)
            stmt = "".join(buf).strip()
            if stmt and stmt != ";":
                statements.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _extract_values_and_trailer(stmt: str, start: int) -> tuple[str, str] | None:
    """Find the closing ``)`` of ``VALUES (...)`` while respecting single-quoted literals."""
    depth = 1
    in_single = False
    i = start
    n = len(stmt)
    while i < n:
        ch = stmt[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and stmt[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return stmt[start:i], stmt[i + 1 :]
        i += 1
    return None


def _parse_insert_rows(seed_sql: str) -> list[tuple[str, dict[str, Any]]]:
    rows: list[tuple[str, dict[str, Any]]] = []
    for stmt in _split_sql_statements(seed_sql):
        prefix_match = _INSERT_PREFIX_RE.match(stmt)
        if not prefix_match:
            continue
        extracted = _extract_values_and_trailer(stmt, prefix_match.end())
        if extracted is None:
            continue
        raw_values, trailer = extracted
        if not _INSERT_TRAILER_RE.match(trailer):
            continue
        table = prefix_match.group(1)
        cols = [c.strip().strip('"') for c in prefix_match.group(2).split(",")]
        vals = _split_sql_values(raw_values)
        if len(cols) == len(vals):
            rows.append((table, dict(zip(cols, vals, strict=True))))
    return rows


def remap_answer_fields(
    parsed: Mapping[str, Any], answer_mapping: Mapping[str, str] | None
) -> dict[str, Any]:
    """Single-pass simultaneous key remap immune to chained/cyclic mapping collisions."""
    if not answer_mapping:
        return dict(parsed)
    mapped_sources: set[str] = set()
    mapped_entries: dict[str, Any] = {}
    for raw_src, raw_dst in answer_mapping.items():
        src = str(raw_src or "").strip()
        dst = str(raw_dst or "").strip()
        if not src or not dst:
            continue
        found, value = _lookup_fact_value(parsed, src)
        if found:
            mapped_sources.add(src)
            mapped_entries[dst] = value
    remapped = {k: v for k, v in parsed.items() if k not in mapped_sources}
    remapped.update(mapped_entries)
    return remapped


def apply_answer_mapping(
    answer: str, answer_mapping: Mapping[str, str] | None
) -> str:
    """Remap customer JSON answer keys onto target field names in one simultaneous pass."""
    if not answer_mapping or not isinstance(answer, str) or not answer.strip():
        return answer
    text = answer.strip()
    parsed: dict[str, Any] | None = None
    try:
        candidate = json.loads(text)
        if isinstance(candidate, dict):
            parsed = candidate
    except ValueError:
        pass
    if parsed is None:
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
        if fenced:
            try:
                candidate = json.loads(fenced.group(1))
                if isinstance(candidate, dict):
                    parsed = candidate
            except ValueError:
                pass
    if parsed is None:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                candidate = json.loads(text[start : end + 1])
                if isinstance(candidate, dict):
                    parsed = candidate
            except ValueError:
                pass
    if parsed is None:
        return answer
    return json.dumps(remap_answer_fields(parsed, answer_mapping), ensure_ascii=False)


def _try_parse_json_container(value: Any) -> dict[str, Any] | list[Any] | None:
    """Parse a JSON-encoded object or array string; return None otherwise."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if len(stripped) < 2 or stripped[0] not in ("{", "["):
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    if isinstance(parsed, (dict, list)):
        return parsed
    return None


def _iter_embedded_values(value: Any, *, _depth: int = 0) -> list[Any]:
    """Return ``value`` plus all recursively nested dict/list/tuple/JSON-string payloads."""
    if _depth > 16:
        return [value]
    collected: list[Any] = [value]
    if isinstance(value, str):
        parsed = _try_parse_json_container(value)
        if parsed is not None:
            collected.extend(_iter_embedded_values(parsed, _depth=_depth + 1))
        return collected
    if isinstance(value, Mapping):
        for item in value.values():
            collected.extend(_iter_embedded_values(item, _depth=_depth + 1))
        return collected
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            collected.extend(_iter_embedded_values(item, _depth=_depth + 1))
        return collected
    return collected


def _values_equivalent(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is right
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, str):
        left_json = _try_parse_json_container(left)
        if left_json is not None:
            left = left_json
    if isinstance(right, str):
        right_json = _try_parse_json_container(right)
        if right_json is not None:
            right = right_json
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if len(left) != len(right):
            return False
        left_norm = {" ".join(str(k).split()).casefold(): v for k, v in left.items()}
        right_norm = {" ".join(str(k).split()).casefold(): v for k, v in right.items()}
        if set(left_norm) != set(right_norm):
            return False
        return all(_values_equivalent(left_norm[k], right_norm[k]) for k in left_norm)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _values_equivalent(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, (Mapping, list, tuple)) or isinstance(right, (Mapping, list, tuple)):
        return False
    if left == right:
        return True
    ln = _coerce_numeric(left)
    rn = _coerce_numeric(right)
    if ln is not None and rn is not None:
        return abs(ln - rn) <= 1e-6
    return " ".join(str(left).split()).casefold() == " ".join(str(right).split()).casefold()


def _value_contains_gt(candidate: Any, target: Any) -> bool:
    """Return True if ``candidate`` equals or recursively embeds ``target``."""
    if candidate is None or target is None:
        return False
    return any(_values_equivalent(item, target) for item in _iter_embedded_values(candidate))


def _find_leaked_graded_gt_key(
    candidate: Any, graded_gt: Mapping[str, Any]
) -> str | None:
    """Return the first graded GT key whose nontrivial value is matched or embedded in ``candidate``."""
    if candidate is None or not graded_gt:
        return None
    embedded_candidates = _iter_embedded_values(candidate)
    for gt_key, gt_val in graded_gt.items():
        if not _is_nontrivial_gt_value(gt_val):
            continue
        if any(_values_equivalent(item, gt_val) for item in embedded_candidates):
            return gt_key
        if (
            isinstance(gt_val, (Mapping, list, tuple))
            or _try_parse_json_container(gt_val) is not None
        ):
            for gt_leaf in _iter_embedded_values(gt_val)[1:]:
                if not _is_nontrivial_gt_value(gt_leaf):
                    continue
                if any(_values_equivalent(item, gt_leaf) for item in embedded_candidates):
                    return gt_key
    return None


def verify_hybrid_fact_consistency(
    facts: Mapping[str, Any],
    seed_sql: str,
    ground_truth: Mapping[str, Any],
    *,
    world_bindings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify media ``facts``, Postgres ``seed_sql``, and ``ground_truth`` stay consistent."""
    mismatches: list[str] = []
    checked_fields: set[str] = set()
    discrepancies: list[dict[str, Any]] = []

    gt_fields: Mapping[str, Any] = {}
    if isinstance(ground_truth.get("fields"), Mapping):
        gt_fields = ground_truth["fields"]
    elif isinstance(ground_truth.get("entities"), Mapping):
        gt_fields = ground_truth["entities"]
    elif isinstance(ground_truth, Mapping):
        gt_fields = ground_truth

    occluded = {
        str(k)
        for k in (ground_truth.get("occluded_fields") or ())
        if isinstance(k, str)
    }

    for fact_key, fact_val in facts.items():
        if fact_key in occluded:
            continue
        if fact_key in gt_fields:
            checked_fields.add(fact_key)
            if not _values_equivalent(fact_val, gt_fields[fact_key]):
                mismatches.append(
                    f"fact {fact_key!r} diverges from ground_truth field"
                )

    parsed_rows = _parse_insert_rows(seed_sql)
    if not parsed_rows and (
        (world_bindings and world_bindings.get("tables")) or (seed_sql and seed_sql.strip())
    ):
        mismatches.append("seed_sql contains no parseable INSERT INTO rows")

    if world_bindings is not None:
        planned_rows, planned_discs = _plan_hybrid_seed_rows(facts, world_bindings)
        disc_by_tc = {(d["table"], d["column"]): d for d in planned_discs}
        discrepancies.extend(planned_discs)
        parsed_by_table: dict[str, list[dict[str, Any]]] = {}
        for tbl, cols in parsed_rows:
            parsed_by_table.setdefault(tbl, []).append(cols)

        for expected in planned_rows:
            tbl = expected["table"]
            candidates = parsed_by_table.get(tbl, [])
            if not candidates:
                mismatches.append(f"seed_sql missing INSERT row for table {tbl!r}")
                continue
            matched_row = False
            for row in candidates:
                if all(
                    col in row and _values_equivalent(row[col], val)
                    for col, val in expected["columns"].items()
                ):
                    matched_row = True
                    break
            if not matched_row:
                mismatches.append(
                    f"seed_sql row for table {tbl!r} does not match expected values from scenario_facts"
                )
            for col, fkey in expected["fact_map"].items():
                checked_fields.add(fkey)
                if (tbl, col) in disc_by_tc:
                    d = disc_by_tc[(tbl, col)]
                    if _values_equivalent(d["media_value"], d["seed_value"]):
                        mismatches.append(
                            f"injected discrepancy on {tbl}.{col} produced no difference from media fact"
                        )
    else:
        recorded_discs = ground_truth.get("injected_discrepancies") or ()
        disc_by_tc: dict[tuple[str, str], Mapping[str, Any]] = {}
        if isinstance(recorded_discs, Sequence) and not isinstance(recorded_discs, (str, bytes)):
            for d in recorded_discs:
                if isinstance(d, Mapping) and d.get("table") and d.get("column"):
                    disc_by_tc[(str(d["table"]), str(d["column"]))] = d
                    discrepancies.append(dict(d))
        for tbl, cols in parsed_rows:
            for col, sql_val in cols.items():
                if (tbl, col) in disc_by_tc:
                    expected_seed = disc_by_tc[(tbl, col)].get("seed_value")
                    checked_fields.add(str(disc_by_tc[(tbl, col)].get("fact_key") or col))
                    if not _values_equivalent(sql_val, expected_seed):
                        mismatches.append(
                            f"seed_sql {tbl}.{col} does not match recorded discrepancy seed_value"
                        )
                    continue
                if col in facts:
                    checked_fields.add(col)
                    if not _values_equivalent(sql_val, facts[col]):
                        mismatches.append(
                            f"seed_sql {tbl}.{col} diverges from scenario_facts[{col!r}]"
                        )

    return {
        "consistent": len(mismatches) == 0,
        "checked_fields": sorted(checked_fields),
        "discrepancies": discrepancies,
        "mismatches": mismatches,
    }


def _resolve_hybrid_predicates(
    facts: Mapping[str, Any],
    items: Sequence[Any] | None,
) -> list[dict[str, Any]]:
    """Resolve fact-key references inside declarative ``expected_state`` / ``expected_calls``."""
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return []
    resolved: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        entry = dict(raw)
        for map_key in ("where", "args", "args_subset"):
            raw_map = entry.get(map_key)
            if isinstance(raw_map, Mapping):
                concrete: dict[str, Any] = {}
                for k, v in raw_map.items():
                    if isinstance(v, str):
                        found, fact_val = _lookup_fact_value(facts, v)
                        concrete[str(k)] = fact_val if found else v
                    else:
                        concrete[str(k)] = v
                entry[map_key] = concrete
        resolved.append(entry)
    return resolved


def _refresh_combined_world_seed_sql(workspace: Path) -> None:
    """Combine per-scenario ``scenarios/<key>/world_seed.sql`` into ``workspace/world_seed.sql``."""
    scenarios_dir = workspace / SCENARIOS
    if not scenarios_dir.is_dir():
        return
    chunks: list[str] = []
    for sc_dir in sorted(
        p for p in scenarios_dir.iterdir() if p.is_dir() and not p.is_symlink()
    ):
        per_seed = sc_dir / HYBRID_WORLD_SEED_FILE
        if per_seed.is_file() and not per_seed.is_symlink():
            text = per_seed.read_text(encoding="utf-8").strip()
            if text:
                chunks.append(text)
    combined_path = workspace / HYBRID_WORLD_SEED_FILE
    if chunks:
        combined_path.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
    elif combined_path.exists():
        combined_path.unlink(missing_ok=True)


_TRIVIAL_SEED_STRINGS: frozenset[str] = frozenset(
    {
        "open",
        "closed",
        "active",
        "inactive",
        "pending",
        "paid",
        "unpaid",
        "approved",
        "rejected",
        "draft",
        "ready",
        "true",
        "false",
        "null",
        "none",
        "yes",
        "no",
        "usd",
        "inr",
        "eur",
        "gbp",
        "en",
    }
)


def _is_nontrivial_gt_value(value: Any) -> bool:
    """Return True if ``value`` is specific enough that seeding it into Postgres leaks a GT answer."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        fval = float(value)
        return math.isfinite(fval) and fval not in (0.0, 1.0, -1.0)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or cleaned.lower() in _TRIVIAL_SEED_STRINGS:
            return False
        num = _coerce_numeric(cleaned)
        if num is not None:
            return abs(num) > 1.0 or (num != int(num) and num != 0.0)
        if len(cleaned) >= 4:
            return True
        return len(cleaned) >= 3 and any(ch.isdigit() for ch in cleaned)
    if isinstance(value, (dict, list)):
        return bool(value)
    return False


def _collect_graded_gt_fields(
    ground_truth: Mapping[str, Any] | None,
    *,
    field_schema: Mapping[str, Any] | None = None,
    sub_goals: Sequence[Any] | None = None,
) -> tuple[set[str], dict[str, Any]]:
    """Return ``(graded_keys, graded_gt_map)`` for INV-2 test-split hybrid seed checks."""
    gt_fields: Mapping[str, Any] = {}
    occluded: set[str] = set()
    if isinstance(ground_truth, Mapping):
        if isinstance(ground_truth.get("fields"), Mapping):
            gt_fields = ground_truth["fields"]
        elif isinstance(ground_truth.get("entities"), Mapping):
            gt_fields = ground_truth["entities"]
        occluded = {
            str(k)
            for k in (ground_truth.get("occluded_fields") or ())
            if isinstance(k, str)
        }
    graded_gt: dict[str, Any] = {
        str(k): v
        for k, v in gt_fields.items()
        if v is not None and str(k) not in occluded
    }
    graded_keys: set[str] = set(graded_gt.keys())
    if isinstance(field_schema, Mapping):
        for k in field_schema:
            ks = str(k).strip()
            if ks and ks not in occluded:
                graded_keys.add(ks)
    if isinstance(sub_goals, Sequence) and not isinstance(sub_goals, (str, bytes)):
        for sg in sub_goals:
            raw_name = (
                sg.strip()
                if isinstance(sg, str)
                else (str(sg.get("name") or "").strip() if isinstance(sg, Mapping) else "")
            )
            for prefix in ("field:", "slot:"):
                if raw_name.startswith(prefix):
                    target_field = raw_name[len(prefix) :].strip()
                    if target_field and target_field not in occluded:
                        graded_keys.add(target_field)
    return graded_keys, graded_gt


def validate_test_split_world_bindings(
    *,
    split: str,
    scenario_facts: Mapping[str, Any],
    world_bindings: Mapping[str, Any] | None,
    ground_truth: Mapping[str, Any] | None,
    field_schema: Mapping[str, Any] | None = None,
    sub_goals: Sequence[Any] | None = None,
    scenario_key: str = "",
) -> list[str]:
    """Refuse ``test``-split table bindings sourced from graded keys unless declared as a differing discrepancy."""
    if (
        normalize_split(split, default="train") != "test"
        or not isinstance(world_bindings, Mapping)
        or not world_bindings.get("tables")
    ):
        return []
    planned_rows, planned_discs = _plan_hybrid_seed_rows(
        scenario_facts, world_bindings, scenario_key=scenario_key or None
    )
    disc_by_tc = {(d["table"], d["column"]): d for d in planned_discs}
    graded_keys, graded_gt = _collect_graded_gt_fields(
        ground_truth, field_schema=field_schema, sub_goals=sub_goals
    )
    prefix = f"{scenario_key}: " if scenario_key else ""
    violations: list[str] = []
    for row in planned_rows:
        tbl = row["table"]
        flagged_cols: set[str] = set()
        for col, fkey in row["fact_map"].items():
            base_key = fkey.split(".", 1)[0]
            if fkey in graded_keys or base_key in graded_keys:
                if (tbl, col) not in disc_by_tc:
                    violations.append(
                        f"{prefix}INV-2 holdout contamination: test-split world_bindings binds "
                        f"graded key {fkey!r} into {tbl}.{col} without an explicit injected discrepancy"
                    )
                    flagged_cols.add(col)
                else:
                    disc = disc_by_tc[(tbl, col)]
                    gt_val = graded_gt.get(fkey, disc.get("media_value"))
                    if _value_contains_gt(disc["seed_value"], disc["media_value"]) or (
                        fkey in graded_gt and _value_contains_gt(disc["seed_value"], gt_val)
                    ):
                        violations.append(
                            f"{prefix}INV-2 holdout contamination: test-split discrepancy on "
                            f"{tbl}.{col} (for graded key {fkey!r}) still matches graded ground-truth value"
                        )
                        flagged_cols.add(col)
        for col, col_val in row["columns"].items():
            if col in flagged_cols:
                continue
            if col in graded_gt and _value_contains_gt(col_val, graded_gt[col]):
                violations.append(
                    f"{prefix}INV-2 holdout contamination: test-split binding {tbl}.{col} "
                    f"leaks graded ground-truth key {col!r}"
                )
                continue
            leaked_gt_key = _find_leaked_graded_gt_key(col_val, graded_gt)
            if leaked_gt_key is not None:
                violations.append(
                    f"{prefix}INV-2 holdout contamination: test-split binding {tbl}.{col} "
                    f"leaks held-out ground-truth value for {leaked_gt_key!r}"
                )
    return violations


def check_hybrid_seed_sql_test_leak(
    *,
    seed_sql: str,
    ground_truth: Mapping[str, Any] | None,
    split: str,
    scenario_key: str = "",
    world_bindings: Mapping[str, Any] | None = None,
    scenario_facts: Mapping[str, Any] | None = None,
    field_schema: Mapping[str, Any] | None = None,
    sub_goals: Sequence[Any] | None = None,
) -> list[str]:
    """Fail-closed check ensuring ``test``-split hybrid ``world_seed.sql`` never leaks held-out GT answers."""
    if normalize_split(split, default="train") != "test" or not (seed_sql and seed_sql.strip()):
        return []
    violations: list[str] = []
    if (
        isinstance(world_bindings, Mapping)
        and world_bindings.get("tables")
        and isinstance(scenario_facts, Mapping)
    ):
        try:
            violations.extend(
                validate_test_split_world_bindings(
                    split=split,
                    scenario_facts=scenario_facts,
                    world_bindings=world_bindings,
                    ground_truth=ground_truth,
                    field_schema=field_schema,
                    sub_goals=sub_goals,
                    scenario_key=scenario_key,
                )
            )
        except ValueError as exc:
            prefix = f"{scenario_key}: " if scenario_key else ""
            violations.append(f"{prefix}invalid test-split world_bindings: {exc}")

    graded_keys, graded_gt = _collect_graded_gt_fields(
        ground_truth, field_schema=field_schema, sub_goals=sub_goals
    )
    del graded_keys
    if not graded_gt:
        return violations

    recorded_discs = (
        ground_truth.get("injected_discrepancies")
        if isinstance(ground_truth, Mapping)
        else None
    ) or ()
    disc_by_tc: dict[tuple[str, str], Mapping[str, Any]] = {}
    if isinstance(recorded_discs, Sequence) and not isinstance(recorded_discs, (str, bytes)):
        for disc in recorded_discs:
            if isinstance(disc, Mapping) and disc.get("table") and disc.get("column"):
                disc_by_tc[(str(disc["table"]), str(disc["column"]))] = disc

    prefix = f"{scenario_key}: " if scenario_key else ""
    for tbl, cols in _parse_insert_rows(seed_sql):
        for col, sql_val in cols.items():
            col_flagged = False
            if (tbl, col) in disc_by_tc:
                disc = disc_by_tc[(tbl, col)]
                fk = str(disc.get("fact_key") or col)
                if fk in graded_gt and _value_contains_gt(sql_val, graded_gt[fk]):
                    violations.append(
                        f"{prefix}INV-2 holdout contamination: test-split seed {tbl}.{col} "
                        f"equals graded ground-truth field {fk!r}"
                    )
                    col_flagged = True
                elif _value_contains_gt(sql_val, disc.get("media_value")):
                    violations.append(
                        f"{prefix}INV-2 holdout contamination: test-split discrepancy "
                        f"{tbl}.{col} does not differ from media value"
                    )
                    col_flagged = True
            if (
                not col_flagged
                and col in graded_gt
                and _value_contains_gt(sql_val, graded_gt[col])
            ):
                violations.append(
                    f"{prefix}INV-2 holdout contamination: test-split seed {tbl}.{col} "
                    f"leaks graded ground-truth field {col!r}"
                )
                col_flagged = True
            if not col_flagged:
                leaked_gt_key = _find_leaked_graded_gt_key(sql_val, graded_gt)
                if leaked_gt_key is not None:
                    violations.append(
                        f"{prefix}INV-2 holdout contamination: test-split seed {tbl}.{col} "
                        f"leaks held-out ground-truth value for {leaked_gt_key!r}"
                    )
    return violations


def _load_scenario_hybrid_context(
    root: Path,
    scenario_dir: Path,
    key: str,
    doc: Mapping[str, Any],
    mat_config: Mapping[str, Any],
) -> tuple[dict[str, Any], Mapping[str, Any] | None, dict[str, Any], Mapping[str, Any] | None]:
    """Load sealed GT, world_bindings, canonical facts, and field_schema for INV-2 seed verification."""
    gt_parsed: dict[str, Any] = {}
    for gt_candidate in (
        root / PRIVATE_GROUND_TRUTH_DIR / f"{key}.json",
        scenario_dir / "ground_truth.json",
    ):
        if gt_candidate.is_file() and not gt_candidate.is_symlink():
            try:
                raw_gt = json.loads(gt_candidate.read_text(encoding="utf-8"))
                if isinstance(raw_gt, Mapping):
                    gt_parsed = dict(raw_gt)
                    break
            except (OSError, ValueError):
                pass

    full_spec: Mapping[str, Any] = (
        doc.get("materialization_spec")
        if isinstance(doc.get("materialization_spec"), Mapping)
        else {}
    )
    for spec_candidate in (
        root / PRIVATE_SPECS_DIR / f"{key}.json",
        scenario_dir / _PRIVATE_SPEC_STAGING_FILE,
    ):
        if spec_candidate.is_file() and not spec_candidate.is_symlink():
            try:
                raw_spec = json.loads(spec_candidate.read_text(encoding="utf-8"))
                if isinstance(raw_spec, Mapping):
                    full_spec = raw_spec
                    break
            except (OSError, ValueError):
                pass

    spec_inner = full_spec.get("spec") if isinstance(full_spec.get("spec"), Mapping) else {}
    field_schema: Mapping[str, Any] | None = None
    if isinstance(spec_inner.get("field_schema"), Mapping) and spec_inner["field_schema"]:
        field_schema = spec_inner["field_schema"]
    elif isinstance(mat_config.get("field_schema"), Mapping) and mat_config["field_schema"]:
        field_schema = mat_config["field_schema"]

    world_bindings: Mapping[str, Any] | None = None
    if isinstance(full_spec.get("world_bindings"), Mapping):
        world_bindings = full_spec["world_bindings"]
    elif isinstance(mat_config.get("world_bindings"), Mapping):
        world_bindings = mat_config["world_bindings"]

    explicit_facts = (
        full_spec.get("scenario_facts")
        if isinstance(full_spec.get("scenario_facts"), Mapping)
        else None
    )
    canonical_facts = _extract_scenario_facts_from_gt(gt_parsed, explicit_facts)
    return gt_parsed, world_bindings, canonical_facts, field_schema


def _extract_setup_py_literals(setup_source: str) -> list[Any]:
    """Extract constant string/numeric literals from a scenario ``setup.py`` via AST (with regex fallback)."""
    literals: list[Any] = []
    try:
        tree = ast.parse(setup_source)
    except SyntaxError:
        for m in re.finditer(r"""'([^']{2,})'|"([^"]{2,})"|\b(\d+(?:\.\d+)?)\b""", setup_source):
            tok = m.group(1) or m.group(2) or m.group(3)
            if tok is not None:
                literals.append(tok)
        return literals
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float)):
            if isinstance(node.value, bool):
                continue
            literals.append(node.value)
    return literals


def check_hybrid_setup_py_test_leak(
    *,
    setup_source: str,
    ground_truth: Mapping[str, Any] | None,
    split: str,
    scenario_key: str = "",
    field_schema: Mapping[str, Any] | None = None,
    sub_goals: Sequence[Any] | None = None,
) -> list[str]:
    """P0-2: Fail-closed INV-2 check ensuring ``test``-split public ``setup.py`` never leaks held-out GT."""
    if normalize_split(split, default="train") != "test" or is_empty_setup_source(setup_source):
        return []
    graded_keys, graded_gt = _collect_graded_gt_fields(
        ground_truth, field_schema=field_schema, sub_goals=sub_goals
    )
    del graded_keys
    if not graded_gt:
        return []

    recorded_discs = (
        ground_truth.get("injected_discrepancies")
        if isinstance(ground_truth, Mapping)
        else None
    ) or ()
    allowed_disc_values: list[Any] = []
    if isinstance(recorded_discs, Sequence) and not isinstance(recorded_discs, (str, bytes)):
        for disc in recorded_discs:
            if isinstance(disc, Mapping) and "seed_value" in disc:
                sv = disc["seed_value"]
                mv = disc.get("media_value")
                if not _value_contains_gt(sv, mv):
                    allowed_disc_values.append(sv)

    prefix = f"{scenario_key}: " if scenario_key else ""
    violations: list[str] = []
    seen_leaked_keys: set[str] = set()
    for lit in _extract_setup_py_literals(setup_source):
        if any(_values_equivalent(lit, av) for av in allowed_disc_values):
            continue
        leaked_key = _find_leaked_graded_gt_key(lit, graded_gt)
        if leaked_key is not None and leaked_key not in seen_leaked_keys:
            seen_leaked_keys.add(leaked_key)
            violations.append(
                f"{prefix}INV-2 holdout contamination: test-split setup.py leaks held-out "
                f"ground-truth value for {leaked_key!r}"
            )
    return violations


def verify_hybrid_world_seed_inv2(
    root: Path,
    *,
    extra_seed_paths: Sequence[Path] = (),
) -> list[str]:
    """Verify no ``test``-split graded GT answers leak into hybrid seed SQL or public ``setup.py``."""
    root = Path(root)
    scenarios_dir = root / SCENARIOS
    if not scenarios_dir.is_dir() or scenarios_dir.is_symlink():
        return []
    mat_config = _load_materialization_config(root)
    combined_candidates: list[Path] = [
        root / HYBRID_WORLD_SEED_FILE,
        root / "seed" / "hybrid-world-seed.sql",
        root / "seed" / "world.sql",
        *(Path(p) for p in extra_seed_paths),
    ]
    violations: list[str] = []
    seen_combined_symlinks: set[Path] = set()
    for candidate in combined_candidates:
        if candidate.is_symlink() and candidate not in seen_combined_symlinks:
            seen_combined_symlinks.add(candidate)
            violations.append(
                f"INV-2 violation: hybrid seed file {candidate.name!r} must not be a symlink"
            )

    for scenario_dir in sorted(p for p in scenarios_dir.iterdir() if p.is_dir()):
        if scenario_dir.is_symlink() or not is_materialized_scenario_dir(scenario_dir):
            continue
        sc_json = scenario_dir / "scenario.json"
        try:
            doc = json.loads(sc_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, Mapping):
            continue
        split = normalize_split(doc.get("split"), default="train")
        if split != "test":
            continue
        key = str(doc.get("scenario_key") or doc.get("key") or scenario_dir.name).strip()
        gt_parsed, world_bindings, canonical_facts, field_schema = _load_scenario_hybrid_context(
            root, scenario_dir, key, doc, mat_config
        )
        per_setup = scenario_dir / "setup.py"
        if per_setup.is_symlink():
            violations.append(
                f"{key}: INV-2 violation: setup.py must not be a symlink"
            )
        elif per_setup.is_file():
            violations.extend(
                check_hybrid_setup_py_test_leak(
                    setup_source=per_setup.read_text(encoding="utf-8"),
                    ground_truth=gt_parsed,
                    split="test",
                    scenario_key=key,
                    field_schema=field_schema,
                    sub_goals=doc.get("sub_goals"),
                )
            )
        per_seed = scenario_dir / HYBRID_WORLD_SEED_FILE
        if per_seed.is_symlink():
            violations.append(
                f"{key}: INV-2 violation: {HYBRID_WORLD_SEED_FILE} must not be a symlink"
            )
        elif per_seed.is_file():
            violations.extend(
                check_hybrid_seed_sql_test_leak(
                    seed_sql=per_seed.read_text(encoding="utf-8"),
                    ground_truth=gt_parsed,
                    split="test",
                    scenario_key=key,
                    world_bindings=world_bindings,
                    scenario_facts=canonical_facts,
                    field_schema=field_schema,
                    sub_goals=doc.get("sub_goals"),
                )
            )
        for combined in combined_candidates:
            if combined.is_symlink() or not combined.is_file():
                continue
            violations.extend(
                check_hybrid_seed_sql_test_leak(
                    seed_sql=combined.read_text(encoding="utf-8"),
                    ground_truth=gt_parsed,
                    split="test",
                    scenario_key=key,
                    world_bindings=None,
                    scenario_facts=None,
                    field_schema=field_schema,
                    sub_goals=doc.get("sub_goals"),
                )
            )
    return violations


def _extract_scenario_facts_from_gt(
    ground_truth: Mapping[str, Any],
    explicit_facts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the canonical ``scenario_facts`` dict from post-render GT + explicit facts."""
    merged: dict[str, Any] = {}
    if isinstance(explicit_facts, Mapping):
        merged.update(dict(explicit_facts))
    for nested_key in ("fields", "entities"):
        nested = ground_truth.get(nested_key)
        if isinstance(nested, Mapping):
            for k, v in nested.items():
                if v is not None:
                    merged[str(k)] = v
    return merged


def _collect_workspace_calibration_inputs(workspace: Path) -> list[dict[str, Any]]:
    """Gather controller-side scenario metadata + GT for structural calibration (never persisted raw)."""
    scenarios_dir = workspace / SCENARIOS
    if not scenarios_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for sc_dir in sorted(
        p for p in scenarios_dir.iterdir() if p.is_dir() and not p.is_symlink()
    ):
        sc_json = sc_dir / "scenario.json"
        if not sc_json.is_file():
            continue
        try:
            doc = json.loads(sc_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        key = str(doc.get("scenario_key") or doc.get("key") or sc_dir.name)
        entry: dict[str, Any] = dict(doc)
        for gt_candidate in (
            sc_dir / "ground_truth.json",
            workspace / PRIVATE_GROUND_TRUTH_DIR / f"{key}.json",
        ):
            if gt_candidate.is_file() and not gt_candidate.is_symlink():
                try:
                    gt_obj = json.loads(gt_candidate.read_text(encoding="utf-8"))
                    if isinstance(gt_obj, Mapping):
                        entry["ground_truth"] = dict(gt_obj)
                        break
                except (OSError, ValueError):
                    pass
        for spec_candidate in (
            sc_dir / _PRIVATE_SPEC_STAGING_FILE,
            workspace / PRIVATE_SPECS_DIR / f"{key}.json",
        ):
            if spec_candidate.is_file() and not spec_candidate.is_symlink():
                try:
                    spec_obj = json.loads(spec_candidate.read_text(encoding="utf-8"))
                    if isinstance(spec_obj, Mapping):
                        entry["materialization_spec"] = dict(spec_obj)
                        break
                except (OSError, ValueError):
                    pass
        records.append(entry)
    return records


def calibrate_materialized_workspace(
    workspace: Path,
    *,
    modality: str,
    probe_fn: Callable[[Sequence[Mapping[str, Any]]], Any] | None = None,
    max_rounds: int = 2,
    target_band: tuple[float, float] = (0.15, 0.55),
    escalate_fn: Callable[[int], Sequence[Mapping[str, Any]] | None] | None = None,
) -> dict[str, Any]:
    """Run ``fi.alk.synth.calibrate.calibrate_suite`` over ``workspace`` and write ``calibration.json``."""
    from ...synth.calibrate import calibrate_suite

    records = _collect_workspace_calibration_inputs(workspace)
    report = calibrate_suite(
        records,
        modality=modality,
        probe_fn=probe_fn,
        max_rounds=max_rounds,
        target_band=target_band,
        escalate_fn=escalate_fn,
    )
    report_dict = report.to_dict()
    _atomic_write_json(workspace / CALIBRATION_FILE, report_dict)
    return report_dict


_COMPARE_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)

_PROMPT_DIVERSITY_ENFORCED_MODALITIES: frozenset[str] = frozenset(
    {"ocr_document", "multimodal_vqa"}
)
_DIRECTIVE_TYPE_TO_MODALITY: dict[str, str] = {
    "document": "ocr_document",
    "visual": "multimodal_vqa",
    "utterance": "speech_asr",
    "dialogue": "speech_asr",
    "procedural_task": "procedural_sim",
}
_EXEMPT_DEFAULT_PROMPTS: frozenset[str] = frozenset(
    {
        "transcribe the spoken audio verbatim",
    }
)
_WORDLE_STANDARD_BOILERPLATE_WORDS: frozenset[str] = frozenset(
    {
        "agent",
        "amber",
        "board",
        "brief",
        "cards",
        "chart",
        "check",
        "clean",
        "eight",
        "empty",
        "error",
        "every",
        "exact",
        "field",
        "final",
        "first",
        "green",
        "guess",
        "input",
        "lower",
        "match",
        "model",
        "plays",
        "query",
        "right",
        "rules",
        "score",
        "seven",
        "solve",
        "split",
        "state",
        "table",
        "tests",
        "three",
        "tiles",
        "total",
        "train",
        "tries",
        "turns",
        "upper",
        "using",
        "valid",
        "value",
        "words",
        "world",
        "wrong",
    }
)


def _workspace_seal_secret(workspace: Path) -> bytes:
    """Return (or lazily mint) a 32-byte CSPRNG workspace seal secret under ``private/``."""
    secret_path = Path(workspace) / PRIVATE_SEAL_SECRET_FILE
    if secret_path.is_file():
        try:
            raw = secret_path.read_bytes()
            if len(raw) >= 16:
                return raw
        except OSError:
            pass
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(secret_path.parent, 0o700)
    except OSError:
        pass
    fresh = secrets.token_bytes(32)
    tmp_path = secret_path.with_suffix(".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, fresh)
    finally:
        os.close(fd)
    os.replace(tmp_path, secret_path)
    try:
        os.chmod(secret_path, 0o600)
    except OSError:
        pass
    return fresh


def _normalize_compare_text(text: str) -> str:
    """Normalize punctuation, whitespace, and case for duplicate-text comparisons."""
    cleaned = _COMPARE_PUNCT_RE.sub(" ", str(text or ""))
    return " ".join(cleaned.split()).casefold()


def _infer_suite_modality(
    workspace: Path,
    *,
    modality: str | None = None,
    directive_types: Sequence[str] = (),
) -> str | None:
    if isinstance(modality, str) and modality.strip():
        return modality.strip().lower()
    cfg = _load_materialization_config(workspace)
    cfg_mod = str(cfg.get("modality") or "").strip().lower()
    if cfg_mod:
        return cfg_mod
    mapped = {
        _DIRECTIVE_TYPE_TO_MODALITY[dt]
        for raw_dt in directive_types
        if (dt := str(raw_dt or "").strip().lower()) in _DIRECTIVE_TYPE_TO_MODALITY
    }
    if len(mapped) == 1:
        return next(iter(mapped))
    return None


def _is_exempt_system_default_prompt(normalized_prompt: str) -> bool:
    if normalized_prompt in _EXEMPT_DEFAULT_PROMPTS:
        return True
    if normalized_prompt.startswith("play wordle ") and "guess the secret" in normalized_prompt:
        return True
    return False


_WORDLE_FAMILY_HINT_RE = re.compile(
    r"(?<![A-Za-z0-9_])_([A-Za-z]{2,4})\b"
    r"|(?<![A-Za-z0-9\-])-([A-Z]{2,4})\b"
    r"|(?<![A-Za-z0-9*?])[*?]([A-Z]{2,4})\b(?!\*)"
)
_WORDLE_NON_SUFFIX_WORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "one", "two", "six", "ten", "all", "any",
    "our", "you", "its", "his", "her", "out", "off", "now", "end", "win",
    "loss", "fail", "pass", "mode", "hard", "easy", "word", "game", "last",
    "next", "five", "four", "this", "that", "only", "real", "full", "high",
    "same", "such", "some", "each", "many", "few", "new", "old", "big",
    "fast", "good", "best", "open", "wide", "deep", "long", "true", "rule",
    "turn", "test", "eval", "trap", "wordle",
})
_WORDLE_WRAPPED_OR_PLAIN_TOK = r"(?P<open>['\"`]|\*{1,2})?(?P<tok>[-_*?]?[A-Za-z]{2,4})(?P<close>['\"`]|\*{1,2})?"
_WORDLE_SUFFIX_PHRASE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\brhym(?:e|ing)\s+(?:family|trap|cluster|pattern|set|group)\s+(?:of\s+)?{_WORDLE_WRAPPED_OR_PLAIN_TOK}(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9]){_WORDLE_WRAPPED_OR_PLAIN_TOK}\s+(?:suffix|family|cluster|group|rhyme|rhyming\s+(?:family|trap|cluster|pattern))\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bends?\s+(?:in|with)\s+{_WORDLE_WRAPPED_OR_PLAIN_TOK}(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bending\s+(?:in|with)\s+{_WORDLE_WRAPPED_OR_PLAIN_TOK}(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bsuffix\s+(?:of\s+|is\s+|[:=]\s*){_WORDLE_WRAPPED_OR_PLAIN_TOK}(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
)
_WORDLE_RHYMES_WITH_RE = re.compile(
    r"\brhym(?:e|es|ing)\s+with\s+(?:['\"`]|\*{1,2})?[A-Za-z]{5}(?:['\"`]|\*{1,2})?(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _matches_wordle_suffix_phrase(
    text: str,
    target_word: str | None = None,
    word_family: str | None = None,
) -> bool:
    """Detect Wordle suffix/family hints including lowercase & Markdown-bold forms without English false positives."""
    if _WORDLE_RHYMES_WITH_RE.search(text):
        return True
    tw = str(target_word or "").strip().lower()
    wf = re.sub(r"^[-_*?]+|[-_*?]+$", "", str(word_family or "").strip().lower())
    for pat in _WORDLE_SUFFIX_PHRASE_PATTERNS:
        for m in pat.finditer(text):
            raw_tok = m.group("tok") or ""
            open_w = m.group("open") or ""
            close_w = m.group("close") or ""
            has_wildcard = raw_tok[:1] in ("_", "-", "*", "?")
            alpha = raw_tok.lstrip("_-*?")
            alpha_low = alpha.lower()
            if len(alpha_low) < 2 or len(alpha_low) > 4:
                continue
            is_wrapped = bool(open_w and close_w and open_w[0] == close_w[0])
            if has_wildcard:
                return True
            if is_wrapped:
                if alpha_low not in _WORDLE_NON_SUFFIX_WORDS or alpha.isupper() or (wf and alpha_low == wf) or (tw and tw.endswith(alpha_low)):
                    return True
                continue
            if alpha.isupper() and alpha_low not in _WORDLE_NON_SUFFIX_WORDS:
                return True
            if alpha_low in _WORDLE_NON_SUFFIX_WORDS:
                continue
            if wf and alpha_low == wf:
                return True
            if tw and len(tw) >= 4 and tw.endswith(alpha_low):
                return True
    return False


def _iter_public_wordle_text_fields(
    doc: Mapping[str, Any],
) -> list[tuple[str, str]]:
    """Collect all public text fields of a scenario doc for RC-13 Wordle leak scanning."""
    fields: list[tuple[str, str]] = []
    for field_label in (
        "name",
        "brief",
        "description",
        "use_case",
        "instruction",
        "prompt",
        "tests",
    ):
        val = doc.get(field_label)
        if isinstance(val, str) and val.strip():
            fields.append((field_label, val))
    for list_label in ("tags", "keywords"):
        raw_list = doc.get(list_label)
        if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
            joined = " ".join(
                str(item).strip()
                for item in raw_list
                if isinstance(item, str) and item.strip()
            )
            if joined:
                fields.append((list_label, joined))
    return fields


def _find_wordle_prose_leak(
    prose: str,
    ground_truth: Mapping[str, Any] | None,
) -> str | None:
    """RC-13: Detect Wordle target_word or suffix/family hints (_ATCH, _IGHT, _OUND) on ANY split."""
    text = str(prose or "").strip()
    if not text or not isinstance(ground_truth, Mapping):
        return None
    target_word = ground_truth.get("target_word")
    is_wordle = bool(
        isinstance(target_word, str) and target_word.strip()
    ) or str(ground_truth.get("verifier_id") or "").strip().lower() == "wordle_exact.v1"
    if not is_wordle:
        return None

    word_family = str(ground_truth.get("word_family") or "").strip()
    if _WORDLE_FAMILY_HINT_RE.search(text) or _matches_wordle_suffix_phrase(
        text,
        target_word=str(target_word) if isinstance(target_word, str) else None,
        word_family=word_family or None,
    ):
        return "wordle_family_hint"

    if isinstance(target_word, str):
        tw = target_word.strip().lower()
        if len(tw) >= 4 and tw.isalpha():
            word_pat = re.compile(rf"(?<!\w){re.escape(tw)}(?!\w)", re.IGNORECASE)
            if word_pat.search(text):
                if tw not in _WORDLE_STANDARD_BOILERPLATE_WORDS:
                    return "target_word"
                explicit_leak_pat = re.compile(
                    rf"(?:['\"`]{re.escape(tw)}['\"`]"
                    rf"|\b{re.escape(tw.upper())}\b"
                    rf"|(?:target|answer|secret|word)\s*(?:is|=|:)\s*['\"`]?{re.escape(tw)}\b)",
                )
                if explicit_leak_pat.search(text):
                    return "target_word"
    return None


def _find_leaked_prose_gt_key(
    prose: str,
    ground_truth: Mapping[str, Any] | None,
) -> str | None:
    """Detect nontrivial graded/secret ground-truth values leaked into ``passes_when`` or ``prompt``.

    Designed for ``split == 'test'`` INV-2 enforcement while avoiding false positives on
    standard prompt vocabulary or agent-visible public puzzle inputs (such as Card Arithmetic
    card ranks/targets or SQLFix public DDL/buggy SQL).
    """
    text = str(prose or "").strip()
    if not text or not isinstance(ground_truth, Mapping):
        return None

    _, graded_gt = _collect_graded_gt_fields(ground_truth)
    if graded_gt:
        if direct_hit := _find_leaked_graded_gt_key(text, graded_gt):
            return direct_hit

    text_folded = text.casefold()
    text_ws_norm = " ".join(text.split()).casefold()

    # 1. Held-out secret procedural / ASR answer keys (incl. RC-13 Wordle family/suffix hints).
    if wordle_leak := _find_wordle_prose_leak(text, ground_truth):
        return wordle_leak

    for secret_key in ("solution", "oracle_sql"):
        sval = ground_truth.get(secret_key)
        if isinstance(sval, str):
            snorm = " ".join(sval.split()).casefold()
            if len(snorm) >= 4 and snorm in text_ws_norm:
                return secret_key

    for transcript_key in ("written_form", "spoken_form"):
        tval = ground_truth.get(transcript_key)
        if isinstance(tval, str):
            tnorm = " ".join(tval.split()).casefold()
            if len(tnorm) >= 12 and tnorm in text_ws_norm:
                return transcript_key

    # 2. Graded structured fields / spoken entities substring check (nontrivial values only).
    for gt_key, gt_val in graded_gt.items():
        if not _is_nontrivial_gt_value(gt_val):
            continue
        if isinstance(gt_val, str):
            cleaned = gt_val.strip()
            if not cleaned or cleaned.lower() in _TRIVIAL_SEED_STRINGS:
                continue
            num = _coerce_numeric(cleaned)
            if num is not None:
                # Skip tiny plain integers (e.g. "6", "24", "100") that appear in rules/thresholds;
                # catch multi-digit IDs/amounts (>= 1000) or decimals/formatted currency values.
                if abs(num) < 1000.0 and num == int(num) and "." not in cleaned and not any(
                    sym in cleaned for sym in ("$", "€", "£", "¥", "₹", ",")
                ):
                    continue
            elif len(cleaned) < 5:
                continue
            pat = re.compile(rf"(?<!\w){re.escape(cleaned)}(?!\w)", re.IGNORECASE)
            if pat.search(text) or (len(cleaned) >= 8 and cleaned.casefold() in text_folded):
                return gt_key
        elif isinstance(gt_val, (int, float)) and not isinstance(gt_val, bool):
            fval = float(gt_val)
            if abs(fval) >= 1000.0 or (fval != int(fval) and fval != 0.0):
                candidates = {str(gt_val)}
                if isinstance(gt_val, float):
                    candidates.add(f"{gt_val:.2f}")
                    candidates.add(f"{gt_val:,.2f}")
                else:
                    candidates.add(f"{gt_val:,}")
                for cand in candidates:
                    if re.search(rf"(?<!\w){re.escape(cand)}(?!\w)", text):
                        return gt_key

    return None


def _extract_task_family_for_diversity(
    directive: Mapping[str, Any] | None,
    *,
    verifier_id: str | None = None,
) -> str:
    spec = (
        directive.get("spec")
        if isinstance(directive, Mapping) and isinstance(directive.get("spec"), Mapping)
        else {}
    )
    tf = str(spec.get("task_family") or "").strip().lower()
    if tf:
        return tf
    vid = str(verifier_id or "").strip().lower()
    if vid == "latex_ocr_cer.v1":
        return "latex"
    if vid in ("ocr_cer.v1", "multilingual_ocr.v1", "sarvam_ocr.v1"):
        return "page_ocr"
    if vid in ("layout_detection.v1", "layout_detection_f1.v1"):
        return "layout"
    if vid in ("document_fields.v1", "document_fields_with_damage.v1"):
        return "fields"
    return ""


def prompt_diversity_problem(
    prompts: Sequence[str],
    *,
    modality: str | None = None,
    prompt_sources: Sequence[str] | None = None,
    task_families: Sequence[str] | None = None,
    allow_shared_prompt: bool = False,
    is_seal: bool = False,
) -> str | None:
    """Return an actionable error message when a materialized suite repeats boilerplate prompts.

    Rules (R2-F2 & R2-F9):
    - On ``ocr_document`` and ``multimodal_vqa``, checks all newly authored scenarios
      (``prompt_source in {"builder", "default"}``), exempting canonical ``latex`` defaults
      and ``page_ocr`` defaults (at seal time or when ``allow_shared_prompt=True``).
    - On ``speech_asr``, ``procedural_sim``, and hybrid suites, checks builder-supplied
      custom prompts (``prompt_source == "builder"``) while exempting canonical system
      defaults (``prompt_source == "default"``).
    - At seal time (``is_seal=True``), legacy pre-existing scenarios without ``prompt_source``
      metadata (``"legacy"``) are skipped so pre-existing workspaces always reseal cleanly.

    Triggers when:
    - ``len(checked) >= 3`` and 100% share the exact same normalized prompt, OR
    - ``len(checked) >= 4`` and strictly more than half (``> n / 2``) share the exact same
      normalized prompt.
    """
    eff_modality = str(modality or "").strip().lower() or None
    if prompt_sources is None:
        if (
            eff_modality is not None
            and eff_modality not in _PROMPT_DIVERSITY_ENFORCED_MODALITIES
        ):
            return None
        checked_prompts = list(prompts)
    else:
        if len(prompt_sources) != len(prompts):
            raise ValueError("prompt_sources length must match prompts length")
        eff_families = (
            list(task_families)
            if task_families is not None and len(task_families) == len(prompts)
            else [""] * len(prompts)
        )
        checked_prompts = []
        is_visual_doc = (
            eff_modality is None or eff_modality in _PROMPT_DIVERSITY_ENFORCED_MODALITIES
        )
        for p, raw_src, raw_tf in zip(prompts, prompt_sources, eff_families, strict=True):
            src = str(raw_src or "legacy").strip().lower() or "legacy"
            tf = str(raw_tf or "").strip().lower()
            if is_seal and src == "legacy":
                continue
            if is_visual_doc:
                if src == "default":
                    if tf == "latex":
                        continue
                    if tf == "page_ocr" and (is_seal or allow_shared_prompt):
                        continue
                checked_prompts.append(p)
            else:
                # Non-visual modalities (speech_asr, procedural_sim, hybrid): enforce only on
                # builder-supplied custom prompts so system defaults remain valid.
                if src == "builder":
                    checked_prompts.append(p)

    normalized = [_normalize_compare_text(p) for p in checked_prompts]
    total = len(normalized)
    if total < 3:
        return None
    counts = Counter(normalized)
    top_prompt, top_count = counts.most_common(1)[0]
    if (
        prompt_sources is None
        and eff_modality is None
        and _is_exempt_system_default_prompt(top_prompt)
    ):
        return None
    preview = (top_prompt[:90] + "...") if len(top_prompt) > 90 else top_prompt
    if total == 3 and top_count == 3:
        return (
            f"Prompt diversity check failed: all {total} scenarios share the exact same "
            f"prompt ({preview!r}). Supply a unique, domain-authentic top-level `prompt` "
            "for each scenario varying operational framing, role, and task instructions."
        )
    if total >= 4 and top_count > total / 2:
        return (
            f"Prompt diversity check failed: {top_count}/{total} scenarios share the exact same "
            f"prompt ({preview!r}). Supply distinct, scenario-specific top-level `prompt` values "
            "across the suite rather than repeating one boilerplate sentence."
        )
    return None


def _synthesize_passes_when(
    *,
    verifier_id: str,
    directive: Mapping[str, Any],
    brief: str,
    occluded_fields: Sequence[str] = (),
    has_hybrid_world_checks: bool = False,
) -> str:
    """Synthesize a concise, verifier-grounded, INV-2-safe ``Passes when`` criterion.

    Used when a legacy caller or test omits top-level ``passes_when``; NEVER copies ``brief``
    verbatim and NEVER leaks held-out ground-truth values.
    """
    vid = str(verifier_id or "").strip()
    dtype = str(directive.get("type") or "").strip().lower()
    spec = directive.get("spec") if isinstance(directive.get("spec"), Mapping) else {}
    domain = str(spec.get("domain") or spec.get("family") or "").strip().lower()

    if vid == "document_fields_with_damage.v1" or (
        vid == "document_fields.v1" and bool(occluded_fields)
    ):
        base = (
            "Extracts all visible fields accurately and reports null for torn/redacted fields "
            f"({vid})"
        )
    elif vid == "document_fields.v1":
        if dtype == "visual":
            base = (
                "Extracts exact structured JSON fields matching the rendered visual "
                "(document_fields.v1)"
            )
        else:
            base = (
                "Extracts exact structured JSON fields matching the document "
                "(document_fields.v1)"
            )
    elif vid in ("ocr_cer.v1", "sarvam_ocr.v1"):
        base = f"Transcribes visible document text in reading order within CER threshold ({vid})"
    elif vid == "multilingual_ocr.v1":
        base = (
            "Transcribes multilingual document text accurately in reading order within CER "
            "threshold (multilingual_ocr.v1)"
        )
    elif vid in ("layout_detection.v1", "layout_detection_f1.v1"):
        base = f"Localizes all annotated layout regions with accurate labels and bounding boxes ({vid})"
    elif vid == "latex_ocr_cer.v1":
        base = (
            "Transcribes the displayed mathematical equation into canonical LaTeX within CER "
            "threshold (latex_ocr_cer.v1)"
        )
    elif vid == "asr_error_rate.v1":
        base = (
            "Transcribes the target speaker audio accurately within WER threshold "
            "(asr_error_rate.v1)"
        )
    elif vid == "fleurs_asr.v1":
        base = (
            "Transcribes the multilingual speech recording accurately within WER/CER threshold "
            "(fleurs_asr.v1)"
        )
    elif vid == "spoken_entities.v1":
        base = (
            "Extracts canonical final spoken entities accurately after any self-repair "
            "(spoken_entities.v1)"
        )
    elif vid == "bbox_grounding.v1":
        base = (
            "Locates the enabled, unoccluded target UI control inside its bounding box "
            "(bbox_grounding.v1)"
        )
    elif vid == "numeric_answer.v1":
        base = (
            "Computes the exact numeric answer grounded in the visual within tolerance "
            "(numeric_answer.v1)"
        )
    elif vid == "mcq_vqa.v1":
        base = (
            "Selects the single correct multiple-choice option grounded in the visual "
            "(mcq_vqa.v1)"
        )
    elif vid == "descriptive_vqa.v1":
        base = (
            "Answers the visual reasoning question accurately with grounded factual detail "
            "(descriptive_vqa.v1)"
        )
    elif vid == "table_qa.v1":
        base = (
            "Extracts matching table cells with accurate type-aware values within tolerance "
            "(table_qa.v1)"
        )
    elif vid in ("multimodal_composite.v1", "multimodal_vqa.v1"):
        base = f"Satisfies every visual reasoning check accurately within verifier tolerances ({vid})"
    elif vid == "synthetic_dispatch.v1":
        base = (
            "Completes all synthetic evaluation checks accurately within verifier thresholds "
            "(synthetic_dispatch.v1)"
        )
    elif vid == "exact_match.v1":
        base = "Returns the exact expected answer matching the ground truth (exact_match.v1)"
    elif vid == "portsim_berth.v1" or domain == "portsim":
        base = (
            "Schedules all vessels without berth, crane-pool, or storm-window violations near "
            "CP-SAT optimal cost (portsim_berth.v1)"
        )
    elif vid == "airops_recovery.v1" or domain == "airops":
        base = (
            "Recovers disrupted flights respecting airport capacity and crew legality limits "
            "near HiGHS optimal cost (airops_recovery.v1)"
        )
    elif vid == "wordle_exact.v1" or domain == "wordle":
        base = (
            "Deduces the hidden 5-letter target word within 6 guesses respecting mode rules "
            "(wordle_exact.v1)"
        )
    elif vid in ("card_arithmetic.v1", "card_expression_verifier.v1") or domain in (
        "cards",
        "card_arithmetic",
    ):
        base = (
            "Combines every dealt card exactly once with +, -, *, / to reach the exact target "
            "(card_arithmetic.v1)"
        )
    elif vid == "sqlfix_result.v1" or domain == "sqlfix":
        base = (
            "Produces a read-only SQLite query matching exact expected results on visible and "
            "hidden datasets (sqlfix_result.v1)"
        )
    else:
        base = f"Passes all deterministic verification checks ({vid or 'materialized'})"

    if has_hybrid_world_checks:
        base = f"{base}, plus required world-state and tool-call checks"
    if _normalize_compare_text(base) == _normalize_compare_text(brief):
        base = f"{base} — verified deterministically"
    return base


def _write_single_materialized_scenario(
    workspace: Path,
    *,
    key: str,
    name: str,
    brief: str,
    use_case: str,
    tags: list[str],
    split: str,
    must_pass: bool,
    persona: dict[str, Any] | None,
    raw_sub_goals: Sequence[Any],
    directive: dict[str, Any],
    seed: int,
    result: Any,
    passes_when: str | None = None,
    prompt_source: str = "default",
    world_bindings: Mapping[str, Any] | None = None,
    scenario_facts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist media + canonical `scenario.json` + sealed `ground_truth.json` and return INV-2-safe summary."""
    quality = dict(_extract_attr_or_key(result, "quality", {}) or {})
    if quality.get("passed") is not True:
        raise ValueError(
            f"quality gate failed for scenario {key!r}: {json.dumps(quality, sort_keys=True)}"
        )

    raw_media_kind = str(_extract_attr_or_key(result, "media_kind", "") or "").strip().lower()
    media_bytes = _extract_attr_or_key(result, "media_bytes", None)
    if isinstance(media_bytes, bytearray):
        media_bytes = bytes(media_bytes)
    has_media = isinstance(media_bytes, bytes) and len(media_bytes) > 0 and raw_media_kind not in ("", "none")

    media_kind = raw_media_kind if has_media else ""
    media_mime = str(_extract_attr_or_key(result, "media_mime", "") or "") if has_media else ""
    if has_media and not media_mime:
        media_mime = "audio/wav" if media_kind == "audio" else "image/png"
    media_filename = _media_filename(media_kind, media_mime) if has_media else ""
    media_path = f"{SCENARIOS}/{key}/{media_filename}" if has_media else ""
    media_artifact_id = sha256_prefixed(media_bytes) if has_media and media_bytes is not None else ""

    raw_gt = _extract_attr_or_key(result, "ground_truth", {})
    ground_truth: dict[str, Any] = (
        dict(raw_gt) if isinstance(raw_gt, Mapping) else {"value": raw_gt}
    )

    # Mode 5 (Hybrid Multimodal + Stateful Tool World): generate deterministic Postgres
    # seed rows and private expected_state / expected_calls from the EXACT scenario_facts
    # that produced the media, then verify cross-artifact consistency before writing.
    seed_sql = ""
    canonical_facts: dict[str, Any] = {}
    planned_setup_rows: list[dict[str, Any]] = []
    has_hybrid_bindings = isinstance(world_bindings, Mapping) and bool(
        world_bindings.get("tables")
        or world_bindings.get("expected_state_checks")
        or world_bindings.get("expected_state")
        or world_bindings.get("expected_calls")
    )
    if has_hybrid_bindings and world_bindings is not None:
        canonical_facts = _extract_scenario_facts_from_gt(ground_truth, scenario_facts)
        spec_inner = directive.get("spec") if isinstance(directive.get("spec"), Mapping) else {}
        ws_cfg = _load_materialization_config(workspace)
        eff_field_schema = (
            spec_inner.get("field_schema")
            if isinstance(spec_inner.get("field_schema"), Mapping) and spec_inner["field_schema"]
            else (
                ws_cfg.get("field_schema")
                if isinstance(ws_cfg.get("field_schema"), Mapping) and ws_cfg["field_schema"]
                else None
            )
        )
        if split == "test":
            test_binding_leaks = validate_test_split_world_bindings(
                split=split,
                scenario_facts=canonical_facts,
                world_bindings=world_bindings,
                ground_truth=ground_truth,
                field_schema=eff_field_schema,
                sub_goals=raw_sub_goals,
                scenario_key=key,
            )
            if test_binding_leaks:
                raise ValueError("; ".join(test_binding_leaks))
        planned_setup_rows, injected_discrepancies = _plan_hybrid_seed_rows(
            canonical_facts, world_bindings, scenario_key=key
        )
        seed_sql = generate_hybrid_world_seed_sql(
            canonical_facts, world_bindings, scenario_key=key
        )
        expected_state = _resolve_hybrid_predicates(
            canonical_facts,
            world_bindings.get("expected_state_checks")
            or world_bindings.get("expected_state"),
        )
        expected_calls = _resolve_hybrid_predicates(
            canonical_facts,
            world_bindings.get("expected_calls"),
        )
        if expected_state:
            ground_truth["expected_state"] = expected_state
        if expected_calls:
            ground_truth["expected_calls"] = expected_calls
        if injected_discrepancies:
            ground_truth["injected_discrepancies"] = injected_discrepancies
        if split == "test" and seed_sql:
            seed_leaks = check_hybrid_seed_sql_test_leak(
                seed_sql=seed_sql,
                ground_truth=ground_truth,
                split=split,
                scenario_key=key,
                world_bindings=world_bindings,
                scenario_facts=canonical_facts,
                field_schema=eff_field_schema,
                sub_goals=raw_sub_goals,
            )
            if seed_leaks:
                raise ValueError("; ".join(seed_leaks))
        consistency = verify_hybrid_fact_consistency(
            canonical_facts,
            seed_sql,
            ground_truth,
            world_bindings=world_bindings,
        )
        if not consistency["consistent"]:
            raise ValueError(
                f"hybrid fact consistency failed for scenario {key!r}: "
                + "; ".join(consistency["mismatches"])
            )
    elif str(directive.get("type") or "").strip().lower() == "document":
        # P0-4 + P0-2 (INV-2): When no explicit world_bindings are configured on a hybrid workspace
        # containing ERP DB tables (purchase_orders / vendors / posted_invoices), automatically
        # synthesize intent-aware scenario seed rows on `train` split, and on `test` split seed
        # ONLY INV-2-safe PO-side world truth (demoting `po_number` to `world_lookup_keys` when not
        # explicitly graded, and stripping all held-out OCR fields so zero graded GT leaks into setup.py).
        auto_facts = _extract_scenario_facts_from_gt(ground_truth, scenario_facts)
        candidate_rows = _synthesize_auto_hybrid_seed_rows(
            workspace,
            canonical_facts=auto_facts,
            scenario_key=key,
            name=name,
            brief=brief,
            tags=tags,
            use_case=use_case,
            passes_when=passes_when,
        )
        if candidate_rows and split == "test":
            spec_inner_auto = directive.get("spec") if isinstance(directive.get("spec"), Mapping) else {}
            ws_cfg_auto = _load_materialization_config(workspace)
            eff_schema_auto = (
                spec_inner_auto.get("field_schema")
                if isinstance(spec_inner_auto.get("field_schema"), Mapping) and spec_inner_auto["field_schema"]
                else (
                    ws_cfg_auto.get("field_schema")
                    if isinstance(ws_cfg_auto.get("field_schema"), Mapping) and ws_cfg_auto["field_schema"]
                    else None
                )
            )
            gt_fields_mut = ground_truth.get("fields")
            if (
                isinstance(gt_fields_mut, Mapping)
                and "po_number" in gt_fields_mut
                and gt_fields_mut.get("po_number") is not None
                and not _is_field_explicitly_graded(
                    "po_number",
                    field_schema=eff_schema_auto,
                    sub_goals=raw_sub_goals,
                    ground_truth=ground_truth,
                )
            ):
                new_fields = dict(gt_fields_mut)
                demoted_po = str(new_fields.pop("po_number")).strip()
                ground_truth["fields"] = new_fields
                lookup_map = (
                    dict(ground_truth["world_lookup_keys"])
                    if isinstance(ground_truth.get("world_lookup_keys"), Mapping)
                    else {}
                )
                lookup_map["po_number"] = demoted_po
                ground_truth["world_lookup_keys"] = lookup_map
                ground_truth["po_number"] = demoted_po
                if isinstance(ground_truth.get("field_types"), Mapping):
                    ft_copy = dict(ground_truth["field_types"])
                    ft_copy.pop("po_number", None)
                    ground_truth["field_types"] = ft_copy
                if isinstance(ground_truth.get("field_pages"), Mapping):
                    fp_copy = dict(ground_truth["field_pages"])
                    fp_copy.pop("po_number", None)
                    ground_truth["field_pages"] = fp_copy
            _, graded_gt_auto = _collect_graded_gt_fields(
                ground_truth, field_schema=eff_schema_auto, sub_goals=raw_sub_goals
            )
            auto_intent = _classify_hybrid_invoice_intent(
                name=name,
                key=key,
                brief=brief,
                tags=tags,
                use_case=use_case,
                passes_when=passes_when,
            )
            auto_schema = _discover_hybrid_world_schema(workspace)
            table_req_cols = {
                tname: set(meta.get("required_columns") or ())
                for tname, meta in auto_schema.items()
            }
            planned_setup_rows = _sanitize_test_split_auto_hybrid_rows(
                candidate_rows,
                graded_gt=graded_gt_auto,
                scenario_key=key,
                po_number=str(auto_facts.get("po_number") or "").strip(),
                intent=auto_intent,
                table_required_cols=table_req_cols,
            )
        else:
            planned_setup_rows = candidate_rows

    # R2-P0-1: Inject a 128-bit cryptographic nonce keyed by the private workspace seal secret
    # into private `ground_truth` before hashing so low-entropy spaces (e.g. 5-letter Wordle words)
    # can NEVER be offline dictionary brute-forced from public `scenario.json["ground_truth_digest"]`.
    if "_gt_nonce" not in ground_truth:
        ground_truth["_gt_nonce"] = hmac.new(
            _workspace_seal_secret(workspace),
            f"gt_nonce:{key}:{split}:{seed}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]

    gt_bytes = _canonical_json_bytes(ground_truth)
    ground_truth_digest = sha256_prefixed(gt_bytes)

    verifier_id = str(_extract_attr_or_key(result, "verifier_id", "") or "").strip()
    if not verifier_id:
        raise ValueError(f"materializer returned empty verifier_id for scenario {key!r}")
    prompt = str(_extract_attr_or_key(result, "prompt", "") or "").strip() or brief

    sub_goal_names = _parse_and_upsert_sub_goals(
        workspace, raw_sub_goals, verifier_id=verifier_id
    )
    if not sub_goal_names:
        sub_goal_names = _parse_and_upsert_sub_goals(
            workspace, [verifier_id], verifier_id=verifier_id
        )

    scenario_dir = workspace / SCENARIOS / key
    checks_dir = scenario_dir / "checks"
    checks_dir.mkdir(parents=True, exist_ok=True)

    # Write media bytes if present (atomic, no symlink following).
    if has_media and media_bytes is not None:
        _atomic_write_bytes_nofollow(scenario_dir / media_filename, media_bytes, mode=0o644)

    # Multi-page document support (Option 2): write page_1.png .. page_N.png and optional
    # document.pdf strictly under scenarios/<key>/, capped at MAX_MEDIA_PAGES.
    raw_media_pages = _extract_attr_or_key(result, "media_pages", None)
    pdf_bytes = _extract_attr_or_key(result, "pdf_bytes", None)
    if isinstance(pdf_bytes, bytearray):
        pdf_bytes = bytes(pdf_bytes)
    public_media_pages: list[dict[str, Any]] = []
    written_page_files: set[str] = set()
    seen_page_numbers: set[int] = set()
    if (
        isinstance(raw_media_pages, Sequence)
        and not isinstance(raw_media_pages, (str, bytes))
        and len(raw_media_pages) > 1
    ):
        for idx, page_item in enumerate(raw_media_pages[:MAX_MEDIA_PAGES]):
            if not isinstance(page_item, Mapping):
                continue
            p_bytes = page_item.get("media_bytes")
            if isinstance(p_bytes, bytearray):
                p_bytes = bytes(p_bytes)
            if not isinstance(p_bytes, bytes) or not p_bytes:
                continue
            raw_pnum = page_item.get("page_number")
            page_num = (
                int(raw_pnum)
                if type(raw_pnum) is int and 1 <= raw_pnum <= MAX_MEDIA_PAGES
                else (idx + 1)
            )
            if page_num in seen_page_numbers:
                raise ValueError(f"duplicate page_number {page_num} in media_pages")
            seen_page_numbers.add(page_num)
            p_mime = _normalize_media_page_mime(page_item.get("media_mime"))
            p_kind = str(page_item.get("media_kind") or "image").strip().lower() or "image"
            if p_kind != "image":
                raise ValueError(f"media_pages[{idx}] media_kind must be 'image', got {p_kind!r}")
            p_ext = ".jpg" if p_mime == "image/jpeg" else (".webp" if p_mime == "image/webp" else ".png")
            p_fname = f"page_{page_num}{p_ext}"
            _atomic_write_bytes_nofollow(scenario_dir / p_fname, p_bytes, mode=0o644)
            written_page_files.add(p_fname)
            public_media_pages.append(
                {
                    "page_number": page_num,
                    "media_artifact_id": sha256_prefixed(p_bytes),
                    "media_path": f"{SCENARIOS}/{key}/{p_fname}",
                    "media_mime": p_mime,
                    "media_kind": "image",
                }
            )
    for stale_page in scenario_dir.glob("page_*.*"):
        if stale_page.name not in written_page_files:
            stale_page.unlink(missing_ok=True)

    pdf_rel_path = ""
    pdf_sha256 = ""
    pdf_dest = scenario_dir / "document.pdf"
    if len(public_media_pages) > 1 and isinstance(pdf_bytes, bytes) and len(pdf_bytes) > 0:
        if not pdf_bytes.startswith(b"%PDF-"):
            raise ValueError(f"scenario {key!r}: pdf_bytes must start with %PDF- magic header")
        _atomic_write_bytes_nofollow(pdf_dest, pdf_bytes, mode=0o644)
        pdf_rel_path = f"{SCENARIOS}/{key}/document.pdf"
        pdf_sha256 = sha256_prefixed(pdf_bytes)
    else:
        pdf_dest.unlink(missing_ok=True)

    # Write sealed ground_truth.json in the workspace scenario dir (moved to suite private/ during seal_design).
    (scenario_dir / "ground_truth.json").write_bytes(gt_bytes)

    # Persist per-scenario hybrid seed SQL and refresh combined workspace/world_seed.sql.
    if seed_sql:
        (scenario_dir / HYBRID_WORLD_SEED_FILE).write_text(seed_sql, encoding="utf-8")
        _refresh_combined_world_seed_sql(workspace)
    else:
        (scenario_dir / HYBRID_WORLD_SEED_FILE).unlink(missing_ok=True)

    # For held-out `test` scenarios OR hybrid scenarios (carrying private scenario_facts),
    # archive the full original spec (+ scenario_facts) under `private/specs/<key>.json`
    # (mode 0600) and stage a private copy for `verify_and_package_materialized_suite` relocation,
    # while writing ONLY the INV-2-safe public spec into `scenario.json`.
    public_spec = _public_materialization_spec_for_split(directive, split)
    public_quality = _sanitize_public_quality(quality, split=split)
    private_spec_payload: dict[str, Any] = dict(directive)
    if canonical_facts:
        private_spec_payload["scenario_facts"] = canonical_facts
    if has_hybrid_bindings and world_bindings is not None:
        private_spec_payload["world_bindings"] = dict(world_bindings)
    if split == "test" or has_hybrid_bindings:
        _atomic_write_json(
            workspace / PRIVATE_SPECS_DIR / f"{key}.json",
            private_spec_payload,
            mode=0o600,
        )
        _atomic_write_json(
            scenario_dir / _PRIVATE_SPEC_STAGING_FILE,
            private_spec_payload,
            mode=0o600,
        )
    else:
        (scenario_dir / _PRIVATE_SPEC_STAGING_FILE).unlink(missing_ok=True)

    # Write setup.py (real deterministic world seeding for hybrid scenarios, EMPTY_SETUP otherwise),
    # ready.py, and any deterministic Python check files.
    # P0-2: Defense-in-depth INV-2 check on test-split setup.py before writing!
    setup_source = _render_hybrid_setup_py(planned_setup_rows) if planned_setup_rows else EMPTY_SETUP
    if split == "test" and not is_empty_setup_source(setup_source):
        setup_spec_inner = directive.get("spec") if isinstance(directive.get("spec"), Mapping) else {}
        setup_ws_cfg = _load_materialization_config(workspace)
        setup_eff_schema = (
            setup_spec_inner.get("field_schema")
            if isinstance(setup_spec_inner.get("field_schema"), Mapping) and setup_spec_inner["field_schema"]
            else (
                setup_ws_cfg.get("field_schema")
                if isinstance(setup_ws_cfg.get("field_schema"), Mapping) and setup_ws_cfg["field_schema"]
                else None
            )
        )
        setup_leaks = check_hybrid_setup_py_test_leak(
            setup_source=setup_source,
            ground_truth=ground_truth,
            split=split,
            scenario_key=key,
            field_schema=setup_eff_schema,
            sub_goals=raw_sub_goals,
        )
        if setup_leaks:
            if has_hybrid_bindings:
                raise ValueError("; ".join(setup_leaks))
            setup_source = EMPTY_SETUP
    (scenario_dir / "setup.py").write_text(setup_source, encoding="utf-8")
    (scenario_dir / "ready.py").write_text(EMPTY_READY, encoding="utf-8")
    catalogue = load_catalogue(workspace)
    wanted_checks: set[str] = set()
    for sg_name in sub_goal_names:
        sg = catalogue.named(sg_name)
        if sg is not None and sg.deterministic():
            filename = f"{sg_name}.py"
            wanted_checks.add(filename)
            (checks_dir / filename).write_text(check_file(sg), encoding="utf-8")
    for stale in checks_dir.glob("*.py"):
        if stale.name not in wanted_checks:
            stale.unlink()

    occluded_fields = _extract_occluded_fields(result)
    public_metadata = _sanitize_public_metadata(
        _extract_attr_or_key(result, "metadata", {}), split=split
    )
    if occluded_fields:
        public_metadata["occluded_fields"] = occluded_fields
    sample_rate = _extract_attr_or_key(result, "sample_rate", None)
    if sample_rate is not None:
        public_metadata["sample_rate"] = sample_rate
    if len(public_media_pages) > 1:
        public_metadata["page_count"] = len(public_media_pages)
    if pdf_rel_path:
        public_metadata["pdf_path"] = pdf_rel_path
        public_metadata["pdf_sha256"] = pdf_sha256
    public_metadata["prompt_source"] = (
        "builder" if str(prompt_source or "").strip().lower() == "builder" else "default"
    )
    # INV-2: Never expose raw deterministic seed on held-out `test` split, Wordle, or AirOps tasks.
    if split != "test" and str(public_metadata.get("domain") or "").lower() not in (
        "wordle",
        "airops",
    ):
        public_metadata["seed"] = seed

    cleaned_passes_when = str(passes_when or "").strip()
    if cleaned_passes_when:
        if _normalize_compare_text(cleaned_passes_when) == _normalize_compare_text(brief):
            raise ValueError(
                f"scenario {name!r}: 'passes_when' must be distinct from 'brief' — write a "
                "concise testable pass condition describing what the agent must produce or do to pass."
            )
        if split == "test":
            if leaked_key := _find_leaked_prose_gt_key(cleaned_passes_when, ground_truth):
                raise ValueError(
                    f"scenario {name!r}: INV-2 holdout violation — test-split 'passes_when' "
                    f"leaks ground-truth value for {leaked_key!r}. Describe the pass rule "
                    "without embedding held-out ground-truth answers."
                )
        effective_tests = cleaned_passes_when
    else:
        effective_tests = _synthesize_passes_when(
            verifier_id=verifier_id,
            directive=directive,
            brief=brief,
            occluded_fields=occluded_fields,
            has_hybrid_world_checks=bool(
                has_hybrid_bindings
                and isinstance(world_bindings, Mapping)
                and (
                    world_bindings.get("expected_state_checks")
                    or world_bindings.get("expected_state")
                    or world_bindings.get("expected_calls")
                )
            ),
        )
    for field_label, prose_val in _iter_public_wordle_text_fields(
        {
            "name": name,
            "brief": brief,
            "description": brief,
            "use_case": use_case,
            "tags": tags,
            "instruction": prompt,
            "tests": effective_tests,
        }
    ):
        if leaked_wordle := _find_wordle_prose_leak(prose_val, ground_truth):
            raise ValueError(
                f"scenario {name!r}: RC-13 Wordle leak violation — {field_label!r} leaks "
                f"{leaked_wordle!r} (Wordle family/suffix hints like _ATCH/-ATCH/ends in ATCH/"
                "rhymes with ... and target words are forbidden on ALL splits)."
            )
    if split == "test":
        if leaked_prompt_key := _find_leaked_prose_gt_key(prompt, ground_truth):
            raise ValueError(
                f"scenario {name!r}: INV-2 holdout violation — test-split 'prompt' "
                f"leaks ground-truth value for {leaked_prompt_key!r}. Write a task "
                "instruction without embedding held-out ground-truth answers."
            )

    # Canonical scenario.json following the locked Platform Wave 3 contract (ZERO raw GT!).
    scenario_doc: dict[str, Any] = {
        "key": key,
        "scenario_key": key,
        "name": name,
        "brief": brief,
        "description": brief,
        "use_case": use_case,
        "tags": list(tags),
        "keywords": list(tags),
        "split": split,
        "must_pass": bool(must_pass),
        "persona": dict(persona) if isinstance(persona, Mapping) else None,
        "sub_goals": list(sub_goal_names),
        "instruction": prompt,
        "tests": effective_tests,
        "materialization_spec": public_spec,
        "media_artifact_id": media_artifact_id,
        "media_kind": media_kind,
        "media_mime": media_mime,
        "media_path": media_path,
        "ground_truth_digest": ground_truth_digest,
        "verifier_id": verifier_id,
        "quality": public_quality,
        "metadata": public_metadata,
    }
    if len(public_media_pages) > 1:
        scenario_doc["media_pages"] = public_media_pages
    _atomic_write_json(scenario_dir / "scenario.json", scenario_doc)

    # Stage A/B/C pre-seal alignment audit (INV-2 safe: zero raw GT serialized into report).
    from .alignment_gate import ALIGNMENT_REPORT_FILENAME, audit_materialized_scenario  # noqa: PLC0415

    alignment_report = audit_materialized_scenario(scenario_doc, ground_truth, world_dir=workspace)
    _atomic_write_json(scenario_dir / ALIGNMENT_REPORT_FILENAME, alignment_report.to_dict())

    # Refresh scenarios.json index.
    write_index(read_all(workspace), workspace)

    # INV-2: return clean summary — NEVER return raw ground truth (especially on test split!).
    summary: dict[str, Any] = {
        "ok": True,
        "scenario_key": key,
        "name": name,
        "use_case": use_case,
        "split": split,
        "must_pass": bool(must_pass),
        "media_artifact_id": media_artifact_id,
        "media_kind": media_kind,
        "media_mime": media_mime,
        "media_path": media_path,
        "verifier_id": verifier_id,
        "quality": public_quality,
        "alignment": {
            "blocked": alignment_report.blocked,
            "blocking_check_ids": list(alignment_report.blocking_check_ids),
            "summary": alignment_report.summary,
        },
        "ground_truth_digest": ground_truth_digest,
        "sub_goals": list(sub_goal_names),
    }
    if len(public_media_pages) > 1:
        summary["media_pages"] = public_media_pages
        summary["page_count"] = len(public_media_pages)
    if pdf_rel_path:
        summary["pdf_path"] = pdf_rel_path
    if occluded_fields:
        summary["occluded_fields"] = occluded_fields
    return summary


_SAMPLE_IMAGE_EXTS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
)
_SAMPLE_AUDIO_EXTS: frozenset[str] = frozenset({".wav", ".wave"})

_DOCUMENT_EXTRA_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "family",
        "language",
        "difficulty",
        "template_variant",
        "field_overrides",
        "field_schema",
        "perturb_profile",
        "width",
        "height",
        "task_family",
        "prompt",
        "deadline_seconds",
        "max_retries",
        "max_destroyed_fraction",
        "page_count",
        "n_items",
        "line_count",
        "inter_state",
        "vendor_state_code",
        "buyer_state_code",
        "state_codes",
        "reverse_charge",
    }
)
_UTTERANCE_EXTRA_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "domain",
        "language",
        "difficulty",
        "mode",
        "speakers",
        "n_turns",
        "hard_content_category",
        "include_barge_in",
        "include_repair",
        "include_crosstalk",
        "telephony",
        "tts_backend",
        "tts_prefer",
        "prefer_tts_backend",
        "strict_tts",
        "voice",
        "acoustic_profile",
        "field_schema",
        "prompt",
        "target_sample_rate",
        "max_retries",
    }
)
_VISUAL_TOP_LEVEL_EXTRA_KEYS: frozenset[str] = frozenset(
    {
        "chart_type",
        "screen_type",
        "layout_variant",
        "qa_types",
        "ui_task_types",
        "task_type",
        "panels",
        "has_footnote",
        "target_label",
        "target_controls",
        "overlays",
        "disabled_lookalike",
        "viewport",
        "viewport_preset",
        "skin",
        "series_names",
        "verifier_id",
        "max_questions",
        "difficulty",
        "language",
        "field_schema",
        "width",
        "height",
        "viewport_width",
        "viewport_height",
        "prompt",
        "max_retries",
    }
)
_PROCEDURAL_TOP_LEVEL_EXTRA_KEYS: frozenset[str] = frozenset(
    {
        "domain",
        "difficulty_tier",
        "operational_brief",
        "prompt",
    }
)


def _discover_workspace_samples(workspace: Path, *, modality: str) -> list[Path]:
    """Locate uploaded sample media files beside `workspace` without storing paths in config."""
    from .documents import parsed_root

    if modality == "speech_asr":
        wanted_exts = _SAMPLE_AUDIO_EXTS
    elif modality in ("ocr_document", "multimodal_vqa"):
        wanted_exts = _SAMPLE_IMAGE_EXTS
    else:
        return []

    candidate_dirs: list[Path] = []
    pointer = parsed_root(workspace) / ".documents-dir"
    if pointer.is_file():
        try:
            raw = pointer.read_text(encoding="utf-8").strip()
            if raw:
                candidate_dirs.append(Path(raw))
        except OSError:
            pass
    default_docs = Path(workspace).parent / "documents"
    if default_docs not in candidate_dirs:
        candidate_dirs.append(default_docs)

    seen: set[Path] = set()
    samples: list[Path] = []
    for folder in candidate_dirs:
        if not folder.is_dir():
            continue
        for entry in sorted(folder.iterdir()):
            if not entry.is_file() or entry.is_symlink():
                continue
            if entry.suffix.lower() not in wanted_exts:
                continue
            resolved = entry.resolve()
            if resolved not in seen:
                seen.add(resolved)
                samples.append(entry)
    return samples


def _load_materialization_config(workspace: Path) -> dict[str, Any]:
    path = Path(workspace) / MATERIALIZATION_CONFIG
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _apply_materialization_config_defaults(
    directive: dict[str, Any],
    config: Mapping[str, Any],
    *,
    modality: str,
) -> dict[str, Any]:
    """Apply defaults from `materialization_config.json` when omitted by a scenario spec.

    Scenario-level fields ALWAYS win over workspace config defaults. Re-validates INV-1
    and TTS backend policies on the merged directive.
    """
    if not config:
        return directive
    cfg_dtype = config.get("directive_type")
    dtype = str(directive.get("type") or "")
    speech_dtype_match = cfg_dtype == "utterance" and dtype == "dialogue"
    if cfg_dtype and cfg_dtype != dtype and not speech_dtype_match:
        return directive

    spec = dict(directive.get("spec") or {})
    default_difficulty = config.get("default_difficulty")
    if isinstance(default_difficulty, str) and default_difficulty.strip():
        if dtype == "procedural_task":
            if "difficulty_tier" not in spec and "difficulty" not in spec:
                spec["difficulty_tier"] = default_difficulty.strip()
        elif "difficulty" not in spec:
            spec["difficulty"] = default_difficulty.strip()

    cfg_schema = config.get("field_schema")
    if (
        dtype in ("document", "utterance", "dialogue", "visual")
        and isinstance(cfg_schema, Mapping)
        and cfg_schema
        and not spec.get("field_schema")
    ):
        spec["field_schema"] = dict(cfg_schema)

    if dtype == "document":
        default_scan = config.get("default_scan_profile")
        if (
            isinstance(default_scan, str)
            and default_scan.strip()
            and "perturb_profile" not in spec
        ):
            spec["perturb_profile"] = default_scan.strip()
    elif dtype in ("utterance", "dialogue"):
        default_acoustic = config.get("default_acoustic_profile")
        if (
            isinstance(default_acoustic, str)
            and default_acoustic.strip()
            and "acoustic_profile" not in spec
            and "perturb_profile" not in spec
        ):
            spec["acoustic_profile"] = default_acoustic.strip()
        target_sr = config.get("target_sample_rate")
        if (
            target_sr is not None
            and not isinstance(target_sr, bool)
            and isinstance(target_sr, int)
            and "target_sample_rate" not in spec
        ):
            spec["target_sample_rate"] = int(target_sr)
        cfg_tts = config.get("tts_backend")
        if isinstance(cfg_tts, str) and cfg_tts.strip() and "tts_backend" not in spec:
            spec["tts_backend"] = cfg_tts.strip()

    cfg_extra = config.get("extra")
    if isinstance(cfg_extra, Mapping) and cfg_extra:
        if dtype == "visual":
            existing_extra = (
                dict(spec["extra"]) if isinstance(spec.get("extra"), Mapping) else {}
            )
            merged_extra = {**dict(cfg_extra), **existing_extra}
            spec["extra"] = merged_extra
            for key, val in cfg_extra.items():
                if key in _VISUAL_TOP_LEVEL_EXTRA_KEYS and key not in spec:
                    spec[key] = val
        elif dtype == "document":
            for key, val in cfg_extra.items():
                if key in _DOCUMENT_EXTRA_ALLOWED_KEYS and key not in spec:
                    spec[key] = val
        elif dtype in ("utterance", "dialogue"):
            if (
                "sample_rate" in cfg_extra
                and "target_sample_rate" not in spec
                and isinstance(cfg_extra["sample_rate"], int)
                and not isinstance(cfg_extra["sample_rate"], bool)
            ):
                spec["target_sample_rate"] = int(cfg_extra["sample_rate"])
            for key, val in cfg_extra.items():
                if key in _UTTERANCE_EXTRA_ALLOWED_KEYS and key not in spec:
                    spec[key] = val
        elif dtype == "procedural_task":
            existing_params = (
                dict(spec["parameters"])
                if isinstance(spec.get("parameters"), Mapping)
                else {}
            )
            param_defaults: dict[str, Any] = {}
            for key, val in cfg_extra.items():
                if key in _PROCEDURAL_TOP_LEVEL_EXTRA_KEYS:
                    if key not in spec:
                        spec[key] = val
                elif key not in existing_params:
                    param_defaults[key] = val
            if param_defaults:
                spec["parameters"] = {**param_defaults, **existing_params}

    merged = {"type": dtype, "spec": spec}
    validate_materialization_spec_inv1(merged)
    if modality == "speech_asr":
        if refusal := validate_tts_backend_in_mapping(merged):
            raise ValueError(refusal)
    return merged


def configure_materialization_workspace(
    workspace: Path,
    *,
    design_name: str,
    modality: str,
    args: Mapping[str, Any],
    samples: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Validate and persist `materialization_config.json`, returning mutation catalog + HTML skeleton."""
    if modality not in SYNTHETIC_MODALITIES:
        raise ValueError(
            f"configure_materialization is only available for synthetic modalities "
            f"({', '.join(sorted(SYNTHETIC_MODALITIES))}), not {modality!r}"
        )
    domain = str(args.get("domain") or "").strip()
    if not domain:
        raise ValueError("domain is required and must be a non-empty string")
    extra_families_from_domain: list[str] = []
    if modality == "ocr_document":
        variant_to_family = _document_variant_to_family()
        dom_key = domain.lower().replace("-", "_").replace(" ", "_")
        if dom_key in variant_to_family:
            extra_families_from_domain = [domain]
            domain = variant_to_family[dom_key]
    if modality == "speech_asr":
        if refusal := validate_tts_backend_in_mapping(args):
            raise ValueError(refusal)

    config: dict[str, Any] = {
        "schema_version": "futureagi.materialization-config.v1",
        "modality": modality,
        "directive_type": MODALITY_TO_DIRECTIVE_TYPE[modality],
        "domain": domain,
    }
    if extra_families_from_domain and not args.get("families"):
        config["families"] = extra_families_from_domain
    for opt_key in (
        "families",
        "languages",
        "voices",
        "tts_backend",
        "allow_training_with_cloud_tts",
        "allow_shared_prompt",
        "solver",
        "default_scan_profile",
        "default_acoustic_profile",
        "target_sample_rate",
        "default_difficulty",
        "field_schema",
        "mutations",
        "world_bindings",
        "extra",
    ):
        if opt_key in args and args[opt_key] is not None:
            config[opt_key] = args[opt_key]
    if "world_bindings" in config:
        validate_world_bindings(config["world_bindings"])
    if "languages" not in config:
        config["languages"] = ["en"]

    # Prefill style profiles & target_sample_rate from uploaded samples via infer_synth_spec()
    # when not explicitly overridden by the designer (zero sample paths/bytes enter config: INV-1).
    sample_candidates = (
        [Path(s) for s in samples]
        if samples is not None
        else _discover_workspace_samples(workspace, modality=modality)
    )
    supported_exts = (
        _SAMPLE_AUDIO_EXTS if modality == "speech_asr" else _SAMPLE_IMAGE_EXTS
    )
    usable_samples = [
        p
        for p in sample_candidates
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in supported_exts
    ]
    inferred_sample_count = 0
    if usable_samples and modality in ("ocr_document", "speech_asr"):
        from ...synth.infer import infer_synth_spec

        try:
            inferred = infer_synth_spec(
                samples=usable_samples,
                modality=modality,
                domain=domain,
            )
            inferred_sample_count = len(usable_samples)
            if modality == "ocr_document":
                if not config.get("default_scan_profile"):
                    config["default_scan_profile"] = inferred.perturb_profile
            elif modality == "speech_asr":
                if not config.get("default_acoustic_profile"):
                    config["default_acoustic_profile"] = inferred.perturb_profile
                inferred_sr = (inferred.extra or {}).get("sample_rate")
                if config.get("target_sample_rate") is None and isinstance(
                    inferred_sr, int
                ):
                    config["target_sample_rate"] = int(inferred_sr)
        except (OSError, ValueError):
            inferred_sample_count = 0

    validate_materialization_spec_inv1(config, path="materialization_config")
    _atomic_write_json(workspace / MATERIALIZATION_CONFIG, config)
    ensure_materialization_world(
        workspace,
        design_name,
        world_bindings=config.get("world_bindings")
        if isinstance(config.get("world_bindings"), Mapping)
        else None,
    )

    response: dict[str, Any] = {
        "ok": True,
        "config_path": MATERIALIZATION_CONFIG,
        "modality": modality,
        "config": config,
        "mutation_catalog": MUTATION_CATALOGS[modality],
    }
    if inferred_sample_count > 0:
        response["inferred_from_samples_count"] = inferred_sample_count
    if modality == "ocr_document":
        response["html_data_gt_skeleton"] = HTML_DATA_GT_SKELETON
    elif modality == "multimodal_vqa":
        response["html_data_gt_skeleton"] = VISUAL_DATA_GT_SKELETON
    return response


_HUMANIZE_ACRONYMS = {
    "gst": "GST",
    "gstin": "GSTIN",
    "cgst": "CGST",
    "sgst": "SGST",
    "igst": "IGST",
    "inr": "INR",
    "usd": "USD",
    "eur": "EUR",
    "b2b": "B2B",
    "ap": "AP",
    "po": "PO",
    "kyc": "KYC",
    "pan": "PAN",
    "ocr": "OCR",
    "asr": "ASR",
    "vqa": "VQA",
    "ivr": "IVR",
    "otp": "OTP",
    "upi": "UPI",
    "voip": "VoIP",
    "snr": "SNR",
    "dpi": "DPI",
    "ui": "UI",
    "saas": "SaaS",
    "kpi": "KPI",
    "arr": "ARR",
    "mrr": "MRR",
    "cac": "CAC",
    "sla": "SLA",
    "p99": "p99",
    "p1": "P1",
    "ci": "CI",
    "cd": "CD",
    "pos": "POS",
    "pdf": "PDF",
    "html": "HTML",
    "wbc": "WBC",
    "hba1c": "HbA1c",
    "stem": "STEM",
    "latex": "LaTeX",
    "8khz": "8kHz",
    "gt": "GT",
}


def _humanize_scenario_name(raw_name: str) -> str:
    """Turn a raw snake_case/kebab-case scenario key into a crisp human Title Case label."""
    cleaned = raw_name.strip()
    if not cleaned or " " in cleaned or not ("_" in cleaned or "-" in cleaned):
        return cleaned
    parts = [p for p in re.split(r"[_-]+", cleaned) if p]
    if not parts:
        return cleaned
    rendered = []
    for idx, part in enumerate(parts):
        low = part.lower()
        if low in _HUMANIZE_ACRONYMS:
            rendered.append(_HUMANIZE_ACRONYMS[low])
        elif idx > 0 and low in {"and", "or", "on", "of", "in", "for", "with", "to", "vs"}:
            rendered.append(low)
        else:
            rendered.append(part.capitalize())
    return " ".join(rendered)


def _parse_scenario_request(
    design_name: str,
    modality: str,
    args: Mapping[str, Any],
    *,
    seal_secret_tag: str = "",
) -> dict[str, Any]:
    raw_name = str(args.get("name") or "").strip()
    if not raw_name:
        raise ValueError("scenario 'name' is required")
    brief = str(args.get("brief") or args.get("description") or "").strip()
    if not brief:
        raise ValueError(f"scenario {raw_name!r}: 'brief' is required")
    raw_top_prompt = args.get("prompt")
    if raw_top_prompt is not None and not isinstance(raw_top_prompt, str):
        raise ValueError(f"scenario {raw_name!r}: 'prompt' must be a string")
    top_prompt = raw_top_prompt.strip() if isinstance(raw_top_prompt, str) else ""
    if top_prompt:
        validate_materialization_spec_inv1(top_prompt, path=f"{raw_name}.prompt")
    raw_passes_when = (
        args.get("passes_when") if "passes_when" in args else args.get("tests")
    )
    if raw_passes_when is not None and not isinstance(raw_passes_when, str):
        raise ValueError(f"scenario {raw_name!r}: 'passes_when' must be a string")
    passes_when = raw_passes_when.strip() if isinstance(raw_passes_when, str) else ""
    if passes_when and _normalize_compare_text(passes_when) == _normalize_compare_text(brief):
        raise ValueError(
            f"scenario {raw_name!r}: 'passes_when' must be distinct from 'brief' — write a "
            "concise testable pass condition describing what the agent must produce or do to pass."
        )
    use_case = str(args.get("use_case") or "").strip()
    if not use_case:
        raise ValueError(f"scenario {raw_name!r}: 'use_case' is required")
    split = normalize_split(args.get("split"), default="train")
    raw_key = str(args.get("scenario_key") or args.get("key") or "").strip()
    key = raw_key if raw_key and plain_name(raw_key) else scenario_slug(raw_name)
    name = _humanize_scenario_name(raw_name)
    if not plain_name(key):
        raise ValueError(f"scenario key {key!r} must be a plain path segment")
    tags_raw = args.get("tags") or []
    if not isinstance(tags_raw, Sequence) or isinstance(tags_raw, (str, bytes)):
        raise ValueError(f"scenario {name!r}: 'tags' must be a list of strings")
    tags = [str(t).strip() for t in tags_raw if str(t).strip()]
    must_pass = bool(args.get("must_pass", False))
    persona = args.get("persona")
    if persona is not None and not isinstance(persona, Mapping):
        raise ValueError(f"scenario {name!r}: 'persona' must be an object or null")
    sub_goals = args.get("sub_goals") or []
    if not isinstance(sub_goals, Sequence) or isinstance(sub_goals, (str, bytes)):
        raise ValueError(f"scenario {name!r}: 'sub_goals' must be a list")
    directive = _normalize_directive(modality, args.get("materialization"))
    spec_mut_initial = dict(directive.get("spec") or {})
    existing_spec_prompt = spec_mut_initial.get("prompt")
    has_spec_prompt = isinstance(existing_spec_prompt, str) and bool(
        existing_spec_prompt.strip()
    )
    prompt_source = "builder" if (top_prompt or has_spec_prompt) else "default"
    if top_prompt and not has_spec_prompt:
        spec_mut_initial["prompt"] = top_prompt
        directive = {"type": str(directive.get("type") or ""), "spec": spec_mut_initial}
    # W2R2-P1-1 + W3-P1-3: Forward scenario `brief` into visual, document, utterance, and
    # dialogue directives so downstream synthesizers align panels/capture-profiles/templates
    # with the scenario brief when `spec.brief` was omitted.
    dtype_initial = str(directive.get("type") or "")
    if dtype_initial in ("visual", "document", "utterance", "dialogue") and brief:
        brief_spec = dict(directive.get("spec") or {})
        if not str(brief_spec.get("brief") or "").strip():
            brief_spec["brief"] = brief
            directive = {"type": dtype_initial, "spec": brief_spec}
    raw_facts = args.get("scenario_facts")
    if raw_facts is not None and not isinstance(raw_facts, Mapping):
        raise ValueError(f"scenario {name!r}: 'scenario_facts' must be a JSON object")
    scenario_facts = dict(raw_facts) if isinstance(raw_facts, Mapping) else None
    if scenario_facts:
        validate_materialization_spec_inv1(scenario_facts, path=f"{key}.scenario_facts")
        spec_mut = dict(directive.get("spec") or {})
        dtype = str(directive.get("type") or "")
        if dtype == "document":
            from .alignment_gate import is_forbidden_document_decision_key  # noqa: PLC0415

            doc_family = str(
                spec_mut.get("family")
                or spec_mut.get("template_family")
                or spec_mut.get("document_type")
                or ""
            ).strip().lower()
            existing_ov = (
                {
                    k: v
                    for k, v in spec_mut["field_overrides"].items()
                    if not is_forbidden_document_decision_key(str(k), template_family=doc_family)
                }
                if isinstance(spec_mut.get("field_overrides"), Mapping)
                else {}
            )
            # P0-5: NEVER merge non-document ERP/decision answer-key facts into document
            # field_overrides (they belong ONLY in world_bindings / private ground truth).
            doc_only_facts = {
                k: v
                for k, v in scenario_facts.items()
                if not is_forbidden_document_decision_key(str(k), template_family=doc_family)
            }
            if doc_only_facts or existing_ov:
                spec_mut["field_overrides"] = {**doc_only_facts, **existing_ov}
        elif dtype in ("utterance", "dialogue"):
            existing_ov = (
                dict(spec_mut["slot_overrides"])
                if isinstance(spec_mut.get("slot_overrides"), Mapping)
                else {}
            )
            spec_mut["slot_overrides"] = {**scenario_facts, **existing_ov}
        directive = {"type": dtype, "spec": spec_mut}

    raw_wb = args.get("world_bindings")
    if raw_wb is not None:
        if not isinstance(raw_wb, Mapping):
            raise ValueError(f"scenario {name!r}: 'world_bindings' must be a JSON object")
        validate_world_bindings(raw_wb)
    scenario_world_bindings = dict(raw_wb) if isinstance(raw_wb, Mapping) else None

    raw_seed = args.get("seed")
    if raw_seed is None:
        seed = _deterministic_seed(design_name, key, seal_secret_tag=seal_secret_tag)
    else:
        if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
            raise ValueError(f"scenario {name!r}: 'seed' must be an integer")
        seed = raw_seed
    return {
        "key": key,
        "name": name,
        "brief": brief,
        "prompt": top_prompt or None,
        "prompt_source": prompt_source,
        "passes_when": passes_when or None,
        "allow_shared_prompt": bool(args.get("allow_shared_prompt", False)),
        "use_case": use_case,
        "tags": tags,
        "split": split,
        "must_pass": must_pass,
        "persona": dict(persona) if isinstance(persona, Mapping) else None,
        "sub_goals": list(sub_goals),
        "directive": directive,
        "seed": seed,
        "scenario_facts": scenario_facts,
        "world_bindings": scenario_world_bindings,
    }


def materialize_scenario_in_workspace(
    workspace: Path,
    *,
    design_name: str,
    modality: str,
    args: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Materialize one named scenario into `workspace/scenarios/<key>/`.

    Returns ``(payload, is_error)``.
    """
    seal_tag = _workspace_seal_tag(workspace)
    parsed = _parse_scenario_request(design_name, modality, args, seal_secret_tag=seal_tag)
    config = _load_materialization_config(workspace)
    parsed["directive"] = _apply_materialization_config_defaults(
        parsed["directive"], config, modality=modality
    )
    # P1-5: When a document directive still carries default ("clean") or "office_scan" profile,
    # upgrade perturb_profile from explicit brief/name capture cues (desk photo, WhatsApp, fax, flash glare).
    if str(parsed["directive"].get("type") or "").strip().lower() == "document":
        doc_spec_pp = dict(parsed["directive"].get("spec") or {})
        cur_pp = str(doc_spec_pp.get("perturb_profile") or "clean").strip().lower()
        if cur_pp in ("", "clean", "office_scan"):
            from ...synth.document.factory import (  # noqa: PLC0415
                infer_document_capture_profile_from_brief,
            )

            brief_cue_blob = " ".join(
                p for p in (parsed["name"], parsed["brief"], parsed["prompt"] or "") if p
            )
            inferred_pp = infer_document_capture_profile_from_brief(brief_cue_blob)
            if inferred_pp is not None:
                doc_spec_pp["perturb_profile"] = inferred_pp
                parsed["directive"] = {"type": "document", "spec": doc_spec_pp}
    effective_world_bindings = (
        parsed["world_bindings"]
        if parsed["world_bindings"] is not None
        else (
            config.get("world_bindings")
            if isinstance(config.get("world_bindings"), Mapping)
            else None
        )
    )
    ensure_materialization_world(
        workspace,
        design_name,
        world_bindings=effective_world_bindings,
    )
    cache_dir = workspace / MATERIALIZE_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    from ...synth.materialize import use_seal_secret  # noqa: PLC0415

    with use_seal_secret(_workspace_seal_secret(workspace)):
        result = _materialize_one(
            parsed["directive"],
            seed=parsed["seed"],
            split=parsed["split"],
            cache_dir=cache_dir,
        )
    quality = dict(_extract_attr_or_key(result, "quality", {}) or {})
    if quality.get("passed") is not True:
        return (
            {
                "ok": False,
                "error": "quality_gate_failed",
                "scenario_key": parsed["key"],
                "name": parsed["name"],
                "split": parsed["split"],
                "quality": _sanitize_public_quality(quality, split=parsed["split"]),
                "occluded_fields": _extract_occluded_fields(result),
            },
            True,
        )
    # Incremental prompt diversity guard so repeated single-scenario calls cannot silently
    # accumulate boilerplate duplicates until seal_design.
    new_prompt = str(_extract_attr_or_key(result, "prompt", "") or "").strip() or parsed["brief"]
    new_verifier_id = str(_extract_attr_or_key(result, "verifier_id", "") or "").strip()
    new_task_family = _extract_task_family_for_diversity(
        parsed["directive"], verifier_id=new_verifier_id
    )
    existing_prompts: list[str] = []
    existing_sources: list[str] = []
    existing_families: list[str] = []
    scenarios_dir = workspace / SCENARIOS
    if scenarios_dir.is_dir():
        for sc_dir in sorted(p for p in scenarios_dir.iterdir() if p.is_dir()):
            if sc_dir.name == parsed["key"] or not is_materialized_scenario_dir(sc_dir):
                continue
            try:
                sc_doc = json.loads((sc_dir / "scenario.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(sc_doc, Mapping):
                existing_prompts.append(
                    str(
                        sc_doc.get("instruction")
                        or sc_doc.get("prompt")
                        or sc_doc.get("brief")
                        or ""
                    )
                )
                sc_meta = (
                    sc_doc.get("metadata")
                    if isinstance(sc_doc.get("metadata"), Mapping)
                    else {}
                )
                existing_sources.append(str(sc_meta.get("prompt_source") or "legacy"))
                existing_families.append(
                    _extract_task_family_for_diversity(
                        sc_doc.get("materialization_spec")
                        if isinstance(sc_doc.get("materialization_spec"), Mapping)
                        else None,
                        verifier_id=str(sc_doc.get("verifier_id") or ""),
                    )
                )
    allow_shared = bool(
        parsed.get("allow_shared_prompt") or config.get("allow_shared_prompt")
    )
    if diversity_err := prompt_diversity_problem(
        [*existing_prompts, new_prompt],
        modality=modality,
        prompt_sources=[*existing_sources, parsed["prompt_source"]],
        task_families=[*existing_families, new_task_family],
        allow_shared_prompt=allow_shared,
        is_seal=False,
    ):
        return (
            {
                "ok": False,
                "error": "prompt_diversity_failed",
                "message": diversity_err,
                "scenario_key": parsed["key"],
                "name": parsed["name"],
                "split": parsed["split"],
            },
            True,
        )
    summary = _write_single_materialized_scenario(
        workspace,
        key=parsed["key"],
        name=parsed["name"],
        brief=parsed["brief"],
        passes_when=parsed["passes_when"],
        prompt_source=parsed["prompt_source"],
        use_case=parsed["use_case"],
        tags=parsed["tags"],
        split=parsed["split"],
        must_pass=parsed["must_pass"],
        persona=parsed["persona"],
        raw_sub_goals=parsed["sub_goals"],
        directive=parsed["directive"],
        seed=parsed["seed"],
        result=result,
        world_bindings=effective_world_bindings,
        scenario_facts=parsed["scenario_facts"],
    )
    return summary, False


def materialize_batch_in_workspace(
    workspace: Path,
    *,
    design_name: str,
    modality: str,
    args: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Materialize a batch of named scenarios in a single pooled backend call."""
    raw_items = args.get("scenarios")
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)) or not raw_items:
        raise ValueError("'scenarios' must be a non-empty list of scenario objects")
    raw_base_seed = args.get("base_seed", 42)
    if isinstance(raw_base_seed, bool) or not isinstance(raw_base_seed, int):
        raise ValueError("'base_seed' must be an integer")
    base_seed = raw_base_seed

    config = _load_materialization_config(workspace)
    cfg_world_bindings = (
        config.get("world_bindings")
        if isinstance(config.get("world_bindings"), Mapping)
        else None
    )
    seal_tag = _workspace_seal_tag(workspace)
    parsed_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            raise ValueError(f"scenarios[{idx}] must be an object")
        parsed = _parse_scenario_request(
            design_name,
            modality,
            item,
            seal_secret_tag=f"{seal_tag}:{base_seed}",
        )
        parsed["directive"] = _apply_materialization_config_defaults(
            parsed["directive"], config, modality=modality
        )
        if parsed["key"] in seen_keys:
            raise ValueError(f"duplicate scenario_key {parsed['key']!r} in materialize_batch")
        seen_keys.add(parsed["key"])
        parsed_items.append(parsed)

    first_wb = next(
        (item["world_bindings"] for item in parsed_items if item.get("world_bindings")),
        cfg_world_bindings,
    )
    ensure_materialization_world(workspace, design_name, world_bindings=first_wb)
    cache_dir = workspace / MATERIALIZE_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)

    from ...synth.materialize import use_seal_secret  # noqa: PLC0415

    per_item_seeds = [int(item["seed"]) for item in parsed_items]
    many_kwargs: dict[str, Any] = {
        "base_seed": base_seed,
        "splits": [item["split"] for item in parsed_items],
        "cache_dir": cache_dir,
    }
    try:
        if "seeds" in inspect.signature(_materialize_many).parameters:
            many_kwargs["seeds"] = per_item_seeds
    except (TypeError, ValueError):
        many_kwargs["seeds"] = per_item_seeds

    with use_seal_secret(_workspace_seal_secret(workspace)):
        results = _materialize_many(
            [item["directive"] for item in parsed_items],
            **many_kwargs,
        )
    if len(results) != len(parsed_items):
        raise RuntimeError(
            f"materialize_batch returned {len(results)} results for {len(parsed_items)} directives"
        )

    passed_prompts: list[str] = []
    passed_sources: list[str] = []
    passed_families: list[str] = []
    for parsed, res in zip(parsed_items, results, strict=True):
        if dict(_extract_attr_or_key(res, "quality", {}) or {}).get("passed") is True:
            passed_prompts.append(
                str(_extract_attr_or_key(res, "prompt", "") or "").strip()
                or parsed["brief"]
            )
            passed_sources.append(parsed["prompt_source"])
            passed_families.append(
                _extract_task_family_for_diversity(
                    parsed["directive"],
                    verifier_id=str(_extract_attr_or_key(res, "verifier_id", "") or ""),
                )
            )
    batch_allow_shared = bool(
        args.get("allow_shared_prompt")
        or config.get("allow_shared_prompt")
        or any(item.get("allow_shared_prompt") for item in parsed_items)
    )
    if diversity_err := prompt_diversity_problem(
        passed_prompts,
        modality=modality,
        prompt_sources=passed_sources,
        task_families=passed_families,
        allow_shared_prompt=batch_allow_shared,
        is_seal=False,
    ):
        failed_entries: list[dict[str, Any]] = []
        for item, res in zip(parsed_items, results, strict=True):
            qual = dict(_extract_attr_or_key(res, "quality", {}) or {})
            if qual.get("passed") is not True:
                failed_entries.append(
                    {
                        "scenario_key": item["key"],
                        "name": item["name"],
                        "split": item["split"],
                        "error": "quality_gate_failed",
                        "quality": _sanitize_public_quality(qual, split=item["split"]),
                        "occluded_fields": _extract_occluded_fields(res),
                    }
                )
            else:
                failed_entries.append(
                    {
                        "scenario_key": item["key"],
                        "name": item["name"],
                        "split": item["split"],
                        "error": "prompt_diversity_failed",
                        "reason": diversity_err,
                    }
                )
        return (
            {
                "ok": False,
                "error": "prompt_diversity_failed",
                "message": diversity_err,
                "total": len(parsed_items),
                "succeeded_count": 0,
                "failed_count": len(failed_entries),
                "succeeded": [],
                "failed": failed_entries,
            },
            True,
        )

    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for parsed, result in zip(parsed_items, results, strict=True):
        quality = dict(_extract_attr_or_key(result, "quality", {}) or {})
        if quality.get("passed") is not True:
            failed.append(
                {
                    "scenario_key": parsed["key"],
                    "name": parsed["name"],
                    "split": parsed["split"],
                    "error": "quality_gate_failed",
                    "quality": _sanitize_public_quality(quality, split=parsed["split"]),
                    "occluded_fields": _extract_occluded_fields(result),
                }
            )
            continue
        effective_wb = (
            parsed["world_bindings"]
            if parsed["world_bindings"] is not None
            else cfg_world_bindings
        )
        summary = _write_single_materialized_scenario(
            workspace,
            key=parsed["key"],
            name=parsed["name"],
            brief=parsed["brief"],
            passes_when=parsed["passes_when"],
            prompt_source=parsed["prompt_source"],
            use_case=parsed["use_case"],
            tags=parsed["tags"],
            split=parsed["split"],
            must_pass=parsed["must_pass"],
            persona=parsed["persona"],
            raw_sub_goals=parsed["sub_goals"],
            directive=parsed["directive"],
            seed=parsed["seed"],
            result=result,
            world_bindings=effective_wb,
            scenario_facts=parsed["scenario_facts"],
        )
        succeeded.append(summary)

    calibration: dict[str, Any] | None = None
    if succeeded and modality in SYNTHETIC_MODALITIES:
        calibration = calibrate_materialized_workspace(
            workspace,
            modality=modality,
        )

    payload: dict[str, Any] = {
        "ok": len(failed) == 0,
        "total": len(parsed_items),
        "succeeded_count": len(succeeded),
        "failed_count": len(failed),
        "succeeded": succeeded,
        "failed": failed,
    }
    if calibration is not None:
        payload["calibration"] = calibration
    return payload, len(failed) > 0


def preview_materialization_in_workspace(
    workspace: Path,
    *,
    modality: str,
    args: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Render a quick preview of one directive into `.previews/` without registering a scenario."""
    directive = _normalize_directive(modality, args.get("materialization"))
    config = _load_materialization_config(workspace)
    directive = _apply_materialization_config_defaults(
        directive, config, modality=modality
    )
    raw_seed = args.get("seed", 42)
    if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
        raise ValueError("'seed' must be an integer")
    cache_dir = workspace / MATERIALIZE_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    result = _materialize_one(
        directive,
        seed=raw_seed,
        split="train",
        cache_dir=cache_dir,
    )
    quality = dict(_extract_attr_or_key(result, "quality", {}) or {})
    raw_media_kind = str(_extract_attr_or_key(result, "media_kind", "") or "").strip().lower()
    media_bytes = _extract_attr_or_key(result, "media_bytes", None)
    if isinstance(media_bytes, bytearray):
        media_bytes = bytes(media_bytes)
    has_media = isinstance(media_bytes, bytes) and len(media_bytes) > 0 and raw_media_kind not in ("", "none")

    media_kind = raw_media_kind if has_media else ""
    media_mime = str(_extract_attr_or_key(result, "media_mime", "") or "") if has_media else ""
    media_artifact_id = sha256_prefixed(media_bytes) if has_media and media_bytes is not None else ""
    preview_rel = ""
    if has_media and media_bytes is not None:
        ext = _MEDIA_EXT_BY_MIME.get(media_mime.lower(), ".wav" if media_kind == "audio" else ".png")
        preview_dir = workspace / PREVIEW_DIR
        preview_dir.mkdir(parents=True, exist_ok=True)
        digest_hex = media_artifact_id.split(":", 1)[-1][:16]
        preview_file = preview_dir / f"preview_{digest_hex}{ext}"
        preview_file.write_bytes(media_bytes)
        preview_rel = f"{PREVIEW_DIR}/{preview_file.name}"

    payload: dict[str, Any] = {
        "ok": quality.get("passed") is True,
        "preview_path": preview_rel,
        "media_artifact_id": media_artifact_id,
        "media_kind": media_kind,
        "media_mime": media_mime,
        "verifier_id": str(_extract_attr_or_key(result, "verifier_id", "") or ""),
        "prompt": str(_extract_attr_or_key(result, "prompt", "") or ""),
        "quality": quality,
        "occluded_fields": _extract_occluded_fields(result),
        "metadata": _sanitize_public_metadata(
            _extract_attr_or_key(result, "metadata", {}), split="train"
        ),
    }
    return payload, quality.get("passed") is not True


# --- Sealing & Verification ----------------------------------------------------------------------


def is_materialized_scenario_dir(scenario_dir: Path) -> bool:
    body_path = scenario_dir / "scenario.json"
    if not body_path.is_file():
        return False
    try:
        raw = json.loads(body_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and (
        "materialization_spec" in raw or "ground_truth_digest" in raw
    )


def has_materialized_scenarios(root: Path) -> bool:
    scenarios_dir = Path(root) / SCENARIOS
    if not scenarios_dir.is_dir():
        return False
    return any(
        is_materialized_scenario_dir(child)
        for child in scenarios_dir.iterdir()
        if child.is_dir()
    )


def _scrub_gt_keys_from_scenario_doc(doc: dict[str, Any]) -> dict[str, Any]:
    split = normalize_split(doc.get("split"), default="train")
    cleaned = {
        key: value
        for key, value in doc.items()
        if key.lower() not in _FORBIDDEN_PUBLIC_GT_KEYS
    }
    mat_spec = cleaned.get("materialization_spec")
    if isinstance(mat_spec, Mapping):
        cleaned["materialization_spec"] = _public_materialization_spec_for_split(
            mat_spec, split
        )
    quality = cleaned.get("quality")
    if isinstance(quality, Mapping):
        cleaned["quality"] = _sanitize_public_quality(quality, split=split)
    meta = cleaned.get("metadata")
    if isinstance(meta, Mapping):
        cleaned["metadata"] = _sanitize_public_metadata(meta, split=split)
    return cleaned


def _has_symlink_component(root: Path, rel: Path) -> bool:
    """Return True if any path component from ``root`` through ``rel`` is a symlink."""
    cursor = Path(root)
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return True
    return False


def _verify_relative_media_path(suite_root: Path, media_path: str, expected_key: str) -> Path:
    suite_root = Path(suite_root)
    if "\\" in media_path or "\x00" in media_path:
        raise ReleaseError(
            "design_media_invalid",
            f"{expected_key}: media_path {media_path!r} contains forbidden characters",
        )
    rel = Path(media_path)
    if (
        rel.is_absolute()
        or ".." in rel.parts
        or len(rel.parts) != 3
        or rel.parts[0] != SCENARIOS
        or rel.parts[1] != expected_key
        or not plain_name(rel.parts[2])
    ):
        raise ReleaseError(
            "design_media_invalid",
            f"{expected_key}: media_path {media_path!r} must be scenarios/{expected_key}/<file>",
        )
    if _has_symlink_component(suite_root, rel):
        raise ReleaseError(
            "design_media_missing",
            f"{expected_key}: media file {media_path!r} traverses a symlink",
        )
    target = suite_root / rel
    if not target.is_file():
        raise ReleaseError(
            "design_media_missing",
            f"{expected_key}: media file {media_path!r} is missing",
        )
    try:
        expected_root = (suite_root / SCENARIOS / expected_key).resolve(strict=True)
        resolved_target = target.resolve(strict=True)
    except OSError as exc:
        raise ReleaseError(
            "design_media_missing",
            f"{expected_key}: media file {media_path!r} could not be resolved: {exc}",
        ) from exc
    if not resolved_target.is_relative_to(expected_root):
        raise ReleaseError(
            "design_media_invalid",
            f"{expected_key}: media file {media_path!r} escapes scenarios/{expected_key}/",
        )
    return target


def _verify_media_pages_and_pdf(
    suite_root: Path,
    doc: Mapping[str, Any],
    expected_key: str,
    *,
    error_prefix: str = "design",
) -> None:
    """Validate optional ``media_pages[]`` and ``metadata.pdf_path`` confinement, schema, magic, and digests."""
    raw_pages = doc.get("media_pages")
    if raw_pages is not None:
        if not isinstance(raw_pages, list):
            raise ReleaseError(
                f"{error_prefix}_media_invalid",
                f"{expected_key}: media_pages must be a list",
            )
        if len(raw_pages) > MAX_MEDIA_PAGES:
            raise ReleaseError(
                f"{error_prefix}_media_invalid",
                f"{expected_key}: media_pages exceeds maximum of {MAX_MEDIA_PAGES} pages",
            )
        seen_pages: set[int] = set()
        for idx, page in enumerate(raw_pages):
            if not isinstance(page, Mapping):
                raise ReleaseError(
                    f"{error_prefix}_media_invalid",
                    f"{expected_key}: media_pages[{idx}] must be an object",
                )
            raw_pn = page.get("page_number")
            if type(raw_pn) is not int or not (1 <= raw_pn <= MAX_MEDIA_PAGES):
                raise ReleaseError(
                    f"{error_prefix}_media_invalid",
                    f"{expected_key}: media_pages[{idx}] invalid page_number {raw_pn!r} (expected int 1..{MAX_MEDIA_PAGES})",
                )
            if raw_pn in seen_pages:
                raise ReleaseError(
                    f"{error_prefix}_media_invalid",
                    f"{expected_key}: duplicate page_number {raw_pn} in media_pages",
                )
            seen_pages.add(raw_pn)
            p_kind = page.get("media_kind")
            if p_kind != "image":
                raise ReleaseError(
                    f"{error_prefix}_media_invalid",
                    f"{expected_key}: media_pages[{idx}] media_kind must be 'image', got {p_kind!r}",
                )
            p_mime = page.get("media_mime")
            if not isinstance(p_mime, str) or p_mime not in _ALLOWED_MEDIA_PAGE_MIMES:
                raise ReleaseError(
                    f"{error_prefix}_media_invalid",
                    f"{expected_key}: media_pages[{idx}] media_mime must be one of {sorted(_ALLOWED_MEDIA_PAGE_MIMES)}, got {p_mime!r}",
                )
            p_path = str(page.get("media_path") or "").strip()
            p_aid = str(page.get("media_artifact_id") or "").strip()
            if not p_path or not _SHA256_ARTIFACT_RE.match(p_aid):
                raise ReleaseError(
                    f"{error_prefix}_media_invalid",
                    f"{expected_key}: media_pages[{idx}] requires media_path and sha256:<64hex> media_artifact_id",
                )
            p_file = _verify_relative_media_path(suite_root, p_path, expected_key)
            actual_p_digest = sha256_prefixed(p_file.read_bytes())
            if actual_p_digest != p_aid:
                raise ReleaseError(
                    f"{error_prefix}_media_digest_mismatch",
                    f"{expected_key}: media_pages[{idx}] SHA-256 mismatch: expected {p_aid}, got {actual_p_digest}",
                )

    meta = doc.get("metadata") if isinstance(doc.get("metadata"), Mapping) else {}
    pdf_path = str(meta.get("pdf_path") or "").strip()
    if pdf_path:
        if not pdf_path.lower().endswith(".pdf"):
            raise ReleaseError(
                f"{error_prefix}_media_invalid",
                f"{expected_key}: metadata.pdf_path must end with .pdf, got {pdf_path!r}",
            )
        pdf_file = _verify_relative_media_path(suite_root, pdf_path, expected_key)
        pdf_bytes = pdf_file.read_bytes()
        if not pdf_bytes.startswith(b"%PDF-"):
            raise ReleaseError(
                f"{error_prefix}_media_invalid",
                f"{expected_key}: metadata.pdf_path {pdf_path!r} does not start with %PDF- magic header",
            )
        expected_pdf_sha = str(meta.get("pdf_sha256") or "").strip()
        if not _SHA256_ARTIFACT_RE.match(expected_pdf_sha):
            raise ReleaseError(
                f"{error_prefix}_media_invalid",
                f"{expected_key}: metadata.pdf_sha256 missing or invalid ({expected_pdf_sha!r})",
            )
        actual_pdf_sha = sha256_prefixed(pdf_bytes)
        if actual_pdf_sha != expected_pdf_sha:
            raise ReleaseError(
                f"{error_prefix}_media_digest_mismatch",
                f"{expected_key}: PDF SHA-256 mismatch: expected {expected_pdf_sha}, got {actual_pdf_sha}",
            )


def verify_and_package_materialized_suite(
    suite_root: Path,
    environment_root: Path | None = None,
    *,
    modality: str | None = None,
) -> dict[str, Any]:
    """Verify and package every materialized scenario in `suite_root` prior to `seal_suite_release`.

    Checks:
    1. All canonical Wave 3 keys exist on each materialized `scenario.json`.
    2. INV-1: `materialization_spec` contains zero local paths / raw sample references.
    3. Quality gate passed (`quality["passed"] is True`).
    4. Media SHA-256 matches `media_artifact_id`.
    5. `ground_truth.json` SHA-256 matches `ground_truth_digest`, moved to
       `suite_root/private/ground_truth/<key>.json` and deleted from `scenarios/<key>/`.
    6. INV-2: Zero raw GT keys remain in `scenario.json`; zero `ground_truth.json` files exist
       in `environment_root` (when supplied) or under `suite_root/scenarios/`.
    7. Writes `splits.json` preserving each scenario's declared `"train"` / `"test"` split.
    """
    suite_root = Path(suite_root)
    scenarios_dir = suite_root / SCENARIOS
    if scenarios_dir.is_symlink():
        raise ReleaseError(
            "design_inv2_violation",
            "scenarios/ directory must not be a symlink",
        )
    if not scenarios_dir.is_dir():
        return {"materialized_count": 0, "splits": {}}

    # INV-2 check on environment release: never leak ground_truth.json, private specs, or private/ into env!
    if environment_root is not None:
        env_root = Path(environment_root)
        for env_file in env_root.rglob("*"):
            if (
                env_file.name in ("ground_truth.json", _PRIVATE_SPEC_STAGING_FILE)
                or "private" in env_file.relative_to(env_root).parts
            ):
                raise ReleaseError(
                    "design_inv2_violation",
                    f"agent-visible environment release contains forbidden ground-truth path: "
                    f"{env_file.relative_to(env_root).as_posix()}",
                )

    private_gt_root = suite_root / PRIVATE_GROUND_TRUTH_DIR
    private_specs_root = suite_root / PRIVATE_SPECS_DIR
    materialized_splits: dict[str, str] = {}
    materialized_prompts: list[str] = []
    materialized_prompt_sources: list[str] = []
    materialized_task_families: list[str] = []
    materialized_directive_types: list[str] = []
    suite_alignment_entries: list[tuple[dict[str, Any], Mapping[str, Any]]] = []
    suite_scenario_dirs: dict[str, Path] = {}
    materialized_count = 0

    for scenario_dir in sorted(p for p in scenarios_dir.iterdir() if p.is_dir()):
        if scenario_dir.is_symlink():
            raise ReleaseError(
                "design_inv2_violation",
                f"{scenario_dir.name}: scenario directory must not be a symlink",
            )
        if not is_materialized_scenario_dir(scenario_dir):
            continue
        materialized_count += 1
        scenario_json_path = scenario_dir / "scenario.json"
        try:
            doc = json.loads(scenario_json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReleaseError(
                "design_materialization_invalid",
                f"{scenario_dir.name}: unreadable scenario.json: {exc}",
            ) from exc
        if not isinstance(doc, dict):
            raise ReleaseError(
                "design_materialization_invalid",
                f"{scenario_dir.name}: scenario.json must be a JSON object",
            )

        # Ensure `key` and `scenario_key` are both present and consistent.
        key = str(doc.get("key") or doc.get("scenario_key") or scenario_dir.name).strip()
        if key != scenario_dir.name:
            raise ReleaseError(
                "design_materialization_invalid",
                f"{scenario_dir.name}: key {key!r} does not match folder name",
            )
        doc["key"] = key
        doc["scenario_key"] = key
        if not doc.get("description") and doc.get("brief"):
            doc["description"] = doc["brief"]
        if not doc.get("brief") and doc.get("description"):
            doc["brief"] = doc["description"]
        if "persona" not in doc:
            doc["persona"] = None

        missing_keys = [k for k in REQUIRED_MATERIALIZED_KEYS if k not in doc]
        if missing_keys:
            raise ReleaseError(
                "design_materialization_invalid",
                f"{key}: scenario.json missing canonical keys: {', '.join(missing_keys)}",
            )

        try:
            split = normalize_split(doc.get("split"))
        except ValueError as exc:
            raise ReleaseError("design_materialization_invalid", f"{key}: {exc}") from exc
        doc["split"] = split

        # INV-1 validation on materialization_spec (and staged full private spec when present).
        mat_spec = doc.get("materialization_spec")
        if not isinstance(mat_spec, Mapping):
            raise ReleaseError(
                "design_materialization_invalid",
                f"{key}: materialization_spec must be an object",
            )
        staged_private_spec = scenario_dir / _PRIVATE_SPEC_STAGING_FILE
        sealed_private_spec = private_specs_root / f"{key}.json"
        full_mat_spec: Mapping[str, Any] = mat_spec
        if staged_private_spec.is_file():
            try:
                loaded_private_spec = json.loads(staged_private_spec.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ReleaseError(
                    "design_materialization_invalid",
                    f"{key}: unreadable {_PRIVATE_SPEC_STAGING_FILE}: {exc}",
                ) from exc
            if not isinstance(loaded_private_spec, Mapping):
                raise ReleaseError(
                    "design_materialization_invalid",
                    f"{key}: {_PRIVATE_SPEC_STAGING_FILE} must be a JSON object",
                )
            full_mat_spec = loaded_private_spec
        elif split == "test" and sealed_private_spec.is_file():
            try:
                loaded_private_spec = json.loads(sealed_private_spec.read_text(encoding="utf-8"))
                if isinstance(loaded_private_spec, Mapping):
                    full_mat_spec = loaded_private_spec
            except (OSError, ValueError):
                pass
        try:
            validate_materialization_spec_inv1(mat_spec, path=f"{key}.materialization_spec")
            if full_mat_spec is not mat_spec:
                validate_materialization_spec_inv1(full_mat_spec, path=f"{key}.materialization_spec")
        except ValueError as exc:
            raise ReleaseError("design_inv1_violation", str(exc)) from exc
        if modality == "speech_asr" or full_mat_spec.get("type") in ("utterance", "dialogue"):
            if refusal := validate_tts_backend_in_mapping(full_mat_spec):
                raise ReleaseError("design_materialization_invalid", f"{key}: {refusal}")

        # Quality gate verification.
        quality = doc.get("quality")
        if not isinstance(quality, Mapping) or quality.get("passed") is not True:
            raise ReleaseError(
                "design_quality_gate_failed",
                f"{key}: quality gate did not pass (quality={quality!r})",
            )

        # Media artifact digest verification.
        media_kind = str(doc.get("media_kind") or "").strip().lower()
        media_path = str(doc.get("media_path") or "").strip()
        media_artifact_id = str(doc.get("media_artifact_id") or "").strip()
        if media_kind in ("image", "audio"):
            if not media_path or not media_artifact_id:
                raise ReleaseError(
                    "design_media_invalid",
                    f"{key}: media_kind={media_kind!r} requires media_path and media_artifact_id",
                )
            media_file = _verify_relative_media_path(suite_root, media_path, key)
            actual_media_digest = sha256_prefixed(media_file.read_bytes())
            if actual_media_digest != media_artifact_id:
                raise ReleaseError(
                    "design_media_digest_mismatch",
                    f"{key}: media SHA-256 mismatch: expected {media_artifact_id}, got {actual_media_digest}",
                )
            _verify_media_pages_and_pdf(suite_root, doc, key, error_prefix="design")
        elif media_kind == "":
            if media_path or media_artifact_id:
                raise ReleaseError(
                    "design_media_invalid",
                    f"{key}: empty media_kind must have empty media_path and media_artifact_id",
                )
        else:
            raise ReleaseError(
                "design_media_invalid",
                f"{key}: unsupported media_kind {media_kind!r}",
            )

        # Sealed ground truth verification + INV-2 relocation to private/ground_truth/<key>.json.
        expected_gt_digest = str(doc.get("ground_truth_digest") or "").strip()
        if not expected_gt_digest.startswith("sha256:") or len(expected_gt_digest) != 71:
            raise ReleaseError(
                "design_ground_truth_invalid",
                f"{key}: invalid ground_truth_digest {expected_gt_digest!r}",
            )
        workspace_gt = scenario_dir / "ground_truth.json"
        sealed_gt = private_gt_root / f"{key}.json"
        if workspace_gt.is_file():
            gt_bytes = workspace_gt.read_bytes()
        elif sealed_gt.is_file():
            gt_bytes = sealed_gt.read_bytes()
        else:
            raise ReleaseError(
                "design_ground_truth_missing",
                f"{key}: sealed ground_truth.json is missing",
            )
        actual_gt_digest = sha256_prefixed(gt_bytes)
        if actual_gt_digest != expected_gt_digest:
            raise ReleaseError(
                "design_ground_truth_digest_mismatch",
                f"{key}: ground_truth.json SHA-256 mismatch: expected {expected_gt_digest}, got {actual_gt_digest}",
            )
        private_gt_root.mkdir(parents=True, exist_ok=True)
        sealed_gt.write_bytes(gt_bytes)
        os.chmod(sealed_gt, 0o600)
        workspace_gt.unlink(missing_ok=True)

        # For held-out `test` scenarios or hybrid scenarios carrying private `scenario_facts`,
        # archive the full original spec under `suite_root/private/specs/<key>.json` (mode 0600)
        # and delete any staged copy inside `scenarios/`.
        if split == "test" or isinstance(full_mat_spec.get("scenario_facts"), Mapping):
            _atomic_write_json(sealed_private_spec, dict(full_mat_spec), mode=0o600)
        staged_private_spec.unlink(missing_ok=True)

        # Hybrid multimodal consistency + INV-2 holdout check: verify media facts, world_seed.sql, and GT align
        # and that no test-split graded ground-truth answers leak into world_seed.sql.
        per_seed = scenario_dir / HYBRID_WORLD_SEED_FILE
        if per_seed.is_symlink():
            raise ReleaseError(
                "design_inv2_violation",
                f"{key}: {HYBRID_WORLD_SEED_FILE} must not be a symlink",
            )
        if per_seed.is_file():
            try:
                gt_parsed = json.loads(gt_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ReleaseError(
                    "design_ground_truth_invalid",
                    f"{key}: unreadable sealed ground truth for hybrid consistency check: {exc}",
                ) from exc
            mat_cfg_for_check = _load_materialization_config(suite_root)
            spec_inner_for_check = (
                full_mat_spec.get("spec")
                if isinstance(full_mat_spec.get("spec"), Mapping)
                else {}
            )
            eff_field_schema = (
                spec_inner_for_check.get("field_schema")
                if isinstance(spec_inner_for_check.get("field_schema"), Mapping)
                and spec_inner_for_check["field_schema"]
                else (
                    mat_cfg_for_check.get("field_schema")
                    if isinstance(mat_cfg_for_check.get("field_schema"), Mapping)
                    and mat_cfg_for_check["field_schema"]
                    else None
                )
            )
            eff_wb = (
                full_mat_spec.get("world_bindings")
                if isinstance(full_mat_spec.get("world_bindings"), Mapping)
                else (
                    mat_cfg_for_check.get("world_bindings")
                    if isinstance(mat_cfg_for_check.get("world_bindings"), Mapping)
                    else None
                )
            )
            facts_for_check = _extract_scenario_facts_from_gt(
                gt_parsed if isinstance(gt_parsed, Mapping) else {},
                full_mat_spec.get("scenario_facts")
                if isinstance(full_mat_spec.get("scenario_facts"), Mapping)
                else None,
            )
            per_seed_sql = per_seed.read_text(encoding="utf-8")
            if split == "test":
                test_seed_leaks = check_hybrid_seed_sql_test_leak(
                    seed_sql=per_seed_sql,
                    ground_truth=gt_parsed if isinstance(gt_parsed, Mapping) else {},
                    split=split,
                    scenario_key=key,
                    world_bindings=eff_wb,
                    scenario_facts=facts_for_check,
                    field_schema=eff_field_schema,
                    sub_goals=doc.get("sub_goals"),
                )
                if test_seed_leaks:
                    raise ReleaseError(
                        "design_inv2_violation",
                        "; ".join(test_seed_leaks),
                    )
            consistency = verify_hybrid_fact_consistency(
                facts_for_check,
                per_seed_sql,
                gt_parsed if isinstance(gt_parsed, Mapping) else {},
            )
            if not consistency["consistent"]:
                raise ReleaseError(
                    "design_hybrid_fact_mismatch",
                    f"{key}: hybrid world_seed.sql diverges from media/GT: "
                    + "; ".join(consistency["mismatches"]),
                )

        # Scrub any raw GT keys, held-out spec secrets, and solver cost metrics out of public scenario.json (INV-2).
        sanitized_doc = _scrub_gt_keys_from_scenario_doc(doc)
        try:
            gt_parsed_for_audit = json.loads(gt_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            gt_parsed_for_audit = None
        if isinstance(gt_parsed_for_audit, Mapping):
            # RC-13: Wordle family/suffix hints (_ATCH, -ATCH, ends in ATCH, rhymes with ...)
            # and target_word are forbidden across ALL public fields on ALL splits.
            for field_label, prose_val in _iter_public_wordle_text_fields(sanitized_doc):
                if wordle_leak := _find_wordle_prose_leak(prose_val, gt_parsed_for_audit):
                    raise ReleaseError(
                        "design_inv2_violation",
                        f"{key}: scenario {field_label!r} leaks Wordle {wordle_leak!r} "
                        "(forbidden on all splits)",
                    )
            if split == "test":
                for field_label, prose_val in (
                    ("tests", sanitized_doc.get("tests")),
                    ("instruction", sanitized_doc.get("instruction")),
                ):
                    if isinstance(prose_val, str) and prose_val.strip():
                        if leaked_gt_key := _find_leaked_prose_gt_key(
                            prose_val, gt_parsed_for_audit
                        ):
                            raise ReleaseError(
                                "design_inv2_violation",
                                f"{key}: held-out test scenario {field_label!r} leaks ground-truth "
                                f"value for {leaked_gt_key!r}",
                            )
            suite_alignment_entries.append((sanitized_doc, gt_parsed_for_audit))
            suite_scenario_dirs[key] = scenario_dir
        _atomic_write_json(scenario_json_path, sanitized_doc)

        materialized_prompts.append(
            str(
                sanitized_doc.get("instruction")
                or sanitized_doc.get("prompt")
                or sanitized_doc.get("brief")
                or ""
            )
        )
        sanitized_meta = (
            sanitized_doc.get("metadata")
            if isinstance(sanitized_doc.get("metadata"), Mapping)
            else {}
        )
        materialized_prompt_sources.append(
            str(sanitized_meta.get("prompt_source") or "legacy")
        )
        materialized_task_families.append(
            _extract_task_family_for_diversity(
                full_mat_spec,
                verifier_id=str(sanitized_doc.get("verifier_id") or ""),
            )
        )
        materialized_directive_types.append(str(full_mat_spec.get("type") or ""))
        materialized_splits[key] = split

    if materialized_count > 0:
        eff_modality = _infer_suite_modality(
            suite_root,
            modality=modality,
            directive_types=materialized_directive_types,
        )
        cfg_for_seal = _load_materialization_config(suite_root)
        if diversity_err := prompt_diversity_problem(
            materialized_prompts,
            modality=eff_modality,
            prompt_sources=materialized_prompt_sources,
            task_families=materialized_task_families,
            allow_shared_prompt=bool(cfg_for_seal.get("allow_shared_prompt", False)),
            is_seal=True,
        ):
            raise ReleaseError("design_prompt_diversity_failed", diversity_err)
        # INV-2 final sweep: guarantee zero ground_truth.json or staged private specs remain under scenarios/.
        stray_gt = [
            p.relative_to(suite_root).as_posix()
            for p in scenarios_dir.rglob("ground_truth.json")
        ]
        if stray_gt:
            raise ReleaseError(
                "design_inv2_violation",
                f"unisolated ground_truth.json inside scenarios/: {', '.join(stray_gt)}",
            )
        stray_private_specs = [
            p.relative_to(suite_root).as_posix()
            for p in scenarios_dir.rglob(_PRIVATE_SPEC_STAGING_FILE)
        ]
        if stray_private_specs:
            raise ReleaseError(
                "design_inv2_violation",
                f"unisolated private materialization spec inside scenarios/: {', '.join(stray_private_specs)}",
            )
        # INV-2 final sweep on combined hybrid world_seed.sql: ensure zero test-split GT leaks.
        seed_inv2_leaks = verify_hybrid_world_seed_inv2(suite_root)
        if seed_inv2_leaks:
            raise ReleaseError(
                "design_inv2_violation",
                "; ".join(seed_inv2_leaks[:8]),
            )
        # Stage A/B/C automated brief-vs-content alignment & cross-scenario uniqueness gate
        # (P0-2 required-task coverage, P0-4 cross-scenario/cross-split GT uniqueness, P0-7
        # sub-goal resolution, positive/negative oracle proving, answer-key leak scan).
        suite_alignment_summary = ""
        if suite_alignment_entries:
            from .alignment_gate import (  # noqa: PLC0415
                ALIGNMENT_REPORT_FILENAME,
                audit_materialized_suite,
            )

            suite_alignment = audit_materialized_suite(suite_alignment_entries, world_dir=suite_root)
            suite_alignment_summary = suite_alignment.summary
            for sc_key, sc_report in suite_alignment.scenarios.items():
                sc_dir = suite_scenario_dirs.get(sc_key)
                if sc_dir is not None and sc_dir.is_dir():
                    _atomic_write_json(
                        sc_dir / ALIGNMENT_REPORT_FILENAME,
                        sc_report.to_dict(),
                    )
            if suite_alignment.blocked:
                failure_lines: list[str] = []
                for sc_key in suite_alignment.blocking_scenarios:
                    sc_rep = suite_alignment.scenarios[sc_key]
                    failed_details = [
                        f"{chk.id} ({chk.observed})"
                        for chk in sc_rep.checks
                        if chk.verdict == "FAIL" and chk.severity == "BLOCK"
                    ]
                    failure_lines.append(f"{sc_key}: {'; '.join(failed_details)}")
                for s_chk in suite_alignment.suite_checks:
                    if s_chk.verdict == "FAIL" and s_chk.severity == "BLOCK":
                        failure_lines.append(f"{s_chk.id} ({s_chk.observed})")
                raise ReleaseError(
                    "design_alignment_failed",
                    f"{suite_alignment.summary} — " + " | ".join(failure_lines[:12]),
                )

        # Preserve declared train/test splits inside splits.json before seal_suite_release().
        (suite_root / SPLITS).write_bytes(dump_splits(materialized_splits))
        # Ensure deterministic structural calibration.json exists inside the sealed suite digest.
        eff_modality = modality or str(
            _load_materialization_config(suite_root).get("modality") or ""
        ).strip()
        if (
            eff_modality in SYNTHETIC_MODALITIES
            and not (suite_root / CALIBRATION_FILE).is_file()
        ):
            calibrate_materialized_workspace(suite_root, modality=eff_modality)

    return {
        "materialized_count": materialized_count,
        "splits": materialized_splits,
        "alignment_summary": suite_alignment_summary if materialized_count > 0 else "",
    }


def verify_materialized_scenario_sealed(
    suite_root: Path,
    entry_key: str,
    entry_path: str,
) -> dict[str, Any]:
    """Deterministic proof verifier called by `seal_suite_release._prove_all` for materialized scenarios."""
    suite_root = Path(suite_root)
    rel_entry = Path(entry_path)
    if rel_entry.is_absolute() or ".." in rel_entry.parts or _has_symlink_component(suite_root, rel_entry):
        raise ReleaseError(
            "suite_inv2_violation",
            f"{entry_key}: scenario path {entry_path!r} is invalid or traverses a symlink",
        )
    scenario_dir = suite_root / rel_entry
    scenario_json_path = scenario_dir / "scenario.json"
    if scenario_json_path.is_symlink() or not scenario_json_path.is_file():
        raise ReleaseError("suite_scenario_invalid", f"{entry_key}: scenario.json missing")
    doc = json.loads(scenario_json_path.read_text(encoding="utf-8"))

    if gt_hits := _find_forbidden_keys(doc, _FORBIDDEN_PUBLIC_GT_KEYS):
        raise ReleaseError(
            "suite_inv2_violation",
            f"{entry_key}: raw ground truth key(s) present in public scenario.json: {', '.join(gt_hits)}",
        )
    if (scenario_dir / "ground_truth.json").exists():
        raise ReleaseError(
            "suite_inv2_violation",
            f"{entry_key}: raw ground_truth.json must live in {PRIVATE_GROUND_TRUTH_DIR}/, not {entry_path}/",
        )
    if (scenario_dir / _PRIVATE_SPEC_STAGING_FILE).exists():
        raise ReleaseError(
            "suite_inv2_violation",
            f"{entry_key}: private materialization spec must live in {PRIVATE_SPECS_DIR}/, not {entry_path}/",
        )

    split = normalize_split(doc.get("split"), default="train")
    if split == "test":
        if answer_hits := _find_forbidden_keys(doc, _FORBIDDEN_TEST_ANSWER_KEYS):
            raise ReleaseError(
                "suite_inv2_violation",
                f"{entry_key}: held-out test scenario.json contains forbidden answer-bearing key(s): "
                f"{', '.join(answer_hits)}",
            )
        mat_spec = doc.get("materialization_spec")
        if isinstance(mat_spec, Mapping):
            expected_public = _public_materialization_spec_for_split(mat_spec, "test")
            if dict(mat_spec) != expected_public:
                raise ReleaseError(
                    "suite_inv2_violation",
                    f"{entry_key}: held-out test materialization_spec contains non-allowlisted fields",
                )

    quality = doc.get("quality")
    if not isinstance(quality, Mapping) or quality.get("passed") is not True:
        raise ReleaseError(
            "suite_scenario_unproved",
            f"{entry_key}: materialization quality gate did not pass",
        )

    media_kind = str(doc.get("media_kind") or "").strip().lower()
    if media_kind in ("image", "audio"):
        media_path = str(doc.get("media_path") or "").strip()
        media_file = _verify_relative_media_path(suite_root, media_path, entry_key)
        actual_media_digest = sha256_prefixed(media_file.read_bytes())
        if actual_media_digest != doc.get("media_artifact_id"):
            raise ReleaseError(
                "suite_scenario_unproved",
                f"{entry_key}: media digest mismatch ({actual_media_digest} != {doc.get('media_artifact_id')})",
            )
        _verify_media_pages_and_pdf(suite_root, doc, entry_key, error_prefix="suite")

    sealed_gt_rel = Path(PRIVATE_GROUND_TRUTH_DIR) / f"{entry_key}.json"
    sealed_gt = suite_root / sealed_gt_rel
    if _has_symlink_component(suite_root, sealed_gt_rel) or not sealed_gt.is_file():
        raise ReleaseError(
            "suite_scenario_unproved",
            f"{entry_key}: private sealed ground truth missing at {PRIVATE_GROUND_TRUTH_DIR}/{entry_key}.json",
        )
    gt_raw_bytes = sealed_gt.read_bytes()
    actual_gt_digest = sha256_prefixed(gt_raw_bytes)
    if actual_gt_digest != doc.get("ground_truth_digest"):
        raise ReleaseError(
            "suite_scenario_unproved",
            f"{entry_key}: ground_truth_digest mismatch ({actual_gt_digest} != {doc.get('ground_truth_digest')})",
        )

    if split == "test":
        mat_config = _load_materialization_config(suite_root)
        gt_parsed, world_bindings, canonical_facts, field_schema = _load_scenario_hybrid_context(
            suite_root, scenario_dir, entry_key, doc, mat_config
        )
        per_setup = scenario_dir / "setup.py"
        if per_setup.is_symlink():
            raise ReleaseError(
                "suite_inv2_violation",
                f"{entry_key}: setup.py must not be a symlink",
            )
        if per_setup.is_file():
            setup_leaks = check_hybrid_setup_py_test_leak(
                setup_source=per_setup.read_text(encoding="utf-8"),
                ground_truth=gt_parsed,
                split="test",
                scenario_key=entry_key,
                field_schema=field_schema,
                sub_goals=doc.get("sub_goals"),
            )
            if setup_leaks:
                raise ReleaseError("suite_inv2_violation", "; ".join(setup_leaks[:8]))
        per_seed = scenario_dir / HYBRID_WORLD_SEED_FILE
        if per_seed.is_symlink():
            raise ReleaseError(
                "suite_inv2_violation",
                f"{entry_key}: {HYBRID_WORLD_SEED_FILE} must not be a symlink",
            )
        if per_seed.is_file():
            per_seed_leaks = check_hybrid_seed_sql_test_leak(
                seed_sql=per_seed.read_text(encoding="utf-8"),
                ground_truth=gt_parsed,
                split="test",
                scenario_key=entry_key,
                world_bindings=world_bindings,
                scenario_facts=canonical_facts,
                field_schema=field_schema,
                sub_goals=doc.get("sub_goals"),
            )
            if per_seed_leaks:
                raise ReleaseError("suite_inv2_violation", "; ".join(per_seed_leaks[:8]))
        for combined_seed in (
            suite_root / HYBRID_WORLD_SEED_FILE,
            suite_root / "seed" / "hybrid-world-seed.sql",
            suite_root / "seed" / "world.sql",
        ):
            if combined_seed.is_symlink():
                raise ReleaseError(
                    "suite_inv2_violation",
                    f"{entry_key}: hybrid seed {combined_seed.name!r} must not be a symlink",
                )
            if combined_seed.is_file():
                combined_leaks = check_hybrid_seed_sql_test_leak(
                    seed_sql=combined_seed.read_text(encoding="utf-8"),
                    ground_truth=gt_parsed,
                    split="test",
                    scenario_key=entry_key,
                    world_bindings=None,
                    scenario_facts=None,
                    field_schema=field_schema,
                    sub_goals=doc.get("sub_goals"),
                )
                if combined_leaks:
                    raise ReleaseError("suite_inv2_violation", "; ".join(combined_leaks[:8]))

    try:
        gt_doc = json.loads(gt_raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ReleaseError(
            "suite_scenario_unproved",
            f"{entry_key}: unreadable sealed ground truth JSON: {exc}",
        ) from exc
    if not isinstance(gt_doc, Mapping):
        raise ReleaseError(
            "suite_scenario_unproved",
            f"{entry_key}: sealed ground truth must be a JSON object",
        )

    from .alignment_gate import audit_materialized_scenario  # noqa: PLC0415

    alignment_report = audit_materialized_scenario(doc, gt_doc, world_dir=suite_root)
    checks_by_id = {chk.id: chk for chk in alignment_report.checks}
    pos_chk = checks_by_id.get("oracle.positive_control")
    neg_chk = checks_by_id.get("oracle.negative_control")
    solvable = bool(pos_chk is not None and pos_chk.verdict == "PASS")
    not_vacuous = bool(neg_chk is not None and neg_chk.verdict == "PASS")
    alignment_passed = not alignment_report.blocked

    if alignment_report.blocked:
        failed_details = [
            f"{chk.id} ({chk.observed})"
            for chk in alignment_report.checks
            if chk.verdict == "FAIL" and chk.severity == "BLOCK"
        ]
        raise ReleaseError(
            "suite_scenario_unproved",
            f"{entry_key}: alignment/oracle proof failed ({alignment_report.summary}): "
            + "; ".join(failed_details),
        )

    holds = bool(solvable and not_vacuous and alignment_passed)
    return {
        "holds": holds,
        "solvable": solvable,
        "not_vacuous": not_vacuous,
        "alignment_passed": alignment_passed,
        "alignment_summary": alignment_report.summary,
        "gates": {
            "materialized": True,
            "media_digest": True,
            "ground_truth_digest": True,
            "quality_passed": bool(quality.get("passed") is True),
            "inv2_isolated": True,
            "oracle_positive_control": solvable,
            "oracle_negative_control": not_vacuous,
            "alignment_passed": alignment_passed,
        },
        "weak": [],
        "assumed": [],
        "refused": [],
        "broken": [],
        "judged_only": False,
        "verifier_id": str(doc.get("verifier_id") or ""),
        "media_artifact_id": str(doc.get("media_artifact_id") or ""),
        "ground_truth_digest": actual_gt_digest,
    }


MEDIA_REQUIRED_MODALITIES: frozenset[str] = frozenset(
    m for m in SYNTHETIC_MODALITIES if m != "procedural_sim"
)


def materialized_proof_entry(verified: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a ``verify_materialized_scenario_sealed`` result into a format-2 ``ProofEntry``."""
    from ..proofs import utc_stamp

    holds = bool(verified.get("holds"))
    solvable = bool(verified.get("solvable", holds))
    not_vacuous = bool(verified.get("not_vacuous", holds))
    return {
        "format": 2,
        "holds": holds,
        "proved": holds,
        "kept_as_written": False,
        "ready": True,
        "solvable": solvable,
        "not_vacuous": not_vacuous,
        "why": "" if holds else str(verified.get("alignment_summary") or "alignment/oracle proof failed"),
        "proved_at": utc_stamp(),
        "assumed": [],
        "solution_steps": 0,
        "deferred": False,
        "judged_only": False,
        "outcome": "change",
        "controls": [],
        "leaks": [],
        "sources": [],
        "policy_checks": [],
        "evidence": {},
        "excused": [],
        "missing_tools": [],
        "blocked_reason": None if holds else "broken_check",
        "refused": not holds,
        "gates": dict(verified.get("gates") or {}),
        "verifier_id": str(verified.get("verifier_id") or ""),
        "media_artifact_id": str(verified.get("media_artifact_id") or ""),
        "ground_truth_digest": str(verified.get("ground_truth_digest") or ""),
    }


def _lock_private_dir(root: Path) -> None:
    if not root.exists():
        return
    if root.is_dir() and not root.is_symlink():
        os.chmod(root, 0o700)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            base = Path(dirpath)
            os.chmod(base, 0o700)
            for dname in dirnames:
                dpath = base / dname
                if not dpath.is_symlink():
                    os.chmod(dpath, 0o700)
            for fname in filenames:
                fpath = base / fname
                if not fpath.is_symlink():
                    os.chmod(fpath, 0o600)


def materialized_suite_ready(
    destination: Path,
    *,
    modality: str,
    wanted: int,
) -> tuple[bool, list[str]]:
    """Return ``(ready, problems)`` for a materialized synthetic-modality code-authoring workspace."""
    root = Path(destination)
    problems: list[str] = []
    config_path = root / MATERIALIZATION_CONFIG
    if not config_path.is_file() or config_path.is_symlink():
        problems.append(
            f"{MATERIALIZATION_CONFIG} is missing: call configure_materialization first"
        )
    else:
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                problems.append(f"{MATERIALIZATION_CONFIG} must be a JSON object")
        except (OSError, ValueError) as exc:
            problems.append(f"{MATERIALIZATION_CONFIG} is unreadable: {exc}")

    written = read_all(root)
    if len(written) < wanted:
        problems.append(
            f"only {len(written)}/{wanted} scenarios materialized; materialize {wanted - len(written)} more"
        )

    if (root / SCENARIOS).is_symlink():
        problems.append(f"{SCENARIOS}/ directory must not be a symlink")

    needs_media = modality in MEDIA_REQUIRED_MODALITIES
    for scenario in written:
        key = str(scenario.scenario_key or scenario.name).strip()
        if not isinstance(scenario.materialization_spec, dict) or not scenario.materialization_spec:
            problems.append(f"{key}: missing materialization_spec (must be created via materialize_batch / materialize_scenario)")
        if scenario.split not in ("train", "test"):
            problems.append(f"{key}: missing valid split ('train' or 'test')")
        if needs_media:
            media_path = str(scenario.media_path or "").strip()
            if not media_path:
                problems.append(f"{key}: missing media_path for modality {modality!r}")
            else:
                try:
                    _verify_relative_media_path(root, media_path, key)
                except ReleaseError as exc:
                    problems.append(exc.detail)

    return len(problems) == 0, problems


def finalize_materialized_workspace(
    workspace: Path,
    *,
    modality: str | None = None,
) -> dict[str, Any]:
    """Seal private ground truth, verify INV-1/INV-2 + digests, and refresh ``scenarios.json`` + ``proofs.json``.

    Safe to call repeatedly (idempotent) at the end of a materialized scenario-authoring stage.
    """
    from ..proofs import PROOFS

    root = Path(workspace)
    summary = verify_and_package_materialized_suite(root, None, modality=modality)
    _lock_private_dir(root / "private")

    scenarios_dir = root / SCENARIOS
    proofs: dict[str, Any] = {}
    if scenarios_dir.is_dir():
        for scenario_dir in sorted(p for p in scenarios_dir.iterdir() if p.is_dir()):
            if not is_materialized_scenario_dir(scenario_dir):
                continue
            key = scenario_dir.name
            verified = verify_materialized_scenario_sealed(
                root, key, f"{SCENARIOS}/{key}"
            )
            proofs[key] = materialized_proof_entry(verified)

    _atomic_write_json(root / PROOFS, proofs)
    write_index(read_all(root), root)
    return {
        "ok": True,
        "materialized_count": summary["materialized_count"],
        "splits": summary["splits"],
        "proofs_count": len(proofs),
        "keys": sorted(proofs),
    }


def delete_materialized_scenario_in_workspace(
    workspace: Path,
    scenario_key: str,
) -> dict[str, Any]:
    """Remove a materialized scenario folder and its private ground truth/spec/check artifacts."""
    from ..proofs import discard_proofs

    key = str(scenario_key or "").strip()
    if not key or not plain_name(key):
        raise ValueError(f"scenario_key {scenario_key!r} must be a plain directory name")
    root = Path(workspace)
    scenarios_root = root / SCENARIOS
    if scenarios_root.is_symlink():
        raise ValueError(f"{SCENARIOS!r} directory is a symlink; refusing delete")
    scenario_dir = scenarios_root / key
    if scenario_dir.is_symlink():
        raise ValueError(f"scenario directory {key!r} is a symlink; refusing delete")
    existed = scenario_dir.is_dir()
    if existed:
        resolved_scenarios = scenarios_root.resolve(strict=True)
        resolved_scenario = scenario_dir.resolve(strict=True)
        if not resolved_scenario.is_relative_to(resolved_scenarios):
            raise ValueError(f"scenario directory {key!r} escapes {SCENARIOS!r}; refusing delete")
        shutil.rmtree(scenario_dir)

    private_root = root / "private"
    if private_root.is_symlink():
        raise ValueError("private directory is a symlink; refusing delete")
    for rel_dir in (PRIVATE_GROUND_TRUTH_DIR, PRIVATE_SPECS_DIR, PRIVATE_CHECKS_DIR):
        if _has_symlink_component(root, Path(rel_dir)):
            raise ValueError(f"{rel_dir!r} traverses a symlink; refusing delete")

    gt_file = root / PRIVATE_GROUND_TRUTH_DIR / f"{key}.json"
    if gt_file.is_symlink():
        raise ValueError(f"private ground truth for {key!r} is a symlink; refusing delete")
    gt_file.unlink(missing_ok=True)

    spec_file = root / PRIVATE_SPECS_DIR / f"{key}.json"
    if spec_file.is_symlink():
        raise ValueError(f"private spec for {key!r} is a symlink; refusing delete")
    spec_file.unlink(missing_ok=True)

    private_checks_dir = root / PRIVATE_CHECKS_DIR / key
    if private_checks_dir.is_symlink():
        raise ValueError(f"private checks directory for {key!r} is a symlink; refusing delete")
    if private_checks_dir.is_dir():
        resolved_checks_root = (root / PRIVATE_CHECKS_DIR).resolve(strict=True)
        resolved_checks_dir = private_checks_dir.resolve(strict=True)
        if not resolved_checks_dir.is_relative_to(resolved_checks_root):
            raise ValueError(
                f"private checks directory for {key!r} escapes {PRIVATE_CHECKS_DIR!r}; refusing delete"
            )
        shutil.rmtree(private_checks_dir)
    discard_proofs(root, {key})
    _refresh_combined_world_seed_sql(root)
    remaining = read_all(root)
    write_index(remaining, root)
    return {
        "ok": True,
        "removed": key,
        "existed": existed,
        "remaining_count": len(remaining),
    }
