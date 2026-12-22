"""Static codebase detector for synthetic modality environments (OCR, ASR, VQA, procedural)."""

from __future__ import annotations

import ast
import json
import math
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_SCAN_FILES = 500
MAX_SCAN_FILE_BYTES = 256 * 1024

_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".tox",
        ".eggs",
        ".next",
        ".nuxt",
        "site-packages",
        "coverage",
        ".cache",
    }
)

_SCAN_EXTENSIONS: frozenset[str] = frozenset({".py", ".ts", ".tsx", ".js", ".jsx"})

# ---------------------------------------------------------------------------
# Signal tables (pure-Python static regex/token patterns)
# ---------------------------------------------------------------------------

_OCR_STRONG_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("ocr:pytesseract", re.compile(r"\bpytesseract\b", re.IGNORECASE), 3.5),
    ("ocr:paddleocr", re.compile(r"\bpaddleocr\b|\bPaddleOCR\b"), 3.5),
    ("ocr:easyocr", re.compile(r"\beasyocr\b", re.IGNORECASE), 3.5),
    ("ocr:doctr", re.compile(r"\bdoctr\b|\bpython-doctr\b"), 3.5),
    ("ocr:trocr", re.compile(r"\bTrOCR\w*|\btrocr\b"), 3.5),
    ("ocr:donut", re.compile(r"\bDonutProcessor\b|\bdonut[-_]?base\b|\bnaver-clova-ix/donut\b", re.IGNORECASE), 3.5),
    ("ocr:layoutlm", re.compile(r"\bLayoutLM\w*|\blayoutlm\w*", re.IGNORECASE), 3.5),
    ("ocr:pdf2image", re.compile(r"\bpdf2image\b|\bconvert_from_path\b|\bconvert_from_bytes\b"), 3.0),
    ("ocr:pymupdf", re.compile(r"\bpymupdf\b|\b(?:import|from)\s+fitz\b|\bfitz\.open\b"), 3.0),
    ("ocr:tesseract", re.compile(r"\btesseract\b", re.IGNORECASE), 2.5),
    ("ocr:verifier", re.compile(r"\b(?:ocr_cer|document_fields|latex_ocr_cer|multilingual_ocr)\b"), 3.0),
)

_IMAGE_INPUT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("vision:image_url", re.compile(r"""["']image_url["']|\bimage_url\b""")),
    ("vision:input_image", re.compile(r"""["']input_image["']|\binput_image\b""")),
)

_OCR_DOMAIN_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("invoice", "ocr_kw:invoice", re.compile(r"\binvoices?\b", re.IGNORECASE)),
    ("receipt", "ocr_kw:receipt", re.compile(r"\breceipts?\b", re.IGNORECASE)),
    ("kyc_form", "ocr_kw:kyc", re.compile(r"\bkyc(?:_form)?\b|\bclaims?_form\b", re.IGNORECASE)),
    ("bank_statement", "ocr_kw:bank_statement", re.compile(r"\bbank[_\s]+statements?\b", re.IGNORECASE)),
    ("latex_sheet", "ocr_kw:latex", re.compile(r"\blatex\b|\bkatex\b|\bmath_ocr\b", re.IGNORECASE)),
    ("indic_letter", "ocr_kw:indic", re.compile(r"\bindic(?:_ocr|_letter)?\b|\bdevanagari\b", re.IGNORECASE)),
)

_ASR_STRONG_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("asr:whisper", re.compile(r"\b(?:openai[-_])?whisper\b|\bwhisper[-_](?:1|large|medium|small|tiny|turbo)\b", re.IGNORECASE), 3.5),
    ("asr:faster_whisper", re.compile(r"\bfaster_whisper\b|\bWhisperModel\b"), 3.5),
    ("asr:deepgram", re.compile(r"\bdeepgram\b", re.IGNORECASE), 3.5),
    ("asr:assemblyai", re.compile(r"\bassemblyai\b", re.IGNORECASE), 3.5),
    ("asr:audio_transcriptions", re.compile(r"audio/transcriptions|\baudio\.transcriptions\b"), 3.5),
    ("asr:nemo_asr", re.compile(r"\bnemo\.collections\.asr\b"), 3.5),
    ("asr:speech_to_text", re.compile(r"\bspeech_to_text\b|\bspeech-to-text\b", re.IGNORECASE), 3.0),
    ("asr:google_cloud_speech", re.compile(r"\bgoogle\.cloud\.speech\b|\bSpeechClient\b"), 3.5),
    ("asr:verifier", re.compile(r"\basr_error_rate\b|\btranscribe_audio\b"), 3.0),
)

_ASR_DOMAIN_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("clinic_intake", "asr_kw:clinic", re.compile(r"\bclinic\b|\bpatient\b|\bintake\b|\bmedical\b", re.IGNORECASE)),
    ("pharmacy_refill", "asr_kw:pharmacy", re.compile(r"\bpharmacy\b|\bprescription\b|\brefill\b", re.IGNORECASE)),
    ("banking_ivr", "asr_kw:banking_ivr", re.compile(r"\bbanking\b|\bivr\b|\bcardholder\b", re.IGNORECASE)),
    ("logistics", "asr_kw:logistics", re.compile(r"\blogistics\b|\bshipment\b|\bfreight\b|\bdelivery\b", re.IGNORECASE)),
    ("hinglish_support", "asr_kw:hinglish", re.compile(r"\bhinglish\b", re.IGNORECASE)),
)

_VQA_STRONG_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("vqa:vqa", re.compile(r"\bvqa\b|\bvisual_qa\b|\bvisual[-_\s]question[-_\s]answering\b", re.IGNORECASE), 3.5),
    ("vqa:ui_grounding", re.compile(r"\bui_grounding\b|\bgui_grounding\b|\bscreen_parse\b|\bomniparser\b", re.IGNORECASE), 3.5),
    ("vqa:chart_qa", re.compile(r"\bchart_?qa\b|\bplot_?qa\b|\bdashboard_?vqa\b|\bmcq_vqa\b", re.IGNORECASE), 3.5),
)

_VQA_CHART_PATTERN = re.compile(
    r"\b(?:bar_?chart|line_?chart|pie_?chart|scatter_?plot|chart|plot|dashboard|histogram|graph)\b",
    re.IGNORECASE,
)
_VQA_QA_CONTEXT_PATTERN = re.compile(
    r"\b(?:question|answer|vlm|vision|image_url|input_image|analyze_chart|read_chart|chart_image)\b",
    re.IGNORECASE,
)
_VQA_UI_PATTERN = re.compile(
    r"\b(?:ui_grounding|gui_grounding|screen_parse|screenshot|ui_screen|click_element|bounding_box)\b",
    re.IGNORECASE,
)

_PROCEDURAL_STRONG_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("proc:gymnasium", re.compile(r"\bgymnasium\b|\b(?:import|from)\s+gym\b|\bgym\.Env\b|\bgym\.make\b"), 3.0),
    ("proc:ortools", re.compile(r"\bortools\b|\bcp_model\b|\bCpSolver\b"), 3.5),
    ("proc:highspy", re.compile(r"\bhighspy\b|\bHighs\b"), 3.5),
    ("proc:pulp", re.compile(r"\b(?:import|from)\s+pulp\b|\bpulp\.LpProblem\b"), 3.0),
    ("proc:portsim", re.compile(r"\bportsim\b|\bberth(?:_?plan|_?task|_?solver|_?schedule)?\b", re.IGNORECASE), 3.5),
    ("proc:airops", re.compile(r"\bairops\b|\bstorm_day\b|\bairline_recovery\b", re.IGNORECASE), 3.5),
    ("proc:wordle", re.compile(r"\bwordle\b", re.IGNORECASE), 3.5),
    ("proc:cards", re.compile(r"\bcard_arithmetic\b|\bcountdown_cards\b", re.IGNORECASE), 3.5),
)

_PROCEDURAL_DOMAIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("portsim", re.compile(r"\bportsim\b|\bberth\b|\bquay\b|\bvessel\b|\bcrane\b", re.IGNORECASE)),
    ("airops", re.compile(r"\bairops\b|\bstorm_day\b|\bhighspy\b|\bcrew_recovery\b|\bflight_recovery\b", re.IGNORECASE)),
    ("wordle", re.compile(r"\bwordle\b", re.IGNORECASE)),
    ("cards", re.compile(r"\bcard_arithmetic\b|\bcountdown_cards\b", re.IGNORECASE)),
)

_MONEY_FIELD_RE = re.compile(
    r"(?:amount|total|subtotal|tax|price|balance|fee|cost|due|paid|credit|debit|discount|copay|fare|salary)",
    re.IGNORECASE,
)
_DATE_FIELD_RE = re.compile(r"(?:^date$|_date$|^dob$|date_of_birth|due_on|issued_on|timestamp)", re.IGNORECASE)
_SCHEMA_CLASS_HINT_RE = re.compile(
    r"(?:invoice|receipt|document|extract|ocr|field|form|kyc|claim|statement|result|output|response|chart|vqa|schema|parsed)",
    re.IGNORECASE,
)

_LANGUAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hi", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:hi|hi[-_]in|hin|hindi)\b|\bhi[-_]IN\b|[\u0900-\u097F])""", re.IGNORECASE)),
    ("ta", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:ta|ta[-_]in|tam|tamil)\b|\bta[-_]IN\b|[\u0B80-\u0BFF])""", re.IGNORECASE)),
    ("bn", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:bn|bn[-_]in|ben|bengali)\b|\bbn[-_]IN\b|[\u0980-\u09FF])""", re.IGNORECASE)),
    ("te", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:te|te[-_]in|tel|telugu)\b|\bte[-_]IN\b|[\u0C00-\u0C7F])""", re.IGNORECASE)),
    ("kn", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:kn|kn[-_]in|kan|kannada)\b|\bkn[-_]IN\b|[\u0C80-\u0CFF])""", re.IGNORECASE)),
    ("gu", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:gu|gu[-_]in|guj|gujarati)\b|\bgu[-_]IN\b|[\u0A80-\u0AFF])""", re.IGNORECASE)),
    ("ml", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:ml|ml[-_]in|mal|malayalam)\b|\bml[-_]IN\b|[\u0D00-\u0D7F])""", re.IGNORECASE)),
    ("pa", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:pa|pa[-_]in|pan|punjabi)\b|\bpa[-_]IN\b|[\u0A00-\u0A7F])""", re.IGNORECASE)),
    ("en", re.compile(r"""(?:lang(?:uage)?s?\s*[:=]\s*[^\n]*\b(?:en|en[-_]us|en[-_]gb|eng|english)\b|\ben[-_](?:US|GB)\b)""", re.IGNORECASE)),
)

_TS_INTERFACE_RE = re.compile(
    r"(?:export\s+)?(?:interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:=\s*)?\{([^{}]{1,4000})\}",
    re.MULTILINE,
)
_TS_FIELD_RE = re.compile(r"^\s*(?:readonly\s+)?([A-Za-z_][A-Za-z0-9_]*)\??\s*:\s*([^;\n,]+)", re.MULTILINE)


@dataclass
class SynthDetectionResult:
    """Result of statically inspecting an agent repository for synthetic modality signals."""

    modality: str | None
    domain: str | None
    confidence: float
    signals: list[str] = field(default_factory=list)
    inferred_field_schema: dict[str, Any] = field(default_factory=dict)
    detected_languages: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "modality": self.modality,
            "domain": self.domain,
            "confidence": self.confidence,
            "signals": list(self.signals),
            "inferred_field_schema": dict(self.inferred_field_schema),
            "detected_languages": list(self.detected_languages),
        }


_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")


def _normalize_identifier_text(text: str) -> str:
    """Split camelCase and snake_case identifiers into space-separated words for keyword matching."""
    return _CAMEL_BOUNDARY_RE.sub(r"\1 \2", text).replace("_", " ")


def _iter_source_files(repo_root: Path) -> list[Path]:
    """Deterministically collect bounded source files under ``repo_root``."""
    collected: list[Path] = []
    root_resolved = repo_root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".")
        )
        for fname in sorted(filenames):
            ext = Path(fname).suffix.lower()
            if ext not in _SCAN_EXTENSIONS:
                continue
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            try:
                size = fpath.stat().st_size
            except OSError:
                continue
            if size <= 0 or size > MAX_SCAN_FILE_BYTES:
                continue
            collected.append(fpath)
            if len(collected) >= MAX_SCAN_FILES:
                return collected
    return collected


def _normalize_field_type(raw_type: str, field_name: str) -> str:
    """Map Python / TypeScript / JSON-Schema type tokens to ALK document_fields types."""
    cleaned = raw_type.strip().lower()
    # Unwrap Optional[...] / Annotated[...] / Union[T, None] / T | None
    if "|" in cleaned:
        parts = [p.strip() for p in cleaned.split("|") if p.strip() not in ("none", "null", "undefined")]
        if parts:
            cleaned = parts[0]
    for wrapper in ("optional[", "annotated[", "union["):
        if cleaned.startswith(wrapper) and cleaned.endswith("]"):
            inner = cleaned[len(wrapper) : -1]
            first = inner.split(",", 1)[0].strip()
            if first:
                cleaned = first
    base = cleaned.split(".")[-1].split("[", 1)[0].strip()

    if base in ("bool", "boolean"):
        return "bool"
    if base in ("int", "integer"):
        return "int"
    if base in ("date", "datetime"):
        return "date"
    if base in ("decimal", "float", "number"):
        return "currency" if _MONEY_FIELD_RE.search(field_name) else "decimal"
    if base in ("str", "string"):
        if _DATE_FIELD_RE.search(field_name):
            return "date"
        if _MONEY_FIELD_RE.search(field_name) and "currency" in field_name.lower():
            return "string"
        return "string"
    return "string"


def _annotation_to_str(node: ast.AST | None) -> str:
    if node is None:
        return "str"
    try:
        return ast.unparse(node)
    except Exception:
        return "str"


def _base_names(node: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
        elif isinstance(base, ast.Subscript):
            if isinstance(base.value, ast.Name):
                names.add(base.value.id)
            elif isinstance(base.value, ast.Attribute):
                names.add(base.value.attr)
    return names


def _is_dataclass_decorated(node: ast.ClassDef) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name) and target.id == "dataclass":
            return True
        if isinstance(target, ast.Attribute) and target.attr == "dataclass":
            return True
    return False


def _extract_json_schema_properties_from_ast(tree: ast.AST) -> dict[str, str]:
    """Extract ``properties`` dicts from static JSON-schema literals in Python AST."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        props_node: ast.AST | None = None
        for k, v in zip(node.keys, node.values):
            if isinstance(k, ast.Constant) and k.value == "properties" and isinstance(v, ast.Dict):
                props_node = v
                break
        if props_node is None or not isinstance(props_node, ast.Dict):
            continue
        for pk, pv in zip(props_node.keys, props_node.values):
            if not (isinstance(pk, ast.Constant) and isinstance(pk.value, str)):
                continue
            fname = pk.value.strip()
            if not fname or fname.startswith("_"):
                continue
            raw_type = "string"
            raw_fmt = ""
            if isinstance(pv, ast.Dict):
                for sk, sv in zip(pv.keys, pv.values):
                    if isinstance(sk, ast.Constant) and isinstance(sv, ast.Constant):
                        if sk.value == "type" and isinstance(sv.value, str):
                            raw_type = sv.value
                        elif sk.value == "format" and isinstance(sv.value, str):
                            raw_fmt = sv.value
            if raw_fmt.lower() in ("date", "date-time"):
                found[fname] = "date"
            else:
                found[fname] = _normalize_field_type(raw_type, fname)
    return found


def _extract_python_schemas(source: str, *, file_has_extraction_signal: bool) -> dict[str, str]:
    """Parse Python AST for Pydantic BaseModel / TypedDict / JSON-schema extraction fields."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}

    # Find class names referenced directly in response_format / output_type / structured_output calls.
    referenced_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg in (
            "response_format",
            "output_type",
            "response_schema",
            "schema",
            "result_type",
        ):
            if isinstance(node.value, ast.Name):
                referenced_names.add(node.value.id)
        elif isinstance(node, ast.Call):
            fn_name = ""
            if isinstance(node.func, ast.Name):
                fn_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            if "structured_output" in fn_name.lower() or fn_name in ("parse", "model_validate"):
                for arg in node.args:
                    if isinstance(arg, ast.Name):
                        referenced_names.add(arg.id)

    extracted: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = _base_names(node)
        is_schema_cls = bool(bases & {"BaseModel", "TypedDict"}) or _is_dataclass_decorated(node)
        if not is_schema_cls:
            continue
        is_relevant = (
            file_has_extraction_signal
            or node.name in referenced_names
            or bool(_SCHEMA_CLASS_HINT_RE.search(node.name))
        )
        if not is_relevant:
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign):
                continue
            if not isinstance(stmt.target, ast.Name):
                continue
            fname = stmt.target.id
            if fname.startswith("_") or fname in ("model_config", "Config"):
                continue
            ann_str = _annotation_to_str(stmt.annotation)
            if "ClassVar" in ann_str:
                continue
            extracted.setdefault(fname, _normalize_field_type(ann_str, fname))

    if file_has_extraction_signal or referenced_names:
        for fname, ftype in _extract_json_schema_properties_from_ast(tree).items():
            extracted.setdefault(fname, ftype)

    return extracted


def _extract_ts_js_schemas(source: str, *, file_has_extraction_signal: bool) -> dict[str, str]:
    """Extract TypeScript interfaces or JSON-schema ``properties`` blocks near extraction sites."""
    extracted: dict[str, str] = {}
    for match in _TS_INTERFACE_RE.finditer(source):
        cls_name, body = match.group(1), match.group(2)
        if not (file_has_extraction_signal or _SCHEMA_CLASS_HINT_RE.search(cls_name)):
            continue
        for fmatch in _TS_FIELD_RE.finditer(body):
            fname = fmatch.group(1).strip()
            ftype_raw = fmatch.group(2).strip()
            if fname.startswith("_"):
                continue
            extracted.setdefault(fname, _normalize_field_type(ftype_raw, fname))

    if file_has_extraction_signal and '"properties"' in source:
        for obj_match in re.finditer(r'"properties"\s*:\s*(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', source):
            try:
                props = json.loads(obj_match.group(1))
            except ValueError:
                continue
            if isinstance(props, dict):
                for fname, spec in props.items():
                    if not isinstance(fname, str) or fname.startswith("_"):
                        continue
                    raw_type = spec.get("type", "string") if isinstance(spec, dict) else "string"
                    raw_fmt = spec.get("format", "") if isinstance(spec, dict) else ""
                    if str(raw_fmt).lower() in ("date", "date-time"):
                        extracted.setdefault(fname, "date")
                    else:
                        extracted.setdefault(fname, _normalize_field_type(str(raw_type), fname))
    return extracted


def _pick_domain(modality: str, domain_votes: dict[str, float], signals: Iterable[str]) -> str:
    if domain_votes:
        best_domain = sorted(domain_votes.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        return best_domain
    sig_set = set(signals)
    if modality == "ocr_document":
        return "invoice"
    if modality == "speech_asr":
        return "clinic_intake"
    if modality == "multimodal_vqa":
        if "vqa:ui_grounding" in sig_set:
            return "ui"
        return "charts"
    if modality == "procedural_sim":
        if "proc:ortools" in sig_set or "proc:portsim" in sig_set:
            return "portsim"
        if "proc:highspy" in sig_set or "proc:airops" in sig_set:
            return "airops"
        if "proc:wordle" in sig_set:
            return "wordle"
        if "proc:cards" in sig_set:
            return "cards"
        return "portsim"
    return "mixed"


def detect_synth_modality(repo_root: str | Path) -> SynthDetectionResult:
    """Statically scan ``repo_root`` for OCR, ASR, multimodal VQA, or procedural simulation signals."""
    root = Path(repo_root).expanduser()
    if not root.is_dir():
        return SynthDetectionResult(
            modality=None,
            domain=None,
            confidence=0.0,
            signals=[],
            inferred_field_schema={},
            detected_languages=[],
        )

    files = _iter_source_files(root)
    scores: dict[str, float] = {
        "ocr_document": 0.0,
        "speech_asr": 0.0,
        "multimodal_vqa": 0.0,
        "procedural_sim": 0.0,
    }
    domain_votes: dict[str, dict[str, float]] = {m: {} for m in scores}
    signals_seen: list[str] = []
    signals_set: set[str] = set()
    inferred_schema: dict[str, Any] = {}
    languages_seen: list[str] = []
    languages_set: set[str] = set()

    def _add_signal(sig: str) -> None:
        if sig not in signals_set:
            signals_set.add(sig)
            signals_seen.append(sig)

    for fpath in files:
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not text.strip():
            continue
        norm_text = _normalize_identifier_text(text)

        file_ocr_hit = False
        file_vqa_hit = False
        file_has_image_input = False

        for sig, pat, weight in _OCR_STRONG_PATTERNS:
            if pat.search(text):
                scores["ocr_document"] += weight
                _add_signal(sig)
                file_ocr_hit = True

        for sig, pat in _IMAGE_INPUT_PATTERNS:
            if pat.search(text):
                _add_signal(sig)
                file_has_image_input = True

        for dom, sig, pat in _OCR_DOMAIN_PATTERNS:
            if pat.search(text) or pat.search(norm_text):
                domain_votes["ocr_document"][dom] = domain_votes["ocr_document"].get(dom, 0.0) + 2.0
                _add_signal(sig)
                if file_ocr_hit or file_has_image_input:
                    scores["ocr_document"] += 2.0
                    file_ocr_hit = True
                else:
                    scores["ocr_document"] += 0.5

        for sig, pat, weight in _ASR_STRONG_PATTERNS:
            if pat.search(text):
                scores["speech_asr"] += weight
                _add_signal(sig)

        for dom, sig, pat in _ASR_DOMAIN_PATTERNS:
            if pat.search(text) or pat.search(norm_text):
                domain_votes["speech_asr"][dom] = domain_votes["speech_asr"].get(dom, 0.0) + 1.5
                _add_signal(sig)

        for sig, pat, weight in _VQA_STRONG_PATTERNS:
            if pat.search(text) or pat.search(norm_text):
                scores["multimodal_vqa"] += weight
                _add_signal(sig)
                file_vqa_hit = True

        if (_VQA_CHART_PATTERN.search(text) or _VQA_CHART_PATTERN.search(norm_text)) and (
            _VQA_QA_CONTEXT_PATTERN.search(text)
            or _VQA_QA_CONTEXT_PATTERN.search(norm_text)
            or file_has_image_input
            or file_vqa_hit
        ):
            scores["multimodal_vqa"] += 2.5
            domain_votes["multimodal_vqa"]["charts"] = (
                domain_votes["multimodal_vqa"].get("charts", 0.0) + 2.5
            )
            _add_signal("vqa:chart_vqa_pattern")
            file_vqa_hit = True

        if _VQA_UI_PATTERN.search(text) or _VQA_UI_PATTERN.search(norm_text):
            domain_votes["multimodal_vqa"]["ui"] = (
                domain_votes["multimodal_vqa"].get("ui", 0.0) + 2.0
            )
            if file_has_image_input or file_vqa_hit:
                scores["multimodal_vqa"] += 2.0
                _add_signal("vqa:ui_screen_pattern")
                file_vqa_hit = True

        for sig, pat, weight in _PROCEDURAL_STRONG_PATTERNS:
            if pat.search(text) or (
                sig in ("proc:portsim", "proc:airops", "proc:wordle", "proc:cards")
                and pat.search(norm_text)
            ):
                scores["procedural_sim"] += weight
                _add_signal(sig)

        for dom, pat in _PROCEDURAL_DOMAIN_PATTERNS:
            if pat.search(text) or pat.search(norm_text):
                domain_votes["procedural_sim"][dom] = (
                    domain_votes["procedural_sim"].get(dom, 0.0) + 2.0
                )

        # If image_url/input_image appeared without strong VQA cues, credit OCR lightly.
        if file_has_image_input and not file_vqa_hit:
            scores["ocr_document"] += 1.0

        for lang_code, pat in _LANGUAGE_PATTERNS:
            if pat.search(text) and lang_code not in languages_set:
                languages_set.add(lang_code)
                languages_seen.append(lang_code)

        # Extract Pydantic / TypedDict / TS / JSON-schema fields near OCR/extraction/VQA sites.
        file_has_extract = file_ocr_hit or file_vqa_hit or file_has_image_input
        if fpath.suffix.lower() == ".py":
            schema_fields = _extract_python_schemas(text, file_has_extraction_signal=file_has_extract)
        else:
            schema_fields = _extract_ts_js_schemas(text, file_has_extraction_signal=file_has_extract)
        for fname, ftype in schema_fields.items():
            inferred_schema.setdefault(fname, ftype)

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    top_modality, top_score = ranked[0]
    second_score = ranked[1][1]

    if top_score < 1.0:
        return SynthDetectionResult(
            modality=None,
            domain=None,
            confidence=0.0,
            signals=signals_seen,
            inferred_field_schema=inferred_schema,
            detected_languages=languages_seen,
        )

    strength = 1.0 - math.exp(-0.35 * top_score)
    margin = (top_score - second_score) / max(top_score, 1e-6)
    confidence = round(min(0.99, max(0.25, strength * (0.65 + 0.35 * margin))), 4)
    chosen_domain = _pick_domain(top_modality, domain_votes[top_modality], signals_seen)
    detected_langs = languages_seen if languages_seen else ["en"]

    return SynthDetectionResult(
        modality=top_modality,
        domain=chosen_domain,
        confidence=confidence,
        signals=signals_seen,
        inferred_field_schema=inferred_schema,
        detected_languages=detected_langs,
    )


__all__ = [
    "MAX_SCAN_FILES",
    "MAX_SCAN_FILE_BYTES",
    "SynthDetectionResult",
    "detect_synth_modality",
]
