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

import hashlib
import importlib
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..catalogue import CATALOGUE, SubGoal, load_catalogue, save_catalogue
from ..contract import SYNTHETIC_MODALITIES
from ..folder import (
    EMPTY_READY,
    EMPTY_SETUP,
    SCENARIOS,
    check_file,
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
_PRIVATE_SPEC_STAGING_FILE = "materialization_spec.private.json"
PREVIEW_DIR = ".previews"
MATERIALIZE_CACHE_DIR = ".materialize-cache"

MODALITY_TO_DIRECTIVE_TYPE: dict[str, str] = {
    "ocr_document": "document",
    "speech_asr": "utterance",
    "multimodal_vqa": "visual",
    "procedural_sim": "procedural_task",
}

DIRECTIVE_TYPE_TO_MODALITY: dict[str, str] = {
    value: key for key, value in MODALITY_TO_DIRECTIVE_TYPE.items()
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
    }
)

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
        "theme",
        "viewport_width",
        "viewport_height",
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
    }
)
_PUBLIC_TEST_SPEC_LIST_STR_KEYS: frozenset[str] = frozenset(
    {
        "qa_types",
        "ui_task_types",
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
            "article",
            "latex_sheet",
            "indic_letter",
        ],
        "domain_aliases": ["finance", "mixed", "all"],
        "scan_profiles": [
            "clean",
            "office_scan",
            "phone_photo",
            "fax",
            "thermal_faded",
        ],
        "visual_mutations": {
            "torn_corner": "Physically tears a corner off the page; occluded fields are dropped from GT into occluded_fields (INV-3). Params: corner ('top_left'|'top_right'|'bottom_left'|'bottom_right'), severity (0.05..0.35; alias: fraction).",
            "diagonal_stamp": "Overlays a bold diagonal rubber stamp across the document. Params: text ('VOID'|'CANCELLED'|'PAID'|'DUPLICATE'|'CONFIDENTIAL'), color, opacity, rotation_deg (alias: angle).",
            "handwritten_overwrite": "Strikes through a printed field value and renders a handwritten corrected value as authoritative GT. Params: target_field, corrected_text (alias: new_value), ink_color (alias: color).",
            "coffee_stain": "Adds a translucent ring/blotch stain over a region or target field. Params: position (normalized [x, y] or named region) or target_field, opacity, radius.",
            "black_redaction": "Draws an opaque black redaction bar over a field; occluded field moves to occluded_fields (INV-3). Params: target_field, padding.",
            "creased_fold": "Adds realistic paper fold crease lines and shadow bands across the document. Params: axis ('horizontal'|'vertical'|'both'; alias: orientation), position (0.05..0.95), count (>=1), intensity.",
            "partial_occlusion": "Partially covers a target field while keeping it legible below occlusion threshold. Params: target_field, coverage (0.05..0.30; alias: fraction).",
            "low_dpi": "Downscales and re-upsamples image to simulate low-DPI messaging/WhatsApp compression. Params: dpi (72..150) or scale (0.48..0.85).",
            "heavy_blur": "Applies Gaussian/motion blur to simulate out-of-focus phone capture. Params: kernel_radius (alias: radius, sigma).",
            "skew_rotation": "Rotates scanned page slightly off-axis. Params: degrees (-12..12; alias: angle_deg, angle).",
        },
        "supports_custom_html_data_gt": True,
    },
    "speech_asr": {
        "directive_type": "utterance",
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
        "acoustic_mutations": {
            "telephony_8k": "Bandpass + 8kHz telephony resampling and mu-law/A-law codec artifacts.",
            "street_horn_burst": "Injects realistic sudden traffic/horn burst over part of the utterance. Params: snr_db, duration_ms, onset_ratio.",
            "call_center_crosstalk": "Blends background competing agent/caller chatter. Params: snr_db.",
            "fast_speech_rate": "Speeds up speech delivery cadence. Params: factor (1.15..1.45; alias: rate).",
            "clipping_distortion": "Applies hard microphone overdrive / peak clipping. Params: threshold (0.0..1.0), drive_db, mode ('hard'|'soft').",
            "packet_loss_jitter": "Drops short VoIP audio frames with PLC/jitter artifacts. Params: loss_rate (0.02..0.15), burst_ms.",
            "whisper_low_snr": "Attenuates voice level into low-SNR quiet/whispered capture. Params: snr_db, target_dbfs.",
        },
        "utterance_edge_cases": [
            "self_correction",
            "hinglish_code_switching",
            "hesitations_and_fillers",
            "otp_and_alphanumeric_readback",
            "medical_dosages_and_abbreviations",
        ],
        "tts_policy": {
            "local_training_safe": ["kokoro_onnx"],
            "cloud_eval_only_default": ["auto", "vertex", "gemini", "cartesia"],
            "forbidden": ["elevenlabs", "openai"],
        },
    },
    "multimodal_vqa": {
        "directive_type": "visual",
        "built_in_domains": [
            "charts",
            "ui",
            "mixed",
            "design_briefs",
            "watercolour_briefs",
        ],
        "visual_mutations": {
            "overlapping_labels": "Crowds data labels / tick marks to test precise visual reading.",
            "dual_axis_trap": "Uses two y-axes with different scales/units to test axis attribution.",
            "low_contrast_theme": "Applies muted dark/low-contrast palette to test foreground reading.",
            "dense_legend": "Adds many similar series/legend entries to test color-to-series matching.",
            "modal_occlusion": "Overlays a dismissible dialog/toast partially covering background UI.",
            "mobile_viewport": "Renders in narrow mobile viewport with wrapped/truncated controls.",
        },
        "qa_types": [
            "arithmetic",
            "trend",
            "extremum",
            "count",
            "legend_mapping",
            "element_grounding",
            "bbox_iou",
            "state_reading",
        ],
        "supports_custom_html_data_gt": True,
    },
    "procedural_sim": {
        "directive_type": "procedural_task",
        "built_in_domains": {
            "portsim": "CP-SAT verified maritime berth & quay scheduling",
            "airops": "HiGHS verified airline disruption recovery",
            "wordle": "Dictionary-calibrated 5-letter deduction tasks",
            "cards": "Exact-rational verified card arithmetic deals",
            "card_arithmetic": "Alias for 'cards' exact-rational verified card arithmetic deals",
        },
        "spec_fields": {
            "domain": "Built-in domain ('portsim' | 'airops' | 'wordle' | 'cards' | 'card_arithmetic').",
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
                "urgent_cargo": "Elevate priority weight on earliest vessel(s) (bool).",
                "time_limit": "CP-SAT solver time limit in seconds (float).",
                "workers": "CP-SAT solver worker thread count (int).",
            },
            "airops": {
                "capacity_drop": "Airport arrival/departure capacity drop level (int).",
                "delay_scale": "Inbound disruption delay multiplier (float).",
                "time_limit": "HiGHS MIP solver time limit in seconds (float).",
                "step": "Time discretization step size in minutes (int).",
            },
            "wordle": {
                "target_word": "Explicit 5-letter English target word (redacted from public scenario.json on test split).",
            },
            "cards": {
                "level": "Card arithmetic level ('24' | 'three-digit' | 'year' | 'four-digit').",
                "n_cards": "Number of cards dealt per hand (int).",
                "solver_time_limit": "Optional wall-clock cap in seconds (defaults to None for deterministic exhaustive search).",
            },
            "card_arithmetic": {
                "level": "Card arithmetic level ('24' | 'three-digit' | 'year' | 'four-digit').",
                "n_cards": "Number of cards dealt per hand (int).",
                "solver_time_limit": "Optional wall-clock cap in seconds (defaults to None for deterministic exhaustive search).",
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
) -> list[Any]:
    mod = _load_materialize_module()
    return list(
        mod.materialize_batch(
            directives,
            base_seed=base_seed,
            splits=splits,
            cache_dir=cache_dir,
        )
    )


def ensure_materialization_world(workspace: Path, design_name: str) -> None:
    """Ensure minimal valid environment release files exist for a synthetic-modality workspace.

    Synthetic modalities (`ocr_document`, `speech_asr`, `multimodal_vqa`, `procedural_sim`) do not
    need SQLite tables or tool handlers, yet `seal_environment_release` expects a valid minimal
    world snapshot (`manifest.json`, `world.sqlite`, `world.py`, `handlers/`, `tools.json`,
    `policy.json`) and `sub_goals.json`.
    """
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    if not (workspace / TOOLS).is_file():
        (workspace / TOOLS).write_text("[]\n", encoding="utf-8")
    if not (workspace / POLICY).is_file():
        (workspace / POLICY).write_text('{"rules": []}\n', encoding="utf-8")
    if not (workspace / CATALOGUE).is_file():
        (workspace / CATALOGUE).write_text('{"sub_goals": []}\n', encoding="utf-8")
    (workspace / HANDLERS).mkdir(exist_ok=True)
    if not saved(workspace) or not (workspace / WORLD_MODULE).is_file() or not (workspace / DATABASE).is_file():
        world = GeneratedWorld()
        world.name = design_name
        world.tools = []
        world.handlers = {}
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


def _deterministic_seed(design_name: str, scenario_key: str) -> int:
    digest = hashlib.sha256(f"{design_name}:{scenario_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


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
            and "ground_truth" not in str(k).lower()
        }
    if isinstance(value, (list, tuple)):
        return [_strip_forbidden_gt_recursive(item) for item in value]
    return value


def _public_materialization_spec_for_split(
    materialization_spec: Mapping[str, Any], split: str
) -> dict[str, Any]:
    """Return the INV-2-safe public `materialization_spec` for `scenario.json`.

    - ``train`` split: preserves display & authoring fields while still stripping any
      embedded raw ``ground_truth`` dicts.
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
    """Strip solver/answer metrics from `quality` on held-out `test` scenarios (P2-1 / INV-2)."""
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
                            clean_metrics[str(mk)] = mv
                        clean_gate[str(gk)] = clean_metrics
                    else:
                        clean_gate[str(gk)] = gv
                clean_gates.append(clean_gate)
            cleaned[str(key)] = clean_gates
        else:
            cleaned[str(key)] = value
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
    """Strip any GT-like fields from metadata before saving into public `scenario.json`."""
    if not isinstance(raw_metadata, Mapping):
        return {}
    cleaned: dict[str, Any] = {}
    test_forbidden = _FORBIDDEN_TEST_ANSWER_KEYS | {
        "answer",
        "expected",
        "transcript",
        "optimal_value",
        "fields",
    }
    for key, value in raw_metadata.items():
        key_l = str(key).lower()
        if key_l in _FORBIDDEN_PUBLIC_GT_KEYS or "ground_truth" in key_l:
            continue
        if split == "test" and key_l in test_forbidden:
            continue
        cleaned[str(key)] = value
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


def _normalize_directive(
    modality: str, raw_directive: Any
) -> dict[str, Any]:
    if not isinstance(raw_directive, Mapping):
        raise ValueError("materialization must be an object with 'type' and 'spec'")
    expected_type = MODALITY_TO_DIRECTIVE_TYPE.get(modality)
    if expected_type is None:
        raise ValueError(f"modality {modality!r} does not support synthetic materialization")
    dtype = str(raw_directive.get("type") or expected_type).strip()
    if dtype != expected_type:
        raise ValueError(
            f"materialization.type {dtype!r} does not match design modality {modality!r} "
            f"(expected {expected_type!r})"
        )
    spec = raw_directive.get("spec")
    if not isinstance(spec, Mapping):
        raise ValueError("materialization.spec must be a JSON object")
    directive = {"type": dtype, "spec": dict(spec)}
    validate_materialization_spec_inv1(directive)
    if modality == "speech_asr":
        if refusal := validate_tts_backend_in_mapping(directive):
            raise ValueError(refusal)
    return directive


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

    ground_truth = _extract_attr_or_key(result, "ground_truth", {})
    if not isinstance(ground_truth, Mapping):
        ground_truth = {"value": ground_truth}
    gt_bytes = _canonical_json_bytes(dict(ground_truth))
    ground_truth_digest = sha256_prefixed(gt_bytes)

    verifier_id = str(_extract_attr_or_key(result, "verifier_id", "") or "").strip()
    if not verifier_id:
        raise ValueError(f"materializer returned empty verifier_id for scenario {key!r}")
    prompt = str(_extract_attr_or_key(result, "prompt", "") or "").strip() or brief

    sub_goal_names = _parse_and_upsert_sub_goals(
        workspace, raw_sub_goals, verifier_id=verifier_id
    )

    scenario_dir = workspace / SCENARIOS / key
    checks_dir = scenario_dir / "checks"
    checks_dir.mkdir(parents=True, exist_ok=True)

    # Write media bytes if present.
    if has_media and media_bytes is not None:
        (scenario_dir / media_filename).write_bytes(media_bytes)

    # Write sealed ground_truth.json in the workspace scenario dir (moved to suite private/ during seal_design).
    (scenario_dir / "ground_truth.json").write_bytes(gt_bytes)

    # For held-out `test` scenarios, archive the full original `materialization_spec` under
    # `private/specs/<key>.json` (mode 0600) and stage a private copy for `release_view` ->
    # `verify_and_package_materialized_suite` relocation, while writing ONLY the display allowlist
    # into public `scenario.json`.
    public_spec = _public_materialization_spec_for_split(directive, split)
    public_quality = _sanitize_public_quality(quality, split=split)
    if split == "test":
        _atomic_write_json(
            workspace / PRIVATE_SPECS_DIR / f"{key}.json",
            directive,
            mode=0o600,
        )
        _atomic_write_json(
            scenario_dir / _PRIVATE_SPEC_STAGING_FILE,
            directive,
            mode=0o600,
        )
    else:
        (scenario_dir / _PRIVATE_SPEC_STAGING_FILE).unlink(missing_ok=True)

    # Write setup.py, ready.py, and any deterministic Python check files.
    (scenario_dir / "setup.py").write_text(EMPTY_SETUP, encoding="utf-8")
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
    public_metadata["seed"] = seed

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
        "tests": brief,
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
    _atomic_write_json(scenario_dir / "scenario.json", scenario_doc)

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
        "ground_truth_digest": ground_truth_digest,
        "sub_goals": list(sub_goal_names),
    }
    if occluded_fields:
        summary["occluded_fields"] = occluded_fields
    return summary


def configure_materialization_workspace(
    workspace: Path,
    *,
    design_name: str,
    modality: str,
    args: Mapping[str, Any],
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
    if modality == "speech_asr":
        if refusal := validate_tts_backend_in_mapping(args):
            raise ValueError(refusal)

    config: dict[str, Any] = {
        "schema_version": "futureagi.materialization-config.v1",
        "modality": modality,
        "directive_type": MODALITY_TO_DIRECTIVE_TYPE[modality],
        "domain": domain,
    }
    for opt_key in (
        "families",
        "languages",
        "voices",
        "tts_backend",
        "allow_training_with_cloud_tts",
        "solver",
        "default_scan_profile",
        "default_acoustic_profile",
        "default_difficulty",
        "field_schema",
        "mutations",
        "extra",
    ):
        if opt_key in args and args[opt_key] is not None:
            config[opt_key] = args[opt_key]
    if "languages" not in config:
        config["languages"] = ["en"]

    validate_materialization_spec_inv1(config, path="materialization_config")
    _atomic_write_json(workspace / MATERIALIZATION_CONFIG, config)
    ensure_materialization_world(workspace, design_name)

    response: dict[str, Any] = {
        "ok": True,
        "config_path": MATERIALIZATION_CONFIG,
        "modality": modality,
        "config": config,
        "mutation_catalog": MUTATION_CATALOGS[modality],
    }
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
) -> dict[str, Any]:
    raw_name = str(args.get("name") or "").strip()
    if not raw_name:
        raise ValueError("scenario 'name' is required")
    brief = str(args.get("brief") or args.get("description") or "").strip()
    if not brief:
        raise ValueError(f"scenario {raw_name!r}: 'brief' is required")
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
    raw_seed = args.get("seed")
    if raw_seed is None:
        seed = _deterministic_seed(design_name, key)
    else:
        if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
            raise ValueError(f"scenario {name!r}: 'seed' must be an integer")
        seed = raw_seed
    return {
        "key": key,
        "name": name,
        "brief": brief,
        "use_case": use_case,
        "tags": tags,
        "split": split,
        "must_pass": must_pass,
        "persona": dict(persona) if isinstance(persona, Mapping) else None,
        "sub_goals": list(sub_goals),
        "directive": directive,
        "seed": seed,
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
    parsed = _parse_scenario_request(design_name, modality, args)
    ensure_materialization_world(workspace, design_name)
    cache_dir = workspace / MATERIALIZE_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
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
    summary = _write_single_materialized_scenario(
        workspace,
        key=parsed["key"],
        name=parsed["name"],
        brief=parsed["brief"],
        use_case=parsed["use_case"],
        tags=parsed["tags"],
        split=parsed["split"],
        must_pass=parsed["must_pass"],
        persona=parsed["persona"],
        raw_sub_goals=parsed["sub_goals"],
        directive=parsed["directive"],
        seed=parsed["seed"],
        result=result,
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

    parsed_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            raise ValueError(f"scenarios[{idx}] must be an object")
        parsed = _parse_scenario_request(design_name, modality, item)
        if parsed["key"] in seen_keys:
            raise ValueError(f"duplicate scenario_key {parsed['key']!r} in materialize_batch")
        seen_keys.add(parsed["key"])
        if item.get("seed") is None:
            parsed["seed"] = base_seed + idx
        parsed_items.append(parsed)

    ensure_materialization_world(workspace, design_name)
    cache_dir = workspace / MATERIALIZE_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)

    results = _materialize_many(
        [item["directive"] for item in parsed_items],
        base_seed=base_seed,
        splits=[item["split"] for item in parsed_items],
        cache_dir=cache_dir,
    )
    if len(results) != len(parsed_items):
        raise RuntimeError(
            f"materialize_batch returned {len(results)} results for {len(parsed_items)} directives"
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
        summary = _write_single_materialized_scenario(
            workspace,
            key=parsed["key"],
            name=parsed["name"],
            brief=parsed["brief"],
            use_case=parsed["use_case"],
            tags=parsed["tags"],
            split=parsed["split"],
            must_pass=parsed["must_pass"],
            persona=parsed["persona"],
            raw_sub_goals=parsed["sub_goals"],
            directive=parsed["directive"],
            seed=parsed["seed"],
            result=result,
        )
        succeeded.append(summary)

    payload = {
        "ok": len(failed) == 0,
        "total": len(parsed_items),
        "succeeded_count": len(succeeded),
        "failed_count": len(failed),
        "succeeded": succeeded,
        "failed": failed,
    }
    return payload, len(failed) > 0


def preview_materialization_in_workspace(
    workspace: Path,
    *,
    modality: str,
    args: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Render a quick preview of one directive into `.previews/` without registering a scenario."""
    directive = _normalize_directive(modality, args.get("materialization"))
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


def _verify_relative_media_path(suite_root: Path, media_path: str, expected_key: str) -> Path:
    rel = Path(media_path)
    if (
        rel.is_absolute()
        or ".." in rel.parts
        or len(rel.parts) != 3
        or rel.parts[0] != SCENARIOS
        or rel.parts[1] != expected_key
    ):
        raise ReleaseError(
            "design_media_invalid",
            f"{expected_key}: media_path {media_path!r} must be scenarios/{expected_key}/<file>",
        )
    target = suite_root / rel
    if target.is_symlink() or not target.is_file():
        raise ReleaseError(
            "design_media_missing",
            f"{expected_key}: media file {media_path!r} is missing or a symlink",
        )
    return target


def verify_and_package_materialized_suite(
    suite_root: Path,
    environment_root: Path,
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
       in `environment_root` or under `suite_root/scenarios/`.
    7. Writes `splits.json` preserving each scenario's declared `"train"` / `"test"` split.
    """
    suite_root = Path(suite_root)
    environment_root = Path(environment_root)
    scenarios_dir = suite_root / SCENARIOS
    if not scenarios_dir.is_dir():
        return {"materialized_count": 0, "splits": {}}

    # INV-2 check on environment release: never leak ground_truth.json, private specs, or private/ into env!
    for env_file in environment_root.rglob("*"):
        if (
            env_file.name in ("ground_truth.json", _PRIVATE_SPEC_STAGING_FILE)
            or "private" in env_file.relative_to(environment_root).parts
        ):
            raise ReleaseError(
                "design_inv2_violation",
                f"agent-visible environment release contains forbidden ground-truth path: "
                f"{env_file.relative_to(environment_root).as_posix()}",
            )

    private_gt_root = suite_root / PRIVATE_GROUND_TRUTH_DIR
    private_specs_root = suite_root / PRIVATE_SPECS_DIR
    materialized_splits: dict[str, str] = {}
    materialized_count = 0

    for scenario_dir in sorted(p for p in scenarios_dir.iterdir() if p.is_dir()):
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
        if modality == "speech_asr" or full_mat_spec.get("type") == "utterance":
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

        # For held-out `test` scenarios, archive the full original `materialization_spec` under
        # `suite_root/private/specs/<key>.json` (mode 0600) and delete any staged copy inside `scenarios/`.
        if split == "test":
            _atomic_write_json(sealed_private_spec, dict(full_mat_spec), mode=0o600)
        staged_private_spec.unlink(missing_ok=True)

        # Scrub any raw GT keys, held-out spec secrets, and solver cost metrics out of public scenario.json (INV-2).
        sanitized_doc = _scrub_gt_keys_from_scenario_doc(doc)
        _atomic_write_json(scenario_json_path, sanitized_doc)

        materialized_splits[key] = split

    if materialized_count > 0:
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
        # Preserve declared train/test splits inside splits.json before seal_suite_release().
        (suite_root / SPLITS).write_bytes(dump_splits(materialized_splits))

    return {
        "materialized_count": materialized_count,
        "splits": materialized_splits,
    }


def verify_materialized_scenario_sealed(
    suite_root: Path,
    entry_key: str,
    entry_path: str,
) -> dict[str, Any]:
    """Deterministic proof verifier called by `seal_suite_release._prove_all` for materialized scenarios."""
    suite_root = Path(suite_root)
    scenario_dir = suite_root / entry_path
    scenario_json_path = scenario_dir / "scenario.json"
    if not scenario_json_path.is_file():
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

    sealed_gt = suite_root / PRIVATE_GROUND_TRUTH_DIR / f"{entry_key}.json"
    if not sealed_gt.is_file():
        raise ReleaseError(
            "suite_scenario_unproved",
            f"{entry_key}: private sealed ground truth missing at {PRIVATE_GROUND_TRUTH_DIR}/{entry_key}.json",
        )
    actual_gt_digest = sha256_prefixed(sealed_gt.read_bytes())
    if actual_gt_digest != doc.get("ground_truth_digest"):
        raise ReleaseError(
            "suite_scenario_unproved",
            f"{entry_key}: ground_truth_digest mismatch ({actual_gt_digest} != {doc.get('ground_truth_digest')})",
        )

    return {
        "holds": True,
        "gates": {
            "materialized": True,
            "media_digest": True,
            "ground_truth_digest": True,
            "quality_passed": True,
            "inv2_isolated": True,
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
