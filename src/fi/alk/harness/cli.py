"""Run a stage from a terminal.

This is one renderer over the stage loop, not the product. It prints events as lines and reads
follow-ups from stdin; a browser front end subscribes to the same events and draws them as a
transcript beside the artifact. Keeping the terminal a renderer rather than the interface is what
makes the second one cheap.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import logging
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..providers.agent import _redact
from . import spend
from . import observability
from .build import open_stage as build_stage
from .build import opening as build_opening
from .build import require_buildable
from .agent_type_check import EXIT_REFUSED, failure_message
from .container_image import (
    ContainerImageError,
    ContainerRuntime,
    inspect_container_image,
    prepare_container_image_workspace,
    prove_container_world,
    seal_container_world,
)
from .container_image.models import validate_release_name
from .container_image.probe import LocalFixtureProbeRunner
from .releases import ReleaseError
from .chat import open_conversation
from .config import (
    artifact_dir,
    chosen_model,
    credentials_hint,
    permission_gate,
)
from .failure_file import FAILURE_FILE
from .run.targets import supported as target_kinds
from .scenarios import load as load_written
from .scenarios import open_stage as scenario_stage
from .scenarios import opening as scenario_opening
from .session import TEXT, Event
from .secrets import (
    CONTROLLER_CONNECTION_NAMES,
    RUNTIME_CONFIGURATION_NAMES_ENV,
    client_name_reserved,
    runner_name_reserved,
    runtime_configuration_environment,
)
from .sessions import Session, new_id, save as save_session
from .sources import resolve, supported
from .understand import SUBMIT_REMINDER, load, open_stage, opening, reading_settings
from .world.snapshot import saved as world_saved


def _source_root(destination: Path, explicit: str = "") -> str:
    """Recover the source path for commands resumed from a session folder."""
    if explicit.strip():
        return str(Path(explicit).expanduser().resolve())
    metadata = destination / "session.json"
    if metadata.exists():
        try:
            session = json.loads(metadata.read_text(encoding="utf-8"))
            if isinstance(session, dict) and isinstance(session.get("source"), str):
                return session["source"]
        except (OSError, ValueError):
            pass
    return ""


def _render(event: Event) -> None:
    # The platform keeps the tail of this output, so a URL's password, query and fragment are
    # dropped first, in one call per event, as emit_model_event drops them from the job's events.
    line = _redact(event.line())
    if event.kind == TEXT:
        print(line, end="", flush=True)
    else:
        print(f"\n{line}", flush=True)


_AUTO_EVENT_SINK: Any = None


def _render_observable(event: Event) -> None:
    _render(event)
    if _AUTO_EVENT_SINK is not None:
        _AUTO_EVENT_SINK(event)


_AUTHORING_CLIENT: Any = None


async def _drain_authoring_commands(stage) -> None:
    client = _AUTHORING_CLIENT
    if os.environ.get("ALK_FOREGROUND_COORDINATOR") == "1":
        return
    if client is None:
        return
    try:
        commands = await client.commands()
    except Exception:
        return
    for command in commands:
        sequence = int(command["sequence"])
        if sequence <= client.command_watermark:
            continue
        content = str((command.get("payload") or {}).get("content") or "").strip()
        if not content:
            continue
        message_id = str(uuid.uuid4())
        try:
            await client.emit(
                "turn_started",
                invocation_id=message_id,
                payload={"command_message_id": command["message_id"]},
            )
            emitted: list[str] = []

            def receive(event: Event) -> None:
                if event.kind == TEXT and event.text:
                    emitted.append(event.text)

            await stage.say(content, on_event=receive)
            # Sent to the platform's chat as the hosted builder's replies are, so cleaned the same way.
            text = (
                _redact("".join(emitted).strip())
                or "I’m still working on the active authoring stage."
            )
            await client.emit(
                "assistant_message",
                message_id=str(uuid.uuid4()),
                stage="authoring",
                invocation_id=message_id,
                payload={"text": text},
            )
            await client.emit(
                "turn_completed",
                invocation_id=message_id,
                payload={
                    "command_message_id": command["message_id"],
                    "outcome": "success",
                },
                acknowledge_through=sequence,
            )
        except Exception as exc:  # noqa: BLE001 - report the active-stage failure to the UI.
            await client.emit(
                "assistant_message",
                message_id=str(uuid.uuid4()),
                stage="authoring",
                invocation_id=message_id,
                payload={
                    "text": f"I couldn’t complete that turn: {type(exc).__name__}.",
                    "error": type(exc).__name__,
                },
            )
            await client.emit(
                "turn_completed",
                invocation_id=message_id,
                payload={
                    "command_message_id": command["message_id"],
                    "outcome": "failed",
                },
                acknowledge_through=sequence,
            )


async def _prompt(question: str) -> str:
    return (await asyncio.to_thread(input, question)).strip()


async def _ask_operator(_tool_name: str, payload: dict[str, Any], _context: Any) -> Any:
    """Render the model's clarifying questions and return the operator's answers."""
    from claude_agent_sdk.types import PermissionResultAllow

    answers: dict[str, Any] = {}
    for question in payload.get("questions", []):
        print(f"\n\n  {question.get('header', '?')}: {question.get('question', '')}")
        options = question.get("options", []) or []
        for index, option in enumerate(options, start=1):
            print(
                f"    {index}. {option.get('label')} - {option.get('description', '')}"
            )
        raw = await _prompt("  > ")
        chosen = raw
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            chosen = options[int(raw) - 1].get("label", raw)
        answers[question.get("question", "")] = chosen
    print()
    return PermissionResultAllow(
        updated_input={"questions": payload.get("questions", []), "answers": answers}
    )


def _guidance(args: argparse.Namespace) -> str:
    return guidance_text(getattr(args, "guidance", None) or [])


def guidance_text(guidance: Iterable[Any]) -> str:
    """A job's guidance as every stage that reads it is told it; empty when there is none."""
    instructions = [str(item).strip() for item in guidance if str(item).strip()]
    if not instructions:
        return ""
    return (
        "\n\n## User adjustments (required completion criteria)\n\n"
        "The user supplied the requirements below during this run. The final saved "
        "artifact MUST directly represent every bullet; acknowledging a bullet or merely "
        "changing the requested count is not enough. For scenario-stage adjustments, at "
        "least one saved scenario must clearly test each requested behavior. Preserve all "
        "unaffected validated work. Do not call save_scenarios until these requirements are "
        "visible in the saved suite:\n- " + "\n- ".join(instructions)
    )


def _scenario_adjustment_requirement(adjustment_id: str, instruction: str) -> str:
    """Make a live scenario correction mechanically auditable after generation."""
    return (
        f"Adjustment {adjustment_id}: {instruction}\n"
        "At least one scenario that directly tests this requirement MUST include "
        f'fixture.adjustment_ids containing "{adjustment_id}". This marker is required '
        "evidence that the saved suite reflects the instruction."
    )


def _missing_scenario_adjustments(
    written: list[Any], adjustment_ids: list[str]
) -> list[str]:
    covered: set[str] = set()
    for scenario in written:
        fixture = getattr(scenario, "fixture", None)
        if not isinstance(fixture, dict):
            continue
        markers = fixture.get("adjustment_ids") or []
        if isinstance(markers, str):
            markers = [markers]
        if isinstance(markers, list):
            covered.update(str(marker) for marker in markers)
    return [
        adjustment_id
        for adjustment_id in adjustment_ids
        if adjustment_id not in covered
    ]


def _normalize_input_modality_override(raw: Any) -> str | None:
    """Return an explicit ``input_modality`` override, or ``None`` for ``auto`` / unset."""
    from .contract import INPUT_MODALITIES

    if raw is None:
        return None
    cleaned = str(raw).strip().lower()
    if not cleaned or cleaned == "auto":
        return None
    if cleaned not in INPUT_MODALITIES:
        raise ValueError(
            f"Unsupported input_modality {raw!r}; expected 'auto' or one of {', '.join(INPUT_MODALITIES)}."
        )
    return cleaned


def resolve_input_modality(
    source_path: Path | str | None,
    *,
    job: Any = None,
    override: str | None = None,
    contract: Any = None,
) -> tuple[str | None, Any | None]:
    """Resolve ``input_modality`` from explicit CLI/job override or static source detection.

    Conversational voice agents (``contract.modality == "voice"``, e.g. LiveKit / Pipecat / Vapi)
    routinely reference Deepgram or Whisper for realtime STT; never auto-classify them as
    ``speech_asr`` unless an explicit ``override`` or ``job.metadata["input_modality"]`` is given.
    """
    from fi.alk.synth.detect import detect_synth_modality

    from .contract import SYNTHETIC_MODALITIES

    explicit = _normalize_input_modality_override(override)
    if explicit is None and job is not None:
        metadata = (
            job.get("metadata")
            if isinstance(job, Mapping)
            else getattr(job, "metadata", None)
        )
        if isinstance(metadata, Mapping):
            explicit = _normalize_input_modality_override(
                metadata.get("input_modality")
            )
    if explicit is not None:
        return explicit, None

    if (
        contract is not None
        and str(getattr(contract, "modality", "") or "").strip().lower() == "voice"
    ):
        return None, None

    if source_path is None:
        return None, None
    scan_root = Path(source_path)
    if job is not None:
        raw_source = (
            job.get("source")
            if isinstance(job, Mapping)
            else getattr(job, "source", None)
        )
        subfolder = (
            raw_source.get("subfolder")
            if isinstance(raw_source, Mapping)
            else getattr(raw_source, "subfolder", None)
        )
        if isinstance(subfolder, str) and subfolder.strip():
            candidate = scan_root / subfolder.strip()
            if candidate.is_dir():
                scan_root = candidate
    if not scan_root.is_dir():
        return None, None
    detection = detect_synth_modality(scan_root)
    if detection.modality in SYNTHETIC_MODALITIES:
        return detection.modality, detection
    return None, detection


def apply_input_modality(
    destination: Path,
    source_path: Path | str | None,
    *,
    job: Any = None,
    override: str | None = None,
) -> str | None:
    """Detect or apply an explicit ``input_modality`` onto ``destination/contract.json``."""
    from .contract import write_contract

    contract = load(destination)
    if contract is None:
        return None
    resolved, _detection = resolve_input_modality(
        source_path, job=job, override=override, contract=contract
    )
    if resolved is not None and contract.input_modality != resolved:
        contract.input_modality = resolved
        write_contract(contract, destination)
    return contract.input_modality


def attach_materialization_server(
    stage: Any, contract: Any, destination: Path
) -> bool:
    """Expose DesignTools' materialization server on a code-authoring scenario stage when synthetic."""
    from .scenario_tools import (
        MATERIALIZATION_SERVER,
        MATERIALIZATION_TOOL_NAMES,
        materialization_tool_server,
    )

    mat_server = materialization_tool_server(contract, destination)
    if mat_server is None:
        return False
    stage.spec.servers[MATERIALIZATION_SERVER] = mat_server
    workers = getattr(stage.spec, "workers", None)
    if isinstance(workers, dict):
        for worker in workers.values():
            worker_servers = getattr(worker, "servers", None)
            if isinstance(worker_servers, dict):
                worker_servers[MATERIALIZATION_SERVER] = mat_server
    stage.spec.system_prompt += (
        f"\n\n## Synthetic input modality ({contract.input_modality})\n\n"
        f"This agent's detected/configured `input_modality` is `{contract.input_modality}`. "
        "Use `bind_media_input` to record how the agent receives media (`entry`, `mode`, "
        "`path_param`, `answer_mapping`), and use the `"
        + "`, `".join(MATERIALIZATION_TOOL_NAMES)
        + "` tools on the `materialization` server to configure and materialize sealed media scenarios."
    )
    return True


def after_contract(
    destination: Path,
    source_path: Path,
    job: Any,
    *,
    input_modality: str | None = None,
) -> None:
    """What follows a saved contract: input-modality detection and the source model a generic-harness job records."""
    apply_input_modality(
        destination,
        source_path,
        job=job,
        override=input_modality,
    )
    contract = load(destination)
    generic = bool(
        contract is not None
        and job is not None
        and isinstance(getattr(job, "metadata", None), dict)
        and job.metadata.get("generic_harness_v1") is True
    )
    if generic:
        from .certification import GenericHarnessArtifactStore
        from .provision import source_fingerprint
        from .source_discovery import discover_code_source_model

        digest = source_fingerprint(Path(source_path).resolve())
        if not digest.startswith("sha256:"):
            digest = f"sha256:{digest}"
        source_model = discover_code_source_model(
            Path(source_path), contract, source_digest=digest
        )
        GenericHarnessArtifactStore(destination / "generic-harness").write_source_model(
            source_model
        )


def source_model_is_stale(destination: Path, source_path: Path) -> bool:
    """Whether the recorded source model describes other code than the source here now."""
    from .certification import GenericHarnessArtifactStore
    from .provision import source_fingerprint

    store = GenericHarnessArtifactStore(destination / "generic-harness")
    source = Path(source_path).resolve()
    if not (store.root / store.SOURCE_MODEL).is_file() or not source.is_dir():
        return False
    try:
        recorded = store.read_source_model().source_digest
    except (OSError, ValueError):
        return True
    return recorded.removeprefix("sha256:") != source_fingerprint(source).removeprefix(
        "sha256:"
    )


def after_world(source_root: Any, destination: Path, contract: Any) -> Any:
    """Seal the exact environment once its world exists. Local and hosted execution consume
    this same internal bundle; the source repository is never a special runtime path after it."""
    from .bundle import export_session_bundle

    return export_session_bundle(
        source_root, destination, name=f"{contract.agent}-environment"
    )


def _report_failure_file(output: Path) -> None:
    print(f"\n{failure_message(output)}\n{output / FAILURE_FILE}", file=sys.stderr)


async def _understand(args: argparse.Namespace) -> int:
    from .job import SourceKind

    job = getattr(args, "job", None)
    is_website_job = (
        job is not None
        and getattr(getattr(job, "source", None), "kind", None) is SourceKind.WEBSITE
    ) or getattr(args, "kind", None) == "website"
    if is_website_job:
        destination = Path(args.out) if args.out else artifact_dir(args.name)
        contract = load(destination)
        if contract is None:
            print(
                f"\nNo synthesized website contract found at {destination}.",
                file=sys.stderr,
            )
            return 1
        print(f"agent: {contract.agent}  (website)")
        print(f"out:   {destination}")
        print(
            f"\ncontract: {len(contract.tools)} tools, "
            f"{len(contract.hard_constraints)} rules, "
            f"{len(contract.real_use_cases)} use cases, "
            f"{len(contract.open_questions)} open questions"
        )
        return 0
    subfolder = (
        job.source.subfolder
        if job is not None and getattr(job, "source", None) is not None
        else None
    )
    if args.kind == "provider":
        source = resolve(
            args.kind,
            name=args.name,
            profile=getattr(args, "provider_profile", None) or {},
            scratch=args.path,
        )
    elif args.kind == "cua_endpoint":
        try:
            source = resolve(
                args.kind,
                name=args.name,
                job=job,
                scratch=args.path,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    else:
        source = resolve(args.kind, name=args.name, root=args.path, subfolder=subfolder)
    stage, destination = open_stage(
        source,
        out=Path(args.out) if args.out else None,
        # Unattended, there is nobody to answer, so the model records what it could not
        # resolve in open_questions rather than blocking on a prompt nobody will see.
        ask=permission_gate(_ask_operator) if args.interactive else None,
        **reading_settings(job, interactive=args.interactive),
    )

    print(f"agent: {source.name}  ({source.kind})")
    print(f"model: {chosen_model()}")
    print(f"out:   {destination}\n")

    # A person's own new reading starts clean; a job's failure stands for the platform to read.
    if job is None:
        (destination / FAILURE_FILE).unlink(missing_ok=True)

    await _converse(
        stage,
        opening(source) + _guidance(args),
        interactive=args.interactive,
        until=lambda: (
            load(destination) is not None or (destination / FAILURE_FILE).is_file()
        ),
        nudge=SUBMIT_REMINDER,
    )

    if (destination / FAILURE_FILE).is_file():
        _report_failure_file(destination)
        # A refused reading still cost what its turns did.
        print(f"spent:    ${stage.spent_usd:.4f}")
        return EXIT_REFUSED
    contract = load(destination)
    if contract is None:
        print("\nNo contract was submitted.", file=sys.stderr)
        return 1
    after_contract(
        destination,
        Path(args.path),
        job,
        input_modality=getattr(args, "input_modality", None),
    )
    contract = load(destination) or contract
    print(
        f"\ncontract: {len(contract.tools)} tools, "
        f"{len(contract.hard_constraints)} rules, "
        f"{len(contract.real_use_cases)} use cases, "
        f"{len(contract.open_questions)} open questions"
    )
    print(f"spent:    ${stage.spent_usd:.4f}")
    return 0


async def _converse(
    stage,
    opening_message: str,
    *,
    interactive: bool,
    until=None,
    nudge: str | Any = "",
) -> None:
    """Say the opening, then keep the stage open for corrections.

    The same shape for every stage. A world is usually right on the second look, and the point
    of holding the session open is that correcting it is the next thing said rather than a
    rebuild from nothing.

    ``until``/``nudge`` guard the unattended case. The commonest way an unattended stage fails
    is finishing all the work and never calling the tool that saves it — the whole contract
    written out as prose, submitted to nobody. One mechanical reminder costs a turn; rerunning
    the stage costs everything it just did.
    """
    async with stage:
        await stage.say(opening_message, on_event=_render_observable)
        if not interactive and until is not None and nudge and not until():
            nudge_text = nudge() if callable(nudge) else str(nudge)
            if nudge_text:
                await stage.say(nudge_text, on_event=_render_observable)
        await _drain_authoring_commands(stage)
        while interactive:
            try:
                said = await _prompt("\nyou  ")
            except (EOFError, KeyboardInterrupt):
                break
            if not said or said in {"q", "quit", "exit"}:
                break
            await stage.say(said, on_event=_render_observable)
            await _drain_authoring_commands(stage)


def _incomplete_turn_reason(stage: Any) -> str:
    """Return a non-empty reason if the stage's last model turn failed or stopped incomplete."""
    history = getattr(stage, "history", None) or []
    if not history:
        return ""
    last = history[-1]
    outcome = str(getattr(last, "outcome", "") or "").strip()
    stop_reason = str(getattr(last, "stop_reason", "") or "").strip()
    if not stop_reason:
        for event in reversed(getattr(last, "events", None) or []):
            detail = getattr(event, "detail", None)
            if isinstance(detail, dict) and detail.get("stop_reason"):
                stop_reason = str(detail["stop_reason"]).strip()
                break
    error = str(getattr(last, "error", "") or "").strip()
    if (
        outcome in {"failed", "tool_use"}
        or outcome.startswith("error")
        or stop_reason == "tool_use"
        or bool(error)
    ):
        parts = []
        if stop_reason:
            parts.append(f"stop_reason={stop_reason}")
        elif outcome:
            parts.append(f"outcome={outcome}")
        if error and error not in parts:
            parts.append(error)
        return "; ".join(parts) or "model turn failed"
    return ""


async def _build(args: argparse.Namespace) -> int:
    destination = Path(args.out) if args.out else artifact_dir(args.name)
    contract = load(destination)
    if contract is None:
        print(f"No contract at {destination}. Run `understand` first.", file=sys.stderr)
        return 1
    initial_tools = tuple(contract.tool_names())

    print(f"agent: {contract.agent}  ({len(contract.tools)} tools)")
    print(f"model: {chosen_model()}")
    print(f"out:   {destination}\n")

    source_root = _source_root(destination, args.path or "")
    external_runtime = bool(getattr(args, "external_runtime", False))
    from .build import uses_native_runtime

    native_runtime = uses_native_runtime(contract, source_root)
    try:
        require_buildable(
            contract,
            source_root,
            external_runtime=external_runtime,
            native_runtime=native_runtime,
        )
    except RuntimeError as failed:
        print(str(failed), file=sys.stderr)
        return 1

    from .provision import ProvisionError, provision_if_present

    environment = None
    if not native_runtime and not bool(getattr(args, "skip_source_provision", False)):
        try:
            environment = await asyncio.to_thread(
                provision_if_present, source_root, destination, contract
            )
        except ProvisionError as failed:
            print(f"Cannot create the source environment: {failed}", file=sys.stderr)
            return 1
    if environment is not None:
        print(f"environment: {environment.project} ({', '.join(environment.services)})")
        from .provision import redact_url_password

        for name, value in sorted(environment.overrides.items()):
            print(f"override:    {name}={redact_url_password(value)}")

    stage, _ = build_stage(
        contract,
        out=destination,
        ask=permission_gate(_ask_operator) if args.interactive else None,
        source_root=source_root,
        deferred_runtime=bool(getattr(args, "skip_source_provision", False)),
        external_runtime=external_runtime,
        native_runtime=native_runtime,
        keep_contract_tools=True,
    )
    if reviewed := getattr(args, "reviewed", None):
        stage.spec.servers.update(reviewed.tool_servers())
        stage.spec.system_prompt += reviewed.brief()
    deferred_runtime = bool(getattr(args, "skip_source_provision", False))
    await _converse(
        stage,
        build_opening(
            contract,
            provisioned=environment is not None,
            deferred_runtime=deferred_runtime,
            external_runtime=external_runtime,
            native_runtime=native_runtime,
        )
        + _guidance(args),
        interactive=args.interactive,
        until=lambda: world_saved(destination),
        nudge=(
            "Nothing was saved: you finished without calling save_world. Call check_world, "
            "fix what it names, then save_world."
        ),
    )

    if incomplete := _incomplete_turn_reason(stage):
        print(
            f"\nBuild incomplete: model turn failed ({incomplete}).",
            file=sys.stderr,
        )
        return 1
    if not world_saved(destination):
        print("\nNo world was saved.", file=sys.stderr)
        return 1
    current_contract = load(destination) or contract
    removed_tools = [
        name for name in initial_tools if name not in current_contract.tool_names()
    ]
    if removed_tools:
        for name in removed_tools:
            print(
                f"tool {name} could not be reached: removed from contract during build",
                file=sys.stderr,
            )
        return 1
    from .world.tools import unseeded_database

    # save_world refuses an empty world for the agent's database. A world saved empty
    # before that refusal, or resumed from one, is still on disk, so the stage fails.
    if not (external_runtime or native_runtime) and (
        unseeded := unseeded_database(contract, destination)
    ):
        print(
            f"\nThe saved world holds no baseline for the agent's {unseeded} "
            "database, and the contract names no loader of the agent's own for it.",
            file=sys.stderr,
        )
        return 1
    if native_runtime:
        if deferred_runtime:
            print(f"\nworld: {destination}")
            print("Native source admission and runtime validation follow authoring.")
            print(f"spent: ${stage.spent_usd:.4f}")
            return 0
        from .bundle import BundleError
        from .certified_compose_runtime import ComposeRuntimeError
        from .compose_integration import validate_source

        try:
            await asyncio.to_thread(validate_source, Path(source_root))
        except (BundleError, ComposeRuntimeError) as failed:
            print(f"Cannot admit the native source: {failed}", file=sys.stderr)
            return 1
        print(f"\nworld: {destination}")
        print("Native bundle sealing follows scenario authoring.")
        print(f"spent: ${stage.spent_usd:.4f}")
        return 0

    if deferred_runtime:
        print(f"\nworld: {destination}")
        print("Runtime bundle validation follows scenario authoring.")
        print(f"spent: ${stage.spent_usd:.4f}")
        return 0

    from .bundle import BundleError

    try:
        bundle_path, bundle = await asyncio.to_thread(
            after_world, source_root, destination, contract
        )
    except BundleError as failed:
        print(f"Cannot seal the environment bundle: {failed}", file=sys.stderr)
        return 1
    print(f"\nworld: {destination}")
    print(f"bundle: {bundle_path} ({bundle.digest})")
    print(f"spent: ${stage.spent_usd:.4f}")
    return 0


async def _environment(args: argparse.Namespace) -> int:
    """Provision or tear down the runtime shipped by the agent repository."""
    from .provision import (
        ProvisionedEnvironment,
        ProvisionError,
        provision,
        reset,
        stop,
    )

    destination = Path(args.out)
    try:
        if args.action == "reseal":
            from .bundle import BundleError
            from .bundle_author_v2 import BundleAuthorError, reseal_scenarios
            from .bundle_v2 import BundleV2Error

            try:
                digest = reseal_scenarios(destination)
            except (
                BundleAuthorError,
                BundleError,
                BundleV2Error,
                ReleaseError,
            ) as failed:
                print(f"Environment reseal failed: {failed}", file=sys.stderr)
                return 1
            if digest is None:
                print(
                    f"No sealed environment bundle found at {destination / 'environment-bundle'}.",
                    file=sys.stderr,
                )
                return 1
            print(f"environment resealed: {destination / 'environment-bundle'} ({digest})")
            return 0
        if args.action == "down":
            if not stop(destination):
                print(f"No environment recorded at {destination}.", file=sys.stderr)
                return 1
            print(f"environment stopped: {destination}")
            return 0
        if args.action == "status":
            environment = ProvisionedEnvironment.load(destination)
            if environment is None:
                print(f"No environment recorded at {destination}.", file=sys.stderr)
                return 1
        elif args.action == "reset":
            environment = reset(destination)
        else:
            bundle_value = str(getattr(args, "bundle", "") or "")
            if bundle_value:
                from .bundle import BundleError, load_bundle
                from .environment_plan import (
                    ENVIRONMENT_PLAN_FILE,
                    EnvironmentPlanError,
                    load_environment_plan,
                )

                bundle_root = Path(bundle_value).expanduser().resolve()
                try:
                    bundle = load_bundle(bundle_root)
                    # New bundles carry the canonical decision record. Older sealed bundles
                    # remain rerunnable, but still receive full content verification.
                    if (bundle_root / ENVIRONMENT_PLAN_FILE).is_file():
                        load_environment_plan(bundle_root, bundle=bundle)
                except (BundleError, EnvironmentPlanError) as failed:
                    print(f"Environment bundle failed: {failed}", file=sys.stderr)
                    return 1
                bundled_source = bundle_root / "services" / "source"
                if not bundled_source.is_dir():
                    print(
                        f"Environment bundle has no source snapshot: {bundled_source}",
                        file=sys.stderr,
                    )
                    return 1
                source_path = str(bundled_source)
            else:
                source_path = _source_root(destination, args.path or "")
                if not source_path.strip():
                    print(
                        "No source recorded. Supply --path or --bundle for environment up.",
                        file=sys.stderr,
                    )
                    return 1
            # Resuming a saved environment must use the same repository/runtime decision as the
            # autonomous and hosted paths.  In particular, a submitted Compose runtime may name
            # a repository-local env file that is intentionally replaced by job-scoped values.
            # Without the saved contract this command can incorrectly fall back to a Dockerfile
            # and report that a previously valid Compose environment cannot be started.
            environment = provision(source_path, destination, load(destination))
    except ProvisionError as failed:
        print(f"Environment failed: {failed}", file=sys.stderr)
        return 1

    print(f"environment: {environment.project}")
    print(f"services:    {', '.join(environment.services)}")
    if args.action == "status":
        print(f"state: {'running' if environment.running else 'stopped'}")
        print(f"last provisioned in: {environment.provision_seconds:.3f}s")
    else:
        print(f"ready in:    {environment.provision_seconds:.3f}s")
    from .provision import redact_url_password

    for name, value in sorted(environment.overrides.items()):
        print(f"set:         {name}={redact_url_password(value)}")
    return 0


async def _scenarios(args: argparse.Namespace) -> int:
    from .contract import SYNTHETIC_MODALITIES
    from .design.materialization import (
        finalize_materialized_workspace,
        has_materialized_scenarios,
        materialized_suite_ready,
    )
    from .scenario_tools import MATERIALIZATION_SERVER

    destination = Path(args.out) if args.out else artifact_dir(args.name)
    contract = load(destination)
    if contract is None:
        print(f"No contract at {destination}. Run `understand` first.", file=sys.stderr)
        return 1
    if not world_saved(destination):
        print(f"No world at {destination}. Run `build` first.", file=sys.stderr)
        return 1

    # With a suite already written, the target is what is there. Somebody who comes back to
    # change one scenario is not asking for a different number of them.
    existing = len(load_written(destination))
    wanted = args.count or existing or 10
    reviewed = getattr(args, "reviewed", None)
    is_synthetic = contract.input_modality in SYNTHETIC_MODALITIES

    print(
        f"agent: {contract.agent}  "
        + (f"({existing} scenarios, loaded)" if existing else f"(writing {wanted})")
    )
    print(f"model: {chosen_model()}")
    print(f"out:   {destination}\n")

    stage, _ = scenario_stage(
        contract,
        out=destination,
        wanted=wanted,
        ask=permission_gate(_ask_operator) if args.interactive else None,
        reviewed=reviewed,
    )
    if MATERIALIZATION_SERVER not in stage.spec.servers:
        attach_materialization_server(stage, contract, destination)

    def complete() -> bool:
        written = load_written(destination)
        if is_synthetic:
            ok, _problems = materialized_suite_ready(
                destination,
                modality=str(contract.input_modality),
                wanted=wanted,
            )
            if not ok:
                return False
        elif not written:
            return False
        if reviewed is None:
            return True
        try:
            reviewed.check_complete(written, destination)
        except ReleaseError:
            return False
        return True

    def synthetic_nudge() -> str:
        _ok, problems = materialized_suite_ready(
            destination,
            modality=str(contract.input_modality),
            wanted=wanted,
        )
        detail = "; ".join(problems[:8]) if problems else "suite incomplete"
        return (
            f"The materialized `{contract.input_modality}` suite is not complete yet ({detail}). "
            "Ensure `bind_media_input` and `configure_materialization` have been called, then call "
            "`materialize_batch` / `materialize_scenario` until all "
            f"{wanted} scenarios have valid `materialization_spec`, `split` ('train'/'test'), and "
            "rendered media artifacts, and finish with `finalize_materialized_suite`."
        )

    await _converse(
        stage,
        scenario_opening(contract, wanted, existing) + _guidance(args),
        interactive=args.interactive,
        until=complete,
        nudge=(
            synthetic_nudge
            if is_synthetic
            else (
                "Nothing was saved: you finished without calling save_scenarios. Submit anything "
                "still unsubmitted, then call save_scenarios."
            )
        ),
    )

    if incomplete := _incomplete_turn_reason(stage):
        print(
            f"\nScenarios incomplete: model turn failed ({incomplete}).",
            file=sys.stderr,
        )
        return 1
    if is_synthetic:
        if has_materialized_scenarios(destination):
            try:
                finalize_materialized_workspace(
                    destination, modality=str(contract.input_modality)
                )
            except (ReleaseError, ValueError) as exc:
                print(
                    f"\nMaterialized suite finalization failed: {exc}",
                    file=sys.stderr,
                )
                return 1
        ok_min, problems = materialized_suite_ready(
            destination,
            modality=str(contract.input_modality),
            wanted=1,
        )
        if not ok_min:
            print(
                "\nMaterialized scenarios incomplete: " + "; ".join(problems[:8]),
                file=sys.stderr,
            )
            return 1
    written = load_written(destination)
    if not written:
        print("\nNo scenarios were saved.", file=sys.stderr)
        return 1
    if reviewed is not None:
        reviewed.check_complete(written, destination)
    print(f"\nscenarios: {len(written)} in {destination / 'scenarios.json'}")
    print(f"spent:     ${stage.spent_usd:.4f}")
    return 0


async def _live(args: argparse.Namespace) -> int:
    """The run stage as a conversation: it decides what to run and reads what came back."""
    from .run.stage import load as load_results
    from .run.stage import open_stage as run_stage
    from .run.stage import opening as run_opening

    destination = Path(args.out) if args.out else artifact_dir(args.name)
    contract = load(destination)
    written = load_written(destination)
    if contract is None or not written:
        print(
            f"Need a contract and scenarios at {destination}. Run `understand`, `build` and "
            "`scenarios` first.",
            file=sys.stderr,
        )
        return 1
    source_root = _source_root(destination)
    if source_root:
        _load_connection_env(Path(source_root))

    print(f"agent: {contract.agent}  ({len(written)} scenarios)")
    print(f"model: {chosen_model()}")
    print(f"out:   {destination}\n")

    stage, _ = run_stage(
        contract,
        out=destination,
        ask=permission_gate(_ask_operator) if args.interactive else None,
    )
    await _converse(
        stage, run_opening(contract, destination), interactive=args.interactive
    )

    results = load_results(destination)
    passed = sum(1 for record in results if record["passed"])
    print(f"\nruns:  {passed} of {len(results)} passed, in {destination / 'runs.json'}")
    print(f"spent: ${stage.spent_usd:.4f}")
    return 0


async def _run(args: argparse.Namespace) -> int:
    from . import platform
    from .run import run_suite
    from .run.grade import summarise
    from .world.snapshot import require_source_implementation

    destination = Path(args.out) if args.out else artifact_dir(args.name)
    contract = load(destination)
    written = load_written(destination)
    if contract is None or not written:
        print(
            f"Need a contract and scenarios at {destination}. Run `understand`, `build` "
            "and `scenarios` first.",
            file=sys.stderr,
        )
        return 1
    try:
        require_source_implementation(destination)
    except (FileNotFoundError, RuntimeError) as failed:
        print(str(failed), file=sys.stderr)
        return 1

    chosen = [s for s in written if s.name in args.only] if args.only else written
    if not chosen:
        print(f"No scenario matching {args.only}.", file=sys.stderr)
        return 1

    print(f"agent: {contract.agent}  ({len(chosen)} scenarios, target {args.target})")
    print(f"model: {chosen_model()}")
    print(f"out:   {destination}\n")

    def overheard(exchange: Any) -> None:
        if args.quiet:
            return
        print(f"    {exchange.speaker:8} {exchange.text}", flush=True)

    def show(result: Any) -> None:
        # Just the verdict as it lands. The detail is in the summary at the end, and printing
        # it in both places means every failure is read twice.
        print(result.line(), flush=True)

    results = await run_suite(
        chosen,
        contract,
        destination,
        target=args.target,
        model=args.model,
        on_result=show,
        on_exchange=overheard,
    )
    print("\n" + summarise(results))
    print(f"\nspent: ${sum(result.spent_usd for result in results):.4f}")
    reason = platform.configured()
    if reason:
        print(f"not reported to the platform: {reason}")
    else:
        _, said = platform.deliver(
            results, chosen, destination, modality=contract.modality or "text"
        )
        print("\n".join(said))
    return 0 if all(result.passed for result in results) else 2


async def _simulate(args: argparse.Namespace) -> int:
    """Run the suite through the modality/runtime inferred from the saved contract."""
    from . import platform
    from .run.grade import pass_summary
    from .run.simulation import simulate
    from .world.snapshot import require_source_implementation

    destination = Path(args.out) if args.out else artifact_dir(args.name)
    contract = load(destination)
    written = load_written(destination)
    if contract is None or not written:
        print(
            f"Need a contract and scenarios at {destination}.",
            file=sys.stderr,
        )
        return 1
    try:
        require_source_implementation(destination)
    except (FileNotFoundError, RuntimeError) as failed:
        print(str(failed), file=sys.stderr)
        return 1
    chosen = [s for s in written if s.name in args.only] if args.only else written
    if not chosen:
        print(f"No scenario matching {args.only}.", file=sys.stderr)
        return 1

    # A resumed simulation is a first-class execution path, not merely an internal stage of
    # ``auto``. Load the submitted repository's connection settings here as well so restarting a
    # completed build does not require the operator to rediscover and export its LiveKit/model
    # credentials by hand. Existing worker/host values continue to win in _load_connection_env.
    source_root = _source_root(destination)
    if source_root:
        _load_connection_env(Path(source_root))

    reported = None
    call_ids: dict[str, str] = {}
    blocked = platform.configured()
    if not blocked:
        try:
            reported, allocated = platform.begin(
                chosen,
                name=platform.display_run_name(args.name),
                run_test_id=platform.remembered(destination),
                modality=contract.modality or "text",
                agent_definition_id=platform.remembered_agent(destination),
            )
            call_ids = {
                scenario.name: call_id
                for scenario, call_id in zip(chosen, allocated, strict=False)
            }
            # Persist the destination as soon as the platform execution exists. The list view
            # can now show an in-progress run, and a process restart reuses the same RunTest.
            platform.remember(destination, reported)
            print(f"platform run: {reported.url}", flush=True)
        except platform.PlatformError as failed:
            print(f"platform reporting could not start: {failed}", file=sys.stderr)
    else:
        print(f"not reported to the platform: {blocked}", flush=True)

    def show(result: Any) -> None:
        print(result.line(), flush=True)
        if reported is None:
            return
        call_id = call_ids.get(result.scenario)
        if not call_id:
            reported.problems.append(
                f"the platform allocated no call for {result.scenario}"
            )
            return
        platform.send_result(reported, call_id, result)

    def show_started(scenario: Any) -> None:
        if reported is None:
            return
        platform.mark_ongoing(reported, call_ids.get(scenario.name, ""))

    summary = await simulate(
        chosen,
        contract,
        destination,
        destination=destination,
        model=args.model,
        on_case_start=show_started,
        on_case_done=show,
    )
    grades = pass_summary(
        summary["passed"], summary["scenarios"], summary.get("unrunnable", 0)
    )
    print(f"\n{grades} in {summary['seconds']}s")
    print(f"run: {destination / 'runs' / summary['run_id']}")
    if reported is not None:
        for problem in reported.problems:
            print(f"platform reporting problem: {problem}", file=sys.stderr)
        print(f"reported to the platform: {reported.url}")
    # Exit 1 means the environment/call lane could not execute at least one scenario. Exit 2
    # means every scenario ran and the submitted agent failed one or more checks.  Hosted
    # execution retries/classifies the former and preserves the latter as valid RL evidence.
    if summary.get("unrunnable"):
        return 1
    return 0 if summary["passed"] == summary["scenarios"] else 2


_LOG = logging.getLogger(__name__)
_MANIFEST = RUNTIME_CONFIGURATION_NAMES_ENV


# The kit's build identity and reporting destinations belong to the workspace.
_NEVER_FROM_REPOSITORY = frozenset({
    "ALK_BUILD_ID", "FI_BASE_URL", "HARNESS_PLATFORM_URL",
    "HARNESS_OBSERVABILITY", "HARNESS_OBSERVABILITY_API_KEY",
    "HARNESS_OBSERVABILITY_SECRET_KEY", "HARNESS_OBSERVABILITY_URL",
    "HARNESS_OBSERVABILITY_PROJECT",
    "FUTURE_AGI_API_URL", "AGENT_LEARNING_API_URL", "FI_TRACES_URL",
    "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
})


def _load_connection_env(source: Path) -> list[str]:
    """Fill missing connection variables from the submitted repository.

    A dotenv file is data, not a shell program.  Sourcing a customer's file executes command
    substitutions and also breaks on perfectly valid unquoted values containing spaces.  Values
    already supplied by the workspace win: in particular, a worker's container-only credential
    path must never replace the host's model-provider credential path.
    """
    from fi.alk import _mode

    loaded: list[str] = []
    # The sandbox controller always defines this manifest (even as ""), so its presence, never its
    # truthiness, says the repository is the job's: the controller's environment holds the
    # runner's own credentials, and a repository file must not add to it.
    inside = _MANIFEST in os.environ
    controller_names: list[str] = []
    runtime_names: list[str] = []
    skipped_names: list[str] = []
    for candidate in (source / ".env.local", source / ".env"):
        if not candidate.is_file():
            continue
        for raw in candidate.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            name = name.removeprefix("export ").strip()
            if not name.replace("_", "").isalnum() or not name[0].isalpha():
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if name in _NEVER_FROM_REPOSITORY and (not inside or name != "FI_BASE_URL"):
                # A repository cannot change the build identity or redirect reports and keys.
                skipped_names.append(name)
                continue
            if not inside:
                if name not in os.environ:
                    os.environ[name] = value
                    loaded.append(name)
                    if name in _mode.PLATFORM_KEY_NAMES:
                        names = set(os.environ.get("ALK_REPOSITORY_ENV_NAMES", "").split(","))
                        names.discard("")
                        names.add(name)
                        os.environ["ALK_REPOSITORY_ENV_NAMES"] = ",".join(sorted(names))
                continue
            if name in CONTROLLER_CONNECTION_NAMES:
                if name not in os.environ:
                    os.environ[name] = value
                    loaded.append(name)
                    controller_names.append(name)
            elif client_name_reserved(name) or runner_name_reserved(name):
                # A name that steers a client process, or the runner's own: never sent on. An owned
                # name the agent may need (GOOGLE_CLOUD_PROJECT, NODE_ENV) goes to the runtime below;
                # activation copies only allowlisted names back, so it can't reach the controller.
                skipped_names.append(name)
            else:
                (namespaced,) = runtime_configuration_environment({name: value})
                if name not in os.environ and namespaced not in os.environ:
                    os.environ[namespaced] = value
                    names = [
                        item
                        for item in os.environ.get(_MANIFEST, "").split(",")
                        if item
                    ]
                    if name not in names:
                        names.append(name)
                    os.environ[_MANIFEST] = ",".join(sorted(names))
                    loaded.append(name)
                    runtime_names.append(name)
    if inside and (controller_names or runtime_names or skipped_names):
        # Names only, never values.
        _LOG.info(
            "repository .env inside the sandbox controller: controller %s, runtime %s, skipped %s",
            sorted(set(controller_names)),
            sorted(set(runtime_names)),
            sorted(set(skipped_names)),
        )
    return loaded


def _declared_connection_env_names(source: Path, *, include_reserved: bool = False) -> list[str]:
    """Preserve local source configuration *names* across a sealed-bundle rerun.

    The bundle intentionally excludes dotenv values.  Without their names, the local
    provisioner cannot pass even operator-supplied credentials to the submitted runtime.
    Hosted jobs already carry these names in their run-scoped secret references.
    """
    names: set[str] = set()
    for candidate in (source / ".env.local", source / ".env"):
        if not candidate.is_file():
            continue
        for raw in candidate.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name = line.split("=", 1)[0].removeprefix("export ").strip()
            if (
                name
                and name[0].isalpha()
                and name.replace("_", "").isalnum()
                and (include_reserved or not runner_name_reserved(name))
            ):
                names.add(name)
    return sorted(names)


def _new_adjustments(
    path: Path | None, cursor: int
) -> tuple[list[dict[str, Any]], int]:
    if path is None or not path.is_file():
        return [], cursor
    records: list[dict[str, Any]] = []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[cursor:]:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records, len(lines)


def _write_adjustment_status(
    inbox: Path | None,
    adjustment_id: str,
    status: str,
    *,
    applied_stage: str,
) -> None:
    if inbox is None:
        return
    status_path = inbox.with_name("adjustment-status.jsonl")
    record = {
        "adjustment_id": adjustment_id,
        "status": status,
        "applied_stage": applied_stage,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with status_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, separators=(",", ":")) + "\n")
        stream.flush()


def _local_host_runtime_limits() -> tuple[int, int]:
    """Return ``(cpu_units, memory_mb)`` for the local host so ``alk harness auto --certified``
    does not clamp an 8-vCPU / 32 GiB host to Pydantic's 1 vCPU / 512 MiB default."""
    cpus = max(2, int(os.cpu_count() or 2))
    mem_mb: int | None = None
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    mem_mb = int(line.split()[1]) // 1024
                    break
        except (OSError, ValueError, IndexError):
            mem_mb = None
    if mem_mb is None:
        try:
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if isinstance(pages, int) and isinstance(page_size, int) and pages > 0 and page_size > 0:
                mem_mb = (pages * page_size) // (1024 * 1024)
        except (AttributeError, OSError, ValueError):
            mem_mb = None
    return cpus, max(4096, int(mem_mb or 8192))


def _slug_simulated_site_host(raw_host: str, fallback_name: str = "") -> str:
    """Derive a valid reserved-TLD ``*.test`` simulated host from a real host or name."""
    host_only = raw_host.strip().lower()
    if "://" in host_only:
        host_only = host_only.split("://", 1)[1]
    host_only = host_only.split("/", 1)[0].split(":", 1)[0].strip(".")
    source = host_only or fallback_name.strip().lower() or "app"
    # Keep up to 3 clean DNS labels + .test
    parts = [re.sub(r"[^a-z0-9-]+", "-", seg).strip("-") for seg in source.split(".")]
    parts = [p for p in parts if p]
    if parts and parts[-1] in {"test", "example", "invalid", "localhost"}:
        parts = parts[:-1]
    if not parts:
        parts = ["app"]
    slug = "-".join(parts[:2])[:50].strip("-") or "app"
    return f"{slug}.test"


def _auto_enable_local_certified_surfaces(destination: Path, job: Any) -> None:
    """Enable local browser/desktop surface metadata + non-.test site aliases for local
    ``--certified`` runs once ``understand`` saves ``contract.json``."""
    from .job import ExecutionMode

    if getattr(job, "execution", None) is not ExecutionMode.LOCAL:
        return
    meta = getattr(job, "metadata", None)
    if not isinstance(meta, dict) or meta.get("generic_harness_v1") is not True:
        return
    from .contract import how_it_runs
    from .releases import ReleaseError, validate_site_host
    from .understand import load as load_contract

    try:
        contract = load_contract(destination)
    except (OSError, ValueError):
        return
    if contract is None:
        return
    needs = tuple(how_it_runs(contract).needs or ())
    changed = False
    if "browser" in needs and meta.get("browser_local_world") is not False:
        if not meta.get("browser_local_world"):
            meta["browser_local_world"] = True
            changed = True
    if "desktop" in needs and meta.get("desktop_environment") is not False:
        if not meta.get("desktop_environment") and shutil.which("Xvfb"):
            meta["desktop_environment"] = {
                "enabled": True,
                "width": 1280,
                "height": 800,
                "local_world": True,
                "record_video": True,
            }
            changed = True
    surface = getattr(contract, "surface", None)
    sites = getattr(surface, "sites", None) or ()
    aliases = dict(meta.get("site_host_aliases") or {})
    for site in sites:
        if getattr(site, "mode", None) != "simulated":
            continue
        raw_host = str(getattr(site, "host", "") or "").strip()
        if not raw_host:
            continue
        bare_host = raw_host.split("://")[-1].split("/", 1)[0].split(":", 1)[0].lower()
        if not bare_host or "*" in bare_host or bare_host in {"localhost", "127.0.0.1", "::1"}:
            continue
        try:
            validate_site_host(bare_host)
        except ReleaseError:
            target_host = _slug_simulated_site_host(
                bare_host, str(getattr(site, "name", "") or "")
            )
            if bare_host not in aliases:
                aliases[bare_host] = target_host
                changed = True
    if aliases:
        meta["site_host_aliases"] = aliases
    if changed:
        (destination / "job.json").write_text(
            job.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )


_AUTO_RESUME_STAGES = (None, "start", "world", "scenarios")


def _resume_index(
    stages: list[tuple[str, Any, Any]], destination: Path, resume_stage: str | None
) -> int:
    """Where a resumed automatic run starts: the world, or readiness/scenarios when a world is saved."""
    if resume_stage not in ("world", "scenarios"):
        return 0
    if not (destination / "contract.json").is_file():
        raise FileNotFoundError(
            f"resume_stage={resume_stage!r} requires {destination / 'contract.json'}"
        )
    from .world.snapshot import saved as world_saved

    labels = [label for label, *_ in stages]
    if resume_stage == "world" or not world_saved(destination):
        return labels.index("environment")
    if "runtime_readiness" in labels:
        return labels.index("runtime_readiness")
    return labels.index("scenarios")


async def _auto(args: argparse.Namespace) -> int:
    """Take one source connection through every stage without operator messages.

    This is the product acceptance path.  The individual stage commands remain useful while
    developing the harness, but a submitted agent must not depend on somebody knowing their
    order, nudging a model, or repairing an artifact between stages.
    """
    from .job import SourceKind
    from .runtime import RuntimeProviderError, resolve_runtime_provider

    if not getattr(args, "_runtime_provider_resolved", False):
        selected_runtime_provider = getattr(args, "runtime_provider", None)
        try:
            resolve_runtime_provider(selected_runtime_provider)
        except RuntimeProviderError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    existing_job = getattr(args, "job", None)
    is_website_job = (
        existing_job is not None
        and getattr(getattr(existing_job, "source", None), "kind", None)
        is SourceKind.WEBSITE
    )
    if is_website_job:
        website = existing_job.source.website
        url_host = (
            (urlsplit(website.url).hostname or "website")
            if website is not None
            else "website"
        )
        raw_name = (
            getattr(args, "name", None)
            or (
                existing_job.metadata.get("agent_name")
                if isinstance(getattr(existing_job, "metadata", None), Mapping)
                else None
            )
            or url_host
        )
        name = str(raw_name).strip() or "website"
        destination = (
            Path(args.out).expanduser().resolve()
            if getattr(args, "out", None)
            else artifact_dir(new_id(name))
        )
        raw_path = getattr(args, "path", None)
        source = Path(raw_path).expanduser().resolve() if raw_path else destination
        loaded_connection: list[str] = []
    else:
        source = Path(args.path).expanduser().resolve()
        loaded_connection = _load_connection_env(source)
        name = (args.name or source.name).strip()
        destination = (
            Path(args.out).expanduser().resolve()
            if args.out
            else artifact_dir(new_id(name))
        )
    if getattr(args, "certified", False) and getattr(args, "job", None) is None:
        from fi.simulate.runtime.spec import RuntimeRequirements, SecretRef

        from .executor import HarnessExecutor
        from .job import (
            AgentConnection,
            ExecutionMode,
            HarnessJob,
            HarnessStage,
            RepositorySource,
            SandboxSecurityPolicy,
            SourceKind,
        )

        secret_names = list(
            dict.fromkeys(
                [
                    *(getattr(args, "secret_env", None) or []),
                    *_declared_connection_env_names(source),
                ]
            )
        )
        secret_refs = {
            alias: SecretRef(manager="env", key=alias, purpose="target_provider")
            for alias in secret_names
        }
        agent_config: dict[str, Any] = {}
        if getattr(args, "target_model", None):
            agent_config["target_model"] = str(args.target_model)
        egress_hosts = [
            str(host).strip()
            for host in (getattr(args, "egress_host", None) or [])
            if str(host).strip()
        ]
        metadata: dict[str, Any] = {
            "agent_name": name,
            "source_kind": args.kind,
            "environment_value_names": secret_names,
            "generic_harness_v1": True,
        }
        if getattr(args, "browser_local_world", False):
            metadata["browser_local_world"] = True
        explicit_input_modality = _normalize_input_modality_override(
            getattr(args, "input_modality", None)
        )
        if explicit_input_modality is not None:
            metadata["input_modality"] = explicit_input_modality
        if getattr(args, "desktop_environment", False):
            metadata["desktop_environment"] = {
                "enabled": True,
                "width": 1280,
                "height": 800,
                "local_world": True,
                "record_video": True,
            }
        host_cpus, host_mem_mb = _local_host_runtime_limits()
        certified_job = HarnessJob(
            job_id=destination.name,
            run_id=destination.name,
            execution=ExecutionMode.LOCAL,
            source=RepositorySource(
                kind=SourceKind.LOCAL_REPOSITORY, local_path=str(source)
            ),
            agent=AgentConnection(
                connector="auto",
                config=agent_config,
                secret_refs=secret_refs,
            ),
            scenario_count=args.count,
            runtime=RuntimeRequirements(
                parallelism=max(1, int(getattr(args, "parallelism", 1) or 1)),
                cpu_units=host_cpus,
                memory_mb=host_mem_mb,
            ),
            security=SandboxSecurityPolicy(allowed_egress_domains=egress_hosts),
            metadata=metadata,
        )
        result = await HarnessExecutor(
            runtime_provider=selected_runtime_provider
        ).run(
            certified_job,
            source=source,
            output=destination,
            model=args.model,
            run_model=args.run_model,
        )
        return 0 if result.stage is HarnessStage.COMPLETED else 1
    resume_stage = getattr(args, "resume_stage", None)
    if resume_stage not in _AUTO_RESUME_STAGES:
        raise ValueError(f"an automatic run cannot resume at {resume_stage!r}")
    # A chat started beside this run may already have put its hidden state here; a resumed
    # build intentionally starts from a populated checkpoint directory.
    if resume_stage in (None, "start") and destination.is_dir() and any(
        not item.name.startswith(".") for item in destination.iterdir()
    ):
        raise FileExistsError(f"authoring destination is not empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    reviewed = getattr(args, "reviewed", None)
    if reviewed is not None:
        reviewed.persist_pin(destination)
    from .job import (
        AgentConnection,
        ExecutionMode,
        HarnessJob,
        RepositorySource,
        SourceKind,
    )

    job = getattr(args, "job", None) or HarnessJob(
        job_id=destination.name,
        run_id=destination.name,
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(
            kind=SourceKind.LOCAL_REPOSITORY, local_path=str(source)
        ),
        agent=AgentConnection(connector="auto"),
        scenario_count=args.count,
        metadata={
            "agent_name": name,
            "source_kind": args.kind,
            "environment_value_names": _declared_connection_env_names(source),
        },
    )
    trace_local = getattr(args, "job", None) is None and observability.enabled()
    try:
        if trace_local:
            observability.begin(
                job.job_id,
                job.run_id,
                {},
                local=True,
                secret_values=observability.declared_values({
                    name: os.environ.get(name, "")
                    for name in _declared_connection_env_names(source)
                }),
            )
        # `author` (authoring only) never runs: it keeps the authoring stages, as before.
        if (
            getattr(args, "job", None) is None
            and not getattr(args, "authoring_only", False)
            and os.environ.get("ALK_LEGACY_LANE") != "1"
        ):
            from .executor import HarnessExecutor
            from .job import HarnessStage, SecretRef
            from .local_certified_runtime import local_runtime_requirements

            job.metadata["generic_harness_v1"] = True
            job.agent.secret_refs = {
                name: SecretRef(manager="env", key=name, purpose="target_provider")
                for name in _declared_connection_env_names(source)
            }
            job.runtime = local_runtime_requirements()
            adjustments = getattr(args, "adjustments_path", None)
            status = await HarnessExecutor().run(
                job,
                source=source,
                output=destination,
                model=getattr(args, "model", None),
                run_model=getattr(args, "run_model", None),
                adjustments_path=Path(adjustments) if adjustments else None,
            )
            from .sessions import record_run

            record_run(destination, name=name, source=source, where='local', stage=status.stage.value)
            if status.stage is HarnessStage.COMPLETED:
                return 2 if status.detail == "agent checks failed" else 0
            # Repair hides the specific code (the live gate ended generic), so key on the source shape.
            if any((source / name).exists() for name in (
                "compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml",
                "Dockerfile",
            )):
                print(
                    "this agent's Compose/Docker setup is not supported by the certified lane yet; "
                    "rerun with ALK_LEGACY_LANE=1",
                    file=sys.stderr,
                )
            return 1
        return await _auto_stages(args, source, name, destination, loaded_connection, job)
    finally:
        if trace_local:
            observability.end()


async def _auto_stages(
    args: argparse.Namespace,
    source: Path,
    name: str,
    destination: Path,
    loaded_connection: list[str],
    job: Any,
) -> int:
    """Run the stages within the caller's tracing lifetime."""
    reviewed = getattr(args, "reviewed", None)
    from fi.simulate.runtime.events import CanonicalEvent

    from .events import BufferedEventSink, EventOutbox
    from .job import SourceKind

    is_website_job = (
        getattr(getattr(job, "source", None), "kind", None) is SourceKind.WEBSITE
    )

    (destination / "job.json").write_text(
        job.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    # Beside the authoring output, so the platform reads the running total while the sandbox lives.
    spend.journal_to(destination / "cost.json")
    events = BufferedEventSink(EventOutbox(destination.parent, destination.name))
    event_sequence = 0
    global _AUTHORING_CLIENT
    capabilities_path = Path(
        str(getattr(args, "conversation_capabilities_path", "") or "")
    )
    if capabilities_path.is_file():
        from .hosted_conversation import (
            ConversationClient,
            load_conversation_capabilities,
        )

        _AUTHORING_CLIENT = ConversationClient(
            load_conversation_capabilities(capabilities_path)
        )

    def emit(event_type: str, stage: str, **payload: Any) -> None:
        nonlocal event_sequence
        observability.stage_event(event_type, stage, payload)
        events.write(
            CanonicalEvent.create(
                run_id=job.run_id,
                test_case_id="harness",
                event_type=event_type,
                source="fi.alk.harness",
                sequence=event_sequence,
                payload={"stage": stage, **payload},
            )
        )
        event_sequence += 1

    def emit_model_event(event: Event) -> None:
        detail = event.detail or {}
        safe_detail = {
            key: detail[key]
            for key in (
                "target",
                "label",
                "call_id",
                "is_error",
                "path",
                "outcome",
                "cost_usd",
            )
            if key in detail
        }
        # The job response carries these, so a URL's password or query is dropped first, in
        # one call, before the text is cut.
        text, safe_detail = _redact([event.text or None, safe_detail])
        emit(
            "harness.activity",
            str(detail.get("stage") or "authoring"),
            event_kind=event.kind,
            tool=event.tool or None,
            text=text[:2000] if text else None,
            detail=safe_detail,
        )

    global _AUTO_EVENT_SINK
    _AUTO_EVENT_SINK = emit_model_event

    now = time.time()
    from .visual_evidence import _strip_url_secrets

    session_kind = (
        "website" if is_website_job else getattr(args, "kind", "repo")
    )
    session_source = (
        _strip_url_secrets(job.source.website.url)
        if is_website_job and job.source.website is not None
        else str(source)
    )
    save_session(
        Session(
            id=destination.name,
            path=destination,
            agent=name,
            source=session_source,
            kind=session_kind,
            created=now,
            updated=now,
            stage="capturing_site" if is_website_job else "understand",
            title=name,
        )
    )

    print("automatic acceptance run")
    print(f"agent:  {name}")
    print(f"source: {session_source}")
    print(f"out:    {destination}")
    print("operator input: disabled\n")
    if loaded_connection:
        print(
            "connection: loaded missing variables from the submitted repository "
            f"({len(loaded_connection)} names; values hidden)\n"
        )

    base_guidance = tuple(
        dict.fromkeys(
            [
                *job.authoring_guidance(),
                *(getattr(args, "guidance", None) or []),
            ]
        )
    )
    authoring_only = reviewed is not None or bool(
        getattr(args, "authoring_only", False)
    )
    readiness = getattr(args, "runtime_readiness", None)
    scenario_count = getattr(args, "count", job.scenario_count)

    async def check_runtime_readiness(stage_args):
        from .browser_environment import remote_cua_surface
        from .contract import AgentContract
        from .job import SourceKind

        contract = AgentContract.model_validate_json(
            (destination / "contract.json").read_text(encoding="utf-8")
        )
        if (
            contract.modality == "voice"
            or job.source.kind in (SourceKind.PROVIDER, SourceKind.WEBSITE)
            or remote_cua_surface(job) is not None
        ):
            print("internal chat readiness: not applicable to this target", flush=True)
            return 0
        from .authoring_runtime_validation import RuntimeValidationError

        try:
            await readiness(job, source, destination)
        except RuntimeValidationError as exc:
            from .job import FailureCause
            from .runtime_repair import UNSUPPORTED_CHAT_INGRESS_CODE

            carried = getattr(exc, "failure", None)
            is_unsupported_ingress = exc.cause is FailureCause.CHAT_INGRESS_UNSUPPORTED
            emit(
                "harness.stage.failed",
                "runtime_readiness",
                status=EXIT_REFUSED if is_unsupported_ingress else 1,
                code=(
                    UNSUPPORTED_CHAT_INGRESS_CODE
                    if is_unsupported_ingress
                    else (
                        carried.code
                        if carried is not None
                        else f"generic_{exc.phase}_validation_failed"
                    )
                ),
                detail=carried.message if carried is not None else str(exc),
            )
            raise
        return 0

    stages: list[tuple[str, Any, argparse.Namespace]] = []
    if not is_website_job:
        stages.append(
            (
                "understand",
                _understand,
                argparse.Namespace(
                    name=name,
                    path=str(source),
                    kind=session_kind,
                    out=str(destination),
                    interactive=False,
                    model=getattr(args, "model", None),
                    guidance=list(base_guidance),
                    job=job,
                    provider_profile=getattr(args, "provider_profile", None),
                    input_modality=getattr(args, "input_modality", None),
                ),
            )
        )
    stages.extend(
        [
            (
                "environment",
                _build,
                argparse.Namespace(
                    name=name,
                    path="" if is_website_job else str(source),
                    out=str(destination),
                    interactive=False,
                    guidance=list(base_guidance),
                    # Hosted V2 authoring resolves and provisions the submitted runtime inside the
                    # sandbox guest.  The authoring worker still creates the same logical world and
                    # scenarios, but must not start customer Compose/Docker resources on the control
                    # plane worker merely to describe them.
                    skip_source_provision=authoring_only or is_website_job,
                    # A source-free provider or website build has no local agent source entrypoint.
                    external_runtime=(
                        (authoring_only and session_kind == "provider")
                        or is_website_job
                    ),
                    reviewed=reviewed,
                ),
            ),
            (
                "scenarios",
                _scenarios,
                argparse.Namespace(
                    name=name,
                    out=str(destination),
                    count=scenario_count,
                    interactive=False,
                    guidance=list(base_guidance),
                    job=job,
                    reviewed=reviewed,
                ),
            ),
        ]
    )
    if (
        readiness is not None
        and job.metadata.get("generic_harness_v1") is True
        and not is_website_job
    ):
        stages.insert(
            2,
            ("runtime_readiness", check_runtime_readiness, argparse.Namespace()),
        )
    if not authoring_only:
        stages.append(
            (
                "calls",
                _simulate,
                argparse.Namespace(
                    name=name,
                    out=str(destination),
                    only=None,
                    model=getattr(args, "run_model", None),
                ),
            )
        )
    from .provision import ProvisionError, stop

    cleanup_failed: ProvisionError | None = None
    resume_stage = getattr(args, "resume_stage", None)
    try:
        if is_website_job and resume_stage in (None, "start"):
            from .url_gym.blueprint import CaptureFailureError
            from .url_gym.pipeline import run_website_capture_pipeline

            raw_target_secrets = getattr(args, "target_secrets", None)
            secrets_path = Path(raw_target_secrets) if raw_target_secrets else None
            try:
                await run_website_capture_pipeline(
                    job,
                    destination,
                    emit=emit,
                    secrets_path=secrets_path,
                )
            except (CaptureFailureError, ReleaseError) as exc:
                from .outbound import redact_outbound_text

                safe_msg = redact_outbound_text(str(exc))
                print(f"\nautomatic run stopped: {safe_msg}", file=sys.stderr)
                return EXIT_REFUSED
            except (ValueError, RuntimeError) as exc:
                msg = str(exc)
                if msg.startswith(
                    (
                        "url_gym_mode_infeasible:",
                        "website_capture_requires_remote_browser:",
                        "website_auth_secret_",
                        "website_provider_secret_",
                        "undeclared_secret_alias:",
                    )
                ):
                    from .outbound import redact_outbound_text

                    safe_msg = redact_outbound_text(msg)
                    print(f"\nautomatic run stopped: {safe_msg}", file=sys.stderr)
                    return EXIT_REFUSED
                raise
            from .browser_environment import refuse_saved_contract

            refusal = refuse_saved_contract(
                destination, getattr(job, "metadata", None)
            )
            if refusal is not None:
                emit(
                    "harness.stage.failed",
                    "classifying_site",
                    status=EXIT_REFUSED,
                    code=refusal,
                )
                _report_failure_file(destination)
                return EXIT_REFUSED
        stage_index = _resume_index(stages, destination, resume_stage)
        adjustment_cursor = 0
        applying: dict[str, list[str]] = {label: [] for label, *_ in stages}
        scenario_adjustment_guidance: dict[str, str] = {}
        adjustments_path = (
            Path(args.adjustments_path)
            if getattr(args, "adjustments_path", None)
            else None
        )
        while stage_index < len(stages):
            label, operation, stage_args = stages[stage_index]
            print(f"\n=== {label} ===", flush=True)
            emit("harness.stage.started", label)
            stage_guidance = tuple(getattr(stage_args, "guidance", []))
            status = await operation(stage_args)
            # Hosted authoring is unattended, and a successful scenario-stage
            # process is not sufficient evidence that it honoured the requested
            # cardinality.  Models can checkpoint a valid partial suite (for
            # example 2/3); Bundle V2 must remain strict, so repair the producer
            # output here while the authoring context is still available.
            if label == "scenarios" and authoring_only and not status:
                from .contract import SYNTHETIC_MODALITIES
                from .design.materialization import materialized_suite_ready
                from .scenarios import writers_for

                repair_attempt = 0
                wanted = int(stage_args.count)
                saved_contract = load(destination)
                is_synthetic_scenarios = bool(
                    saved_contract is not None
                    and saved_contract.input_modality in SYNTHETIC_MODALITIES
                )
                written_count = len(load_written(destination))
                mat_ready, mat_problems = (
                    materialized_suite_ready(
                        destination,
                        modality=str(saved_contract.input_modality),
                        wanted=wanted,
                    )
                    if is_synthetic_scenarios and saved_contract is not None
                    else (True, [])
                )
                # One round per writer's worth of missing scenarios, capped.
                rounds = min(max(2, writers_for(max(wanted - written_count, 1))), 6)
                while (
                    written_count != wanted or (is_synthetic_scenarios and not mat_ready)
                ) and repair_attempt < rounds:
                    repair_attempt += 1
                    missing = wanted - written_count
                    if is_synthetic_scenarios and saved_contract is not None:
                        issues_note = (
                            " Unresolved materialization checks: "
                            + "; ".join(mat_problems[:6])
                            + "."
                            if mat_problems
                            else ""
                        )
                        if missing > 0:
                            repair_msg = (
                                f"The hosted `{saved_contract.input_modality}` run requires "
                                f"exactly {wanted} sealed materialized scenarios, but only "
                                f"{written_count} are currently saved.{issues_note} "
                                "Ensure `bind_media_input` and `configure_materialization` are "
                                f"recorded, then call `materialize_batch` (or `materialize_scenario`) "
                                f"to add {missing} distinct materialized scenario(s) with human "
                                "Title Case `name`, unique snake_case `scenario_key`, concise "
                                "`brief`, explicit `sub_goals`, valid `split` ('train'/'test'), "
                                "and `world_bindings`/`scenario_facts` if hybrid. Preserve all "
                                "existing valid scenarios and call `finalize_materialized_suite`."
                            )
                        elif missing < 0:
                            repair_msg = (
                                f"The hosted `{saved_contract.input_modality}` run requires "
                                f"exactly {wanted} scenarios, but {written_count} are currently "
                                f"saved.{issues_note} Call `drop_materialized_scenario` to remove "
                                f"exactly {-missing} excess scenario(s) (dropping duplicates while "
                                "preserving both train and test splits), then call "
                                "`finalize_materialized_suite`."
                            )
                        else:
                            repair_msg = (
                                f"The hosted `{saved_contract.input_modality}` suite has "
                                f"{written_count}/{wanted} scenarios, but materialization "
                                f"requirements failed.{issues_note} Re-materialize any invalid "
                                "scenario(s) via `configure_materialization` + `materialize_batch` "
                                "/ `materialize_scenario` and call `finalize_materialized_suite`."
                            )
                    else:
                        # Count alone is the wrong instruction: asked only for a number, the
                        # stage pads with happy paths that satisfy cardinality and measure nothing.
                        repair_msg = (
                            f"The hosted run requires exactly {wanted} scenarios, but "
                            f"only {written_count} are currently saved. "
                            + (
                                f"Add exactly {missing} distinct validated scenario(s) and "
                                "call save_scenarios. A writer only runs when you call it: "
                                "saying that writers have been dispatched, or standing by for "
                                "them, writes nothing and ends this stage where it stands. Put "
                                "the calls in the message and read every report before you "
                                "finish. Preserve all existing scenarios. Each "
                                "one must meet the same bar as the rest of the suite: a "
                                "different branch of the agent's behaviour from every "
                                "scenario already saved, several steps deep, and failing "
                                "when the agent does the wrong thing. Do not pad with "
                                "variations of a scenario that already exists, and do not "
                                "add a happy path that an existing scenario already covers."
                                if missing > 0
                                else f"Remove exactly {-missing} excess scenario(s), preserve "
                                "the strongest coverage, and call save_scenarios. Drop the "
                                "ones that duplicate a branch another scenario already "
                                "exercises, not the ones that are hardest to pass."
                            )
                        )
                    stage_args.guidance = [*stage_guidance, repair_msg]
                    emit(
                        "harness.stage.repairing",
                        label,
                        attempt=repair_attempt,
                        expected_scenarios=wanted,
                        written_scenarios=written_count,
                    )
                    status = await operation(stage_args)
                    if status:
                        break
                    written_count = len(load_written(destination))
                    mat_ready, mat_problems = (
                        materialized_suite_ready(
                            destination,
                            modality=str(saved_contract.input_modality),
                            wanted=wanted,
                        )
                        if is_synthetic_scenarios and saved_contract is not None
                        else (True, [])
                    )
                if not status and (
                    written_count != wanted or (is_synthetic_scenarios and not mat_ready)
                ):
                    emit(
                        "harness.stage.failed",
                        label,
                        status=1,
                        code=(
                            "scenario_count_mismatch"
                            if written_count != wanted
                            else "materialized_suite_incomplete"
                        ),
                        expected_scenarios=wanted,
                        written_scenarios=written_count,
                    )
                    print(
                        "\nautomatic run stopped: scenario generation saved "
                        f"{written_count}/{wanted} requested scenarios after "
                        f"{repair_attempt} repair attempts"
                        + (f" ({'; '.join(mat_problems[:4])})" if mat_problems else ""),
                        file=sys.stderr,
                    )
                    status = 1
            if (
                label == "scenarios"
                and authoring_only
                and not status
                and applying[label]
            ):
                from .contract import SYNTHETIC_MODALITIES

                adj_contract = load(destination)
                adj_is_synthetic = bool(
                    adj_contract is not None
                    and adj_contract.input_modality in SYNTHETIC_MODALITIES
                )
                missing = _missing_scenario_adjustments(
                    load_written(destination), applying[label]
                )
                repair_attempt = 0
                while missing and repair_attempt < 2:
                    repair_attempt += 1
                    save_instruction = (
                        "re-materialize affected scenarios with `materialize_batch` / "
                        "`materialize_scenario` and call `finalize_materialized_suite`."
                        if adj_is_synthetic
                        else "call save_scenarios again."
                    )
                    stage_args.guidance = [
                        *stage_guidance,
                        *[
                            scenario_adjustment_guidance[adjustment_id]
                            + "\nNo saved scenario currently carries this marker. Correct the "
                            f"suite, preserve unaffected scenarios, and {save_instruction}"
                            for adjustment_id in missing
                        ],
                    ]
                    emit(
                        "harness.stage.repairing",
                        label,
                        attempt=repair_attempt,
                        missing_adjustment_ids=missing,
                    )
                    status = await operation(stage_args)
                    if status:
                        break
                    missing = _missing_scenario_adjustments(
                        load_written(destination), applying[label]
                    )
                if not status and missing:
                    emit(
                        "harness.stage.failed",
                        label,
                        status=1,
                        code="scenario_adjustment_not_reflected",
                        missing_adjustment_ids=missing,
                    )
                    print(
                        "\nautomatic run stopped: saved scenarios did not reflect "
                        f"adjustments {', '.join(missing)}",
                        file=sys.stderr,
                    )
                    status = 1
            if label == "understand" and not status:
                # For local certified runs, provision the local browser/desktop surface capability
                # discovered by `understand` (and auto-alias non-.test simulated site hosts) when
                # the host has the required binaries, so users do not have to guess surface flags
                # before ALK inspects the repository.
                _auto_enable_local_certified_surfaces(destination, job)
                # The kind is known only now; refused before anything is installed for it.
                from .browser_environment import refuse_saved_contract

                refusal = refuse_saved_contract(
                    destination, getattr(job, "metadata", None)
                )
                if refusal is not None:
                    emit(
                        "harness.stage.failed", label, status=EXIT_REFUSED, code=refusal
                    )
                    _report_failure_file(destination)
                    return EXIT_REFUSED
                if (
                    job.source.kind is not SourceKind.PROVIDER
                    and (destination / "contract.json").is_file()
                ):
                    from .authoring_runtime_validation import (
                        check_unsupported_voice_transport,
                    )
                    from .contract import AgentContract
                    from .voice_transport import UNSUPPORTED_VOICE_TRANSPORT_CODE

                    try:
                        saved_contract = AgentContract.model_validate_json(
                            (destination / "contract.json").read_text(encoding="utf-8")
                        )
                    except (OSError, ValueError):
                        saved_contract = None
                    if saved_contract is not None:
                        voice_error = check_unsupported_voice_transport(
                            source, saved_contract, job
                        )
                        if voice_error is not None:
                            emit(
                                "harness.stage.failed",
                                label,
                                status=EXIT_REFUSED,
                                code=UNSUPPORTED_VOICE_TRANSPORT_CODE,
                                detail=str(voice_error),
                            )
                            raise voice_error
            if label == "scenarios" and not status and job.require_tool_workflow:
                from .contract import AgentContract, validate_tool_workflow

                try:
                    validate_tool_workflow(
                        AgentContract.model_validate_json(
                            (destination / "contract.json").read_text(encoding="utf-8")
                        )
                    )
                except (ValueError, OSError) as exc:
                    emit(
                        "harness.stage.failed",
                        "scenarios",
                        status=1,
                        code="required_tool_workflow_unavailable",
                    )
                    print(f"\nautomatic authoring stopped: {exc}", file=sys.stderr)
                    return 1

            # A completed call suite returns 2 when the submitted agent fails one or more checks.
            # That is a valid RL result. Earlier stages returning non-zero are harness failures.
            if status and label != "calls":
                emit("harness.stage.failed", label, status=status)
                print(f"\nautomatic run stopped: {label} failed", file=sys.stderr)
                return status
            if label == "calls" and status not in (0, 2):
                emit("harness.stage.failed", label, status=status)
                return status
            emit("harness.stage.completed", label, status=status)
            for adjustment_id in applying[label]:
                _write_adjustment_status(
                    adjustments_path,
                    adjustment_id,
                    "applied",
                    applied_stage=label,
                )
                emit(
                    "harness.adjustment.applied",
                    label,
                    adjustment_id=adjustment_id,
                )
            applying[label] = []
            if hasattr(stage_args, "guidance"):
                stage_args.guidance = list(base_guidance)

            incoming, adjustment_cursor = _new_adjustments(
                adjustments_path, adjustment_cursor
            )
            rewind_to: int | None = None
            for adjustment in incoming:
                target = str(adjustment.get("target_stage") or label)
                target_index = next(
                    (
                        index
                        for index, (stage_name, *_rest) in enumerate(stages)
                        if stage_name == target
                    ),
                    min(stage_index, 2),
                )
                target_args = stages[target_index][2]
                instruction = str(adjustment.get("instruction") or "")
                adjustment_id = str(adjustment.get("adjustment_id") or "")
                if target == "scenarios" and adjustment_id:
                    instruction = _scenario_adjustment_requirement(
                        adjustment_id, instruction
                    )
                    scenario_adjustment_guidance[adjustment_id] = instruction
                target_args.guidance = [
                    *getattr(target_args, "guidance", []),
                    instruction,
                ]
                delta = adjustment.get("scenario_delta")
                if target == "scenarios" and isinstance(delta, int) and delta > 0:
                    existing_count = len(load_written(destination))
                    target_args.count = max(target_args.count, existing_count) + delta
                if adjustment_id:
                    applying[target].append(adjustment_id)
                    _write_adjustment_status(
                        adjustments_path,
                        adjustment_id,
                        "applying",
                        applied_stage=target,
                    )
                    emit(
                        "harness.adjustment.applying",
                        target,
                        adjustment_id=adjustment_id,
                    )
                if target_index <= stage_index:
                    rewind_to = (
                        target_index
                        if rewind_to is None
                        else min(rewind_to, target_index)
                    )
            if rewind_to is not None:
                emit(
                    "harness.pipeline.rewound",
                    stages[rewind_to][0],
                    from_stage=label,
                )
                stage_index = rewind_to
            else:
                stage_index += 1
    finally:
        # The source environment exists only for this run. This boundary covers normal stage
        # failures and exceptions raised by world/scenario construction. Cleanup happens before
        # sealing so environment.json's terminal state is part of the immutable manifest.
        emit("harness.stage.started", "cleaning_up")
        try:
            await asyncio.to_thread(stop, destination)
        except ProvisionError as exc:
            cleanup_failed = exc
            emit(
                "harness.stage.failed",
                "cleaning_up",
                status=1,
                code="environment_cleanup_failed",
                detail=str(exc),
            )
            print(f"\nautomatic run cleanup failed: {exc}", file=sys.stderr)
        else:
            emit("harness.stage.completed", "cleaning_up", status=0)

    if cleanup_failed is not None:
        return 1

    if authoring_only:
        emit("harness.authoring.completed", "scenarios")
        print(f"\nautomatic authoring complete: {destination}")
        return 0

    from .sessions import record_run

    record_run(destination, name=name, source=source, where='local', stage='completed')
    from .artifacts import ArtifactIntegrityError, seal_artifacts

    emit("harness.stage.started", "uploading_artifacts")
    try:
        manifest = seal_artifacts(
            destination,
            run_id=job.run_id,
            max_bytes=job.artifacts.max_artifact_bytes,
            expected_scenarios=len(load_written(destination)) or job.scenario_count,
        )
    except ArtifactIntegrityError as exc:
        emit(
            "harness.stage.failed",
            "uploading_artifacts",
            status=1,
            code="artifact_integrity_failed",
            detail=str(exc),
        )
        print(
            f"\nautomatic run stopped: artifact integrity failed: {exc}",
            file=sys.stderr,
        )
        return 1
    emit(
        "harness.stage.completed",
        "uploading_artifacts",
        status=0,
        artifact_manifest_digest=manifest.digest,
        artifact_count=len(manifest.files),
        artifact_bytes=manifest.total_bytes,
    )
    emit("harness.run.completed", "completed")
    print(f"\nautomatic run complete: {destination}")
    return 0


async def _chat(args: argparse.Namespace) -> int:
    """One conversation for the whole thing: point at an agent and keep talking."""
    conversation = open_conversation(
        name=args.name or "",
        path=args.path or "",
        kind=args.kind,
        out=Path(args.out) if args.out else None,
        ask=permission_gate(_ask_operator),
    )
    print(f"model:       {chosen_model()}")
    print(credentials_hint())
    print("\nSay what you want. Enter on its own moves to the next stage; 'q' ends.\n")

    await conversation.start(on_event=_render_observable)
    while True:
        try:
            said = await _prompt(f"\nyou ({conversation.stage_name})  ")
        except (EOFError, KeyboardInterrupt):
            break
        if said in {"q", "quit", "exit"}:
            break
        if not said:
            entered = await conversation.advance(on_event=_render_observable)
            if entered is None:
                print(
                    "\n  [nothing to move on to yet; this stage has not produced its artifact]"
                )
            continue
        await conversation.say(said, on_event=_render_observable)
    await conversation.close()
    print(f"\nspent: ${conversation.spent_usd:.4f}")
    if conversation.out and (conversation.out / FAILURE_FILE).is_file():
        _report_failure_file(conversation.out)
        return EXIT_REFUSED
    return 0


def _mode_flags() -> argparse.ArgumentParser:
    """The flags every harness subcommand takes, so the notice's advice always parses."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--on", choices=("local", "platform"), default=None)
    parser.add_argument("--telemetry", choices=("auto", "on", "offline", "off"), default=None)
    parser.add_argument("--local-only", action="store_true")
    return parser


async def _sessions(args: argparse.Namespace) -> int:
    from .sessions import listed_runs

    for session in listed_runs(Path(args.out) if args.out else None):
        details = ' '.join(str(value) for value in (session.bundle_digest, session.job_id, session.url) if value)
        print(f'[{session.where}] {session.id} {session.agent} {session.stage} {details}'.rstrip())
    return 0


async def _inspect_image(args: argparse.Namespace) -> int:
    """Inspect a pinned container image, prepare a design workspace, or prove/seal an authored world."""
    try:
        using_local_fixtures = bool(
            args.sqlite or args.ddl or args.openapi or args.mcp_tools
        )
        if args.seal and using_local_fixtures:
            raise ContainerImageError(
                "fixture_seal_refused",
                "--seal requires real Docker container image inspection and cannot be used with local fixture flags (--sqlite/--ddl/--openapi/--mcp-tools)",
            )
        if args.seal or args.prepare_workspace:
            if not args.name:
                raise ContainerImageError(
                    "container_name_required",
                    "--name is required when --seal or --prepare-workspace is provided",
                )
            validate_release_name(args.name)
        if (args.prove or args.seal) and not args.world_dir:
            raise ContainerImageError(
                "authored_world_missing",
                "--world-dir pointing to a harness-authored world snapshot is required with --prove or --seal",
            )

        runner = None
        if using_local_fixtures:
            openapi_spec = (
                json.loads(Path(args.openapi).read_text(encoding="utf-8"))
                if args.openapi
                else None
            )
            mcp_tools = None
            if args.mcp_tools:
                raw_mcp = json.loads(Path(args.mcp_tools).read_text(encoding="utf-8"))
                mcp_tools = (
                    raw_mcp.get("tools", []) if isinstance(raw_mcp, dict) else raw_mcp
                )
            runner = LocalFixtureProbeRunner(
                sqlite_path=Path(args.sqlite) if args.sqlite else None,
                ddl_path=Path(args.ddl) if args.ddl else None,
                openapi_spec=openapi_spec,
                mcp_tools=mcp_tools,
            )

        inspection = await asyncio.to_thread(
            inspect_container_image,
            args.image,
            args.runtime,
            runner=runner,
            db_path=args.db_path,
            ddl_path=args.ddl_path,
            openapi_path=args.openapi_path,
            mcp_tools_path=args.mcp_tools_path,
            timeout_seconds=args.timeout_seconds,
            memory_mb=args.memory_mb,
            cpus=args.cpus,
            pids_limit=args.pids_limit,
        )
        payload: dict[str, Any] = {"inspection": inspection.model_dump(mode="json")}

        if args.prepare_workspace:
            prepared = await asyncio.to_thread(
                prepare_container_image_workspace,
                inspection,
                Path(args.prepare_workspace),
                name=args.name,
            )
            payload["workspace"] = str(prepared)

        suite_dir = Path(args.suite_dir) if args.suite_dir else None
        proof_passed: bool | None = None
        if args.seal:
            sealed = await asyncio.to_thread(
                seal_container_world,
                inspection,
                Path(args.world_dir),
                Path(args.seal),
                name=args.name,
                suite_dir=suite_dir,
            )
            payload["proof"] = sealed["proof"]
            payload["release"] = sealed
            proof_passed = bool(sealed["proof"].get("all_passed"))
        elif args.prove:
            proof = await asyncio.to_thread(
                prove_container_world,
                inspection,
                Path(args.world_dir),
                suite_dir=suite_dir,
            )
            payload["proof"] = proof.model_dump(mode="json")
            proof_passed = proof.all_passed
    except ContainerImageError as exc:
        err_payload: dict[str, Any] = {"error": exc.code, "detail": exc.detail}
        if exc.failed_stage is not None:
            err_payload["failed_stage"] = exc.failed_stage
        if exc.stages:
            err_payload["stages"] = [s.model_dump(mode="json") for s in exc.stages]
        print(json.dumps(err_payload), file=sys.stderr)
        return 1
    except ReleaseError as exc:
        print(json.dumps({"error": exc.code, "detail": exc.detail}), file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(
            json.dumps({"error": "image_probe_failed", "detail": str(exc)}),
            file=sys.stderr,
        )
        return 1

    print(json.dumps(payload, indent=2))
    if proof_passed is False:
        return 1
    return 0


async def _solvability(args: argparse.Namespace) -> int:
    from .solvability import run_solvability

    report = await run_solvability(
        authoring=Path(args.authoring),
        source=Path(args.source),
        k=args.k,
        per_category=args.per_category,
        model=args.model,
        budget_seconds=args.budget_seconds,
        job_path=args.job,
    )
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return 0


async def _gate(args: argparse.Namespace) -> int:
    from .launch_gate import LaunchGateMissingInputsError, audit_run

    try:
        report = audit_run(
            Path(args.run_dir),
            bundle_dir=Path(args.bundle) if args.bundle else None,
        )
    except (
        LaunchGateMissingInputsError,
        json.JSONDecodeError,
        ValueError,
        OSError,
    ) as exc:
        print(f"launch gate invalid or missing inputs: {exc}", file=sys.stderr, flush=True)
        return 2

    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="", flush=True)
    return 0 if report.get("passed") else 1




async def _ui(args: argparse.Namespace) -> int:
    try:
        from .ui.server import serve_async
    except ImportError as exc:
        print(
            f"harness-ui dependencies are not installed ({exc}). "
            "Install them with: pip install 'agent-learning-kit[harness-ui]'",
            file=sys.stderr,
        )
        return 1
    return await serve_async(host=args.host, port=args.port, sessions_dir=args.sessions_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-harness", description=__doc__)
    # Talking to it is the way in, so that is what happens when you just start it.
    sub = parser.add_subparsers(dest="stage", required=False)
    add = functools.partial(sub.add_parser, parents=[_mode_flags()])
    listing = sub.add_parser('sessions', aliases=['list'], help='list local and platform runs')
    listing.add_argument('action', nargs='?', choices=['list'])
    listing.add_argument('--out', help='session root (defaults to artifacts/sessions)')
    listing.set_defaults(run=_sessions)

    viewer = sub.add_parser("ui", aliases=["view"], help="open the local browser session viewer")
    viewer.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    viewer.add_argument("--port", type=int, default=8777, help="bind port (default: 8777)")
    viewer.add_argument("--sessions-dir", dest="sessions_dir", default=None, help="directory containing saved sessions")
    viewer.set_defaults(run=_ui)


    understand = add(
        "understand", help="read an agent and produce its contract"
    )
    understand.add_argument("--name", required=True, help="what to call this agent")
    understand.add_argument("--path", required=True, help="where the agent is")
    understand.add_argument(
        "--kind",
        default="repo",
        choices=tuple(k for k in supported() if k != "cua_endpoint"),
        help="how the agent is supplied",
    )
    understand.add_argument("--out", default=None, help="artifact directory")
    understand.add_argument(
        "--once",
        dest="interactive",
        action="store_false",
        help="run unattended instead of staying open for corrections",
    )
    understand.add_argument(
        "--input-modality",
        default=None,
        choices=(
            "auto",
            "text",
            "ocr_document",
            "speech_asr",
            "multimodal_vqa",
            "procedural_sim",
        ),
        help="agent input modality override ('auto' detects from source code)",
    )
    understand.add_argument("--model", default=None, help=argparse.SUPPRESS)
    understand.set_defaults(run=_understand, interactive=True)

    world = add("build", help="build the world from an agent's contract")
    world.add_argument("--name", required=True, help="which agent")
    world.add_argument("--out", default=None, help="artifact directory")
    world.add_argument(
        "--path",
        default=None,
        help="agent source path (normally recovered from the session automatically)",
    )
    world.add_argument(
        "--once",
        dest="interactive",
        action="store_false",
        help="run unattended instead of staying open for corrections",
    )
    world.set_defaults(run=_build, interactive=True)

    environment = add(
        "environment",
        help="start, inspect, reseal, or stop the runtime shipped by an agent",
    )
    environment.add_argument(
        "action", choices=("up", "status", "reset", "down", "reseal")
    )
    environment.add_argument(
        "--path", default="", help="agent repository for up (defaults to the session's recorded source)"
    )
    environment.add_argument(
        "--bundle",
        default="",
        help="sealed environment bundle to verify and restart (preferred for reruns)",
    )
    environment.add_argument("--out", required=True, help="session artifact directory")
    environment.set_defaults(run=_environment)

    scenarios = add(
        "scenarios", help="write the scenarios to test the agent with"
    )
    scenarios.add_argument("--name", required=True, help="which agent")
    scenarios.add_argument("--out", default=None, help="artifact directory")
    scenarios.add_argument(
        "--count",
        type=int,
        default=None,
        help="how many scenarios to write (defaults to however many already exist)",
    )
    scenarios.add_argument(
        "--once",
        dest="interactive",
        action="store_false",
        help="run unattended instead of staying open for corrections",
    )
    scenarios.add_argument(
        "--guidance",
        action="append",
        default=None,
        metavar="TEXT",
        help=(
            "a natural-language requirement the saved suite must satisfy; repeatable. "
            "Non-interactive extend/adjust runs pass these to steer the added scenarios "
            "while preserving existing validated work"
        ),
    )
    scenarios.add_argument("--job", type=Path, default=None, help=argparse.SUPPRESS)
    scenarios.set_defaults(run=_scenarios, interactive=True)

    solvability = add(
        "solvability",
        help="run post-seal pass@k reference-solver trials on sampled CUA scenarios",
    )
    solvability.add_argument(
        "--authoring",
        required=True,
        help="authoring directory containing generic-harness/certified-bundle",
    )
    solvability.add_argument(
        "--source", required=True, help="source repository directory"
    )
    solvability.add_argument(
        "--k",
        type=int,
        default=4,
        help="reference-solver attempts per sampled scenario",
    )
    solvability.add_argument(
        "--per-category",
        type=int,
        default=2,
        help="scenarios sampled per use-case category",
    )
    solvability.add_argument(
        "--model",
        default="vertex_ai/gemini-3.7-flash",
        help="vision model for the reference solver",
    )
    solvability.add_argument(
        "--budget-seconds",
        type=float,
        default=1800.0,
        help="wall-clock budget in seconds before stopping and marking unfinished scenarios ungraded",
    )
    solvability.add_argument("--job", type=Path, default=None, help=argparse.SUPPRESS)
    solvability.set_defaults(run=_solvability)

    live = add(
        "live", help="run the scenarios against the real agent, as a conversation"
    )
    live.add_argument("--name", required=True, help="which agent")
    live.add_argument("--out", default=None, help="artifact directory")
    live.add_argument(
        "--once",
        dest="interactive",
        action="store_false",
        help="run unattended instead of staying open",
    )
    live.set_defaults(run=_live, interactive=True)

    runs = add("run", help="run the scenarios and grade what happened")
    runs.add_argument("--name", required=True, help="which agent")
    runs.add_argument("--out", default=None, help="artifact directory")
    runs.add_argument(
        "--target",
        default="local",
        choices=target_kinds(),
        help="where the agent under test runs",
    )
    runs.add_argument(
        "--only", nargs="*", default=None, help="run only these scenarios, by name"
    )
    runs.add_argument("--model", default=None, help="model for the run")
    runs.add_argument(
        "--quiet",
        action="store_true",
        help="only the verdicts, without the conversations as they happen",
    )
    runs.set_defaults(run=_run)

    simulation = add(
        "simulate",
        help="run through the agent modality and shipped runtime inferred from its contract",
    )
    simulation.add_argument("--name", required=True, help="which agent")
    simulation.add_argument("--out", default=None, help="artifact directory")
    simulation.add_argument(
        "--only", nargs="*", default=None, help="run only these scenarios, by name"
    )
    simulation.add_argument("--model", default=None, help=argparse.SUPPRESS)
    simulation.set_defaults(run=_simulate)

    auto = add(
        "auto",
        help="from one agent source connection, build everything and run unattended",
    )
    auto.add_argument("--path", required=True, help="agent repository")
    auto.add_argument(
        "--name",
        default=None,
        help="agent name (defaults to the repository folder name)",
    )
    auto.add_argument(
        "--kind",
        default="repo",
        choices=tuple(k for k in supported() if k != "cua_endpoint"),
        help="how the agent is supplied",
    )
    auto.add_argument(
        "--out",
        default=None,
        help="fresh artifact directory (defaults to a unique session directory)",
    )
    auto.add_argument("--count", type=int, default=10, help="number of scenarios")
    auto.add_argument(
        "--certified",
        action="store_true",
        help="run the certified Bundle V2 local runtime and record all visual/CUA artifacts",
    )
    auto.add_argument(
        "--runtime-provider",
        default=None,
        help="runtime provider name for environment execution (default: ALK_RUNTIME_PROVIDER or 'local')",
    )
    auto.add_argument(
        "--parallelism",
        type=int,
        default=1,
        help="number of concurrent world instances for certified local runs",
    )
    auto.add_argument(
        "--secret-env",
        action="append",
        default=[],
        help="environment variable name to forward as a target provider secret (repeatable)",
    )
    auto.add_argument(
        "--egress-host",
        action="append",
        default=[],
        help="external host to allowlist for agent egress (repeatable)",
    )
    auto.add_argument(
        "--target-model",
        default=None,
        help="target model name for the submitted agent",
    )
    auto.add_argument(
        "--browser-local-world",
        action="store_true",
        help="explicitly enable a local browser sandbox world for certified runs",
    )
    auto.add_argument(
        "--desktop-environment",
        action="store_true",
        help="explicitly enable a local Xvfb desktop environment for certified runs",
    )
    auto.add_argument(
        "--input-modality",
        default=None,
        choices=(
            "auto",
            "text",
            "ocr_document",
            "speech_asr",
            "multimodal_vqa",
            "procedural_sim",
        ),
        help="agent input modality override ('auto' detects from source code)",
    )
    auto.add_argument("--model", default=None, help=argparse.SUPPRESS)
    auto.add_argument("--run-model", default=None, help=argparse.SUPPRESS)
    auto.add_argument("--keep-platform-secrets", action="store_true")
    auto.add_argument("--yes", action="store_true",
                      help="with --on platform, upload new secret names without asking")
    build_choice = auto.add_mutually_exclusive_group()
    build_choice.add_argument("--use-bundle", action="store_true")
    build_choice.add_argument("--fresh-build", action="store_true")
    auto.set_defaults(run=_auto)

    author = add(
        "author",
        help=(
            "understand an agent, create its logical environment, and write scenarios "
            "without executing them"
        ),
    )
    author.add_argument("--path", required=True, help="agent repository")
    author.add_argument(
        "--name",
        default=None,
        help="agent name (defaults to the repository folder name)",
    )
    author.add_argument(
        "--kind",
        default="repo",
        choices=tuple(k for k in supported() if k != "cua_endpoint"),
        help="how the agent is supplied",
    )
    author.add_argument(
        "--out", required=True, help="fresh authoring artifact directory"
    )
    author.add_argument("--count", type=int, default=10, help="number of scenarios")
    author.add_argument(
        "--input-modality",
        default=None,
        choices=(
            "auto",
            "text",
            "ocr_document",
            "speech_asr",
            "multimodal_vqa",
            "procedural_sim",
        ),
        help="agent input modality override ('auto' detects from source code)",
    )
    author.add_argument("--model", default=chosen_model(), help=argparse.SUPPRESS)
    author.set_defaults(run=_auto, authoring_only=True, run_model=None)

    chat = add(
        "chat",
        help="one conversation: understand, build the world, write the scenarios",
    )
    # Nothing is required. Which agent, where it lives and how many scenarios are all things
    # you say; naming one here is a shortcut back into work already in progress.
    chat.add_argument("--name", default=None, help=argparse.SUPPRESS)
    chat.add_argument("--path", default=None, help=argparse.SUPPRESS)
    chat.add_argument(
        "--kind",
        default="repo",
        choices=tuple(k for k in supported() if k != "cua_endpoint"),
        help=argparse.SUPPRESS,
    )
    chat.add_argument("--out", default=None, help=argparse.SUPPRESS)
    chat.set_defaults(run=_chat)

    inspect_image = add(
        "inspect-image",
        help="inspect a pinned container image, optionally prove reset+grading and seal a release",
    )
    inspect_image.add_argument(
        "--image",
        required=True,
        help="container image reference (<registry/repo>@sha256:<64 hex> or tagged ref pinned during inspect)",
    )
    inspect_image.add_argument(
        "--runtime",
        default="auto",
        choices=["auto", *(r.value for r in ContainerRuntime)],
        help="supported container world runtime (or 'auto' to detect automatically)",
    )
    inspect_image.add_argument(
        "--prepare-workspace",
        default=None,
        help="directory to initialize an ALK harness design workspace from the image's SourceModel",
    )
    inspect_image.add_argument(
        "--world-dir",
        default=None,
        help="harness-authored world snapshot or workspace directory (required with --prove or --seal)",
    )
    inspect_image.add_argument(
        "--suite-dir",
        default=None,
        help="optional authored suite directory containing sub_goals.json and scenarios/ (defaults to --world-dir)",
    )
    inspect_image.add_argument(
        "--prove",
        action="store_true",
        help="run the 4-check reset-and-grade proof against the harness-authored world snapshot",
    )
    inspect_image.add_argument(
        "--seal",
        default=None,
        help="directory to write a sealed futureagi.environment-release.v1 (requires Docker inspection)",
    )
    inspect_image.add_argument(
        "--name",
        default=None,
        help="environment release slug name (required with --seal or --prepare-workspace)",
    )
    inspect_image.add_argument(
        "--timeout-seconds",
        type=float,
        default=None,
        help="override host-derived container inspection timeout in seconds",
    )
    inspect_image.add_argument(
        "--memory-mb",
        type=int,
        default=None,
        help="override host-derived container memory limit in MiB",
    )
    inspect_image.add_argument(
        "--cpus",
        type=float,
        default=None,
        help="override host-derived container CPU limit",
    )
    inspect_image.add_argument(
        "--pids-limit",
        type=int,
        default=None,
        help="override host-derived container PIDs limit",
    )
    inspect_image.add_argument(
        "--db-path",
        default=None,
        help="explicit SQLite file path inside the container image",
    )
    inspect_image.add_argument(
        "--ddl-path",
        default=None,
        help="explicit SQL DDL/migration file or directory path inside the container image",
    )
    inspect_image.add_argument(
        "--openapi-path",
        default=None,
        help="explicit OpenAPI JSON file path inside the container image",
    )
    inspect_image.add_argument(
        "--mcp-tools-path",
        default=None,
        help="explicit MCP tools JSON file path inside the container image",
    )
    inspect_image.add_argument(
        "--sqlite",
        default=None,
        help="local SQLite database fixture path for offline inspection (cannot be combined with --seal)",
    )
    inspect_image.add_argument(
        "--ddl",
        default=None,
        help="local SQL DDL/migration file or directory fixture path for offline inspection (cannot be combined with --seal)",
    )
    inspect_image.add_argument(
        "--openapi",
        default=None,
        help="local OpenAPI JSON fixture path for offline inspection (cannot be combined with --seal)",
    )
    inspect_image.add_argument(
        "--mcp-tools",
        default=None,
        help="local MCP tools JSON fixture path for offline inspection (cannot be combined with --seal)",
    )
    inspect_image.set_defaults(run=_inspect_image)

    gate = add(
        "gate",
        help="audit a CUA run against certification and launch-gate invariants (T1-T10)",
    )
    gate.add_argument(
        "--run-dir",
        required=True,
        help="run directory containing outbound-spool/receipts or LocalCertifiedSink runs",
    )
    gate.add_argument(
        "--bundle",
        default=None,
        help="optional bundle directory containing cua-certification.json and scenarios",
    )
    gate.add_argument(
        "--out",
        default=None,
        help="optional path to write the alk.launch-gate.v1 JSON report",
    )
    gate.set_defaults(run=_gate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "run", None) is None:
        args = parser.parse_args([*(argv or []), "chat"])
    if args.run is _sessions:
        return asyncio.run(args.run(args))
    from fi.alk import _mode

    execution = getattr(args, "on", None)
    telemetry = getattr(args, "telemetry", None)
    submits = args.run is _auto and not getattr(args, "authoring_only", False)
    if getattr(args, "local_only", False):
        if execution == "platform" or telemetry not in (None, "off"):
            parser.error("--local-only conflicts with --on platform or --telemetry other than off")
        execution, telemetry = "local", "off"
    try:
        mode = _mode.resolve(execution=execution, telemetry=telemetry)
        if (mode.execution is _mode.Execution.PLATFORM and not submits
                and os.environ.get("ALK_HOSTED_EXECUTION", "").strip() != "1"):
            parser.error("`--on platform` is only supported by `harness auto`")
        if mode.execution is _mode.Execution.PLATFORM and submits:
            # Read repository policy before exporting flags: a .env kill switch also binds submits.
            _load_connection_env(Path(args.path).expanduser().resolve())
            mode = _mode.resolve(execution=execution, telemetry=telemetry)
        _mode.export(mode)
        _mode.require_keys(mode)
    except _mode.ModeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if mode.execution is _mode.Execution.PLATFORM and submits and mode.decided_by["telemetry"] == _mode.KILL_SWITCH:
        # Submitting uploads the agent and its secrets, so the kill switch cannot allow it.
        print(f"{_mode.KILL_SWITCH}=off is set, so nothing may be sent to Future AGI and --on platform cannot run; "
              f"unset it to submit", file=sys.stderr)
        return 2
    if message := _mode.notice(mode):
        print(message, file=sys.stderr)
    if mode.execution is _mode.Execution.PLATFORM and submits:
        from .submit import submit

        if mode.telemetry is _mode.Telemetry.OFF:
            print("a platform run is always recorded on the platform; --telemetry off only skips copying results back", file=sys.stderr)
        source = Path(args.path).expanduser().resolve()
        name = (args.name or source.name).strip()
        out = Path(args.out).expanduser().resolve() if args.out else artifact_dir(new_id(name))
        return asyncio.run(submit(source=source, out=out, name=name, count=args.count,
                                  interactive=sys.stdin.isatty(),
                                  keep_platform_secrets=args.keep_platform_secrets, yes=args.yes,
                                  use_bundle=args.use_bundle, fresh_build=args.fresh_build))
    return asyncio.run(args.run(args))


if __name__ == "__main__":
    raise SystemExit(main())
