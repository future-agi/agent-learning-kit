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
import os
import shutil
import stat
import tempfile
import typing
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fi.alk.splits import category as split_category

from .authoring_runtime_validation import _is_live_site_environment
from .contract import AgentContract
from .job import (
    HOSTED_JOB_PATH,
    FailureDomain,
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
_INHERITED_REFERENCE_MODEL_ENVS = (
    "ALK_HARNESS_MODEL",
    "SIMULATOR_LLM_MODEL",
    "ALK_VISUAL_JUDGE_MODEL",
)


def _normalize_vertex_gemini(raw: str) -> str:
    name = raw.strip()
    if "/" not in name and name.startswith("gemini-"):
        return f"vertex_ai/{name}"
    return name


def resolve_reference_model(
    explicit: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the reference-solver vision model for CUA solvability.

    Precedence:
      1. ``explicit`` (from ``--model`` or caller argument; validated up front)
      2. ``ALK_SOLVABILITY_MODEL`` (explicit solvability override; validated up front)
      3. ``ALK_HARNESS_MODEL`` / ``SIMULATOR_LLM_MODEL`` / ``ALK_VISUAL_JUDGE_MODEL``
         (normalized when bare ``gemini-*``, used when compatible with ``hosted_agent.Model``)
      4. ``DEFAULT_REFERENCE_MODEL`` fallback
    """
    from .hosted_agent import Model as HostedAgentModel

    allowed = frozenset(typing.get_args(HostedAgentModel))
    if explicit is not None and explicit.strip():
        candidate = _normalize_vertex_gemini(explicit)
        if candidate not in allowed:
            raise ValueError(
                f"Unsupported solvability reference model {explicit!r}; "
                f"allowed models: {', '.join(sorted(allowed))}"
            )
        return candidate

    env = os.environ if environ is None else environ
    raw_override = str(env.get("ALK_SOLVABILITY_MODEL") or "").strip()
    if raw_override:
        candidate = _normalize_vertex_gemini(raw_override)
        if candidate not in allowed:
            raise ValueError(
                f"Unsupported ALK_SOLVABILITY_MODEL {raw_override!r}; "
                f"allowed models: {', '.join(sorted(allowed))}"
            )
        return candidate

    for env_name in _INHERITED_REFERENCE_MODEL_ENVS:
        raw_val = str(env.get(env_name) or "").strip()
        if not raw_val:
            continue
        candidate = _normalize_vertex_gemini(raw_val)
        if candidate in allowed:
            return candidate

    return DEFAULT_REFERENCE_MODEL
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


class SolvabilityCoverageError(RuntimeError):
    """Raised when ``procedural-coverage.json`` is missing, malformed, mismatched, or fatally errored."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        domain: FailureDomain = FailureDomain.ENVIRONMENT,
    ) -> None:
        self.code = code
        self.message = message
        self.domain = domain
        super().__init__(message)


def _non_neg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _failure_domain_from_runner_error(runner_error: Any) -> FailureDomain:
    """Extract leading ``{domain}:`` prefix written by ``_format_runner_error``, defaulting to INFRASTRUCTURE."""
    if isinstance(runner_error, str):
        prefix = runner_error.split(":", 1)[0].strip().lower()
        for candidate in FailureDomain:
            if candidate.value == prefix:
                return candidate
    return FailureDomain.INFRASTRUCTURE


def is_solvability_coverage_failed(report: Mapping[str, Any] | None) -> bool:
    """Return True iff ``report`` carries the explicit ``runner_fatal`` marker written on fatal solvability crash."""
    return isinstance(report, Mapping) and report.get("runner_fatal") is True


def is_solvability_coverage_complete(
    report: Mapping[str, Any] | None,
    *,
    allow_skipped: bool = True,
) -> bool:
    """Return True iff ``report`` is a well-formed, non-fatal ``procedural-coverage.json`` payload."""
    if not isinstance(report, Mapping) or is_solvability_coverage_failed(report):
        return False
    skipped = report.get("skipped")
    if skipped in ("not_cua", "live_site"):
        return bool(allow_skipped)
    kept = _non_neg_int(report.get("kept_count"))
    impossible = _non_neg_int(report.get("dropped_impossible_count"))
    trivial = _non_neg_int(report.get("dropped_trivial_count"))
    raw_total = (
        report.get("total_evaluated")
        if "total_evaluated" in report
        else report.get("total_variants")
    )
    total = _non_neg_int(raw_total)
    raw_ungraded = report.get("dropped_ungraded_count", 0)
    ungraded = _non_neg_int(raw_ungraded)
    if (
        kept is None
        or impossible is None
        or trivial is None
        or total is None
        or ungraded is None
    ):
        return False
    graded = kept + impossible + trivial
    return total == 0 or graded > 0 or ungraded > 0


def verify_solvability_coverage(
    work_directory: Path,
    bundle_dir: Path,
    job: HarnessJob,
    *,
    require_present: bool = False,
) -> None:
    """Read-only solvability coverage gate for ``hosted_entrypoint.run_job``.

    - Always skips ``provided_bundle`` and ``simulation_only`` jobs.
    - When ``procedural-coverage.json`` is present and carries ``runner_fatal: True``, fails loud
      with the recorded failure domain (defaulting to ``FailureDomain.INFRASTRUCTURE``) even when
      ``require_present=False``.
    - When ``require_present=True`` (set by Platform on the entrypoint step iff ``cli solvability``
      was scheduled for this build), validates the contract with ``AgentContract`` +
      ``_is_live_site_environment`` and requires a well-formed, non-fatal, non-skipped
      ``procedural-coverage.json`` for every non-live CUA environment.
    """
    meta = getattr(job, "metadata", None)
    if isinstance(meta, Mapping) and (
        meta.get("provided_bundle") is True or meta.get("simulation_only") is True
    ):
        return

    cov_path = (
        Path(work_directory)
        / "authoring"
        / "generic-harness"
        / PROCEDURAL_COVERAGE_FILE
    )
    try:
        doc: dict[str, Any] | None = None
        if cov_path.is_file():
            try:
                parsed = json.loads(cov_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                if require_present:
                    raise SolvabilityCoverageError(
                        "solvability_coverage_invalid",
                        f"Unreadable {PROCEDURAL_COVERAGE_FILE}: {exc}",
                        domain=FailureDomain.ENVIRONMENT,
                    ) from exc
                logger.warning(
                    "ignoring unreadable non-required %s: %s", cov_path, exc
                )
                return
            if not isinstance(parsed, dict):
                if require_present:
                    raise SolvabilityCoverageError(
                        "solvability_coverage_invalid",
                        f"{PROCEDURAL_COVERAGE_FILE} must be a JSON object",
                        domain=FailureDomain.ENVIRONMENT,
                    )
                logger.warning(
                    "ignoring non-object non-required %s", cov_path
                )
                return
            doc = parsed
            if is_solvability_coverage_failed(doc):
                err_detail = redact_outbound_text(
                    str(doc.get("runner_error") or "unknown error")
                )[:500]
                raise SolvabilityCoverageError(
                    "solvability_coverage_failed",
                    f"Solvability failed with 0 graded scenarios: {err_detail}",
                    domain=_failure_domain_from_runner_error(doc.get("runner_error")),
                )

        if not require_present:
            return

        contract_path = Path(bundle_dir) / "contract.json"
        if not contract_path.is_file():
            contract_path = Path(work_directory) / "authoring" / "contract.json"
        try:
            contract = AgentContract.model_validate_json(
                contract_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise SolvabilityCoverageError(
                "solvability_coverage_contract_invalid",
                f"Cannot read or validate contract.json for solvability coverage check: {exc}",
                domain=FailureDomain.ENVIRONMENT,
            ) from exc

        env_needs = list(getattr(contract, "environment_needs", ()) or ())
        if not env_needs or _is_live_site_environment(contract, job):
            return

        if doc is None:
            raise SolvabilityCoverageError(
                "solvability_coverage_missing",
                f"Required {PROCEDURAL_COVERAGE_FILE} is missing at {cov_path}",
                domain=FailureDomain.ENVIRONMENT,
            )
        if doc.get("skipped") in ("not_cua", "live_site"):
            raise SolvabilityCoverageError(
                "solvability_coverage_mismatch",
                f"{PROCEDURAL_COVERAGE_FILE} was marked skipped ({doc.get('skipped')!r}) for a non-live CUA environment",
                domain=FailureDomain.ENVIRONMENT,
            )
        if not is_solvability_coverage_complete(doc, allow_skipped=False):
            raise SolvabilityCoverageError(
                "solvability_coverage_incomplete",
                f"{PROCEDURAL_COVERAGE_FILE} is incomplete or invalid",
                domain=FailureDomain.ENVIRONMENT,
            )
    except SolvabilityCoverageError:
        raise
    except Exception as exc:  # noqa: BLE001 - map RecursionError/EACCES cleanly into typed gate
        if require_present:
            raise SolvabilityCoverageError(
                "solvability_coverage_invalid",
                f"Failed to verify {PROCEDURAL_COVERAGE_FILE}: {type(exc).__name__}: {exc}",
                domain=FailureDomain.ENVIRONMENT,
            ) from exc
        logger.warning(
            "ignoring unexpected error reading non-required %s: %s", cov_path, exc
        )


_MAX_RUNNER_ERROR_CHARS = 2000
_MAX_PRESERVED_LOG_FILES = 64
_MAX_PRESERVED_LOG_DIRS = 128
_MAX_PRESERVED_LOG_DEPTH = 16
_MAX_PRESERVED_LOG_BYTES = 1024 * 1024


def _format_runner_error(exc: Exception) -> str:
    if isinstance(exc, LocalCertifiedRunError):
        raw = f"{exc.domain}:{exc.code}: {exc}"
    else:
        raw = f"{type(exc).__name__}: {exc}"
    cleaned = redact_outbound_text(raw)
    if len(cleaned) <= _MAX_RUNNER_ERROR_CHARS:
        return cleaned
    marker = " ... [truncated] ... "
    head = (_MAX_RUNNER_ERROR_CHARS - len(marker)) // 2
    tail = _MAX_RUNNER_ERROR_CHARS - len(marker) - head
    return f"{cleaned[:head]}{marker}{cleaned[-tail:]}"


def _preserve_failure_logs(src_root: Path, dst_root: Path) -> None:
    """Copy regular diagnostic artifacts (e.g. ``process-logs/*.log``) out of the temporary
    solvability work dir before cleanup, traversing strictly via ``dir_fd`` + ``O_NOFOLLOW``
    with ``O_NONBLOCK`` (never blocking on FIFOs, never following symlinks or multi-linked
    hardlinks, and never raising to mask the runner failure)."""
    dir_flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    file_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        root_fd = os.open(src_root, dir_flags)
    except OSError:
        return
    try:
        if dst_root.is_symlink():
            dst_root.unlink()
        elif dst_root.exists():
            shutil.rmtree(dst_root)
        copied = 0
        dirs_visited = 0

        def _walk_fd(cur_fd: int, rel_dir: Path, depth: int) -> None:
            nonlocal copied, dirs_visited
            if depth > _MAX_PRESERVED_LOG_DEPTH or dirs_visited >= _MAX_PRESERVED_LOG_DIRS:
                return
            dirs_visited += 1
            with os.scandir(cur_fd) as entries:
                names = sorted(entry.name for entry in entries)
            for name in names:
                if copied >= _MAX_PRESERVED_LOG_FILES:
                    return
                try:
                    info = os.lstat(name, dir_fd=cur_fd)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if (
                        depth >= _MAX_PRESERVED_LOG_DEPTH
                        or dirs_visited >= _MAX_PRESERVED_LOG_DIRS
                    ):
                        continue
                    try:
                        child_fd = os.open(name, dir_flags, dir_fd=cur_fd)
                    except OSError:
                        continue
                    try:
                        _walk_fd(child_fd, rel_dir / name, depth + 1)
                    finally:
                        os.close(child_fd)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                try:
                    fd = os.open(name, file_flags, dir_fd=cur_fd)
                except OSError:
                    continue
                try:
                    finfo = os.fstat(fd)
                    if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink != 1:
                        continue
                    if finfo.st_size > _MAX_PRESERVED_LOG_BYTES:
                        os.lseek(
                            fd, finfo.st_size - _MAX_PRESERVED_LOG_BYTES, os.SEEK_SET
                        )
                    data = os.read(fd, _MAX_PRESERVED_LOG_BYTES)
                finally:
                    os.close(fd)
                target = dst_root / rel_dir / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                copied += 1

        _walk_fd(root_fd, Path(), 0)
    except Exception as exc:  # noqa: BLE001 - diagnostic capture must never mask runner failure
        logger.warning("failed to preserve solvability failure logs: %s", exc)
    finally:
        os.close(root_fd)


async def run_solvability(
    *,
    authoring: Path,
    source: Path,
    k: int = 4,
    per_category: int = 2,
    model: str | None = None,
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

    caught_exc: Exception | None = None
    runner_error: str | None = None
    budget_exhausted = False
    receipts_by_key: dict[str, list[Any]] = defaultdict(list)
    resolved_model: str | None = None
    try:
        resolved_model = resolve_reference_model(model)
    except ValueError as exc:
        runner_error = _format_runner_error(exc)
        caught_exc = exc

    if resolved_model is not None:
        solv_job, exec_to_scenario = _clone_solvability_job(
            base_job, sampled_keys, k=k, model=resolved_model
        )
        with tempfile.TemporaryDirectory(
            prefix="alk-solvability-", dir=authoring_root.parent
        ) as raw_work:
            work = Path(raw_work)
            # Allow declared per-world users (svc-agent / svc-browser) to traverse into world dirs
            # without exposing directory listings; suppress OSError here so #1162 coverage writing is
            # never bypassed outside the runner try block.
            with contextlib.suppress(OSError):
                work.chmod(0o711)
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
                    budget_exhausted = True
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

            for receipt in sink.receipts:
                exec_key = str(getattr(receipt, "scenario_key", "") or "")
                source_key = exec_to_scenario.get(exec_key, exec_key)
                receipts_by_key[source_key].append(receipt)

            if caught_exc is not None or runner_error is not None or budget_exhausted:
                _preserve_failure_logs(
                    work / "run" / "generic-harness",
                    authoring_root / "generic-harness" / "solvability-logs",
                )

    report = build_coverage_report(sampled_keys, receipts_by_key, k=k)
    if runner_error is not None:
        report["runner_error"] = runner_error
    graded_count = (
        report["kept_count"]
        + report["dropped_impossible_count"]
        + report["dropped_trivial_count"]
    )
    is_fatal = caught_exc is not None and graded_count == 0
    if is_fatal:
        report["runner_fatal"] = True
    _write_coverage(output_path, report)
    if is_fatal:
        raise caught_exc
    return report


__all__ = [
    "DEFAULT_REFERENCE_MODEL",
    "PROCEDURAL_COVERAGE_FILE",
    "PROCEDURAL_COVERAGE_SCHEMA_VERSION",
    "REFERENCE_SOLVER_PROMPT",
    "SolvabilityCoverageError",
    "build_coverage_report",
    "classify_scenario_receipts",
    "is_solvability_coverage_complete",
    "is_solvability_coverage_failed",
    "resolve_reference_model",
    "run_solvability",
    "sample_solvability_scenarios",
    "verify_solvability_coverage",
]
