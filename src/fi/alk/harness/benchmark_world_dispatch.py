"""Hosted harness dispatch for executable public benchmark world releases.

Detects sealed ``tau_bench_world`` / ``tau2_bench_world`` releases, boots the
agent-facing runner with ``load_verifier=False`` (held-out verifier ground truth
is NEVER loaded into memory during the agent run!), wraps it in a closure-backed
:class:`AgentWorldFacade` with ZERO ``._runner`` attribute, optionally exposes
ONLY the loopback Agent Door of :class:`TauWorldToolServer`, sanitizes outbound
``benchmark_artifacts`` to the exact Platform serializer allowlist (omitting
large ``final_db`` / ``final_user_db`` payloads from wire receipts), and emits
a neutral ``pending_grade`` :class:`ResultReceipt` compatible with
:func:`fi.alk.harness.outbound.build_result_receipt`.
"""

from __future__ import annotations

import inspect
import json
import tarfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fi.alk.bench._errors import BenchError
from fi.alk.bench.tau_world_runner import (
    BENCHMARK_WORLD_RUNTIMES,
    AgentWorldFacade,
    Tau2BenchWorldRunner,
    TauWorldToolServer,
    load_benchmark_world_runner,
)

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

# Exact keys accepted by Platform HarnessBenchmarkTrialArtifactsSerializer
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
        "env_assertion_checks",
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
    if isinstance(driver_result, CallOutcome):
        return [str(m) for m in (driver_result.messages or ())]
    if hasattr(driver_result, "messages") and not isinstance(driver_result, Mapping):
        raw_msgs = getattr(driver_result, "messages", None)
        if isinstance(raw_msgs, Sequence) and not isinstance(raw_msgs, (str, bytes)):
            return [str(m) for m in raw_msgs]
    if isinstance(driver_result, str):
        return [driver_result]
    if isinstance(driver_result, Mapping):
        msgs = (
            driver_result.get("agent_messages")
            or driver_result.get("outputs")
            or driver_result.get("messages")
        )
        if isinstance(msgs, Sequence) and not isinstance(msgs, (str, bytes)):
            out: list[str] = []
            for m in msgs:
                if isinstance(m, Mapping) and "content" in m:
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
    scenario_by_key = {
        str(getattr(sc, "scenario_key", "")): sc
        for sc in scenarios
        if getattr(sc, "scenario_key", None)
    }

    def _driver(
        facade: AgentWorldFacade,
        observation: dict[str, Any],
        *,
        tool_server_url: str | None = None,
    ) -> Any:
        task_id = str(observation.get("task_id") or "")
        scenario_obj = scenario_by_key.get(task_id)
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
            observation.get("bundle_digest") or bundle_digest or ("sha256:" + "0" * 64)
        )
        runtime = EnvironmentRuntime(
            runtime_id=new_runtime_id(resolved_digest, 0),
            world_index=0,
            bundle_digest=resolved_digest,
            state=RuntimeState.READY,
            endpoints=endpoints,
            metadata={
                "world_runtime": observation.get("world_runtime"),
                "domain": observation.get("domain"),
                "max_turns": observation.get("max_turns"),
                "agent_instructions": agent_instructions,
            },
        )
        target_scenario = scenario_obj if scenario_obj is not None else observation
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


def dispatch_benchmark_world_trial(
    release_path: str | Path,
    task_id: str,
    agent_driver: Callable[..., Any],
    *,
    suite_archive: str | Path | None = None,
    suite_path: str | Path | None = None,
    expected_env_digest: str | None = None,
    user_simulator_driver: Callable[..., Any] | None = None,
    require_user_simulator_for_tau2: bool = False,
    max_turns: int | None = None,
    expose_http_tool_door: bool = False,
    nl_judge: Callable[..., Any] | None = None,
    scenario_id: str | None = None,
    scenario_attempt: int = 1,
    world_index: int = 0,
) -> dict[str, Any]:
    """Execute one benchmark trial with true in-process ground-truth isolation.

    - Loads the agent-facing runner with ``load_verifier=False`` (held-out verifier
      ground truth is NEVER loaded into memory during the agent run!).
    - Wraps the runner in a closure-isolated :class:`AgentWorldFacade` with ZERO
      ``._runner`` attribute.
    - Sanitizes outbound ``benchmark_artifacts`` to the exact Platform allowlist
      and omits large ``final_db`` / ``final_user_db`` payloads from wire receipts.
    - Emits neutral ``pending_grade`` status + inconclusive ``benchmark_grade``
      sub-goal on completion, and contained errored receipts when boot or
      ``agent_driver`` fails.
    """
    started_at = _utc_now_iso()
    t0 = time.monotonic()
    tool_server_url: str | None = None
    errored = False
    error_reason: str | None = None
    failure_domain = "environment"
    failure_code = "benchmark_world_error"
    driver_result: Any = None
    runner: Any = None
    world_runtime_label: str | None = None
    domain_label: str | None = None

    try:
        runner = load_benchmark_world_runner(
            release_path,
            suite_archive=suite_archive,
            suite_path=suite_path,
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

        try:
            if expose_http_tool_door:
                with TauWorldToolServer(runner) as server:
                    tool_server_url = server.agent_base_url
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
                            driver_result = _invoke_agent_driver(
                                agent_driver,
                                facade=facade,
                                observation=observation,
                                tool_server_url=tool_server_url,
                            )
                            sim_future.result()
                    else:
                        driver_result = _invoke_agent_driver(
                            agent_driver,
                            facade=facade,
                            observation=observation,
                            tool_server_url=tool_server_url,
                        )
            else:
                if user_simulator_driver is not None:
                    import concurrent.futures

                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=1
                    ) as sim_pool:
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
                        driver_result = _invoke_agent_driver(
                            agent_driver,
                            facade=facade,
                            observation=observation,
                            tool_server_url=None,
                        )
                        sim_future.result()
                else:
                    driver_result = _invoke_agent_driver(
                        agent_driver,
                        facade=facade,
                        observation=observation,
                        tool_server_url=None,
                    )
        except Exception as driver_exc:
            errored = True
            error_reason = str(driver_exc)
            failure_domain = "agent"
            failure_code = "target_agent_failed"
            raw_artifacts: dict[str, Any] = {
                "task_id": task_id,
                "domain": runner.domain,
                "world_runtime": runner.world_runtime,
                "upstream_revision": runner.upstream_revision,
                "errored": True,
                "error_reason": error_reason,
                "turns_used": runner._turns_used,
                "turns": runner._turns_used,
                "outputs": list(runner._agent_messages),
                "tool_calls": list(runner._tool_calls),
            }
        else:
            extra_messages = _extract_agent_messages(driver_result)
            raw_artifacts = runner.finalize(agent_messages=extra_messages)
            if raw_artifacts.get("errored"):
                errored = True
                error_reason = str(
                    raw_artifacts.get("error_reason") or "benchmark world runtime error"
                )
    except Exception as exc:
        errored = True
        error_reason = str(exc)
        raw_artifacts = {
            "task_id": task_id,
            "domain": getattr(runner, "domain", None),
            "world_runtime": getattr(runner, "world_runtime", None),
            "upstream_revision": getattr(runner, "upstream_revision", None),
            "errored": True,
            "error_reason": error_reason,
            "turns_used": 0,
            "turns": 0,
            "outputs": [],
            "tool_calls": [],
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

    call_outcome = CallOutcome(
        calls=recorded_calls,
        turns=turns,
        started_at=started_at,
        ended_at=ended_at,
        duration_ms=duration_ms,
        messages=tuple(receipt_artifacts.get("outputs") or ()),
        evidence_collected=not errored,
        benchmark_artifacts=receipt_artifacts,
    )

    call_summary = CallSummary(
        started_at=started_at,
        ended_at=ended_at,
        duration_ms=duration_ms,
        turns=turns,
    )
    failure = (
        ReceiptFailure(
            domain=failure_domain,
            stage="running",
            code=failure_code,
            message=error_reason or "benchmark world trial errored",
        )
        if errored
        else None
    )
    receipt_sub_goals: tuple[SubGoalResult, ...] = (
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
    receipt = ResultReceipt(
        scenario_key=str(receipt_artifacts.get("task_id") or task_id),
        scenario_id=str(scenario_id or receipt_artifacts.get("task_id") or task_id),
        scenario_attempt=scenario_attempt,
        world_index=world_index,
        status="errored" if errored else STATUS_PENDING_GRADE,
        sub_goals=receipt_sub_goals,
        evaluations=(),
        call=call_summary,
        failure=failure,
        reason=error_reason if errored else "pending_platform_grading",
        benchmark_artifacts=receipt_artifacts,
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
        "benchmark_artifacts": receipt_artifacts,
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
