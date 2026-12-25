"""Post-seal pass@k solvability filter for CUA environments (Decision 4).

Samples ``per_category`` sealed scenarios per ``fi.alk.splits.category(use_case)`` bucket,
runs ``k`` attempts of the privileged reference solver through ``run_frozen_bundle``, classifies
each sampled scenario as ``impossible`` (0/k), ``trivial`` (k/k), ``kept`` (0 < p < k), or
``ungraded`` (errored/unfinished), and writes ``generic-harness/procedural-coverage.json``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import tempfile
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fi.alk.splits import category as split_category

from .authoring_runtime_validation import _is_live_site_environment
from .contract import AgentContract
from .job import (
    HOSTED_JOB_PATH,
    HarnessExecutionManifestEntry,
    HarnessJob,
)
from .local_certified_runtime import (
    LocalCertifiedRunError,
    LocalCertifiedSink,
    run_frozen_bundle,
)
from .outbound import redact_outbound_text
from .scenario_source import ScenarioDocumentInvalid

logger = logging.getLogger(__name__)

PROCEDURAL_COVERAGE_SCHEMA_VERSION = "alk.pass-at-k-filter.v1"
PROCEDURAL_COVERAGE_FILE = "procedural-coverage.json"
DEFAULT_REFERENCE_MODEL = "vertex_ai/gemini-3.7-flash"
REFERENCE_SOLVER_PROMPT = (
    "You are the privileged reference solver verifying whether a browser/desktop task is "
    "solvable through the rendered user interface. Complete the user's task cleanly using only "
    "the offered surface tools and follow any reference plan provided."
)


def sample_solvability_scenarios(
    scenarios: Sequence[Mapping[str, Any]],
    *,
    suite_digest: str,
    per_category: int = 2,
) -> list[str]:
    """Deterministically sample ``per_category`` scenario keys per category using ``sha256(suite_digest + key)``."""
    if per_category < 1:
        return []
    grouped: dict[str, list[str]] = defaultdict(list)
    for item in scenarios:
        key = str(item.get("scenario_key") or item.get("name") or "").strip()
        if not key:
            continue
        cat = split_category(item.get("use_case"))
        if key not in grouped[cat]:
            grouped[cat].append(key)

    def _rank(key: str) -> str:
        return hashlib.sha256(f"{suite_digest}{key}".encode("utf-8")).hexdigest()

    ordered_cats = sorted(grouped, key=lambda c: (c == "", c))
    selected: list[str] = []
    for cat in ordered_cats:
        ranked = sorted(grouped[cat], key=_rank)
        selected.extend(ranked[:per_category])
    return selected


def classify_scenario_receipts(
    receipts: Sequence[Any],
    *,
    k: int,
) -> dict[str, Any]:
    """Classify one scenario's ``k`` trial receipts into impossible / trivial / kept / ungraded."""
    if len(receipts) < k or any(
        getattr(r, "status", None) == "errored" for r in receipts
    ):
        passes = sum(1 for r in receipts if getattr(r, "status", None) == "passed")
        return {"passes": passes, "attempts": len(receipts), "verdict": "ungraded"}
    considered = list(receipts[:k])
    passes = sum(1 for r in considered if getattr(r, "status", None) == "passed")
    if passes == 0:
        verdict = "impossible"
    elif passes >= k:
        verdict = "trivial"
    else:
        verdict = "kept"
    return {"passes": passes, "attempts": k, "verdict": verdict}


def build_coverage_report(
    sampled_keys: Sequence[str],
    receipts_by_key: Mapping[str, Sequence[Any]],
    *,
    k: int,
) -> dict[str, Any]:
    """Build the ``procedural-coverage.json`` payload compatible with Platform & BrowserSitesCard."""
    scenarios_map: dict[str, dict[str, Any]] = {}
    kept_count = 0
    impossible_keys: list[str] = []
    trivial_keys: list[str] = []
    ungraded_count = 0

    for key in sampled_keys:
        entry = classify_scenario_receipts(receipts_by_key.get(key, ()), k=k)
        scenarios_map[key] = entry
        verdict = entry["verdict"]
        if verdict == "kept":
            kept_count += 1
        elif verdict == "impossible":
            impossible_keys.append(key)
        elif verdict == "trivial":
            trivial_keys.append(key)
        else:
            ungraded_count += 1

    evaluated = len(sampled_keys)
    return {
        "schema_version": PROCEDURAL_COVERAGE_SCHEMA_VERSION,
        "k": k,
        "total_variants": evaluated,
        "total_evaluated": evaluated,
        "kept_count": kept_count,
        "dropped_impossible_count": len(impossible_keys),
        "dropped_too_hard_count": 0,
        "dropped_trivial_count": len(trivial_keys),
        "dropped_ungraded_count": ungraded_count,
        "splits": {},
        "excluded": impossible_keys,
        "rl_excluded": [*impossible_keys, *trivial_keys],
        "scenarios": scenarios_map,
    }


def _load_bundle_scenarios_metadata(bundle_dir: Path) -> list[dict[str, Any]]:
    scenarios_dir = bundle_dir / "scenarios"
    if not scenarios_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for folder in sorted(scenarios_dir.iterdir()):
        doc_path = folder / "scenario.json"
        if not folder.is_dir() or not doc_path.is_file():
            continue
        try:
            doc = json.loads(doc_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            records.append(
                {
                    "scenario_key": str(
                        doc.get("scenario_key") or doc.get("name") or folder.name
                    ),
                    "use_case": doc.get("use_case") or "",
                }
            )
    return records


def _suite_digest_for(bundle_dir: Path, records: Sequence[Mapping[str, Any]]) -> str:
    manifest_path = bundle_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (
                isinstance(doc, dict)
                and isinstance(doc.get("digest"), str)
                and doc["digest"]
            ):
                return doc["digest"]
        except (OSError, ValueError):
            pass
    raw = "\n".join(sorted(str(r.get("scenario_key") or "") for r in records)).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _resolve_job_path(authoring: Path, job_path: Path | None) -> Path:
    if job_path is not None:
        return job_path
    for candidate in (
        authoring.parent / "job.json",
        authoring / "job.json",
        HOSTED_JOB_PATH,
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"job.json not found beside {authoring} or at {HOSTED_JOB_PATH}"
    )


def _clone_solvability_job(
    base_job: HarnessJob,
    sampled_keys: Sequence[str],
    *,
    k: int,
    model: str,
) -> tuple[HarnessJob, dict[str, str]]:
    """Clone ``base_job`` into a hosted_agent reference-solver job with ``execution_manifest``."""
    entries: list[dict[str, Any]] = []
    exec_to_scenario: dict[str, str] = {}
    for key in sampled_keys:
        for trial_index in range(1, k + 1):
            execution_key = f"{key}__t{trial_index}"
            exec_to_scenario[execution_key] = key
            entry = HarnessExecutionManifestEntry(
                execution_key=execution_key,
                scenario_key=key,
                scenario_id=f"solv-{key}",
                trial_index=trial_index,
                call_execution_id=f"solv-{key}-t{trial_index}",
            )
            entries.append(entry.model_dump(mode="json"))

    raw = base_job.model_dump(mode="json")
    raw["scenario_count"] = len(entries)
    raw["agent"] = {
        **dict(raw.get("agent") or {}),
        "connector": "hosted_agent",
        "config": {
            "name": "reference-solver",
            "instructions": REFERENCE_SOLVER_PROMPT,
            "model": model,
        },
    }
    raw["metadata"] = {
        **dict(raw.get("metadata") or {}),
        "reference_solver": True,
        "execution_manifest": entries,
    }
    return HarnessJob.model_validate(raw), exec_to_scenario


def _write_coverage(output_path: Path, payload: Mapping[str, Any]) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return output_path


def _format_runner_error(exc: Exception) -> str:
    if isinstance(exc, LocalCertifiedRunError):
        raw = f"{exc.domain}:{exc.code}: {exc}"
    else:
        raw = f"{type(exc).__name__}: {exc}"
    return redact_outbound_text(raw)[:500]


async def run_solvability(
    *,
    authoring: Path,
    source: Path,
    k: int = 4,
    per_category: int = 2,
    model: str = DEFAULT_REFERENCE_MODEL,
    budget_seconds: float = 1800.0,
    job_path: Path | None = None,
    runner: Callable[..., Awaitable[tuple[int, int]]] = run_frozen_bundle,
) -> dict[str, Any]:
    """Run pass@k reference-solver trials on sampled scenarios and write ``procedural-coverage.json``."""
    authoring_root = Path(authoring).resolve()
    source_root = Path(source).resolve()
    output_path = authoring_root / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    bundle_dir = authoring_root / "generic-harness" / "certified-bundle"
    if not bundle_dir.is_dir():
        bundle_dir = authoring_root / "environment-bundle"

    contract_path = bundle_dir / "contract.json"
    if not contract_path.is_file():
        contract_path = authoring_root / "contract.json"
    contract = AgentContract.model_validate_json(
        contract_path.read_text(encoding="utf-8")
    )

    resolved_job_path = _resolve_job_path(authoring_root, job_path)
    base_job = HarnessJob.model_validate_json(
        resolved_job_path.read_text(encoding="utf-8")
    )

    env_needs = list(getattr(contract, "environment_needs", ()) or ())
    if not env_needs:
        payload = {"skipped": "not_cua"}
        _write_coverage(output_path, payload)
        return payload

    if _is_live_site_environment(contract, base_job):
        payload = {"skipped": "live_site"}
        _write_coverage(output_path, payload)
        return payload

    records = _load_bundle_scenarios_metadata(bundle_dir)
    if not records:
        records = _load_bundle_scenarios_metadata(authoring_root)
    suite_digest = _suite_digest_for(bundle_dir, records)
    sampled_keys = sample_solvability_scenarios(
        records, suite_digest=suite_digest, per_category=per_category
    )
    if not sampled_keys:
        report = build_coverage_report([], {}, k=k)
        _write_coverage(output_path, report)
        return report

    solv_job, exec_to_scenario = _clone_solvability_job(
        base_job, sampled_keys, k=k, model=model
    )
    caught_exc: Exception | None = None
    runner_error: str | None = None
    with tempfile.TemporaryDirectory(
        prefix="alk-solvability-", dir=authoring_root.parent
    ) as raw_work:
        work = Path(raw_work)
        sink = LocalCertifiedSink(work / "run")
        task = asyncio.ensure_future(
            runner(
                solv_job,
                source=source_root,
                bundle_dir=bundle_dir,
                work=work,
                sink=sink,
            )
        )
        try:
            _done, pending = await asyncio.wait(
                {task},
                timeout=budget_seconds if budget_seconds > 0 else None,
            )
            if task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if (
                        not task.done()
                        or not task.cancelled()
                        or (
                            current is not None
                            and getattr(current, "cancelling", lambda: 0)() > 0
                        )
                    ):
                        raise
                    logger.warning(
                        "solvability budget exhausted after %.1fs; writing procedural-coverage.json from collected receipts",
                        budget_seconds,
                    )
                except Exception as exc:  # noqa: BLE001 - write coverage first, then fail loud if 0 graded
                    runner_error = _format_runner_error(exc)
                    caught_exc = exc
                    logger.warning(
                        "solvability runner cleanup failed after budget exhaustion; writing procedural-coverage.json from collected receipts",
                        exc_info=True,
                    )
                else:
                    logger.warning(
                        "solvability budget exhausted after %.1fs; writing procedural-coverage.json from collected receipts",
                        budget_seconds,
                    )
            else:
                try:
                    task.result()
                except ScenarioDocumentInvalid as exc:
                    # Deliberate compatibility with test_solvability.py: authored scenario
                    # document errors still produce procedural-coverage.json (with runner_error) and return.
                    runner_error = _format_runner_error(exc)
                    logger.warning(
                        "solvability runner stopped on invalid scenario document; writing procedural-coverage.json from collected receipts",
                        exc_info=True,
                    )
                except LocalCertifiedRunError as exc:
                    runner_error = _format_runner_error(exc)
                    caught_exc = exc
                    logger.warning(
                        "solvability runner stopped early; writing procedural-coverage.json from collected receipts",
                        exc_info=True,
                    )
                except Exception as exc:  # noqa: BLE001 - write coverage first, then fail loud if 0 graded
                    # Includes inner TimeoutError from provision/browser/desktop doors.
                    runner_error = _format_runner_error(exc)
                    caught_exc = exc
                    logger.error(
                        "solvability runner failed unexpectedly; writing procedural-coverage.json from collected receipts",
                        exc_info=True,
                    )
        except BaseException:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            raise

        receipts_by_key: dict[str, list[Any]] = defaultdict(list)
        for receipt in sink.receipts:
            exec_key = str(getattr(receipt, "scenario_key", "") or "")
            source_key = exec_to_scenario.get(exec_key, exec_key)
            receipts_by_key[source_key].append(receipt)

    report = build_coverage_report(sampled_keys, receipts_by_key, k=k)
    if runner_error is not None:
        report["runner_error"] = runner_error
    _write_coverage(output_path, report)
    graded_count = (
        report["kept_count"]
        + report["dropped_impossible_count"]
        + report["dropped_trivial_count"]
    )
    if caught_exc is not None and graded_count == 0:
        raise caught_exc
    return report


__all__ = [
    "DEFAULT_REFERENCE_MODEL",
    "PROCEDURAL_COVERAGE_FILE",
    "PROCEDURAL_COVERAGE_SCHEMA_VERSION",
    "REFERENCE_SOLVER_PROMPT",
    "build_coverage_report",
    "classify_scenario_receipts",
    "run_solvability",
    "sample_solvability_scenarios",
]
