"""Executable world runners for upstream τ-bench (Retail & Airline) and τ²-bench (Telecom, Retail, Airline).

Provides real per-trial execution worlds with:
- Fresh deep-copied per-trial DB isolation (zero cross-trial state leakage).
- Strict three-way separation:
  * Agent-visible metadata & assistant-only tools (``reset()``, :class:`AgentWorldFacade`,
    Agent Door).
  * User-simulator briefs & ``user:*`` dual-control tools (``user_simulator_brief()``,
    authenticated Private Controller Door).
  * Held-out verifier ground truth (``verifier/scenarios/*.json`` in ``suite_release.tar.gz``).
- Sealed bundle integrity verification (``release.json`` digest + per-file
  ``world/manifest_checksums.json``) before executing bundled code.
- Reproducible two-archive bootable releases (``env_archive`` + optional ``suite_archive``)
  that execute with ZERO external repository checkout.
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
import os
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from ._errors import BenchError
from .tau_world_sealing import (
    BENCHMARK_WORLD_RUNTIMES,
    WORLD_RUNTIME_CONTAINER_SHELL,
    WORLD_RUNTIME_FUNCTION_CALLING,
    WORLD_RUNTIME_SWE_REPO_PATCH,
    WORLD_RUNTIME_TAU2_BENCH,
    WORLD_RUNTIME_TAU_BENCH,
    WORLD_RUNTIME_VERIFIABLE_REASONING,
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_selected_domain_tasks,
    _resolve_unpacked_release_dirs,
    _safe_task_slug,
    _verify_sealed_release_integrity,
    _write_reproducible_tar_gz,
    build_executable_world_files,
    load_user_simulator_brief,
    load_verifier_ground_truth,
    safe_task_slug,
    seal_executable_benchmark_bundle,
    unpack_executable_benchmark_release,
)
from .tau_world_server import (
    _LOOPBACK_HOSTS,
    MAX_REQUEST_BODY_BYTES,
    AgentWorldFacade,
    TauWorldToolServer,
)
from .upstream_tau import (
    DB_HASH_ALGO_TAU2,
    DB_HASH_ALGO_TAU_BENCH,
    LoadedTau2Domain,
    LoadedTauBenchDomain,
    Tau2Domain,
    TauBenchDomain,
    UpstreamToolSpec,
    compute_upstream_tau_bench_db_hash,
    derive_banking_read_log_allowlist,
    load_tau2_env_factory_from_bundle,
    load_tau_bench_tools_from_dir,
)

logger = logging.getLogger(__name__)

TAU2_PINNED_NL_JUDGE_MODEL = "gpt-4.1-2025-04-14"
TAU2_PINNED_NL_JUDGE_TEMPERATURE = 0.0
TAU2_PINNED_NL_JUDGE_SEED = 42
_STOP_SIGNAL = "###STOP###"


def _json_normalize_default_str(obj: Any) -> Any:
    """JSON-normalize Pydantic model dumps via ``default=str`` (matching upstream ``tau2/utils/utils.py``)."""
    return json.loads(json.dumps(obj, sort_keys=True, default=str))


# --- TauBenchWorldRunner -------------------------------------------------------------


class TauBenchWorldRunner:
    """Executable per-trial world runner for upstream ``tau-bench`` (Retail & Airline)."""

    world_runtime: str = WORLD_RUNTIME_TAU_BENCH

    def __init__(
        self,
        domain_bundle: LoadedTauBenchDomain | None = None,
        *,
        domain: TauBenchDomain | None = None,
        benchmark_id: str | None = None,
        upstream_revision: str | None = None,
        wiki: str | None = None,
        rules: Sequence[str] = (),
        initial_db: Mapping[str, Any] | None = None,
        tools: Sequence[UpstreamToolSpec] = (),
        tool_handlers: Mapping[str, Callable[..., str]] | None = None,
        terminate_tools: Sequence[str] = ("transfer_to_human_agents",),
        agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        user_briefs: Mapping[str, Mapping[str, Any]] | None = None,
        verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        task_aliases: Mapping[str, str] | None = None,
        max_turns: int | None = 30,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        if domain_bundle is not None:
            domain = domain_bundle.domain
            benchmark_id = domain_bundle.benchmark_id
            upstream_revision = domain_bundle.source.upstream_revision
            wiki = domain_bundle.wiki
            rules = domain_bundle.rules
            initial_db = domain_bundle.initial_db
            tools = domain_bundle.tools
            tool_handlers = domain_bundle.tool_handlers
            terminate_tools = domain_bundle.terminate_tools
            agent_tasks = {
                t.task_id: t.to_agent_visible_dict() for t in domain_bundle.tasks
            }
            user_briefs = {
                t.task_id: t.to_user_simulator_dict() for t in domain_bundle.tasks
            }
            verifier_tasks = {
                t.task_id: t.to_verifier_dict(
                    expected_db_hash=None,
                    db_hash_algorithm=DB_HASH_ALGO_TAU_BENCH,
                )
                for t in domain_bundle.tasks
            }
            task_aliases = domain_bundle.task_aliases

        if domain is None or initial_db is None or tool_handlers is None:
            raise BenchError(
                "TauBenchWorldRunner requires a LoadedTauBenchDomain or explicit domain/initial_db/tool_handlers"
            )
        self.domain: TauBenchDomain = domain
        self.benchmark_id = benchmark_id or f"tau-bench-{domain}"
        self.upstream_revision = upstream_revision or "local-checkout"
        self.wiki = str(wiki or "")
        self.rules = tuple(str(r) for r in rules)
        self._initial_db = copy.deepcopy(dict(initial_db))
        self.initial_db_hash = compute_upstream_tau_bench_db_hash(self._initial_db)
        self._tools = tuple(tools)
        self._tool_handlers = dict(tool_handlers)
        self._terminate_tools = frozenset(terminate_tools)
        self._agent_tasks: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (agent_tasks or {}).items()
        }
        self._user_briefs: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (user_briefs or {}).items()
        }
        self._verifier_tasks: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (verifier_tasks or {}).items()
        }
        self._task_aliases: dict[str, str] = {
            str(k): str(v) for k, v in (task_aliases or {}).items()
        }
        self._expected_gt_cache: dict[str, dict[str, Any]] = {}
        self._max_turns = max_turns
        self._temp_dir = _temp_dir

        # Per-trial mutable state
        self._current_task_id: str | None = None
        self._db: dict[str, Any] = copy.deepcopy(self._initial_db)
        self._turns_used: int = 0
        self._tool_calls: list[dict[str, Any]] = []
        self._agent_messages: list[str] = []
        self._terminated: bool = False
        self._errored: bool = False
        self._error_reason: str | None = None

    @classmethod
    def from_domain_bundle(
        cls,
        domain_bundle: LoadedTauBenchDomain,
        *,
        max_turns: int | None = 30,
    ) -> TauBenchWorldRunner:
        return cls(domain_bundle, max_turns=max_turns)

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
    ) -> TauBenchWorldRunner:
        """Boot a ``TauBenchWorldRunner`` purely from sealed release archive(s) or directory."""
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive if load_verifier else None,
            suite_path=suite_path if load_verifier else None,
            expected_env_digest=expected_env_digest,
            unpack_suite=load_verifier,
            auto_discover_suite=load_verifier,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            world_dir = env_root / "world"
            cfg = json.loads(
                (world_dir / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_TAU_BENCH:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_TAU_BENCH!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            domain = cfg["domain"]
            benchmark_id = str(cfg.get("benchmark_id") or f"tau-bench-{domain}")
            upstream_revision = str(cfg.get("upstream_revision") or "sealed")
            wiki = (world_dir / "wiki.md").read_text(encoding="utf-8")
            rules = json.loads((world_dir / "rules.json").read_text(encoding="utf-8"))
            terminate_tools = tuple(
                cfg.get("terminate_tools") or ("transfer_to_human_agents",)
            )

            initial_db: dict[str, Any] = {}
            db_dir = world_dir / "initial_db"
            for json_file in sorted(db_dir.glob("*.json")):
                initial_db[json_file.stem] = json.loads(
                    json_file.read_text(encoding="utf-8")
                )

            tools, tool_handlers = load_tau_bench_tools_from_dir(world_dir / "tools")
            agent_tasks, _, user_briefs, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )
            task_aliases = dict(cfg.get("task_aliases") or {})
            resolved_max_turns = (
                max_turns if max_turns is not None else cfg.get("default_max_turns", 30)
            )
            return cls(
                domain=domain,
                benchmark_id=benchmark_id,
                upstream_revision=upstream_revision,
                wiki=wiki,
                rules=rules,
                initial_db=initial_db,
                tools=tools,
                tool_handlers=tool_handlers,
                terminate_tools=terminate_tools,
                agent_tasks=agent_tasks,
                user_briefs=user_briefs,
                verifier_tasks=verifier_tasks,
                task_aliases=task_aliases,
                max_turns=resolved_max_turns,
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    def close(self) -> None:
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def _resolve_task_id(self, task_id: str) -> str:
        if (
            task_id in self._agent_tasks
            or task_id in self._user_briefs
            or task_id in self._verifier_tasks
        ):
            return task_id
        mapped = self._task_aliases.get(task_id)
        if mapped and (
            mapped in self._agent_tasks
            or mapped in self._user_briefs
            or mapped in self._verifier_tasks
        ):
            return mapped
        raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def list_tools(self) -> list[dict[str, Any]]:
        """Return assistant-only OpenAI tool definitions for this domain."""
        return [copy.deepcopy(t.openai_schema) for t in self._tools]

    def user_simulator_brief(self, task_id: str) -> dict[str, Any]:
        """Return user-simulator brief (NEVER exposed to the agent under test)."""
        resolved_id = self._resolve_task_id(task_id)
        brief = self._user_briefs.get(resolved_id)
        if brief is None:
            raise BenchError(
                f"user simulator brief not loaded for task {resolved_id!r}"
            )
        return copy.deepcopy(brief)

    def reset(self, task_id: str) -> dict[str, Any]:
        """Reset to a fresh deep-copied DB and return strictly agent-visible state ONLY."""
        resolved_id = self._resolve_task_id(task_id)
        self._current_task_id = resolved_id
        self._db = copy.deepcopy(self._initial_db)
        self._turns_used = 0
        self._tool_calls = []
        self._agent_messages = []
        self._terminated = False
        self._errored = False
        self._error_reason = None
        return {
            "task_id": resolved_id,
            "domain": self.domain,
            "wiki": self.wiki,
            "rules": list(self.rules),
            "tools": self.list_tools(),
            "max_turns": self._max_turns,
        }

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a real upstream tool against the live per-trial DB with termination & turn guards."""
        if self._current_task_id is None:
            raise BenchError("runner.reset(task_id) must be called before call_tool()")
        if arguments is not None and not isinstance(arguments, Mapping):
            raise BenchError(
                f"tool arguments for {tool_name!r} must be a JSON object/mapping, "
                f"got {type(arguments).__name__}"
            )
        args = copy.deepcopy(dict(arguments or {}))

        # Enforce termination: refuse all further calls once terminated without mutating DB!
        if self._terminated:
            err_msg = (
                "Error: episode already terminated; further tool calls are refused"
            )
            return {
                "tool_name": tool_name,
                "result": err_msg,
                "error": True,
                "done": True,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }

        if self._max_turns is not None and self._turns_used >= self._max_turns:
            self._turns_used += 1
            self._terminated = True
            err_msg = (
                f"Error: exceeded max_turns ({self._turns_used} > {self._max_turns})"
            )
            self._tool_calls.append(
                {
                    "turn": self._turns_used,
                    "name": tool_name,
                    "arguments": args,
                    "result": err_msg,
                    "error": True,
                }
            )
            return {
                "tool_name": tool_name,
                "result": err_msg,
                "error": True,
                "done": True,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }

        self._turns_used += 1
        handler = self._tool_handlers.get(tool_name)
        is_error = False
        if handler is None:
            result_str = f"Unknown action {tool_name}"
            is_error = True
        else:
            try:
                raw_res = handler(data=self._db, **args)
                result_str = str(raw_res)
            except Exception as exc:
                result_str = f"Error: {exc}"
                is_error = True

        if tool_name in self._terminate_tools:
            self._terminated = True

        self._tool_calls.append(
            {
                "turn": self._turns_used,
                "name": tool_name,
                "arguments": args,
                "result": result_str,
                "error": is_error,
            }
        )
        return {
            "tool_name": tool_name,
            "result": result_str,
            "error": is_error,
            "done": self._terminated,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
        }

    def record_agent_message(self, content: str) -> None:
        self._agent_messages.append(str(content))

    def step_respond(self, content: str) -> dict[str, Any]:
        if self._current_task_id is None:
            raise BenchError(
                "runner.reset(task_id) must be called before step_respond()"
            )
        if self._terminated:
            return {
                "recorded": False,
                "content": str(content),
                "error": True,
                "turns_used": self._turns_used,
                "done": True,
            }
        text = str(content)
        self._agent_messages.append(text)
        if _STOP_SIGNAL in text:
            self._terminated = True
        return {
            "recorded": True,
            "content": text,
            "turns_used": self._turns_used,
            "done": self._terminated,
        }

    def get_db_hash(self) -> str:
        return compute_upstream_tau_bench_db_hash(self._db)

    def finalize(
        self,
        agent_messages: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Return ``benchmark_trial_artifacts`` strictly matching Platform serializer contract."""
        if self._current_task_id is None:
            raise BenchError("runner.reset(task_id) must be called before finalize()")
        outputs = list(self._agent_messages)
        if agent_messages and not self._terminated:
            outputs.extend(str(m) for m in agent_messages)
        out: dict[str, Any] = {
            "task_id": self._current_task_id,
            "domain": self.domain,
            "world_runtime": self.world_runtime,
            "upstream_revision": self.upstream_revision,
            "db_hash_algorithm": DB_HASH_ALGO_TAU_BENCH,
            "final_db": copy.deepcopy(self._db),
            "final_db_hash": self.get_db_hash(),
            "outputs": outputs,
            "turns_used": self._turns_used,
            "turns": self._turns_used,
            "tool_calls": copy.deepcopy(self._tool_calls),
            "max_turns": self._max_turns,
            "terminated": self._terminated,
            "errored": self._errored,
        }
        if self._error_reason is not None:
            out["error_reason"] = self._error_reason
        return out

    def expected_ground_truth(self, task_id: str) -> dict[str, Any]:
        """Return held-out verifier ground truth (for verifier use ONLY, NEVER agent-visible)."""
        resolved_id = self._resolve_task_id(task_id)
        if resolved_id in self._expected_gt_cache:
            return copy.deepcopy(self._expected_gt_cache[resolved_id])
        vf = self._verifier_tasks.get(resolved_id)
        if vf is None:
            raise BenchError(
                f"held-out verifier ground truth not loaded for task {resolved_id!r}"
            )
        expected_db_hash = vf.get("expected_db_hash")
        if not expected_db_hash:
            gold_db = copy.deepcopy(self._initial_db)
            for action in vf.get("gold_actions") or ():
                name = str(action.get("name") or "")
                if name == "respond" or name in self._terminate_tools:
                    continue
                handler = self._tool_handlers.get(name)
                if handler is None:
                    logger.warning(
                        "gold action %r for task %r missing from tool_handlers",
                        name,
                        resolved_id,
                    )
                    continue
                kwargs = dict(action.get("kwargs") or {})
                try:
                    handler(data=gold_db, **kwargs)
                except Exception as exc:
                    logger.warning(
                        "gold action %s(%s) for task %r raised: %s",
                        name,
                        kwargs,
                        resolved_id,
                        exc,
                    )
            expected_db_hash = compute_upstream_tau_bench_db_hash(gold_db)

        gt = {
            "task_id": resolved_id,
            "domain": self.domain,
            "expected_db_hash": str(expected_db_hash),
            "db_hash_algorithm": str(
                vf.get("db_hash_algorithm") or DB_HASH_ALGO_TAU_BENCH
            ),
            "gold_actions": copy.deepcopy(list(vf.get("gold_actions") or ())),
            "expected_outputs": tuple(
                str(x) for x in (vf.get("expected_outputs") or ())
            ),
        }
        self._expected_gt_cache[resolved_id] = gt
        return copy.deepcopy(gt)


# --- Tau2BenchWorldRunner ------------------------------------------------------------


def _invoke_pinned_nl_judge(
    judge_fn: Callable[..., Any],
    *,
    nl_assertions: Sequence[str],
    outputs: Sequence[str],
    task_id: str,
) -> dict[str, bool]:
    """Invoke a pluggable NL assertion judge callable with pinned config metadata."""
    from .public_benchmarks import TAU2_NL_JUDGE_PROMPT_DIGEST

    sig = inspect.signature(judge_fn)
    params = sig.parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    all_kwargs = {
        "nl_assertions": list(nl_assertions),
        "assertions": list(nl_assertions),
        "outputs": list(outputs),
        "conversation": list(outputs),
        "task_id": task_id,
        "judge_model_id": TAU2_PINNED_NL_JUDGE_MODEL,
        "temperature": TAU2_PINNED_NL_JUDGE_TEMPERATURE,
        "seed": TAU2_PINNED_NL_JUDGE_SEED,
        "judge_prompt_digest": TAU2_NL_JUDGE_PROMPT_DIGEST,
    }
    if has_var_kw:
        raw = judge_fn(
            nl_assertions=list(nl_assertions),
            outputs=list(outputs),
            task_id=task_id,
            judge_model_id=TAU2_PINNED_NL_JUDGE_MODEL,
            temperature=TAU2_PINNED_NL_JUDGE_TEMPERATURE,
            seed=TAU2_PINNED_NL_JUDGE_SEED,
            judge_prompt_digest=TAU2_NL_JUDGE_PROMPT_DIGEST,
        )
    else:
        matched_kw = {k: v for k, v in all_kwargs.items() if k in params}
        if matched_kw:
            raw = judge_fn(**matched_kw)
        else:
            raw = judge_fn(list(nl_assertions), list(outputs))

    if isinstance(raw, Mapping):
        if "results" in raw and isinstance(raw["results"], list):
            out: dict[str, bool] = {}
            for row in raw["results"]:
                if isinstance(row, Mapping) and "expectedOutcome" in row:
                    out[str(row["expectedOutcome"])] = bool(row.get("metExpectation"))
            return out
        return {str(k): bool(v) for k, v in raw.items()}
    raise BenchError(
        f"nl_judge must return a mapping {{assertion: bool}} or upstream results object, "
        f"got {type(raw).__name__!r}"
    )


def _validate_judge_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return base_url.rstrip("/")
    if parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        return base_url.rstrip("/")
    raise BenchError(
        f"NL judge base_url must use https:// or loopback http://, got {base_url!r}"
    )


def _try_live_pinned_nl_judge(
    *,
    nl_assertions: Sequence[str],
    outputs: Sequence[str],
) -> dict[str, bool] | None:
    """Opt-in live pinned LLM judge for ``tau2`` NL assertions (disabled unless explicitly opted in)."""
    if os.environ.get("ALK_ENABLE_LIVE_TAU2_NL_JUDGE", "").strip() != "1":
        return None
    api_key = (
        os.environ.get("OPENAI_API_KEY") or os.environ.get("AGENTCC_API_KEY") or ""
    ).strip()
    if not api_key:
        return None
    raw_base_url = (
        os.environ.get("OPENAI_BASE_URL")
        or os.environ.get("AGENTCC_BASE_URL")
        or "https://api.openai.com/v1"
    )
    base_url = _validate_judge_base_url(raw_base_url)

    from .public_benchmarks import TAU2_NL_JUDGE_PROMPT

    user_prompt = (
        "Expected outcomes:\n"
        + "\n".join(f"- {a}" for a in nl_assertions)
        + "\n\nConversation:\n"
        + "\n".join(f"Agent: {msg}" for msg in outputs)
    )
    body = json.dumps(
        {
            "model": TAU2_PINNED_NL_JUDGE_MODEL,
            "temperature": TAU2_PINNED_NL_JUDGE_TEMPERATURE,
            "seed": TAU2_PINNED_NL_JUDGE_SEED,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": TAU2_NL_JUDGE_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"]["content"]
    parsed = json.loads(content)
    results: dict[str, bool] = {}
    for item in parsed.get("results") or ():
        if isinstance(item, Mapping) and "expectedOutcome" in item:
            results[str(item["expectedOutcome"])] = bool(item.get("metExpectation"))
    return results


def _coerce_tau2_message_history(
    raw_messages: Sequence[Any] | None,
    tau2_models: Mapping[str, Any],
) -> list[Any]:
    if not raw_messages:
        return []
    role_map = {
        "assistant": tau2_models.get("AssistantMessage"),
        "user": tau2_models.get("UserMessage"),
        "tool": tau2_models.get("ToolMessage"),
        "system": tau2_models.get("SystemMessage"),
    }
    coerced: list[Any] = []
    for item in raw_messages:
        if isinstance(item, Mapping):
            cls = role_map.get(str(item.get("role") or ""))
            if cls is not None:
                coerced.append(cls.model_validate(item))
                continue
        coerced.append(item)
    return coerced


def _apply_tau2_initial_state(
    env: Any,
    initial_state: Mapping[str, Any] | None,
    *,
    tau2_models: Mapping[str, Any] | None = None,
) -> None:
    """Apply ``initial_state`` (including ``message_history``) via real upstream ``env.set_state(...)``."""
    if not initial_state:
        env.sync_tools()
        return

    models = tau2_models or {}
    init_data_cls = models.get("InitializationData")
    env_fn_cls = models.get("EnvFunctionCall")

    raw_init_data = initial_state.get("initialization_data")
    raw_init_actions = initial_state.get("initialization_actions")
    raw_msg_history = initial_state.get("message_history")

    if (
        init_data_cls is not None
        and env_fn_cls is not None
        and hasattr(env, "set_state")
    ):
        init_data_obj = (
            init_data_cls.model_validate(raw_init_data)
            if isinstance(raw_init_data, Mapping)
            else None
        )
        init_actions_objs = (
            [env_fn_cls.model_validate(act) for act in raw_init_actions]
            if raw_init_actions
            else None
        )
        msg_history = _coerce_tau2_message_history(raw_msg_history, models)
        env.set_state(
            initialization_data=init_data_obj,
            initialization_actions=init_actions_objs,
            message_history=msg_history,
        )
        return

    # Fallback when called with custom mock environments
    if isinstance(raw_init_data, Mapping):
        agent_data = raw_init_data.get("agent_data")
        if agent_data is not None and env.tools is not None:
            env.tools.update_db(dict(agent_data))
        user_data = raw_init_data.get("user_data")
        if user_data is not None and env.user_tools is not None:
            env.user_tools.update_db(dict(user_data))

    for action in raw_init_actions or ():
        env_type = str(action.get("env_type") or "assistant")
        func_name = str(action["func_name"])
        arguments = dict(action.get("arguments") or {})
        toolkit = env.user_tools if env_type == "user" else env.tools
        if toolkit is None:
            raise BenchError(
                f"initialization_action {func_name!r} targets missing {env_type!r} toolkit"
            )
        func = getattr(toolkit, func_name, None)
        if func is None:
            raise BenchError(
                f"initialization_action {func_name!r} not found on {env_type!r} toolkit"
            )
        func(**arguments)
        env.sync_tools()

    env.sync_tools()


def _evaluate_tau2_env_assertions(
    env: Any,
    env_assertions: Sequence[Mapping[str, Any]],
    *,
    tau2_models: Mapping[str, Any] | None = None,
) -> tuple[dict[str, bool], list[dict[str, Any]]]:
    """Evaluate real upstream ``env_assertions`` against the live ``tau2`` environment."""
    results: dict[str, bool] = {}
    checks: list[dict[str, Any]] = []
    env_assertion_cls = (tau2_models or {}).get("EnvAssertion")

    for idx, assertion in enumerate(env_assertions):
        env_type = str(assertion.get("env_type") or "assistant")
        func_name = str(assertion["func_name"])
        arguments = dict(assertion.get("arguments") or {})
        expected_val = bool(assertion.get("assert_value", True))
        key = f"{env_type}:{func_name}#{idx}"
        met = False
        error_msg: str | None = None
        actual_val: Any = None
        try:
            if env_assertion_cls is not None and hasattr(env, "run_env_assertion"):
                assertion_obj = env_assertion_cls.model_validate(assertion)
                met = bool(
                    env.run_env_assertion(assertion_obj, raise_assertion_error=False)
                )
                actual_val = expected_val if met else (not expected_val)
            else:
                toolkit = env.user_tools if env_type == "user" else env.tools
                if toolkit is None:
                    raise ValueError(f"missing {env_type} toolkit")
                func = getattr(toolkit, func_name, None)
                if func is None:
                    raise ValueError(
                        f"function {func_name} not found on {env_type} toolkit"
                    )
                actual_val = func(**arguments)
                env.sync_tools()
                if not isinstance(actual_val, bool):
                    raise ValueError(
                        f"env assertion {func_name} returned {type(actual_val).__name__}, expected bool"
                    )
                met = actual_val == expected_val
        except Exception as exc:
            error_msg = str(exc)
            met = False
        results[key] = met
        checks.append(
            {
                "key": key,
                "env_type": env_type,
                "func_name": func_name,
                "arguments": arguments,
                "expected": expected_val,
                "actual": actual_val,
                "met": met,
                "error": error_msg,
            }
        )
    return results, checks


def _replay_tau2_gold_actions(
    env: Any,
    gold_actions: Sequence[Mapping[str, Any]],
    *,
    task_id: str,
) -> None:
    """Replay ``tau2`` gold actions matching upstream ``EnvironmentEvaluator`` (error-tolerant, no per-action sync)."""
    for action in gold_actions:
        name = str(action["name"])
        requestor = str(action.get("requestor") or "assistant")
        arguments = dict(action.get("arguments") or {})
        try:
            env.make_tool_call(tool_name=name, requestor=requestor, **arguments)
        except Exception as exc:
            logger.warning(
                "gold action %s(%s) [requestor=%s] for task %r raised: %s",
                name,
                arguments,
                requestor,
                task_id,
                exc,
            )


class Tau2BenchWorldRunner:
    """Executable dual-control per-trial world runner for upstream ``tau2-bench``."""

    world_runtime: str = WORLD_RUNTIME_TAU2_BENCH

    def __init__(
        self,
        domain_bundle: LoadedTau2Domain | None = None,
        *,
        domain: Tau2Domain | None = None,
        benchmark_id: str | None = None,
        upstream_revision: str | None = None,
        policy: str | None = None,
        env_factory: Callable[[], Any] | None = None,
        agent_tools: Sequence[UpstreamToolSpec] = (),
        user_tools: Sequence[UpstreamToolSpec] = (),
        agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        user_briefs: Mapping[str, Mapping[str, Any]] | None = None,
        task_init_states: Mapping[str, Mapping[str, Any] | None] | None = None,
        verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        task_aliases: Mapping[str, str] | None = None,
        terminate_tools: Sequence[str] = ("transfer_to_human_agents",),
        tau2_models: Mapping[str, Any] | None = None,
        max_turns: int | None = 30,
        nl_judge: Callable[..., Any] | None = None,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        if domain_bundle is not None:
            domain = domain_bundle.domain
            benchmark_id = domain_bundle.benchmark_id
            upstream_revision = domain_bundle.source.upstream_revision
            policy = domain_bundle.policy
            env_factory = domain_bundle.env_factory
            agent_tools = domain_bundle.agent_tools
            user_tools = domain_bundle.user_tools
            agent_tasks = {
                t.task_id: t.to_agent_visible_dict() for t in domain_bundle.tasks
            }
            user_briefs = {
                t.task_id: t.to_user_simulator_dict() for t in domain_bundle.tasks
            }
            task_init_states = {
                t.task_id: t.initial_state
                for t in domain_bundle.tasks
                if t.initial_state is not None
            }
            verifier_tasks = {
                t.task_id: t.to_verifier_dict(
                    expected_db_hash=None,
                    expected_user_db_hash=None,
                    db_hash_algorithm=DB_HASH_ALGO_TAU2,
                )
                for t in domain_bundle.tasks
            }
            task_aliases = domain_bundle.task_aliases
            tau2_models = domain_bundle.tau2_models

        if domain is None or env_factory is None:
            raise BenchError(
                "Tau2BenchWorldRunner requires a LoadedTau2Domain or explicit domain/env_factory"
            )
        self.domain: Tau2Domain = domain
        self.benchmark_id = benchmark_id or (
            "tau2-bench"
            if domain == "telecom"
            else f"tau2-bench-{domain.replace('_', '-')}"
        )
        self.upstream_revision = upstream_revision or "local-checkout"
        self.policy = str(policy or "")
        self._env_factory = env_factory
        self._agent_tools = tuple(agent_tools)
        self._user_tools = tuple(user_tools)
        self._agent_tasks: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (agent_tasks or {}).items()
        }
        self._user_briefs: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (user_briefs or {}).items()
        }
        self._task_init_states: dict[str, dict[str, Any] | None] = {
            str(k): (copy.deepcopy(dict(v)) if v is not None else None)
            for k, v in (task_init_states or {}).items()
        }
        self._verifier_tasks: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (verifier_tasks or {}).items()
        }
        self._task_aliases: dict[str, str] = {
            str(k): str(v) for k, v in (task_aliases or {}).items()
        }
        self._terminate_tools = frozenset(terminate_tools)
        self._tau2_models = dict(tau2_models or {})
        self._expected_gt_cache: dict[str, dict[str, Any]] = {}
        self._max_turns = max_turns
        self._nl_judge = nl_judge
        self._temp_dir = _temp_dir

        # Per-trial mutable state
        self._current_task_id: str | None = None
        self._env: Any = None
        self._turns_used: int = 0
        self._tool_calls: list[dict[str, Any]] = []
        self._actions_taken: list[dict[str, Any]] = []
        self._user_actions_taken: list[dict[str, Any]] = []
        self._executed_actions: list[str] = []
        self._agent_messages: list[str] = []
        self._terminated: bool = False
        self._errored: bool = False
        self._error_reason: str | None = None

    @classmethod
    def from_domain_bundle(
        cls,
        domain_bundle: LoadedTau2Domain,
        *,
        max_turns: int | None = 30,
        nl_judge: Callable[..., Any] | None = None,
    ) -> Tau2BenchWorldRunner:
        return cls(domain_bundle, max_turns=max_turns, nl_judge=nl_judge)

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        nl_judge: Callable[..., Any] | None = None,
        load_verifier: bool = True,
    ) -> Tau2BenchWorldRunner:
        """Boot a ``Tau2BenchWorldRunner`` purely from sealed release archive(s) or directory.

        Boots cleanly from ``env_archive`` alone using ``scenarios/<slug>/world_init.json``
        (or legacy ``world/task_init/<slug>.json``) without requiring the held-out suite archive!
        """
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive if load_verifier else None,
            suite_path=suite_path if load_verifier else None,
            expected_env_digest=expected_env_digest,
            unpack_suite=load_verifier,
            auto_discover_suite=load_verifier,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            world_dir = env_root / "world"
            cfg = json.loads(
                (world_dir / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_TAU2_BENCH:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_TAU2_BENCH!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            domain: Tau2Domain = cfg["domain"]
            benchmark_id = str(
                cfg.get("benchmark_id")
                or (
                    "tau2-bench"
                    if domain == "telecom"
                    else f"tau2-bench-{domain.replace('_', '-')}"
                )
            )
            upstream_revision = str(cfg.get("upstream_revision") or "sealed")
            policy = (world_dir / "policy.md").read_text(encoding="utf-8")

            handles = load_tau2_env_factory_from_bundle(
                world_dir / "tau2_bundle", domain
            )
            proto_env = handles["proto_env"]
            env_factory = handles["env_factory"]
            tau2_models = {
                "EnvFunctionCall": handles["EnvFunctionCall"],
                "EnvAssertion": handles["EnvAssertion"],
                "InitializationData": handles["InitializationData"],
                "Action": handles["Action"],
                "Task": handles["Task"],
                "RewardType": handles["RewardType"],
                "ToolCall": handles["ToolCall"],
                "AssistantMessage": handles["AssistantMessage"],
                "UserMessage": handles["UserMessage"],
                "ToolMessage": handles["ToolMessage"],
                "SystemMessage": handles.get("SystemMessage"),
            }

            from .upstream_tau import _extract_tau2_tool_specs

            agent_tools = _extract_tau2_tool_specs(proto_env.tools, "assistant")
            user_tools = _extract_tau2_tool_specs(proto_env.user_tools, "user")

            (
                agent_tasks,
                task_init_states,
                user_briefs,
                verifier_tasks,
            ) = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )

            task_aliases = dict(cfg.get("task_aliases") or {})
            resolved_max_turns = (
                max_turns if max_turns is not None else cfg.get("default_max_turns", 30)
            )
            return cls(
                domain=domain,
                benchmark_id=benchmark_id,
                upstream_revision=upstream_revision,
                policy=policy,
                env_factory=env_factory,
                agent_tools=agent_tools,
                user_tools=user_tools,
                agent_tasks=agent_tasks,
                user_briefs=user_briefs,
                task_init_states=task_init_states,
                verifier_tasks=verifier_tasks,
                task_aliases=task_aliases,
                tau2_models=tau2_models,
                max_turns=resolved_max_turns,
                nl_judge=nl_judge,
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    def close(self) -> None:
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def _resolve_task_id(self, task_id: str) -> str:
        if (
            task_id in self._agent_tasks
            or task_id in self._task_init_states
            or task_id in self._verifier_tasks
        ):
            return task_id
        mapped = self._task_aliases.get(task_id)
        if mapped and (
            mapped in self._agent_tasks
            or mapped in self._task_init_states
            or mapped in self._verifier_tasks
        ):
            return mapped
        raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def list_agent_tools(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(t.openai_schema) for t in self._agent_tools]

    def list_user_tools(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for t in self._user_tools:
            schema = copy.deepcopy(t.openai_schema)
            fn = schema.get("function")
            if isinstance(fn, dict):
                fn["name"] = f"user:{t.name}"
            out.append(schema)
        return out

    def list_tools(self, *, include_user_tools: bool = False) -> list[dict[str, Any]]:
        """Return assistant tools by default; include ``user:*`` tools ONLY when explicitly requested."""
        if include_user_tools:
            return [*self.list_agent_tools(), *self.list_user_tools()]
        return self.list_agent_tools()

    def user_simulator_brief(self, task_id: str) -> dict[str, Any]:
        """Return user-simulator brief (NEVER exposed to the agent under test)."""
        resolved_id = self._resolve_task_id(task_id)
        brief = self._user_briefs.get(resolved_id)
        if brief is None:
            raise BenchError(
                f"user simulator brief not loaded for task {resolved_id!r}"
            )
        return copy.deepcopy(brief)

    def _initial_state_for_task(self, resolved_id: str) -> dict[str, Any] | None:
        if resolved_id in self._task_init_states:
            return self._task_init_states[resolved_id]
        vf = self._verifier_tasks.get(resolved_id)
        if vf is not None:
            return vf.get("initial_state")
        return None

    def _instantiate_tau2_env(
        self,
        *,
        gold_actions: Sequence[Mapping[str, Any]] | None = None,
    ) -> Any:
        if self.domain == "banking_knowledge":
            allowlist = derive_banking_read_log_allowlist(gold_actions)
            try:
                sig = inspect.signature(self._env_factory)
                accepts_allowlist = "read_log_allowlist" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_allowlist = False
            if accepts_allowlist:
                return self._env_factory(read_log_allowlist=allowlist)
        return self._env_factory()

    def reset(self, task_id: str) -> dict[str, Any]:
        """Reset to a fresh deep-copied environment, apply ``initial_state`` + ``sync_tools()``.

        Returns strictly agent-visible state ONLY (NO ``instruction``, ``persona``,
        ``ticket``, or ``user_tools``).
        """
        resolved_id = self._resolve_task_id(task_id)
        self._current_task_id = resolved_id
        vf = self._verifier_tasks.get(resolved_id)
        self._env = self._instantiate_tau2_env(
            gold_actions=(vf.get("gold_actions") if vf is not None else None)
        )
        _apply_tau2_initial_state(
            self._env,
            self._initial_state_for_task(resolved_id),
            tau2_models=self._tau2_models,
        )

        self._turns_used = 0
        self._tool_calls = []
        self._actions_taken = []
        self._user_actions_taken = []
        self._executed_actions = []
        self._agent_messages = []
        self._terminated = False
        self._errored = False
        self._error_reason = None

        return {
            "task_id": resolved_id,
            "domain": self.domain,
            "policy": self.policy,
            "tools": self.list_agent_tools(),
            "max_turns": self._max_turns,
        }

    def call_agent_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an assistant-only tool (explicitly refuses ``user:*`` tools)."""
        if tool_name.startswith("user:"):
            raise BenchError(
                f"agent cannot invoke user-simulator tool {tool_name!r}; use controller user channel"
            )
        return self.call_tool(tool_name, arguments, requestor="assistant")

    def call_user_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a user-simulator dual-control tool on the user channel."""
        actual = (
            tool_name[len("user:") :] if tool_name.startswith("user:") else tool_name
        )
        return self.call_tool(f"user:{actual}", arguments, requestor="user")

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        requestor: Literal["assistant", "user"] = "assistant",
    ) -> dict[str, Any]:
        """Execute an assistant or ``user:*`` dual-control tool with channel isolation & turn guards."""
        if self._current_task_id is None or self._env is None:
            raise BenchError("runner.reset(task_id) must be called before call_tool()")
        if requestor not in ("assistant", "user"):
            raise BenchError(
                f"invalid requestor {requestor!r}; expected 'assistant' or 'user'"
            )
        if tool_name.startswith("user:") and requestor != "user":
            raise BenchError(
                f"user tool {tool_name!r} refused for requestor={requestor!r}; "
                "must pass requestor='user' or use call_user_tool()"
            )

        actual_name = (
            tool_name[len("user:") :] if tool_name.startswith("user:") else tool_name
        )
        if arguments is not None and not isinstance(arguments, Mapping):
            raise BenchError(
                f"tool arguments for {tool_name!r} must be a JSON object/mapping, "
                f"got {type(arguments).__name__}"
            )
        args = copy.deepcopy(dict(arguments or {}))

        # Enforce termination: refuse all further calls without mutating DB!
        if self._terminated:
            err_msg = (
                "Error: episode already terminated; further tool calls are refused"
            )
            return {
                "tool_name": tool_name,
                "requestor": requestor,
                "result": err_msg,
                "error": True,
                "done": True,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }

        if self._max_turns is not None and self._turns_used >= self._max_turns:
            self._turns_used += 1
            self._terminated = True
            err_msg = (
                f"Error: exceeded max_turns ({self._turns_used} > {self._max_turns})"
            )
            self._tool_calls.append(
                {
                    "turn": self._turns_used,
                    "name": actual_name,
                    "requestor": requestor,
                    "arguments": args,
                    "result": err_msg,
                    "error": True,
                }
            )
            return {
                "tool_name": tool_name,
                "requestor": requestor,
                "result": err_msg,
                "error": True,
                "done": True,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }

        self._turns_used += 1
        is_error = False
        try:
            raw_res = self._env.make_tool_call(actual_name, requestor=requestor, **args)
            self._env.sync_tools()
            result_str = self._env.to_json_str(raw_res)
        except Exception as exc:
            result_str = f"Error: {exc}"
            is_error = True

        if actual_name in self._terminate_tools:
            self._terminated = True

        action_record = {
            "name": actual_name,
            "requestor": requestor,
            "arguments": args,
            "error": is_error,
        }
        if requestor == "user":
            self._user_actions_taken.append(action_record)
            self._executed_actions.append(f"user:{actual_name}")
        else:
            self._actions_taken.append(action_record)
            self._executed_actions.append(actual_name)

        self._tool_calls.append(
            {
                "turn": self._turns_used,
                "name": actual_name,
                "requestor": requestor,
                "arguments": args,
                "result": result_str,
                "error": is_error,
            }
        )
        return {
            "tool_name": tool_name,
            "requestor": requestor,
            "result": result_str,
            "error": is_error,
            "done": self._terminated,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
        }

    def record_agent_message(self, content: str) -> None:
        self._agent_messages.append(str(content))

    def step_respond(self, content: str) -> dict[str, Any]:
        if self._current_task_id is None or self._env is None:
            raise BenchError(
                "runner.reset(task_id) must be called before step_respond()"
            )
        if self._terminated:
            return {
                "recorded": False,
                "content": str(content),
                "error": True,
                "turns_used": self._turns_used,
                "done": True,
            }
        text = str(content)
        self._agent_messages.append(text)
        if _STOP_SIGNAL in text:
            self._terminated = True
        return {
            "recorded": True,
            "content": text,
            "turns_used": self._turns_used,
            "done": self._terminated,
        }

    def get_db_hash(self) -> str:
        if self._env is None:
            raise BenchError(
                "runner.reset(task_id) must be called before get_db_hash()"
            )
        return str(self._env.get_db_hash())

    def get_user_db_hash(self) -> str | None:
        if self._env is None:
            raise BenchError(
                "runner.reset(task_id) must be called before get_user_db_hash()"
            )
        h = self._env.get_user_db_hash()
        return str(h) if h is not None else None

    def finalize(
        self,
        agent_messages: Sequence[str] | None = None,
        *,
        nl_judge: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Finalize trial: JSON-normalize DB snapshots, capture hashes BEFORE env_assertions, omit reward_basis.

        Emits ONLY fields accepted by Platform's ``HarnessBenchmarkTrialArtifactsSerializer``.
        """
        if self._current_task_id is None or self._env is None:
            raise BenchError("runner.reset(task_id) must be called before finalize()")
        outputs = list(self._agent_messages)
        if agent_messages and not self._terminated:
            outputs.extend(str(m) for m in agent_messages)

        # Capture DB hashes BEFORE running env_assertions (which invoke sync_tools())
        # AND JSON-normalize date/datetime via default=str matching tau2/utils/utils.py!
        final_db_hash = self.get_db_hash()
        user_db_hash = self.get_user_db_hash()
        raw_agent_db = (
            (
                self._env.tools.db.model_dump()
                if hasattr(self._env.tools.db, "model_dump")
                else self._env.tools.db
            )
            if (self._env.tools is not None and self._env.tools.db is not None)
            else None
        )
        final_db = (
            _json_normalize_default_str(raw_agent_db)
            if raw_agent_db is not None
            else {}
        )
        raw_user_db = (
            (
                self._env.user_tools.db.model_dump()
                if hasattr(self._env.user_tools.db, "model_dump")
                else self._env.user_tools.db
            )
            if (
                self._env.user_tools is not None and self._env.user_tools.db is not None
            )
            else None
        )
        final_user_db = (
            _json_normalize_default_str(raw_user_db)
            if raw_user_db is not None
            else None
        )

        vf = self._verifier_tasks.get(self._current_task_id) or {}
        reward_basis = tuple(
            str(r) for r in (vf.get("reward_basis") or ("DB", "COMMUNICATE"))
        )
        env_assertions = vf.get("env_assertions") or ()
        env_assertion_results, _env_assertion_checks = _evaluate_tau2_env_assertions(
            self._env,
            env_assertions,
            tau2_models=self._tau2_models,
        )

        nl_assertions = tuple(str(a) for a in (vf.get("nl_assertions") or ()))
        nl_in_basis = "NL_ASSERTION" in reward_basis
        effective_judge = nl_judge if nl_judge is not None else self._nl_judge
        assertion_results: dict[str, bool] = {}
        nl_assertions_ungraded = False
        grading_status: Literal["graded", "partial"] = "graded"

        if nl_in_basis and nl_assertions:
            if effective_judge is not None:
                assertion_results = _invoke_pinned_nl_judge(
                    effective_judge,
                    nl_assertions=nl_assertions,
                    outputs=outputs,
                    task_id=self._current_task_id,
                )
                if not all(a in assertion_results for a in nl_assertions):
                    nl_assertions_ungraded = True
                    grading_status = "partial"
            else:
                live_res = _try_live_pinned_nl_judge(
                    nl_assertions=nl_assertions, outputs=outputs
                )
                if live_res is not None and all(a in live_res for a in nl_assertions):
                    assertion_results = live_res
                else:
                    nl_assertions_ungraded = True
                    grading_status = "partial"

        out: dict[str, Any] = {
            "task_id": self._current_task_id,
            "domain": self.domain,
            "world_runtime": self.world_runtime,
            "upstream_revision": self.upstream_revision,
            "db_hash_algorithm": DB_HASH_ALGO_TAU2,
            "final_db": final_db,
            "final_db_hash": final_db_hash,
            "final_user_db": final_user_db,
            "user_db_hash": user_db_hash,
            "outputs": outputs,
            "turns_used": self._turns_used,
            "turns": self._turns_used,
            "tool_calls": copy.deepcopy(self._tool_calls),
            "actions_taken": copy.deepcopy(self._actions_taken),
            "user_actions_taken": copy.deepcopy(self._user_actions_taken),
            "executed_actions": list(self._executed_actions),
            "env_assertion_results": env_assertion_results,
            "assertion_results": assertion_results,
            "nl_assertions_ungraded": nl_assertions_ungraded,
            "grading_status": grading_status,
            "max_turns": self._max_turns,
            "terminated": self._terminated,
            "errored": self._errored,
        }
        if self._error_reason is not None:
            out["error_reason"] = self._error_reason
        return out

    def expected_ground_truth(self, task_id: str) -> dict[str, Any]:
        """Replay ``initial_state`` + ``gold_actions`` on a fresh gold env matching upstream."""
        resolved_id = self._resolve_task_id(task_id)
        if resolved_id in self._expected_gt_cache:
            return copy.deepcopy(self._expected_gt_cache[resolved_id])
        vf = self._verifier_tasks.get(resolved_id)
        if vf is None:
            raise BenchError(
                f"held-out verifier ground truth not loaded for task {resolved_id!r}"
            )

        expected_db_hash = vf.get("expected_db_hash")
        expected_user_db_hash = vf.get("expected_user_db_hash")
        if not expected_db_hash:
            gold_actions = vf.get("gold_actions") or ()
            gold_env = self._instantiate_tau2_env(gold_actions=gold_actions)
            _apply_tau2_initial_state(
                gold_env,
                vf.get("initial_state") or self._initial_state_for_task(resolved_id),
                tau2_models=self._tau2_models,
            )
            _replay_tau2_gold_actions(
                gold_env,
                gold_actions,
                task_id=resolved_id,
            )
            expected_db_hash = str(gold_env.get_db_hash())
            raw_user_hash = gold_env.get_user_db_hash()
            expected_user_db_hash = (
                str(raw_user_hash) if raw_user_hash is not None else None
            )

        env_assertions = list(vf.get("env_assertions") or ())
        expected_env_keys = tuple(
            f"{a.get('env_type', 'assistant')}:{a['func_name']}#{idx}"
            for idx, a in enumerate(env_assertions)
        )
        gt = {
            "task_id": resolved_id,
            "domain": self.domain,
            "expected_db_hash": str(expected_db_hash),
            "expected_user_db_hash": expected_user_db_hash,
            "db_hash_algorithm": str(vf.get("db_hash_algorithm") or DB_HASH_ALGO_TAU2),
            "gold_actions": copy.deepcopy(list(vf.get("gold_actions") or ())),
            "expected_outputs": tuple(
                str(x) for x in (vf.get("expected_outputs") or ())
            ),
            "env_assertions": copy.deepcopy(env_assertions),
            "expected_env_assertion_keys": expected_env_keys,
            "nl_assertions": tuple(str(x) for x in (vf.get("nl_assertions") or ())),
            "reward_basis": tuple(
                str(x) for x in (vf.get("reward_basis") or ("DB", "COMMUNICATE"))
            ),
        }
        self._expected_gt_cache[resolved_id] = gt
        return copy.deepcopy(gt)


def load_benchmark_world_runner(
    env_archive: str | Path,
    *,
    suite_archive: str | Path | None = None,
    suite_path: str | Path | None = None,
    expected_env_digest: str | None = None,
    max_turns: int | None = None,
    nl_judge: Callable[..., Any] | None = None,
    load_verifier: bool = True,
) -> Any:
    """Auto-detect ``world_runtime`` from sealed release archive(s)/dir and boot the right runner."""
    from .runner_protocol import (
        ensure_default_runners_registered,
        get_world_runner_class,
    )

    ensure_default_runners_registered()

    env_root, _, temp_dir = _resolve_unpacked_release_dirs(
        env_archive,
        suite_archive=None,
        suite_path=None,
        expected_env_digest=expected_env_digest,
        unpack_suite=False,
        auto_discover_suite=False,
    )
    try:
        world_cfg_path = env_root / "world" / "world_config.json"
        if world_cfg_path.is_file():
            cfg = json.loads(world_cfg_path.read_text(encoding="utf-8"))
            runtime = cfg.get("world_runtime")
        else:
            rel_path = env_root / "release.json"
            if not rel_path.is_file():
                raise BenchError(
                    f"could not determine world_runtime from sealed release {env_archive}"
                )
            rel = json.loads(rel_path.read_text(encoding="utf-8"))
            runtime = rel.get("world_runtime")
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()

    effective_env_archive: str | Path = env_archive
    effective_suite_archive = suite_archive if load_verifier else None
    effective_suite_path = suite_path if load_verifier else None
    if not load_verifier:
        env_src_path = Path(env_archive).expanduser().resolve()
        if (
            env_src_path.is_dir()
            and (env_src_path / "environment_release.tar.gz").is_file()
        ):
            # Target ONLY environment_release.tar.gz so sibling suite_release.tar.gz is never auto-discovered or unpacked!
            effective_env_archive = env_src_path / "environment_release.tar.gz"

    if runtime == WORLD_RUNTIME_TAU_BENCH:
        return TauBenchWorldRunner.from_sealed_release(
            effective_env_archive,
            suite_archive=effective_suite_archive,
            suite_path=effective_suite_path,
            expected_env_digest=expected_env_digest,
            max_turns=max_turns,
            load_verifier=load_verifier,
        )
    if runtime == WORLD_RUNTIME_TAU2_BENCH:
        return Tau2BenchWorldRunner.from_sealed_release(
            effective_env_archive,
            suite_archive=effective_suite_archive,
            suite_path=effective_suite_path,
            expected_env_digest=expected_env_digest,
            max_turns=max_turns,
            nl_judge=nl_judge,
            load_verifier=load_verifier,
        )
    runner_cls = get_world_runner_class(str(runtime or ""))
    if runner_cls is not None and hasattr(runner_cls, "from_sealed_release"):
        return runner_cls.from_sealed_release(
            effective_env_archive,
            suite_archive=effective_suite_archive,
            suite_path=effective_suite_path,
            expected_env_digest=expected_env_digest,
            max_turns=max_turns,
            load_verifier=load_verifier,
        )
    raise BenchError(
        f"unsupported benchmark world_runtime {runtime!r}; expected one of "
        f"{sorted(BENCHMARK_WORLD_RUNTIMES)}"
    )


# Re-export live parity verifier cleanly for backwards-compatible imports
from .tau_live_parity import run_live_upstream_parity  # noqa: E402

__all__ = [
    "BENCHMARK_WORLD_RUNTIMES",
    "MAX_REQUEST_BODY_BYTES",
    "TAU2_PINNED_NL_JUDGE_MODEL",
    "TAU2_PINNED_NL_JUDGE_SEED",
    "TAU2_PINNED_NL_JUDGE_TEMPERATURE",
    "WORLD_RUNTIME_CONTAINER_SHELL",
    "WORLD_RUNTIME_FUNCTION_CALLING",
    "WORLD_RUNTIME_SWE_REPO_PATCH",
    "WORLD_RUNTIME_TAU2_BENCH",
    "WORLD_RUNTIME_TAU_BENCH",
    "WORLD_RUNTIME_VERIFIABLE_REASONING",
    "AgentWorldFacade",
    "Tau2BenchWorldRunner",
    "TauBenchWorldRunner",
    "TauWorldToolServer",
    "_attach_world_checksums",
    "_resolve_selected_domain_tasks",
    "_safe_task_slug",
    "_verify_sealed_release_integrity",
    "_write_reproducible_tar_gz",
    "build_executable_world_files",
    "load_benchmark_world_runner",
    "load_user_simulator_brief",
    "load_verifier_ground_truth",
    "run_live_upstream_parity",
    "safe_task_slug",
    "seal_executable_benchmark_bundle",
    "unpack_executable_benchmark_release",
]
