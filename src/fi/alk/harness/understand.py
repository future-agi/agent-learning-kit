"""Stage one: read an agent and produce its contract.

The stage is the same whatever the agent is. What changes between a repository, a provider
connection and a pasted definition is where the truth lives, and that comes from the source.

It stays open after the first answer, because a contract is usually right on the second look and
not the first. Correcting it is the next thing said, not a re-run.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Literal

from .backends import DELEGATE_TOOL, WorkerSpec, tool_server
from .config import artifact_dir, load_skill, read_only_session
from .contract import AgentContract
from .session import Stage
from .sources import AgentSource, RemoteCuaSource
from .tools import CONTRACT_SERVER, contract_tools

SKILL = "understand-agent"
READER = "agent_reader"
_READER_INSTRUCTIONS = (
    "You trace an agent's tools through its source and report what is true, each fact with its "
    "file and line. For every tool you are given, follow its implementation through everything it "
    "calls, down to where its effect lands: helpers and the state they keep, services and their "
    "handlers, stores and their starting data, files, pages or devices it acts on, and environment "
    "defaults. Report, per tool: each argument with "
    "its type, the exact form the code accepts (a prefix, an id shape) and the values it accepts "
    "only where the code rejects others; an argument whose value must come from an earlier tool's "
    "output, naming that tool; what must have happened earlier in the call, and which tool does it; "
    "each refusal that depends on an argument's value, and what it waits for; refusals returned as "
    "ordinary values rather than errors; what it reads, creates or changes, and what earlier state "
    "it clears; anything it waits on that cannot happen during the call; and anything that differs "
    "under a test or harness mode. Report only what you read; write `not found` rather than guess. "
    "When asked to check a draft, list every place it disagrees with the source. You never write "
    "the contract."
)
PROVIDER_IMPORT_PROFILE_PATH_ENV = "ALK_PROVIDER_IMPORT_PROFILE_PATH"
READING_CALL_LIMIT_ENV = "ALK_READING_MAX_MODEL_CALLS"
HOSTED_READING_CALL_LIMIT_ENV = "ALK_HOSTED_READING_MAX_MODEL_CALLS"
# Said once when a model ends its turn without saving; every unattended reading uses these words.
SUBMIT_REMINDER = (
    "Nothing was saved: you finished without calling submit_contract. Call it now "
    "with the contract you worked out."
)


def _named_provider_profile() -> dict[str, Any] | None:
    """The sanitized external-provider definition the control process named, if it named one.
    One named but unreadable is still in force, as an empty definition: the build said the
    agent has one, so repository lines are not its prompt either way."""
    configured = os.environ.get(PROVIDER_IMPORT_PROFILE_PATH_ENV, "").strip()
    if not configured:
        return None
    try:
        profile = json.loads(Path(configured).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return profile if isinstance(profile, dict) else {}


def provider_prompt() -> str:
    """The prompt of the connected agent the build named (a Vapi, Retell, LiveKit or phone agent), or ""."""
    return str((_named_provider_profile() or {}).get("system_prompt") or "")


def profile_in_force(source: AgentSource) -> dict[str, Any] | None:
    """The provider definition this reading is shown, if any: a source-free provider's own, or
    the one the build named beside a repository."""
    if source.kind == "provider":
        return dict(getattr(source, "profile", None) or {})
    return _named_provider_profile()


def _provider_import_briefing() -> str:
    """Load the sanitized external-provider definition prepared by the control process."""
    from .provider_import import without_prompt_check

    profile = _named_provider_profile()
    if not profile:
        return ""
    return (
        "\n\n## Imported provider target (authoritative, read-only)\n\n"
        "The submitted repository implements this target's environment-facing webhooks. "
        "The externally hosted assistant definition below is equally authoritative for its "
        "conversation, prompt, model, voice, and tool schemas. Reconcile both sources. Do not "
        "invent behavior or tool inputs that conflict with the provider definition.\n\n"
        f"```json\n{json.dumps(without_prompt_check(profile), indent=2, sort_keys=True)}\n```"
    )


def _eval_catalogue_briefing(available_evals: list[dict[str, Any]] | None) -> str:
    """The eval catalogue grouped by modality, since the contract has not claimed one yet."""
    grouped: dict[str, list[str]] = {}
    for one in available_evals or []:
        if not isinstance(one, dict):
            continue
        name = str(one.get("name") or "").strip()
        if not name:
            continue
        keys = ", ".join(str(key) for key in one.get("required_keys") or [])
        grouped.setdefault(
            str(one.get("modality") or "any").strip().lower(), []
        ).append(
            "- {name}: {description}{keys}".format(
                name=name,
                description=str(one.get("description") or "").strip()[:240],
                keys=f" [needs: {keys}]" if keys else "",
            )
        )
    if not grouped:
        return ""
    sections = [
        f"### Applies to {kind}\n\n" + "\n".join(sorted(lines))
        for kind, lines in sorted(grouped.items())
    ]
    return (
        "\n\n## Evals this platform can run on the finished calls\n\n"
        "Record the ones this agent should be judged by in `chosen_evals`, by exact name. Each one "
        "runs as a judge on every call of every scenario, so choose the few that tell you "
        "something the scenarios' own deterministic checks cannot, and choose none rather than "
        "padding.\n\n"
        "Choose only from the section matching the `modality` you are about to record. The "
        "platform refuses an eval belonging to another modality, so an eval for spoken calls "
        "recorded against a chat agent costs the whole submission.\n\n"
        "Two ways to choose wrongly, both common. An eval whose subject only exists in speech, "
        "dead air, voicemail detection, voicemail handling, is meaningless for a chat agent and "
        "worth having for a voice one. An eval named for a domain, misselling, advice authority, "
        "lead qualification, claim intake, intake field accuracy, is only worth choosing when this "
        "agent's own tools and constraints show it doing that work; choose it from the evidence in "
        "front of you, never because its name sounds close to the agent's industry.\n\n"
        + "\n\n".join(sections)
    )


def _configured_reading_max_turns(default: int) -> int:
    """Lift the default ``max_turns`` floor when a higher call budget is configured."""
    for env_name in (READING_CALL_LIMIT_ENV, HOSTED_READING_CALL_LIMIT_ENV):
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            continue
        try:
            configured = int(raw)
        except ValueError:
            continue
        if configured > 0:
            return max(default, configured)
    return default


def reading_settings(job: Any, *, interactive: bool = False) -> dict[str, Any]:
    """The ``open_stage`` arguments a job's agent is read with, by a build or by a reading alone.

    One choice for both, so a contract a reading saves is one the build's gate would keep. A
    generic job read unattended must declare its setup, which takes more turns.
    """
    from .job import provider_owns_tool_execution

    metadata = getattr(job, "metadata", None) if job is not None else None
    metadata = metadata if isinstance(metadata, dict) else {}
    offered = metadata.get("available_evals")
    generic = metadata.get("generic_harness_v1") is True and not interactive
    default_max_turns = 140 if generic else 70
    return {
        "available_evals": offered if isinstance(offered, list) else None,
        "require_setup_contract": generic,
        "provider_owned_tools": job is not None and provider_owns_tool_execution(job),
        "max_turns": _configured_reading_max_turns(default_max_turns),
        "declared_modality": job_declared_modality(job),
    }


def job_declared_modality(job: Any) -> Literal["chat"] | None:
    from .adaptation.profile import HTTP_CHAT_CONNECTORS
    from .job import ProviderExecutionMode, SourceKind

    agent = getattr(job, "agent", None) if job is not None else None
    source = getattr(job, "source", None) if job is not None else None
    if (
        getattr(source, "kind", None) is SourceKind.PROVIDER
        and getattr(agent, "mode", None) is ProviderExecutionMode.CONNECT_ONLY
        and str(getattr(agent, "connector", "") or "").strip().lower()
        in HTTP_CHAT_CONNECTORS
    ):
        return "chat"
    return None


def job_requires_tool_entrypoints(
    job: Any,
    source_root: Path | None,
    *,
    interactive: bool = False,
) -> bool:
    """Whether a job's builder or reading stage requires tool_entrypoints for declared tools.

    Shares ``reading_settings`` and ``requires_tool_entrypoints`` with ``submit_contract`` so
    ``declare_tool`` and the contract save gate cannot drift. Never fetches a provider profile.
    """
    from .browser_environment import remote_cua_surface
    from .job import SourceKind
    from .tools import requires_tool_entrypoints

    settings = reading_settings(job, interactive=interactive)
    metadata = getattr(job, "metadata", None) if job is not None else None
    metadata = metadata if isinstance(metadata, dict) else {}
    source = getattr(job, "source", None) if job is not None else None
    is_provider_source = getattr(source, "kind", None) is SourceKind.PROVIDER
    is_remote_cua = remote_cua_surface(job) is not None
    raw_kind = str(metadata.get("source_kind") or "repo")
    source_kind = (
        "provider"
        if is_provider_source
        else (
            "cua_endpoint"
            if is_remote_cua
            else (raw_kind if raw_kind in {"repo", "spec"} else "repo")
        )
    )
    return requires_tool_entrypoints(
        require_setup_contract=bool(settings["require_setup_contract"])
        and source_kind == "repo",
        provider_owned_tools=bool(settings["provider_owned_tools"]),
        source_root=source_root if source_kind == "repo" else None,
    )


def open_stage(
    source: AgentSource,
    *,
    out: Path | None = None,
    ask: Callable[..., Any] | None = None,
    max_turns: int = 70,
    available_evals: list[dict[str, Any]] | None = None,
    require_setup_contract: bool = False,
    provider_owned_tools: bool = False,
    declared_modality: Literal["chat"] | None = None,
) -> tuple[Stage, Path]:
    """A live understand-the-agent stage, and where it will write."""
    from .compose_integration import runtime_capability_briefing

    destination = out or artifact_dir(source.name)
    spec = read_only_session(
        system_prompt=(
            f"{load_skill(SKILL)}\n\n## This agent\n\n{source.briefing()}"
            # A source-free connect-only target already carries this definition in its
            # ProviderSource briefing.  Repository-backed provider imports still need the
            # separately injected profile so the model can reconcile both sources of truth.
            f"{_provider_import_briefing() if source.kind != 'provider' else ''}"
            f"{_eval_catalogue_briefing(available_evals)}"
            f"{runtime_capability_briefing() if source.kind in {'repo', 'github'} else ''}"
        ),
        cwd=source.workdir(),
        servers={
            **source.servers(),
            CONTRACT_SERVER: contract_tools(
                destination,
                available_evals,
                source_root=source.workdir() if source.kind == "repo" else None,
                scan_root=source.workdir() if source.kind in {"repo", "github"} else None,
                require_setup_contract=require_setup_contract
                and source.kind == "repo",
                provider_owned_tools=provider_owned_tools,
                subfolder=source.subfolder if source.kind == "repo" else None,
                provider_owned_state=source.kind == "provider",
                provider_profile=profile_in_force(source),
                declared_surface=(
                    source.surface if isinstance(source, RemoteCuaSource) else None
                ),
                declared_modality=declared_modality,
            ),
        },
        extra_builtins=source.builtin_tools(),
        max_turns=max_turns,
    )
    if source.kind == "repo":
        # Read-only researchers for the contract: the real rules often sit several calls deep.
        spec.builtins = (*spec.builtins, DELEGATE_TOOL)
        spec.workers = {
            READER: WorkerSpec(
                description=(
                    "Traces some of the agent's tools through its source and reports, with file "
                    "and line, what each accepts, refuses, needs first, changes and clears. Brief "
                    "it with the tools (names and where each is defined), or with a draft to check."
                ),
                instructions=_READER_INSTRUCTIONS,
                servers={"reader": tool_server(name="reader", version="0.1.0", tools=[])},
                builtins=("Read", "Glob", "Grep"),
                # Its own, so it reads only the source in a session that reads more.
                read_root=str(source.workdir()),
            )
        }
    if ask is not None:
        spec.permission_override = ask
    return Stage(spec, name=SKILL), destination


def opening(source: AgentSource) -> str:
    # The name is only a label for the artifact folder, and saying so matters: told to "read
    # the agent named verify_fix", a model went hunting the whole workspace for something
    # called verify_fix instead of reading the path it was given.
    return (
        "Read this agent and produce its contract. Where it lives is in your briefing; "
        f"{source.name!r} is only the label its artifacts are filed under, not something to "
        "search for.\n\n"
        "Work through the tools, their exact argument names and types, the constrained argument "
        "values, the rules it enforces, and its data. Ask me if the source genuinely does not "
        "settle something that changes what gets built. Call submit_contract when you are done."
    )


def load(destination: Path) -> AgentContract | None:
    """The contract on disk, if the stage produced one."""
    path = Path(destination) / "contract.json"
    if not path.exists():
        return None
    return AgentContract.model_validate(json.loads(path.read_text(encoding="utf-8")))


async def understand(
    source: AgentSource,
    *,
    out: Path | None = None,
    follow_ups: list[str] | None = None,
    on_event: Callable[..., Any] | None = None,
    ask: Callable[..., Any] | None = None,
    max_turns: int = 70,
) -> AgentContract | None:
    """Run the stage start to finish and return the contract.

    ``follow_ups`` are corrections applied in the same session, the scripted equivalent of an
    operator typing them. ``ask`` handles clarifying questions; without it the model records what
    it could not resolve in ``open_questions`` instead of blocking.
    """
    stage, destination = open_stage(source, out=out, ask=ask, max_turns=max_turns)
    async with stage:
        await stage.say(opening(source), on_event=on_event)
        for follow_up in follow_ups or []:
            await stage.say(follow_up, on_event=on_event)
    return load(destination)
