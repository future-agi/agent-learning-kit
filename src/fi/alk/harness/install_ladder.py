"""Ranked safe install ladder for build-time dependency install recovery (ALK-5).

Tier 0 (the planner's default install commands) stays byte-identical. Only after a
build step exits non-zero with a recognised failure pattern — and only while the
ladder is armed during isolated runtime validation — does ``Ladder`` try allowlisted
fallback variants from ``SAFE_ARGV`` / closed Python templates. The winning tier is
recorded under ``authoring/generic-harness/install-tiers.json`` and sealed into the
compiled bundle by ``promote()``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from . import features
from .bundle_author_v2 import (
    BundleAuthorError,
    EnvironmentPlanV2,
    _NODE_TIER0_INSTALL_COMMANDS,
    _NPM_INSTALL,
    _NPM_INSTALL_PINNED_UNLOCKED,
    _NPM_INSTALL_UNLOCKED,
    _NPM_INSTALL_UNPINNED,
    _PNPM_INSTALL,
    _YARN1_INSTALL,
    _YARN_BERRY_INSTALL,
    _uv_sync_retry_command,
)
from .bundle_v2 import SourceProcess
from .generated_runtime import (
    _NATIVE_PYTHONS,
    _minor_in_specifier,
    _uv_environment_filter,
)
from .input_requests import NODE_LOCKFILE_OPTIONS, InputPolicy, active_input_policy
from .privilege import IsolationMode, isolation_mode

if sys.version_info >= (3, 11):
    import tomllib
    from enum import StrEnum as _StrEnum
else:  # pragma: no cover - Python 3.10 fallback
    from enum import Enum

    import tomli as tomllib

    class _StrEnum(str, Enum):
        def __str__(self) -> str:
            return str(self.value)


if TYPE_CHECKING:
    from .kit_adapt import AdaptContext, Adapted
    from .process_runtime import SpawnContext

logger = logging.getLogger(__name__)

ARMED = "install-ladder.json"
TIERS = "install-tiers.json"
USED_MARKER = ".install-ladder-used"
BUDGET_SECONDS = 900

POETRY_VERSION = "poetry==2.1.3"
POETRY_EXPORT_PLUGIN = "poetry-plugin-export==1.9.0"
POETRY_EXPORT_OUTPUT = ".alk-runtime/poetry-requirements.txt"

_ALLOWED_RESET_DIRS = frozenset({".venv", "node_modules"})
_SHELL_META_RE = re.compile(r"[;&|`$<>(){}\x00-\x1f]")
_NATIVE_PYTHON_ALT = "|".join(re.escape(v) for v in _NATIVE_PYTHONS)
_PY_INTERPRETER_RE = re.compile(
    rf"^(?:python(?:{_NATIVE_PYTHON_ALT})|\.venv/bin/python)$"
)
_PY_NATIVE_BIN_RE = re.compile(rf"^python({_NATIVE_PYTHON_ALT})$")
_PY_EXTRAS_TARGET_RE = re.compile(r"^\.(?:\[[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*\])?$")
_PY_IDENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_REL_REQ_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
_BUILD_FAILED_RE = re.compile(r"\bbuild/build_failed\b")
_BUILD_TIMEOUT_RE = re.compile(
    r"build step exceeded the [0-9.]+s timeout|TimeoutExpired"
)
_SPAWN_FAILURE_RE = re.compile(
    r"\b(?:spawn/spawn_failed|depends_on/spawn_failed|spawn_failed)\b"
)
_IMPORT_ERROR_RE = re.compile(r"\b(?:ModuleNotFoundError|ImportError)\b")
_SKIP_SCAN_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".alk-runtime"}
)
_MAX_SCAN_DEPTH = 4
_INLINE_PYTHON_RE = re.compile(r"--python\s+(?:'([^']+)'|\"([^\"]+)\"|([^\s'\"]+))")
_PYTHON_MINOR_RE = re.compile(rf"(?:^|[^0-9])({_NATIVE_PYTHON_ALT})(?:[^0-9]|$)")

_UV_SYNC_UNLOCKED_PATTERNS = (
    "the resolution failed for other Python versions",
    "includes Python versions that are not supported by your dependencies",
)
_UV_SYNC_LOCKED_PATTERNS = ("needs to be updated",)
_UV_SYNC_FALLBACK_ECHO = 'echo "uv sync: universal Python resolution failed; retrying for the selected interpreter only" >&2'

_TRANSIENT_NETWORK_MARKERS = (
    "failed to fetch",
    "request failed after",
    "client error (connect)",
    "operation timed out",
    "network timeout",
    "connection timed out",
    "connection reset",
    "temporary failure in name resolution",
    "network is unreachable",
    "tls handshake timeout",
    "too many requests",
    "status code 429",
    "status code 500",
    "status code 502",
    "status code 503",
    "status code 504",
)


class TierId(_StrEnum):
    NPM_UNLOCKED = "npm_unlocked"
    NPM_UNLOCKED_LEGACY_PEERS = "npm_unlocked_legacy_peers"
    PNPM_UNFROZEN = "pnpm_unfrozen"
    YARN1_UNFROZEN = "yarn1_unfrozen"
    YARN_BERRY_MUTABLE = "yarn_berry_mutable"
    UV_PIP_PROJECT = "uv_pip_project"
    POETRY_EXPORT = "poetry_export"
    PY_NEXT_VERSION = "py_next_version"


_NODE_TIER_IDS = frozenset(
    {
        TierId.NPM_UNLOCKED,
        TierId.NPM_UNLOCKED_LEGACY_PEERS,
        TierId.PNPM_UNFROZEN,
        TierId.YARN1_UNFROZEN,
        TierId.YARN_BERRY_MUTABLE,
    }
)
_PYTHON_TIER_IDS = frozenset(
    {
        TierId.UV_PIP_PROJECT,
        TierId.POETRY_EXPORT,
        TierId.PY_NEXT_VERSION,
    }
)


@dataclass(frozen=True)
class Tier:
    id: TierId
    reset: tuple[str, ...]
    commands: tuple[tuple[str, ...], ...]


TRIGGERS: Mapping[TierId, re.Pattern[str]] = MappingProxyType(
    {
        TierId.NPM_UNLOCKED: re.compile(
            r"npm ci`? can only install packages when your package\.json and package-lock\.json|\bEUSAGE\b"
        ),
        TierId.NPM_UNLOCKED_LEGACY_PEERS: re.compile(r"\bERESOLVE\b"),
        TierId.PNPM_UNFROZEN: re.compile(
            r"ERR_PNPM_OUTDATED_LOCKFILE|ERR_PNPM_LOCKFILE_CONFIG_MISMATCH"
        ),
        TierId.YARN1_UNFROZEN: re.compile(r"Your lockfile needs to be updated"),
        TierId.YARN_BERRY_MUTABLE: re.compile(
            r"\bYN0028\b|The lockfile would have been modified"
        ),
        TierId.UV_PIP_PROJECT: re.compile(
            r"No `project` table found|`project\.name` (?:is )?missing"
        ),
        TierId.PY_NEXT_VERSION: re.compile(
            r"No matching distribution found|Could not find a version that satisfies"
            r"|no wheels with a matching Python|requires a different Python"
        ),
    }
)

_T_NPM_INSTALL = tuple(_NPM_INSTALL)
_T_NPM_INSTALL_UNPINNED = tuple(_NPM_INSTALL_UNPINNED)
_T_NPM_INSTALL_UNLOCKED = tuple(_NPM_INSTALL_UNLOCKED)
_T_NPM_INSTALL_PINNED_UNLOCKED = tuple(_NPM_INSTALL_PINNED_UNLOCKED)
_T_PNPM_INSTALL = tuple(_PNPM_INSTALL)
_T_YARN1_INSTALL = tuple(_YARN1_INSTALL)
_T_YARN_BERRY_INSTALL = tuple(_YARN_BERRY_INSTALL)


def _swap_npm_unlocked(cmd: tuple[str, ...]) -> tuple[str, ...] | None:
    if cmd == _T_NPM_INSTALL:
        return _T_NPM_INSTALL_PINNED_UNLOCKED
    if cmd == _T_NPM_INSTALL_UNPINNED:
        return _T_NPM_INSTALL_UNLOCKED
    return None


def _swap_npm_legacy_peers(cmd: tuple[str, ...]) -> tuple[str, ...] | None:
    if cmd in (_T_NPM_INSTALL, _T_NPM_INSTALL_PINNED_UNLOCKED):
        return (*_T_NPM_INSTALL_PINNED_UNLOCKED, "--legacy-peer-deps")
    if cmd in (_T_NPM_INSTALL_UNPINNED, _T_NPM_INSTALL_UNLOCKED):
        return (*_T_NPM_INSTALL_UNLOCKED, "--legacy-peer-deps")
    return None


def _swap_pnpm_unfrozen(cmd: tuple[str, ...]) -> tuple[str, ...] | None:
    if cmd != _T_PNPM_INSTALL:
        return None
    return tuple(
        "--no-frozen-lockfile" if tok == "--frozen-lockfile" else tok for tok in cmd
    )


def _swap_yarn1_unfrozen(cmd: tuple[str, ...]) -> tuple[str, ...] | None:
    if cmd != _T_YARN1_INSTALL:
        return None
    return tuple(tok for tok in cmd if tok != "--frozen-lockfile")


def _swap_yarn_berry_mutable(cmd: tuple[str, ...]) -> tuple[str, ...] | None:
    if cmd != _T_YARN_BERRY_INSTALL:
        return None
    return tuple(tok for tok in cmd if tok != "--immutable")


_SWAPS: tuple[Callable[[tuple[str, ...]], tuple[str, ...] | None], ...] = (
    _swap_npm_unlocked,
    _swap_npm_legacy_peers,
    _swap_pnpm_unfrozen,
    _swap_yarn1_unfrozen,
    _swap_yarn_berry_mutable,
)

_NODE_SWAPS_BY_TIER: Mapping[
    TierId, Callable[[tuple[str, ...]], tuple[str, ...] | None]
] = MappingProxyType(
    {
        TierId.NPM_UNLOCKED: _swap_npm_unlocked,
        TierId.NPM_UNLOCKED_LEGACY_PEERS: _swap_npm_legacy_peers,
        TierId.PNPM_UNFROZEN: _swap_pnpm_unfrozen,
        TierId.YARN1_UNFROZEN: _swap_yarn1_unfrozen,
        TierId.YARN_BERRY_MUTABLE: _swap_yarn_berry_mutable,
    }
)


def _node_has_script_guard(cmd: Sequence[str]) -> bool:
    """Every Node install command must carry ``--ignore-scripts`` (or ``--mode=skip-build`` for Berry)."""
    if "--ignore-scripts" in cmd:
        return True
    return (
        "yarn" in cmd and "--mode=skip-build" in cmd and "YARN_ENABLE_SCRIPTS=0" in cmd
    )


def _compute_safe_node_argv() -> frozenset[tuple[str, ...]]:
    derived: set[tuple[str, ...]] = {
        _T_NPM_INSTALL_UNLOCKED,
        _T_NPM_INSTALL_PINNED_UNLOCKED,
    }
    for tier0 in _NODE_TIER0_INSTALL_COMMANDS:
        t0 = tuple(tier0)
        for swap in _SWAPS:
            candidate = swap(t0)
            if candidate is not None:
                derived.add(candidate)
    for item in derived:
        if not _node_has_script_guard(item):  # pragma: no cover - invariant guard
            raise RuntimeError(f"unsafe Node argv missing script guard: {item!r}")
    return frozenset(derived)


SAFE_ARGV: frozenset[tuple[str, ...]] = _compute_safe_node_argv()


def _is_safe_rel_req_path(token: str) -> bool:
    if not token or token.startswith("/") or token.startswith("-"):
        return False
    if not _REL_REQ_PATH_RE.fullmatch(token):
        return False
    return ".." not in token.split("/")


def _is_safe_extras_target(token: str) -> bool:
    if ".." in token:
        return False
    return bool(_PY_EXTRAS_TARGET_RE.fullmatch(token))


def _is_safe_python_command(cmd: tuple[str, ...]) -> bool:
    """Match ``cmd`` token-by-token against closed Python install templates."""
    if not cmd:
        return False

    # 1. uv --no-config venv --allow-existing --python <py> .venv
    if (
        len(cmd) == 7
        and cmd[:5] == ("uv", "--no-config", "venv", "--allow-existing", "--python")
        and _PY_INTERPRETER_RE.fullmatch(cmd[5]) is not None
        and cmd[6] == ".venv"
    ):
        return True

    # 2. uv [--no-config] venv --python <py> .venv (tier-0 venv replayed by PY_NEXT_VERSION)
    if (
        len(cmd) == 5
        and cmd[:3] == ("uv", "venv", "--python")
        and _PY_INTERPRETER_RE.fullmatch(cmd[3]) is not None
        and cmd[4] == ".venv"
    ):
        return True
    if (
        len(cmd) == 6
        and cmd[:4] == ("uv", "--no-config", "venv", "--python")
        and _PY_INTERPRETER_RE.fullmatch(cmd[4]) is not None
        and cmd[5] == ".venv"
    ):
        return True

    # 3. <py> -m venv .venv
    if (
        len(cmd) == 4
        and _PY_INTERPRETER_RE.fullmatch(cmd[0]) is not None
        and cmd[1:] == ("-m", "venv", ".venv")
    ):
        return True

    # 4. uv --no-config pip install --no-cache --python .venv/bin/python <"." or ".[e1,e2]">
    if (
        len(cmd) == 8
        and cmd[:7]
        == (
            "uv",
            "--no-config",
            "pip",
            "install",
            "--no-cache",
            "--python",
            ".venv/bin/python",
        )
        and _is_safe_extras_target(cmd[7])
    ):
        return True

    # 5. uv --no-config pip install --no-cache --no-deps --python .venv/bin/python .
    if cmd == (
        "uv",
        "--no-config",
        "pip",
        "install",
        "--no-cache",
        "--no-deps",
        "--python",
        ".venv/bin/python",
        ".",
    ):
        return True

    # 6. uvx --no-config --from poetry==2.1.3 --with <POETRY_EXPORT_PLUGIN> poetry
    #    export --only main --without-hashes -f requirements.txt -o .alk-runtime/poetry-requirements.txt
    if cmd == (
        "uvx",
        "--no-config",
        "--from",
        POETRY_VERSION,
        "--with",
        POETRY_EXPORT_PLUGIN,
        "poetry",
        "export",
        "--only",
        "main",
        "--without-hashes",
        "-f",
        "requirements.txt",
        "-o",
        POETRY_EXPORT_OUTPUT,
    ):
        return True

    # 7. uv --no-config pip install --no-cache --python .venv/bin/python -r .alk-runtime/poetry-requirements.txt
    #    or tier-0 uv [--no-config] pip install [--no-cache] --python .venv/bin/python (-r|--requirement) <rel_path> | -e .
    if cmd[:3] == ("uv", "pip", "install") or cmd[:4] == (
        "uv",
        "--no-config",
        "pip",
        "install",
    ):
        has_no_config = cmd[1] == "--no-config"
        rest = cmd[4:] if has_no_config else cmd[3:]
        if rest[:1] == ("--no-cache",):
            rest = rest[1:]
        if (
            len(rest) == 4
            and rest[:2] == ("--python", ".venv/bin/python")
            and rest[2] in ("-r", "--requirement")
            and _is_safe_rel_req_path(rest[3])
        ):
            if rest[3] == POETRY_EXPORT_OUTPUT and not has_no_config:
                return False
            return True
        if rest == ("--python", ".venv/bin/python", "-e", "."):
            return True

    # 8. .venv/bin/python -m pip install (--requirement|-r) <rel_path> | -e .
    if cmd[:4] == (".venv/bin/python", "-m", "pip", "install"):
        rest = cmd[4:]
        if (
            len(rest) == 2
            and rest[0] in ("-r", "--requirement")
            and _is_safe_rel_req_path(rest[1])
        ):
            return True
        if rest == ("-e", "."):
            return True

    # 9. uv sync --no-cache --python <py> --no-dev [allowlisted flags...]
    if _is_safe_uv_sync_argv(cmd):
        return True

    # 10. Exact byte-for-byte tier-0 _uv_sync_retry_command wrapper with validated <py> and flags
    if _is_safe_uv_sync_retry_command(cmd):
        return True

    return False


def _is_safe_uv_sync_argv(cmd: Sequence[str]) -> bool:
    tokens = tuple(cmd)
    if tokens[:2] == ("uv", "--no-config"):
        tokens = ("uv", *tokens[2:])
    if (
        len(tokens) < 6
        or tokens[:4] != ("uv", "sync", "--no-cache", "--python")
        or _PY_INTERPRETER_RE.fullmatch(tokens[4]) is None
        or tokens[5] != "--no-dev"
    ):
        return False
    idx = 6
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("--all-extras", "--all-packages", "--locked"):
            idx += 1
        elif (
            tok in ("--extra", "--package")
            and idx + 1 < len(tokens)
            and _PY_IDENT_RE.fullmatch(tokens[idx + 1]) is not None
        ):
            idx += 2
        else:
            return False
    return True


def _build_locked_uv_sync_retry(
    py_bin: str, extra_flags: Sequence[str]
) -> tuple[str, ...]:
    base = ["uv", "sync", "--no-cache", "--python", py_bin, "--no-dev", *extra_flags]
    return tuple(
        _uv_sync_retry_command(
            [*base, "--locked"],
            _UV_SYNC_LOCKED_PATTERNS,
            [f"exec {shlex.join(base)}"],
            inline_first=True,
        )
    )


def _build_unlocked_uv_sync_retry(
    py_bin: str,
    extra_flags: Sequence[str],
    group_args: Sequence[str],
    *,
    is_package: bool,
) -> tuple[str, ...]:
    base = ["uv", "sync", "--no-cache", "--python", py_bin, "--no-dev", *extra_flags]
    venv_cmd = shlex.join(
        ["uv", "venv", "--allow-existing", "--python", py_bin, ".venv"]
    )
    pip_cmd = shlex.join(
        [
            "uv",
            "pip",
            "install",
            "--no-cache",
            "--python",
            ".venv/bin/python",
            "-r",
            "pyproject.toml",
            *extra_flags,
            *group_args,
            *(["-e", "."] if is_package else []),
        ]
    )
    return tuple(
        _uv_sync_retry_command(
            base,
            _UV_SYNC_UNLOCKED_PATTERNS,
            [
                _UV_SYNC_FALLBACK_ECHO,
                venv_cmd,
                f"exec {pip_cmd}",
            ],
        )
    )


def _extract_unlocked_retry_details(script: str) -> tuple[list[str], bool]:
    """Extract validated ``--group`` args and ``-e .`` flag from an unlocked retry script."""
    group_args: list[str] = []
    is_package = False
    for line in script.splitlines():
        stripped = line.strip()
        if stripped.startswith("exec uv pip install "):
            try:
                parts = shlex.split(stripped)
            except ValueError:
                return [], False
            idx = 0
            while idx < len(parts):
                if parts[idx] == "--group" and idx + 1 < len(parts):
                    val = parts[idx + 1]
                    if _PY_IDENT_RE.fullmatch(val) and val.lower() != "dev":
                        group_args.extend(("--group", val))
                    idx += 2
                else:
                    idx += 1
            if parts[-2:] == ["-e", "."]:
                is_package = True
            break
    return group_args, is_package


def _is_safe_uv_sync_retry_command(cmd: tuple[str, ...]) -> bool:
    """Accept ONLY exact byte-for-byte reconstructions of ``_uv_sync_retry_command``."""
    if len(cmd) == 3 and cmd[:2] == ("sh", "-c"):
        minor = _extract_python_minor(cmd)
        if minor is None:
            return False
        py_bin = f"python{minor}"
        if _PY_INTERPRETER_RE.fullmatch(py_bin) is None:
            return False
        extra_flags, locked = _extract_uv_sync_flags(cmd)
        if not locked:
            return False
        if not _is_safe_uv_sync_argv(
            ("uv", "sync", "--no-cache", "--python", py_bin, "--no-dev", *extra_flags)
        ):
            return False
        return cmd == _build_locked_uv_sync_retry(py_bin, extra_flags)

    if len(cmd) >= 10 and cmd[:2] == ("sh", "-c") and cmd[3] == "sh":
        base = cmd[4:]
        if not _is_safe_uv_sync_argv(base) or "--locked" in base:
            return False
        py_bin = base[4]
        extra_flags = list(base[6:])
        group_args, is_package = _extract_unlocked_retry_details(cmd[2])
        expected = _build_unlocked_uv_sync_retry(
            py_bin, extra_flags, group_args, is_package=is_package
        )
        return cmd == expected

    return False


def _looks_like_node_command(cmd: Sequence[str]) -> bool:
    return any(tok in ("npm", "pnpm", "yarn", "corepack") for tok in cmd)


def validate(tier: Tier) -> None:
    """Raise ``ValueError`` unless ``tier`` and every command it carries are safe."""
    if not isinstance(tier, Tier):
        raise ValueError("install_ladder_tier_invalid: expected Tier")
    if not isinstance(tier.id, TierId):
        raise ValueError(f"install_ladder_tier_invalid: unknown tier id {tier.id!r}")
    if not isinstance(tier.reset, tuple) or any(
        not isinstance(d, str) or d not in _ALLOWED_RESET_DIRS for d in tier.reset
    ):
        raise ValueError(f"install_ladder_reset_invalid: {tier.reset!r}")
    if not isinstance(tier.commands, tuple) or not tier.commands:
        raise ValueError("install_ladder_commands_empty")

    for cmd in tier.commands:
        if not isinstance(cmd, tuple) or not cmd:
            raise ValueError(f"install_ladder_command_invalid: {cmd!r}")
        if not all(isinstance(tok, str) and tok for tok in cmd):
            raise ValueError(f"install_ladder_token_unsafe: {cmd!r}")

        is_exact_uv_retry = (
            tier.id is TierId.PY_NEXT_VERSION and _is_safe_uv_sync_retry_command(cmd)
        )
        if not is_exact_uv_retry:
            for tok in cmd:
                if _SHELL_META_RE.search(tok):
                    raise ValueError(f"install_ladder_token_unsafe: {tok!r}")

        if _looks_like_node_command(cmd) or tier.id in _NODE_TIER_IDS:
            if not _node_has_script_guard(cmd):
                raise ValueError(f"install_ladder_node_scripts_unprotected: {cmd!r}")
            if cmd not in SAFE_ARGV:
                raise ValueError(f"install_ladder_node_argv_unlisted: {cmd!r}")
        elif tier.id in _PYTHON_TIER_IDS:
            if tier.id in (TierId.UV_PIP_PROJECT, TierId.POETRY_EXPORT) and (
                len(cmd) < 2 or cmd[0] not in ("uv", "uvx") or cmd[1] != "--no-config"
            ):
                raise ValueError(f"install_ladder_uv_no_config_required: {cmd!r}")
            if not is_exact_uv_retry and not _is_safe_python_command(cmd):
                raise ValueError(f"install_ladder_python_argv_unlisted: {cmd!r}")
        else:  # pragma: no cover - TierId is closed
            raise ValueError(f"install_ladder_tier_invalid: {tier.id!r}")


def _extract_python_minor(step: Sequence[str]) -> str | None:
    """Extract the selected Python minor (e.g. ``'3.12'``) from a tier-0 Python step."""
    tokens = list(step)
    if not tokens:
        return None
    if m := _PY_NATIVE_BIN_RE.fullmatch(tokens[0]):
        return m.group(1)
    for idx, tok in enumerate(tokens[:-1]):
        if tok == "--python":
            val = tokens[idx + 1]
            if m := _PYTHON_MINOR_RE.search(val):
                return m.group(1)
    # Handle _uv_sync_retry_command inline_first=True ("sh", "-c", script)
    if len(tokens) >= 3 and tokens[0] == "sh" and tokens[1] == "-c":
        script = tokens[2]
        if m := _INLINE_PYTHON_RE.search(script):
            val = m.group(1) or m.group(2) or m.group(3) or ""
            if minor_m := _PYTHON_MINOR_RE.search(val):
                return minor_m.group(1)
    return None


def _extract_python_minor_from_process(
    failed_step: Sequence[str], process: SourceProcess
) -> str:
    minor = _extract_python_minor(failed_step)
    if minor is not None:
        return minor
    for cmd in process.build_commands:
        minor = _extract_python_minor(cmd)
        if minor is not None:
            return minor
    return _NATIVE_PYTHONS[0]


def _extract_uv_sync_flags(step: Sequence[str]) -> tuple[list[str], bool]:
    """Return ``(extra_and_package_flags, locked)`` parsed from a tier-0 ``uv sync`` step."""
    tokens = list(step)
    raw_flags: list[str] = []
    locked = False

    # Direct uv sync OR sh -c <script> sh uv sync ...
    uv_idx: int | None = None
    for idx in range(len(tokens) - 1):
        if tokens[idx] == "uv" and tokens[idx + 1] == "sync":
            uv_idx = idx
            break

    if uv_idx is not None:
        idx = uv_idx + 2
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--python" and idx + 1 < len(tokens):
                idx += 2
            elif tok in ("--extra", "--package") and idx + 1 < len(tokens):
                val = tokens[idx + 1]
                if _PY_IDENT_RE.fullmatch(val):
                    raw_flags.extend((tok, val))
                idx += 2
            elif tok in ("--all-extras", "--all-packages"):
                raw_flags.append(tok)
                idx += 1
            elif tok == "--locked":
                locked = True
                idx += 1
            else:
                idx += 1
        return raw_flags, locked

    if len(tokens) >= 3 and tokens[0] == "sh" and tokens[1] == "-c":
        script = tokens[2]
        # Parse the exact `uv sync ...` command slice in order (before `2>&1;`).
        for line in script.splitlines():
            start = line.find("uv sync ")
            if start < 0:
                continue
            end = line.find(" 2>&1;", start)
            segment = line[start:end] if end > start else line[start:]
            try:
                parsed = shlex.split(segment)
            except ValueError:
                return [], False
            return _extract_uv_sync_flags(parsed)
    return raw_flags, locked


def _extract_extras_target(step: Sequence[str]) -> str:
    flags, _ = _extract_uv_sync_flags(step)
    extras: list[str] = []
    idx = 0
    while idx < len(flags):
        if flags[idx] == "--extra" and idx + 1 < len(flags):
            name = flags[idx + 1]
            if name not in extras and _PY_IDENT_RE.fullmatch(name):
                extras.append(name)
            idx += 2
        else:
            idx += 1
    if not extras:
        return "."
    candidate = f".[{','.join(extras)}]"
    return candidate if _is_safe_extras_target(candidate) else "."


def _is_uv_sync_step(step: Sequence[str]) -> bool:
    tokens = list(step)
    if len(tokens) >= 2 and tokens[0] == "uv" and tokens[1] == "sync":
        return True
    if (
        len(tokens) >= 6
        and tokens[:2] == ["sh", "-c"]
        and tokens[4:6] == ["uv", "sync"]
    ):
        return True
    if len(tokens) == 3 and tokens[:2] == ["sh", "-c"] and "uv sync " in tokens[2]:
        return True
    return False


def _is_python_venv_step(step: Sequence[str]) -> bool:
    tokens = tuple(step)
    if (
        len(tokens) == 4
        and _PY_INTERPRETER_RE.fullmatch(tokens[0])
        and tokens[1:] == ("-m", "venv", ".venv")
    ):
        return True
    if (
        len(tokens) == 5
        and tokens[:3] == ("uv", "venv", "--python")
        and tokens[4] == ".venv"
    ):
        return True
    if (
        len(tokens) == 6
        and tokens[:4] == ("uv", "--no-config", "venv", "--python")
        and tokens[5] == ".venv"
    ):
        return True
    if (
        len(tokens) == 6
        and tokens[:4] == ("uv", "venv", "--allow-existing", "--python")
        and tokens[5] == ".venv"
    ):
        return True
    if (
        len(tokens) == 7
        and tokens[:5] == ("uv", "--no-config", "venv", "--allow-existing", "--python")
        and tokens[6] == ".venv"
    ):
        return True
    return False


def _is_python_pip_install_step(step: Sequence[str]) -> bool:
    tokens = tuple(step)
    if tokens[:3] == ("uv", "pip", "install") or tokens[:4] == (
        "uv",
        "--no-config",
        "pip",
        "install",
    ):
        return True
    if tokens[:4] == (".venv/bin/python", "-m", "pip", "install"):
        return True
    return False


def _is_python_install_step(step: Sequence[str]) -> bool:
    return (
        _is_uv_sync_step(step)
        or _is_python_venv_step(step)
        or _is_python_pip_install_step(step)
    )


def _read_pyproject_doc(build_dir: Path) -> dict[str, Any]:
    path = build_dir / "pyproject.toml"
    try:
        if path.is_symlink():
            return {}
        resolved = path.resolve()
        if not resolved.is_relative_to(build_dir.resolve()) or not resolved.is_file():
            return {}
        raw = tomllib.loads(resolved.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_non_project_pyproject_dir(directory: Path) -> bool:
    """Return True when ``directory/pyproject.toml`` is a Poetry 1.x / PEP 517 manifest
    lacking a ``[project]`` table (and not a ``[tool.uv.workspace]`` root), which causes
    uv 0.13+ ``uv sync`` to exit 0 with an empty ``.venv``."""
    doc = _read_pyproject_doc(directory)
    if not doc:
        return False
    if isinstance(doc.get("project"), dict):
        return False
    tool = doc.get("tool")
    if isinstance(tool, dict):
        uv_cfg = tool.get("uv")
        if isinstance(uv_cfg, dict) and "workspace" in uv_cfg:
            return False
    has_poetry = isinstance(tool, dict) and isinstance(tool.get("poetry"), dict)
    has_build_system = isinstance(doc.get("build-system"), dict)
    return has_poetry or has_build_system


def _source_has_non_project_pyproject(source: Path) -> bool:
    """Return True when ``source`` (or a contained subdirectory) has a non-PEP-621 ``pyproject.toml``."""
    if not isinstance(source, Path) or not source.is_dir():
        return False
    resolved_source = source.resolve()
    if _is_non_project_pyproject_dir(resolved_source):
        return True

    def _walk(directory: Path, depth: int) -> bool:
        if depth > _MAX_SCAN_DEPTH:
            return False
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return False
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.name in _SKIP_SCAN_DIRS:
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(resolved_source):
                continue
            if _is_non_project_pyproject_dir(resolved):
                return True
            if _walk(resolved, depth + 1):
                return True
        return False

    return _walk(resolved_source, 1)


def _has_contained_file(build_dir: Path, filename: str) -> bool:
    path = build_dir / filename
    try:
        if path.is_symlink():
            return False
        resolved = path.resolve()
        return resolved.is_relative_to(build_dir.resolve()) and resolved.is_file()
    except OSError:
        return False


def _has_contained_path(build_dir: Path, *parts: str, is_dir: bool) -> bool:
    path = build_dir.joinpath(*parts)
    try:
        if path.is_symlink():
            return False
        resolved = path.resolve()
        if not resolved.is_relative_to(build_dir.resolve()):
            return False
        return resolved.is_dir() if is_dir else resolved.is_file()
    except OSError:
        return False


def _poetry_root_is_installable_package(build_dir: Path) -> bool:
    """Return True when a Poetry root project can be built/installed as a package (``--no-deps .``).

    Returns False for ``package-mode = false`` or flat Poetry "app" repos whose root has no
    declared ``packages`` and no matching ``<name>/``, ``<name>.py``, ``src/<name>/``, or
    ``src/<name>.py``.
    """
    doc = _read_pyproject_doc(build_dir)
    tool = doc.get("tool")
    poetry_cfg = tool.get("poetry") if isinstance(tool, dict) else None
    if not isinstance(poetry_cfg, dict):
        return False
    if poetry_cfg.get("package-mode") is False:
        return False
    packages = poetry_cfg.get("packages")
    if isinstance(packages, list) and bool(packages):
        return True
    raw_name = poetry_cfg.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return False
    normalized = re.sub(r"[-.\s]+", "_", raw_name.strip()).lower()
    if not _PY_IDENT_RE.fullmatch(normalized):
        return False
    return (
        _has_contained_path(build_dir, normalized, is_dir=True)
        or _has_contained_path(build_dir, f"{normalized}.py", is_dir=False)
        or _has_contained_path(build_dir, "src", normalized, is_dir=True)
        or _has_contained_path(build_dir, "src", f"{normalized}.py", is_dir=False)
    )


def _allowed_next_pythons(build_dir: Path, current_minor: str) -> list[str]:
    """Return remaining ``_NATIVE_PYTHONS`` minors permitted by ``requires-python``."""
    doc = _read_pyproject_doc(build_dir)
    project_table = doc.get("project")
    requires = (
        str(project_table.get("requires-python") or "").strip()
        if isinstance(project_table, dict)
        else ""
    )
    try:
        specifier = SpecifierSet(requires)
    except InvalidSpecifier:
        specifier = SpecifierSet("")
    _, supported = _uv_environment_filter(doc)
    return [
        minor
        for minor in _NATIVE_PYTHONS
        if minor != current_minor
        and _minor_in_specifier(minor, specifier)
        and supported(minor)
    ]


def _swap_python_in_step(step: Sequence[str], target_py: str) -> tuple[str, ...] | None:
    """Swap ``<py>`` in a single tier-0 Python step to ``target_py`` (e.g. ``python3.13``)."""
    tokens = tuple(step)
    if _is_uv_sync_step(tokens):
        extra_flags, locked = _extract_uv_sync_flags(tokens)
        if len(tokens) == 3 and tokens[:2] == ("sh", "-c") and locked:
            return _build_locked_uv_sync_retry(target_py, extra_flags)
        if (
            len(tokens) >= 10
            and tokens[:2] == ("sh", "-c")
            and tokens[3] == "sh"
            and tokens[4:6] == ("uv", "sync")
        ):
            group_args, is_package = _extract_unlocked_retry_details(tokens[2])
            return _build_unlocked_uv_sync_retry(
                target_py, extra_flags, group_args, is_package=is_package
            )
        cmd: list[str] = [
            "uv",
            "--no-config",
            "sync",
            "--no-cache",
            "--python",
            target_py,
            "--no-dev",
        ]
        cmd.extend(extra_flags)
        if locked:
            cmd.append("--locked")
        return tuple(cmd)
    if (
        len(tokens) == 4
        and _PY_INTERPRETER_RE.fullmatch(tokens[0])
        and tokens[1:] == ("-m", "venv", ".venv")
    ):
        return (target_py, "-m", "venv", ".venv")
    if (
        len(tokens) == 5
        and tokens[:3] == ("uv", "venv", "--python")
        and tokens[4] == ".venv"
    ):
        return ("uv", "--no-config", "venv", "--python", target_py, ".venv")
    if (
        len(tokens) == 6
        and tokens[:4] == ("uv", "--no-config", "venv", "--python")
        and tokens[5] == ".venv"
    ):
        return ("uv", "--no-config", "venv", "--python", target_py, ".venv")
    if (
        len(tokens) == 6
        and tokens[:4] == ("uv", "venv", "--allow-existing", "--python")
        and tokens[5] == ".venv"
    ):
        return (
            "uv",
            "--no-config",
            "venv",
            "--allow-existing",
            "--python",
            target_py,
            ".venv",
        )
    if (
        len(tokens) == 7
        and tokens[:5] == ("uv", "--no-config", "venv", "--allow-existing", "--python")
        and tokens[6] == ".venv"
    ):
        return (
            "uv",
            "--no-config",
            "venv",
            "--allow-existing",
            "--python",
            target_py,
            ".venv",
        )
    if _is_python_pip_install_step(tokens):
        if tokens[:3] == ("uv", "pip", "install"):
            return ("uv", "--no-config", *tokens[1:])
        return tokens
    return None


def _preceding_venv_index(
    build_commands: Sequence[Sequence[str]], failed_idx: int
) -> int | None:
    for idx in range(failed_idx - 1, -1, -1):
        if _is_python_venv_step(build_commands[idx]):
            return idx
    return None


def _py_next_version_commands(
    failed_step: Sequence[str], process: SourceProcess, target_py: str
) -> tuple[tuple[str, ...], ...] | None:
    """Build the command sequence for ``PY_NEXT_VERSION`` using ``target_py``."""
    if _is_uv_sync_step(failed_step):
        swapped = _swap_python_in_step(failed_step, target_py)
        return (swapped,) if swapped is not None else None

    if _is_python_venv_step(failed_step):
        swapped = _swap_python_in_step(failed_step, target_py)
        return (swapped,) if swapped is not None else None

    if _is_python_pip_install_step(failed_step):
        # Resetting .venv requires recreating .venv with target_py and replaying every
        # build step from the venv creation step through the failed install step.
        existing = [list(cmd) for cmd in process.build_commands]
        failed_list = list(failed_step)
        try:
            failed_idx = existing.index(failed_list)
        except ValueError:
            failed_idx = -1

        if failed_idx >= 0:
            venv_idx = _preceding_venv_index(existing, failed_idx)
            if venv_idx is not None:
                replayed: list[tuple[str, ...]] = []
                for step_cmd in existing[venv_idx : failed_idx + 1]:
                    swapped = _swap_python_in_step(step_cmd, target_py)
                    if swapped is None:
                        return None
                    replayed.append(swapped)
                return tuple(replayed)

        install_step = _swap_python_in_step(failed_step, target_py)
        if install_step is None:
            return None
        return (
            (
                "uv",
                "--no-config",
                "venv",
                "--allow-existing",
                "--python",
                target_py,
                ".venv",
            ),
            install_step,
        )

    return None


def _uv_pip_project_commands(
    py_bin: str, extras_target: str
) -> tuple[tuple[str, ...], ...]:
    return (
        ("uv", "--no-config", "venv", "--allow-existing", "--python", py_bin, ".venv"),
        (
            "uv",
            "--no-config",
            "pip",
            "install",
            "--no-cache",
            "--python",
            ".venv/bin/python",
            extras_target,
        ),
    )


def _poetry_export_commands(
    py_bin: str, *, install_root: bool = True
) -> tuple[tuple[str, ...], ...]:
    commands: list[tuple[str, ...]] = [
        ("uv", "--no-config", "venv", "--allow-existing", "--python", py_bin, ".venv"),
        (
            "uvx",
            "--no-config",
            "--from",
            POETRY_VERSION,
            "--with",
            POETRY_EXPORT_PLUGIN,
            "poetry",
            "export",
            "--only",
            "main",
            "--without-hashes",
            "-f",
            "requirements.txt",
            "-o",
            POETRY_EXPORT_OUTPUT,
        ),
        (
            "uv",
            "--no-config",
            "pip",
            "install",
            "--no-cache",
            "--python",
            ".venv/bin/python",
            "-r",
            POETRY_EXPORT_OUTPUT,
        ),
    ]
    if install_root:
        commands.append(
            (
                "uv",
                "--no-config",
                "pip",
                "install",
                "--no-cache",
                "--no-deps",
                "--python",
                ".venv/bin/python",
                ".",
            )
        )
    return tuple(commands)


def _resolve_node_lockfile_override(
    build_overrides: Mapping[str, Any] | None,
) -> str | None:
    if isinstance(build_overrides, Mapping):
        raw = build_overrides.get("node_lockfile")
        if isinstance(raw, str) and raw in NODE_LOCKFILE_OPTIONS:
            return raw
    policy = active_input_policy()
    if policy is not None:
        return policy.node_lockfile_override()
    return None


def tiers_for(
    failed_step: Sequence[str],
    evidence: str,
    build_dir: Path,
    process: SourceProcess,
    *,
    build_overrides: Mapping[str, Any] | None = None,
) -> list[Tier]:
    """Return ordered, validated fallback tiers matching ``(failed_step, evidence)``."""
    step_tuple = tuple(failed_step)
    if not step_tuple or not evidence:
        return []

    tiers: list[Tier] = []
    node_lockfile = _resolve_node_lockfile_override(build_overrides)

    # Node tiers (single-token swaps preserving corepack/env prefixes byte-for-byte)
    if node_lockfile != "use_committed":
        for tier_id, swap in _NODE_SWAPS_BY_TIER.items():
            if tier_id is TierId.NPM_UNLOCKED and node_lockfile == "ignore_and_resolve":
                continue
            pattern = TRIGGERS[tier_id]
            if not pattern.search(evidence):
                continue
            swapped = swap(step_tuple)
            if swapped is None:
                continue
            tier = Tier(id=tier_id, reset=("node_modules",), commands=(swapped,))
            validate(tier)
            tiers.append(tier)

    # Python tiers
    if _is_python_install_step(step_tuple):
        current_minor = _extract_python_minor_from_process(step_tuple, process)
        py_bin = f"python{current_minor}"

        if _is_uv_sync_step(step_tuple) and TRIGGERS[TierId.UV_PIP_PROJECT].search(
            evidence
        ):
            extras_target = _extract_extras_target(step_tuple)
            uv_pip_tier = Tier(
                id=TierId.UV_PIP_PROJECT,
                reset=(".venv",),
                commands=_uv_pip_project_commands(py_bin, extras_target),
            )
            validate(uv_pip_tier)
            tiers.append(uv_pip_tier)

            # POETRY_EXPORT is offered only after UV_PIP_PROJECT when poetry.lock exists.
            if _has_contained_file(build_dir, "poetry.lock"):
                poetry_tier = Tier(
                    id=TierId.POETRY_EXPORT,
                    reset=(".venv",),
                    commands=_poetry_export_commands(
                        py_bin,
                        install_root=_poetry_root_is_installable_package(build_dir),
                    ),
                )
                validate(poetry_tier)
                tiers.append(poetry_tier)

        if TRIGGERS[TierId.PY_NEXT_VERSION].search(evidence):
            for next_minor in _allowed_next_pythons(build_dir, current_minor):
                next_py = f"python{next_minor}"
                cmds = _py_next_version_commands(step_tuple, process, next_py)
                if cmds is None:
                    continue
                candidate = Tier(
                    id=TierId.PY_NEXT_VERSION,
                    reset=(".venv",),
                    commands=cmds,
                )
                try:
                    validate(candidate)
                except ValueError:
                    continue
                tiers.append(candidate)

    return tiers


class Ladder:
    """Budgeted iterator over safe fallback tiers for a validation build."""

    def __init__(
        self,
        *,
        record: Callable[[str, Tier, Sequence[str]], None],
        budget_s: float = BUDGET_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        build_overrides: Mapping[str, Any] | None = None,
    ) -> None:
        self._record = record
        self._budget_s = float(budget_s)
        self._clock = clock
        self._build_overrides = (
            dict(build_overrides) if isinstance(build_overrides, Mapping) else None
        )
        self._started: dict[str, float] = {}

    def record(self, process_name: str, tier: Tier, failed_step: Sequence[str]) -> None:
        validate(tier)
        self._record(process_name, tier, tuple(failed_step))

    def remaining_seconds(self, process_name: str) -> float:
        if self._budget_s <= 0:
            return 0.0
        started = self._started.get(process_name)
        if started is None:
            return self._budget_s
        return max(0.0, self._budget_s - (self._clock() - started))

    def silent_empty_venv_evidence(
        self, step: Sequence[str], build_dir: Path
    ) -> str | None:
        """Detect uv 0.13+ ``uv sync`` exiting 0 with an empty ``.venv`` on a Poetry 1.x /
        non-PEP-621 ``pyproject.toml`` and return synthetic trigger evidence for the ladder."""
        if not _is_uv_sync_step(step):
            return None
        if not _is_non_project_pyproject_dir(build_dir):
            return None
        return "No `project` table found"

    def next(
        self,
        process: SourceProcess,
        failed_step: Sequence[str],
        evidence: str,
        build_dir: Path,
    ) -> Iterator[Tier]:
        if self._budget_s <= 0:
            return
        started = self._started.setdefault(process.name, self._clock())
        candidates = tiers_for(
            failed_step,
            evidence,
            build_dir,
            process,
            build_overrides=self._build_overrides,
        )
        for tier in candidates:
            if self._clock() - started >= self._budget_s:
                return
            validate(tier)
            yield tier


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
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


def _is_armed(kit_root: Path) -> bool:
    armed_path = kit_root / ARMED
    if not armed_path.is_file():
        return False
    try:
        raw = json.loads(armed_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and raw.get("armed") is True


def _context_job_metadata(context: SpawnContext) -> Mapping[str, Any]:
    meta = getattr(context, "job_metadata", None)
    if isinstance(meta, Mapping) and meta:
        return meta
    work_dir = getattr(context, "work_directory", None)
    if isinstance(work_dir, Path):
        job_json = work_dir / "job.json"
        if job_json.is_file():
            try:
                raw = json.loads(job_json.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            if isinstance(raw, dict) and isinstance(raw.get("metadata"), Mapping):
                return raw["metadata"]
    return {}


def _build_overrides_from_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    job_stub = SimpleNamespace(metadata=metadata)
    policy_override = InputPolicy.from_job(job_stub).node_lockfile_override()
    if policy_override is not None:
        overrides["node_lockfile"] = policy_override
        return overrides
    raw_overrides = metadata.get("build_overrides")
    if (
        isinstance(raw_overrides, Mapping)
        and raw_overrides.get("node_lockfile") == "use_committed"
    ):
        # Respect explicit use_committed restriction fail-closed even without input_requests v1.
        overrides["node_lockfile"] = "use_committed"
    return overrides


def _tier_python_bin(tier: Tier) -> str | None:
    for cmd in tier.commands:
        minor = _extract_python_minor(cmd)
        if minor is not None:
            return f"python{minor}"
    return None


def _is_promoted_python_step(step: Sequence[str]) -> bool:
    """Return True iff ``step`` is a ladder-synthesized Python command (carries ``--no-config``)."""
    return len(step) >= 2 and step[0] in ("uv", "uvx") and step[1] == "--no-config"


def _make_recorder(
    kit_root: Path,
    *,
    build_overrides: Mapping[str, Any] | None = None,
) -> Callable[[str, Tier, Sequence[str]], None]:
    tiers_path = kit_root / TIERS
    used_path = kit_root / USED_MARKER
    node_lockfile = (
        build_overrides.get("node_lockfile")
        if isinstance(build_overrides, Mapping)
        else None
    )

    def _touch_used_marker() -> None:
        used_path.parent.mkdir(parents=True, exist_ok=True)
        used_path.write_text("1\n", encoding="utf-8")

    def _record(process_name: str, tier: Tier, failed_step: Sequence[str]) -> None:
        _touch_used_marker()
        existing: dict[str, Any] = {}
        if tiers_path.is_file():
            try:
                raw = json.loads(tiers_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = dict(raw)
            except (OSError, ValueError):
                existing = {}
        recorded_failed = [str(tok) for tok in failed_step]
        prev = existing.get(process_name)
        if isinstance(prev, dict):
            # Chaining a Python tier on top of an already-promoted Python ladder step
            # is not supported: preserve existing tiers so validate_and_repair fails
            # closed via USED_MARKER instead of oscillating across stale entries.
            if _is_promoted_python_step(recorded_failed):
                logger.warning(
                    "install_ladder: refusing chained Python tier %s on promoted step for %r",
                    tier.id.value,
                    process_name,
                )
                return

            prev_tier_raw = prev.get("tier")
            prev_failed = prev.get("failed_step")
            prev_tier_id: TierId | None = None
            if isinstance(prev_tier_raw, str):
                try:
                    prev_tier_id = TierId(prev_tier_raw)
                except ValueError:
                    prev_tier_id = None
            prev_swap = (
                _NODE_SWAPS_BY_TIER.get(prev_tier_id)
                if prev_tier_id is not None
                else None
            )
            # Keep the original tier-0 failed_step ONLY when recorded_failed is the
            # exact output of prev's Node swap AND tier-0 was not already unlocked via
            # ALK-2's ignore_and_resolve override.
            is_node_continuation = (
                prev_swap is not None
                and not (
                    prev_tier_id is TierId.NPM_UNLOCKED
                    and node_lockfile == "ignore_and_resolve"
                )
                and isinstance(prev_failed, list)
                and bool(prev_failed)
                and all(isinstance(tok, str) and tok for tok in prev_failed)
                and prev_swap(tuple(prev_failed)) == tuple(recorded_failed)
                and tier.id in _NODE_SWAPS_BY_TIER
                and _NODE_SWAPS_BY_TIER[tier.id](tuple(prev_failed)) is not None
            )
            if is_node_continuation:
                recorded_failed = list(prev_failed)

        entry: dict[str, Any] = {
            "tier": tier.id.value,
            "failed_step": recorded_failed,
        }
        if tier.id is TierId.PY_NEXT_VERSION:
            py_bin = _tier_python_bin(tier)
            if py_bin is not None:
                entry["python"] = py_bin
        elif tier.id is TierId.POETRY_EXPORT:
            entry["install_root"] = any(
                bool(cmd) and cmd[-1] == "." for cmd in tier.commands
            )
        existing[process_name] = entry
        _atomic_write_json(tiers_path, existing)

    return _record


def for_context(context: SpawnContext) -> Ladder | None:
    """Return a ``Ladder`` only during isolated validation when armed and feature-enabled."""
    if not getattr(context, "runtime_validation", False):
        return None
    kit_root = getattr(context, "kit_root", None)
    if not isinstance(kit_root, Path) or not _is_armed(kit_root):
        return None
    if isolation_mode() is not IsolationMode.PER_USER:
        return None
    metadata = _context_job_metadata(context)
    job_stub = SimpleNamespace(metadata=metadata) if metadata else None
    if not features.enabled("install_ladder", job_stub):
        return None
    overrides = _build_overrides_from_metadata(metadata)
    return Ladder(
        record=_make_recorder(kit_root, build_overrides=overrides or None),
        budget_s=BUDGET_SECONDS,
        build_overrides=overrides or None,
    )


def _derive_promoted_tier(
    tier_id: TierId,
    failed_step: Sequence[str],
    process: SourceProcess,
    *,
    python_override: Any = None,
    install_root: Any = True,
) -> Tier:
    step_tuple = tuple(failed_step)
    if tier_id in _NODE_SWAPS_BY_TIER:
        swapped = _NODE_SWAPS_BY_TIER[tier_id](step_tuple)
        if swapped is None:
            raise BundleAuthorError(
                f"install_tier_invalid: tier {tier_id.value!r} does not apply to {list(step_tuple)!r}"
            )
        tier = Tier(id=tier_id, reset=("node_modules",), commands=(swapped,))
        try:
            validate(tier)
        except ValueError as exc:
            raise BundleAuthorError(f"install_tier_invalid: {exc}") from exc
        return tier

    if tier_id is TierId.UV_PIP_PROJECT:
        if not _is_uv_sync_step(step_tuple):
            raise BundleAuthorError(
                f"install_tier_invalid: tier {tier_id.value!r} requires a uv sync step"
            )
        current_minor = _extract_python_minor_from_process(step_tuple, process)
        extras_target = _extract_extras_target(step_tuple)
        tier = Tier(
            id=tier_id,
            reset=(".venv",),
            commands=_uv_pip_project_commands(f"python{current_minor}", extras_target),
        )
        try:
            validate(tier)
        except ValueError as exc:
            raise BundleAuthorError(f"install_tier_invalid: {exc}") from exc
        return tier

    if tier_id is TierId.POETRY_EXPORT:
        if not _is_uv_sync_step(step_tuple):
            raise BundleAuthorError(
                f"install_tier_invalid: tier {tier_id.value!r} requires a uv sync step"
            )
        if not isinstance(install_root, bool):
            raise BundleAuthorError(
                f"install_tier_invalid: install_root must be a boolean, got {install_root!r}"
            )
        current_minor = _extract_python_minor_from_process(step_tuple, process)
        tier = Tier(
            id=tier_id,
            reset=(".venv",),
            commands=_poetry_export_commands(
                f"python{current_minor}", install_root=install_root
            ),
        )
        try:
            validate(tier)
        except ValueError as exc:
            raise BundleAuthorError(f"install_tier_invalid: {exc}") from exc
        return tier

    if tier_id is TierId.PY_NEXT_VERSION:
        if not _is_python_install_step(step_tuple):
            raise BundleAuthorError(
                f"install_tier_invalid: tier {tier_id.value!r} requires a Python install step"
            )
        current_minor = _extract_python_minor_from_process(step_tuple, process)
        if python_override is not None:
            if (
                not isinstance(python_override, str)
                or _PY_NATIVE_BIN_RE.fullmatch(python_override) is None
            ):
                raise BundleAuthorError(
                    f"install_tier_invalid: invalid python interpreter {python_override!r}"
                )
            target_py = python_override
        else:
            next_minor = next(
                (minor for minor in _NATIVE_PYTHONS if minor != current_minor), None
            )
            if next_minor is None:
                raise BundleAuthorError(
                    "install_tier_invalid: no alternate native Python available"
                )
            target_py = f"python{next_minor}"
        cmds = _py_next_version_commands(step_tuple, process, target_py)
        if cmds is None:
            raise BundleAuthorError(
                f"install_tier_invalid: cannot derive {tier_id.value!r} for {list(step_tuple)!r}"
            )
        tier = Tier(id=tier_id, reset=(".venv",), commands=cmds)
        try:
            validate(tier)
        except ValueError as exc:
            raise BundleAuthorError(f"install_tier_invalid: {exc}") from exc
        return tier

    raise BundleAuthorError(f"install_tier_invalid: unknown tier {tier_id!r}")


def promote(plan: EnvironmentPlanV2, authoring: Path) -> EnvironmentPlanV2:
    """Seal recorded winning install tiers into ``plan`` when ``install-tiers.json`` exists."""
    tiers_path = authoring / "generic-harness" / TIERS
    if not tiers_path.is_file():
        return plan
    try:
        raw = json.loads(tiers_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BundleAuthorError(
            f"install_tier_invalid: could not read {TIERS}: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise BundleAuthorError(
            f"install_tier_invalid: {TIERS} must contain a JSON object"
        )
    if not raw:
        return plan

    source_processes: dict[str, SourceProcess] = {
        proc.name: proc for proc in plan.processes if isinstance(proc, SourceProcess)
    }

    replacements: dict[str, list[list[str]]] = {}
    for proc_name, entry in raw.items():
        if not isinstance(proc_name, str) or not proc_name:
            raise BundleAuthorError(
                f"install_tier_invalid: invalid source process name {proc_name!r}"
            )
        if not isinstance(entry, dict):
            raise BundleAuthorError(
                f"install_tier_invalid: entry for {proc_name!r} must be an object"
            )
        raw_tier = entry.get("tier")
        if not isinstance(raw_tier, str):
            raise BundleAuthorError(
                f"install_tier_invalid: missing tier for {proc_name!r}"
            )
        try:
            tier_id = TierId(raw_tier)
        except ValueError as exc:
            raise BundleAuthorError(
                f"install_tier_invalid: unknown tier {raw_tier!r} for {proc_name!r}"
            ) from exc
        raw_failed = entry.get("failed_step")
        if (
            not isinstance(raw_failed, list)
            or not raw_failed
            or not all(isinstance(tok, str) and tok for tok in raw_failed)
        ):
            raise BundleAuthorError(
                f"install_tier_invalid: invalid failed_step for {proc_name!r}"
            )
        python_override = entry.get("python")
        if python_override is not None and (
            not isinstance(python_override, str)
            or _PY_NATIVE_BIN_RE.fullmatch(python_override) is None
        ):
            raise BundleAuthorError(
                f"install_tier_invalid: invalid python interpreter {python_override!r}"
            )
        install_root = entry.get("install_root", True)
        if not isinstance(install_root, bool):
            raise BundleAuthorError(
                f"install_tier_invalid: install_root must be a boolean, got {install_root!r}"
            )

        process = source_processes.get(proc_name)
        if process is None:
            logger.warning(
                "install_ladder: skipping stale tier entry for absent source process %r",
                proc_name,
            )
            continue
        existing_cmds = [list(cmd) for cmd in process.build_commands]
        try:
            match_idx = existing_cmds.index(raw_failed)
        except ValueError:
            logger.warning(
                "install_ladder: skipping stale tier entry for %r; recorded failed_step no longer matches tier-0 plan",
                proc_name,
            )
            continue

        tier = _derive_promoted_tier(
            tier_id,
            raw_failed,
            process,
            python_override=python_override,
            install_root=install_root,
        )
        start_idx = match_idx
        if tier_id is TierId.PY_NEXT_VERSION and _is_python_pip_install_step(
            raw_failed
        ):
            venv_idx = _preceding_venv_index(existing_cmds, match_idx)
            if venv_idx is not None:
                start_idx = venv_idx

        new_cmds = [
            *existing_cmds[:start_idx],
            *(list(cmd) for cmd in tier.commands),
            *existing_cmds[match_idx + 1 :],
        ]
        replacements[proc_name] = new_cmds

    if not replacements:
        return plan

    updated_processes = tuple(
        proc.model_copy(update={"build_commands": replacements[proc.name]})
        if isinstance(proc, SourceProcess) and proc.name in replacements
        else proc
        for proc in plan.processes
    )
    return replace(plan, processes=updated_processes)


class InstallLadderAdapter:
    """kit_adapt.Adapter that arms the install ladder on recognised build failures."""

    name = "install_ladder"
    feature = "install_ladder"
    requires_isolation = True

    def applies(self, ctx: AdaptContext) -> bool:
        kit_root = ctx.authoring / "generic-harness"
        if _is_armed(kit_root):
            return False
        exc_text = str(ctx.exc)
        if _BUILD_TIMEOUT_RE.search(exc_text):
            return False
        evidence = getattr(ctx.exc, "process_evidence", "") or ""
        target_evidence = getattr(ctx.exc, "target_process_evidence", "") or ""
        combined = f"{exc_text}\n{evidence}\n{target_evidence}"
        if any(marker in combined.lower() for marker in _TRANSIENT_NETWORK_MARKERS):
            return False
        if _BUILD_FAILED_RE.search(exc_text):
            if not evidence:
                return False
            return any(pattern.search(evidence) for pattern in TRIGGERS.values())
        if "runtime_unsupported" in exc_text:
            return False
        if (
            _IMPORT_ERROR_RE.search(combined)
            and (
                _SPAWN_FAILURE_RE.search(exc_text)
                or getattr(ctx.exc, "phase", None) == "runtime"
            )
            and _source_has_non_project_pyproject(ctx.source)
        ):
            return True
        return False

    async def __call__(self, ctx: AdaptContext) -> Adapted | None:
        from .kit_adapt import Adapted

        kit_root = ctx.authoring / "generic-harness"
        _atomic_write_json(kit_root / ARMED, {"armed": True})
        return Adapted(self.name)


__all__ = [
    "ARMED",
    "BUDGET_SECONDS",
    "POETRY_EXPORT_PLUGIN",
    "POETRY_VERSION",
    "SAFE_ARGV",
    "TIERS",
    "TRIGGERS",
    "USED_MARKER",
    "InstallLadderAdapter",
    "Ladder",
    "Tier",
    "TierId",
    "for_context",
    "promote",
    "tiers_for",
    "validate",
]
