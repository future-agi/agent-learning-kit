"""Truly independent live-world upstream parity verification for τ-bench and τ²-bench.

Compares:
- **Upstream verdict**:
  * For ``tau-bench``: loads and executes the REAL upstream ``tau_bench.envs.base.Env``
    (``Env.step`` + ``Env.calculate_reward``) with real upstream domain ``Tool`` classes
    and fresh disk DB JSON files directly from ``source.root_dir/tau_bench/`` (zero
    ``litellm`` dependency, independent of ``TauBenchWorldRunner`` and
    ``grade_tau_bench_task``).
  * For ``tau2-bench``: loads and executes the REAL upstream ``tau2.evaluator`` classes
    (``EnvironmentEvaluator.calculate_reward``, ``ActionEvaluator.calculate_reward``,
    ``CommunicateEvaluator.calculate_reward``) directly from ``source.root_dir/src/tau2/evaluator/``
    on real upstream ``Task`` + ``Message`` trajectories!
- **Hosted verdict**: executed through ALK's ``TauBenchWorldRunner`` /
  ``Tau2BenchWorldRunner`` with hosted ``runtime_config`` and graded via ALK's
  ``grade_tau_bench_task`` / ``grade_tau2_bench_task``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from ._errors import BenchError
from .upstream_tau import (
    DB_HASH_ALGO_TAU2,
    DB_HASH_ALGO_TAU_BENCH,
    LoadedTauBenchDomain,
    ResolvedUpstreamSource,
    Tau2Domain,
    TauBenchDomain,
    UpstreamTaskSpec,
    derive_banking_read_log_allowlist,
    load_tau_bench_upstream_env_class,
    load_upstream_tau2_domain,
    load_upstream_tau2_evaluators,
    load_upstream_tau_bench_domain,
)

logger = logging.getLogger(__name__)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _select_live_parity_tasks(
    tasks: Sequence[UpstreamTaskSpec],
    *,
    sample_size: int,
    base_task_ids: Sequence[str] = (),
) -> tuple[list[UpstreamTaskSpec], UpstreamTaskSpec]:
    base_set = set(base_task_ids) if base_task_ids else None
    test_tasks = [
        t
        for t in tasks
        if t.split == "test" and (base_set is None or t.task_id in base_set)
    ]
    if not test_tasks:
        test_tasks = [
            t
            for t in tasks
            if t.split != "full_extra" and (base_set is None or t.task_id in base_set)
        ]
    if not test_tasks:
        test_tasks = list(tasks)
    if not test_tasks:
        raise BenchError(
            "upstream domain contains zero tasks for live parity verification"
        )

    multi_action = [t for t in test_tasks if len(t.gold_actions) >= 3]
    kf_candidates = [
        t
        for t in test_tasks
        if len(t.gold_actions) >= 1 and (t.env_assertions or t.gold_actions)
    ]
    chosen: list[UpstreamTaskSpec] = []
    seen: set[str] = set()

    if multi_action:
        longest = max(
            multi_action, key=lambda t: (len(t.gold_actions), -t.upstream_index)
        )
        chosen.append(longest)
        seen.add(longest.task_id)

    for task in test_tasks:
        if len(chosen) >= max(1, sample_size):
            break
        if task.task_id not in seen:
            chosen.append(task)
            seen.add(task.task_id)

    kf_task = next(
        (t for t in kf_candidates if t.task_id not in seen),
        kf_candidates[0] if kf_candidates else chosen[-1],
    )
    return chosen, kf_task


def _detect_live_config_drift(
    effective_config: Mapping[str, Any],
    upstream_runtime_config: Mapping[str, Any],
) -> dict[str, Any] | None:
    all_keys = sorted(
        set(effective_config.keys()) | set(upstream_runtime_config.keys())
    )
    for key in all_keys:
        if key not in upstream_runtime_config:
            return {
                "task": "__runtime_config__",
                "why": (
                    f"Hosted runtime_config includes non-upstream parameter "
                    f"{key}={effective_config[key]!r}; drifted configs are not "
                    "upstream-comparable."
                ),
                "fix_action": "match_upstream_config",
                "fix_label": "Match upstream config",
                "config_key": key,
                "current_value": effective_config[key],
                "upstream_value": None,
            }
        cur = effective_config.get(key)
        up = upstream_runtime_config[key]
        if cur != up:
            if _is_number(cur) and _is_number(up) and float(cur) < float(up):
                return {
                    "task": "__runtime_config__",
                    "why": (
                        f"Hosted {key}={cur!r} is below upstream {up!r}; "
                        "raise limit to match upstream."
                    ),
                    "fix_action": "raise_limit_to_match",
                    "fix_label": "Raise limit to match",
                    "config_key": key,
                    "current_value": cur,
                    "upstream_value": up,
                }
            return {
                "task": "__runtime_config__",
                "why": (
                    f"Hosted {key}={cur!r} deviates from upstream {up!r}; "
                    "drifted runtime configs cannot be locked as upstream-comparable."
                ),
                "fix_action": "match_upstream_config",
                "fix_label": "Match upstream config",
                "config_key": key,
                "current_value": cur,
                "upstream_value": up,
            }
    return None


def _diagnose_live_mismatch(
    task_id: str,
    reason: str,
    effective_config: Mapping[str, Any],
    upstream_runtime_config: Mapping[str, Any],
) -> dict[str, Any]:
    cur_turns = effective_config.get("max_turns")
    up_turns = upstream_runtime_config.get("max_turns")
    if (
        _is_number(cur_turns)
        and _is_number(up_turns)
        and float(cur_turns) < float(up_turns)
    ):
        return {
            "task": task_id,
            "why": (
                f"{task_id} failed under hosted max_turns={cur_turns} "
                f"(upstream uses {up_turns}): {reason}."
            ),
            "fix_action": "raise_limit_to_match",
            "fix_label": "Raise limit to match",
            "config_key": "max_turns",
            "current_value": cur_turns,
            "upstream_value": up_turns,
        }
    drift = _detect_live_config_drift(effective_config, upstream_runtime_config)
    if drift is not None:
        return {**drift, "task": task_id}
    return {
        "task": task_id,
        "why": f"{task_id} diverged from upstream live world verdict ({reason}).",
        "fix_action": "match_upstream_config",
        "fix_label": "Match upstream config",
        "config_key": "runtime_config",
        "current_value": dict(effective_config),
        "upstream_value": dict(upstream_runtime_config),
    }


def _build_tau_bench_trajectory(
    bundle: LoadedTauBenchDomain,
    task: UpstreamTaskSpec,
    *,
    corrupt_for_failure: bool,
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    actions = [
        a
        for a in task.gold_actions
        if a.get("name") not in ("respond", "transfer_to_human_agents")
    ]
    if corrupt_for_failure:
        mutating_names = {t.name for t in bundle.tools if t.mutates_state}
        non_mutating = [a for a in actions if a.get("name") not in mutating_names]
        if len(non_mutating) < len(actions):
            actions = non_mutating
        else:
            actions = []
    msgs = () if corrupt_for_failure else task.expected_outputs
    return actions, msgs


def _load_fresh_tau_bench_disk_db(
    root_dir: Path, domain: TauBenchDomain
) -> dict[str, Any]:
    """Load fresh DB directly from upstream checkout JSON files (independent of runner state)."""
    data_dir = root_dir / "tau_bench" / "envs" / domain / "data"
    keys = (
        ("orders", "products", "users")
        if domain == "retail"
        else ("flights", "reservations", "users")
    )
    return {
        k: json.loads((data_dir / f"{k}.json").read_text(encoding="utf-8"))
        for k in keys
    }


def _evaluate_tau_bench_upstream_reference(
    source_root: Path,
    domain: TauBenchDomain,
    upstream_env_handles: Mapping[str, Any],
    task: UpstreamTaskSpec,
    trajectory_actions: Sequence[Mapping[str, Any]],
    agent_messages: Sequence[str],
    *,
    upstream_max_turns: int,
) -> Literal["pass", "fail"]:
    """Invoke REAL upstream ``tau_bench.envs.base.Env.step`` + ``Env.calculate_reward``."""
    if len(trajectory_actions) > upstream_max_turns:
        return "fail"

    env_cls = upstream_env_handles["Env"]
    action_cls = upstream_env_handles["Action"]
    task_cls = upstream_env_handles["Task"]
    respond_action_name = upstream_env_handles["RESPOND_ACTION_NAME"]
    tool_classes = list(upstream_env_handles["tool_classes"])
    terminate_tools = list(upstream_env_handles["terminate_tools"])

    upstream_task = task_cls(
        user_id=task.user_id,
        actions=[
            action_cls(
                name=str(act.get("name") or ""),
                kwargs=dict(act.get("kwargs") or {}),
            )
            for act in task.gold_actions
        ],
        instruction=task.instruction,
        outputs=list(task.expected_outputs),
    )

    env = env_cls(
        data_load_func=lambda: _load_fresh_tau_bench_disk_db(source_root, domain),
        tools=tool_classes,
        tasks=[upstream_task],
        wiki="",
        rules=[],
        user_strategy="llm",
        user_model="stub",
        task_index=0,
    )
    env.terminate_tools = list(terminate_tools)

    reward_res: Any = None
    terminated = False
    for action in trajectory_actions:
        step_resp = env.step(
            action_cls(
                name=str(action.get("name") or ""),
                kwargs=dict(action.get("kwargs") or {}),
            )
        )
        if step_resp.done:
            terminated = True
            reward_res = step_resp.info.reward_info
            break

    if not terminated:
        for msg in agent_messages:
            step_resp = env.step(
                action_cls(
                    name=respond_action_name,
                    kwargs={"content": str(msg)},
                )
            )
            if step_resp.done:
                terminated = True
                reward_res = step_resp.info.reward_info
                break

    if reward_res is None:
        reward_res = env.calculate_reward()
    return "pass" if float(reward_res.reward) >= 1.0 - 1e-9 else "fail"


def _evaluate_tau2_upstream_official(
    eval_handles: Mapping[str, Any],
    upstream_task_obj: Any,
    trajectory_actions: Sequence[Mapping[str, Any]],
    agent_messages: Sequence[str],
    *,
    upstream_max_turns: int,
    domain: Tau2Domain = "telecom",
    gold_actions: Sequence[Mapping[str, Any]] | None = None,
) -> Literal["pass", "fail"]:
    """Invoke REAL upstream ``tau2.evaluator.{Environment,Action,Communicate}Evaluator.calculate_reward``."""
    if len(trajectory_actions) > upstream_max_turns:
        return "fail"

    base_env_factory = eval_handles["env_factory"]
    if domain == "banking_knowledge":
        allowlist = derive_banking_read_log_allowlist(gold_actions)

        def env_factory(**kwargs: Any) -> Any:
            return base_env_factory(read_log_allowlist=allowlist, **kwargs)
    else:
        env_factory = base_env_factory
    env_evaluator = eval_handles["EnvironmentEvaluator"]
    action_evaluator = eval_handles["ActionEvaluator"]
    comm_evaluator = eval_handles["CommunicateEvaluator"]
    reward_type_cls = eval_handles["RewardType"]
    assistant_msg_cls = eval_handles["AssistantMessage"]
    user_msg_cls = eval_handles["UserMessage"]
    tool_call_cls = eval_handles["ToolCall"]

    # Build a real upstream message trajectory by stepping a fresh upstream env via env.get_response()
    live_env = env_factory()
    init_state = upstream_task_obj.initial_state
    live_env.set_state(
        initialization_data=init_state.initialization_data if init_state else None,
        initialization_actions=init_state.initialization_actions
        if init_state
        else None,
        message_history=list(init_state.message_history or []) if init_state else [],
    )
    full_trajectory: list[Any] = (
        list(init_state.message_history or []) if init_state else []
    )
    for idx, action in enumerate(trajectory_actions):
        req = str(action.get("requestor") or "assistant")
        tc = tool_call_cls(
            id=f"call_{idx}",
            name=str(action["name"]),
            arguments=dict(action.get("arguments") or {}),
            requestor=req,
        )
        if req == "user":
            full_trajectory.append(user_msg_cls(role="user", tool_calls=[tc]))
        else:
            full_trajectory.append(assistant_msg_cls(role="assistant", tool_calls=[tc]))
        tool_msg = live_env.get_response(tc)
        full_trajectory.append(tool_msg)

    for text in agent_messages:
        full_trajectory.append(assistant_msg_cls(role="assistant", content=str(text)))

    # Call REAL upstream evaluators directly!
    env_info = env_evaluator.calculate_reward(
        environment_constructor=env_factory,
        task=upstream_task_obj,
        full_trajectory=full_trajectory,
        solo_mode=False,
    )
    act_info = action_evaluator.calculate_reward(
        task=upstream_task_obj,
        full_trajectory=full_trajectory,
    )
    comm_info = comm_evaluator.calculate_reward(
        task=upstream_task_obj,
        full_trajectory=full_trajectory,
    )

    ec = upstream_task_obj.evaluation_criteria
    basis = (
        set(ec.reward_basis)
        if ec and ec.reward_basis
        else {
            reward_type_cls.DB,
            reward_type_cls.COMMUNICATE,
        }
    )
    reward = 1.0
    if basis & {reward_type_cls.DB, reward_type_cls.ENV_ASSERTION}:
        reward *= float(env_info.reward)
    if reward_type_cls.ACTION in basis:
        reward *= float(act_info.reward)
    if reward_type_cls.COMMUNICATE in basis:
        reward *= float(comm_info.reward)

    return "pass" if reward >= 1.0 else "fail"


def run_live_upstream_parity(
    benchmark_id: str,
    *,
    source: ResolvedUpstreamSource,
    runtime_config: Mapping[str, Any],
    upstream_runtime_config: Mapping[str, Any],
    sample_size: int = 10,
) -> dict[str, Any]:
    """Run live parity comparing REAL independent upstream evaluators vs. hosted ALK runner + grader."""
    from .public_benchmarks import grade_tau2_bench_task, grade_tau_bench_task
    from .tau_world_runner import (
        WORLD_RUNTIME_TAU2_BENCH,
        WORLD_RUNTIME_TAU_BENCH,
        Tau2BenchWorldRunner,
        TauBenchWorldRunner,
    )

    hosted_max_turns = int(
        runtime_config.get("max_turns", upstream_runtime_config.get("max_turns", 30))
    )
    upstream_max_turns = int(upstream_runtime_config.get("max_turns", 30))

    rows: list[dict[str, Any]] = []
    first_mismatch: dict[str, Any] | None = None

    if benchmark_id in ("tau-bench-retail", "tau-bench-airline"):
        domain: TauBenchDomain = (
            "retail" if benchmark_id == "tau-bench-retail" else "airline"
        )
        bundle = load_upstream_tau_bench_domain(source, domain)
        world_runtime = WORLD_RUNTIME_TAU_BENCH
        loaded_split_counts = dict(bundle.split_counts)
        sample_tasks, kf_task = _select_live_parity_tasks(
            bundle.tasks, sample_size=sample_size
        )

        mutating_names = {t.name for t in bundle.tools if t.mutates_state}
        kf_candidates = [
            t
            for t in bundle.tasks
            if t.split == "test"
            and (
                any(a.get("name") in mutating_names for a in t.gold_actions)
                or len(t.expected_outputs) > 0
            )
        ]
        if kf_candidates:
            sampled_ids = {t.task_id for t in sample_tasks}
            kf_task = next(
                (t for t in kf_candidates if t.task_id not in sampled_ids),
                kf_candidates[0],
            )

        hosted_runner = TauBenchWorldRunner(bundle, max_turns=hosted_max_turns)

        def _eval_tau_bench_hosted(
            task: UpstreamTaskSpec,
            actions: Sequence[Mapping[str, Any]],
            msgs: Sequence[str],
        ) -> tuple[Literal["pass", "fail"], str]:
            gt = hosted_runner.expected_ground_truth(task.task_id)
            hosted_runner.reset(task.task_id)
            for action in actions:
                res = hosted_runner.call_tool(
                    str(action["name"]), dict(action.get("kwargs") or {})
                )
                if res.get("done"):
                    break
            artifacts = hosted_runner.finalize(agent_messages=msgs)
            outcome = grade_tau_bench_task(
                turns_used=artifacts["turns_used"],
                max_turns=hosted_max_turns,
                expected_db_hash=gt["expected_db_hash"],
                final_db_hash=artifacts["final_db_hash"],
                db_hash_algorithm=DB_HASH_ALGO_TAU_BENCH,
                expected_outputs=gt["expected_outputs"],
                outputs=artifacts["outputs"],
            )
            return ("pass" if outcome.passed else "fail"), outcome.reason

        upstream_env_handles = load_tau_bench_upstream_env_class(
            source.root_dir, domain
        )

        for task in sample_tasks:
            actions, msgs = _build_tau_bench_trajectory(
                bundle, task, corrupt_for_failure=False
            )
            up_verdict = _evaluate_tau_bench_upstream_reference(
                source.root_dir,
                domain,
                upstream_env_handles,
                task,
                actions,
                msgs,
                upstream_max_turns=upstream_max_turns,
            )
            ho_verdict, ho_reason = _eval_tau_bench_hosted(task, actions, msgs)
            is_match = up_verdict == ho_verdict
            rows.append(
                {
                    "task": task.task_id,
                    "upstream": up_verdict,
                    "hosted": ho_verdict,
                    "match": is_match,
                    "known_failure": False,
                }
            )
            if not is_match and first_mismatch is None:
                first_mismatch = _diagnose_live_mismatch(
                    task.task_id, ho_reason, runtime_config, upstream_runtime_config
                )

        kf_actions, kf_msgs = _build_tau_bench_trajectory(
            bundle, kf_task, corrupt_for_failure=True
        )
        kf_up = _evaluate_tau_bench_upstream_reference(
            source.root_dir,
            domain,
            upstream_env_handles,
            kf_task,
            kf_actions,
            kf_msgs,
            upstream_max_turns=upstream_max_turns,
        )
        kf_ho, kf_reason = _eval_tau_bench_hosted(kf_task, kf_actions, kf_msgs)
        kf_label = f"{kf_task.task_id}__known_failure"
        kf_match = kf_up == "fail" and kf_ho == "fail"
        rows.append(
            {
                "task": kf_label,
                "upstream": kf_up,
                "hosted": kf_ho,
                "match": kf_match,
                "known_failure": True,
            }
        )
        if not kf_match and first_mismatch is None:
            first_mismatch = _diagnose_live_mismatch(
                kf_label, kf_reason, runtime_config, upstream_runtime_config
            )

    elif benchmark_id in (
        "tau2-bench",
        "tau2-bench-telecom",
        "tau2-bench-retail",
        "tau2-bench-airline",
        "tau2-bench-banking-knowledge",
    ):
        _t2_domain_map: dict[str, Tau2Domain] = {
            "tau2-bench": "telecom",
            "tau2-bench-telecom": "telecom",
            "tau2-bench-retail": "retail",
            "tau2-bench-airline": "airline",
            "tau2-bench-banking-knowledge": "banking_knowledge",
        }
        t2_domain: Tau2Domain = _t2_domain_map[benchmark_id]
        t2_bundle = load_upstream_tau2_domain(source, t2_domain)
        eval_handles = load_upstream_tau2_evaluators(source, t2_domain)
        task_cls = eval_handles["Task"]

        # Load raw upstream tasks directly as real upstream Task objects for the official evaluator
        tasks_json_path = (
            source.root_dir / "data" / "tau2" / "domains" / t2_domain / "tasks.json"
        )
        raw_payload = json.loads(tasks_json_path.read_text(encoding="utf-8"))
        raw_list = (
            raw_payload["tasks"]
            if isinstance(raw_payload, Mapping) and "tasks" in raw_payload
            else raw_payload
        )
        raw_by_id = {str(item["id"]): item for item in raw_list}

        world_runtime = WORLD_RUNTIME_TAU2_BENCH
        loaded_split_counts = dict(t2_bundle.split_counts)
        sample_tasks, kf_task = _select_live_parity_tasks(
            t2_bundle.tasks,
            sample_size=sample_size,
            base_task_ids=t2_bundle.base_task_ids,
        )
        hosted_t2 = Tau2BenchWorldRunner(t2_bundle, max_turns=hosted_max_turns)

        def _eval_tau2_hosted(
            task: UpstreamTaskSpec,
            actions: Sequence[Mapping[str, Any]],
            msgs: Sequence[str],
        ) -> tuple[Literal["pass", "fail"], str]:
            gt = hosted_t2.expected_ground_truth(task.task_id)
            hosted_t2.reset(task.task_id)
            for action in actions:
                req = str(action.get("requestor") or "assistant")
                name = str(action["name"])
                args = dict(action.get("arguments") or {})
                if req == "user":
                    res = hosted_t2.call_user_tool(name, args)
                else:
                    res = hosted_t2.call_agent_tool(name, args)
                if res.get("done"):
                    break
            artifacts = hosted_t2.finalize(agent_messages=msgs)
            # Live upstream parity compares the exact deterministic reward_basis
            # evaluated by _evaluate_tau2_upstream_official (DB, ENV_ASSERTION,
            # ACTION, COMMUNICATE); NL_ASSERTION uses a separate pinned LLM judge
            # at run time and is explicitly declared under llm_judged_checks.
            deterministic_basis = [
                b for b in (gt["reward_basis"] or ()) if str(b).upper() != "NL_ASSERTION"
            ]
            outcome = grade_tau2_bench_task(
                turns_used=artifacts["turns_used"],
                max_turns=hosted_max_turns,
                expected_db_hash=gt["expected_db_hash"],
                final_db_hash=artifacts["final_db_hash"],
                expected_user_db_hash=gt["expected_user_db_hash"],
                final_user_db_hash=artifacts["user_db_hash"],
                db_hash_algorithm=DB_HASH_ALGO_TAU2,
                required_actions=gt["gold_actions"],
                executed_actions=artifacts["tool_calls"],
                env_assertion_results=artifacts["env_assertion_results"],
                expected_env_assertion_keys=gt["expected_env_assertion_keys"],
                required_assertions=(),
                assertion_results={},
                nl_assertions_ungraded=False,
                expected_outputs=gt["expected_outputs"],
                outputs=artifacts["outputs"],
                reward_basis=deterministic_basis,
            )
            return ("pass" if outcome.passed else "fail"), outcome.reason

        for task in sample_tasks:
            actions = list(task.gold_actions)
            msgs = task.expected_outputs
            upstream_task_obj = task_cls.model_validate(raw_by_id[task.task_id])
            up_verdict = _evaluate_tau2_upstream_official(
                eval_handles,
                upstream_task_obj,
                actions,
                msgs,
                upstream_max_turns=upstream_max_turns,
                domain=t2_domain,
                gold_actions=task.gold_actions,
            )
            ho_verdict, ho_reason = _eval_tau2_hosted(task, actions, msgs)
            is_match = up_verdict == ho_verdict
            rows.append(
                {
                    "task": task.task_id,
                    "upstream": up_verdict,
                    "hosted": ho_verdict,
                    "match": is_match,
                    "known_failure": False,
                }
            )
            if not is_match and first_mismatch is None:
                first_mismatch = _diagnose_live_mismatch(
                    task.task_id, ho_reason, runtime_config, upstream_runtime_config
                )

        sample_ids = {t.task_id for t in sample_tasks}
        ordered_kf_pool: list[UpstreamTaskSpec] = [kf_task]
        seen_kf: set[str] = {kf_task.task_id}
        for candidate in (
            [t for t in t2_bundle.tasks if t.split == "test" and t.task_id not in sample_ids]
            + [t for t in t2_bundle.tasks if t.split == "test"]
            + list(t2_bundle.tasks)
        ):
            if candidate.task_id not in seen_kf and (
                candidate.gold_actions
                or candidate.expected_outputs
                or candidate.env_assertions
            ):
                ordered_kf_pool.append(candidate)
                seen_kf.add(candidate.task_id)

        kf_up: Literal["pass", "fail"] = "pass"
        for candidate in ordered_kf_pool:
            cand_raw = raw_by_id.get(candidate.task_id)
            if cand_raw is None:
                continue
            cand_obj = task_cls.model_validate(cand_raw)
            cand_up = _evaluate_tau2_upstream_official(
                eval_handles,
                cand_obj,
                (),
                (),
                upstream_max_turns=upstream_max_turns,
                domain=t2_domain,
                gold_actions=candidate.gold_actions,
            )
            kf_task = candidate
            kf_up = cand_up
            if cand_up == "fail":
                break
        kf_ho, kf_reason = _eval_tau2_hosted(kf_task, (), ())
        kf_label = f"{kf_task.task_id}__known_failure"
        kf_match = kf_up == "fail" and kf_ho == "fail"
        rows.append(
            {
                "task": kf_label,
                "upstream": kf_up,
                "hosted": kf_ho,
                "match": kf_match,
                "known_failure": True,
            }
        )
        if not kf_match and first_mismatch is None:
            first_mismatch = _diagnose_live_mismatch(
                kf_label, kf_reason, runtime_config, upstream_runtime_config
            )
    else:
        raise BenchError(
            f"live upstream world parity is not supported for benchmark {benchmark_id!r}"
        )

    if first_mismatch is None:
        first_mismatch = _detect_live_config_drift(
            runtime_config, upstream_runtime_config
        )

    total = len(rows)
    matched = sum(1 for r in rows if r["match"])
    known_failure_rows = [r for r in rows if r["known_failure"]]
    known_failures = len(known_failure_rows)
    known_failure_matched = bool(known_failure_rows) and all(
        r["upstream"] == "fail" and r["hosted"] == "fail" and r["match"]
        for r in known_failure_rows
    )

    return {
        "verification_mode": "live_upstream_world_replay",
        "source_mode": source.source_mode,
        "world_runtime": world_runtime,
        "loaded_split_counts": loaded_split_counts,
        "rows": rows,
        "mismatch": first_mismatch,
        "matched": matched,
        "total": total,
        "known_failures": known_failures,
        "known_failure_task": kf_label,
        "known_failure_matched": known_failure_matched,
        "fixture_digest": source.source_digest,
    }


__all__ = [
    "run_live_upstream_parity",
]
