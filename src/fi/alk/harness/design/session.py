"""The builder in design mode: one session, opened in two phases.

`open_builder` needs a contract and a saved world, and the scenario writers bake both in when they
open, so a design opens first on the world server and its own tools (interview, approval, world,
tools, rules) and, once the world is saved, on the builder's scenario tools over the design view
with its own tools still beside them. The phase follows `design.json`'s stage; the caller opens
the session again when `DesignTools.reopen` says the phase or the contract changed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..container_image.models import ContainerImageInspection

from ..backends import ASK_TOOL, FILE_TOOLS, SessionSpec
from ..builder import (
    BUILDER,
    BUILDER_TURNS,
    DESIGNER,
    KNOWLEDGE_SERVER,
    knowledge_server,
    open_builder,
    skill_index,
)
from ..composition_edit import FIXED_ENVIRONMENT_TOOLS
from ..config import chosen_model, discovered_skills, load_skill
from ..contract import SYNTHETIC_MODALITIES
from ..releases import WORLD_IMPLEMENTATION
from ..session import Stage
from ..world.snapshot import restore, saved
from ..world.tools import WORLD_SERVER, world_tools
from .contract import design_contract
from .documents import parsed_root
from .materialization import ensure_materialization_world
from .proof import ViewProof
from .reviewed_sources import bind_scenario, load_evidence, source_server
from .tools import DESIGN_SERVER, Approve, DesignTools
from .workspace import AUDIO_SUFFIXES, IMAGE_SUFFIXES, Design, load_design

# The world server's tools a design never has: they bind a source, run its environment, or
# change the contract and policy behind the design tools' backs.
WORLD_LEFT_OUT = frozenset(
    {
        "adopt_state",
        "adopt_store",
        "adopt_tool",
        "write_store_ops",
        "run_env_command",
        "write_env_file",
        "fix_tool",
        "amend_contract",
        "add_rule",
        "drop_rule",
        "set_modality",
    }
)
_FILES = (
    "\n\nThe design's files are in {out}: design.json, tools.json, policy.json, handlers/, the "
    "world (manifest.json, world.sqlite), contract.json (derived from them), sub_goals.json, "
    "simulator_prompt.md and scenarios/. Change them only through the tools."
)


_MEDIA_SUFFIXES = frozenset(
    {*IMAGE_SUFFIXES, *AUDIO_SUFFIXES, ".webp", ".bmp", ".tif", ".tiff", ".wave"}
)
_UNCONFINED_PERSONAL_DATA_MODES = frozenset({"none", "keep"})


def _has_media_documents(workspace: Path, design: Design) -> bool:
    """Return True if media samples exist in ``design.documents`` or staged documents directories."""
    if any(doc.is_media for doc in design.documents):
        return True
    candidate_dirs: list[Path] = []
    pointer = parsed_root(workspace) / ".documents-dir"
    if pointer.is_file():
        try:
            raw = pointer.read_text(encoding="utf-8").strip()
            if raw:
                candidate_dirs.append(Path(raw))
        except OSError:
            pass
    default_docs = workspace.parent / "documents"
    if default_docs not in candidate_dirs:
        candidate_dirs.append(default_docs)
    for folder in candidate_dirs:
        if not folder.is_dir():
            continue
        try:
            for entry in folder.iterdir():
                if (
                    entry.is_file()
                    and not entry.is_symlink()
                    and entry.suffix.lower() in _MEDIA_SUFFIXES
                ):
                    return True
        except OSError:
            continue
    return False


def _confines_media_reads(workspace: Path, design: Design) -> bool:
    """INV-1: Confine builder file tools to ``workspace`` when media is present and mode is not ``none``/``keep``."""
    return (
        _has_media_documents(workspace, design)
        and design.personal_data_mode not in _UNCONFINED_PERSONAL_DATA_MODES
    )


def open_for_designing(
    workspace: Path,
    *,
    approve: Approve,
    postgres_dsn: Callable[[], str],
    output: Path,
    view_proof: ViewProof,
    ask: Callable[..., Any] | None = None,
    hosted_prompt: str = "",
    attempt_id: str | None = None,
    before_validation: Callable[[], Awaitable[Any]] | None = None,
    validation_update: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
    container_image: ContainerImageInspection | None = None,
) -> tuple[Stage, DesignTools]:
    """The design's session for its current phase. `view_proof` is the caller's, kept across
    reopenings and closed when the design ends."""
    design = load_design(workspace)
    evidence = load_evidence(workspace, design)
    contract = design_contract(workspace, design)
    confine_read_root = _confines_media_reads(workspace, design)
    source_tools = {"reviewed_sources": source_server(evidence)} if evidence else {}
    options: dict[str, Any] = {
        "approve": approve,
        "postgres_dsn": postgres_dsn,
        "output": output,
        "view_proof": view_proof,
        "attempt_id": attempt_id,
        "before_validation": before_validation,
        "validation_update": validation_update,
        "container_image": container_image,
    }
    kind_guidance = (
        discovered_skills(modality=design.modality)
        if design.modality in SYNTHETIC_MODALITIES
        else ""
    )
    if design.stage == "suite":
        if design.modality in SYNTHETIC_MODALITIES and not saved(workspace):
            ensure_materialization_world(workspace, design.name)
        tools = DesignTools(workspace, restore(workspace), contract, **options)
        stage = open_builder(
            contract,
            out=workspace,
            source_root=None,
            ask=ask,
            scenario_problem=(lambda args: bind_scenario(evidence, args, workspace))
            if evidence
            else None,
            hosted_prompt=f"{hosted_prompt}\n\n{kind_guidance}" if kind_guidance else hosted_prompt,
            brief=f"## This design\n\n{tools.brief()}",
            sealed=False,
            more_servers={DESIGN_SERVER: tools.server(), **source_tools},
            files_note=_FILES.format(out=workspace),
            without=FIXED_ENVIRONMENT_TOOLS,
            skill=DESIGNER,
            postgres_proof=view_proof.scenario,
        )
        if evidence and confine_read_root:
            stage.configure(
                replace(
                    stage.spec,
                    builtins=(ASK_TOOL,),
                    workers={},
                    read_root=str(workspace),
                )
            )
        elif evidence:
            stage.configure(replace(stage.spec, builtins=(ASK_TOOL,), workers={}))
        elif confine_read_root:
            confined_workers = {
                name: (
                    replace(worker, read_root=str(workspace))
                    if worker.read_root is None
                    else worker
                )
                for name, worker in stage.spec.workers.items()
            }
            stage.configure(
                replace(
                    stage.spec,
                    read_root=str(workspace),
                    workers=confined_workers,
                )
            )
        return _validation_stage(stage, tools), tools
    world_server, world = world_tools(
        contract, workspace, implementation=WORLD_IMPLEMENTATION
    )
    tools = DesignTools(workspace, world, contract, **options)
    spec = SessionSpec(
        system_prompt=(
            load_skill(DESIGNER)
            + "\n\n## What you know\n\nLoad any of these with `read_skill` before you do work "
            "it governs.\n\n"
            + "\n".join(f"- `{name}`: {about}" for name, about in skill_index().items())
            + f"\n\n## This design\n\n{tools.brief()}"
            + _FILES.format(out=workspace)
            + (f"\n\n{kind_guidance}" if kind_guidance else "")
            + hosted_prompt
        ),
        servers={
            WORLD_SERVER: tools.guard_world(world_server, WORLD_LEFT_OUT),
            DESIGN_SERVER: tools.server(),
            KNOWLEDGE_SERVER: knowledge_server(contract, workspace),
            **source_tools,
        },
        builtins=(
            *(FILE_TOOLS if not evidence else ()),
            *((ASK_TOOL,) if ask is not None else ()),
        ),
        cwd=str(workspace),
        max_turns=BUILDER_TURNS,
        model=chosen_model(),
        ask=ask,
        read_root=str(workspace) if confine_read_root else None,
    )
    return _validation_stage(Stage(spec, name=BUILDER), tools), tools


def _validation_stage(stage: Stage, tools: DesignTools) -> Stage:
    stage.tool_progress_at = lambda: tools.last_seal_progress
    # Preserve dead-provider retries unless a seal is still running or unwinding.
    stage.idle_retry_allowed = lambda: not tools.validation_running
    return stage


def unfinished(stage: str) -> str:
    """What the session is told when a turn ends and the design is not finished."""
    return (
        "[The design is not finished. "
        + {
            "interview": "Ask what you still need with AskUserQuestion, one question at a time, "
            "then propose_design.",
            "world": "Build the approved world, its tools and rules, then save_world.",
            "suite": "Write and prove the suite, run check_design, then finish_design.",
        }[stage]
        + " Or call stop_design with the reason.]"
    )
