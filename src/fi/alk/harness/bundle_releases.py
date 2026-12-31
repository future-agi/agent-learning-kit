"""Real sealed releases, served to an external trainer one episode at a time (T28, T32).

`ors_routes.Releases` over a sealed environment release and the suite release sealed against it.
Every piece is the one sealing and the hosted chat lane already use, so a reward means what a
hosted verdict means:

* **World.** `prove.prepared` restores a fresh in-memory copy of the policy-applied world, runs the
  scenario's setup and ready, and clears the setup's own calls. Its refusals refuse the task.
* **Door.** `chat_call_runner.chat_door`, the hosted chat lane's real `WorldDoor` over the world's
  own handlers, with the scenario's faults and an in-memory action log. Permission, idempotency
  and faults are that door's, unchanged.
* **Customer.** With a customer factory, each episode has a simulated person built as the hosted chat lane
  builds one (`conversation.customer_stage`: the suite's sealed simulator prompt, the scenario's persona). The
  person speaks first, and the trainer talks to them through the episode's speech tool, which the door delivers
  without touching the world. What was said is the episode's transcript, which grading hands the judge.
* **Grade.** Each sub-goal's check through `checks.run_check`, judged ones through an injected
  judge, then `terminal_verdict.decide` fed what the chat lane feeds it from the action log:
  `world_failure_notices`, `duplicate_commits` and the faults that never took effect.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Sequence

from fi.alk.splits import TEST, TRAIN

from .actors import without_actors
from .call_runner import (
    duplicate_commits,
    fault_notices,
    unmeasured_reasons,
    world_failure_notices,
    world_failure_reasons,
)
from .catalogue import Catalogue, load_catalogue
from .chat_call_runner import chat_door
from .checks import reference_of, run_check, takes_reference
from .contract import AgentContract
from .episode_driver import Customer, EndReason, Episode, PublicTool, default_step_limit
from .folder import read_folder
from .hosted_scheduler import JUDGE_MODE_ENV, SubGoalResult
from .job import actors_on, current_actors_switch
from .joint_judge import OFF_SCRIPT, OFF_SCRIPT_CAUSED
from .judge import INCONCLUSIVE, UNMEASURED, judge_sub_goal
from .ors_adapter import Split, SplitType, is_train_split
from .prove import executes, has_actors, prepared
from .releases import (
    WORLD,
    ReleaseError,
    ToolDefinition,
    apply_policy_profile,
    load_agent_brief,
    load_environment_release,
    load_policy,
    load_suite_release,
    load_tools,
)
from .reward_weighting import (
    BASELINE_UNREADABLE,
    COMPUTATION_FAILED,
    TRAIN_ONLY,
    Term,
    no_value,
    terms_at_open,
    weighted_reward,
)
from .scenario import Scenario
from .simulator import SIMULATOR
from .suite_splits import split_suite
from .terminal_verdict import Decision, Status, core_sub_goals, decide, off_script_view, task_results
from .world.runtime import Call, GeneratedWorld, settled
from .world.snapshot import restore
from .world_door import Outcome, ToolCall, routed_faults

# `judge(goal, world, calls, *, messages, scenario) -> (held, why)`, sync or async: `judge_sub_goal`'s shape.
Judge = Callable[..., Any]

# Builds one episode's simulated person: `StageCustomer.for_scenario` in production, a script in a test.
# `world_root` is the folder holding the suite's sealed `simulator_prompt.md`.
CustomerFactory = Callable[..., Customer]

_log = logging.getLogger(__name__)

_SPLIT_TYPES = {"train": SplitType.TRAIN, "test": SplitType.TEST}
SPEECH_TOOL = "say"
_SPEECH_DESCRIPTION = "Say something to the customer you are helping. Their answer comes back as the result."
_SPEECH_SCHEMA = {
    "type": "object",
    "properties": {"message": {"type": "string", "description": "What to say to the customer."}},
    "required": ["message"],
}
_NO_WORDS = "this episode has no conversation, so what the agent said cannot be judged"


class TaskUnavailable(ValueError):
    """The task exists but cannot be served as a real episode here. A ValueError so the routes answer 400."""


def speech_tool_name(taken: Collection[str]) -> str:
    """The speech tool's name. Not a world action, so its name moves rather than shadow one of `taken`."""
    name = SPEECH_TOOL
    while name in taken:
        name += "_"
    return name


@dataclass(frozen=True)
class _Release:
    """One verified environment and the suite sealed against it, ready to open worlds from."""

    name: str
    world_root: Path
    # The tools every world restored from `world_root` executes: its handlers and bindings are the snapshot's.
    tools: _Catalogue
    catalogue: Catalogue
    # The agent contract and the folder with the simulator prompt, as a hosted bundle carries them (see `_load`).
    contract: AgentContract
    simulator_root: Path
    scenarios: Mapping[str, Scenario]
    # Scenario key -> split name: every task that is served, and no other.
    splits: Mapping[str, str]
    # The sealed releases by name and digest: the digests pin the world, the checks and the sub-goals.
    identity: Mapping[str, Any]
    # The environment's brief for its agent ("" when the release carries none): served with the tool listing.
    agent_brief: str = ""
    # Whether that brief is closed with the world's clock: there is a brief and the world keeps a clock table.
    clocked: bool = False


def _world_clock(world: Any) -> str:
    """What the world's clock table reads; only asked of a world that keeps one."""
    rows = world.store.records("clock")  # the store's own reader: a document store refuses a SELECT
    return str((rows[0] if rows else {}).get("now") or "").strip()


def _brief_with_clock(brief: str, now: str) -> str:
    """The brief closed with its world's date and time, which no tool returns; no brief stays ""."""
    if not brief or not now:
        return brief
    return f"{brief}\n\nThe systems' clock reads {now}. Judge every date and time by that clock, never by your own."


class _Catalogue:
    """The tools an episode publishes: only those its own world executes, plus the speech tool when it serves customers."""

    def __init__(self, tools: Sequence[ToolDefinition], world: GeneratedWorld, *, speaks: bool = False) -> None:
        runs = [one for one in tools if one.name in world.handlers and executes(world, one.name)]
        # Writes the world would only acknowledge: a trainer calling one is told it worked while nothing changes.
        self.hollow_writes = sorted({one.name for one in tools if one.mutates_state} - {one.name for one in runs})
        self._effects = {one.name: "write" if one.mutates_state else "read" for one in runs}
        published = [PublicTool(one.name, one.description, one.parameters) for one in runs]
        # A tool of the release, run or not, keeps its name.
        taken = {one.name for one in tools} | set(world.handlers)
        self.speech_tool: str | None = None
        if speaks:
            self.speech_tool = speech_tool_name(taken)
            published.append(PublicTool(self.speech_tool, _SPEECH_DESCRIPTION, _SPEECH_SCHEMA))
        self._published = tuple(published)

    def published(self) -> Sequence[PublicTool]:
        return self._published

    def world_action(self, tool: str) -> str:
        # A generated world's handlers are named by tool, as the hosted chat lane names a call with no route.
        return tool

    def effect(self, tool: str) -> str:
        return self._effects.get(tool, "")


class _Trial:
    """One episode's world behind the hosted chat lane's door, and what grading needs about it.

    It is the episode's `door`, so the trial lives and dies with the episode: no registry to leak. `world` is where
    the door's calls run and are recorded; `checked` is the world the checks read, the same one unless the tools run
    in another handle on the same state. `door` is the one given, else the chat lane's over `world`'s own handlers.
    """

    def __init__(
        self,
        scenario: Scenario,
        world: GeneratedWorld,
        catalogue: Catalogue,
        speech_tool: str | None = None,
        provenance: Mapping[str, Any] | None = None,
        *,
        checked: Any = None,
        door: Callable[[list[Any]], Any] | None = None,
        user_built: bool = False,
        clock: str = "",
    ) -> None:
        self.scenario = scenario
        # What this trial plays: the releases by digest, the task and its split. Stamped on its grade.
        self.provenance = dict(provenance or {})
        self.speech_tool = speech_tool
        self.world = world
        # The world's date and time after the scenario's setup ran, for the agent brief.
        self.clock = clock
        self.checked = world if checked is None else checked
        self.catalogue = catalogue
        self.faults = routed_faults([one.model_dump(mode="json") for one in scenario.faults], None)
        self.door = chat_door(world, None, {}, self.faults) if door is None else door(self.faults)
        self.user_built = bool(user_built)
        self.sub_goal_reasons: dict[str, str] | None = None
        self.episode_log_snapshot: dict[str, Any] | None = None
        # Set by `arm_weighted_reward` when the session asked for the weighted reward: the roles and weights read off
        # the opening state, or why there is none ("train_only", "baseline_unreadable").
        self.reward_terms: tuple[Term, ...] | None = None
        self.reward_unavailable: str = ""
        # A check reading `world.events` reads this trial's action log, as a hosted world's does.
        self.checked.events = lambda actor_id=None, outcome=None: self.door.events(actor_id, outcome)

    def enter(self, call: ToolCall) -> Outcome:
        if call.tool == self.speech_tool:
            # Words to the customer, not a world action: delivered here, so no world call, action-log row or fault
            # is made of them. The episode keeps them in its transcript, which is what grading reads as the conversation.
            return Outcome("committed", 200)
        outcome = self.door.enter(call)
        # What `HostedChatTarget._world_call` records when a fault held the call, so checks read the same calls.
        if outcome.fault is not None:
            if outcome.fault.get("mode") == "timeout_after_commit":
                if self.world.calls:
                    self.world.calls[-1].error = "response_lost"
            else:
                self.world._record(
                    Call(
                        name=call.name,
                        arguments=dict(call.arguments or {}),
                        result=None,
                        ok=False,
                        error=str(outcome.fault.get("mode") or "faulted"),
                    )
                )
        return outcome


def _shared_across_splits(scenarios: Mapping[str, Scenario], splits: Mapping[str, str]) -> list[list[str]]:
    """Groups of tasks that are the same task (instruction and reference solution) but sit in different splits."""
    same: dict[str, list[str]] = {}
    for key, scenario in scenarios.items():
        if key in splits:
            task = json.dumps([scenario.instruction, [step.model_dump(mode="json") for step in scenario.solution]], sort_keys=True)
            same.setdefault(task, []).append(key)
    return [sorted(keys) for keys in same.values() if len({splits[key] for key in keys}) > 1]


def playable(
    task: str, scenario: Scenario, published: Collection[str], *, customer: bool
) -> tuple[Scenario, str]:
    """The scenario as a trainer episode plays it, and the prompt the episode opens with ("" when a customer opens
    the conversation); TaskUnavailable when the task cannot be served as an episode here."""
    if not actors_on(current_actors_switch()):
        # As sealing proved it and a run plays it with actors off: no actor, pre-run, first speaker or fault.
        scenario = without_actors(scenario)
    if has_actors(scenario):
        raise TaskUnavailable(f"{task}: its actors cannot act in a trainer episode yet")
    if getattr(scenario, "starts_with", None) is not None:
        # The hosted path invokes such an agent once with the event and plays no person; nothing delivers
        # that event to a trainer yet, and a simulated customer here would be a person who is not there.
        raise TaskUnavailable(f"{task}: it starts with an event, not a person, which a trainer episode cannot deliver yet")
    # A customer opens the conversation, and its opening is the first thing the trainer reads, as it is the first
    # thing the hosted chat agent is given: the episode adds no prompt of its own, so nothing is said twice.
    # Without one, the persona's opening message stands in for it.
    prompt = ""
    if not customer:
        prompt = (scenario.persona.initial_message if scenario.persona is not None else "").strip()
        if not prompt:
            raise TaskUnavailable(f"{task}: no opening message, and no simulated customer to open the conversation")
    unrunnable = {step.tool for step in scenario.solution} - set(published)
    if unrunnable:
        raise TaskUnavailable(f"{task}: this world cannot run {', '.join(sorted(unrunnable))}")
    return scenario, prompt


def open_customer(
    factory: CustomerFactory, task: str, scenario: Scenario, contract: AgentContract, simulator_root: Path
) -> Customer:
    """The simulated person of one episode, built as the hosted chat lane builds one."""
    try:
        return factory(scenario, contract, world_root=simulator_root)
    except RuntimeError as exc:  # e.g. the simulator prompt asks for a slot the scenario does not supply
        raise TaskUnavailable(f"{task}: {exc}") from exc


def _merge_provenance(door_provenance: Mapping[str, Any], decision: Decision) -> Decision:
    """Stamp the door's provenance (split and digests always win), merging only `verifier` if present."""
    provenance = dict(door_provenance)
    if decision.provenance and "verifier" in decision.provenance:
        provenance["verifier"] = decision.provenance["verifier"]
    return replace(decision, provenance=provenance)


def grade_trial(episode: Episode, judge: Judge, joint_judge: Judge | None = None) -> Decision:
    """An episode's terminal decision, stamped with what it scored (T32), on every path: the one grading every
    `Releases` shares, so a reward means the same whatever world the episode ran on. The episode's `door` is its
    `_Trial`. As the hosted scheduler, judged sub-goals go to `joint_judge` together when there is one; those it
    leaves out, or a joint judge that fails, fall back to `judge` alone."""
    decision = _decision(episode, judge, joint_judge)
    return _merge_provenance(episode.door.provenance, decision)


def arm_weighted_reward(episode: Any, *, train_only: bool = True) -> None:
    """Read the roles and weights off the opening state, for an episode whose session asked for the weighted
    reward. Call it once, after the episode opened and before its first action. An episode these releases did
    not open as a `_Trial` (a browser or desktop episode) is left alone, and reads `not_supported` at its end."""
    trial = getattr(episode, "door", None)
    if not isinstance(trial, _Trial):
        return
    if train_only and not is_train_split(trial.provenance.get("split")):
        trial.reward_unavailable = TRAIN_ONLY
        return
    try:
        trial.reward_terms = terms_at_open(
            trial.scenario, trial.catalogue, trial.checked, reference=reference_of(trial.scenario.solution)
        )
    except Exception:  # noqa: BLE001 - a baseline that cannot be read costs the weighted value, never the episode
        _log.warning("the opening state could not be read for the weighted reward", exc_info=True)
        trial.reward_unavailable = BASELINE_UNREADABLE


def _decision_parts(
    episode: Episode, judge: Judge, joint_judge: Judge | None
) -> tuple[Decision, dict[str, bool | None]]:
    """The decision, plus each deterministic sub-goal's own check result, read before any judge."""
    trial = episode.door
    episode.freeze()  # no action may land while the checks read the world
    scenario, world = trial.scenario, trial.checked
    end_reason = episode.observe().end_reason
    if end_reason is EndReason.SIMULATOR_FAILED:
        return (
            Decision(
                Status.ERRORED,
                "simulator_failed",
                "the simulated customer's model failed, so this trial cannot be graded",
            ),
            {},
        )
    if end_reason is EndReason.FAILED:
        # The customer could not answer, so the conversation is half of one: a fault, never the agent's score.
        return Decision(Status.ERRORED, "customer_failed", "the simulated customer could not answer"), {}
    calls = list(trial.world.calls)
    # With a customer, the conversation as the hosted chat path hands its judge: the customer's turns and the
    # agent's, in order. Without one, only what the agent said.
    messages = (
        episode.transcript.canonical_messages()
        if episode.transcript is not None
        else [{"role": "assistant", "content": one} for one in episode.observe().messages]
    )
    reference = reference_of(scenario.solution)
    results: list[SubGoalResult] = []
    scenario_goals: list[Any] = []
    parts: dict[str, bool | None] = {}
    pending: list[tuple[int, Any]] = []  # judged sub-goals still to decide, by their place in `results`
    lacking: set[str] = set()
    # Each sub-goal whose code check failed, and whether the check reads the scenario's fixed facts.
    failed_checks: dict[str, bool] = {}
    failed_said: dict[str, str] = {}
    for name in scenario.sub_goals:
        goal = trial.catalogue.named(name)
        if goal is None:
            continue  # not in the suite's catalogue: graded by nothing, as `prove.checks_for` reads it
        scenario_goals.append(goal)
        judged = bool(goal.judged.strip())
        if goal.worker:
            # A worker's check reads only that worker's calls, and a trainer episode has no workers.
            results.append(
                SubGoalResult(name, None, f"{INCONCLUSIVE}no calls of {goal.worker}", judged, subject=goal.subject)
            )
            continue
        held: bool | None = None
        why: str | None = None
        if goal.deterministic():
            checked = run_check(goal.check, world, calls, name=name, reference=reference)
            if checked.broken:
                # As the hosted scheduler: a check that raised is a broken check, never the agent's failure.
                return Decision(Status.ERRORED, "check_broken", f"{name}: {checked.said}"), parts
            held, why = checked.held, checked.said or None
            parts[name] = checked.held
            if checked.held is False:
                failed_checks[name] = takes_reference(goal.check)
                failed_said[name] = checked.said or ""
        if judged and held is not False:
            if not messages and goal.conversation_only():
                # The agent had no way to speak in this episode, so a zero here would be ours, not its.
                held, why = None, f"{UNMEASURED}{_NO_WORDS}"
                lacking.add(name)
            elif not (calls or messages):
                held, why = None, f"{UNMEASURED}the call left no words, actions or recording to judge it from"
            else:
                pending.append((len(results), goal))
        results.append(SubGoalResult(name, held, why, judged, subject=goal.subject))
    off_script = ""
    caused: frozenset[str] = frozenset()
    if pending:
        shown = [{"name": name, "said": failed_said[name]} for name, fact_based in failed_checks.items() if fact_based]
        together, off_script, caused = _judged_together(
            joint_judge, [goal for _, goal in pending], world, calls, messages, scenario, shown
        )
        for place, goal in pending:
            held, why = together.get(goal.name) or _judged(judge, goal, world, calls, messages, scenario)
            results[place] = replace(results[place], held=held, reason=why)
    log = trial.door.log.rows()
    duplicates = duplicate_commits(log, scenario.solution)
    decision = decide(
        results,
        unmeasured=unmeasured_reasons(fault_notices(trial.faults, log, calls)) if trial.faults else (),
        world_failures=world_failure_reasons(world_failure_notices(log)),
        duplicates=duplicates,
        lacking_evidence=frozenset(lacking),
        off_script=off_script or None,
        failed_checks=failed_checks,
        caused_by_contradiction=caused,
        core_sub_goals=core_sub_goals(scenario_goals),
    )
    if not decision.graded:
        # An ungraded trial carries no label, so none of its parts may be read as one either.
        trial.sub_goal_reasons = None
        return decision, parts
    if off_script:
        # Graded on what the contradiction cannot explain: the rest is neither the agent's pass nor its failure.
        results = off_script_view(
            results, off_script=off_script, failed_checks=failed_checks, caused_by_contradiction=caused
        )
    # Fail closed: expose failure reasons only on train-split episodes of user-built environments.
    if trial.user_built and is_train_split(trial.provenance.get("split")):
        reasons: dict[str, str] = {}
        for result in task_results(results):
            if result.held is not False:
                continue
            raw_reason = (result.reason or "").strip()
            if raw_reason:
                reasons[result.name] = raw_reason
        trial.sub_goal_reasons = reasons
    else:
        trial.sub_goal_reasons = None
    scoped = task_results(results)
    weighted: dict[str, Any] | None = None
    if trial.reward_terms is not None or trial.reward_unavailable:
        try:
            if trial.reward_terms is not None:
                weighted = weighted_reward(
                    passed=decision.status is Status.PASSED,
                    off_script=bool(off_script),
                    duplicates=bool(duplicates),
                    results=scoped,
                    terms=trial.reward_terms,
                )
            elif trial.reward_unavailable:
                weighted = no_value(trial.reward_unavailable)
        except Exception:  # noqa: BLE001 - a weighted-reward bug never loses or alters the official decision
            _log.exception("weighted reward computation failed; preserving official decision")
            weighted = no_value(COMPUTATION_FAILED)
    return replace(decision, sub_goals={result.name: result.held for result in scoped}, weighted=weighted), parts


def _decision(episode: Episode, judge: Judge, joint_judge: Judge | None) -> Decision:
    """Each sub-goal's check through `checks.run_check`, judged ones through `judge`, then `terminal_verdict.decide`
    fed what the chat lane feeds it from the action log: `world_failure_notices`, `duplicate_commits` and the faults
    that never took effect."""
    return _decision_parts(episode, judge, joint_judge)[0]


def _judged_together(
    joint_judge: Judge | None,
    goals: list[Any],
    world: GeneratedWorld,
    calls: list[Call],
    messages: list[dict[str, str]],
    scenario: Scenario,
    failed_checks: Sequence[Mapping[str, str]] = (),
) -> tuple[dict[str, tuple[bool | None, str]], str, frozenset[str]]:
    """The joint judge's verdicts by sub-goal name, its report of a customer who left the scenario, and the
    failed fact-based checks it said that caused. A joint judge that takes ``failed_checks`` is shown them."""
    if joint_judge is None or os.environ.get(JUDGE_MODE_ENV, "").strip().lower() == "separate":
        return {}, "", frozenset()
    try:
        try:
            accepted = inspect.signature(joint_judge).parameters
        except (TypeError, ValueError):
            accepted = {}
        shown = {"failed_checks": list(failed_checks)} if "failed_checks" in accepted else {}
        decided = settled(joint_judge(goals, world, calls, messages=messages, scenario=scenario, **shown))
        off_script = str(decided.get(OFF_SCRIPT, (None, ""))[1] or "")
        caused = frozenset(str(one) for one in decided.get(OFF_SCRIPT_CAUSED) or ())
    except Exception:  # noqa: BLE001 - a failed shared judge falls back to judging each alone
        _log.warning("judging %d sub-goals together failed, judging each alone", len(goals), exc_info=True)
        return {}, "", frozenset()
    return (
        {goal.name: decided[goal.name] for goal in goals if goal.name in decided},
        off_script,
        caused if off_script else frozenset(),
    )


def _judged(
    judge: Judge, goal: Any, world: GeneratedWorld, calls: list[Call], messages: list[dict[str, str]], scenario: Scenario
) -> tuple[bool | None, str]:
    """One judged sub-goal; a judge that raises or answers in another shape decides nothing."""
    try:
        held, why = settled(judge(goal, world, calls, messages=messages, scenario=scenario))
    except Exception:  # noqa: BLE001 - an unusable judge leaves the sub-goal undecided, never failed
        _log.warning("judging %s failed; it stays undecided", goal.name, exc_info=True)
        return None, ""
    return held, why


class Served:
    """What every `ors_routes.Releases` here shares: named environments (`_releases`), each with the `splits`
    (task -> split name) it serves and the `tools` it publishes, and how a task is picked from one."""

    _releases: Mapping[str, Any]

    def environments(self) -> list[str]:
        return sorted(self._releases)

    def splits(self, environment: str) -> list[Split]:
        names = sorted(set(self._release(environment).splits.values()))
        return [Split(name, _SPLIT_TYPES.get(name, SplitType.VALIDATION)) for name in names]

    def agent_brief(self, environment: str, episode: Any = None) -> str:
        """The brief this environment gives its agent, closed with the clock of that episode's world; "" for none."""
        brief = str(getattr(self._release(environment), "agent_brief", "") or "")
        return _brief_with_clock(brief, str(getattr(getattr(episode, "door", None), "clock", "") or ""))

    def tools(self, environment: str) -> list[PublicTool]:
        return list(self._release(environment).tools.published())

    def task_handles(self, environment: str, split: str) -> list[str]:
        splits = self._release(environment).splits
        if split not in set(splits.values()):
            raise ValueError(f"{environment} has no split {split!r}")
        return sorted(key for key, name in splits.items() if name == split)

    def arm_weighted_reward(self, episode: Any, *, train_only: bool = True) -> None:
        arm_weighted_reward(episode, train_only=train_only)

    def _release(self, environment: str) -> Any:
        try:
            return self._releases[environment]
        except KeyError:
            raise KeyError(f"no environment {environment!r}") from None

    def _task(self, environment: str, split: str | None, index: int | None, task: str | None) -> tuple[Any, str]:
        """The environment and the task a caller named: a handle, or a split with an index into its handles."""
        release = self._release(environment)
        if (task is None) == (split is None or index is None):
            raise ValueError("give exactly one of task, or split with index")
        if task is None:
            handles = self.task_handles(environment, str(split))
            if not 0 <= int(index) < len(handles):  # type: ignore[arg-type]
                raise IndexError(f"{split} has {len(handles)} tasks, no index {index}")
            task = handles[int(index)]  # type: ignore[arg-type]
        elif task not in release.splits:
            # Only a task in a split is served: one outside it grades nothing, or the lock left it out.
            raise KeyError(f"no task {task!r} in {environment}")
        return release, task


class BundleReleases(Served):
    """`ors_routes.Releases` over sealed environment and suite releases on disk.

    Each pair is verified on load (digests, files, and that the suite was sealed against that
    environment) and named by the environment release's name, which is the trainer's `env_name`.

    `rosters` maps an environment name to a locked roster (scenario key -> split name) that
    Platform hands the sandbox; with one, it is the split and `split_suite` is not consulted.
    """

    def __init__(
        self,
        pairs: Sequence[tuple[str | Path, str | Path]],
        *,
        rosters: Mapping[str, Mapping[str, str]] | None = None,
        judge: Judge = judge_sub_goal,
        joint_judge: Judge | None = None,
        customer: CustomerFactory | None = None,
        user_built: bool = False,
    ) -> None:
        self._judge = judge
        # As the hosted scheduler: judged sub-goals go to one judge together, which also reports a customer
        # who left the scenario. Sub-goals it leaves out, or a judge that fails, fall back to `judge` alone.
        self._joint_judge = joint_judge
        self._customer = customer
        # False for sealed/ready-made bundles; set by explicit user-built bundle callers/tests (hosted user-built uses LaneReleases).
        self._user_built = bool(user_built)
        self._scratch = tempfile.TemporaryDirectory(prefix="bundle-releases-")
        self._releases: dict[str, _Release] = {}
        rosters = dict(rosters or {})
        for environment_root, suite_root in pairs:
            release = self._load(Path(environment_root), Path(suite_root), rosters)
            if release.name in self._releases:
                raise ReleaseError("environment_duplicate", f"{release.name} is loaded twice")
            self._releases[release.name] = release
        if stray := sorted(set(rosters) - set(self._releases)):
            raise ReleaseError("roster_mismatch", f"rosters for environments not loaded: {stray}")

    def _load(self, environment_root: Path, suite_root: Path, rosters: Mapping[str, Mapping[str, str]]) -> _Release:
        environment = load_environment_release(environment_root)
        suite = load_suite_release(suite_root)
        if suite.environment.digest != environment.digest:
            raise ReleaseError(
                "suite_environment_mismatch",
                f"{suite.name} was sealed against {suite.environment.digest}, not {environment.digest}",
            )
        scenarios = {entry.key: read_folder(suite_root, Path(entry.path).name) for entry in suite.scenarios}
        roster = rosters.get(environment.name)
        if roster is None:
            splits = dict(split_suite(suite_root))
        else:
            # A roster that disagrees with the suite is a Platform/sandbox mismatch, never served around.
            if unknown := sorted(set(roster) - set(scenarios)):
                raise ReleaseError("roster_mismatch", f"roster names scenarios not in {suite.name}: {unknown}")
            if bad := sorted({name for name in roster.values() if name not in (TRAIN, TEST)}):
                raise ReleaseError("roster_mismatch", f"roster names unknown splits: {bad}")
            splits = dict(roster)
        if leaked := _shared_across_splits(scenarios, splits):
            # The same task in train and test would let training see a test answer.
            raise ReleaseError("split_overlap", f"identical tasks in more than one split: {leaked}")
        # The world every episode restores from, with the suite's policy profile applied, as sealing proved it.
        world_root = Path(self._scratch.name) / environment.name / WORLD
        shutil.copytree(environment_root / WORLD, world_root)
        apply_policy_profile(world_root, load_policy(environment_root), suite.policy_profile)
        probe = restore(world_root)
        try:
            tools = _Catalogue(load_tools(environment_root), probe, speaks=self._customer is not None)
            agent_brief = load_agent_brief(environment_root)
            clocked = bool(agent_brief) and probe.store.holds("clock")
        finally:
            probe.close()
        if tools.hollow_writes:
            # A read the world cannot run is only left unpublished; a write would reward changes that never happen.
            raise ReleaseError(
                "tools_hollow",
                f"{environment.name} cannot run these writing tools itself: {', '.join(tools.hollow_writes)}",
            )
        # A hosted bundle's `contract.json` is `releases._contract`: the suite's name and the agent's tools, nothing the
        # simulator prompt reads. The prompt itself is the suite's sealed `simulator_prompt.md`, copied beside the world.
        simulator_root = Path(self._scratch.name) / environment.name / "simulator"
        simulator_root.mkdir()
        if (suite_root / SIMULATOR).is_file():
            shutil.copyfile(suite_root / SIMULATOR, simulator_root / SIMULATOR)
        return _Release(
            name=environment.name,
            world_root=world_root,
            tools=tools,
            catalogue=load_catalogue(suite_root),
            contract=AgentContract(agent=suite.name, modality="chat"),
            simulator_root=simulator_root,
            scenarios=scenarios,
            splits=splits,
            identity={
                "environment": {"name": environment.name, "digest": environment.digest},
                "suite": {"name": suite.name, "digest": suite.digest},
            },
            agent_brief=agent_brief,
            clocked=clocked,
        )

    def close(self) -> None:
        self._scratch.cleanup()

    # --- episodes ----------------------------------------------------------------------

    def open_episode(
        self, environment: str, *, split: str | None, index: int | None, task: str | None
    ) -> Episode:
        release, task = self._task(environment, split, index, task)
        scenario, prompt = playable(
            task,
            release.scenarios[task],
            {one.name for one in release.tools.published()},
            customer=self._customer is not None,
        )
        try:
            world, applied, ready = prepared(scenario, release.world_root)
        except RuntimeError as exc:
            raise TaskUnavailable(f"{task}: {exc}") from exc
        if not (applied.ok and ready.ok):
            world.close()
            raise TaskUnavailable(f"{task}: the world is not ready: {applied.said or ready.said}")
        speech = release.tools.speech_tool
        try:
            customer = (
                None
                if self._customer is None
                else open_customer(self._customer, task, scenario, release.contract, release.simulator_root)
            )
            return Episode(
                episode_id=uuid.uuid4().hex,
                prompt=prompt,
                door=_Trial(
                    scenario,
                    world,
                    release.catalogue,
                    speech,
                    provenance={**release.identity, "task": task, "split": release.splits[task]},
                    user_built=self._user_built,
                    clock=_world_clock(world) if getattr(release, "clocked", False) else "",
                ),  # type: ignore[arg-type]  # door-shaped, plus the trial
                catalogue=release.tools,
                customer=customer,
                speech_tool=speech or "say",
                step_limit=default_step_limit(scenario.max_turns),
                turn_limit=max(1, scenario.max_turns) if customer is not None else None,
                release=world.close,
            )
        except BaseException:
            world.close()  # the episode never opened, so nothing else will release this world
            raise

    def grade(self, episode: Episode) -> Decision | None:
        """The episode's terminal decision, stamped with what it scored (T32), on every path."""
        if not isinstance(episode.door, _Trial):
            raise ValueError(f"episode {episode.episode_id} was not opened by these releases")
        return grade_trial(episode, self._judge, self._joint_judge)

    def grade_parts(self, episode: Episode) -> tuple[Decision, dict[str, bool | None]]:
        """As `grade`, plus the code checks' own results by sub-goal name. For release gates; never served."""
        if not isinstance(episode.door, _Trial):
            raise ValueError(f"episode {episode.episode_id} was not opened by these releases")
        decision, parts = _decision_parts(episode, self._judge, self._joint_judge)
        return _merge_provenance(episode.door.provenance, decision), parts
