"""Unified ALK benchmark/corpus sealer registry, manifests, and fail-closed verification.

Implements Wave P2-3 (§5.1 & §6 of the Phase 2 Content & Catalog Plan):
- Explicit registry of ALL 15 commercially clean hosted bundles AND ALL 4 BYO-only bundles.
- Fail-closed hosted license gate: BYO-only bundles (``nayana_ocr`` [CC-BY-NC-4.0],
  ``fineproof`` [UNVERIFIED], ``mimo_v26_rl`` [UNVERIFIED], ``latex_ocr`` [UNVERIFIED])
  are ALWAYS refused under ``hosted=True``.
- Standardized per-bundle layout under ``dist/<bundle>/``:
  ``environment/``, ``suite/``, ``shards/`` (optional), ``ATTRIBUTION.md``,
  ``UPSTREAM_LICENSE`` (where required), and sorted LF-only ``manifest.sha256``.
- ``dist/catalog_manifest.json`` (``futureagi.catalog-manifest.v1``) — Platform's single
  source of truth with actual on-disk ``backed_task_count`` (never fabricated counts, and
  never the prohibited ``12,172,041`` figure).
- ``dist/gcs_upload_manifest.json`` (``futureagi.gcs-upload-manifest.v1``) — staged local
  object SHA-256 + byte manifest and single ``one_command`` string; NEVER executes any
  cloud/network upload.
- ``verify_sealed_bundle(..., hosted=True)`` & ``verify_all_bundles(...)`` ->
  ``dist/sealing_verification_report.json`` (``futureagi.sealing-verification-report.v1``).
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import mimetypes
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...harness.corpora.__main__ import _write_minimal_corpus_environment
from ...harness.corpora.adapters import (
    FleursAdapter,
    LatexOcrFixtureAdapter,
    SarvamOcrAdapter,
    StreetGeolocationAdapter,
)
from ...harness.corpora.index import (
    DEFAULT_REMOTE_MAX_WORKERS,
    count_corpus_document_overlap,
    discover_hf_fleurs_parquet_sources,
    fleurs_remote_row_transform,
    index_corpus,
    index_remote_corpus,
)
from ...harness.corpora.licenses import SPDX_TEXTS, license_text_sha256
from ...harness.corpora.manifest import (
    COMMERCIAL_HOSTABLE_SPDX,
    DEFAULT_REMOTE_MAX_ROW_GROUP_BYTES,
    MAX_BLIND_TASKS,
    UNVERIFIED_SPDX,
    CorpusLicense,
    CorpusRoster,
    is_corpus_bundle,
    load_corpus_suite,
    seal_corpus_suite,
    validate_license,
)
from ...harness.corpora.releases import select_blind_handles, verify_blind_handles_load
from ...harness.corpora.render import encode_pcm16_wav
from ...harness.corpora.verdict import (
    asr_verifier,
    latex_ocr_verifier,
    ocr_cer_verifier,
    street_geolocation_verifier,
    verifier_id_of,
)
from ...harness.releases import ReleaseError
from .._errors import BenchError
from ..runners._task_images import (
    TASK_IMAGE_MAP_SCHEMA,
    build_image_map_payload,
    load_image_map,
    validate_pinned_image_ref,
)

CATALOG_MANIFEST_SCHEMA = "futureagi.catalog-manifest.v1"
GCS_UPLOAD_MANIFEST_SCHEMA = "futureagi.gcs-upload-manifest.v1"
SEALING_REPORT_SCHEMA = "futureagi.sealing-verification-report.v1"
BUNDLE_SUITE_SCHEMA = "futureagi.sealed-bundle-suite.v1"
BUNDLE_ENV_SCHEMA = "futureagi.environment-release.v1"

DEFAULT_GCS_BUCKET = "gs://futureagi-rl-catalog-staging"
DEFAULT_GCS_PREFIX = "rl-catalog"

# Prohibited inflated count (includes 11.02M BYO-only Nayana rows) that must NEVER
# appear anywhere as a hosted count in catalog_manifest.json or reports.
_PROHIBITED_HOSTED_COUNT = 12_172_041

_SHA256_LINE_RE = re.compile(r"^(?P<sha>[0-9a-f]{64})  (?P<rel>.+)$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

_CANONICAL_SPLITS: tuple[str, str, str] = ("train", "validation", "test")


@dataclass(frozen=True)
class BundleSpec:
    """Authoritative metadata for one ALK hosted or BYO-only RL catalog bundle."""

    name: str
    spdx: str
    commercial_use: bool
    hosted_allowed: bool
    attribution: str
    evaluation_only: bool
    domain: str
    module: str
    adapter: str
    adapter_version: int
    verifier_id: str
    reward_unit: str
    cost_mode: str
    reward_shape: str
    upstream_total_tasks: int
    upstream_splits: Mapping[str, int]
    offline_self_contained: bool
    image_backed: bool = False
    require_upstream_license: bool = False
    byo_reason: str | None = None
    upstream_source: str = ""

    @property
    def license_text_sha256(self) -> str | None:
        if self.spdx in SPDX_TEXTS:
            return license_text_sha256(self.spdx)
        return None


@dataclass(frozen=True)
class SealedBundleRecord:
    """Result returned by sealing one bundle on disk."""

    name: str
    bundle_dir: Path
    split_counts: Mapping[str, int]
    backed_task_count: int
    blind_count: int
    environment_digest: str
    suite_digest: str
    manifest_sha256: str
    alk_commit: str
    sealed_at: str
    offline_fixture_used: bool = False


@dataclass(frozen=True)
class BundleVerificationResult:
    """Detailed verification result for one sealed bundle."""

    name: str
    bundle_dir: str
    ok: bool
    hosted: bool
    checks: Mapping[str, bool] = field(default_factory=dict)
    errors: tuple[str, ...] = ()
    spdx: str | None = None
    commercial_use: bool | None = None
    backed_task_count: int | None = None
    split_counts: Mapping[str, int] | None = None
    blind_count: int | None = None
    manifest_sha256: str | None = None
    file_count: int = 0
    offline_fixture_used: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "bundle_dir": self.bundle_dir,
            "ok": self.ok,
            "hosted": self.hosted,
            "checks": dict(self.checks),
            "errors": list(self.errors),
            "spdx": self.spdx,
            "commercial_use": self.commercial_use,
            "backed_task_count": self.backed_task_count,
            "split_counts": dict(self.split_counts) if self.split_counts is not None else None,
            "blind_count": self.blind_count,
            "manifest_sha256": self.manifest_sha256,
            "file_count": self.file_count,
            "offline_fixture_used": self.offline_fixture_used,
        }


# ---------------------------------------------------------------------------
# Authoritative Registry: 15 Commercially Clean Hosted + 4 BYO-Only Bundles
# ---------------------------------------------------------------------------

_ALL_SPECS: tuple[BundleSpec, ...] = (
    # --- 15 Commercially Clean Hosted Bundles ---
    BundleSpec(
        name="fleurs_asr",
        spdx="CC-BY-4.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution="Google FLEURS dataset contributors (CC BY 4.0)",
        evaluation_only=False,
        domain="multilingual_asr",
        module="06-multilingual",
        adapter="fleurs",
        adapter_version=2,
        verifier_id=verifier_id_of(asr_verifier),
        reward_unit="script",
        cost_mode="add",
        reward_shape="graded_cer_wer",
        # Upstream recording count cited from FineEnvs 06-multilingual/README.md (1,151,940
        # recordings across 102 languages); catalog backed_task_count is ALWAYS the exact
        # on-disk indexed task count and never copies this upstream ceiling.
        upstream_total_tasks=1_151_940,
        upstream_splits={"train": 900_000, "validation": 125_970, "test": 125_970},
        offline_self_contained=False,
        upstream_source="huggingface.co/datasets/google/fleurs",
    ),
    BundleSpec(
        name="sarvam_indic_ocr",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution=(
            "Sarvam AI Indic OCR benchmark (Apache-2.0, "
            "rev 84ce7ce447456a92bcbf25f3c0a55d6a5a44a24b)"
        ),
        evaluation_only=True,
        domain="multilingual_ocr",
        module="06-multilingual",
        adapter="sarvam_ocr",
        adapter_version=2,
        verifier_id=verifier_id_of(ocr_cer_verifier),
        reward_unit="cer",
        cost_mode="add",
        reward_shape="graded_cer",
        # Upstream sarvamai/indic-ocr-bench publishes 6,908 test + 1,173 small
        # (mapped to validation by SarvamOcrAdapter) = 8,081 total evaluation rows.
        upstream_total_tasks=8_081,
        upstream_splits={"train": 0, "validation": 1_173, "test": 6_908},
        offline_self_contained=False,
        require_upstream_license=True,
        upstream_source="huggingface.co/datasets/sarvamai/indic-ocr-bench",
    ),
    BundleSpec(
        name="smoldataenvs",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution=(
            "FineEnvs SmolDataEnvs (Apache-2.0; upstream MIT UPSTREAM_LICENSE preserved per task)"
        ),
        evaluation_only=False,
        domain="data_analysis",
        module="04-smoldataenvs",
        adapter="harbor_bundle",
        adapter_version=1,
        verifier_id="harbor_reward_file.v1",
        reward_unit="pass_fail",
        cost_mode="add",
        reward_shape="binary",
        upstream_total_tasks=5_394,
        upstream_splits={"train": 5_000, "validation": 0, "test": 394},
        offline_self_contained=False,
        require_upstream_license=True,
        upstream_source="huggingface.co/datasets/FineEnvs/SmolDataEnvs-harbor-train",
    ),
    BundleSpec(
        name="retro_env",
        spdx="CC-BY-4.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution=(
            "LiteFold/RetroEnv (CC BY 4.0; full 78,505-task release: 75,224 train / "
            "1,079 validation / 2,202 test) derived from PaRoutes v2 "
            "(CC BY 4.0, Zenodo 7341155) and Lowe's USPTO reactions (CC0-1.0); "
            "stock identifiers do not guarantee commercial availability"
        ),
        evaluation_only=False,
        domain="retrosynthesis",
        module="09-retroenv",
        adapter="retro_synthesis",
        adapter_version=1,
        verifier_id="retro_route_verifier.v1",
        reward_unit="route_score",
        cost_mode="add",
        reward_shape="graded",
        upstream_total_tasks=78_505,
        upstream_splits={"train": 75_224, "validation": 1_079, "test": 2_202},
        offline_self_contained=False,
        upstream_source="huggingface.co/datasets/LiteFold/RetroEnv",
    ),
    BundleSpec(
        name="scott_wu_math",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution="FineEnvs 08-math-environments/scott-wu-math (Apache-2.0)",
        evaluation_only=False,
        domain="card_arithmetic",
        module="08-math-environments",
        adapter="card_arithmetic",
        adapter_version=1,
        verifier_id="card_expression_verifier.v1",
        reward_unit="exact_rational",
        cost_mode="add",
        reward_shape="binary",
        upstream_total_tasks=3_839,
        upstream_splits={"train": 3_639, "validation": 0, "test": 200},
        offline_self_contained=True,
        upstream_source="github.com/FineEnvs/FineEnvs/tree/main/08-math-environments/scott-wu-math",
    ),
    BundleSpec(
        name="openai_math_lean",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution=(
            "FineEnvs 08-math-environments/openai-math generator and openai/math "
            "ComparatorChallenges (Apache-2.0; lean/OAI reference proofs excluded)"
        ),
        evaluation_only=True,
        domain="formal_math_lean4",
        module="08-math-environments",
        adapter="harbor_bundle",
        adapter_version=1,
        verifier_id="lean4_comparator.v1",
        reward_unit="proof_pass",
        cost_mode="add",
        reward_shape="binary",
        upstream_total_tasks=369,
        upstream_splits={"train": 0, "validation": 0, "test": 369},
        offline_self_contained=False,
        image_backed=True,
        upstream_source="huggingface.co/datasets/FineEnvs/openai-math",
    ),
    BundleSpec(
        name="latex_ocr_fixture",
        spdx="CC0-1.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution="Future AGI synthetic LaTeX-OCR fixture pack (CC0-1.0)",
        evaluation_only=False,
        domain="latex_ocr",
        module="01-latex-ocr",
        adapter="latex_ocr_fixture",
        adapter_version=1,
        verifier_id=verifier_id_of(latex_ocr_verifier),
        reward_unit="cer",
        cost_mode="add",
        reward_shape="graded_cer",
        upstream_total_tasks=240,
        upstream_splits={"train": 200, "validation": 0, "test": 40},
        offline_self_contained=True,
        upstream_source="futureagi/alk/scripts/mint_latex_fixture.py",
    ),
    BundleSpec(
        name="street_geolocation",
        spdx="CC-BY-SA-4.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution="Mapillary contributors (CC BY-SA 4.0); Natural Earth public domain geodata",
        evaluation_only=False,
        domain="street_geolocation",
        module="03-geoguesser",
        adapter="street_geolocation",
        adapter_version=1,
        verifier_id=verifier_id_of(street_geolocation_verifier),
        reward_unit="haversine_km",
        cost_mode="multiply",
        reward_shape="mixture",
        upstream_total_tasks=2_000,
        upstream_splits={"train": 1_800, "validation": 0, "test": 200},
        offline_self_contained=False,
        upstream_source="mapillary-cc-by-sa-4.0",
    ),
    BundleSpec(
        name="portsim_barcelona",
        spdx="CC-BY-SA-4.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution=(
            "Contains data from the Port de Barcelona open data portal (CC BY-SA 4.0); "
            "ECMWF HRES wind data (CC BY 4.0) where included"
        ),
        evaluation_only=False,
        domain="operations",
        module="07-operations",
        adapter="discrete_event_ops",
        adapter_version=1,
        verifier_id="discrete_event_schedule_verifier.v1",
        reward_unit="schedule_gap",
        cost_mode="add",
        reward_shape="exp_gap",
        upstream_total_tasks=1_100,
        upstream_splits={"train": 1_050, "validation": 0, "test": 50},
        offline_self_contained=False,
        upstream_source="huggingface.co/datasets/FineEnvs/PortSimEnv",
    ),
    BundleSpec(
        name="airops_bts",
        spdx="CC0-1.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution=(
            "Public domain (17 U.S.C. § 105: BTS, FAA, DOT); "
            "IEM public domain (ISU attribution)"
        ),
        evaluation_only=False,
        domain="operations",
        module="07-operations",
        adapter="discrete_event_ops",
        adapter_version=1,
        verifier_id="discrete_event_schedule_verifier.v1",
        reward_unit="schedule_gap",
        cost_mode="add",
        reward_shape="exp_gap",
        upstream_total_tasks=70,
        upstream_splits={"train": 44, "validation": 0, "test": 26},
        offline_self_contained=False,
        upstream_source="huggingface.co/datasets/earakely-scale/AirOpsEnv-AgentEnv",
    ),
    BundleSpec(
        name="designworld",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution=(
            "Future AGI original DesignWorld 12-template / 6-editor suite (Apache-2.0); "
            "runtime fonts Inter, Source Serif 4, JetBrains Mono, Noto Sans (OFL-1.1)"
        ),
        evaluation_only=False,
        domain="gui_design",
        module="10-design-world",
        adapter="designworld",
        adapter_version=1,
        verifier_id="document_verifier.v1",
        reward_unit="document_score",
        cost_mode="add",
        reward_shape="graded",
        upstream_total_tasks=12,
        upstream_splits={"train": 9, "validation": 0, "test": 3},
        offline_self_contained=True,
        upstream_source="futureagi/alk/environments/designworld",
    ),
    BundleSpec(
        name="wordle",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution="Portions adapted from FineEnvs 00-environments-101/envs/wordle (Apache-2.0)",
        evaluation_only=False,
        domain="stateful_game",
        module="00-environments-101",
        adapter="stateful_game",
        adapter_version=1,
        verifier_id="game_state_verifier.v1",
        reward_unit="pass_fail",
        cost_mode="add",
        reward_shape="binary",
        upstream_total_tasks=50,
        upstream_splits={"train": 40, "validation": 0, "test": 10},
        offline_self_contained=True,
        upstream_source="github.com/FineEnvs/FineEnvs/tree/main/00-environments-101/envs/wordle",
    ),
    BundleSpec(
        name="desktop_cua",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution="Portions adapted from FineEnvs 00-environments-101/envs/desktop (Apache-2.0)",
        evaluation_only=True,
        domain="desktop_cua",
        module="00-environments-101",
        adapter="desktop_cua",
        adapter_version=1,
        verifier_id="desktop_task_verifier.v1",
        reward_unit="pass_fail",
        cost_mode="add",
        reward_shape="binary",
        upstream_total_tasks=3,
        upstream_splits={"train": 0, "validation": 0, "test": 3},
        offline_self_contained=True,
        upstream_source="github.com/FineEnvs/FineEnvs/tree/main/00-environments-101/envs/desktop",
    ),
    BundleSpec(
        name="jupyter_agent",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution="Portions adapted from FineEnvs 00-environments-101/envs/jupyter (Apache-2.0)",
        evaluation_only=False,
        domain="notebook_coding",
        module="00-environments-101",
        adapter="notebook_cells",
        adapter_version=1,
        verifier_id="notebook_output_verifier.v1",
        reward_unit="pass_fail",
        cost_mode="add",
        reward_shape="binary",
        upstream_total_tasks=46,
        upstream_splits={"train": 36, "validation": 0, "test": 10},
        offline_self_contained=True,
        upstream_source="github.com/FineEnvs/FineEnvs/tree/main/00-environments-101/envs/jupyter",
    ),
    BundleSpec(
        name="watercolour",
        spdx="Apache-2.0",
        commercial_use=True,
        hosted_allowed=True,
        attribution=(
            "Future AGI original Watercolour 72-subject suite and verifier (Apache-2.0); "
            "synthetic reference pool (CC0-1.0); runtime p5.js/p5.brush fetched with licenses"
        ),
        evaluation_only=False,
        domain="aesthetic_painting",
        module="02-watercolour",
        adapter="watercolour",
        adapter_version=1,
        verifier_id="watercolour_aesthetic.v1",
        reward_unit="aesthetic_score",
        cost_mode="add",
        reward_shape="graded",
        upstream_total_tasks=72,
        upstream_splits={"train": 60, "validation": 0, "test": 12},
        offline_self_contained=True,
        upstream_source="futureagi/alk/environments/watercolour",
    ),
    # --- 4 BYO-Only Bundles (MUST fail closed under --hosted) ---
    BundleSpec(
        name="nayana_ocr",
        spdx="CC-BY-NC-4.0",
        commercial_use=False,
        hosted_allowed=False,
        attribution=(
            "CognitiveLab Nayana OCR (CC BY-NC 4.0 — non-commercial BYO only; zero hosted bytes)"
        ),
        evaluation_only=False,
        domain="multilingual_ocr",
        module="06-multilingual",
        adapter="nayana_ocr",
        adapter_version=2,
        verifier_id="multilingual_ocr.v1",
        reward_unit="cer",
        cost_mode="add",
        reward_shape="graded_cer",
        upstream_total_tasks=0,
        upstream_splits={"train": 0, "validation": 0, "test": 0},
        offline_self_contained=False,
        byo_reason="CC-BY-NC-4.0 non-commercial license; strictly BYO-only, zero hosted bytes.",
        upstream_source="cognitivelab/nayana-ocr (BYO only)",
    ),
    BundleSpec(
        name="fineproof",
        spdx=UNVERIFIED_SPDX,
        commercial_use=False,
        hosted_allowed=False,
        attribution=(
            "FineProof / AoPS forum problems (upstream data license UNVERIFIED — "
            "BYO only; hosted sealing refused)"
        ),
        evaluation_only=False,
        domain="formal_math_proof",
        module="08-math-environments",
        adapter="harbor_bundle",
        adapter_version=1,
        verifier_id="fineproof_rubric_judge.v1",
        reward_unit="rubric_0_7",
        cost_mode="add",
        reward_shape="graded",
        upstream_total_tasks=0,
        upstream_splits={"train": 0, "validation": 0, "test": 0},
        offline_self_contained=False,
        byo_reason="UNVERIFIED upstream data license (AoPS / IMOProofBench / ProofBench).",
        upstream_source="huggingface.co/datasets/FineEnvs/fineproof-envs-train",
    ),
    BundleSpec(
        name="mimo_v26_rl",
        spdx=UNVERIFIED_SPDX,
        commercial_use=False,
        hosted_allowed=False,
        attribution=(
            "MiMo-V2.6-RL (upstream license UNVERIFIED — BYO only; hosted sealing refused)"
        ),
        evaluation_only=False,
        domain="coding_swe",
        module="tooling-mimo",
        adapter="harbor_bundle",
        adapter_version=1,
        verifier_id="harbor_reward_file.v1",
        reward_unit="pass_fail",
        cost_mode="add",
        reward_shape="binary",
        upstream_total_tasks=0,
        upstream_splits={"train": 0, "validation": 0, "test": 0},
        offline_self_contained=False,
        image_backed=True,
        byo_reason="UNVERIFIED upstream dataset/image license; hosted sealing refused.",
        upstream_source="mimo-v2-6-rl (BYO only)",
    ),
    BundleSpec(
        name="latex_ocr",
        spdx=UNVERIFIED_SPDX,
        commercial_use=False,
        hosted_allowed=False,
        attribution=(
            "unsloth/LaTeX_OCR upstream data (license UNVERIFIED — BYO only; "
            "use latex_ocr_fixture for hosted CC0-1.0)"
        ),
        evaluation_only=False,
        domain="latex_ocr",
        module="01-latex-ocr",
        adapter="latex_ocr",
        adapter_version=1,
        verifier_id=verifier_id_of(latex_ocr_verifier),
        reward_unit="cer",
        cost_mode="add",
        reward_shape="graded_cer",
        upstream_total_tasks=0,
        upstream_splits={"train": 0, "validation": 0, "test": 0},
        offline_self_contained=False,
        byo_reason="UNVERIFIED upstream data license (unsloth/LaTeX_OCR); use latex_ocr_fixture.",
        upstream_source="huggingface.co/datasets/unsloth/LaTeX_OCR",
    ),
)

BUNDLE_SPECS: dict[str, BundleSpec] = {spec.name: spec for spec in _ALL_SPECS}
HOSTED_BUNDLES: tuple[str, ...] = tuple(s.name for s in _ALL_SPECS if s.hosted_allowed)
BYO_ONLY_BUNDLES: tuple[str, ...] = tuple(s.name for s in _ALL_SPECS if not s.hosted_allowed)
ALL_BUNDLES: tuple[str, ...] = tuple(s.name for s in _ALL_SPECS)
HOSTED_UPSTREAM_CEILING: int = sum(
    s.upstream_total_tasks for s in _ALL_SPECS if s.hosted_allowed
)


def get_bundle_spec(name: str) -> BundleSpec:
    spec = BUNDLE_SPECS.get(str(name))
    if spec is None:
        raise BenchError(
            f"sealer_unknown_bundle: unknown bundle {name!r}; known bundles: {sorted(BUNDLE_SPECS)}"
        )
    return spec


# ---------------------------------------------------------------------------
# Helpers: git commit, timestamps, SHA-256 manifests, canonical JSON
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _detect_alk_commit() -> str:
    env_sha = os.environ.get("ALK_COMMIT", "").strip()
    if re.fullmatch(r"[0-9a-f]{40}", env_sha):
        return env_sha
    repo_root = _repo_root()
    if repo_root is None:
        return "unknown"
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha
    except OSError:
        pass
    return "unknown"


def _repo_root() -> Path | None:
    here = Path(__file__).resolve()
    cwd = Path.cwd().resolve()
    for parent in (*here.parents, cwd, *cwd.parents):
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "fi" / "alk").is_dir():
            return parent
    return None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _write_json(path: Path, payload: Any) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    path.write_bytes(raw)
    return raw


def _write_manifest_sha256(bundle_dir: Path) -> tuple[Path, str]:
    """Write LF-only sorted ``manifest.sha256`` covering every file in ``bundle_dir``."""
    files = sorted(
        (p for p in bundle_dir.rglob("*") if p.is_file() and p.name != "manifest.sha256"),
        key=lambda p: p.relative_to(bundle_dir).as_posix(),
    )
    lines = [f"{_sha256_file(p)}  {p.relative_to(bundle_dir).as_posix()}" for p in files]
    body = ("\n".join(lines) + "\n").encode("utf-8")
    manifest_path = bundle_dir / "manifest.sha256"
    manifest_path.write_bytes(body)
    return manifest_path, _sha256_bytes(body)


def _normalize_split_counts(raw: Mapping[str, int]) -> dict[str, int]:
    out = {k: 0 for k in _CANONICAL_SPLITS}
    for k, v in raw.items():
        key = str(k).strip().lower()
        count = max(0, int(v))
        if key in ("train", "rl"):
            out["train"] += count
        elif key in ("validation", "val", "dev"):
            out["validation"] += count
        else:
            # test, eval, control, heldout -> held-out test bucket
            out["test"] += count
    return out


def _render_attribution_markdown(spec: BundleSpec, *, extra_notes: str = "") -> str:
    text_hash = spec.license_text_sha256 or "UNVERIFIED"
    lines = [
        f"# Attribution — {spec.name}",
        "",
        f"- **SPDX License:** `{spec.spdx}`",
        f"- **Commercial Use:** `{'true' if spec.commercial_use else 'false'}`",
        f"- **SPDX Text SHA-256:** `{text_hash}`",
        f"- **Attribution:** {spec.attribution}",
        f"- **Module:** `{spec.module}`",
        f"- **Domain:** `{spec.domain}`",
    ]
    if spec.upstream_source:
        lines.append(f"- **Upstream Source:** `{spec.upstream_source}`")
    if extra_notes.strip():
        lines.extend(["", extra_notes.strip()])
    return "\n".join(lines) + "\n"


def _make_synthetic_png(label: str, *, size: tuple[int, int] = (256, 96), bg: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    draw.rectangle([4, 4, size[0] - 5, size[1] - 5], outline=(30, 41, 59))
    draw.text((14, 24), label[:48], fill=(15, 23, 42))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_synthetic_jpeg(label: str, *, size: tuple[int, int] = (512, 256)) -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", size, (135, 185, 225))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, size[1] // 2, size[0], size[1]], fill=(90, 120, 95))
    draw.text((16, 16), label[:48], fill=(20, 20, 20))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


_HF_FLEURS_URIS: frozenset[str] = frozenset(
    {"hf://google/fleurs", "hf://datasets/google/fleurs"}
)


def _is_remote_hf_uri(raw_dir: str | Path | None) -> bool:
    return isinstance(raw_dir, str) and raw_dir.strip().lower().startswith("hf://")


def _validate_remote_hf_uri(spec: BundleSpec, raw_uri: str) -> None:
    cleaned = raw_uri.strip().rstrip("/")
    if spec.name == "fleurs_asr" and cleaned in _HF_FLEURS_URIS:
        return
    raise BenchError(
        f"sealer_remote_hf_unsupported: remote URI {raw_uri!r} is not supported for bundle {spec.name!r} "
        f"(supported: fleurs_asr with hf://google/fleurs)"
    )


def _require_valid_raw_dir(spec: BundleSpec, raw_dir: Path | None) -> Path | None:
    """Fail loudly if a caller-supplied ``raw_dir`` does not exist or is not a directory."""
    if raw_dir is not None and not raw_dir.is_dir():
        raise BenchError(
            f"sealer_raw_dir_missing: raw_dir for {spec.name!r} does not exist "
            f"or is not a directory: {raw_dir}"
        )
    return raw_dir


def _load_certified_image_manifest(
    image_manifest_path: Path,
    *,
    fallback_alk_commit: str,
) -> tuple[dict[str, Any], str]:
    """Load a certified template release JSON or ``futureagi.task-image-map.v1`` file.

    Refuses missing files, unpinned image references, empty entries, or missing
    ``certified_at`` timestamps (never fabricates a digest or certification timestamp).
    """
    if not image_manifest_path.is_file():
        raise BenchError(
            f"sealer_image_manifest_missing: image manifest does not exist: {image_manifest_path}"
        )
    try:
        raw = json.loads(image_manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BenchError(
            f"sealer_image_manifest_invalid: failed to read {image_manifest_path}: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise BenchError(
            f"sealer_image_manifest_invalid: {image_manifest_path} must be a JSON object"
        )

    entries: dict[str, dict[str, str]] = {}
    certified_timestamps: list[str] = []

    if raw.get("schema_version") == TASK_IMAGE_MAP_SCHEMA or isinstance(raw.get("images"), Mapping):
        if raw.get("image_certified") is False:
            raise BenchError(
                "sealer_image_manifest_invalid: image manifest is explicitly marked image_certified=False"
            )
        raw_images = raw.get("images")
        if not isinstance(raw_images, Mapping) or not raw_images:
            raise BenchError(
                "sealer_image_manifest_invalid: image manifest 'images' must be a non-empty object"
            )
        top_ts = str(raw.get("certified_at") or "").strip()
        for raw_ref, raw_entry in raw_images.items():
            ref = validate_pinned_image_ref(str(raw_ref), context="image_manifest")
            if not isinstance(raw_entry, Mapping):
                raise BenchError(f"sealer_image_manifest_invalid: invalid entry for {ref!r}")
            t_name = str(raw_entry.get("template_name") or "").strip()
            t_build = str(raw_entry.get("template_build_id") or "").strip()
            entry_ts = str(raw_entry.get("certified_at") or top_ts).strip()
            entry_commit = str(raw_entry.get("alk_commit") or fallback_alk_commit).strip()
            if not t_name or not t_build or not entry_ts:
                raise BenchError(
                    f"sealer_image_manifest_invalid: entry for {ref!r} must specify non-empty "
                    "template_name, template_build_id, and certified_at"
                )
            entries[ref] = {
                "template_name": t_name,
                "template_build_id": t_build,
                "certified_at": entry_ts,
                "alk_commit": entry_commit,
            }
            certified_timestamps.append(entry_ts)
    else:
        raw_ref = str(raw.get("image_reference") or "").strip()
        ref = validate_pinned_image_ref(raw_ref, context="image_manifest.image_reference")
        t_name = str(raw.get("template_name") or "").strip()
        t_build = str(raw.get("template_build_id") or "").strip()
        entry_ts = str(raw.get("certified_at") or "").strip()
        entry_commit = str(
            raw.get("alk_commit") or raw.get("source_revision") or fallback_alk_commit
        ).strip()
        if not t_name or not t_build or not entry_ts:
            raise BenchError(
                "sealer_image_manifest_invalid: template release JSON must specify non-empty "
                "image_reference, template_name, template_build_id, and certified_at"
            )
        entries[ref] = {
            "template_name": t_name,
            "template_build_id": t_build,
            "certified_at": entry_ts,
            "alk_commit": entry_commit,
        }
        certified_timestamps.append(entry_ts)

    canonical_ts = sorted(certified_timestamps)[-1]
    payload = build_image_map_payload(
        entries,
        alk_commit=fallback_alk_commit,
        certified_at=canonical_ts,
    )
    payload["image_certified"] = True
    payload["certified_at"] = canonical_ts
    return payload, canonical_ts


def _enforce_hosted_gate(spec: BundleSpec, *, hosted: bool) -> CorpusLicense:
    """Enforce fail-closed hosted license gate before touching disk."""
    if not hosted:
        text_hash = spec.license_text_sha256 or ("0" * 64)
        return CorpusLicense(
            spdx=spec.spdx,
            commercial_use=spec.commercial_use,
            text_sha256=text_hash,
            attribution=spec.attribution,
        )

    if not spec.hosted_allowed or not spec.commercial_use or spec.spdx not in COMMERCIAL_HOSTABLE_SPDX:
        raise BenchError(
            f"sealer_hosted_license_refused: bundle {spec.name!r} "
            f"(spdx={spec.spdx!r}, commercial_use={spec.commercial_use}) is BYO-only "
            f"and cannot be sealed with --hosted ({spec.byo_reason or 'license not commercially hostable'})"
        )
    text_hash = license_text_sha256(spec.spdx)
    lic = CorpusLicense(
        spdx=spec.spdx,
        commercial_use=True,
        text_sha256=text_hash,
        attribution=spec.attribution,
    )
    try:
        validate_license(lic, hosted=True)
    except ReleaseError as exc:
        raise BenchError(f"sealer_hosted_license_refused: {exc}") from exc
    return lic


def _write_standard_runner_bundle(
    bundle_dir: Path,
    spec: BundleSpec,
    *,
    license_info: CorpusLicense,
    tools_payload: Sequence[Mapping[str, Any]],
    policy_payload: Mapping[str, Any],
    split_counts: Mapping[str, int],
    blind_handles: Sequence[str],
    corpus_payload: Mapping[str, Any],
    alk_commit: str,
    sealed_at: str,
    env_digest_override: str | None = None,
    suite_digest_override: str | None = None,
    image_map_payload: Mapping[str, Any] | None = None,
    attribution_extra: str = "",
    upstream_license_text: str | None = None,
    offline_fixture_used: bool = False,
    image_certified: bool | None = None,
    certified_at: str | None = None,
) -> SealedBundleRecord:
    """Write uniform ``environment/``, ``suite/``, ``ATTRIBUTION.md``, and ``manifest.sha256``."""
    norm_splits = _normalize_split_counts(split_counts)
    backed_total = sum(norm_splits.values())
    blind_list = list(blind_handles)[:MAX_BLIND_TASKS]

    env_dir = bundle_dir / "environment"
    suite_dir = bundle_dir / "suite"
    env_dir.mkdir(parents=True, exist_ok=True)
    suite_dir.mkdir(parents=True, exist_ok=True)

    _write_json(env_dir / "tools.json", list(tools_payload))
    _write_json(env_dir / "policy.json", dict(policy_payload))
    if image_map_payload is not None:
        _write_json(env_dir / "image_map.json", dict(image_map_payload))

    env_digest = env_digest_override or (
        "sha256:"
        + _sha256_bytes(
            json.dumps(
                {
                    "name": spec.name,
                    "adapter": spec.adapter,
                    "tools": list(tools_payload),
                    "policy": dict(policy_payload),
                    "image_map": dict(image_map_payload) if image_map_payload is not None else None,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
    )
    _write_json(
        env_dir / "release.json",
        {
            "schema_version": BUNDLE_ENV_SCHEMA,
            "digest": env_digest,
            "name": spec.name,
            "adapter": spec.adapter,
            "adapter_version": spec.adapter_version,
            "domain": spec.domain,
            "module": spec.module,
            "image_backed": spec.image_backed,
            "alk_commit": alk_commit,
            "sealed_at": sealed_at,
        },
    )

    _write_json(suite_dir / "corpus.json", dict(corpus_payload))
    _write_json(
        suite_dir / "blind.json",
        {"handles": blind_list, "count": len(blind_list)},
    )
    corpus_sha256 = _sha256_file(suite_dir / "corpus.json")
    blind_sha256 = _sha256_file(suite_dir / "blind.json")

    suite_core: dict[str, Any] = {
        "schema_version": BUNDLE_SUITE_SCHEMA,
        "source": "benchmark_bundle",
        "name": spec.name,
        "environment_digest": env_digest,
        "adapter": spec.adapter,
        "adapter_version": spec.adapter_version,
        "verifier_id": spec.verifier_id,
        "evaluation_only": spec.evaluation_only,
        "reward_unit": spec.reward_unit,
        "cost_mode": spec.cost_mode,
        "reward_shape": spec.reward_shape,
        "split_counts": norm_splits,
        "backed_task_count": backed_total,
        "blind_count": len(blind_list),
        "offline_fixture_used": bool(offline_fixture_used),
        "corpus_sha256": corpus_sha256,
        "blind_sha256": blind_sha256,
        "license": license_info.model_dump(mode="json"),
        "alk_commit": alk_commit,
        "sealed_at": sealed_at,
    }
    if spec.image_backed or image_certified is not None:
        suite_core["image_certified"] = bool(image_certified)
        suite_core["certified_at"] = certified_at
    suite_digest = suite_digest_override or (
        "sha256:"
        + _sha256_bytes(
            json.dumps(suite_core, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
    )
    _write_json(suite_dir / "suite.json", {**suite_core, "digest": suite_digest})

    attribution_md = _render_attribution_markdown(spec, extra_notes=attribution_extra)
    (bundle_dir / "ATTRIBUTION.md").write_text(attribution_md, encoding="utf-8")

    if upstream_license_text is not None:
        (bundle_dir / "UPSTREAM_LICENSE").write_text(
            upstream_license_text.rstrip() + "\n", encoding="utf-8"
        )

    _, manifest_hash = _write_manifest_sha256(bundle_dir)
    return SealedBundleRecord(
        name=spec.name,
        bundle_dir=bundle_dir,
        split_counts=norm_splits,
        backed_task_count=backed_total,
        blind_count=len(blind_list),
        environment_digest=env_digest,
        suite_digest=suite_digest,
        manifest_sha256=manifest_hash,
        alk_commit=alk_commit,
        sealed_at=sealed_at,
        offline_fixture_used=offline_fixture_used,
    )


def _seal_indexed_corpus_bundle(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    adapter: Any,
    source_root: Path | None,
    verifier_id: str,
    hosted: bool,
    alk_commit: str,
    sealed_at: str,
    offline_fixture_used: bool = False,
    upstream_license_text: str | None = None,
    extra_metadata: Mapping[str, Any] | None = None,
    remote_sources: Sequence[Any] | None = None,
    row_transform: Any | None = None,
    dedupe_row_keys: bool = False,
    max_workers: int = DEFAULT_REMOTE_MAX_WORKERS,
    max_row_group_bytes: int | None = None,
    fetcher: Any | None = None,
    resolver: Any | None = None,
) -> SealedBundleRecord:
    """Index local or remote Parquet sources with ``adapter`` and seal into uniform ``dist/<bundle>/``."""
    with tempfile.TemporaryDirectory(prefix=f"alk-index-{spec.name}-") as td:
        index_dir = Path(td) / "index"
        is_remote = remote_sources is not None
        if is_remote:
            report = index_remote_corpus(
                adapter,
                remote_sources,  # type: ignore[arg-type]
                index_dir,
                max_row_group_bytes=(
                    int(max_row_group_bytes)
                    if max_row_group_bytes is not None
                    else DEFAULT_REMOTE_MAX_ROW_GROUP_BYTES
                ),
                max_workers=max_workers,
                row_transform=row_transform,
                dedupe_row_keys=dedupe_row_keys,
                fetcher=fetcher,
                resolver=resolver,
            )
            blind_handles, replaced = select_blind_handles(
                report.document,
                index_dir=index_dir,
                source_root=None,
                adapter=adapter,
                max_blind=MAX_BLIND_TASKS,
                verify_render=False,
            )
        else:
            assert source_root is not None
            idx_kwargs: dict[str, Any] = {}
            if max_row_group_bytes is not None:
                idx_kwargs["max_row_group_bytes"] = int(max_row_group_bytes)
            report = index_corpus(adapter, source_root, index_dir, **idx_kwargs)
            blind_handles, replaced = select_blind_handles(
                report.document,
                index_dir=index_dir,
                source_root=source_root,
                adapter=adapter,
                max_blind=MAX_BLIND_TASKS,
            )
        bundle_dir.mkdir(parents=True, exist_ok=True)
        shards_dir = bundle_dir / "shards"
        shards_dir.mkdir(parents=True, exist_ok=True)
        src_shards = index_dir / "shards"
        if src_shards.is_dir():
            for shard_path in sorted(src_shards.glob("*.sqlite.gz")):
                shutil.copy2(shard_path, shards_dir / shard_path.name)

        env_digest = _write_minimal_corpus_environment(
            bundle_dir / "environment",
            name=spec.name,
            adapter_name=adapter.name,
        )
        doc_overlap = count_corpus_document_overlap(report.document, index_dir)
        blind_load_failures = verify_blind_handles_load(
            report.document,
            blind_handles,
            index_dir=index_dir,
            source_root=None if is_remote else source_root,
            adapter=adapter,
            verify_render=not is_remote,
            fetcher=fetcher,
            resolver=resolver,
        )
        if doc_overlap != 0:
            raise ReleaseError(
                "corpus_split_leak",
                f"{spec.name}: indexed shards have {doc_overlap} overlapping document_id(s) across splits",
            )
        if blind_load_failures != 0:
            raise ReleaseError(
                "corpus_blind_load_failed",
                f"{spec.name}: {blind_load_failures} selected blind handle(s) failed load verification",
            )
        proofs: dict[str, Any] = {
            "engine": "corpus_remote_index" if is_remote else "corpus_index",
            "snapshot": report.document.snapshot,
            "document_overlap": doc_overlap,
            "blind_load_failures": blind_load_failures,
            "blind_replaced_candidates": replaced,
            "blind_count": len(blind_handles),
            "media_bytes_read": report.media_bytes_read,
        }
        if is_remote:
            proofs["remote_lazy_index"] = True
            proofs["remote_source_count"] = len(report.document.sources)
        remote_meta: dict[str, Any] = (
            {
                "remote_lazy_index": True,
                "remote_source_count": len(report.document.sources),
                "media_bytes_read": report.media_bytes_read,
            }
            if is_remote
            else {}
        )
        sealed = seal_corpus_suite(
            bundle_dir / "suite",
            name=spec.name,
            environment_digest=env_digest,
            corpus_doc=report.document,
            license_info=adapter.license(),
            verifier_id=verifier_id,
            blind_handles=blind_handles,
            proofs=proofs,
            attribution_text=adapter.attribution_markdown(),
            hosted=hosted,
            evaluation_only=adapter.evaluation_only,
            cost_mode=adapter.cost_mode,
            hide_task_identity=adapter.hide_task_identity,
            metadata={
                "alk_commit": alk_commit,
                "sealed_at": sealed_at,
                "offline_fixture_used": bool(offline_fixture_used),
                **remote_meta,
                **(dict(extra_metadata) if extra_metadata else {}),
            },
        )
        roster = CorpusRoster(
            report.document.snapshot,
            report.document.groups,
            blind_handles=blind_handles,
        )
        norm_splits = _normalize_split_counts(roster.counts())
        backed_total = sum(norm_splits.values())

        (bundle_dir / "ATTRIBUTION.md").write_text(
            adapter.attribution_markdown().rstrip() + "\n", encoding="utf-8"
        )
        if upstream_license_text is not None:
            (bundle_dir / "UPSTREAM_LICENSE").write_text(
                upstream_license_text.rstrip() + "\n", encoding="utf-8"
            )
        _, manifest_hash = _write_manifest_sha256(bundle_dir)
        return SealedBundleRecord(
            name=spec.name,
            bundle_dir=bundle_dir,
            split_counts=norm_splits,
            backed_task_count=backed_total,
            blind_count=len(blind_handles),
            environment_digest=env_digest,
            suite_digest=sealed.digest,
            manifest_sha256=manifest_hash,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            offline_fixture_used=offline_fixture_used,
        )


# ---------------------------------------------------------------------------
# Individual Bundle Sealers (all 15 hosted + 4 BYO-only fail-closed entries)
# ---------------------------------------------------------------------------


def _seal_scott_wu_math(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    from ..runners.card_arithmetic import CardArithmeticRunner

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    runner = CardArithmeticRunner(
        benchmark_id="scott-wu-math",
        source_dir=raw_dir,
    )
    try:
        train_tasks = runner.list_tasks(split="train")
        test_tasks = runner.list_tasks(split="test")
        shards_dir = bundle_dir / "shards"
        seal_info = runner.seal_release_bundle(
            shards_dir,
            verify_solvable=not offline_fixtures,
        )
        tools_payload = runner.list_tools()
        return _write_standard_runner_bundle(
            bundle_dir,
            spec,
            license_info=lic,
            tools_payload=tools_payload,
            policy_payload={"reward_shape": runner.reward_shape, "max_turns": 4},
            split_counts={"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
            blind_handles=[t.task_id for t in test_tasks],
            corpus_payload={
                "bundle": spec.name,
                "runner_kind": runner.runner_kind,
                "world_runtime": runner.world_runtime,
                "split_counts": {"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
                "environment_release_digest": seal_info["environment_release_digest"],
                "suite_release_digest": seal_info["suite_release_digest"],
            },
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            env_digest_override=seal_info["environment_release_digest"],
            suite_digest_override=seal_info["suite_release_digest"],
            offline_fixture_used=False,
        )
    finally:
        runner.close()


def _seal_wordle(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    del raw_dir, offline_fixtures
    from ..runners.game import StatefulGameRunner

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    runner = StatefulGameRunner(benchmark_id="wordle")
    try:
        train_tasks = runner.list_tasks(split="train")
        test_tasks = runner.list_tasks(split="test")
        seal_info = runner.seal_release_bundle(bundle_dir / "shards")
        return _write_standard_runner_bundle(
            bundle_dir,
            spec,
            license_info=lic,
            tools_payload=runner.list_tools(),
            policy_payload={"reward_shape": runner.reward_shape, "max_guesses": 6, "word_length": 5},
            split_counts={"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
            blind_handles=[t.task_id for t in test_tasks],
            corpus_payload={
                "bundle": spec.name,
                "runner_kind": runner.runner_kind,
                "world_runtime": runner.world_runtime,
                "split_counts": {"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
                "environment_release_digest": seal_info["environment_release_digest"],
                "suite_release_digest": seal_info["suite_release_digest"],
            },
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            env_digest_override=seal_info["environment_release_digest"],
            suite_digest_override=seal_info["suite_release_digest"],
        )
    finally:
        runner.close()


def _seal_jupyter_agent(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    del offline_fixtures
    from ..runners.notebook_cells import NotebookCellsRunner

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    answers_path = (raw_dir / "notebook_task_answers.json") if (raw_dir and (raw_dir / "notebook_task_answers.json").is_file()) else None
    runner = NotebookCellsRunner(benchmark_id="jupyter_agent", answers_path=answers_path)
    try:
        train_tasks = runner.list_tasks(split="train")
        test_tasks = runner.list_tasks(split="test")
        seal_info = runner.seal_release_bundle(bundle_dir / "shards", answers_path=answers_path)
        return _write_standard_runner_bundle(
            bundle_dir,
            spec,
            license_info=lic,
            tools_payload=runner.list_tools(),
            policy_payload={"grader_mode": runner.grader_mode, "in_sandbox_kernel": True},
            split_counts={"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
            blind_handles=[t.task_id for t in test_tasks],
            corpus_payload={
                "bundle": spec.name,
                "runner_kind": runner.runner_kind,
                "world_runtime": runner.world_runtime,
                "split_counts": {"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
                "environment_release_digest": seal_info["environment_release_digest"],
                "suite_release_digest": seal_info["suite_release_digest"],
            },
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            env_digest_override=seal_info["environment_release_digest"],
            suite_digest_override=seal_info["suite_release_digest"],
        )
    finally:
        runner.close()


def _seal_desktop_cua(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    del raw_dir, offline_fixtures
    from ...harness.desktop_tasks import DESKTOP_CUA_RESOLUTION, list_desktop_cua_tasks

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    tasks = list_desktop_cua_tasks()
    eval_ids = [t.task_id for t in tasks]
    tools_payload = [
        {"name": "click", "description": "Click on screen coordinates.", "mutates_state": True},
        {"name": "type", "description": "Type text into the focused window.", "mutates_state": True},
        {"name": "key", "description": "Send a keyboard key or shortcut.", "mutates_state": True},
        {"name": "screenshot", "description": "Capture current desktop screenshot.", "mutates_state": False},
        {"name": "terminate", "description": "Signal episode completion for verifier grading.", "mutates_state": False},
    ]
    return _write_standard_runner_bundle(
        bundle_dir,
        spec,
        license_info=lic,
        tools_payload=tools_payload,
        policy_payload={
            "resolution": list(DESKTOP_CUA_RESOLUTION),
            "no_self_reported_reward": True,
            "no_external_egress": True,
            "no_run_command": True,
            "agent_tasks": [t.to_agent_dict() for t in tasks],
        },
        split_counts={"train": 0, "validation": 0, "test": len(tasks)},
        blind_handles=eval_ids,
        corpus_payload={
            "bundle": spec.name,
            "verifier_tasks": [
                {
                    "task_id": t.task_id,
                    "app": t.app,
                    "verifier_kind": t.verifier_kind,
                    "split": "test",
                }
                for t in tasks
            ],
        },
        alk_commit=alk_commit,
        sealed_at=sealed_at,
    )


def _seal_designworld(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    del offline_fixtures
    from ...environments.designworld.pack import (
        OFL_FONT_FAMILIES,
        SKIN_BEHAVIOR_FLAGS,
        SKIN_LABELS,
        SKINS,
        compute_step_budget,
        load_builtin_fixtures,
        load_design_pack,
        load_font_manifest,
    )

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    tasks = load_design_pack(raw_dir) if raw_dir is not None else load_builtin_fixtures()
    train_tasks = [t for t in tasks if t.split == "train"]
    test_tasks = [t for t in tasks if t.split == "test"]
    tools_payload = [
        {"name": "click", "description": "Click on canvas or editor controls.", "mutates_state": True},
        {"name": "drag", "description": "Drag element or handle on stage.", "mutates_state": True},
        {"name": "type", "description": "Type text or numeric values into active field.", "mutates_state": True},
        {"name": "key", "description": "Send keyboard shortcut.", "mutates_state": True},
        {"name": "screenshot", "description": "Capture current editor viewport.", "mutates_state": False},
    ]
    return _write_standard_runner_bundle(
        bundle_dir,
        spec,
        license_info=lic,
        tools_payload=tools_payload,
        policy_payload={
            "skins": list(SKINS),
            "skin_labels": dict(SKIN_LABELS),
            "skin_behavior_flags": SKIN_BEHAVIOR_FLAGS,
            "ofl_font_families": list(OFL_FONT_FAMILIES),
            "fonts_manifest": load_font_manifest(),
            "zero_bundled_font_binaries": True,
        },
        split_counts={"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
        blind_handles=[t.task_id for t in test_tasks],
        corpus_payload={
            "bundle": spec.name,
            "editors": list(SKINS),
            "templates": [
                {
                    "task_id": t.task_id,
                    "title": t.title,
                    "split": t.split,
                    "step_budget": compute_step_budget(t.document),
                    "element_count": len(t.document.get("elements") or ()),
                }
                for t in tasks
            ],
        },
        alk_commit=alk_commit,
        sealed_at=sealed_at,
    )


def _seal_watercolour(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    del raw_dir, offline_fixtures
    from ...environments.watercolour.pack import DEFAULT_STEP_BUDGET, load_tasks

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    train_tasks = load_tasks(split="train")
    test_tasks = load_tasks(split="test")
    wc_tools_path = (
        Path(__file__).resolve().parents[2] / "environments" / "watercolour" / "tools.json"
    )
    tools_payload: list[dict[str, Any]] = []
    if wc_tools_path.is_file():
        loaded = json.loads(wc_tools_path.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            tools_payload = loaded
        elif isinstance(loaded, dict) and isinstance(loaded.get("tools"), list):
            tools_payload = loaded["tools"]
    if not tools_payload:
        tools_payload = [
            {
                "name": "watercolour_submit",
                "description": "Submit a p5.js + p5.brush watercolour sketch for gated rendering and scoring.",
                "mutates_state": True,
            }
        ]
    return _write_standard_runner_bundle(
        bundle_dir,
        spec,
        license_info=lic,
        tools_payload=tools_payload,
        policy_payload={
            "step_budget": DEFAULT_STEP_BUDGET,
            "canvas_px": 600,
            "sealed_anti_cheat_gate": True,
            "judge_protocol": "AestheticJudge",
        },
        split_counts={"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
        blind_handles=[t.task_id for t in test_tasks],
        corpus_payload={
            "bundle": spec.name,
            "tasks": [
                {
                    "task_id": t.task_id,
                    "subject": t.subject,
                    "split": t.split,
                    "step_budget": t.step_budget,
                }
                for t in (*train_tasks, *test_tasks)
            ],
        },
        alk_commit=alk_commit,
        sealed_at=sealed_at,
    )


def _seal_latex_ocr_fixture(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    import pyarrow as pa
    import pyarrow.parquet as pq

    _enforce_hosted_gate(spec, hosted=hosted)
    _require_valid_raw_dir(spec, raw_dir)
    adapter = LatexOcrFixtureAdapter()

    if raw_dir is not None:
        return _seal_indexed_corpus_bundle(
            spec,
            bundle_dir,
            adapter=adapter,
            source_root=raw_dir,
            verifier_id=spec.verifier_id,
            hosted=hosted,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            offline_fixture_used=False,
            extra_metadata={"latex_renderer": "prebuilt_raw_dir", "typeset_math": True},
        )

    repo_root = _repo_root()
    mint_script = (repo_root / "scripts" / "mint_latex_fixture.py") if repo_root else None

    with tempfile.TemporaryDirectory(prefix="alk-mint-latex-") as td:
        tmp_out = Path(td)
        used_plain_text_fallback = False
        renderer_label = "chromium+katex"
        typeset_math = True

        if mint_script is not None and mint_script.is_file():
            mod_spec = importlib.util.spec_from_file_location("_alk_mint_latex_fixture", mint_script)
            if mod_spec is None or mod_spec.loader is None:
                raise BenchError(f"failed to load {mint_script}")
            mod = importlib.util.module_from_spec(mod_spec)
            sys.modules[mod_spec.name] = mod
            mod_spec.loader.exec_module(mod)

            chromium_bin, katex_dir = mod.chromium_katex_available()
            if chromium_bin is not None and katex_dir is not None:
                mint_summary = mod.mint_fixture(
                    tmp_out,
                    renderer="chromium",
                    chromium_bin=chromium_bin,
                    katex_dir=katex_dir,
                    require_typeset=True,
                    seal=False,
                )
                typeset_math = bool(mint_summary.get("typeset_math", True))
                used_plain_text_fallback = not typeset_math
                renderer_label = str(mint_summary.get("renderer_label") or "chromium+katex")
            else:
                if hosted and not offline_fixtures:
                    raise BenchError(
                        "sealer_latex_typeset_unavailable: hosted latex_ocr_fixture sealing requires "
                        "Chromium and local KaTeX (ALK_CHROMIUM_BIN / ALK_KATEX_DIR or /opt/katex) "
                        "to render real typeset math rather than raw LaTeX source text. "
                        "Pass --raw-dir with pre-rendered Parquet or --offline-fixtures for "
                        "PIL plain-text fallback."
                    )
                mint_summary = mod.mint_fixture(
                    tmp_out,
                    renderer="pillow",
                    require_typeset=False,
                    seal=False,
                )
                typeset_math = False
                used_plain_text_fallback = True
                renderer_label = str(
                    mint_summary.get("renderer_label") or "pillow_plain_text_fallback"
                )
            parquet_dir = tmp_out / "parquet"
        else:
            if hosted and not offline_fixtures:
                raise BenchError(
                    "sealer_latex_typeset_unavailable: scripts/mint_latex_fixture.py not found; "
                    "pass --raw-dir with pre-rendered Parquet or --offline-fixtures."
                )
            used_plain_text_fallback = True
            typeset_math = False
            renderer_label = "pillow_plain_text_fallback"
            parquet_dir = tmp_out / "parquet"
            parquet_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                {
                    "row_key": f"latex-train-{i:03d}",
                    "id": f"latex-train-{i:03d}",
                    "split": "train",
                    "text": f"x^{i} + {i} = {i + 1}",
                    "image": _make_synthetic_png(f"x^{i} + {i}"),
                }
                for i in range(1, 201)
            ] + [
                {
                    "row_key": f"latex-test-{i:03d}",
                    "id": f"latex-test-{i:03d}",
                    "split": "test",
                    "text": f"y^{i} - {i} = 0",
                    "image": _make_synthetic_png(f"y^{i} - {i}"),
                }
                for i in range(1, 41)
            ]
            pq.write_table(pa.Table.from_pylist(rows), parquet_dir / "latex_fixture.parquet")

        return _seal_indexed_corpus_bundle(
            spec,
            bundle_dir,
            adapter=adapter,
            source_root=parquet_dir,
            verifier_id=spec.verifier_id,
            hosted=hosted,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            offline_fixture_used=used_plain_text_fallback,
            extra_metadata={
                "latex_renderer": renderer_label,
                "typeset_math": typeset_math,
                "plain_text_fallback": used_plain_text_fallback,
            },
        )


def _seal_airops_bts(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    from ..runners.discrete_event import (
        DiscreteEventOpsRunner,
        airops_pack_entry_to_task_pair,
    )
    from .airops_solver import (
        PUBLIC_DOMAIN_SOURCES,
        SYNTHETIC_FIXTURE_SOURCES,
        build_offline_day_pack,
        load_bts_faa_raw_dir,
        solve_airops_reference,
    )

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    _require_valid_raw_dir(spec, raw_dir)

    if raw_dir is None:
        if not offline_fixtures:
            raise BenchError(
                "sealer_raw_dir_required: airops_bts requires --raw-dir "
                "<public-domain BTS/FAA/IEM dir> or --offline-fixtures"
            )
        pack = build_offline_day_pack(include_train=True)
        is_synthetic = True
    else:
        pack = load_bts_faa_raw_dir(raw_dir, include_crews=True, include_passengers=True)
        is_synthetic = bool(pack.get("synthetic_fixture", False))

    raw_tasks = list(pack["tasks"])
    task_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    public_pack_tasks: list[dict[str, Any]] = []
    solved_count = 0
    proven_count = 0
    solver_name: str | None = None
    solver_version: str | None = None

    for raw_task in raw_tasks:
        ref: dict[str, Any] | None = None
        try:
            ref = solve_airops_reference(raw_task)
            solved_count += 1
            if ref.get("proven_optimal"):
                proven_count += 1
            solver_name = str(ref.get("solver") or "highs-mip")
            solver_version = str(ref.get("highspy_version") or "unknown")
        except BenchError as exc:
            if not is_synthetic and hosted and not offline_fixtures:
                raise BenchError(
                    f"sealer_solver_required: airops_bts hosted sealing requires HiGHS "
                    f"(bench-or extra / highspy) to compute reference optima for "
                    f"{raw_task.get('task_id')!r}: {exc}"
                ) from exc
            ref = None

        world_init, vf = airops_pack_entry_to_task_pair(raw_task, reference=ref)
        task_pairs.append((world_init, vf))
        # Public pack entry NEVER carries verifier-only optima/reference!
        public_pack_tasks.append(world_init)

    all_references_solved = bool(task_pairs) and solved_count == len(task_pairs)
    all_proven_optimal = bool(task_pairs) and proven_count == len(task_pairs)
    used_offline_fixture = bool(is_synthetic or not all_references_solved)

    runner = DiscreteEventOpsRunner(
        benchmark_id="airops",
        sim_domain="airops",
        upstream_revision="b6-v2-bts" if not is_synthetic else "b6-v2-offline-synthetic",
        _tasks=task_pairs,
        _source_mode="sealed_bts_faa" if not is_synthetic else "sealed_offline_synthetic",
    )
    try:
        tools_payload = runner.list_tools()
        seal_info = runner.seal_release_bundle(bundle_dir / "shards")
    finally:
        runner.close()

    split_counter = Counter(str(w.get("split") or "test") for w, _ in task_pairs)
    norm_splits = _normalize_split_counts(split_counter)
    test_ids = [
        str(w["task_id"])
        for w, _ in task_pairs
        if str(w.get("split") or "test").strip().lower() not in ("train", "rl")
    ]

    public_pack_doc: dict[str, Any] = {
        "pack": pack["pack"],
        "synthetic_fixture": is_synthetic,
        "provenance": (
            "synthetic_offline_fixture" if is_synthetic else "public_domain_bts_faa_iem"
        ),
        "task_count": len(public_pack_tasks),
        "tasks": public_pack_tasks,
        "sha256_by_task": pack["sha256_by_task"],
        "reference_solver": solver_name,
        "reference_solver_version": solver_version,
        "all_references_solved": all_references_solved,
        "all_proven_optimal": all_proven_optimal,
        "sources": dict(SYNTHETIC_FIXTURE_SOURCES if is_synthetic else PUBLIC_DOMAIN_SOURCES),
    }
    if not is_synthetic and pack.get("input_sha256s"):
        public_pack_doc["input_sha256s"] = dict(pack["input_sha256s"])
    _write_json(bundle_dir / "shards" / "airops_day_pack.json", public_pack_doc)

    if is_synthetic:
        extra_attr = (
            "## Offline Synthetic Fixture Notice\n"
            "- This bundle was sealed with `--offline-fixtures` using deterministic synthetic "
            "storm-day tasks (`build_synthetic_storm_day`), NOT real BTS/FAA/IEM flight records. "
            "It is rejected under strict `--hosted` verification."
        )
    else:
        extra_attr = (
            "## Public Domain Data Sources\n"
            + "\n".join(f"- **{k}**: {v}" for k, v in sorted(PUBLIC_DOMAIN_SOURCES.items()))
        )

    return _write_standard_runner_bundle(
        bundle_dir,
        spec,
        license_info=lic,
        tools_payload=tools_payload,
        policy_payload={
            "pack": pack["pack"],
            "synthetic_fixture": is_synthetic,
            "provenance": (
                "synthetic_offline_fixture" if is_synthetic else "public_domain_bts_faa_iem"
            ),
            "sources": dict(SYNTHETIC_FIXTURE_SOURCES if is_synthetic else PUBLIC_DOMAIN_SOURCES),
            "far117_crew_legality": True,
            "passenger_itineraries": True,
            "jetblue_text_redistributed": False,
            "reference_solver": solver_name,
            "reference_solver_version": solver_version,
            "all_references_solved": all_references_solved,
            "all_proven_optimal": all_proven_optimal,
            "solved_task_count": solved_count,
            "proven_optimal_count": proven_count,
        },
        split_counts=norm_splits,
        blind_handles=test_ids,
        corpus_payload={
            "bundle": spec.name,
            "pack": pack["pack"],
            "runner_kind": "discrete_event_ops",
            "synthetic_fixture": is_synthetic,
            "task_count": len(task_pairs),
            "split_counts": norm_splits,
            "sha256_by_task": pack["sha256_by_task"],
            "environment_release_digest": seal_info["environment_release_digest"],
            "suite_release_digest": seal_info["suite_release_digest"],
        },
        alk_commit=alk_commit,
        sealed_at=sealed_at,
        env_digest_override=seal_info["environment_release_digest"],
        suite_digest_override=seal_info["suite_release_digest"],
        attribution_extra=extra_attr,
        offline_fixture_used=used_offline_fixture,
    )


def _seal_portsim_barcelona(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    from ..runners.discrete_event import (
        DiscreteEventOpsRunner,
        portsim_pack_entry_to_task_pair,
    )
    from .berth_solver import (
        BARCELONA_ATTRIBUTION,
        BARCELONA_CAVEAT,
        QUAYS,
        load_barcelona_csv,
        mint_weekly_pack,
        solve_reference,
    )

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    _require_valid_raw_dir(spec, raw_dir)

    if raw_dir is not None:
        csv_files = sorted(raw_dir.rglob("*.csv"))
        if not csv_files:
            raise BenchError(
                f"portsim_barcelona raw_dir {raw_dir} contains zero Barcelona CSV files"
            )
        all_calls = []
        source_hashes: list[str] = []
        for csv_path in csv_files:
            calls, meta = load_barcelona_csv(csv_path)
            all_calls.extend(calls)
            source_hashes.append(str(meta["source_sha256"]))
        if not all_calls:
            raise BenchError(
                f"portsim_barcelona raw_dir {raw_dir} CSV files yielded zero calls"
            )
        combined_sha = (
            source_hashes[0]
            if len(source_hashes) == 1
            else _sha256_bytes("|".join(source_hashes).encode("utf-8"))
        )
        quay_weeks = sorted(
            {
                (c.quay, c.eta.isocalendar().year, c.eta.isocalendar().week)
                for c in all_calls
                if c.quay in QUAYS
            }
        )
        minted_tasks: list[dict[str, Any]] = []
        task_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        seen_task_ids: set[str] = set()
        solved_count = 0
        proven_count = 0
        solver_name: str | None = None
        solver_version: str | None = None

        for quay, year, week in quay_weeks:
            task, pack_meta = mint_weekly_pack(
                all_calls,
                quay,
                week,
                year=year,
                source_sha256=combined_sha,
                solve=False,
            )
            if not task.ships:
                continue
            task_id = task.task_id
            if task_id in seen_task_ids:
                task_id = f"bcn-{quay}-{year}-w{week:02d}"
                task.task_id = task_id
            seen_task_ids.add(task_id)

            ref: dict[str, Any] | None = None
            try:
                ref = solve_reference(task, require_optimal=bool(hosted and not offline_fixtures))
                task.reference = ref
                solved_count += 1
                if ref.get("proven_optimal"):
                    proven_count += 1
                solver_name = str(ref.get("solver") or "ortools-cpsat")
                solver_version = str(ref.get("ortools_version") or "unknown")
            except BenchError as exc:
                if hosted and not offline_fixtures:
                    raise BenchError(
                        f"sealer_solver_required: portsim_barcelona hosted sealing requires "
                        f"OR-Tools CP-SAT (bench-or extra / ortools) to compute reference "
                        f"optima for {task_id!r}: {exc}"
                    ) from exc
                ref = None

            task_dict = task.to_dict(public=True)
            task_dict["task_id"] = task_id
            meta_copy = dict(pack_meta)
            meta_copy["task_id"] = task_id
            meta_copy["reference_solved"] = ref is not None
            meta_copy["proven_optimal"] = bool(ref.get("proven_optimal", False)) if ref else False
            meta_copy["solver"] = str(ref.get("solver")) if ref else None
            if ref and ref.get("ortools_version"):
                meta_copy["ortools_version"] = str(ref["ortools_version"])

            entry = {
                "task_id": task_id,
                "split": task.split,
                "quay": task.quay,
                "year": year,
                "week": task.week,
                "ship_count": len(task.ships),
                "task": task_dict,
                "meta": meta_copy,
            }
            minted_tasks.append(entry)
            task_pairs.append(portsim_pack_entry_to_task_pair(entry, reference=ref))

        if not minted_tasks:
            raise BenchError(
                f"portsim_barcelona raw_dir {raw_dir} yielded zero valid weekly berth packs "
                f"for quays {sorted(QUAYS)}"
            )

        all_references_solved = solved_count == len(minted_tasks)
        all_proven_optimal = proven_count == len(minted_tasks)
        used_offline_fixture = not all_references_solved

        runner = DiscreteEventOpsRunner(
            benchmark_id="portsim",
            sim_domain="portsim",
            upstream_revision="barcelona-csv-v1",
            _tasks=task_pairs,
            _source_mode="sealed_barcelona_csv",
        )
        try:
            tools_payload = runner.list_tools()
            seal_info = runner.seal_release_bundle(bundle_dir / "shards")
        finally:
            runner.close()

        split_counter = Counter(str(item["split"]) for item in minted_tasks)
        norm_splits = _normalize_split_counts(split_counter)
        blind_ids = [
            str(item["task_id"])
            for item in minted_tasks
            if str(item["split"]).strip().lower() not in ("train", "rl")
        ]
        _write_json(
            bundle_dir / "shards" / "portsim_barcelona_packs.json",
            {
                "pack": "portsim_barcelona_csv",
                "source_csv_count": len(csv_files),
                "source_sha256": combined_sha,
                "reference_solver": solver_name,
                "reference_solver_version": solver_version,
                "all_references_solved": all_references_solved,
                "all_proven_optimal": all_proven_optimal,
                "tasks": minted_tasks,
            },
        )
        return _write_standard_runner_bundle(
            bundle_dir,
            spec,
            license_info=lic,
            tools_payload=tools_payload,
            policy_payload={
                "meteocat_redistributed": False,
                "barcelona_caveat": BARCELONA_CAVEAT,
                "offline_bundled_subset": False,
                "source_csv_count": len(csv_files),
                "source_sha256": combined_sha,
                "reference_solver": solver_name,
                "reference_solver_version": solver_version,
                "all_references_solved": all_references_solved,
                "all_proven_optimal": all_proven_optimal,
                "solved_task_count": solved_count,
                "proven_optimal_count": proven_count,
            },
            split_counts=norm_splits,
            blind_handles=blind_ids,
            corpus_payload={
                "bundle": spec.name,
                "runner_kind": "discrete_event_ops",
                "split_counts": norm_splits,
                "environment_release_digest": seal_info["environment_release_digest"],
                "suite_release_digest": seal_info["suite_release_digest"],
                "tasks": [
                    {
                        "task_id": item["task_id"],
                        "split": item["split"],
                        "quay": item["quay"],
                        "week": item["week"],
                    }
                    for item in minted_tasks
                ],
            },
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            env_digest_override=seal_info["environment_release_digest"],
            suite_digest_override=seal_info["suite_release_digest"],
            attribution_extra=f"## Port de Barcelona Notice\n- {BARCELONA_ATTRIBUTION}\n- {BARCELONA_CAVEAT}",
            offline_fixture_used=used_offline_fixture,
        )

    if not offline_fixtures:
        raise BenchError(
            "sealer_raw_dir_required: portsim_barcelona requires --raw-dir "
            "<Port de Barcelona CSV dir> or --offline-fixtures"
        )

    runner = DiscreteEventOpsRunner(benchmark_id="portsim")
    try:
        train_tasks = runner.list_tasks(split="train")
        test_tasks = runner.list_tasks(split="test")
        seal_info = runner.seal_release_bundle(bundle_dir / "shards")
        tools_payload = runner.list_tools()
    finally:
        runner.close()

    return _write_standard_runner_bundle(
        bundle_dir,
        spec,
        license_info=lic,
        tools_payload=tools_payload,
        policy_payload={
            "meteocat_redistributed": False,
            "barcelona_caveat": BARCELONA_CAVEAT,
            "offline_bundled_subset": True,
            "all_references_solved": False,
            "all_proven_optimal": False,
        },
        split_counts={"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
        blind_handles=[t.task_id for t in test_tasks],
        corpus_payload={
            "bundle": spec.name,
            "runner_kind": "discrete_event_ops",
            "split_counts": {"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
            "environment_release_digest": seal_info["environment_release_digest"],
            "suite_release_digest": seal_info["suite_release_digest"],
        },
        alk_commit=alk_commit,
        sealed_at=sealed_at,
        env_digest_override=seal_info["environment_release_digest"],
        suite_digest_override=seal_info["suite_release_digest"],
        attribution_extra=f"## Port de Barcelona Notice\n- {BARCELONA_ATTRIBUTION}\n- {BARCELONA_CAVEAT}",
        offline_fixture_used=True,
    )


def _seal_retro_env(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    from ..runners.retro import RetroSynthesisRunner, rdkit_version, require_rdkit
    from .retro_import import ATTRIBUTION_TEMPLATE, seal_retro_snapshot

    lic = _enforce_hosted_gate(spec, hosted=hosted)
    if raw_dir is not None:
        shards_dir = bundle_dir / "shards"
        res = seal_retro_snapshot(raw_dir, shards_dir, strict_counts=not offline_fixtures)
        splits = _normalize_split_counts(res["counts"]["splits"])
        # Enumerate test task IDs from sealed runner for blind.json
        runner = RetroSynthesisRunner.from_sealed_release(
            res["environment_release"], suite_archive=res["suite_release"]
        )
        try:
            tools_payload = runner.list_tools()
            test_ids = [
                t.task_id
                for t in runner.list_tasks(split=None)
                if str(t.split).strip().lower() not in ("train", "rl", "validation", "val", "dev")
            ]
        finally:
            runner.close()
        return _write_standard_runner_bundle(
            bundle_dir,
            spec,
            license_info=lic,
            tools_payload=tools_payload,
            policy_payload={"rdkit_version": res["rdkit_version"], "mask_policy": "fail_closed"},
            split_counts=splits,
            blind_handles=test_ids,
            corpus_payload={"bundle": spec.name, "counts": res["counts"]},
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            env_digest_override=res["environment_release_digest"],
            suite_digest_override=res["suite_release_digest"],
            attribution_extra=ATTRIBUTION_TEMPLATE.format(rdkit_version=res["rdkit_version"]),
            offline_fixture_used=offline_fixtures,
        )

    if not offline_fixtures:
        raise BenchError(
            "sealer_raw_dir_required: retro_env requires --raw-dir <LiteFold/RetroEnv snapshot> "
            "or --offline-fixtures"
        )

    require_rdkit()
    active_rdkit = rdkit_version() or "unknown"
    runner = RetroSynthesisRunner(benchmark_id="retro-env", require_rdkit_runtime=True)
    try:
        train_tasks = runner.list_tasks(split="train")
        test_tasks = runner.list_tasks(split="test")
        seal_info = runner.seal_release_bundle(bundle_dir / "shards")
        tools_payload = runner.list_tools()
    finally:
        runner.close()

    return _write_standard_runner_bundle(
        bundle_dir,
        spec,
        license_info=lic,
        tools_payload=tools_payload,
        policy_payload={"rdkit_version": active_rdkit, "require_rdkit_runtime": True},
        split_counts={"train": len(train_tasks), "validation": 0, "test": len(test_tasks)},
        blind_handles=[t.task_id for t in test_tasks],
        corpus_payload={
            "bundle": spec.name,
            "rdkit_version": active_rdkit,
            "environment_release_digest": seal_info["environment_release_digest"],
            "suite_release_digest": seal_info["suite_release_digest"],
        },
        alk_commit=alk_commit,
        sealed_at=sealed_at,
        env_digest_override=seal_info["environment_release_digest"],
        suite_digest_override=seal_info["suite_release_digest"],
        attribution_extra=ATTRIBUTION_TEMPLATE.format(rdkit_version=active_rdkit),
        offline_fixture_used=True,
    )


def _seal_fleurs_asr(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
    remote_hf: bool = False,
    languages: Sequence[str] | None = None,
    max_workers: int = DEFAULT_REMOTE_MAX_WORKERS,
    max_row_group_bytes: int | None = None,
    remote_sources: Sequence[Any] | None = None,
    fetcher: Any | None = None,
    resolver: Any | None = None,
) -> SealedBundleRecord:
    _enforce_hosted_gate(spec, hosted=hosted)
    _require_valid_raw_dir(spec, raw_dir)
    adapter = FleursAdapter()

    if remote_hf or remote_sources is not None:
        try:
            sources = (
                list(remote_sources)
                if remote_sources is not None
                else discover_hf_fleurs_parquet_sources(
                    languages=languages,
                    resolver=resolver,
                )
            )
            return _seal_indexed_corpus_bundle(
                spec,
                bundle_dir,
                adapter=adapter,
                source_root=None,
                verifier_id=spec.verifier_id,
                hosted=hosted,
                alk_commit=alk_commit,
                sealed_at=sealed_at,
                offline_fixture_used=False,
                remote_sources=sources,
                row_transform=fleurs_remote_row_transform,
                dedupe_row_keys=True,
                max_workers=max_workers,
                max_row_group_bytes=max_row_group_bytes,
                fetcher=fetcher,
                resolver=resolver,
                extra_metadata=(
                    {"languages_filter": sorted(set(languages))} if languages else None
                ),
            )
        except ReleaseError as exc:
            raise BenchError(f"sealer_remote_index_failed: {exc}") from exc

    if raw_dir is not None:
        return _seal_indexed_corpus_bundle(
            spec,
            bundle_dir,
            adapter=adapter,
            source_root=raw_dir,
            verifier_id=spec.verifier_id,
            hosted=hosted,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
        )

    if not offline_fixtures:
        raise BenchError(
            "sealer_raw_dir_required: fleurs_asr requires --remote-hf, "
            "--raw-dir <prepared FLEURS parquet dir | hf://google/fleurs>, or --offline-fixtures"
        )

    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq

    wav_bytes = encode_pcm16_wav(np.zeros(16_000, dtype=np.float32), 16_000)
    rows = [
        {
            "row_key": "en_us:train:rec_101",
            "id": "sent_101",
            "recording_id": "rec_101",
            "lang": "en_us",
            "language_name": "English",
            "split": "train",
            "transcription": "hello world",
            "raw_transcription": "Hello, world!",
            "verbatim_transcription": "Hello, world!",
            "translation": None,
            "target_lang": None,
            "num_samples": 16_000,
            "sample_rate": 16_000,
            "audio": wav_bytes,
        },
        {
            "row_key": "ja_jp:train:rec_102",
            "id": "sent_102",
            "recording_id": "rec_102",
            "lang": "ja_jp",
            "language_name": "Japanese",
            "split": "train",
            "transcription": "こんにちは世界",
            "raw_transcription": "こんにちは、世界。",
            "verbatim_transcription": "こんにちは、世界。",
            "translation": None,
            "target_lang": None,
            "num_samples": 16_000,
            "sample_rate": 16_000,
            "audio": wav_bytes,
        },
        {
            "row_key": "en_us:validation:rec_201",
            "id": "sent_201",
            "recording_id": "rec_201",
            "lang": "en_us",
            "language_name": "English",
            "split": "validation",
            "transcription": "good morning",
            "raw_transcription": "Good morning.",
            "verbatim_transcription": "Good morning.",
            "translation": None,
            "target_lang": None,
            "num_samples": 16_000,
            "sample_rate": 16_000,
            "audio": wav_bytes,
        },
        {
            "row_key": "en_us:test:rec_301",
            "id": "sent_301",
            "recording_id": "rec_301",
            "lang": "en_us",
            "language_name": "English",
            "split": "test",
            "transcription": "testing audio",
            "raw_transcription": "Testing audio.",
            "verbatim_transcription": "Testing audio.",
            "translation": None,
            "target_lang": None,
            "num_samples": 16_000,
            "sample_rate": 16_000,
            "audio": wav_bytes,
        },
        {
            "row_key": "ja_jp:test:rec_302",
            "id": "sent_302",
            "recording_id": "rec_302",
            "lang": "ja_jp",
            "language_name": "Japanese",
            "split": "test",
            "transcription": "音声テスト",
            "raw_transcription": "音声テスト。",
            "verbatim_transcription": "音声テスト。",
            "translation": None,
            "target_lang": None,
            "num_samples": 16_000,
            "sample_rate": 16_000,
            "audio": wav_bytes,
        },
    ]
    with tempfile.TemporaryDirectory(prefix="alk-fleurs-fixture-") as td:
        src_dir = Path(td)
        pq.write_table(pa.Table.from_pylist(rows), src_dir / "fleurs_fixture.parquet")
        return _seal_indexed_corpus_bundle(
            spec,
            bundle_dir,
            adapter=adapter,
            source_root=src_dir,
            verifier_id=spec.verifier_id,
            hosted=hosted,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            offline_fixture_used=True,
        )


def _seal_sarvam_indic_ocr(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    import pyarrow as pa
    import pyarrow.parquet as pq

    _enforce_hosted_gate(spec, hosted=hosted)
    _require_valid_raw_dir(spec, raw_dir)
    adapter = SarvamOcrAdapter()
    apache_text = SPDX_TEXTS["Apache-2.0"].decode("utf-8")

    if raw_dir is not None:
        return _seal_indexed_corpus_bundle(
            spec,
            bundle_dir,
            adapter=adapter,
            source_root=raw_dir,
            verifier_id=spec.verifier_id,
            hosted=hosted,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            upstream_license_text=apache_text,
        )

    if not offline_fixtures:
        raise BenchError(
            "sealer_raw_dir_required: sarvam_indic_ocr requires --raw-dir or --offline-fixtures"
        )

    rows = [
        {
            "row_key": f"sarvam-{split}-{idx}",
            "sample_id": f"sarvam-{split}-{idx}",
            "document_id": f"sarvam-doc-{split}-{idx}",
            "split": split,
            "language": lang,
            "text": text,
            "box": [0.0, 0.0, 256.0, 96.0],
            "has_image": True,
            "image": _make_synthetic_png(f"sarvam {lang} {idx}"),
        }
        for split, idx, lang, text in (
            ("validation", 1, "hi", "नमस्ते दुनिया"),
            ("validation", 2, "ta", "வணக்கம் உலகம்"),
            ("test", 1, "hi", "भारत गणराज्य"),
            ("test", 2, "kn", "ನಮಸ್ಕಾರ"),
            ("test", 3, "bn", "স্বাগতম"),
            ("test", 4, "te", "నమస్కారం"),
        )
    ]
    with tempfile.TemporaryDirectory(prefix="alk-sarvam-fixture-") as td:
        src_dir = Path(td)
        pq.write_table(pa.Table.from_pylist(rows), src_dir / "sarvam_fixture.parquet")
        return _seal_indexed_corpus_bundle(
            spec,
            bundle_dir,
            adapter=adapter,
            source_root=src_dir,
            verifier_id=spec.verifier_id,
            hosted=hosted,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            offline_fixture_used=True,
            upstream_license_text=apache_text,
        )


def _seal_street_geolocation(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    import pyarrow as pa
    import pyarrow.parquet as pq

    _enforce_hosted_gate(spec, hosted=hosted)
    _require_valid_raw_dir(spec, raw_dir)
    adapter = StreetGeolocationAdapter()

    if raw_dir is not None:
        return _seal_indexed_corpus_bundle(
            spec,
            bundle_dir,
            adapter=adapter,
            source_root=raw_dir,
            verifier_id=spec.verifier_id,
            hosted=hosted,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
        )

    if not offline_fixtures:
        raise BenchError(
            "sealer_raw_dir_required: street_geolocation requires --raw-dir or --offline-fixtures"
        )

    # Distinct Mapillary sequence_ids AND >100 km Haversine separation between train & test.
    samples = [
        ("geo-train-01", "seq-train-01", "train", 37.7749, -122.4194, "US", "contrib_a"),
        ("geo-train-02", "seq-train-02", "train", 48.8566, 2.3522, "FR", "contrib_b"),
        ("geo-train-03", "seq-train-03", "train", 35.6762, 139.6503, "JP", "contrib_c"),
        ("geo-train-04", "seq-train-04", "train", -33.8688, 151.2093, "AU", "contrib_d"),
        ("geo-test-01", "seq-test-01", "test", 51.5074, -0.1278, "GB", "contrib_e"),
        ("geo-test-02", "seq-test-02", "test", 40.7128, -74.0060, "US", "contrib_f"),
    ]
    rows = []
    for tid, seq_id, split, lat, lon, country, contributor in samples:
        frames = [
            {
                "frame_id": f"{tid}-f0",
                "lat": lat,
                "lon": lon,
                "compass_angle": 90.0,
                "captured_at": "2024-06-01T12:00:00Z",
            }
        ]
        rows.append(
            {
                "row_key": tid,
                "task_id": tid,
                "sequence_id": seq_id,
                "split": split,
                "lat": lat,
                "lon": lon,
                "initial_heading_deg": 90.0,
                "contributor": contributor,
                "creator_id": contributor,
                "country": country,
                "start_frame": 0,
                "captured_at": "2024-06-01T12:00:00Z",
                "frames_meta": json.dumps(frames, separators=(",", ":")),
                "image": _make_synthetic_jpeg(f"{tid} ({country})"),
            }
        )
    with tempfile.TemporaryDirectory(prefix="alk-geo-fixture-") as td:
        src_dir = Path(td)
        pq.write_table(pa.Table.from_pylist(rows), src_dir / "street_geo_fixture.parquet")
        return _seal_indexed_corpus_bundle(
            spec,
            bundle_dir,
            adapter=adapter,
            source_root=src_dir,
            verifier_id=spec.verifier_id,
            hosted=hosted,
            alk_commit=alk_commit,
            sealed_at=sealed_at,
            offline_fixture_used=True,
        )


def _seal_smoldataenvs(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    lic = _enforce_hosted_gate(spec, hosted=hosted)
    _require_valid_raw_dir(spec, raw_dir)
    if raw_dir is None and not offline_fixtures:
        raise BenchError(
            "sealer_raw_dir_required: smoldataenvs requires --raw-dir or --offline-fixtures"
        )

    tasks_meta: list[dict[str, str]] = []
    if raw_dir is not None:
        for toml_path in sorted(raw_dir.rglob("task.toml")):
            rel = toml_path.parent.relative_to(raw_dir).as_posix()
            split = "train" if "train" in rel.lower() else "test"
            tasks_meta.append({"task_id": toml_path.parent.name, "split": split})
        if not tasks_meta:
            raise BenchError(f"smoldataenvs raw_dir {raw_dir} contains zero task.toml entries")
    else:
        tasks_meta = [
            {"task_id": "smoldata-train-001", "split": "train"},
            {"task_id": "smoldata-train-002", "split": "train"},
            {"task_id": "smoldata-test-001", "split": "test"},
            {"task_id": "smoldata-test-002", "split": "test"},
        ]

    train_ids = [t["task_id"] for t in tasks_meta if t["split"] == "train"]
    test_ids = [t["task_id"] for t in tasks_meta if t["split"] != "train"]
    canonical_mit_text = SPDX_TEXTS["MIT"].decode("utf-8")
    return _write_standard_runner_bundle(
        bundle_dir,
        spec,
        license_info=lic,
        tools_payload=[
            {"name": "bash", "description": "Execute shell commands in the task workspace.", "mutates_state": True}
        ],
        policy_payload={
            "require_upstream_license_in_tests": True,
            "verifier_reward_file": "logs/verifier/reward.txt",
            "smoldata_execution_check_wired": True,
        },
        split_counts={"train": len(train_ids), "validation": 0, "test": len(test_ids)},
        blind_handles=test_ids,
        corpus_payload={"bundle": spec.name, "tasks": tasks_meta},
        alk_commit=alk_commit,
        sealed_at=sealed_at,
        upstream_license_text=canonical_mit_text,
        offline_fixture_used=raw_dir is None,
    )


def _seal_openai_math_lean(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
    image_manifest: Path | None = None,
) -> SealedBundleRecord:
    lic = _enforce_hosted_gate(spec, hosted=hosted)
    _require_valid_raw_dir(spec, raw_dir)
    if raw_dir is None and not offline_fixtures:
        raise BenchError(
            "sealer_raw_dir_required: openai_math_lean requires --raw-dir or --offline-fixtures"
        )

    tasks_meta: list[dict[str, str]] = []
    if raw_dir is not None:
        for toml_path in sorted(raw_dir.rglob("task.toml")):
            tasks_meta.append({"task_id": toml_path.parent.name, "split": "test"})
        if not tasks_meta:
            raise BenchError(f"openai_math_lean raw_dir {raw_dir} contains zero task.toml entries")
    else:
        tasks_meta = [
            {"task_id": "lean4-challenge-001", "split": "test"},
            {"task_id": "lean4-challenge-002", "split": "test"},
        ]

    if image_manifest is not None:
        image_map_payload, certified_at_val = _load_certified_image_manifest(
            image_manifest,
            fallback_alk_commit=alk_commit,
        )
        image_certified = True
    else:
        if not offline_fixtures:
            raise BenchError(
                "sealer_image_manifest_required: openai_math_lean requires "
                "--image-manifest <certified template release JSON> (never fabricates "
                "image digests or certified_at) or --offline-fixtures"
            )
        image_certified = False
        certified_at_val = None
        image_map_payload = {
            "schema_version": TASK_IMAGE_MAP_SCHEMA,
            "image_certified": False,
            "certified_at": None,
            "images": {},
        }

    used_offline_fixture = (raw_dir is None) or (not image_certified)
    test_ids = [t["task_id"] for t in tasks_meta]
    return _write_standard_runner_bundle(
        bundle_dir,
        spec,
        license_info=lic,
        tools_payload=[
            {"name": "bash", "description": "Run Lean 4 / Lake verification commands in sandbox.", "mutates_state": True}
        ],
        policy_payload={
            "image_backed": True,
            "image_certified": image_certified,
            "certified_at": certified_at_val,
            "lean_toolchain": "leanprover/lean4:v4.34.1",
            "oai_reference_proofs_installed": False,
        },
        split_counts={"train": 0, "validation": 0, "test": len(test_ids)},
        blind_handles=test_ids,
        corpus_payload={"bundle": spec.name, "tasks": tasks_meta},
        alk_commit=alk_commit,
        sealed_at=sealed_at,
        image_map_payload=image_map_payload,
        offline_fixture_used=used_offline_fixture,
        image_certified=image_certified,
        certified_at=certified_at_val,
    )


def _seal_byo_only_refusal(
    spec: BundleSpec,
    bundle_dir: Path,
    *,
    hosted: bool,
    raw_dir: Path | None,
    offline_fixtures: bool,
    alk_commit: str,
    sealed_at: str,
) -> SealedBundleRecord:
    del bundle_dir, hosted, raw_dir, offline_fixtures, alk_commit, sealed_at
    _enforce_hosted_gate(spec, hosted=True)
    raise BenchError(
        f"sealer_hosted_license_refused: {spec.name!r} is strictly BYO-only ({spec.spdx}); "
        f"{spec.byo_reason or 'never sealed by Future AGI hosted sealer'}"
    )


SealerFn = Callable[..., SealedBundleRecord]

SEALERS: dict[str, SealerFn] = {
    "fleurs_asr": _seal_fleurs_asr,
    "sarvam_indic_ocr": _seal_sarvam_indic_ocr,
    "smoldataenvs": _seal_smoldataenvs,
    "retro_env": _seal_retro_env,
    "scott_wu_math": _seal_scott_wu_math,
    "openai_math_lean": _seal_openai_math_lean,
    "latex_ocr_fixture": _seal_latex_ocr_fixture,
    "street_geolocation": _seal_street_geolocation,
    "portsim_barcelona": _seal_portsim_barcelona,
    "airops_bts": _seal_airops_bts,
    "designworld": _seal_designworld,
    "wordle": _seal_wordle,
    "desktop_cua": _seal_desktop_cua,
    "jupyter_agent": _seal_jupyter_agent,
    "watercolour": _seal_watercolour,
    # 4 BYO-only bundles explicitly registered and failing closed under --hosted
    "nayana_ocr": _seal_byo_only_refusal,
    "fineproof": _seal_byo_only_refusal,
    "mimo_v26_rl": _seal_byo_only_refusal,
    "latex_ocr": _seal_byo_only_refusal,
}


def seal_bundle(
    name: str,
    out_dir: str | Path,
    *,
    hosted: bool = True,
    raw_dir: str | Path | None = None,
    offline_fixtures: bool = False,
    alk_commit: str | None = None,
    sealed_at: str | None = None,
    image_manifest: str | Path | None = None,
    remote_hf: bool = False,
    languages: Sequence[str] | None = None,
    max_workers: int = DEFAULT_REMOTE_MAX_WORKERS,
    max_row_group_bytes: int | None = None,
    remote_sources: Sequence[Any] | None = None,
    fetcher: Any | None = None,
    resolver: Any | None = None,
) -> SealedBundleRecord:
    """Seal one named bundle into ``out_dir`` (enforcing hosted license compliance)."""
    spec = get_bundle_spec(name)
    _enforce_hosted_gate(spec, hosted=hosted)
    sealer = SEALERS[spec.name]
    commit = alk_commit or _detect_alk_commit()
    ts = sealed_at or _utc_now_iso()

    use_remote_hf = bool(remote_hf) or remote_sources is not None
    raw_path: Path | None = None
    if _is_remote_hf_uri(raw_dir):
        _validate_remote_hf_uri(spec, str(raw_dir))
        use_remote_hf = True
    elif raw_dir is not None:
        raw_path = Path(raw_dir).expanduser().resolve()
        _require_valid_raw_dir(spec, raw_path)

    if use_remote_hf and spec.name != "fleurs_asr":
        raise BenchError(
            f"sealer_remote_hf_unsupported: bundle {spec.name!r} does not support --remote-hf"
        )

    img_manifest_path = (
        Path(image_manifest).expanduser().resolve() if image_manifest is not None else None
    )
    if img_manifest_path is not None and not img_manifest_path.is_file():
        raise BenchError(
            f"sealer_image_manifest_missing: image manifest does not exist: {img_manifest_path}"
        )
    target_dir = Path(out_dir).expanduser().resolve()
    kwargs: dict[str, Any] = {
        "hosted": hosted,
        "raw_dir": raw_path,
        "offline_fixtures": offline_fixtures,
        "alk_commit": commit,
        "sealed_at": ts,
    }
    if spec.name == "openai_math_lean":
        kwargs["image_manifest"] = img_manifest_path
    if spec.name == "fleurs_asr":
        kwargs["remote_hf"] = use_remote_hf
        kwargs["languages"] = languages
        kwargs["max_workers"] = max_workers
        kwargs["max_row_group_bytes"] = max_row_group_bytes
        kwargs["remote_sources"] = remote_sources
        kwargs["fetcher"] = fetcher
        kwargs["resolver"] = resolver
    return sealer(spec, target_dir, **kwargs)


# ---------------------------------------------------------------------------
# Catalog Manifest & GCS Upload Manifest Writers
# ---------------------------------------------------------------------------


def build_catalog_entry(
    spec: BundleSpec,
    *,
    sealed_record: SealedBundleRecord | None = None,
    alk_commit: str,
    sealed_at: str,
) -> dict[str, Any]:
    """Build one ``catalog_manifest.json`` bundle entry with honest on-disk counts."""
    if sealed_record is not None:
        splits = _normalize_split_counts(sealed_record.split_counts)
        backed = int(sealed_record.backed_task_count)
        env_digest: str | None = sealed_record.environment_digest
        suite_digest: str | None = sealed_record.suite_digest
        manifest_sha: str | None = sealed_record.manifest_sha256
        entry_commit = sealed_record.alk_commit
        entry_ts = sealed_record.sealed_at
        is_sealed = True
        used_fixture = bool(sealed_record.offline_fixture_used)
    else:
        splits = {"train": 0, "validation": 0, "test": 0}
        backed = 0
        env_digest = None
        suite_digest = None
        manifest_sha = None
        entry_commit = alk_commit
        entry_ts = sealed_at
        is_sealed = False
        used_fixture = False

    if backed == _PROHIBITED_HOSTED_COUNT:
        raise BenchError("catalog_prohibited_count: prohibited inflated hosted count detected")

    return {
        "name": spec.name,
        "spdx": spec.spdx,
        "commercial_use": spec.commercial_use,
        "hosted_allowed": spec.hosted_allowed,
        "sealed": is_sealed,
        "offline_fixture_used": used_fixture,
        "license_text_sha256": spec.license_text_sha256,
        "attribution": spec.attribution,
        "evaluation_only": spec.evaluation_only,
        "domain": spec.domain,
        "module": spec.module,
        "split_counts": splits,
        "backed_task_count": backed,
        "upstream_total_tasks": spec.upstream_total_tasks,
        "environment_digest": env_digest,
        "suite_digest": suite_digest,
        "manifest_sha256": manifest_sha,
        "adapter": spec.adapter,
        "adapter_version": spec.adapter_version,
        "verifier_id": spec.verifier_id,
        "reward_unit": spec.reward_unit,
        "cost_mode": spec.cost_mode,
        "reward_shape": spec.reward_shape,
        "image_backed": spec.image_backed,
        "byo_reason": spec.byo_reason,
        "alk_commit": entry_commit,
        "sealed_at": entry_ts,
    }


def write_catalog_manifest(
    dist_dir: str | Path,
    *,
    sealed_records: Mapping[str, SealedBundleRecord] | None = None,
    alk_commit: str | None = None,
    sealed_at: str | None = None,
) -> dict[str, Any]:
    """Write ``dist/catalog_manifest.json`` covering all 15 hosted + 4 BYO-only bundles."""
    root = Path(dist_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    commit = alk_commit or _detect_alk_commit()
    ts = sealed_at or _utc_now_iso()
    records = dict(sealed_records or {})

    bundles_list = [
        build_catalog_entry(
            BUNDLE_SPECS[name],
            sealed_record=records.get(name),
            alk_commit=commit,
            sealed_at=ts,
        )
        for name in ALL_BUNDLES
    ]
    hosted_backed_total = sum(
        int(entry["backed_task_count"]) for entry in bundles_list if entry["hosted_allowed"]
    )
    if hosted_backed_total == _PROHIBITED_HOSTED_COUNT or HOSTED_UPSTREAM_CEILING == _PROHIBITED_HOSTED_COUNT:
        raise BenchError("catalog_prohibited_count: prohibited inflated hosted count detected")

    payload: dict[str, Any] = {
        "schema_version": CATALOG_MANIFEST_SCHEMA,
        "alk_commit": commit,
        "sealed_at": ts,
        "hosted_bundle_count": len(HOSTED_BUNDLES),
        "byo_only_bundle_count": len(BYO_ONLY_BUNDLES),
        "hosted_backed_task_total": hosted_backed_total,
        "hosted_upstream_ceiling": HOSTED_UPSTREAM_CEILING,
        "bundles": bundles_list,
    }
    _write_json(root / "catalog_manifest.json", payload)
    return payload


def _content_type_for(path: Path) -> str:
    name = path.name.lower()
    if name.endswith(".tar.gz") or name.endswith(".tgz"):
        return "application/gzip"
    if name.endswith(".sqlite.gz"):
        return "application/gzip"
    if name.endswith(".sha256") or name == "upstream_license":
        return "text/plain; charset=utf-8"
    if name.endswith(".md"):
        return "text/markdown; charset=utf-8"
    if name.endswith(".json"):
        return "application/json"
    if name.endswith(".jsonl"):
        return "application/x-ndjson"
    if name.endswith(".parquet"):
        return "application/vnd.apache.parquet"
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def write_gcs_upload_manifest(
    dist_dir: str | Path,
    *,
    bucket: str = DEFAULT_GCS_BUCKET,
    prefix: str = DEFAULT_GCS_PREFIX,
    alk_commit: str | None = None,
    generated_at: str | None = None,
    sealed_bundle_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Generate ``dist/gcs_upload_manifest.json`` purely locally (NEVER runs cloud uploads).

    Stages ONLY files belonging to sealed bundle directories listed in
    ``catalog_manifest.json`` plus top-level catalog/verification manifests
    (never stray files such as ``.env`` or unrelated subdirectories).
    """
    root = Path(dist_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    bucket_clean = bucket.rstrip("/")
    if not bucket_clean.startswith("gs://"):
        raise BenchError(f"invalid GCS bucket URI {bucket!r}; expected gs://...")
    prefix_clean = prefix.strip("/")
    base_uri = f"{bucket_clean}/{prefix_clean}" if prefix_clean else bucket_clean

    allowed_bundle_names: list[str]
    if sealed_bundle_names is not None:
        allowed_bundle_names = sorted({str(n).strip() for n in sealed_bundle_names if str(n).strip()})
    else:
        allowed_bundle_names = []
        catalog_path = root / "catalog_manifest.json"
        if catalog_path.is_file():
            try:
                catalog_doc = json.loads(catalog_path.read_text(encoding="utf-8"))
                for entry in catalog_doc.get("bundles") or ():
                    if isinstance(entry, Mapping) and entry.get("sealed") is True and entry.get("name"):
                        allowed_bundle_names.append(str(entry["name"]))
            except (OSError, ValueError):
                allowed_bundle_names = []
        allowed_bundle_names = sorted(set(allowed_bundle_names))

    top_level_manifests = ("catalog_manifest.json", "sealing_verification_report.json")
    staged_paths: list[Path] = []
    upload_targets: list[str] = []
    for top_name in top_level_manifests:
        top_path = root / top_name
        if top_path.is_file():
            staged_paths.append(top_path)
            upload_targets.append(shlex.quote(str(top_path)))

    for bname in allowed_bundle_names:
        bdir = root / bname
        if bdir.is_dir():
            upload_targets.append(shlex.quote(str(bdir)))
            for p in bdir.rglob("*"):
                if p.is_file():
                    staged_paths.append(p)

    files = sorted(staged_paths, key=lambda p: p.relative_to(root).as_posix())

    objects: list[dict[str, Any]] = []
    total_bytes = 0
    for fpath in files:
        rel = fpath.relative_to(root).as_posix()
        size = fpath.stat().st_size
        total_bytes += size
        is_top_mutable = "/" not in rel and rel in set(top_level_manifests)
        objects.append(
            {
                "local_path": rel,
                "gcs_uri": f"{base_uri}/{rel}",
                "sha256": _sha256_file(fpath),
                "bytes": size,
                "content_type": _content_type_for(fpath),
                "cache_control": "no-cache" if is_top_mutable else "public, max-age=31536000, immutable",
            }
        )

    if upload_targets:
        one_command = (
            f"gcloud storage cp --recursive {' '.join(upload_targets)} "
            f"{shlex.quote(base_uri + '/')}"
        )
    else:
        one_command = (
            f"gcloud storage cp --recursive {shlex.quote(str(root / 'catalog_manifest.json'))} "
            f"{shlex.quote(base_uri + '/')}"
        )

    payload: dict[str, Any] = {
        "schema_version": GCS_UPLOAD_MANIFEST_SCHEMA,
        "bucket": bucket_clean,
        "prefix": prefix_clean,
        "dist_dir": str(root),
        "alk_commit": alk_commit or _detect_alk_commit(),
        "generated_at": generated_at or _utc_now_iso(),
        "executed": False,
        "object_count": len(objects),
        "total_bytes": total_bytes,
        "one_command": one_command,
        "objects": objects,
    }
    _write_json(root / "gcs_upload_manifest.json", payload)
    return payload


def seal_all_bundles(
    out_dir: str | Path,
    *,
    bundles: Sequence[str] | None = None,
    manifest_only: bool = False,
    offline_fixtures: bool = False,
    raw_dirs: Mapping[str, str | Path] | None = None,
    hosted: bool = True,
    bucket: str = DEFAULT_GCS_BUCKET,
    prefix: str = DEFAULT_GCS_PREFIX,
    alk_commit: str | None = None,
    sealed_at: str | None = None,
    image_manifest: str | Path | None = None,
    remote_hf: bool = False,
    languages: Sequence[str] | None = None,
    max_workers: int = DEFAULT_REMOTE_MAX_WORKERS,
    max_row_group_bytes: int | None = None,
    remote_sources: Sequence[Any] | None = None,
    fetcher: Any | None = None,
    resolver: Any | None = None,
) -> dict[str, Any]:
    """Seal selected (or all hosted) bundles and emit catalog + GCS upload manifests."""
    root = Path(out_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    commit = alk_commit or _detect_alk_commit()
    ts = sealed_at or _utc_now_iso()
    raw_map: dict[str, str | Path] = {}
    for k, v in (raw_dirs or {}).items():
        bname = str(k).strip()
        spec_for_raw = get_bundle_spec(bname)
        if _is_remote_hf_uri(v):
            _validate_remote_hf_uri(spec_for_raw, str(v))
            raw_map[bname] = str(v).strip()
        else:
            resolved_raw = Path(v).expanduser().resolve()
            _require_valid_raw_dir(spec_for_raw, resolved_raw)
            raw_map[bname] = resolved_raw

    if bundles is not None:
        selected = [str(b).strip() for b in bundles if str(b).strip()]
        for b in selected:
            spec = get_bundle_spec(b)
            # Fail closed immediately if a BYO-only bundle was requested under --hosted.
            _enforce_hosted_gate(spec, hosted=hosted)
    else:
        selected = list(HOSTED_BUNDLES)

    sealed_records: dict[str, SealedBundleRecord] = {}
    if not manifest_only:
        for name in selected:
            spec = get_bundle_spec(name)
            raw_for_bundle = raw_map.get(name)
            use_remote_for_bundle = (
                (bool(remote_hf) or remote_sources is not None) and name == "fleurs_asr"
            ) or _is_remote_hf_uri(raw_for_bundle)
            if (
                not spec.offline_self_contained
                and raw_for_bundle is None
                and not offline_fixtures
                and not use_remote_for_bundle
            ):
                # Skip external-data bundles unless explicitly requested in --bundles or --offline-fixtures.
                if bundles is not None:
                    raise BenchError(
                        f"sealer_raw_dir_required: bundle {name!r} requires --raw-dir or --offline-fixtures"
                    )
                continue
            record = seal_bundle(
                name,
                root / name,
                hosted=hosted,
                raw_dir=raw_for_bundle,
                offline_fixtures=offline_fixtures,
                alk_commit=commit,
                sealed_at=ts,
                image_manifest=image_manifest,
                remote_hf=use_remote_for_bundle,
                languages=languages if name == "fleurs_asr" else None,
                max_workers=max_workers,
                max_row_group_bytes=max_row_group_bytes if name == "fleurs_asr" else None,
                remote_sources=remote_sources if name == "fleurs_asr" else None,
                fetcher=fetcher if name == "fleurs_asr" else None,
                resolver=resolver if name == "fleurs_asr" else None,
            )
            sealed_records[name] = record

    catalog = write_catalog_manifest(
        root,
        sealed_records=sealed_records,
        alk_commit=commit,
        sealed_at=ts,
    )
    gcs_manifest = write_gcs_upload_manifest(
        root,
        bucket=bucket,
        prefix=prefix,
        alk_commit=commit,
        generated_at=ts,
        sealed_bundle_names=sorted(sealed_records.keys()),
    )
    return {
        "out_dir": str(root),
        "sealed_bundles": sorted(sealed_records.keys()),
        "catalog_manifest_path": str(root / "catalog_manifest.json"),
        "gcs_upload_manifest_path": str(root / "gcs_upload_manifest.json"),
        "catalog": catalog,
        "gcs_upload_manifest": gcs_manifest,
    }


# ---------------------------------------------------------------------------
# Fail-Closed Verification (`verify-seal --hosted` & Report)
# ---------------------------------------------------------------------------


def _recount_tar_runner_tasks(
    env_tar: Path,
    suite_tar: Path,
) -> tuple[dict[str, int], int]:
    """Independently recount tasks and splits from sealed ``environment_release`` / ``suite_release`` tarballs."""
    sc_index: dict[str, str] | None = None
    scenario_splits: dict[str, str] = {}
    with tarfile.open(env_tar, "r:*") as tf:
        for member in tf:
            if not member.isfile():
                continue
            if member.name == "scenarios/index.json":
                fp = tf.extractfile(member)
                if fp is None:
                    raise ValueError("unreadable scenarios/index.json in environment_release.tar.gz")
                parsed = json.loads(fp.read().decode("utf-8"))
                if not isinstance(parsed, Mapping):
                    raise ValueError("scenarios/index.json must be a JSON object")
                sc_index = {str(k): str(v) for k, v in parsed.items()}
            elif member.name.startswith("scenarios/") and member.name.endswith("/scenario.json"):
                fp = tf.extractfile(member)
                if fp is None:
                    continue
                doc = json.loads(fp.read().decode("utf-8"))
                if isinstance(doc, Mapping):
                    scenario_splits[member.name] = str(doc.get("split") or "test")

    if sc_index is None:
        raise ValueError("scenarios/index.json missing from environment_release.tar.gz")

    missing_scenarios = [rel for rel in sc_index.values() if rel not in scenario_splits]
    if missing_scenarios:
        raise ValueError(
            f"environment_release.tar.gz missing scenario files referenced by index: {missing_scenarios[:5]}"
        )

    vf_index: dict[str, str] | None = None
    with tarfile.open(suite_tar, "r:*") as tf:
        for member in tf:
            if member.isfile() and member.name == "verifier/index.json":
                fp = tf.extractfile(member)
                if fp is None:
                    raise ValueError("unreadable verifier/index.json in suite_release.tar.gz")
                parsed_vf = json.loads(fp.read().decode("utf-8"))
                if not isinstance(parsed_vf, Mapping):
                    raise ValueError("verifier/index.json must be a JSON object")
                vf_index = {str(k): str(v) for k, v in parsed_vf.items()}
                break

    if vf_index is None:
        raise ValueError("verifier/index.json missing from suite_release.tar.gz")
    if len(vf_index) != len(sc_index):
        raise ValueError(
            f"verifier/index.json count ({len(vf_index)}) != scenarios/index.json count ({len(sc_index)})"
        )

    split_counter = Counter(scenario_splits[rel] for rel in sc_index.values())
    norm_splits = _normalize_split_counts(split_counter)
    return norm_splits, len(sc_index)


def _recount_json_runner_tasks(root: Path) -> tuple[dict[str, int], int]:
    """Independently recount tasks and splits from on-disk JSON pack/corpus files."""
    airops_pack = root / "shards" / "airops_day_pack.json"
    portsim_pack = root / "shards" / "portsim_barcelona_packs.json"
    if airops_pack.is_file():
        doc = json.loads(airops_pack.read_text(encoding="utf-8"))
        tasks = doc.get("tasks") if isinstance(doc, Mapping) else None
    elif portsim_pack.is_file():
        doc = json.loads(portsim_pack.read_text(encoding="utf-8"))
        tasks = doc.get("tasks") if isinstance(doc, Mapping) else None
    else:
        corpus_path = root / "suite" / "corpus.json"
        if not corpus_path.is_file():
            raise ValueError("suite/corpus.json missing for runner task recount")
        doc = json.loads(corpus_path.read_text(encoding="utf-8"))
        if not isinstance(doc, Mapping):
            raise ValueError("suite/corpus.json must be a JSON object")
        tasks = None
        for key in ("tasks", "templates", "verifier_tasks"):
            if isinstance(doc.get(key), list):
                tasks = doc[key]
                break

    if not isinstance(tasks, list):
        raise ValueError("unable to locate on-disk task list for independent runner recount")

    seen_ids: set[str] = set()
    split_counter: Counter[str] = Counter()
    for idx, item in enumerate(tasks):
        if not isinstance(item, Mapping):
            raise ValueError(f"on-disk task entry at index {idx} is not an object")
        tid = str(item.get("task_id") or "").strip()
        if not tid:
            raise ValueError(f"on-disk task entry at index {idx} missing non-empty task_id")
        if tid in seen_ids:
            raise ValueError(f"duplicate task_id {tid!r} in on-disk task list")
        seen_ids.add(tid)
        split_counter[str(item.get("split") or "test")] += 1

    norm_splits = _normalize_split_counts(split_counter)
    return norm_splits, len(tasks)


def verify_sealed_bundle(
    bundle_dir: str | Path,
    *,
    hosted: bool = True,
    catalog_entry: Mapping[str, Any] | None = None,
    allow_offline_fixtures: bool = False,
) -> BundleVerificationResult:
    """Cryptographically verify a sealed bundle directory against manifest, SPDX, and catalog."""
    root = Path(bundle_dir).expanduser().resolve()
    name = str(catalog_entry.get("name") if catalog_entry else root.name)
    errors: list[str] = []
    checks: dict[str, bool] = {
        "structure": False,
        "manifest_sha256": False,
        "suite_integrity": False,
        "blind_handles": False,
        "license_spdx": False,
        "offline_fixture_gate": False,
        "catalog_match": True if catalog_entry is None else False,
    }

    if not root.is_dir():
        return BundleVerificationResult(
            name=name,
            bundle_dir=str(root),
            ok=False,
            hosted=hosted,
            checks=checks,
            errors=(f"bundle directory does not exist: {root}",),
        )

    # 1. Required structure
    required_paths = [
        root / "environment" / "release.json",
        root / "environment" / "tools.json",
        root / "environment" / "policy.json",
        root / "suite" / "suite.json",
        root / "suite" / "blind.json",
        root / "ATTRIBUTION.md",
        root / "manifest.sha256",
    ]
    missing = [p.relative_to(root).as_posix() for p in required_paths if not p.is_file()]
    if missing:
        errors.append(f"missing required files: {missing}")
    else:
        checks["structure"] = True

    # 2. manifest.sha256 completeness, duplicate rejection, & byte-exact hash check
    manifest_path = root / "manifest.sha256"
    manifest_file_hash: str | None = None
    listed_files: dict[str, str] = {}
    if manifest_path.is_file():
        raw_manifest = manifest_path.read_bytes()
        manifest_file_hash = _sha256_bytes(raw_manifest)
        manifest_parse_errors = False
        if b"\r" in raw_manifest:
            errors.append("manifest.sha256 must use LF line endings only")
            manifest_parse_errors = True
        lines = [ln for ln in raw_manifest.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        rels_order: list[str] = []
        seen_rels: set[str] = set()
        for idx, line in enumerate(lines, start=1):
            m = _SHA256_LINE_RE.match(line)
            if m is None:
                errors.append(f"manifest.sha256:{idx}: malformed line")
                manifest_parse_errors = True
                continue
            rel = m.group("rel")
            if rel.startswith("/") or ".." in Path(rel).parts:
                errors.append(f"manifest.sha256:{idx}: unsafe relative path {rel!r}")
                manifest_parse_errors = True
                continue
            if rel in seen_rels:
                errors.append(f"manifest.sha256:{idx}: duplicate path entry {rel!r}")
                manifest_parse_errors = True
                continue
            seen_rels.add(rel)
            rels_order.append(rel)
            listed_files[rel] = m.group("sha")
        if rels_order != sorted(rels_order):
            errors.append("manifest.sha256 entries are not sorted")
            manifest_parse_errors = True

        actual_files = sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() and p.name != "manifest.sha256"
        )
        missing_in_manifest = sorted(set(actual_files) - set(listed_files.keys()))
        missing_on_disk = sorted(set(listed_files.keys()) - set(actual_files))
        if missing_in_manifest:
            errors.append(f"untracked files absent from manifest.sha256: {missing_in_manifest[:5]}")
        if missing_on_disk:
            errors.append(f"files listed in manifest.sha256 missing on disk: {missing_on_disk[:5]}")

        mismatched: list[str] = []
        for rel, expected_sha in listed_files.items():
            fpath = root / rel
            if fpath.is_file():
                actual_sha = _sha256_file(fpath)
                if actual_sha != expected_sha:
                    mismatched.append(f"{rel} (expected {expected_sha[:12]}, got {actual_sha[:12]})")
        if mismatched:
            errors.append(f"SHA-256 mismatch detected: {mismatched[:5]}")
        if (
            not manifest_parse_errors
            and not missing_in_manifest
            and not missing_on_disk
            and not mismatched
            and listed_files
        ):
            checks["manifest_sha256"] = True

    # 3. Suite & environment verification
    spdx: str | None = None
    commercial_use: bool | None = None
    text_sha256: str | None = None
    attribution: str | None = None
    split_counts: dict[str, int] | None = None
    backed_task_count: int | None = None
    blind_count: int | None = None
    env_digest: str | None = None
    suite_digest: str | None = None
    bundle_offline_fixture_used: bool = False
    image_map_certified: bool = True

    suite_dir = root / "suite"
    env_release_path = root / "environment" / "release.json"
    env_release: dict[str, Any] = {}
    if env_release_path.is_file():
        try:
            env_release = json.loads(env_release_path.read_text(encoding="utf-8"))
            env_digest = str(env_release.get("digest") or "") or None
        except (OSError, ValueError) as exc:
            errors.append(f"invalid environment/release.json: {exc}")

    image_map_path = root / "environment" / "image_map.json"
    if image_map_path.is_file():
        try:
            raw_image_map = json.loads(image_map_path.read_text(encoding="utf-8"))
            loaded_images = load_image_map(raw_image_map)
            if (
                not isinstance(raw_image_map, Mapping)
                or raw_image_map.get("image_certified") is False
                or not loaded_images
            ):
                image_map_certified = False
            else:
                raw_imgs = raw_image_map.get("images") or {}
                if not all(
                    isinstance(v, Mapping) and str(v.get("certified_at") or "").strip()
                    for v in raw_imgs.values()
                ):
                    image_map_certified = False
        except (BenchError, ValueError, OSError) as exc:
            errors.append(f"invalid environment/image_map.json: {exc}")
            image_map_certified = False

    if suite_dir.is_dir() and (suite_dir / "suite.json").is_file():
        if is_corpus_bundle(suite_dir):
            try:
                suite, doc, blind = load_corpus_suite(suite_dir, verify_hosted_license=hosted)
                roster = CorpusRoster(doc.snapshot, doc.groups, blind_handles=blind)
                split_counts = _normalize_split_counts(roster.counts())
                backed_task_count = sum(split_counts.values())
                blind_count = len(blind)
                suite_digest = suite.digest
                spdx = suite.corpus.license.spdx
                commercial_use = suite.corpus.license.commercial_use
                text_sha256 = suite.corpus.license.text_sha256
                attribution = suite.corpus.license.attribution
                bundle_offline_fixture_used = bool(
                    (suite.metadata or {}).get("offline_fixture_used", False)
                )
                if env_digest and suite.environment.digest != env_digest:
                    errors.append(
                        f"environment digest mismatch: suite={suite.environment.digest} vs env={env_digest}"
                    )
                else:
                    checks["suite_integrity"] = True
            except (ReleaseError, BenchError, ValueError, OSError) as exc:
                errors.append(f"corpus suite verification failed: {exc}")
        else:
            try:
                raw_suite = json.loads((suite_dir / "suite.json").read_text(encoding="utf-8"))
                raw_blind = json.loads((suite_dir / "blind.json").read_text(encoding="utf-8"))
                if not isinstance(raw_suite, Mapping):
                    raise ValueError("suite.json must be a JSON object")
                if not isinstance(raw_blind, Mapping) or not isinstance(raw_blind.get("handles"), list):
                    raise ValueError("blind.json must contain a 'handles' list")
                lic_obj = raw_suite.get("license")
                if not isinstance(lic_obj, Mapping):
                    raise ValueError("suite.json missing license object")
                spdx = str(lic_obj.get("spdx") or "")
                commercial_use = bool(lic_obj.get("commercial_use"))
                text_sha256 = str(lic_obj.get("text_sha256") or "")
                attribution = str(lic_obj.get("attribution") or "")
                raw_splits = raw_suite.get("split_counts")
                if not isinstance(raw_splits, Mapping):
                    raise ValueError("suite.json missing split_counts object")
                split_counts = _normalize_split_counts(raw_splits)
                backed_task_count = int(raw_suite.get("backed_task_count", -1))
                blind_handles = [str(h) for h in raw_blind["handles"]]
                blind_count = len(blind_handles)
                suite_digest = str(raw_suite.get("digest") or "") or None
                suite_env_digest = str(raw_suite.get("environment_digest") or "")
                bundle_offline_fixture_used = bool(raw_suite.get("offline_fixture_used", False))
                if raw_suite.get("image_certified") is False:
                    image_map_certified = False

                suite_ok = True
                if env_digest and suite_env_digest != env_digest:
                    errors.append(
                        f"environment digest mismatch: suite={suite_env_digest} vs env={env_digest}"
                    )
                    suite_ok = False
                if sum(split_counts.values()) != backed_task_count:
                    errors.append(
                        f"backed_task_count ({backed_task_count}) != sum(split_counts) ({sum(split_counts.values())})"
                    )
                    suite_ok = False
                if int(raw_suite.get("blind_count", -1)) != blind_count:
                    errors.append(
                        f"suite blind_count ({raw_suite.get('blind_count')}) != len(blind.json handles) ({blind_count})"
                    )
                    suite_ok = False
                if suite_digest is None or not _DIGEST_RE.match(suite_digest):
                    errors.append(f"invalid suite digest: {suite_digest!r}")
                    suite_ok = False

                # Independent on-disk anchor: recompute suite/env digest AND recount tasks
                if "corpus_sha256" in raw_suite and (suite_dir / "corpus.json").is_file():
                    actual_corpus_sha = _sha256_file(suite_dir / "corpus.json")
                    if raw_suite["corpus_sha256"] != actual_corpus_sha:
                        errors.append(
                            f"suite corpus_sha256 mismatch: suite.json={raw_suite['corpus_sha256']} vs disk={actual_corpus_sha}"
                        )
                        suite_ok = False
                if "blind_sha256" in raw_suite and (suite_dir / "blind.json").is_file():
                    actual_blind_sha = _sha256_file(suite_dir / "blind.json")
                    if raw_suite["blind_sha256"] != actual_blind_sha:
                        errors.append(
                            f"suite blind_sha256 mismatch: suite.json={raw_suite['blind_sha256']} vs disk={actual_blind_sha}"
                        )
                        suite_ok = False

                env_tar = root / "shards" / "environment_release.tar.gz"
                suite_tar = root / "shards" / "suite_release.tar.gz"
                has_json_pack = (root / "shards" / "airops_day_pack.json").is_file() or (
                    root / "shards" / "portsim_barcelona_packs.json"
                ).is_file()

                if suite_tar.is_file() and env_tar.is_file():
                    actual_suite_tar_digest = "sha256:" + _sha256_file(suite_tar)
                    actual_env_tar_digest = "sha256:" + _sha256_file(env_tar)
                    if suite_digest != actual_suite_tar_digest:
                        errors.append(
                            f"suite digest mismatch against shards/suite_release.tar.gz: "
                            f"suite.json={suite_digest} vs archive={actual_suite_tar_digest}"
                        )
                        suite_ok = False
                    if env_digest and env_digest != actual_env_tar_digest:
                        errors.append(
                            f"environment digest mismatch against shards/environment_release.tar.gz: "
                            f"env={env_digest} vs archive={actual_env_tar_digest}"
                        )
                        suite_ok = False
                    observed_splits, observed_total = _recount_tar_runner_tasks(env_tar, suite_tar)
                    if has_json_pack:
                        json_splits, json_total = _recount_json_runner_tasks(root)
                        if json_total != observed_total or json_splits != observed_splits:
                            errors.append(
                                f"pack JSON / release tarball mismatch: json={json_total} ({json_splits}) "
                                f"vs tar={observed_total} ({observed_splits})"
                            )
                            suite_ok = False
                else:
                    suite_core_recomputed = {k: v for k, v in raw_suite.items() if k != "digest"}
                    expected_suite_digest = "sha256:" + _sha256_bytes(
                        json.dumps(
                            suite_core_recomputed, sort_keys=True, separators=(",", ":")
                        ).encode("utf-8")
                    )
                    if suite_digest != expected_suite_digest:
                        errors.append(
                            f"recomputed suite digest mismatch: suite.json={suite_digest} "
                            f"vs recomputed={expected_suite_digest}"
                        )
                        suite_ok = False
                    observed_splits, observed_total = _recount_json_runner_tasks(root)

                if observed_total != backed_task_count or observed_splits != split_counts:
                    errors.append(
                        f"independent task recount mismatch: on-disk={observed_total} ({observed_splits}) "
                        f"vs suite.json={backed_task_count} ({split_counts})"
                    )
                    suite_ok = False

                checks["suite_integrity"] = suite_ok
            except (ValueError, OSError, TypeError, tarfile.TarError) as exc:
                errors.append(f"bundle suite verification failed: {exc}")

    # 4. Blind-handle bounds
    if blind_count is not None and split_counts is not None:
        if blind_count > MAX_BLIND_TASKS:
            errors.append(f"blind_count ({blind_count}) exceeds MAX_BLIND_TASKS ({MAX_BLIND_TASKS})")
        elif split_counts.get("test", 0) > 0 and blind_count == 0:
            errors.append("bundle has test tasks but blind.json has 0 handles")
        else:
            checks["blind_handles"] = True

    # 5. License SPDX text hash, canonical registry match, + hosted compliance
    spec = BUNDLE_SPECS.get(name)
    if spdx is not None and text_sha256 is not None and commercial_use is not None:
        lic_ok = True
        if spdx not in SPDX_TEXTS:
            errors.append(f"license SPDX {spdx!r} is not in canonical corpora/licenses registry")
            lic_ok = False
        else:
            expected_spdx_sha = license_text_sha256(spdx)
            if text_sha256 != expected_spdx_sha:
                errors.append(
                    f"SPDX text SHA-256 mismatch for {spdx!r}: got {text_sha256!r}, expected {expected_spdx_sha!r}"
                )
                lic_ok = False
        try:
            validate_license(
                CorpusLicense(
                    spdx=spdx,
                    commercial_use=commercial_use,
                    text_sha256=text_sha256 if len(text_sha256) == 64 else ("0" * 64),
                    attribution=attribution or "attribution",
                ),
                hosted=hosted,
            )
        except (ReleaseError, ValueError) as exc:
            errors.append(f"hosted license gate failed: {exc}")
            lic_ok = False

        if spec is not None:
            if spdx != spec.spdx:
                errors.append(
                    f"license SPDX mismatch against canonical registry for {name!r}: "
                    f"got {spdx!r}, expected {spec.spdx!r}"
                )
                lic_ok = False
            if commercial_use != spec.commercial_use:
                errors.append(
                    f"commercial_use mismatch against canonical registry for {name!r}: "
                    f"got {commercial_use!r}, expected {spec.commercial_use!r}"
                )
                lic_ok = False
            if hosted and not spec.hosted_allowed:
                errors.append(
                    f"bundle {name!r} is declared BYO-only and cannot pass --hosted verification"
                )
                lic_ok = False
        checks["license_spdx"] = lic_ok

    # 6. Offline-fixture & image-certification gate for --hosted
    fixture_gate_ok = True
    catalog_offline_fixture = (
        bool(catalog_entry.get("offline_fixture_used", False))
        if catalog_entry is not None
        else False
    )
    effective_offline_fixture = bundle_offline_fixture_used or catalog_offline_fixture
    if hosted and not allow_offline_fixtures:
        if effective_offline_fixture:
            errors.append(
                f"offline_fixture_not_allowed_for_hosted: bundle {name!r} was sealed using "
                "offline synthetic fixtures; re-seal with real --raw-dir (or pass "
                "--allow-offline-fixtures for offline smoke tests only)"
            )
            fixture_gate_ok = False
        if (spec is not None and spec.image_backed) or image_map_path.is_file():
            if not image_map_path.is_file() or not image_map_certified:
                errors.append(
                    f"uncertified_image_map: image-backed bundle {name!r} lacks a certified "
                    "environment/image_map.json (re-seal with --image-manifest from template certification)"
                )
                fixture_gate_ok = False
        if name in ("portsim_barcelona", "airops_bts"):
            policy_path = root / "environment" / "policy.json"
            if policy_path.is_file():
                try:
                    pol = json.loads(policy_path.read_text(encoding="utf-8"))
                    if isinstance(pol, Mapping):
                        if pol.get("synthetic_fixture") is True:
                            errors.append(
                                f"synthetic_fixture_not_allowed_for_hosted: bundle {name!r} "
                                "contains synthetic fixture data"
                            )
                            fixture_gate_ok = False
                        if pol.get("all_references_solved") is not True:
                            errors.append(
                                f"unsolved_reference_optima_not_allowed_for_hosted: bundle {name!r} "
                                "requires solver-computed reference optima (bench-or extra)"
                            )
                            fixture_gate_ok = False
                except (OSError, ValueError):
                    pass
    checks["offline_fixture_gate"] = fixture_gate_ok

    # 7. Catalog manifest cross-check
    if catalog_entry is not None:
        cat_ok = True
        if backed_task_count != catalog_entry.get("backed_task_count"):
            errors.append(
                f"catalog backed_task_count mismatch: bundle={backed_task_count} "
                f"vs catalog={catalog_entry.get('backed_task_count')}"
            )
            cat_ok = False
        if split_counts != catalog_entry.get("split_counts"):
            errors.append(
                f"catalog split_counts mismatch: bundle={split_counts} "
                f"vs catalog={catalog_entry.get('split_counts')}"
            )
            cat_ok = False
        if spdx != catalog_entry.get("spdx"):
            errors.append(f"catalog spdx mismatch: bundle={spdx!r} vs catalog={catalog_entry.get('spdx')!r}")
            cat_ok = False
        if commercial_use != catalog_entry.get("commercial_use"):
            errors.append(
                f"catalog commercial_use mismatch: bundle={commercial_use} "
                f"vs catalog={catalog_entry.get('commercial_use')}"
            )
            cat_ok = False
        if text_sha256 != catalog_entry.get("license_text_sha256"):
            errors.append("catalog license_text_sha256 mismatch")
            cat_ok = False
        if env_digest != catalog_entry.get("environment_digest"):
            errors.append("catalog environment_digest mismatch")
            cat_ok = False
        if suite_digest != catalog_entry.get("suite_digest"):
            errors.append("catalog suite_digest mismatch")
            cat_ok = False
        if manifest_file_hash != catalog_entry.get("manifest_sha256"):
            errors.append(
                f"catalog manifest_sha256 mismatch: disk={manifest_file_hash} "
                f"vs catalog={catalog_entry.get('manifest_sha256')}"
            )
            cat_ok = False
        if (
            "offline_fixture_used" in catalog_entry
            and bool(catalog_entry.get("offline_fixture_used")) != bundle_offline_fixture_used
        ):
            errors.append(
                f"catalog offline_fixture_used mismatch: bundle={bundle_offline_fixture_used} "
                f"vs catalog={catalog_entry.get('offline_fixture_used')}"
            )
            cat_ok = False
        checks["catalog_match"] = cat_ok

    ok = all(checks.values()) and not errors
    return BundleVerificationResult(
        name=name,
        bundle_dir=str(root),
        ok=ok,
        hosted=hosted,
        checks=checks,
        errors=tuple(errors),
        spdx=spdx,
        commercial_use=commercial_use,
        backed_task_count=backed_task_count,
        split_counts=split_counts,
        blind_count=blind_count,
        manifest_sha256=manifest_file_hash,
        file_count=len(listed_files),
        offline_fixture_used=bundle_offline_fixture_used,
    )


def verify_all_bundles(
    dist_dir: str | Path,
    *,
    hosted: bool = True,
    write_report: bool = True,
    allow_offline_fixtures: bool = False,
) -> dict[str, Any]:
    """Verify every sealed bundle in ``dist_dir`` and write ``sealing_verification_report.json``."""
    root = Path(dist_dir).expanduser().resolve()
    global_errors: list[str] = []
    catalog_by_name: dict[str, dict[str, Any]] = {}
    byo_verified: list[str] = []

    if not root.is_dir():
        return {
            "schema_version": SEALING_REPORT_SCHEMA,
            "dist_dir": str(root),
            "hosted": hosted,
            "allow_offline_fixtures": allow_offline_fixtures,
            "ok": False,
            "checked_bundles": 0,
            "passed_bundles": [],
            "failed_bundles": [],
            "byo_only_verified": [],
            "global_errors": [f"dist directory does not exist: {root}"],
            "results": [],
            "verified_at": _utc_now_iso(),
            "alk_commit": _detect_alk_commit(),
        }

    catalog_path = root / "catalog_manifest.json"
    if not catalog_path.is_file():
        global_errors.append(f"catalog_manifest.json not found at {catalog_path}")
    else:
        raw_text = catalog_path.read_text(encoding="utf-8")
        if "12172041" in raw_text or "12,172,041" in raw_text:
            global_errors.append("prohibited inflated count 12,172,041 found in catalog_manifest.json")
        try:
            catalog = json.loads(raw_text)
        except ValueError as exc:
            global_errors.append(f"invalid catalog_manifest.json: {exc}")
            catalog = {}
        if catalog.get("schema_version") != CATALOG_MANIFEST_SCHEMA:
            global_errors.append(
                f"unexpected catalog schema_version {catalog.get('schema_version')!r}"
            )
        for entry in catalog.get("bundles") or ():
            if isinstance(entry, Mapping) and entry.get("name"):
                entry_dict = dict(entry)
                catalog_by_name[str(entry_dict["name"])] = entry_dict
        missing_catalog = sorted(set(ALL_BUNDLES) - set(catalog_by_name.keys()))
        if missing_catalog:
            global_errors.append(
                f"missing canonical bundle entries in catalog_manifest.json: {missing_catalog}"
            )

    # Check BYO-only exclusion invariant
    for byo_name in BYO_ONLY_BUNDLES:
        entry = catalog_by_name.get(byo_name)
        if entry is None:
            global_errors.append(f"BYO-only bundle {byo_name!r} missing from catalog_manifest.json")
            continue
        if entry.get("commercial_use") is not False or entry.get("hosted_allowed") is not False:
            global_errors.append(
                f"BYO-only bundle {byo_name!r} must have commercial_use=False and hosted_allowed=False"
            )
        if hosted and (root / byo_name).exists():
            global_errors.append(f"BYO-only bundle directory {byo_name!r} must not exist under hosted dist/")
        else:
            byo_verified.append(byo_name)

    # Verify every catalog entry marked sealed=True actually exists on disk
    for bname, entry in sorted(catalog_by_name.items()):
        if entry.get("sealed") is True and not (root / bname).is_dir():
            global_errors.append(f"sealed bundle directory missing on disk: {bname!r}")

    results: list[BundleVerificationResult] = []
    bundle_dirs = sorted(
        p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")
    )
    for bdir in bundle_dirs:
        cat_entry = catalog_by_name.get(bdir.name)
        if catalog_by_name and cat_entry is None:
            global_errors.append(f"unexpected uncatalogued directory under dist/: {bdir.name!r}")
        elif cat_entry is not None and cat_entry.get("sealed") is not True:
            global_errors.append(
                f"bundle directory {bdir.name!r} exists on disk but catalog_manifest.json marks sealed=False"
            )
        res = verify_sealed_bundle(
            bdir,
            hosted=hosted,
            catalog_entry=cat_entry,
            allow_offline_fixtures=allow_offline_fixtures,
        )
        results.append(res)

    passed = [r.name for r in results if r.ok]
    failed = [r.name for r in results if not r.ok]
    overall_ok = not global_errors and not failed and len(results) > 0

    report: dict[str, Any] = {
        "schema_version": SEALING_REPORT_SCHEMA,
        "dist_dir": str(root),
        "hosted": hosted,
        "allow_offline_fixtures": allow_offline_fixtures,
        "ok": overall_ok,
        "checked_bundles": len(results),
        "passed_bundles": passed,
        "failed_bundles": failed,
        "byo_only_verified": byo_verified,
        "global_errors": global_errors,
        "results": [r.to_dict() for r in results],
        "verified_at": _utc_now_iso(),
        "alk_commit": _detect_alk_commit(),
    }
    if write_report:
        _write_json(root / "sealing_verification_report.json", report)
    return report


__all__ = [
    "ALL_BUNDLES",
    "BUNDLE_ENV_SCHEMA",
    "BUNDLE_SPECS",
    "BUNDLE_SUITE_SCHEMA",
    "BYO_ONLY_BUNDLES",
    "CATALOG_MANIFEST_SCHEMA",
    "DEFAULT_GCS_BUCKET",
    "DEFAULT_GCS_PREFIX",
    "GCS_UPLOAD_MANIFEST_SCHEMA",
    "HOSTED_BUNDLES",
    "HOSTED_UPSTREAM_CEILING",
    "SEALERS",
    "SEALING_REPORT_SCHEMA",
    "BundleSpec",
    "BundleVerificationResult",
    "SealedBundleRecord",
    "build_catalog_entry",
    "get_bundle_spec",
    "seal_all_bundles",
    "seal_bundle",
    "verify_all_bundles",
    "verify_sealed_bundle",
    "write_catalog_manifest",
    "write_gcs_upload_manifest",
]
