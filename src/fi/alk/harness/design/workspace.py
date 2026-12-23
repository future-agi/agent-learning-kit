"""A design's workspace, and the releases sealed from it.

The design view is the session's workspace, laid out flat the way the builder reads an
environment: the world snapshot (`manifest.json`, `world.sqlite`, `handlers/`, `world.py`), the
suite's files (`scenarios/`, `scenarios.json`, `sub_goals.json`, `simulator_prompt.md`), the
environment's own `tools.json`, `policy.json`, `servers.json` and `attached/`, and `design.json`.

Sealing hashes everything under a root, and the workspace also gathers the session's own files,
so the release view is materialized from the design view through an explicit allow-list.
`seal_design` seals that view into a root environment release and its base suite, proved on
PostgreSQL. A customized template is a new root, not an extension, because an extension can only
add; the template is recorded as a label.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from ..container_image.models import ContainerImageInspection

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from ..catalogue import load_catalogue, save_catalogue, unused_sub_goals
from ..contract import SYNTHETIC_MODALITIES
from ..folder import check_file_drift, read_all, write_index
from ..releases import (
    _SLUG_PATTERN,
    ATTACHED,
    POLICY,
    POLICY_TABLE,
    RELEASES_ENVIRONMENT,
    RELEASES_SUITE,
    SCENARIOS,
    SERVERS,
    SUB_GOALS,
    TOOLS,
    WORLD,
    WORLD_IMPLEMENTATION,
    EnvironmentReleaseV1,
    PolicyProfile,
    ReleaseError,
    ReleaseRef,
    RuleClass,
    SuiteReleaseV1,
    _policy_rows,
    load_environment_release,
    load_policy,
    load_suite_release,
    load_tools,
    seal_environment_release,
    seal_suite_release,
    world_tool_specs,
)
from ..world.snapshot import (
    DATABASE,
    HANDLERS,
    MANIFEST,
    WORLD_MODULE,
    read_manifest,
    restore,
    save,
    saved,
)
from ..world.tools import TEMPLATE_GAPS, template_gaps
from .schema import unseeded_schema

DESIGN = "design.json"
DESIGN_SCHEMA = "futureagi.environment-design.v1"
SIMULATOR_PROMPT = "simulator_prompt.md"
# How a design ended, in its output folder.
RESULT = "result.json"
_IGNORED = shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc", "*.pyo")


class DesignTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    environment: ReleaseRef
    suite: ReleaseRef
    scenario_keys: list[str] = Field(default_factory=list)


class Proposal(BaseModel):
    """The design the person approves before anything is built."""

    model_config = ConfigDict(extra="forbid")

    one_liner: str = Field(min_length=1)
    # What the environment is: who the agent serves, the tools and what they change, the rules,
    # the data, and what failure looks like. Shown to the person as written.
    summary: str = Field(min_length=1)
    records: list[str] = Field(default_factory=list, max_length=100)
    tools: list[str] = Field(default_factory=list, max_length=100)
    rules: list[str] = Field(default_factory=list, max_length=100)
    people: list[str] = Field(default_factory=list, max_length=100)
    dependencies: list[str] = Field(default_factory=list, max_length=100)
    # How people reach the agent; None until the builder has settled it with the person.
    modality: Modality | None = None
    modality_reason: str = ""
    # Each scenario's `use_case` is one of these, and each has a scenario.
    use_cases: list[str] = Field(min_length=1)


Modality = Literal[
    "chat",
    "voice",
    "ocr_document",
    "speech_asr",
    "multimodal_vqa",
    "procedural_sim",
]

# Heard by the person, not read by the builder: audio proposes a voice agent and is never reviewed.
AUDIO_SUFFIXES = (".wav", ".mp3", ".m4a")
# Visual sample references are handed to the sandbox directly and never captured for text review.
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")


class DocumentRecord(BaseModel):
    """One uploaded document as it was parsed: its parts (text or table) are under the parsed
    documents' folder, named `name`."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    name: str
    file: str
    sha256: str
    size: int
    kind: str = ""
    parts: list[dict[str, JsonValue]] = Field(default_factory=list)
    # Why it could not be read; a document with an error has no parts.
    error: str = ""

    @property
    def is_audio(self) -> bool:
        return Path(self.file).suffix.lower() in AUDIO_SUFFIXES

    @property
    def is_image(self) -> bool:
        return Path(self.file).suffix.lower() in IMAGE_SUFFIXES

    @property
    def is_media(self) -> bool:
        return self.is_audio or self.is_image


class Provenance(BaseModel):
    """Where a world table's imported rows or an attached file came from."""

    model_config = ConfigDict(extra="forbid")

    # `table:<name>`, or the attached file's path under `attached/`.
    target: str
    document: str
    part: str = ""
    sha256: str
    rows: int | None = None
    # What was done about real people's details in it: none held, replaced with made-up ones,
    # or kept because the person said so.
    personal_details: Literal["none", "replaced", "kept"] = "none"
    # How many replacements were made.
    replaced: int = 0


class ReviewedSourcePin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    digest: str
    evidence_digest: str


class Design(BaseModel):
    """`design.json`: what the design is called, what it started from, and how far it got."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["futureagi.environment-design.v1"] = DESIGN_SCHEMA
    name: str = Field(pattern=_SLUG_PATTERN)
    requirements: str = ""
    # None: not decided yet; approving the proposal sets it.
    modality: Modality | None = None
    template: DesignTemplate | None = None
    policy_profile: PolicyProfile = Field(default_factory=PolicyProfile)
    # The template world's schema that PostgreSQL seeds do not enforce; listed, not refused.
    inherited_schema: list[str] = Field(default_factory=list)
    # The template's rows, which the world's base-data gate takes as given rather than demo data.
    base_environment: dict[str, list[dict[str, JsonValue]]] = Field(
        default_factory=dict
    )
    proposal: Proposal | None = None
    # A proposal the person has been asked to approve and has not answered yet; it survives a
    # park, so the answer given on resume approves it.
    pending_proposal: Proposal | None = None
    # interview: nothing may be built; world: approved, the world is being built; suite: the
    # world is saved and the scenarios are being written.
    stage: Literal["interview", "world", "suite"] = "interview"
    documents: list[DocumentRecord] = Field(default_factory=list)
    provenance: list[Provenance] = Field(default_factory=list)
    scenario_count: int = Field(default=10, ge=1, le=1000)
    reviewed_source: ReviewedSourcePin | None = None
    personal_data_mode: Literal["none", "synthetic_replace", "keep"] | None = None

    @property
    def reviewable_documents(self) -> list[DocumentRecord]:
        """The documents a person reviews before the design goes on; audio and images are not read."""
        return [one for one in self.documents if not one.is_media]


def load_design(workspace: str | Path) -> Design:
    path = Path(workspace) / DESIGN
    try:
        return Design.model_validate_json(path.read_bytes())
    except FileNotFoundError as exc:
        raise ReleaseError("design_invalid", f"{DESIGN} is missing") from exc
    except ValidationError as exc:
        raise ReleaseError("design_invalid", str(exc)) from exc


def marker_matches(path: Path, attempt_id: str | None) -> bool:
    try:
        marker = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(marker, dict) and marker.get("attempt_id") == attempt_id


def save_design(workspace: Path, design: Design) -> None:
    temporary = workspace / f"{DESIGN}.tmp"
    temporary.write_text(
        json.dumps(design.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(workspace / DESIGN)


def open_design(
    workspace: str | Path,
    *,
    name: str,
    requirements: str = "",
    modality: str | None = None,
    template: tuple[Path, Path] | None = None,
    documents: list[DocumentRecord] | None = None,
    scenario_count: int = 10,
    reviewed_snapshot: Path | None = None,
    source_review_receipt: object | None = None,
    personal_data_mode: Literal["none", "synthetic_replace", "keep"] | None = None,
) -> Design:
    """The workspace's design: an empty one, or a root template's environment and suite unpacked
    into it. `template` is `(environment_root, suite_root)`; `documents` identify the uploaded
    bytes. A resumed sourced design re-projects the independently approved snapshot."""
    from .reviewed_sources import bind_reviewed_sources, load_evidence

    workspace = Path(workspace)
    if (workspace / DESIGN).is_file():
        design = load_design(workspace)
        if documents is not None and {(doc.id, doc.sha256) for doc in documents} != {
            (doc.id, doc.sha256) for doc in design.documents
        }:
            raise ReleaseError(
                "source_snapshot_changed", "The design's uploaded documents changed."
            )
        if documents is not None:
            by_key = {(doc.id, doc.sha256): doc for doc in documents}
            refreshed_docs = []
            for existing in design.documents:
                fresh = by_key.get((existing.id, existing.sha256))
                if (
                    fresh is not None
                    and existing.is_media
                    and not existing.parts
                    and (fresh.parts or fresh.kind or fresh.error)
                ):
                    refreshed_docs.append(
                        existing.model_copy(
                            update={
                                "kind": fresh.kind,
                                "parts": fresh.parts,
                                "error": fresh.error,
                            }
                        )
                    )
                else:
                    refreshed_docs.append(existing)
            if refreshed_docs != design.documents:
                design = design.model_copy(update={"documents": refreshed_docs})
        if personal_data_mode is not None and design.personal_data_mode is None:
            design = design.model_copy(update={"personal_data_mode": personal_data_mode})
        updated = bind_reviewed_sources(
            workspace, design, reviewed_snapshot, source_review_receipt
        )
        if updated != design or updated != load_design(workspace):
            save_design(workspace, updated)
        load_evidence(workspace, updated)
        return updated
    try:
        design = Design(
            name=name,
            requirements=requirements,
            modality=modality,
            documents=documents or [],
            scenario_count=scenario_count,
            personal_data_mode=personal_data_mode,
        )
    except ValidationError as exc:
        raise ReleaseError("design_invalid", str(exc)) from exc
    workspace.mkdir(parents=True, exist_ok=True)
    if template is not None:
        design = _unpack(workspace, design, Path(template[0]), Path(template[1]))
        _record_gaps(workspace, design)
    design = bind_reviewed_sources(
        workspace, design, reviewed_snapshot, source_review_receipt
    )
    # Written last, so a failed unpack leaves no design and opening again lays it out afresh.
    save_design(workspace, design)
    load_evidence(workspace, design)
    return design


def _unpack(
    workspace: Path, design: Design, environment_root: Path, suite_root: Path
) -> Design:
    environment = load_environment_release(environment_root)
    if environment.extends is not None:
        raise ReleaseError(
            "design_template_invalid",
            f"{environment.name} extends {environment.extends.name}; customize a root release",
        )
    suite = load_suite_release(suite_root)
    if suite.environment.digest != environment.digest:
        raise ReleaseError(
            "design_template_invalid",
            f"{suite.name} was not proved against {environment.name}",
        )
    for name in (TOOLS, POLICY, SERVERS):
        if (environment_root / name).is_file():
            shutil.copyfile(environment_root / name, workspace / name)
    _copy_tree(environment_root / ATTACHED, workspace / ATTACHED)
    # The world as sealed, default policy rows included: the suite's parameters stay in the
    # design's profile, because the environment seal requires the defaults.
    for path in (environment_root / WORLD).iterdir():
        if path.is_dir():
            _copy_tree(path, workspace / path.name)
        else:
            shutil.copyfile(path, workspace / path.name)
    shutil.rmtree(workspace / SCENARIOS, ignore_errors=True)
    for entry in suite.scenarios:
        _copy_tree(suite_root / entry.path, workspace / entry.path)
    for name in (SUB_GOALS, SIMULATOR_PROMPT):
        if (suite_root / name).is_file():
            shutil.copyfile(suite_root / name, workspace / name)
    write_index(read_all(workspace), workspace)
    return design.model_copy(
        update={
            "template": DesignTemplate(
                environment=ReleaseRef(
                    digest=environment.digest, name=environment.name
                ),
                suite=ReleaseRef(digest=suite.digest, name=suite.name),
                scenario_keys=[entry.key for entry in suite.scenarios],
            ),
            "policy_profile": suite.policy_profile,
            "inherited_schema": unseeded_schema(environment_root / WORLD / DATABASE),
            "base_environment": _rows(environment_root / WORLD / DATABASE),
        }
    )


def _record_gaps(workspace: Path, design: Design) -> None:
    from .contract import design_contract

    gaps = template_gaps(design_contract(workspace, design), workspace)
    (workspace / TEMPLATE_GAPS).write_text(
        json.dumps(gaps, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _rows(database: Path) -> dict[str, list[dict[str, JsonValue]]]:
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' AND name != ? ORDER BY name",
                (POLICY_TABLE,),
            )
        ]
        return {
            table: [dict(row) for row in connection.execute(f'SELECT * FROM "{table}"')]
            for table in tables
        }
    finally:
        connection.close()


def _copy_tree(source: Path, target: Path) -> None:
    # Symlinks stay symlinks, so sealing refuses them rather than copying what they point at.
    if source.is_dir():
        shutil.copytree(
            source, target, symlinks=True, ignore=_IGNORED, dirs_exist_ok=True
        )


def release_view(workspace: str | Path, out: str | Path) -> tuple[Path, Path]:
    """The design view's environment and suite roots, materialized under `out`."""
    workspace, out = Path(workspace), Path(out)
    environment, suite = out / RELEASES_ENVIRONMENT, out / RELEASES_SUITE
    world = environment / WORLD
    world.mkdir(parents=True)
    for name in (TOOLS, POLICY, SERVERS):
        if (workspace / name).is_file():
            shutil.copyfile(workspace / name, environment / name)
    _copy_tree(workspace / ATTACHED, environment / ATTACHED)
    for name in (MANIFEST, WORLD_MODULE):
        shutil.copyfile(workspace / name, world / name)
    _copy_tree(workspace / HANDLERS, world / HANDLERS)
    # Through SQLite's backup API, so a live session's database is copied consistently.
    origin = sqlite3.connect(f"file:{workspace / DATABASE}?mode=ro", uri=True)
    copy = sqlite3.connect(world / DATABASE)
    try:
        with copy:
            origin.backup(copy)
    finally:
        copy.close()
        origin.close()
    suite.mkdir()
    _copy_tree(workspace / SCENARIOS, suite / SCENARIOS)
    for name in (SUB_GOALS, SIMULATOR_PROMPT, "materialization_config.json"):
        if (workspace / name).is_file():
            shutil.copyfile(workspace / name, suite / name)
    return environment, suite


def _derive_policy_rows(workspace: Path) -> None:
    """The world holds `policy.json`'s defaults, as the environment seal requires; a world that
    already does is left byte for byte as it is."""
    defaults = {
        name: parameter.default
        for name, parameter in load_policy(workspace).parameters().items()
    }
    database = workspace / DATABASE
    if (_policy_rows(database) or {}) == defaults:
        return
    connection = sqlite3.connect(database)
    try:
        with connection:
            connection.execute(
                f"CREATE TABLE IF NOT EXISTS {POLICY_TABLE} "
                "(name TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(f"DELETE FROM {POLICY_TABLE}")
            connection.executemany(
                f"INSERT INTO {POLICY_TABLE} (name, value) VALUES (?, ?)",
                [(name, json.dumps(value)) for name, value in defaults.items()],
            )
    finally:
        connection.close()


def _resave_world(workspace: Path, design: Design) -> None:
    """The world saved again as an environment's: its handlers are the release's tools, and its
    notes, sequences and world checks are kept."""
    manifest = read_manifest(workspace)
    world = restore(workspace)
    try:
        world.name = design.name
        world.tools = world_tool_specs(workspace)
        world.handlers = {
            tool.name: path.read_text(encoding="utf-8")
            for tool in load_tools(workspace)
            if (path := workspace / HANDLERS / f"{tool.name}.py").is_file()
        }
        save(
            world,
            workspace,
            notes=str(manifest.get("notes") or ""),
            sequences=list(manifest.get("sequences") or []),
            world_checks=dict(manifest.get("world_checks") or {}),
            implementation=WORLD_IMPLEMENTATION,
        )
    finally:
        world.close()


def _design_suite_problems(
    design: Design, proposal: Proposal, suite_root: Path, environment_root: Path
) -> list[str]:
    """What an approved design's suite must show beyond the release gates: the model wrote the
    tools, the world, the rules and the checks, so a self-consistent but wrong design passes
    those. Every agent rule is graded by a sub-goal a scenario names, and the scenarios cover
    exactly the approved use cases."""
    scenarios = read_all(suite_root)
    named = {name for scenario in scenarios for name in scenario.sub_goals}
    scored = design.policy_profile.scored_agent_rules
    problems = [
        f"agent rule {rule} is graded by no sub-goal a scenario names"
        for rule in sorted(
            load_policy(environment_root).rule_ids(RuleClass.AGENT_POLICY)
        )
        if not set(scored.get(rule) or []) & named
    ]
    use_cases = set(proposal.use_cases)
    problems += [
        f"{scenario.name}: use case {scenario.use_case!r} is not one of the design's"
        for scenario in scenarios
        if scenario.use_case not in use_cases
    ]
    covered = {scenario.use_case for scenario in scenarios}
    problems += [
        f"no scenario for the use case {use_case!r}"
        for use_case in proposal.use_cases
        if use_case not in covered
    ]
    return problems


def _provenance(design: Design, environment_root: Path) -> dict[str, JsonValue] | None:
    """What the sealed environment's imported tables and attached files came from, for the
    ones it still has."""
    tables = set(_rows(environment_root / WORLD / DATABASE))
    kept = [
        entry.model_dump(mode="json", exclude_none=True)
        for entry in design.provenance
        if (
            entry.target.removeprefix("table:") in tables
            if entry.target.startswith("table:")
            else (environment_root / entry.target).is_file()
        )
    ]
    return {"provenance": kept} if kept else None


def output_problem(out: Path) -> str:
    """Why a design cannot be sealed into `out`, "" when it can: a design writes into a new or an
    empty folder, or one that holds only its own result, and never over anything else."""
    if not out.exists():
        return ""
    if not out.is_dir():
        return f"{out} is not a folder"
    held = sorted(path.name for path in out.iterdir() if path.name != RESULT)
    return f"{out} already holds {', '.join(held[:5])}" if held else ""


def prune_unused_sub_goals(
    suite_root: str | Path,
    policy_profile: PolicyProfile | None = None,
) -> list[str]:
    """Remove sub-goals no scenario names from ``suite_root``'s catalogue, keeping any
    referenced by ``policy_profile.scored_agent_rules``. Returns the pruned names."""
    root = Path(suite_root)
    if not (root / SUB_GOALS).is_file():
        return []
    catalogue = load_catalogue(root)
    if not catalogue.sub_goals:
        return []
    scenarios = read_all(root)
    exempt = (
        {name for names in policy_profile.scored_agent_rules.values() for name in names}
        if policy_profile is not None
        else set()
    )
    pruned = [
        name for name in unused_sub_goals(catalogue, scenarios) if name not in exempt
    ]
    if not pruned:
        return []
    drop = set(pruned)
    catalogue.sub_goals = [
        sub_goal for sub_goal in catalogue.sub_goals if sub_goal.name not in drop
    ]
    save_catalogue(catalogue, root)
    return pruned


def seal_design(
    workspace: str | Path,
    out: str | Path,
    *,
    postgres_dsn: str,
    on_progress: Callable[[str, int, int], None] | None = None,
    container_image: ContainerImageInspection | None = None,
) -> tuple[EnvironmentReleaseV1, SuiteReleaseV1]:
    """Seal the design into `out/environment` and `out/suite`, or raise `ReleaseError` and leave
    `out` as it was. Every scenario is proved on PostgreSQL, which hosted runs require."""
    from .materialization import (
        ensure_materialization_world,
        has_materialized_scenarios,
        verify_and_package_materialized_suite,
    )
    from .reviewed_sources import check_grounded_suite, load_evidence

    workspace, out = Path(workspace), Path(out)
    if problem := output_problem(out):
        raise ReleaseError("design_output_exists", problem)
    design = load_design(workspace)
    check_grounded_suite(workspace, load_evidence(workspace, design), design)
    is_synthetic = design.modality in SYNTHETIC_MODALITIES
    has_materialized = has_materialized_scenarios(workspace)
    if is_synthetic and not has_materialized:
        raise ReleaseError(
            "design_suite_incomplete",
            "no materialized scenarios in workspace; call materialize_scenario or materialize_batch first",
        )
    if (is_synthetic or has_materialized) and not saved(workspace):
        ensure_materialization_world(workspace, design.name)
    if not saved(workspace):
        raise ReleaseError("design_world_missing", "the design has no saved world yet")
    _derive_policy_rows(workspace)
    _resave_world(workspace, design)
    if added := sorted(
        set(unseeded_schema(workspace / DATABASE)) - set(design.inherited_schema)
    ):
        raise ReleaseError(
            "design_world_unsafe",
            "hosted runs seed the world into PostgreSQL, which would drop or rewrite: "
            + "; ".join(added)
            + ". Enforce these rules in the handlers instead.",
        )
    source_metadata: dict[str, JsonValue] = (
        {"reviewed_source": design.reviewed_source.model_dump(include={"id", "digest"})}
        if design.reviewed_source
        else {}
    )
    suite_metadata: dict[str, JsonValue] = dict(source_metadata)
    if design.template:
        suite_metadata["template_suite"] = design.template.suite.digest
    if is_synthetic:
        suite_metadata["modality"] = design.modality
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.", dir=out.parent))
    try:
        environment_root, suite_root = release_view(workspace, staging)
        if is_synthetic or has_materialized:
            mat_summary = verify_and_package_materialized_suite(
                suite_root,
                environment_root,
                modality=design.modality,
            )
            if mat_summary["materialized_count"] > 0:
                suite_metadata["materialized_scenarios"] = mat_summary["materialized_count"]
        prune_unused_sub_goals(suite_root, design.policy_profile)
        environment_metadata: dict[str, JsonValue] = {
            **(_provenance(design, environment_root) or {}),
            **source_metadata,
            **({"modality": design.modality} if is_synthetic else {}),
        }
        if container_image is not None:
            from ..container_image.sealer import container_design_metadata

            environment_metadata.update(
                container_design_metadata(
                    container_image,
                    environment_root,
                    suite_root,
                    name=design.name,
                )
            )
        environment = seal_environment_release(
            environment_root,
            name=design.name,
            derived_from=f"release:{design.template.environment.digest}"
            if design.template
            else None,
            metadata=environment_metadata or None,
        )
        if drift := check_file_drift(suite_root, load_catalogue(suite_root)):
            raise ReleaseError("design_check_files_invalid", "; ".join(drift))
        if design.proposal is not None and (
            problems := _design_suite_problems(
                design, design.proposal, suite_root, environment_root
            )
        ):
            raise ReleaseError("design_suite_incomplete", "; ".join(problems))
        suite = seal_suite_release(
            suite_root,
            name=f"{design.name}_base",
            environment_root=environment_root,
            policy_profile=design.policy_profile,
            metadata=suite_metadata or None,
            postgres_dsn=postgres_dsn,
            on_progress=on_progress,
        )
        if on_progress:
            on_progress("publishing", 0, 0)
        out.mkdir(exist_ok=True)
        for sealed in (environment_root, suite_root):
            sealed.rename(out / sealed.name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return environment, suite
