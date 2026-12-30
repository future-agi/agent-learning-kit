"""Hosted harness dispatch for executable public benchmark world releases.

Detects sealed ``tau_bench_world`` / ``tau2_bench_world`` releases, boots the
agent-facing runner with ``load_verifier=False`` (held-out verifier ground truth
is NEVER loaded into memory during the agent run!), wraps it in a closure-backed
:class:`AgentWorldFacade` with ZERO ``._runner`` attribute, optionally exposes
ONLY the loopback Agent Door of :class:`TauWorldToolServer`, sanitizes outbound
``benchmark_artifacts`` to the exact Platform serializer allowlist (omitting
large ``final_db`` / ``final_user_db`` payloads from wire receipts), and—when a
held-out suite verifier archive is present—computes the official
``benchmark_verdict`` inside the trusted E2B controller AFTER the agent exits,
emitting a graded :class:`ResultReceipt` (or neutral ``pending_grade`` when no
verifier archive was supplied) compatible with
:func:`fi.alk.harness.outbound.build_result_receipt`.
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import logging
import re
import tarfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fi.alk.bench._errors import BenchError
from fi.alk.bench.public_benchmarks import (
    TAU2_NL_JUDGE_PROMPT_DIGEST,
    grade_tau2_bench_task,
    grade_tau_bench_task,
)
from fi.alk.bench.tau_world_runner import (
    BENCHMARK_WORLD_RUNTIMES,
    TAU2_PINNED_NL_JUDGE_MODEL,
    WORLD_RUNTIME_TAU2_BENCH,
    WORLD_RUNTIME_TAU_BENCH,
    AgentWorldFacade,
    Tau2BenchWorldRunner,
    TauBenchWorldRunner,
    TauWorldToolServer,
    _apply_tau2_initial_state,
    _evaluate_tau2_env_assertions,
    _invoke_pinned_nl_judge,
    _replay_tau2_gold_actions,
    _try_live_pinned_nl_judge,
    load_benchmark_world_runner,
    load_verifier_ground_truth,
)
from fi.alk.bench.upstream_tau import (
    DB_HASH_ALGO_TAU2,
    DB_HASH_ALGO_TAU_BENCH,
    compute_upstream_tau_bench_db_hash,
    derive_banking_read_log_allowlist,
)

from . import user_files
from .hosted_scheduler import (
    Call,
    CallOutcome,
    CallSummary,
    ReceiptFailure,
    ResultReceipt,
    SubGoalResult,
)
from .judge import INCONCLUSIVE
from .outbound import format_rfc3339_millis

STATUS_PENDING_GRADE = "pending_grade"
_MAX_VERDICT_REASON_CHARS = 2000

logger = logging.getLogger(__name__)

# Exact keys accepted by Platform HarnessBenchmarkTrialArtifactsSerializer
# (env_assertion_checks is strictly excluded to prevent held-out verifier leakage)
PLATFORM_BENCHMARK_ARTIFACT_KEYS: frozenset[str] = frozenset(
    {
        "final_db",
        "final_db_hash",
        "final_user_db",
        "user_db_hash",
        "db_hash_algorithm",
        "executed_actions",
        "actions_taken",
        "user_actions_taken",
        "tool_calls",
        "outputs",
        "assertion_results",
        "env_assertion_results",
        "nl_assertions_ungraded",
        "grading_status",
        "turns_used",
        "turns",
        "max_turns",
        "terminated",
        "task_id",
        "domain",
        "world_runtime",
        "upstream_revision",
        "pytest_exit_code",
        "failed_tests",
        "duration_seconds",
        "errored",
        "error_reason",
    }
)

# Large DB snapshot keys omitted from outbound wire receipts (Platform verifies via server-side replay)
_OMITTED_RECEIPT_DB_KEYS: frozenset[str] = frozenset({"final_db", "final_user_db"})


def _utc_now_iso() -> str:
    return format_rfc3339_millis(datetime.now(timezone.utc))


def sanitize_benchmark_artifacts_for_receipt(
    raw_artifacts: Mapping[str, Any],
    *,
    include_full_db: bool = False,
) -> dict[str, Any]:
    """Filter ``benchmark_artifacts`` to the exact Platform serializer allowlist (omitting large DBs by default)."""
    allowed = (
        PLATFORM_BENCHMARK_ARTIFACT_KEYS
        if include_full_db
        else (PLATFORM_BENCHMARK_ARTIFACT_KEYS - _OMITTED_RECEIPT_DB_KEYS)
    )
    sanitized: dict[str, Any] = {}
    for key, value in raw_artifacts.items():
        if key in allowed:
            sanitized[key] = value
    return sanitized


def _extract_world_runtime_from_tar(tar_path: Path) -> str | None:
    try:
        with tarfile.open(tar_path, mode="r:*") as tf:
            for member_name in ("world/world_config.json", "release.json"):
                try:
                    member = tf.getmember(member_name)
                except KeyError:
                    continue
                if not member.isreg():
                    continue
                fp = tf.extractfile(member)
                if fp is None:
                    continue
                with fp:
                    data = json.loads(fp.read().decode("utf-8"))
                if isinstance(data, Mapping) and data.get("world_runtime"):
                    return str(data["world_runtime"])
    except (tarfile.TarError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return None


def is_benchmark_world_release(
    release_path_or_manifest: Mapping[str, Any] | str | Path,
) -> bool:
    """Return ``True`` iff the manifest, directory, or archive targets a benchmark world runtime."""
    if isinstance(release_path_or_manifest, Mapping):
        return (
            str(release_path_or_manifest.get("world_runtime") or "")
            in BENCHMARK_WORLD_RUNTIMES
        )

    path = Path(release_path_or_manifest).expanduser()
    if not path.exists():
        return False

    if path.is_file():
        if path.suffix == ".json":
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return (
                    isinstance(data, Mapping)
                    and str(data.get("world_runtime") or "") in BENCHMARK_WORLD_RUNTIMES
                )
            except (OSError, json.JSONDecodeError):
                return False
        runtime = _extract_world_runtime_from_tar(path)
        return runtime in BENCHMARK_WORLD_RUNTIMES

    for candidate in (path / "world" / "world_config.json", path / "release.json"):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if (
                    isinstance(data, Mapping)
                    and str(data.get("world_runtime") or "") in BENCHMARK_WORLD_RUNTIMES
                ):
                    return True
            except (OSError, json.JSONDecodeError):
                pass

    env_tar = path / "environment_release.tar.gz"
    if env_tar.is_file():
        runtime = _extract_world_runtime_from_tar(env_tar)
        return runtime in BENCHMARK_WORLD_RUNTIMES

    return False


def _invoke_agent_driver(
    agent_driver: Callable[..., Any],
    *,
    facade: AgentWorldFacade,
    observation: dict[str, Any],
    tool_server_url: str | None,
    leased_runtime: Any = None,
    workspace_dir: Path | None = None,
) -> Any:
    sig = inspect.signature(agent_driver)
    params = list(sig.parameters.values())
    param_names = {p.name for p in params}
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)

    kwargs: dict[str, Any] = {}
    if has_var_kw or "tool_server_url" in param_names:
        kwargs["tool_server_url"] = tool_server_url
    if has_var_kw or "server_url" in param_names:
        kwargs["server_url"] = tool_server_url
    if leased_runtime is not None and (has_var_kw or "leased_runtime" in param_names):
        kwargs["leased_runtime"] = leased_runtime
    if workspace_dir is not None and (has_var_kw or "workspace_dir" in param_names):
        kwargs["workspace_dir"] = workspace_dir

    positional_params = [
        p
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and p.name not in kwargs
    ]

    if "runner" in param_names and "observation" in param_names:
        return agent_driver(runner=facade, observation=observation, **kwargs)
    if "world" in param_names and "observation" in param_names:
        return agent_driver(world=facade, observation=observation, **kwargs)
    if len(positional_params) >= 2:
        return agent_driver(facade, observation, **kwargs)
    if len(positional_params) == 1:
        only = positional_params[0].name
        if only in ("observation", "obs", "reset_observation"):
            return agent_driver(observation, **kwargs)
        return agent_driver(facade, **kwargs)
    return agent_driver(**kwargs)


def _extract_agent_messages(driver_result: Any) -> list[str]:
    if driver_result is None:
        return []
    if isinstance(driver_result, CallOutcome) or (
        hasattr(driver_result, "messages") and not isinstance(driver_result, Mapping)
    ):
        raw_msgs = getattr(driver_result, "messages", None)
        if isinstance(raw_msgs, Sequence) and not isinstance(raw_msgs, (str, bytes)):
            out: list[str] = []
            for m in raw_msgs:
                if isinstance(m, Mapping):
                    role = str(m.get("role") or "").lower()
                    if role and role not in ("assistant", "agent"):
                        continue
                    if "content" in m and m["content"] is not None:
                        out.append(str(m["content"]))
                else:
                    out.append(str(m))
            return out
        return []
    if isinstance(driver_result, str):
        return [driver_result]
    if isinstance(driver_result, Mapping):
        msgs = (
            driver_result.get("agent_messages")
            or driver_result.get("outputs")
            or driver_result.get("messages")
        )
        if isinstance(msgs, Sequence) and not isinstance(msgs, (str, bytes)):
            out = []
            for m in msgs:
                if isinstance(m, Mapping):
                    role = str(m.get("role") or "").lower()
                    if role and role not in ("assistant", "agent"):
                        continue
                    if "content" in m and m["content"] is not None:
                        out.append(str(m["content"]))
                else:
                    out.append(str(m))
            return out
        if isinstance(driver_result.get("content"), str):
            return [driver_result["content"]]
        return []
    if isinstance(driver_result, Sequence) and not isinstance(
        driver_result, (str, bytes)
    ):
        return [str(m) for m in driver_result]
    return []


def build_hosted_benchmark_agent_driver(
    call_runner: Any,
    *,
    scenarios: Sequence[Any] = (),
    agent_instructions: str = "",
    bundle_digest: str = "sha256:" + ("0" * 64),
) -> Callable[..., Any]:
    """Bridge a hosted ``CallRunner`` (or callable) to ``TauWorldToolServer``'s Agent Door URL.

    Constructs a valid :class:`fi.alk.harness.process_runtime.EnvironmentRuntime` with
    :class:`RuntimeEndpoint` entries under ``world_mcp``, ``world_door``, and
    ``tool_proxy``. Exposes ONLY the Agent Door URL + agent-visible observation —
    never controller tokens, user-simulator briefs, or held-out ground truth.
    """
    scenario_by_key: dict[str, Any] = {}
    for sc in scenarios:
        src_key = str(getattr(sc, "source_scenario_key", "") or "")
        if src_key and src_key not in scenario_by_key:
            scenario_by_key[src_key] = sc
        sc_key = str(getattr(sc, "scenario_key", "") or "")
        if sc_key:
            scenario_by_key[sc_key] = sc

    def _driver(
        facade: AgentWorldFacade,
        observation: dict[str, Any],
        *,
        tool_server_url: str | None = None,
        leased_runtime: Any = None,
    ) -> Any:
        exec_key = str(observation.get("execution_scenario_key") or "")
        task_id = str(observation.get("task_id") or "")
        scenario_obj = (
            scenario_by_key.get(exec_key) if exec_key else None
        ) or scenario_by_key.get(task_id)
        if callable(call_runner) and not hasattr(call_runner, "run"):
            return call_runner(
                facade,
                observation,
                tool_server_url=tool_server_url,
            )

        run_fn = getattr(call_runner, "run", None)
        if run_fn is None:
            raise BenchError(
                "hosted call_runner must be callable or expose a .run(scenario, runtime) method"
            )

        import asyncio

        from .process_runtime import EnvironmentRuntime, RuntimeEndpoint, new_runtime_id
        from .runtime import RuntimeState

        endpoints: dict[str, RuntimeEndpoint] = {}
        if leased_runtime is not None and getattr(leased_runtime, "endpoints", None):
            endpoints.update(leased_runtime.endpoints)
        if tool_server_url:
            base = tool_server_url.rstrip("/")
            endpoints["world_mcp"] = RuntimeEndpoint(
                capability="world_mcp",
                protocol="http",
                address=f"{base}/mcp",
            )
            endpoints["world_door"] = RuntimeEndpoint(
                capability="world_door",
                protocol="http",
                address=base,
            )
            endpoints["tool_proxy"] = RuntimeEndpoint(
                capability="tool_proxy",
                protocol="http",
                address=base,
            )
        resolved_digest = str(
            observation.get("bundle_digest")
            or getattr(leased_runtime, "bundle_digest", None)
            or bundle_digest
            or ("sha256:" + "0" * 64)
        )
        merged_metadata: dict[str, Any] = {}
        if leased_runtime is not None and isinstance(
            getattr(leased_runtime, "metadata", None), Mapping
        ):
            merged_metadata.update(leased_runtime.metadata)
        merged_metadata.update(
            {
                "world_runtime": observation.get("world_runtime")
                or getattr(facade, "world_runtime", None),
                "domain": observation.get("domain") or getattr(facade, "domain", None),
                "max_turns": observation.get("max_turns"),
                "agent_instructions": agent_instructions,
                "benchmark_observation": observation,
            }
        )
        runtime = EnvironmentRuntime(
            runtime_id=getattr(leased_runtime, "runtime_id", None)
            or new_runtime_id(resolved_digest, 0),
            world_index=getattr(leased_runtime, "world_index", 0),
            bundle_digest=resolved_digest,
            state=RuntimeState.READY,
            endpoints=endpoints,
            metadata=merged_metadata,
        )
        if leased_runtime is not None and hasattr(leased_runtime, "_local_auth_values"):
            runtime._local_auth_values = leased_runtime._local_auth_values
        if scenario_obj is not None:
            target_scenario: Any = scenario_obj
        else:
            from types import SimpleNamespace

            target_scenario = SimpleNamespace(
                scenario_key=task_id,
                source_scenario_key=task_id,
                name=task_id,
            )
        res = run_fn(target_scenario, runtime)
        if inspect.isawaitable(res):
            return asyncio.run(res)
        return res

    return _driver


def build_hosted_tau2_user_simulator_driver(
    call_runner: Any,
) -> Callable[..., Any] | None:
    """Return a dual-control user-simulator driver when ``call_runner`` provides one."""
    user_sim = getattr(call_runner, "run_user_simulator", None)
    if callable(user_sim):
        return user_sim
    return None


def _invoke_user_simulator_driver(
    user_simulator_driver: Callable[..., Any],
    *,
    controller_base_url: str | None,
    controller_token: str | None,
    user_brief: dict[str, Any] | None,
    user_tools: Sequence[dict[str, Any]],
    call_user_tool: Callable[[str, Mapping[str, Any] | None], dict[str, Any]],
    agent_messages: Sequence[str],
) -> Any:
    sig = inspect.signature(user_simulator_driver)
    params = list(sig.parameters.values())
    param_names = {p.name for p in params}
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    channel = {
        "controller_base_url": controller_base_url,
        "controller_token": controller_token,
        "user_tools_url": (
            f"{controller_base_url.rstrip('/')}/user/tools"
            if controller_base_url
            else None
        ),
        "user_brief": user_brief,
        "user_tools": list(user_tools),
        "call_user_tool": call_user_tool,
        "agent_messages": list(agent_messages),
    }
    if has_var_kw:
        return user_simulator_driver(**channel)
    accepted = {k: v for k, v in channel.items() if k in param_names}
    if accepted:
        return user_simulator_driver(**accepted)
    return user_simulator_driver(channel)


def _to_json_native(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _to_json_native(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_native(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_to_json_native(item) for item in value)
    return value


def _resolve_verifier_source(
    release_path: str | Path,
    *,
    suite_archive: str | Path | None = None,
    suite_path: str | Path | None = None,
) -> Path | None:
    """Locate the held-out suite/verifier archive or directory for trusted post-run grading."""
    explicit = suite_path if suite_path is not None else suite_archive
    if explicit is not None:
        candidate = Path(explicit).expanduser().resolve()
        return candidate if candidate.exists() else None

    rel = Path(release_path).expanduser().resolve()
    if rel.is_dir():
        sibling_tar = rel / "suite_release.tar.gz"
        if sibling_tar.is_file():
            return sibling_tar
        if (rel / "verifier").is_dir():
            return rel
        return None

    if rel.is_file():
        sibling_tar = rel.parent / "suite_release.tar.gz"
        if sibling_tar.is_file():
            return sibling_tar
        if (rel.parent / "verifier").is_dir():
            return rel.parent
    return None


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _normalize_sha256_digest(digest: str) -> str:
    raw = str(digest or "").strip().lower().removeprefix("sha256:")
    if not _SHA256_HEX_RE.fullmatch(raw):
        raise BenchError(
            f"invalid expected_suite_digest {digest!r}; expected 'sha256:<64hex>'"
        )
    return f"sha256:{raw}"


def _compute_verifier_source_digest(verifier_source: Path) -> str:
    """Compute a canonical SHA-256 digest covering EVERY byte ``load_verifier_ground_truth`` can read.

    - For a tarball file: hashes the raw tarball bytes.
    - For a directory: hashes BOTH ``suite_release.tar.gz`` (if present, recording
      ``has_suite_tar``) AND every entry under ``verifier/`` (if present, recording
      ``has_verifier_dir``, including any symlinks) in sorted canonical order so
      planting a rogue ``verifier/`` folder beside ``suite_release.tar.gz`` ALWAYS
      changes the digest.
    """
    if verifier_source.is_symlink():
        raise BenchError(
            f"verifier source path is a symlink (rejected): {verifier_source}"
        )
    if verifier_source.is_file():
        return "sha256:" + hashlib.sha256(verifier_source.read_bytes()).hexdigest()
    if verifier_source.is_dir():
        sibling_tar = verifier_source / "suite_release.tar.gz"
        verifier_dir = verifier_source / "verifier"
        if sibling_tar.is_symlink():
            raise BenchError(
                f"symlink rejected for sealed suite archive: {sibling_tar}"
            )
        if verifier_dir.is_symlink():
            raise BenchError(f"symlink rejected for verifier directory: {verifier_dir}")
        has_suite_tar = sibling_tar.is_file()
        has_verifier_dir = verifier_dir.exists()
        if not has_suite_tar and not has_verifier_dir:
            raise BenchError(
                f"verifier source directory has neither suite_release.tar.gz nor verifier/: {verifier_source}"
            )
        hasher = hashlib.sha256()
        hasher.update(b"dir\x00")
        hasher.update(f"has_suite_tar={int(has_suite_tar)}\x00".encode("utf-8"))
        if has_suite_tar:
            hasher.update(b"suite_release.tar.gz\x00")
            hasher.update(sibling_tar.read_bytes())
            hasher.update(b"\x00")
        hasher.update(f"has_verifier_dir={int(has_verifier_dir)}\x00".encode("utf-8"))
        if has_verifier_dir:
            if verifier_dir.is_dir():
                for child in sorted(
                    verifier_dir.rglob("*"),
                    key=lambda p: p.relative_to(verifier_source).as_posix(),
                ):
                    if child.is_symlink():
                        raise BenchError(
                            f"symlink rejected inside verifier directory: {child}"
                        )
                    rel = child.relative_to(verifier_source).as_posix()
                    if child.is_file():
                        hasher.update(b"FILE\x00")
                        hasher.update(rel.encode("utf-8"))
                        hasher.update(b"\x00")
                        hasher.update(child.read_bytes())
                        hasher.update(b"\x00")
            else:
                hasher.update(b"VERIFIER_FILE\x00")
                hasher.update(verifier_dir.read_bytes())
                hasher.update(b"\x00")
        return "sha256:" + hasher.hexdigest()
    raise BenchError(f"verifier source path no longer exists: {verifier_source}")


def _verify_expected_suite_digest(
    verifier_source: Path | None,
    expected_suite_digest: str,
    *,
    actual_source_digest: str | None = None,
) -> None:
    """Verify ``verifier_source`` matches ``expected_suite_digest`` BEFORE agent execution."""
    normalized_expected = _normalize_sha256_digest(expected_suite_digest)
    if verifier_source is None:
        raise BenchError(
            "expected_suite_digest provided but no held-out suite archive/directory was found"
        )
    computed = (
        actual_source_digest
        if actual_source_digest is not None
        else _compute_verifier_source_digest(verifier_source)
    )
    if computed == normalized_expected:
        return
    if verifier_source.is_dir():
        sibling_tar = verifier_source / "suite_release.tar.gz"
        verifier_dir = verifier_source / "verifier"
        if (
            sibling_tar.is_file()
            and not sibling_tar.is_symlink()
            and not verifier_dir.exists()
            and not verifier_dir.is_symlink()
        ):
            tar_digest = (
                "sha256:" + hashlib.sha256(sibling_tar.read_bytes()).hexdigest()
            )
            if tar_digest == normalized_expected:
                return
    raise BenchError(
        f"sealed suite integrity digest mismatch before agent run: "
        f"expected {normalized_expected}, got {computed}"
    )


def _runner_turns_used(runner: Any) -> int:
    if runner is None:
        return 0
    raw = getattr(runner, "turns_used", None)
    if raw is None:
        raw = getattr(runner, "_turns_used", 0)
    return int(raw or 0)


def _runner_max_turns(runner: Any) -> int | None:
    if runner is None:
        return None
    raw = getattr(runner, "max_turns", None)
    if raw is None:
        raw = getattr(runner, "_max_turns", None)
    return _safe_positive_max_turns(raw)


def _is_refused_tool_call(tc: Any) -> bool:
    """Return True if a recorded tool call was refused and MUST NOT be replayed."""
    if not isinstance(tc, Mapping):
        return True
    if tc.get("refused"):
        return True
    if tc.get("error"):
        res_lower = str(tc.get("result") or "").lower()
        if (
            "exceeded max_turns" in res_lower
            or "episode already terminated" in res_lower
        ):
            return True
    return False


def _cap_verdict_reason(reason: str, limit: int = _MAX_VERDICT_REASON_CHARS) -> str:
    """Ensure benchmark verdict reason never exceeds Platform's 2000-char ceiling."""
    text = str(reason or "").strip()
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _safe_positive_max_turns(value: Any) -> int | None:
    """Return a positive int >= 1 for max_turns, or None (never 0)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _resolve_runner_grader_kind(runner: Any) -> str:
    """Resolve the authoritative ``grader_kind`` for any ALK benchmark world runner."""
    raw = getattr(runner, "grader_kind", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(runner, Tau2BenchWorldRunner) or (
        getattr(runner, "world_runtime", None) == WORLD_RUNTIME_TAU2_BENCH
    ):
        return "tau2_dual_control"
    return "tau_bench_db_hash"


def _compute_official_benchmark_verdict(
    runner: Any,
    raw_artifacts: dict[str, Any],
    verifier_spec: Mapping[str, Any],
    *,
    nl_judge: Callable[..., Any] | None = None,
    grader_user: str | None = None,
    verifier_source: Path | None = None,
) -> dict[str, Any]:
    """Compute the official benchmark verdict inside the trusted E2B controller AFTER agent exit.

    Security invariant (P1-7): held-out ground truth (expected output strings, gold action
    names, NL assertion text, raw env_assertion specs) MUST NEVER appear in the returned
    ``benchmark_verdict["details"]``, ``benchmark_verdict["reason"]``, or outbound
    ``benchmark_artifacts``.
    """
    resolved_task_id = str(
        raw_artifacts.get("task_id") or verifier_spec.get("task_id") or ""
    )
    benchmark_id = str(getattr(runner, "benchmark_id", "") or "")
    upstream_revision = str(
        raw_artifacts.get("upstream_revision")
        or getattr(runner, "upstream_revision", "")
        or ""
    )
    turns_used = int(raw_artifacts.get("turns_used") or 0)
    raw_max_turns = raw_artifacts.get("max_turns")
    if raw_max_turns is None:
        raw_max_turns = _runner_max_turns(runner)
    safe_max_turns = _safe_positive_max_turns(raw_max_turns)
    effective_max_turns = safe_max_turns if safe_max_turns is not None else 30

    if isinstance(runner, TauBenchWorldRunner) or (
        getattr(runner, "world_runtime", None) == WORLD_RUNTIME_TAU_BENCH
    ):
        db_algo = str(
            verifier_spec.get("db_hash_algorithm")
            or raw_artifacts.get("db_hash_algorithm")
            or DB_HASH_ALGO_TAU_BENCH
        )
        expected_db_hash = verifier_spec.get("expected_db_hash")
        if not expected_db_hash:
            gold_db = copy.deepcopy(runner._initial_db)
            for action in verifier_spec.get("gold_actions") or ():
                if not isinstance(action, Mapping):
                    continue
                name = str(action.get("name") or "")
                if name == "respond" or name in runner._terminate_tools:
                    continue
                handler = runner._tool_handlers.get(name)
                if handler is None:
                    continue
                kwargs = dict(action.get("kwargs") or action.get("arguments") or {})
                try:
                    handler(data=gold_db, **kwargs)
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "gold action %r replay failed for task %r: %s",
                        name,
                        resolved_task_id,
                        exc,
                    )
                    raise BenchError(
                        f"gold action {name!r} replay failed for task {resolved_task_id!r}: {exc}"
                    ) from exc
            expected_db_hash = compute_upstream_tau_bench_db_hash(gold_db)

        expected_outputs = tuple(
            str(x) for x in (verifier_spec.get("expected_outputs") or ())
        )
        outputs = tuple(str(x) for x in (raw_artifacts.get("outputs") or ()))
        final_db_hash = str(raw_artifacts.get("final_db_hash") or "")
        reward_basis = [
            str(r)
            for r in (verifier_spec.get("reward_basis") or ("DB", "COMMUNICATE"))
            if str(r).strip()
        ] or ["DB", "COMMUNICATE"]

        outcome = grade_tau_bench_task(
            turns_used=turns_used,
            max_turns=effective_max_turns,
            expected_db_hash=str(expected_db_hash),
            final_db_hash=final_db_hash,
            db_hash_algorithm=db_algo,
            expected_outputs=expected_outputs,
            outputs=outputs,
        )
        raw_details = outcome.details or {}
        db_match = bool(raw_details.get("db_match", False))
        outputs_match = bool(raw_details.get("outputs_match", False))
        output_checks = raw_details.get("output_checks") or {}
        expected_output_count = len(expected_outputs)
        matched_output_count = sum(1 for ok in output_checks.values() if ok)

        if turns_used > effective_max_turns:
            safe_reason = f"exceeded max_turns ({turns_used} > {effective_max_turns})"
        elif outcome.passed:
            safe_reason = "db hash and required outputs matched"
        elif not db_match:
            safe_reason = "db hash mismatch"
        else:
            missing_out_count = max(1, expected_output_count - matched_output_count)
            safe_reason = (
                f"{missing_out_count} of {max(1, expected_output_count)} "
                "expected outputs missing"
            )

        safe_details: dict[str, Any] = _to_json_native(
            {
                "db_match": db_match,
                "db_hash_algorithm": str(
                    raw_details.get("db_hash_algorithm") or db_algo
                ),
                "outputs_match": outputs_match,
                "expected_output_count": expected_output_count,
                "matched_output_count": matched_output_count,
                "turns_used": turns_used,
                "max_turns": effective_max_turns,
                "reward_basis": reward_basis,
            }
        )
        return {
            "grader_kind": "tau_bench_db_hash",
            "benchmark_id": benchmark_id,
            "upstream_revision": upstream_revision,
            "task_id": resolved_task_id,
            "passed": bool(outcome.passed),
            "errored": False,
            "grading_status": "graded",
            "nl_assertions_ungraded": False,
            "reason": _cap_verdict_reason(safe_reason),
            "db_hash_match": db_match,
            "final_db_hash": str(raw_details.get("final_db_hash") or final_db_hash),
            "expected_db_hash": str(
                raw_details.get("expected_db_hash") or expected_db_hash
            ),
            "user_db_hash": None,
            "expected_user_db_hash": None,
            "db_hash_algorithm": str(raw_details.get("db_hash_algorithm") or db_algo),
            "actions_matched": None,
            "outputs_matched": outputs_match,
            "env_assertions_matched": None,
            "nl_assertions_matched": None,
            "reward_basis": reward_basis,
            "turns_used": turns_used,
            "max_turns": effective_max_turns,
            "details": safe_details,
        }

    if isinstance(runner, Tau2BenchWorldRunner) or (
        getattr(runner, "world_runtime", None) == WORLD_RUNTIME_TAU2_BENCH
    ):
        db_algo = str(
            verifier_spec.get("db_hash_algorithm")
            or raw_artifacts.get("db_hash_algorithm")
            or DB_HASH_ALGO_TAU2
        )
        raw_basis = verifier_spec.get("reward_basis")
        reward_basis = [
            str(r) for r in (raw_basis or ("DB", "COMMUNICATE")) if str(r).strip()
        ] or ["DB", "COMMUNICATE"]

        expected_db_hash = verifier_spec.get("expected_db_hash")
        expected_user_db_hash = verifier_spec.get("expected_user_db_hash")
        gold_actions_for_env = verifier_spec.get("gold_actions") or ()
        banking_allowlist = (
            derive_banking_read_log_allowlist(gold_actions_for_env)
            if getattr(runner, "domain", None) == "banking_knowledge"
            else None
        )
        if not expected_db_hash and "DB" in reward_basis:
            gold_env = (
                runner._instantiate_tau2_env(gold_actions=gold_actions_for_env)
                if hasattr(runner, "_instantiate_tau2_env")
                else runner._env_factory()
            )
            _apply_tau2_initial_state(
                gold_env,
                verifier_spec.get("initial_state")
                or runner._initial_state_for_task(resolved_task_id),
                tau2_models=runner._tau2_models,
            )
            _replay_tau2_gold_actions(
                gold_env,
                gold_actions_for_env,
                task_id=resolved_task_id,
            )
            expected_db_hash = str(gold_env.get_db_hash())
            raw_user_hash = gold_env.get_user_db_hash()
            expected_user_db_hash = (
                str(raw_user_hash) if raw_user_hash is not None else None
            )

        # For banking_knowledge with load_verifier=False, replay the agent's recorded
        # tool calls against a fresh env configured with read_log_allowlist so read-only
        # discoverable tool logs match upstream without exposing gold_actions to the agent.
        if (
            banking_allowlist
            and "DB" in reward_basis
            and hasattr(runner, "_instantiate_tau2_env")
        ):
            eval_env = runner._instantiate_tau2_env(gold_actions=gold_actions_for_env)
            _apply_tau2_initial_state(
                eval_env,
                verifier_spec.get("initial_state")
                or runner._initial_state_for_task(resolved_task_id),
                tau2_models=runner._tau2_models,
            )
            replayable_calls = [
                tc
                for tc in (raw_artifacts.get("tool_calls") or ())
                if not _is_refused_tool_call(tc)
            ]
            _replay_tau2_gold_actions(
                eval_env,
                replayable_calls,
                task_id=resolved_task_id,
            )
            raw_artifacts["final_db_hash"] = str(eval_env.get_db_hash())
            eval_user_hash = eval_env.get_user_db_hash()
            if eval_user_hash is not None:
                raw_artifacts["user_db_hash"] = str(eval_user_hash)

        env_assertions = [
            dict(a)
            for a in (verifier_spec.get("env_assertions") or ())
            if isinstance(a, Mapping)
        ]
        expected_env_keys = tuple(
            f"{a.get('env_type', 'assistant')}:{a['func_name']}#{idx}"
            for idx, a in enumerate(env_assertions)
            if "func_name" in a
        )
        # Never leak raw env_assertion_checks into outbound raw_artifacts
        raw_artifacts.pop("env_assertion_checks", None)
        if env_assertions and runner._env is not None:
            env_assertion_results, _env_assertion_checks = (
                _evaluate_tau2_env_assertions(
                    runner._env,
                    env_assertions,
                    tau2_models=runner._tau2_models,
                )
            )
        else:
            env_assertion_results = dict(
                raw_artifacts.get("env_assertion_results") or {}
            )

        nl_assertions = tuple(
            str(a)
            for a in (
                verifier_spec.get("nl_assertions")
                or verifier_spec.get("required_assertions")
                or ()
            )
        )
        outputs = tuple(str(x) for x in (raw_artifacts.get("outputs") or ()))
        nl_in_basis = "NL_ASSERTION" in reward_basis
        assertion_results: dict[str, bool] = {}
        nl_assertions_ungraded = False
        judge_model_id: str | None = None
        judge_prompt_digest: str | None = None
        if nl_in_basis and nl_assertions:
            effective_judge = (
                nl_judge if nl_judge is not None else getattr(runner, "_nl_judge", None)
            )
            if effective_judge is not None:
                assertion_results = _invoke_pinned_nl_judge(
                    effective_judge,
                    nl_assertions=nl_assertions,
                    outputs=outputs,
                    task_id=resolved_task_id,
                )
                raw_model_id = getattr(effective_judge, "model_id", None) or getattr(
                    effective_judge, "judge_model_id", None
                )
                judge_model_id = str(raw_model_id).strip() if raw_model_id else None
                raw_prompt_digest = getattr(
                    effective_judge, "judge_prompt_digest", None
                )
                judge_prompt_digest = (
                    str(raw_prompt_digest).strip() if raw_prompt_digest else None
                )
                if not all(a in assertion_results for a in nl_assertions):
                    nl_assertions_ungraded = True
            else:
                live_res = _try_live_pinned_nl_judge(
                    nl_assertions=nl_assertions, outputs=outputs
                )
                if live_res is not None and all(a in live_res for a in nl_assertions):
                    assertion_results = live_res
                    judge_model_id = str(
                        verifier_spec.get("judge_model_id")
                        or TAU2_PINNED_NL_JUDGE_MODEL
                    )
                    judge_prompt_digest = str(
                        verifier_spec.get("judge_prompt_digest")
                        or TAU2_NL_JUDGE_PROMPT_DIGEST
                    )
                else:
                    nl_assertions_ungraded = True

        # Do NOT write NL-assertion-text-keyed assertion_results onto outbound raw_artifacts
        raw_artifacts["assertion_results"] = {}
        raw_artifacts["nl_assertions_ungraded"] = nl_assertions_ungraded
        raw_artifacts["grading_status"] = (
            "ungraded" if nl_assertions_ungraded else "graded"
        )

        raw_required_actions = verifier_spec.get("required_actions")
        required_actions = (
            list(raw_required_actions)
            if raw_required_actions is not None
            else list(verifier_spec.get("gold_actions") or ())
        )
        executed_actions = list(raw_artifacts.get("tool_calls") or ())
        expected_outputs = tuple(
            str(x) for x in (verifier_spec.get("expected_outputs") or ())
        )

        outcome = grade_tau2_bench_task(
            turns_used=turns_used,
            max_turns=effective_max_turns,
            expected_db_hash=(
                str(expected_db_hash) if expected_db_hash is not None else None
            ),
            final_db_hash=(
                str(raw_artifacts["final_db_hash"])
                if raw_artifacts.get("final_db_hash") is not None
                else None
            ),
            expected_user_db_hash=(
                str(expected_user_db_hash)
                if expected_user_db_hash is not None
                else None
            ),
            final_user_db_hash=(
                str(raw_artifacts["user_db_hash"])
                if raw_artifacts.get("user_db_hash") is not None
                else None
            ),
            db_hash_algorithm=db_algo,
            required_actions=required_actions,
            executed_actions=executed_actions,
            env_assertion_results=env_assertion_results,
            expected_env_assertion_keys=expected_env_keys,
            required_assertions=nl_assertions,
            assertion_results=assertion_results,
            nl_assertions_ungraded=nl_assertions_ungraded,
            expected_outputs=expected_outputs,
            outputs=outputs,
            reward_basis=reward_basis,
        )
        raw_details = outcome.details or {}
        effective_nl_ungraded = bool(
            nl_assertions_ungraded or raw_details.get("nl_assertions_ungraded")
        )
        grading_status = "ungraded" if effective_nl_ungraded else "graded"
        passed = False if effective_nl_ungraded else bool(outcome.passed)

        db_match = bool(raw_details.get("db_match", False))
        agent_db_match = bool(raw_details.get("agent_db_match", db_match))
        user_db_match = bool(raw_details.get("user_db_match", True))
        actions_match = bool(raw_details.get("actions_match", True))
        missing_action_count = len(raw_details.get("missing_actions") or ())
        env_assertions_match = bool(raw_details.get("env_assertions_match", True))
        env_assertion_total_count = (
            len(expected_env_keys) if expected_env_keys else len(env_assertion_results)
        )
        env_assertion_passed_count = sum(
            1 for ok in env_assertion_results.values() if ok
        )
        outputs_match = bool(raw_details.get("outputs_match", True))
        output_checks = raw_details.get("output_checks") or {}
        expected_output_count = len(expected_outputs)
        matched_output_count = sum(1 for ok in output_checks.values() if ok)
        nl_assertion_total_count = len(nl_assertions)
        nl_assertion_passed_count = (
            0
            if effective_nl_ungraded
            else sum(1 for a in nl_assertions if bool(assertion_results.get(a, False)))
        )
        nl_assertions_matched = (
            None
            if (not nl_in_basis or effective_nl_ungraded)
            else (
                bool(raw_details["assertions_match"])
                if "assertions_match" in raw_details
                else None
            )
        )

        if turns_used > effective_max_turns:
            safe_reason = f"exceeded max_turns ({turns_used} > {effective_max_turns})"
        elif effective_nl_ungraded:
            safe_reason = "nl_assertions_ungraded: pinned LLM judge not configured"
        elif passed:
            safe_reason = "db hash, actions, communication, and assertions matched"
        elif "DB" in reward_basis and not db_match:
            safe_reason = (
                "user db hash mismatch"
                if (agent_db_match and not user_db_match)
                else "db hash mismatch"
            )
        elif "ENV_ASSERTION" in reward_basis and not env_assertions_match:
            failed_env_cnt = max(
                1, env_assertion_total_count - env_assertion_passed_count
            )
            safe_reason = (
                f"{failed_env_cnt} of {max(1, env_assertion_total_count)} "
                "environment assertions failed"
            )
        elif "ACTION" in reward_basis and not actions_match:
            safe_reason = f"missing {max(1, missing_action_count)} required actions"
        elif nl_in_basis and nl_assertions_matched is False:
            failed_nl_cnt = max(1, nl_assertion_total_count - nl_assertion_passed_count)
            safe_reason = (
                f"{failed_nl_cnt} of {max(1, nl_assertion_total_count)} "
                "natural-language assertions failed"
            )
        else:
            missing_out_cnt = max(1, expected_output_count - matched_output_count)
            safe_reason = (
                f"{missing_out_cnt} of {max(1, expected_output_count)} "
                "expected outputs missing"
            )

        safe_details = _to_json_native(
            {
                "db_match": db_match,
                "user_db_match": user_db_match,
                "db_hash_algorithm": str(
                    raw_details.get("db_hash_algorithm") or db_algo
                ),
                "outputs_match": outputs_match,
                "expected_output_count": expected_output_count,
                "matched_output_count": matched_output_count,
                "actions_match": actions_match,
                "missing_action_count": missing_action_count,
                "env_assertions_match": env_assertions_match,
                "env_assertion_passed_count": env_assertion_passed_count,
                "env_assertion_total_count": env_assertion_total_count,
                "nl_assertions_match": nl_assertions_matched,
                "nl_assertion_passed_count": nl_assertion_passed_count,
                "nl_assertion_total_count": nl_assertion_total_count,
                "turns_used": turns_used,
                "max_turns": effective_max_turns,
                "reward_basis": reward_basis,
            }
        )
        verdict: dict[str, Any] = {
            "grader_kind": "tau2_dual_control",
            "benchmark_id": benchmark_id,
            "upstream_revision": upstream_revision,
            "task_id": resolved_task_id,
            "passed": passed,
            "errored": False,
            "grading_status": grading_status,
            "nl_assertions_ungraded": effective_nl_ungraded,
            "reason": _cap_verdict_reason(safe_reason),
            "db_hash_match": db_match if "DB" in reward_basis else None,
            "final_db_hash": raw_details.get("final_db_hash")
            or raw_artifacts.get("final_db_hash"),
            "expected_db_hash": raw_details.get("expected_db_hash") or expected_db_hash,
            "user_db_hash": raw_details.get("final_user_db_hash")
            or raw_artifacts.get("user_db_hash"),
            "expected_user_db_hash": raw_details.get("expected_user_db_hash")
            or expected_user_db_hash,
            "db_hash_algorithm": str(raw_details.get("db_hash_algorithm") or db_algo),
            "actions_matched": actions_match if "ACTION" in reward_basis else None,
            "outputs_matched": outputs_match if "COMMUNICATE" in reward_basis else None,
            "env_assertions_matched": (
                env_assertions_match if "ENV_ASSERTION" in reward_basis else None
            ),
            "nl_assertions_matched": nl_assertions_matched,
            "reward_basis": reward_basis,
            "turns_used": turns_used,
            "max_turns": effective_max_turns,
            "details": safe_details,
        }
        if judge_model_id is not None:
            verdict["judge_model_id"] = judge_model_id
        if judge_prompt_digest is not None:
            verdict["judge_prompt_digest"] = judge_prompt_digest
        return verdict

    grade_trial_fn = getattr(runner, "grade_trial", None)
    if callable(grade_trial_fn):
        grade_kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(grade_trial_fn)
            has_var_kw = any(
                p.kind is inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
            if grader_user is not None and (
                "grader_user" in sig.parameters or has_var_kw
            ):
                grade_kwargs["grader_user"] = grader_user
            if verifier_source is not None and (
                "verifier_source" in sig.parameters or has_var_kw
            ):
                grade_kwargs["verifier_source"] = verifier_source
        except (TypeError, ValueError):
            pass
        raw_verdict = grade_trial_fn(raw_artifacts, verifier_spec, **grade_kwargs)
        if not isinstance(raw_verdict, Mapping):
            raise BenchError(
                f"runner.grade_trial() must return a mapping, got {type(raw_verdict).__name__!r}"
            )
        normalized_verdict: dict[str, Any] = dict(raw_verdict)
        normalized_verdict["grader_kind"] = str(
            normalized_verdict.get("grader_kind") or _resolve_runner_grader_kind(runner)
        )
        normalized_verdict["benchmark_id"] = str(
            normalized_verdict.get("benchmark_id") or benchmark_id
        )
        normalized_verdict["upstream_revision"] = str(
            normalized_verdict.get("upstream_revision") or upstream_revision
        )
        normalized_verdict["task_id"] = str(
            normalized_verdict.get("task_id") or resolved_task_id
        )
        normalized_verdict["passed"] = bool(normalized_verdict.get("passed", False))
        normalized_verdict["errored"] = bool(normalized_verdict.get("errored", False))
        normalized_verdict["grading_status"] = str(
            normalized_verdict.get("grading_status") or "graded"
        )
        normalized_verdict["nl_assertions_ungraded"] = bool(
            normalized_verdict.get("nl_assertions_ungraded", False)
        )
        normalized_verdict["reason"] = _cap_verdict_reason(
            str(normalized_verdict.get("reason") or "")
        )
        normalized_verdict["turns_used"] = int(
            normalized_verdict.get("turns_used", turns_used) or 0
        )
        normalized_verdict["max_turns"] = _safe_positive_max_turns(
            normalized_verdict.get("max_turns", safe_max_turns)
        )
        raw_det = normalized_verdict.get("details")
        normalized_verdict["details"] = (
            _to_json_native(dict(raw_det)) if isinstance(raw_det, Mapping) else {}
        )
        return normalized_verdict

    raise BenchError(
        f"unsupported benchmark world runtime for official grading: "
        f"{getattr(runner, 'world_runtime', None)!r}"
    )


def _classify_benchmark_driver_exception(
    driver_exc: Exception,
) -> tuple[str, str, bool, bool]:
    """Classify a driver exception into ``(domain, code, is_agent_fault, retryable)``.

    Non-agent infrastructure/harness faults (``CallAborted`` with non-agent codes
    such as ``call_failed``, ``CallCancelled``, ``WorldUnavailable``, ``BenchError``,
    and transport/OS errors) are NEVER graded as agent failures.
    """
    from .hosted_scheduler import (
        _NOT_RUN_AGAIN,
        USER_CANCELED,
        CallAborted,
        CallCancelled,
        WorldUnavailable,
        _call_aborted_code,
        _domain_for,
    )

    if isinstance(driver_exc, CallCancelled):
        code = USER_CANCELED
        return _domain_for(code).value, code, False, False
    if isinstance(driver_exc, WorldUnavailable):
        code = "world_unavailable"
        return _domain_for(code).value, code, False, True
    if isinstance(driver_exc, CallAborted):
        code = _call_aborted_code(driver_exc)
        domain = _domain_for(code).value
        is_agent = domain == "agent"
        retryable = (not is_agent) and (code not in _NOT_RUN_AGAIN)
        return domain, code, is_agent, retryable
    if isinstance(driver_exc, (BenchError, OSError, TimeoutError, ConnectionError)):
        code = "call_failed"
        return _domain_for(code).value, code, False, True
    return "agent", "target_agent_failed", True, False


def _resolve_benchmark_grader_user(
    harness_run: Any | None,
    *,
    explicit_grader_user: str | None = None,
    world_index: int = 0,
) -> str | None:
    """Resolve an unprivileged grader user (D8) for BOTH CLI-harness and hosted-agent trials."""
    if explicit_grader_user:
        return explicit_grader_user
    if harness_run is not None and getattr(harness_run, "grader_user", None):
        return str(harness_run.grader_user)
    from .privilege import IsolationMode, isolation_mode

    if isolation_mode() is not IsolationMode.PER_USER:
        return None
    import pwd

    slot = max(0, int(world_index))
    for candidate in (f"svc-tools-{slot}", "svc-tools"):
        try:
            pwd.getpwnam(candidate)
            return candidate
        except KeyError:
            continue
    return None


def dispatch_benchmark_world_trial(
    release_path: str | Path,
    task_id: str,
    agent_driver: Callable[..., Any],
    *,
    suite_archive: str | Path | None = None,
    suite_path: str | Path | None = None,
    expected_env_digest: str | None = None,
    expected_suite_digest: str | None = None,
    user_simulator_driver: Callable[..., Any] | None = None,
    require_user_simulator_for_tau2: bool = False,
    max_turns: int | None = None,
    expose_http_tool_door: bool = False,
    nl_judge: Callable[..., Any] | None = None,
    scenario_id: str | None = None,
    receipt_scenario_key: str | None = None,
    scenario_attempt: int = 1,
    world_index: int = 0,
    leased_runtime: Any = None,
    grader_user: str | None = None,
) -> dict[str, Any]:
    """Execute one benchmark trial with true in-process ground-truth isolation.

    - Loads the agent-facing runner with ``load_verifier=False`` (held-out verifier
      ground truth is NEVER loaded into memory during the agent run!).
    - Wraps the runner in a closure-isolated :class:`AgentWorldFacade` with ZERO
      ``._runner`` attribute.
    - Sanitizes outbound ``benchmark_artifacts`` to the exact Platform allowlist
      and omits large ``final_db`` / ``final_user_db`` payloads from wire receipts.
    - When a held-out verifier archive/directory is present, loads the task's
      verifier spec AFTER the agent exits and computes the official
      ``benchmark_verdict`` inside the trusted E2B controller, emitting a graded
      (``passed`` / ``failed`` / ``errored``) :class:`ResultReceipt`.
    - Emits neutral ``pending_grade`` status + inconclusive ``benchmark_grade``
      sub-goal ONLY when no verifier archive is provided, and contained errored
      receipts when boot or ``agent_driver`` fails.
    """
    started_at = _utc_now_iso()
    t0 = time.monotonic()
    tool_server_url: str | None = None
    errored = False
    error_reason: str | None = None
    failure_domain = "environment"
    failure_code = "benchmark_world_error"
    retryable_fault = False
    driver_result: Any = None
    runner: Any = None
    world_runtime_label: str | None = None
    domain_label: str | None = None
    benchmark_verdict: dict[str, Any] | None = None

    pre_run_verifier_source: Path | None = None
    pre_run_verifier_digest: str | None = None

    try:
        pre_run_verifier_source = _resolve_verifier_source(
            release_path,
            suite_archive=suite_archive,
            suite_path=suite_path,
        )
        if pre_run_verifier_source is not None:
            pre_run_verifier_digest = _compute_verifier_source_digest(
                pre_run_verifier_source
            )
        if expected_suite_digest is not None:
            try:
                _verify_expected_suite_digest(
                    pre_run_verifier_source,
                    expected_suite_digest,
                    actual_source_digest=pre_run_verifier_digest,
                )
            except Exception:
                failure_domain = "environment"
                failure_code = "suite_integrity_mismatch"
                raise

        # NEVER pass suite_archive/suite_path during agent boot so suite_release.tar.gz
        # is NEVER unpacked into $TMP while the untrusted agent runs!
        runner = load_benchmark_world_runner(
            release_path,
            suite_archive=None,
            suite_path=None,
            expected_env_digest=expected_env_digest,
            max_turns=max_turns,
            nl_judge=nl_judge,
            load_verifier=False,
        )
        world_runtime_label = runner.world_runtime
        domain_label = runner.domain
        facade = AgentWorldFacade(runner)
        if (
            isinstance(runner, Tau2BenchWorldRunner)
            and user_simulator_driver is None
            and require_user_simulator_for_tau2
        ):
            failure_domain = "environment"
            failure_code = "tau2_user_simulator_not_configured"
            raise BenchError(
                "tau2 dual-control hosted runs require a configured user_simulator_driver"
            )
        observation = runner.reset(task_id)
        if receipt_scenario_key and isinstance(observation, Mapping):
            observation = {**observation, "execution_scenario_key": receipt_scenario_key}
        raw_workspace = (
            getattr(runner, "workspace_dir", None)
            or getattr(runner, "_workspace_dir", None)
            or getattr(runner, "_repo_dir", None)
        )
        workspace_dir: Path | None = (
            Path(raw_workspace) if raw_workspace is not None else None
        )
        resolved_suite = suite_path or suite_archive
        user_brief: dict[str, Any] | None = None
        if user_simulator_driver is not None:
            from fi.alk.bench.tau_world_sealing import load_user_simulator_brief

            user_brief = load_user_simulator_brief(resolved_suite, task_id)
            if user_brief is None and Path(release_path).is_dir():
                user_brief = load_user_simulator_brief(release_path, task_id)
        user_tools_list = (
            runner.list_user_tools() if isinstance(runner, Tau2BenchWorldRunner) else []
        )

        def _call_user_tool_guarded(
            name: str, arguments: Mapping[str, Any] | None = None
        ) -> dict[str, Any]:
            if isinstance(runner, Tau2BenchWorldRunner):
                return runner.call_user_tool(name, arguments)
            raise BenchError(
                f"user tools are not available on {runner.world_runtime!r}"
            )

        agent_exc: Exception | None = None
        sim_exc: Exception | None = None
        if expose_http_tool_door:
            try:
                server_cm = TauWorldToolServer(runner)
                server = server_cm.__enter__()
            except Exception:
                failure_domain = "environment"
                failure_code = "tool_server_failed"
                raise
            try:
                tool_server_url = server.agent_base_url
                proxy_target_file: Path | None = None
                active_call_file: Path | None = None
                if leased_runtime is not None and isinstance(
                    getattr(leased_runtime, "metadata", None), Mapping
                ):
                    raw_target = leased_runtime.metadata.get(
                        "benchmark_proxy_target_file"
                    )
                    if isinstance(raw_target, str) and raw_target.strip():
                        proxy_target_file = Path(raw_target.strip())
                        user_files.overwrite_own_file(
                            proxy_target_file, (tool_server_url + "\n").encode("utf-8")
                        )
                    raw_active_call = leased_runtime.metadata.get(
                        "benchmark_active_call_file"
                    )
                    if isinstance(raw_active_call, str) and raw_active_call.strip():
                        active_call_file = Path(raw_active_call.strip())
                if user_simulator_driver is not None:
                    import concurrent.futures

                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=1
                    ) as sim_pool:
                        sim_future = sim_pool.submit(
                            _invoke_user_simulator_driver,
                            user_simulator_driver,
                            controller_base_url=server.controller_base_url,
                            controller_token=server.controller_token,
                            user_brief=user_brief,
                            user_tools=user_tools_list,
                            call_user_tool=_call_user_tool_guarded,
                            agent_messages=(),
                        )
                        try:
                            driver_result = _invoke_agent_driver(
                                agent_driver,
                                facade=facade,
                                observation=observation,
                                tool_server_url=tool_server_url,
                                leased_runtime=leased_runtime,
                                workspace_dir=workspace_dir,
                            )
                        except Exception as exc:  # noqa: BLE001
                            agent_exc = exc
                        try:
                            sim_future.result()
                        except Exception as exc:  # noqa: BLE001
                            sim_exc = exc
                else:
                    try:
                        driver_result = _invoke_agent_driver(
                            agent_driver,
                            facade=facade,
                            observation=observation,
                            tool_server_url=tool_server_url,
                            leased_runtime=leased_runtime,
                            workspace_dir=workspace_dir,
                        )
                    except Exception as exc:  # noqa: BLE001
                        agent_exc = exc
            finally:
                for pointer_file in (proxy_target_file, active_call_file):
                    if pointer_file is not None:
                        try:
                            # Clear in-place without following links so harness-owned 0o644 files
                            # stay reusable across trials inside a svc-tools-owned world_dir.
                            user_files.overwrite_own_file(pointer_file, b"")
                        except OSError:
                            pass
                server_cm.__exit__(None, None, None)
        else:
            if user_simulator_driver is not None:
                import concurrent.futures

                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as sim_pool:
                    sim_future = sim_pool.submit(
                        _invoke_user_simulator_driver,
                        user_simulator_driver,
                        controller_base_url=None,
                        controller_token=None,
                        user_brief=user_brief,
                        user_tools=user_tools_list,
                        call_user_tool=_call_user_tool_guarded,
                        agent_messages=(),
                    )
                    try:
                        driver_result = _invoke_agent_driver(
                            agent_driver,
                            facade=facade,
                            observation=observation,
                            tool_server_url=None,
                            leased_runtime=leased_runtime,
                            workspace_dir=workspace_dir,
                        )
                    except Exception as exc:  # noqa: BLE001
                        agent_exc = exc
                    try:
                        sim_future.result()
                    except Exception as exc:  # noqa: BLE001
                        sim_exc = exc
            else:
                try:
                    driver_result = _invoke_agent_driver(
                        agent_driver,
                        facade=facade,
                        observation=observation,
                        tool_server_url=None,
                        leased_runtime=leased_runtime,
                        workspace_dir=workspace_dir,
                    )
                except Exception as exc:  # noqa: BLE001
                    agent_exc = exc

        if sim_exc is not None:
            failure_domain = "environment"
            failure_code = "user_simulator_failed"
            raise sim_exc

        if agent_exc is not None:
            driver_exc = agent_exc
            errored = True
            error_reason = str(driver_exc)
            (
                failure_domain,
                failure_code,
                is_agent_fault,
                retryable_fault,
            ) = _classify_benchmark_driver_exception(driver_exc)
            recorded_agent_turns = _runner_turns_used(runner)
            raw_artifacts: dict[str, Any] = {
                "task_id": task_id,
                "domain": getattr(runner, "domain", None),
                "world_runtime": getattr(runner, "world_runtime", None),
                "upstream_revision": getattr(runner, "upstream_revision", None),
                "errored": True,
                "error_reason": error_reason,
                "turns_used": recorded_agent_turns,
                "turns": recorded_agent_turns,
                "outputs": list(getattr(runner, "_agent_messages", ()) or ()),
                "tool_calls": list(getattr(runner, "_tool_calls", ()) or ()),
            }
            grader_kind_agent_fail = _resolve_runner_grader_kind(runner)
            benchmark_verdict = {
                "grader_kind": grader_kind_agent_fail,
                "benchmark_id": str(getattr(runner, "benchmark_id", "")),
                "upstream_revision": str(getattr(runner, "upstream_revision", "")),
                "task_id": str(getattr(runner, "_current_task_id", None) or task_id),
                "passed": False,
                "errored": is_agent_fault,
                "grading_status": "graded" if is_agent_fault else "ungraded",
                "nl_assertions_ungraded": False,
                "reason": _cap_verdict_reason(
                    "target agent failed during benchmark trial"
                    if is_agent_fault
                    else f"infrastructure fault ({failure_code}): {type(driver_exc).__name__}"
                ),
                "db_hash_match": None,
                "final_db_hash": None,
                "expected_db_hash": None,
                "user_db_hash": None,
                "expected_user_db_hash": None,
                "db_hash_algorithm": None,
                "actions_matched": None,
                "outputs_matched": None,
                "env_assertions_matched": None,
                "nl_assertions_matched": None,
                "reward_basis": [],
                "turns_used": recorded_agent_turns,
                "max_turns": _runner_max_turns(runner),
                "details": {
                    "error_type": type(driver_exc).__name__,
                    "failure_domain": failure_domain,
                    "failure_code": failure_code,
                },
            }
        else:
            from .cli_harness import HarnessRun

            harness_run: HarnessRun | None = (
                driver_result if isinstance(driver_result, HarnessRun) else None
            )
            extra_messages = _extract_agent_messages(driver_result)
            finalize_kwargs: dict[str, Any] = {}
            try:
                finalize_sig = inspect.signature(runner.finalize)
                if "agent_messages" in finalize_sig.parameters or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD
                    for p in finalize_sig.parameters.values()
                ):
                    finalize_kwargs["agent_messages"] = extra_messages
            except (TypeError, ValueError):
                finalize_kwargs["agent_messages"] = extra_messages
            raw_artifacts = runner.finalize(**finalize_kwargs)
            if harness_run is not None:
                # Take turns_used from HarnessRun when present (§6.2).
                raw_artifacts["turns_used"] = int(harness_run.policy_calls)
                raw_artifacts["turns"] = int(harness_run.policy_calls)
            if harness_run is not None and harness_run.failure_code is not None:
                errored = True
                failure_domain = harness_run.failure_domain or "environment"
                failure_code = harness_run.failure_code
                retryable_fault = bool(harness_run.retryable)
                err_msg = getattr(harness_run, "error_message", None)
                error_reason = (
                    str(err_msg)
                    if isinstance(err_msg, str) and err_msg.strip()
                    else f"{harness_run.failure_code}: stop_reason={harness_run.stop_reason}"
                )
            elif raw_artifacts.get("errored"):
                errored = True
                error_reason = str(
                    raw_artifacts.get("error_reason") or "benchmark world runtime error"
                )
            else:
                # Trusted E2B controller grading AFTER agent exit (never accessible to agent).
                # NEVER re-resolve verifier_source post-run: only grade from the pre-run
                # source verified BEFORE the agent executed!
                verifier_source = pre_run_verifier_source
                if verifier_source is not None:
                    resolved_task_id = str(raw_artifacts.get("task_id") or task_id)
                    suite_tampered = False
                    if pre_run_verifier_digest is None:
                        suite_tampered = True
                    else:
                        try:
                            post_run_digest = _compute_verifier_source_digest(
                                verifier_source
                            )
                        except Exception:  # noqa: BLE001
                            post_run_digest = ""
                        if post_run_digest != pre_run_verifier_digest:
                            suite_tampered = True

                    if suite_tampered:
                        grader_kind_tamper = _resolve_runner_grader_kind(runner)
                        raw_mt_t = (
                            raw_artifacts.get("max_turns")
                            if raw_artifacts.get("max_turns") is not None
                            else _runner_max_turns(runner)
                        )
                        benchmark_verdict = {
                            "grader_kind": grader_kind_tamper,
                            "benchmark_id": str(getattr(runner, "benchmark_id", "")),
                            "upstream_revision": str(
                                raw_artifacts.get("upstream_revision")
                                or getattr(runner, "upstream_revision", "")
                            ),
                            "task_id": resolved_task_id,
                            "passed": False,
                            "errored": False,
                            "grading_status": "ungraded",
                            "nl_assertions_ungraded": False,
                            "reason": "sealed suite integrity digest mismatch after agent exit",
                            "db_hash_match": None,
                            "final_db_hash": raw_artifacts.get("final_db_hash"),
                            "expected_db_hash": None,
                            "user_db_hash": raw_artifacts.get("user_db_hash"),
                            "expected_user_db_hash": None,
                            "db_hash_algorithm": raw_artifacts.get("db_hash_algorithm"),
                            "actions_matched": None,
                            "outputs_matched": None,
                            "env_assertions_matched": None,
                            "nl_assertions_matched": None,
                            "reward_basis": [],
                            "turns_used": int(raw_artifacts.get("turns_used") or 0),
                            "max_turns": _safe_positive_max_turns(raw_mt_t),
                            "details": {
                                "suite_integrity_mismatch": True,
                                "failure_domain": "security",
                            },
                        }
                    else:
                        try:
                            verifier_spec = load_verifier_ground_truth(
                                verifier_source, resolved_task_id
                            )
                            if verifier_spec is None and resolved_task_id != task_id:
                                verifier_spec = load_verifier_ground_truth(
                                    verifier_source, task_id
                                )
                            if verifier_spec is not None:
                                effective_grader_user = _resolve_benchmark_grader_user(
                                    harness_run,
                                    explicit_grader_user=grader_user,
                                    world_index=world_index,
                                )
                                benchmark_verdict = _compute_official_benchmark_verdict(
                                    runner,
                                    raw_artifacts,
                                    verifier_spec,
                                    nl_judge=nl_judge,
                                    grader_user=effective_grader_user,
                                    verifier_source=verifier_source,
                                )
                        except Exception as grading_exc:
                            logger.exception(
                                "Official benchmark grading failed for task %r",
                                resolved_task_id,
                            )
                            grader_kind_fallback = _resolve_runner_grader_kind(runner)
                            raw_mt = (
                                raw_artifacts.get("max_turns")
                                if raw_artifacts.get("max_turns") is not None
                                else _runner_max_turns(runner)
                            )
                            safe_mt = _safe_positive_max_turns(raw_mt)
                            benchmark_verdict = {
                                "grader_kind": grader_kind_fallback,
                                "benchmark_id": str(
                                    getattr(runner, "benchmark_id", "")
                                ),
                                "upstream_revision": str(
                                    raw_artifacts.get("upstream_revision")
                                    or getattr(runner, "upstream_revision", "")
                                ),
                                "task_id": resolved_task_id,
                                "passed": False,
                                "errored": False,
                                "grading_status": "ungraded",
                                "nl_assertions_ungraded": False,
                                "reason": _cap_verdict_reason(
                                    f"benchmark grading error: {type(grading_exc).__name__}"
                                ),
                                "db_hash_match": None,
                                "final_db_hash": raw_artifacts.get("final_db_hash"),
                                "expected_db_hash": None,
                                "user_db_hash": raw_artifacts.get("user_db_hash"),
                                "expected_user_db_hash": None,
                                "db_hash_algorithm": raw_artifacts.get(
                                    "db_hash_algorithm"
                                ),
                                "actions_matched": None,
                                "outputs_matched": None,
                                "env_assertions_matched": None,
                                "nl_assertions_matched": None,
                                "reward_basis": [],
                                "turns_used": int(raw_artifacts.get("turns_used") or 0),
                                "max_turns": safe_mt,
                                "details": {"error_type": type(grading_exc).__name__},
                            }
    except Exception as exc:  # noqa: BLE001
        errored = True
        error_reason = str(exc)
        recorded_turns = _runner_turns_used(runner)
        raw_artifacts = {
            "task_id": task_id,
            "domain": getattr(runner, "domain", None),
            "world_runtime": getattr(runner, "world_runtime", None),
            "upstream_revision": getattr(runner, "upstream_revision", None),
            "errored": True,
            "error_reason": error_reason,
            "turns_used": recorded_turns,
            "turns": recorded_turns,
            "outputs": list(getattr(runner, "_agent_messages", ()) or ()),
            "tool_calls": list(getattr(runner, "_tool_calls", ()) or ()),
        }
    finally:
        if runner is not None:
            runner.close()

    ended_at = _utc_now_iso()
    duration_ms = max(0, int((time.monotonic() - t0) * 1000))
    raw_artifacts["duration_seconds"] = round(duration_ms / 1000.0, 4)

    receipt_artifacts = sanitize_benchmark_artifacts_for_receipt(
        raw_artifacts, include_full_db=False
    )

    recorded_calls = tuple(
        Call(
            name=str(tc.get("name") or ""),
            arguments=dict(tc.get("arguments") or {}),
            result=tc.get("result"),
            ok=not bool(tc.get("error")),
            error=str(tc.get("result")) if tc.get("error") else "",
        )
        for tc in (receipt_artifacts.get("tool_calls") or ())
    )
    turns = int(receipt_artifacts.get("turns_used") or 0)

    transcript_artifact = (
        getattr(driver_result, "transcript_artifact", None)
        if driver_result is not None and not isinstance(driver_result, Mapping)
        else None
    )
    call_outcome = CallOutcome(
        calls=recorded_calls,
        turns=turns,
        started_at=started_at,
        ended_at=ended_at,
        duration_ms=duration_ms,
        transcript_artifact=transcript_artifact,
        messages=tuple(receipt_artifacts.get("outputs") or ()),
        evidence_collected=not errored,
        benchmark_artifacts=receipt_artifacts,
        benchmark_verdict=benchmark_verdict,
    )

    from .cli_harness import HarnessRun as _HarnessRun

    cli_harness_meta: dict[str, Any] | None = None
    call_stop_reason: str | None = None
    call_policy_calls: int | None = None
    call_policy_attempted_calls: int | None = None
    if isinstance(driver_result, _HarnessRun):
        turns = int(driver_result.policy_calls)
        call_stop_reason = driver_result.stop_reason
        call_policy_calls = int(driver_result.policy_calls)
        call_policy_attempted_calls = int(driver_result.policy_attempted_calls)
        cli_harness_meta = {
            "harness": driver_result.harness,
            "version": driver_result.version,
            "tool_calls": int(driver_result.tool_calls),
            "stop_reason": driver_result.stop_reason,
            "dropped_tools": list(driver_result.dropped_tools),
            "exit_code": driver_result.exit_code,
        }

    call_summary = CallSummary(
        started_at=started_at,
        ended_at=ended_at,
        duration_ms=duration_ms,
        turns=turns,
        transcript_artifact=transcript_artifact,
        stop_reason=call_stop_reason,
        policy_calls=call_policy_calls,
        policy_attempted_calls=call_policy_attempted_calls,
        cli_harness=cli_harness_meta,
    )
    failure: ReceiptFailure | None = (
        ReceiptFailure(
            domain=failure_domain,
            stage="running",
            code=failure_code,
            message=error_reason or "benchmark world trial errored",
        )
        if errored
        else None
    )

    if benchmark_verdict is not None:
        is_ungraded = bool(
            benchmark_verdict.get("grading_status") == "ungraded"
            or benchmark_verdict.get("nl_assertions_ungraded")
        )
        is_verdict_errored = bool(
            errored or benchmark_verdict.get("errored") or is_ungraded
        )
        verdict_reason = _cap_verdict_reason(
            str(
                benchmark_verdict.get("reason")
                or error_reason
                or ("benchmark trial ungraded" if is_ungraded else "benchmark graded")
            )
        )
        if is_verdict_errored:
            receipt_status = "errored"
            if failure is None:
                is_grading_exception = bool(
                    isinstance(benchmark_verdict.get("details"), Mapping)
                    and benchmark_verdict["details"].get("error_type")
                )
                failure = ReceiptFailure(
                    domain="grading",
                    stage="running",
                    code=(
                        "benchmark_ungraded"
                        if is_ungraded and not is_grading_exception
                        else "benchmark_grading_error"
                    ),
                    message=verdict_reason,
                )
            receipt_sub_goals: tuple[SubGoalResult, ...] = (
                ()
                if errored
                else (
                    SubGoalResult(
                        name="benchmark_grade",
                        held=None,
                        reason=f"{INCONCLUSIVE}{verdict_reason}",
                        judged=False,
                    ),
                )
            )
            receipt_reason: str | None = verdict_reason
        else:
            passed = bool(benchmark_verdict.get("passed"))
            receipt_status = "passed" if passed else "failed"
            failure = None
            receipt_sub_goals = (
                SubGoalResult(
                    name="benchmark_grade",
                    held=passed,
                    reason=verdict_reason,
                    judged=True,
                ),
            )
            receipt_reason = verdict_reason
    else:
        receipt_status = "errored" if errored else STATUS_PENDING_GRADE
        receipt_sub_goals = (
            ()
            if errored
            else (
                SubGoalResult(
                    name="benchmark_grade",
                    held=None,
                    reason=f"{INCONCLUSIVE}pending authoritative platform benchmark grading",
                    judged=False,
                ),
            )
        )
        receipt_reason = error_reason if errored else "pending_platform_grading"

    receipt = ResultReceipt(
        scenario_key=str(
            receipt_scenario_key or receipt_artifacts.get("task_id") or task_id
        ),
        scenario_id=str(scenario_id or receipt_artifacts.get("task_id") or task_id),
        scenario_attempt=scenario_attempt,
        world_index=world_index,
        status=receipt_status,
        sub_goals=receipt_sub_goals,
        evaluations=(),
        call=call_summary,
        failure=failure,
        reason=receipt_reason,
        benchmark_artifacts=receipt_artifacts,
        benchmark_verdict=benchmark_verdict,
    )

    return {
        "task_id": str(receipt_artifacts.get("task_id") or task_id),
        "world_runtime": world_runtime_label,
        "domain": domain_label,
        "tool_server_url": tool_server_url,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_ms": duration_ms,
        "errored": errored,
        "error_reason": error_reason,
        "retryable": retryable_fault,
        "benchmark_artifacts": receipt_artifacts,
        "benchmark_verdict": benchmark_verdict,
        "call_outcome": call_outcome,
        "receipt": receipt,
    }


__all__ = [
    "PLATFORM_BENCHMARK_ARTIFACT_KEYS",
    "STATUS_PENDING_GRADE",
    "AgentWorldFacade",
    "build_hosted_benchmark_agent_driver",
    "build_hosted_tau2_user_simulator_driver",
    "dispatch_benchmark_world_trial",
    "is_benchmark_world_release",
    "sanitize_benchmark_artifacts_for_receipt",
]
