"""Biochemistry / retrosynthesis oracle benchmark runner (``RetroSynthesisRunner``).

Implements ``BenchmarkRunnerProtocol`` for RetroEnv-style multi-step retrosynthesis
planning with:

- Hard runtime ``rdkit`` dependency (``bench-chem`` extra; ``require_rdkit_runtime=True``
  by default so ``RetroSynthesisRunner`` raises ``BenchError`` at construction when RDKit
  is absent, and the seal-time/test-only string-similarity fallback is unreachable on
  any graded path).
- Sealed serving-index ``rdkit_version`` pinning: if the serving RDKit version differs
  from the sealed ``rdkit_version``, the runner rebuilds its canonical indices rather
  than trusting a stale index.
- Dual reaction library split: ``library`` (all reactions, grader-only) vs.
  ``tool_library`` (``visible=True`` reactions only, exposed to agent tools).
- Explicit, fail-closed per-task train-reaction masking (S-12, fixing D2):
  ``masked_reaction_keys`` is computed from each task's ``reference_routes`` and
  sealed ONLY into the verifier suite archive; ``mask_policy="none"`` with
  non-empty ``reference_routes`` is refused at seal time.
- Precedent-index leakage masking by ``("molecule", "scaffold", "reaction", "patent")``
  and Tanimoto near-duplicate threshold (default 0.90).
- 9 tools (``full`` / ``unaided`` toolsets) where budget exhaustion never blocks
  the terminal ``emit_routes`` tool, and ``stock_retrieve`` subtracts
  ``constraints.excluded_stock`` while never placing stock into prompts.

Known Reward Exploit Advisory (Track A R-5 / RW-5):
    The published RetroEnv weighted reward is ported verbatim for benchmark
    comparability. FineEnvs ``RESEARCH.md`` documents that a stop-after-one-known-
    disconnection submission scores ~0.603 vs. ~0.88 for solving, and 26% of
    failures across 889 real submissions outscored the worst pass. Track A
    preserves the published formula and records this advisory inside
    ``world_state["episode"]["known_reward_exploit"]`` for the Rewards core.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import importlib
import json
import logging
import re
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .._errors import BenchError
from ..runner_protocol import (
    RUNNER_KIND_RETRO_SYNTHESIS,
    VERIFICATION_MODE_BUNDLED_SUITE,
    WORLD_RUNTIME_RETRO_SYNTHESIS,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    build_trusted_verdict,
    register_benchmark_runner,
)
from ..tau_world_sealing import (
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
    _write_reproducible_tar_gz,
    safe_task_slug,
)
from ..world_observation import WorldObservation

GRADER_KIND_RETRO_ROUTE = "retro_route_verifier"
RETRO_SERVING_INDEX_SCHEMA = "futureagi.retro-serving-index.v1"

logger = logging.getLogger(__name__)
_IN_GRADED_PATH: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_retro_in_graded_path", default=False
)


@contextlib.contextmanager
def _graded_path_guard() -> Iterator[None]:
    """Mark execution as inside a graded serving path where string-similarity fallbacks are forbidden."""
    token = _IN_GRADED_PATH.set(True)
    try:
        yield
    finally:
        _IN_GRADED_PATH.reset(token)

DEFAULT_MAX_TOOL_CALLS = 32
MAX_SEARCH_RESULTS = 20
NEAR_DUPLICATE_THRESHOLD = 0.90
MIN_TEMPLATE_COUNT = 5

RETRO_REWARD_WEIGHTS: Mapping[str, float] = {
    "parse": 0.02,
    "structure": 0.08,
    "steps": 0.35,
    "stock": 0.15,
    "constraints": 0.10,
    "efficiency": 0.10,
    "diversity": 0.05,
    "reference_similarity": 0.10,
    "reference_match": 0.05,
}
FALSE_STOCK_CAP = 0.40
OFF_TARGET_CAP = 0.10
PASS_REWARD_THRESHOLD = 0.70

KNOWN_REWARD_EXPLOIT_ADVISORY: Mapping[str, Any] = {
    "stop_early_score": 0.603,
    "solve_reference_score": 0.88,
    "failures_outscoring_worst_pass_fraction": 0.26,
    "note": (
        "Published RetroEnv reward allows a stop-after-one-known-disconnection "
        "submission to score ~0.603. Ported verbatim for comparability; handed "
        "to Rewards core (RW-5)."
    ),
}

_STEREO_RE = re.compile(r"@@?|[/\\]")


# --- RDKit Integration (Hard Runtime Dependency for Served Rewards) ------------------


def rdkit_available() -> bool:
    """Return True if ``rdkit`` (``bench-chem`` extra) is importable."""
    try:
        importlib.import_module("rdkit.Chem")
        return True
    except ImportError:
        return False


def rdkit_version() -> str | None:
    """Return the installed ``rdkit.__version__`` string, or ``None`` if RDKit is unavailable."""
    try:
        mod = importlib.import_module("rdkit")
        ver = getattr(mod, "__version__", None)
        return str(ver) if ver else None
    except ImportError:
        return None


def require_rdkit() -> Any:
    """Import ``rdkit.Chem`` or raise a clear ``BenchError``."""
    try:
        return importlib.import_module("rdkit.Chem")
    except ImportError as exc:
        raise BenchError(
            "rdkit is required for RetroSynthesisRunner chemistry operations; "
            "install the optional extra: pip install 'fi-agent-learning-kit[bench-chem]'"
        ) from exc


def canonical_smiles(smiles: str, *, use_rdkit: bool = False, strip_stereo: bool = False) -> str:
    """Canonicalize a SMILES string using RDKit (required on graded paths).

    The ``use_rdkit=False`` regex fallback is reserved for seal-time and unit-test
    callers only and raises ``BenchError`` if reached from any graded path.
    """
    cleaned = str(smiles or "").strip()
    if not cleaned:
        return ""
    in_graded = _IN_GRADED_PATH.get()
    if use_rdkit or in_graded:
        chem = require_rdkit()
        mol = chem.MolFromSmiles(cleaned)
        if mol is None:
            return ""
        return str(chem.MolToSmiles(mol, isomericSmiles=not strip_stereo, canonical=True))
    if rdkit_available():
        chem = importlib.import_module("rdkit.Chem")
        mol = chem.MolFromSmiles(cleaned)
        if mol is not None:
            return str(chem.MolToSmiles(mol, isomericSmiles=not strip_stereo, canonical=True))
    # shortcut: string-similarity fallback, seal-time and tests only, never a served reward
    if _IN_GRADED_PATH.get():
        raise BenchError(
            "retro_smiles_fallback_forbidden_on_graded_path: "
            "regex SMILES fallback is unreachable on graded paths; install bench-chem (rdkit)"
        )
    return _STEREO_RE.sub("", cleaned) if strip_stereo else cleaned


def free_key(product: str, reactants: Sequence[str], *, use_rdkit: bool = False) -> str:
    """Stereo-free canonical reaction key ``<product><<r1>.<r2>`` used for train-reaction masking."""
    prod = canonical_smiles(product, use_rdkit=use_rdkit, strip_stereo=True)
    react_parts = sorted(
        r for r in (canonical_smiles(x, use_rdkit=use_rdkit, strip_stereo=True) for x in reactants) if r
    )
    return f"{prod}<<{'.'.join(react_parts)}"


def _char_ngrams(text: str, n: int = 3) -> set[str]:
    padded = f"^{text}$"
    if len(padded) <= n:
        return {padded}
    return {padded[i : i + n] for i in range(len(padded) - n + 1)}


def _trigram_similarity(smiles_a: str, smiles_b: str) -> float:
    # shortcut: string-similarity fallback, seal-time and tests only, never a served reward
    if _IN_GRADED_PATH.get():
        raise BenchError(
            "retro_trigram_fallback_forbidden_on_graded_path: "
            "string-similarity fallback is unreachable on graded paths; install bench-chem (rdkit)"
        )
    ga = _char_ngrams(smiles_a)
    gb = _char_ngrams(smiles_b)
    union = ga | gb
    return float(len(ga & gb) / len(union)) if union else 0.0


def _morgan_fingerprint(mol: Any) -> Any:
    try:
        fp_gen = importlib.import_module("rdkit.Chem.rdFingerprintGenerator")
        gen = fp_gen.GetMorganGenerator(radius=2, fpSize=1024)
        return gen.GetFingerprint(mol)
    except (ImportError, AttributeError):
        all_chem = importlib.import_module("rdkit.Chem.AllChem")
        return all_chem.GetMorganFingerprintAsBitVect(mol, 2, nBits=1024)


def tanimoto_similarity(smiles_a: str, smiles_b: str, *, use_rdkit: bool = False) -> float:
    """Compute Morgan-fingerprint Tanimoto similarity (RDKit required on graded paths).

    The ``use_rdkit=False`` trigram fallback is reserved for seal-time and unit-test
    callers only and raises ``BenchError`` if reached from any graded path.
    """
    a = str(smiles_a or "").strip()
    b = str(smiles_b or "").strip()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    must_use_rdkit = bool(use_rdkit or _IN_GRADED_PATH.get())
    if must_use_rdkit or rdkit_available():
        try:
            chem = require_rdkit()
            data_structs = importlib.import_module("rdkit.DataStructs")
            ma = chem.MolFromSmiles(a)
            mb = chem.MolFromSmiles(b)
            if ma is None or mb is None:
                if must_use_rdkit:
                    return 0.0
            else:
                fa = _morgan_fingerprint(ma)
                fb = _morgan_fingerprint(mb)
                return float(data_structs.TanimotoSimilarity(fa, fb))
        except Exception:
            if must_use_rdkit:
                raise
    # shortcut: string-similarity fallback, seal-time and tests only, never a served reward
    return _trigram_similarity(a, b)


# --- Reaction Library & Data Models --------------------------------------------------


@dataclass(frozen=True)
class ReactionRecord:
    product: str
    reactants: tuple[str, ...]
    template: str = ""
    reaction_class: str = "general"
    conditions: str = ""
    patent_id: str = ""
    scaffold_group_key: str = ""
    literature_ref: str = ""
    visible: bool = True
    template_count: int = MIN_TEMPLATE_COUNT

    @property
    def key(self) -> str:
        return free_key(self.product, self.reactants)

    def canonical_key(self, *, use_rdkit: bool = False) -> str:
        return free_key(self.product, self.reactants, use_rdkit=use_rdkit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "product": self.product,
            "reactants": list(self.reactants),
            "template": self.template,
            "reaction_class": self.reaction_class,
            "conditions": self.conditions,
            "patent_id": self.patent_id,
            "scaffold_group_key": self.scaffold_group_key,
            "literature_ref": self.literature_ref,
            "visible": bool(self.visible),
            "template_count": int(self.template_count),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReactionRecord:
        return cls(
            product=str(data.get("product") or ""),
            reactants=tuple(str(r) for r in (data.get("reactants") or ())),
            template=str(data.get("template") or ""),
            reaction_class=str(data.get("reaction_class") or "general"),
            conditions=str(data.get("conditions") or ""),
            patent_id=str(data.get("patent_id") or ""),
            scaffold_group_key=str(data.get("scaffold_group_key") or ""),
            literature_ref=str(data.get("literature_ref") or ""),
            visible=bool(data.get("visible", True)),
            template_count=int(data.get("template_count", MIN_TEMPLATE_COUNT)),
        )


class ReactionLibrary:
    """Frozen reaction library supporting separate grader (all) and tool (visible-only) views."""

    def __init__(
        self,
        records: Sequence[ReactionRecord],
        *,
        visible_only: bool = False,
        min_template_count: int = MIN_TEMPLATE_COUNT,
        use_rdkit: bool = False,
        precomputed_keys: Sequence[str] | None = None,
    ) -> None:
        self._min_template_count = int(min_template_count)
        self._use_rdkit = bool(use_rdkit)
        self._records: tuple[ReactionRecord, ...] = tuple(
            r for r in records if (not visible_only or r.visible)
        )
        self._by_key: dict[str, list[ReactionRecord]] = {}
        self._record_keys: tuple[str, ...] = ()
        if precomputed_keys is not None and len(precomputed_keys) == len(self._records):
            keys: list[str] = []
            for rec, rk in zip(self._records, precomputed_keys, strict=True):
                s_rk = str(rk)
                keys.append(s_rk)
                self._by_key.setdefault(s_rk, []).append(rec)
            self._record_keys = tuple(keys)
        else:
            self.rebuild_index(use_rdkit=self._use_rdkit)

    def rebuild_index(self, *, use_rdkit: bool | None = None) -> None:
        """Recompute canonical reaction keys and lookup index using the active chemistry runtime."""
        if use_rdkit is not None:
            self._use_rdkit = bool(use_rdkit)
        self._by_key = {}
        keys: list[str] = []
        for rec in self._records:
            rk = rec.canonical_key(use_rdkit=self._use_rdkit)
            keys.append(rk)
            self._by_key.setdefault(rk, []).append(rec)
        self._record_keys = tuple(keys)

    @property
    def records(self) -> tuple[ReactionRecord, ...]:
        return self._records

    @property
    def record_keys(self) -> tuple[str, ...]:
        return self._record_keys

    def support(
        self,
        product: str,
        reactants: Sequence[str],
        *,
        exclude: frozenset[str] = frozenset(),
        use_rdkit: bool | None = None,
    ) -> dict[str, Any]:
        rk = free_key(
            product,
            reactants,
            use_rdkit=self._use_rdkit if use_rdkit is None else bool(use_rdkit),
        )
        if rk in exclude:
            return {"supported": False, "count": 0, "reason": "no_matching_precedent"}
        matches = [
            r for r in self._by_key.get(rk, ()) if r.template_count >= self._min_template_count
        ]
        if not matches:
            return {"supported": False, "count": 0, "reason": "no_matching_precedent"}
        return {
            "supported": True,
            "count": len(matches),
            "reaction_class": matches[0].reaction_class,
            "template": matches[0].template,
        }

    def search(
        self,
        query_smiles: str,
        *,
        exclude_keys: frozenset[str] = frozenset(),
        leakage_keys: frozenset[tuple[str, str]] = frozenset(),
        near_duplicate_smiles: Sequence[str] = (),
        near_duplicate_threshold: float = NEAR_DUPLICATE_THRESHOLD,
        limit: int = MAX_SEARCH_RESULTS,
        use_rdkit: bool | None = None,
    ) -> list[dict[str, Any]]:
        use_rk = self._use_rdkit if use_rdkit is None else bool(use_rdkit)
        capped = max(1, min(int(limit), MAX_SEARCH_RESULTS))
        scored: list[tuple[float, ReactionRecord]] = []
        for rec, rk in zip(self._records, self._record_keys, strict=True):
            if rk in exclude_keys:
                continue
            if ("reaction", rk) in leakage_keys:
                continue
            if ("molecule", canonical_smiles(rec.product, use_rdkit=use_rk, strip_stereo=True)) in leakage_keys:
                continue
            if rec.scaffold_group_key and ("scaffold", rec.scaffold_group_key) in leakage_keys:
                continue
            if rec.patent_id and ("patent", rec.patent_id) in leakage_keys:
                continue
            if any(
                tanimoto_similarity(rec.product, banned, use_rdkit=use_rk) >= near_duplicate_threshold
                for banned in near_duplicate_smiles
            ):
                continue
            sim = tanimoto_similarity(query_smiles, rec.product, use_rdkit=use_rk)
            scored.append((sim, rec))
        scored.sort(key=lambda item: (-item[0], item[1].product))
        return [
            {
                "product": rec.product,
                "reactants": list(rec.reactants),
                "reaction_class": rec.reaction_class,
                "conditions": rec.conditions,
                "literature_ref": rec.literature_ref,
                "similarity": round(sim, 4),
            }
            for sim, rec in scored[:capped]
        ]


@dataclass(frozen=True)
class _RetroTaskDefinition:
    task_id: str
    target_smiles: str
    split: str = "test"
    constraints: dict[str, Any] = field(default_factory=dict)
    # Held-out (suite_files ONLY — never in env_files or agent prompt)
    reference_routes: tuple[dict[str, Any], ...] = ()
    masked_reaction_keys: tuple[str, ...] = ()
    mask_policy: Literal["explicit", "none"] = "explicit"
    leakage_keys: tuple[tuple[str, str], ...] = ()
    near_duplicate_smiles: tuple[str, ...] = ()
    known_failure: bool = False
    expected_verdict: str = "pass"
    metadata: dict[str, Any] = field(default_factory=dict)

    def resolved_masked_keys(self, *, use_rdkit: bool = False) -> tuple[str, ...]:
        keys = set(self.masked_reaction_keys)
        for route in self.reference_routes:
            for step in route.get("steps") or ():
                prod = str(step.get("product") or "")
                reacts = [str(r) for r in (step.get("reactants") or ())]
                if prod and reacts:
                    keys.add(free_key(prod, reacts, use_rdkit=use_rdkit))
        return tuple(sorted(keys))

    def to_agent_visible_dict(self, benchmark_id: str) -> dict[str, Any]:
        excluded = list(self.constraints.get("excluded_stock") or ())
        max_depth = self.constraints.get("max_depth")
        constraint_lines: list[str] = []
        if excluded:
            constraint_lines.append(f"Excluded starting materials: {', '.join(excluded)}")
        if max_depth is not None:
            constraint_lines.append(f"Maximum synthesis depth: {max_depth}")
        constraint_text = "\n".join(constraint_lines) if constraint_lines else "None"
        prompt = (
            f"Design one or more valid retrosynthetic routes to target molecule:\n"
            f"Target SMILES: {self.target_smiles}\n"
            f"Constraints: {constraint_text}\n"
            "Use the chemistry tools to inspect molecules, retrieve purchasable stock "
            "(stock is never listed in the prompt), and validate disconnections, then call "
            "emit_routes with your final route proposals."
        )
        return {
            "task_id": self.task_id,
            "benchmark_id": benchmark_id,
            "split": self.split,
            "domain": "retrosynthesis",
            "prompt": prompt,
            "target_smiles": self.target_smiles,
            "constraints": copy.deepcopy(dict(self.constraints)),
            "metadata": copy.deepcopy(dict(self.metadata)),
        }

    def to_verifier_dict(self, *, use_rdkit: bool = False) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "target_smiles": self.target_smiles,
            "constraints": copy.deepcopy(dict(self.constraints)),
            "reference_routes": [copy.deepcopy(r) for r in self.reference_routes],
            "masked_reaction_keys": list(self.resolved_masked_keys(use_rdkit=use_rdkit)),
            "mask_policy": self.mask_policy,
            "leakage_keys": [list(pair) for pair in self.leakage_keys],
            "near_duplicate_smiles": list(self.near_duplicate_smiles),
            "known_failure": bool(self.known_failure),
            "expected_verdict": self.expected_verdict,
        }


# --- Bundled Reference Suite (Offline Protocol Conformance & Unit Tests) -------------


def _bundled_retro_suite() -> tuple[list[ReactionRecord], list[str], list[_RetroTaskDefinition]]:
    reactions = [
        ReactionRecord(
            product="CC(=O)Oc1ccccc1C(=O)O",  # Aspirin
            reactants=("O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"),
            template="esterification_anhydride",
            reaction_class="acylation",
            conditions="H3PO4 cat., 85 C, 15 min",
            patent_id="US-BUNDLED-001",
            scaffold_group_key="salicylate",
            literature_ref="Organic Syntheses Vol. 1",
            visible=True,
        ),
        ReactionRecord(
            product="CC(=O)Oc1ccccc1C(=O)O",  # Alternate visible route
            reactants=("O=C(O)c1ccccc1O", "CC(=O)Cl"),
            template="esterification_acyl_chloride",
            reaction_class="acylation",
            conditions="Et3N, DCM, 0 C",
            patent_id="US-BUNDLED-002",
            scaffold_group_key="salicylate_alt",
            literature_ref="J. Org. Chem. 1995",
            visible=True,
        ),
        ReactionRecord(
            product="CC(=O)Nc1ccc(O)cc1",  # Acetaminophen
            reactants=("Nc1ccc(O)cc1", "CC(=O)OC(=O)C"),
            template="amide_acylation",
            reaction_class="amidation",
            conditions="H2O, 50 C",
            patent_id="US-BUNDLED-003",
            scaffold_group_key="aminophenol",
            literature_ref="J. Med. Chem. 1988",
            visible=True,
        ),
        ReactionRecord(
            product="CC(=O)Nc1ccc(O)cc1",  # Hidden grader-only route (visible=False)
            reactants=("Nc1ccc(O)cc1", "CC(=O)O"),
            template="direct_amidation_hidden",
            reaction_class="amidation",
            conditions="EDCI, HOBt, DMF",
            patent_id="US-HIDDEN-004",
            scaffold_group_key="aminophenol_hidden",
            literature_ref="Hidden Benchmark Set",
            visible=False,
        ),
    ]
    stock = [
        "O=C(O)c1ccccc1O",
        "CC(=O)OC(=O)C",
        "CC(=O)Cl",
        "Nc1ccc(O)cc1",
        "CC(=O)O",
        "CCO",
        "c1ccccc1",
    ]
    tasks = [
        _RetroTaskDefinition(
            task_id="retro-aspirin-1",
            target_smiles="CC(=O)Oc1ccccc1C(=O)O",
            split="test",
            constraints={"max_depth": 3, "excluded_stock": ["CC(=O)Cl"]},
            reference_routes=(
                {
                    "steps": [
                        {
                            "product": "CC(=O)Oc1ccccc1C(=O)O",
                            "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                        }
                    ]
                },
            ),
            mask_policy="explicit",
            leakage_keys=(("patent", "US-BUNDLED-001"),),
            known_failure=False,
            expected_verdict="pass",
        ),
        _RetroTaskDefinition(
            task_id="retro-acetaminophen-2",
            target_smiles="CC(=O)Nc1ccc(O)cc1",
            split="test",
            constraints={"max_depth": 3},
            reference_routes=(
                {
                    "steps": [
                        {
                            "product": "CC(=O)Nc1ccc(O)cc1",
                            "reactants": ["Nc1ccc(O)cc1", "CC(=O)OC(=O)C"],
                        }
                    ]
                },
            ),
            mask_policy="explicit",
            known_failure=False,
            expected_verdict="pass",
        ),
        _RetroTaskDefinition(
            task_id="retro-kf",
            target_smiles="CC(=O)Oc1ccccc1C(=O)O",
            split="test",
            constraints={"max_depth": 2},
            reference_routes=(
                {
                    "steps": [
                        {
                            "product": "CC(=O)Oc1ccccc1C(=O)O",
                            "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                        }
                    ]
                },
            ),
            mask_policy="explicit",
            known_failure=True,
            expected_verdict="fail",
        ),
    ]
    return reactions, stock, tasks


# --- OpenAI Tool Schemas (9 Tools; full vs unaided) ----------------------------------


def _retro_tools_schema(*, toolset: str = "full") -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "inspect_molecule",
                "description": "Inspect canonical SMILES and basic molecular properties.",
                "parameters": {
                    "type": "object",
                    "properties": {"smiles": {"type": "string"}},
                    "required": ["smiles"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "pubchem_lookup",
                "description": "Look up public chemical metadata for a SMILES string.",
                "parameters": {
                    "type": "object",
                    "properties": {"smiles": {"type": "string"}},
                    "required": ["smiles"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "stock_retrieve",
                "description": "Search purchasable stock building blocks (max 20 results; excluded_stock subtracted).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "reaction_precedent_search",
                "description": "Search reaction precedents in the visible reaction library.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "product_smiles": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["product_smiles"],
                },
            },
        },
    ]
    if toolset != "unaided":
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "validate_disconnection",
                    "description": "Check whether a single retrosynthetic disconnection is supported in the visible library.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "product": {"type": "string"},
                            "reactants": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["product", "reactants"],
                    },
                },
            }
        )
    tools.extend(
        [
            {
                "type": "function",
                "function": {
                    "name": "reaction_class_lookup",
                    "description": "Look up reaction class information for a class name or product SMILES.",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "reaction_conditions_search",
                    "description": "Search reaction conditions from the visible precedent index.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "product_smiles": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["product_smiles"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_literature",
                    "description": "Search reaction literature entries from the visible precedent index.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "emit_routes",
                    "description": "Submit final retrosynthesis routes and terminate the episode.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "routes": {
                                "type": "array",
                                "items": {"type": "object"},
                            }
                        },
                        "required": ["routes"],
                    },
                },
            },
        ]
    )
    return tools


# --- Route Scorer (Published Weights + Caps) -----------------------------------------


def _score_retro_routes(
    routes: Sequence[Mapping[str, Any]],
    *,
    target_smiles: str,
    stock_set: frozenset[str],
    constraints: Mapping[str, Any],
    grader_library: ReactionLibrary,
    reference_routes: Sequence[Mapping[str, Any]],
) -> tuple[float, dict[str, Any]]:
    """Score submitted routes using the published RetroEnv weighted reward + caps.

    Runs strictly inside ``_graded_path_guard()`` so RDKit is enforced and the
    seal-time/test-only string-similarity fallback is unreachable on graded paths.
    """
    with _graded_path_guard():
        require_rdkit()
        return _score_retro_routes_guarded(
            routes,
            target_smiles=target_smiles,
            stock_set=stock_set,
            constraints=constraints,
            grader_library=grader_library,
            reference_routes=reference_routes,
        )


def _score_retro_routes_guarded(
    routes: Sequence[Mapping[str, Any]],
    *,
    target_smiles: str,
    stock_set: frozenset[str],
    constraints: Mapping[str, Any],
    grader_library: ReactionLibrary,
    reference_routes: Sequence[Mapping[str, Any]],
) -> tuple[float, dict[str, Any]]:
    target_canon = canonical_smiles(target_smiles, use_rdkit=True, strip_stereo=True)
    excluded = {
        canonical_smiles(s, use_rdkit=True, strip_stereo=True)
        for s in (constraints.get("excluded_stock") or ())
        if str(s).strip()
    }
    effective_stock = stock_set - excluded
    max_depth = constraints.get("max_depth")

    ref_step_keys: list[set[str]] = []
    min_known_depth: int | None = None
    for ref in reference_routes:
        rsteps = ref.get("steps") or ()
        if rsteps:
            min_known_depth = (
                len(rsteps)
                if min_known_depth is None
                else min(min_known_depth, len(rsteps))
            )
            keys = {
                free_key(
                    str(s.get("product") or ""),
                    [str(r) for r in (s.get("reactants") or ())],
                    use_rdkit=True,
                )
                for s in rsteps
                if s.get("product") and s.get("reactants")
            }
            ref_step_keys.append(keys)

    if not routes:
        metrics = {
            "route_count": 0,
            "valid_routes": 0,
            "distinct_valid_first_cuts": 0,
            "step_validity": 0.0,
            "stock_precision": 0.0,
            "constraint_compliance": 0.0,
            "min_known_depth": min_known_depth,
            "best_valid_depth": None,
            "reference_similarity": 0.0,
            "reference_match": 0.0,
            "routes": [],
            "known_reward_exploit": dict(KNOWN_REWARD_EXPLOIT_ADVISORY),
        }
        return 0.0, metrics

    parse_score = 1.0
    best_structure = 0.0
    best_step_validity = 0.0
    best_stock = 0.0
    best_constraints = 0.0
    best_ref_sim = 0.0
    best_ref_match = 0.0
    valid_routes = 0
    best_valid_depth: int | None = None
    first_cuts: set[str] = set()
    any_on_target = False
    any_false_stock = False
    route_summaries: list[dict[str, Any]] = []

    for route in routes:
        steps = route.get("steps") if isinstance(route, Mapping) else None
        if not isinstance(steps, list) or not steps:
            route_summaries.append({"valid": False, "reason": "empty_steps"})
            continue

        root_prod = canonical_smiles(str(steps[0].get("product") or ""), use_rdkit=True, strip_stereo=True)
        on_target = bool(root_prod and root_prod == target_canon)
        if on_target:
            any_on_target = True

        produced: set[str] = set()
        all_reactants: list[str] = []
        supported_steps = 0
        route_keys: set[str] = set()
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            prod = canonical_smiles(str(step.get("product") or ""), use_rdkit=True, strip_stereo=True)
            raw_reacts = [str(r) for r in (step.get("reactants") or ()) if str(r).strip()]
            reacts = [
                canonical_smiles(r, use_rdkit=True, strip_stereo=True)
                for r in raw_reacts
            ]
            if not prod or not raw_reacts:
                continue
            produced.add(prod)
            all_reactants.extend(reacts)
            if any(not r for r in reacts):
                # Invalid SMILES in reactants cannot match a valid library reaction or stock leaf.
                continue
            rk = free_key(prod, reacts, use_rdkit=True)
            route_keys.add(rk)
            sup = grader_library.support(prod, reacts, use_rdkit=True)
            if sup.get("supported"):
                supported_steps += 1

        step_validity = supported_steps / len(steps) if steps else 0.0
        leaves = [r for r in all_reactants if r not in produced]
        if leaves:
            in_stock_count = sum(1 for lf in leaves if lf in effective_stock)
            stock_prec = in_stock_count / len(leaves)
            if in_stock_count < len(leaves):
                any_false_stock = True
        else:
            stock_prec = 0.0
            any_false_stock = True

        excluded_used = any(r in excluded for r in all_reactants)
        depth_ok = max_depth is None or len(steps) <= int(max_depth)
        constraints_ok = 1.0 if (not excluded_used and depth_ok) else 0.0
        structure_ok = 1.0 if (on_target and len(steps) > 0) else 0.0

        ref_sim = 0.0
        ref_match = 0.0
        for rk_set in ref_step_keys:
            if rk_set and route_keys:
                jacc = len(rk_set & route_keys) / len(rk_set | route_keys)
                ref_sim = max(ref_sim, jacc)
                if rk_set == route_keys:
                    ref_match = 1.0

        is_valid = on_target and step_validity >= 1.0 - 1e-9 and stock_prec >= 1.0 - 1e-9 and constraints_ok >= 1.0
        if is_valid:
            valid_routes += 1
            first_step = steps[0]
            first_cuts.add(
                free_key(
                    str(first_step.get("product") or ""),
                    [str(r) for r in (first_step.get("reactants") or ())],
                )
            )
            best_valid_depth = (
                len(steps) if best_valid_depth is None else min(best_valid_depth, len(steps))
            )

        best_structure = max(best_structure, structure_ok)
        best_step_validity = max(best_step_validity, step_validity)
        best_stock = max(best_stock, stock_prec)
        best_constraints = max(best_constraints, constraints_ok)
        best_ref_sim = max(best_ref_sim, ref_sim)
        best_ref_match = max(best_ref_match, ref_match)
        route_summaries.append(
            {
                "valid": is_valid,
                "on_target": on_target,
                "depth": len(steps),
                "step_validity": round(step_validity, 4),
                "stock_precision": round(stock_prec, 4),
                "constraints_ok": bool(constraints_ok),
            }
        )

    if best_valid_depth is not None and min_known_depth is not None and best_valid_depth > 0:
        efficiency = min(1.0, float(min_known_depth) / float(best_valid_depth))
    elif best_valid_depth is not None:
        efficiency = 1.0
    else:
        efficiency = 0.0

    diversity = min(1.0, len(first_cuts) / 2.0) if first_cuts else 0.0

    components = {
        "parse": parse_score,
        "structure": best_structure,
        "steps": best_step_validity,
        "stock": best_stock,
        "constraints": best_constraints,
        "efficiency": efficiency,
        "diversity": diversity,
        "reference_similarity": best_ref_sim,
        "reference_match": best_ref_match,
    }
    raw_reward = sum(RETRO_REWARD_WEIGHTS[k] * components[k] for k in RETRO_REWARD_WEIGHTS)
    capped_reward = raw_reward
    if not any_on_target:
        capped_reward = min(capped_reward, OFF_TARGET_CAP)
    elif any_false_stock and valid_routes == 0:
        capped_reward = min(capped_reward, FALSE_STOCK_CAP)
    capped_reward = round(max(0.0, min(1.0, capped_reward)), 6)

    metrics = {
        "route_count": len(routes),
        "valid_routes": valid_routes,
        "distinct_valid_first_cuts": len(first_cuts),
        "step_validity": round(best_step_validity, 4),
        "stock_precision": round(best_stock, 4),
        "constraint_compliance": round(best_constraints, 4),
        "min_known_depth": min_known_depth,
        "best_valid_depth": best_valid_depth,
        "reference_similarity": round(best_ref_sim, 4),
        "reference_match": round(best_ref_match, 4),
        "components": components,
        "routes": route_summaries,
        "known_reward_exploit": dict(KNOWN_REWARD_EXPLOIT_ADVISORY),
    }
    return capped_reward, metrics


# --- Episode & Runner ----------------------------------------------------------------


class RetroSynthesisEpisode:
    """Stateful single-task retrosynthesis episode."""

    def __init__(self, runner: RetroSynthesisRunner, task: BenchmarkTaskSpec) -> None:
        self._runner = runner
        self.task = task
        self._closed = False
        self._reset_payload = runner._reset_for_episode(task.task_id)

    def get_prompt(self) -> str:
        return str(self._reset_payload.get("prompt") or "")

    def list_tools(self) -> list[dict[str, Any]]:
        return self._runner.list_tools(self.task)

    def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        return self._runner._call_tool_step(name, arguments or {})

    def grade(self) -> dict[str, Any]:
        return self._runner.grade_trial(
            self._runner.finalize(), task_id=self.task.task_id
        )

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._runner._release_episode()


class RetroSynthesisRunner:
    """RetroEnv retrosynthesis benchmark runner implementing ``BenchmarkRunnerProtocol``."""

    runner_kind: str = RUNNER_KIND_RETRO_SYNTHESIS
    world_runtime: str = WORLD_RUNTIME_RETRO_SYNTHESIS

    def __init__(
        self,
        benchmark_id: str = "retro-env",
        *,
        upstream_revision: str = "bundled-v1",
        toolset: Literal["full", "unaided"] = "full",
        max_turns: int | None = None,
        max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
        near_duplicate_threshold: float = NEAR_DUPLICATE_THRESHOLD,
        require_rdkit_runtime: bool = True,
        reactions: Sequence[ReactionRecord] | None = None,
        stock: Sequence[str] | None = None,
        _tasks: Sequence[_RetroTaskDefinition] | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str = "bundled_reference_suite",
        _verification_mode: str = VERIFICATION_MODE_BUNDLED_SUITE,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
        _sealed_rdkit_version: str | None = None,
        _index_rebuilt: bool = False,
        _index_rebuild_reason: str | None = None,
        _precomputed_visible_keys: Sequence[str] | None = None,
        _precomputed_stock: Sequence[str] | None = None,
    ) -> None:
        if require_rdkit_runtime:
            require_rdkit()
        self._require_rdkit = bool(require_rdkit_runtime)
        self.runtime_rdkit_version: str | None = rdkit_version()
        self.sealed_rdkit_version: str | None = (
            _sealed_rdkit_version if _sealed_rdkit_version is not None else self.runtime_rdkit_version
        )
        self.index_rebuilt: bool = bool(_index_rebuilt)
        self.index_rebuild_reason: str | None = _index_rebuild_reason
        self.benchmark_id = str(benchmark_id)
        self.domain = "retrosynthesis"
        self.grader_kind = GRADER_KIND_RETRO_ROUTE
        self.upstream_revision = str(upstream_revision)
        self.source_mode = str(_source_mode)
        self.verification_mode = str(_verification_mode)
        self._toolset = toolset
        self._max_tool_calls = max(1, int(max_tool_calls))
        self._max_turns = int(max_turns) if max_turns is not None else self._max_tool_calls
        self._near_duplicate_threshold = float(near_duplicate_threshold)
        self._temp_dir = _temp_dir

        if reactions is None or stock is None or (_tasks is None and _agent_tasks is None):
            default_rxns, default_stock, default_tasks = _bundled_retro_suite()
            rxn_list = list(reactions) if reactions is not None else default_rxns
            stock_list = list(stock) if stock is not None else default_stock
            task_defs = list(_tasks) if _tasks is not None else default_tasks
        else:
            rxn_list = list(reactions)
            stock_list = list(stock)
            task_defs = list(_tasks) if _tasks is not None else []

        self._raw_stock: tuple[str, ...] = tuple(str(s) for s in stock_list if str(s).strip())
        self._reactions: tuple[ReactionRecord, ...] = tuple(rxn_list)
        self._library = ReactionLibrary(
            self._reactions, visible_only=False, use_rdkit=self._require_rdkit
        )
        self._tool_library = ReactionLibrary(
            self._reactions,
            visible_only=True,
            use_rdkit=self._require_rdkit,
            precomputed_keys=_precomputed_visible_keys,
        )
        if _precomputed_stock is not None:
            self._stock_set: frozenset[str] = frozenset(
                str(s) for s in _precomputed_stock if str(s).strip()
            )
        else:
            self._stock_set = frozenset(
                c
                for c in (
                    canonical_smiles(s, use_rdkit=self._require_rdkit, strip_stereo=True)
                    for s in self._raw_stock
                )
                if c
            )

        self._agent_tasks: dict[str, dict[str, Any]] = {}
        self._world_inits: dict[str, dict[str, Any]] = {}
        self._verifier_tasks: dict[str, dict[str, Any]] = {}

        if _agent_tasks is not None:
            for k, v in _agent_tasks.items():
                self._agent_tasks[str(k)] = copy.deepcopy(dict(v))
            for k, v in (_world_inits or {}).items():
                if isinstance(v, Mapping):
                    self._world_inits[str(k)] = copy.deepcopy(dict(v))
            for k, v in (_verifier_tasks or {}).items():
                self._verifier_tasks[str(k)] = copy.deepcopy(dict(v))
        else:
            for td in task_defs:
                self._agent_tasks[td.task_id] = td.to_agent_visible_dict(self.benchmark_id)
                self._world_inits[td.task_id] = {
                    "target_smiles": td.target_smiles,
                    "constraints": copy.deepcopy(dict(td.constraints)),
                }
                self._verifier_tasks[td.task_id] = td.to_verifier_dict(
                    use_rdkit=self._require_rdkit
                )

        self.source_digest = self._compute_digest()
        self.fixture_digest = self.source_digest

        # Episode state
        self._episode_active = False
        self._current_task_id: str | None = None
        self._turns_used = 0
        self._tool_calls_used = 0
        self._emitted_routes: list[dict[str, Any]] | None = None
        self._terminated = False
        self._active_masked_keys: frozenset[str] = frozenset()
        self._active_leakage_keys: frozenset[tuple[str, str]] = frozenset()
        self._active_near_dup_smiles: tuple[str, ...] = ()

    def _compute_digest(self) -> str:
        raw = json.dumps(
            {
                "benchmark_id": self.benchmark_id,
                "tasks": sorted(self._agent_tasks.keys()),
                "stock_count": len(self._stock_set),
                "reaction_count": len(self._reactions),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    def rebuild_index(self, *, reason: str = "manual_rebuild") -> None:
        """Rebuild canonical stock and reaction indices using the active RDKit runtime."""
        if self._require_rdkit:
            require_rdkit()
        self.runtime_rdkit_version = rdkit_version()
        self._library.rebuild_index(use_rdkit=self._require_rdkit)
        self._tool_library.rebuild_index(use_rdkit=self._require_rdkit)
        self._stock_set = frozenset(
            c
            for c in (
                canonical_smiles(s, use_rdkit=self._require_rdkit, strip_stereo=True)
                for s in self._raw_stock
            )
            if c
        )
        self.index_rebuilt = True
        self.index_rebuild_reason = reason

    @staticmethod
    def _serving_index_digest(
        *,
        rdkit_ver: str | None,
        visible_reaction_keys: Sequence[str],
        stock_canonical: Sequence[str],
    ) -> str:
        payload = json.dumps(
            {
                "schema_version": RETRO_SERVING_INDEX_SCHEMA,
                "rdkit_version": rdkit_ver,
                "visible_reaction_keys": list(visible_reaction_keys),
                "stock_canonical": list(stock_canonical),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(payload).hexdigest()

    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    def list_splits(self) -> list[str]:
        splits = sorted({str(t.get("split") or "test") for t in self._agent_tasks.values()})
        return splits or ["test"]

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def list_tools(self, task: BenchmarkTaskSpec | None = None) -> list[dict[str, Any]]:
        _ = task
        return _retro_tools_schema(toolset=self._toolset)

    def _task_spec_for_id(self, task_id: str) -> BenchmarkTaskSpec:
        if task_id not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        payload = self._agent_tasks[task_id]
        vf = self._verifier_tasks.get(task_id) or {}
        return BenchmarkTaskSpec(
            task_id=task_id,
            benchmark_id=self.benchmark_id,
            split=str(payload.get("split") or "test"),
            prompt=str(payload.get("prompt") or ""),
            domain=self.domain,
            tools=tuple(self.list_tools()),
            metadata=copy.deepcopy(dict(payload.get("metadata") or {})),
            known_failure=bool(vf.get("known_failure", False)),
        )

    def list_tasks(self, split: str | None = "test") -> list[BenchmarkTaskSpec]:
        out: list[BenchmarkTaskSpec] = []
        for tid, payload in self._agent_tasks.items():
            t_split = str(payload.get("split") or "test")
            if split is not None and t_split != split:
                continue
            out.append(self._task_spec_for_id(tid))
        return out

    def open_episode(self, task: BenchmarkTaskSpec | str) -> RetroSynthesisEpisode:
        if self._episode_active:
            raise BenchError("an episode is already active; close it before opening another")
        spec = task if isinstance(task, BenchmarkTaskSpec) else self._task_spec_for_id(str(task))
        self._episode_active = True
        try:
            return RetroSynthesisEpisode(self, spec)
        except Exception:
            self._episode_active = False
            raise

    def reset(self, task_id: str) -> dict[str, Any]:
        if self._episode_active:
            raise BenchError("cannot reset runner while an episode is active")
        return self._reset_for_episode(task_id)

    def _reset_for_episode(self, task_id: str) -> dict[str, Any]:
        if task_id not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        self._current_task_id = task_id
        self._turns_used = 0
        self._tool_calls_used = 0
        self._emitted_routes = None
        self._terminated = False

        # Load explicit train-reaction & leakage masks from verifier side (never agent-visible!)
        vf = self._verifier_tasks.get(task_id) or {}
        masked = {str(k) for k in (vf.get("masked_reaction_keys") or ())}
        for route in vf.get("reference_routes") or ():
            for step in route.get("steps") or ():
                prod = str(step.get("product") or "")
                reacts = [str(r) for r in (step.get("reactants") or ())]
                if prod and reacts:
                    masked.add(free_key(prod, reacts, use_rdkit=self._require_rdkit))
        self._active_masked_keys = frozenset(masked)
        self._active_leakage_keys = frozenset(
            (str(pair[0]), str(pair[1]))
            for pair in (vf.get("leakage_keys") or ())
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        )
        self._active_near_dup_smiles = tuple(
            str(s) for s in (vf.get("near_duplicate_smiles") or ()) if str(s).strip()
        )
        agent_task = self._agent_tasks[task_id]
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "prompt": str(agent_task.get("prompt") or ""),
            "target_smiles": str(agent_task.get("target_smiles") or ""),
            "constraints": copy.deepcopy(dict(agent_task.get("constraints") or {})),
            "tools": self.list_tools(),
            "max_turns": self._max_turns,
        }

    def _release_episode(self) -> None:
        self._episode_active = False

    def _call_tool_step(
        self, name: str, arguments: Mapping[str, Any]
    ) -> EpisodeStepResult:
        if self._current_task_id is None:
            raise BenchError("runner.reset(task_id) must be called before calling tools")
        if self._terminated:
            return EpisodeStepResult(
                output="Error: episode already terminated", finished=True, error=True
            )
        if name == "validate_disconnection" and self._toolset == "unaided":
            return EpisodeStepResult(
                output="Error: validate_disconnection is disabled in unaided toolset",
                error=True,
            )

        # Budget exhaustion NEVER blocks emit_routes!
        if name != "emit_routes" and self._tool_calls_used >= self._max_tool_calls:
            return EpisodeStepResult(
                output="Error: tool call budget exhausted; call emit_routes to submit final routes",
                error=True,
                metadata={"budget_exhausted": True},
            )

        self._turns_used += 1
        agent_task = self._agent_tasks[self._current_task_id]
        constraints = agent_task.get("constraints") or {}

        if name == "emit_routes":
            raw_routes = arguments.get("routes")
            if not isinstance(raw_routes, list):
                return EpisodeStepResult(
                    output="Error: 'routes' must be a list of route objects", error=True
                )
            self._emitted_routes = [
                copy.deepcopy(dict(r)) for r in raw_routes if isinstance(r, Mapping)
            ]
            self._terminated = True
            return EpisodeStepResult(
                output=json.dumps({"accepted": True, "route_count": len(self._emitted_routes)}),
                finished=True,
                error=False,
            )

        self._tool_calls_used += 1

        if name == "inspect_molecule":
            smi = str(arguments.get("smiles") or "").strip()
            canon = canonical_smiles(smi, use_rdkit=self._require_rdkit)
            if not canon:
                return EpisodeStepResult(output="Error: invalid SMILES", error=True)
            return EpisodeStepResult(
                output=json.dumps({"smiles": canon, "heavy_length": len(canon)}),
                error=False,
            )

        if name == "pubchem_lookup":
            smi = canonical_smiles(str(arguments.get("smiles") or ""), use_rdkit=self._require_rdkit)
            if not smi:
                return EpisodeStepResult(output="Error: invalid SMILES", error=True)
            return EpisodeStepResult(
                output=json.dumps({"smiles": smi, "in_public_index": True}),
                error=False,
            )

        if name == "stock_retrieve":
            query = str(arguments.get("query") or "").strip()
            limit = max(1, min(int(arguments.get("limit") or MAX_SEARCH_RESULTS), MAX_SEARCH_RESULTS))
            excluded = {
                canonical_smiles(str(s), use_rdkit=self._require_rdkit, strip_stereo=True)
                for s in (constraints.get("excluded_stock") or ())
                if str(s).strip()
            }
            available = sorted(self._stock_set - excluded)
            ranked = sorted(
                ((tanimoto_similarity(query, s, use_rdkit=self._require_rdkit), s) for s in available),
                key=lambda item: (-item[0], item[1]),
            )
            hits = [{"smiles": s, "similarity": round(sim, 4)} for sim, s in ranked[:limit]]
            return EpisodeStepResult(
                output=json.dumps({"results": hits, "count": len(hits)}),
                error=False,
            )

        if name == "validate_disconnection":
            prod = str(arguments.get("product") or "").strip()
            reacts = [str(r) for r in (arguments.get("reactants") or ()) if str(r).strip()]
            res = self._tool_library.support(
                prod, reacts, exclude=self._active_masked_keys
            )
            return EpisodeStepResult(output=json.dumps(res), error=False)

        if name in ("reaction_precedent_search", "reaction_conditions_search", "search_literature"):
            q = str(arguments.get("product_smiles") or arguments.get("query") or "").strip()
            limit = max(1, min(int(arguments.get("limit") or MAX_SEARCH_RESULTS), MAX_SEARCH_RESULTS))
            hits = self._tool_library.search(
                q,
                exclude_keys=self._active_masked_keys,
                leakage_keys=self._active_leakage_keys,
                near_duplicate_smiles=self._active_near_dup_smiles,
                near_duplicate_threshold=self._near_duplicate_threshold,
                limit=limit,
            )
            return EpisodeStepResult(
                output=json.dumps({"results": hits, "count": len(hits)}),
                error=False,
            )

        if name == "reaction_class_lookup":
            q = str(arguments.get("query") or "").strip().lower()
            classes = sorted(
                {
                    r.reaction_class
                    for r in self._tool_library.records
                    if not q or q in r.reaction_class.lower() or q in r.product.lower()
                }
            )[:MAX_SEARCH_RESULTS]
            return EpisodeStepResult(
                output=json.dumps({"classes": classes}), error=False
            )

        return EpisodeStepResult(output=f"Error: unknown tool {name!r}", error=True)

    def call_tool(
        self, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        step = self._call_tool_step(tool_name, arguments or {})
        return {
            "tool_name": tool_name,
            "result": step.output,
            "error": step.error,
            "done": step.finished,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
        }

    def finalize(self) -> dict[str, Any]:
        return {
            "task_id": self._current_task_id,
            "routes": copy.deepcopy(self._emitted_routes or []),
            "turns_used": self._turns_used,
            "tool_calls_used": self._tool_calls_used,
        }

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any] | str | None = None,
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        self._terminated = True
        if isinstance(raw_artifacts, str) and task_id is None:
            resolved_tid = raw_artifacts
            routes: list[Mapping[str, Any]] = list(self._emitted_routes or [])
        else:
            resolved_tid = task_id or self._current_task_id
            if not resolved_tid and isinstance(raw_artifacts, Mapping):
                resolved_tid = str(raw_artifacts.get("task_id") or "")
            routes = (
                list(raw_artifacts.get("routes") or ())
                if isinstance(raw_artifacts, Mapping) and "routes" in raw_artifacts
                else list(self._emitted_routes or [])
            )
        if not resolved_tid:
            raise BenchError("grade_trial requires task_id or active episode")

        vf = (
            dict(verifier_spec)
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_tid)
        )
        if vf is None:
            raise BenchError(f"held-out verifier for {resolved_tid!r} is not loaded")

        score, metrics = _score_retro_routes(
            routes,
            target_smiles=str(vf.get("target_smiles") or ""),
            stock_set=self._stock_set,
            constraints=vf.get("constraints") or {},
            grader_library=self._library,
            reference_routes=vf.get("reference_routes") or (),
        )
        passed = bool(metrics["valid_routes"] > 0 and score >= PASS_REWARD_THRESHOLD)
        obs = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier={"score": score, "valid_routes": metrics["valid_routes"]},
            episode=metrics,
            components=metrics.get("components") or {},
            notes=("known_reward_exploit_documented_rw5",),
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=passed,
            reward=score,
            grading_status="graded",
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=(
                f"valid retrosynthesis route scored {score:.4f}"
                if passed
                else f"retrosynthesis submission scored {score:.4f}"
            ),
            turns_used=self._turns_used,
            max_turns=self._max_turns,
            details={"score": score, "valid_routes": metrics["valid_routes"]},
            world_state=obs.to_dict(),
        )

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        task_ids = (
            list(selected_task_ids)
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        if not task_ids:
            raise BenchError("cannot seal retro benchmark bundle with zero tasks")

        # S-12 fail-closed check: mask_policy == "none" is illegal whenever reference_routes exist!
        for tid in task_ids:
            if tid not in self._agent_tasks:
                raise BenchError(f"selected task_id {tid!r} not found in {self.benchmark_id!r}")
            vf = self._verifier_tasks.get(tid) or {}
            ref_routes = vf.get("reference_routes") or ()
            mask_policy = str(vf.get("mask_policy") or "explicit")
            if ref_routes and mask_policy == "none":
                raise BenchError(
                    f"retro_masking_required: task {tid!r} has reference_routes with mask_policy='none'"
                )

        env_files: dict[str, bytes] = {}
        suite_files: dict[str, bytes] = {}

        env_files["world/tools_schema.json"] = (
            json.dumps(self.list_tools(), indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        # Environment archive gets ONLY visible reactions + stock (NEVER hidden grader reactions!)
        env_files["world/visible_reactions.json"] = (
            json.dumps(
                [r.to_dict() for r in self._tool_library.records],
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        env_files["world/stock.json"] = (
            json.dumps(sorted(self._stock_set), indent=2) + "\n"
        ).encode("utf-8")
        world_cfg = {
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "toolset": self._toolset,
            "max_tool_calls": self._max_tool_calls,
            "default_max_turns": self._max_turns,
            "near_duplicate_threshold": self._near_duplicate_threshold,
            "rdkit_version": self.runtime_rdkit_version,
        }
        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        stock_canonical = sorted(self._stock_set)
        visible_keys = list(self._tool_library.record_keys)
        serving_index = {
            "schema_version": RETRO_SERVING_INDEX_SCHEMA,
            "rdkit_version": self.runtime_rdkit_version,
            "visible_reaction_keys": visible_keys,
            "stock_canonical": stock_canonical,
            "index_digest": self._serving_index_digest(
                rdkit_ver=self.runtime_rdkit_version,
                visible_reaction_keys=visible_keys,
                stock_canonical=stock_canonical,
            ),
        }
        env_files["world/serving_index.json"] = (
            json.dumps(serving_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(env_files)

        # Full grader reaction library lives ONLY in suite_files!
        suite_files["verifier/full_reactions.json"] = (
            json.dumps(
                [r.to_dict() for r in self._library.records], indent=2, sort_keys=True
            )
            + "\n"
        ).encode("utf-8")

        sc_index: dict[str, str] = {}
        vf_index: dict[str, str] = {}
        for tid in task_ids:
            slug = safe_task_slug(tid)
            sc_rel = f"scenarios/{slug}/scenario.json"
            init_rel = f"scenarios/{slug}/world_init.json"
            sc_index[tid] = sc_rel
            agent_payload = {
                k: v for k, v in self._agent_tasks[tid].items() if k != "known_failure"
            }
            env_files[sc_rel] = (
                json.dumps(agent_payload, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            env_files[init_rel] = (
                json.dumps(
                    {
                        "task_id": tid,
                        "slug": slug,
                        "domain": self.domain,
                        "initial_state": self._world_inits.get(tid) or {},
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8")
            if tid in self._verifier_tasks:
                vf_rel = f"verifier/scenarios/{slug}.json"
                vf_index[tid] = vf_rel
                suite_files[vf_rel] = (
                    json.dumps(self._verifier_tasks[tid], indent=2, sort_keys=True)
                    + "\n"
                ).encode("utf-8")

        env_files["scenarios/index.json"] = (
            json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["verifier/index.json"] = (
            json.dumps(vf_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["user_simulator/index.json"] = b"{}\n"
        return env_files, suite_files

    def seal_release_bundle(
        self,
        output_dir: str | Path,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
        parity_proof: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        out = Path(output_dir).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        env_files, suite_files = self.build_sealed_world_files(
            selected_task_ids=selected_task_ids, upstream_revision=upstream_revision
        )
        manifest = {
            "benchmark_id": self.benchmark_id,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "rdkit_version": self.runtime_rdkit_version,
        }
        rel_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        env_tar = out / "environment_release.tar.gz"
        env_digest = _write_reproducible_tar_gz(env_tar, {"release.json": rel_bytes, **env_files})
        proofs_bytes = (
            json.dumps(
                {
                    "benchmark_id": self.benchmark_id,
                    "world_runtime": self.world_runtime,
                    "runner_kind": self.runner_kind,
                    "environment_release_digest": env_digest,
                    "parity_proof": dict(parity_proof) if parity_proof is not None else None,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        suite_tar = out / "suite_release.tar.gz"
        suite_digest = _write_reproducible_tar_gz(
            suite_tar,
            {"release.json": rel_bytes, "proofs.json": proofs_bytes, **suite_files},
        )
        return {
            "output_dir": str(out),
            "world_runtime": self.world_runtime,
            "environment_release": str(env_tar),
            "environment_release_digest": env_digest,
            "suite_release": str(suite_tar),
            "suite_release_digest": suite_digest,
        }

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        load_verifier: bool = True,
        require_rdkit_runtime: bool = True,
    ) -> RetroSynthesisRunner:
        if require_rdkit_runtime:
            require_rdkit()
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
            max_members=250_000,
            max_total_bytes=1024 * 1024 * 1024,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_RETRO_SYNTHESIS:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_RETRO_SYNTHESIS!r}, got {cfg.get('world_runtime')!r}"
                )
            stock_list = json.loads(
                (env_root / "world" / "stock.json").read_text(encoding="utf-8")
            )
            if load_verifier and suite_root is not None and (suite_root / "verifier" / "full_reactions.json").is_file():
                raw_rxns = json.loads(
                    (suite_root / "verifier" / "full_reactions.json").read_text(encoding="utf-8")
                )
            else:
                raw_rxns = json.loads(
                    (env_root / "world" / "visible_reactions.json").read_text(encoding="utf-8")
                )
            reactions = [ReactionRecord.from_dict(r) for r in raw_rxns]
            agent_tasks, world_inits, _, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )

            # Check sealed serving_index.json and rdkit_version parity:
            # if runtime RDKit version differs from sealed rdkit_version, rebuild index rather than trusting stale data.
            current_rdkit = rdkit_version()
            index_path = env_root / "world" / "serving_index.json"
            sealed_rdkit: str | None = cfg.get("rdkit_version")
            precomputed_visible_keys: list[str] | None = None
            precomputed_stock: list[str] | None = None
            index_rebuilt = False
            index_rebuild_reason: str | None = None

            if index_path.is_file():
                idx_data = json.loads(index_path.read_text(encoding="utf-8"))
                sealed_rdkit = idx_data.get("rdkit_version") or sealed_rdkit
                vis_keys = idx_data.get("visible_reaction_keys")
                stk_canon = idx_data.get("stock_canonical")
                expected_idx_digest = cls._serving_index_digest(
                    rdkit_ver=sealed_rdkit,
                    visible_reaction_keys=vis_keys or (),
                    stock_canonical=stk_canon or (),
                )
                if sealed_rdkit != current_rdkit:
                    index_rebuilt = True
                    index_rebuild_reason = (
                        f"rdkit_version_mismatch:{sealed_rdkit}->{current_rdkit}"
                    )
                    logger.warning(
                        "RetroEnv sealed rdkit_version=%s differs from serving rdkit_version=%s; "
                        "rebuilding serving index",
                        sealed_rdkit,
                        current_rdkit,
                    )
                elif idx_data.get("index_digest") != expected_idx_digest:
                    index_rebuilt = True
                    index_rebuild_reason = "serving_index_digest_mismatch"
                    logger.warning(
                        "RetroEnv serving_index.json digest mismatch; rebuilding serving index"
                    )
                elif isinstance(vis_keys, list) and isinstance(stk_canon, list):
                    precomputed_visible_keys = [str(k) for k in vis_keys]
                    precomputed_stock = [str(s) for s in stk_canon]
                else:
                    index_rebuilt = True
                    index_rebuild_reason = "serving_index_malformed"
            else:
                index_rebuilt = True
                index_rebuild_reason = (
                    f"rdkit_version_mismatch:{sealed_rdkit}->{current_rdkit}"
                    if sealed_rdkit and sealed_rdkit != current_rdkit
                    else "serving_index_missing"
                )

            runner = cls(
                benchmark_id=str(cfg["benchmark_id"]),
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                toolset=str(cfg.get("toolset") or "full"),  # type: ignore[arg-type]
                max_turns=max_turns if max_turns is not None else cfg.get("default_max_turns"),
                max_tool_calls=int(cfg.get("max_tool_calls") or DEFAULT_MAX_TOOL_CALLS),
                near_duplicate_threshold=float(
                    cfg.get("near_duplicate_threshold") or NEAR_DUPLICATE_THRESHOLD
                ),
                require_rdkit_runtime=require_rdkit_runtime,
                reactions=reactions,
                stock=stock_list,
                _agent_tasks=agent_tasks,
                _world_inits=world_inits,
                _verifier_tasks=verifier_tasks,
                _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                _verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _temp_dir=temp_dir,
                _sealed_rdkit_version=sealed_rdkit,
                _index_rebuilt=index_rebuilt,
                _index_rebuild_reason=index_rebuild_reason,
                _precomputed_visible_keys=precomputed_visible_keys,
                _precomputed_stock=precomputed_stock,
            )
            if index_rebuilt:
                runner.rebuild_index(reason=index_rebuild_reason or "rdkit_version_mismatch")
            return runner
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    def run_reference_parity(
        self,
        *,
        runtime_config: Mapping[str, Any] | None = None,
        upstream_runtime_config: Mapping[str, Any] | None = None,
        sample_size: int | None = None,
    ) -> dict[str, Any]:
        _ = runtime_config, upstream_runtime_config
        tids = list(self._agent_tasks.keys())
        if sample_size is not None:
            tids = tids[: max(1, int(sample_size))]
        rows: list[dict[str, Any]] = []
        matched = 0
        kf_matched = False
        for tid in tids:
            vf = self._verifier_tasks.get(tid) or {}
            expected = str(vf.get("expected_verdict") or "pass")
            is_kf = bool(vf.get("known_failure"))
            self.reset(tid)
            routes = [] if is_kf else list(vf.get("reference_routes") or ())
            self.call_tool("emit_routes", {"routes": routes})
            verdict = self.grade_trial(self.finalize(), vf, task_id=tid)
            actual = "pass" if verdict["passed"] else "fail"
            ok = actual == expected
            if ok:
                matched += 1
                if is_kf:
                    kf_matched = True
            rows.append({"task": tid, "upstream": expected, "hosted": actual, "match": ok, "known_failure": is_kf})
        return {
            "benchmark_id": self.benchmark_id,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
            "rows": rows,
            "matched": matched,
            "total": len(rows),
            "is_matched": bool(rows) and matched == len(rows),
            "passed": bool(rows) and matched == len(rows),
            "known_failure_matched": kf_matched,
        }

    def close(self) -> None:
        self._episode_active = False
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None


register_benchmark_runner(
    RUNNER_KIND_RETRO_SYNTHESIS,
    world_runtime=WORLD_RUNTIME_RETRO_SYNTHESIS,
    runner_cls=RetroSynthesisRunner,
)

__all__ = [
    "DEFAULT_MAX_TOOL_CALLS",
    "FALSE_STOCK_CAP",
    "GRADER_KIND_RETRO_ROUTE",
    "KNOWN_REWARD_EXPLOIT_ADVISORY",
    "MAX_SEARCH_RESULTS",
    "NEAR_DUPLICATE_THRESHOLD",
    "OFF_TARGET_CAP",
    "RETRO_REWARD_WEIGHTS",
    "RETRO_SERVING_INDEX_SCHEMA",
    "ReactionLibrary",
    "ReactionRecord",
    "RetroSynthesisEpisode",
    "RetroSynthesisRunner",
    "_RetroTaskDefinition",
    "_graded_path_guard",
    "_trigram_similarity",
    "canonical_smiles",
    "free_key",
    "rdkit_available",
    "rdkit_version",
    "require_rdkit",
    "tanimoto_similarity",
]
