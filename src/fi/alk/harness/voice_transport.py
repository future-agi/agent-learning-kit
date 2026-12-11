"""Static detection of unsupported non-LiveKit voice transports for auto-connector voice builds.

Hosted repository voice builds route ``connector=auto`` + ``modality=voice`` through LiveKit
Agents.  When a submitted voice repository clearly uses a different voice transport (for example
Pipecat SmallWebRTC/Daily/WebSocket/LiveKitTransport, Daily, Vocode, Bolna, or OpenAI Realtime)
and does not declare a LiveKit Agents worker (``livekit.agents`` in Python or ``@livekit/agents``
in ``package.json``), refusing early avoids spending build/repair time running
``livekit.agents download-files`` against a non-LiveKit codebase.

Walks the scoped agent folder once, reusing ``framework_detection``'s directory/side-folder skip
rules and ``tokenize`` import reader, plus ``source_folder.agent_folder`` for safe path scoping.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .backends.files import secret_text
from .contract import AgentContract
from .diagnostics import UnsupportedTargetRefusal
from .framework_detection import (
    _MAX_FILES,
    _MAX_FOLDER_BYTES,
    _MAX_TOTAL_BYTES,
    _directories_to_enter,
    _FileScan,
    _folder_bytes,
    _has_long_line,
    _is_side_file,
    _is_side_part,
    _OverBudget,
    _own_modules,
    _read_file,
    _scan_file,
    _Work,
)
from .source_folder import SubfolderNotFound, agent_folder, is_within

UNSUPPORTED_VOICE_TRANSPORT_CODE = "unsupported_voice_transport"

_MAX_EVIDENCE_PATHS = 16
_MAX_PACKAGE_JSON_BYTES = 256 * 1024
_PACKAGE_DEP_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies")

_VOICE_GUIDANCE = (
    "Hosted repository voice builds currently require a LiveKit Agents worker "
    "(livekit.agents or @livekit/agents). If this repository is a LiveKit Agents worker, "
    "set connector=livekit to bypass auto-detection; otherwise submit an external voice "
    "agent with connector=vapi or connector=retell."
)

_CATEGORY_LABELS: tuple[tuple[str, str], ...] = (
    ("pipecat_smallwebrtc", "Pipecat SmallWebRTC voice transport"),
    (
        "pipecat_livekit",
        (
            "Pipecat LiveKitTransport (joins rooms directly by token rather than "
            "registering as a LiveKit Agents worker)"
        ),
    ),
    ("pipecat_daily", "Pipecat Daily voice transport"),
    ("pipecat_websocket", "Pipecat WebSocket voice transport"),
    ("pipecat", "Pipecat voice pipeline without a LiveKit Agents worker entrypoint"),
    ("daily", "Daily voice transport"),
    ("vocode", "Vocode voice transport"),
    ("bolna", "Bolna voice transport"),
    ("openai_realtime", "OpenAI Realtime WebRTC/WebSocket voice transport"),
)

_PIPECAT_SMALLWEBRTC_SYMBOLS = frozenset(
    {"SmallWebRTCTransport", "SmallWebRTCRequestHandler"}
)
_PIPECAT_LIVEKIT_SYMBOLS = frozenset({"LiveKitTransport"})
_PIPECAT_DAILY_SYMBOLS = frozenset({"DailyTransport"})
_PIPECAT_WEBSOCKET_SYMBOLS = frozenset(
    {"FastAPIWebsocketTransport", "WebsocketServerTransport"}
)


class _VoiceTransportFileScan(_FileScan):
    """Reuses ``framework_detection._FileScan`` while recording exact dotted import tuples."""

    def __init__(self, shadowed: frozenset[str], work: _Work) -> None:
        super().__init__(shadowed, frozenset(), work)
        self.imported_tuples: list[tuple[str, ...]] = []

    def _note(
        self,
        imported: list[str],
        alias: str | None,
        target: tuple[str, ...] | None,
        line: int,
    ) -> None:
        super()._note(imported, alias, target, line)
        if imported and imported[0] not in self._shadowed:
            self.imported_tuples.append(tuple(imported))


def _classify_python_import(imported: tuple[str, ...]) -> tuple[str, ...]:
    """Return the unsupported voice transport category keys matched by one qualified Python import."""
    top = imported[0]
    if top == "pipecat":
        rest = imported[1:]
        categories: list[str] = ["pipecat"]
        if imported[:3] == ("pipecat", "transports", "smallwebrtc") or any(
            part in _PIPECAT_SMALLWEBRTC_SYMBOLS for part in rest
        ):
            categories.append("pipecat_smallwebrtc")
        if (
            imported[:4] == ("pipecat", "transports", "services", "livekit")
            or imported[:3] == ("pipecat", "transports", "livekit")
            or any(part in _PIPECAT_LIVEKIT_SYMBOLS for part in rest)
        ):
            categories.append("pipecat_livekit")
        if (
            imported[:4] == ("pipecat", "transports", "services", "daily")
            or imported[:3] == ("pipecat", "transports", "daily")
            or any(part in _PIPECAT_DAILY_SYMBOLS for part in rest)
        ):
            categories.append("pipecat_daily")
        if (
            imported[:4] == ("pipecat", "transports", "network", "fastapi_websocket")
            or imported[:3] == ("pipecat", "transports", "websocket")
            or any(part in _PIPECAT_WEBSOCKET_SYMBOLS for part in rest)
        ):
            categories.append("pipecat_websocket")
        return tuple(categories)
    if top == "daily":
        return ("daily",)
    if top == "vocode":
        return ("vocode",)
    if top == "bolna":
        return ("bolna",)
    if imported[:2] == ("agents", "realtime"):
        return ("openai_realtime_py",)
    return ()


def _extract_contract_voice_scope(
    contract: AgentContract | Mapping[str, Any] | None,
) -> tuple[str, str | None, str | None] | None:
    if isinstance(AgentContract, type) and isinstance(contract, AgentContract):
        modality = (contract.modality or "").strip().lower()
        runtime_workdir = (
            contract.runtime.workdir if contract.runtime is not None else None
        )
        runtime_subfolder = (
            contract.runtime.source_subfolder if contract.runtime is not None else None
        )
        return modality, runtime_subfolder, runtime_workdir
    if isinstance(contract, Mapping):
        modality = str(contract.get("modality") or "").strip().lower()
        raw_rt = contract.get("runtime")
        runtime_workdir = (
            str(raw_rt.get("workdir") or "") if isinstance(raw_rt, Mapping) else None
        )
        runtime_subfolder = (
            str(raw_rt.get("source_subfolder") or "")
            if isinstance(raw_rt, Mapping)
            else None
        )
        return modality, runtime_subfolder, runtime_workdir
    return None


def _resolve_agent_root(
    root: Path,
    *,
    agent_root: Path | None,
    subfolder: str | None,
    runtime_subfolder: str | None,
    runtime_workdir: str | None,
) -> Path | None:
    """Resolve the agent's scan directory inside ``root`` using ``source_folder.agent_folder``."""
    if agent_root is not None:
        try:
            resolved = agent_root.resolve()
        except OSError:
            return None
        if not is_within(resolved, root) or not resolved.is_dir():
            return None
        if resolved != root:
            return resolved

    for named in (subfolder, runtime_subfolder):
        cleaned = (named or "").strip()
        if not cleaned or cleaned == ".":
            continue
        try:
            return agent_folder(root, cleaned)
        except SubfolderNotFound:
            return None

    workdir = (runtime_workdir or "").strip()
    if workdir and workdir != ".":
        workdir = workdir.removeprefix("./").rstrip("/")
        if workdir and workdir != ".":
            try:
                return agent_folder(root, workdir)
            except SubfolderNotFound:
                return None

    return root


def _read_package_json_deps(path: str) -> set[str] | None:
    try:
        raw = _read_file(path, _MAX_PACKAGE_JSON_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _MAX_PACKAGE_JSON_BYTES:
        return None
    try:
        pkg = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(pkg, dict):
        return None
    deps: set[str] = set()
    for section in _PACKAGE_DEP_SECTIONS:
        sec = pkg.get(section)
        if isinstance(sec, dict):
            deps.update(str(k) for k in sec)
    return deps


def _portable_rel(root: Path, path: str) -> str | None:
    try:
        resolved = Path(path).resolve()
    except OSError:
        return None
    if not is_within(resolved, root):
        return None
    rel = resolved.relative_to(root).as_posix()
    if not rel or rel == "." or secret_text(rel):
        return None
    return rel


def detect_unsupported_voice_transport(
    source_root: Path,
    contract: AgentContract | Mapping[str, Any] | None,
    *,
    connector: str = "auto",
    subfolder: str | None = None,
    agent_root: Path | None = None,
) -> UnsupportedTargetRefusal | None:
    """Refuse auto-connector voice repositories that use a non-LiveKit voice transport.

    Explicit connectors (``livekit``, ``vapi``, ``retell``, ``phone``) are never refused here.
    Repositories that declare a LiveKit Agents worker (``livekit.agents`` in Python or
    ``@livekit/agents`` in ``package.json``) are allowed.
    """
    if (connector or "auto").strip().lower() != "auto":
        return None
    extracted = _extract_contract_voice_scope(contract)
    if extracted is None:
        return None
    modality, runtime_subfolder, runtime_workdir = extracted
    if modality != "voice":
        return None

    root = Path(source_root).resolve()
    if not root.is_dir():
        return None

    scoped_root = _resolve_agent_root(
        root,
        agent_root=agent_root,
        subfolder=subfolder,
        runtime_subfolder=runtime_subfolder,
        runtime_workdir=runtime_workdir,
    )
    if scoped_root is None:
        return None

    blockers: set[str] = set()
    shadowed = _own_modules(scoped_root, blockers)
    work = _Work()
    top = os.fspath(scoped_root)
    listed = 0
    python_seen = 0
    bytes_read = 0
    over_limit = False
    incomplete = False
    has_livekit = False
    agents_in_counted_path = False
    evidence_by_category: dict[str, list[str]] = {}

    def _on_walk_error(_: OSError) -> None:
        nonlocal incomplete
        incomplete = True

    def _record(category: str, file_path: str) -> None:
        bucket = evidence_by_category.setdefault(category, [])
        if len(bucket) >= _MAX_EVIDENCE_PATHS:
            return
        rel = _portable_rel(root, file_path)
        if rel is not None and rel not in bucket:
            bucket.append(rel)

    try:
        for directory, directories, files in os.walk(
            top, followlinks=False, onerror=_on_walk_error
        ):
            directories.sort()
            files.sort()
            relative = tuple(directory[len(top) :].split(os.sep)[1:])
            if relative and any(name.endswith(".dist-info") for name in directories):
                directories[:] = []
                continue
            directories[:] = [
                name
                for name in _directories_to_enter(
                    directory, directories, at_top=not relative, blockers=blockers
                )
                if not _is_side_part(name)
            ]
            here = "/".join(relative)
            listed += sum(
                _folder_bytes(top, f"{here}/{name}" if here else name)
                for name in directories
            )
            if listed > _MAX_FOLDER_BYTES:
                over_limit = True
                break
            for name in files:
                if name == "package.json":
                    full_path = os.path.join(directory, name)
                    deps = _read_package_json_deps(full_path)
                    if deps is None:
                        incomplete = True
                        continue
                    if "@livekit/agents" in deps:
                        has_livekit = True
                        break
                    if "@openai/agents-realtime" in deps:
                        _record("openai_realtime", full_path)
                    continue
                if not name.endswith(".py") or _is_side_file(name):
                    continue
                if secret_text(name):
                    continue
                python_seen += 1
                if python_seen > _MAX_FILES:
                    over_limit = True
                    break
                if "agents" in relative or name == "agents.py":
                    agents_in_counted_path = True
                full_path = os.path.join(directory, name)
                try:
                    data = _read_file(full_path, _MAX_TOTAL_BYTES - bytes_read + 1)
                except Exception:  # noqa: BLE001 - fail open on unreadable files, matching framework_detection
                    incomplete = True
                    continue
                bytes_read += len(data)
                if bytes_read > _MAX_TOTAL_BYTES:
                    over_limit = True
                    break
                if _has_long_line(data):
                    incomplete = True
                    continue
                scan = _VoiceTransportFileScan(shadowed, work)
                try:
                    failed = _scan_file(data, scan, read_uses=True)
                except _OverBudget:
                    over_limit = True
                    break
                if failed:
                    incomplete = True
                if any(fw == "livekit" for fw, _ in scan.found) or any(
                    imp[:2] == ("livekit", "agents") for imp in scan.imported_tuples
                ):
                    has_livekit = True
                    break
                matched_categories: set[str] = set()
                for imp in scan.imported_tuples:
                    matched_categories.update(_classify_python_import(imp))
                for category in matched_categories:
                    _record(category, full_path)
            if has_livekit or over_limit:
                break
    except (OSError, RecursionError):
        return None

    if has_livekit or over_limit or incomplete or blockers:
        return None

    agents_shadowed = (
        agents_in_counted_path
        or (root / "agents.py").is_file()
        or (root / "agents" / "__init__.py").is_file()
    )
    if not agents_shadowed:
        py_realtime = evidence_by_category.get("openai_realtime_py", ())
        if py_realtime:
            bucket = evidence_by_category.setdefault("openai_realtime", [])
            for rel in py_realtime:
                if rel not in bucket and len(bucket) < _MAX_EVIDENCE_PATHS:
                    bucket.append(rel)

    for category, label in _CATEGORY_LABELS:
        evidence = evidence_by_category.get(category)
        if evidence:
            return UnsupportedTargetRefusal(
                evidence_paths=tuple(evidence),
                reason=(
                    f"{label} is not supported for hosted auto-connector voice builds. "
                    f"{_VOICE_GUIDANCE}"
                ),
            )
    return None
