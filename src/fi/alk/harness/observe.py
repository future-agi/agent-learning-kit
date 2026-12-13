"""Bounded observe-and-adapt levers (ALK-6).

When ALK refuses because it could not determine how to start or call an agent,
these adapters try a bounded set of deterministic candidates derived strictly
from repository files or harness constants (never model output) under PER_USER
isolation and keep the candidate that passes validation.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import shlex
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from . import failure_reasons
from .backends.files import secret_text
from .bundle_v2 import SourceProcess
from .contract import AgentContract, Runtime, RuntimeHttpSetupRequest
from .failure_reasons import (
    MAX_CANDIDATE_CHARS,
    FailureReason,
    is_portable_relative_path,
)
from .input_requests import (
    MAX_OPTION_CHARS,
    InputPolicy,
    InputType,
    question_id,
    use_input_policy,
)
from .runtime_repair import (
    _LAUNCHERS_OF_A_PROGRAM,
    _PACKAGE_RUNNER_SUBCOMMANDS,
    _PACKAGE_RUNNERS,
    _SHELL_LAUNCHERS,
    _STANDALONE_RUNNERS,
    ObservedChange,
    RuntimePlanPatch,
    _contract_hash,
    _runs_inline_code,
    apply_runtime_plan_patch,
)
from .runtime_selection import COMPOSE_FILE_NAMES

if TYPE_CHECKING:
    from .bundle_author_v2 import EnvironmentPlanV2
    from .kit_adapt import AdaptContext, Adapted

logger = logging.getLogger(__name__)

OBSERVED = "generic-harness/observed.json"
BUDGET_SECONDS = 600
MAX_CANDIDATES = 4
SHELL_META = re.compile(r"[;&|`$<>(){}\\]|&&|\|\|")
PORT_FLAGS = ("--port", "-p", "--bind")
PORT_PLACEHOLDER = "{{PORT_agent}}"
BASE_URL_PLACEHOLDER = "{{base_url}}"

_MAX_SOURCE_BYTES = 1_000_000
_IGNORED_PARTS = frozenset({".git", ".venv", "venv", "__pycache__", "node_modules"})

_ENTRYPOINT_REASON_CODES = frozenset(
    {
        "generated_runtime_entrypoint_ambiguous",
        "callback_entrypoint_ambiguous",
        "langgraph_graph_ambiguous",
        "component_ambiguous",
    }
)
_LAUNCHER_TRIGGER_CODES = (
    "dockerfile_command_unsupported",
    "runtime_node_script_missing",
    "runtime_node_launcher_mismatch",
    "runtime_http_command_missing",
)
_BUILD_OUTPUT_RE = re.compile(
    r"Cannot find module '[^']*/(?:dist|build|out)/|ENOENT[^\n]*/(?:dist|build)/"
)
_REQUEST_SHAPE_DIAG_CODES = frozenset(
    {
        "chat_ingress_failed",
        "credential_missing",
        "chat_ingress_configuration_invalid",
    }
)
_REQUEST_SHAPE_STATUSES = frozenset({401, 403, 415, 422})
_STATUS_IN_TEXT_RE = re.compile(
    r"\bstatus(?:\s+code)?\s*[:=]?\s*(401|403|415|422)\b", re.IGNORECASE
)
_PROCFILE_WEB_RE = re.compile(r"^\s*web\s*:\s*(.+?)\s*$")
_DOCKERFILE_CMD_RE = re.compile(r"^\s*CMD\s+(.+)$", re.IGNORECASE)

_PINNED_NPM_PREFIX = ("env", "COREPACK_ENV_FILE=0", "corepack")
_WIN_EXEC_SUFFIXES = (".exe", ".cmd", ".bat")
_FORBIDDEN_LAUNCHER_HEADS: frozenset[str] = frozenset(
    {
        *_SHELL_LAUNCHERS,
        *_PACKAGE_RUNNERS,
        *_STANDALONE_RUNNERS,
        "uvx",
        "pipx",
        "env",
        "timeout",
        "nohup",
        "nice",
        "stdbuf",
        "xargs",
        "setsid",
        "tini",
        "exec",
        "time",
        "sudo",
        "su",
        "chroot",
        "ionice",
        "taskset",
        "watch",
    }
)
_FORBIDDEN_LAUNCHER_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "uv": frozenset({"tool"}),
    "npm": frozenset({"x", "exec", "create", "init"}),
    "yarn": frozenset({"dlx", "create"}),
    "pnpm": frozenset({"dlx", "exec", "create"}),
    "bun": frozenset({"x", "create"}),
    "corepack": frozenset({"dlx"}),
}


def _normalized_token_name(token: str) -> str:
    name = Path(token).name.casefold()
    for suffix in _WIN_EXEC_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


@dataclass(frozen=True)
class Candidate:
    """One deterministic observe-and-adapt candidate derived from source or harness constants."""

    label: str
    origin: str  # relative file the text came from, or "harness"
    patch: RuntimePlanPatch | None = None
    answer: tuple[str, str] | None = None  # (question_id, value) for entrypoint choices


@dataclass(frozen=True)
class _SyntheticReason:
    code: str
    candidates: tuple[str, ...]


def _read_contained_text(root: Path, candidate: Path) -> tuple[str, str] | None:
    """Read ``candidate`` only if it resolves inside ``root``, is non-secret, and fits cap."""
    try:
        resolved = candidate.resolve()
        rel = resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None
    if not resolved.is_file() or secret_text(rel):
        return None
    try:
        if resolved.stat().st_size > _MAX_SOURCE_BYTES:
            return None
        return rel, resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _search_dirs(root: Path, contract: AgentContract) -> list[Path]:
    dirs: list[Path] = []
    if contract.runtime and contract.runtime.workdir:
        wd = (root / contract.runtime.workdir).resolve()
        if wd.is_relative_to(root) and wd.is_dir():
            dirs.append(wd)
    if root not in dirs:
        dirs.append(root)
    return dirs


def _substitute_port_value(flag: str, value: str) -> str:
    if flag == "--bind" and ":" in value:
        host, _, _port = value.rpartition(":")
        if host in {"0.0.0.0", "127.0.0.1"}:
            return f"{host}:{PORT_PLACEHOLDER}"
        return f"0.0.0.0:{PORT_PLACEHOLDER}"
    return PORT_PLACEHOLDER


def _parse_and_filter_argv(raw: str | list[str]) -> list[str] | None:
    """Parse repo launcher command, drop unsafe heads/metacharacters, substitute port flags."""
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            tokens = shlex.split(stripped)
        except ValueError:
            return None
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        tokens = [item for item in raw if item]
    else:
        return None

    if not tokens:
        return None
    # Check SHELL_META BEFORE substituting {{PORT_agent}} (which contains braces).
    if any(SHELL_META.search(token) for token in tokens):
        return None

    names = [_normalized_token_name(token) for token in tokens]
    if not names[0]:
        return None
    for idx, name in enumerate(names):
        if name == "exec" and idx > 0 and names[idx - 1] in _LAUNCHERS_OF_A_PROGRAM:
            continue
        if name in _FORBIDDEN_LAUNCHER_HEADS:
            return None

    for idx, runner in enumerate(names):
        forbidden_subs = set(_PACKAGE_RUNNER_SUBCOMMANDS.get(runner, ())) | set(
            _FORBIDDEN_LAUNCHER_SUBCOMMANDS.get(runner, ())
        )
        if not forbidden_subs:
            continue
        if any(tok.casefold() in forbidden_subs for tok in tokens[idx + 1 :]):
            return None

    if _runs_inline_code(tokens):
        return None

    substituted: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in PORT_FLAGS and i + 1 < len(tokens):
            substituted.append(token)
            substituted.append(_substitute_port_value(token, tokens[i + 1]))
            i += 2
            continue
        matched_eq = next(
            (flag for flag in PORT_FLAGS if token.startswith(f"{flag}=")),
            None,
        )
        if matched_eq is not None:
            val = token[len(matched_eq) + 1 :]
            substituted.append(matched_eq)
            substituted.append(_substitute_port_value(matched_eq, val))
            i += 1
            continue
        substituted.append(token)
        i += 1
    return substituted


def _extract_procfile_web(root: Path, dirs: list[Path]) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for folder in dirs:
        loaded = _read_contained_text(root, folder / "Procfile")
        if loaded is None:
            continue
        rel, text = loaded
        for line in text.splitlines():
            match = _PROCFILE_WEB_RE.match(line)
            if match:
                out.append(("procfile:web", rel, match.group(1)))
                break
        if out:
            break
    return out


def _join_dockerfile_continuations(text: str) -> list[str]:
    lines: list[str] = []
    buf = ""
    for raw_line in text.splitlines():
        stripped = raw_line.rstrip()
        if not buf and stripped.lstrip().startswith("#"):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1].rstrip() + " "
        else:
            lines.append((buf + stripped).strip())
            buf = ""
    if buf.strip():
        lines.append(buf.strip())
    return lines


def _extract_dockerfile_shell_cmd(
    root: Path, contract: AgentContract, dirs: list[Path]
) -> list[tuple[str, str, str]]:
    candidates: list[Path] = []
    if contract.runtime and contract.runtime.dockerfile:
        candidates.append(root / contract.runtime.dockerfile)
    for folder in dirs:
        candidates.append(folder / "Dockerfile")

    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        loaded = _read_contained_text(root, path)
        if loaded is None:
            continue
        rel, text = loaded
        shell_cmds: list[str] = []
        for line in _join_dockerfile_continuations(text):
            match = _DOCKERFILE_CMD_RE.match(line)
            if match:
                body = match.group(1).strip()
                if body and not body.startswith("["):
                    shell_cmds.append(body)
        if shell_cmds:
            return [("dockerfile:cmd", rel, shell_cmds[-1])]
    return []


def _compose_tokens(raw: Any) -> list[str] | None:
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            return shlex.split(raw)
        except ValueError:
            return None
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return list(raw)
    return None


def _extract_compose_entrypoints(
    root: Path, contract: AgentContract, dirs: list[Path]
) -> list[tuple[str, str, list[str]]]:
    paths: list[Path] = []
    if contract.runtime and contract.runtime.compose_file:
        paths.append(root / contract.runtime.compose_file)
    for folder in dirs:
        for name in COMPOSE_FILE_NAMES:
            paths.append(folder / name)

    seen: set[Path] = set()
    preferred_service = contract.runtime.service if contract.runtime else ""
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        loaded = _read_contained_text(root, path)
        if loaded is None:
            continue
        rel, text = loaded
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        services = doc.get("services") if isinstance(doc, dict) else None
        if not isinstance(services, dict):
            continue
        ordered_names = list(services.keys())
        if preferred_service and preferred_service in services:
            ordered_names = [
                preferred_service,
                *[n for n in ordered_names if n != preferred_service],
            ]
        out: list[tuple[str, str, list[str]]] = []
        for svc_name in ordered_names:
            svc = services.get(svc_name)
            if not isinstance(svc, dict) or svc.get("entrypoint") is None:
                continue
            ep = _compose_tokens(svc.get("entrypoint"))
            cmd = _compose_tokens(svc.get("command"))
            if ep is None or cmd is None:
                continue
            combined = [*ep, *cmd]
            if combined:
                out.append((f"compose:{svc_name}", rel, combined))
        if out:
            return out
    return []


def _extract_package_json_scripts(
    root: Path, dirs: list[Path]
) -> list[tuple[str, str, str]]:
    for folder in dirs:
        loaded = _read_contained_text(root, folder / "package.json")
        if loaded is None:
            continue
        rel, text = loaded
        try:
            doc = json.loads(text)
        except ValueError:
            continue
        scripts = doc.get("scripts") if isinstance(doc, dict) else None
        if not isinstance(scripts, dict):
            continue
        out: list[tuple[str, str, str]] = []
        for key in ("start", "serve"):
            val = scripts.get(key)
            if isinstance(val, str) and val.strip():
                out.append((f"package_json:{key}", rel, val))
        if out:
            return out
    return []


def launch_candidates(source: Path, contract: AgentContract) -> list[Candidate]:
    """Build up to ``MAX_CANDIDATES`` ranked launcher candidates from repository files.

    Rank order:
    1. ``Procfile`` ``web:`` line
    2. Dockerfile shell-form ``CMD``
    3. Compose ``entrypoint`` + ``command``
    4. ``package.json`` ``scripts.start``, then ``scripts.serve``
    """
    root = source.resolve()
    dirs = _search_dirs(root, contract)
    raw_entries: list[tuple[str, str, str | list[str]]] = []
    raw_entries.extend(_extract_procfile_web(root, dirs))
    raw_entries.extend(_extract_dockerfile_shell_cmd(root, contract, dirs))
    raw_entries.extend(_extract_compose_entrypoints(root, contract, dirs))
    raw_entries.extend(_extract_package_json_scripts(root, dirs))

    base_hash = _contract_hash(contract)
    base_runtime = contract.runtime if contract.runtime is not None else Runtime()
    seen_argv: set[tuple[str, ...]] = set()
    candidates: list[Candidate] = []

    for label, origin, raw_cmd in raw_entries:
        argv = _parse_and_filter_argv(raw_cmd)
        if not argv:
            continue
        key = tuple(argv)
        if key in seen_argv:
            continue
        seen_argv.add(key)
        updated_runtime = base_runtime.model_copy(update={"command": list(argv)})
        patch = RuntimePlanPatch(
            base_contract_hash=base_hash,
            runtime=updated_runtime,
            evidence_paths=(origin,),
            diagnostic_codes=("generated_runtime_plan_invalid",),
            summary="observed launcher",
        )
        patch._kit_made = True
        patch._observed = ObservedChange(
            fields=frozenset({"command"}),
            origin=origin,
            argv=key,
        )
        candidates.append(
            Candidate(
                label=label,
                origin=origin,
                patch=patch,
                answer=None,
            )
        )
        if len(candidates) >= MAX_CANDIDATES:
            break
    return candidates


def _eligible_entrypoint_values(
    reason: FailureReason | Any, policy: InputPolicy
) -> tuple[str, list[str]]:
    """Return ``(question_id, all_eligible_values)`` before MAX_CANDIDATES capping."""
    if reason is None:
        return "", []
    raw_code = getattr(reason, "code", None)
    code = raw_code.value if isinstance(raw_code, Enum) else str(raw_code or "")
    if code not in _ENTRYPOINT_REASON_CODES:
        return "", []

    raw_candidates = getattr(reason, "candidates", ()) or ()
    valid = list(
        dict.fromkeys(
            item
            for item in raw_candidates
            if isinstance(item, str)
            and is_portable_relative_path(item, max_chars=MAX_OPTION_CHARS)
        )
    )
    if len(valid) < 2:
        return "", []

    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    if qid in policy.answered:
        return "", []
    narrowed_set = policy.narrow.get(qid)
    if narrowed_set:
        filtered = [item for item in valid if item in set(narrowed_set)]
        if len(filtered) >= 2:
            valid = filtered
    return qid, valid


def entrypoint_candidates(
    reason: FailureReason | Any, policy: InputPolicy, source: Path
) -> list[Candidate]:
    """Build up to ``MAX_CANDIDATES`` entrypoint choice candidates for an ambiguity refusal."""
    _ = source
    qid, valid = _eligible_entrypoint_values(reason, policy)
    if len(valid) < 2:
        return []

    return [
        Candidate(
            label=f"entrypoint:{item}",
            origin=item,
            patch=None,
            answer=(qid, item),
        )
        for item in valid[:MAX_CANDIDATES]
    ]


def request_shape_candidates(contract: AgentContract, status: int) -> list[Candidate]:
    """Return the closed V1-V4 request-shape variants for an HTTP chat interface."""
    if status not in _REQUEST_SHAPE_STATUSES:
        return []
    runtime = contract.runtime
    if runtime is None or runtime.interface is None or runtime.interface.kind != "http":
        return []
    orig_iface = runtime.interface
    base_hash = _contract_hash(contract)

    def _make_candidate(
        label: str, updated_iface: Any, fields: set[str]
    ) -> Candidate | None:
        try:
            validated_iface = type(orig_iface).model_validate(
                updated_iface.model_dump(mode="python")
            )
        except Exception:
            return None
        updated_runtime = runtime.model_copy(update={"interface": validated_iface})
        patch = RuntimePlanPatch(
            base_contract_hash=base_hash,
            runtime=updated_runtime,
            evidence_paths=("harness",),
            diagnostic_codes=("chat_ingress_failed",),
            summary=f"observed request shape ({label})",
        )
        patch._kit_made = True
        patch._observed = ObservedChange(
            fields=frozenset(fields),  # type: ignore[arg-type]
            origin="harness",
        )
        return Candidate(label=label, origin="harness", patch=patch, answer=None)

    existing_captures = {
        name
        for step in orig_iface.setup_requests
        for name in (*step.capture, *step.capture_headers)
    }
    candidates: list[Candidate] = []

    # V1: Origin + Referer using the harness base_url placeholder.
    v1_headers = {
        **orig_iface.headers_template,
        "Origin": BASE_URL_PLACEHOLDER,
        "Referer": f"{BASE_URL_PLACEHOLDER}/",
    }
    if v1_headers != orig_iface.headers_template:
        cand = _make_candidate(
            "v1_origin_referer",
            orig_iface.model_copy(update={"headers_template": v1_headers}),
            {"headers_template"},
        )
        if cand is not None:
            candidates.append(cand)

    # V2: Form-encoded body.
    if orig_iface.content_type != "application/x-www-form-urlencoded":
        cand = _make_candidate(
            "v2_form_encoded",
            orig_iface.model_copy(
                update={"content_type": "application/x-www-form-urlencoded"}
            ),
            {"content_type"},
        )
        if cand is not None:
            candidates.append(cand)

    def _with_cookie_setup(
        capture_key: str, capture_value: str
    ) -> list[RuntimeHttpSetupRequest]:
        existing = list(orig_iface.setup_requests)
        for idx, step in enumerate(existing):
            if (
                step.method == "GET"
                and step.path == "/"
                and step.capture == {}
                and not step.capture_headers
                and step.failure_rule is None
            ):
                existing[idx] = step.model_copy(
                    update={"capture": {capture_key: capture_value}}
                )
                return existing
        existing.append(
            RuntimeHttpSetupRequest(
                method="GET",
                path="/",
                capture={capture_key: capture_value},
            )
        )
        return existing

    # V3: Setup GET to base URL, capture cookie csrftoken, send X-CSRFToken
    # (and form field csrfmiddlewaretoken when V2 is active).
    if "csrftoken" not in existing_captures:
        v3_setup = _with_cookie_setup("csrftoken", "cookie:csrftoken")
        v3_headers = {**orig_iface.headers_template, "X-CSRFToken": "{{csrftoken}}"}
        v3_update: dict[str, Any] = {
            "setup_requests": v3_setup,
            "headers_template": v3_headers,
        }
        if (
            orig_iface.content_type == "application/x-www-form-urlencoded"
            and isinstance(orig_iface.request_template, dict)
        ):
            v3_update["request_template"] = {
                **orig_iface.request_template,
                "csrfmiddlewaretoken": "{{csrftoken}}",
            }
        cand = _make_candidate(
            "v3_django_csrf",
            orig_iface.model_copy(update=v3_update),
            {"setup_requests", "capture", "headers_template"},
        )
        if cand is not None:
            candidates.append(cand)

    # V4: Setup GET to base URL, capture cookie XSRF-TOKEN, send X-XSRF-TOKEN.
    if "xsrf_token" not in existing_captures:
        v4_setup = _with_cookie_setup("xsrf_token", "cookie:XSRF-TOKEN")
        v4_headers = {**orig_iface.headers_template, "X-XSRF-TOKEN": "{{xsrf_token}}"}
        cand = _make_candidate(
            "v4_xsrf_token",
            orig_iface.model_copy(
                update={
                    "setup_requests": v4_setup,
                    "headers_template": v4_headers,
                }
            ),
            {"setup_requests", "capture", "headers_template"},
        )
        if cand is not None:
            candidates.append(cand)

    return candidates[:MAX_CANDIDATES]


def _job_with_entrypoint_answer(job: Any, qid: str, value: str) -> Any:
    """Return a copy of ``job`` carrying ``build_inputs[qid]`` without mutating ``job``."""
    raw_meta = getattr(job, "metadata", None)
    new_meta: dict[str, Any] = (
        copy.deepcopy(dict(raw_meta)) if isinstance(raw_meta, Mapping) else {}
    )
    raw_inputs = new_meta.get("build_inputs")
    build_inputs: dict[str, Any] = (
        dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
    )
    build_inputs[qid] = {
        "type": InputType.CHOOSE_ENTRYPOINT.value,
        "subject": "entrypoint",
        "value": value,
        "secret_ref_alias": None,
    }
    new_meta["build_inputs"] = build_inputs
    if hasattr(job, "model_copy"):
        return job.model_copy(update={"metadata": new_meta})
    cloned = copy.copy(job)
    cloned.metadata = new_meta
    return cloned


def _read_observed(authoring: Path) -> dict[str, Any]:
    path = authoring / OBSERVED
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_observed(authoring: Path, payload: Mapping[str, Any]) -> Path:
    path = authoring / OBSERVED
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".observed.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return path


def _restore_file(path: Path, snapshot: bytes | None) -> None:
    if snapshot is None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = handle.name
                handle.write(snapshot)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def _available_secret_aliases(job: Any) -> frozenset[str]:
    fn = getattr(job, "available_target_environment_names", None)
    if callable(fn):
        try:
            return frozenset(fn())
        except Exception:
            return frozenset()
    return frozenset()


def _remaining_timeout(
    ctx: AdaptContext,
    deadline: float | None,
    clock: Callable[[], float],
    state: _TrialState | None = None,
) -> float | None:
    limits: list[float] = []
    headroom = ctx.headroom()
    if headroom is not None:
        limits.append(float(headroom))
    if deadline is not None:
        limits.append(deadline - clock())
    if state is not None:
        state_remaining = state.remaining_seconds()
        if state_remaining is not None:
            limits.append(state_remaining)
    if not limits:
        return None
    return min(limits)


@dataclass
class _TrialState:
    """Tracks budget, timeout, and unexpected-error state across candidates."""

    budget_s: float | None = None
    elapsed_s: float = 0.0
    timed_out: bool = False
    aborted: bool = False
    last_completed: bool = False

    def remaining_seconds(self) -> float | None:
        if self.budget_s is None:
            return None
        return self.budget_s - self.elapsed_s


def _load_job_budget(authoring: Path) -> tuple[float, int]:
    """Read cumulative observe (elapsed_seconds, candidates_tried) from ``observed.json``."""
    data = _read_observed(authoring)
    raw = data.get("budget")
    if not isinstance(raw, Mapping):
        return 0.0, 0
    raw_seconds = raw.get("seconds", 0.0)
    raw_candidates = raw.get("candidates", 0)
    seconds = (
        float(raw_seconds)
        if isinstance(raw_seconds, (int, float))
        and not isinstance(raw_seconds, bool)
        and raw_seconds >= 0
        else 0.0
    )
    candidates = (
        int(raw_candidates)
        if isinstance(raw_candidates, int)
        and not isinstance(raw_candidates, bool)
        and raw_candidates >= 0
        else 0
    )
    return seconds, candidates


def _record_job_budget(
    authoring: Path, *, elapsed_s: float, candidates_delta: int = 1
) -> tuple[float, int]:
    """Persist cumulative observe seconds and candidate count in ``observed.json``."""
    data = _read_observed(authoring)
    prev_seconds, prev_candidates = _load_job_budget(authoring)
    new_seconds = round(prev_seconds + max(0.0, float(elapsed_s)), 3)
    new_candidates = prev_candidates + max(0, int(candidates_delta))
    data["budget"] = {
        "seconds": new_seconds,
        "candidates": new_candidates,
    }
    _write_observed(authoring, data)
    return new_seconds, new_candidates


def _expected_validation_errors() -> tuple[type[Exception], ...]:
    from .authoring_runtime_validation import RuntimeValidationError
    from .bundle_author_v2 import BundleAuthorError
    from .process_runtime import ProcessRuntimeError
    from .runtime_selection import RuntimeSelectionError

    return (
        RuntimeValidationError,
        BundleAuthorError,
        ProcessRuntimeError,
        RuntimeSelectionError,
        ValueError,
        OSError,
    )


async def trial(
    ctx: AdaptContext,
    candidate: Candidate,
    *,
    allowed_diagnostic_codes: set[str] | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    state: _TrialState | None = None,
) -> bool:
    """Apply ``candidate``, validate to clean completion, and restore ``contract.json`` on failure.

    Budget and headroom are enforced strictly at candidate boundaries rather than via
    ``asyncio.wait_for`` cancellation so ``asyncio.to_thread`` provisioning work and
    non-reentrant provider teardown always finish cleanly before ``contract.json`` is
    restored or another candidate runs.
    """
    if state is not None:
        state.last_completed = False
    remaining = _remaining_timeout(ctx, deadline, clock, state)
    if remaining is not None and remaining <= 0:
        logger.warning(
            "observe trial %s skipped: observe budget/headroom exhausted (remaining=%.1fs)",
            candidate.label,
            remaining,
        )
        if state is not None:
            state.timed_out = True
        return False

    contract_path = ctx.authoring / "contract.json"
    contract_snapshot = contract_path.read_bytes() if contract_path.is_file() else None
    expected_errors = _expected_validation_errors()

    succeeded = False
    started = clock()
    try:
        trial_job = ctx.job
        if candidate.patch is not None:
            if not contract_path.is_file():
                return False
            codes = (
                set(allowed_diagnostic_codes)
                if allowed_diagnostic_codes is not None
                else set(candidate.patch.diagnostic_codes)
            )
            try:
                apply_runtime_plan_patch(
                    ctx.source,
                    contract_path,
                    candidate.patch,
                    allowed_diagnostic_codes=codes,
                    available_secret_aliases=_available_secret_aliases(ctx.job),
                )
            except (ValueError, OSError) as exc:
                logger.warning(
                    "observe trial %s patch rejected: %s", candidate.label, exc
                )
                return False
        elif candidate.answer is not None:
            qid, value = candidate.answer
            trial_job = _job_with_entrypoint_answer(ctx.job, qid, value)
        else:
            return False

        async def _run_validate() -> Any:
            if candidate.answer is not None:
                qid, value = candidate.answer
                # Keep the trial answer strictly in memory (never write observed.json
                # before the trial completes) so a mid-trial crash cannot leave an
                # untested entrypoint persisted as an adopted answer.
                policy = InputPolicy.from_job(trial_job, authoring=ctx.authoring)
                policy.answered[qid] = {
                    "type": InputType.CHOOSE_ENTRYPOINT.value,
                    "subject": "entrypoint",
                    "value": value,
                    "secret_ref_alias": None,
                }
                policy._observed_answered.add(qid)
                policy._observe_enabled = True
                with use_input_policy(policy):
                    return await ctx.validate(trial_job, ctx.source, ctx.authoring)
            return await ctx.validate(trial_job, ctx.source, ctx.authoring)

        remaining = _remaining_timeout(ctx, deadline, clock, state)
        if remaining is not None and remaining <= 0:
            logger.warning(
                "observe trial %s skipped before validate: observe budget/headroom exhausted (remaining=%.1fs)",
                candidate.label,
                remaining,
            )
            if state is not None:
                state.timed_out = True
            return False

        await _run_validate()
        succeeded = True
        if state is not None:
            state.last_completed = True
        return True
    except (TimeoutError, asyncio.TimeoutError):
        elapsed = max(0.0, clock() - started)
        logger.warning(
            "observe trial %s timed out after %.1fs; aborting remaining candidates",
            candidate.label,
            elapsed,
        )
        if state is not None:
            state.timed_out = True
        return False
    except expected_errors as exc:
        logger.debug("observe trial %s rejected: %s", candidate.label, exc)
        if state is not None:
            state.last_completed = True
        return False
    except Exception as exc:
        logger.warning(
            "observe trial %s failed with unexpected %s: %s",
            candidate.label,
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        if state is not None:
            state.aborted = True
        return False
    finally:
        if not succeeded:
            _restore_file(contract_path, contract_snapshot)
        elapsed = max(0.0, clock() - started)
        if state is not None:
            state.elapsed_s += elapsed
        post_remaining = _remaining_timeout(ctx, deadline, clock, state)
        if post_remaining is not None and post_remaining <= 0:
            if state is None or not state.timed_out:
                logger.warning(
                    "observe trial %s exhausted observe budget/headroom after %.1fs; stopping remaining candidates",
                    candidate.label,
                    elapsed,
                )
            if state is not None:
                state.timed_out = True


def _node_build_step_for_process(process: SourceProcess) -> list[str] | None:
    """Return the closed package-manager ``run build`` argv for a Node ``SourceProcess``."""
    from .bundle_author_v2 import (
        _COREPACK_ENV,
        _NPM_INSTALL,
        _NPM_INSTALL_PINNED_UNLOCKED,
        _NPM_INSTALL_UNLOCKED,
        _NPM_INSTALL_UNPINNED,
        _PNPM_INSTALL,
        _YARN1_INSTALL,
        _YARN_BERRY_INSTALL,
    )

    unpinned_npm_prefix = (*_COREPACK_ENV, "corepack")
    npm_install_tuples = frozenset(
        {
            tuple(_NPM_INSTALL),
            tuple(_NPM_INSTALL_UNPINNED),
            tuple(_NPM_INSTALL_UNLOCKED),
            tuple(_NPM_INSTALL_PINNED_UNLOCKED),
        }
    )
    pnpm_install_tuples = frozenset({tuple(_PNPM_INSTALL)})
    yarn_install_tuples = frozenset({tuple(_YARN1_INSTALL), tuple(_YARN_BERRY_INSTALL)})

    for step in process.build_commands:
        step_tuple = tuple(step)
        if step_tuple in npm_install_tuples or (
            len(step) >= 2 and "npm" in step and "corepack" in step
        ):
            npm_idx = step.index("npm")
            prefix = tuple(step[:npm_idx])
            if prefix not in {_PINNED_NPM_PREFIX, unpinned_npm_prefix}:
                prefix = unpinned_npm_prefix
            return [*prefix, "npm", "run", "build"]
        if step_tuple in pnpm_install_tuples or ("pnpm" in step and "install" in step):
            return ["pnpm", "run", "build"]
        if step_tuple in yarn_install_tuples or ("yarn" in step and "install" in step):
            return ["yarn", "run", "build"]
    return None


def promote(plan: EnvironmentPlanV2, authoring: Path) -> EnvironmentPlanV2:
    """Promote observed build-script findings into ``plan``. No-op without ``observed.json``."""
    data = _read_observed(authoring)
    raw_build = data.get("build_script")
    if not isinstance(raw_build, Mapping) or not any(
        val is True for val in raw_build.values()
    ):
        return plan

    updated: list[Any] = []
    changed = False
    for process in plan.processes:
        if isinstance(process, SourceProcess) and raw_build.get(process.name) is True:
            build_step = _node_build_step_for_process(process)
            if build_step is not None and build_step not in process.build_commands:
                process = process.model_copy(
                    update={"build_commands": [*process.build_commands, build_step]}
                )
                changed = True
        updated.append(process)
    if not changed:
        return plan
    return replace(plan, processes=tuple(updated))


def _load_contract(authoring: Path) -> AgentContract | None:
    path = authoring / "contract.json"
    if not path.is_file():
        return None
    try:
        return AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _exc_prefix(exc: BaseException) -> str:
    text = str(exc).removeprefix("BundleAuthorError: ").strip()
    prefix, sep, _ = text.partition(":")
    return prefix.strip() if sep else ""


def _discover_langgraph_candidates(source: Path) -> tuple[str, ...]:
    root = source.resolve()
    loaded = _read_contained_text(root, root / "langgraph.json")
    if loaded is None:
        return ()
    try:
        doc = json.loads(loaded[1])
    except ValueError:
        return ()
    graphs = doc.get("graphs") if isinstance(doc, dict) else None
    if not isinstance(graphs, dict) or len(graphs) < 2:
        return ()
    found: list[str] = []
    for raw_target in graphs.values():
        if not isinstance(raw_target, str):
            continue
        cleaned = raw_target.strip().removeprefix("./")
        if is_portable_relative_path(cleaned, max_chars=MAX_CANDIDATE_CHARS):
            found.append(cleaned)
    return tuple(dict.fromkeys(found))


def _discover_component_candidates(source: Path) -> tuple[str, ...]:
    root = source.resolve()
    if not root.is_dir():
        return ()
    found: list[str] = []
    for path in sorted(root.glob("**/agent.py")):
        try:
            rel = path.resolve().relative_to(root)
        except (OSError, ValueError):
            continue
        if any(part in _IGNORED_PARTS for part in rel.parts[:-1]):
            continue
        rel_str = rel.as_posix()
        if is_portable_relative_path(rel_str, max_chars=MAX_CANDIDATE_CHARS):
            found.append(rel_str)
    return tuple(dict.fromkeys(found))


def _resolve_entrypoint_reason(
    ctx: AdaptContext,
) -> FailureReason | _SyntheticReason | None:
    reason = failure_reasons.reason_of(ctx.exc)
    if reason is not None and reason.code.value in _ENTRYPOINT_REASON_CODES:
        return reason
    prefix = _exc_prefix(ctx.exc)
    if prefix == "langgraph_graph_ambiguous":
        cands = _discover_langgraph_candidates(ctx.source)
        if len(cands) >= 2:
            return _SyntheticReason(code=prefix, candidates=cands)
    if prefix == "component_ambiguous":
        cands = _discover_component_candidates(ctx.source)
        if len(cands) >= 2:
            return _SyntheticReason(code=prefix, candidates=cands)
    return None


def _observed_http_status(ctx: AdaptContext) -> int | None:
    folder = ctx.authoring / "generic-harness" / "chat-readiness"
    if folder.is_dir():
        receipts = sorted(
            folder.glob("*.json"),
            key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
            reverse=True,
        )
        for receipt_path in receipts:
            try:
                body = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            trace = body.get("trace") if isinstance(body, dict) else None
            if not isinstance(trace, dict):
                continue
            status = trace.get("status_code")
            if isinstance(status, int) and status in _REQUEST_SHAPE_STATUSES:
                return status
            # Inspect ONLY the newest readable receipt with a trace so an older
            # 403 never fires request-shape trials after a later non-matching error.
            return None
    texts = [str(ctx.exc), *(d.redacted_message for d in ctx.diagnostics)]
    for text in texts:
        match = _STATUS_IN_TEXT_RE.search(text)
        if match:
            code = int(match.group(1))
            if code in _REQUEST_SHAPE_STATUSES:
                return code
    return None


def _package_has_build_script(source: Path, contract: AgentContract | None) -> bool:
    root = source.resolve()
    dirs = _search_dirs(root, contract) if contract is not None else [root]
    for folder in dirs:
        loaded = _read_contained_text(root, folder / "package.json")
        if loaded is None:
            continue
        try:
            doc = json.loads(loaded[1])
        except ValueError:
            continue
        scripts = doc.get("scripts") if isinstance(doc, dict) else None
        if isinstance(scripts, dict):
            build_cmd = scripts.get("build")
            if isinstance(build_cmd, str) and build_cmd.strip():
                return True
    return False


class ObserveEntrypointAdapter:
    name = "observe_entrypoint"
    feature = "observe_launch"
    requires_isolation = True

    def __init__(
        self,
        *,
        budget_s: float = BUDGET_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budget_s = budget_s
        self._clock = clock

    def applies(self, ctx: AdaptContext) -> bool:
        reason = _resolve_entrypoint_reason(ctx)
        if reason is None:
            return False
        policy = InputPolicy.from_job(ctx.job, authoring=ctx.authoring)
        return len(entrypoint_candidates(reason, policy, ctx.source)) >= 2

    async def __call__(self, ctx: AdaptContext) -> Adapted | None:
        reason = _resolve_entrypoint_reason(ctx)
        if reason is None:
            return None
        policy = InputPolicy.from_job(ctx.job, authoring=ctx.authoring)
        qid, all_values = _eligible_entrypoint_values(reason, policy)
        if len(all_values) < 2:
            return None
        candidates = entrypoint_candidates(reason, policy, ctx.source)
        if len(candidates) < 2:
            return None

        used_seconds, used_candidates = _load_job_budget(ctx.authoring)
        remaining_budget_s = self._budget_s - used_seconds
        remaining_slots = MAX_CANDIDATES - used_candidates
        if remaining_budget_s <= 0 or remaining_slots <= 0:
            return None

        deadline = self._clock() + remaining_budget_s
        passing: list[Candidate] = []
        tried_values: set[str] = set()
        trial_batch = candidates[:remaining_slots]
        stopped_early = len(candidates) < len(all_values) or remaining_slots < len(
            candidates
        )
        state = _TrialState(budget_s=remaining_budget_s)
        for idx, cand in enumerate(trial_batch):
            remaining = _remaining_timeout(ctx, deadline, self._clock, state)
            if remaining is not None and remaining <= 0:
                logger.warning(
                    "observe_entrypoint stopping before %s: observe budget/headroom exhausted (remaining=%.1fs)",
                    cand.label,
                    remaining,
                )
                state.timed_out = True
                stopped_early = True
                break
            started = self._clock()
            passed = await trial(
                ctx, cand, deadline=deadline, clock=self._clock, state=state
            )
            _record_job_budget(
                ctx.authoring, elapsed_s=self._clock() - started, candidates_delta=1
            )
            if state.last_completed and cand.answer is not None:
                tried_values.add(cand.answer[1])
            if passed:
                passing.append(cand)
            if state.timed_out or state.aborted:
                if not state.last_completed or idx + 1 < len(trial_batch):
                    stopped_early = True
                break

        all_tested = not stopped_early and len(tried_values) == len(all_values)
        if all_tested and len(passing) == 1:
            assert passing[0].answer is not None
            chosen_qid, chosen = passing[0].answer
            observed = _read_observed(ctx.authoring)
            answers = dict(observed.get("answers") or {})
            answers[chosen_qid] = chosen
            observed["answers"] = answers
            _write_observed(ctx.authoring, observed)
            from .kit_adapt import Adapted

            print(f"kit adaptation: {self.name} adopted {chosen}", flush=True)
            return Adapted(
                adapter=self.name,
                job=_job_with_entrypoint_answer(ctx.job, chosen_qid, chosen),
            )

        passing_set = {cand.answer[1] for cand in passing if cand.answer is not None}
        plausible = [
            val for val in all_values if val in passing_set or val not in tried_values
        ]
        if len(plausible) >= 2 and (
            len(passing_set) >= 2 or len(plausible) < len(all_values)
        ):
            observed = _read_observed(ctx.authoring)
            narrow = dict(observed.get("narrow") or {})
            narrow[qid] = plausible
            observed["narrow"] = narrow
            _write_observed(ctx.authoring, observed)
            print(
                f"kit adaptation: {self.name} narrowed {len(plausible)} candidates",
                flush=True,
            )
            return None

        return None


class ObserveLauncherAdapter:
    name = "observe_launcher"
    feature = "observe_launch"
    requires_isolation = True

    def __init__(
        self,
        *,
        budget_s: float = BUDGET_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budget_s = budget_s
        self._clock = clock

    def applies(self, ctx: AdaptContext) -> bool:
        prefix = _exc_prefix(ctx.exc)
        exc_text = str(ctx.exc)
        diag_codes = {d.code for d in ctx.diagnostics}
        triggered = (
            prefix in _LAUNCHER_TRIGGER_CODES
            or bool(diag_codes & set(_LAUNCHER_TRIGGER_CODES))
            or any(f"{code}:" in exc_text for code in _LAUNCHER_TRIGGER_CODES)
        )
        if not triggered:
            return False
        return _load_contract(ctx.authoring) is not None

    async def __call__(self, ctx: AdaptContext) -> Adapted | None:
        contract = _load_contract(ctx.authoring)
        if contract is None:
            return None
        candidates = launch_candidates(ctx.source, contract)
        if not candidates:
            print(f"kit adaptation: {self.name} 0 candidates", flush=True)
            return None

        used_seconds, used_candidates = _load_job_budget(ctx.authoring)
        remaining_budget_s = self._budget_s - used_seconds
        remaining_slots = MAX_CANDIDATES - used_candidates
        if remaining_budget_s <= 0 or remaining_slots <= 0:
            return None

        deadline = self._clock() + remaining_budget_s
        state = _TrialState(budget_s=remaining_budget_s)
        for cand in candidates[:remaining_slots]:
            remaining = _remaining_timeout(ctx, deadline, self._clock, state)
            if remaining is not None and remaining <= 0:
                logger.warning(
                    "observe_launcher stopping before %s: observe budget/headroom exhausted (remaining=%.1fs)",
                    cand.label,
                    remaining,
                )
                state.timed_out = True
                break
            started = self._clock()
            passed = await trial(
                ctx,
                cand,
                allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
                deadline=deadline,
                clock=self._clock,
                state=state,
            )
            _record_job_budget(
                ctx.authoring, elapsed_s=self._clock() - started, candidates_delta=1
            )
            if passed:
                from .kit_adapt import Adapted

                print(f"kit adaptation: {self.name} applied {cand.label}", flush=True)
                return Adapted(adapter=self.name)
            if state.timed_out or state.aborted:
                break
        return None


class ObserveBuildOutputAdapter:
    name = "observe_build_output"
    feature = "observe_launch"
    requires_isolation = True

    def _evidence_text(self, ctx: AdaptContext) -> str:
        parts = [
            str(ctx.exc),
            str(getattr(ctx.exc, "process_evidence", "") or ""),
            str(getattr(ctx.exc, "target_process_evidence", "") or ""),
            *(d.redacted_message for d in ctx.diagnostics),
        ]
        return "\n".join(parts)

    def _target_process(self, contract: AgentContract | None) -> str:
        if contract is not None and contract.runtime and contract.runtime.service:
            return contract.runtime.service
        return "agent"

    def applies(self, ctx: AdaptContext) -> bool:
        if not _BUILD_OUTPUT_RE.search(self._evidence_text(ctx)):
            return False
        contract = _load_contract(ctx.authoring)
        if not _package_has_build_script(ctx.source, contract):
            return False
        process_name = self._target_process(contract)
        observed = _read_observed(ctx.authoring)
        raw_build = observed.get("build_script")
        if isinstance(raw_build, Mapping) and raw_build.get(process_name) is True:
            return False
        return True

    async def __call__(self, ctx: AdaptContext) -> Adapted | None:
        if not self.applies(ctx):
            return None
        contract = _load_contract(ctx.authoring)
        process_name = self._target_process(contract)
        observed = _read_observed(ctx.authoring)
        build_script = dict(observed.get("build_script") or {})
        build_script[process_name] = True
        observed["build_script"] = build_script
        _write_observed(ctx.authoring, observed)
        from .kit_adapt import Adapted

        print(
            f"kit adaptation: {self.name} build_script {process_name}",
            flush=True,
        )
        return Adapted(adapter=self.name)


class ObserveRequestShapeAdapter:
    name = "observe_request_shape"
    feature = "observe_request_shape"
    requires_isolation = True

    def __init__(
        self,
        *,
        budget_s: float = BUDGET_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budget_s = budget_s
        self._clock = clock

    def applies(self, ctx: AdaptContext) -> bool:
        diag_codes = {d.code for d in ctx.diagnostics}
        if not (
            diag_codes & _REQUEST_SHAPE_DIAG_CODES
            or "chat_ingress_failed" in str(ctx.exc)
        ):
            return False
        status = _observed_http_status(ctx)
        if status is None:
            return False
        contract = _load_contract(ctx.authoring)
        if contract is None:
            return False
        return bool(request_shape_candidates(contract, status))

    async def __call__(self, ctx: AdaptContext) -> Adapted | None:
        status = _observed_http_status(ctx)
        if status is None:
            return None
        contract = _load_contract(ctx.authoring)
        if contract is None:
            return None
        candidates = request_shape_candidates(contract, status)
        if not candidates:
            return None

        used_seconds, used_candidates = _load_job_budget(ctx.authoring)
        remaining_budget_s = self._budget_s - used_seconds
        remaining_slots = MAX_CANDIDATES - used_candidates
        if remaining_budget_s <= 0 or remaining_slots <= 0:
            return None

        deadline = self._clock() + remaining_budget_s
        state = _TrialState(budget_s=remaining_budget_s)
        for cand in candidates[:remaining_slots]:
            remaining = _remaining_timeout(ctx, deadline, self._clock, state)
            if remaining is not None and remaining <= 0:
                logger.warning(
                    "observe_request_shape stopping before %s: observe budget/headroom exhausted (remaining=%.1fs)",
                    cand.label,
                    remaining,
                )
                state.timed_out = True
                break
            started = self._clock()
            passed = await trial(
                ctx,
                cand,
                allowed_diagnostic_codes={"chat_ingress_failed"},
                deadline=deadline,
                clock=self._clock,
                state=state,
            )
            _record_job_budget(
                ctx.authoring, elapsed_s=self._clock() - started, candidates_delta=1
            )
            if passed:
                from .kit_adapt import Adapted

                print(f"kit adaptation: {self.name} applied {cand.label}", flush=True)
                return Adapted(adapter=self.name)
            if state.timed_out or state.aborted:
                break
        return None


__all__ = [
    "BASE_URL_PLACEHOLDER",
    "BUDGET_SECONDS",
    "Candidate",
    "MAX_CANDIDATES",
    "OBSERVED",
    "ObserveBuildOutputAdapter",
    "ObserveEntrypointAdapter",
    "ObserveLauncherAdapter",
    "ObserveRequestShapeAdapter",
    "PORT_FLAGS",
    "PORT_PLACEHOLDER",
    "SHELL_META",
    "entrypoint_candidates",
    "launch_candidates",
    "promote",
    "request_shape_candidates",
    "trial",
]
