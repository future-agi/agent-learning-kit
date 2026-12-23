"""ALK Synthetic Modality Engine shared core (spec, rows, quality gates, adapter, sealing)."""

from __future__ import annotations

# Ensure ``corpora.adapters`` initializes before ``synth.adapter`` to avoid import cycles
# regardless of whether callers import ``fi.alk.synth`` or ``fi.alk.harness.corpora`` first.
import fi.alk.harness.corpora.adapters  # noqa: F401

from .adapter import SyntheticCorpusAdapter
from .detect import SynthDetectionResult, detect_synth_modality
from .infer import (
    SampleStyleStats,
    analyze_audio_sample,
    analyze_image_sample,
    infer_synth_spec,
)
from .materialize import (
    DocumentMaterializationSpec,
    MaterializationDirective,
    MaterializationResult,
    MaterializationType,
    MediaKind,
    MutationOp,
    ProceduralTaskMaterializationSpec,
    TypedMaterializationSpec,
    UtteranceMaterializationSpec,
    VisualMaterializationSpec,
    compute_materialization_digest,
    materialize_batch,
    materialize_scenario,
)
from .quality import QualityGateResult, QualityStats, compose_gates, run_with_rejection_sampling
from .rows import (
    DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES,
    SYNTH_PARQUET_COLUMNS,
    SYNTH_SPLIT_RULE,
    VALID_SPLITS,
    SynthRow,
    assign_split,
    plan_doc_splits,
    write_synth_parquet,
)
from .seal import SealedSyntheticCorpus, seal_procedural_bundle, seal_synthetic_corpus
from .spec import (
    CLOUD_TTS_BACKENDS,
    DEFAULT_PERTURB_PROFILE_BY_MODALITY,
    LOCAL_TTS_BACKENDS,
    SynthDifficulty,
    SynthModality,
    SynthSpec,
    TtsBackendName,
)

__all__ = [
    "CLOUD_TTS_BACKENDS",
    "DEFAULT_PERTURB_PROFILE_BY_MODALITY",
    "DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES",
    "LOCAL_TTS_BACKENDS",
    "SYNTH_PARQUET_COLUMNS",
    "SYNTH_SPLIT_RULE",
    "VALID_SPLITS",
    "DocumentMaterializationSpec",
    "MaterializationDirective",
    "MaterializationResult",
    "MaterializationType",
    "MediaKind",
    "MutationOp",
    "ProceduralTaskMaterializationSpec",
    "QualityGateResult",
    "QualityStats",
    "SampleStyleStats",
    "SealedSyntheticCorpus",
    "SynthDetectionResult",
    "SynthDifficulty",
    "SynthModality",
    "SynthRow",
    "SynthSpec",
    "SyntheticCorpusAdapter",
    "TtsBackendName",
    "TypedMaterializationSpec",
    "UtteranceMaterializationSpec",
    "VisualMaterializationSpec",
    "analyze_audio_sample",
    "analyze_image_sample",
    "assign_split",
    "compose_gates",
    "compute_materialization_digest",
    "detect_synth_modality",
    "infer_synth_spec",
    "materialize_batch",
    "materialize_scenario",
    "plan_doc_splits",
    "run_with_rejection_sampling",
    "seal_procedural_bundle",
    "seal_synthetic_corpus",
    "write_synth_parquet",
]
