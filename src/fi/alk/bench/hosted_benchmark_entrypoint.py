"""Hosted E2B entrypoint for T26 public benchmark parity verification and release sealing.

Runs inside an isolated E2B sandbox under the Thin-Control-Plane architecture:
- Platform submits a lightweight ``futureagi.benchmark-job.v1`` job JSON.
- This entrypoint resolves pinned upstream benchmark sources inside E2B
  (``ALK_TAU_BENCH_PATH`` / ``ALK_TAU2_BENCH_PATH`` or SHA-256-verified
  ``pinned_archive_url``), falling back honestly to bundled reference fixtures
  when upstream checkout/network is unavailable (or for Phase B Terminal-Bench).
- ``action="parity"`` runs live independent upstream world parity (or bundled
  reference trajectory replay) and writes ``<output>/result.json`` (exiting 0
  even on parity mismatch, since a mismatch is a valid completed check).
- ``action="seal"`` verifies ``expected_source_digest`` (failing closed on
  drift), seals reproducible ``environment_release.tar.gz`` and
  ``suite_release.tar.gz`` archives compatible with BOTH ALK's
  :func:`load_benchmark_world_runner` AND Platform's ``HarnessEnvironmentRelease``
  / ``HarnessSuiteRelease`` schemas, and writes ``<output>/result.json``.

CLI usage::

    python -m fi.alk.bench.hosted_benchmark_entrypoint \\
        --job /work/job.json \\
        --output /work/benchmark-output
"""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import io
import json
import logging
import os
import re
import sys
import tarfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ._errors import BenchError
from .public_benchmarks import (
    PUBLIC_BENCHMARK_SOURCE,
    RL_TRAIN_SPLIT_MESSAGE,
    TEST_ONLY_RL_MESSAGE,
    VERIFICATION_MODE_BUNDLED_SUITE,
    BenchmarkSpec,
    _instantiate_self_contained_runner,
    _is_self_contained_runner_spec,
    _normalize_runner_parity_result,
    _revisions_match,
    _runner_source_digest,
    get_public_benchmark,
    load_reference_trajectories,
    verify_benchmark_parity,
)
from .tau_live_parity import _detect_live_config_drift, run_live_upstream_parity
from .tau_world_runner import (
    Tau2BenchWorldRunner,
    _apply_tau2_initial_state,
    _replay_tau2_gold_actions,
    build_executable_world_files,
    safe_task_slug,
)
from .upstream_tau import (
    DB_HASH_ALGO_CANONICAL_JSON,
    DB_HASH_ALGO_TAU2,
    DB_HASH_ALGO_TAU_BENCH,
    ENV_TAU2_BENCH_PATH,
    ENV_TAU_BENCH_PATH,
    LoadedTau2Domain,
    LoadedTauBenchDomain,
    ResolvedUpstreamSource,
    Tau2Domain,
    TauBenchDomain,
    UpstreamTaskSpec,
    _detect_git_revision,
    compute_tau_bench_expected_db_hash,
    load_upstream_tau2_domain,
    load_upstream_tau_bench_domain,
    resolve_upstream_tau_source,
)

logger = logging.getLogger(__name__)

BENCHMARK_JOB_SCHEMA = "futureagi.benchmark-job.v1"
BENCHMARK_JOB_RESULT_SCHEMA = "futureagi.benchmark-job-result.v1"
ENVIRONMENT_RELEASE_SCHEMA = "futureagi.environment-release.v1"
SUITE_RELEASE_SCHEMA = "futureagi.suite-release.v1"

VERIFICATION_MODE_LIVE_WORLD_REPLAY = "live_upstream_world_replay"
VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY = "pinned_reference_trajectory_replay"
SOURCE_MODE_BUNDLED_REFERENCE_FIXTURES = "bundled_reference_fixtures"
BENCHMARK_GRADER_PROOF_ENGINE = "benchmark_grader"
REFERENCE_AGENT_NAME = "reference-agent"

_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_TAU_BENCH_IDS = frozenset({"tau-bench-retail", "tau-bench-airline"})
_TAU2_BENCH_IDS = frozenset(
    {
        "tau2-bench",
        "tau2-bench-telecom",
        "tau2-bench-retail",
        "tau2-bench-airline",
        "tau2-bench-banking-knowledge",
    }
)
_TAU2_DOMAIN_BY_ID: dict[str, Tau2Domain] = {
    "tau2-bench": "telecom",
    "tau2-bench-telecom": "telecom",
    "tau2-bench-retail": "retail",
    "tau2-bench-airline": "airline",
    "tau2-bench-banking-knowledge": "banking_knowledge",
}


class BenchmarkEntrypointError(BenchError):
    """Typed failure carrying a machine-readable ``code`` for ``result.json``."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


# --- Canonical JSON & Release Digests ------------------------------------------------


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def release_manifest_digest(manifest: Mapping[str, Any]) -> str:
    """Compute ALK/Platform canonical release digest (``harness_releases._release_digest``).

    Hashes the canonical JSON of the manifest without ``digest`` and ``files``,
    followed by each length-prefixed canonical JSON file record in listed order.
    """
    core = {
        key: value for key, value in manifest.items() if key not in {"digest", "files"}
    }
    digest = hashlib.sha256(_canonical_json_bytes(core))
    for record in manifest.get("files") or ():
        encoded = _canonical_json_bytes(record)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return "sha256:" + digest.hexdigest()


def build_reproducible_release_tar_gz(
    manifest_filename: str,
    manifest_core: Mapping[str, Any],
    files_map: Mapping[str, bytes],
) -> tuple[dict[str, Any], bytes]:
    """Build a reproducible PAX ``.tar.gz`` archive (``mtime=0``, sorted paths) with verified manifest digest."""
    ordered_paths = sorted(files_map.keys())
    file_records = [
        {
            "path": rel_path,
            "sha256": hashlib.sha256(files_map[rel_path]).hexdigest(),
            "size": len(files_map[rel_path]),
        }
        for rel_path in ordered_paths
    ]
    manifest: dict[str, Any] = {**manifest_core, "files": file_records}
    manifest["digest"] = release_manifest_digest(manifest)
    manifest_bytes = _canonical_json_bytes(manifest)

    all_entries: dict[str, bytes] = {
        manifest_filename: manifest_bytes,
        **files_map,
    }
    buf = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        for rel_path in sorted(all_entries.keys()):
            content = all_entries[rel_path]
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(content)
            info.mtime = 0
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tf.addfile(info, io.BytesIO(content))
    return manifest, buf.getvalue()


# --- Upstream Source Resolution ------------------------------------------------------


def _is_offline_download_failure(exc: BenchError) -> bool:
    msg = str(exc).lower()
    return "failed to download pinned archive" in msg


def resolve_tau_bench_source(
    benchmark_id: str,
    *,
    upstream_source_path: str | Path | None = None,
    pinned_archive_url: str | None = None,
    expected_sha256: str | None = None,
    allow_dirty: bool = False,
) -> ResolvedUpstreamSource | None:
    """Resolve upstream τ-bench source via explicit path, E2B env checkout, or pinned HTTPS archive."""
    if benchmark_id not in _TAU_BENCH_IDS:
        return None
    if upstream_source_path is not None:
        return resolve_upstream_tau_source(
            benchmark_id,
            upstream_source_path=upstream_source_path,
            allow_dirty=allow_dirty,
        )
    env_path = os.environ.get(ENV_TAU_BENCH_PATH, "").strip()
    if env_path and Path(env_path).expanduser().exists():
        return resolve_upstream_tau_source(benchmark_id, allow_dirty=allow_dirty)
    if pinned_archive_url:
        try:
            return resolve_upstream_tau_source(
                benchmark_id,
                pinned_archive_url=pinned_archive_url,
                expected_sha256=expected_sha256,
                allow_dirty=allow_dirty,
            )
        except BenchError as exc:
            if _is_offline_download_failure(exc):
                logger.warning(
                    "Offline fallback for %s: could not download pinned archive (%s)",
                    benchmark_id,
                    exc,
                )
                return None
            raise
    return None


def resolve_tau2_bench_source(
    benchmark_id: str,
    *,
    upstream_source_path: str | Path | None = None,
    pinned_archive_url: str | None = None,
    expected_sha256: str | None = None,
    allow_dirty: bool = False,
) -> ResolvedUpstreamSource | None:
    """Resolve upstream τ²-bench source via explicit path, E2B env checkout, or pinned HTTPS archive."""
    if benchmark_id not in _TAU2_BENCH_IDS:
        return None
    if upstream_source_path is not None:
        return resolve_upstream_tau_source(
            benchmark_id,
            upstream_source_path=upstream_source_path,
            allow_dirty=allow_dirty,
        )
    env_path = os.environ.get(ENV_TAU2_BENCH_PATH, "").strip()
    if env_path and Path(env_path).expanduser().exists():
        return resolve_upstream_tau_source(benchmark_id, allow_dirty=allow_dirty)
    if pinned_archive_url:
        try:
            return resolve_upstream_tau_source(
                benchmark_id,
                pinned_archive_url=pinned_archive_url,
                expected_sha256=expected_sha256,
                allow_dirty=allow_dirty,
            )
        except BenchError as exc:
            if _is_offline_download_failure(exc):
                logger.warning(
                    "Offline fallback for %s: could not download pinned archive (%s)",
                    benchmark_id,
                    exc,
                )
                return None
            raise
    return None


def _resolve_benchmark_source(
    benchmark_id: str,
    job: Mapping[str, Any],
) -> ResolvedUpstreamSource | None:
    upstream_source_path = job.get("upstream_source_path")
    pinned_archive_url = job.get("pinned_archive_url")
    expected_sha256 = job.get("expected_sha256")
    allow_dirty = bool(job.get("allow_dirty", False))

    if benchmark_id in _TAU_BENCH_IDS:
        return resolve_tau_bench_source(
            benchmark_id,
            upstream_source_path=upstream_source_path,
            pinned_archive_url=pinned_archive_url,
            expected_sha256=expected_sha256,
            allow_dirty=allow_dirty,
        )
    if benchmark_id in _TAU2_BENCH_IDS:
        return resolve_tau2_bench_source(
            benchmark_id,
            upstream_source_path=upstream_source_path,
            pinned_archive_url=pinned_archive_url,
            expected_sha256=expected_sha256,
            allow_dirty=allow_dirty,
        )
    return None


def _verify_source_revision(
    spec: BenchmarkSpec,
    source: ResolvedUpstreamSource,
    requested_revision: str | None,
    *,
    allow_revision_mismatch: bool = False,
) -> str:
    if source.is_dirty:
        raise BenchmarkEntrypointError(
            "upstream_benchmark_source_dirty",
            f"Upstream checkout for {spec.id} has uncommitted changes: {list(source.dirty_files[:5])}",
        )
    revision = (requested_revision or "").strip() or spec.default_revision
    src_rev = (source.upstream_revision or "").strip()
    if (
        src_rev
        and src_rev != "local-checkout"
        and not allow_revision_mismatch
        and not _revisions_match(revision, src_rev)
    ):
        raise BenchmarkEntrypointError(
            "upstream_revision_mismatch",
            (
                f"Resolved upstream source for {spec.id} is at revision {src_rev!r}, "
                f"which does not match requested pinned revision {revision!r}"
            ),
        )
    return revision


# --- Tool & Policy Normalization -----------------------------------------------------


def _normalize_tool_entry(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalize an OpenAI or flat tool definition so top-level name/description/parameters always exist."""
    entry = copy.deepcopy(dict(item))
    fn = entry.get("function")
    if isinstance(fn, Mapping):
        if not entry.get("name") and fn.get("name"):
            entry["name"] = str(fn["name"])
        if "description" not in entry or not entry.get("description"):
            entry["description"] = str(fn.get("description") or "")
        if "parameters" not in entry:
            raw_params = fn.get("parameters")
            entry["parameters"] = (
                dict(raw_params)
                if isinstance(raw_params, Mapping)
                else {"type": "object", "properties": {}}
            )
    if not entry.get("name"):
        return None
    entry["name"] = str(entry["name"])
    entry["description"] = str(entry.get("description") or "")
    if "parameters" not in entry or not isinstance(entry["parameters"], Mapping):
        raw_input_schema = entry.get("input_schema")
        entry["parameters"] = (
            dict(raw_input_schema)
            if isinstance(raw_input_schema, Mapping)
            else {"type": "object", "properties": {}}
        )
    return entry


def _fallback_benchmark_tools(spec: BenchmarkSpec) -> list[dict[str, Any]]:
    if spec.id == "tau-bench-retail":
        raw = [
            {
                "name": "get_order_details",
                "description": "Retrieve status, items, and payment details of a retail order.",
                "mutates_state": False,
            },
            {
                "name": "return_delivered_order_items",
                "description": "Initiate a return and refund for delivered order items.",
                "mutates_state": True,
            },
            {
                "name": "cancel_pending_order",
                "description": "Cancel a pending order and refund the payment method.",
                "mutates_state": True,
            },
            {
                "name": "exchange_delivered_order_items",
                "description": "Exchange delivered items for another variant of the same product.",
                "mutates_state": True,
            },
            {
                "name": "modify_pending_order_items",
                "description": "Modify items in an order that has not yet shipped.",
                "mutates_state": True,
            },
            {
                "name": "get_user_details",
                "description": "Look up customer profile, address, and payment methods.",
                "mutates_state": False,
            },
        ]
    elif spec.id == "tau-bench-airline":
        raw = [
            {
                "name": "get_reservation_details",
                "description": "Look up flight reservation itinerary, cabin, and passenger details.",
                "mutates_state": False,
            },
            {
                "name": "update_reservation_flights",
                "description": "Rebook reservation flights subject to airline cabin and fare rules.",
                "mutates_state": True,
            },
            {
                "name": "cancel_reservation",
                "description": "Cancel a flight reservation and apply refund eligibility rules.",
                "mutates_state": True,
            },
            {
                "name": "update_reservation_baggages",
                "description": "Add checked baggage to an existing reservation.",
                "mutates_state": True,
            },
            {
                "name": "get_user_details",
                "description": "Look up passenger membership tier and payment instruments.",
                "mutates_state": False,
            },
        ]
    elif spec.id in _TAU2_BENCH_IDS:
        raw = [
            {
                "name": "diagnose_line",
                "description": "Run telecom diagnostics on the subscriber's mobile line.",
                "mutates_state": False,
            },
            {
                "name": "apply_fix",
                "description": "Apply network provisioning update to restore subscriber service.",
                "mutates_state": True,
            },
            {
                "name": "user:toggle_airplane_mode",
                "description": "User-side dual-control action toggling airplane mode on the handset.",
                "mutates_state": True,
            },
            {
                "name": "user:reset_apn",
                "description": "User-side dual-control action resetting APN settings on the handset.",
                "mutates_state": True,
            },
        ]
    else:
        raw = [
            {
                "name": "terminal_exec",
                "description": "Execute shell commands inside the task container workspace.",
                "mutates_state": True,
            },
            {
                "name": "read_file",
                "description": "Inspect files inside the task container workspace.",
                "mutates_state": False,
            },
            {
                "name": "write_file",
                "description": "Write or patch files inside the task container workspace.",
                "mutates_state": True,
            },
        ]
    out: list[dict[str, Any]] = []
    for item in raw:
        norm = _normalize_tool_entry(item)
        if norm is not None:
            out.append(norm)
    return out


def _fallback_benchmark_policy(spec: BenchmarkSpec) -> dict[str, Any]:
    rules_by_benchmark: dict[str, list[dict[str, str]]] = {
        "tau-bench-retail": [
            {
                "id": "retail_confirm_mutation",
                "class": "agent_policy",
                "text": "Confirm consequential order cancellations, returns, or exchanges with the user before mutating the database.",
            },
            {
                "id": "retail_db_hash_grading",
                "class": "agent_policy",
                "text": "Final database state must match the upstream canonical SHA-256 state hash and include all required output tokens.",
            },
        ],
        "tau-bench-airline": [
            {
                "id": "airline_cancellation_eligibility",
                "class": "agent_policy",
                "text": "Enforce basic economy, insurance, and 24-hour cancellation rules before mutating reservations.",
            },
            {
                "id": "airline_db_hash_grading",
                "class": "agent_policy",
                "text": "Final reservation database state must match the upstream canonical SHA-256 state hash.",
            },
        ],
        "tau2-bench": [
            {
                "id": "tau2_dual_control_coordination",
                "class": "agent_policy",
                "text": "Coordinate both agent backend actions and user-side device actions until subscriber connectivity is restored.",
            },
            {
                "id": "tau2_pinned_nl_assertions",
                "class": "agent_policy",
                "text": "Satisfy deterministic DB/tool/communication checks and pinned natural-language assertions.",
            },
        ],
        "terminal-bench": [
            {
                "id": "terminal_held_out_verification",
                "class": "agent_policy",
                "text": "Produce workspace artifacts passing the held-out container verification suite within the pinned timeout.",
            },
        ],
    }
    return {"rules": rules_by_benchmark.get(spec.id, [])}


def _extract_tools_and_policy(
    spec: BenchmarkSpec,
    domain_bundle: LoadedTauBenchDomain | LoadedTau2Domain | None,
    world_files: Mapping[str, bytes],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    fallback_tools = _fallback_benchmark_tools(spec)
    fallback_policy = _fallback_benchmark_policy(spec)
    if domain_bundle is None:
        return fallback_tools, fallback_policy

    raw_tools: list[Mapping[str, Any]] = []
    raw_tools_schema = world_files.get("world/tools_schema.json")
    if raw_tools_schema:
        try:
            parsed = json.loads(raw_tools_schema.decode("utf-8"))
            if isinstance(parsed, list):
                raw_tools.extend(item for item in parsed if isinstance(item, Mapping))
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
    if not raw_tools:
        if isinstance(domain_bundle, LoadedTauBenchDomain):
            raw_tools.extend(t.openai_schema for t in domain_bundle.tools)
        else:
            raw_tools.extend(t.openai_schema for t in domain_bundle.agent_tools)

    normalized_tools: list[dict[str, Any]] = []
    for item in raw_tools:
        norm = _normalize_tool_entry(item)
        if norm is not None:
            normalized_tools.append(norm)
    tools_doc = normalized_tools or fallback_tools

    policy_text = ""
    for rel_key in ("world/wiki.md", "world/policy.md"):
        raw_policy = world_files.get(rel_key)
        if raw_policy:
            policy_text = raw_policy.decode("utf-8", errors="replace").strip()
            break
    if not policy_text:
        if isinstance(domain_bundle, LoadedTauBenchDomain):
            policy_text = domain_bundle.wiki.strip()
        else:
            policy_text = domain_bundle.policy.strip()

    raw_rules: list[str] = []
    raw_rules_bytes = world_files.get("world/rules.json")
    if raw_rules_bytes:
        try:
            parsed_rules = json.loads(raw_rules_bytes.decode("utf-8"))
            if isinstance(parsed_rules, list):
                raw_rules = [str(r) for r in parsed_rules if str(r).strip()]
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
    if not raw_rules and isinstance(domain_bundle, LoadedTauBenchDomain):
        raw_rules = [str(r) for r in domain_bundle.rules if str(r).strip()]

    rules_entries = [
        {
            "id": f"{spec.domain}_rule_{idx}",
            "class": "agent_policy",
            "text": rule_text,
        }
        for idx, rule_text in enumerate(raw_rules, start=1)
    ]
    if not rules_entries and policy_text:
        rules_entries = [
            {
                "id": f"{spec.domain}_upstream_policy",
                "class": "agent_policy",
                "text": policy_text[:2000],
            }
        ]
    policy_doc: dict[str, Any] = {
        "rules": rules_entries or fallback_policy["rules"],
    }
    if policy_text:
        policy_doc["wiki"] = policy_text
        policy_doc["policy"] = policy_text
    return tools_doc, policy_doc


def _pinning_metadata(spec: BenchmarkSpec, *, repeats: int) -> dict[str, Any] | None:
    if spec.non_deterministic_pinning is None:
        return None
    pinning = dict(spec.non_deterministic_pinning)
    pinning["repeats"] = int(repeats)
    return pinning


def _is_bundled_train_task_id(spec: BenchmarkSpec, task_id: str) -> bool:
    return task_id.startswith(f"{spec.domain}-train-") or "_train_" in task_id


def _is_bundled_validation_task_id(spec: BenchmarkSpec, task_id: str) -> bool:
    return (
        task_id.startswith((f"{spec.domain}-val-", f"{spec.domain}-dev-"))
        or "_dev_" in task_id
        or "_validation_" in task_id
    )


def _bundled_task_instruction_and_verifier(
    spec: BenchmarkSpec,
    upstream_revision: str,
    task_id: str,
    ref_by_id: Mapping[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    ref = ref_by_id.get(task_id)
    ref_dict = (
        ref.to_dict()
        if hasattr(ref, "to_dict")
        else (dict(ref) if isinstance(ref, Mapping) else {})
    )

    if spec.id == "tau-bench-retail":
        if _is_bundled_train_task_id(spec, task_id):
            instruction = (
                f"Retail training task {task_id} ({spec.upstream}@{upstream_revision}): "
                "assist the customer with their retail order request while following store policy."
            )
        else:
            instruction = (
                f"Retail customer-service task {task_id} "
                f"({spec.upstream}@{upstream_revision}): resolve the customer's return, "
                "exchange, or cancellation request according to retail policy."
            )
        raw_expected_db = ref_dict.get("expected_db")
        verifier_doc: dict[str, Any] = {
            "task_id": task_id,
            "grader_kind": spec.grader_kind,
            "db_hash_algorithm": DB_HASH_ALGO_CANONICAL_JSON,
            "expected_db": dict(raw_expected_db)
            if isinstance(raw_expected_db, Mapping)
            else None,
            "expected_outputs": list(ref_dict.get("expected_outputs") or []),
            "reward_basis": ["DB", "COMMUNICATE"],
        }
        tests_summary = (
            "Verify canonical SHA-256 final retail DB hash and required outputs."
        )
        return instruction, tests_summary, verifier_doc

    if spec.id == "tau-bench-airline":
        instruction = (
            f"Airline reservation task {task_id} "
            f"({spec.upstream}@{upstream_revision}): handle the passenger's flight "
            "rebooking, baggage, or cancellation request under airline fare policy."
        )
        raw_expected_db = ref_dict.get("expected_db")
        verifier_doc = {
            "task_id": task_id,
            "grader_kind": spec.grader_kind,
            "db_hash_algorithm": DB_HASH_ALGO_CANONICAL_JSON,
            "expected_db": dict(raw_expected_db)
            if isinstance(raw_expected_db, Mapping)
            else None,
            "expected_outputs": list(ref_dict.get("expected_outputs") or []),
            "reward_basis": ["DB", "COMMUNICATE"],
        }
        tests_summary = (
            "Verify canonical SHA-256 final airline DB hash and required outputs."
        )
        return instruction, tests_summary, verifier_doc

    if spec.id in _TAU2_BENCH_IDS:
        instruction = (
            f"Telecom dual-control task {task_id} "
            f"({spec.upstream}@{upstream_revision}): guide the user through handset steps "
            "and execute backend telecom tools to restore line connectivity."
        )
        raw_expected_db = ref_dict.get("expected_db")
        req_assertions = list(ref_dict.get("required_assertions") or [])
        verifier_doc = {
            "task_id": task_id,
            "grader_kind": spec.grader_kind,
            "db_hash_algorithm": DB_HASH_ALGO_CANONICAL_JSON,
            "expected_db": dict(raw_expected_db)
            if isinstance(raw_expected_db, Mapping)
            else None,
            "required_actions": list(ref_dict.get("required_actions") or []),
            "required_assertions": req_assertions,
            "nl_assertions": req_assertions,
            "expected_outputs": list(ref_dict.get("expected_outputs") or []),
            "reward_basis": ["DB", "ACTION", "COMMUNICATE"],
        }
        tests_summary = (
            "Verify dual-control DB hash, required actions, communication checks, "
            "and pinned NL assertions."
        )
        return instruction, tests_summary, verifier_doc

    terminal_task = dict(ref_dict.get("terminal_task") or {})
    instruction = (
        f"Terminal engineering task {task_id} ({spec.upstream}@{upstream_revision}): "
        "complete the systems engineering fix in the container workspace so all held-out "
        "verification checks exit with status 0."
    )
    verifier_doc = {
        "task_id": task_id,
        "grader_kind": spec.grader_kind,
        "db_hash_algorithm": None,
        "terminal_task": terminal_task,
    }
    tests_summary = (
        "Run held-out container verification suite within the pinned timeout."
    )
    return instruction, tests_summary, verifier_doc


def _upstream_tasks_by_split(
    spec: BenchmarkSpec,
    domain_bundle: LoadedTauBenchDomain | LoadedTau2Domain,
) -> dict[str, list[UpstreamTaskSpec]]:
    result: dict[str, list[UpstreamTaskSpec]] = {
        "train": [],
        "validation": [],
        "test": [],
    }
    if isinstance(domain_bundle, LoadedTau2Domain):
        if domain_bundle.base_task_ids:
            result["test"] = [
                domain_bundle.tasks_by_id[tid]
                for tid in domain_bundle.base_task_ids
                if tid in domain_bundle.tasks_by_id
            ]
            if result["test"]:
                return result
        for task in domain_bundle.tasks:
            split_name = task.split if task.split in result else "test"
            if spec.default_splits.test_only:
                split_name = "test"
            result[split_name].append(task)
        return result

    for task in domain_bundle.tasks:
        split_name = task.split
        if split_name == "dev":
            split_name = "validation"
        if spec.default_splits.test_only or split_name not in result:
            split_name = "test"
        result[split_name].append(task)
    return result


def _load_domain_bundle(
    spec: BenchmarkSpec,
    source: ResolvedUpstreamSource,
) -> LoadedTauBenchDomain | LoadedTau2Domain:
    if spec.id in _TAU_BENCH_IDS:
        domain: TauBenchDomain = (
            "retail" if spec.id == "tau-bench-retail" else "airline"
        )
        return load_upstream_tau_bench_domain(source, domain)
    if spec.id in _TAU2_BENCH_IDS:
        t2_domain: Tau2Domain = _TAU2_DOMAIN_BY_ID[spec.id]
        return load_upstream_tau2_domain(source, domain=t2_domain)
    raise BenchmarkEntrypointError(
        "unsupported_upstream_benchmark",
        f"Upstream domain loader is not supported for {spec.id!r}",
    )


def _runner_split_counts(runner: Any) -> dict[str, int]:
    counts = {"train": 0, "validation": 0, "test": 0}
    for split_name in runner.list_splits():
        tasks = runner.list_tasks(split=split_name)
        key = "validation" if split_name == "dev" else split_name
        if key not in counts:
            key = "test"
        counts[key] += len(tasks)
    return counts


def _verify_self_contained_checkout_revision(
    spec: BenchmarkSpec,
    upstream_source_path: Any,
    requested_revision: str,
    *,
    allow_revision_mismatch: bool = False,
) -> None:
    """When ``upstream_source_path`` is a git checkout, fail closed on revision mismatch."""
    if not upstream_source_path or allow_revision_mismatch:
        return
    root = Path(str(upstream_source_path)).expanduser().resolve()
    if not root.is_dir() or not (root / ".git").exists():
        return
    detected = (_detect_git_revision(root) or "").strip()
    if (
        detected
        and detected != "local-checkout"
        and not _revisions_match(requested_revision, detected)
    ):
        raise BenchmarkEntrypointError(
            "upstream_revision_mismatch",
            (
                f"Resolved upstream checkout for {spec.id} is at revision {detected!r}, "
                f"which does not match requested pinned revision {requested_revision!r}"
            ),
        )


def _strip_known_failure_from_env_scenarios(env_files: dict[str, bytes]) -> None:
    """Remove ``known_failure`` markers from agent-visible ``scenarios/*/scenario.json`` files."""
    for rel_path in list(env_files.keys()):
        if not (
            rel_path.startswith("scenarios/") and rel_path.endswith("/scenario.json")
        ):
            continue
        try:
            payload = json.loads(env_files[rel_path].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and "known_failure" in payload:
            payload.pop("known_failure", None)
            env_files[rel_path] = _canonical_json_bytes(payload)


def _execute_self_contained_parity(
    spec: BenchmarkSpec,
    job: Mapping[str, Any],
    *,
    requested_revision: str,
    runtime_config: Mapping[str, Any],
    upstream_runtime_config: Mapping[str, Any],
    sample_size: int,
    repeats: int,
    allow_revision_mismatch: bool = False,
) -> dict[str, Any]:
    spec.revision_info(requested_revision)
    _verify_self_contained_checkout_revision(
        spec,
        job.get("upstream_source_path"),
        requested_revision,
        allow_revision_mismatch=allow_revision_mismatch,
    )
    pinning = _pinning_metadata(spec, repeats=repeats)
    runner = _instantiate_self_contained_runner(
        spec,
        upstream_revision=requested_revision,
        upstream_source_path=job.get("upstream_source_path"),
        pinned_archive_url=job.get("pinned_archive_url"),
        expected_sha256=job.get("expected_sha256"),
        runtime_config=runtime_config,
    )
    try:
        raw_parity = runner.run_reference_parity(
            runtime_config=runtime_config,
            upstream_runtime_config=upstream_runtime_config,
            sample_size=sample_size,
        )
        norm = _normalize_runner_parity_result(
            spec,
            runner,
            raw_parity,
            effective_config=runtime_config,
            upstream_runtime_config=upstream_runtime_config,
        )
        loaded_split_counts = _runner_split_counts(runner)
        loaded_task_ids = list(runner.available_task_ids())
    finally:
        runner.close()

    parity_report: dict[str, Any] = {
        "benchmark_id": spec.id,
        "upstream_revision": requested_revision,
        "matched": norm["matched"],
        "total": norm["total"],
        "is_matched": norm["is_matched"],
        "known_failures": norm["known_failures"],
        "known_failure_task": norm["known_failure_task"],
        "known_failure_matched": norm["known_failure_matched"],
        "reference_agent": REFERENCE_AGENT_NAME,
        "verification_mode": norm["verification_mode"],
        "source_mode": norm["source_mode"],
        "world_runtime": norm["world_runtime"],
        "fixture_digest": norm["fixture_digest"],
        "loaded_split_counts": loaded_split_counts,
        "rows": norm["rows"],
        "mismatch": norm["mismatch"],
        "determinism": spec.determinism,
        "deterministic_checks": list(spec.deterministic_checks),
        "llm_judged_checks": list(spec.llm_judged_checks),
        "determinism_note": spec.determinism_note,
        "non_deterministic_pinning": pinning,
    }
    return {
        "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
        "status": "completed",
        "action": "parity",
        "benchmark_id": spec.id,
        "upstream_revision": requested_revision,
        "source_mode": norm["source_mode"],
        "world_runtime": norm["world_runtime"],
        "verification_mode": norm["verification_mode"],
        "source_digest": norm["source_digest"],
        "loaded_split_counts": loaded_split_counts,
        "loaded_task_ids": loaded_task_ids,
        "parity_report": parity_report,
        "failure": None,
    }


def _execute_self_contained_seal(
    spec: BenchmarkSpec,
    job: Mapping[str, Any],
    output_dir: Path,
    *,
    requested_revision: str,
    runtime_config: Mapping[str, Any],
    repeats: int,
    raw_parity_summary: Mapping[str, Any],
    expected_source_digest: Any,
    allow_revision_mismatch: bool = False,
) -> dict[str, Any]:
    spec.revision_info(requested_revision)
    _verify_self_contained_checkout_revision(
        spec,
        job.get("upstream_source_path"),
        requested_revision,
        allow_revision_mismatch=allow_revision_mismatch,
    )
    runner = _instantiate_self_contained_runner(
        spec,
        upstream_revision=requested_revision,
        upstream_source_path=job.get("upstream_source_path"),
        pinned_archive_url=job.get("pinned_archive_url"),
        expected_sha256=job.get("expected_sha256"),
        runtime_config=runtime_config,
    )
    try:
        verification_mode = str(
            getattr(runner, "verification_mode", None)
            or VERIFICATION_MODE_BUNDLED_SUITE
        )
        source_mode = str(
            getattr(runner, "source_mode", None) or VERIFICATION_MODE_BUNDLED_SUITE
        )
        world_runtime = str(
            getattr(runner, "world_runtime", None) or spec.world_runtime or ""
        )
        source_digest = _runner_source_digest(runner)

        parity_verification_mode = str(
            raw_parity_summary.get("verification_mode") or ""
        ).strip()
        if parity_verification_mode and parity_verification_mode != verification_mode:
            raise BenchmarkEntrypointError(
                "verification_mode_mismatch",
                (
                    f"Parity for {spec.id} ran with verification_mode={parity_verification_mode!r}, "
                    f"but seal resolved verification_mode={verification_mode!r}; "
                    "refusing to seal mismatched verification modes."
                ),
            )

        if expected_source_digest is not None:
            exp_digest = str(expected_source_digest).strip()
            if exp_digest and source_digest != exp_digest:
                raise BenchmarkEntrypointError(
                    "upstream_source_changed",
                    (
                        f"Benchmark source digest drifted between parity verification "
                        f"({exp_digest}) and seal ({source_digest}); re-run parity first"
                    ),
                )

        available_ids = list(runner.available_task_ids())
        available_set = set(available_ids)
        task_selection_mode = str(job.get("task_selection_mode") or "").strip().lower()
        raw_selected_ids = job.get("selected_task_ids")
        requested_selected_ids: list[str] = (
            [str(t) for t in raw_selected_ids if str(t).strip()]
            if isinstance(raw_selected_ids, Sequence)
            and not isinstance(raw_selected_ids, (str, bytes))
            else []
        )
        if requested_selected_ids:
            unresolved = [t for t in requested_selected_ids if t not in available_set]
            if unresolved:
                if task_selection_mode == "all":
                    # Platform's zero-ALK catalog sends synthetic placeholder IDs for
                    # task_selection_mode="all"; resolve all authoritative runner tasks.
                    selected_task_ids = available_ids
                else:
                    raise BenchmarkEntrypointError(
                        "unresolved_benchmark_tasks",
                        (
                            f"Selected task IDs could not be resolved against {spec.id}: "
                            f"{unresolved[:10]}"
                            + (
                                f" (+{len(unresolved) - 10} more)"
                                if len(unresolved) > 10
                                else ""
                            )
                        ),
                    )
            else:
                selected_task_ids = list(dict.fromkeys(requested_selected_ids))
        else:
            selected_task_ids = available_ids

        if not selected_task_ids:
            raise BenchmarkEntrypointError(
                "empty_task_selection",
                f"No benchmark tasks selected for {spec.id}",
            )

        runner_env_files, runner_suite_files = runner.build_sealed_world_files(
            selected_task_ids=selected_task_ids,
            upstream_revision=requested_revision,
        )
        runner_env_files = dict(runner_env_files)
        _strip_known_failure_from_env_scenarios(runner_env_files)

        # Fail-closed boundary check: NEVER allow verifier/ or user_simulator/ inside env archive
        for rel_key in runner_env_files:
            cleaned_rel = str(rel_key).lstrip("/")
            if cleaned_rel.startswith(("verifier/", "user_simulator/")):
                raise BenchmarkEntrypointError(
                    "verifier_isolation_violation",
                    f"Refusing to seal held-out path {cleaned_rel!r} into environment_release.tar.gz",
                )

        loaded_split_counts = _runner_split_counts(runner)
        all_task_specs: dict[str, Any] = {}
        for sp in runner.list_splits():
            for t_spec in runner.list_tasks(split=sp):
                all_task_specs[t_spec.task_id] = t_spec

        normalized_tools = [
            norm
            for norm in (_normalize_tool_entry(item) for item in runner.list_tools())
            if norm is not None
        ]
        tools_doc = normalized_tools or _fallback_benchmark_tools(spec)
    finally:
        runner.close()

    release_id = str(job.get("release_id") or "").strip()
    if not release_id:
        rev_info = spec.revision_info(requested_revision)
        release_id = f"{rev_info.release_prefix}-v1"
    is_subset = bool(job.get("is_subset", False))
    subset_label_raw = str(job.get("subset_label") or "").strip()
    subset_label: str | None = (
        subset_label_raw if (is_subset and subset_label_raw) else None
    )

    policy_doc: dict[str, Any] = {
        "rules": [
            {
                "id": f"{spec.id}_verifier_contract",
                "class": "agent_policy",
                "text": (
                    f"{spec.name} ({spec.upstream}@{requested_revision}) graded by "
                    f"{spec.grader_label}."
                ),
            }
        ]
    }

    scenarios_manifest: list[dict[str, Any]] = []
    personas: list[dict[str, Any]] = []
    task_docs: dict[str, list[Any]] = {}
    split_counter = {"train": 0, "validation": 0, "test": 0}
    suite_files: dict[str, bytes] = {
        str(k).lstrip("/"): v for k, v in runner_suite_files.items()
    }
    suite_files.setdefault("user_simulator/index.json", b"{}\n")

    tests_summary = (
        f"Verify {spec.name} task outcome via {spec.grader_label} ({spec.grader_kind})."
    )
    scenario_index: dict[str, str] = {}

    for tid in selected_task_ids:
        slug = safe_task_slug(tid)
        folder = f"scenarios/{slug}"
        scenario_rel = f"{folder}/scenario.json"
        t_spec = all_task_specs.get(tid)
        raw_split = str(getattr(t_spec, "split", "test") or "test")
        split_name = "validation" if raw_split == "dev" else raw_split
        if spec.default_splits.test_only or split_name not in split_counter:
            split_name = "test"
        split_counter[split_name] += 1

        prompt_text = str(getattr(t_spec, "prompt", "") or "").strip() or (
            f"{spec.name} task {tid} ({spec.upstream}@{requested_revision})"
        )
        scenarios_manifest.append(
            {
                "key": tid,
                "name": tid,
                "path": scenario_rel,
                "folder": folder,
                "origin": "base",
                "use_case": spec.domain,
                "split": split_name,
            }
        )
        scenario_index[tid] = scenario_rel
        task_docs[tid] = [prompt_text, tests_summary]
        personas.append(
            {
                "scenario_key": tid,
                "scenario_name": f"{spec.name} · {tid}",
                "name": spec.name,
                "situation": prompt_text,
                "outcome": tests_summary,
            }
        )
        # Preserve agent-safe scenario.json inside suite archive as well
        if scenario_rel in runner_env_files:
            suite_files[scenario_rel] = runner_env_files[scenario_rel]

    suite_files["scenarios/index.json"] = _canonical_json_bytes(scenario_index)

    raw_job_splits = job.get("splits")
    if isinstance(raw_job_splits, Mapping) and "test" in raw_job_splits:
        train_cnt = int(raw_job_splits.get("train", split_counter["train"]))
        val_cnt = int(raw_job_splits.get("validation", split_counter["validation"]))
        test_cnt = int(raw_job_splits.get("test", split_counter["test"]))
    else:
        train_cnt = split_counter["train"]
        val_cnt = split_counter["validation"]
        test_cnt = split_counter["test"]
    test_only = bool(
        job["test_only"]
        if "test_only" in job and job["test_only"] is not None
        else (train_cnt == 0)
    )
    if spec.default_splits.test_only:
        test_only = True
        train_cnt = 0
    rl_allowed = not test_only
    splits_doc = {
        "train": train_cnt,
        "validation": val_cnt,
        "test": test_cnt,
        "test_only": test_only,
        "rl_allowed": rl_allowed,
    }

    fixture_digest_val = str(raw_parity_summary.get("fixture_digest") or source_digest)
    if not _SHA256_DIGEST_RE.match(fixture_digest_val):
        fixture_digest_val = source_digest
    parity_summary: dict[str, Any] = {
        "is_matched": True,
        "matched": int(raw_parity_summary.get("matched", 0)),
        "total": int(raw_parity_summary.get("total", 0)),
        "known_failures": int(raw_parity_summary.get("known_failures", 1)),
        "known_failure_task": str(
            raw_parity_summary.get("known_failure_task") or spec.known_failure_task
        ),
        "known_failure_matched": True,
        "verification_mode": str(
            raw_parity_summary.get("verification_mode") or verification_mode
        ),
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "fixture_digest": fixture_digest_val,
    }

    pinning = _pinning_metadata(spec, repeats=repeats)
    determinism_meta = {
        "determinism": spec.determinism,
        "deterministic_checks": list(spec.deterministic_checks),
        "llm_judged_checks": list(spec.llm_judged_checks),
        "determinism_note": spec.determinism_note,
        "non_deterministic_pinning": pinning,
    }
    grader_doc = {
        "grader_kind": spec.grader_kind,
        "grader_label": spec.grader_label,
        "metric_name": spec.metric_name,
        "repeats": repeats,
        "runtime_config": dict(runtime_config),
        **determinism_meta,
    }
    upstream_total_tasks = (
        len(available_ids)
        if verification_mode == VERIFICATION_MODE_LIVE_WORLD_REPLAY
        else spec.upstream_total_tasks
    )
    benchmark_doc = {
        "benchmark_id": spec.id,
        "benchmark_name": spec.name,
        "release_id": release_id,
        "category": spec.category,
        "runner_kind": spec.runner_kind,
        "upstream": spec.upstream,
        "upstream_url": spec.upstream_url,
        "upstream_revision": requested_revision,
        "upstream_total_tasks": upstream_total_tasks,
        "license": spec.license,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "splits": splits_doc,
        "test_only": test_only,
        "rl_allowed": rl_allowed,
        "rl_message": TEST_ONLY_RL_MESSAGE if test_only else RL_TRAIN_SPLIT_MESSAGE,
        **grader_doc,
        "parity": parity_summary,
    }

    # Preserve runner_env_files (world/* + scenarios/*) intact without mutating checksummed world files!
    env_files: dict[str, bytes] = {
        "tools.json": _canonical_json_bytes(tools_doc),
        "policy.json": _canonical_json_bytes(policy_doc),
        "grader.json": _canonical_json_bytes(grader_doc),
        "benchmark.json": _canonical_json_bytes(benchmark_doc),
        **{
            str(k).lstrip("/"): v
            for k, v in runner_env_files.items()
            if str(k).lstrip("/") != "release.json"
        },
    }
    env_manifest_core: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": release_id,
        "source": PUBLIC_BENCHMARK_SOURCE,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "is_locked": True,
        **benchmark_doc,
        "is_subset": is_subset,
        "subset_label": subset_label,
        "metadata": {
            "public_benchmark": True,
            "benchmark_id": spec.id,
            "release_id": release_id,
            "category": spec.category,
            "runner_kind": spec.runner_kind,
            "source_mode": source_mode,
            "world_runtime": world_runtime,
        },
    }
    env_manifest, env_archive_bytes = build_reproducible_release_tar_gz(
        "release.json", env_manifest_core, env_files
    )
    env_digest = str(env_manifest["digest"])

    proofs_doc = {
        "parity_proof": {
            "engine": BENCHMARK_GRADER_PROOF_ENGINE,
            "verification_mode": parity_summary["verification_mode"],
            "source_mode": parity_summary["source_mode"],
            "world_runtime": parity_summary["world_runtime"],
            "fixture_digest": parity_summary["fixture_digest"],
            "parity_matched": True,
            "matched": parity_summary["matched"],
            "total": parity_summary["total"],
            "known_failure_task": parity_summary["known_failure_task"],
            "known_failure_matched": True,
        }
    }
    suite_files["provision.json"] = _canonical_json_bytes({"personas": personas})
    suite_files["proofs.json"] = _canonical_json_bytes(proofs_doc)

    suite_manifest_core: dict[str, Any] = {
        "schema_version": SUITE_RELEASE_SCHEMA,
        "name": f"{release_id}-suite",
        "environment": {"digest": env_digest},
        "source": PUBLIC_BENCHMARK_SOURCE,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "benchmark_id": spec.id,
        "release_id": release_id,
        "upstream_revision": requested_revision,
        "is_subset": is_subset,
        "subset_label": subset_label,
        "scenarios": scenarios_manifest,
        "policy_profile": {},
    }
    suite_manifest, suite_archive_bytes = build_reproducible_release_tar_gz(
        "suite.json", suite_manifest_core, suite_files
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    env_archive_name = "environment_release.tar.gz"
    suite_archive_name = "suite_release.tar.gz"
    (output_dir / env_archive_name).write_bytes(env_archive_bytes)
    (output_dir / suite_archive_name).write_bytes(suite_archive_bytes)

    return {
        "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
        "status": "completed",
        "action": "seal",
        "benchmark_id": spec.id,
        "upstream_revision": requested_revision,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "verification_mode": verification_mode,
        "source_digest": source_digest,
        "loaded_split_counts": loaded_split_counts,
        "environment_archive": env_archive_name,
        "suite_archive": suite_archive_name,
        "environment_manifest": env_manifest,
        "suite_manifest": suite_manifest,
        "tools": tools_doc,
        "policy": policy_doc,
        "personas": personas,
        "task_docs": task_docs,
        "selected_task_ids": selected_task_ids,
        "splits": splits_doc,
        "test_only": test_only,
        "upstream_total_tasks": upstream_total_tasks,
        "tasks_count": len(selected_task_ids),
        "parity_summary": parity_summary,
        "failure": None,
    }


# --- Action: parity ------------------------------------------------------------------


def execute_parity_action(job: Mapping[str, Any]) -> dict[str, Any]:
    """Execute ``action="parity"`` and return the ``futureagi.benchmark-job-result.v1`` dict."""
    benchmark_id = str(job.get("benchmark_id") or "").strip()
    if not benchmark_id:
        raise BenchmarkEntrypointError(
            "invalid_benchmark_job", "benchmark_id is required"
        )
    spec = get_public_benchmark(benchmark_id)

    repeats = int(job.get("repeats") or spec.default_repeats)
    raw_runtime_cfg = job.get("runtime_config")
    runtime_config = {
        **dict(spec.default_runtime_config),
        **(dict(raw_runtime_cfg) if isinstance(raw_runtime_cfg, Mapping) else {}),
    }
    raw_upstream_cfg = job.get("upstream_runtime_config")
    upstream_runtime_config = (
        dict(raw_upstream_cfg)
        if isinstance(raw_upstream_cfg, Mapping) and raw_upstream_cfg
        else dict(spec.upstream_runtime_config)
    )
    requested_revision = (
        str(job.get("upstream_revision") or "").strip() or spec.default_revision
    )
    sample_size = int(job.get("sample_size") or 10)
    allow_revision_mismatch = bool(job.get("allow_revision_mismatch", False))

    if _is_self_contained_runner_spec(spec):
        return _execute_self_contained_parity(
            spec,
            job,
            requested_revision=requested_revision,
            runtime_config=runtime_config,
            upstream_runtime_config=upstream_runtime_config,
            sample_size=sample_size,
            repeats=repeats,
            allow_revision_mismatch=allow_revision_mismatch,
        )

    source = _resolve_benchmark_source(spec.id, job)
    pinning = _pinning_metadata(spec, repeats=repeats)

    if source is not None:
        revision = _verify_source_revision(
            spec,
            source,
            requested_revision,
            allow_revision_mismatch=allow_revision_mismatch,
        )
        live = run_live_upstream_parity(
            spec.id,
            source=source,
            runtime_config=runtime_config,
            upstream_runtime_config=upstream_runtime_config,
            sample_size=sample_size,
        )
        rows = [
            {
                "task": str(r["task"]),
                "upstream": str(r["upstream"]),
                "hosted": str(r["hosted"]),
                "match": bool(r["match"]),
                "known_failure": bool(r.get("known_failure")),
            }
            for r in (live.get("rows") or ())
        ]
        mismatch = live.get("mismatch")
        matched = int(live.get("matched", 0))
        total = int(live.get("total", len(rows)))
        known_failures = int(live.get("known_failures", 0))
        known_failure_matched = bool(live.get("known_failure_matched", False))
        known_failure_task = str(
            live.get("known_failure_task") or spec.known_failure_task
        )
        is_matched = bool(
            total > 0
            and matched == total
            and known_failures >= 1
            and known_failure_matched
            and mismatch is None
        )
        loaded_split_counts = {
            str(k): int(v) for k, v in (live.get("loaded_split_counts") or {}).items()
        }
        world_runtime = (
            str(live["world_runtime"]) if live.get("world_runtime") else None
        )
        source_mode = str(live.get("source_mode") or source.source_mode)
        fixture_digest = str(live.get("fixture_digest") or source.source_digest)
        verification_mode = VERIFICATION_MODE_LIVE_WORLD_REPLAY

        parity_report: dict[str, Any] = {
            "benchmark_id": spec.id,
            "upstream_revision": revision,
            "matched": matched,
            "total": total,
            "is_matched": is_matched,
            "known_failures": known_failures,
            "known_failure_task": known_failure_task,
            "known_failure_matched": known_failure_matched,
            "reference_agent": REFERENCE_AGENT_NAME,
            "verification_mode": verification_mode,
            "source_mode": source_mode,
            "world_runtime": world_runtime,
            "fixture_digest": fixture_digest,
            "loaded_split_counts": loaded_split_counts,
            "rows": rows,
            "mismatch": mismatch,
            "determinism": spec.determinism,
            "deterministic_checks": list(spec.deterministic_checks),
            "llm_judged_checks": list(spec.llm_judged_checks),
            "determinism_note": spec.determinism_note,
            "non_deterministic_pinning": pinning,
        }
        return {
            "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
            "status": "completed",
            "action": "parity",
            "benchmark_id": spec.id,
            "upstream_revision": revision,
            "source_mode": source_mode,
            "world_runtime": world_runtime,
            "verification_mode": verification_mode,
            "source_digest": source.source_digest,
            "loaded_split_counts": loaded_split_counts,
            "parity_report": parity_report,
            "failure": None,
        }

    # Bundled pinned reference trajectory replay (Terminal-Bench or offline fallback)
    report = verify_benchmark_parity(
        spec.id,
        runtime_config=runtime_config,
        upstream_revision=requested_revision,
        reference_agent=REFERENCE_AGENT_NAME,
        use_live_upstream=False,
    )
    rows = [r.to_dict() for r in report.rows]
    mismatch = report.mismatch.to_dict() if report.mismatch is not None else None
    if mismatch is None:
        mismatch = _detect_live_config_drift(runtime_config, upstream_runtime_config)

    known_failure_task = next(
        (str(r.task) for r in report.rows if r.known_failure),
        spec.known_failure_task,
    )
    is_matched = bool(
        report.total > 0
        and report.matched == report.total
        and report.known_failures >= 1
        and report.known_failure_matched
        and mismatch is None
    )
    loaded_split_counts = {
        "train": spec.default_splits.train,
        "validation": spec.default_splits.validation,
        "test": spec.default_splits.test,
    }
    parity_report = {
        "benchmark_id": spec.id,
        "upstream_revision": report.upstream_revision,
        "matched": report.matched,
        "total": report.total,
        "is_matched": is_matched,
        "known_failures": report.known_failures,
        "known_failure_task": known_failure_task,
        "known_failure_matched": report.known_failure_matched,
        "reference_agent": REFERENCE_AGENT_NAME,
        "verification_mode": VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY,
        "source_mode": SOURCE_MODE_BUNDLED_REFERENCE_FIXTURES,
        "world_runtime": None,
        "fixture_digest": report.fixture_digest,
        "loaded_split_counts": loaded_split_counts,
        "rows": rows,
        "mismatch": mismatch,
        "determinism": spec.determinism,
        "deterministic_checks": list(spec.deterministic_checks),
        "llm_judged_checks": list(spec.llm_judged_checks),
        "determinism_note": spec.determinism_note,
        "non_deterministic_pinning": pinning,
    }
    return {
        "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
        "status": "completed",
        "action": "parity",
        "benchmark_id": spec.id,
        "upstream_revision": report.upstream_revision,
        "source_mode": SOURCE_MODE_BUNDLED_REFERENCE_FIXTURES,
        "world_runtime": None,
        "verification_mode": VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY,
        "source_digest": report.fixture_digest,
        "loaded_split_counts": loaded_split_counts,
        "parity_report": parity_report,
        "failure": None,
    }


# --- Action: seal --------------------------------------------------------------------


def _build_upstream_verifier_doc(
    spec: BenchmarkSpec,
    task: UpstreamTaskSpec,
    domain_bundle: LoadedTauBenchDomain | LoadedTau2Domain,
    *,
    tau2_runner: Tau2BenchWorldRunner | None = None,
) -> tuple[str, dict[str, Any]]:
    if isinstance(domain_bundle, LoadedTauBenchDomain):
        expected_db_hash = compute_tau_bench_expected_db_hash(domain_bundle, task)
        base = task.to_verifier_dict(
            expected_db_hash=str(expected_db_hash),
            db_hash_algorithm=DB_HASH_ALGO_TAU_BENCH,
        )
        verifier_doc: dict[str, Any] = {
            **base,
            "task_id": task.task_id,
            "grader_kind": spec.grader_kind,
            "expected_db_hash": str(expected_db_hash),
            "expected_user_db_hash": None,
            "db_hash_algorithm": DB_HASH_ALGO_TAU_BENCH,
            "gold_actions": copy.deepcopy(list(task.gold_actions)),
            "expected_outputs": list(task.expected_outputs),
            "required_actions": [],
            "required_assertions": [],
            "env_assertions": [],
            "reward_basis": ["DB", "COMMUNICATE"],
        }
        tests_summary = "Verify upstream τ-bench consistent_hash final DB state and required outputs."
        return tests_summary, verifier_doc

    # τ²-bench dual-control held-out ground truth
    expected_db_hash: str | None = None
    expected_user_db_hash: str | None = None
    if tau2_runner is not None:
        gt = tau2_runner.expected_ground_truth(task.task_id)
        expected_db_hash = gt.get("expected_db_hash")
        expected_user_db_hash = gt.get("expected_user_db_hash")
    else:
        gold_env = domain_bundle.env_factory()
        _apply_tau2_initial_state(
            gold_env,
            task.initial_state,
            tau2_models=domain_bundle.tau2_models,
        )
        _replay_tau2_gold_actions(gold_env, task.gold_actions, task_id=task.task_id)
        expected_db_hash = str(gold_env.get_db_hash())
        raw_uh = gold_env.get_user_db_hash()
        expected_user_db_hash = str(raw_uh) if raw_uh is not None else None

    reward_basis = [
        str(r) for r in (task.reward_basis or ("DB", "COMMUNICATE")) if str(r).strip()
    ]
    nl_assertions = [str(a) for a in task.nl_assertions]
    env_assertions = [dict(a) for a in task.env_assertions]
    gold_actions = copy.deepcopy(list(task.gold_actions))
    base = task.to_verifier_dict(
        expected_db_hash=expected_db_hash,
        expected_user_db_hash=expected_user_db_hash,
        db_hash_algorithm=DB_HASH_ALGO_TAU2,
    )
    verifier_doc = {
        **base,
        "task_id": task.task_id,
        "grader_kind": spec.grader_kind,
        "expected_db_hash": expected_db_hash,
        "expected_user_db_hash": expected_user_db_hash,
        "db_hash_algorithm": DB_HASH_ALGO_TAU2,
        "gold_actions": gold_actions,
        "expected_outputs": list(task.expected_outputs),
        "required_actions": gold_actions,
        "required_assertions": nl_assertions,
        "nl_assertions": nl_assertions,
        "env_assertions": env_assertions,
        "reward_basis": reward_basis or ["DB", "COMMUNICATE"],
    }
    tests_summary = (
        "Verify τ²-bench dual-control DB hash, user DB hash, required actions, "
        "env assertions, communication checks, and pinned NL assertions."
    )
    return tests_summary, verifier_doc


def execute_seal_action(job: Mapping[str, Any], output_dir: Path) -> dict[str, Any]:
    """Execute ``action="seal"``, writing reproducible archives + ``result.json`` metadata."""
    benchmark_id = str(job.get("benchmark_id") or "").strip()
    if not benchmark_id:
        raise BenchmarkEntrypointError(
            "invalid_benchmark_job", "benchmark_id is required"
        )
    spec = get_public_benchmark(benchmark_id)

    repeats = int(job.get("repeats") or spec.default_repeats)
    raw_runtime_cfg = job.get("runtime_config")
    runtime_config = {
        **dict(spec.default_runtime_config),
        **(dict(raw_runtime_cfg) if isinstance(raw_runtime_cfg, Mapping) else {}),
    }
    requested_revision = (
        str(job.get("upstream_revision") or "").strip() or spec.default_revision
    )
    allow_revision_mismatch = bool(job.get("allow_revision_mismatch", False))
    expected_source_digest = job.get("expected_source_digest")
    raw_parity_summary = (
        dict(job["parity_summary"])
        if isinstance(job.get("parity_summary"), Mapping)
        else None
    )
    if (
        raw_parity_summary is None
        or raw_parity_summary.get("is_matched") is not True
        or raw_parity_summary.get("known_failure_matched") is not True
    ):
        raise BenchmarkEntrypointError(
            "parity_not_verified",
            "Cannot seal benchmark release without a verified matched parity_summary.",
        )

    if _is_self_contained_runner_spec(spec):
        return _execute_self_contained_seal(
            spec,
            job,
            output_dir,
            requested_revision=requested_revision,
            runtime_config=runtime_config,
            repeats=repeats,
            raw_parity_summary=raw_parity_summary,
            expected_source_digest=expected_source_digest,
            allow_revision_mismatch=allow_revision_mismatch,
        )

    source = _resolve_benchmark_source(spec.id, job)
    resolved_verification_mode = (
        VERIFICATION_MODE_LIVE_WORLD_REPLAY
        if source is not None
        else VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY
    )
    parity_verification_mode = str(
        raw_parity_summary.get("verification_mode") or ""
    ).strip()
    if (
        parity_verification_mode
        and parity_verification_mode != resolved_verification_mode
    ):
        raise BenchmarkEntrypointError(
            "verification_mode_mismatch",
            (
                f"Parity for {spec.id} ran with verification_mode={parity_verification_mode!r}, "
                f"but seal resolved verification_mode={resolved_verification_mode!r}; "
                "refusing to seal mismatched verification modes."
            ),
        )

    domain_bundle: LoadedTauBenchDomain | LoadedTau2Domain | None = None
    tau2_runner: Tau2BenchWorldRunner | None = None
    if source is not None:
        revision = _verify_source_revision(
            spec,
            source,
            requested_revision,
            allow_revision_mismatch=allow_revision_mismatch,
        )
        source_mode = str(source.source_mode)
        source_digest = str(source.source_digest)
        if expected_source_digest is not None:
            exp_digest = str(expected_source_digest).strip()
            if exp_digest and source_digest != exp_digest:
                raise BenchmarkEntrypointError(
                    "upstream_source_changed",
                    (
                        f"Upstream source digest drifted between parity verification "
                        f"({exp_digest}) and seal ({source_digest}); re-run parity first"
                    ),
                )
        domain_bundle = _load_domain_bundle(spec, source)
        loaded_split_counts = {
            str(k): int(v) for k, v in domain_bundle.split_counts.items()
        }
        verification_mode = VERIFICATION_MODE_LIVE_WORLD_REPLAY
        if isinstance(domain_bundle, LoadedTau2Domain):
            tau2_runner = Tau2BenchWorldRunner.from_domain_bundle(domain_bundle)
    else:
        revision = requested_revision
        spec.revision_info(revision)
        source_mode = SOURCE_MODE_BUNDLED_REFERENCE_FIXTURES
        trajectories, fixture_digest = load_reference_trajectories(spec, revision)
        source_digest = fixture_digest
        loaded_split_counts = {
            "train": spec.default_splits.train,
            "validation": spec.default_splits.validation,
            "test": spec.default_splits.test,
        }
        verification_mode = VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY
        ref_by_id = {t.task_id: t for t in trajectories}

    release_id = str(job.get("release_id") or "").strip()
    if not release_id:
        rev_info = spec.revision_info(revision)
        release_id = f"{rev_info.release_prefix}-v1"
    is_subset = bool(job.get("is_subset", False))
    subset_label_raw = str(job.get("subset_label") or "").strip()
    subset_label: str | None = (
        subset_label_raw if (is_subset and subset_label_raw) else None
    )
    task_selection_mode = str(job.get("task_selection_mode") or "all").strip()
    raw_selected_ids = job.get("selected_task_ids")
    requested_selected_ids: list[str] = (
        [str(t) for t in raw_selected_ids if str(t).strip()]
        if isinstance(raw_selected_ids, Sequence)
        and not isinstance(raw_selected_ids, (str, bytes))
        else []
    )

    upstream_task_index: dict[str, tuple[str, UpstreamTaskSpec]] = {}
    selected_task_objs: list[UpstreamTaskSpec] = []
    selected_task_ids: list[str] = []

    if domain_bundle is not None:
        splits_map = _upstream_tasks_by_split(spec, domain_bundle)
        for split_name, tasks in splits_map.items():
            for task_obj in tasks:
                if task_obj.task_id not in upstream_task_index:
                    upstream_task_index[task_obj.task_id] = (split_name, task_obj)

        aliases = dict(domain_bundle.task_aliases)
        task_selection_mode = str(job.get("task_selection_mode") or "").strip().lower()
        if requested_selected_ids:
            unresolved: list[str] = []
            seen_ids: set[str] = set()
            for raw_tid in requested_selected_ids:
                resolved_tid = (
                    raw_tid
                    if raw_tid in upstream_task_index
                    else aliases.get(raw_tid, raw_tid)
                )
                entry = upstream_task_index.get(resolved_tid)
                if entry is None:
                    # Also allow tasks present on domain_bundle.tasks_by_id outside base splits
                    fallback_task = domain_bundle.tasks_by_id.get(resolved_tid)
                    if fallback_task is None:
                        unresolved.append(raw_tid)
                        continue
                    entry = (fallback_task.split, fallback_task)
                    upstream_task_index[resolved_tid] = entry
                canonical_tid = entry[1].task_id
                if canonical_tid not in seen_ids:
                    seen_ids.add(canonical_tid)
                    selected_task_ids.append(canonical_tid)
                    selected_task_objs.append(entry[1])
            if unresolved:
                if task_selection_mode == "all":
                    selected_task_ids = []
                    selected_task_objs = []
                    for split_name in ("train", "validation", "test"):
                        for task_obj in splits_map[split_name]:
                            selected_task_ids.append(task_obj.task_id)
                            selected_task_objs.append(task_obj)
                else:
                    raise BenchmarkEntrypointError(
                        "unresolved_benchmark_tasks",
                        (
                            f"Selected task IDs could not be resolved against upstream {spec.id}: "
                            f"{unresolved[:10]}"
                            + (
                                f" (+{len(unresolved) - 10} more)"
                                if len(unresolved) > 10
                                else ""
                            )
                        ),
                    )
        else:
            for split_name in ("train", "validation", "test"):
                for task_obj in splits_map[split_name]:
                    selected_task_ids.append(task_obj.task_id)
                    selected_task_objs.append(task_obj)

        if not selected_task_ids:
            raise BenchmarkEntrypointError(
                "empty_task_selection",
                f"No benchmark tasks selected for {spec.id}",
            )

        world_runtime_val, raw_world_files = build_executable_world_files(
            domain_bundle,
            selected_tasks=selected_task_objs,
            upstream_revision=revision,
        )
        world_runtime: str | None = world_runtime_val
        executable_world_files: dict[str, bytes] = {
            str(rel_path).lstrip("/"): content
            for rel_path, content in raw_world_files.items()
            if str(rel_path).lstrip("/") != "release.json"
        }
        upstream_total_tasks = (
            len(domain_bundle.base_task_ids)
            if isinstance(domain_bundle, LoadedTau2Domain)
            and domain_bundle.base_task_ids
            else (
                len(splits_map["test"])
                if splits_map["test"]
                else len(upstream_task_index)
            )
        )
        ref_by_id = {}
    else:
        world_runtime = None
        executable_world_files = {}
        if requested_selected_ids:
            selected_task_ids = list(dict.fromkeys(requested_selected_ids))
        elif task_selection_mode == "subset":
            selected_task_ids = list(spec.reference_tasks or spec.task_ids()[:20])
        else:
            if not spec.default_splits.test_only:
                selected_task_ids = [*spec.train_task_ids(), *spec.task_ids()]
            else:
                selected_task_ids = list(spec.task_ids())
        upstream_total_tasks = spec.upstream_total_tasks

    tools_doc, policy_doc = _extract_tools_and_policy(
        spec, domain_bundle, executable_world_files
    )

    policy_ref = (
        "world/wiki.md"
        if "world/wiki.md" in executable_world_files
        else (
            "world/policy.md"
            if "world/policy.md" in executable_world_files
            else "policy.json"
        )
    )
    runtime_max_turns = runtime_config.get("max_turns")

    scenarios_manifest: list[dict[str, Any]] = []
    scenario_index: dict[str, str] = {}
    user_sim_index: dict[str, str] = {}
    verifier_index: dict[str, str] = {}
    personas: list[dict[str, Any]] = []
    task_docs: dict[str, list[Any]] = {}
    env_scenario_files: dict[str, bytes] = {}
    suite_files: dict[str, bytes] = {}

    split_counter = {"train": 0, "validation": 0, "test": 0}

    for task_id in selected_task_ids:
        slug = safe_task_slug(task_id)
        folder = f"scenarios/{slug}"
        scenario_rel = f"{folder}/scenario.json"
        user_sim_rel = f"user_simulator/scenarios/{slug}.json"
        verifier_rel = f"verifier/scenarios/{slug}.json"

        user_sim_extra: dict[str, Any] = {}
        initial_state: Any = None
        if domain_bundle is not None:
            split_name, task_obj = upstream_task_index[task_id]
            instruction = (task_obj.instruction or "").strip() or (
                f"{spec.name} task {task_id} ({spec.upstream}@{revision}): "
                f"resolve the user's {spec.domain} request according to policy."
            )
            tests_summary, verifier_doc = _build_upstream_verifier_doc(
                spec, task_obj, domain_bundle, tau2_runner=tau2_runner
            )
            if task_obj.user_id is not None:
                user_sim_extra["user_id"] = str(task_obj.user_id)
            if task_obj.persona is not None:
                user_sim_extra["persona"] = task_obj.persona
            if task_obj.ticket is not None:
                user_sim_extra["ticket"] = task_obj.ticket
            initial_state = task_obj.initial_state
        else:
            if not spec.default_splits.test_only and _is_bundled_train_task_id(
                spec, task_id
            ):
                split_name = "train"
            elif not spec.default_splits.test_only and _is_bundled_validation_task_id(
                spec, task_id
            ):
                split_name = "validation"
            else:
                split_name = "test"
            instruction, tests_summary, verifier_doc = (
                _bundled_task_instruction_and_verifier(
                    spec, revision, task_id, ref_by_id
                )
            )

        if split_name not in split_counter:
            split_name = "test"
        split_counter[split_name] += 1

        scenarios_manifest.append(
            {
                "key": task_id,
                "name": task_id,
                "path": scenario_rel,
                "folder": folder,
                "origin": "base",
                "use_case": spec.domain,
                "split": split_name,
            }
        )
        scenario_index[task_id] = scenario_rel
        user_sim_index[task_id] = user_sim_rel
        verifier_index[task_id] = verifier_rel
        task_docs[task_id] = [str(instruction), str(tests_summary)]
        personas.append(
            {
                "scenario_key": task_id,
                "scenario_name": f"{spec.name} · {task_id}",
                "name": spec.name,
                "situation": instruction,
                "outcome": tests_summary,
            }
        )

        # Agent-visible scenario.json in environment_release.tar.gz:
        # ZERO user-simulator script (instruction/persona/ticket) and ZERO held-out ground truth!
        env_scenario_payload: dict[str, Any] = {
            "task_id": task_id,
            "slug": slug,
            "name": task_id,
            "domain": spec.domain,
            "use_case": spec.domain,
            "split": split_name,
            "tests": str(tests_summary),
            "policy_ref": policy_ref,
        }
        if runtime_max_turns is not None:
            env_scenario_payload["max_turns"] = int(runtime_max_turns)
        env_scenario_files[scenario_rel] = _canonical_json_bytes(env_scenario_payload)

        # Sealed suite scenario.json in suite_release.tar.gz:
        # Canonical digest-covered source of truth with string instruction + string tests summary
        # (and still ZERO held-out verifier ground truth such as gold_actions / expected_outputs!).
        suite_scenario_payload: dict[str, Any] = {
            **env_scenario_payload,
            "instruction": str(instruction),
            "tests": str(tests_summary),
        }
        suite_files[scenario_rel] = _canonical_json_bytes(suite_scenario_payload)

        # Non-secret tau2 world setup (initial_state ONLY) in scenarios/<slug>/world_init.json
        if spec.id in _TAU2_BENCH_IDS and initial_state is not None:
            env_scenario_files[f"{folder}/world_init.json"] = _canonical_json_bytes(
                {
                    "task_id": task_id,
                    "slug": slug,
                    "domain": spec.domain,
                    "initial_state": initial_state,
                }
            )

        # User-simulator brief STRICTLY inside suite_release.tar.gz
        suite_files[user_sim_rel] = _canonical_json_bytes(
            {
                "task_id": task_id,
                "slug": slug,
                "domain": spec.domain,
                "split": split_name,
                "instruction": instruction,
                **user_sim_extra,
            }
        )

        # Held-out verifier ground truth STRICTLY inside suite_release.tar.gz
        suite_files[verifier_rel] = _canonical_json_bytes(verifier_doc)

    scenario_index_bytes = _canonical_json_bytes(scenario_index)
    env_scenario_files["scenarios/index.json"] = scenario_index_bytes
    suite_files["scenarios/index.json"] = scenario_index_bytes
    suite_files["user_simulator/index.json"] = _canonical_json_bytes(user_sim_index)
    suite_files["verifier/index.json"] = _canonical_json_bytes(verifier_index)

    # Resolve splits and test_only metadata honestly
    raw_job_splits = job.get("splits")
    if isinstance(raw_job_splits, Mapping) and "test" in raw_job_splits:
        train_cnt = int(raw_job_splits.get("train", split_counter["train"]))
        val_cnt = int(raw_job_splits.get("validation", split_counter["validation"]))
        test_cnt = int(raw_job_splits.get("test", split_counter["test"]))
    else:
        train_cnt = split_counter["train"]
        val_cnt = split_counter["validation"]
        test_cnt = split_counter["test"]
    test_only = bool(
        job["test_only"]
        if "test_only" in job and job["test_only"] is not None
        else (train_cnt == 0)
    )
    if spec.default_splits.test_only:
        test_only = True
        train_cnt = 0
    rl_allowed = not test_only
    splits_doc = {
        "train": train_cnt,
        "validation": val_cnt,
        "test": test_cnt,
        "test_only": test_only,
        "rl_allowed": rl_allowed,
    }

    # Build authoritative parity_summary and proofs.json (verified matched above)
    fixture_digest_val = str(raw_parity_summary.get("fixture_digest") or source_digest)
    if not _SHA256_DIGEST_RE.match(fixture_digest_val):
        fixture_digest_val = source_digest
    parity_summary: dict[str, Any] = {
        "is_matched": True,
        "matched": int(raw_parity_summary.get("matched", 0)),
        "total": int(raw_parity_summary.get("total", 0)),
        "known_failures": int(raw_parity_summary.get("known_failures", 1)),
        "known_failure_task": str(
            raw_parity_summary.get("known_failure_task") or spec.known_failure_task
        ),
        "known_failure_matched": True,
        "verification_mode": str(
            raw_parity_summary.get("verification_mode") or verification_mode
        ),
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "fixture_digest": fixture_digest_val,
    }

    pinning = _pinning_metadata(spec, repeats=repeats)
    determinism_meta = {
        "determinism": spec.determinism,
        "deterministic_checks": list(spec.deterministic_checks),
        "llm_judged_checks": list(spec.llm_judged_checks),
        "determinism_note": spec.determinism_note,
        "non_deterministic_pinning": pinning,
    }
    grader_doc = {
        "grader_kind": spec.grader_kind,
        "grader_label": spec.grader_label,
        "metric_name": spec.metric_name,
        "repeats": repeats,
        "runtime_config": dict(runtime_config),
        **determinism_meta,
    }
    benchmark_doc = {
        "benchmark_id": spec.id,
        "benchmark_name": spec.name,
        "release_id": release_id,
        "upstream": spec.upstream,
        "upstream_url": spec.upstream_url,
        "upstream_revision": revision,
        "upstream_total_tasks": upstream_total_tasks,
        "license": spec.license,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "splits": splits_doc,
        "test_only": test_only,
        "rl_allowed": rl_allowed,
        "rl_message": TEST_ONLY_RL_MESSAGE if test_only else RL_TRAIN_SPLIT_MESSAGE,
        **grader_doc,
        "parity": parity_summary,
    }

    # Combine environment archive files WITHOUT mutating world/* (preserves world/manifest_checksums.json!)
    env_files: dict[str, bytes] = {
        "tools.json": _canonical_json_bytes(tools_doc),
        "policy.json": _canonical_json_bytes(policy_doc),
        "grader.json": _canonical_json_bytes(grader_doc),
        "benchmark.json": _canonical_json_bytes(benchmark_doc),
        **executable_world_files,
        **env_scenario_files,
    }
    env_manifest_core: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": release_id,
        "source": PUBLIC_BENCHMARK_SOURCE,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "is_locked": True,
        **benchmark_doc,
        "is_subset": is_subset,
        "subset_label": subset_label,
        "metadata": {
            "public_benchmark": True,
            "benchmark_id": spec.id,
            "release_id": release_id,
            "source_mode": source_mode,
            "world_runtime": world_runtime,
        },
    }
    env_manifest, env_archive_bytes = build_reproducible_release_tar_gz(
        "release.json", env_manifest_core, env_files
    )
    env_digest = str(env_manifest["digest"])

    proofs_doc = {
        "parity_proof": {
            "engine": BENCHMARK_GRADER_PROOF_ENGINE,
            "verification_mode": parity_summary["verification_mode"],
            "source_mode": parity_summary["source_mode"],
            "world_runtime": parity_summary["world_runtime"],
            "fixture_digest": parity_summary["fixture_digest"],
            "parity_matched": True,
            "matched": parity_summary["matched"],
            "total": parity_summary["total"],
            "known_failure_task": parity_summary["known_failure_task"],
            "known_failure_matched": True,
        }
    }
    suite_files["provision.json"] = _canonical_json_bytes({"personas": personas})
    suite_files["proofs.json"] = _canonical_json_bytes(proofs_doc)

    suite_manifest_core: dict[str, Any] = {
        "schema_version": SUITE_RELEASE_SCHEMA,
        "name": f"{release_id}-suite",
        "environment": {"digest": env_digest},
        "source": PUBLIC_BENCHMARK_SOURCE,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "benchmark_id": spec.id,
        "release_id": release_id,
        "upstream_revision": revision,
        "is_subset": is_subset,
        "subset_label": subset_label,
        "scenarios": scenarios_manifest,
        "policy_profile": {},
    }
    suite_manifest, suite_archive_bytes = build_reproducible_release_tar_gz(
        "suite.json", suite_manifest_core, suite_files
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    env_archive_name = "environment_release.tar.gz"
    suite_archive_name = "suite_release.tar.gz"
    (output_dir / env_archive_name).write_bytes(env_archive_bytes)
    (output_dir / suite_archive_name).write_bytes(suite_archive_bytes)

    return {
        "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
        "status": "completed",
        "action": "seal",
        "benchmark_id": spec.id,
        "upstream_revision": revision,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "verification_mode": verification_mode,
        "source_digest": source_digest,
        "loaded_split_counts": loaded_split_counts,
        "environment_archive": env_archive_name,
        "suite_archive": suite_archive_name,
        "environment_manifest": env_manifest,
        "suite_manifest": suite_manifest,
        "tools": tools_doc,
        "policy": policy_doc,
        "personas": personas,
        "task_docs": task_docs,
        "selected_task_ids": selected_task_ids,
        "splits": splits_doc,
        "test_only": test_only,
        "upstream_total_tasks": upstream_total_tasks,
        "tasks_count": len(selected_task_ids),
        "parity_summary": parity_summary,
        "failure": None,
    }


# --- Job Loading & CLI Entrypoint ----------------------------------------------------


def load_benchmark_job_spec(job_path: Path) -> dict[str, Any]:
    """Read ``/work/job.json`` and extract ``metadata.benchmark_job`` (or standalone top-level job)."""
    if not job_path.is_file():
        raise BenchmarkEntrypointError(
            "job_file_missing", f"Benchmark job file does not exist: {job_path}"
        )
    try:
        raw = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkEntrypointError(
            "job_file_invalid", f"Failed to parse benchmark job JSON {job_path}: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise BenchmarkEntrypointError(
            "job_file_invalid", "Benchmark job JSON root must be an object"
        )

    metadata = raw.get("metadata")
    if isinstance(metadata, Mapping) and isinstance(
        metadata.get("benchmark_job"), Mapping
    ):
        spec = dict(metadata["benchmark_job"])
    elif isinstance(raw.get("benchmark_job"), Mapping):
        spec = dict(raw["benchmark_job"])
    elif (
        "action" in raw
        or "benchmark_id" in raw
        or raw.get("schema_version") == BENCHMARK_JOB_SCHEMA
    ):
        spec = dict(raw)
    else:
        raise BenchmarkEntrypointError(
            "benchmark_job_missing",
            "Job JSON does not contain metadata.benchmark_job or a standalone benchmark job object",
        )

    schema_version = spec.get("schema_version")
    if schema_version is not None and str(schema_version) != BENCHMARK_JOB_SCHEMA:
        raise BenchmarkEntrypointError(
            "unsupported_schema_version",
            f"Unsupported benchmark job schema_version {schema_version!r}; expected {BENCHMARK_JOB_SCHEMA!r}",
        )
    return spec


def run_benchmark_job(
    job_path: str | Path, output_dir: str | Path
) -> tuple[int, dict[str, Any]]:
    """Execute a benchmark job from disk and always write ``<output_dir>/result.json``."""
    out = Path(output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    result_path = out / "result.json"

    action_label: str | None = None
    benchmark_id_label: str | None = None
    upstream_revision_label: str | None = None
    try:
        job = load_benchmark_job_spec(Path(job_path).expanduser().resolve())
        action_label = str(job.get("action") or "").strip() or None
        benchmark_id_label = str(job.get("benchmark_id") or "").strip() or None
        upstream_revision_label = (
            str(job.get("upstream_revision") or "").strip() or None
        )

        if action_label == "parity":
            result = execute_parity_action(job)
        elif action_label == "seal":
            result = execute_seal_action(job, out)
        else:
            raise BenchmarkEntrypointError(
                "invalid_benchmark_action",
                f"Unsupported benchmark job action {action_label!r}; expected 'parity' or 'seal'",
            )
        result_path.write_text(
            json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return 0, result
    except BenchmarkEntrypointError as exc:
        err_result: dict[str, Any] = {
            "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
            "status": "failed",
            "action": action_label,
            "benchmark_id": benchmark_id_label,
            "upstream_revision": upstream_revision_label,
            "failure": {"code": exc.code, "message": exc.message},
        }
        result_path.write_text(
            json.dumps(err_result, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return 2, err_result
    except BenchError as exc:
        err_result = {
            "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
            "status": "failed",
            "action": action_label,
            "benchmark_id": benchmark_id_label,
            "upstream_revision": upstream_revision_label,
            "failure": {"code": "benchmark_error", "message": str(exc)},
        }
        result_path.write_text(
            json.dumps(err_result, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return 2, err_result
    except Exception:
        logger.exception("Unhandled error in hosted_benchmark_entrypoint")
        err_result = {
            "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
            "status": "failed",
            "action": action_label,
            "benchmark_id": benchmark_id_label,
            "upstream_revision": upstream_revision_label,
            "failure": {
                "code": "internal_error",
                "message": "Internal error during benchmark worker execution.",
            },
        }
        result_path.write_text(
            json.dumps(err_result, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return 2, err_result


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fi.alk.bench.hosted_benchmark_entrypoint",
        description="Execute a hosted E2B public benchmark parity or seal job.",
    )
    parser.add_argument(
        "--job",
        "--job-spec",
        dest="job",
        required=True,
        help="Path to /work/job.json (with metadata.benchmark_job) or standalone benchmark job JSON.",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Output directory where result.json (and sealed .tar.gz archives) will be written.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    exit_code, _ = run_benchmark_job(args.job, args.output)
    return exit_code


__all__ = [
    "BENCHMARK_GRADER_PROOF_ENGINE",
    "BENCHMARK_JOB_RESULT_SCHEMA",
    "BENCHMARK_JOB_SCHEMA",
    "ENVIRONMENT_RELEASE_SCHEMA",
    "REFERENCE_AGENT_NAME",
    "SOURCE_MODE_BUNDLED_REFERENCE_FIXTURES",
    "SUITE_RELEASE_SCHEMA",
    "VERIFICATION_MODE_LIVE_WORLD_REPLAY",
    "VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY",
    "BenchmarkEntrypointError",
    "build_reproducible_release_tar_gz",
    "execute_parity_action",
    "execute_seal_action",
    "load_benchmark_job_spec",
    "main",
    "release_manifest_digest",
    "resolve_tau2_bench_source",
    "resolve_tau_bench_source",
    "run_benchmark_job",
]


if __name__ == "__main__":
    sys.exit(main())
