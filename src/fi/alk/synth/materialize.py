"""Unified single-scenario & batched materialization contract for ALK synthetic modalities.

Exposes Pydantic v2 directives and results plus ``materialize_scenario()`` and
``materialize_batch()`` dispatchers that reuse a pooled offline Chromium session
across documents and visuals.
"""

from __future__ import annotations

import contextvars
import hashlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..harness.corpora.manifest import canonical_json_bytes
from .spec import SynthDifficulty, TtsBackendName

MaterializationType = Literal["document", "utterance", "dialogue", "visual", "procedural_task"]
MediaKind = Literal["image", "audio", "none"]


class MutationOp(BaseModel):
    """Composable edge-case mutation directive accepting flat operator parameters.

    Examples:
        ``{"op": "diagonal_stamp", "text": "VOID", "color": "#cc0000", "opacity": 0.7}``
        ``{"op": "torn_corner", "corner": "bottom_right", "severity": 0.3}``
        ``{"op": "street_horn_burst", "snr_db": 8.0}``
    """

    model_config = ConfigDict(extra="allow")

    op: str = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _coerce_mutation_input(cls, data: Any) -> Any:
        if isinstance(data, MutationOp):
            return data.model_dump()
        if isinstance(data, str):
            cleaned = data.strip()
            if not cleaned:
                raise ValueError("mutation op string must be non-empty")
            return {"op": cleaned}
        if isinstance(data, Mapping):
            out = dict(data)
            if not out.get("op"):
                if "operator" in out:
                    out["op"] = out.pop("operator")
                elif "name" in out:
                    out["op"] = out.pop("name")
            if isinstance(out.get("params"), Mapping):
                nested = dict(out.pop("params"))
                for k, v in nested.items():
                    out.setdefault(k, v)
            return out
        return data

    @field_validator("op")
    @classmethod
    def _validate_op(cls, value: str) -> str:
        cleaned = str(value).strip()
        if not cleaned:
            raise ValueError("MutationOp.op must be a non-empty string")
        return cleaned

    def params(self) -> dict[str, Any]:
        """Return flat parameter kwargs (excluding ``op``)."""
        return dict(self.model_extra or {})

    def to_op_dict(self) -> dict[str, Any]:
        """Return ``{"op": self.op, **params}`` suitable for perturbation dispatch."""
        return {"op": self.op, **self.params()}


def _coerce_mutations_list(value: Any) -> list[MutationOp]:
    if value is None:
        return []
    if isinstance(value, (str, Mapping, MutationOp)):
        return [MutationOp.model_validate(value)]
    if isinstance(value, Sequence):
        return [MutationOp.model_validate(item) for item in value]
    raise ValueError(f"mutations must be a sequence of MutationOp/dict/str, got {type(value).__name__}")


class DocumentMaterializationSpec(BaseModel):
    """Single-scenario OCR / document materialization specification."""

    model_config = ConfigDict(extra="forbid")

    family: str = "invoice"
    language: str = "en"
    difficulty: SynthDifficulty = "medium"
    template_variant: str | None = None
    field_overrides: dict[str, Any] = Field(default_factory=dict)
    field_schema: dict[str, Any] = Field(default_factory=dict)
    perturb_profile: str = "clean"
    mutations: list[MutationOp] = Field(default_factory=list)
    custom_html: str | None = None
    width: int = Field(default=860, ge=64, le=4096)
    height: int = Field(default=1120, ge=64, le=4096)
    task_family: Literal["fields", "page_ocr", "layout", "latex"] | None = None
    prompt: str | None = None
    brief: str | None = None
    font_paths: list[str] = Field(default_factory=list)
    katex_dir: str | None = None
    deadline_seconds: float = 60.0
    max_retries: int = Field(default=3, ge=0, le=10)
    max_destroyed_fraction: float = Field(default=0.80, gt=0.0, le=1.0)
    page_count: int | None = Field(default=None, ge=1, le=20)
    n_items: int | None = Field(default=None, ge=1, le=200)
    line_count: int | None = Field(default=None, ge=1, le=200)
    inter_state: bool | None = None
    vendor_state_code: str | None = None
    buyer_state_code: str | None = None
    state_codes: list[str] | None = None
    reverse_charge: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        out = dict(data)
        if "scan_profile" in out:
            raw_scan = out.pop("scan_profile")
            if not out.get("perturb_profile") and isinstance(raw_scan, str) and raw_scan.strip():
                out["perturb_profile"] = raw_scan.strip()
        raw_pp = out.get("perturb_profile")
        if isinstance(raw_pp, str) and raw_pp.strip():
            _photo_profile_aliases = {
                "desk_photo": "phone_desk_photo",
                "curl": "phone_desk_photo",
                "paper_curl": "phone_desk_photo",
                "glare": "phone_flash_photo",
                "flash_glare": "phone_flash_photo",
                "flash_photo": "phone_flash_photo",
            }
            mapped_pp = _photo_profile_aliases.get(raw_pp.strip().lower().replace("-", "_"))
            if mapped_pp:
                out["perturb_profile"] = mapped_pp
        from .document._pools import DOCUMENT_FAMILIES, resolve_domain_families
        from .document.templates import TEMPLATE_VARIANTS_BY_FAMILY, V2_MULTIPAGE_VARIANTS

        variant_to_family: dict[str, str] = {}
        for fam, buckets in TEMPLATE_VARIANTS_BY_FAMILY.items():
            for variants in buckets.values():
                for v in variants:
                    variant_to_family[v] = fam
        for fam, variants in V2_MULTIPAGE_VARIANTS.items():
            for v in variants:
                variant_to_family[v] = fam

        if "domain" in out:
            raw_domain = out.pop("domain")
            if isinstance(raw_domain, str) and raw_domain.strip():
                dom_clean = raw_domain.strip()
                dom_key = dom_clean.lower().replace("-", "_").replace(" ", "_")
                if dom_key in variant_to_family:
                    out.setdefault("family", variant_to_family[dom_key])
                    out.setdefault("template_variant", dom_clean)
                elif dom_key in DOCUMENT_FAMILIES:
                    out.setdefault("family", dom_key)
                else:
                    try:
                        resolved = resolve_domain_families(dom_clean)
                    except ValueError:
                        resolved = ()
                    if resolved:
                        out.setdefault("family", resolved[0])
                    else:
                        out.setdefault("family", dom_clean)
        raw_family = out.get("family")
        if isinstance(raw_family, str) and raw_family.strip():
            fam_clean = raw_family.strip()
            fam_key = fam_clean.lower().replace("-", "_").replace(" ", "_")
            if fam_key in variant_to_family:
                out["family"] = variant_to_family[fam_key]
                out.setdefault("template_variant", fam_clean)
        return out

    @field_validator("mutations", mode="before")
    @classmethod
    def _parse_mutations(cls, value: Any) -> list[MutationOp]:
        return _coerce_mutations_list(value)

    @field_validator("state_codes", mode="before")
    @classmethod
    def _parse_state_codes(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, (str, int)):
            raw_list: list[Any] = [value]
        elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
            raw_list = list(value)
        else:
            raise ValueError(f"state_codes must be a sequence of state code strings, got {type(value).__name__}")
        out: list[str] = []
        for item in raw_list:
            s = str(item).strip()
            if s.isdigit() and len(s) == 1:
                s = s.zfill(2)
            if s:
                out.append(s)
        return out or None


class UtteranceMaterializationSpec(BaseModel):
    """Single-scenario Speech / ASR utterance or multi-speaker dialogue materialization specification."""

    model_config = ConfigDict(extra="forbid")

    domain: str = "clinic_intake"
    language: str = "en"
    difficulty: SynthDifficulty = "medium"
    mode: Literal["utterance", "dialogue"] | None = None
    text: str | None = None
    written_form: str | None = None
    speakers: int | list[str] | None = None
    turns: list[Any] | None = None
    n_turns: int | None = Field(default=None, ge=1, le=50)
    dialogue_turns: list[Any] | None = None
    dialogue: dict[str, Any] | bool | None = None
    target_speaker: str | None = None
    hard_content_category: str | None = None
    include_barge_in: bool | None = None
    include_repair: bool | None = None
    include_crosstalk: bool | None = None
    entities: dict[str, Any] | None = None
    entity_extraction: bool | None = None
    verifier_id: str | None = None
    expected_snr_db: float | None = None
    expected_overlap_band: tuple[float, float] | list[float] | None = None
    soundscape: str | None = None
    speaker_channels: dict[str, Any] | None = None
    speaker_rir_presets: dict[str, Any] | None = None
    crosstalk_text: str | None = None
    crosstalk_snr_db: float | None = None
    telephony: bool | None = None
    tts_backend: TtsBackendName = "auto"
    tts_prefer: str | None = None
    prefer_tts_backend: str | None = None
    strict_tts: bool = False
    voice: str | None = None
    acoustic_profile: str = "clean"
    mutations: list[MutationOp] = Field(default_factory=list)
    slot_overrides: dict[str, Any] = Field(default_factory=dict)
    field_schema: dict[str, Any] = Field(default_factory=dict)
    prompt: str | None = None
    brief: str | None = None
    target_sample_rate: int | None = None
    max_retries: int = Field(default=3, ge=0, le=10)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            out = dict(data)
            if "perturb_profile" in out and "acoustic_profile" not in out:
                out["acoustic_profile"] = out.pop("perturb_profile")
            if out.get("tts_prefer") and not out.get("prefer_tts_backend"):
                out["prefer_tts_backend"] = out["tts_prefer"]
            elif out.get("prefer_tts_backend") and not out.get("tts_prefer"):
                out["tts_prefer"] = out["prefer_tts_backend"]
            return out
        return data

    @model_validator(mode="after")
    def _resolve_default_language(self) -> UtteranceMaterializationSpec:
        from .speech.factory import resolve_speech_language  # noqa: PLC0415

        self.language = resolve_speech_language(
            self.domain,
            self.language,
            language_explicit="language" in self.model_fields_set,
        )
        if self.tts_prefer and not self.prefer_tts_backend:
            self.prefer_tts_backend = self.tts_prefer
        elif self.prefer_tts_backend and not self.tts_prefer:
            self.tts_prefer = self.prefer_tts_backend
        return self

    @field_validator("mutations", mode="before")
    @classmethod
    def _parse_mutations(cls, value: Any) -> list[MutationOp]:
        return _coerce_mutations_list(value)


class VisualMaterializationSpec(BaseModel):
    """Single-scenario Multimodal VQA (charts, 6-panel BI dashboards, SaaS UI, briefs, custom HTML) spec."""

    model_config = ConfigDict(extra="forbid")

    domain: Literal[
        "charts",
        "dashboard",
        "ui",
        "design_brief",
        "design_briefs",
        "watercolour",
        "watercolour_briefs",
        "custom_html",
    ] = "charts"
    chart_type: str | None = None
    screen_type: str | None = None
    title: str | None = None
    data: dict[str, Any] | None = None
    layout_variant: str | None = None
    qa_tasks: list[dict[str, Any]] | None = None
    qa_types: list[str] | None = None
    ui_task_types: list[str] | None = None
    task_type: str | None = None
    panels: int | None = Field(default=None, ge=1, le=24)
    has_footnote: bool | None = None
    target_label: str | None = None
    target_controls: list[str] | list[dict[str, Any]] | None = None
    overlays: list[str] | list[dict[str, Any]] | None = None
    disabled_lookalike: bool | int | None = None
    viewport: str | dict[str, Any] | None = None
    viewport_preset: str | None = None
    skin: str | None = None
    series_names: list[str] | None = None
    verifier_id: str | None = None
    max_questions: int | None = Field(default=None, ge=1, le=20)
    difficulty: SynthDifficulty = "medium"
    language: str = "en"
    field_schema: dict[str, Any] = Field(default_factory=dict)
    custom_html: str | None = None
    visual_mutations: list[MutationOp] = Field(default_factory=list)
    width: int | None = None
    height: int | None = None
    viewport_width: int | None = None
    viewport_height: int | None = None
    brief: str | None = None
    prompt: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
    max_retries: int = Field(default=3, ge=0, le=10)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            out = dict(data)
            raw_dom = str(out.get("domain") or "").strip().lower()
            if raw_dom in ("bi_dashboard", "six_panel_dashboard"):
                out["domain"] = "dashboard"
            if "panel_count" in out and "panels" not in out:
                out["panels"] = out.pop("panel_count")
            if "saas_skin" in out and "skin" not in out:
                out["skin"] = out.pop("saas_skin")
            if "disabled_lookalikes" in out and "disabled_lookalike" not in out:
                out["disabled_lookalike"] = out.pop("disabled_lookalikes")
            if "ui_task_type" in out and "task_type" not in out:
                out["task_type"] = out.pop("ui_task_type")
            raw_muts = out.pop("mutations", None)
            if raw_muts is not None:
                existing = out.get("visual_mutations") or []
                if isinstance(existing, Sequence) and not isinstance(existing, (str, bytes)):
                    merged = list(existing)
                else:
                    merged = [existing]
                if isinstance(raw_muts, Sequence) and not isinstance(raw_muts, (str, bytes)):
                    merged.extend(raw_muts)
                else:
                    merged.append(raw_muts)
                out["visual_mutations"] = merged
            if out.get("custom_html") and "domain" not in out:
                out["domain"] = "custom_html"
            return out
        return data

    @field_validator("visual_mutations", mode="before")
    @classmethod
    def _parse_visual_mutations(cls, value: Any) -> list[MutationOp]:
        return _coerce_mutations_list(value)


class ProceduralTaskMaterializationSpec(BaseModel):
    """Single-scenario Procedural Simulation task materialization specification."""

    model_config = ConfigDict(extra="forbid")

    domain: Literal["portsim", "airops", "wordle", "cards", "card_arithmetic", "sqlfix"] = "portsim"
    difficulty_tier: Literal["easy", "medium", "hard", "mixed"] = "medium"
    parameters: dict[str, Any] = Field(default_factory=dict)
    operational_brief: str | None = None
    task_id: str | None = None
    prompt: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            out = dict(data)
            if "difficulty" in out and "difficulty_tier" not in out:
                out["difficulty_tier"] = out.pop("difficulty")
            return out
        return data


TypedMaterializationSpec = (
    DocumentMaterializationSpec
    | UtteranceMaterializationSpec
    | VisualMaterializationSpec
    | ProceduralTaskMaterializationSpec
)

_SPEC_CLASS_BY_TYPE: dict[str, type[BaseModel]] = {
    "document": DocumentMaterializationSpec,
    "utterance": UtteranceMaterializationSpec,
    "dialogue": UtteranceMaterializationSpec,
    "visual": VisualMaterializationSpec,
    "procedural_task": ProceduralTaskMaterializationSpec,
}


class MaterializationDirective(BaseModel):
    """Unified scenario materialization directive embedded inside any Design scenario."""

    model_config = ConfigDict(extra="forbid")

    type: MaterializationType
    spec: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _coerce_spec_model(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            out = dict(data)
            raw_spec = out.get("spec")
            if isinstance(raw_spec, BaseModel):
                out["spec"] = raw_spec.model_dump(mode="python")
            return out
        return data

    @model_validator(mode="after")
    def _validate_typed_spec(self) -> MaterializationDirective:
        spec_cls = _SPEC_CLASS_BY_TYPE[self.type]
        validated = spec_cls.model_validate(self.spec)
        self.spec = validated.model_dump(mode="python")
        return self

    def typed_spec(self) -> TypedMaterializationSpec:
        """Return the validated typed Pydantic specification model for ``self.type``."""
        spec_cls = _SPEC_CLASS_BY_TYPE[self.type]
        return spec_cls.model_validate(self.spec)  # type: ignore[return-value]


class MaterializationResult(BaseModel):
    """Deterministic output of materializing one scenario across any modality."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    media_kind: MediaKind
    media_mime: str | None = None
    media_bytes: bytes | None = None
    media_pages: list[dict[str, Any]] = Field(default_factory=list)
    pdf_bytes: bytes | None = None
    sample_rate: int | None = None
    ground_truth: dict[str, Any]
    prompt: str
    verifier_id: str
    quality: dict[str, Any]
    digest: str
    metadata: dict[str, Any] = Field(default_factory=dict)


def compute_materialization_digest(
    *,
    media_kind: str,
    media_mime: str | None,
    media_bytes: bytes | None,
    sample_rate: int | None,
    ground_truth: Mapping[str, Any],
    prompt: str,
    verifier_id: str,
    media_pages: Sequence[Mapping[str, Any]] | None = None,
    pdf_bytes: bytes | None = None,
) -> str:
    """Compute a deterministic ``sha256:...`` digest over media bytes + canonical GT + prompt."""
    media_sha = hashlib.sha256(media_bytes).hexdigest() if media_bytes is not None else None
    payload: dict[str, Any] = {
        "media_kind": str(media_kind),
        "media_mime": media_mime,
        "media_sha256": media_sha,
        "sample_rate": int(sample_rate) if sample_rate is not None else None,
        "ground_truth": dict(ground_truth),
        "prompt": str(prompt),
        "verifier_id": str(verifier_id),
    }
    if media_pages and len(media_pages) > 1:
        payload["media_pages_sha256"] = [
            {
                "page_number": int(page.get("page_number", idx + 1)),
                "media_sha256": (
                    hashlib.sha256(bytes(page["media_bytes"])).hexdigest()
                    if isinstance(page.get("media_bytes"), (bytes, bytearray))
                    else None
                ),
                "media_mime": page.get("media_mime"),
            }
            for idx, page in enumerate(media_pages)
        ]
    if isinstance(pdf_bytes, (bytes, bytearray)) and len(pdf_bytes) > 0:
        payload["pdf_sha256"] = hashlib.sha256(bytes(pdf_bytes)).hexdigest()
    digest_hex = hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
    return f"sha256:{digest_hex}"


def _derive_batch_item_seed(base_seed: int, index: int) -> int:
    """Derive a collision-free deterministic per-item seed from ``(base_seed, index)``."""
    raw = hashlib.sha256(f"alk-materialize-batch:{int(base_seed)}:{int(index)}".encode("utf-8")).hexdigest()
    return int(raw[:15], 16)


_ACTIVE_SEAL_SECRET: contextvars.ContextVar[bytes | None] = contextvars.ContextVar(
    "alk_active_seal_secret",
    default=None,
)


@contextmanager
def use_seal_secret(secret: bytes | str | None) -> Iterator[None]:
    """Scope a seal secret across materialization calls without altering caller signatures."""
    if isinstance(secret, str):
        raw: bytes | None = secret.encode("utf-8") if secret else None
    elif isinstance(secret, (bytes, bytearray)):
        raw = bytes(secret) if secret else None
    else:
        raw = None
    token = _ACTIVE_SEAL_SECRET.set(raw)
    try:
        yield
    finally:
        _ACTIVE_SEAL_SECRET.reset(token)


def compose_framed_prompt(custom_prompt: str | None, generated_prompt: str) -> str:
    """Prepend a caller-supplied framing prompt ahead of a task-defining generated prompt.

    Preserves task-defining generated inputs (cards, targets, DDL/SQL, chart questions,
    MCQ options, UI grounding targets, output schemas) while honoring caller operational
    framing. If ``custom_prompt`` already contains ``generated_prompt`` verbatim, avoids
    duplicating it.
    """
    custom = str(custom_prompt or "").strip()
    generated = str(generated_prompt or "").strip()
    if not custom:
        return generated
    if not generated:
        return custom
    if generated in custom:
        return custom
    return f"{custom}\n\n{generated}"


def materialize_scenario(
    directive: MaterializationDirective | Mapping[str, Any],
    *,
    seed: int,
    split: str = "train",
    cache_dir: Path | str | None = None,
    renderer: Any = None,
    tts_backend: Any = None,
    seal_secret: bytes | str | None = None,
) -> MaterializationResult:
    """Materialize a single scenario directive into deterministic media, GT, quality, and digest."""
    parsed = (
        directive
        if isinstance(directive, MaterializationDirective)
        else MaterializationDirective.model_validate(directive)
    )
    typed = parsed.typed_spec()

    if parsed.type == "document":
        from .document.factory import materialize_document  # noqa: PLC0415

        assert isinstance(typed, DocumentMaterializationSpec)
        return materialize_document(
            typed,
            seed=int(seed),
            split=split,
            renderer=renderer,
        )

    if parsed.type == "dialogue":
        from .speech.factory import materialize_dialogue  # noqa: PLC0415

        assert isinstance(typed, UtteranceMaterializationSpec)
        return materialize_dialogue(
            typed,
            seed=int(seed),
            split=split,
            tts_backend=tts_backend,
            cache_dir=Path(cache_dir) if cache_dir is not None else None,
        )

    if parsed.type == "utterance":
        from .speech.factory import materialize_utterance  # noqa: PLC0415

        assert isinstance(typed, UtteranceMaterializationSpec)
        return materialize_utterance(
            typed,
            seed=int(seed),
            split=split,
            tts_backend=tts_backend,
            cache_dir=Path(cache_dir) if cache_dir is not None else None,
        )

    if parsed.type == "visual":
        from .multimodal.factory import materialize_visual  # noqa: PLC0415

        assert isinstance(typed, VisualMaterializationSpec)
        return materialize_visual(
            typed,
            seed=int(seed),
            split=split,
            renderer=renderer,
        )

    if parsed.type == "procedural_task":
        from .procedural.factory import materialize_task  # noqa: PLC0415

        assert isinstance(typed, ProceduralTaskMaterializationSpec)
        eff_secret = seal_secret if seal_secret is not None else _ACTIVE_SEAL_SECRET.get()
        return materialize_task(
            typed,
            seed=int(seed),
            split=split,
            seal_secret=eff_secret,
        )

    raise ValueError(f"unsupported materialization directive type {parsed.type!r}")


def materialize_batch(
    directives: Sequence[MaterializationDirective | Mapping[str, Any]],
    *,
    base_seed: int = 42,
    seeds: Sequence[int] | None = None,
    splits: Sequence[str] | None = None,
    cache_dir: Path | str | None = None,
    renderer: Any = None,
    tts_backend: Any = None,
) -> list[MaterializationResult]:
    """Materialize a sequence of directives, reusing a single pooled Chromium browser session."""
    parsed_list = [
        d if isinstance(d, MaterializationDirective) else MaterializationDirective.model_validate(d)
        for d in directives
    ]
    if not parsed_list:
        return []

    if splits is not None:
        if len(splits) != len(parsed_list):
            raise ValueError(
                f"splits length ({len(splits)}) must match directives length ({len(parsed_list)})"
            )
        eff_splits = [str(s).strip().lower() or "train" for s in splits]
    else:
        eff_splits = ["train"] * len(parsed_list)

    if seeds is not None:
        if len(seeds) != len(parsed_list):
            raise ValueError(
                f"seeds length ({len(seeds)}) must match directives length ({len(parsed_list)})"
            )
        eff_seeds = [int(s) for s in seeds]
    else:
        eff_seeds = [_derive_batch_item_seed(base_seed, idx) for idx in range(len(parsed_list))]

    needs_browser = renderer is None and any(
        d.type in ("document", "visual") for d in parsed_list
    )

    if needs_browser:
        from .document.render import ChromiumPagePool  # noqa: PLC0415

        with ChromiumPagePool() as pool:
            return [
                materialize_scenario(
                    item,
                    seed=eff_seeds[idx],
                    split=eff_splits[idx],
                    cache_dir=cache_dir,
                    renderer=pool,
                    tts_backend=tts_backend,
                )
                for idx, item in enumerate(parsed_list)
            ]

    return [
        materialize_scenario(
            item,
            seed=eff_seeds[idx],
            split=eff_splits[idx],
            cache_dir=cache_dir,
            renderer=renderer,
            tts_backend=tts_backend,
        )
        for idx, item in enumerate(parsed_list)
    ]


__all__ = [
    "DocumentMaterializationSpec",
    "MaterializationDirective",
    "MaterializationResult",
    "MaterializationType",
    "MediaKind",
    "MutationOp",
    "ProceduralTaskMaterializationSpec",
    "TypedMaterializationSpec",
    "UtteranceMaterializationSpec",
    "VisualMaterializationSpec",
    "compose_framed_prompt",
    "compute_materialization_digest",
    "materialize_batch",
    "materialize_scenario",
    "use_seal_secret",
]
