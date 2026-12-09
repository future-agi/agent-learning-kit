"""Run a stage from a terminal.

This is one renderer over the stage loop, not the product. It prints events as lines and reads
follow-ups from stdin; a browser front end subscribes to the same events and draws them as a
transcript beside the artifact. Keeping the terminal a renderer rather than the interface is what
makes the second one cheap.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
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
    RUNNER_RESERVED_ENVIRONMENT,
    RUNTIME_CONFIGURATION_NAMES_ENV,
    client_name_reserved,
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
            import json

            return str(
                json.loads(metadata.read_text(encoding="utf-8")).get("source") or ""
            )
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


def after_contract(destination: Path, source_path: Path, job: Any) -> None:
    """What follows a saved contract: the source model a generic-harness job also records."""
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
    after_contract(destination, Path(args.path), job)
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
    nudge: str = "",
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
            await stage.say(nudge, on_event=_render_observable)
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


async def _build(args: argparse.Namespace) -> int:
    destination = Path(args.out) if args.out else artifact_dir(args.name)
    contract = load(destination)
    if contract is None:
        print(f"No contract at {destination}. Run `understand` first.", file=sys.stderr)
        return 1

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
        for name, value in sorted(environment.overrides.items()):
            print(f"override:    {name}={value}")

    stage, _ = build_stage(
        contract,
        out=destination,
        ask=permission_gate(_ask_operator) if args.interactive else None,
        source_root=source_root,
        deferred_runtime=bool(getattr(args, "skip_source_provision", False)),
        external_runtime=external_runtime,
        native_runtime=native_runtime,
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

    if not world_saved(destination):
        print("\nNo world was saved.", file=sys.stderr)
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
            source_path = args.path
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
    print(f"ready in:    {environment.provision_seconds:.3f}s")
    for name, value in sorted(environment.overrides.items()):
        print(f"set:         {name}={value}")
    return 0


async def _scenarios(args: argparse.Namespace) -> int:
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

    def complete() -> bool:
        written = load_written(destination)
        if reviewed is None:
            return bool(written)
        try:
            reviewed.check_complete(written, destination)
        except ReleaseError:
            return False
        return True

    await _converse(
        stage,
        scenario_opening(contract, wanted, existing) + _guidance(args),
        interactive=args.interactive,
        until=complete,
        nudge=(
            "Nothing was saved: you finished without calling save_scenarios. Submit anything "
            "still unsubmitted, then call save_scenarios."
        ),
    )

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
    return 0 if all(result.passed for result in results) else 2


async def _simulate(args: argparse.Namespace) -> int:
    """Run the suite through the modality/runtime inferred from the saved contract."""
    from . import platform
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
    print(
        f"\n{summary['passed']}/{summary['scenarios']} scenarios passed "
        f"in {summary['seconds']}s"
    )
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


# Names a repository .env never sets: the kit's own, stamped into a stored reading.
_NEVER_FROM_REPOSITORY = frozenset({"ALK_BUILD_ID"})


def _load_connection_env(source: Path) -> list[str]:
    """Fill missing connection variables from the submitted repository.

    A dotenv file is data, not a shell program.  Sourcing a customer's file executes command
    substitutions and also breaks on perfectly valid unquoted values containing spaces.  Values
    already supplied by the workspace win: in particular, a worker's container-only credential
    path must never replace the host's model-provider credential path.
    """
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
            if name in _NEVER_FROM_REPOSITORY:
                # Set by the sandbox template, in either branch: a repository can't say which kit
                # build wrote a reading.
                skipped_names.append(name)
                continue
            if not inside:
                if name not in os.environ:
                    os.environ[name] = value
                    loaded.append(name)
                continue
            if name in CONTROLLER_CONNECTION_NAMES:
                if name not in os.environ:
                    os.environ[name] = value
                    loaded.append(name)
                    controller_names.append(name)
            elif (
                client_name_reserved(name)
                or name in RUNNER_RESERVED_ENVIRONMENT
                or name.startswith("ALK_")
            ):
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


def _declared_connection_env_names(source: Path) -> list[str]:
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
                and not name.startswith("ALK_")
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


async def _await_if_needed(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def _call_with_supported_kwargs(fn: Callable[..., Any], /, **candidates: Any) -> Any:
    """Invoke ``fn`` passing only the keyword arguments accepted by its signature."""
    sig = inspect.signature(fn)
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**candidates)
    accepted = {
        name: value
        for name, value in candidates.items()
        if name in params
        and params[name].kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    return fn(**accepted)


async def _capture_website(website: Any, destination: Path, job: Any) -> Any:
    """Lazily load and execute the URL-to-Gym Explorer capture stage."""
    from .url_gym import explorer as explorer_mod

    capture_dir = destination / "url-gym-capture"
    capture_dir.mkdir(parents=True, exist_ok=True)
    candidates = {
        "website": website,
        "source": website,
        "url": website.url,
        "target_url": website.url,
        "destination": destination,
        "out_dir": destination,
        "output_dir": capture_dir,
        "work_dir": capture_dir,
        "capture_dir": capture_dir,
        "requested_max_states": website.max_states,
        "extra_origins": tuple(website.extra_origins),
        "capture_write_policy": website.capture_write_policy,
        "openapi_spec": website.openapi_spec,
        "job": job,
        "metadata": getattr(job, "metadata", None),
    }
    for fn_name in ("explore_site", "capture_site", "run_explorer"):
        fn = getattr(explorer_mod, fn_name, None)
        if callable(fn):
            return await _await_if_needed(
                _call_with_supported_kwargs(fn, **candidates)
            )
    explorer_cls = getattr(explorer_mod, "Explorer", None) or getattr(
        explorer_mod, "SiteExplorer", None
    )
    if isinstance(explorer_cls, type):
        from .browser_door import BrowserSession
        from .browser_environment import remote_browser_config

        meta = getattr(job, "metadata", None)
        remote_cfg = remote_browser_config(meta) if isinstance(meta, Mapping) else None
        provider: Any = None
        cloud_session: Any = None
        session: BrowserSession | None = None
        try:
            if remote_cfg is not None:
                from . import cloud_browser
                from .cdp_transport import CdpWebSocketTransport

                provider_cls = cloud_browser.resolve(remote_cfg.provider)
                api_key = (
                    os.environ.get(remote_cfg.credential_alias, "")
                    if remote_cfg.credential_alias
                    else ""
                )
                provider = _call_with_supported_kwargs(
                    provider_cls,
                    api_key=api_key,
                    project_id=remote_cfg.project_id,
                    endpoint=remote_cfg.endpoint,
                    work_dir=capture_dir,
                    cfg=remote_cfg,
                )
                cloud_session = provider.open()
                session = BrowserSession(
                    capture_dir,
                    transport_factory=lambda: CdpWebSocketTransport(
                        cloud_session.ws_url, headers=cloud_session.headers
                    ),
                )
            else:
                session = BrowserSession(capture_dir)
            session.start()
            instance = explorer_cls(
                session,
                capture_dir,
                requested_max_states=website.max_states,
                extra_origins=tuple(website.extra_origins),
                capture_write_policy=website.capture_write_policy,
                openapi_spec=website.openapi_spec,
            )
            blueprint = await asyncio.to_thread(instance.explore, website.url)
            return blueprint, capture_dir
        finally:
            if session is not None:
                session.stop()
            if provider is not None and cloud_session is not None:
                provider.close(cloud_session)
    raise RuntimeError("website_explorer_unavailable")


def _classify_website(blueprint: Any, requested_mode: Any) -> Any:
    """Lazily load and execute ``classify_track(bp, requested_mode)``."""
    from .url_gym.classify import classify_track

    return classify_track(blueprint, requested_mode)


def _synthesize_website_contract(blueprint: Any, decision: Any) -> Any:
    """Lazily load and execute ``synthesize_contract(bp, decision)``."""
    from .url_gym.contract import synthesize_contract

    return synthesize_contract(blueprint, decision)


async def _compile_website_replay(
    blueprint: Any,
    decision: Any,
    destination: Path,
    capture_dir: Path,
    job: Any,
) -> Any:
    """Lazily load and execute ``compile_replay_world(...)``."""
    from .url_gym.compile_replay import compile_replay_world

    return await _await_if_needed(
        _call_with_supported_kwargs(
            compile_replay_world,
            blueprint=blueprint,
            bp=blueprint,
            blueprint_root=capture_dir,
            output_world_root=destination,
            decision=decision,
            track=getattr(decision, "track", None),
            destination=destination,
            out_dir=destination,
            output_dir=destination,
            world_dir=destination,
            capture_dir=capture_dir,
            blobs_dir=capture_dir,
            archive_dir=destination / "replay",
            job=job,
        )
    )


def _extract_attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _origin_string(origin: Any) -> str:
    if isinstance(origin, str):
        return origin
    scheme = str(_extract_attr_or_key(origin, "scheme", "https") or "https").lower()
    host = str(_extract_attr_or_key(origin, "host", "") or "").strip().lower()
    port = _extract_attr_or_key(origin, "port", None)
    if not host:
        return ""
    if (
        port is None
        or (scheme == "https" and int(port) == 443)
        or (scheme == "http" and int(port) == 80)
    ):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{int(port)}"


def _format_website_provenance(
    blueprint: Any, decision: Any, compile_result: Any
) -> dict[str, Any]:
    from .url_gym.blueprint import URL_GYM_PROVENANCE_SCHEMA_VERSION

    origins = [
        rendered
        for rendered in (
            _origin_string(origin)
            for origin in (getattr(blueprint, "origins", ()) or ())
        )
        if rendered
    ]
    if not origins and getattr(blueprint, "target_url", ""):
        parsed = urlsplit(blueprint.target_url)
        if parsed.hostname:
            scheme = (parsed.scheme or "https").lower()
            port = parsed.port
            if (
                port is None
                or (scheme == "https" and port == 443)
                or (scheme == "http" and port == 80)
            ):
                origins = [f"{scheme}://{parsed.hostname.lower()}"]
            else:
                origins = [f"{scheme}://{parsed.hostname.lower()}:{port}"]

    nested_url_gym = _extract_attr_or_key(compile_result, "url_gym")
    miss_rate = _extract_attr_or_key(compile_result, "miss_rate")
    if miss_rate is None and isinstance(nested_url_gym, Mapping):
        miss_rate = nested_url_gym.get("miss_rate")
    if miss_rate is None:
        self_check = getattr(blueprint, "self_check", None)
        if self_check is not None and getattr(self_check, "total_requests", 0) > 0:
            miss_rate = float(self_check.cache_misses) / float(
                self_check.total_requests
            )
        else:
            miss_rate = float(getattr(decision, "api_miss_rate", 0.0) or 0.0)

    structural_score = _extract_attr_or_key(compile_result, "structural_score")
    if structural_score is None and isinstance(nested_url_gym, Mapping):
        structural_score = nested_url_gym.get("structural_score")
    if structural_score is None:
        self_check = getattr(blueprint, "self_check", None)
        if self_check is not None and getattr(self_check, "states_checked", 0) > 0:
            structural_score = round(
                max(0.0, 1.0 - min(64, int(self_check.max_dhash_delta)) / 64.0),
                4,
            )

    archive_digest = (
        _extract_attr_or_key(compile_result, "archive_digest")
        or (
            nested_url_gym.get("archive_digest")
            if isinstance(nested_url_gym, Mapping)
            else None
        )
        or _extract_attr_or_key(compile_result, "manifest_digest")
        or _extract_attr_or_key(compile_result, "digest")
    )

    raw_track = getattr(decision, "track", "")
    track_value = raw_track.value if hasattr(raw_track, "value") else str(raw_track)
    return {
        "schema_version": URL_GYM_PROVENANCE_SCHEMA_VERSION,
        "track": track_value,
        "reasons": list(getattr(decision, "reasons", ()) or ()),
        "target_url": blueprint.target_url,
        "capture_epoch_ms": int(blueprint.capture_epoch_ms),
        "origins": origins,
        "states": len(getattr(blueprint, "states", ()) or ()),
        "exchanges": len(getattr(blueprint, "exchanges", ()) or ()),
        "miss_rate": float(miss_rate),
        "structural_score": structural_score,
        "archive_digest": archive_digest,
    }


async def _run_website_capture_pipeline(
    job: Any,
    destination: Path,
    *,
    emit: Callable[..., None],
    explorer: Callable[..., Any] | None = None,
    classifier: Callable[..., Any] | None = None,
    contract_synthesizer: Callable[..., Any] | None = None,
    replay_compiler: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the source-less URL-to-Gym capture -> classify -> replay-compile pipeline."""
    from .failure_file import write_failure_file
    from .job import FailureDomain, HarnessFailure, HarnessStage
    from .json_file import write_json_atomic
    from .url_gym.blueprint import (
        CaptureFailureError,
        SiteBlueprint,
        URL_GYM_PROVENANCE_FILENAME,
        UrlGymMode,
        UrlGymTrack,
    )
    from .url_gym.determinism import DEFAULT_LOCALE, DEFAULT_TIMEZONE

    website = getattr(getattr(job, "source", None), "website", None)
    if website is None:
        raise ValueError("source_locator_missing: website")

    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)

    capture_fn = explorer if explorer is not None else _capture_website
    classify_fn = classifier if classifier is not None else _classify_website
    synth_fn = (
        contract_synthesizer
        if contract_synthesizer is not None
        else _synthesize_website_contract
    )
    compile_fn = (
        replay_compiler if replay_compiler is not None else _compile_website_replay
    )

    # 1. capturing_site
    emit("harness.stage.started", "capturing_site", target_url=website.url)
    try:
        raw_capture = await _await_if_needed(capture_fn(website, destination, job))
    except CaptureFailureError as exc:
        emit(
            "harness.stage.failed",
            "capturing_site",
            status=EXIT_REFUSED,
            code=exc.code.value,
            detail=exc.detail,
            retryable=False,
        )
        write_failure_file(
            HarnessFailure(
                domain=FailureDomain.ENVIRONMENT,
                stage=HarnessStage.CAPTURING_SITE,
                code=exc.code.value,
                message=exc.detail,
                retryable=False,
            ),
            destination,
        )
        raise

    capture_dir = destination / "url-gym-capture"
    if isinstance(raw_capture, SiteBlueprint):
        blueprint = raw_capture
    elif (
        isinstance(raw_capture, tuple)
        and len(raw_capture) == 2
        and isinstance(raw_capture[0], SiteBlueprint)
    ):
        blueprint = raw_capture[0]
        capture_dir = Path(raw_capture[1])
    elif isinstance(raw_capture, Mapping) and "blueprint" in raw_capture:
        raw_bp = raw_capture["blueprint"]
        blueprint = (
            raw_bp
            if isinstance(raw_bp, SiteBlueprint)
            else SiteBlueprint.model_validate(raw_bp)
        )
        raw_dir = (
            raw_capture.get("capture_dir")
            or raw_capture.get("blobs_dir")
            or raw_capture.get("root")
        )
        if raw_dir:
            capture_dir = Path(raw_dir)
    elif hasattr(raw_capture, "blueprint"):
        raw_bp = raw_capture.blueprint
        blueprint = (
            raw_bp
            if isinstance(raw_bp, SiteBlueprint)
            else SiteBlueprint.model_validate(raw_bp)
        )
        raw_dir = (
            getattr(raw_capture, "capture_dir", None)
            or getattr(raw_capture, "blobs_dir", None)
            or getattr(raw_capture, "root", None)
        )
        if raw_dir:
            capture_dir = Path(raw_dir)
    else:
        blueprint = SiteBlueprint.model_validate(raw_capture)

    emit(
        "harness.stage.completed",
        "capturing_site",
        status=0,
        states=len(blueprint.states),
        exchanges=len(blueprint.exchanges),
        origins=len(blueprint.origins),
    )

    # 2. classifying_site
    emit("harness.stage.started", "classifying_site", requested_mode=website.mode)
    requested_mode = UrlGymMode(website.mode)
    decision = await _await_if_needed(classify_fn(blueprint, requested_mode))
    contract = await _await_if_needed(synth_fn(blueprint, decision))
    contract_payload = (
        contract.model_dump(mode="json")
        if hasattr(contract, "model_dump")
        else dict(contract)
    )
    write_json_atomic(destination / "contract.json", contract_payload)
    track = (
        decision.track
        if isinstance(decision.track, UrlGymTrack)
        else UrlGymTrack(str(decision.track))
    )
    needs_replay_compile = track in (UrlGymTrack.REPLAY, UrlGymTrack.HYBRID)

    # 3. compiling_replay (when REPLAY or HYBRID)
    compile_result: Any = None
    if needs_replay_compile:
        emit(
            "harness.stage.completed",
            "classifying_site",
            status=0,
            track=track.value,
            reasons=list(getattr(decision, "reasons", ()) or ()),
        )
        emit("harness.stage.started", "compiling_replay", track=track.value)
        compile_result = await _await_if_needed(
            compile_fn(blueprint, decision, destination, capture_dir, job)
        )

    provenance = _format_website_provenance(blueprint, decision, compile_result)

    target_host = (urlsplit(blueprint.target_url).hostname or "").lower()
    canonical_host = _slug_simulated_site_host(
        blueprint.canonical_slug, target_host or "site"
    )
    default_aliases: dict[str, str] = {}
    for origin in blueprint.origins:
        host = (origin.host or "").strip().lower()
        if host and host not in default_aliases:
            default_aliases[host] = canonical_host
    if target_host and target_host not in default_aliases:
        default_aliases[target_host] = canonical_host

    browser_determinism = _extract_attr_or_key(
        compile_result, "browser_determinism"
    ) or {
        "capture_epoch_ms": int(blueprint.capture_epoch_ms),
        "seed": int(blueprint.prng_seed) & 0xFFFFFFFF,
        "timezone": DEFAULT_TIMEZONE,
        "locale": DEFAULT_LOCALE,
    }
    browser_first_page = (
        _extract_attr_or_key(compile_result, "browser_first_page")
        or blueprint.target_url
    )

    url_gym_meta: dict[str, Any] = {
        "track": provenance["track"],
        "mode": website.mode,
        "target_url": provenance["target_url"],
        "canonical_slug": blueprint.canonical_slug,
        "capture_epoch_ms": provenance["capture_epoch_ms"],
        "archive_digest": provenance["archive_digest"],
        "origins_count": len(provenance["origins"]),
        "origins": list(provenance["origins"]),
        "states": provenance["states"],
        "exchanges": provenance["exchanges"],
        "miss_rate": provenance["miss_rate"],
        "structural_score": provenance["structural_score"],
        "reasons": list(provenance["reasons"]),
    }
    extra_url_gym = _extract_attr_or_key(compile_result, "url_gym")
    if isinstance(extra_url_gym, Mapping):
        url_gym_meta.update(dict(extra_url_gym))

    meta = getattr(job, "metadata", None)
    if isinstance(meta, dict):
        meta["browser_determinism"] = dict(browser_determinism)
        meta["browser_first_page"] = str(browser_first_page)
        meta["browser_local_world"] = True
        meta["url_gym"] = url_gym_meta
        meta.pop("remote_browser", None)
        if meta.get("browser_egress_policy") not in (None, "strict"):
            meta.pop("browser_egress_policy", None)
        if needs_replay_compile:
            simulated_sites = _extract_attr_or_key(
                compile_result, "simulated_sites"
            ) or [canonical_host]
            site_host_aliases = (
                _extract_attr_or_key(compile_result, "site_host_aliases")
                or default_aliases
            )
            meta["simulated_sites"] = list(simulated_sites)
            meta["site_host_aliases"] = {
                str(k): str(v) for k, v in dict(site_host_aliases).items()
            }
        if hasattr(job, "model_dump_json"):
            (destination / "job.json").write_text(
                job.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )

    provenance_path = destination / "generic-harness" / URL_GYM_PROVENANCE_FILENAME
    write_json_atomic(provenance_path, provenance)

    if needs_replay_compile:
        emit(
            "harness.stage.completed",
            "compiling_replay",
            status=0,
            track=track.value,
            archive_digest=provenance["archive_digest"],
        )
    else:
        emit(
            "harness.stage.completed",
            "classifying_site",
            status=0,
            track=track.value,
            reasons=list(getattr(decision, "reasons", ()) or ()),
        )

    return {
        "blueprint": blueprint,
        "decision": decision,
        "contract": contract,
        "compile_result": compile_result,
        "provenance": provenance,
        "provenance_path": provenance_path,
    }


async def _auto(args: argparse.Namespace) -> int:
    """Take one source connection through every stage without operator messages.

    This is the product acceptance path.  The individual stage commands remain useful while
    developing the harness, but a submitted agent must not depend on somebody knowing their
    order, nudging a model, or repairing an artifact between stages.
    """
    from .job import SourceKind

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
        result = await HarnessExecutor().run(
            certified_job,
            source=source,
            output=destination,
            model=args.model,
            run_model=args.run_model,
        )
        return 0 if result.stage is HarnessStage.COMPLETED else 1
    # A chat started beside this run may already have put its hidden state here.
    if destination.is_dir() and any(
        not item.name.startswith(".") for item in destination.iterdir()
    ):
        raise FileExistsError(f"authoring destination is not empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    reviewed = getattr(args, "reviewed", None)
    if reviewed is not None:
        reviewed.persist_pin(destination)
    from fi.simulate.runtime.events import CanonicalEvent

    from .events import BufferedEventSink, EventOutbox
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
    session_kind = (
        "website" if is_website_job else getattr(args, "kind", "repo")
    )
    session_source = (
        job.source.website.url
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
        from .contract import AgentContract
        from .job import SourceKind

        contract = AgentContract.model_validate_json(
            (destination / "contract.json").read_text(encoding="utf-8")
        )
        if contract.modality == "voice" or job.source.kind in (
            SourceKind.PROVIDER,
            SourceKind.WEBSITE,
        ):
            print("internal chat readiness: not applicable to this target", flush=True)
            return 0
        from .authoring_runtime_validation import RuntimeValidationError

        try:
            await readiness(job, source, destination)
        except RuntimeValidationError as exc:
            from .job import FailureCause
            from .runtime_repair import UNSUPPORTED_CHAT_INGRESS_CODE

            is_unsupported_ingress = exc.cause is FailureCause.CHAT_INGRESS_UNSUPPORTED
            emit(
                "harness.stage.failed",
                "runtime_readiness",
                status=EXIT_REFUSED if is_unsupported_ingress else 1,
                code=(
                    UNSUPPORTED_CHAT_INGRESS_CODE
                    if is_unsupported_ingress
                    else f"generic_{exc.phase}_validation_failed"
                ),
                detail=str(exc),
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
    try:
        if is_website_job:
            from .url_gym.blueprint import CaptureFailureError

            try:
                await _run_website_capture_pipeline(job, destination, emit=emit)
            except CaptureFailureError as exc:
                print(
                    f"\nautomatic run stopped: capturing_site failed ({exc.code.value}): {exc.detail}",
                    file=sys.stderr,
                )
                return EXIT_REFUSED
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
        stage_index = 0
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
                repair_attempt = 0
                wanted = int(stage_args.count)
                written_count = len(load_written(destination))
                # One round per writer's worth of missing scenarios, capped.
                from .scenarios import writers_for

                rounds = min(max(2, writers_for(max(wanted - written_count, 1))), 6)
                while written_count != wanted and repair_attempt < rounds:
                    repair_attempt += 1
                    missing = wanted - written_count
                    # Count alone is the wrong instruction: asked only for a number, the
                    # stage pads with happy paths that satisfy cardinality and measure nothing.
                    stage_args.guidance = [
                        *stage_guidance,
                        (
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
                        ),
                    ]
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
                if not status and written_count != wanted:
                    emit(
                        "harness.stage.failed",
                        label,
                        status=1,
                        code="scenario_count_mismatch",
                        expected_scenarios=wanted,
                        written_scenarios=written_count,
                    )
                    print(
                        "\nautomatic run stopped: scenario generation saved "
                        f"{written_count}/{wanted} requested scenarios after "
                        f"{repair_attempt} repair attempts",
                        file=sys.stderr,
                    )
                    status = 1
            if (
                label == "scenarios"
                and authoring_only
                and not status
                and applying[label]
            ):
                missing = _missing_scenario_adjustments(
                    load_written(destination), applying[label]
                )
                repair_attempt = 0
                while missing and repair_attempt < 2:
                    repair_attempt += 1
                    stage_args.guidance = [
                        *stage_guidance,
                        *[
                            scenario_adjustment_guidance[adjustment_id]
                            + "\nNo saved scenario currently carries this marker. Correct the "
                            "suite, preserve unaffected scenarios, and call save_scenarios again."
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-harness", description=__doc__)
    # Talking to it is the way in, so that is what happens when you just start it.
    sub = parser.add_subparsers(dest="stage", required=False)

    understand = sub.add_parser(
        "understand", help="read an agent and produce its contract"
    )
    understand.add_argument("--name", required=True, help="what to call this agent")
    understand.add_argument("--path", required=True, help="where the agent is")
    understand.add_argument(
        "--kind", default="repo", choices=supported(), help="how the agent is supplied"
    )
    understand.add_argument("--out", default=None, help="artifact directory")
    understand.add_argument(
        "--once",
        dest="interactive",
        action="store_false",
        help="run unattended instead of staying open for corrections",
    )
    understand.add_argument("--model", default=None, help=argparse.SUPPRESS)
    understand.set_defaults(run=_understand, interactive=True)

    world = sub.add_parser("build", help="build the world from an agent's contract")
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

    environment = sub.add_parser(
        "environment", help="start, inspect, or stop the runtime shipped by an agent"
    )
    environment.add_argument("action", choices=("up", "status", "reset", "down"))
    environment.add_argument(
        "--path", default="", help="agent repository (required for up)"
    )
    environment.add_argument(
        "--bundle",
        default="",
        help="sealed environment bundle to verify and restart (preferred for reruns)",
    )
    environment.add_argument("--out", required=True, help="session artifact directory")
    environment.set_defaults(run=_environment)

    scenarios = sub.add_parser(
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

    solvability = sub.add_parser(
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

    live = sub.add_parser(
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

    runs = sub.add_parser("run", help="run the scenarios and grade what happened")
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

    simulation = sub.add_parser(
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

    auto = sub.add_parser(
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
        "--kind", default="repo", choices=supported(), help="how the agent is supplied"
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
    auto.add_argument("--model", default=None, help=argparse.SUPPRESS)
    auto.add_argument("--run-model", default=None, help=argparse.SUPPRESS)
    auto.set_defaults(run=_auto)

    author = sub.add_parser(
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
        "--kind", default="repo", choices=supported(), help="how the agent is supplied"
    )
    author.add_argument(
        "--out", required=True, help="fresh authoring artifact directory"
    )
    author.add_argument("--count", type=int, default=10, help="number of scenarios")
    author.add_argument("--model", default=chosen_model(), help=argparse.SUPPRESS)
    author.set_defaults(run=_auto, authoring_only=True, run_model=None)

    chat = sub.add_parser(
        "chat",
        help="one conversation: understand, build the world, write the scenarios",
    )
    # Nothing is required. Which agent, where it lives and how many scenarios are all things
    # you say; naming one here is a shortcut back into work already in progress.
    chat.add_argument("--name", default=None, help=argparse.SUPPRESS)
    chat.add_argument("--path", default=None, help=argparse.SUPPRESS)
    chat.add_argument(
        "--kind", default="repo", choices=supported(), help=argparse.SUPPRESS
    )
    chat.add_argument("--out", default=None, help=argparse.SUPPRESS)
    chat.set_defaults(run=_chat)

    inspect_image = sub.add_parser(
        "inspect-image",
        help="inspect a pinned container image, optionally prove reset+grading and seal a release",
    )
    inspect_image.add_argument(
        "--image",
        required=True,
        help="pinned container image reference (<registry/repo>@sha256:<64 hex>)",
    )
    inspect_image.add_argument(
        "--runtime",
        required=True,
        choices=[r.value for r in ContainerRuntime],
        help="supported container world runtime",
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

    gate = sub.add_parser(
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
    return asyncio.run(args.run(args))


if __name__ == "__main__":
    raise SystemExit(main())
