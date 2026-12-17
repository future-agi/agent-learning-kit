"""Release gates over the pinned published ready worlds (TH-13812).

Gate rule (fail-closed):
- Every task must reach ``ok``, or be listed in the per-world exemption file
  (``gate_exemptions.json`` by default, or ``--exemptions``) with non-empty ``reason``
  and ``verdict`` fields, AND at least one task in the world must be ``ok``.
- A check that measured nothing never passes: an untouched or nop grade that raised or
  carried no reward makes the task ``unavailable``; ``ok`` needs all N reference runs
  measured and held; any unmeasured run makes the task ``unavailable``.
- ``unavailable`` tasks are retried twice with exponential backoff before recording the
  final task verdict.
- Exit codes:
  - ``0``: at least one task is ``ok`` and every task is ``ok`` or explicitly exempted.
  - ``1``: hackable / fatal verdict found (``vacuous_untouched``, ``vacuous_nop``,
    ``vacuous_nop_weighted`` (only with ``--require-weighted-nop-zero``),
    ``reference_fails``, or ``flaky`` / ``check_broken`` on ``test`` when a roster is used).
  - ``2``: CLI, input, manifest, or exemption-file error, or no world loaded.
  - ``3``: unverified (zero ``ok`` tasks even if all are exempted, any unexempted
    ``not_settleable`` / ``no_reference`` / ``trainer_unsolvable`` / non-fatal ``flaky`` /
    ``check_broken``, any ``unavailable`` task remaining after retries, or any unavailable
    world; re-run, or exempt a verdict other than ``unavailable``).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import functools
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx

from fi.alk.environments.ready import MAX_FILES, MAX_UNPACKED_BYTES
from fi.alk.harness.bundle_releases import BundleReleases, TaskUnavailable
from fi.alk.harness.episode_customer import CustomerTimeout, StageCustomer
from fi.alk.harness.episode_driver import EpisodeClosed, ToolNotPermitted
from fi.alk.harness.joint_judge import judge_sub_goals_jointly
from fi.alk.harness.judge import judge_sub_goal
from fi.alk.harness.terminal_verdict import reward_for


DEFAULT_EXEMPTIONS = Path(__file__).with_name("gate_exemptions.json")
EXEMPTABLE_VERDICTS = frozenset(
    {"not_settleable", "no_reference", "trainer_unsolvable", "flaky", "check_broken"}
)
# ``unavailable`` means nothing was measured, so it is never exemptable: an exemption naming it is refused at load
# rather than accepted and then silently ignored.
VALID_EXEMPTION_VERDICTS = EXEMPTABLE_VERDICTS
# Fatal on a ``test`` task when a roster is used, so never exemptable there.
TEST_FATAL_VERDICTS = frozenset({"flaky", "check_broken"})


class GateInputError(ValueError):
    """Raised when gate inputs or published artefact checks fail (exit 2)."""


class GateExemptionError(GateInputError):
    """Raised when an exemption entry is invalid or references an unknown task (exit 2)."""


def load_exemptions(path: Path) -> dict[str, dict[str, dict[str, str]]]:
    """Load per-world gate exemptions; every entry must carry non-empty `verdict` and `reason`."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GateInputError(f"could not read exemptions file {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise GateInputError(f"exemptions file {path} must be a JSON object")
    if raw.get("schema_version") not in (None, "futureagi.gate-exemptions.v1"):
        raise GateInputError(f"unsupported exemptions schema: {raw.get('schema_version')}")
    worlds_raw = raw.get("worlds") or {}
    if not isinstance(worlds_raw, dict):
        raise GateInputError(f"exemptions 'worlds' in {path} must be an object")
    out: dict[str, dict[str, dict[str, str]]] = {}
    for world_name, entries in worlds_raw.items():
        if not isinstance(entries, dict):
            raise GateInputError(f"exemptions for world {world_name!r} must be an object")
        world_map: dict[str, dict[str, str]] = {}
        for task_name, entry in entries.items():
            if not isinstance(entry, dict):
                raise GateInputError(
                    f"exemption for {world_name!r}/{task_name!r} must be an object"
                )
            reason = str(entry.get("reason") or "").strip()
            if not reason:
                raise GateInputError(
                    f"exemption for {world_name!r}/{task_name!r} must include a non-empty 'reason'"
                )
            verdict = str(entry.get("verdict") or "").strip()
            if not verdict:
                raise GateExemptionError(
                    f"exemption for {world_name!r}/{task_name!r} must include a non-empty 'verdict'"
                )
            if verdict not in VALID_EXEMPTION_VERDICTS:
                raise GateExemptionError(
                    f"exemption for {world_name!r}/{task_name!r} has invalid verdict {verdict!r}"
                )
            world_map[str(task_name)] = {"reason": reason, "verdict": verdict}
        out[str(world_name)] = world_map
    return out


@dataclass(frozen=True)
class TaskGate:
    task: str
    split: str
    untouched: float | None
    nop: float | None
    reference: tuple[bool | None, ...]
    judged_on_reference: tuple[int, int]
    verdict: str
    detail: str = ""
    exempted: bool = False
    exemption_reason: str = ""
    nop_weighted: float | None = None


@dataclass(frozen=True)
class GateReport:
    world: str
    archive_sha256: str
    tasks: tuple[TaskGate, ...]
    kinds: dict[str, dict[str, int]]
    calls: int = 0
    roster_used: bool = False
    customer_timeout_runs: int = 0
    customer_timeout_tasks: int = 0

    def all_unavailable(self) -> bool:
        return not self.tasks or all(task.verdict == "unavailable" for task in self.tasks)

    def unverified(self) -> bool:
        """True when zero tasks are `ok`, any task is `unavailable`, or any non-`ok` task is unexempted."""
        if not self.tasks:
            return True
        if not any(task.verdict == "ok" for task in self.tasks):
            return True
        return any(
            task.verdict == "unavailable" or (task.verdict != "ok" and not task.exempted)
            for task in self.tasks
        )

    def fatal(self) -> bool:
        for task in self.tasks:
            if task.verdict in {
                "vacuous_untouched",
                "vacuous_nop",
                "vacuous_nop_weighted",
                "reference_fails",
            }:
                return True
            if (
                self.roster_used
                and task.split == "test"
                and task.verdict in TEST_FATAL_VERDICTS
            ):
                return True
        return False


def _safe_unpack(archive_bytes: bytes, dest: Path) -> None:
    """Unpack a ready-environment tar.gz safely, enforcing path and size limits."""
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    count = 0
    total = 0
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
        for member in tar.getmembers():
            if member.issym() or member.islnk():
                raise GateInputError(f"refused link in archive: {member.name}")
            if not member.isfile():
                continue
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise GateInputError(f"refused unsafe path in archive: {member.name}")
            target = (dest / member_path).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise GateInputError(f"refused escaping path in archive: {member.name}") from exc
            count += 1
            total += member.size
            if count > MAX_FILES or total > MAX_UNPACKED_BYTES:
                raise GateInputError(
                    f"archive exceeds limits ({MAX_FILES} files / {MAX_UNPACKED_BYTES} bytes)"
                )
            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(extracted.read())


def _download_archive(url: str) -> bytes:
    response = httpx.get(url, follow_redirects=True, timeout=60.0)
    if response.status_code != 200:
        raise RuntimeError(f"download failed ({response.status_code}) for {url}")
    return response.content


def load_published(pinned: Path, world: str, scratch: Path) -> tuple[Path, Path, str]:
    """Download, verify sha256/size, and unpack a pinned published world into `scratch/<world>`."""
    try:
        manifest = json.loads(pinned.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GateInputError(f"could not read pinned manifest {pinned}: {exc}") from exc
    if manifest.get("schema_version") not in (None, "futureagi.ready-environments.v1"):
        raise GateInputError(f"unsupported pinned schema: {manifest.get('schema_version')}")
    base_url = str(manifest.get("download_url") or "")
    entries = manifest.get("environments") or []
    entry = next((item for item in entries if item.get("name") == world), None)
    if entry is None:
        raise GateInputError(f"world {world!r} not found in {pinned}")
    archive = str(entry["archive"])
    expected_size = int(entry["size"])
    expected_sha = str(entry["sha256"])
    url = base_url + archive if base_url else archive
    content = _download_archive(url)
    if len(content) != expected_size:
        raise GateInputError(
            f"{world}: size mismatch (got {len(content)}, expected {expected_size})"
        )
    actual_sha = hashlib.sha256(content).hexdigest()
    if actual_sha != expected_sha:
        raise GateInputError(
            f"{world}: sha256 mismatch (got {actual_sha}, expected {expected_sha})"
        )
    world_dir = scratch / world
    _safe_unpack(content, world_dir)
    return world_dir / "environment", world_dir / "suite", actual_sha


class _CallCounter:
    """Counts model calls made through customer, judge, and joint_judge."""

    def __init__(self) -> None:
        self.calls = 0

    def wrap_customer_factory(self, factory: Any) -> Any:
        if factory is None:
            return None
        counter = self

        class _WrappedCustomer:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def opening(self) -> str:
                counter.calls += 1
                return self._inner.opening()

            def reply(self, agent_text: str) -> str:
                counter.calls += 1
                return self._inner.reply(agent_text)

            def close(self) -> None:
                self._inner.close()

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        def _wrapped(scenario: Any, contract: Any, *, world_root: Any = None) -> Any:
            return _WrappedCustomer(factory(scenario, contract, world_root=world_root))

        return _wrapped

    def wrap_judge(self, judge: Any) -> Any:
        if judge is None:
            return None
        counter = self

        @functools.wraps(judge)
        async def _wrapped(*args: Any, **kwargs: Any) -> Any:
            counter.calls += 1
            return await judge(*args, **kwargs)

        return _wrapped


def _task_verdict(
    *,
    untouched: float | None,
    nop: float | None,
    has_solution: bool,
    has_deterministic: bool,
    check_broken_detail: str | None,
    trainer_unsolvable_detail: str | None,
    ref_results: tuple[bool | None, ...],
    unavailable_detail: str = "",
    runs: int | None = None,
    nop_weighted: float | None = None,
    require_weighted_nop_zero: bool = False,
) -> tuple[str, str]:
    """One task's verdict. An anti-gaming check or reference run that measured nothing is never read as a pass.

    On a task that could otherwise reach ``ok``, ``untouched`` / ``nop`` of ``None`` mean the grade raised or
    carried no reward, so the task is ``unavailable`` (retried, then exit 3). ``ok`` needs every one of ``runs``
    reference runs decided and held; any unmeasured run with the rest held is ``unavailable``, never ``flaky``,
    because ``flaky`` on a rostered test task is fatal and is not retried. ``flaky`` is only for decided runs
    that disagree.
    """
    expected_runs = len(ref_results) if runs is None else runs
    if untouched == 1.0:
        return "vacuous_untouched", ""
    if nop == 1.0:
        return "vacuous_nop", ""
    if require_weighted_nop_zero and nop is not None:
        if nop_weighted is None:
            # The do-nothing run was graded but its weighted value was not measured: never read as a pass.
            return "unavailable", "weighted do-nothing reward not measured"
        if nop_weighted > 0.0:
            return "vacuous_nop_weighted", f"{nop_weighted}"
    if check_broken_detail is not None:
        return "check_broken", check_broken_detail
    if trainer_unsolvable_detail is not None:
        return "trainer_unsolvable", trainer_unsolvable_detail
    if not has_solution:
        return "no_reference", ""
    if not has_deterministic:
        return "not_settleable", ""
    # Past here the task can reach ok or flaky, so its anti-gaming checks must have been measured.
    unmeasured = [name for name, value in (("untouched", untouched), ("nop", nop)) if value is None]
    if unmeasured:
        reason = f"{' and '.join(unmeasured)} not measured"
        return "unavailable", f"{reason}: {unavailable_detail}" if unavailable_detail else reason
    if all(result is None for result in ref_results):
        return "unavailable", unavailable_detail
    decided = [result for result in ref_results if result is not None]
    if not any(decided):
        return "reference_fails", ""
    held = sum(1 for result in decided if result)
    missing = expected_runs - len(decided)
    if not all(decided):
        return "flaky", f"{held}/{len(decided)}"
    if missing > 0:
        reason = f"{len(decided)}/{expected_runs} reference runs measured"
        return "unavailable", f"{reason}: {unavailable_detail}" if unavailable_detail else reason
    return "ok", ""


_UNSET: Any = object()


def _evaluate_task(
    *,
    untouched_releases: BundleReleases,
    releases: BundleReleases,
    world: str,
    split: str,
    task: str,
    scenario: Any,
    has_deterministic: bool,
    judged_goals: set[str],
    runs: int,
    exemption: Mapping[str, str] | None = None,
    require_weighted_nop_zero: bool = False,
) -> tuple[TaskGate, int, bool]:
    # 1. Untouched
    untouched_val: float | None = None
    task_error = ""
    try:
        ep = untouched_releases.open_episode(world, split=None, index=None, task=task)
        try:
            decision = untouched_releases.grade(ep)
            untouched_val = reward_for(decision) if decision is not None else None
        finally:
            ep.close()
    except TaskUnavailable:
        untouched_val = None
    except Exception as exc:
        untouched_val = None
        task_error = str(exc)

    # 2. nop
    timeout_runs = 0
    task_timed_out = False
    nop_val: float | None = None
    nop_weighted: float | None = None
    try:
        ep = releases.open_episode(world, split=None, index=None, task=task)
        try:
            if require_weighted_nop_zero:
                releases.arm_weighted_reward(ep, train_only=False)
            decision = releases.grade(ep)
            nop_val = reward_for(decision) if decision is not None else None
            nop_weighted = (
                (decision.weighted or {}).get("value")
                if require_weighted_nop_zero and decision is not None
                else None
            )
        finally:
            ep.close()
    except TaskUnavailable:
        nop_val = None
    except CustomerTimeout:
        nop_val = None
        timeout_runs += 1
        task_timed_out = True
    except Exception as exc:
        nop_val = None
        task_error = str(exc)

    # 3. Reference x runs
    has_solution = bool(scenario.solution)
    ref_results: list[bool | None] = []
    judged_held = 0
    judged_decided = 0
    check_broken_detail: str | None = None
    trainer_unsolvable_detail: str | None = None

    if has_solution and has_deterministic:
        for _ in range(runs):
            ep = None
            try:
                ep = releases.open_episode(world, split=None, index=None, task=task)
                unsolvable = False
                for i, step in enumerate(scenario.solution):
                    if step.environment_arguments:
                        trainer_unsolvable_detail = (
                            f"{step.tool} needs environment_arguments"
                        )
                        unsolvable = True
                        break
                    try:
                        ep.step(
                            action_id=f"ref-{i}",
                            tool=step.tool,
                            arguments=dict(step.arguments),
                        )
                    except (ToolNotPermitted, EpisodeClosed) as exc:
                        trainer_unsolvable_detail = str(exc)
                        unsolvable = True
                        break
                if unsolvable:
                    break
                decision, checked = releases.grade_parts(ep)
            except CustomerTimeout:
                ref_results.append(None)
                timeout_runs += 1
                task_timed_out = True
                continue
            except Exception as exc:
                ref_results.append(None)
                task_error = str(exc)
                continue
            finally:
                if ep is not None:
                    ep.close()

            if decision.failure_code == "check_broken":
                check_broken_detail = decision.failure_detail or "check_broken"
                ref_results.append(None)
                break
            if not checked:
                ref_results.append(None)
            else:
                ref_results.append(all(checked.values()))
            if decision.graded and decision.sub_goals:
                for gname in judged_goals:
                    val = decision.sub_goals.get(gname)
                    if val is not None:
                        judged_decided += 1
                        if val:
                            judged_held += 1

    verdict, detail = _task_verdict(
        untouched=untouched_val,
        nop=nop_val,
        has_solution=has_solution,
        has_deterministic=has_deterministic,
        check_broken_detail=check_broken_detail,
        trainer_unsolvable_detail=trainer_unsolvable_detail,
        ref_results=tuple(ref_results),
        unavailable_detail=task_error,
        runs=runs,
        nop_weighted=nop_weighted,
        require_weighted_nop_zero=require_weighted_nop_zero,
    )
    exempted = False
    exemption_reason = ""
    if exemption and verdict in EXEMPTABLE_VERDICTS and exemption["verdict"] == verdict:
        exempted = True
        exemption_reason = exemption["reason"]
    return (
        TaskGate(
            task=task,
            split=split,
            untouched=untouched_val,
            nop=nop_val,
            reference=tuple(ref_results),
            judged_on_reference=(judged_held, judged_decided),
            verdict=verdict,
            detail=detail,
            exempted=exempted,
            exemption_reason=exemption_reason,
            nop_weighted=nop_weighted,
        ),
        timeout_runs,
        task_timed_out,
    )


def gate_world(
    environment_root: Path,
    suite_root: Path,
    world: str,
    *,
    runs: int,
    roster: Mapping[str, str] | None,
    archive_sha256: str = "",
    customer_factory: Any = _UNSET,
    judge: Any = _UNSET,
    joint_judge: Any = _UNSET,
    exemptions: Mapping[str, Mapping[str, str]] | None = None,
    unavailable_retries: int = 2,
    retry_backoff_seconds: float = 1.0,
    sleep: Callable[[float], Any] | None = None,
    require_weighted_nop_zero: bool = False,
) -> GateReport:
    """Run untouched, nop, and N-run reference gates for every task in `world`."""
    if customer_factory is _UNSET:
        customer_factory = StageCustomer.for_scenario
    if judge is _UNSET:
        judge = judge_sub_goal
    if joint_judge is _UNSET:
        joint_judge = judge_sub_goals_jointly
    sleep_fn = time.sleep if sleep is None else sleep
    counter = _CallCounter()
    rosters = {world: dict(roster)} if roster is not None else None
    counted_customer = counter.wrap_customer_factory(customer_factory)
    counted_judge = counter.wrap_judge(judge)
    counted_joint_judge = counter.wrap_judge(joint_judge)

    untouched_releases = BundleReleases(
        [(environment_root, suite_root)],
        rosters=rosters,
        customer=None,
        judge=counted_judge,
        joint_judge=counted_joint_judge,
    )
    releases = BundleReleases(
        [(environment_root, suite_root)],
        rosters=rosters,
        customer=counted_customer,
        judge=counted_judge,
        joint_judge=counted_joint_judge,
    )

    loaded = releases._releases[world]
    if exemptions:
        unknown_tasks = sorted(set(exemptions) - set(loaded.scenarios))
        if unknown_tasks:
            raise GateExemptionError(
                f"exemptions reference unknown tasks in {world!r}: {', '.join(unknown_tasks)}"
            )
        if roster is not None:
            # On a rostered test task these verdicts are fatal whatever the exemption says, so refuse the entry
            # rather than accept it and ignore it.
            never_applied = sorted(
                task
                for task, entry in exemptions.items()
                if roster.get(task) == "test" and entry["verdict"] in TEST_FATAL_VERDICTS
            )
            if never_applied:
                raise GateExemptionError(
                    f"exemptions in {world!r} cannot cover a fatal verdict on test tasks: {', '.join(never_applied)}"
                )
    catalogue = loaded.catalogue
    tasks_out: list[TaskGate] = []
    kinds: dict[str, dict[str, int]] = {}
    customer_timeout_runs = 0
    customer_timeout_tasks = 0

    for split_obj in releases.splits(world):
        split = split_obj.name
        handles = releases.task_handles(world, split)
        if not handles:
            continue
        split_kinds = kinds.setdefault(split, {"code_checked": 0, "judge_checked": 0, "both": 0})
        for task in handles:
            scenario = loaded.scenarios[task]
            has_deterministic = False
            judged_goals: set[str] = set()
            for goal_name in scenario.sub_goals:
                goal = catalogue.named(goal_name)
                if goal is None or goal.worker:
                    continue
                det = goal.deterministic()
                jud = bool(goal.judged.strip())
                if det:
                    has_deterministic = True
                if jud:
                    judged_goals.add(goal_name)
                if det and jud:
                    split_kinds["both"] += 1
                elif det:
                    split_kinds["code_checked"] += 1
                elif jud:
                    split_kinds["judge_checked"] += 1

            exemption = exemptions.get(task) if exemptions else None
            task_gate, timeout_runs, task_timed_out = _evaluate_task(
                untouched_releases=untouched_releases,
                releases=releases,
                world=world,
                split=split,
                task=task,
                scenario=scenario,
                has_deterministic=has_deterministic,
                judged_goals=judged_goals,
                runs=runs,
                exemption=exemption,
                require_weighted_nop_zero=require_weighted_nop_zero,
            )
            for attempt in range(unavailable_retries):
                if task_gate.verdict != "unavailable":
                    break
                if retry_backoff_seconds > 0:
                    sleep_fn(retry_backoff_seconds * (2**attempt))
                task_gate, timeout_runs, task_timed_out = _evaluate_task(
                    untouched_releases=untouched_releases,
                    releases=releases,
                    world=world,
                    split=split,
                    task=task,
                    scenario=scenario,
                    has_deterministic=has_deterministic,
                    judged_goals=judged_goals,
                    runs=runs,
                    exemption=exemption,
                    require_weighted_nop_zero=require_weighted_nop_zero,
                )
            customer_timeout_runs += timeout_runs
            if task_timed_out:
                customer_timeout_tasks += 1
            tasks_out.append(task_gate)

    return GateReport(
        world=world,
        archive_sha256=archive_sha256,
        tasks=tuple(tasks_out),
        kinds=kinds,
        calls=counter.calls,
        roster_used=roster is not None,
        customer_timeout_runs=customer_timeout_runs,
        customer_timeout_tasks=customer_timeout_tasks,
    )


def _run_world_job(
    args: tuple[Path, str, Path, int, dict[str, str] | None, Mapping[str, Mapping[str, str]] | None, bool],
) -> GateReport | tuple[str, str] | tuple[str, str, str]:
    pinned, world, scratch, runs, roster, world_exemptions, require_weighted_nop_zero = args
    try:
        env_root, suite_root, sha = load_published(pinned, world, scratch)
        return gate_world(
            env_root,
            suite_root,
            world,
            runs=runs,
            roster=roster,
            archive_sha256=sha,
            exemptions=world_exemptions,
            require_weighted_nop_zero=require_weighted_nop_zero,
        )
    except GateExemptionError as exc:
        return "exemption_error", world, str(exc)
    except GateInputError as exc:
        return world, f"integrity mismatch: {exc}"
    except Exception as exc:
        return world, str(exc)


def _format_summary(reports: list[GateReport], unavailable_worlds: list[tuple[str, str]], *, roster_used: bool) -> str:
    lines = ["# Release Gates Summary", ""]
    if not roster_used:
        lines.append("no platform roster: flaky is not fatal")
        lines.append("")
    lines.append("| World | Tasks | Fatal | Ok | Exempted | Unavailable | Customer Timeouts (tasks/runs) | Calls |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for report in reports:
        ok_count = sum(1 for t in report.tasks if t.verdict == "ok")
        exempted_count = sum(1 for t in report.tasks if t.exempted)
        unavail_count = sum(1 for t in report.tasks if t.verdict == "unavailable")
        lines.append(
            f"| {report.world} | {len(report.tasks)} | {'yes' if report.fatal() else 'no'} | "
            f"{ok_count} | {exempted_count} | {unavail_count} | {report.customer_timeout_tasks}/{report.customer_timeout_runs} | {report.calls} |"
        )
        if report.all_unavailable():
            lines.append(f"  0 measured tasks: all {len(report.tasks)} tasks unavailable")
        elif unavail_count:
            lines.append(f"  judge unavailable: {unavail_count} tasks")
    for world, reason in unavailable_worlds:
        label = "integrity error" if reason.startswith("integrity mismatch:") else "unavailable"
        lines.append(f"| {world} | 0 | no | 0 | 0 | {label} ({reason}) | 0/0 | 0 |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for release gates.

    At least one task must be ``ok``, and every task must be ``ok`` or explicitly exempted with
    non-empty ``verdict`` and ``reason`` in ``--exemptions`` (default: ``gate_exemptions.json``).
    ``unavailable`` tasks are retried twice with backoff.
    Exit codes: 0 = >=1 ``ok`` and every task ``ok`` or exempted, 1 = hackable/fatal verdict,
    2 = CLI/input/exemption error or no world loaded, 3 = unverified (re-run or exempt).
    """
    parser = argparse.ArgumentParser(
        description="Run release gates over pinned published worlds.",
        epilog=(
            "Exit codes: 0 = every task ok or exempted, 1 = hackable/fatal verdict, "
            "2 = CLI/input error or no world loaded, 3 = unverified (re-run or exempt)."
        ),
    )
    parser.add_argument(
        "--pinned",
        type=Path,
        default=Path("../future-agi/futureagi/simulate/ready_environments.json"),
    )
    parser.add_argument("--world", action="append", default=[])
    parser.add_argument("--roster", type=Path, default=None)
    parser.add_argument("--exemptions", type=Path, default=DEFAULT_EXEMPTIONS)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--jobs", type=int, default=9)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--require-weighted-nop-zero", action="store_true")
    args = parser.parse_args(argv)

    if args.runs < 1:
        print(f"--runs must be >= 1 (got {args.runs}).", file=sys.stderr)
        return 2

    if not os.getenv("AGENTCC_BASE_URL") or not os.getenv("AGENTCC_API_KEY"):
        print("AGENTCC_BASE_URL and AGENTCC_API_KEY must be set.", file=sys.stderr)
        return 2

    try:
        exemptions_by_world = load_exemptions(args.exemptions)
    except GateInputError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        manifest = json.loads(args.pinned.read_text(encoding="utf-8"))
        all_worlds = [str(e["name"]) for e in manifest.get("environments") or []]
    except (OSError, json.JSONDecodeError, AttributeError, KeyError, TypeError) as exc:
        print(f"Could not read pinned file {args.pinned}: {exc}", file=sys.stderr)
        return 2

    unknown_worlds = sorted(set(exemptions_by_world) - set(all_worlds))
    if unknown_worlds:
        print(f"exemptions reference worlds not in {args.pinned}: {', '.join(unknown_worlds)}", file=sys.stderr)
        return 2

    worlds = args.world or all_worlds
    if not worlds or any(w not in all_worlds for w in worlds):
        print("No valid worlds selected.", file=sys.stderr)
        return 2

    rosters: dict[str, dict[str, str] | None] = {}
    for w in worlds:
        if args.roster is not None:
            rfile = args.roster / f"{w}.json"
            if not rfile.exists():
                print(f"Missing roster file: {rfile}", file=sys.stderr)
                return 2
            try:
                parsed_roster = json.loads(rfile.read_text(encoding="utf-8"))
                if not isinstance(parsed_roster, dict):
                    raise ValueError("roster must be a JSON object")
                rosters[w] = {str(k): str(v) for k, v in parsed_roster.items()}
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                print(f"Could not read roster file {rfile}: {exc}", file=sys.stderr)
                return 2
        else:
            rosters[w] = None

    est_episodes = len(worlds) * 100 * (2 + args.runs)
    est_calls = len(worlds) * 100 * (2 + 3 * args.runs)
    print(f"Planned: {len(worlds)} worlds, ~{est_episodes} episodes, ~{est_calls} model calls.")
    if not args.yes:
        reply = input("Proceed? [y/N] ").strip().lower()
        if reply not in {"y", "yes"}:
            return 2

    args.out.mkdir(parents=True, exist_ok=True)
    # Unpacked world archives live here only for this run; removed on every exit path.
    with tempfile.TemporaryDirectory(prefix="alk-gates-", ignore_cleanup_errors=True) as scratch_dir:
        scratch = Path(scratch_dir)
        jobs = [
            (
                args.pinned,
                w,
                scratch,
                args.runs,
                rosters[w],
                exemptions_by_world.get(w),
                args.require_weighted_nop_zero,
            )
            for w in worlds
        ]

        reports: list[GateReport] = []
        unavailable_worlds: list[tuple[str, str]] = []
        exemption_errors: list[str] = []

        def _record(item: GateReport | tuple[str, str] | tuple[str, str, str]) -> None:
            if isinstance(item, tuple) and len(item) == 3 and item[0] == "exemption_error":
                exemption_errors.append(item[2])
            elif isinstance(item, tuple):
                unavailable_worlds.append((item[0], item[1]))
            else:
                reports.append(item)
                target = args.out / f"{item.world}.json"
                fd, tmp_name = tempfile.mkstemp(dir=args.out, prefix=f".{item.world}.", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(json.dumps(asdict(item), indent=2))
                    Path(tmp_name).replace(target)
                except BaseException:
                    Path(tmp_name).unlink(missing_ok=True)
                    raise

        if args.jobs > 1 and len(jobs) > 1:
            with concurrent.futures.ProcessPoolExecutor(max_workers=args.jobs) as pool:
                future_to_world = {pool.submit(_run_world_job, job): job[1] for job in jobs}
                for fut in concurrent.futures.as_completed(future_to_world):
                    wname = future_to_world[fut]
                    try:
                        _record(fut.result())
                    except Exception as exc:
                        _record((wname, str(exc)))
        else:
            for job in jobs:
                try:
                    _record(_run_world_job(job))
                except Exception as exc:
                    _record((job[1], str(exc)))

        if exemption_errors:
            for err in exemption_errors:
                print(err, file=sys.stderr)
            return 2

        if not reports:
            summary = _format_summary(reports, unavailable_worlds, roster_used=args.roster is not None)
            (args.out / "summary.md").write_text(summary, encoding="utf-8")
            print("No world loaded.", file=sys.stderr)
            return 2

        summary = _format_summary(reports, unavailable_worlds, roster_used=args.roster is not None)
        (args.out / "summary.md").write_text(summary, encoding="utf-8")
        if any(r.fatal() for r in reports):
            return 1
        if unavailable_worlds or any(r.unverified() for r in reports):
            return 3
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
