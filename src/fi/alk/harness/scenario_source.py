"""The scenario-source adapter: reads generated scenario documents out of the bundle (code-as-text,
on the on-disk layout `folder.py` documents) and turns them into the `Scenario`/`SubGoal` objects
`hosted_scheduler.py` actually drives.

Deliberately does NOT import `fi.alk.harness.folder` or `fi.alk.harness.scenario` for the model:
both exist at HEAD, but HEAD's `Scenario` carries no `scenario_key`/`scenario_id` (those are
pr63-only) and its default `extra="ignore"` would silently discard exactly the two fields the
scheduler needs off a `scenario.json` written in the newer shape. So this module reads
`scenario.json` as a plain dict and pulls fields out by key, mirroring the documented layout
instead of depending on either model -- see the report's design-decisions section for the
consequences of that choice (HEAD-model drift).

Authoring registers every validated scenario through the platform's keyed
`provision` operation and then stops. A later simulation-only job carries an
immutable execution manifest; the adapter selects and expands those authored
scenarios without provisioning or authoring again. Platform identities are
always matched by `scenario_key`, never response position.
"""

from __future__ import annotations

import asyncio
import ast
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from pydantic import ValidationError

from .. import __version__ as _sdk_version
from ..providers.agent import AgentBuildError, _redact, build_authored_agent
from . import outbound as ob
from .catalogue import CATALOGUE, NO_OVERLAY, SubGoal
from .contract import AgentContract
from .framework_detection import (
    FrameworkFolders,
    contract_framework_language,
    detect_framework,
)
from .job import FailureDomain, SourceKind
from .scenario import SurfaceTask
from .scenario_dates import (
    StaleDateWarning,
    find_stale_dates,
    resolve_relative_dates,
    warn_stale_dates,
)

if TYPE_CHECKING:
    from .hosted_entrypoint import ScenariosClient

# LAYOUT DECISION (contract-silent -- hosted-execution-seams.md v1.15 §2 never mentions scenario
# documents, and §7 assigns the on-disk layout to that contract, status "in review"). Scenario
# documents live at `<bundle_dir>/<SCENARIOS_DIRNAME>/<name>/...`, matching `folder.py`'s own
# `SCENARIOS` constant, so a write_folder destination of `<bundle_dir>` lands correctly with no
# translation. Kept as one module-level constant so a later contract can move it in one edit.
logger = logging.getLogger(__name__)

SCENARIOS_DIRNAME = "scenarios"

_CHECKS_DIRNAME = "checks"
_SCENARIO_JSON = "scenario.json"
_CATALOGUE_JSON = "sub_goals.json"
_SETUP_PY = "setup.py"
_READY_PY = "ready.py"

# R1-5: divergence (a) (compile once, at load) moves every scenario file's compile+exec into
# `asyncio.to_thread(load_scenarios, ...)`, OUTSIDE every phase budget the scheduler enforces
# (`SETUP_TIMEOUT_SECONDS`/`READY_TIMEOUT_SECONDS`/`CHECK_TIMEOUT_SECONDS` all apply downstream, to
# `_run_phase`). Pathological module-level code (`while True: pass`, a blocking socket read) would
# otherwise hang the load with zero terminal events, no timeout catching it, ever. One generous
# wall-clock budget here converts that hang into a typed terminal instead -- a worker thread cannot
# actually be killed, so this accepts a leaked thread over an unbounded one, on the reasoning that a
# terminal event today is strictly better than none ever.
_LOAD_TIMEOUT_SECONDS = 60.0


# Every scenario a job asked for is called. A job that wrote two hundred is asking for two hundred
# calls: that is the product, and calling fewer would quietly deliver a fraction of what somebody
# paid for. There is deliberately no setting here; a smaller run is a smaller `scenario_count`.
def sampled_for_calling(scenarios: Sequence[Any]) -> list[Any]:
    """Which scenarios this job calls, which is all of them."""
    return list(scenarios)


# The TEXT of a judged sub-goal's check is never persisted by `folder.py`'s `write_folder` (only
# `SubGoal.deterministic()` entries get a `checks/<name>.py` file) -- this fixed marker stands in
# for it so `SubGoal.judged` (mandatory; read by plain attribute access in `hosted_scheduler.py`)
# is never empty for a sub-goal this reader knows is judged. The round-trip loss this represents is
# recorded under CONTRACT QUESTIONS in the report.
_JUDGED_MARKER = "judged (reason not persisted by folder.py's on-disk layout)"


class AgentDocumentFailed(RuntimeError):
    """A build of a folder could not make its agent document. ``code`` and ``message`` go to the
    platform as the job's failure; the message never carries the customer's own field names."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ScenarioDocumentInvalid(RuntimeError):
    """A scenario folder under `<bundle_dir>/scenarios/` is unreadable or malformed: missing
    `scenario.json`, invalid JSON, a field of the wrong shape, or a `setup.py`/`ready.py`/
    `checks/<goal>.py` that will not compile. Raised rather than skipped -- `folder.py`'s own
    `read_all` swallows exactly this and continues, which is right for a human editing a suite by
    hand and wrong for a hosted job, where a bad scenario silently vanishing from the run reads as
    a suite that passed with fewer scenarios than it should have."""


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def does_nothing(function: Callable[..., object]) -> bool:
    """Whether scenario source is a single function whose body only returns None."""
    source = getattr(function, "_alk_source", None)
    entry = getattr(function, "_alk_entry", None)
    if not isinstance(source, str) or not entry:
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    body = [node for node in tree.body if not _is_docstring(node)]
    if len(body) != 1 or not isinstance(body[0], ast.FunctionDef):
        return False
    definition = body[0]
    if (
        definition.name != entry
        or definition.decorator_list
        or definition.args.defaults
        or any(definition.args.kw_defaults)
    ):
        return False
    return all(
        isinstance(node, ast.Pass)
        or (
            isinstance(node, ast.Return)
            and (
                node.value is None
                or (isinstance(node.value, ast.Constant) and node.value.value is None)
            )
        )
        for node in definition.body
        if not _is_docstring(node)
    )


def bundle_has_scenarios(bundle_dir: Path) -> bool:
    """The LAYOUT DECISION's presence test: `<bundle_dir>/scenarios/` exists and at least one of
    its subdirectories holds a `scenario.json`. Deliberately narrow -- an empty or missing
    `scenarios/` must not flip the wiring decision away from the safe `NotWiredScenarioSource`
    default. A bundle that means to carry scenarios but got the layout wrong fails loudly once
    `load_scenarios` actually reads it, not silently by being treated as scenario-free here.

    An unreadable `scenarios/` directory (permission denied, race with deletion, etc.) reports
    False rather than raising `OSError` (R1-1): this call sits in `hosted_entrypoint.py`'s wiring
    `if` BEFORE the `try`/`except` that maps `ScenarioDocumentInvalid` to a typed terminal, so an
    escape here would kill the whole guest process with no terminal event at all. Falling back to
    `NotWiredScenarioSource`'s existing typed failure is the safe direction -- the alternative of
    raising here has nowhere typed to land.
    """
    root = bundle_dir / SCENARIOS_DIRNAME
    if not root.is_dir():
        return False
    try:
        children = list(root.iterdir())
    except OSError:
        return False
    return any(
        (child / _SCENARIO_JSON).is_file() for child in children if child.is_dir()
    )


def _judged_placeholder_check(world: Any, calls: Any) -> None:
    """The check for a judged (non-deterministic) sub-goal: always reports "held", via the same
    convention a deterministic check uses. `SubGoalResult.judged` -- not this return value -- is
    what has to tell downstream a real judge still has to run; see CONTRACT QUESTIONS in the
    report for the gap that leaves (a judged-only scenario reports "passed" before any judge runs).
    """
    del world, calls
    return None


def _compile_entry(
    source: str,
    *,
    label: str,
    entry: str,
    allow_empty: bool = True,
    defer_execution: bool = False,
) -> Callable[..., object]:
    """One scenario code-text -> a bare callable that raises, compiled ONCE here rather than per
    call. Mirrors `folder.py`'s `_run` in exactly two respects: `compile(source, name, "exec")`
    into a fresh, empty-dict namespace with default builtins, and (when `allow_empty`)
    empty/whitespace-only source is a no-op success. Deliberately diverges from `_run` in the two
    respects the brief calls out:
    (a) compiling here, at load, turns a syntax error into one typed terminal for the whole job
    instead of a per-scenario fault discovered mid-run; (b) the compiled function is returned
    BARE, never wrapped in `_run`'s `Outcome` -- `hosted_scheduler.py`'s `_run_phase` is what
    classifies a raised exception into `setup_crashed`/`ready_broken`/`check_broken`/a timeout, and
    an `Outcome` return here would swallow every one of those before `_run_phase` ever saw it.
    `_run`'s complaint-sentence return convention (a non-None, non-True, non-empty-string value
    means "did not hold") is left untranslated for the same reason: `hosted_scheduler.py`'s own
    `_classify_ready`/`_classify_check` already own that classification on the return-VALUE side of
    this boundary; only the raise-vs-return boundary belongs to this module.

    `allow_empty=False` is for `check` entries only (R1-2): an EXISTING `checks/<name>.py` that is
    empty or whitespace-only compiles to nothing, and handing back a no-op "held" callable -- the
    right behavior for "no setup/ready code here" -- would silently turn "there is no check" into
    "the check passed": a vacuous deterministic pass, which is exactly what `hosted_scheduler.py`
    forbids one scenario level up ("scenario declared zero sub_goals"). Absence of the file
    entirely is what means "judged" (see `load_one`); an existing-but-empty file is malformed.
    """
    if not source.strip():
        if allow_empty:
            return lambda *args: None
        raise ScenarioDocumentInvalid(f"{label} defines no {entry}()")
    try:
        code = compile(source, f"<{label}>", "exec")
    except (SyntaxError, ValueError) as exc:
        # SyntaxError is the common case; a NUL byte in the source raises ValueError on some
        # interpreter versions (R1-1) rather than SyntaxError -- both are the same content defect.
        raise ScenarioDocumentInvalid(f"{label} would not compile: {exc}") from exc
    from .world.handler_child import (
        AUTHORED_EXCEPTIONS,
        guarded_builtins,
        should_propagate_authored_exception,
        track_interrupt,
    )

    allowed_imports = () if entry == "check" else ("fi.alk.harness.world.errors",)
    if defer_execution:
        definitions = ast.parse(source).body
        if not any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == entry
            for node in definitions
        ):
            raise ScenarioDocumentInvalid(f"{label} defines no {entry}()")

        def deferred(*args: object) -> object:
            # Compatibility for injected worlds; hosted worlds execute the source in a worker.
            from .checks import check_namespace

            namespace: dict[str, Any] = {
                **check_namespace(),
                "__builtins__": guarded_builtins(allowed=allowed_imports),
            }
            exec(code, namespace)  # noqa: S102 - compatibility for injected local worlds
            return namespace[entry](*args)

        deferred._alk_source = source
        deferred._alk_entry = entry
        return deferred
    from .checks import check_namespace

    # A scenario file's checks see the same names as every other check.
    namespace: dict[str, Any] = {
        **check_namespace(),
        "__builtins__": guarded_builtins(allowed=allowed_imports),
    }
    with track_interrupt() as interrupted:
        try:
            exec(code, namespace)  # noqa: S102 - scenario code is meant to be exec'd; see CONTRACT QUESTIONS
        except AUTHORED_EXCEPTIONS as exc:  # noqa: BLE001 - see R1-1
            if should_propagate_authored_exception(exc, interrupted=interrupted()):
                raise
            # A module-level `sys.exit()`/`raise SystemExit(...)` in the file itself is a malformed
            # document, not a request to shut the guest process down -- `SystemExit`/`KeyboardInterrupt`
            # are `BaseException`, not `Exception`, so a bare `except Exception` (the pre-R1-1 shape)
            # let them straight through this boundary and out of `run_job` with zero terminal events,
            # the guest exiting with whatever code the scenario file itself chose.
            raise ScenarioDocumentInvalid(f"{label} would not compile: {exc}") from exc
    function = namespace.get(entry)
    if not callable(function):
        raise ScenarioDocumentInvalid(f"{label} defines no {entry}()")
    function._alk_source = source
    function._alk_entry = entry
    return function


@dataclass(frozen=True)
class _CompiledSubGoal:
    """Satisfies `hosted_scheduler.SubGoal`: `name`/`judged` as plain attributes, `check` as a bare
    callable. Stored as instance DATA rather than a `def check(self, world, calls)` method so
    `goal.check(world, calls)` invokes the compiled function directly with exactly the two
    positional arguments `_run_phase` passes -- a real method would prepend `self` as a third."""

    name: str
    judged: str
    check: Callable[..., object]
    what: str = ""
    both: bool = False
    # The actor this sub-goal is about, if any.
    actor: str = ""
    compares: str = ""
    # Whose result: the task, or `worker:<id>`, whose check is given only that worker's calls.
    subject: str = "task"
    # Catalogue role/overlay/rule-guard metadata used by terminal grading to separate core steps from guards.
    role: str = ""
    overlay: str = ""
    covers_rules: tuple[str, ...] = ()

    @property
    def worker(self) -> str:
        return (
            self.subject[len("worker:") :] if self.subject.startswith("worker:") else ""
        )


@dataclass(frozen=True)
class _CompiledScenario:
    """Satisfies `hosted_scheduler.Scenario`. `scenario_key`/`scenario_id` are carried VERBATIM
    from the document, including an empty `scenario_id` -- synthesizing one here would hide that
    pre-allocation has not actually run (see CONTRACT QUESTIONS: receipts carry `scenario_id ""`
    until that seam is wired). `setup`/`ready` are likewise stored as data, for the same reason as
    `_CompiledSubGoal.check` above."""

    scenario_key: str
    scenario_id: str
    sub_goals: tuple[_CompiledSubGoal, ...]
    setup: Callable[[Any], object]
    ready: Callable[[Any], object]
    needs_tool_action: bool = True
    # Who this person is and what they came for, as the platform's own persona record. Read off the
    # same document and sent at pre-allocation, so a call can be read on the platform without the
    # scenario file beside it. Presentation only: nothing in the scheduler looks at it.
    presented: dict[str, Any] = field(default_factory=dict)
    # The fields `presented` is built from, uncut (`_presented(..., fields=True)`). The provision
    # payload cleans them and builds its record from them (TH-9500 cr2 M1, cr3 L4): `persona_of`
    # cuts `name`, `role` and `scenario_name` at 255 characters and rewrites the name it shows,
    # and a key cut or rewritten there no longer has a key's shape. Kept uncleaned, so loading a
    # scenario cleans and logs nothing; `presented` stays as written, since the judge reads it.
    presented_fields: dict[str, Any] = field(default_factory=dict)
    source_scenario_key: str | None = None
    # One correct way through the call: handed to reference checks and shown to the judge.
    solution: tuple[dict[str, Any], ...] = ()
    call_execution_id: str | None = None
    # The ids of the actors the scenario includes; it is skipped while they are off.
    actors: tuple[str, ...] = ()
    # Those of them that speak on the call: a call none of these reached is inconclusive.
    speaking_actors: tuple[str, ...] = ()
    # Optional Browser/Desktop CUA surface_task declaration (None on voice/chat scenarios).
    surface_task: SurfaceTask | None = None
    # Hardcoded calendar dates already in the past as of the run date (empty when none).
    stale_dates: tuple[StaleDateWarning, ...] = ()
    # Starts and pre-run threads are sent unmoved; only voice also sends the fixture.
    starts_with: dict[str, Any] | None = None
    pre_run: list[dict[str, Any]] | None = None
    voice_fixture: dict[str, Any] | None = None

    @property
    def requires_tool_evidence(self) -> bool:
        """Whether the scenario as authored needs captured tools."""
        return self.needs_tool_action and not self.starts_with


def _read_text(path: Path, *, label: str) -> str:
    """Missing is "" (mirrors `folder.py`'s own missing-setup/ready-is-empty convention); present
    but unreadable (permission denied, a directory instead of a file) or present but not valid
    UTF-8 is a typed `ScenarioDocumentInvalid`, never a raw `OSError`/`UnicodeDecodeError` escaping
    this module (R1-1) -- both are equally "this scenario folder is malformed", the same
    conclusion `load_one`'s other reads already reach for a bad `scenario.json`.
    """
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScenarioDocumentInvalid(
            f"{label}: cannot read {path.name}: {exc}"
        ) from exc


def _validate_subgoal_name(name: str, *, folder_name: str) -> None:
    """R1-3: `sub_goals[]` entries are used verbatim to build `checks/<name>.py` -- a path
    separator or a `..` segment lets a name escape `checks/` (and the sealed bundle) entirely: an
    absolute name execs an arbitrary file never hashed into the bundle's `files[]` (bypassing the
    §2e integrity seal), and a `../`-style traversal that resolves to nothing silently turns into a
    JUDGED sub-goal (`check_path.is_file()` is False) instead of a typed failure. Rejecting
    anything but a plain filename component closes both."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ScenarioDocumentInvalid(
            f"{folder_name}: sub_goals name {name!r} is not a plain filename "
            "(no path separators, no '..', no leading '/')"
        )


def _presented(
    body: dict[str, Any],
    *,
    scenario_key: str,
    fields: bool = False,
    surface_task: SurfaceTask | None = None,
) -> dict[str, Any]:
    """The persona record the platform stores for a scenario, built by the platform module's own
    helper rather than a second copy of it here, so both paths describe a person the same way.

    Presentation only, and never load-bearing: anything missing from the document is simply absent
    from what the platform shows, and a document this cannot read still runs.

    With `fields`, the fields `persona_of` would read, `scenario_key` among them, uncut and as
    written. They are the same keys `body` has, so a record built from them, cleaned, is
    `_presented(cleaned, scenario_key=...)` (TH-9500 cr3 L4).
    """
    from types import SimpleNamespace

    from .platform import persona_of

    # Derive a short display name for the scenario.  The document may carry
    # an explicit ``use_case``; when it does not, the scenario_key slug
    # (e.g. ``refuse-booking-suspended-account``) is humanised so
    # ``display_scenario_name`` never falls through to the long instruction
    # text that ``name`` often contains in voice scenarios.
    use_case = str(body.get("use_case") or "").strip()
    if not use_case and scenario_key:
        use_case = scenario_key.replace("-", " ").replace("_", " ")
        use_case = use_case[:1].upper() + use_case[1:]

    read = {
        "persona": body.get("persona") or {},
        "name": str(body.get("name") or ""),
        "instruction": str(body.get("instruction") or ""),
        "tests": str(body.get("tests") or ""),
        "use_case": use_case,
    }
    raw_surface_task: dict[str, Any] | None = None
    if surface_task is not None:
        raw_surface_task = surface_task.model_dump(mode="json", exclude_none=True)
    elif isinstance(body.get("surface_task"), SurfaceTask):
        raw_surface_task = body["surface_task"].model_dump(
            mode="json", exclude_none=True
        )
    elif isinstance(body.get("surface_task"), dict):
        raw_surface_task = dict(body["surface_task"])
    if fields:
        out = {**read, "scenario_key": scenario_key}
        if raw_surface_task is not None:
            out["surface_task"] = raw_surface_task
        return out
    try:
        out = persona_of(SimpleNamespace(**read, scenario_key=scenario_key))
    except Exception:  # noqa: BLE001 - a scenario never fails to run over how it is displayed
        out = {}
    if raw_surface_task is not None:
        out = {**out, "surface_task": raw_surface_task}
    return out


def deterministic_names(bundle_dir: Path) -> set[str]:
    """Sub-goals the catalogue settles in code, so a missing check file is a defect and not a judge.

    Absence of `checks/<name>.py` is what marks a sub-goal judged, which is right when the catalogue
    says nobody can settle it in code and wrong when the check simply never reached the folder: the
    run then reports a judged verdict for something that was meant to be measured, and a judge asked
    about state it cannot see tends to say yes.
    """
    path = bundle_dir / CATALOGUE
    if not path.is_file():
        return set()
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        return {
            str(one.get("name") or "")
            for one in (body.get("sub_goals") or [])
            if str(one.get("check") or "").strip()
        } - {""}
    except Exception:  # noqa: BLE001 - an unreadable catalogue leaves the old behaviour
        return set()


def declared_tool_names(bundle_dir: Path) -> set[str]:
    """Return the target tools declared by the authored contract.

    The solution format intentionally permits semantic steps that are not executable tools.  The
    contract's tool inventory is therefore the only stable way to decide whether a runtime tool
    trace is required.  A malformed or absent inventory is treated as empty here; contract
    validation owns reporting malformed contract content, while this reader must not invent tool
    requirements that the target itself never declared.
    """
    path = bundle_dir / "contract.json"
    if not path.is_file():
        return set()
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        tools = body.get("tools") if isinstance(body, dict) else None
        if not isinstance(tools, list):
            return set()
        return {
            str(tool.get("name") or "").strip()
            for tool in tools
            if isinstance(tool, dict)
        } - {""}
    except Exception:  # noqa: BLE001 - contract validation reports the content defect
        return set()


def _speaking_actor_ids(bundle_dir: Path) -> frozenset[str]:
    """The ids of the bundle's actors that speak on calls: those listed with a channel."""
    path = bundle_dir / "actors.json"
    try:
        listed = json.loads(path.read_text(encoding="utf-8")).get("actors") or []
    except (OSError, ValueError, AttributeError):
        return frozenset()
    return frozenset(
        str(one.get("id") or "")
        for one in listed
        if isinstance(one, dict) and one.get("channel")
    )


def _load_catalogue_claims(bundle_dir: Path) -> dict[str, dict[str, str]]:
    """`sub_goals.json`'s `what`/`judged` text, which `folder.py` never writes into a scenario
    folder. Without it a judged sub-goal reaches the platform as a name and nothing to decide.
    """
    path = bundle_dir / _CATALOGUE_JSON
    if not path.is_file():
        # Without this every sub-goal reaches the platform with no description, so a pass explains
        # itself as "the check found nothing wrong" and a judged one arrives with nothing to
        # decide. Said out loud because the symptom shows up two systems away from the cause.
        logger.warning(
            "no %s beside the scenarios in %s: sub-goals will carry no description or claim",
            _CATALOGUE_JSON,
            bundle_dir,
        )
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    entries = raw.get("sub_goals") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return {}
    claims: dict[str, dict[str, str]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        try:
            goal = SubGoal.model_validate(entry)
        except ValidationError as exc:
            logger.warning(
                "sub-goal %s has an invalid check contract: %s", entry["name"], exc
            )
            goal = SubGoal(name=entry["name"])
        claims[entry["name"]] = {
            "what": str(entry.get("what") or ""),
            "judged": str(entry.get("judged") or ""),
            "contract": goal.contract(),
            "both": "yes" if goal.both else "",
            "actor": goal.actor,
            "subject": goal.subject,
            "overlay": goal.overlay,
            "role": goal.role,
            "covers_rules": "\n".join(goal.covers_rules),
            "conversation_only": "yes" if goal.conversation_only() else "",
        }
    return claims


def _needs_a_tool_action(
    goal: _CompiledSubGoal, *, overlay: str, claim: dict[str, str]
) -> bool:
    """Whether this sub-goal can hold only after the agent acted through a tool.

    Only the scenario overlay's claim (a refusal, an escalation, an out-of-scope request) whose
    own contract says it is settled by what was said needs none: judged by a model alone, with no
    reference value and no observed record (`SubGoal.conversation_only`). A correct agent can
    then make no call. Being the overlay's claim is not enough, since an escalation can be a
    hand-over its contract reads; a catalogue row that says nothing keeps the guard too. Every
    other sub-goal, coded ones included, is taken to depend on the solution's tool steps, so an
    empty capture stays `evidence_missing`.

    The claim is the catalogue's `overlay` field or a name holding the overlay's whole name. A
    word of it (`time_block_reserved`, `emergency_contact_updated` on `emergency_crisis`) or a
    name the overlay holds (`injection` on `prompt_injection`) is not the claim.
    """
    wanted = overlay.strip().lower()
    if not goal.judged or not claim.get("conversation_only") or wanted in NO_OVERLAY:
        return True
    claimed = claim.get("overlay", "").strip().lower() == wanted
    return not (claimed or wanted in goal.name.strip().lower())


def load_one(
    folder: Path,
    *,
    settled_in_code: set[str] | None = None,
    declared_tools: set[str] | None = None,
    claims: dict[str, dict[str, str]] | None = None,
    defer_execution: bool = False,
    speaking: frozenset[str] = frozenset(),
    reference_date: date | None = None,
    world_has_clock: bool = False,
) -> _CompiledScenario:
    """One scenario folder -> a `Scenario`-protocol object. Mirrors `folder.py`'s documented
    layout (`scenario.json` + `setup.py` + `ready.py` + `checks/<goal>.py`) but reads
    `scenario.json` itself as a plain dict rather than through `fi.alk.harness.scenario.Scenario`
    -- see the module docstring. `folder.py`'s `read_folder` restores only `setup_code`/
    `ready_code` from a folder; it does not read `checks/` at all, so every `checks/<goal>.py` for
    each name in the document's `sub_goals` is read here, by this module, directly.
    """
    body_path = folder / _SCENARIO_JSON
    try:
        raw = body_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # UnicodeDecodeError is a ValueError, not an OSError -- widened alongside it (R1-1) so a
        # non-UTF-8 `scenario.json` is the same typed failure as an unreadable one, not an escape.
        raise ScenarioDocumentInvalid(
            f"{folder.name}: cannot read {_SCENARIO_JSON}: {exc}"
        ) from exc
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ScenarioDocumentInvalid(
            f"{folder.name}: {_SCENARIO_JSON} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(body, dict):
        raise ScenarioDocumentInvalid(
            f"{folder.name}: {_SCENARIO_JSON} is not a JSON object"
        )
    body = resolve_relative_dates(body, reference_date=reference_date)

    scenario_key = body.get("scenario_key", "")
    if not isinstance(scenario_key, str):
        raise ScenarioDocumentInvalid(f"{folder.name}: scenario_key is not a string")
    if not scenario_key and isinstance(body.get("task_id"), str) and body["task_id"].strip():
        # Public benchmark sealed scenario.json documents key each task by `task_id`
        # (matching `suite_release.json`'s `scenarios[].key` and `execution_manifest[].scenario_key`).
        scenario_key = body["task_id"].strip()
    scenario_id = body.get("scenario_id", "")
    if not isinstance(scenario_id, str):
        raise ScenarioDocumentInvalid(f"{folder.name}: scenario_id is not a string")
    sub_goal_names = body.get("sub_goals", [])
    if not isinstance(sub_goal_names, list) or not all(
        isinstance(name, str) for name in sub_goal_names
    ):
        raise ScenarioDocumentInvalid(
            f"{folder.name}: sub_goals is not a list of strings"
        )
    for name in sub_goal_names:
        _validate_subgoal_name(name, folder_name=folder.name)

    solution = body.get("solution", [])
    if not isinstance(solution, list) or not all(
        isinstance(step, dict) for step in solution
    ):
        raise ScenarioDocumentInvalid(
            f"{folder.name}: solution is not a list of objects"
        )
    solution_tools = [step.get("tool") for step in solution]
    if not all(isinstance(tool, str) and tool.strip() for tool in solution_tools):
        raise ScenarioDocumentInvalid(
            f"{folder.name}: every solution step must name a non-empty tool"
        )
    setup_code = _read_text(folder / _SETUP_PY, label=folder.name)
    ready_code = _read_text(folder / _READY_PY, label=folder.name)
    setup = _compile_entry(
        setup_code,
        label=f"{folder.name}/{_SETUP_PY}",
        entry="setup",
        defer_execution=defer_execution,
    )
    ready = _compile_entry(
        ready_code,
        label=f"{folder.name}/{_READY_PY}",
        entry="ready",
        defer_execution=defer_execution,
    )

    sub_goals: list[_CompiledSubGoal] = []
    for name in sub_goal_names:
        check_path = folder / _CHECKS_DIRNAME / f"{name}.py"
        if check_path.is_file():
            check_code = _read_text(check_path, label=folder.name)
            check = _compile_entry(
                check_code,
                label=f"{folder.name}/{_CHECKS_DIRNAME}/{name}.py",
                entry="check",
                defer_execution=defer_execution,
                allow_empty=False,  # R1-2: an existing-but-empty check file is invalid, never a
                # vacuous pass -- absence of the file is what means "judged".
            )
            judged = ""
        elif name in (settled_in_code or set()):
            # The catalogue settles this one in code and the file is not here, so the check was
            # written and never materialised. Reporting it as judged is the expensive wrong answer:
            # the scenario runs, the checkpoint reads as assessed, and nothing measured it.
            raise ScenarioDocumentInvalid(
                f"{folder.name}: sub-goal {name!r} is settled in code by the catalogue but "
                f"{_CHECKS_DIRNAME}/{name}.py is missing, so nothing would measure it"
            )
        else:
            # No `checks/<name>.py` -- per `write_folder`'s own `deterministic()` filter, this
            # name is a JUDGED sub-goal.
            judged = _JUDGED_MARKER
            check = _judged_placeholder_check
        sub_goals.append(_CompiledSubGoal(name=name, judged=judged, check=check))

    # A solution may contain semantic narration steps (for example ``listen`` and ``respond``)
    # alongside real agent tool calls. The contract is the authoritative inventory of tools the
    # target can actually emit, so a solution naming none of them needs no tool evidence. Naming
    # one is not enough on its own: a refusal's solution can open with a lookup the correct agent
    # never needs, and that agent then makes no call at all. So evidence is required only when a
    # sub-goal also needs a tool action to hold.
    coverage = body.get("coverage")
    overlay = str(coverage.get("overlay") or "") if isinstance(coverage, dict) else ""
    needs_tool_action = bool(
        set(solution_tools) & (declared_tools or set())
    ) and any(
        _needs_a_tool_action(
            goal, overlay=overlay, claim=(claims or {}).get(goal.name, {})
        )
        for goal in sub_goals
    )

    raw_surface_task = body.get("surface_task")
    surface_task: SurfaceTask | None = None
    if raw_surface_task is not None:
        try:
            surface_task = SurfaceTask.model_validate(raw_surface_task)
        except ValidationError as exc:
            raise ScenarioDocumentInvalid(
                f"{folder.name}: invalid surface_task: {exc}"
            ) from exc

    return _CompiledScenario(
        scenario_key=scenario_key,
        scenario_id=scenario_id,
        sub_goals=tuple(sub_goals),
        needs_tool_action=needs_tool_action,
        setup=setup,
        ready=ready,
        presented=_presented(
            body, scenario_key=scenario_key, surface_task=surface_task
        ),
        presented_fields=_presented(
            body, scenario_key=scenario_key, fields=True, surface_task=surface_task
        ),
        solution=tuple(solution),
        actors=tuple(
            str((one or {}).get("id") or "") for one in body.get("actors") or []
        ),
        speaking_actors=tuple(
            str((one or {}).get("id") or "")
            for one in body.get("actors") or []
            if str((one or {}).get("id") or "") in speaking
        ),
        surface_task=surface_task,
        stale_dates=find_stale_dates(
            body,
            scenario_key=scenario_key or folder.name,
            reference_date=reference_date,
            world_has_clock=world_has_clock,
        ),
        starts_with=body.get("starts_with"),
        pre_run=body.get("pre_run"),
        voice_fixture=body.get("fixture"),
    )


def _with_claims(
    scenario: _CompiledScenario, claims: dict[str, dict[str, str]]
) -> _CompiledScenario:
    """Restore each sub-goal's real claim from the catalogue.

    `load_one` can only tell that a sub-goal is judged, never what it was meant to decide:
    `folder.py` writes no file for one. Without this the platform judge gets a name and a
    placeholder, which is not something a verdict can be reached from.

    `what` is restored for CODED sub-goals too, not only judged ones. A check says nothing when it
    holds, so `what` is the only thing a reader has to tell a real pass from one nobody wrote a
    check for; withholding it left every passing sub-goal explaining itself as "the check found
    nothing wrong". `judged` stays restricted to judged sub-goals, since a coded one has no claim
    for a model to decide.
    """
    if not claims:
        return scenario

    def combined(goal: _CompiledSubGoal) -> bool:
        claim = claims[goal.name]
        return bool(claim.get("both")) and not goal.judged and bool(claim.get("judged"))

    restored = tuple(
        replace(
            goal,
            judged=(claims[goal.name].get("judged") or goal.judged)
            if goal.judged or combined(goal)
            else goal.judged,
            what=claims[goal.name].get("what", "") or goal.what,
            both=combined(goal),
            compares=claims[goal.name].get("contract", "") or goal.compares,
            actor=claims[goal.name].get("actor", "") or goal.actor,
            subject=claims[goal.name].get("subject") or goal.subject,
            role=claims[goal.name].get("role", "") or goal.role,
            overlay=claims[goal.name].get("overlay", "") or goal.overlay,
            covers_rules=(
                tuple(
                    line
                    for line in claims[goal.name].get("covers_rules", "").splitlines()
                    if line
                )
                or goal.covers_rules
            ),
        )
        if goal.name in claims
        else goal
        for goal in scenario.sub_goals
    )
    return replace(scenario, sub_goals=restored)


def _bundle_has_world_clock(bundle_dir: Path) -> bool:
    for rel in ("world.py", "world_ir.json", "contract.json"):
        candidate = bundle_dir / rel
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if '"clock"' in text or "'clock'" in text or "world_clock" in text:
                return True
    return False


def load_scenarios(
    bundle_dir: Path,
    *,
    defer_execution: bool = False,
    reference_date: date | None = None,
) -> list[_CompiledScenario]:
    """Every scenario document under `<bundle_dir>/scenarios/`, compiled and wrapped, in the same
    sorted-by-folder-name order `folder.py`'s `read_all` uses. Raises `ScenarioDocumentInvalid` on
    the FIRST unreadable or malformed folder -- unlike `read_all`, which skips one and continues;
    a hosted job has nobody watching a suite by hand to notice a scenario silently missing from the
    count, so a folder this reader cannot use fails the whole job instead of shrinking it quietly.
    """
    root = bundle_dir / SCENARIOS_DIRNAME
    if not root.is_dir():
        raise ScenarioDocumentInvalid(f"{root} is not a directory")
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        # An unreadable `scenarios/` directory is the same typed failure as any other malformed
        # document (R1-1) -- this is inside `run_job`'s `try`/`except ScenarioDocumentInvalid`
        # (unlike `bundle_has_scenarios`'s own guard above), so raising here is the safe direction.
        raise ScenarioDocumentInvalid(
            f"{root}: cannot list scenario folders: {exc}"
        ) from exc
    settled_in_code = deterministic_names(bundle_dir)
    declared_tools = declared_tool_names(bundle_dir)
    claims = _load_catalogue_claims(bundle_dir)
    speaking = _speaking_actor_ids(bundle_dir)
    world_has_clock = _bundle_has_world_clock(bundle_dir)
    scenarios: list[_CompiledScenario] = []
    for folder in entries:
        if not folder.is_dir():
            continue
        scenarios.append(
            _with_claims(
                load_one(
                    folder,
                    settled_in_code=settled_in_code,
                    declared_tools=declared_tools,
                    claims=claims,
                    defer_execution=defer_execution,
                    speaking=speaking,
                    reference_date=reference_date,
                    world_has_clock=world_has_clock,
                ),
                claims,
            )
        )
    if not scenarios:
        raise ScenarioDocumentInvalid(f"{root} contains no scenario folders")
    all_stale = [w for scenario in scenarios for w in scenario.stale_dates]
    if all_stale:
        warn_stale_dates(all_stale, reference_date=reference_date)
    return scenarios


def authored_agent_document(
    contract_text: str,
    *,
    subfolder: str | None,
    framework: Any,
    source: Path | None = None,
) -> dict[str, Any]:
    """The agent document stored for a saved contract, ``{"sdk_version", "agent"}``.

    Both a build and a reading with no build make it here, so the two can't differ. The caller
    reads the contract, so what it checked is what is used. With ``source``, the agent's files
    the kit's Python can't parse are named in the document (``unparsed_note``), inside its hash.
    """
    validated = AgentContract.model_validate(json.loads(contract_text))
    contract = validated.model_dump(mode="json")
    # The echo proves which folder was built, so it comes from the contract.
    built_from = str((contract.get("runtime") or {}).get("source_subfolder") or "")
    if built_from != (subfolder or ""):
        raise AgentBuildError("agent_invalid", "subfolder_mismatch")
    note: dict[str, Any] = {}
    binding_part: dict[str, Any] | None = None
    if source is not None:
        from .python_source import unparsed_note
        from .tool_binding import document_part, tool_bindings

        note = unparsed_note(
            source,
            built_from or None,
            [
                entry["module"]
                for entry in contract.get("tool_entrypoints") or []
                if isinstance(entry, dict) and isinstance(entry.get("module"), str)
            ],
            [
                part["path"]
                for part in contract.get("system_prompt_from") or []
                if isinstance(part, dict) and isinstance(part.get("path"), str)
            ],
        )
        if built_from and (contract.get("instrumentation") or "none") == "none":
            from .agent_type_check import code_the_agent_reaches_wide
            from .tools import _instrumentation_reader, saved_instrumentation

            reader, _ = _instrumentation_reader(source, validated.runtime, built_from)
            is_compose = bool(
                getattr(validated.runtime, "compose_file", None)
                or getattr(validated.runtime, "compose_service", None)
            )
            if reader != "node":
                reached, walk_cut = code_the_agent_reaches_wide(source, built_from)
                rederived = saved_instrumentation(
                    source, validated.runtime, built_from, reached=reached
                )
                if rederived != "none":
                    contract["instrumentation"] = rederived
                elif walk_cut and not is_compose:
                    logger.warning(
                        "wider instrumentation walk for %s stopped at a limit with no instrumentation found",
                        built_from,
                    )
                    note = {**note, "instrumentation_walk_cut": True}
        bindings = tool_bindings(validated, source)
        if bindings:
            binding_part = document_part(bindings)
    return {
        "sdk_version": _sdk_version,
        "agent": build_authored_agent(
            contract,
            subfolder=built_from or None,
            framework=framework,
            source_note=note,
            tool_binding=binding_part,
        ),
    }


class BundleScenarioSource:
    """The real `ScenarioSource`: reads and compiles the bundle's own scenario documents.
    `hosted_entrypoint.run_job` wires this in only when the injected source is still the default
    `NotWiredScenarioSource` AND the bundle actually carries a `scenarios/` directory (the LAYOUT
    DECISION's presence test) -- an injected `ScenarioSource` (every test, every future caller)
    always wins over this one.
    """

    def __init__(self, *, framework_folders: FrameworkFolders | None = None) -> None:
        self._framework_folders = framework_folders

    async def _detect_framework(self, *, language: str = "auto") -> dict[str, Any] | None:
        folders = self._framework_folders
        if folders is None:
            return None
        # The framework is only a label: a failure here must never cost the document.
        try:
            kwargs: dict[str, Any] = {
                "repo_root": folders.repo_root,
                "package_dir": folders.package_dir,
            }
            if language != "auto":
                kwargs["language"] = language
            return await asyncio.to_thread(
                detect_framework,
                folders.folder,
                **kwargs,
            )
        except Exception as exc:
            logger.warning("framework detection failed: class=%s", type(exc).__name__)
            return {"name": "unknown", "version": None}

    async def build(
        self,
        job: Any,
        bundle: Any,
        scenarios_client: "ScenariosClient",
        *,
        pool: Any,
        world_factory: Any,
        bundle_dir: Path,
    ) -> Sequence[_CompiledScenario]:
        del bundle, pool, world_factory
        # `Path.read_text`/`iterdir`/`compile` are all blocking filesystem+CPU work -- run off the
        # event loop the same way `hosted_entrypoint.py` already does for `bundle_source.load` and
        # `preflight_bundle`, rather than stalling every other in-flight scenario behind it.
        try:
            scenarios = await asyncio.wait_for(
                asyncio.to_thread(load_scenarios, bundle_dir, defer_execution=True),
                timeout=_LOAD_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            # R1-5: the underlying thread cannot actually be canceled/killed -- it is left running
            # in the background. Converting the hang into a typed terminal here is still strictly
            # better than the pre-fix behavior (no terminal event, ever): the job gets an honest,
            # bounded FAILED verdict instead of hanging until the platform's own wall clock gives up.
            raise ScenarioDocumentInvalid(
                f"{bundle_dir / SCENARIOS_DIRNAME}: loading scenario documents exceeded "
                f"{_LOAD_TIMEOUT_SECONDS:.0f}s"
            ) from exc
        # An empty `scenario_key` is carried VERBATIM off the document by design (module docstring
        # -- never synthesized here), but it is also the one shape `hosted_entrypoint.py`'s own
        # downstream `_validate_scenarios` would reject as a local, deterministic ENVIRONMENT-domain
        # content defect -- checked HERE, before `register_with_platform` ever reaches the network,
        # so that cheaper, existing local classification wins over a round trip that would only
        # rediscover the same defect as a `platform_sync` failure instead (Azain's serializer
        # rejects a blank `scenario_key` with its own 400 -- `scenario_key` is a plain
        # non-`allow_blank` `CharField`, hosted_harness.py:169). `ScenarioDocumentInvalid` reuses
        # `run_job`'s EXISTING `except ScenarioDocumentInvalid` clause (domain=environment) --
        # nothing new to catch there.
        if any(not scenario.scenario_key for scenario in scenarios):
            raise ScenarioDocumentInvalid(
                f"{bundle_dir / SCENARIOS_DIRNAME}: a scenario document has no non-empty "
                "scenario_key"
            )
        execution_manifest = list(
            getattr(job, "metadata", {}).get("execution_manifest") or []
        )
        if execution_manifest:
            return _scenarios_for_execution_manifest(scenarios, execution_manifest)
        # Authoring registers the complete validated suite but does not begin
        # execution. The platform returns stable identities keyed by scenario
        # key; a later selected-Run manifest chooses from those identities.
        # Transport and response-shape failures remain typed platform-sync
        # failures at the existing `scenario_source.build()` boundary.
        chosen_evals, agent_prompt, modality = _chosen_evals_and_prompt(bundle_dir)
        run_name = _derive_run_name(job, bundle_dir)
        agent_name = _derive_agent_name(job, bundle_dir)
        authored_agent = None
        source_kind = getattr(getattr(job, "source", None), "kind", None)
        if source_kind in (SourceKind.GITHUB, SourceKind.ARCHIVE):
            contract_text: str | None = None
            try:
                contract_text = (bundle_dir / "contract.json").read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                contract_text = None
            framework = await self._detect_framework(
                language=contract_framework_language(contract_text)
            )
            try:
                folders = self._framework_folders
                authored_agent = authored_agent_document(
                    contract_text
                    if contract_text is not None
                    else (bundle_dir / "contract.json").read_text(encoding="utf-8"),
                    subfolder=job.source.subfolder,
                    framework=framework,
                    source=folders.repo_root if folders is not None else None,
                )
            except Exception as exc:
                # A field path can name the customer's own keys, so only the mismatch is named.
                mismatch = getattr(exc, "detail", "") == "subfolder_mismatch"
                logger.warning(
                    "authored agent not built: class=%s code=%s%s",
                    type(exc).__name__,
                    getattr(exc, "code", ""),
                    " detail=subfolder_mismatch" if mismatch else "",
                )
                if job.source.subfolder:
                    # A folder build with no document registers as the wrong agent: fail it.
                    code = (
                        exc.code
                        if isinstance(exc, AgentBuildError)
                        else "agent_document_failed"
                    )
                    raise AgentDocumentFailed(
                        code,
                        f"The agent document for the folder could not be built ({code}).",
                    ) from exc
        registered = await register_with_platform(
            scenarios_client,
            scenarios,
            run_name=run_name,
            agent_name=agent_name,
            chosen_evals=chosen_evals,
            agent_prompt=agent_prompt,
            modality=modality,
            agent=authored_agent,
        )
        return sampled_for_calling(registered)


def _scenarios_for_execution_manifest(
    scenarios: Sequence[_CompiledScenario],
    execution_manifest: Sequence[dict[str, Any]],
) -> tuple[_CompiledScenario, ...]:
    """Select and duplicate authored scenarios using platform-frozen trial identities."""

    by_key = {scenario.scenario_key: scenario for scenario in scenarios}
    execution_keys: set[str] = set()
    selected: list[_CompiledScenario] = []
    for entry in execution_manifest:
        source_key = str(entry.get("scenario_key") or "")
        execution_key = str(entry.get("execution_key") or "")
        scenario_id = str(entry.get("scenario_id") or "")
        trial_index = entry.get("trial_index")
        if source_key not in by_key:
            raise ScenarioDocumentInvalid(
                f"execution manifest names unknown scenario_key {source_key!r}"
            )
        if not execution_key or execution_key in execution_keys:
            raise ScenarioDocumentInvalid(
                "execution manifest execution_key values must be non-empty and unique"
            )
        if not scenario_id:
            raise ScenarioDocumentInvalid(
                f"execution manifest entry {execution_key!r} has no scenario_id"
            )
        if not isinstance(trial_index, int) or trial_index < 1:
            raise ScenarioDocumentInvalid(
                f"execution manifest entry {execution_key!r} has invalid trial_index"
            )
        execution_keys.add(execution_key)
        selected.append(
            replace(
                by_key[source_key],
                scenario_key=execution_key,
                source_scenario_key=source_key,
                scenario_id=scenario_id,
                call_execution_id=str(entry.get("call_execution_id") or "") or None,
            )
        )
    if not selected:
        raise ScenarioDocumentInvalid("execution manifest is empty")
    return tuple(selected)


def _chosen_evals_and_prompt(bundle_dir: Path) -> tuple[list[str], str, str]:
    """The contract's chosen evals, agent prompt and modality; read as plain JSON so it cannot fail a run."""
    try:
        body = json.loads((bundle_dir / "contract.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a run never fails over what it tells the platform about itself
        return [], "", ""
    if not isinstance(body, dict):
        return [], "", ""
    chosen = body.get("chosen_evals")
    names = (
        [str(one).strip() for one in chosen if str(one).strip()]
        if isinstance(chosen, list)
        else []
    )
    # Provisioning defaults to text, which would bind a voice run's evals to the transcript.
    modality = str(body.get("modality") or "").strip().lower()
    return (
        names,
        # Cleaned again at send, for a contract not saved by write_contract (an older bundle).
        _redact(str(body.get("system_prompt_excerpt") or "").strip()),
        modality if modality in ("voice", "text") else "",
    )


def _preallocation_error(code: str, message: str) -> Exception:
    """Builds a `hosted_entrypoint.ScenarioPreallocationError` for a guard failure below --
    imported lazily (not at module level) because `hosted_entrypoint.py` imports THIS module at
    its own top level (`BundleScenarioSource`/`ScenarioDocumentInvalid`/`bundle_has_scenarios`), so
    a top-level import back would be a circular import. Reusing that exact exception class (rather
    than inventing a new one) is what lets these guard failures land on `run_job`'s ALREADY-WIRED
    `except (ScenarioSourceNotWired, ScenarioPreallocationError)` clause with no changes there.
    """
    from .hosted_entrypoint import ScenarioPreallocationError

    return ScenarioPreallocationError(
        ob.ChannelError(
            ob.ChannelOutcome.PERMANENT_ITEM, FailureDomain.PLATFORM_SYNC, code, message
        )
    )


def _read_bundle_contract(bundle_dir: Path) -> dict[str, Any]:
    """Best-effort read of the authored contract from the bundle directory."""
    path = bundle_dir / "contract.json"
    if not path.is_file():
        return {}
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        return body if isinstance(body, dict) else {}
    except (OSError, ValueError):
        return {}


def _derive_run_name(job: Any, bundle_dir: Path) -> str:
    """Human-readable simulation run name from the contract or job source.

    Prefer the authored contract's ``agent`` field (e.g.
    ``uber_voice_agent`` -> ``Uber Voice Agent``); fall back to the last
    path segment of ``source.repository`` (e.g.
    ``future-agi/ride-voice-agent`` -> ``ride-voice-agent``).
    """
    contract = _read_bundle_contract(bundle_dir)
    agent = str(contract.get("agent") or "").strip()
    if agent:
        return agent.replace("_", " ").replace("-", " ").title()[:200]

    repo = getattr(getattr(job, "source", None), "repository", None) or ""
    if "/" in repo:
        return repo.rsplit("/", 1)[-1][:200]
    if repo:
        return repo[:200]
    return "simulation"


def _derive_agent_name(job: Any, bundle_dir: Path) -> str:
    """Agent name for the provision payload, from contract or source repo."""
    contract = _read_bundle_contract(bundle_dir)
    agent = str(contract.get("agent") or "").strip()
    if agent:
        return agent.replace("_", " ").replace("-", " ").title()[:200]

    repo = getattr(getattr(job, "source", None), "repository", None) or ""
    if "/" in repo:
        return repo.rsplit("/", 1)[-1][:200]
    if repo:
        return repo[:200]
    return "alk-agent"


def _provision_payload(
    run_name: str,
    scenarios: Sequence[_CompiledScenario],
    chosen_evals: Sequence[str] = (),
    agent_prompt: str = "",
    modality: str = "",
    *,
    agent_name: str = "",
    agent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`HarnessScenarioProvisionSerializer`/`HarnessProvisionPersonaSerializer`
    (futureagi/simulate/serializers/hosted_harness.py): `operation`, `name` and `personas` are
    required; each persona's `name`, `role`, `situation`, `outcome` and `persona` are optional and
    are now supplied from the document (`_presented`). They were omitted while this module read
    `scenario.json` for scheduler-facing fields only, and the cost was a platform that could show a
    call but not who was on it or what they came for.
    """

    def cleaned(scenario: Any) -> dict[str, Any]:
        # `persona_of` over the cleaned fields (cr2 M1), here at the send, so its log line is
        # the send's (cr3 L4). Cleaned again after: the shown name's `-` and `_` become spaces,
        # which can give a key back its shape (`call_AKIA…` shows as `Call AKIA…`, cr3 M4).
        read = dict(scenario.presented_fields)
        if not read:
            # No document was read (or it couldn't be): send the bare key, never a record
            # `persona_of` would make up from nothing ("caller", "Scenario").
            return {}
        scenario_key = str(read.pop("scenario_key", "") or "")
        return _redact(_presented(_redact(read), scenario_key=scenario_key))

    payload: dict[str, Any] = {
        "operation": "provision",
        "name": run_name,
        # Everything the serializer accepts, where the document had it: name, role, situation,
        # outcome and the persona itself. `scenario_key` is set last because it is the one field the
        # platform matches on and it must be this scenario's, whatever the persona record says.
        # The record is cleaned first (TH-9500): it is free text from the customer's own files,
        # and this is the one place it leaves for the platform.
        "personas": [
            {**cleaned(scenario), "scenario_key": scenario.scenario_key}
            for scenario in scenarios
        ],
    }
    if agent_name:
        payload["agent_name"] = agent_name
    # Each omitted rather than sent empty, so an older platform is unaffected. Modality matters
    # because provisioning defaults to text, which binds every eval to the transcript.
    if chosen_evals:
        payload["chosen_evals"] = list(chosen_evals)
    if agent_prompt:
        payload["agent_prompt"] = agent_prompt
    if modality:
        payload["modality"] = modality
    if agent is not None:
        payload["agent"] = agent
    return payload


def _scenario_ids_by_key(
    submitted: Sequence[_CompiledScenario], raw_scenarios: Any
) -> dict[str, str]:
    """Matches the platform's KEYED provision response
    (`{"scenarios": [{"scenario_key", "scenario_id"}, ...]}`,
    futureagi/simulate/serializers/hosted_harness.py:251-260 +
    services/hosted_harness.py:487-501's `_provision_response`) back onto `submitted` BY
    `scenario_key` -- a dict lookup, never a positional zip. A positional zip (matching that contract's
    documented `scenario_ids` array shape, not what the platform actually returns) would silently
    mismatch scenario_id -> scenario the instant the response order differs from `submitted`'s
    order, which nothing on the wire guarantees. Every check below raises rather than returning a
    partial mapping -- "never partial assignment" per the brief: the caller only gets a mapping
    once it is proven complete (every submitted key present, exactly once) and exact (no
    unrecognized key).
    """
    if not isinstance(raw_scenarios, list):
        raise _preallocation_error(
            "scenarios_provision_response_invalid", "response 'scenarios' is not a list"
        )
    by_key: dict[str, str] = {}
    for entry in raw_scenarios:
        if not isinstance(entry, dict):
            raise _preallocation_error(
                "scenarios_provision_response_invalid",
                "a 'scenarios' entry is not an object",
            )
        key = entry.get("scenario_key")
        scenario_id = entry.get("scenario_id")
        if not isinstance(key, str) or not key:
            raise _preallocation_error(
                "scenarios_provision_response_invalid",
                "a 'scenarios' entry has no non-empty scenario_key",
            )
        if key in by_key:
            raise _preallocation_error(
                "scenario_registration_duplicate_key",
                f"scenario_key {key!r} appears more than once in the provision response",
            )
        if not isinstance(scenario_id, str) or not scenario_id:
            raise _preallocation_error(
                "scenarios_provision_response_invalid",
                f"scenario_key {key!r} has no non-empty scenario_id",
            )
        by_key[key] = scenario_id

    submitted_keys = [scenario.scenario_key for scenario in submitted]
    unknown = sorted(set(by_key) - set(submitted_keys))
    if unknown:
        raise _preallocation_error(
            "scenario_registration_unknown_key",
            f"provision response named scenario_key(s) never submitted: {unknown}",
        )
    missing = sorted(set(submitted_keys) - set(by_key))
    if missing:
        raise _preallocation_error(
            "scenario_registration_missing",
            f"provision response is missing scenario_key(s): {missing}",
        )
    return by_key


async def register_with_platform(
    scenarios_client: "ScenariosClient",
    scenarios: Sequence[_CompiledScenario],
    *,
    run_name: str,
    agent_name: str = "",
    chosen_evals: Sequence[str] = (),
    agent_prompt: str = "",
    modality: str = "",
    agent: dict[str, Any] | None = None,
) -> Sequence[_CompiledScenario]:
    """Provision the authored suite and attach platform identities without executing it.

    Execution begins only from a later selected-Run job carrying an immutable
    ``execution_manifest``. Provisioning remains blocking network I/O and is
    therefore driven off the event loop.
    """
    provision_result = await asyncio.to_thread(
        scenarios_client.provision,
        _provision_payload(
            run_name,
            scenarios,
            chosen_evals,
            agent_prompt,
            modality,
            agent_name=agent_name,
            agent=agent,
        ),
    )
    run_test_id = provision_result.get("run_test_id")
    if not isinstance(run_test_id, str) or not run_test_id:
        raise _preallocation_error(
            "scenarios_provision_response_invalid",
            "provision response has no run_test_id",
        )
    id_by_key = _scenario_ids_by_key(scenarios, provision_result.get("scenarios"))

    return tuple(
        replace(scenario, scenario_id=id_by_key[scenario.scenario_key])
        for scenario in scenarios
    )
