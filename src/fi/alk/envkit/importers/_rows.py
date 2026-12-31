"""Shared deterministic row-to-envkit python_wheel builder, withholding, and scorers."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, Literal

import jsonschema

from fi.alk import __version__ as ALK_VERSION
from fi.alk.envkit.licenses import HostingPolicy, LicenseDecision
from fi.alk.envkit.manifest import (
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_ID,
    EnvDomain,
    EnvModality,
    EnvPackageManifest,
    load_manifest,
)
from fi.alk.envkit.refs import NAME_RE

from .contracts import (
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    UPSTREAM_LOCK_FILENAME,
    ImportErrorCode,
    ImportResult,
    StorageTier,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
from .tiers import classify_tier, normalize_spdx, require_byo_license_ack

__all__ = [
    "ANSWER_RE",
    "BLOB_RE",
    "MAX_IMPORT_TASKS",
    "LicenseResolution",
    "NormalizedRowTask",
    "ScorerKind",
    "allocate_split_budgets",
    "build_license_resolution",
    "build_reference_answer",
    "build_upstream_pin",
    "clean_summary",
    "clean_title",
    "extract_prompt_text",
    "extract_raw_license",
    "is_gzip_blob",
    "is_split_not_found",
    "make_module_name",
    "make_package_slug",
    "materialize_row_package",
    "normalize_license",
    "normalize_split",
    "parse_json_value",
    "sanitize_json_value",
    "score_boxed_math",
    "score_exact_match",
    "score_gsm8k",
    "score_json_schema",
    "score_multiple_choice",
    "score_response",
    "score_reverse_text",
    "toml_str",
    "withhold_dict",
    "write_notice",
    "write_upstream_pin",
]

MAX_IMPORT_TASKS: Final[int] = 5_000
_MAX_GZIP_SNIFF_BYTES: Final[int] = 4 * 1024 * 1024  # 4 MiB decompression cap

ANSWER_RE: Final[re.Pattern[str]] = re.compile(
    r"(^|[_.\-])(answers?|solutions?|ground_?truths?|gold\w*|targets?|expected\w*|"
    r"references?|oracle|correct\w*|canonical\w*|labels?|gt|pass_anchor|final_answer)"
    r"($|[_.\-])",
    re.IGNORECASE,
)
BLOB_RE: Final[re.Pattern[str]] = re.compile(r"^H4sI[A-Za-z0-9+/=]{200,}")

_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_SLUG_NON_ALNUM_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")
_HTML_ANGLE_RE: Final[re.Pattern[str]] = re.compile(r"[<>]")

_CODE_PACKAGE_LICENSES: Final[frozenset[str]] = frozenset(
    {"Apache-2.0", "MIT", "BSD-2-Clause", "BSD-3-Clause", "ISC", "CC0-1.0"}
)

_SPLIT_ALIASES: Final[dict[str, Literal["train", "validation", "test"]]] = {
    "train": "train",
    "training": "train",
    "validation": "validation",
    "val": "validation",
    "valid": "validation",
    "dev": "validation",
    "test": "test",
    "eval": "test",
    "evaluation": "test",
}


class ScorerKind(str, Enum):
    GSM8K = "gsm8k"
    BOXED_MATH = "boxed_math"
    EXACT_MATCH = "exact_match"
    MULTIPLE_CHOICE = "multiple_choice"
    JSON_SCHEMA = "json_schema"
    REVERSE_TEXT = "reverse_text"
    UNVERIFIED_RUBRIC = "unverified_rubric"
    EXTERNAL_CODE_EXEC = "external_code_exec"


@dataclass(frozen=True)
class NormalizedRowTask:
    """Single normalized row task ready for python_wheel materialization."""

    task_id: str
    split: Literal["train", "validation", "test"]
    prompt: str
    ground_truth: Any
    scorer_kind: ScorerKind
    metadata: Mapping[str, Any] = field(default_factory=dict)
    private_extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LicenseResolution:
    """Validated upstream license, package wrapper license, and storage tier."""

    upstream_spdx: str
    package_spdx: str
    tier: StorageTier
    hosting: HostingPolicy
    notes: tuple[str, ...] = ()


def toml_str(value: str) -> str:
    """Render a TOML basic double-quoted string safely."""
    return json.dumps(str(value), ensure_ascii=False)


def parse_json_value(value: Any) -> Any:
    """Decode JSON-encoded string cells when they represent JSON objects or arrays."""
    if isinstance(value, str) and value[:1] in "{[" and len(value) < 4_000_000:
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def is_split_not_found(exc: UpstreamImportError) -> bool:
    """Return True if ``exc`` signals a missing dataset split (``SPLIT_NOT_FOUND``)."""
    split_code = getattr(ImportErrorCode, "SPLIT_NOT_FOUND", None)
    if split_code is not None and exc.code == split_code:
        return True
    return getattr(exc.code, "value", str(exc.code)) == "SPLIT_NOT_FOUND"


def allocate_split_budgets(
    split_counts: Mapping[str, int],
    *,
    max_tasks: int = MAX_IMPORT_TASKS,
) -> dict[str, int]:
    """Compute per-split task budgets summing to at most ``max_tasks``."""
    positive = {
        split: int(count)
        for split, count in split_counts.items()
        if int(count) > 0
    }
    total = sum(positive.values())
    if total <= max_tasks or not positive:
        return positive

    keys = list(positive.keys())
    if len(keys) >= max_tasks:
        return {k: 1 for k in keys[:max_tasks]}

    alloc = {
        k: min(positive[k], max(1, (positive[k] * max_tasks) // total))
        for k in keys
    }
    while sum(alloc.values()) > max_tasks:
        largest = max((k for k in keys if alloc[k] > 1), key=lambda k: alloc[k])
        alloc[largest] -= 1
    while sum(alloc.values()) < max_tasks:
        candidates = [k for k in keys if alloc[k] < positive[k]]
        if not candidates:
            break
        best = max(candidates, key=lambda k: (positive[k] - alloc[k], k))
        alloc[best] += 1
    return alloc


def sanitize_json_value(value: Any, *, _depth: int = 0) -> Any:
    """Recursively coerce non-JSON-serializable cell values (bytes, dates, Decimals, images)."""
    if _depth > 16:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "[binary]"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(k): sanitize_json_value(v, _depth=_depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_json_value(item, _depth=_depth + 1) for item in value]
    if hasattr(value, "tobytes") and callable(value.tobytes):
        return "[binary]"
    return str(value)


def is_gzip_blob(value: Any) -> bool:
    """Return True if ``value`` is a gzip+base64 opaque blob (bounded against zip bombs)."""
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if BLOB_RE.match(stripped):
        return True
    if not stripped.startswith("H4sI") or len(stripped) < 24:
        return False
    try:
        raw = base64.b64decode(stripped, validate=True)
        if not raw.startswith(b"\x1f\x8b"):
            return False
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        decompressor.decompress(raw, _MAX_GZIP_SNIFF_BYTES)
        return bool(decompressor.eof or decompressor.unconsumed_tail)
    except Exception:
        return False


def withhold_dict(
    value: Any,
    *,
    path: str = "",
    depth: int = 0,
    hide: frozenset[str] | set[str] = frozenset(),
    keep: tuple[str, ...] = (),
    strip_blobs: bool = False,
) -> tuple[Any, dict[str, Any], list[str]]:
    """Recursively strip answer-like, explicitly hidden, and blob fields.

    Returns ``(clean_value, withheld_values_by_path, sorted_withheld_field_names)``.
    """
    withheld_values: dict[str, Any] = {}
    withheld_names: list[str] = []

    if depth > 8:
        return value, withheld_values, withheld_names

    if strip_blobs and is_gzip_blob(value):
        key = path or "blob"
        withheld_values[key] = value
        withheld_names.append(key)
        return None, withheld_values, withheld_names

    if isinstance(value, Mapping):
        clean_map: dict[str, Any] = {}
        for raw_key, raw_item in value.items():
            key_str = str(raw_key)
            dotted = f"{path}.{key_str}" if path else key_str
            is_hidden = (
                dotted in hide
                or key_str in hide
                or (ANSWER_RE.search(key_str) is not None and dotted not in keep and key_str not in keep)
            )
            if is_hidden:
                withheld_values[dotted] = raw_item
                withheld_names.append(dotted)
                continue
            decoded = parse_json_value(raw_item)
            if strip_blobs and is_gzip_blob(decoded):
                withheld_values[dotted] = raw_item
                withheld_names.append(dotted)
                continue
            clean_child, child_withheld, child_names = withhold_dict(
                decoded,
                path=dotted,
                depth=depth + 1,
                hide=hide,
                keep=keep,
                strip_blobs=strip_blobs,
            )
            withheld_values.update(child_withheld)
            withheld_names.extend(child_names)
            if clean_child is not None or not child_names:
                clean_map[key_str] = clean_child
        return clean_map, withheld_values, sorted(set(withheld_names))

    if isinstance(value, list):
        clean_list: list[Any] = []
        for idx, item in enumerate(value[:2000]):
            item_path = f"{path}[{idx}]" if path else f"[{idx}]"
            clean_item, child_withheld, child_names = withhold_dict(
                item,
                path=item_path,
                depth=depth + 1,
                hide=hide,
                keep=keep,
                strip_blobs=strip_blobs,
            )
            withheld_values.update(child_withheld)
            withheld_names.extend(child_names)
            if clean_item is not None or not child_names:
                clean_list.append(clean_item)
        return clean_list, withheld_values, sorted(set(withheld_names))

    return value, withheld_values, withheld_names


def _content_to_text(content: Any) -> str:
    content = parse_json_value(content)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, Mapping):
        if isinstance(content.get("text"), str):
            return content["text"]
        return json.dumps(sanitize_json_value(dict(content)), ensure_ascii=False)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
                elif "image" in str(item.get("type") or "").lower():
                    parts.append("[image]")
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    return str(content)


def extract_prompt_text(raw_prompt: Any, *, system_prompt: str | None = None) -> str:
    """Turn a string, chat message list, or Responses API list into prompt text."""
    decoded = parse_json_value(raw_prompt)
    turns: list[tuple[str, str]] = []

    if isinstance(decoded, str):
        if decoded.strip():
            turns.append(("user", decoded.strip()))
    elif isinstance(decoded, list):
        for item in decoded:
            item = parse_json_value(item)
            if isinstance(item, str):
                if item.strip():
                    turns.append(("user", item.strip()))
            elif isinstance(item, Mapping):
                role = str(item.get("role") or item.get("from") or "user").lower()
                text = _content_to_text(
                    item.get("content") if "content" in item else item.get("value")
                ).strip()
                if text:
                    turns.append((role, text))
    elif isinstance(decoded, Mapping):
        for key in ("prompt", "question", "input", "messages", "content", "text"):
            if key in decoded and decoded[key] is not None:
                return extract_prompt_text(decoded[key], system_prompt=system_prompt)

    if system_prompt and system_prompt.strip():
        has_system = any(role == "system" for role, _ in turns)
        if not has_system:
            turns.insert(0, ("system", system_prompt.strip()))

    if not turns:
        return ""
    if len(turns) == 1 and turns[0][0] == "user":
        return turns[0][1]
    return "\n\n".join(
        f"[{role}]\n{text}" if role != "user" else text for role, text in turns
    )


def normalize_split(raw_split: str) -> Literal["train", "validation", "test"]:
    """Map an upstream split name into envkit's C7 split vocabulary."""
    cleaned = str(raw_split or "train").strip().lower()
    if cleaned in _SPLIT_ALIASES:
        return _SPLIT_ALIASES[cleaned]
    if "val" in cleaned or "dev" in cleaned:
        return "validation"
    if "test" in cleaned or "eval" in cleaned:
        return "test"
    return "train"


def make_package_slug(prefix: str, repo: str, subpath: str = "") -> str:
    """Build a canonical envkit package name matching ``NAME_RE`` (3..40 chars)."""
    repo_tail = repo.split("/", 1)[-1]
    raw = f"{repo_tail}-{subpath}" if subpath else repo_tail
    slug_body = _SLUG_NON_ALNUM_RE.sub("-", raw.lower()).strip("-")
    if not slug_body:
        slug_body = "env"

    clean_prefix = _SLUG_NON_ALNUM_RE.sub("-", prefix.lower()).strip("-")
    candidate = f"{clean_prefix}-{slug_body}" if clean_prefix else slug_body
    if not candidate[0].isalpha():
        candidate = f"e-{candidate}"

    if len(candidate) > 40:
        digest = hashlib.sha256(f"{repo}#{subpath}".encode("utf-8")).hexdigest()[:6]
        keep_len = 40 - 1 - len(digest)
        trimmed = candidate[:keep_len].rstrip("-")
        candidate = f"{trimmed}-{digest}"

    while len(candidate) < 3:
        candidate += "0"

    if NAME_RE.fullmatch(candidate) is None:
        digest = hashlib.sha256(f"{prefix}:{repo}:{subpath}".encode("utf-8")).hexdigest()[:12]
        candidate = f"{clean_prefix[:20]}-{digest}"[:40].rstrip("-")
    return candidate


def make_module_name(package_slug: str) -> str:
    """Derive a valid, non-reserved Python module name from a package slug."""
    mod = package_slug.replace("-", "_")
    if not mod or not mod[0].isalpha():
        mod = f"env_{mod}"
    if mod == "fi" or mod.startswith("fi_"):
        mod = f"ext_{mod}"
    return mod


def clean_title(text: str, fallback: str) -> str:
    """Normalize a manifest title (1..120 chars, plain text, no angle brackets)."""
    cleaned = _CONTROL_CHAR_RE.sub(" ", str(text or ""))
    cleaned = _HTML_ANGLE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        cleaned = fallback
    return cleaned[:120].strip() or "Imported Environment"


def clean_summary(text: str, fallback: str) -> str:
    """Normalize a manifest summary (1..280 chars, no control chars)."""
    cleaned = _CONTROL_CHAR_RE.sub(" ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        cleaned = fallback
    return cleaned[:280].strip() or "Imported RL environment package."


def extract_raw_license(probe: UpstreamProbe | None) -> str | None:
    """Return the first raw license token declared on ``probe`` (card or ``license:`` tag)."""
    if probe is None:
        return None
    candidates: list[str] = []
    if isinstance(probe.card_license, str) and probe.card_license.strip():
        candidates.append(probe.card_license.strip())
    for tag in probe.tags:
        lower = tag.strip().lower()
        if lower.startswith("license:"):
            val = tag.split(":", 1)[1].strip()
            if val:
                candidates.append(val)
    for cand in candidates:
        try:
            normalize_spdx(cand)
            return cand
        except UpstreamImportError as exc:
            if exc.code is ImportErrorCode.LICENSE_UNKNOWN:
                continue
            raise
    return candidates[0] if candidates else None


def build_license_resolution(
    spdx: str,
    tier: StorageTier,
    decision: LicenseDecision,
    *,
    gated: bool = False,
    private: bool = False,
) -> LicenseResolution:
    """Assemble ``LicenseResolution`` from canonical ``tiers`` classification output."""
    notes: list[str] = []
    if tier is StorageTier.BYO:
        if gated or private:
            notes.append(f"Gated/private upstream mapped to Tier 3 BYO with ack ({spdx}).")
        else:
            notes.append(f"Tier 3 BYO license acknowledged: {spdx}")
    package_spdx = spdx if spdx in _CODE_PACKAGE_LICENSES else "Apache-2.0"
    return LicenseResolution(
        upstream_spdx=spdx,
        package_spdx=package_spdx,
        tier=tier,
        hosting=decision.hosting,
        notes=tuple(notes),
    )


def normalize_license(
    probe: UpstreamProbe | None,
    license_ack: str | None,
    *,
    featured: bool = False,
) -> LicenseResolution:
    """Evaluate upstream license via ``tiers`` (canonical SPDX, Tier 3 gated/private, exact ack)."""
    raw = extract_raw_license(probe)
    spdx = normalize_spdx(raw)
    gated = bool(probe and probe.gated)
    private = bool(probe and probe.private)
    tier, decision = classify_tier(
        spdx,
        featured=featured,
        gated=gated,
        private=private,
    )
    require_byo_license_ack(tier, spdx, license_ack)
    return build_license_resolution(
        spdx,
        tier,
        decision,
        gated=gated,
        private=private,
    )


def build_upstream_pin(
    ref: UpstreamRef,
    *,
    spdx: str,
    tier: StorageTier,
    oci_digests: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Construct and schema-validate an ``upstream.lock.json`` payload."""
    merged_digests: dict[str, str] = dict(ref.oci_digests)
    if oci_digests:
        for image, digest in oci_digests.items():
            merged_digests[str(image)] = str(digest)

    payload: dict[str, Any] = {
        "schema": PIN_SCHEMA_ID,
        "ecosystem": ref.ecosystem.value,
        "source_kind": ref.source_kind.value,
        "repo": ref.repo,
        "revision": ref.revision,
        "subpath": ref.subpath,
        "oci_digests": dict(sorted(merged_digests.items())),
        "upstream_url": ref.upstream_url,
        "license": {
            "spdx": spdx,
            "source_url": ref.upstream_url,
        },
        "tier": int(tier),
        "imported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "alk_version": str(ALK_VERSION or "0.0.0+unknown")[:64],
    }
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(instance=payload, schema=schema)
    return payload


def write_upstream_pin(dest: Path, pin: Mapping[str, Any]) -> Path:
    """Write ``upstream.lock.json`` deterministically into ``dest``."""
    pin_path = dest / UPSTREAM_LOCK_FILENAME
    pin_path.write_text(
        json.dumps(dict(pin), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return pin_path


def write_notice(
    dest: Path,
    *,
    title: str,
    holder: str,
    spdx: str,
    upstream_url: str,
    extra_sources: Sequence[tuple[UpstreamRef, str]] = (),
) -> Path:
    """Write the package ``NOTICE`` attribution file."""
    notice_path = dest / "NOTICE"
    parts = [
        f"{title}\n"
        f"Upstream Holder: {holder}\n"
        f"Upstream License: {spdx}\n"
        f"Upstream Source: {upstream_url}\n"
    ]
    for extra_ref, extra_spdx in extra_sources:
        extra_owner = extra_ref.repo.split("/", 1)[0]
        parts.append(
            f"\nDataset Source: {extra_ref.repo}@{extra_ref.revision}\n"
            f"Dataset Holder: {extra_owner}\n"
            f"Dataset License: {extra_spdx}\n"
            f"Dataset URL: {extra_ref.upstream_url}\n"
        )
    notice_path.write_text("".join(parts), encoding="utf-8")
    return notice_path


# ── Deterministic scorers (shared between _rows.py and generated verify.py) ──

_SCORER_SOURCE: Final[str] = r'''
_GSM8K_NUM_RE = re.compile(r"[-+]?\d+(?:,\d{3})*(?:\.\d+)?")
_ANSWER_TAG_RE = re.compile(r"<answer>(.*?)</answer>", re.IGNORECASE | re.DOTALL)
_REVERSED_TAG_RE = re.compile(r"<reversed_text>(.*?)</reversed_text>", re.IGNORECASE | re.DOTALL)
_MINERVA_ANSWER_RE = re.compile(r"(?:^|\n)\s*(?:final\s+)?answer\s*[:=]\s*(.+)", re.IGNORECASE)
_CHOICE_LETTER_RE = re.compile(r"\b([A-Za-z])\b")
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_FRAC_RE = re.compile(r"^\\frac\{([^{}]+)\}\{([^{}]+)\}$")


def _extract_last_boxed(text: str) -> str | None:
    if not text:
        return None
    idx = max(text.rfind("\\boxed{"), text.rfind("\\fbox{"))
    if idx < 0:
        return None
    brace_start = text.find("{", idx)
    if brace_start < 0:
        return None
    depth = 0
    for pos in range(brace_start, len(text)):
        ch = text[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[brace_start + 1 : pos]
    return None


def _parse_decimal(text: str) -> Decimal | None:
    cleaned = text.strip().replace(",", "").lstrip("$").rstrip(".")
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_fraction(text: str) -> Fraction | None:
    cleaned = text.strip()
    m = _FRAC_RE.match(cleaned)
    if m:
        num = _parse_decimal(m.group(1))
        den = _parse_decimal(m.group(2))
        if num is not None and den is not None and den != 0:
            return Fraction(num) / Fraction(den)
    dec = _parse_decimal(cleaned)
    if dec is not None:
        return Fraction(dec)
    return None


def _extract_gsm8k_number(text: str, *, require_delimiter: bool) -> str | None:
    if not text:
        return None
    if "####" in text:
        tail = text.rsplit("####", 1)[1].strip()
        m = _GSM8K_NUM_RE.search(tail)
        if m:
            return m.group(0).replace(",", "")
        return None
    if require_delimiter:
        return None
    matches = _GSM8K_NUM_RE.findall(text)
    if matches:
        return matches[-1].replace(",", "")
    return None


def score_gsm8k(response: str, ground_truth: Any) -> tuple[bool, str]:
    gt_str = str(ground_truth or "").strip()
    gt_num = _extract_gsm8k_number(gt_str, require_delimiter=False)
    if gt_num is None:
        return False, "invalid_ground_truth"
    pred_num = _extract_gsm8k_number(str(response or ""), require_delimiter=True)
    if pred_num is None:
        return False, "missing_gsm8k_delimiter"
    pred_dec = _parse_decimal(pred_num)
    gt_dec = _parse_decimal(gt_num)
    if pred_dec is not None and gt_dec is not None:
        return (pred_dec == gt_dec, "ok" if pred_dec == gt_dec else "wrong_number")
    return (pred_num == gt_num, "ok" if pred_num == gt_num else "wrong_number")


def _normalize_math_expr(text: str) -> str:
    s = str(text or "").strip()
    if s.startswith("$$") and s.endswith("$$") and len(s) >= 4:
        s = s[2:-2].strip()
    elif s.startswith("$") and s.endswith("$") and len(s) >= 2:
        s = s[1:-1].strip()
    s = s.replace("\\left", "").replace("\\right", "")
    s = s.replace("\\dfrac", "\\frac").replace("\\tfrac", "\\frac")
    s = s.replace("\\,", "").replace("\\!", "").replace("\\;", "")
    if s.startswith("\\text{") and s.endswith("}"):
        s = s[6:-1].strip()
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)
    s = re.sub(r"\s+", "", s)
    if s.endswith("."):
        s = s[:-1]
    return s


def score_boxed_math(response: str, ground_truth: Any) -> tuple[bool, str]:
    resp_text = str(response or "")
    extracted = _extract_last_boxed(resp_text)
    if extracted is None:
        minerva = _MINERVA_ANSWER_RE.findall(resp_text)
        if minerva:
            extracted = minerva[-1].strip()
    if extracted is None:
        return False, "missing_boxed_answer"

    gt_raw = str(ground_truth or "").strip()
    gt_boxed = _extract_last_boxed(gt_raw)
    gt_norm = _normalize_math_expr(gt_boxed if gt_boxed is not None else gt_raw)
    pred_norm = _normalize_math_expr(extracted)
    if not gt_norm:
        return False, "invalid_ground_truth"
    if pred_norm == gt_norm:
        return True, "ok"
    pred_frac = _parse_fraction(pred_norm)
    gt_frac = _parse_fraction(gt_norm)
    if pred_frac is not None and gt_frac is not None and pred_frac == gt_frac:
        return True, "ok"
    return False, "wrong_math_answer"


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).lower()


def _extract_targets(ground_truth: Any) -> list[str]:
    if isinstance(ground_truth, Mapping):
        for key in ("target", "targets", "answers", "answer", "ground_truth"):
            if key in ground_truth and ground_truth[key] is not None:
                return _extract_targets(ground_truth[key])
        return []
    if isinstance(ground_truth, (list, tuple)):
        out: list[str] = []
        for item in ground_truth:
            s = str(item).strip()
            if s:
                out.append(s)
        return out
    s = str(ground_truth or "").strip()
    return [s] if s else []


def score_exact_match(response: str, ground_truth: Any) -> tuple[bool, str]:
    resp_raw = str(response or "").strip()
    if not resp_raw:
        return False, "empty_response"
    tag_matches = _ANSWER_TAG_RE.findall(resp_raw)
    candidate = tag_matches[-1].strip() if tag_matches else resp_raw
    norm_cand = _normalize_text(candidate)
    targets = [_normalize_text(t) for t in _extract_targets(ground_truth)]
    if not targets:
        return False, "invalid_ground_truth"
    if norm_cand in targets:
        return True, "ok"
    return False, "exact_match_failed"


def _extract_choice_letter(text: str) -> str | None:
    s = str(text or "").strip()
    if not s:
        return None
    boxed = _extract_last_boxed(s)
    if boxed is not None:
        s = boxed.strip()
    else:
        tags = _ANSWER_TAG_RE.findall(s)
        if tags:
            s = tags[-1].strip()
        else:
            minerva = _MINERVA_ANSWER_RE.findall(s)
            if minerva:
                s = minerva[-1].strip()
    cleaned = s.strip("()[] .:")
    if len(cleaned) == 1 and cleaned.isalpha():
        return cleaned.upper()
    m = _CHOICE_LETTER_RE.search(s)
    if m and len(s) <= 16:
        return m.group(1).upper()
    return None


def score_multiple_choice(response: str, ground_truth: Any) -> tuple[bool, str]:
    gt_letter = _extract_choice_letter(str(ground_truth or ""))
    if gt_letter is None:
        return False, "invalid_ground_truth"
    pred_letter = _extract_choice_letter(str(response or ""))
    if pred_letter is None:
        return False, "missing_choice_letter"
    return (pred_letter == gt_letter, "ok" if pred_letter == gt_letter else "wrong_choice")


def _validate_simple_json_schema(instance: Any, schema: Mapping[str, Any]) -> tuple[bool, str]:
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        type_ok = (
            (expected_type == "object" and isinstance(instance, dict))
            or (expected_type == "array" and isinstance(instance, list))
            or (expected_type == "string" and isinstance(instance, str))
            or (expected_type == "boolean" and isinstance(instance, bool))
            or (expected_type == "integer" and isinstance(instance, int) and not isinstance(instance, bool))
            or (expected_type == "number" and isinstance(instance, (int, float)) and not isinstance(instance, bool))
            or (expected_type == "null" and instance is None)
        )
        if not type_ok:
            return False, f"schema_type_mismatch:{expected_type}"
    if "const" in schema and instance != schema["const"]:
        return False, "schema_const_mismatch"
    if "enum" in schema and isinstance(schema["enum"], list) and instance not in schema["enum"]:
        return False, "schema_enum_mismatch"
    if isinstance(instance, str):
        if isinstance(schema.get("minLength"), int) and len(instance) < schema["minLength"]:
            return False, "schema_min_length"
        if isinstance(schema.get("maxLength"), int) and len(instance) > schema["maxLength"]:
            return False, "schema_max_length"
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if isinstance(schema.get("minimum"), (int, float)) and instance < schema["minimum"]:
            return False, "schema_minimum"
        if isinstance(schema.get("maximum"), (int, float)) and instance > schema["maximum"]:
            return False, "schema_maximum"
    if isinstance(instance, dict):
        req = schema.get("required")
        if isinstance(req, list):
            for key in req:
                if key not in instance:
                    return False, f"schema_missing_required:{key}"
        props = schema.get("properties")
        if isinstance(props, Mapping):
            for key, sub_schema in props.items():
                if key in instance and isinstance(sub_schema, Mapping):
                    ok, reason = _validate_simple_json_schema(instance[key], sub_schema)
                    if not ok:
                        return False, reason
        if schema.get("additionalProperties") is False and isinstance(props, Mapping):
            extra_keys = set(instance.keys()) - set(props.keys())
            if extra_keys:
                return False, "schema_additional_properties"
    if isinstance(instance, list):
        if isinstance(schema.get("minItems"), int) and len(instance) < schema["minItems"]:
            return False, "schema_min_items"
        if isinstance(schema.get("maxItems"), int) and len(instance) > schema["maxItems"]:
            return False, "schema_max_items"
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for elem in instance:
                ok, reason = _validate_simple_json_schema(elem, item_schema)
                if not ok:
                    return False, reason
    return True, "ok"


def _synthesize_from_schema(schema: Mapping[str, Any]) -> Any:
    if "const" in schema:
        return schema["const"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    t = schema.get("type")
    if t == "object":
        props = schema.get("properties") if isinstance(schema.get("properties"), Mapping) else {}
        req = schema.get("required") if isinstance(schema.get("required"), list) else []
        out: dict[str, Any] = {}
        for key in req:
            sub = props.get(key) if isinstance(props.get(key), Mapping) else {"type": "string"}
            out[str(key)] = _synthesize_from_schema(sub)
        return out
    if t == "array":
        min_items = int(schema.get("minItems") or 0)
        item_schema = schema.get("items") if isinstance(schema.get("items"), Mapping) else {"type": "string"}
        return [_synthesize_from_schema(item_schema) for _ in range(min_items)]
    if t == "integer":
        return int(schema.get("minimum") or 0)
    if t == "number":
        return float(schema.get("minimum") or 0.0)
    if t == "boolean":
        return True
    if t == "null":
        return None
    min_len = int(schema.get("minLength") or 1)
    return "a" * max(1, min_len)


def score_json_schema(response: str, ground_truth: Any) -> tuple[bool, str]:
    raw = str(response or "").strip()
    if not raw:
        return False, "empty_response"
    fence = _CODE_FENCE_RE.search(raw)
    candidate_text = fence.group(1).strip() if fence else raw
    try:
        parsed = json.loads(candidate_text)
    except ValueError:
        return False, "invalid_json"

    if isinstance(ground_truth, Mapping) and "schema" in ground_truth and isinstance(ground_truth["schema"], Mapping):
        ok, reason = _validate_simple_json_schema(parsed, ground_truth["schema"])
        if not ok:
            return False, reason
        if "expected" in ground_truth and ground_truth["expected"] is not None:
            return (parsed == ground_truth["expected"], "ok" if parsed == ground_truth["expected"] else "json_mismatch")
        return True, "ok"

    schema_keys = {"$schema", "type", "properties", "required", "enum", "const"}
    if isinstance(ground_truth, Mapping) and any(k in ground_truth for k in schema_keys):
        return _validate_simple_json_schema(parsed, ground_truth)

    return (parsed == ground_truth, "ok" if parsed == ground_truth else "json_mismatch")


def score_reverse_text(response: str, ground_truth: Any) -> tuple[bool, str]:
    resp_raw = str(response or "")
    matches = _REVERSED_TAG_RE.findall(resp_raw)
    candidate = matches[-1] if matches else resp_raw.strip()
    expected = str(ground_truth or "")
    if not expected:
        return False, "invalid_ground_truth"
    return (candidate == expected, "ok" if candidate == expected else "wrong_reversed_text")


def score_response(response: str, ground_truth: Any, scorer_kind: str) -> tuple[bool, str]:
    kind = str(scorer_kind or "").strip().lower()
    if kind in ("gsm8k", "g8"):
        return score_gsm8k(response, ground_truth)
    if kind in ("boxed_math", "boxed", "bm"):
        return score_boxed_math(response, ground_truth)
    if kind in ("exact_match", "exact", "em"):
        return score_exact_match(response, ground_truth)
    if kind in ("multiple_choice", "mcq", "mc"):
        return score_multiple_choice(response, ground_truth)
    if kind in ("json_schema", "json", "js"):
        return score_json_schema(response, ground_truth)
    if kind in ("reverse_text", "rev", "rt"):
        return score_reverse_text(response, ground_truth)
    if kind in ("unverified_rubric", "rubric"):
        return False, "rubric_judge_required"
    if kind in ("external_code_exec", "code"):
        return False, "external_sandbox_runner_required"
    return False, f"unsupported_scorer:{kind}"


def build_reference_answer(ground_truth: Any, scorer_kind: str) -> str:
    kind = str(scorer_kind or "").strip().lower()
    if kind in ("gsm8k", "g8"):
        num = _extract_gsm8k_number(str(ground_truth or ""), require_delimiter=False)
        return f"#### {num}" if num is not None else str(ground_truth or "")
    if kind in ("boxed_math", "boxed", "bm"):
        gt_raw = str(ground_truth or "").strip()
        if "\\boxed{" in gt_raw:
            return gt_raw
        return f"\\boxed{{{gt_raw}}}"
    if kind in ("exact_match", "exact", "em"):
        targets = _extract_targets(ground_truth)
        return targets[0] if targets else str(ground_truth or "")
    if kind in ("multiple_choice", "mcq", "mc"):
        letter = _extract_choice_letter(str(ground_truth or ""))
        return letter if letter is not None else str(ground_truth or "")
    if kind in ("json_schema", "json", "js"):
        if isinstance(ground_truth, Mapping) and "expected" in ground_truth and ground_truth["expected"] is not None:
            return json.dumps(ground_truth["expected"], sort_keys=True)
        if isinstance(ground_truth, Mapping) and "schema" in ground_truth and isinstance(ground_truth["schema"], Mapping):
            return json.dumps(_synthesize_from_schema(ground_truth["schema"]), sort_keys=True)
        if isinstance(ground_truth, Mapping) and any(k in ground_truth for k in ("$schema", "type", "properties", "required", "enum", "const")):
            return json.dumps(_synthesize_from_schema(ground_truth), sort_keys=True)
        return json.dumps(ground_truth, sort_keys=True)
    if kind in ("reverse_text", "rev", "rt"):
        return f"<reversed_text>{ground_truth}</reversed_text>"
    return str(ground_truth or "")
'''

# Compile the shared scorer source into this module so _rows.py and generated
# held/verify.py share one exact implementation with zero drift.
exec(compile(_SCORER_SOURCE, __file__, "exec"), globals())  # noqa: S102


# ── Generated python_wheel package emitter ───────────────────────────────────

_WORLD_PY_TEMPLATE: Final[str] = '''"""Public world entrypoint for an imported row-based RL environment."""

from __future__ import annotations

from typing import Any

from fi.alk.extensions import Task, World, tool


class RowWorld(World):
    """Answer-submission world for imported row tasks (contains zero withheld answers)."""

    def reset(self, task: Task, seed: int) -> None:
        self._task_id = task.id
        self._seed = seed
        self._submitted = False
        self._answer = ""
        self._submissions: list[str] = []

    @tool(writes=True)
    def submit_answer(self, answer: str) -> dict[str, Any]:
        """Submit your final answer for the current task."""
        self._submitted = True
        self._answer = answer
        self._submissions.append(answer)
        return {"accepted": True, "task_id": self._task_id}

    def state(self) -> dict[str, Any]:
        return {
            "task_id": self._task_id,
            "submitted": self._submitted,
            "answer": self._answer,
            "submissions": list(self._submissions),
        }
'''

_TASKS_PY_TEMPLATE: Final[str] = '''"""Withheld task source for an imported row-based RL environment."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fi.alk.extensions import Task, TaskSource

_TASKS_PATH = Path(__file__).with_name("tasks.json")


class Tasks(TaskSource):
    """Loads split-partitioned tasks with ground truth isolated in ``Task.private``."""

    def __init__(self) -> None:
        payload = json.loads(_TASKS_PATH.read_text(encoding="utf-8"))
        self._by_split: dict[str, list[dict[str, Any]]] = payload["splits"]
        self._counts: dict[str, int] = {
            split_name: len(items)
            for split_name, items in self._by_split.items()
            if split_name in ("train", "test") or len(items) > 0
        }

    def splits(self) -> dict[str, int]:
        return dict(self._counts)

    def task(self, split: str, index: int) -> Task:
        items = self._by_split.get(split)
        if items is None or index < 0 or index >= len(items):
            raise IndexError(f"Task index {index} out of range for split {split!r}")
        row = items[index]
        return Task(
            id=str(row["task_id"]),
            split=row["split"],
            prompt=str(row["prompt"]),
            data=dict(row.get("metadata") or {}),
            private=dict(row.get("private") or {}),
        )
'''

_VERIFY_PY_HEADER: Final[str] = '''"""Withheld deterministic verifier and reference solution for imported row tasks."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task
'''

_VERIFY_PY_FOOTER: Final[str] = '''

def _extract_run_response(run: FinishedRun) -> str | None:
    if isinstance(run.state, Mapping) and run.state.get("submitted"):
        return str(run.state.get("answer") or "")
    for message in reversed(run.messages):
        if isinstance(message, Mapping) and str(message.get("role") or "").lower() == "assistant":
            content = str(message.get("content") or "")
            if content.strip():
                return content
    return None


class Held(EvidenceVerifier):
    """Deterministic verifier scoring submitted answers against withheld ground truth."""

    def verify(self, run: FinishedRun) -> Evidence:
        response = _extract_run_response(run)
        world_state = dict(run.state) if isinstance(run.state, Mapping) else {}
        if response is None:
            return Evidence(
                passed=False,
                world_state=world_state,
                components={"score": 0.0},
                reason="no_answer_submitted",
            )
        private = run.task.private
        ground_truth = private.get("ground_truth")
        scorer_kind = str(private.get("scorer_kind") or "exact_match")
        passed, reason = score_response(response, ground_truth, scorer_kind)
        return Evidence(
            passed=passed,
            world_state=world_state,
            components={"score": 1.0 if passed else 0.0},
            reason=reason,
        )


class Solve(Reference):
    """Reference policy submitting the canonical answer via ``submit_answer``."""

    def solve(self, task: Task, call: Any) -> None:
        private = task.private
        ground_truth = private.get("ground_truth")
        scorer_kind = str(private.get("scorer_kind") or "exact_match")
        answer = build_reference_answer(ground_truth, scorer_kind)
        call("submit_answer", answer=answer)
'''


_SHORT_SCORER_CODES: Final[dict[ScorerKind, str]] = {
    ScorerKind.GSM8K: "g8",
    ScorerKind.BOXED_MATH: "bm",
    ScorerKind.EXACT_MATCH: "em",
    ScorerKind.MULTIPLE_CHOICE: "mc",
    ScorerKind.JSON_SCHEMA: "js",
    ScorerKind.REVERSE_TEXT: "rt",
    ScorerKind.UNVERIFIED_RUBRIC: "rubric",
    ScorerKind.EXTERNAL_CODE_EXEC: "code",
}


def _deduplicate_tasks(
    tasks: Sequence[NormalizedRowTask],
) -> dict[Literal["train", "validation", "test"], list[dict[str, Any]]]:
    """Partition tasks into C7 splits and guarantee globally unique task IDs."""
    by_split: dict[Literal["train", "validation", "test"], list[dict[str, Any]]] = {
        "train": [],
        "validation": [],
        "test": [],
    }
    seen_ids: set[str] = set()

    for idx, task in enumerate(tasks):
        raw_id = _CONTROL_CHAR_RE.sub("", str(task.task_id or "").strip()).strip()
        split_prefix = f"{task.split}-"
        if not raw_id:
            base_id = f"{task.split}-{idx:04d}"
        elif raw_id.startswith(split_prefix):
            base_id = raw_id
        else:
            base_id = f"{split_prefix}{raw_id}"
        unique_id = base_id
        suffix = 1
        while unique_id in seen_ids:
            unique_id = f"{base_id}-{suffix}"
            suffix += 1
        seen_ids.add(unique_id)

        private_payload: dict[str, Any] = {
            "ground_truth": sanitize_json_value(task.ground_truth),
            "scorer_kind": _SHORT_SCORER_CODES.get(task.scorer_kind, task.scorer_kind.value),
        }
        if task.private_extra:
            private_payload["withheld"] = sanitize_json_value(dict(task.private_extra))

        by_split[task.split].append(
            {
                "task_id": unique_id,
                "split": task.split,
                "prompt": task.prompt,
                "metadata": sanitize_json_value(dict(task.metadata)),
                "private": private_payload,
            }
        )
    return by_split


def _render_manifest_toml(
    *,
    package_name: str,
    title: str,
    summary: str,
    domain: EnvDomain,
    modalities: Sequence[EnvModality],
    module_name: str,
    license_res: LicenseResolution,
    ref: UpstreamRef,
    train_count: int,
    test_count: int,
    validation_count: int,
    extra_data_sources: Sequence[tuple[UpstreamRef, str]] = (),
) -> str:
    owner = ref.repo.split("/", 1)[0]
    mod_list = ", ".join(toml_str(m.value) for m in modalities)
    lines = [
        f"schema = {toml_str(MANIFEST_SCHEMA_ID)}",
        'api = "1"',
        f"name = {toml_str(f'@upstream/{package_name}')}",
        'version = "1.0.0"',
        'kind = "python_wheel"',
        f"title = {toml_str(title)}",
        f"summary = {toml_str(summary)}",
        f"domain = {toml_str(domain.value)}",
        f"modalities = [{mod_list}]",
        f"withheld = [{toml_str(f'src/{module_name}/held/**')}]",
        'answer_exposure = "public_upstream"',
        "",
        "[license]",
        f"package = {toml_str(license_res.package_spdx)}",
        f"holder = {toml_str(owner)}",
        f"source_url = {toml_str(ref.upstream_url)}",
        'notice = "NOTICE"',
        "",
        "[[license.data]]",
        f"spdx = {toml_str(license_res.upstream_spdx)}",
        f"holder = {toml_str(owner)}",
        f"source_url = {toml_str(ref.upstream_url)}",
        f"attribution = {toml_str(f'Imported from {ref.repo}@{ref.revision[:12]}')}",
    ]
    for extra_ref, extra_spdx in extra_data_sources:
        extra_owner = extra_ref.repo.split("/", 1)[0]
        lines.extend(
            [
                "",
                "[[license.data]]",
                f"spdx = {toml_str(extra_spdx)}",
                f"holder = {toml_str(extra_owner)}",
                f"source_url = {toml_str(extra_ref.upstream_url)}",
                f"attribution = {toml_str(f'Imported dataset {extra_ref.repo}@{extra_ref.revision[:12]}')}",
            ]
        )
    lines.extend(
        [
            "",
            "[entrypoints]",
            f"world = {toml_str(f'{module_name}.world:RowWorld')}",
            f"tasks = {toml_str(f'{module_name}.held.tasks:Tasks')}",
            f"verifier = {toml_str(f'{module_name}.held.verify:Held')}",
            f"reference = {toml_str(f'{module_name}.held.verify:Solve')}",
            "",
            "[splits]",
            f"train = {train_count}",
            f"test = {test_count}",
        ]
    )
    if validation_count > 0:
        lines.append(f"validation = {validation_count}")
    lines.extend(
        [
            "",
            "[limits]",
            "max_turns = 10",
            "call_timeout_seconds = 30",
            "memory_mb = 1024",
            "",
        ]
    )
    return "\n".join(lines)


def _render_pyproject_toml(
    *,
    package_name: str,
    module_name: str,
    summary: str,
    package_spdx: str,
) -> str:
    return "\n".join(
        [
            "[build-system]",
            'requires = ["hatchling>=1.25,<2"]',
            'build-backend = "hatchling.build"',
            "",
            "[project]",
            f"name = {toml_str(package_name)}",
            'version = "1.0.0"',
            f"description = {toml_str(summary)}",
            'requires-python = ">=3.10"',
            f"license = {{ text = {toml_str(package_spdx)} }}",
            "dependencies = []",
            "",
            '[project.entry-points."fi.alk.environments"]',
            f"{module_name} = {toml_str(module_name)}",
            "",
            "[tool.hatch.build.targets.wheel]",
            f"packages = [{toml_str(f'src/{module_name}')}]",
            "",
            "[tool.hatch.build.targets.wheel.force-include]",
            f'{toml_str(MANIFEST_FILENAME)} = {toml_str(f"{module_name}/{MANIFEST_FILENAME}")}',
            "",
        ]
    )


def materialize_row_package(
    *,
    ref: UpstreamRef,
    dest: Path,
    name_prefix: str,
    title: str,
    summary: str,
    domain: EnvDomain,
    modalities: Sequence[EnvModality],
    tasks: Sequence[NormalizedRowTask],
    license_res: LicenseResolution,
    certifiable: bool,
    notes: Sequence[str] = (),
    extra_data_sources: Sequence[tuple[UpstreamRef, str]] = (),
) -> ImportResult:
    """Materialize normalized row tasks into a complete ``kind = "python_wheel"`` package."""
    if not tasks:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Upstream repository {ref.repo!r} produced zero usable tasks.",
            "Verify the upstream split names and row format.",
        )

    package_slug = make_package_slug(name_prefix, ref.repo, ref.subpath)
    module_name = make_module_name(package_slug)
    safe_title = clean_title(title, fallback=f"{name_prefix} {ref.repo}")
    safe_summary = clean_summary(summary, fallback=f"Imported from {ref.repo}.")

    by_split = _deduplicate_tasks(tasks)
    train_count = len(by_split["train"])
    validation_count = len(by_split["validation"])
    test_count = len(by_split["test"])

    pkg_dir = Path(dest)
    src_pkg_dir = pkg_dir / "src" / module_name
    held_dir = src_pkg_dir / "held"
    tasks_pkg_dir = held_dir / "tasks"
    tasks_pkg_dir.mkdir(parents=True, exist_ok=True)

    # Public files (zero row content / zero withheld answers).
    (src_pkg_dir / "__init__.py").write_text(
        f'"""Imported ALK environment package for {ref.repo}."""\n',
        encoding="utf-8",
    )
    (src_pkg_dir / "world.py").write_text(_WORLD_PY_TEMPLATE, encoding="utf-8")

    # Withheld files (matched by src/<module_name>/held/** and entrypoints).
    # Keep tasks.json inside the tasks subpackage so certify C5 treats it as
    # TaskSource data (checking Task.private isolation) rather than raw grader literals.
    (held_dir / "__init__.py").write_text(
        '"""Withheld tasks, answers, and verifier."""\n',
        encoding="utf-8",
    )
    (tasks_pkg_dir / "tasks.json").write_text(
        json.dumps({"splits": by_split}, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (tasks_pkg_dir / "__init__.py").write_text(_TASKS_PY_TEMPLATE, encoding="utf-8")
    (held_dir / "verify.py").write_text(
        _VERIFY_PY_HEADER + _SCORER_SOURCE + _VERIFY_PY_FOOTER,
        encoding="utf-8",
    )

    manifest_toml = _render_manifest_toml(
        package_name=package_slug,
        title=safe_title,
        summary=safe_summary,
        domain=domain,
        modalities=modalities,
        module_name=module_name,
        license_res=license_res,
        ref=ref,
        train_count=train_count,
        test_count=test_count,
        validation_count=validation_count,
        extra_data_sources=extra_data_sources,
    )
    (pkg_dir / MANIFEST_FILENAME).write_text(manifest_toml, encoding="utf-8")

    pyproject_toml = _render_pyproject_toml(
        package_name=package_slug,
        module_name=module_name,
        summary=safe_summary,
        package_spdx=license_res.package_spdx,
    )
    (pkg_dir / "pyproject.toml").write_text(pyproject_toml, encoding="utf-8")

    owner = ref.repo.split("/", 1)[0]
    write_notice(
        pkg_dir,
        title=safe_title,
        holder=owner,
        spdx=license_res.upstream_spdx,
        upstream_url=ref.upstream_url,
        extra_sources=extra_data_sources,
    )

    pin = build_upstream_pin(
        ref,
        spdx=license_res.upstream_spdx,
        tier=license_res.tier,
    )
    write_upstream_pin(pkg_dir, pin)

    manifest: EnvPackageManifest = load_manifest(pkg_dir)
    all_notes = tuple(dict.fromkeys([*license_res.notes, *notes]))
    return ImportResult(
        package_dir=pkg_dir,
        manifest=manifest,
        pin=pin,
        certifiable=certifiable,
        tier=license_res.tier,
        notes=all_notes,
    )
