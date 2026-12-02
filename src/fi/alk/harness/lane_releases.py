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
back unhealthy is marked unsound and re-provisioned once; the create answers `environment_failed` (with `Retry-After`), and
a sandbox with no sound lane left answers `lanes_unavailable`. A lane failing is ours, never a trainer's reward (`grade`).

The provider runs one job at a time, always. Its jobs run in worker threads that a timeout cannot stop, so a job that
outlives the lane timeout (timed from when it got the turn, not from when its create asked) keeps the provider's turn until
it has really ended: its create is answered and its lane marked failed, but no other reset or re-provision starts beside
it. A create that needs the turn while a late job holds it, or that is waiting when a job goes late, is refused at once
(`lanes_busy`) with its lane back in the pool untouched: only the lane whose own job timed out is failed. The late lane is
judged when that job ends (`_mend`, on the next lease): back in the pool when it ended ready and healthy.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import shutil
import threading
import traceback
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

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
from .bundle_v2 import BundleV2Error, RuntimeKindV2, load_bundle_v2
from .catalogue import Catalogue, load_catalogue
from .certification import GenericHarnessArtifactStore
from .chat_call_runner import _tools, chat_door, handler_child_at, service_actions, tool_world
from .contract import AgentContract
from .episode_customer import CustomerTimeout
from .episode_driver import Episode, PublicTool
from .handler_child import HandlerChannel, HandlerChild
from .hosted_entrypoint import ProcessWorldFactory
from .judge import judge_sub_goal
from .live_proof import fresh_world, set_up
from .ors_adapter import OrsError
from .process_runtime import EnvironmentRuntime, ProcessRuntimeProvider, RuntimeState, hosted_user_resolution
from .proofs import load_shown_proofs, proof_key, proof_status
from .prove import BlockedReason
from .releases import ReleaseError
from .scenario import Scenario
from .scenario_tools import load_scenarios
from .terminal_verdict import Decision, Status
from .tool_certification import drivable_tools
from .world_door import AGENT, UPSTREAM_UNREACHABLE, ToolCall, world_action, world_failed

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
    return OrsError(503, detail, code=LANES_BUSY, headers={"Retry-After": str(RETRY_AFTER_SECONDS)})


class _TurnHeldLate(Exception):
    """The provider's turn is held by a job that outlived its timeout: the job asked for did not run."""


class _JobTimedOut(Exception):
    """The job asked for got the provider's turn and outlived the timeout. Ours alone: a `TimeoutError` out of the job
    itself is an ordinary failure of it."""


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


def redact(text: str, secrets: Mapping[str, tuple[str, str]] | None) -> str:
    """`text` without the injected secret values, as a hosted run's diagnostics are cleaned (`sanitize_diagnostic`). A failed
    process's own output reaches a failure's text, and it may print what it was handed."""
    if not secrets:
        return text
    return sanitize_diagnostic(text, {alias: value for alias, (_, value) in secrets.items()}, limit=max(8192, 4 * len(text)))


def declare_resources(work: Path, *, meminfo: Path = Path("/proc/meminfo")) -> None:
    """Declare this machine's size in `work/job.json`, as admission's fallback reads it, unless the work directory has one.

    A sandbox VM (E2B) shows no cgroup CPU or memory limit, so admission has nothing observed and, without a declared bound
    too, refuses every lane (`resource_capacity_unknown`). The VM's own CPUs and `MemTotal` are the bound there. Where
    `meminfo` cannot be read nothing is declared, and admission still refuses what it cannot bound."""
    path = work / "job.json"
    if path.exists():
        return
    try:
        total_kb = next(int(line.split()[1]) for line in meminfo.read_text(encoding="utf-8").splitlines() if line.startswith("MemTotal:"))
    except (OSError, StopIteration, ValueError, IndexError):
        return
    work.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"runtime": {"cpu_units": os.cpu_count() or 1, "memory_mb": total_kb // 1024}}), encoding="utf-8")


def default_lane_timeout(manifest: Any) -> float:
    """The lane timeout of a bundle: its slowest readiness probe, and a margin, but never under `LANE_TIMEOUT_SECONDS`."""
    slowest = max((float(probe.timeout_seconds) for probe in manifest.readiness), default=0.0)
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
        raise ReleaseError("bundle_compose", "a compose app has no world a trainer could play on")
    declare_resources(work)
    # Inside the runtime's own work directory, as certification lays it: per-user isolation lets declared users pass
    # through that directory only.
    bundle = Path(shutil.copytree(bundle_root / BUNDLE, work / "bundle", symlinks=True))
    secrets_file = work / "secrets.json"
    where: dict[str, Any] = {}
    try:
        if secrets:
            descriptor = os.open(secrets_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump({alias: value for alias, (_, value) in secrets.items()}, handle)
            where["secrets_path"] = secrets_file
        provider = ProcessRuntimeProvider(
            secret_purpose_map={alias: purpose for alias, (purpose, _) in (secrets or {}).items()},
            **where,
            **hosted_user_resolution(),
        )
        runtimes = await provider.provision(manifest, source=source, bundle_dir=bundle, work_directory=work, instances=instances)
    finally:
        secrets_file.unlink(missing_ok=True)  # the provider deletes it on load; this is for a write or provision that never got there
    return Lanes(provider, runtimes, ProcessWorldFactory(work, bundle), work, bundle, dict(secrets or {}))


class _LaneCatalogue:
    """The tools an episode publishes: those a trainer can drive, plus the speech tool when it serves customers."""

    def __init__(self, contract: AgentContract, drivable: Mapping[str, str | None], *, speaks: bool) -> None:
        typed = {one["name"]: one for one in _tools(contract)}
        names = [name for name in typed if drivable.get(name, "") is None]
        entries = {name: contract.entry_for(name) for name in names}
        published = [PublicTool(name, typed[name]["description"], typed[name]["parameters"]) for name in names]
        # A route is often named otherwise than its tool (`<tool>` -> `<resource>.get`): the door names a call by it.
        self._actions = {
            name: world_action(entry.endpoint) for name, entry in entries.items() if entry and entry.endpoint.strip("/")
        }
        self._effects = {name: entry.effect for name, entry in entries.items() if entry}
        # What a service tool's route is called with: the door forwards it as it came.
        self.methods = {name: entry.method.upper() for name, entry in entries.items() if entry and entry.mode == "service"}
        self.speech_tool: str | None = None
        if speaks:
            self.speech_tool = speech_tool_name(contract.tool_names())
            published.append(PublicTool(self.speech_tool, _SPEECH_DESCRIPTION, _SPEECH_SCHEMA))
        self._published = tuple(published)

    def published(self) -> Sequence[PublicTool]:
        return self._published

    def world_action(self, tool: str) -> str:
        return self._actions.get(tool, tool)

    def effect(self, tool: str) -> str:
        return self._effects.get(tool, "")


@dataclass(frozen=True)
class _BuiltEnvironment:
    """One built environment, verified on load and ready to open episodes from."""

    name: str
    contract: AgentContract
    tools: _LaneCatalogue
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


class _Lease:
    """What one episode holds: a lane and the handler child that runs its sealed handlers. Given back once."""

    def __init__(self, lanes: queue.Queue[EnvironmentRuntime], lane: EnvironmentRuntime) -> None:
        self.lane = lane
        self.child: HandlerChild | None = None
        self.sound = True
        self._lanes = lanes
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
                self._lanes.put(self.lane)


class _LaneTrial(_Trial):
    """An episode's door over the lane's world: the tools run in `world`, the checks read the hosted world."""

    def __init__(self, *args: Any, methods: Mapping[str, str], lease: _Lease, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._methods = methods
        # The lane this trial's world is on: grading reads it only while it is still this episode's.
        self.lease = lease

    def enter(self, call: ToolCall) -> Any:
        # The call as the hosted chat lane makes it: named by the agent's own tool, with the route's own method.
        return super().enter(replace(call, name=call.tool or call.name, method=self._methods.get(call.tool, call.method)))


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
        customer: CustomerFactory | None = None,
        lane_timeout: float | None = None,
    ) -> None:
        self._judge = judge
        self._customer = customer
        self._lanes = lanes
        self._source = None if source is None else Path(source)
        # None until the bundle is read (`_load`): its readiness probes set the default.
        override = os.environ.get(LANE_TIMEOUT_ENV) if lane_timeout is None else lane_timeout
        self._timeout: float | None = None if override is None else float(override)
        self._pool: queue.Queue[EnvironmentRuntime] = queue.Queue()
        for lane in lanes.runtimes:
            self._pool.put(lane)
        # The lanes (by `world_index`) that failed and were not brought back; `_recover` takes turns over it and the pool.
        self._failed: set[int] = set()
        # Of those, the lanes whose reset outlived the timeout: the provider's job on them was left running, and the lane is
        # judged when it ends.
        self._late: set[int] = set()
        # And the lanes whose re-provision was refused behind another lane's late job: not late themselves (whatever their
        # state reads), and owed that re-provision once the turn is free.
        self._owed: set[int] = set()
        self._settle_lock = threading.Lock()
        # The provider's own calls are one at a time (`ProcessRuntimeProvider` is not reentrant) and run on one loop.
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="lane-releases", daemon=True)
        self._thread.start()
        # Who holds the turn: `_running` while a job does, `_overdue` once that job outlived its timeout. Set on the loop.
        self._turn_changed = asyncio.Condition()
        self._running = False
        self._overdue = False
        self._mend_lock = threading.Lock()
        try:
            self._releases = {name: self._load(Path(bundle_root), name, roster)}
        except BaseException:
            self.close()
            raise

    def _load(self, root: Path, name: str, roster: Mapping[str, str] | None) -> _BuiltEnvironment:
        try:
            manifest = load_bundle_v2(root / BUNDLE)
            contract = AgentContract.model_validate_json((root / BUNDLE / "contract.json").read_text(encoding="utf-8"))
            report = GenericHarnessArtifactStore(root / CERTIFICATIONS).read_tool_certification()
        except (BundleV2Error, OSError, ValueError) as exc:
            raise ReleaseError("bundle_unreadable", f"{type(exc).__name__}: {exc}"[:500]) from exc
        if self._timeout is None:
            self._timeout = default_lane_timeout(manifest)
        endpoints = self._lanes.runtimes[0].endpoints
        drivable = drivable_tools(contract, report, endpoints)
        scenarios = {proof_key(one): one for one in load_scenarios(root)}
        proofs = load_shown_proofs(root)
        unserved: dict[str, str] = {}
        for key, scenario in scenarios.items():
            if why := _unplayable(proofs.get(key), scenario, drivable):
                unserved[key] = why
        if roster is None:
            split = plan([Task(key, category(one.use_case)) for key, one in scenarios.items()], {}, seed=name).splits
        else:
            # A roster that disagrees with the suite is a Platform/sandbox mismatch, never served around.
            if unknown := sorted(set(roster) - set(scenarios)):
                raise ReleaseError("roster_mismatch", f"roster names scenarios not in the suite: {unknown}")
            if bad := sorted({one for one in roster.values() if one not in (TRAIN, TEST)}):
                raise ReleaseError("roster_mismatch", f"roster names unknown splits: {bad}")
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

    def open_episode(self, environment: str, *, split: str | None, index: int | None, task: str | None) -> Episode:
        built, task = self._task(environment, split, index, task)
        scenario, prompt = playable(
            task, built.scenarios[task], {one.name for one in built.tools.published()}, customer=self._customer is not None
        )
        lease = self._lease()
        try:
            return self._open(built, task, scenario, prompt, lease)
        except BaseException:
            lease.release()
            if not lease.sound:
                self._recover(lease.lane)
            raise

    def _lease(self) -> _Lease:
        """A free lane, now or never: a create that waited would hold a thread of the shared pool the lane holder's own
        calls need."""
        try:
            return _Lease(self._pool, self._pool.get_nowait())
        except queue.Empty:
            pass
        if self._failed:
            self._mend()  # one at a time: a create that finds one under way does not wait for it
            try:
                return _Lease(self._pool, self._pool.get_nowait())
            except queue.Empty:
                pass
        # A provider job still running (a reset that outlived its timeout) may yet give its lane back: not lost.
        if len(self._failed) >= self.lane_count and not self._running and not self._mend_lock.locked():
            raise OrsError(503, "no runtime lane of this sandbox is usable", code=LANES_UNAVAILABLE)
        raise _busy("every runtime lane is busy; try again")

    def _open(self, built: _BuiltEnvironment, task: str, scenario: Scenario, prompt: str, lease: _Lease) -> Episode:
        lane, lanes = lease.lane, self._lanes
        try:
            world = self._run(lambda: self._fresh(lane, built.contract))
            healthy = lane.state is RuntimeState.READY
        except _TurnHeldLate:
            # The reset never ran: the lane is as it was and goes back to the pool; the trainer retries.
            raise _busy("the runtime is still finishing an earlier job; try again") from None
        except Exception as exc:  # noqa: BLE001 - a reset that raised or hung, or a world that would not open on the lane
            logger.warning("runtime lane %s: reset failed\n%s", lane.runtime_id, self._failure())
            if isinstance(exc, _JobTimedOut):
                self._late.add(lane.world_index)
            healthy = False
        if not healthy:
            lease.sound = False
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
        # Under per-user isolation the handlers, and the agent code they import, run in a child of their own.
        lease.child = handler_child_at(lanes.bundle, self._source, lanes.work, lane)
        tools = tool_world(
            lanes.bundle, built.contract, lane, self._source, None if lease.child is None else HandlerChannel(lease.child.sock)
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
        )
        customer = (
            None
            if self._customer is None
            else open_customer(self._customer, task, scenario, built.contract, built.simulator_root)
        )
        try:
            return Episode(
                episode_id=uuid.uuid4().hex,
                prompt=prompt,
                door=trial,  # type: ignore[arg-type]  # door-shaped, plus the trial
                catalogue=built.tools,
                customer=customer,
                speech_tool=speech or SPEECH_TOOL,
                cleanup=lease.release,
            )
        except CustomerTimeout as exc:  # the opening line: the lane is sound and goes back to the pool
            raise OrsError(
                503,
                f"{task}: the simulated customer did not open the conversation",
                code=ENVIRONMENT_FAILED,
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            ) from exc

    def _recover(self, lane: EnvironmentRuntime) -> None:
        """One re-provision of a lane that did not come back from its reset. Brought back (ready again), it is offered
        again; otherwise it is dropped for good, and so is any other failed lane the same reconcile did not mend. A lane
        whose reset is still running is left to it: `_mend` judges the lane once that job ends."""
        if lane.world_index not in self._late:
            try:
                self._run(lambda: self._reprovision(lane))
            except _TurnHeldLate:
                # Not run: owed, for `_mend` to do once the late job ends.
                self._owed.add(lane.world_index)
            except Exception:  # noqa: BLE001 - a lane that cannot be rebuilt stays dropped
                logger.warning("runtime lane %s: re-provision failed\n%s", lane.runtime_id, self._failure())
        with self._settle_lock:
            self._failed.add(lane.world_index)
        for one in self._lanes.runtimes:
            if one.world_index in self._failed and one.state is RuntimeState.READY:
                if one.world_index not in self._late and one.world_index not in self._owed:
                    self._restore(one)

    def _restore(self, lane: EnvironmentRuntime) -> None:
        """A failed lane that is sound again goes back to the pool, once."""
        with self._settle_lock:
            if lane.world_index in self._failed:
                self._failed.discard(lane.world_index)
                self._late.discard(lane.world_index)
                self._owed.discard(lane.world_index)
                self._pool.put(lane)

    def _mend(self) -> None:
        """Judge the failed lanes whose provider job has ended, as a lease finds the pool empty: a lane that is ready and
        healthy again goes back to the pool, one whose late reset left it unhealthy, or whose re-provision is owed, gets the
        one re-provision a failed lane gets. Nothing while a job is running (its lane's state is not settled until it ends),
        nothing while another mend is under way. Each lane's probe or re-provision has the lane timeout to itself, so a mend
        is bounded by that times the lanes, and a probe that outlives it holds the turn, which ends the mend."""
        if self._running or not self._mend_lock.acquire(blocking=False):
            return
        try:
            lanes = self._lanes
            for lane in lanes.runtimes:
                if lane.world_index not in self._failed:
                    continue
                if self._take(self._owed, lane.world_index) or (
                    lane.state is not RuntimeState.READY and self._take(self._late, lane.world_index)
                ):
                    self._recover(lane)
                    continue
                if lane.state is not RuntimeState.READY:
                    continue
                try:
                    sound = self._run(lambda: lanes.provider.healthy(lane, work_directory=lanes.work))
                except _TurnHeldLate:
                    return
                except Exception:  # noqa: BLE001 - a lane that cannot be probed stays out
                    logger.warning("runtime lane %s: health check failed\n%s", lane.runtime_id, self._failure())
                    sound = False
                if sound:
                    self._restore(lane)
        finally:
            self._mend_lock.release()

    def _failure(self) -> str:
        """The exception being handled, as a log would show it, without a secret the agent was started with."""
        return redact(traceback.format_exc(), self._lanes.secrets)

    def _take(self, marked: set[int], world_index: int) -> bool:
        """Whether the lane was in `marked` (owed a judgement), now taken: once, whoever asks."""
        with self._settle_lock:
            owed = world_index in marked
            marked.discard(world_index)
            return owed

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
        return await fresh_world(self._lanes.provider, self._lanes.factory, lane, contract, self._lanes.work)

    async def _turn(self, work: Callable[[], Awaitable[Any]], timeout: float) -> Any:
        """`work()` on the provider's turn, one job at a time. Its timeout runs from when it has the turn. The provider's
        jobs run in worker threads that a cancel cannot stop, so a job that outlives its timeout keeps the turn until it has
        really ended, and everyone asking meanwhile (or already waiting) is refused with `_TurnHeldLate`."""
        async with self._turn_changed:
            await self._turn_changed.wait_for(lambda: not self._running or self._overdue)
            if self._overdue:
                raise _TurnHeldLate
            job = asyncio.ensure_future(work())  # before the turn is taken: a job that cannot start never holds it
            self._running = True
        try:
            await asyncio.wait({job}, timeout=timeout)
            if not job.done():
                async with self._turn_changed:
                    self._overdue = True
                    self._turn_changed.notify_all()
                raise _JobTimedOut
            return job.result()
        finally:
            # A job still running (timed out, or its caller cancelled) gives the turn back when it has ended.
            if job.done():
                await self._give_back(job)
            else:
                asyncio.ensure_future(self._give_back(job))

    async def _give_back(self, job: asyncio.Future) -> None:
        await asyncio.gather(job, return_exceptions=True)
        async with self._turn_changed:
            self._running = self._overdue = False
            self._turn_changed.notify_all()

    def _run(self, work: Callable[[], Awaitable[Any]], timeout: float | None = None) -> Any:
        """`work()` on the provider's loop: `_JobTimedOut` when it outlives `timeout` (the lane timeout by default), which
        does not stop it (see `_turn`); `_TurnHeldLate` when it could not start for a job that has."""
        future: Future = asyncio.run_coroutine_threadsafe(self._turn(work, self._timeout if timeout is None else timeout), self._loop)
        try:
            return future.result()
        except BaseException:
            future.cancel()
            raise

    def grade(self, episode: Episode) -> Decision:
        """The episode's terminal decision, stamped with what it scored. Its lane goes back only once it is graded: a
        grader that raised leaves the episode held and gradable again (until `/delete` or expiry), and an episode whose
        lane is no longer its own is refused, never graded off a lane another episode may be playing on."""
        trial = episode.door
        if not isinstance(trial, _LaneTrial):
            raise ValueError(f"episode {episode.episode_id} was not opened by these releases")
        if not trial.lease.held:
            raise RuntimeError(f"episode {episode.episode_id} was released: its lane is not its own to grade")
        episode.freeze()  # no action may land while the log is read
        if failed := _our_failures(trial):
            # A trainer's model is the agent here, so the tools service and the door are ours: an answer they did not give
            # is no behaviour of the model's to score. (`grade_trial` keeps passing `decide` its `world_failures`, as every
            # grader must; the tools service not answering is the one failure it counts as the agent's own world.)
            decision = Decision(Status.ERRORED, ENVIRONMENT_FAILED, "; ".join(failed), trial.provenance)
        else:
            decision = grade_trial(episode, self._judge)
        episode.release()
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


def _unplayable(proof: Mapping[str, Any] | None, scenario: Scenario, drivable: Mapping[str, str | None]) -> str:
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
    return "its solution needs " + "; ".join(f"{tool} ({reason})" for tool, reason in sorted(stuck.items())) if stuck else ""
