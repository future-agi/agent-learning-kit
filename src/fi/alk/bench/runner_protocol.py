"""Shared benchmark runner protocol, registry, trusted verdicts, and pinned source resolution.

Defines the canonical cross-archetype runner interface implemented by all 5 ALK
benchmark runner families (stateful tool worlds, function calling, verifiable
reasoning & code, container shell, and repo-patch SWE) plus helpers for:

- Canonical ``futureagi.benchmark-verdict.v1`` verdict construction with recursive
  scrubbing of held-out verifier keys so ground truth can never leak.
- Fail-closed pinned upstream source resolution (local checkout, env var, or
  SHA-256-verified HTTPS archive extracted via ``upstream_tau``'s traversal/
  symlink/decompression-bomb-protected helpers) with honest offline fallback to
  ``bundled_reference_suite``.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import shutil
import tempfile
import threading
import urllib.error
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ._errors import BenchError
from .upstream_tau import (
    MAX_ARCHIVE_DOWNLOAD_BYTES,
    SOURCE_MODE_PINNED_ARCHIVE,
    SOURCE_MODE_UPSTREAM_CHECKOUT,
    _compute_tree_sha256,
    _normalize_expected_sha256,
    _open_pinned_https_url,
    _prepare_secure_cache_root,
    _validate_pinned_archive_url,
    _verify_cached_extract_dir,
    safe_extract_tar_gz,
    safe_extract_zip,
)
from .world_observation import bound_world_state

logger = logging.getLogger(__name__)

# --- Verification Mode & World Runtime Constants -------------------------------------

VERDICT_SCHEMA_VERSION = "futureagi.benchmark-verdict.v1"

VERIFICATION_MODE_LIVE_UPSTREAM = "live_upstream_world_replay"
VERIFICATION_MODE_BUNDLED_SUITE = "bundled_reference_suite"
SOURCE_MODE_BUNDLED_SUITE = "bundled_reference_suite"

WORLD_RUNTIME_FUNCTION_CALLING = "function_calling_world"
WORLD_RUNTIME_VERIFIABLE_REASONING = "verifiable_reasoning_world"
WORLD_RUNTIME_CONTAINER_SHELL = "container_shell_world"
WORLD_RUNTIME_SWE_REPO_PATCH = "swe_repo_patch_world"
WORLD_RUNTIME_HARBOR_BUNDLE = "harbor_bundle_world"
WORLD_RUNTIME_RETRO_SYNTHESIS = "retro_synthesis_world"
WORLD_RUNTIME_DISCRETE_EVENT_OPS = "discrete_event_ops_world"
WORLD_RUNTIME_STATEFUL_GAME = "stateful_game_world"
WORLD_RUNTIME_CARD_ARITHMETIC = "card_arithmetic_world"
WORLD_RUNTIME_NOTEBOOK_CELLS = "notebook_cells_world"
WORLD_RUNTIME_ENV_PACKAGE = "env_package_world"

RUNNER_KIND_STATEFUL_TOOL = "stateful_tool_world"
RUNNER_KIND_FUNCTION_CALLING = "function_calling"
RUNNER_KIND_VERIFIABLE_REASONING = "verifiable_reasoning"
RUNNER_KIND_CONTAINER_SHELL = "container_shell"
RUNNER_KIND_REPO_PATCH_SWE = "repo_patch_swe"
RUNNER_KIND_HARBOR_BUNDLE = "harbor_bundle"
RUNNER_KIND_RETRO_SYNTHESIS = "retro_synthesis"
RUNNER_KIND_DISCRETE_EVENT_OPS = "discrete_event_ops"
RUNNER_KIND_STATEFUL_GAME = "stateful_game"
RUNNER_KIND_CARD_ARITHMETIC = "card_arithmetic"
RUNNER_KIND_NOTEBOOK_CELLS = "notebook_cells"
RUNNER_KIND_ENV_PACKAGE = "env_package"

_VALID_GRADING_STATUSES: frozenset[str] = frozenset({"graded", "partial", "ungraded"})
_ALLOWED_VERDICT_EXTRA_FIELDS: frozenset[str] = frozenset(
    {
        "fail_to_pass_matched",
        "pass_to_pass_matched",
        "actions_matched",
        "outputs_matched",
    }
)

# Held-out verifier keys that must NEVER appear in agent-facing or verdict payloads.
_FORBIDDEN_VERDICT_DETAIL_KEYS: frozenset[str] = frozenset(
    {
        "expected_answer",
        "expected_calls",
        "expected_db_hash",
        "expected_flag",
        "expected_outputs",
        "expected_patch",
        "expected_state",
        "expected_user_db_hash",
        "gold_actions",
        "gold_answer",
        "gold_calls",
        "gold_code",
        "gold_message",
        "gold_patch",
        "gold_solution",
        "gold_trajectory",
        "ground_truth",
        "held_out_tests",
        "hidden_tests",
        "kf_answer",
        "kf_calls",
        "kf_code",
        "kf_patch",
        "known_failure",
        "oracle_command",
        "possible_answer",
        "required_calls",
        "secret_flag",
        "solution",
        "test_list",
        "test_patch",
        "verifier_ground_truth",
        "verifier_script",
        "verifier_spec",
    }
)


# --- Dataclasses & Protocols ---------------------------------------------------------


@dataclass(frozen=True)
class BenchmarkTaskSpec:
    """Agent-visible task descriptor exposed by any ALK benchmark runner."""

    task_id: str
    benchmark_id: str
    split: str = "test"
    prompt: str = ""
    domain: str = ""
    tools: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    known_failure: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "benchmark_id": self.benchmark_id,
            "split": self.split,
            "prompt": self.prompt,
            "domain": self.domain,
            "tools": [copy.deepcopy(t) for t in self.tools],
            "metadata": copy.deepcopy(dict(self.metadata)),
            "known_failure": bool(self.known_failure),
        }


@dataclass(frozen=True)
class EpisodeStepResult:
    """Result returned by a single tool invocation inside a benchmark episode."""

    output: str
    reward: float = 0.0
    finished: bool = False
    error: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "output": self.output,
            "reward": float(self.reward),
            "finished": bool(self.finished),
            "error": bool(self.error),
            "metadata": copy.deepcopy(dict(self.metadata)),
        }


@runtime_checkable
class BenchmarkEpisode(Protocol):
    """Stateful per-task episode opened by a ``BenchmarkRunnerProtocol``."""

    task: BenchmarkTaskSpec

    def get_prompt(self) -> str: ...

    def list_tools(self) -> list[dict[str, Any]]: ...

    def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult: ...

    def grade(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


@runtime_checkable
class BenchmarkRunnerProtocol(Protocol):
    """Canonical protocol implemented by all ALK multi-archetype benchmark runners."""

    runner_kind: str
    world_runtime: str
    benchmark_id: str
    domain: str
    upstream_revision: str
    grader_kind: str
    verification_mode: str
    source_mode: str

    @property
    def turns_used(self) -> int: ...

    @property
    def max_turns(self) -> int | None: ...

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
    ) -> BenchmarkRunnerProtocol: ...

    def list_splits(self) -> list[str]: ...

    def list_tasks(self, split: str = "test") -> list[BenchmarkTaskSpec]: ...

    def list_tools(
        self, task: BenchmarkTaskSpec | None = None
    ) -> list[dict[str, Any]]: ...

    def open_episode(self, task: BenchmarkTaskSpec | str) -> BenchmarkEpisode: ...

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any],
        verifier_spec: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]: ...

    def run_reference_parity(
        self,
        *,
        runtime_config: Mapping[str, Any] | None = None,
        upstream_runtime_config: Mapping[str, Any] | None = None,
        sample_size: int | None = None,
    ) -> dict[str, Any]: ...

    def close(self) -> None: ...


# --- Runner Registry -----------------------------------------------------------------

BENCHMARK_RUNNER_REGISTRY: dict[str, type[Any]] = {}
WORLD_RUNTIME_RUNNER_REGISTRY: dict[str, type[Any]] = {}

_REGISTRY_LOCK = threading.RLock()


def register_benchmark_runner(
    runner_kind: str,
    *,
    world_runtime: str | None = None,
    runner_cls: type[Any] | None = None,
) -> Any:
    """Register a benchmark runner class by ``runner_kind`` (and optional ``world_runtime``).

    Can be invoked directly with ``runner_cls=...`` or used as a class decorator::

        @register_benchmark_runner("function_calling", world_runtime="function_calling_world")
        class FunctionCallingBenchmarkRunner:
            ...
    """
    cleaned_kind = str(runner_kind).strip()
    if not cleaned_kind:
        raise BenchError("runner_kind must be a non-empty string")

    def _register(cls: type[Any]) -> type[Any]:
        if not isinstance(cls, type):
            raise BenchError(
                f"runner_cls for {cleaned_kind!r} must be a class, got {type(cls).__name__}"
            )
        resolved_world = (
            str(world_runtime).strip()
            if world_runtime is not None and str(world_runtime).strip()
            else str(getattr(cls, "world_runtime", "") or "").strip()
        )
        with _REGISTRY_LOCK:
            BENCHMARK_RUNNER_REGISTRY[cleaned_kind] = cls
            if resolved_world:
                WORLD_RUNTIME_RUNNER_REGISTRY[resolved_world] = cls
        return cls

    if runner_cls is not None:
        return _register(runner_cls)
    return _register


def _import_if_module_exists(module_name: str) -> Any | None:
    """Import ``module_name`` if its module file exists; fail loud on internal errors."""
    spec = importlib.util.find_spec(module_name)
    if spec is None:
        return None
    return importlib.import_module(module_name)


def ensure_default_runners_registered() -> None:
    """Lazily import and register all built-in ALK benchmark runner classes."""
    with _REGISTRY_LOCK:
        # Stateful tool worlds (tau-bench & tau2-bench)
        if RUNNER_KIND_STATEFUL_TOOL not in BENCHMARK_RUNNER_REGISTRY:
            from .tau_world_runner import (
                WORLD_RUNTIME_TAU2_BENCH,
                WORLD_RUNTIME_TAU_BENCH,
                Tau2BenchWorldRunner,
                TauBenchWorldRunner,
            )

            register_benchmark_runner(
                RUNNER_KIND_STATEFUL_TOOL,
                world_runtime=WORLD_RUNTIME_TAU2_BENCH,
                runner_cls=Tau2BenchWorldRunner,
            )
            register_benchmark_runner(
                WORLD_RUNTIME_TAU_BENCH,
                world_runtime=WORLD_RUNTIME_TAU_BENCH,
                runner_cls=TauBenchWorldRunner,
            )
            register_benchmark_runner(
                WORLD_RUNTIME_TAU2_BENCH,
                world_runtime=WORLD_RUNTIME_TAU2_BENCH,
                runner_cls=Tau2BenchWorldRunner,
            )

        # Runner 2: Function Calling (BFCL v3 & ToolBench)
        if RUNNER_KIND_FUNCTION_CALLING not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.function_calling")
            if mod is not None and hasattr(mod, "FunctionCallingBenchmarkRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_FUNCTION_CALLING,
                    world_runtime=WORLD_RUNTIME_FUNCTION_CALLING,
                    runner_cls=mod.FunctionCallingBenchmarkRunner,
                )

        # Runner 3: Verifiable Reasoning & Code
        if RUNNER_KIND_VERIFIABLE_REASONING not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.verifiable_reasoning")
            if mod is not None and hasattr(mod, "VerifiableReasoningBenchmarkRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_VERIFIABLE_REASONING,
                    world_runtime=WORLD_RUNTIME_VERIFIABLE_REASONING,
                    runner_cls=mod.VerifiableReasoningBenchmarkRunner,
                )

        # Runner 4: Container Shell (Terminal-Bench, OSWorld, Cybench)
        if RUNNER_KIND_CONTAINER_SHELL not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.container_shell")
            if mod is not None and hasattr(mod, "ContainerShellTaskRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_CONTAINER_SHELL,
                    world_runtime=WORLD_RUNTIME_CONTAINER_SHELL,
                    runner_cls=mod.ContainerShellTaskRunner,
                )

        # Runner 5: Repo-Patch SWE (SWE-bench Verified & SWE-bench Multilingual)
        if RUNNER_KIND_REPO_PATCH_SWE not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.repo_patch_swe")
            if mod is not None and hasattr(mod, "RepoPatchSWERunner"):
                register_benchmark_runner(
                    RUNNER_KIND_REPO_PATCH_SWE,
                    world_runtime=WORLD_RUNTIME_SWE_REPO_PATCH,
                    runner_cls=mod.RepoPatchSWERunner,
                )

        # Runner 6: Generic Harbor Task Bundle (SmolDataEnvs, Repo2RLEnv, etc.)
        if RUNNER_KIND_HARBOR_BUNDLE not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.harbor_bundle")
            if mod is not None and hasattr(mod, "HarborBundleTaskRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_HARBOR_BUNDLE,
                    world_runtime=WORLD_RUNTIME_HARBOR_BUNDLE,
                    runner_cls=mod.HarborBundleTaskRunner,
                )

        # Runner 7: Biochemistry / Retrosynthesis Oracle (RetroEnv, optional bench-chem)
        if RUNNER_KIND_RETRO_SYNTHESIS not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.retro")
            if mod is not None and hasattr(mod, "RetroSynthesisRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_RETRO_SYNTHESIS,
                    world_runtime=WORLD_RUNTIME_RETRO_SYNTHESIS,
                    runner_cls=mod.RetroSynthesisRunner,
                )

        # Runner 8: Discrete-Event Operations Simulation (PortSim / AirOps)
        if RUNNER_KIND_DISCRETE_EVENT_OPS not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.discrete_event")
            if mod is not None and hasattr(mod, "DiscreteEventOpsRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_DISCRETE_EVENT_OPS,
                    world_runtime=WORLD_RUNTIME_DISCRETE_EVENT_OPS,
                    runner_cls=mod.DiscreteEventOpsRunner,
                )

        # Runner 9: Lightweight Stateful Python Games (Wordle)
        if RUNNER_KIND_STATEFUL_GAME not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.game")
            if mod is not None and hasattr(mod, "StatefulGameRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_STATEFUL_GAME,
                    world_runtime=WORLD_RUNTIME_STATEFUL_GAME,
                    runner_cls=mod.StatefulGameRunner,
                )

        # Runner 10: Scott Wu Card-Arithmetic Exact Expression Math
        if RUNNER_KIND_CARD_ARITHMETIC not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.card_arithmetic")
            if mod is not None and hasattr(mod, "CardArithmeticRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_CARD_ARITHMETIC,
                    world_runtime=WORLD_RUNTIME_CARD_ARITHMETIC,
                    runner_cls=mod.CardArithmeticRunner,
                )

        # Runner 11: In-Sandbox Jupyter Notebook Cells Agent
        if RUNNER_KIND_NOTEBOOK_CELLS not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.bench.runners.notebook_cells")
            if mod is not None and hasattr(mod, "NotebookCellsRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_NOTEBOOK_CELLS,
                    world_runtime=WORLD_RUNTIME_NOTEBOOK_CELLS,
                    runner_cls=mod.NotebookCellsRunner,
                )

        # Runner 12: Packaged Python Environments (`python_wheel`)
        if RUNNER_KIND_ENV_PACKAGE not in BENCHMARK_RUNNER_REGISTRY:
            mod = _import_if_module_exists("fi.alk.envkit.runner")
            if mod is not None and hasattr(mod, "PackageTaskRunner"):
                register_benchmark_runner(
                    RUNNER_KIND_ENV_PACKAGE,
                    world_runtime=WORLD_RUNTIME_ENV_PACKAGE,
                    runner_cls=mod.PackageTaskRunner,
                )


def get_benchmark_runner_class(runner_kind: str) -> type[Any]:
    """Resolve a registered runner class by ``runner_kind`` or raise :class:`BenchError`."""
    ensure_default_runners_registered()
    cleaned = str(runner_kind).strip()
    with _REGISTRY_LOCK:
        cls = BENCHMARK_RUNNER_REGISTRY.get(cleaned)
    if cls is None:
        available = list_registered_runner_kinds()
        raise BenchError(
            f"unknown benchmark runner_kind {runner_kind!r}; registered kinds: {available}"
        )
    return cls


def get_world_runner_class(world_runtime: str) -> type[Any] | None:
    """Resolve a registered runner class by ``world_runtime``, or ``None`` if unregistered."""
    ensure_default_runners_registered()
    cleaned = str(world_runtime).strip()
    with _REGISTRY_LOCK:
        return WORLD_RUNTIME_RUNNER_REGISTRY.get(cleaned)


def list_registered_runner_kinds() -> tuple[str, ...]:
    """Return sorted tuple of all registered benchmark ``runner_kind`` identifiers."""
    ensure_default_runners_registered()
    with _REGISTRY_LOCK:
        return tuple(sorted(BENCHMARK_RUNNER_REGISTRY.keys()))


def create_benchmark_runner(runner_kind: str, **kwargs: Any) -> Any:
    """Instantiate a registered benchmark runner by ``runner_kind``."""
    cls = get_benchmark_runner_class(runner_kind)
    return cls(**kwargs)


# --- Canonical Trusted Verdict Builder -----------------------------------------------


def _sanitize_verdict_value(value: Any) -> Any:
    """Recursively scrub held-out verifier keys so ground truth never leaks into verdicts."""
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _FORBIDDEN_VERDICT_DETAIL_KEYS:
                continue
            cleaned[key_str] = _sanitize_verdict_value(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_verdict_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def build_trusted_verdict(
    *,
    grader_kind: str,
    benchmark_id: str,
    upstream_revision: str,
    task_id: str,
    passed: bool,
    reward: float | None = None,
    timed_out: bool = False,
    errored: bool = False,
    grading_status: str = "graded",
    nl_assertions_ungraded: bool = False,
    world_runtime: str = "",
    verification_mode: str = VERIFICATION_MODE_BUNDLED_SUITE,
    reason: str = "",
    turns_used: int = 0,
    max_turns: int | None = None,
    details: Mapping[str, Any] | None = None,
    extra_fields: Mapping[str, Any] | None = None,
    world_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical ``futureagi.benchmark-verdict.v1`` dict accepted by Platform.

    Recursively strips any held-out verifier keys from ``details`` so gold patches,
    expected answers, expected flags, or held-out test sources can never leak.
    ``extra_fields`` accepts ONLY whitelisted typed verdict fields.
    """
    status = str(grading_status or "graded").strip()
    if status not in _VALID_GRADING_STATUSES:
        raise BenchError(
            f"invalid grading_status {grading_status!r}; expected one of "
            f"{sorted(_VALID_GRADING_STATUSES)}"
        )

    passed_bool = bool(passed)
    if reward is None:
        resolved_reward = 1.0 if passed_bool else 0.0
    else:
        resolved_reward = float(reward)

    safe_details: dict[str, Any] = (
        _sanitize_verdict_value(dict(details)) if details is not None else {}
    )
    safe_reason = str(reason or "").strip()
    if len(safe_reason) > 2000:
        safe_reason = safe_reason[:1997] + "..."

    verdict: dict[str, Any] = {
        "schema_version": VERDICT_SCHEMA_VERSION,
        "grader_kind": str(grader_kind),
        "benchmark_id": str(benchmark_id),
        "upstream_revision": str(upstream_revision),
        "task_id": str(task_id),
        "passed": passed_bool,
        "reward": resolved_reward,
        "timed_out": bool(timed_out),
        "errored": bool(errored),
        "grading_status": status,
        "nl_assertions_ungraded": bool(nl_assertions_ungraded),
        "world_runtime": str(world_runtime),
        "verification_mode": str(verification_mode),
        "reason": safe_reason,
        "turns_used": int(turns_used),
        "max_turns": int(max_turns) if max_turns is not None else None,
        "details": safe_details,
    }
    if extra_fields is not None:
        for k, v in extra_fields.items():
            key_str = str(k)
            if key_str not in _ALLOWED_VERDICT_EXTRA_FIELDS:
                raise BenchError(
                    f"disallowed verdict extra_field {key_str!r}; allowed: "
                    f"{sorted(_ALLOWED_VERDICT_EXTRA_FIELDS)}"
                )
            verdict[key_str] = _sanitize_verdict_value(v)
    if world_state is not None:
        verdict["world_state"] = bound_world_state(
            _sanitize_verdict_value(dict(world_state))
        )
    return verdict


# --- Pinned Upstream Benchmark Directory Resolution ----------------------------------


def _sanitize_cache_slug(value: str) -> str:
    cleaned = "".join(c if c.isalnum() or c in "-_" else "_" for c in value).strip("_")
    return cleaned[:48] or "benchmark"


def resolve_pinned_benchmark_dir(
    benchmark_id: str,
    env_var: str,
    *,
    upstream_source_path: str | Path | None = None,
    pinned_archive_url: str | None = None,
    expected_sha256: str | None = None,
    cache_dir: str | Path | None = None,
    max_download_bytes: int = MAX_ARCHIVE_DOWNLOAD_BYTES,
) -> tuple[Path | None, str, str]:
    """Resolve a pinned upstream benchmark checkout/archive directory, or fall back honestly.

    Resolution priority:
    1. Explicit ``upstream_source_path`` (fails closed if missing).
    2. Environment variable ``env_var`` (fails closed if set to a missing path).
    3. Explicit ``pinned_archive_url`` + required ``expected_sha256`` downloaded over
       allowlisted HTTPS and extracted with ``upstream_tau``'s traversal/symlink/
       decompression-bomb protections (fails closed on bad URL, bad SHA-256, or unsafe
       archive; falls back honestly to ``bundled_reference_suite`` only on offline
       network errors).
    4. Honest fallback ``(None, "bundled_reference_suite", "bundled_reference_suite")``.
    """
    # 1. Explicit local checkout or dataset path
    if upstream_source_path is not None:
        resolved = Path(upstream_source_path).expanduser().resolve()
        if not resolved.exists():
            raise BenchError(
                f"explicit upstream_source_path for {benchmark_id!r} does not exist: {resolved}"
            )
        return (
            resolved,
            SOURCE_MODE_UPSTREAM_CHECKOUT,
            VERIFICATION_MODE_LIVE_UPSTREAM,
        )

    # 2. Environment variable local checkout / dataset path
    env_val = os.environ.get(env_var, "").strip() if env_var else ""
    if env_val:
        resolved = Path(env_val).expanduser().resolve()
        if not resolved.exists():
            raise BenchError(
                f"environment variable {env_var} for {benchmark_id!r} points to "
                f"non-existent path: {resolved}"
            )
        return (
            resolved,
            SOURCE_MODE_UPSTREAM_CHECKOUT,
            VERIFICATION_MODE_LIVE_UPSTREAM,
        )

    # 3. Pinned HTTPS archive URL + mandatory SHA-256 verification
    if pinned_archive_url is not None:
        url, pinned_ref = _validate_pinned_archive_url(pinned_archive_url)
        expected_hex = _normalize_expected_sha256(expected_sha256)
        default_cache = Path.home() / ".cache" / "fi_alk" / "pinned_benchmarks"
        cache_base = _prepare_secure_cache_root(
            cache_dir if cache_dir is not None else default_cache
        )
        marker_name = ".alk_archive_integrity.json"
        slug = _sanitize_cache_slug(benchmark_id)
        extract_dir = cache_base / f"{slug}-{expected_hex[:16]}"

        if _verify_cached_extract_dir(
            extract_dir, marker_name=marker_name, expected_hex=expected_hex
        ):
            return (
                extract_dir,
                SOURCE_MODE_PINNED_ARCHIVE,
                VERIFICATION_MODE_LIVE_UPSTREAM,
            )

        url_lower = url.lower()
        suffix = (
            ".zip"
            if (url_lower.endswith(".zip") or "/zip/" in url_lower)
            else ".tar.gz"
        )
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"alk_{slug}_", suffix=suffix, dir=str(cache_base)
        )
        tmp_archive = Path(tmp_name)
        try:
            os.close(fd)
            hasher = hashlib.sha256()
            downloaded_bytes = 0
            try:
                resp = _open_pinned_https_url(url, timeout=30)
            except urllib.error.HTTPError as exc:
                raise BenchError(
                    f"HTTP {exc.code} downloading pinned archive {url!r}: {exc.reason}"
                ) from exc
            except BenchError as exc:
                if "failed to download" in str(exc).lower():
                    logger.warning(
                        "Offline fallback for %s: could not download pinned archive %r (%s)",
                        benchmark_id,
                        url,
                        exc,
                    )
                    return (
                        None,
                        SOURCE_MODE_BUNDLED_SUITE,
                        VERIFICATION_MODE_BUNDLED_SUITE,
                    )
                raise
            except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
                logger.warning(
                    "Offline fallback for %s: could not download pinned archive %r (%s)",
                    benchmark_id,
                    url,
                    exc,
                )
                return (
                    None,
                    SOURCE_MODE_BUNDLED_SUITE,
                    VERIFICATION_MODE_BUNDLED_SUITE,
                )

            with resp, open(tmp_archive, "wb") as out_fp:
                while True:
                    try:
                        chunk = resp.read(65536)
                    except urllib.error.HTTPError as exc:
                        raise BenchError(
                            f"HTTP {exc.code} while reading pinned archive {url!r}: {exc.reason}"
                        ) from exc
                    except (
                        urllib.error.URLError,
                        ConnectionError,
                        TimeoutError,
                    ) as exc:
                        logger.warning(
                            "Offline fallback for %s: interrupted download for %r (%s)",
                            benchmark_id,
                            url,
                            exc,
                        )
                        return (
                            None,
                            SOURCE_MODE_BUNDLED_SUITE,
                            VERIFICATION_MODE_BUNDLED_SUITE,
                        )
                    if not chunk:
                        break
                    downloaded_bytes += len(chunk)
                    if downloaded_bytes > max_download_bytes:
                        raise BenchError(
                            f"pinned archive download exceeds size limit "
                            f"({max_download_bytes} bytes) for {url!r}"
                        )
                    hasher.update(chunk)
                    out_fp.write(chunk)

            actual_hex = hasher.hexdigest()
            if actual_hex != expected_hex:
                raise BenchError(
                    f"pinned archive SHA-256 mismatch for {url!r}: "
                    f"expected {expected_hex}, got {actual_hex}"
                )

            staging_dir = Path(
                tempfile.mkdtemp(prefix=f".staging-{slug}-", dir=str(cache_base))
            )
            try:
                os.chmod(staging_dir, 0o700)
                if suffix == ".zip":
                    safe_extract_zip(tmp_archive, staging_dir)
                else:
                    safe_extract_tar_gz(tmp_archive, staging_dir)
                tree_sha = _compute_tree_sha256(staging_dir)
                (staging_dir / marker_name).write_text(
                    json.dumps(
                        {
                            "archive_sha256": expected_hex,
                            "source_digest": f"sha256:{expected_hex}",
                            "tree_sha256": tree_sha,
                            "pinned_ref": pinned_ref,
                            "benchmark_id": benchmark_id,
                        },
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                if not _verify_cached_extract_dir(
                    staging_dir, marker_name=marker_name, expected_hex=expected_hex
                ):
                    raise BenchError(
                        f"staging archive integrity verification failed for {staging_dir}"
                    )
                try:
                    os.rename(str(staging_dir), str(extract_dir))
                except OSError as rename_exc:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    if not _verify_cached_extract_dir(
                        extract_dir,
                        marker_name=marker_name,
                        expected_hex=expected_hex,
                    ):
                        raise BenchError(
                            f"failed to atomically publish verified cache at {extract_dir}"
                        ) from rename_exc
            except Exception:
                if staging_dir.exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)
                raise
        finally:
            if tmp_archive.exists():
                tmp_archive.unlink(missing_ok=True)

        return (
            extract_dir,
            SOURCE_MODE_PINNED_ARCHIVE,
            VERIFICATION_MODE_LIVE_UPSTREAM,
        )

    # 4. Honest fallback to bundled reference suite
    return None, SOURCE_MODE_BUNDLED_SUITE, VERIFICATION_MODE_BUNDLED_SUITE


__all__ = [
    "BENCHMARK_RUNNER_REGISTRY",
    "RUNNER_KIND_CARD_ARITHMETIC",
    "RUNNER_KIND_CONTAINER_SHELL",
    "RUNNER_KIND_DISCRETE_EVENT_OPS",
    "RUNNER_KIND_ENV_PACKAGE",
    "RUNNER_KIND_FUNCTION_CALLING",
    "RUNNER_KIND_HARBOR_BUNDLE",
    "RUNNER_KIND_NOTEBOOK_CELLS",
    "RUNNER_KIND_REPO_PATCH_SWE",
    "RUNNER_KIND_RETRO_SYNTHESIS",
    "RUNNER_KIND_STATEFUL_GAME",
    "RUNNER_KIND_STATEFUL_TOOL",
    "RUNNER_KIND_VERIFIABLE_REASONING",
    "SOURCE_MODE_BUNDLED_SUITE",
    "VERDICT_SCHEMA_VERSION",
    "VERIFICATION_MODE_BUNDLED_SUITE",
    "VERIFICATION_MODE_LIVE_UPSTREAM",
    "WORLD_RUNTIME_CARD_ARITHMETIC",
    "WORLD_RUNTIME_CONTAINER_SHELL",
    "WORLD_RUNTIME_DISCRETE_EVENT_OPS",
    "WORLD_RUNTIME_ENV_PACKAGE",
    "WORLD_RUNTIME_FUNCTION_CALLING",
    "WORLD_RUNTIME_HARBOR_BUNDLE",
    "WORLD_RUNTIME_NOTEBOOK_CELLS",
    "WORLD_RUNTIME_RETRO_SYNTHESIS",
    "WORLD_RUNTIME_RUNNER_REGISTRY",
    "WORLD_RUNTIME_STATEFUL_GAME",
    "WORLD_RUNTIME_SWE_REPO_PATCH",
    "WORLD_RUNTIME_VERIFIABLE_REASONING",
    "BenchmarkEpisode",
    "BenchmarkRunnerProtocol",
    "BenchmarkTaskSpec",
    "EpisodeStepResult",
    "build_trusted_verdict",
    "create_benchmark_runner",
    "ensure_default_runners_registered",
    "get_benchmark_runner_class",
    "get_world_runner_class",
    "list_registered_runner_kinds",
    "register_benchmark_runner",
    "resolve_pinned_benchmark_dir",
]
