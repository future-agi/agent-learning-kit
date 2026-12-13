"""One conversation, one folder.

Everything about testing one agent lives in a single directory: what the agent is, the world
built for it, the scenarios written against that world, what happened when they ran, and the
conversation that produced all of it.

That is the whole state model. There is nothing held in memory that is not also on disk, so
closing the page, restarting the server or coming back tomorrow all resume the same way — by
reading the folder. A session that only existed in a process would be a session you could lose
by refreshing.

    artifacts/sessions/<id>/
        session.json          what this is: the agent, where its source lives, when it started
        chat.jsonl            the conversation, one message per line
        contract.json         stage 1
        world.sqlite          stage 2, with handlers/, simulator_prompt.md, sub_goals.json
        scenarios/<name>/     stage 3, one folder each
        runs.json             stage 4

The id is readable and unique: the agent's name with a short suffix, so two attempts at the same
agent are two sessions rather than one overwriting the other.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .config import ARTIFACTS_ROOT

SESSIONS = ARTIFACTS_ROOT / "sessions"
META = "session.json"
CHAT = "chat.jsonl"


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (text or "session").lower()).strip("-")
    return cleaned[:32] or "session"


def root(base: Path | None = None) -> Path:
    return Path(base) if base else SESSIONS


def new_id(agent: str = "", base: Path | None = None) -> str:
    """A readable, unique id. Two goes at the same agent are two sessions, not one clobbered."""
    stem = _slug(agent)
    while True:
        candidate = f"{stem}-{secrets.token_hex(3)}"
        if not (root(base) / candidate).exists():
            return candidate


@dataclass
class Session:
    """One conversation's folder, and what is in it."""

    id: str
    path: Path
    agent: str = ""
    source: str = ""
    kind: str = "repo"
    created: float = 0.0
    updated: float = 0.0
    stage: str = ""
    title: str = ""
    where: Literal["local", "platform"] = "local"
    bundle_digest: str | None = None
    job_id: str | None = None
    url: str | None = None

    def meta(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent": self.agent,
            "source": self.source,
            "kind": self.kind,
            "created": self.created,
            "updated": self.updated,
            "stage": self.stage,
            "title": self.title,
            "where": self.where,
            "bundle_digest": self.bundle_digest,
            "job_id": self.job_id,
            "url": self.url,
        }

    def has(self) -> dict[str, Any]:
        """What this session has actually produced, read from the folder rather than remembered.

        Asking the folder means the answer survives a restart, and it cannot drift from what is
        really there — which is what makes reopening a session trustworthy.
        """
        from .catalogue import load_catalogue
        from .folder import read_all
        from .world.snapshot import saved as world_saved

        scenarios = read_all(self.path) if self.path.exists() else []
        runs = _runs(self.path)
        return {
            "contract": (self.path / "contract.json").exists(),
            "world": world_saved(self.path),
            "simulator_prompt": (self.path / "simulator_prompt.md").exists(),
            "sub_goals": len(load_catalogue(self.path).sub_goals)
            if self.path.exists()
            else 0,
            "scenarios": len(scenarios),
            "validated": None,  # filled in by whoever wants to pay for proving them
            "runs": len(runs),
            "runs_passed": sum(1 for one in runs if one.get("passed")),
            "messages": count_messages(self.path),
        }


def _runs(path: Path) -> list[dict[str, Any]]:
    # A completed timestamped simulation is the authoritative run record.  ``runs.json`` is the
    # compatibility file written by the older chat/local runner and may still be present after a
    # voice simulation.  Looking at it first made the Runs tab keep showing a discarded local
    # attempt while the Simulations page correctly showed the newer WebRTC calls.
    modern = sorted((path / "runs").glob("run-*/run.json"))
    if modern:
        from .run.simulation import read_run

        newest = modern[-1]
        return list(read_run(path, newest.parent.name).get("scenarios") or [])

    found = path / "runs.json"
    if not found.exists():
        # The suite runner writes one rich timestamped folder per suite. The RL Environment's
        # Runs tab predates that layout and reads this flattened view; without the bridge, the
        # Simulations page showed the call while the adjacent Runs tab and stage badge said zero.
        # Native WebRTC campaigns preserve richer per-case artifacts in timestamped folders.
        # Show the newest completed campaign in the same Runs tab instead of making a
        # successful external call campaign look as though nothing has ever run.
        batches = sorted((path / "webrtc-runs").glob("run_*/results.json"))
        if not batches:
            return []
        found = batches[-1]
    try:
        loaded = json.loads(found.read_text(encoding="utf-8"))
        if not isinstance(loaded, list):
            return []
        if found.name == "runs.json":
            return loaded
        return [_webrtc_run(one) for one in loaded if isinstance(one, dict)]
    except json.JSONDecodeError:
        return []


def _webrtc_run(record: dict[str, Any]) -> dict[str, Any]:
    """Present a native WebRTC result in the live-run shape the UI already renders."""
    calls = []
    for call in record.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        arguments = json.dumps(
            call.get("arguments") or {}, ensure_ascii=False, sort_keys=True
        )
        outcome = "ok" if call.get("ok") else "crashed"
        calls.append(f"{call.get('name', 'unknown')}({arguments}) -> {outcome}")
    problems = []
    status = str(record.get("voice_status") or "")
    if status and status != "completed":
        problems.append(f"WebRTC call ended with voice status: {status}")
    if record.get("error"):
        problems.append(str(record["error"]))
    return {
        "scenario": record.get("scenario") or "unknown",
        "passed": bool(record.get("passed")),
        "met": int(record.get("deterministic_met") or 0),
        "of": int(record.get("deterministic_of") or 0),
        "settled": record.get("settled") or [],
        "judged": record.get("judged") or [],
        "calls": calls,
        "problems": problems,
        "transcript": record.get("transcript") or "",
        "ended": status,
    }


def create(
    agent: str = "", source: str = "", kind: str = "repo", base: Path | None = None
) -> Session:
    """Start a new conversation, with its own folder."""
    identifier = new_id(agent, base)
    path = root(base) / identifier
    path.mkdir(parents=True, exist_ok=True)
    now = time.time()
    session = Session(
        id=identifier,
        path=path,
        agent=agent,
        source=source,
        kind=kind,
        created=now,
        updated=now,
        stage="reception",
        title=agent or "new session",
    )
    save(session)
    return session


def local_bundle_digest(path: Path) -> str | None:
    try:
        data = json.loads((path / 'generic-harness/certified-bundle/manifest.json').read_text())
        digest = data.get('digest')
        if (data.get('schema_version') == 'futureagi.environment-bundle.v2'
                and isinstance(digest, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', digest)):
            return digest
    except (OSError, ValueError, AttributeError):
        pass
    return None


def record_run(path: Path, *, name: str, source: Path, where: Literal['local', 'platform'],
               stage: str, bundle_digest: str | None = None,
               job_id: str | None = None, url: str | None = None,
               identifier: str | None = None) -> None:
    session = load(path.name, path.parent) or Session(id=path.name, path=path, created=time.time())
    session.id = identifier or path.name
    session.agent, session.source, session.title = name, str(source), name
    session.where, session.stage = where, stage
    session.bundle_digest, session.job_id, session.url = bundle_digest, job_id, url
    save(session)


def listed_runs(base: Path | None = None) -> list[Session]:
    """Include platform submissions kept beside an existing local authoring tree."""
    found = every(base)
    nested = [run for session in found for run in every(session.path / 'platform-runs')]
    return sorted([*found, *nested], key=lambda session: session.updated, reverse=True)


def save(session: Session) -> None:
    if session.where == 'local':
        session.bundle_digest = local_bundle_digest(session.path) or session.bundle_digest
    session.updated = time.time()
    session.path.mkdir(parents=True, exist_ok=True)
    (session.path / META).write_text(
        json.dumps(session.meta(), indent=2, ensure_ascii=False), encoding="utf-8"
    )


def load(identifier: str, base: Path | None = None) -> Session | None:
    # Same rule as remove(): only a folder directly inside the sessions root is a session, so an
    # id like "..", "../x" or an absolute path can never open some other directory. The id comes
    # from a request, so the path is resolved and checked before anything on disk is touched.
    parent = os.path.realpath(root(base))
    resolved = os.path.realpath(os.path.join(parent, identifier))
    if not resolved.startswith(parent + os.sep) or os.path.dirname(resolved) != parent:
        return None
    path = Path(resolved)
    if not path.is_dir():
        return None
    body: dict[str, Any] = {}
    found = path / META
    if found.exists():
        try:
            body = json.loads(found.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            body = {}
    return Session(
        id=identifier,
        path=path,
        agent=str(body.get("agent") or ""),
        source=str(body.get("source") or ""),
        kind=str(body.get("kind") or "repo"),
        created=float(body.get("created") or path.stat().st_ctime),
        updated=float(body.get("updated") or path.stat().st_mtime),
        stage=str(body.get("stage") or ""),
        title=str(body.get("title") or identifier),
        where="platform" if body.get("where") == "platform" else "local",
        bundle_digest=body.get("bundle_digest") or local_bundle_digest(path),
        job_id=body.get("job_id"),
        url=body.get("url"),
    )


def every(base: Path | None = None) -> list[Session]:
    """Every session, newest first."""
    here = root(base)
    if not here.exists():
        return []
    found = [load(one.name, base) for one in here.iterdir() if one.is_dir()]
    return sorted((one for one in found if one), key=lambda s: s.updated, reverse=True)


def remove(identifier: str, base: Path | None = None) -> bool:
    """Delete a session and everything in it.

    Deliberately narrow: it will only remove a directory that sits directly inside the sessions
    root and holds a session file, so a mistyped id can never take anything else with it.
    """
    here = (root(base) / identifier).resolve()
    parent = root(base).resolve()
    if here.parent != parent or not here.is_dir():
        return False
    if not (here / META).exists():
        return False
    shutil.rmtree(here)
    return True


# -- the conversation itself --------------------------------------------------------


@dataclass
class Message:
    """One thing said, by either side."""

    role: str  # "you" or "harness"
    text: str = ""
    stage: str = ""
    at: float = 0.0
    # What the harness did while answering, so a reopened conversation shows the work and not
    # only the conclusion.
    tools: list[dict[str, Any]] = field(default_factory=list)

    def body(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "text": self.text,
            "stage": self.stage,
            "at": self.at or time.time(),
            "tools": self.tools,
        }


def remember(path: Path, message: Message) -> None:
    """Append one message to this session's conversation."""
    path.mkdir(parents=True, exist_ok=True)
    with (path / CHAT).open("a", encoding="utf-8") as file:
        file.write(json.dumps(message.body(), ensure_ascii=False) + "\n")


def history(path: Path) -> list[dict[str, Any]]:
    """The whole conversation, in order.

    A line that will not parse is skipped rather than taking the rest with it: a half-written
    line at the end is the ordinary result of a process being killed mid-write, and losing the
    conversation because of it would be absurd.
    """
    found = Path(path) / CHAT
    if not found.exists():
        return []
    messages: list[dict[str, Any]] = []
    for line in found.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            messages.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return messages


def count_messages(path: Path) -> int:
    return len(history(path))


def environments(base: Path | None = None) -> list[dict[str, Any]]:
    """Every session with at least a contract, newest first, one table row each.

    Read off each folder without adopting it, so listing environments can never
    move the open session. A session appears as soon as its contract is written
    — an hour-long build that shows nothing until its last artifact reads as an
    empty product — and ``state`` says whether the world is there yet. Runs are
    simulation runs; the legacy chat runs in ``runs.json`` are a different
    thing and would double-count a session's work.
    """
    from .run.simulation import every_run

    found: list[dict[str, Any]] = []
    for one in every(base):
        held = one.has()
        if not held.get("contract"):
            continue
        contract = _read_json(one.path / "contract.json")
        manifest = _read_json(one.path / "manifest.json")
        runs = every_run(one.path)
        found.append(
            {
                "session_id": one.id,
                "state": "ready" if held.get("world") else "building",
                "agent": one.agent or contract.get("agent", ""),
                "title": one.title or one.agent or one.id,
                "one_liner": contract.get("one_liner", ""),
                "created": one.created,
                "updated": one.updated,
                # A source-backed world may expose fewer raw service endpoints than the agent
                # has model-facing tools because the worker supplies session state and local
                # state-machine operations. The contract-facing specs are what the UI means by
                # tools; counting only handlers made a complete environment look incomplete.
                "tools": len(manifest.get("tool_specs") or manifest.get("tools") or []),
                "sub_goals": held.get("sub_goals", 0),
                "scenarios": held.get("scenarios", 0),
                "runs": len(runs),
                "runs_passed": sum(
                    1
                    for run in runs
                    if run.get("scenarios")
                    and run.get("passed") == run.get("scenarios")
                ),
            }
        )
    return found


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}
