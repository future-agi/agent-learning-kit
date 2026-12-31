from __future__ import annotations

import inspect
import json
import logging
import os
import posixpath
import re
import time
from pathlib import Path
from typing import Any

from .framework_detection import (
    Finding,
    FolderFindings,
    canonicalize_framework,
    detect_framework_rich,
    read_manifest_packages,
)
from .scan_walk import Candidate, WalkResult, walk_repo

tomllib: Any
try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None

logger = logging.getLogger(__name__)

_JS_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_JS_FRONTEND_FOLDERS = frozenset({"frontend", "client", "renderer", "components"})
_TEST_DOC_DIRS = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "docs",
        "doc",
        "evals",
        "eval",
        "benchmarks",
        "benchmark",
        "fixtures",
        "__fixtures__",
        "mocks",
        "__mocks__",
    }
)
_PHASE_DIR_RE = re.compile(
    r"(?:^|/)(?:phase|step|chapter|part|lesson)[-_]?\d+", re.IGNORECASE
)
_LLM_MANIFEST_PKGS = frozenset(
    {
        "openai",
        "anthropic",
        "@anthropic-ai/sdk",
        "@anthropic-ai/claude-agent-sdk",
        "@anthropic-ai/claude-code",
        "claude-agent-sdk",
        "claude-code-sdk",
        "google-genai",
        "google-generativeai",
        "@google/genai",
        "@google/generative-ai",
        "litellm",
        "groq",
        "groq-sdk",
        "mistralai",
        "@mistralai/mistralai",
        "cohere",
        "cohere-ai",
        "langchain",
        "langchain-core",
        "langchain-openai",
        "langchain-anthropic",
        "@langchain/core",
        "@langchain/langgraph",
        "langgraph",
        "deepagents",
        "crewai",
        "autogen",
        "autogen-agentchat",
        "pyautogen",
        "ag2",
        "openai-agents",
        "@openai/agents",
        "@openai/agents-core",
        "@openai/agents-realtime",
        "pydantic-ai",
        "pydantic-ai-slim",
        "google-adk",
        "@google/adk",
        "llama-index",
        "llama-index-core",
        "llama-agents",
        "llamaindex",
        "livekit-agents",
        "@livekit/agents",
        "pipecat-ai",
        "vapi-server-sdk",
        "vapi-python",
        "@vapi-ai/server-sdk",
        "retell-sdk",
        "@mastra/core",
        "mastra",
        "ai",
        "@ai-sdk/openai",
        "@ai-sdk/anthropic",
        "@ai-sdk/google",
        "agno",
        "phidata",
        "strands-agents",
        "smolagents",
        "dspy",
        "dspy-ai",
        "semantic-kernel",
        "haystack-ai",
        "browser-use",
        "mcp-agent",
        "lazyllm",
        "thinkgpt",
        "@voltagent/core",
        "@earendil-works/pi-agent-core",
        "@mariozechner/pi-agent-core",
        "@forgewisp/core",
        "ollama",
        "together",
        "fireworks-ai",
        "boto3",
        "@aws-sdk/client-bedrock-runtime",
        "vllm",
        "ray",
        "openrouter",
        "@openrouter/ai-sdk-provider",
    }
)

_PRIMARY_ENTRY_BASENAMES = frozenset(
    {
        "main.py",
        "app.py",
        "server.py",
        "cli.py",
        "agent.py",
        "graph.py",
        "workflow.py",
        "crew.py",
        "run.py",
        "bot.py",
        "fast_api_app.py",
        "index.ts",
        "index.tsx",
        "index.js",
        "server.ts",
        "server.js",
        "app.ts",
        "main.ts",
        "agent.ts",
        "route.ts",
        "route.tsx",
        "route.js",
        "actions.ts",
        "runtime.ts",
        "root_agent.yaml",
    }
)

_SIGN_PRIORITY: dict[str, int] = {
    "framework": 4,
    "graph": 4,
    "custom_agent": 3,
    "agent_py": 2,
    "model": 1,
    "client": 0,
}


def _manifest_entry_paths(target: Path) -> set[str]:
    paths: set[str] = set()
    lg = target / "langgraph.json"
    if lg.is_file() and not lg.is_symlink():
        try:
            doc = json.loads(lg.read_bytes()[:262_144].decode("utf-8", errors="ignore"))
            graphs = doc.get("graphs") if isinstance(doc, dict) else None
            if isinstance(graphs, dict):
                for val in graphs.values():
                    if isinstance(val, str) and ":" in val:
                        p = val.rsplit(":", 1)[0].lstrip("./")
                        if p:
                            paths.add(posixpath.normpath(p))
        except (OSError, ValueError):
            pass
    pj = target / "package.json"
    if pj.is_file() and not pj.is_symlink():
        try:
            doc = json.loads(pj.read_bytes()[:262_144].decode("utf-8", errors="ignore"))
            if isinstance(doc, dict):
                main_val = doc.get("main")
                if isinstance(main_val, str) and main_val.strip():
                    paths.add(posixpath.normpath(main_val.strip().lstrip("./")))
                scripts = doc.get("scripts")
                if isinstance(scripts, dict):
                    for key in ("start", "dev"):
                        cmd = str(scripts.get(key) or "")
                        for tok in cmd.split():
                            clean = tok.strip("\"'").lstrip("./")
                            if clean.endswith((".ts", ".tsx", ".js", ".mjs", ".py")):
                                paths.add(posixpath.normpath(clean))
        except (OSError, ValueError):
            pass
    pyp = target / "pyproject.toml"
    if tomllib is not None and pyp.is_file() and not pyp.is_symlink():
        try:
            doc = tomllib.loads(
                pyp.read_bytes()[:262_144].decode("utf-8-sig", errors="ignore")
            )
            proj = doc.get("project") if isinstance(doc, dict) else None
            scripts = proj.get("scripts") if isinstance(proj, dict) else None
            if isinstance(scripts, dict):
                for val in scripts.values():
                    if isinstance(val, str) and ":" in val:
                        mod = val.split(":", 1)[0].strip().replace(".", "/")
                        if mod:
                            paths.add(mod + ".py")
                            paths.add("src/" + mod + ".py")
        except (OSError, ValueError):
            pass
    if (target / "root_agent.yaml").is_file():
        paths.add("root_agent.yaml")
    return paths


def _is_test_or_doc_path(entry: str) -> bool:
    parts = [p.lower() for p in entry.split("/")]
    if any(p in _TEST_DOC_DIRS for p in parts[:-1]):
        return True
    bname = parts[-1]
    return (
        bname.startswith("test_")
        or bname.endswith(("_test.py", ".md", ".rst", ".txt"))
        or ".test." in bname
        or ".spec." in bname
    )


def _is_aux_mcp_or_tools_path(entry: str) -> bool:
    parts = [p.lower() for p in entry.split("/")]
    bname = parts[-1]
    stem = bname.rsplit(".", 1)[0]
    return (
        any(
            "mcp-server" in p or "mcp_server" in p or p in ("probes", "probe")
            for p in parts[:-1]
        )
        or (bname in ("tools.ts", "tools.js", "tools.py") and len(parts) >= 2)
        or stem.endswith(("_mcp", "_probe", "_selftest"))
        or stem.startswith("mcp_")
    )


def _select_entrypoints(
    agents: tuple[Candidate, ...],
    target: Path,
    primary_fw: str,
    runnable_launchers: tuple[str, ...] = (),
) -> tuple[list[str], list[str]]:
    if not agents:
        return [], list(runnable_launchers[:10])
    manifest_paths = _manifest_entry_paths(target)
    launcher_set = set(runnable_launchers)
    non_test_agents = [c for c in agents if not _is_test_or_doc_path(c.entry)]
    if not non_test_agents:
        return [], list(runnable_launchers[:10])
    non_side = [c for c in non_test_agents if not c.side]
    pool = non_side if non_side else list(non_test_agents)

    def matches_fw(cand: Candidate) -> bool:
        if not primary_fw or primary_fw in ("none", "unknown", "custom_loop"):
            return True
        for b in cand.builds:
            canon, lbl = canonicalize_framework(b)
            if canon == primary_fw or lbl == primary_fw:
                return True
        return False

    def rank_key(cand: Candidate) -> tuple[int, int, int, int, int, int, str]:
        entry = cand.entry
        base = posixpath.basename(entry).lower()
        in_manifest = 0 if entry in manifest_paths else 1
        aux_mcp = 1 if _is_aux_mcp_or_tools_path(entry) else 0
        sign_score = -_SIGN_PRIORITY.get(cand.sign, 0)
        fw_hit = 0 if matches_fw(cand) else 1
        primary_name = (
            0 if (base in _PRIMARY_ENTRY_BASENAMES or entry in launcher_set) else 1
        )
        depth = entry.count("/")
        return (in_manifest, aux_mcp, sign_score, fw_hit, primary_name, depth, entry)

    ranked = sorted(pool, key=rank_key)
    deduped: list[Candidate] = []
    seen: set[str] = set()
    for c in ranked:
        if c.entry not in seen:
            seen.add(c.entry)
            deduped.append(c)

    if len(deduped) > 1:
        non_frontend = [
            c
            for c in deduped
            if not (
                c.entry.endswith(_JS_EXTS)
                and any(
                    p.lower() in _JS_FRONTEND_FOLDERS for p in c.entry.split("/")[:-1]
                )
            )
        ]
        if non_frontend:
            deduped = non_frontend

    if len(deduped) > 1:
        non_aux = [c for c in deduped if not _is_aux_mcp_or_tools_path(c.entry)]
        if non_aux:
            deduped = non_aux

    all_side = all(c.side for c in deduped)
    has_phases = any(_PHASE_DIR_RE.search(c.entry) for c in deduped)
    if (all_side or len(deduped) > 2) and not has_phases:
        fw_hits = [c for c in deduped if matches_fw(c)]
        if fw_hits and len(fw_hits) < len(deduped):
            deduped = fw_hits

    if len(deduped) <= 4:
        selected = [c.entry for c in deduped]
    else:
        manifest_hits = [c for c in deduped if c.entry in manifest_paths]
        if manifest_hits and len(manifest_hits) <= 4:
            selected = [c.entry for c in manifest_hits]
        else:
            primary_named = [
                c
                for c in deduped
                if posixpath.basename(c.entry).lower() in _PRIMARY_ENTRY_BASENAMES
                or c.entry in launcher_set
            ]
            if 1 <= len(primary_named) <= 4:
                selected = [c.entry for c in primary_named]
            else:
                cap = 3 if len(deduped) >= 8 else 4
                selected = [c.entry for c in deduped[:cap]]

    candidates: list[str] = []
    cand_seen: set[str] = set()
    for path in [*selected, *(c.entry for c in ranked), *runnable_launchers]:
        if path not in cand_seen:
            cand_seen.add(path)
            candidates.append(path)
            if len(candidates) >= 10:
                break
    return selected, candidates


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _collect_walk_ts_builds(walk: WalkResult) -> dict[str, list[tuple[str, int]]]:
    out: dict[str, list[tuple[str, int]]] = {}
    for cand in walk.agents:
        if cand.entry.endswith(
            (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
        ):
            for fw in cand.builds:
                out.setdefault(fw, []).append((cand.entry, 1))
    return out


def _build_existing_env(
    agents: tuple[Candidate, ...], selected: set[str]
) -> dict[str, Any]:
    req: set[str] = set()
    opt: set[str] = set()
    unclear: set[str] = set()
    all_names: list[str] = []
    seen: set[str] = set()
    chosen = [c for c in agents if c.entry in selected] or list(agents)
    for cand in chosen:
        for name in cand.env_names:
            if name not in seen:
                seen.add(name)
                all_names.append(name)
        for name, kind, _, _ in cand.env_reads:
            if kind == "required":
                req.add(name)
            elif kind == "unclear":
                unclear.add(name)
            else:
                opt.add(name)
    opt -= req
    unclear -= req
    return {
        "required": sorted(req),
        "optional": sorted(opt),
        "unclear": sorted(unclear),
        "all_names": all_names,
    }


_INFO_ONLY_RUNTIME_WARNING_CODES = frozenset(
    {
        "missing_lockfile",
        "no_lockfile",
        "shared_parent_lockfile",
        "root_apt_get",
        "runtime_version_mismatch",
    }
)

_EXPLICIT_LLM_NEGATIVE_REASONS = frozenset(
    {
        "published_library_sdk",
        "pure_mcp_server",
        "docs_or_collection_root",
        "tutorial_or_course",
        "web_app_no_agent",
        "single_shot_utility",
        "mock_or_test",
        "non_ai",
    }
)


def _compute_prebuild_verdict(result: dict[str, Any]) -> str:
    if (
        result.get("error")
        or result.get("target_unreadable")
        or result.get("_analyzer_unavailable")
    ):
        return "warn"

    agent_found = bool(result.get("agent_found"))
    walk_meta = (
        result.get("walk_meta") if isinstance(result.get("walk_meta"), dict) else {}
    )
    run_mode_obj = (
        result.get("run_mode") if isinstance(result.get("run_mode"), dict) else {}
    )
    runtime_blocks = [
        item
        for item in (run_mode_obj.get("runtime_blocks") or [])
        if isinstance(item, dict)
    ]
    runtime_warnings = [
        item
        for item in (run_mode_obj.get("runtime_warnings") or [])
        if isinstance(item, dict)
        and str(item.get("code") or "") not in _INFO_ONLY_RUNTIME_WARNING_CODES
    ]

    if not agent_found:
        if walk_meta.get("stopped"):
            return "warn"
        if runtime_blocks:
            return "block"
        if str(result.get("structural_negative_reason") or "").strip():
            return "block"
        if not bool(result.get("has_llm_or_agent_signals")):
            return "block"
        llm_meta = (
            result.get("llm_fallback")
            if isinstance(result.get("llm_fallback"), dict)
            else {}
        )
        llm_neg_reason = (
            str(
                llm_meta.get("non_agent_reason")
                or llm_meta.get("negative_reason")
                or ""
            )
            .strip()
            .lower()
        )
        if (
            bool(llm_meta.get("triggered"))
            and not llm_meta.get("error")
            and str(result.get("agent_confidence") or "").lower() == "high"
            and llm_neg_reason in _EXPLICIT_LLM_NEGATIVE_REASONS
        ):
            return "block"
        return "warn"

    if runtime_blocks:
        return "block"

    mode = str(run_mode_obj.get("mode") or "").strip().lower()
    framework = str(result.get("framework") or "").strip().lower()
    if (
        bool(result.get("borderline_agent"))
        or str(result.get("agent_confidence") or "").lower() == "low"
        or bool(result.get("truncated"))
        or framework in ("unknown", "none", "")
        or mode in ("library", "compose")
        or bool(runtime_warnings)
        or (
            str(result.get("framework_confidence") or "").lower() == "low"
            and str(run_mode_obj.get("confidence") or "").lower() == "low"
        )
    ):
        return "warn"
    return "pass"


def _unreadable_target_result(
    elapsed_ms: float,
    error_code: str,
    target_path: Path,
) -> dict[str, Any]:
    error_message = f"{error_code}: {target_path}"
    return {
        "agent_found": False,
        "agent_confidence": "low",
        "has_llm_or_agent_signals": False,
        "structural_negative_reason": "",
        "suggested_subfolders": [],
        "entrypoints": [],
        "candidate_entrypoints": [],
        "framework": "none",
        "framework_version": None,
        "framework_label": None,
        "framework_confidence": "low",
        "secondary_frameworks": [],
        "framework_legacy": {"name": "none", "version": None, "label": None},
        "tools": [],
        "tool_names": [],
        "tools_confidence": "low",
        "prompt": {
            "has_prompt": False,
            "prompt_text": "",
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "low",
        },
        "env_vars": {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": [],
            "evidence": {},
            "confidence": "low",
        },
        "run_mode": {
            "mode": "none",
            "install_command": "",
            "install_family": "none",
            "start_command": "",
            "language": "",
            "runtime_version": None,
            "port": None,
            "has_dockerfile": False,
            "has_compose": False,
            "runtime_supported": True,
            "runtime_warnings": [],
            "runtime_blocks": [],
            "confidence": "low",
        },
        "install_command": "",
        "install_family": "none",
        "start_command": "",
        "evidence": [],
        "confidence": "low",
        "verdict": "warn",
        "error": error_message,
        "target_unreadable": True,
        "_analyzer_unavailable": True,
        "truncated": False,
        "borderline_agent": False,
        "walk_meta": {},
        "llm_fallback": {
            "triggered": False,
            "reasons": [],
            "model": "",
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
            "fields_refined": [],
            "skipped_reason": "target_unreadable",
            "error": error_message,
        },
        "elapsed_ms": round(elapsed_ms, 2),
    }


def _has_symlink_in_rel(base: Path, rel_parts: list[str]) -> bool:
    cur = base
    for part in rel_parts:
        if not part or part == ".":
            continue
        cur = cur / part
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def _resolve_target_dir(
    target_dir: Path,
    repo_root: Path | None,
    subfolder: str,
) -> tuple[Path, Path, str | None]:
    base = Path(target_dir)
    clean_sub = (subfolder or "").strip().strip("/")
    try:
        if base.is_symlink():
            fallback_root = Path(repo_root).resolve() if repo_root is not None else base
            return base, fallback_root, "target_unreadable"
        resolved_base = base.resolve()
        if repo_root is not None:
            root_path = Path(repo_root)
            if root_path.is_symlink():
                return base, root_path, "target_unreadable"
            resolved_root = root_path.resolve()
            try:
                rel_to_root = base.relative_to(root_path)
            except ValueError:
                rel_to_root = None
            if rel_to_root is not None and _has_symlink_in_rel(
                root_path, list(rel_to_root.parts)
            ):
                return base, resolved_root, "target_unreadable"
            if not resolved_base.is_relative_to(resolved_root):
                return base, resolved_root, "target_unreadable"
        else:
            resolved_root = resolved_base
    except OSError:
        return (
            base,
            Path(repo_root) if repo_root is not None else base,
            "target_unreadable",
        )

    if clean_sub:
        sub_parts = clean_sub.split("/")
        if ".." in sub_parts:
            return base / clean_sub, resolved_root, "target_unreadable"
        if _has_symlink_in_rel(base, sub_parts):
            return base / clean_sub, resolved_root, "target_unreadable"
        sub_candidate = base / clean_sub
        try:
            sub_exists = sub_candidate.exists()
            sub_is_dir = sub_candidate.is_dir()
        except OSError:
            return sub_candidate, resolved_root, "target_unreadable"
        if sub_is_dir:
            try:
                target = sub_candidate.resolve()
            except OSError:
                return sub_candidate, resolved_root, "target_unreadable"
            root = resolved_root
        elif sub_exists:
            return sub_candidate, resolved_root, "target_not_directory"
        elif resolved_base != resolved_root or (
            repo_root is None and resolved_base.as_posix().endswith("/" + clean_sub)
        ):
            target = resolved_base
            root = resolved_root
        else:
            return sub_candidate, resolved_root, "target_not_found"
    else:
        target = resolved_base
        root = resolved_root

    try:
        if not target.is_relative_to(root):
            return target, root, "target_unreadable"
        if not target.exists():
            return target, root, "target_not_found"
        if not target.is_dir():
            return target, root, "target_not_directory"
        with os.scandir(target):
            pass
    except OSError:
        return target, root, "target_unreadable"

    return target, root, None


def analyze_target(
    target_dir: Path,
    *,
    repo_root: Path | None = None,
    subfolder: str = "",
    use_llm_fallback: bool = False,
    allow_llm: bool | None = None,
    llm_model: str | None = None,
    walk_timeout_s: float = 25.0,
) -> dict[str, Any]:
    t0 = time.monotonic()
    target, root, target_error = _resolve_target_dir(target_dir, repo_root, subfolder)
    if target_error is not None:
        return _unreadable_target_result(
            (time.monotonic() - t0) * 1000.0,
            target_error,
            target,
        )

    walk = walk_repo(
        target,
        deadline=time.monotonic() + walk_timeout_s,
        upload=False,
        relaxed_paths=True,
        collect_env=True,
        strict_static=True,
    )

    all_entries = [c.entry for c in walk.agents]
    agent_found = len(all_entries) > 0
    all_builds = [b for c in walk.agents for b in c.builds]
    all_providers = [p for c in walk.agents for p in c.providers]
    ts_builds = _collect_walk_ts_builds(walk)
    manifest_packages, self_names = read_manifest_packages(target, root)
    cached_manifests = (manifest_packages, self_names)
    cached_findings = FolderFindings(
        tuple(
            Finding(file=rel, line=ln, framework=fw, strength=st)
            for fw, rel, ln, st in walk.py_fw_findings
        ),
        frozenset(),
        False,
    )

    pre_fw_info = detect_framework_rich(
        target,
        repo_root=root,
        entrypoints=all_entries,
        entry_builds=all_builds,
        provider_hints=all_providers,
        agent_found=agent_found,
        skip_ts_rescan=True,
        ts_builds=ts_builds,
        skip_py_rescan=True,
        precomputed_findings=cached_findings,
        precomputed_manifests=cached_manifests,
    )
    entrypoints, candidate_entrypoints = _select_entrypoints(
        walk.agents, target, pre_fw_info["framework"], walk.runnable_launchers
    )
    if not entrypoints:
        agent_found = False
    selected_set = set(entrypoints)
    selected_builds = [
        b for c in walk.agents if c.entry in selected_set for b in c.builds
    ]
    selected_providers = [
        p for c in walk.agents if c.entry in selected_set for p in c.providers
    ]

    if selected_set and selected_set != set(all_entries):
        fw_info = detect_framework_rich(
            target,
            repo_root=root,
            entrypoints=entrypoints,
            entry_builds=selected_builds or all_builds,
            provider_hints=selected_providers or all_providers,
            agent_found=agent_found,
            skip_ts_rescan=True,
            ts_builds=ts_builds,
            skip_py_rescan=True,
            precomputed_findings=cached_findings,
            precomputed_manifests=cached_manifests,
        )
    else:
        fw_info = pre_fw_info

    framework = fw_info["framework"] if agent_found else "none"
    framework_label = fw_info.get("framework_label") if agent_found else None
    framework_version = fw_info.get("framework_version") if agent_found else None
    secondary_frameworks = (
        fw_info.get("secondary_frameworks", []) if agent_found else []
    )
    framework_legacy = (
        fw_info.get("legacy", {"name": "none", "version": None, "label": None})
        if agent_found
        else {"name": "none", "version": None, "label": None}
    )
    detector_framework = (
        str(framework_label).strip().lower()
        if framework == "other" and framework_label
        else framework
    )

    try:
        from .static_tools_prompts import extract_tools_and_prompts

        tp_kwargs: dict[str, Any] = {"repo_root": root}
        if _supports_kwarg(extract_tools_and_prompts, "candidate_entrypoints"):
            tp_kwargs["candidate_entrypoints"] = candidate_entrypoints
        tp = extract_tools_and_prompts(
            target, entrypoints, detector_framework, **tp_kwargs
        )
    except (ImportError, OSError, ValueError, RuntimeError):
        logger.warning("static_tools_prompts failed for %s", target, exc_info=True)
        tp = {
            "tools": [],
            "tool_names": [],
            "tools_confidence": "low" if agent_found else "high",
            "prompt": {
                "has_prompt": False,
                "prompt_text": "",
                "prompt_files": [],
                "prompt_source": "",
                "evidence": [],
                "confidence": "low" if agent_found else "high",
            },
        }

    try:
        from .static_env_runtime import analyze_env_and_runtime, reconcile_env_tiers

        er_kwargs: dict[str, Any] = {"repo_root": root, "existing_env": None}
        if _supports_kwarg(analyze_env_and_runtime, "candidate_entrypoints"):
            er_kwargs["candidate_entrypoints"] = candidate_entrypoints
        er = analyze_env_and_runtime(
            target, entrypoints, detector_framework, **er_kwargs
        )
        if agent_found and isinstance(er, dict):
            selected_walk_reads = [
                read
                for cand in walk.agents
                if cand.entry in selected_set
                for read in cand.env_reads
            ]
            reconciled = reconcile_env_tiers(
                selected_walk_reads,
                er.get("env_vars"),
                fallback_entry=entrypoints[0] if entrypoints else "",
            )
            er = {
                **er,
                "env_vars": {
                    "required": reconciled["required"],
                    "optional": reconciled["optional"],
                    "either_or_groups": reconciled["either_or_groups"],
                    "all_names": reconciled["all_names"],
                    "evidence": reconciled["evidence"],
                    "confidence": reconciled["confidence"],
                },
            }
    except (ImportError, OSError, ValueError, RuntimeError):
        logger.warning("static_env_runtime failed for %s", target, exc_info=True)
        existing_env = _build_existing_env(walk.agents, selected_set)
        er = {
            "env_vars": {
                "required": existing_env["required"],
                "optional": existing_env["optional"],
                "either_or_groups": [],
                "all_names": existing_env["all_names"],
                "evidence": {},
                "confidence": "low" if agent_found else "high",
            },
            "run_mode": {
                "mode": "none",
                "install_command": "",
                "install_family": "none",
                "start_command": "",
                "language": "",
                "runtime_version": None,
                "port": None,
                "has_dockerfile": False,
                "has_compose": False,
                "runtime_supported": True,
                "runtime_warnings": [],
                "runtime_blocks": [],
                "confidence": "low" if agent_found else "high",
            },
        }

    evidence: list[dict[str, Any]] = []
    for cand in walk.agents:
        if cand.entry in selected_set:
            for kind, path, line in cand.evidence[:3]:
                evidence.append({"file": path, "line": line, "snippet": kind})
    for ev in fw_info.get("evidence") or []:
        if len(evidence) < 10:
            evidence.append(
                {
                    "file": ev.get("file", ""),
                    "line": ev.get("line", 0),
                    "snippet": f"{ev.get('strength', 'builds')} {ev.get('framework', '')}".strip(),
                }
            )

    run_mode_obj = er.get("run_mode") or {}
    env_vars_obj = er.get("env_vars") or {}
    prompt_obj = tp.get("prompt") or {}

    manifest_has_llm = bool((set(manifest_packages) - self_names) & _LLM_MANIFEST_PKGS)
    has_llm_or_agent_signals = bool(
        agent_found
        or walk.has_llm_or_agent_signals
        or (manifest_has_llm and (walk.source_outside_side or walk.script_outside_side))
    )
    walk_stopped = bool(walk.stopped)
    structural_negative_reason = (
        walk.structural_negative_reason
        if (not agent_found and not walk_stopped)
        else ""
    )

    manifest_paths = _manifest_entry_paths(target)
    selected_cands = [c for c in walk.agents if c.entry in selected_set]
    all_selected_side = bool(selected_cands) and all(c.side for c in selected_cands)
    has_manifest_entry = any(e in manifest_paths for e in entrypoints)

    if not agent_found:
        if walk_stopped:
            agent_confidence = "low"
        elif structural_negative_reason or not has_llm_or_agent_signals:
            agent_confidence = "high"
        else:
            agent_confidence = "low"
    elif (
        (all_selected_side and walk.is_library_like_manifest)
        or (
            framework in ("custom_loop", "other", "unknown")
            and fw_info.get("confidence") == "low"
        )
        or (
            walk.is_library_like_manifest
            and not has_manifest_entry
            and framework in ("custom_loop", "other", "langchain", "anthropic_sdk")
        )
    ):
        agent_confidence = "low"
    elif (
        framework in ("custom_loop", "other", "unknown")
        or all_selected_side
        or walk.is_library_like_manifest
        or (len(all_entries) >= 6 and not has_manifest_entry)
    ):
        agent_confidence = "medium"
    else:
        agent_confidence = "high"

    conf_levels = [
        agent_confidence,
        fw_info.get("confidence", "high"),
        tp.get("tools_confidence", "high"),
        prompt_obj.get("confidence", "high"),
        env_vars_obj.get("confidence", "high"),
        run_mode_obj.get("confidence", "high"),
    ]
    if "low" in conf_levels:
        overall_conf = "low"
    elif "medium" in conf_levels:
        overall_conf = "medium"
    else:
        overall_conf = "high"

    borderline_agent = bool(
        (
            not agent_found
            and has_llm_or_agent_signals
            and not structural_negative_reason
        )
        or (agent_found and agent_confidence != "high")
    )

    static_result: dict[str, Any] = {
        "agent_found": agent_found,
        "agent_confidence": agent_confidence,
        "has_llm_or_agent_signals": has_llm_or_agent_signals,
        "structural_negative_reason": structural_negative_reason,
        "suggested_subfolders": list(walk.suggested_subfolders),
        "entrypoints": entrypoints,
        "candidate_entrypoints": candidate_entrypoints,
        "framework": framework,
        "framework_version": framework_version,
        "framework_label": framework_label,
        "framework_confidence": fw_info.get("confidence", "high")
        if agent_found
        else ("low" if walk_stopped else "high"),
        "secondary_frameworks": secondary_frameworks,
        "framework_legacy": framework_legacy,
        "tools": tp.get("tools", []),
        "tool_names": tp.get("tool_names", []),
        "tools_confidence": tp.get("tools_confidence", "high"),
        "prompt": prompt_obj,
        "env_vars": env_vars_obj,
        "run_mode": run_mode_obj,
        "install_command": str(run_mode_obj.get("install_command") or ""),
        "install_family": str(run_mode_obj.get("install_family") or "none"),
        "start_command": str(run_mode_obj.get("start_command") or ""),
        "evidence": evidence[:10],
        "confidence": overall_conf,
        "verdict": "pass",
        "error": None,
        "target_unreadable": False,
        "truncated": bool(
            walk.more_than_fifty or bool(walk.stopped) or walk.paths_left_out > 0
        ),
        "borderline_agent": borderline_agent,
        "walk_meta": {
            "stopped": walk.stopped,
            "unread_files": walk.unread_files,
            "source_outside_side": walk.source_outside_side,
            "candidate_outside_side": walk.candidate_outside_side,
            "script_outside_side": walk.script_outside_side,
            "only_weak_outside_side": walk.only_weak_outside_side,
            "paths_left_out": walk.paths_left_out,
            "is_library_like_manifest": walk.is_library_like_manifest,
        },
        "llm_fallback": {
            "triggered": False,
            "reasons": [],
            "model": "",
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
            "fields_refined": [],
            "skipped_reason": "disabled",
            "error": None,
        },
        "elapsed_ms": 0.0,
    }

    llm_enabled = bool(allow_llm) if allow_llm is not None else bool(use_llm_fallback)
    if llm_enabled:
        try:
            from .static_fallback_llm import maybe_refine_with_llm

            refined, llm_meta = maybe_refine_with_llm(
                target,
                static_result,
                repo_root=root,
                enabled=True,
                model=llm_model,
            )
            static_result = refined
            static_result["llm_fallback"] = llm_meta
            rm_after = static_result.get("run_mode")
            if isinstance(rm_after, dict):
                static_result["install_command"] = str(
                    rm_after.get("install_command") or ""
                )
                static_result["install_family"] = str(
                    rm_after.get("install_family") or "none"
                )
                static_result["start_command"] = str(
                    rm_after.get("start_command") or ""
                )
        except (ImportError, OSError, ValueError, RuntimeError) as exc:
            logger.warning("static_fallback_llm failed for %s", target, exc_info=True)
            static_result["llm_fallback"]["skipped_reason"] = "error"
            static_result["llm_fallback"]["error"] = (
                f"{type(exc).__name__}: {str(exc)[:180]}"
            )

    static_result["verdict"] = _compute_prebuild_verdict(static_result)
    static_result["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
    return static_result


__all__ = ["analyze_target"]
