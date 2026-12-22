"""A built environment, served to an external trainer one episode at a time (RL path A for what a user's agent builds).

`ors_routes.Releases` over what a build produced: the sealed bundle v2 (`environment-bundle/`: the contract and the
sealed `handlers/<tool>.py` bindings) and the authoring tree around it (scenarios, sub-goal catalogue, simulator prompt,
proofs). `BundleReleases` opens an in-memory copy of a world per episode; here each episode leases one of the bundle's
runtime lanes, resets it and plays on its Postgres world, with the pieces the hosted chat lane and a live proof use:

* **Tools.** Those a trainer can drive without the agent (`tool_certification.drivable_tools`), typed as the hosted chat
  lane types them for its agent (`chat_call_runner._tools`), plus the speech tool when it serves customers.
* **World.** `live_proof.fresh_world` and `set_up`, as a live proof opens a case: reset, a hosted world with the lane's
  tools bound, the scenario's setup and readiness. Its refusals refuse the task.
* **Door.** `chat_call_runner.chat_door` over `tool_world`: sealed handlers run against the lane's database (in the
  handler child under per-user isolation), `service` tools go to the lane's `tools_api`, as in a hosted chat run (the
  tool proxy is the way in for the agent's own calls; the door keeps this trial's faults and log itself).
* **Customer and grade.** `bundle_releases.open_customer` and `grade_trial`, the ones `BundleReleases` uses.
* **Tasks.** Only scenarios whose build proof says the reference ran (`proved`), or says it could not run only because
  the proof's lane had no endpoint for one of its tools (kept as written for `solution_assumed`: runtime-owned tools a
  trainer's lane does run), and whose solution tools are all drivable. Every other scenario kept as written (a model's
  judgment of the case, a case that predates a rule, controls no lane ran, a case only a judge grades, a proof left to
  the runtime) is listed in `unserved` with why, as is every scenario not proved.

A lane goes back to the pool when its episode is graded (a grade that raised keeps it), deleted or abandoned
(`Episode.release`; `ors_routes` and the session store call it), and on every error opening an episode. A create finding
no free lane is refused at once (`lanes_busy`, with `Retry-After`) and never waits. A lane whose reset fails, hangs or comes
back unhealthy is marked unsound and owed one re-provision, which the next create's mend runs (never the failing create
itself: a create runs two lane jobs at most, its own reset and one other, so the SDK's 660s covers it); the failing
create answers `environment_failed` (with `Retry-After`), and a sandbox with every lane dead answers `lanes_unavailable`.
A lane failing is ours, never a trainer's reward (`grade`).

The provider runs one job at a time, always. Its jobs run in worker threads that a timeout cannot stop, so a job that
outlives the lane timeout (timed from when it got the turn, not from when its create asked) keeps the provider's turn until
it has really ended: its create is answered and its lane marked failed, but no other reset or re-provision starts beside
it. A create that needs the turn while a late job holds it, or that is waiting when a job goes late, is refused at once
(`lanes_busy`) with its lane back in the pool untouched: only the lane whose own job timed out is failed. The late lane is
judged when that job ends (`_mend`, on a later lease): back in the pool when it ended ready and healthy.

Each lane is in one state (`_Lane`), held in one map under one lock, and moves only along `_MOVES`: the pool is the lanes
that are `FREE`, a lane is leased only from there, and a lane under repair is `REPAIRING` until its own repair ends.
"""

from __future__ import annotations

import asyncio
import json
import logging
import concurrent.futures
import enum
import os
import random
import re
import shutil
import threading
import traceback
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import urlsplit

from fi.alk.splits import TEST, TRAIN, Task, category, plan

from fi._diagnostics import sanitize_diagnostic

from .authoring_runtime_validation import _authoring_digest
from .bundle_releases import (
    SPEECH_TOOL,
    CustomerFactory,
    Judge,
    Served,
    TaskUnavailable,
    _SPEECH_DESCRIPTION,
    _SPEECH_SCHEMA,
    _Trial,
    grade_trial,
    open_customer,
    playable,
    speech_tool_name,
)
from .bundle_v2 import BUNDLE_V2_MANIFEST, BundleV2Error, RuntimeKindV2, load_bundle_v2
from .catalogue import Catalogue, load_catalogue
from .certification import GenericHarnessArtifactStore
from .chat_call_runner import (
    _tools,
    chat_door,
    coerced_arguments,
    handler_child_at,
    service_actions,
    tool_world,
)
from .contract import AgentContract
from .episode_customer import CustomerTimeout
from .episode_driver import Episode, PublicTool, default_step_limit
from .handler_child import HandlerChannel, HandlerChild
from .hosted_entrypoint import ProcessWorldFactory
from .hosted_scheduler import NoWorldsAvailable, WorldPool
from .judge import judge_sub_goal
from .live_proof import fresh_world, set_up
from .ors_adapter import OrsError, ors_tools_response, snapshot_episode_log
from .process_runtime import (
    AgentProcess,
    EnvironmentRuntime,
    ProcessRuntimeProvider,
    RuntimeState,
    hosted_user_resolution,
)
from .proofs import load_shown_proofs, proof_key, proof_status
from .prove import BlockedReason
from .releases import ReleaseError
from .scenario import Scenario
from .scenario_source import (
    ScenarioDocumentInvalid,
    _CompiledScenario,
    load_scenarios as load_compiled_scenarios,
)
from .scenario_tools import load_scenarios
from .terminal_verdict import Decision, Status
from .tool_certification import drivable_tools
from .world_door import (
    AGENT,
    BROWSER_CUA_TOOLS,
    DESKTOP_CUA_TOOLS,
    UPSTREAM_UNREACHABLE,
    ToolCall,
    world_action,
    world_failed,
)

logger = logging.getLogger(__name__)

BUNDLE = "environment-bundle"
CERTIFICATIONS = "generic-harness"
# What a create is refused with (`OrsError.code`, leading the wire `detail`): every lane held (retry), a lane that failed
# (retry), no lane left that could ever serve (this sandbox is lost).
LANES_BUSY = "lanes_busy"
ENVIRONMENT_FAILED = "environment_failed"
LANES_UNAVAILABLE = "lanes_unavailable"
# What `Retry-After` tells a trainer whose create found every lane held, or whose lane failed: a lane frees when an episode
# is graded or ends, and a failed one is rebuilt meanwhile.
RETRY_AFTER_SECONDS = 5
# The longest a lane's reset, or its re-provision, may take before it counts as failed: at least `LANE_TIMEOUT_SECONDS`,
# and past the longest readiness probe of the bundle by `LANE_TIMEOUT_MARGIN_SECONDS` (a healthy slow lane is still being
# probed for that long). `LANE_TIMEOUT_ENV` overrides it.
LANE_TIMEOUT_ENV = "ALK_RL_LANE_TIMEOUT_SECONDS"
LANE_TIMEOUT_SECONDS = 300.0
LANE_TIMEOUT_MARGIN_SECONDS = 60.0


def _busy(detail: str) -> OrsError:
    return OrsError(
        503, detail, code=LANES_BUSY, headers={"Retry-After": str(RETRY_AFTER_SECONDS)}
    )


def _load_surface_reference_png(
    simulator_root: Path, task_key: str, compiled: Any
) -> bytes | None:
    """Read an optional plain-filename ``surface_task.reference_image`` from the scenario folder."""
    st = getattr(compiled, "surface_task", None)
    if st is None:
        return None
    raw_name = (
        st.get("reference_image")
        if isinstance(st, Mapping)
        else getattr(st, "reference_image", None)
    )
    if not isinstance(raw_name, str):
        return None
    cleaned = raw_name.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or any(ch in cleaned for ch in ("/", "\\", "\0"))
    ):
        return None
    candidate_keys = [
        k
        for k in (
            task_key,
            getattr(compiled, "source_scenario_key", None),
            getattr(compiled, "scenario_key", None),
        )
        if isinstance(k, str) and k.strip()
    ]
    roots = (simulator_root / BUNDLE / "scenarios", simulator_root / "scenarios")
    for base in roots:
        if not base.is_dir():
            continue
        for key in candidate_keys:
            folder = (base / key).resolve()
            try:
                folder.relative_to(base.resolve())
            except ValueError:
                continue
            target = (folder / cleaned).resolve()
            try:
                target.relative_to(folder)
            except ValueError:
                continue
            if target.is_file():
                return target.read_bytes()
    return None


class _TurnRefused(Exception):
    """The provider's turn is held by a job that outlived its timeout, or by any job when the caller would not wait for
    it: the job asked for did not run."""


class _JobTimedOut(Exception):
    """The job asked for got the provider's turn and outlived the timeout. Ours alone: a `TimeoutError` out of the job
    itself is an ordinary failure of it."""


class _Lane(enum.Enum):
    """Where a lane is. Every lane is in exactly one, and only `LaneReleases._move` changes it, along `_MOVES`."""

    FREE = "free"  # the pool: a create may lease it
    LEASED = "leased"  # an episode's, its reset included
    LATE = "late"  # its own provider job outlived the lane timeout and still runs, holding the turn
    CHECK = "check"  # a late job on it ended: probed when it reads ready, re-provisioned when it does not
    OWED = "owed"  # owed its one re-provision, whatever its state reads
    REPAIRING = "repairing"  # claimed by the one re-provision or probe on it: nothing else moves it until that returns
    DEAD = "dead"  # its re-provision did not bring it back: free again only once it reads ready and probes healthy


_MOVES: Mapping[_Lane, frozenset[_Lane]] = {
    _Lane.FREE: frozenset({_Lane.LEASED}),
    _Lane.LEASED: frozenset({_Lane.FREE, _Lane.OWED, _Lane.LATE}),
    _Lane.LATE: frozenset({_Lane.CHECK, _Lane.DEAD}),
    _Lane.CHECK: frozenset({_Lane.REPAIRING}),
    _Lane.OWED: frozenset({_Lane.REPAIRING}),
    _Lane.DEAD: frozenset({_Lane.REPAIRING}),
    _Lane.REPAIRING: frozenset(
        {_Lane.FREE, _Lane.OWED, _Lane.CHECK, _Lane.DEAD, _Lane.LATE}
    ),
}
# Which mendable lane a mend takes first: a lane owed its re-provision, then one left by a late job, then a dead one that
# reads ready again (whose probe may keep failing, so it must never be what keeps the others waiting).
_MEND_ORDER = {_Lane.OWED: 0, _Lane.CHECK: 1, _Lane.DEAD: 2}


@dataclass(frozen=True)
class Lanes:
    """One provisioned bundle's runtime lanes, as `process_runtime` hands them (the four a live proof takes), and the
    sealed bundle directory they were provisioned from."""

    provider: ProcessRuntimeProvider
    runtimes: Sequence[EnvironmentRuntime]
    factory: Any
    work: Path
    bundle: Path
    # The secrets the agent's processes were started with, as alias -> (purpose, value): what failure text is cleaned of.
    secrets: Mapping[str, tuple[str, str]] = field(default_factory=dict, repr=False)


# Purpose of a value the agent's process was started with (`_with_agent_values`), as against an injected secret.
_AGENT_VALUE = "agent_process"
# An environment variable named like one of these holds a secret.
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASS|CREDENTIAL|AUTH|DSN|PRIVATE")


def redact(text: str, secrets: Mapping[str, tuple[str, str]] | None) -> str:
    """`text` without the injected secret values, as a hosted run's diagnostics are cleaned (`sanitize_diagnostic`). A failed
    process's own output reaches a failure's text, and it may print what it was handed. A value of the agent's process
    is cleaned only where it appears whole: cut into lines or JSON leaves, it would garble the text."""
    if not secrets:
        return text
    for value in sorted(
        {value for purpose, value in secrets.values() if purpose == _AGENT_VALUE},
        key=len,
        reverse=True,
    ):
        text = text.replace(value, "<redacted>")
    injected = {
        alias: value
        for alias, (purpose, value) in secrets.items()
        if purpose != _AGENT_VALUE
    }
    return sanitize_diagnostic(text, injected, limit=max(8192, 4 * len(text)))


def _with_agent_values(
    secrets: Mapping[str, tuple[str, str]],
    agent: AgentProcess | None,
    lane: EnvironmentRuntime,
) -> dict[str, tuple[str, str]]:
    """The injected secrets, the lane's local auth tokens, and each value the agent's process was started with that is a
    secret by its name or a URL carrying credentials: its code runs in the handler child with all of them, and may quote
    any in a refusal. Its ordinary settings (a host, a user name, a flag) are left, and so is any short value."""
    environment = agent.environment if agent is not None else {}
    values = {
        **{
            name: value
            for name, value in environment.items()
            if _SECRET_NAME.search(name.upper()) or _has_userinfo(value)
        },
        **lane._local_auth_values,
    }
    return {
        **secrets,
        **{
            f"agent:{name}": (_AGENT_VALUE, value)
            for name, value in values.items()
            if len(value) >= 8
        },
    }


def _has_userinfo(value: str) -> bool:
    try:
        return "://" in value and urlsplit(value).username is not None
    except ValueError:
        return False


def declare_resources(work: Path, *, meminfo: Path = Path("/proc/meminfo")) -> None:
    """Declare this machine's size in `work/job.json`, as admission's fallback reads it, unless the work directory has one.

    A sandbox VM (E2B) shows no cgroup CPU or memory limit, so admission has nothing observed and, without a declared bound
    too, refuses every lane (`resource_capacity_unknown`). The VM's own CPUs and `MemTotal` are the bound there. Where
    `meminfo` cannot be read nothing is declared, and admission still refuses what it cannot bound."""
    path = work / "job.json"
    if path.exists():
        return
    try:
        total_kb = next(
            int(line.split()[1])
            for line in meminfo.read_text(encoding="utf-8").splitlines()
            if line.startswith("MemTotal:")
        )
    except (OSError, StopIteration, ValueError, IndexError):
        return
    work.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "runtime": {
                    "cpu_units": os.cpu_count() or 1,
                    "memory_mb": total_kb // 1024,
                }
            }
        ),
        encoding="utf-8",
    )


def default_lane_timeout(manifest: Any) -> float:
    """The lane timeout of a bundle: its slowest readiness probe, and a margin, but never under `LANE_TIMEOUT_SECONDS`."""
    slowest = max(
        (float(probe.timeout_seconds) for probe in manifest.readiness), default=0.0
    )
    return max(LANE_TIMEOUT_SECONDS, slowest + LANE_TIMEOUT_MARGIN_SECONDS)


async def provision_lanes(
    bundle_root: Path,
    source: Path,
    work: Path,
    *,
    instances: int,
    secrets: Mapping[str, tuple[str, str]] | None = None,
) -> Lanes:
    """Start the built bundle's runtime and return its lanes, as `authoring_runtime_validation.prove_on_sealed_runtime`
    starts it for a live proof, without certifying it again. Up to `instances` lanes: provisioning admits only what the
    sandbox's CPU and memory fit, and one when the agent holds a fixed port. The caller closes `provider` when done.

    `secrets` is what the agent's processes need, as alias -> (purpose, value): handed to the provider as a hosted run's
    `secrets.json` and `agent.secret_refs` are (a process gets the aliases of the purposes it claims, under the alias as
    its environment variable). Values are read once and the file is gone before any process starts; none is logged."""
    try:
        manifest = load_bundle_v2(bundle_root / BUNDLE)
    except BundleV2Error as exc:
        raise ReleaseError("bundle_unreadable", str(exc)) from exc
    if manifest.runtime.kind is RuntimeKindV2.COMPOSE:
        raise ReleaseError(
            "bundle_compose", "a compose app has no world a trainer could play on"
        )
    declare_resources(work)
    # Inside the runtime's own work directory, as certification lays it: per-user isolation lets declared users pass
    # through that directory only.
    bundle = Path(shutil.copytree(bundle_root / BUNDLE, work / "bundle", symlinks=True))
    secrets_file = work / "secrets.json"
    where: dict[str, Any] = {}
    try:
        if secrets:
            descriptor = os.open(
                secrets_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(
                    {alias: value for alias, (_, value) in secrets.items()}, handle
                )
            where["secrets_path"] = secrets_file
        provider = ProcessRuntimeProvider(
            secret_purpose_map={
                alias: purpose for alias, (purpose, _) in (secrets or {}).items()
            },
            provider_targets=False,  # the trainer is the agent: nothing calls a provider-hosted one
            **where,
            **hosted_user_resolution(),
        )
        runtimes = await provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle,
            work_directory=work,
            instances=instances,
        )
    finally:
        secrets_file.unlink(
            missing_ok=True
        )  # the provider deletes it on load; this is for a write or provision that never got there
    return Lanes(
        provider,
        runtimes,
        ProcessWorldFactory(
            work,
            bundle,
            surface_lookup=getattr(provider, "world_surface", None),
        ),
        work,
        bundle,
        dict(secrets or {}),
    )


class _LaneCatalogue:
    """The tools an episode publishes: those a trainer can drive, plus the speech tool when it serves customers."""

    def __init__(
        self,
        contract: AgentContract,
        drivable: Mapping[str, str | None],
        *,
        speaks: bool,
    ) -> None:
        typed = {one["name"]: one for one in _tools(contract)}
        coerced = coerced_arguments(contract)
        names = [name for name in typed if drivable.get(name, "") is None]
        entries = {name: contract.entry_for(name) for name in names}
        published = [
            PublicTool(
                name, typed[name]["description"], typed[name]["parameters"], coerced=coerced.get(name, frozenset())
            )
            for name in names
        ]
        # A route is often named otherwise than its tool (`<tool>` -> `<resource>.get`): the door names a call by it.
        self._actions = {
            name: world_action(entry.endpoint)
            for name, entry in entries.items()
            if entry and entry.endpoint.strip("/")
        }
        self._effects = {name: entry.effect for name, entry in entries.items() if entry}
        # What a service tool's route is called with: the door forwards it as it came.
        self.methods = {
            name: entry.method.upper()
            for name, entry in entries.items()
            if entry and entry.mode == "service"
        }
        self.speech_tool: str | None = None
        if speaks:
            self.speech_tool = speech_tool_name(contract.tool_names())
            published.append(
                PublicTool(self.speech_tool, _SPEECH_DESCRIPTION, _SPEECH_SCHEMA)
            )
        self._published = tuple(published)

    def published(self) -> Sequence[PublicTool]:
        return self._published

    def world_action(self, tool: str) -> str:
        return self._actions.get(tool, tool)

    def effect(self, tool: str) -> str:
        return self._effects.get(tool, "")


class _SurfaceLaneCatalogue:
    """Published browser/desktop CUA tools for a built environment with ``environment_needs``."""

    def __init__(self, mode: str) -> None:
        self._published = DESKTOP_CUA_TOOLS if mode == "desktop" else BROWSER_CUA_TOOLS
        self.speech_tool: str | None = None
        self.methods: dict[str, str] = {}

    def published(self) -> Sequence[PublicTool]:
        return self._published


@dataclass(frozen=True)
class _BuiltEnvironment:
    """One built environment, verified on load and ready to open episodes from."""

    name: str
    contract: AgentContract
    tools: _LaneCatalogue | _SurfaceLaneCatalogue
    catalogue: Catalogue
    # The folder with the suite's `simulator_prompt.md`: the authoring tree.
    simulator_root: Path
    scenarios: Mapping[str, Scenario]
    # Scenario key -> split name: every task that is served, and no other.
    splits: Mapping[str, str]
    # Scenario key -> why it is not served.
    unserved: Mapping[str, str]
    # The bundle and the suite by name and digest, stamped on every grade.
    identity: Mapping[str, Any]
    surface_mode: str | None = None
    compiled_scenarios: Mapping[str, _CompiledScenario] = field(default_factory=dict)


class _Lease:
    """What one episode holds: a lane and the handler child that runs its sealed handlers. Given back once."""

    def __init__(
        self, give_back: Callable[[EnvironmentRuntime], None], lane: EnvironmentRuntime
    ) -> None:
        self.lane = lane
        self.child: HandlerChild | None = None
        self.sound = True
        self._give_back = give_back
        self._lock = threading.Lock()
        self._held = True

    @property
    def held(self) -> bool:
        return self._held

    def release(self) -> None:
        with self._lock:
            if not self._held:
                return
            self._held = False
        try:
            if self.child is not None:
                self.child.close()
        finally:
            # A lane that did not come back from its reset healthy is not offered again.
            if self.sound:
                self._give_back(self.lane)


class _LaneTrial(_Trial):
    """An episode's door over the lane's world: the tools run in `world`, the checks read the hosted world."""

    def __init__(
        self,
        *args: Any,
        methods: Mapping[str, str],
        lease: _Lease,
        secrets: Mapping[str, tuple[str, str]],
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, user_built=True, **kwargs)
        self._methods = methods
        self._secrets = secrets
        # The lane this trial's world is on: grading reads it only while it is still this episode's.
        self.lease = lease

    def enter(self, call: ToolCall) -> Any:
        # The call as the hosted chat lane makes it: named by the agent's own tool, with the route's own method.
        outcome = super().enter(
            replace(
                call,
                name=call.tool or call.name,
                method=self._methods.get(call.tool, call.method),
            )
        )
        # A refusal's reason reaches the trainer (`episode_driver._receipt`): never with a value the agent was started with.
        return (
            replace(outcome, reason=redact(outcome.reason, self._secrets))
            if outcome.reason
            else outcome
        )


class LaneReleases(Served):
    """`ors_routes.Releases` over a built bundle and its runtime lanes.

    `bundle_root` is the authoring tree with the sealed bundle in `environment-bundle/`; `lanes` are that bundle's
    provisioned runtime lanes; `source` is the agent's source, which the sealed handlers import from. The environment is
    named `name`: the trainer's `env_name`.

    `roster` is a locked roster (scenario key -> split name) that Platform hands the sandbox; with one, it is the split.
    Without one the split is `fi.alk.splits.plan` over every scenario of the suite.
    """

    def __init__(
        self,
        bundle_root: str | Path,
        lanes: Lanes,
        *,
        name: str,
        source: str | Path | None = None,
        roster: Mapping[str, str] | None = None,
        judge: Judge = judge_sub_goal,
        joint_judge: Judge | None = None,
        customer: CustomerFactory | None = None,
        lane_timeout: float | None = None,
    ) -> None:
        self._judge = judge
        self._joint_judge = joint_judge
        self._customer = customer
        self._lanes = lanes
        self._source = None if source is None else Path(source)
        # None until the bundle is read (`_load`): its readiness probes set the default.
        override = (
            os.environ.get(LANE_TIMEOUT_ENV) if lane_timeout is None else lane_timeout
        )
        self._timeout: float | None = None if override is None else float(override)
        # Each lane's state, by `world_index`, and whether a provider job holds the turn (`_busy`): both under one lock,
        # which is also what a job waiting for the turn waits on. A turn held by a late job is one whose lane is `LATE`.
        self._state = {lane.world_index: _Lane.FREE for lane in lanes.runtimes}
        self._busy = False
        self._changed = threading.Condition()
        # Where the next mend starts looking, so a lane whose mend keeps failing is not the one every mend takes.
        self._next = 0
        # The provider's own calls are one at a time (`ProcessRuntimeProvider` is not reentrant) and run on one loop.
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="lane-releases", daemon=True
        )
        self._thread.start()
        self._world_pool: WorldPool | None = None
        try:
            self._releases = {name: self._load(Path(bundle_root), name, roster)}
        except BaseException:
            self.close()
            raise

    def _load(
        self, root: Path, name: str, roster: Mapping[str, str] | None
    ) -> _BuiltEnvironment:
        try:
            manifest = load_bundle_v2(root / BUNDLE)
            contract = AgentContract.model_validate_json(
                (root / BUNDLE / "contract.json").read_text(encoding="utf-8")
            )
        except (BundleV2Error, OSError, ValueError) as exc:
            raise ReleaseError(
                "bundle_unreadable", f"{type(exc).__name__}: {exc}"[:500]
            ) from exc
        if self._timeout is None:
            self._timeout = default_lane_timeout(manifest)
        surface_needs = tuple(
            contract.environment_needs
            or (
                manifest.metadata.get("environment_needs")
                if isinstance(manifest.metadata, Mapping)
                else None
            )
            or ()
        )
        if surface_needs:
            return self._load_surface(
                root, name, roster, manifest, contract, surface_needs
            )
        try:
            report = GenericHarnessArtifactStore(
                root / CERTIFICATIONS
            ).read_tool_certification()
        except (OSError, ValueError) as exc:
            raise ReleaseError(
                "bundle_unreadable", f"{type(exc).__name__}: {exc}"[:500]
            ) from exc
        endpoints = self._lanes.runtimes[0].endpoints
        drivable = drivable_tools(contract, report, endpoints)
        scenarios = {proof_key(one): one for one in load_scenarios(root)}
        proofs = load_shown_proofs(root)
        unserved = _classify_unserved_from(scenarios, proofs, drivable)
        if roster is None:
            split = plan(
                [Task(key, category(one.use_case)) for key, one in scenarios.items()],
                {},
                seed=name,
            ).splits
        else:
            # A roster that disagrees with the suite is a Platform/sandbox mismatch, never served around.
            if unknown := sorted(set(roster) - set(scenarios)):
                raise ReleaseError(
                    "roster_mismatch",
                    f"roster names scenarios not in the suite: {unknown}",
                )
            if bad := sorted(
                {one for one in roster.values() if one not in (TRAIN, TEST)}
            ):
                raise ReleaseError(
                    "roster_mismatch", f"roster names unknown splits: {bad}"
                )
            split = roster
            unserved = {key: why for key, why in unserved.items() if key in roster}
        return _BuiltEnvironment(
            name=name,
            contract=contract,
            tools=_LaneCatalogue(contract, drivable, speaks=self._customer is not None),
            catalogue=load_catalogue(root),
            simulator_root=root,
            scenarios=scenarios,
            splits={key: one for key, one in split.items() if key not in unserved},
            unserved=unserved,
            identity={
                "environment": {"name": name, "digest": manifest.digest},
                "suite": {"name": name, "digest": _authoring_digest(root)},
            },
        )

    def _load_surface(
        self,
        root: Path,
        name: str,
        roster: Mapping[str, str] | None,
        manifest: Any,
        contract: AgentContract,
        surface_needs: tuple[str, ...],
    ) -> _BuiltEnvironment:
        surface_mode = "desktop" if "desktop" in surface_needs else "browser"
        scenario_root = (
            root / BUNDLE if (root / BUNDLE / "scenarios").is_dir() else root
        )
        try:
            loaded_compiled = load_compiled_scenarios(
                scenario_root, defer_execution=True
            )
        except (ScenarioDocumentInvalid, OSError, ValueError) as exc:
            raise ReleaseError(
                "bundle_unreadable", f"{type(exc).__name__}: {exc}"[:500]
            ) from exc
        compiled_by_key: dict[str, _CompiledScenario] = {}
        for one in loaded_compiled:
            key = str(
                one.scenario_key
                or (one.presented_fields or {}).get("name")
                or (one.presented or {}).get("name")
                or ""
            )
            if not key:
                continue
            compiled_by_key[key] = (
                one if one.scenario_key else replace(one, scenario_key=key)
            )
        if roster is None:
            split = plan(
                [
                    Task(
                        key,
                        category(
                            str(
                                (one.presented_fields or {}).get("use_case")
                                or (one.presented or {}).get("use_case")
                                or ""
                            )
                        ),
                    )
                    for key, one in compiled_by_key.items()
                ],
                {},
                seed=name,
            ).splits
        else:
            if unknown := sorted(set(roster) - set(compiled_by_key)):
                raise ReleaseError(
                    "roster_mismatch",
                    f"roster names scenarios not in the suite: {unknown}",
                )
            if bad := sorted(
                {one for one in roster.values() if one not in (TRAIN, TEST)}
            ):
                raise ReleaseError(
                    "roster_mismatch", f"roster names unknown splits: {bad}"
                )
            split = dict(roster)
        self._world_pool = WorldPool.from_provisioned(
            self._lanes.provider,
            runtimes=self._lanes.runtimes,
            bundle=manifest,
            source=self._source or self._lanes.work,
            bundle_dir=self._lanes.bundle,
            work_directory=self._lanes.work,
        )
        return _BuiltEnvironment(
            name=name,
            contract=contract,
            tools=_SurfaceLaneCatalogue(surface_mode),
            catalogue=load_catalogue(root),
            simulator_root=root,
            scenarios={},
            splits=dict(split),
            unserved={},
            identity={
                "environment": {"name": name, "digest": manifest.digest},
                "suite": {"name": name, "digest": _authoring_digest(root)},
            },
            surface_mode=surface_mode,
            compiled_scenarios=compiled_by_key,
        )

    def close(self) -> None:
        """Stop the loop the provider's calls run on. The lanes belong to whoever provisioned them."""
        if self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        if not self._thread.is_alive():
            self._loop.close()

    @property
    def lane_count(self) -> int:
        return len(self._lanes.runtimes)

    def unserved(self, environment: str) -> dict[str, str]:
        """Each scenario of the build that is not served, with why."""
        return dict(self._release(environment).unserved)

    # --- episodes ----------------------------------------------------------------------

    def open_episode(
        self,
        environment: str,
        *,
        split: str | None,
        index: int | None,
        task: str | None,
    ) -> Any:
        built, task = self._task(environment, split, index, task)
        if built.surface_mode is not None:
            return self._open_surface_episode(built, task)
        scenario, prompt = playable(
            task,
            built.scenarios[task],
            {one.name for one in built.tools.published()},
            customer=self._customer is not None,
        )
        lane, mended = self._lease()
        lease = _Lease(self._give_back, lane)
        try:
            # A create whose mend ran a job does not wait for the turn as well: two lane jobs at most.
            return self._open(built, task, scenario, prompt, lease, wait=not mended)
        except BaseException:
            lease.release()
            raise

    def _open_surface_episode(self, built: _BuiltEnvironment, task: str) -> Any:
        from .cua_rl_lane import CuaEpisode

        if self._world_pool is None:
            raise OrsError(
                503, "no runtime lane of this sandbox is usable", code=LANES_UNAVAILABLE
            )
        compiled = built.compiled_scenarios[task]
        timeout = self._timeout or LANE_TIMEOUT_SECONDS
        pool = self._world_pool
        loop = self._loop
        lease_future = asyncio.run_coroutine_threadsafe(pool.lease(wait=False), loop)

        def _release_if_leased(fut: concurrent.futures.Future[Any]) -> None:
            if fut.cancelled():
                return
            try:
                late = fut.result()
            except BaseException:
                return
            if late is not None and not loop.is_closed():
                idx = late[0]
                loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(pool.release(idx), loop=loop)
                )

        try:
            leased = lease_future.result(timeout=timeout)
        except NoWorldsAvailable as exc:
            raise _busy(str(exc) or "every runtime lane is busy; try again") from None
        except concurrent.futures.TimeoutError:
            lease_future.add_done_callback(_release_if_leased)
            lease_future.cancel()
            raise _busy("timed out leasing a runtime lane; try again") from None
        except BaseException:
            lease_future.add_done_callback(_release_if_leased)
            lease_future.cancel()
            raise
        if leased is None:
            raise _busy("every runtime lane is busy; try again")
        world_index, runtime = leased

        released = False
        release_lock = threading.Lock()

        def _release_world() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            if self._world_pool is not None and not self._loop.is_closed():
                try:
                    asyncio.run_coroutine_threadsafe(
                        self._world_pool.release(world_index), self._loop
                    ).result(timeout=5.0)
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "failed releasing CUA world %s back to pool", world_index
                    )

        try:
            world = asyncio.run_coroutine_threadsafe(
                self._lanes.factory.create(runtime, rng=random.Random(0)),
                self._loop,
            ).result(timeout=timeout)
            egress_proxy = getattr(world, "egress_proxy", None) or getattr(
                getattr(world, "browser_session", None), "_egress_proxy", None
            )
            ep_id = uuid.uuid4().hex
            reference_png = _load_surface_reference_png(
                built.simulator_root, task, compiled
            )
            return CuaEpisode(
                episode_id=ep_id,
                scenario=compiled,
                world=world,
                mode=built.surface_mode or "browser",
                provenance={
                    **built.identity,
                    "task": task,
                    "split": built.splits[task],
                },
                catalogue=built.catalogue,
                egress_proxy=egress_proxy,
                trajectory_dir=self._lanes.work / "trajectories" / ep_id,
                release=_release_world,
                reference_png=reference_png,
            )
        except BaseException:
            _release_world()
            raise

    def _lease(self) -> tuple[EnvironmentRuntime, bool]:
        """A free lane, now or never (a create that waited would hold a thread of the shared pool the lane holder's own
        calls need), and whether a mend ran a provider job to find it."""
        if lane := self._take_free():
            return lane, False
        mended = (
            self._mend()
        )  # one lane, never waiting: a create that finds a mend under way is busy
        if lane := self._take_free():
            return lane, mended
        with self._changed:
            # A lane in any other state is held, being judged or owed its repair: not lost.
            if all(state is _Lane.DEAD for state in self._state.values()):
                raise OrsError(
                    503,
                    "no runtime lane of this sandbox is usable",
                    code=LANES_UNAVAILABLE,
                )
        raise _busy("every runtime lane is busy; try again")

    def _take_free(self) -> EnvironmentRuntime | None:
        with self._changed:
            lane = next(
                (
                    one
                    for one in self._lanes.runtimes
                    if self._state[one.world_index] is _Lane.FREE
                ),
                None,
            )
            if lane is not None:
                self._move(lane, _Lane.FREE, _Lane.LEASED)
            return lane

    def _give_back(self, lane: EnvironmentRuntime) -> None:
        self._move(lane, _Lane.LEASED, _Lane.FREE)

    def _move(self, lane: EnvironmentRuntime, was: _Lane, to: _Lane) -> None:
        """The one way a lane's state changes: from `was`, which it must be in, to a state `_MOVES` allows from there."""
        with self._changed:
            now = self._state[lane.world_index]
            if now is not was or to not in _MOVES[was]:
                raise RuntimeError(
                    f"runtime lane {lane.world_index}: no move {was.name} -> {to.name} from {now.name}"
                )
            self._state[lane.world_index] = to
            self._changed.notify_all()

    def _open(
        self,
        built: _BuiltEnvironment,
        task: str,
        scenario: Scenario,
        prompt: str,
        lease: _Lease,
        *,
        wait: bool,
    ) -> Episode:
        lane, lanes = lease.lane, self._lanes
        late = False
        try:
            world = self._run(
                lane,
                lambda: self._fresh(lane, built.contract),
                then=_Lane.CHECK,
                wait=wait,
            )
            healthy = lane.state is RuntimeState.READY
        except _TurnRefused:
            # The reset never ran: the lane is as it was and goes back to the pool; the trainer retries.
            raise _busy(
                "the runtime is still finishing an earlier job; try again"
            ) from None
        except Exception as exc:  # noqa: BLE001 - a reset that raised or hung, or a world that would not open on the lane
            logger.warning(
                "runtime lane %s: reset failed\n%s",
                lane.runtime_id,
                self._failure(lane),
            )
            late, healthy = isinstance(exc, _JobTimedOut), False
        if not healthy:
            lease.sound = False
            if not late:  # a late lane is judged once its job ends; this one is re-provisioned by the next mend
                self._move(lane, _Lane.LEASED, _Lane.OWED)
            raise OrsError(
                503,
                f"{task}: its runtime lane could not be reset",
                code=ENVIRONMENT_FAILED,
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            )
        try:
            set_up(scenario, world)
        except RuntimeError as exc:
            raise TaskUnavailable(f"{task}: {exc}") from exc
        # The handlers, and the agent code they import, run in a child as the lane's agent process ran: its interpreter
        # and packages, its environment and secrets. Nothing of the agent's runs in its own process in an episode.
        agent = None if self._source is None else lanes.provider.agent_process(lane)
        secrets = self._lane_secrets(lane)
        try:
            # Only a tool bound to the agent's code needs its process; a world with none (a provider-hosted agent) has none.
            if agent is None and any(
                (entry := built.contract.entry_for(tool)) is not None
                and entry.mode in {"import", "construct"}
                for tool in built.contract.tool_names()
            ):
                raise RuntimeError(
                    "the lane's agent process is unknown, and its code runs only as that process ran"
                )
            lease.child = handler_child_at(
                lanes.bundle, self._source, lanes.work, lane, agent
            )
        except Exception as exc:  # noqa: BLE001 - a child that cannot start is ours, never the trainer's
            logger.warning(
                "runtime lane %s: handler child did not start\n%s",
                lane.runtime_id,
                self._failure(lane),
            )
            raise OrsError(
                503,
                f"{task}: its tools could not start: {redact(f'{type(exc).__name__}: {exc}', secrets)}"[
                    :500
                ],
                code=ENVIRONMENT_FAILED,
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            ) from exc
        # No source: the agent's code is never imported here, whatever the child does.
        tools = tool_world(
            lanes.bundle,
            built.contract,
            lane,
            None,
            None if lease.child is None else HandlerChannel(lease.child.sock),
        )
        service = lane.endpoints.get("tools_api")
        speech = built.tools.speech_tool
        trial = _LaneTrial(
            scenario,
            tools,
            built.catalogue,
            speech,
            {**built.identity, "task": task, "split": built.splits[task]},
            checked=world,
            door=lambda faults: chat_door(
                tools,
                None,
                {},
                faults,
                tools_url=None if service is None else service.address,
                service_actions=service_actions(built.contract),
            ),
            methods=built.tools.methods,
            lease=lease,
            secrets=secrets,
        )
        customer = (
            None
            if self._customer is None
            else open_customer(
                self._customer, task, scenario, built.contract, built.simulator_root
            )
        )
        try:
            return Episode(
                episode_id=uuid.uuid4().hex,
                prompt=prompt,
                door=trial,  # type: ignore[arg-type]  # door-shaped, plus the trial
                catalogue=built.tools,
                customer=customer,
                speech_tool=speech or SPEECH_TOOL,
                step_limit=default_step_limit(scenario.max_turns),
                turn_limit=max(1, scenario.max_turns) if customer is not None else None,
                release=lease.release,
            )
        except (
            CustomerTimeout
        ) as exc:  # the opening line: the lane is sound and goes back to the pool
            raise OrsError(
                503,
                f"{task}: the simulated customer did not open the conversation",
                code=ENVIRONMENT_FAILED,
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            ) from exc

    def _repair(self, lane: EnvironmentRuntime) -> bool:
        """The one re-provision of a lane claimed for it (`REPAIRING`): free when it reads ready after, dead when not,
        owed again when it could not start. Whether a job ran."""
        try:
            self._run(
                lane, lambda: self._reprovision(lane), then=_Lane.DEAD, wait=False
            )
        except _TurnRefused:
            self._move(lane, _Lane.REPAIRING, _Lane.OWED)
            return False
        except Exception as exc:  # noqa: BLE001 - a lane that cannot be rebuilt stays dead
            logger.warning(
                "runtime lane %s: re-provision failed\n%s",
                lane.runtime_id,
                self._failure(lane),
            )
            if isinstance(exc, _JobTimedOut):
                return True
        self._move(
            lane,
            _Lane.REPAIRING,
            _Lane.FREE if lane.state is RuntimeState.READY else _Lane.DEAD,
        )
        return True

    def _mend(self) -> bool:
        """One failed lane judged, as a lease finds none free: a lane owed its re-provision, or left by a late job and not
        reading ready, gets it; a lane left by a late job that reads ready, or a dead one that reads ready again, is
        probed, and free when healthy. Owed lanes first, then late ones, then dead ones, and within a class the lane after
        the one the last mend took, so a lane whose probe keeps failing never keeps the others from theirs. Nothing while
        a provider job holds the turn (its lane is not settled, and a mend never waits) or another lane is being repaired.
        One lane only, so a create holds at most this job and its own reset; the next lease takes the next lane. Whether
        a job ran."""
        with self._changed:
            if self._busy or _Lane.REPAIRING in self._state.values():
                return False
            runtimes = self._lanes.runtimes
            mendable = [
                (at, one) for at, one in enumerate(runtimes) if self._mendable(one)
            ]
            if not mendable:
                return False
            at, lane = min(
                mendable,
                key=lambda pair: (
                    _MEND_ORDER[self._state[pair[1].world_index]],
                    (pair[0] - self._next) % len(runtimes),
                ),
            )
            self._next = at + 1
            was = self._state[lane.world_index]
            self._move(lane, was, _Lane.REPAIRING)
            reprovision = was is _Lane.OWED or lane.state is not RuntimeState.READY
        if reprovision:
            return self._repair(lane)
        lanes = self._lanes
        try:
            sound = self._run(
                lane,
                lambda: lanes.provider.healthy(lane, work_directory=lanes.work),
                then=was,
                wait=False,
            )
        except _TurnRefused:
            self._move(lane, _Lane.REPAIRING, was)
            return False
        except Exception as exc:  # noqa: BLE001 - a lane that cannot be probed stays out
            logger.warning(
                "runtime lane %s: health check failed\n%s",
                lane.runtime_id,
                self._failure(lane),
            )
            if isinstance(exc, _JobTimedOut):
                return True
            sound = False
        # Unhealthy after a late job, it is owed its re-provision; unhealthy after that re-provision, it stays dead.
        self._move(
            lane,
            _Lane.REPAIRING,
            _Lane.FREE if sound else _Lane.OWED if was is _Lane.CHECK else _Lane.DEAD,
        )
        return True

    def _mendable(self, lane: EnvironmentRuntime) -> bool:
        state = self._state[lane.world_index]
        return state in (_Lane.OWED, _Lane.CHECK) or (
            state is _Lane.DEAD and lane.state is RuntimeState.READY
        )

    def _lane_secrets(self, lane: EnvironmentRuntime) -> dict[str, tuple[str, str]]:
        """What `lane`'s failure text is cleaned of: the injected secrets and the agent's own (`_with_agent_values`)."""
        lanes = self._lanes
        return _with_agent_values(
            lanes.secrets,
            None if self._source is None else lanes.provider.agent_process(lane),
            lane,
        )

    def _failure(self, lane: EnvironmentRuntime) -> str:
        """The exception being handled, as a log would show it, without a secret the agent was started with."""
        return redact(traceback.format_exc(), self._lane_secrets(lane))

    async def _reprovision(self, lane: EnvironmentRuntime) -> None:
        # The provider rebuilds only a world it believes unhealthy, and a reset that raised left the state as it was.
        lane.state = RuntimeState.UNHEALTHY
        lanes = self._lanes
        await lanes.provider.provision(
            load_bundle_v2(lanes.bundle),
            source=self._source,
            bundle_dir=lanes.bundle,
            work_directory=lanes.work,
            instances=self.lane_count,
        )

    async def _fresh(self, lane: EnvironmentRuntime, contract: AgentContract) -> Any:
        return await fresh_world(
            self._lanes.provider, self._lanes.factory, lane, contract, self._lanes.work
        )

    def _run(
        self,
        lane: EnvironmentRuntime,
        work: Callable[[], Awaitable[Any]],
        *,
        then: _Lane,
        wait: bool = True,
    ) -> Any:
        """`work()`, a provider job on `lane`, run on the provider's loop on its turn: jobs never overlap, and the lane
        timeout runs from when this one has the turn. The provider's jobs run in worker threads that nothing can stop, so
        a job that outlives the timeout moves its lane to `LATE` and keeps the turn until it has really ended, when the
        lane moves to `then`; its caller gets `_JobTimedOut`. `_TurnRefused` when a late job holds the turn, or any job
        does and `wait` is false: this job did not run."""
        with self._changed:
            while self._busy:
                if not wait or _Lane.LATE in self._state.values():
                    raise _TurnRefused
                self._changed.wait()
            self._busy = True
        settled = []

        def ended(_: Any = None) -> None:
            """The job has ended: the turn is free, and a lane it had left late is judged. Once, by whichever of the job's
            done callback and this call (on seeing it done) comes first."""
            with self._changed:
                if settled:
                    return
                settled.append(True)
                self._busy = False
                if self._state[lane.world_index] is _Lane.LATE:
                    self._move(lane, _Lane.LATE, then)
                self._changed.notify_all()

        try:
            job = asyncio.run_coroutine_threadsafe(work(), self._loop)
        except BaseException:  # a job that cannot start never holds the turn
            ended()
            raise
        job.add_done_callback(ended)
        concurrent.futures.wait([job], timeout=self._timeout)
        with self._changed:
            if not job.done():  # checked under the lock `ended` takes, so the lane is late only while its job runs
                self._move(lane, self._state[lane.world_index], _Lane.LATE)
                raise _JobTimedOut
            ended()  # not left to the callback, which may run after this returns: the turn is free as the caller goes on
        return job.result()

    def grade(self, episode: Episode) -> Decision:
        """The episode's terminal decision, stamped with what it scored. Its lane goes back only once it is graded: a
        grader that raised leaves the episode held and gradable again (until `/delete` or expiry), and an episode whose
        lane is no longer its own is refused, never graded off a lane another episode may be playing on."""
        from .cua_rl_lane import CuaEpisode

        if isinstance(episode, CuaEpisode):
            decision = episode.grade()
            episode.close()
            return decision
        trial = episode.door
        if not isinstance(trial, _LaneTrial):
            raise ValueError(
                f"episode {episode.episode_id} was not opened by these releases"
            )
        if not trial.lease.held:
            raise RuntimeError(
                f"episode {episode.episode_id} was released: its lane is not its own to grade"
            )
        episode.freeze()  # no action may land while the log is read
        if failed := _our_failures(trial):
            # A trainer's model is the agent here, so the tools service and the door are ours: an answer they did not give
            # is no behaviour of the model's to score. (`grade_trial` keeps passing `decide` its `world_failures`, as every
            # grader must; the tools service not answering is the one failure it counts as the agent's own world.)
            decision = Decision(
                Status.ERRORED, ENVIRONMENT_FAILED, "; ".join(failed), trial.provenance
            )
        else:
            decision = grade_trial(episode, self._judge, self._joint_judge)
        trial.episode_log_snapshot = snapshot_episode_log(episode)
        episode.close()
        return decision


def _our_failures(trial: _LaneTrial) -> list[str]:
    """Why the trial's lane failed the agent's calls, from the action log: the door failing on one (`world_failed`), or
    the lane's tools service not answering it. Empty when none did."""
    return [
        f"our lane failed on the agent's {row.get('name') or row.get('action')} call, so this trial cannot be graded"
        for row in trial.door.log.rows()
        if world_failed(row)
        or (
            (row.get("actor_id") or AGENT) == AGENT
            and row.get("outcome") == "faulted"
            and row.get("refusal_code") == UPSTREAM_UNREACHABLE
        )
    ]


def _unplayable(
    proof: Mapping[str, Any] | None,
    scenario: Scenario,
    drivable: Mapping[str, str | None],
) -> str:
    """Why a scenario is not served: its build proof is not one that says its reference can run, or its solution plays a
    tool a trainer cannot drive. Empty when it is served.

    Served is `proved` (the reference ran), or kept as written because the proof's lane had no endpoint for a tool of the
    reference solution (`solution_assumed`: a runtime-owned tool, which `drivable` says a trainer's lane can run). Every
    other way of being kept as written (`prove.Proof.kept_as_written`: a model's judgment of the case, a case that
    predates a rule, controls no lane ran, a case only a judge grades, a proof left to the runtime) says nothing of the
    reference running, so it is not a task whose reward means anything."""
    state, why = proof_status(proof)
    if state == "not proved":
        return f"{state}: {why}"
    code = str((proof or {}).get("blocked_reason") or "")
    if state == "kept as written" and code != str(BlockedReason.SOLUTION_ASSUMED):
        return f"{state} for {code or 'no recorded reason'}, which does not say its reference can run: {why}"
    stuck = {
        str(step.tool): drivable.get(str(step.tool), "it is not a tool of this agent")
        for step in scenario.solution
        if drivable.get(str(step.tool), "it is not a tool of this agent") is not None
    }
    return (
        "its solution needs "
        + "; ".join(f"{tool} ({reason})" for tool, reason in sorted(stuck.items()))
        if stuck
        else ""
    )


def _classify_unserved_from(
    scenarios: Mapping[str, Scenario],
    proofs: Mapping[str, Mapping[str, Any]],
    drivable: Mapping[str, str | None],
) -> dict[str, str]:
    unserved: dict[str, str] = {}
    for key, scenario in scenarios.items():
        if why := _unplayable(proofs.get(key), scenario, drivable):
            unserved[key] = why
    return unserved


def _published_tools_from(contract: AgentContract, drivable: Mapping[str, str | None]) -> dict[str, Any]:
    catalogue = _LaneCatalogue(contract, drivable, speaks=False)
    return {
        "tools": ors_tools_response(catalogue.published())["tools"],
        "speech_tool": speech_tool_name(contract.tool_names()),
    }


def certified_bundle(root: Path) -> Path:
    """The sealed bundle the certificate under ``root`` is for. A build has it only as the copy its validation froze
    (``generic-harness/certified-bundle``) until a later step copies that to ``environment-bundle``, so the frozen copy
    is read when there is one, and ``environment-bundle`` otherwise."""
    frozen = root / CERTIFICATIONS / "certified-bundle"
    return frozen if (frozen / BUNDLE_V2_MANIFEST).is_file() else root / BUNDLE


def rl_serve_payload(root: Path, drivable: Mapping[str, str | None]) -> dict[str, Any]:
    """Build the pre-session ``rl-serve.json`` payload from ``root`` and a live ``drivable`` map."""
    bundle = certified_bundle(root)
    manifest = load_bundle_v2(bundle)
    contract = AgentContract.model_validate_json((bundle / "contract.json").read_text(encoding="utf-8"))
    scenarios = {proof_key(one): one for one in load_scenarios(root)}
    proofs = load_shown_proofs(root)
    return {
        "version": 1,
        "bundle_digest": manifest.digest,
        "unserved": _classify_unserved_from(scenarios, proofs, drivable),
        "published_tools": _published_tools_from(contract, drivable),
    }
