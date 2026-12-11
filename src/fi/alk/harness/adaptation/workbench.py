"""What the binding session works with, and every gate around it (`environment-releases.md` §7.5).

The session drafts the binding; code decides the rest: what the agent is (inspected, never drafted),
whether a binding is valid, whether it proves, which policy conflicts the person sees, and sealing.
The test suite is never changed: a scenario the binding cannot reach is reported unscorable.

State lives in the output directory, so a session that is reopened carries on where it stopped.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..binding_trajectories import derive_trajectories
from ..bindings import MappedToolBinding, UnsupportedToolBinding, agent_call_problems
from ..catalogue import load_catalogue
from ..folder import read_folder
from ..releases import (
    SITE_MANIFEST,
    BindingMode,
    ReleaseError,
    ScenarioOrigin,
    load_environment_release,
    load_policy,
    load_servers,
    load_suite_release,
    load_tools,
    seal_suite_release,
)
from ..scenario import Scenario
from .errors import AdaptationFailure
from .profile import (
    AgentProfile,
    argument_mismatches,
    build_profile,
    identity_mapping,
    seal_binding,
    select_mode,
)
from .proofs import Candidate, binding_verdicts, prove_binding_on, write_suite_tree

RESULT_SCHEMA = "futureagi.adaptation-result.v1"
RESULT = "result.json"
PROFILE = "profile.json"
BINDING = "binding.json"
BINDING_PROOF = "binding-proof.json"
# The agent's proved calls per scenario: a composition's suite edits re-prove the binding with them.
TRAJECTORIES = "trajectories.json"
SUITE = "suite"
STATE = "state.json"
INPUTS = "inputs.json"
SIMULATOR_PROMPT = "simulator_prompt.md"
_ROW_LIMIT = 200
_DETAIL_PAGE_CHARS = 16_000
_YES = {"yes", "y", "true", "approve", "approved", "ok"}

# The person's answer to the approval question, given the question and its options.
Approve = Callable[[str, list[str]], Awaitable[str]]


def write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def frozen_pairing(
    pairing: Any, environment_tools: Sequence[Any], agent_tools: Sequence[str]
) -> dict[str, str | None]:
    """The pairing the person reviewed (environment tool -> agent tool, or null), complete: every
    environment tool is in it, one it does not name paired with nothing. A name that is not an
    environment tool, or a value that is not one of the agent's admitted tools, is refused, so
    what is bound is the design the person saw and nothing else."""
    if not isinstance(pairing, Mapping):
        raise AdaptationFailure(
            "adaptation_pairing_invalid",
            "the pairing must be an object of environment tool -> agent tool or null",
        )
    environment = [tool.name for tool in environment_tools]
    admitted = set(agent_tools)
    problems = [
        f"{name!r} is not an environment tool"
        for name in pairing
        if name not in environment
    ]
    problems += [
        f"{name}: {value!r} is not one of the agent's admitted tools"
        for name, value in pairing.items()
        if value is not None and not (isinstance(value, str) and value in admitted)
    ]
    if problems:
        raise AdaptationFailure("adaptation_pairing_invalid", "; ".join(problems))
    return {name: pairing.get(name) for name in environment}


def pairing_problems(
    binding: Any, pairing: Mapping[str, str | None], environment_tools: Sequence[Any]
) -> list[str]:
    """Why `binding` is not the reviewed `pairing`; empty when it is. An agent tool paired with
    an environment tool reaches it, changes state through no environment tool it was not paired
    with (a step that only reads may look a value up), and an agent tool paired with none is
    unsupported."""
    wanted: dict[str, set[str]] = {}
    for environment_tool, agent_tool in pairing.items():
        if agent_tool:
            wanted.setdefault(agent_tool, set()).add(environment_tool)
    changing = {tool.name for tool in environment_tools if tool.mutates_state}
    problems: list[str] = []
    for entry in binding.tools:
        targets = wanted.get(entry.agent_tool, set())
        if isinstance(entry, UnsupportedToolBinding):
            if targets:
                problems.append(
                    f"{entry.agent_tool}: the reviewed pairing maps it onto "
                    f"{', '.join(sorted(targets))}, the binding marks it unsupported"
                )
            continue
        if not targets:
            problems.append(
                f"{entry.agent_tool}: the reviewed pairing gives it no environment tool, so "
                "it must be unsupported"
            )
            continue
        reached = {step.tool for step in entry.steps}
        if missing := sorted(targets - reached):
            problems.append(
                f"{entry.agent_tool}: paired with {', '.join(missing)}, which no step calls"
            )
        if extra := sorted((reached & changing) - targets):
            problems.append(
                f"{entry.agent_tool}: a step changes state through {', '.join(extra)}, which "
                "the reviewed pairing does not give it"
            )
    return problems


def failed_result(code: str, message: str) -> dict[str, Any]:
    return {
        "schema_version": RESULT_SCHEMA,
        "status": "failed",
        "failure": {"code": code, "message": message},
        "environment": [],
        "suite": None,
        "binding": None,
        "binding_proof": None,
        "alignment": None,
    }


def profile_from_document(body: Mapping[str, Any]) -> AgentProfile:
    """The profile `AgentProfile.document()` saved; admission is recomputed, deterministically."""
    return build_profile(
        dict(body.get("profile") or {}),
        connector=str(body.get("connector") or ""),
        agent=body.get("agent"),
    )


@dataclass
class BindingDraft:
    mapping: dict[str, Any]
    trajectories: dict[str, list[dict[str, Any]]]
    extension_candidates: list[dict[str, str]] = field(default_factory=list)


def parse_binding_draft(body: Mapping[str, Any]) -> BindingDraft:
    """`trajectories` may be left out or partial: code derives one for every scenario whose
    reference solution the binding inverts (`binding_trajectories`), and the builder writes the rest."""
    mapping = body.get("binding")
    trajectories = body.get("trajectories")
    if trajectories is None:
        trajectories = {}
    candidates = body.get("extension_candidates") or []
    if not isinstance(mapping, Mapping) or not isinstance(trajectories, Mapping):
        raise TypeError(
            "a draft needs a `binding` object and, if given, a `trajectories` object"
        )
    if not isinstance(candidates, list) or not all(
        isinstance(one, Mapping) and {"agent_tool", "reason"} <= set(one)
        for one in candidates
    ):
        raise TypeError("extension_candidates must be a list of {agent_tool, reason}")
    return BindingDraft(
        mapping={
            key: mapping[key]
            for key in ("tools", "fixtures", "aliases", "rendering")
            if key in mapping
        },
        trajectories={str(key): list(calls) for key, calls in trajectories.items()},
        extension_candidates=[
            {"agent_tool": str(one["agent_tool"]), "reason": str(one["reason"])}
            for one in candidates
        ],
    )


class Workbench:
    def __init__(
        self,
        *,
        environments: Sequence[Path],
        suite_root: Path,
        output: Path,
        postgres_dsn: str,
        profile: AgentProfile,
        finished_marker: Path | None = None,
        pairing: Mapping[str, str | None] | None = None,
    ) -> None:
        self.environments = [Path(one) for one in environments]
        self.suite_root = Path(suite_root)
        self.output = Path(output)
        self.postgres_dsn = postgres_dsn
        self.profile = profile
        self.finished_marker = finished_marker
        self.output.mkdir(parents=True, exist_ok=True)
        self._load_releases()
        self.is_site_release = (self.target_root / SITE_MANIFEST).is_file()
        write_json(self.output / PROFILE, profile.document())
        self.mode = select_mode(
            profile, self.environment_tools, site_release=self.is_site_release
        )
        # The pairing the person reviewed, when the platform sent one: every binding submitted
        # is held to it in code (`submit_binding`), whoever wrote it.
        self.pairing: dict[str, str | None] | None = None
        if pairing is not None:
            self.freeze_pairing(pairing)
            # A canonical binding serves every environment tool, so one the person left unpaired
            # is served only by a routed binding, which holds to the pairing — except a zero-tool
            # browser agent on a simulated site, which acts through the site's pages instead.
            if (
                self.mode is BindingMode.CANONICAL
                and not (self.is_site_release and not profile.admitted)
                and any(name != paired for name, paired in pairing.items())
            ):
                self.mode = BindingMode.TOOL_ROUTED
        self.binding: Any = None
        self.draft: BindingDraft | None = None
        self.proof: dict[str, Any] | None = None
        self.verdicts: dict[str, Any] = {}
        self.conflicts: list[dict[str, str]] | None = None
        self.declined = ""
        self.failed_proofs = 0
        self.recovery: dict[str, Any] | None = None
        self.done = False
        self._suite: tuple[Path, Any, bool] | None = None
        self.alignment: dict[str, Any] = {
            "mode": self.mode.value,
            "admission": [one.model_dump(mode="json") for one in profile.admission],
            "mapped": [],
            "unsupported": [],
            "extension_candidates": [],
            "unscorable": [],
            "conflicts": [],
        }
        if self.mode is not BindingMode.TOOL_ROUTED:
            self.binding = seal_binding(
                profile,
                self.mode,
                None,
                environment_root=self.target_root,
                environment_tools=self.environment_tools,
            )
            if self.mode is BindingMode.CANONICAL:
                admitted = {one.name for one in profile.admitted}
                self.alignment["mapped"] = [
                    {"agent_tool": one.name, "steps": [one.name]}
                    for one in profile.admitted
                ]
                # The agent calls the environment's tools by name, so a scenario whose solution
                # needs a tool it lacks (an attached MCP server's, say) cannot be passed — except
                # a zero-tool browser agent on a simulated site, which drives the site's pages.
                if not (self.is_site_release and not admitted):
                    for entry in self.base_suite.scenarios:
                        scenario = read_folder(self.suite_root, Path(entry.path).name)
                        if missing := sorted(
                            {step.tool for step in scenario.solution} - admitted
                        ):
                            self.alignment["unscorable"].append(
                                {
                                    "scenario_key": entry.key,
                                    "reason": f"the agent has no {', '.join(missing)}",
                                }
                            )
            else:
                self.alignment["unscorable"] = [
                    {
                        "scenario_key": entry.key,
                        "reason": "the agent reaches no environment tool",
                    }
                    for entry in self.base_suite.scenarios
                ]
        self._restore()
        # An agent with some of the environment's tools, each called as-is, needs no mapping
        # written: its own tools onto themselves, so only those are served.
        self.identity = (
            self._identity() if self.mode is BindingMode.TOOL_ROUTED else None
        )
        if self.identity is not None and self.draft is None:
            accepted, _said = self.submit_binding({"binding": self.identity})
            if not accepted:
                self.identity = None

    # --- releases -------------------------------------------------------------------------

    def _load_releases(self) -> None:
        try:
            releases = [load_environment_release(self.environments[0])]
            if len(self.environments) == 2:
                releases.append(
                    load_environment_release(
                        self.environments[1], parent_root=self.environments[0]
                    )
                )
            self.base_suite = load_suite_release(self.suite_root)
        except ReleaseError as exc:
            raise AdaptationFailure(
                "release_invalid", f"{exc.code}: {exc.detail}"
            ) from exc
        self.releases = [{"digest": one.digest, "name": one.name} for one in releases]
        self.target_root = self.environments[-1]
        self.target_digest = releases[-1].digest
        self.environment_tools = [
            *load_tools(self.target_root),
            *self._attached_tools(),
        ]
        self.policy = load_policy(self.target_root)
        self.catalogue = load_catalogue(self.suite_root)

    def _attached_tools(self) -> list[Any]:
        """The attached servers' tools as a world offers them, `<id>__<tool>` with the schema the
        server itself lists: the agent may be mapped onto them as onto the release's own."""
        if not load_servers(self.target_root):
            return []
        from ..releases import PostgresProof

        try:
            with PostgresProof(
                self.suite_root,
                self.target_root,
                self.base_suite.policy_profile,
                self.postgres_dsn,
            ) as proof:
                return proof.attached_definitions()
        except Exception as exc:  # a server that will not start fails the job
            raise AdaptationFailure(
                "release_invalid", f"attached servers: {type(exc).__name__}: {exc}"
            ) from exc

    def _suite_for_target(self) -> tuple[Path, Any, bool]:
        """The base suite on the target environment: as it is, or (on an extension) the same
        scenarios sealed against the extension, unchanged."""
        if self._suite is not None:
            return self._suite
        if self.base_suite.environment.digest == self.target_digest:
            self._suite = (self.suite_root, self.base_suite, False)
            return self._suite
        root = self.output / SUITE
        candidates = [
            Candidate(entry=entry, source=self.suite_root / entry.path)
            for entry in self.base_suite.scenarios
        ]
        write_suite_tree(
            root,
            candidates,
            self.catalogue,
            (self.suite_root / SIMULATOR_PROMPT).read_text(encoding="utf-8"),
        )
        try:
            suite = seal_suite_release(
                root,
                name=self.base_suite.name,
                environment_root=self.target_root,
                scenarios=[
                    one.entry.model_copy(
                        update={"origin": ScenarioOrigin.BASE, "derived_from": one.key}
                    )
                    for one in candidates
                ],
                parent_root=self.suite_root,
                policy_profile=self.base_suite.policy_profile,
                postgres_dsn=self.postgres_dsn,
            )
        except ReleaseError as exc:
            raise AdaptationFailure(
                "suite_unproved", f"{exc.code}: {exc.detail}"
            ) from exc
        self._suite = (root, suite, True)
        return self._suite

    # --- what the session reads -----------------------------------------------------------

    def brief(self, *, full_scenarios: bool = True) -> str:
        """Index for the tool-using builder; deduplicated full context for one-shot auto mode."""
        scenarios = []
        checks = {}
        for entry in self.base_suite.scenarios:
            scenario = read_folder(self.suite_root, Path(entry.path).name)
            if full_scenarios:
                scenarios.append(self._scenario_detail(entry.key, scenario))
                for name in scenario.sub_goals:
                    if (
                        name not in checks
                        and (goal := self.catalogue.named(name)) is not None
                    ):
                        checks[name] = goal.model_dump(mode="json")
            else:
                scenarios.append(
                    {
                        "scenario_key": entry.key,
                        "name": scenario.name,
                        "reference_tools": sorted(
                            {
                                step.tool
                                for steps in [scenario.solution, *scenario.alternatives]
                                for step in steps
                            }
                        ),
                        "checks": scenario.sub_goals,
                    }
                )
        agent = self.profile.target
        lines = [
            f"Mode: {self.mode.value}.",
            f"Agent: {agent.get('name') or 'unnamed'} ({self.profile.connector}).",
            "\nENVIRONMENT TOOLS:\n"
            + json.dumps(
                [one.model_dump(mode="json") for one in self.environment_tools],
                indent=1,
            ),
            "\nENVIRONMENT POLICY:\n"
            + json.dumps(self.policy.model_dump(mode="json"), indent=1),
            "\nWORLD TABLES: "
            + _tables(self._world_database())
            + " (rows: world_rows)",
            "\nTHE AGENT (provider profile, redacted):\n" + _agent_summary(agent),
            "\nTHE AGENT'S ADMITTED TOOLS:\n"
            + json.dumps(self.profile.agent_tools, indent=1),
            "\nSCENARIOS (references use environment vocabulary; checks are catalogue keys):\n"
            + json.dumps(scenarios, indent=1, ensure_ascii=False),
        ]
        if full_scenarios:
            lines.append(
                "\nSHARED CHECK CATALOGUE:\n"
                + json.dumps(checks, indent=1, ensure_ascii=False)
            )
        else:
            lines.append(
                "\nThis is a scenario index. Use read_adaptation_detail(kind='scenario', key=scenario_key) "
                "for instructions, persona, setup and reference solutions, and kind='check', key=check_name "
                "for a check's definition. Follow next_offset until null to read a complete detail. "
                "submit_binding derives trajectories; fetch details when needed to resolve a mapping or proof failure."
            )
        environment = {tool.name: tool.parameters for tool in self.environment_tools}
        mismatched = {
            str(tool["name"]): problems
            for tool in self.profile.agent_tools
            if str(tool.get("name")) in environment
            and (
                problems := argument_mismatches(
                    tool.get("parameters") or {}, environment[str(tool["name"])]
                )
            )
        }
        if self.identity is not None:
            lines.append(
                "\nThe agent's tools are some of the environment's, each called as-is: the "
                "harness submitted the binding that maps each onto itself, so the agent is served "
                "its own tools and no others. Resubmit only to change it; run_proof next."
            )
        if mismatched and self.identity is None:
            lines.append(
                "\nSAME NAME, DIFFERENT ARGUMENTS (these need a mapping like any other tool):\n"
                + json.dumps(mismatched, indent=1)
            )
        return "\n".join(lines)

    @staticmethod
    def _scenario_detail(key: str, scenario: Scenario) -> dict[str, Any]:
        return {
            "scenario_key": key,
            "name": scenario.name,
            "instruction": scenario.instruction,
            "persona": scenario.persona.model_dump(mode="json")
            if scenario.persona
            else {},
            "setup_code": scenario.setup_code,
            "reference_solution": [
                {"tool": step.tool, "arguments": step.arguments}
                for step in scenario.solution
            ],
            "alternatives": [
                [{"tool": step.tool, "arguments": step.arguments} for step in steps]
                for steps in scenario.alternatives
            ],
            "checks": scenario.sub_goals,
        }

    def read_adaptation_detail(self, kind: str, key: str, offset: int = 0) -> str:
        """Read sealed evaluator context by identifier, in lossless bounded pages."""
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if kind == "scenario":
            entry = next(
                (one for one in self.base_suite.scenarios if one.key == key), None
            )
            if entry is None:
                raise ValueError("unknown scenario key; use a key from the brief")
            scenario = read_folder(self.suite_root, Path(entry.path).name)
            if scenario is None:
                raise ValueError("the indexed scenario is missing from the suite")
            detail = self._scenario_detail(key, scenario)
        elif kind == "check":
            goal = self.catalogue.named(key)
            if goal is None:
                raise ValueError("unknown check key; use a check name from the brief")
            detail = goal.model_dump(mode="json")
        else:
            raise ValueError("kind must be scenario or check")
        text = json.dumps(detail, ensure_ascii=False, indent=1)
        if offset >= len(text):
            raise ValueError("offset is past the end of this detail")
        end = offset + _DETAIL_PAGE_CHARS
        return json.dumps(
            {
                "kind": kind,
                "key": key,
                "offset": offset,
                "total_chars": len(text),
                "next_offset": end if end < len(text) else None,
                "text": text[offset:end],
            },
            ensure_ascii=False,
        )

    def _world_database(self) -> Path:
        return self.target_root / "world" / "world.sqlite"

    def world_rows(self, table: str) -> str:
        return _world_rows(self._world_database(), table)

    # --- binding, proof, conflicts --------------------------------------------------------

    def freeze_pairing(self, pairing: Any) -> None:
        """Raises `AdaptationFailure` (`adaptation_pairing_invalid`) for a pairing that names a
        tool neither side has."""
        self.pairing = frozen_pairing(
            pairing,
            self.environment_tools,
            [str(one["name"]) for one in self.profile.agent_tools],
        )

    def _identity(self) -> dict[str, Any] | None:
        """`identity_mapping`, held to the reviewed pairing: a tool paired with nothing is
        unsupported, and one paired with another tool needs a mapping written."""
        mapping = identity_mapping(self.profile, self.environment_tools)
        if mapping is None or self.pairing is None:
            return mapping
        if any(paired not in (None, name) for name, paired in self.pairing.items()):
            return None
        return {
            "tools": [
                entry
                if self.pairing.get(entry["agent_tool"])
                else {
                    "agent_tool": entry["agent_tool"],
                    "unsupported": "the reviewed pairing gives it no environment tool",
                }
                for entry in mapping["tools"]
            ]
        }

    def submit_binding(self, body: Mapping[str, Any]) -> tuple[bool, str]:
        if self.recovery is not None:
            return (
                False,
                "Waiting for the person. Call request_adaptation_help; do not revise the binding yet.",
            )
        if self.mode is not BindingMode.TOOL_ROUTED:
            return False, f"mode is {self.mode.value}: there is no binding to write"
        try:
            draft = parse_binding_draft(body)
        except (TypeError, ValueError) as exc:
            return False, str(exc)
        try:
            binding = seal_binding(
                self.profile,
                BindingMode.TOOL_ROUTED,
                draft.mapping,
                environment_root=self.target_root,
                environment_tools=self.environment_tools,
            )
        except ReleaseError as exc:
            return False, "\n".join(exc.detail.splitlines() or [exc.code])
        if self.pairing is not None and (
            unlike := pairing_problems(binding, self.pairing, self.environment_tools)
        ):
            return False, "not the reviewed pairing:\n" + "\n".join(unlike)
        # The harness writes every trajectory the binding determines, and those stand: a
        # written one is taken only for a scenario code could not derive.
        derived = derive_trajectories(
            binding,
            (
                (entry.key, scenario.solution, scenario.alternatives)
                for entry in self.base_suite.scenarios
                if (scenario := read_folder(self.suite_root, Path(entry.path).name))
                is not None
            ),
            self.environment_tools,
        )
        written = {
            key: calls
            for key, calls in draft.trajectories.items()
            if key not in derived.trajectories
        }
        replaced = sorted(set(draft.trajectories) & set(derived.trajectories))
        draft.trajectories = {**derived.trajectories, **written}
        problems: list[str] = []
        keys = {entry.key for entry in self.base_suite.scenarios}
        agent_tools = sorted(one["name"] for one in self.profile.agent_tools)
        for key, calls in written.items():
            if key not in keys:
                problems.append(f"trajectory {key}: the suite has no such scenario")
                continue
            for index, call in enumerate(calls, start=1):
                if not (
                    isinstance(call, Mapping)
                    and call.get("tool") in agent_tools
                    and isinstance(call.get("arguments"), Mapping)
                ):
                    problems.append(
                        f"trajectory {key} call {index} must be "
                        f"{{tool: one of {agent_tools}, arguments: object}}"
                    )
                # A call the agent's own schema refuses is not one it can make, so it proves
                # nothing about the agent.
                elif refused := agent_call_problems(
                    binding.agent_tools, call["tool"], call["arguments"]
                ):
                    problems.append(
                        f"trajectory {key} call {index}: the agent's {call['tool']} schema "
                        f"refuses it: {'; '.join(refused)}"
                    )
        problems.extend(
            f"extension candidate {one['agent_tool']}: not an admitted agent tool"
            for one in draft.extension_candidates
            if one["agent_tool"] not in agent_tools
        )
        if problems:
            return False, "\n".join(problems)
        self.draft, self.binding, self.proof, self.verdicts = draft, binding, None, {}
        self._save_state(raw=dict(body))
        still = {
            key: reason
            for key, reason in derived.undecided.items()
            if key not in written
        }
        # A scenario none of whose routes the binding reaches is unscorable unless a trajectory
        # written in the agent's own tools solves it; run_proof proves that one like any other.
        closed = sorted(key for key in derived.unreached if key not in written)
        lines = [
            f"accepted as {binding.digest}: {len(derived.trajectories)} trajectories derived "
            f"from the reference solutions, {len(written)} written by you"
            + (
                f" ({len(replaced)} you wrote were set aside for the derived ones: "
                f"{', '.join(replaced)})"
                if replaced
                else ""
            )
            + (
                f", {len(closed)} scenarios use a tool no entry reaches (unscorable unless "
                f"you write a trajectory that solves them another way: {', '.join(closed)})"
                if closed
                else ""
            )
            + "."
        ]
        if still:
            lines.append(
                f"{len(still)} scenarios still need a trajectory from you (resubmit with them):"
            )
            lines.extend(f"- {key}: {reason}" for key, reason in sorted(still.items()))
        lines.append("run_proof next")
        return True, "\n".join(lines)

    def run_proof(self) -> tuple[bool, str]:
        if self.recovery is not None:
            return False, self.recovery_question()
        if self.mode is not BindingMode.TOOL_ROUTED:
            return False, f"mode is {self.mode.value}: there is no binding to prove"
        if self.draft is None:
            return False, "submit a binding first"
        suite_root, suite, _derived = self._suite_for_target()
        try:
            proof = prove_binding_on(
                suite_root,
                self.binding,
                self.draft.trajectories,
                environment_root=self.target_root,
                postgres_dsn=self.postgres_dsn,
            )
        except ReleaseError as exc:
            self.proof = None
            self.failed_proofs += 1
            if self.failed_proofs >= 2:
                self.pause_for_help(f"Proof could not finish: {exc.code}: {exc.detail}")
            self._save_state()
            return False, f"{exc.code}: {exc.detail}"
        self.proof = proof.model_dump(mode="json")
        self.verdicts = binding_verdicts(proof)
        passed = self._proved(suite.digest)
        failed = [
            {"scenario_key": key, "reason": verdict.reason}
            for key, verdict in sorted(self.verdicts.items())
            if verdict.status == "failed"
        ]
        proved = sum(v.status == "proved" for v in self.verdicts.values())
        unscorable = sum(v.status == "unscorable" for v in self.verdicts.values())
        self.failed_proofs = 0 if passed else self.failed_proofs + 1
        if not passed:
            if gaps := self.capability_gaps():
                self.pause_for_help(
                    "The reviewed tools cannot supply the required inputs: "
                    + "; ".join(gaps)
                )
            elif self.failed_proofs >= 2:
                self.pause_for_help(
                    "The mapping still cannot be proved after a repair attempt."
                )
        self._save_state()
        lines = [
            ("Proved." if passed else "Not proved.")
            + f" {proved} proved, {len(failed)} failed, {unscorable} unscorable.",
            *[f"{one['scenario_key']}: failed: {one['reason']}" for one in failed],
        ]
        if not passed and not failed:
            lines.append("At least one scenario must be proved.")
        if unscorable:
            lines.append(
                "Unscorable cases require tools outside this binding; they are not proof failures."
            )
        if self.recovery is not None:
            lines.append(
                "Paused for the person: call request_adaptation_help. Do not keep submitting or proving."
            )
        elif not passed:
            lines.append(
                "Repair the failures once, or call request_adaptation_help if the reviewed pairing cannot satisfy them."
            )
        return passed, "\n".join(lines)

    def capability_gaps(self) -> list[str]:
        """Missing inputs in every allowed route cannot be repaired with this pairing.

        Inspect the real schemas and references, not the model's explanation of failure.
        A submitted binding may rename an argument or obtain it from an earlier step;
        those are still repairable and must go through proof.
        """
        agents = {tool["name"]: tool for tool in self.profile.agent_tools}
        worlds = {tool.name: tool for tool in self.environment_tools}
        entries = [
            entry
            for entry in getattr(self.binding, "tools", [])
            if isinstance(entry, MappedToolBinding)
        ]
        pairing = self.pairing
        if pairing is None:
            pairing = {
                step.tool: entry.agent_tool for entry in entries for step in entry.steps
            }
        failed = {
            key for key, verdict in self.verdicts.items() if verdict.status == "failed"
        }
        gaps = []
        unpaired_gaps = []
        has_paired_route = False
        for entry in self.base_suite.scenarios:
            # A partial suite can legitimately leave other cases unscorable. Only its
            # failed cases are blockers once a proof has identified them.
            if self.proof is not None and failed and entry.key not in failed:
                continue
            scenario = read_folder(self.suite_root, Path(entry.path).name)
            routes = [scenario.solution, *scenario.alternatives]
            paired_routes = [
                route
                for route in routes
                if all(pairing.get(call.tool) for call in route)
            ]
            has_paired_route = has_paired_route or bool(paired_routes)
            route_gaps = []
            for route in routes:
                problems = []
                for call in route:
                    agent_name = pairing.get(call.tool)
                    if not agent_name or agent_name not in agents:
                        problems.append(f"no agent tool for {call.tool}")
                        continue
                    available = set(
                        (agents[agent_name].get("parameters") or {}).get("properties")
                        or {}
                    )
                    required = set(call.arguments or {}) | set(
                        worlds[call.tool].parameters.get("required") or []
                    )
                    supplied = set(available)
                    for binding_entry in entries:
                        if binding_entry.agent_tool != agent_name:
                            continue
                        for step in binding_entry.steps:
                            if step.tool != call.tool:
                                continue
                            for name, value in step.arguments.items():
                                leaves = value.leaves()
                                declared = all(
                                    leaf.arg is None
                                    or leaf.arg.split(".")[0] in available
                                    for leaf in leaves
                                )
                                dynamic = any(
                                    leaf.form in {"arg", "step", "fixture"}
                                    for leaf in leaves
                                )
                                schema = (
                                    worlds[call.tool].parameters.get("properties") or {}
                                ).get(name, {})
                                if not isinstance(schema, Mapping):
                                    schema = {}
                                defaulted = value.form == "const" and (
                                    (
                                        "default" in schema
                                        and value.const == schema["default"]
                                    )
                                    or schema.get("enum") == [value.const]
                                )
                                # A fabricated constant is not an input the agent can
                                # supply (notably an approval or identity token).
                                if declared and (dynamic or defaulted):
                                    supplied.add(name)
                    if missing := sorted(required - supplied):
                        problems.append(
                            f"{agent_name} lacks inputs for {call.tool}: {', '.join(missing)}"
                        )
                route_gaps.append(problems)
            if route_gaps and all(route_gaps):
                # Unpaired cases are intentionally outside the selected scope. They
                # must not block proving the remaining, paired cases.
                detail = f"{entry.key}: " + "; ".join(
                    dict.fromkeys(p for route in route_gaps for p in route)
                )
                if paired_routes:
                    gaps.append(detail)
                else:
                    unpaired_gaps.append(detail)
        return gaps or (unpaired_gaps if not has_paired_route else [])

    def pause_for_help(self, reason: str) -> None:
        if self.recovery is None:
            gaps = self.capability_gaps()
            self.recovery = {
                "kind": "adaptation_recovery",
                "repairable": not bool(gaps),
                "capability_gaps": gaps,
                "reason": reason,
                "proof_checked": self.proof is not None,
                "failed": [
                    {"scenario_key": key, "reason": verdict.reason}
                    for key, verdict in sorted(self.verdicts.items())
                    if verdict.status == "failed"
                ],
                "proved": sum(v.status == "proved" for v in self.verdicts.values()),
                "unscorable": sum(
                    v.status == "unscorable" for v in self.verdicts.values()
                ),
            }
            self._save_state()

    def recovery_question(self) -> str:
        recovery = self.recovery or {}
        lines = ["The adaptation needs your input.", recovery.get("reason", "")]
        lines += [
            f"• {one['scenario_key']}: {one['reason']}"
            for one in recovery.get("failed", [])[:8]
        ]
        if recovery.get("proof_checked") is False:
            lines.append("This binding has no completed proof yet.")
        else:
            lines.append(
                f"{recovery.get('proved', 0)} proved; {len(recovery.get('failed', []))} failed; "
                f"{recovery.get('unscorable', 0)} outside this agent's tool scope."
            )
        if recovery.get("repairable", True):
            lines.append(
                "You can allow another repair attempt with the current pairing, or change the mapping or agent "
                "in a new adaptation. A revised mapping needs fresh proof. Failed cases cannot be silently excluded."
            )
        else:
            lines.extend(recovery.get("capability_gaps", []))
            lines.append(
                "Repair cannot add capabilities to the agent. Change the mapping or agent, or cancel this adaptation."
            )
        return "\n".join(lines)

    async def resolve_blocker(self, approve: Approve) -> tuple[bool, str]:
        if self.done:
            return False, "The adaptation has already ended."
        if self.recovery is None:
            return False, "No recovery decision is pending."
        # Older paused attempts did not record capability gaps. Recheck their actual
        # schemas before offering another paid attempt.
        if gaps := self.capability_gaps():
            self.recovery.update(repairable=False, capability_gaps=gaps)
            self._save_state()
        repairable = self.recovery.get("repairable", True)
        options = ["Change mapping or agent", "Cancel adaptation"]
        if repairable:
            options.insert(0, "Try repairing this mapping")
        answer = str(await approve(self.recovery_question(), options)).strip()
        if answer == "Try repairing this mapping" and repairable:
            self.recovery = None
            self.failed_proofs = 0
            self._save_state()
            return (
                False,
                "The person authorized another repair attempt. Keep the reviewed pairing and run fresh proof before approval.",
            )
        if answer == "Change mapping or agent":
            self.fail(
                "adaptation_revision_requested",
                "The person chose to revise the mapping or agent. Start a new adaptation from this ready environment; the new pairing must be reviewed and proved.",
            )
            return (
                False,
                "Stopped at the person's request. Use Change mapping or agent on the review page to start again. No environment was created.",
            )
        if answer == "Cancel adaptation":
            self.declined = answer
            self._save_state()
            self.fail(
                "adaptation_declined",
                "The person cancelled the adaptation after reviewing the proof blocker.",
            )
            return False, "The adaptation was cancelled. No environment was created."
        return (
            False,
            "Still paused. Choose a recovery option; a typed answer does not change the reviewed pairing or approve a failed proof.",
        )

    def _proved(self, suite_digest: str) -> bool:
        if self.proof is None or self.binding is None:
            return False
        return bool(
            self.proof.get("passed")
            and self.proof["binding"]["digest"] == self.binding.digest
            and self.proof["suite"]["digest"] == suite_digest
            and not any(v.status == "failed" for v in self.verdicts.values())
            and any(v.status == "proved" for v in self.verdicts.values())
        )

    def report_conflicts(self, items: Sequence[Any]) -> tuple[bool, str]:
        rules = {rule.id: rule for rule in self.policy.rules}
        problems: list[str] = []
        conflicts: list[dict[str, str]] = []
        for index, item in enumerate(items, start=1):
            if not isinstance(item, Mapping):
                problems.append(f"conflict {index}: must be an object")
                continue
            rule = rules.get(str(item.get("rule") or ""))
            agent = str(item.get("agent") or "").strip()
            if rule is None:
                problems.append(
                    f"conflict {index}: rule must be one of {sorted(rules)}"
                )
            if not agent:
                problems.append(
                    f"conflict {index}: quote what the agent's instructions say"
                )
            if rule is not None and agent:
                conflicts.append({"rule": rule.id, "policy": rule.text, "agent": agent})
        if problems:
            return False, "\n".join(problems)
        self.conflicts = conflicts
        self._save_state()
        return True, (
            f"{len(conflicts)} conflict(s) recorded"
            if conflicts
            else "no conflicts recorded"
        )

    # --- finishing ------------------------------------------------------------------------

    def unfinished(self) -> list[str]:
        missing: list[str] = []
        if self.recovery is not None:
            missing.append("waiting for the person to resolve the adaptation blocker")
        if self.mode is BindingMode.TOOL_ROUTED:
            if self.draft is None:
                missing.append("no binding has been submitted")
            else:
                _root, suite, _derived = self._suite_for_target()
                if not self._proved(suite.digest):
                    missing.append(
                        "the current binding has not passed run_proof: every scenario must be "
                        "proved or unscorable, and at least one proved"
                    )
        if self.conflicts is None:
            missing.append(
                "report_conflicts has not been called (an empty list when there are none)"
            )
        return missing

    def approval_question(self) -> str:
        agent = self.profile.target.get("name") or "the agent"
        environment = self.releases[-1]["name"]
        # One fact per line: the chat shows this as plain text, and a reviewer reads the
        # mapping first. Unscorable scenarios are counted, not listed; the environment's
        # composition lists each one.
        lines = [f"Use this binding for {agent} on {environment}?"]
        mapped, unsupported, _candidates, unscorable = self._outcome()
        if mapped:
            lines += ["", f"Mapped tools ({len(mapped)}):"]
            lines += [
                f"• {one['agent_tool']} → {' + '.join(one['steps'])}" for one in mapped
            ]
        if unsupported:
            lines += ["", f"Unsupported tools ({len(unsupported)}):"]
            lines += [f"• {one['agent_tool']}: {one['reason']}" for one in unsupported]
        if self.conflicts:
            lines += ["", f"Policy conflicts ({len(self.conflicts)}):"]
            lines += [
                f"• {one['rule']}: policy says '{one['policy']}', the agent says '{one['agent']}'"
                for one in self.conflicts
            ]
        total = len(self.base_suite.scenarios)
        lines += ["", f"Scenarios: {total - len(unscorable)} of {total} can be scored."]
        if unscorable:
            lines.append(
                f"{len(unscorable)} need a tool this agent doesn't have, so they are left "
                "out of its score (listed on the environment's Composition)."
            )
        lines.append("The test suite is unchanged.")
        return "\n".join(lines)

    def approval_data(self) -> dict[str, Any]:
        """What the approval question says, as data, for a page that shows it as a review."""
        mapped, unsupported, _candidates, unscorable = self._outcome()
        total = len(self.base_suite.scenarios)
        return {
            "mapped": [
                {"agent_tool": one["agent_tool"], "steps": list(one["steps"])}
                for one in mapped
            ],
            "unsupported": [
                {"agent_tool": one["agent_tool"], "reason": one["reason"]}
                for one in unsupported
            ],
            "unscorable": [
                {"scenario_key": one["scenario_key"], "reason": one["reason"]}
                for one in unscorable
            ],
            "conflicts": [dict(one) for one in self.conflicts or []],
            "total": total,
            "scorable": total - len(unscorable),
        }

    def _outcome(
        self,
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, str]],
        list[dict[str, str]],
    ]:
        if self.mode is not BindingMode.TOOL_ROUTED:
            return self.alignment["mapped"], [], [], self.alignment["unscorable"]
        mapped: list[dict[str, Any]] = []
        unsupported: list[dict[str, Any]] = []
        for entry in self.binding.tools:
            body = entry.model_dump(mode="json")
            if body.get("unsupported"):
                unsupported.append(
                    {"agent_tool": body["agent_tool"], "reason": body["unsupported"]}
                )
            else:
                mapped.append(
                    {
                        "agent_tool": body["agent_tool"],
                        "steps": [step["tool"] for step in body["steps"]],
                    }
                )
        names = {one["agent_tool"] for one in unsupported}
        candidates = [
            one
            for one in (self.draft.extension_candidates if self.draft else [])
            if one["agent_tool"] in names
        ]
        unscorable = [
            {"scenario_key": key, "reason": verdict.reason}
            for key, verdict in sorted(self.verdicts.items())
            if verdict.status == "unscorable"
        ]
        return mapped, unsupported, candidates, unscorable

    async def finish(self, approve: Approve) -> tuple[bool, str]:
        if self.recovery is not None:
            return await self.resolve_blocker(approve)
        missing = self.unfinished()
        if missing:
            return False, "Not finished:\n- " + "\n- ".join(missing)
        answer = str(await approve(self.approval_question(), ["yes", "no"])).strip()
        if answer.lower() not in _YES:
            self.declined = answer or "no"
            self._save_state()
            return False, (
                f"The person did not approve ({self.declined!r}). Ask what they want changed "
                "and revise, or call stop_adaptation."
            )
        self.seal()
        return True, "Sealed. The adaptation is complete."

    def seal(self) -> None:
        _root, suite, derived = self._suite_for_target()
        mapped, unsupported, candidates, unscorable = self._outcome()
        if self.mode is BindingMode.TOOL_ROUTED:
            write_json(self.output / BINDING_PROOF, self.proof)
            write_json(
                self.output / TRAJECTORIES,
                {
                    key: calls
                    for key, calls in self.draft.trajectories.items()
                    if getattr(self.verdicts.get(key), "status", None) == "proved"
                },
            )
        write_json(
            self.output / BINDING, self.binding.model_dump(mode="json", by_alias=True)
        )
        self.alignment.update(
            mapped=mapped,
            unsupported=unsupported,
            extension_candidates=candidates,
            unscorable=unscorable,
            conflicts=list(self.conflicts or []),
        )
        self._finish(
            {
                "schema_version": RESULT_SCHEMA,
                "status": "completed",
                "failure": None,
                "environment": self.releases,
                "suite": {
                    "digest": suite.digest,
                    "name": suite.name,
                    "derived": derived,
                },
                "binding": {"digest": self.binding.digest, "mode": self.mode.value},
                # What a run's manifest freezes, so compose reads only this proof's statuses.
                "binding_proof": self.proof_ref(),
                "alignment": self.alignment,
            }
        )

    def proof_ref(self) -> dict[str, str] | None:
        if self.mode is not BindingMode.TOOL_ROUTED:
            return None
        from ..binding_proof import BindingProofV1, proof_digest

        return {"digest": proof_digest(BindingProofV1.model_validate(self.proof))}

    def fail(self, code: str, message: str) -> None:
        result = failed_result(code, message)
        result["environment"] = self.releases
        self._finish(result)

    def stop_code(self) -> str:
        return "adaptation_declined" if self.declined else "binding_unproved"

    def _finish(self, result: dict[str, Any]) -> None:
        write_json(self.output / RESULT, result)
        self.done = True
        if self.finished_marker is not None:
            write_json(self.finished_marker, {"status": result["status"]})

    # --- state ----------------------------------------------------------------------------

    def _save_state(self, *, raw: dict[str, Any] | None = None) -> None:
        state = self._read_state()
        if raw is not None:
            state["draft"] = raw
        state["proof"] = self.proof
        state["conflicts"] = self.conflicts
        state["declined"] = self.declined
        state["failed_proofs"] = self.failed_proofs
        state["recovery"] = self.recovery
        write_json(self.output / STATE, state)

    def _read_state(self) -> dict[str, Any]:
        try:
            body = json.loads((self.output / STATE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return body if isinstance(body, dict) else {}

    def _restore(self) -> None:
        state = self._read_state()
        self.done = (self.output / RESULT).is_file()
        if state.get("draft") and self.mode is BindingMode.TOOL_ROUTED:
            accepted, _said = self.submit_binding(state["draft"])
            proof = state.get("proof")
            if (
                accepted
                and isinstance(proof, dict)
                and (proof.get("binding", {}).get("digest") == self.binding.digest)
            ):
                from ..binding_proof import BindingProofV1

                self.proof = proof
                self.verdicts = binding_verdicts(BindingProofV1.model_validate(proof))
        if isinstance(state.get("conflicts"), list):
            self.conflicts = state["conflicts"]
        self.declined = str(state.get("declined") or "")
        self.failed_proofs = int(state.get("failed_proofs") or 0)
        self.recovery = state.get("recovery")
        self._save_state()

    def fingerprint(self) -> str:
        """Changes whenever the work moves: what the builder's idle check compares."""
        try:
            return (self.output / STATE).read_text(encoding="utf-8")
        except OSError:
            return ""


def binding_server(workbench: Workbench, approve: Approve) -> Any:
    """The tools the session drafts through; every one is checked here, not trusted."""
    import asyncio

    from ..backends import tool, tool_server
    from ..tools import schema

    @tool(
        "world_rows",
        "Rows of one world table (at most 200): the real formats of names, dates, identifiers "
        "and enum values.",
        schema({"table": str}, ["table"]),
    )
    async def world_rows(args: dict[str, Any]) -> dict[str, Any]:
        return _say(workbench.world_rows(str(args.get("table") or "")))

    @tool(
        "read_adaptation_detail",
        "Read a scenario or shared check from the sealed suite. Returns a JSON text page; "
        "pass next_offset as offset until next_offset is null to read the complete detail.",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["scenario", "check"]},
                "key": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
            },
            "required": ["kind", "key"],
            "additionalProperties": False,
        },
    )
    async def read_adaptation_detail(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return _say(
                workbench.read_adaptation_detail(
                    str(args.get("kind") or ""),
                    str(args.get("key") or ""),
                    args.get("offset", 0),
                )
            )
        except ValueError as exc:
            return _say(str(exc), error=True)

    @tool(
        "submit_binding",
        "Submit the complete binding. Trajectories are optional: the harness derives one for "
        "every scenario the binding inverts and says which still need yours. Each argument is "
        "JSON text.",
        {
            "type": "object",
            "properties": {
                "binding": {
                    "type": "string",
                    "description": "JSON object {tools, fixtures, aliases, rendering}",
                },
                "trajectories": {
                    "type": "string",
                    "description": "JSON object {scenario_key: [{tool, arguments}]}, only for "
                    "scenarios the harness could not derive (the harness's win where both exist)",
                },
                "extension_candidates": {
                    "type": "string",
                    "description": "JSON list [{agent_tool, reason}]: unsupported agent tools "
                    "that act on business state this environment lacks",
                },
            },
            "required": ["binding"],
        },
    )
    async def submit_binding(args: dict[str, Any]) -> dict[str, Any]:
        try:
            body = {
                "binding": _json_argument(args, "binding"),
                "trajectories": _json_argument(args, "trajectories"),
                "extension_candidates": _json_argument(
                    args, "extension_candidates", []
                ),
            }
        except ValueError as exc:
            return _say(f"not accepted: {exc}", error=True)
        accepted, said = await asyncio.to_thread(workbench.submit_binding, body)
        return _say(said if accepted else f"not accepted:\n{said}", error=not accepted)

    @tool(
        "run_proof",
        "Prove the submitted binding on a fresh PostgreSQL world for every scenario; returns "
        "each scenario's status and why.",
        schema({}, []),
    )
    async def run_proof(_args: dict[str, Any]) -> dict[str, Any]:
        try:
            passed, said = await asyncio.to_thread(workbench.run_proof)
        except AdaptationFailure as exc:
            passed, said = False, f"{exc.code}: {exc.message}"
            workbench.pause_for_help(said)
        if workbench.recovery is not None:
            _finished, decision = await workbench.resolve_blocker(approve)
            said += "\n" + decision
        return _say(said, error=not passed)

    @tool(
        "request_adaptation_help",
        "Pause and ask the person when the reviewed pairing or agent behavior cannot satisfy a scenario. "
        "Explain the blocker; never change the pairing or drop a failed case yourself.",
        schema({"reason": str}, ["reason"]),
    )
    async def request_adaptation_help(args: dict[str, Any]) -> dict[str, Any]:
        if workbench.done:
            return _say("The adaptation has already ended.")
        workbench.pause_for_help(
            str(args.get("reason") or "The mapping needs review.").strip()
        )
        _finished, said = await workbench.resolve_blocker(approve)
        return _say(said)

    @tool(
        "report_conflicts",
        "Every environment policy rule the agent's own instructions contradict or ignore: "
        "JSON list [{rule: <policy rule id>, agent: <what the agent's instructions say>}]. "
        "An empty list when there are none.",
        schema({"conflicts": str}, ["conflicts"]),
    )
    async def report_conflicts(args: dict[str, Any]) -> dict[str, Any]:
        try:
            items = _json_argument(args, "conflicts", [])
        except ValueError as exc:
            return _say(f"not recorded: {exc}", error=True)
        if not isinstance(items, list):
            return _say("not recorded: conflicts must be a JSON list", error=True)
        accepted, said = workbench.report_conflicts(items)
        return _say(said if accepted else f"not recorded:\n{said}", error=not accepted)

    @tool(
        "finish_adaptation",
        "Check the proof and conflicts, ask the person to approve the binding, and seal it.",
        schema({}, []),
    )
    async def finish_adaptation(_args: dict[str, Any]) -> dict[str, Any]:
        if workbench.done:
            return _say("The adaptation is already finished.")
        try:
            finished, said = await workbench.finish(approve)
        except AdaptationFailure as exc:
            return _say(f"{exc.code}: {exc.message}", error=True)
        return _say(said, error=not finished)

    @tool(
        "stop_adaptation",
        "End the adaptation without a binding, when it cannot be proved or the person does "
        "not want it. Give the reason.",
        schema({"reason": str}, ["reason"]),
    )
    async def stop_adaptation(args: dict[str, Any]) -> dict[str, Any]:
        if workbench.done:
            return _say("The adaptation is already finished.")
        reason = (
            str(args.get("reason") or "").strip() or "The binding cannot be proved."
        )
        workbench.pause_for_help(reason)
        _finished, said = await workbench.resolve_blocker(approve)
        return _say(said)

    return tool_server(
        name="adaptation",
        version="0.1.0",
        tools=[
            world_rows,
            read_adaptation_detail,
            submit_binding,
            run_proof,
            request_adaptation_help,
            report_conflicts,
            finish_adaptation,
            stop_adaptation,
        ],
    )


# --- helpers ------------------------------------------------------------------------------


def _say(text: str, *, error: bool = False) -> dict[str, Any]:
    body: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        body["is_error"] = True
    return body


def _json_argument(args: Mapping[str, Any], name: str, default: Any = None) -> Any:
    raw = args.get(name)
    if raw in (None, ""):
        return default
    if not isinstance(raw, str):
        return raw
    return json.loads(raw)


def _world_rows(database: Path, table: str) -> str:
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        tables = {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if table not in tables:
            return f"no table {table!r}; tables: {', '.join(sorted(tables))}"
        cursor = connection.execute(f'SELECT * FROM "{table}" LIMIT {_ROW_LIMIT}')
        columns = [column[0] for column in cursor.description]
        return json.dumps(
            [dict(zip(columns, row)) for row in cursor.fetchall()], default=str
        )
    finally:
        connection.close()


def _tables(database: Path) -> str:
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        names = [
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        counts = {
            name: connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            for name in names
        }
    finally:
        connection.close()
    return ", ".join(f"{name} ({count} rows)" for name, count in counts.items())


def _agent_summary(agent: Mapping[str, Any], limit: int = 8000) -> str:
    keep = {
        key: agent.get(key)
        for key in (
            "name",
            "begin_message",
            "general_prompt",
            "instructions",
            "first_message",
            "model",
            "states",
            "conversation_flow",
        )
        if agent.get(key) not in (None, "", [], {})
    }
    text = json.dumps(keep, indent=1, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "\n...(truncated)"
