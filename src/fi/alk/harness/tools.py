"""The tools the harness offers a session, and the gates behind them.

The model does judgement; these do the parts that must be exact. Validation lives inside the
tool rather than after the session, so a problem is returned into the conversation and fixed on
the next turn instead of surfacing once the session is already over.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sys
import textwrap
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from fi.simulate.agent.wrappers.http_events import (
    CompletedToolEvents,
    CompletedToolRows,
)
from fi.simulate.agent.wrappers.http_stream import HTTPStreamSpec

from .agent_type_check import (
    BROWSER,
    COMPUTER_USE,
    DESKTOP,
    ENVIRONMENT_NEED_FOR_KIND,
    REFUSED_KINDS,
    SECOND_LOOK_READ,
    SecondLook,
    agent_type_failure,
    browser_scan,
    code_the_agent_reaches,
    failure_message,
    is_browser,
    modality_text,
    reading_kind,
    tools_of,
)
from .backends import qualified as qualified  # noqa: F401  (re-export; callers import it here)
from .backends import tool, tool_server
from .backends.files import secret_text
from .source_discovery import parse_schema_from_entries

from ..providers.agent import _redact, clean_prompt_text
from .contract import (
    conversational_flag,
    field_value,
    has_text,
    prompt_quote,
    CALL_DIRECTIONS,
    AgentContract,
    COMMAND_INPUT_FILENAME_PATTERN,
    CommandInput,
    CommandInputMode,
    Runtime,
    RuntimeInterface,
    ToolEntry,
    RuntimeSecretFile,
    RuntimeToolService,
    RuntimeConfigFile,
    HttpObservation,
    HttpStateSnapshotContract,
    RuntimeHttpFailureRule,
    RuntimeHttpSetupRequest,
    LocalHttpAuth,
    known_modalities,
    generated_chat_interface_problem,
    runtime_public_environment,
    validate_contract,
    write_contract,
    CONTRACT_FILE,
)
from .failure_file import FAILURE_FILE, write_failure_file
from .job import FailureDomain, HarnessFailure, HarnessStage
from .generated_runtime import GeneratedRuntimeError, planned_component
from .instrumentation_evidence import (
    detect_instrumentation,
    detect_node_instrumentation,
    reads_python,
    runs_javascript,
)
from .runtime_selection import (
    COMPOSE_FILE_NAMES,
    COMPOSE_SERVICE_OUTSIDE_FOLDER,
    PathLookupsSpent,
    RuntimeSelectionError,
    charged_path,
    path_lookup_budget,
    select_runtime,
)
from .model_citation import (
    SETTING_LEFT_OUT_NEXT_TIME,
    model_problems,
    names_a_credential,
    quote_pieces,
    quote_problem,
    says_something,
    read_source,
    resolved_in_source,
    source_lines,
)
from .python_source import utf8_size
from .source_folder import SubfolderNotFound, agent_folder, bind_runtime, is_within

if TYPE_CHECKING:
    from .save_checker import Mode

_LOG = logging.getLogger(__name__)

CONTRACT_SERVER = "contract"


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


# validate_contract returns short codes: they are stable, testable, and the same string every
# time. What a code means is a separate question, and answering it here keeps the codes exact
# while the message the model reads says what to actually do.
_GUIDANCE = {
    "empty:agent": "the `agent` field is empty. A short lower-case name; it is only the "
    "artifact folder's label",
    "no-use-cases": "the `real_use_cases` field is empty — note the name, it is not "
    "`use_cases`. List the concrete situations this agent handles, from its tools and data",
    "duplicate-tool-names": "the same tool is listed twice; keep one entry per tool",
    "types-for-unknown-args": "arg_types names an argument that is not in args. The names must "
    "match the source exactly",
    "contract_surface_mismatch": "fill `surface` (with at least one site for browser agents) "
    "whenever the agent uses a browser or desktop, and leave `surface` unset for voice/chat agents",
    "contract_live_host_invalid": "a live site host must be a public hostname or *.domain "
    "wildcard (no IP address, port, bare wildcard, or single-label/local host)",
}


def _advice(code: str) -> str:
    for key, said in _GUIDANCE.items():
        if code.startswith(key) or key in code:
            return f"{code} — {said}"
    return code


def _problems(problems: list[str], arrived: list[str] | None = None) -> dict[str, Any]:
    """Every problem at once, each with what to do about it.

    All of them together, never one at a time: a gate that reveals the next problem only after
    the last is fixed costs a full turn per problem and reads as though the rules are being
    invented as it goes.

    When the fields arrived under names this does not recognise, it says which names it got.
    Without that the answer is "agent is empty, there are no tools" about a submission that
    contained both, and the only way out is guessing at the packaging.
    """
    said = "Not accepted. Fix all of these and call submit_contract again:\n  - " + (
        "\n  - ".join(_advice(problem) for problem in problems)
    )
    unrecognised = arrived is not None and not any(
        key in arrived for key in ("agent", "tools", "real_use_cases")
    )
    if unrecognised:
        said += (
            f"\n\nWhat arrived was: {', '.join(arrived) or '(nothing)'}. None of those are "
            "contract fields, so the fields were probably nested inside something or sent as "
            "one JSON string. Send them as the tool's own top-level arguments — agent, tools, "
            "real_use_cases and the rest — not wrapped in an outer object."
        )
    return {
        "content": [{"type": "text", "text": said}],
        "is_error": True,
    }


_CONTRACT_KEYS = ("agent", "tools", "real_use_cases", "one_liner", "hard_constraints")


def _looks_like_a_contract(value: Any) -> bool:
    return isinstance(value, dict) and any(key in value for key in _CONTRACT_KEYS)


def unwrapped(payload: dict[str, Any]) -> dict[str, Any]:
    """The contract itself, however it was packaged.

    A contract is a nested thing being described, so it arrives wrapped — ``{"contract": {...}}``
    — or stringified, as JSON in a single argument, often enough to matter. In both the fields
    are present and correct and only the packaging is wrong. Rejecting that teaches nothing
    about the agent and costs a full turn, so it is unpacked; only an object that actually looks
    like a contract is unwrapped, so a real field that happens to hold a dict is never mistaken
    for an envelope.
    """
    if not isinstance(payload, dict):
        payload = {}
    if any(key in payload for key in ("agent", "tools", "real_use_cases")):
        return payload
    for value in payload.values():
        if _looks_like_a_contract(value):
            return value
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("```"):
                # Fenced JSON: the model wrote it as it would in a message.
                text = text.strip("`").removeprefix("json").strip()
            if not text.startswith("{"):
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                continue
            if _looks_like_a_contract(parsed):
                return parsed
            for inner in parsed.values() if isinstance(parsed, dict) else []:
                if _looks_like_a_contract(inner):
                    return inner
    return payload


def requires_tool_entrypoints(
    *,
    require_setup_contract: bool,
    provider_owned_tools: bool,
    source_root: Path | None,
) -> bool:
    """Whether declared tools must carry tool_entrypoints (shared by submit_contract and declare_tool)."""
    return bool(
        require_setup_contract
        and not provider_owned_tools
        and source_root is not None
    )


def module_problems(entries: list[Any]) -> list[str]:
    """Return dotted-identifier errors for rooted tool entrypoints whose module looks like a path."""
    problems: list[str] = []
    for entry in entries:
        if (
            entry.mode in _ROOTED_MODES
            and entry.module
            and not all(part.isidentifier() for part in entry.module.split("."))
        ):
            problems.append(
                f"tool[{entry.tool}]:module-not-dotted-identifier: module {entry.module[:80]!r} "
                "must be a dotted Python name such as `agent` or `pkg.tools`, each part an "
                "identifier; it is not a file path."
            )
    return problems


TOOL_ENTRY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool": {
            "type": "string",
            "description": "The tool name, exactly as in `tools`.",
        },
        "mode": {
            "type": "string",
            "enum": [
                "import",
                "construct",
                "service",
                "unreachable",
            ],
            "description": "import: a module-level function or a method on a "
            "class, reachable directly. construct: it hangs off an object "
            "that has to be built first. service: its effect is implemented "
            "by a shipped HTTP service. unreachable: no runnable seam exists, "
            "which blocks environment creation rather than generating a "
            "replacement. The kit can't call it, but traces it when `module` "
            "and `callable` say where it is. Use it for a tool whose module "
            "attribute is an object the kit can't call, such as the OpenAI "
            "Agents SDK's `@function_tool`: name the module and the def's own "
            "name. A LangChain `@tool` or a LiveKit `@function_tool` method "
            "stays `import` or `construct`.",
        },
        "module": {
            "type": "string",
            "description": "The dotted name the agent's own process imports, "
            "from the folder it runs in: `agent` for the file agent.py "
            "there, not the name counted from the repository root. For "
            "`import` and `construct` the name is counted from the "
            "subfolder, and is rewritten only when the runtime's workdir "
            "is that subfolder. Not a filesystem path.",
        },
        "callable": {
            "type": "string",
            "description": "What to call inside that module. May be dotted "
            "to reach a method on a class, e.g. TheClass.the_method.",
        },
        "factory": {
            "type": "string",
            "description": "For construct: the expression that builds the "
            "object, including whatever it needs to be constructed with. "
            "When the agent builds it in its entrypoint from things it sets "
            "up there first (a LiveKit Agent given state, a client and context "
            "after a call to its tools service), write those steps instead, "
            "ending in `return TheClass(...)`, `await` allowed: the entrypoint's "
            "setup without the room, media or session. They run once per "
            "episode. Return `(agent, userdata)` when its tools read "
            "`ctx.userdata`.",
        },
        "first_arg": {
            "type": "string",
            "description": "If the callable takes the agent's own state as "
            "its first argument, its name. Empty when the callable opens its "
            "own connection instead.",
        },
        "service": {
            "type": "string",
            "description": "For service mode, the Compose service or source "
            "dependency that answers this tool.",
        },
        "endpoint": {
            "type": "string",
            "description": "The dependency POST path invoked by this tool, "
            "without a leading slash. Record it even for import/construct "
            "tools when their implementation calls a service, and especially "
            "when it differs from the model-facing name (for example "
            "check_status calling get_status). Leave empty only for a fully "
            "local tool.",
        },
        "method": {
            "type": "string",
            "enum": ["POST"],
            "description": "HTTP method used by the submitted implementation.",
        },
        "effect": {
            "type": "string",
            "enum": ["read", "write"],
            "description": "read when the tool only reads (a lookup, a search, a list), write "
            "when it changes anything. Leave out to go by the HTTP method.",
        },
        "notes": {
            "type": "string",
            "description": "Anything about reaching it that the fields above "
            "do not carry, especially why a tool cannot be reached.",
        },
    },
}


def accept_contract(
    payload: dict[str, Any],
    destination: Path,
    *,
    source_root: Path | None = None,
    require_setup_contract: bool = False,
    provider_owned_tools: bool = False,
    subfolder: str | None = None,
) -> dict[str, Any]:
    """The gate itself: validate, and write only if it passes.

    A plain function rather than only a tool body, so the rule that decides whether a contract
    is usable can be exercised and reasoned about without standing up a session.
    """
    checked = _checked_contract(
        payload,
        source_root=source_root,
        require_setup_contract=require_setup_contract,
        provider_owned_tools=provider_owned_tools,
        subfolder=subfolder,
    )
    if isinstance(checked, dict):
        return checked
    return _save_contract(checked, destination)


def _checked_contract(
    payload: dict[str, Any],
    *,
    source_root: Path | None,
    require_setup_contract: bool,
    subfolder: str | None,
    provider_owned_tools: bool = False,
    reached: list[Path] | None = None,
    asked: set[str] | None = None,
    held: dict[str, str] | None = None,
    instrumentation: str | None = None,
    progress: Callable[[str, list[str]], None] | None = None,
) -> AgentContract | dict[str, Any]:
    """The contract to save, or the problems to send back. It reads the customer's files and
    writes nothing, so the tool runs it off the event loop. ``reached`` is the code outside the
    folder the browser scan found the agent reaches, when it has run. ``instrumentation``, when
    given, is the answer already found for this session, so it isn't read again. ``progress`` is
    told each stage's new problems as the stage ends, so a save cut partway can still answer
    with what was found."""
    arrived = sorted(payload) if isinstance(payload, dict) else [type(payload).__name__]
    payload = _contract_payload(payload)
    try:
        contract = AgentContract.model_validate(payload)
    except Exception as invalid:
        schema_problems = [f"schema:{invalid}"[:600]]
        if progress is not None:
            progress("contract", list(schema_problems))
        return _problems(schema_problems, arrived)
    # Only the save records lines it couldn't confirm, or that it copied the prompt whole.
    contract.unconfirmed_prompt_from = []
    contract.system_prompt_copied = False
    contract.system_prompt_is_text = False
    _clear_copied_text(contract)

    problems = validate_contract(contract)
    problems.extend(module_problems(contract.tool_entrypoints))
    if (
        require_setup_contract
        and contract.modality != "voice"
        and (contract.data_store is None or not contract.data_store.kind.strip())
    ):
        problems.append(
            "missing-storage-decision: inspect the source and declare data_store.kind. "
            "Use its actual storage engine, filesystem for file-backed state, in_process "
            "for memory-only state, or none when there is no state store. "
            "Omitting data_store does not declare a stateless agent."
        )
    if require_setup_contract and contract.modality == "chat":
        problem = generated_chat_interface_problem(contract.runtime)
        if problem and not _build_writes_the_interface(
            contract.runtime, source_root, subfolder
        ):
            problems.append(problem)
    if progress is not None:
        progress("contract", list(problems))
    with path_lookup_budget():
        return _checked_against_source(
            contract,
            problems,
            arrived,
            source_root,
            subfolder,
            reached,
            asked,
            held,
            require_setup_contract=require_setup_contract,
            provider_owned_tools=provider_owned_tools,
            instrumentation=instrumentation,
            progress=progress,
        )


def _build_writes_the_interface(
    runtime: Runtime | None, source_root: Path | None, subfolder: str | None
) -> bool:
    """Whether the build seals a framework server's own interface for this runtime (`server_runtime`:
    `adk web`, `adk api_server`, `uvicorn` serving `get_fast_api_app(...)`, or `langgraph dev`),
    so the reading is not asked for one. The seal asks the same function."""
    if source_root is None or runtime is None or not runtime.command:
        return False
    if runtime.interface is not None and runtime.interface.kind:
        return False
    from .framework_servers import (
        framework_server_command,
        langgraphjs_cli_command_problem,
        server_runtime,
    )

    # Asked of the command alone first, so no other command costs a lookup on disk.
    if not framework_server_command(list(runtime.command)):
        return False
    try:
        with path_lookup_budget():
            bound = bind_runtime(runtime.model_dump(), source_root, subfolder)
            bound_dict = dict(bound or {})
            if langgraphjs_cli_command_problem(Path(source_root), bound_dict) is not None:
                return False
            return server_runtime(Path(source_root), bound_dict) is not None
    except (OSError, RuntimeError, ValueError, SubfolderNotFound, PathLookupsSpent):
        # A folder or workdir that can't be bound is refused on its own line further on.
        return False


def _callable_entrypoint_problem(
    runtime: Runtime,
    source_root: Path,
    subfolder: str | None,
    *,
    node_only: bool = False,
) -> str | None:
    """Verify a declared callable chat interface has a valid entrypoint, callback, or LangGraph graph."""
    from .bundle_author_v2 import (
        _NODE_LANGUAGES,
        BundleAuthorError,
        _callable_graph_without_callback,
        _discover_callback_entrypoint,
        _is_langgraphjs_config,
        _is_node,
        _langgraph_entrypoint,
        verify_callable_entrypoint,
    )
    from .framework_servers import NODE_CALLABLE_REFUSAL
    from .runtime_selection import (
        NativeSelection,
        RuntimeSelectionError,
        select_runtime,
    )

    root = source_root.resolve()
    run_folder = (
        (root / runtime.workdir).resolve() if subfolder and runtime.workdir else root
    )
    if not is_within(run_folder, root) or not run_folder.is_dir():
        return None

    if _is_node(runtime.language, runtime.command):
        if (
            (runtime.language or "").strip().lower() in _NODE_LANGUAGES
            or _callable_graph_without_callback(
                root, run_folder, runtime.model_dump()
            )
            is None
        ):
            return NODE_CALLABLE_REFUSAL

    explicit_ep = (
        (runtime.interface.entrypoint if runtime.interface is not None else "") or ""
    ).strip()
    if explicit_ep:
        if node_only:
            return None
        if runtime.execution == "compose" or bool((runtime.dockerfile or "").strip()):
            return (
                "callable-entrypoint-invalid: interface.kind='callable' requires native "
                "execution, not Compose or Docker; declare the Compose HTTP service instead."
            )
        try:
            with path_lookup_budget():
                selected = select_runtime(root, runtime)
        except (PathLookupsSpent, OSError):
            return (
                "callable-entrypoint-invalid: could not verify runtime selection for "
                "interface.kind='callable' within lookup limits."
            )
        except RuntimeSelectionError:
            return (
                "callable-entrypoint-invalid: interface.kind='callable' requires native "
                "execution, not Compose or Docker; declare the Compose HTTP service instead."
            )
        if not isinstance(selected, NativeSelection):
            return (
                "callable-entrypoint-invalid: interface.kind='callable' requires native "
                "execution, not Compose or Docker; declare the Compose HTTP service instead."
            )
        _resolved, err = verify_callable_entrypoint(
            run_folder, explicit_ep, root=root
        )
        return err

    try:
        callback_entrypoint = _discover_callback_entrypoint(run_folder)
    except BundleAuthorError as exc:
        if node_only:
            return None
        return (
            f"callable-entrypoint-invalid: {exc}. Resolve the callback ambiguity, or declare "
            "runtime.interface.kind='http' for a server or 'command' with command_input for a "
            "noninteractive CLI."
        )
    if callback_entrypoint is not None:
        return None

    try:
        langgraph_entrypoint = _langgraph_entrypoint(run_folder)
    except BundleAuthorError as exc:
        if node_only:
            return None
        return (
            f"callable-entrypoint-invalid: {exc}. Fix langgraph.json, or declare "
            "runtime.interface.kind='http' for a server or 'command' with command_input for a "
            "noninteractive CLI."
        )

    if langgraph_entrypoint is not None:
        if node_only or not runtime.command:
            return None
        return (
            "callable-entrypoint-missing: interface.kind='callable' with runtime.command "
            "requires a module-level agent_callback. Leave runtime.command empty "
            "(execution='auto') to serve langgraph.json as callable, or declare "
            "runtime.interface.kind='http' for a server or 'command' with command_input "
            "(stdin_json, stdin_text, argv with {{new_message_content}}, or temp_file with "
            "{{input_file}}) for a noninteractive CLI."
        )

    if _is_langgraphjs_config(run_folder):
        return NODE_CALLABLE_REFUSAL

    if node_only:
        return None

    return (
        "callable-entrypoint-missing: interface.kind='callable' requires "
        "interface.entrypoint='module:callable' (with execution='auto' and empty "
        "runtime.command), a module-level agent_callback function, or a valid single-graph "
        "langgraph.json (with empty runtime.command), none of which was found in the "
        "repository. Declare runtime.interface.kind='http' for a web/API server or 'command' "
        "with command_input (stdin_json, stdin_text, argv with {{new_message_content}}, or "
        "temp_file with {{input_file}}) for a noninteractive CLI."
    )


def _contract_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """The payload as the contract is read from it, shared by the quick check and the full one so
    neither refuses what the other accepts. The harness records the folder; one the model wrote
    itself is dropped, never refused."""
    payload = _without_nulls(unwrapped(payload))
    if isinstance(payload, dict) and isinstance(payload.get("runtime"), dict):
        payload["runtime"].pop("source_subfolder", None)
    return payload


def _quick_schema(payload: dict[str, Any], arrived: list[str]) -> dict[str, Any] | None:
    """The schema refusal, answered without waiting on the checks that read files."""
    try:
        AgentContract.model_validate(_contract_payload(payload))
    except Exception as invalid:
        return _problems([f"schema:{invalid}"[:600]], arrived)
    return None


def _checked_against_source(
    contract: AgentContract,
    problems: list[str],
    arrived: list[str],
    source_root: Path | None,
    subfolder: str | None,
    reached: list[Path] | None = None,
    asked: set[str] | None = None,
    held: dict[str, str] | None = None,
    *,
    require_setup_contract: bool = False,
    provider_owned_tools: bool = False,
    instrumentation: str | None = None,
    progress: Callable[[str, list[str]], None] | None = None,
) -> AgentContract | dict[str, Any]:
    """The checks that read the customer's files, under the save's one path lookup budget.
    ``asked`` is the reading's record of what it has been asked once. A model whose citation was
    refused before is left out the second time, and lines that didn't hold the quote are left out
    for the quote, rather than refused again: both are optional, and neither may cost the
    reading its turns. ``held`` is the reading's latest quote (submit_contract keeps it), so
    lines named later without one are still checked against what was quoted."""
    # Where the stage now running began in problems, so each report holds only its own.
    stage, since = "tool_evidence", len(problems)

    def stage_ended(name: str, then: str | None) -> None:
        nonlocal stage, since
        if progress is not None:
            progress(name, problems[since:])
        if then is not None:
            stage, since = then, len(problems)

    if source_root is not None:
        from .source_tool_evidence import tool_evidence_problems

        quote = own = contract.system_prompt_excerpt
        # Lines named with no quote of their own (or one too short to say anything), checked
        # against the reading's latest quote, which submit_contract holds.
        alone = False
        if (
            held is not None
            and contract.system_prompt_from
            and not quote_pieces(quote)
            and held.get("prompt-quote")
            # A short quote held for this very call is this call's own, not one given before.
            and held["prompt-quote"] != quote
        ):
            quote = held["prompt-quote"]
            alone = True
        # Said when the fallback below sets the lines aside in a call refused for something else.
        set_aside: list[str] = []
        try:
            problems.extend(tool_evidence_problems(contract, source_root, subfolder))
            stage_ended("tool_evidence", "prompt_copy")
            as_text: list[str] = []
            part_texts: list[str] = []
            rule_bindings: list[dict[str, Any]] = []
            copy_problems = _copy_prompt(
                contract,
                source_root,
                as_text=as_text,
                part_texts=part_texts,
                resolve_rules=False,
                rule_bindings=rule_bindings,
            )
            problems.extend(copy_problems)
            if contract.system_prompt_from and not copy_problems:
                named = ", ".join(
                    f"{where.path[:200]} {where.start_line}-{where.end_line}"
                    for where in contract.system_prompt_from
                )
                mismatch = _quote_matches(quote, contract, named)
                confirmed = None if mismatch else quote
                if (
                    mismatch
                    # Only lines checked against a held quote can hold their own instead (and
                    # the second search is spent only then).
                    and alone
                    and says_something(own)
                    # Words, not a name: PROMPT or SYSTEM_PROMPT is on almost any prompt's lines.
                    and len(own.split()) > 1
                    # A quote some lines already held stands: a short one doesn't replace it.
                    and held.get("prompt-quote-confirmed") != quote
                    and _quote_matches(own, contract, named) is None
                ):
                    # The call's own short quote is in its lines letter for letter: that is this
                    # call's evidence, and the quote it passed with is the reading's latest now.
                    mismatch = None
                    held["prompt-quote"] = confirmed = own
                if held is not None and confirmed and says_something(confirmed):
                    held["prompt-quote-confirmed"] = confirmed
                if mismatch:
                    if asked is None:
                        problems.append(mismatch)
                    elif alone and "prompt-lines-alone" not in asked:
                        # The lines may be right and the quote they were checked against wrong:
                        # asked once to quote these lines, before either is given up.
                        asked.add("prompt-lines-alone")
                        shown = " ".join(quote.split())[:80]
                        outcome = (
                            "the quote is kept and the lines are recorded as unconfirmed"
                            if quote_pieces(quote)
                            else "the lines are recorded as unconfirmed and no prompt is saved, "
                            "since that quote is too short to stand for it"
                        )
                        problems.append(
                            f"system_prompt_from: the lines named ({named}) don't hold the quote "
                            f"you gave before ({shown}); if these lines are the prompt, quote "
                            "them word for word in system_prompt_excerpt, with ... where you "
                            f"leave text out. If they are refused again against it, {outcome}"
                        )
                    elif asked & {"prompt-quote", "prompt-lines-alone"}:
                        # Either way the lines are kept on record as unconfirmed.
                        contract.unconfirmed_prompt_from = list(
                            contract.system_prompt_from
                        )
                        if quote_pieces(quote):
                            # The quote, which is what was read, rather than lines nobody
                            # confirmed.
                            contract.system_prompt_excerpt = quote
                            contract.system_prompt_from = []
                            contract.system_prompt_copied = False
                            contract.system_prompt_is_text = False
                            set_aside.append(
                                f"system_prompt_from: the lines named ({named}) are left out and "
                                "the quote is kept, since they don't hold it"
                            )
                        else:
                            # A quote of a few words says too little to stand for the prompt, and
                            # lines nobody confirmed would be shown as it.
                            contract.system_prompt_excerpt = ""
                            contract.system_prompt_from = []
                            contract.system_prompt_copied = False
                            contract.system_prompt_is_text = False
                            set_aside.append(
                                f"system_prompt_from: the lines named ({named}) are recorded as "
                                "unconfirmed and no prompt is saved, since they don't hold the "
                                "quote and it is too short to stand for the prompt"
                            )
                    else:
                        problems.append(mismatch)
                        asked.add("prompt-quote")
                        problems.append(
                            "system_prompt_from: lines named later are checked against this "
                            "quote until you give another; a later mismatch records the lines as "
                            "unconfirmed and keeps the quote, or saves no prompt if the quote has "
                            "fewer than 16 letters"
                        )
                if not mismatch:
                    _apply_rule_bindings(contract, rule_bindings)
                    if as_text:
                        # The lines hold the quote: the prompt is kept as the text they hold, and so
                        # is each part that keeps its own copy.
                        contract.system_prompt_excerpt = as_text[0]
                        # Text read out of Python strings is whole; a file of another kind (a yaml
                        # key, a block) is kept as its lines, so the agent document unwraps it.
                        contract.system_prompt_is_text = all(
                            Path(where.path).suffix == ".py"
                            for where in contract.system_prompt_from
                        )
                        for where, text in zip(contract.system_prompt_from, part_texts):
                            if where.text:
                                where.text = text
            elif not copy_problems and rule_bindings:
                _apply_rule_bindings(contract, rule_bindings)
            stage_ended("prompt_copy", "model")
            # Where the model's path resolved and its file's syntax tree, so the check made again
            # below costs no lookups and no parse.
            resolved_paths: dict[str, Path | None] = {}
            trees: dict = {}
            if cited := model_problems(
                contract, source_root, resolved_paths=resolved_paths, trees=trees
            ):
                model = contract.model
                setting = model.setting.strip() if model is not None else ""
                # Refused twice: the reader said the model comes from a setting, so the name is
                # never kept alone (it would be the default, shown as the model in use). The
                # setting is kept without the name if it passes alone; otherwise the model is
                # left out, as an unknown model is. A credential's setting always loses the whole
                # model, so no default of it can stay.
                droppable = bool(setting) and not names_a_credential(setting)
                if asked is not None and "model" in asked:
                    if model is not None and droppable:
                        # A name refused with the setting and written on the line as a value
                        # means the setting sits beside the model, so the setting goes too.
                        refused_name, model.name = model.name.strip(), ""
                        if model_problems(
                            contract,
                            source_root,
                            beside=refused_name,
                            resolved_paths=resolved_paths,
                            trees=trees,
                        ):
                            contract.model = None
                    else:
                        contract.model = None
                else:
                    problems.extend(cited)
                    if asked is not None:
                        asked.add("model")
                        problems.append(
                            SETTING_LEFT_OUT_NEXT_TIME
                            if droppable
                            else "model: if the model is refused again, it is left out"
                        )
            stage_ended("model", None)
        except PathLookupsSpent as spent:
            if progress is not None:
                progress(stage, [*problems[since:], str(spent)])
            return _problems([*problems, str(spent)], arrived)
        # After the model's report: a save cut later answers without the notes on lines set aside.
        if problems:
            problems.extend(set_aside)
    else:
        # With no source there is no line to find the name on, so the model is unknown.
        contract.model = None
        # Every stage is reported on every save, so the one that reads no file says it found
        # nothing rather than leaving a cut save to wonder whether it ran.
        for name in ("tool_evidence", "prompt_copy", "model"):
            stage_ended(name, None)
    since = len(problems)
    runtime = contract.runtime
    subfolder_failed = False
    if subfolder and source_root is not None:
        try:
            runtime = Runtime.model_validate(
                bind_runtime(
                    runtime.model_dump() if runtime is not None else None,
                    source_root,
                    subfolder,
                )
            )
            # A shell can change folder before the program starts, past the check on its
            # arguments; repair refuses a shell anyway.
            from .runtime_repair import _SHELL_LAUNCHERS

            if (
                runtime.command
                and Path(runtime.command[0]).name.casefold() in _SHELL_LAUNCHERS
            ):
                raise ValueError(
                    f"runtime_command_shell_forbidden: {runtime.command[0]}; name the program "
                    f"and its arguments directly so the command stays in {subfolder}"
                )
            if refusal := _builds_a_sibling(source_root, runtime, subfolder):
                problems.append(refusal)
            if rooted := _modules_as_the_process_imports_them(
                contract.tool_entrypoints, source_root, runtime.workdir, subfolder
            ):
                contract = contract.model_copy(update={"tool_entrypoints": rooted})
        except SubfolderNotFound:
            subfolder_failed = True
            problems.append(
                f"subfolder_not_found: {subfolder} is not a folder with files in the source, "
                "so no description of it can be saved."
            )
        except PathLookupsSpent as spent:
            subfolder_failed = True
            problems.append(str(spent))
        except ValueError as invalid:
            subfolder_failed = True
            problems.append(str(invalid))
    elif runtime is not None and runtime.source_subfolder:
        runtime = runtime.model_copy(update={"source_subfolder": ""})
    if runtime is not None and source_root is not None:
        # The first save is the only place a listed name can be stopped from entering the
        # contract: a later repair judges only the names it adds. Only this model-facing route
        # asks (the kit's own write_contract does not pass through here). The name isn't echoed.
        from .runtime_repair import (
            _SHELL_LAUNCHERS,
            _runs_inline_code,
            _runtime_names_listed_file,
        )

        if _runtime_names_listed_file(source_root.resolve(), runtime):
            problems.append(
                "runtime: a command or path in the runtime names a file that is kept out of "
                "this task; name only the program and the source files it runs"
            )
        elif _runs_inline_code(runtime.command) and not (
            # A shell is its own policy (saved at the root, refused by repair and in a folder).
            runtime.command
            and Path(runtime.command[0]).name.casefold() in _SHELL_LAUNCHERS
        ):
            problems.append(
                "runtime: the command hands an interpreter its program as an argument "
                "(-c, -e, -p, --eval, --print); name the source file it runs instead"
            )
        if (
            not subfolder_failed
            and contract.modality == "chat"
            and runtime.command
        ):
            from .framework_servers import langgraphjs_cli_command_problem

            if lgjs_problem := langgraphjs_cli_command_problem(
                source_root, runtime.model_dump()
            ):
                problems.append(lgjs_problem)
        if (
            not subfolder_failed
            and contract.modality == "chat"
            and runtime.interface is not None
            and runtime.interface.kind == "callable"
        ):
            if callable_problem := _callable_entrypoint_problem(
                runtime,
                source_root,
                subfolder,
                node_only=not require_setup_contract,
            ):
                problems.append(callable_problem)
        elif (
            require_setup_contract
            and not subfolder_failed
            and contract.modality == "chat"
            and runtime.interface is not None
            and runtime.interface.kind == "command"
            and runtime.command
        ):
            from .bundle_author_v2 import _is_streamlit_command
            from .runtime_repair import command_entrypoint_not_cli_problem

            if not _is_streamlit_command(runtime.command):
                if cli_problem := command_entrypoint_not_cli_problem(
                    runtime, source_root
                ):
                    problems.append(cli_problem)
    if (
        requires_tool_entrypoints(
            require_setup_contract=require_setup_contract,
            provider_owned_tools=provider_owned_tools,
            source_root=source_root,
        )
        and not subfolder_failed
    ):
        from .tool_certification import unseamed_tool_problems

        try:
            with path_lookup_budget():
                problems.extend(
                    unseamed_tool_problems(
                        contract.model_copy(update={"runtime": runtime}),
                        source_root,
                    )
                )
        except PathLookupsSpent:
            # Unproven under this budget; runtime certification still enforces it.
            pass
    if (
        runtime is not None
        and asked is not None
        and not subfolder_failed
        and "required-environment" not in asked
        and (
            unanswered := _settings_unanswered(
                runtime, source_root, runtime.source_subfolder or subfolder
            )
        )
    ):
        # Asked once, as the prompt's lines and the model are: a second contract with no answer
        # is saved as it is, and the settings are then not known. Never a failed reading.
        asked.add("required-environment")
        problems.append(unanswered)
    stage_ended("runtime", None)
    if problems:
        return _problems(
            sorted(
                problems,
                key=lambda item: not item.startswith("runtime_node_command_required:"),
            ),
            arrived,
        )
    instrumentation = saved_instrumentation(
        source_root, runtime, subfolder, reached=reached, found=instrumentation
    )
    return contract.model_copy(
        update={"instrumentation": instrumentation, "runtime": runtime}
    )


def _settings_unanswered(
    runtime: Runtime | dict, source_root: Path | None, subfolder: str | None
) -> str | None:
    """What to ask when ``runtime.required_environment`` gives no answer for the selected
    process, or None. An empty list for it is an answer: the process needs nothing. Takes the
    runtime as sent too, so the question can go with the first call's other nudges."""
    if isinstance(runtime, dict):
        service, compose_file = runtime.get("service"), runtime.get("compose_file")
        execution = runtime.get("execution")
        answers = runtime.get("required_environment")
        if answers is None:
            answers = {}
        elif not isinstance(answers, dict):
            # Malformed: the schema says so. That is not "no answer", so the one question is
            # kept for a contract that gives none.
            return None
    else:
        service, compose_file = runtime.service, runtime.compose_file
        execution = runtime.execution
        answers = runtime.required_environment
    # Left to choose, the build runs a Compose file it finds, and the process is then a service
    # of it, as `select_runtime` looks for one.
    if not compose_file and execution != "native" and source_root is not None:
        folder = source_root / subfolder if subfolder else source_root
        compose_file = any((folder / name).is_file() for name in COMPOSE_FILE_NAMES)
    # A Compose run is a service of it, named or not.
    runs_compose = compose_file or execution == "compose"
    process = (service.strip() if isinstance(service, str) else "") or (
        "" if runs_compose else "agent"
    )
    if (process and process in answers) or (not process and answers):
        return None
    under = f'under "{process}"' if process else "under the selected service's name"
    empty = f'{{"{process}": []}}' if process else "an empty list for it"
    return (
        "runtime.required_environment: no answer for the process the agent runs as. Name the "
        "environment variables it can't start or answer without (an API key, a base URL, a "
        f"token), names only, {under}; or, if it needs none, give {empty}. A contract with no "
        "answer again is saved as it is, and the settings are then not known."
    )


def saved_instrumentation(
    source_root: Path | None,
    runtime: Runtime | None,
    subfolder: str | None,
    *,
    reached: list[Path] | None = None,
    found: str | None = None,
) -> str:
    """The contract's instrumentation, read the way the selected runtime runs the agent.
    ``found`` is the session's answer, read before the runtime was known.

    A Node or Bun agent is read from the package.json of the component the planner builds,
    whatever Python helpers its folder holds; any other known runtime from its Python imports
    only; an unknown one from its imports, else its folder's package.json. An agent run as a
    service of its Compose file is ``none``, whatever it imports: no simulation mark hook
    reaches a Compose service, so its spans never carry the run's mark.
    """
    if source_root is None:
        return found or "none"
    if runtime is not None and _runs_as_a_compose_service(source_root, runtime):
        return "none"
    reader, package = _instrumentation_reader(source_root, runtime, subfolder)
    if reader == "node":
        build_context = _node_build_context(source_root, runtime, package)
        return detect_node_instrumentation(
            source_root, package, build_context=build_context
        )
    if not subfolder:
        if found is not None and reader == "other" and found != "none":
            # The session read package.json only where it found no Python file to read.
            return found if reads_python(source_root) else "none"
        return found or detect_instrumentation(
            source_root, manifests=reader == "unknown"
        )
    folder = agent_folder(source_root, subfolder)
    if found is not None and (
        reader == "unknown" or found == "none" or reads_python(folder)
    ):
        return found
    # With a folder, what it imports from elsewhere is read too, as the other scans do.
    reached = (
        code_the_agent_reaches(source_root, subfolder) if reached is None else reached
    )
    if found is not None:
        return found if reads_python(folder, reached) else "none"
    return detect_instrumentation(folder, reached, manifests=reader == "unknown")


def _instrumentation_reader(
    source_root: Path, runtime: Runtime | None, subfolder: str | None
) -> tuple[str, str]:
    """``("node", <workdir>)`` for a Node or Bun runtime, with the component folder the planner
    builds, from the folder ``bun --cwd`` names when it names one; ``("other", "")`` for another
    runtime; ``("unknown", "")`` when the runtime names no language or command and the planner
    cannot choose one."""
    if runtime is None:
        return "unknown", ""
    command = _launch_command(source_root, runtime, subfolder)
    javascript = runs_javascript(runtime.language, command)
    if javascript is False:
        return "other", ""
    root = source_root.resolve()
    runtime = _bun_member(root, runtime, command)
    try:
        language, component = planned_component(root, runtime)
    except (GeneratedRuntimeError, OSError):
        language, component = "", None
    if javascript is None:
        if not language:
            return "unknown", ""
        if language != "node":
            return "other", ""
    elif (
        language
        and language != "node"
        and not (runtime.command or runtime.language.strip())
    ):
        # Only a Dockerfile CMD made it Node, and the planner builds another language: that
        # Dockerfile is another component's (a frontend's), and its CMD never runs the agent.
        return "other", ""
    if component is None:
        # The planner refuses this component; its workdir is read as written.
        return "node", runtime.workdir
    return "node", component.relative_to(root).as_posix()


def _runs_as_a_compose_service(source_root: Path, runtime: Runtime) -> bool:
    """Whether bundling runs the agent as a service of its Compose file. The runtime selects
    Compose as ``select_runtime`` reads it: a Compose file it names, or, unless it is native,
    one of the usual names in the agent folder (the repository root when there is no folder).
    Only managed Compose runs it as a service; without it the process lane runs the file's
    services, each with the mark hook.

    Managed Compose is on where this process was given a Compose socket, or where the hosted
    Compose profile is present: a build is given the socket only after it reads that profile,
    so a save made without the socket, by the conversation's harness or by a reading with no
    build, reads the profile instead."""
    if runtime.execution == "native":
        return False
    if not (runtime.execution == "compose" or runtime.compose_file):
        folder = source_root / runtime.source_subfolder
        try:
            if not any((folder / name).is_file() for name in COMPOSE_FILE_NAMES):
                return False
        except OSError:
            # A folder the disk won't answer for selects nothing here; bundling meets it.
            return False
    return _managed_compose_available()


def _managed_compose_available() -> bool:
    from .compose_integration import enabled
    from .hosted_compose_bootstrap import _PROFILE_PATH

    if enabled():
        return True
    try:
        return _PROFILE_PATH.exists()
    except OSError:
        # A profile the disk won't answer for turns nothing on here; the build meets it.
        return False


def _node_build_context(
    source_root: Path, runtime: Runtime | None, package: str
) -> str | None:
    """The in-source build context that ``saved_instrumentation`` describes.

    Simulation runs execute non-Compose Node/Bun agents on the workspace-root
    bundle/process, native, or Dockerfile lanes, all of which install/build from
    ``source_root`` regardless of how ``runtime.required_environment`` is written.
    Returning ``None`` keeps ``saved_instrumentation`` consistent across identical
    contracts and aligned with ``scan_folders``; callers with a component-scoped
    container build context pass ``build_context=<package>`` explicitly to
    ``detect_node_instrumentation`` / ``detect_script_instrumentation``.
    """
    del source_root, runtime, package
    return None


def _bun_member(root: Path, runtime: Runtime, command: list[str]) -> Runtime:
    """The runtime with its workdir moved to the folder ``bun --cwd <folder>`` starts in, read
    under the workdir as runtime repair reads it: that folder holds the package Bun runs. A
    command that names no such folder, more than one, or one outside the repository keeps the
    workdir as written."""
    if not command or Path(command[0]).name.casefold() != "bun":
        return runtime
    from .runtime_repair import _bun_cwd

    folders, _ = _bun_cwd(command[1:])
    if len(folders) != 1 or not folders[0]:
        return runtime
    try:
        start = (root / runtime.workdir).resolve() if runtime.workdir else root
        member = (start / folders[0]).resolve()
    except (OSError, RuntimeError, ValueError):
        return runtime
    if not member.is_relative_to(root):
        return runtime
    return runtime.model_copy(update={"workdir": member.relative_to(root).as_posix()})


def _modules_as_the_process_imports_them(
    entries: list[ToolEntry], source_root: Path, workdir: str, subfolder: str = ""
) -> list[ToolEntry] | None:
    """The entries with each module written as the agent's own process imports it, or None when
    none changes. Only with a subfolder, where the process starts in the bound ``workdir``: a
    reading writes ``examples.harness.x.agent`` for the file the process knows as ``agent``,
    and the tracer matches a frame's module name exactly.

    A module is rewritten when all of these hold; each is a file check, never an import, and
    each is charged to the save's lookup budget:
    - it starts with the workdir's path written dotted, and the rest names a file under the
      workdir (``<rest>.py`` or ``<rest>/__init__.py``);
    - the name as written is not itself a file under the workdir (``svc/agent.py`` beside
      ``svc/svc/agent.py``: with the process in ``svc``, ``svc.agent`` is the inner one);
    - no folder from the repository root down to the workdir has an ``__init__.py``: one that
      does is part of a regular package, whose code knows its modules by the qualified name
      (``GeneratedWorld.reach`` puts the package root on the path for exactly that).

    An ``import`` or ``construct`` entry is also compiled to a handler, which imports through
    ``GeneratedWorld.reach(source_root, subfolder)``: the root and the subfolder are on its path,
    never the workdir. So those entries are rewritten only when the workdir is the subfolder
    itself; an ``unreachable`` entry has no handler and only the tracer reads it, so it keeps the
    workdir as its root.
    """
    from .source_tool_evidence import _file_in

    folders = [part for part in PurePosixPath(workdir or "").parts if part != "."]
    if (
        not folders
        or ".." in folders
        or not all(part.isidentifier() for part in folders)
    ):
        return None
    if not any(entry.module and entry.mode in _ROOTED_MODES for entry in entries):
        return None
    root = Path(source_root).resolve()
    try:
        start = charged_path(root / Path(*folders))
    except (OSError, RuntimeError, ValueError):
        return None
    if not is_within(start, root) or start == root:
        return None
    # The root and every folder down to the workdir, along the dotted path.
    for depth in range(len(folders) + 1):
        if _file_in(root.joinpath(*folders[:depth], "__init__.py"), root):
            return None
    prefix = ".".join(folders) + "."
    subfolder_parts = [
        part for part in PurePosixPath(subfolder or "").parts if part != "."
    ]
    handler_root = subfolder_parts == folders

    resolved: dict[str, bool] = {}

    def names_a_file(dotted: str) -> bool:
        # One resolution per name within a save: many entries can name one module.
        if dotted not in resolved:
            module = start.joinpath(*dotted.split("."))
            resolved[dotted] = _file_in(module.with_suffix(".py"), start) or _file_in(
                module / "__init__.py", start
            )
        return resolved[dotted]

    rewritten, changed = [], False
    for entry in entries:
        module = entry.module
        if (
            entry.mode in _ROOTED_MODES
            and (handler_root or entry.mode == "unreachable")
            and module.startswith(prefix)
            and all(part.isidentifier() for part in module.split("."))
            and not names_a_file(module)
            and names_a_file(rest := module[len(prefix) :])
            # `calendar.py` in the folder is not what `import calendar` finds first.
            and rest.split(".")[0] not in sys.stdlib_module_names
        ):
            entry = entry.model_copy(update={"module": rest})
            changed = True
        rewritten.append(entry)
    return rewritten if changed else None


_ROOTED_MODES = {"import", "construct", "unreachable"}


def without_local_state(contract: AgentContract) -> AgentContract:
    return contract.model_copy(
        update={
            "data_schema": {},
            "base_environment": {},
            "tools": [
                tool.model_copy(update={"tables_read": [], "tables_changed": []})
                for tool in contract.tools
            ],
        }
    )


def _provider_prompt_copied(
    contract: AgentContract, whole: str | None
) -> AgentContract:
    """The contract with the provider's whole prompt as its excerpt, recorded as copied, when a
    profile is in force and code could take every text of it (``whole``). Otherwise it is left
    as checked: the reading's quote, nothing marked."""
    if whole is None:
        return contract
    return contract.model_copy(
        update={
            "system_prompt_excerpt": whole,
            "system_prompt_from": [],
            "unconfirmed_prompt_from": [],
            "system_prompt_copied": True,
            "system_prompt_is_text": False,
        }
    )


def _save_contract(contract: AgentContract, destination: Path) -> dict[str, Any]:
    # write_contract writes beside the file and moves it into place: a write that fails partway
    # leaves the contract an earlier call was told was saved as it was.
    write_contract(contract, destination)
    path = destination / CONTRACT_FILE
    said = (
        f"Accepted and saved to {path}.\n"
        f"{len(contract.tools)} tools: {', '.join(sorted(contract.tool_names()))}\n"
        f"{len(contract.hard_constraints)} rules, "
        f"{len(contract.real_use_cases)} use cases, "
        f"{len(contract.open_questions)} open questions."
    )
    if contract.unconfirmed_prompt_from:
        named = ", ".join(
            f"{where.path[:200]} {where.start_line}-{where.end_line}"
            for where in contract.unconfirmed_prompt_from
        )
        kept = (
            "the quote is the prompt"
            if contract.system_prompt_excerpt
            else "no prompt is saved, since the quote is too short to stand for it"
        )
        said += (
            f"\nsystem_prompt_from: the lines named ({named}) are recorded as unconfirmed, since "
            f"they don't hold the quote; {kept}."
        )
    return _ok(said)


# One prompt file, and what the excerpt copies from all of them: the same file named a hundred
# times would otherwise write a hundred of it into contract.json.
_LARGEST_PROMPT_FILE = 1024 * 1024
# What the copy reads from distinct files in all.
_LARGEST_PROMPT_READ = 4 * _LARGEST_PROMPT_FILE


_JS_TS_SUFFIXES = frozenset(
    {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}
)
# Explicit JS/TS property, assignment, arrow-function, or return opening a template literal on the
# first non-blank line. Property keys require balanced quotes (or none) and horizontal whitespace
# only after `:`/`=`/`return` so prose headings and quoted strings never falsely match.
_JS_TEMPLATE_PREFIX_OPEN_RE = re.compile(
    r"^[ \t\r\n]*(?:"
    r"(?P<prop>(?:(?P<q>['\"])[A-Za-z_$][\w$-]*(?P=q)|[A-Za-z_$][\w$-]*)[ \t]*:[ \t]*(?:(?:async[ \t]+)?\([^)]*\)[ \t]*=>[ \t]*)?)"
    r"|(?:(?:export[ \t]+)?(?:(?:const|let|var|readonly|private|public|protected|static)[ \t]+)*"
    r"[A-Za-z_$][\w$.]*(?:[ \t]*:[ \t]*[^=`\n]+?)?[ \t]*=[ \t]*(?:(?:async[ \t]+)?\([^)]*\)[ \t]*=>[ \t]*)?)"
    r"|(?:return[ \t]+)"
    r")`"
)
_JS_TEMPLATE_CLOSE_RE = re.compile(
    r"(?P<slashes>\\*)`(?P<tail>(?:\s*\.(?:trim|trimStart|trimEnd)\(\))*\s*[,;)]*)\s*$"
)
_JS_TEMPLATE_TRAILING_CLOSE_LINE_RE = re.compile(
    r"\n[ \t]*`(?!``)(?:\s*\.(?:trim|trimStart|trimEnd)\(\))*\s*[,;)]*\s*$"
)
_JS_TEMPLATE_UNESCAPE_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\(`|\$\{)")


def _has_unescaped_backtick_outside_expr(text: str) -> bool:
    """Return True if an unescaped backtick appears outside JS ``${...}`` interpolations."""
    index = 0
    length = len(text)
    expr_depth = 0
    while index < length:
        ch = text[index]
        if ch == "\\":
            index += 2
            continue
        if expr_depth == 0:
            if ch == "`":
                return True
            if ch == "$" and index + 1 < length and text[index + 1] == "{":
                expr_depth = 1
                index += 2
                continue
        else:
            if ch == "{":
                expr_depth += 1
            elif ch == "}":
                expr_depth -= 1
            elif ch in ("'", '"', "`"):
                quote = ch
                index += 1
                while index < length:
                    inner = text[index]
                    if inner == "\\":
                        index += 2
                        continue
                    if inner == quote:
                        break
                    index += 1
        index += 1
    return False


def _strip_js_template_literal(excerpt: str, path: str | Path) -> str:
    """Strip outer JS/TS template-literal syntax (e.g. ``instructions: `...`,``) from a prompt."""
    if Path(path).suffix.lower() not in _JS_TS_SUFFIXES or "`" not in excerpt:
        return excerpt
    stripped = excerpt
    opened = False
    closed = False
    is_property_only = False
    close_has_js_tail = False
    match = _JS_TEMPLATE_PREFIX_OPEN_RE.match(stripped)
    if match is not None:
        stripped = stripped[match.end() :]
        opened = True
        is_property_only = bool(match.group("prop")) and "=>" not in match.group("prop")
    else:
        leading = stripped.lstrip(" \t\r\n")
        if leading.startswith("`") and not leading.startswith("```"):
            candidate = leading[1:]
            close = _JS_TEMPLATE_CLOSE_RE.search(candidate)
            if close is not None and len(close.group("slashes")) % 2 == 0:
                inner = candidate[: close.start()] + close.group("slashes")
                if not _has_unescaped_backtick_outside_expr(inner):
                    stripped = inner
                    opened = True
                    closed = True
    if opened:
        if not closed:
            close = _JS_TEMPLATE_CLOSE_RE.search(stripped)
            if close is not None and len(close.group("slashes")) % 2 == 0:
                close_has_js_tail = bool(close.group("tail").strip())
                stripped = stripped[: close.start()] + close.group("slashes")
            if _has_unescaped_backtick_outside_expr(stripped):
                return excerpt
            if (
                is_property_only
                and "\n" not in excerpt
                and not close_has_js_tail
                and not any(ch.isspace() for ch in stripped)
            ):
                # Avoid mistaking single-line Markdown prose like "Tool: `webSearchTool`" for a
                # JS object property template literal.
                return excerpt
    else:
        # Handle partial-start slices that begin inside a template literal and end on its closing
        # delimiter line (e.g. "  `," or "  `.trim(),").
        close_line = _JS_TEMPLATE_TRAILING_CLOSE_LINE_RE.search(stripped)
        if close_line is None or _has_unescaped_backtick_outside_expr(
            stripped[: close_line.start()]
        ):
            return excerpt
        stripped = stripped[: close_line.start()]
    stripped = _JS_TEMPLATE_UNESCAPE_RE.sub(r"\1\2", stripped)
    if stripped.startswith("\r\n"):
        stripped = stripped[2:]
    elif stripped.startswith("\n"):
        stripped = stripped[1:]
    stripped = textwrap.dedent(stripped).rstrip()
    return stripped if stripped else excerpt


def _quote_matches(quote: str, contract: AgentContract, named: str) -> str | None:
    mismatch = quote_problem(quote, contract.system_prompt_excerpt, named)
    if mismatch is None:
        return None
    for where in contract.system_prompt_from:
        cleaned = _strip_js_template_literal(quote, where.path)
        if (
            cleaned != quote
            and quote_problem(cleaned, contract.system_prompt_excerpt, named) is None
        ):
            return None
    return mismatch


@dataclass
class _PromptReader:
    root: Path
    env_values: dict[str, str] | None = None
    lines_of: dict[Path, list[str]] = field(default_factory=dict)
    too_large: set[Path] = field(default_factory=set)
    found_at: dict[str, Path | None] = field(default_factory=dict)
    # Each Python file's AST, plain strings, and static bindings, walked once for all parts.
    trees_of: dict[Path, Any] = field(default_factory=dict)
    strings_of: dict[Path, Any] = field(default_factory=dict)
    dynamic_strings_of: dict[Path, Any] = field(default_factory=dict)
    bindings_of: dict[Path, dict[str, Any]] = field(default_factory=dict)
    read_bytes: int = 0
    copied_bytes: int = 0
    resolved_bytes: int = 0

    def copy(
        self,
        sources: list[Any],
        field_prefix: str,
        texts: list[str | None] | None = None,
        *,
        allow_dynamic_concat: bool = False,
    ) -> tuple[list[str], list[str]]:
        """Each part's lines as written. When ``texts`` is given, each part's text is put in it
        too (see ``prompt_text``), or None for a part kept as written."""
        parts: list[str] = []
        problems: list[str] = []
        for index, where in enumerate(sources):
            if where.path not in self.found_at:
                # Through links, resolving one path can cost a lookup for each part of every
                # target; each is charged to the save's budget.
                self.found_at[where.path] = resolved_in_source(self.root, where.path)
            path = self.found_at[where.path]
            if path is not None and secret_text(path.relative_to(self.root).as_posix()):
                # Judged where it resolves, inside the source, before anything is opened: a file
                # that exists, one that doesn't and a link to either get this same answer.
                problems.append(
                    f"{field_prefix}[{index}]: {where.path} is kept out of this session because "
                    "it holds credentials; name the file the prompt is written in"
                )
                continue
            raw = None
            if path is not None and path not in self.lines_of and path not in self.too_large:
                raw = read_source(path, _LARGEST_PROMPT_FILE)
                if raw is None:
                    # Not a regular file, or one that can't be opened: the same answer as missing.
                    self.found_at[where.path] = path = None
            if path is None:
                problems.append(f"{field_prefix}[{index}]: {where.path} is not a file in the source")
                continue
            if raw is not None:
                self.read_bytes += len(raw)
                if self.read_bytes > _LARGEST_PROMPT_READ:
                    problems.append(
                        f"{field_prefix}[{index}]: the files named so far come to more than "
                        "4 MiB; name only the files the prompt is written in"
                    )
                    break
                if len(raw) > _LARGEST_PROMPT_FILE:
                    self.too_large.add(path)
                else:
                    self.lines_of[path] = source_lines(raw)
            if path in self.too_large:
                problems.append(
                    f"{field_prefix}[{index}]: {where.path} is larger than 1 MiB; name the "
                    "file the prompt is written in"
                )
                continue
            lines = self.lines_of[path]
            if not 1 <= where.start_line <= where.end_line <= len(lines):
                problems.append(
                    f"{field_prefix}[{index}]: lines {where.start_line}-{where.end_line} are "
                    f"outside {where.path}, which has {len(lines)} lines"
                )
                continue
            excerpt = _strip_js_template_literal(
                "\n".join(lines[where.start_line - 1 : where.end_line]), where.path
            )
            self.copied_bytes += utf8_size(excerpt)
            if self.copied_bytes > _LARGEST_PROMPT_FILE:
                problems.append(
                    f"{field_prefix}[{index}]: the lines named so far come to more than 1 MiB; "
                    "name only the prompt's own lines, once each"
                )
                break
            parts.append(excerpt)
            if texts is not None:
                resolved_text = self._text(
                    path,
                    lines,
                    where,
                    excerpt,
                    allow_dynamic_concat=allow_dynamic_concat,
                )
                if resolved_text is not None:
                    resolved_size = utf8_size(resolved_text)
                    if self.resolved_bytes + resolved_size > _LARGEST_PROMPT_FILE:
                        resolved_text = None
                    else:
                        self.resolved_bytes += resolved_size
                texts.append(resolved_text)
        return parts, problems

    def _text(
        self,
        path: Path,
        lines: list[str],
        where: Any,
        excerpt: str,
        *,
        allow_dynamic_concat: bool = False,
    ) -> str | None:
        """The part's text, or None to keep it as written."""
        from .prompt_text import module_bindings, plain_strings, prompt_text, python_tree

        if path.suffix != ".py":
            # A prompt file that isn't Python is text already.
            return excerpt
        try:
            if path not in self.strings_of:
                tree = python_tree(lines)
                self.trees_of[path] = tree
                if tree is None:
                    self.strings_of[path] = None
                    self.bindings_of[path] = {}
                else:
                    bindings = module_bindings(tree, env_values=self.env_values)
                    self.bindings_of[path] = bindings
                    self.strings_of[path] = plain_strings(tree, bindings=bindings)
            strings = self.strings_of[path]
            if strings is None:
                return None
            extracted = prompt_text(lines, where.start_line, where.end_line, strings)
            if extracted is not None or not allow_dynamic_concat:
                return extracted
            tree = self.trees_of.get(path)
            if tree is None:
                return None
            if path not in self.dynamic_strings_of:
                self.dynamic_strings_of[path] = plain_strings(
                    tree,
                    bindings=self.bindings_of.get(path) or {},
                    allow_dynamic_concat=True,
                )
            return prompt_text(
                lines, where.start_line, where.end_line, self.dynamic_strings_of[path]
            )
        except Exception as error:  # noqa: BLE001 - text is a nicety; the lines as written stand
            # Whatever reading the text fails on, the lines as written are saved, as before.
            self.trees_of[path] = None
            self.strings_of[path] = None
            self.dynamic_strings_of[path] = None
            self.bindings_of[path] = {}
            _LOG.warning("prompt copy: kept as written (%s)", type(error).__name__)
            return None

    def collect_rule_bindings(
        self, sources: list[Any], contract: AgentContract
    ) -> list[dict[str, Any]]:
        """Collect per-rule static/env bindings scoped to cited Python prompt parts.

        When a rule has ``rule_sources`` entries, placeholders resolve only from
        bindings resolved unshadowed in the rule's own cited ``.py`` source file(s).
        Rules without ``rule_sources`` entries use bindings that are unshadowed and
        unconflicted across all cited prompt parts."""
        if not contract.hard_constraints:
            return []
        from .prompt_text import (
            cited_fstring_names,
            module_bindings,
            placeholder_names,
            python_tree,
        )

        merged: dict[str, Any] = {}
        by_path: dict[Path, dict[str, Any]] = {}
        excluded: set[str] = set()
        ranges_by_path: dict[Path, list[tuple[int, int]]] = {}
        for where in sources:
            path = self.found_at.get(where.path)
            if path is None or path not in self.lines_of:
                continue
            ranges_by_path.setdefault(path, []).append(
                (where.start_line, where.end_line)
            )

        def _exclude_text_placeholders(
            lines: list[str], ranges: list[tuple[int, int]]
        ) -> None:
            for start_line, end_line in ranges:
                excluded.update(
                    placeholder_names("\n".join(lines[start_line - 1 : end_line]))
                )

        for path, ranges in ranges_by_path.items():
            lines = self.lines_of[path]
            if path.suffix != ".py":
                _exclude_text_placeholders(lines, ranges)
                continue
            if path not in self.trees_of:
                try:
                    self.trees_of[path] = python_tree(lines)
                except Exception:  # noqa: BLE001 - keep rules as written on parse errors
                    self.trees_of[path] = None
            tree = self.trees_of[path]
            if tree is None:
                _exclude_text_placeholders(lines, ranges)
                continue
            if path not in self.bindings_of:
                try:
                    self.bindings_of[path] = module_bindings(
                        tree, env_values=self.env_values
                    )
                except Exception:  # noqa: BLE001 - keep rules as written on parse errors
                    self.bindings_of[path] = {}
            file_bindings = self.bindings_of[path]
            try:
                resolved_names, excluded_names = cited_fstring_names(
                    tree, ranges, file_bindings
                )
            except Exception:  # noqa: BLE001 - keep rules as written on AST walk errors
                _exclude_text_placeholders(lines, ranges)
                continue
            file_resolved = {
                name: file_bindings[name]
                for name in resolved_names - excluded_names
            }
            if file_resolved:
                by_path[path] = file_resolved
            excluded.update(excluded_names)
            for name in resolved_names:
                binding = file_bindings[name]
                if name in merged and merged[name] != binding:
                    excluded.add(name)
                else:
                    merged[name] = binding
        for name in excluded:
            merged.pop(name, None)

        if not by_path:
            return [{} for _ in contract.hard_constraints]

        sources_by_rule: dict[str, list[str]] = {}
        sources_by_stripped: dict[str, list[str]] = {}
        for source in contract.rule_sources:
            sources_by_rule.setdefault(source.rule, []).append(source.file)
            sources_by_stripped.setdefault(source.rule.strip(), []).append(source.file)

        def _resolve_rule_file(raw_file: str) -> Path | None:
            if not raw_file:
                return None
            if raw_file not in self.found_at:
                self.found_at[raw_file] = resolved_in_source(self.root, raw_file)
            return self.found_at[raw_file]

        per_rule: list[dict[str, Any]] = []
        for rule in contract.hard_constraints:
            if not placeholder_names(rule):
                per_rule.append({})
                continue
            rule_files = sources_by_rule.get(rule) or sources_by_stripped.get(
                rule.strip()
            )
            if not rule_files:
                per_rule.append(dict(merged))
                continue
            file_dicts: list[dict[str, Any]] = []
            for raw_file in rule_files:
                path = _resolve_rule_file(raw_file)
                if path is None or path not in by_path:
                    file_dicts = []
                    break
                file_dicts.append(by_path[path])
            if not file_dicts:
                per_rule.append({})
            elif len(file_dicts) == 1:
                per_rule.append(dict(file_dicts[0]))
            else:
                per_rule.append(
                    {
                        name: binding
                        for name, binding in file_dicts[0].items()
                        if all(other.get(name) == binding for other in file_dicts[1:])
                    }
                )
        return per_rule


def _clear_copied_text(contract: AgentContract) -> None:
    for where in (
        *contract.system_prompt_from,
        *(one for worker in contract.workers for one in worker.prompt_from),
    ):
        where.text = ""


def _apply_rule_bindings(
    contract: AgentContract,
    bindings: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> None:
    """Resolve placeholders in ``contract.hard_constraints`` and keep ``rule_sources`` in sync."""
    if not contract.hard_constraints or not bindings:
        return
    from .prompt_text import resolve_placeholders

    original_rules = list(contract.hard_constraints)
    resolved_rules = resolve_placeholders(original_rules, bindings)
    if _redact(list(resolved_rules)) != list(resolved_rules):
        return
    contract.hard_constraints = resolved_rules
    if contract.rule_sources:
        mapping = {
            old: new
            for old, new in zip(original_rules, resolved_rules)
            if old != new
        }
        if mapping:
            for source in contract.rule_sources:
                if source.rule in mapping:
                    source.rule = mapping[source.rule]


def _worker_part_needs_resolved_text(raw: str, plain: str) -> bool:
    """Whether ``plain`` resolves something beyond what strict prompt cleaning already extracts."""
    if raw == plain:
        return False
    normalized_plain = textwrap.dedent(plain).strip() or None
    return clean_prompt_text(raw) != normalized_plain


def _copy_prompt(
    contract: AgentContract,
    source_root: Path,
    as_text: list[str] | None = None,
    part_texts: list[str] | None = None,
    env_values: dict[str, str] | None = None,
    *,
    resolve_rules: bool = True,
    rule_bindings: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Replace the quoted excerpt with the lines `system_prompt_from` names, as written,
    and copy each worker's `prompt_from` into `worker.instructions`.

    When ``as_text`` is given and every part of `system_prompt_from` reads as text (see
    ``prompt_text``), the prompt's text is put in it, and each part's text, in order, in
    ``part_texts`` when that is given. The save checks the quote against the lines as written,
    then keeps the text, in the excerpt and in each part's own copy."""
    _clear_copied_text(contract)
    reader = _PromptReader(source_root.resolve(), env_values=env_values)
    texts: list[str | None] | None = None if as_text is None else []
    parts, problems = reader.copy(
        contract.system_prompt_from, "system_prompt_from", texts=texts
    )
    copied_sources: list[Any] = []
    if parts and not problems:
        copied_sources.extend(contract.system_prompt_from)
        contract.system_prompt_excerpt = "\n\n".join(parts)
        contract.system_prompt_copied = True
        keep_parts = len(parts) > 1 or any(
            where.label or where.worker_id for where in contract.system_prompt_from
        )
        if keep_parts:
            for where, excerpt in zip(contract.system_prompt_from, parts):
                where.text = excerpt
        # All parts or none: a prompt partly text and partly code would be neither. And none when
        # the cleaner would change a part as written or resolved (a value masked beside its name):
        # the lines are then kept as written, which the save masks as it does any lines, never as
        # bare text.
        if (
            as_text is not None
            and texts
            and all(text is not None for text in texts)
            and _redact(list(parts)) == list(parts)
        ):
            plain = [text for text in texts if text is not None]
            if _redact(list(plain)) == list(plain):
                as_text.append("\n\n".join(plain))
                if part_texts is not None:
                    part_texts.extend(plain)

    for w_index, worker in enumerate(contract.workers):
        if not worker.prompt_from:
            continue
        w_texts: list[str | None] | None = None if as_text is None else []
        w_parts, w_problems = reader.copy(
            worker.prompt_from,
            f"workers[{w_index}].prompt_from",
            texts=w_texts,
            allow_dynamic_concat=True,
        )
        problems.extend(w_problems)
        if w_parts and not w_problems:
            worker.instructions = "\n\n".join(w_parts)
            if (
                w_texts
                and all(text is not None for text in w_texts)
                and _redact(list(w_parts)) == list(w_parts)
            ):
                w_plain = [text for text in w_texts if text is not None]
                if (
                    any(
                        _worker_part_needs_resolved_text(raw, plain)
                        for raw, plain in zip(w_parts, w_plain)
                    )
                    and _redact(list(w_plain)) == list(w_plain)
                ):
                    resolved_parts = [
                        cleaned
                        for text in w_plain
                        if (cleaned := textwrap.dedent(text).strip())
                    ]
                    if (
                        resolved_parts
                        and _redact(list(resolved_parts)) == list(resolved_parts)
                    ):
                        worker.instructions = "\n\n".join(resolved_parts)
            copied_sources.extend(worker.prompt_from)

    if copied_sources and not problems and contract.hard_constraints:
        per_rule = reader.collect_rule_bindings(copied_sources, contract)
        if rule_bindings is not None:
            rule_bindings.extend(per_rule)
        if resolve_rules:
            _apply_rule_bindings(contract, per_rule)
    return problems


def _without_nulls(value: Any) -> Any:
    """Treat JSON null like an omitted optional field, including in nested records."""
    if isinstance(value, dict):
        return {
            key: item if key == "failure_values" else _without_nulls(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, list):
        return [_without_nulls(item) for item in value if item is not None]
    return value


# Each selected eval is one judge call per call in the suite.
MOST_CHOSEN_EVALS = 6


def _new_receipt() -> str:
    return secrets.token_hex(4)


def _stop_message(destination: Path) -> str:
    said = failure_message(destination) or "This build can't go on."
    return f"{said} Don't submit again or do more work; tell the person."


# alk.yaml and the Compose files together; the largest real Compose file seen is 53 KB.
_SAVE_YAML_BYTES = 128 * 1024
# The save reads a Dockerfile only for its CMD; one larger than this is not read.
_SAVE_DOCKERFILE_BYTES = 64 * 1024


def _launch_command(
    source_root: Path, runtime: Runtime, subfolder: str | None
) -> list[str]:
    """The command the planner starts: ``runtime.command``, else, with no language either, the
    Dockerfile CMD it reads. That is the start folder's (the repository root, or the bound workdir
    in a subfolder), then the one in ``runtime.workdir``. Each folder is in the tree, and its
    Dockerfile is read only when it is a regular file, not a link, of at most
    ``_SAVE_DOCKERFILE_BYTES``. A folder with no Dockerfile, or one with no CMD, passes to the
    next; so does one whose Dockerfile is a folder or a link that leads to no regular file, since
    bundling reads neither. A Dockerfile left unread (a link to a file, or one past the budget or
    unreadable) ends the walk with no command: bundling may read it and start its CMD, so the
    planner's manifests decide, not the next folder's CMD."""
    if runtime.command or runtime.language.strip():
        return list(runtime.command)
    from .bundle_author_v2 import BundleAuthorError, DockerfileUnread, dockerfile_run

    root = source_root.resolve()
    workdir = (
        (root / runtime.workdir.strip()).resolve() if runtime.workdir.strip() else root
    )
    for folder in dict.fromkeys((workdir,) if subfolder else (root, workdir)):
        if not folder.is_relative_to(root) or not folder.is_dir():
            continue
        try:
            command = dockerfile_run(folder, largest=_SAVE_DOCKERFILE_BYTES)
        except DockerfileUnread:
            return []
        except BundleAuthorError:
            # A CMD the planner refuses (shell form, not JSON) names no runtime to read by;
            # the save's evidence falls back to the folder's own files.
            continue
        if command:
            return command
    return []


def _builds_a_sibling(
    source_root: Path, runtime: Runtime, subfolder: str
) -> str | None:
    """The refusal when the runtime's service builds another agent's folder, told to the model
    here because it can fix that. Any other fault in selecting is left for bundling to meet, as
    it does with no folder: the model can't repair a Compose file nobody can read."""
    from .bundle_author_v2 import _declared_runtime_environment

    # Overlays run `docker compose config`, and a file past real sizes takes seconds to read,
    # which the save would wait for; bundling refuses the same service, so they're left to it.
    if runtime.compose_overrides:
        return None
    try:
        folder = agent_folder(source_root, subfolder)
        manifest = folder / "alk.yaml"
        spent = 0
        if manifest.is_file():
            with manifest.open("rb") as handle:
                spent = len(handle.read(_SAVE_YAML_BYTES + 1))
        if spent > _SAVE_YAML_BYTES:
            return None
        select_runtime(
            source_root,
            runtime.model_dump(),
            # The values bundling sees, or this refuses what bundling accepts.
            public_environment={
                **_declared_runtime_environment(folder),
                **runtime_public_environment(runtime.model_dump()),
            },
            validate_environment_dependencies=False,
            compose_bytes=_SAVE_YAML_BYTES - spent,
        )
    except RuntimeSelectionError as refused:
        if str(refused).startswith(f"{COMPOSE_SERVICE_OUTSIDE_FOLDER}:"):
            return str(refused)
    except (ValueError, OSError, RuntimeError) as exc:
        # What the customer's files can make selecting raise; bundling selects again and owns
        # that failure. Anything else is a bug and isn't caught here. The type only: the message
        # can quote a line of the customer's file.
        _LOG.warning("sibling check skipped: %s", type(exc).__name__)
    return None


def _tools_in_agent_folder(
    scan_root: Path | None, subfolder: str | None, reached: list[Path] | None = None
) -> tuple[list[str], frozenset[str]]:
    """The browser tools this agent uses, which a sibling's aren't, and the limits that cut the
    scan. ``reached`` is filled with the code it reaches outside its folder."""
    if not scan_root or not subfolder:
        return browser_scan(scan_root)
    try:
        return browser_scan(scan_root, subfolder, reached)
    except SubfolderNotFound:
        # The folder check reports this; the model's reading shouldn't be refused for it too.
        return [], frozenset()


def _saved_env_need(destination: Path) -> str:
    """The environment-backed work kind (``computer_use`` or ``browser``) the saved contract carries,
    or empty when none."""
    from .understand import load

    try:
        contract = load(destination)
    except (OSError, ValueError):
        return ""
    if contract is None:
        return ""
    if DESKTOP in contract.environment_needs:
        return COMPUTER_USE
    if BROWSER in contract.environment_needs:
        return BROWSER
    return ""


def _needs_a_browser(destination: Path) -> bool:
    return bool(_saved_env_need(destination))


# The ask for a conversational agent's prompt and rules when the save has neither, by where the
# reading found the agent.
PROMPT_ASK_FROM_DEFINITION = (
    "no hard_constraints and no system_prompt_excerpt, for a conversational agent. Its prompt "
    "and rules are in the provider definition you were shown: quote the prompt in "
    "system_prompt_excerpt, with ... where you leave text out, and record its rules in "
    "hard_constraints."
)
PROMPT_ASK_UNREADABLE_DEFINITION = (
    "no hard_constraints and no system_prompt_excerpt, for a conversational agent. The build "
    "named a provider definition for it, but that definition could not be read, so its prompt "
    "is not available here and lines in this repository are not it. Record in hard_constraints "
    "any rules you can tell the agent follows, or send the contract again as it is."
)
PROMPT_ASK_FROM_SOURCE = (
    "no hard_constraints and no system_prompt_excerpt, for a conversational agent. Its prompt "
    "usually exists and often lives away from the main agent file — search the whole source "
    "for a long instructions string before deciding there is none. If you find it, name its "
    "lines in system_prompt_from so it is copied whole."
)


def contract_tools(
    destination: Path,
    available_evals: list[dict[str, Any]] | None = None,
    *,
    source_root: Path | None = None,
    scan_root: Path | None = None,
    require_setup_contract: bool = False,
    provider_owned_tools: bool = False,
    subfolder: str | None = None,
    save_checks: Mode | None = None,
    save_stand_in: str | None = None,
    provider_owned_state: bool = False,
    provider_profile: dict[str, Any] | None = None,
    declared_surface: Literal["browser", "desktop"] | None = None,
    declared_modality: Literal["chat"] | None = None,
) -> Any:
    """A server exposing ``submit_contract``, writing to ``destination`` on acceptance.

    ``available_evals`` is the platform's own eval catalogue when the job carried one. Absent, the
    contract simply chooses none, which is what every job did before the catalogue existed.

    ``save_checks`` picks where the checks that read the customer's files run (the default is the
    kit's); ``save_stand_in`` names a module whose stages replace the real ones in the child, for
    tests.

    ``provider_profile`` is the provider definition the reading is shown, when there is one. It is
    then the source of the agent's prompt: no repository lines are copied for it, and the save
    copies its whole prompt where code can take every text of it.
    """
    # Here rather than at the top: the checker's child imports this module.
    from . import save_checker
    from .save_checker import SAVE_DEADLINE, ChildKeepsEnding, NotInTime, Saved
    from .provider_import import whole_prompt

    # The provider's whole prompt, when one is in force and code can take every text of it:
    # taken once, here, and copied by every save of this stage.
    provider_prompt = (
        whole_prompt(provider_profile) if provider_profile is not None else None
    )

    events_schema = CompletedToolEvents.model_json_schema()
    events_schema["properties"]["failure_events"]["items"] = events_schema.pop("$defs")[
        "CompletedToolFailureEvent"
    ]
    sse_schema = HTTPStreamSpec.model_json_schema()
    sse_definitions = sse_schema.pop("$defs")

    def inline_sse_references(value):
        if isinstance(value, dict):
            reference = value.get("$ref")
            if reference:
                name = reference.rsplit("/", 1)[-1]
                return inline_sse_references(sse_definitions[name])
            return {key: inline_sse_references(item) for key, item in value.items()}
        if isinstance(value, list):
            return [inline_sse_references(item) for item in value]
        return value

    sse_schema = inline_sse_references(sse_schema)
    observation_schema = HttpObservation.model_json_schema()
    observation_schema["properties"]["parameters"]["additionalProperties"] = (
        observation_schema.pop("$defs")["ObservationParameter"]
    )
    observation_state_schema = HttpStateSnapshotContract.model_json_schema()
    _obs_state_op = observation_state_schema.pop("$defs")[
        "HttpStateSnapshotOperation"
    ]
    observation_state_schema["properties"]["snapshot"] = _obs_state_op
    observation_state_schema["properties"]["restore"] = _obs_state_op

    # Name to modality, empty or "any" for all. Refused here too, where it is still free to fix.
    offered_modality = {
        str(one.get("name") or "").strip(): str(one.get("modality") or "")
        .strip()
        .lower()
        for one in (available_evals or [])
        if isinstance(one, dict) and str(one.get("name") or "").strip()
    }
    offered = set(offered_modality)
    # Each of these is a nudge, not a wall: the first submission missing something that is
    # nearly always there gets sent back with directions, and a second submission is accepted.
    # A gate with no way through would permanently block the rare agent that genuinely lacks it,
    # and this stage cannot tell those two apart from the outside.
    nudged: set[str] = set()
    # What was quoted for the prompt when the lines named for it were refused.
    held: dict[str, str] = {}
    refused = False
    second_look = SecondLook(env_need_stood=_saved_env_need(destination))
    found: list[str] | None = None
    # Set with found, from the same scan: a later call skips the scan and must still see its cut.
    cut: frozenset[str] = frozenset()
    # Calls in one message check side by side, so the one sent last can finish first; it's the
    # model's last word, and an earlier call that finishes later mustn't write over it.
    sent = saved = 0
    # The customer's files are read where a crafted repository can't hold the conversation: the
    # checker owns the scan, which calls in one message share, and each save's checks.
    checker = save_checker.SaveChecker(
        scan_root=scan_root,
        source_root=source_root,
        subfolder=subfolder,
        mode=save_checks,
        stand_in=save_stand_in,
    )

    @tool(
        "submit_contract",
        "Submit the agent's testing contract: everything verifiably true about this agent, as "
        "one flat object. Every field is described in the schema; fill in what the source "
        "supports and leave the rest out.\n\n"
        "It is validated when you call it. If anything is wrong you get the whole list back at "
        "once, in terms of what to fix, and you submit again. For small repositories you read "
        "directly, verify against the files you read and submit directly; when you delegated parts "
        "of a large repository to `agent_reader` sub-agents, have one `agent_reader` check your "
        "draft before submitting.",
        # Nothing required, and that is deliberate. This layer runs before the tool body, so
        # anything it rejects never reaches the code that could have understood it — a contract
        # sent inside a wrapper is complete and correct, and is unwrapped a few lines below, but
        # only if it gets there. accept_contract is the single gate; it reports every problem at
        # once and says what to do about each.
        #
        # The descriptions are the point of this block. The schema is shown to the model before
        # it calls anything, so what is written here is the difference between a correct first
        # call and a sequence of rejected guesses.
        schema(
            {
                SECOND_LOOK_READ: {
                    "type": "string",
                    "description": "Only when a second look asked for it: the value it gave. "
                    "It is not part of the contract.",
                },
                "agent": {
                    "type": "string",
                    "description": "Short lower-case identifier, no spaces. Only a label for "
                    "the artifact folder.",
                },
                "one_liner": {
                    "type": "string",
                    "description": "One sentence: what this agent is for.",
                },
                "modality": {
                    "type": "string",
                    # Work kinds (browser, computer_use) normalize to chat + environment_needs;
                    # refused kinds (crawler) stop the build.
                    "enum": [*known_modalities(), COMPUTER_USE, *REFUSED_KINDS],
                    "description": "How this agent is run, read from its runtime. A voice "
                    "session (LiveKit, telephony, TTS/STT) is voice; a text conversation is chat; "
                    "an agent a person uses to carry out work by driving a web browser with a "
                    "browser library is browser, and one that acts through a screen (pixels, mouse "
                    "and keyboard) is computer_use; each takes its task in words, so record how it "
                    "is reached as for chat. One that fetches pages by rule with no model choosing "
                    "each step is crawler, which stops the build as not supported. "
                    "This decides how it is later run.",
                },
                "surface": {
                    "type": "object",
                    "description": "Browser/desktop agents only: the websites, desktop apps, and "
                    "collateral kinds the agent interacts with. Leave out for voice/chat agents.",
                    "properties": {
                        "sites": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "purpose": {"type": "string"},
                                    "host": {"type": "string"},
                                    "mode": {
                                        "type": "string",
                                        "enum": ["simulated", "live"],
                                    },
                                    "key_flows": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    },
                                },
                                "required": ["name", "purpose", "host"],
                            },
                        },
                        "desktop_apps": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "collateral_kinds": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": [
                                    "download",
                                    "upload",
                                    "workspace_file",
                                    "auth",
                                ],
                            },
                        },
                    },
                },
                "call_direction": {
                    "type": "string",
                    "enum": list(CALL_DIRECTIONS),
                    "description": "Voice only, and read from the agent's own instructions rather "
                    "than guessed. Outbound if it places the call and the person is not expecting "
                    'it ("you placed this call", "this is us calling about"); inbound if '
                    'people dial in to it ("callers dial in", "thanks for calling"). '
                    "Leave unset for chat, which a person always starts. This decides how the "
                    "simulated person is briefed: someone who did not dial has no opening request "
                    "to make.",
                },
                "agent_languages": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Voice only: the languages the agent's own instructions say it "
                    "speaks, for example ['English'] for 'respond in English only'. Leave empty when "
                    "its instructions do not say. The simulated caller's transcriber follows it.",
                },
                "conversational": {
                    "type": "boolean",
                    "description": "True if a person talks with it turn by turn. False for an "
                    "agent given one task and left to it.",
                },
                "system_prompt_excerpt": {
                    "type": "string",
                    "description": "The agent's own instructions, quoted. Often lives away from "
                    "the main agent file.",
                },
                "system_prompt_from": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "label": {"type": "string"},
                            "worker_id": {"type": "string"},
                        },
                        "required": ["path", "start_line", "end_line"],
                    },
                    "description": "Where the agent's whole prompt is written: every part it is "
                    "assembled from, in order, as a path relative to the source root and the first "
                    "and last line of each (with an optional label for each step in a prompt chain, "
                    "or worker_id when a part belongs to a declared worker). Name the lines of the "
                    "prompt's string itself, from the line it opens on to the line it closes on, not "
                    "the whole call around it. Once they are checked against your quote in "
                    "system_prompt_excerpt, these lines replace it, a string made only of plain "
                    "literals as its text and anything else as written: keep the quote too.",
                },
                # Nothing required inside it either: a model sent without its line reaches the
                # save, which says what is missing, instead of failing the whole call here.
                "model": {
                    "type": "object",
                    "properties": {
                        "provider": {"type": "string"},
                        "name": {"type": "string"},
                        "setting": {"type": "string"},
                        "path": {"type": "string"},
                        "line": {"type": "integer"},
                    },
                    "description": "The model the agent talks to the person with, read from its "
                    "source: provider as the source names it (openai, anthropic, google...; leave "
                    "out when it doesn't say), name exactly as written (letters, digits and "
                    ". _ : / @ - only), and the file (relative to "
                    "the source root) and line the name is written on. When the code reads the "
                    "model from an environment variable, in any language "
                    '(os.getenv("OPENAI_MODEL", "gpt-4o"), '
                    'process.env.OPENAI_MODEL ?? "gpt-4o"), give the variable\'s name, in '
                    "capitals, as setting, cite the line the code reads it on (where a wrapped "
                    "call starts), and give as name the default written for it, or no name "
                    "when it has none. One model; a voice agent's speech-to-text and "
                    "text-to-speech models don't count. Leave model out when the name is only "
                    "fetched from elsewhere at run time.",
                },
                "hard_constraints": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Rules it must obey, in the source's own words. The agent "
                    "under test is told these and graded against them.",
                },
                "rule_sources": {
                    "type": "array",
                    "description": "For each rule read from a file of the agent's material (a policy or knowledge "
                    "document, a prompt file): the rule exactly as written in hard_constraints, the file relative "
                    "to the source root, and the line it comes from quoted exactly. Leave a rule out when no one "
                    "line states it.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "rule": {"type": "string"},
                            "file": {"type": "string"},
                            "quote": {"type": "string"},
                        },
                        "required": ["rule", "file", "quote"],
                    },
                },
                "tools": {
                    "type": "array",
                    "description": "Every tool the agent really has. Everything downstream is "
                    "built from these, so a tool without its arguments cannot be tested.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": "The exact callable name the model emits.",
                            },
                            "args": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Exact parameter names, in order.",
                            },
                            "arg_types": {
                                "type": "object",
                                "description": "Declared type per argument where the source "
                                'states one: {"recipient_ids": "list[str]"}.',
                            },
                            "arg_values": {
                                "type": "object",
                                "description": "Real permitted values per argument where it is "
                                "constrained to a set, an enum or a lookup: "
                                '{"priority": ["low", "normal", "urgent"]}.',
                            },
                            "arg_units": {
                                "type": "object",
                                "description": "The unit or format of every amount, duration, date or "
                                "time argument whose name does not say it, from the code that reads it, the "
                                "data it holds or what the person you work with said; when the code and "
                                "their words disagree, the code's: "
                                '{"<an amount field>": "<its minor unit and currency>", "timeout": "milliseconds"}.',
                            },
                            "arg_required": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": 'Arguments the tool cannot be called without, from the code (a parameter with no default) or the provider\'s schema (its `required` list): ["order_id"]. Leave out an argument that has a default.',
                            },
                            "arg_bounds": {
                                "type": "object",
                                "description": 'The lowest and highest value a number argument accepts, where the code or the provider\'s schema states one (a check, `ge`/`le`, `minimum`/`maximum`): {"quantity": {"min": 1, "max": 10}}. Only the sides that are stated.',
                            },
                            "returns": {
                                "type": "object",
                                "description": "Every field the tool hands back, with its type and, where the "
                                "name does not say it, its unit or format, read from the code that builds the "
                                "result or the record it returns: "
                                '{"<an id field>": "string", "<an amount field>": "integer, <its minor unit and '
                                'currency>"}.',
                            },
                            "tables_read": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "The world's tables the tool reads, declared from its code.",
                            },
                            "tables_changed": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "The world's tables the tool adds to, changes or deletes from, "
                                "declared from its code.",
                            },
                            "world_free": {
                                "type": "boolean",
                                "description": "True only when the tool's code touches no table of the world and "
                                "no service: it keeps the agent's own session memory or computes from its "
                                "arguments alone. False when unsure.",
                            },
                            "description": {"type": "string"},
                            "requires": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Tools that must have run before this one stops "
                                "refusing, read from a guard in its own body. Only state the agent "
                                "builds during the conversation counts: a quote taken, an option "
                                "selected. Identity established when the call opens does not, "
                                "since it holds before any tool runs. Empty means callable first "
                                "thing, and naming a tool that is not gated makes every future "
                                "test of it replay a preamble it never needed.",
                            },
                            "refuses": {
                                "type": "string",
                                "description": "Every refusal that depends on an argument's value "
                                "or on something outside the call, each with what it waits for, and "
                                "every refusal the code returns as an ordinary value rather than an "
                                "error. Read from the tool, the helpers it calls and the service "
                                "behind it.",
                            },
                            "refusals": {
                                "type": "array",
                                "description": "Each refusal in `refuses` that turns on a field of a record the "
                                "call names, as structure, when the tool's code or the service behind it shows it: "
                                "the HTTP `status` it answers, the `table` and the `column` the call's `argument` is "
                                "matched on, the record's `field` and the `values` that refuse (at least one), and "
                                "the `message` the code gives. A record carrying a fault in the agent's "
                                "own data (a payment that times out) is one. The world scenarios are proved on "
                                "answers each the same way.",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "status": {"type": "integer"},
                                        "table": {"type": "string"},
                                        "column": {"type": "string"},
                                        "argument": {"type": "string"},
                                        "field": {"type": "string"},
                                        "values": {"type": "array"},
                                        "message": {"type": "string"},
                                    },
                                    "required": [
                                        "status",
                                        "table",
                                        "column",
                                        "argument",
                                        "field",
                                        "values",
                                    ],
                                },
                            },
                            "effects": {
                                "type": "string",
                                "description": "What a successful call reads, creates and changes, "
                                "and what earlier state it clears, which a later step then has to "
                                "produce again.",
                            },
                            "inputs_from": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "Arguments whose value must come from an earlier "
                                "tool's output, as argument name to that tool's name.",
                            },
                        },
                        # Nothing required: a tool genuinely taking no arguments is ordinary,
                        # and requiring args here rejects the whole contract because of one.
                        # That every tool has none is the real defect, and validate_contract
                        # is where it is caught, with an explanation.
                    },
                },
                "workers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "tools": {"type": "array", "items": {"type": "string"}},
                            "allowed_tools": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "binding": {
                                "type": "string",
                                "enum": ["separate", "shared"],
                            },
                            "address_env": {"type": "string"},
                            "process": {"type": "string"},
                            "instructions": {"type": "string"},
                            "prompt_from": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "path": {"type": "string"},
                                        "start_line": {"type": "integer"},
                                        "end_line": {"type": "integer"},
                                    },
                                    "required": ["path", "start_line", "end_line"],
                                },
                            },
                            "parent": {"type": "string"},
                            "transitions": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["id"],
                    },
                    "description": "Agents or orchestration nodes this app delegates or routes work through, if any: "
                    "an id no other worker has, the name the app gives the node or agent (its spans carry it), the "
                    "names of the tools above that it holds, separate when its tools run through code of their own, "
                    "with address_env naming the environment variable that code reads for its tools' base address, "
                    "allowed_tools when it may use fewer tools than its code holds, process naming the environment "
                    "process that runs it alone when the app serves it as its own service, prompt_from (file and line "
                    "range where its prompt is written) or instructions (if built dynamically), parent (the parent "
                    "worker id for nested sub-agents; omit for direct children of the coordinator), and transitions "
                    "(ids of downstream workers or nodes it delegates, routes, or hands off to). A node that only "
                    "routes work between other nodes, with no model, prompt, or tools, is still a worker: include it "
                    "with empty tools and instructions and transitions naming its downstream nodes. Leave out for a "
                    "single agent that hands no work on.",
                },
                "data_schema": {
                    "type": "object",
                    "description": "The shape of the records the agent works on: which fields "
                    "each kind of record has.",
                },
                "base_environment": {
                    "type": "object",
                    "description": "Its real starting data, reproduced exactly — including "
                    "anything that looks like a mistake. The world is a replica, not a "
                    "corrected version.",
                },
                "runtime_dependencies": {
                    "type": "array",
                    "description": "External runtime connections such as RTC transport and model "
                    "inference providers. These use the supplied configuration/credentials; "
                    "they are not business-world stores or services to recreate. Never put "
                    "business databases, files, queues or tools backends here.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "description": "Exactly one of: transport, inference.",
                            },
                            "what": {"type": "string"},
                            "engine": {"type": "string"},
                            "reached": {
                                "type": "object",
                                "properties": {
                                    "dsn_env": {
                                        "type": "string",
                                        "description": "Environment variable NAME, never its secret value",
                                    },
                                },
                            },
                        },
                        "required": ["name"],
                    },
                },
                "dependencies": {
                    "type": "array",
                    "description": "Business-world dependencies only. Put RTC transport and model "
                    "provider connections in runtime_dependencies instead. Everything this agent reaches for that has to exist before "
                    "it can work, so the next stage knows what to build. A datastore, a service "
                    "it calls over HTTP, a file it reads, a queue it publishes to. The world is "
                    "a sandbox and nothing reaches outside it, so each of these is built inside "
                    "it — the agent's call goes to something real that happens to be ours.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "description": "datastore, service, file, queue, or whatever "
                                "this actually is.",
                            },
                            "what": {
                                "type": "string",
                                "description": "What it holds or answers, and what the agent "
                                "needs from it.",
                            },
                            "used_by": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "The tools that cannot work without it.",
                            },
                            "engine": {
                                "type": "string",
                                "description": "The exact database/service engine the agent uses.",
                            },
                            "version": {
                                "type": "string",
                                "description": "The engine version where the source pins one.",
                            },
                            "reached": {
                                "type": "object",
                                "description": "The agent's existing connection seam. Record "
                                "where secrets come from, never their values.",
                                "properties": {
                                    "dsn_env": {"type": "string"},
                                    "config_key": {"type": "string"},
                                    "host": {"type": "string"},
                                    "port": {"type": "integer"},
                                    "database": {"type": "string"},
                                    "user": {"type": "string"},
                                    "password_from": {"type": "string"},
                                    "loader_module": {"type": "string"},
                                    "loader_function": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "real_use_cases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "What this agent is for, one plain sentence each. These are "
                    "capabilities, not test cases: 'cancel an order that has not shipped', not "
                    "a narrated situation with a customer, a name and an outcome. Each one is "
                    "something the agent's own text says it does, never stretched from a passing "
                    "word or a tool name. Scenarios are written later, from these.",
                },
                "caller_identity": {
                    "type": "string",
                    "description": "How the agent knows who it is talking to (the number they "
                    "call from, a login, an account id passed in), and what it loads from that "
                    "before any tool runs (their account, an order or booking already in flight). "
                    "Read it from the code that starts a session. Empty only when the agent never "
                    "identifies the person.",
                },
                "notes": {
                    "type": "string",
                    "description": "Free-form, yours. Anything else worth carrying forward: "
                    "quirks, traps, a plausible name that does not exist, an id that looks like "
                    "a typo but is real. Shown verbatim to every later stage.",
                },
                "open_questions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "What the source did not settle and you could not ask about.",
                },
                "chosen_evals": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Names of platform evals this agent should be judged by, "
                    f"at most {MOST_CHOSEN_EVALS}, taken only from the catalogue in your "
                    "briefing. Choose the ones that judge how the agent conducted the "
                    "conversation, which its scenarios' own checks cannot see, and only from "
                    "the section matching the modality you record here. Leave it out where the "
                    "catalogue offers nothing this agent can be judged by; an eval whose inputs "
                    "this agent never produces scores it against nothing, and an eval for spoken "
                    "calls means nothing for a chat agent.",
                },
                "implementation": {
                    "type": "string",
                    "enum": ["present", "absent", "partial"],
                    "description": "Whether the agent ships working code for its tools, as "
                    "opposed to only declaring them. The environment runs the agent's own code "
                    "wherever it exists, so this decides whether anything gets written for it.",
                },
                "tool_entrypoints": {
                    "type": "array",
                    "description": "How to reach the agent's own implementation of each tool. "
                    "One entry per tool that has code. Without this the environment has to write "
                    "a replacement, which tests our reading of the agent instead of the agent.",
                    "items": TOOL_ENTRY_SCHEMA,
                },
                "refusal_signature": {
                    "type": "string",
                    "description": "How this agent's own code says no in a value it returns "
                    "rather than by raising, described so it can be recognised, e.g. a string "
                    "beginning with a particular marker. Production code often reports failure "
                    "this way, and without this a refusal is recorded as a success, which hides "
                    "the behaviour most worth testing.",
                },
                "data_store": {
                    "type": "object",
                    "description": "What the agent's tools read and write, and how to point them "
                    "at a different one. Explicitly declare kind, including none for a stateless "
                    "agent, during autonomous source setup.",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "description": "postgres, clickhouse, mysql, sqlite, in_process for "
                            "state held in memory, filesystem for file-backed state, or none.",
                        },
                        "configured_by": {
                            "type": "string",
                            "description": "How the code chooses its connection: the environment "
                            "variable it reads, the config file, or the constructor argument. "
                            "This is what makes substituting a store possible without editing "
                            "the agent, so say if it is hardcoded. This is the sentence for "
                            "people; when the code reads an environment variable or a file, "
                            "also record it exactly in configuration.",
                        },
                        "configuration": {
                            "type": "object",
                            "description": "The same seam named exactly, so it can be set without "
                            "reading a name out of configured_by's sentence. Give it whenever the "
                            "code reads its connection or location from an environment variable "
                            "or a file; leave it out when it is hardcoded.",
                            "properties": {
                                "source": {
                                    "type": "string",
                                    "enum": [
                                        "environment",
                                        "file",
                                        "provider_field",
                                        "system_prompt",
                                    ],
                                    "description": "`environment` when the code reads an "
                                    "environment variable, `file` when it reads a config file. "
                                    "`provider_field` when a hosted provider's agent settings "
                                    "hold it under a field. "
                                    "`system_prompt` when it is written into the agent's prompt.",
                                },
                                "ref": {
                                    "type": "string",
                                    "description": "For `environment`, the variable's exact name "
                                    "and nothing else, e.g. DATABASE_URL. For `file`, the path. "
                                    "For `provider_field`, the field's name. For `system_prompt`, "
                                    "the line of the prompt that states it.",
                                },
                                "section": {
                                    "type": "string",
                                    "description": "The key or section inside a file, if any.",
                                },
                            },
                            "required": ["source", "ref"],
                        },
                        "schema_from": {
                            "anyOf": [
                                {"type": "string"},
                                {"type": "array", "items": {"type": "string"}},
                            ],
                            "description": "Where the schema comes from: its migrations, a DDL "
                            "file, or its ORM models. Give a single path/directory string or a "
                            "list of paths in apply order (one path per entry).",
                        },
                        "loaded_by": {
                            "type": "string",
                            "description": "The agent's own loader, if it has one that builds "
                            "its starting data, as module and callable.",
                        },
                        "loader_module": {
                            "type": "string",
                            "description": "The module that loader is imported from, so it can "
                            "be called rather than reimplemented.",
                        },
                        "loads": {
                            "type": "string",
                            "enum": ["", "start", "each_call"],
                            "description": "When that loader runs, read from the code: `start` when "
                            "the agent loads its data once as it starts, `each_call` when it reads "
                            "it again on every request. Empty when the code does not show it.",
                        },
                        "version": {
                            "type": "string",
                            "description": "The engine version, where the agent pins one.",
                        },
                        "config_key": {
                            "type": "string",
                            "description": "Where a config file holds the connection instead, as "
                            "a dotted path such as database.url.",
                        },
                        "host": {
                            "type": "string",
                            "description": "The host the agent expects. Record it even when it "
                            "is hardcoded: a hardcoded name is not a dead end, it is a name our "
                            "store can answer to.",
                        },
                        "port": {
                            "type": "integer",
                            "description": "The port it expects.",
                        },
                        "database": {
                            "type": "string",
                            "description": "The database name it expects. Ours is created with "
                            "exactly this name rather than the agent being changed.",
                        },
                        "user": {
                            "type": "string",
                            "description": "The user it connects as.",
                        },
                        "password_from": {
                            "type": "string",
                            "description": "Where the password comes from, never the password "
                            "itself. A contract is written to disk and read by people, so a "
                            "secret in it outlives the run that needed it.",
                        },
                    },
                },
                "runtime": {
                    "type": "object",
                    "description": "What it takes to run the agent's code.",
                    "properties": {
                        "language": {
                            "type": "string",
                            "description": Runtime.model_fields["language"].description,
                        },
                        "version": {"type": "string"},
                        "install": {
                            "type": "string",
                            "description": Runtime.model_fields["install"].description,
                        },
                        "extras": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": Runtime.model_fields["extras"].description,
                        },
                        "requirements_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": Runtime.model_fields[
                                "requirements_files"
                            ].description,
                        },
                        "observations": {
                            "type": "object",
                            "maxProperties": 32,
                            "additionalProperties": observation_schema,
                        },
                        "observation_state": {
                            **observation_state_schema,
                            "description": Runtime.model_fields[
                                "observation_state"
                            ].description,
                        },
                        "workspaces": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                            "description": Runtime.model_fields[
                                "workspaces"
                            ].description,
                        },
                        "config_files": {
                            "type": "object",
                            "additionalProperties": RuntimeConfigFile.model_json_schema(),
                            "description": "Source-relative dotenv instance resources. Public values and declared target-provider aliases only; confidential files remain outside build contexts.",
                        },
                        "directories": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Source-relative missing writable bind directories created independently per instance.",
                        },
                        "secret_files": {
                            "type": "object",
                            "additionalProperties": {
                                "type": "array",
                                "items": RuntimeSecretFile.model_json_schema(),
                            },
                            "description": "Confidential files by selected service. Bind declared target-provider aliases to absolute container destinations; never include secret values.",
                        },
                        "workdir": {
                            "type": "string",
                            "description": "Where in the source imports resolve from, if not the "
                            "root.",
                        },
                        "execution": {
                            "type": "string",
                            "enum": ["auto", "native", "compose"],
                            "description": "Select native or compose explicitly from source evidence. auto preserves legacy discovery.",
                        },
                        "service": {
                            "type": "string",
                            "description": "Exact selected Compose service. Its dependency closure is retained.",
                        },
                        "additional_services": {
                            "type": "array",
                            "maxItems": 32,
                            "uniqueItems": True,
                            "items": {
                                "type": "string",
                                "maxLength": 128,
                                "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]*$",
                            },
                            "description": "Additional source-declared Compose roots needed by this workflow. Their declared dependency closures are retained alongside service. Requires explicit compose_file and service; exclude service itself. Never infer roots from environment URLs.",
                        },
                        "tool_service": {
                            **RuntimeToolService.model_json_schema(),
                            "description": Runtime.model_fields[
                                "tool_service"
                            ].description,
                        },
                        "required_environment": {
                            "type": "object",
                            "additionalProperties": {
                                "type": "array",
                                "items": {"type": "string"},
                                "uniqueItems": True,
                            },
                            "description": Runtime.model_fields["required_environment"].description,
                        },
                        "compose_file": {
                            "type": "string",
                            "description": "Repository-relative path to the submitted Compose file to run "
                            "when the repository contains more than one. Never invent one.",
                        },
                        "compose_image_services": {
                            "type": "array",
                            "maxItems": 64,
                            "uniqueItems": True,
                            "items": {
                                "type": "string",
                                "maxLength": 128,
                                "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]*$",
                            },
                            "description": Runtime.model_fields[
                                "compose_image_services"
                            ].description,
                        },
                        "compose_overrides": {
                            "type": "array",
                            "maxItems": 8,
                            "uniqueItems": True,
                            "items": {"type": "string", "maxLength": 1024},
                            "description": "Ordered repository-relative source Compose overlays applied after compose_file using the native Compose CLI. Requires explicit compose_file and service. Never synthesize overlays or change upstream files.",
                        },
                        "dockerfile": {
                            "type": "string",
                            "description": "Repository-relative Dockerfile to build from, only "
                            "with execution=auto. Leave empty with execution=native (the process "
                            "runs command) or compose (the service names its own build). Never "
                            "fill it just because the repository has a Dockerfile.",
                        },
                        "command": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Exact argv for the submitted process when the "
                            "repository has no container entrypoint. Leave empty only when one "
                            "conventional entrypoint is unambiguous in source.",
                        },
                        "context_excludes": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Repository-relative large generated outputs or "
                            "documentation or repeated test-only patterns to omit from a generated "
                            "build context. Simple * and ** patterns are supported. Never omit "
                            "runtime source, dependency manifests, seed data, or tool data.",
                        },
                        "platform": {
                            "type": "string",
                            "description": "Container target declared by the repository, such "
                            "as linux/amd64. Preserve it exactly; never infer one from the "
                            "runner machine.",
                        },
                        "interface": {
                            "type": "object",
                            "description": "For a chat agent, the existing ingress exposed by "
                            "the submitted runtime. Record only an endpoint the repository "
                            "actually implements; never invent a gateway or route.",
                            "properties": {
                                "kind": {
                                    "type": "string",
                                    "enum": [
                                        "http",
                                        "websocket",
                                        "callable",
                                        "command",
                                        "mcp",
                                    ],
                                    "description": RuntimeInterface.model_fields[
                                        "kind"
                                    ].description,
                                },
                                "entrypoint": {
                                    "type": "string",
                                    "description": RuntimeInterface.model_fields[
                                        "entrypoint"
                                    ].description,
                                },
                                "mcp_tool": {
                                    "type": "string",
                                    "description": RuntimeInterface.model_fields[
                                        "mcp_tool"
                                    ].description,
                                },
                                "mcp_arg_name": {
                                    "type": "string",
                                    "description": RuntimeInterface.model_fields[
                                        "mcp_arg_name"
                                    ].description,
                                },
                                "protocol": {
                                    "type": "string",
                                    "enum": ["fi.alk", "openai_chat", "json_template"],
                                    "description": RuntimeInterface.model_fields[
                                        "protocol"
                                    ].description,
                                },
                                "model": {
                                    "type": "string",
                                    "description": "For openai_chat: exact source-owned model "
                                    "or profile identifier accepted by this endpoint. Read it "
                                    "from the source API or configuration; do not substitute "
                                    "the backing provider model unless the endpoint expects it.",
                                },
                                "port": {
                                    "type": "integer",
                                    "description": "Container port the submitted chat service "
                                    "listens on.",
                                },
                                "path": {
                                    "type": "string",
                                    "description": "Exact POST path for one conversational turn. "
                                    "Placeholders may use canonical inputs or prior setup "
                                    "captures, in path segments or query parameter values "
                                    "(key={{name}}); values are percent-encoded. Never in the "
                                    "host, query keys, or fragment.",
                                },
                                "health_path": {
                                    "type": "string",
                                    "description": "Optional existing GET readiness path.",
                                },
                                "include_tools": {
                                    "type": "boolean",
                                    "description": "Whether the endpoint accepts tool schemas "
                                    "with each request.",
                                },
                                "request_template": {
                                    "description": "For json_template only: the exact JSON body "
                                    "accepted by one turn. Supported placeholders include "
                                    "{{thread_id}}, {{execution_id}}, {{turn_index}}, "
                                    "{{scenario_name}}, {{messages}}, {{new_message}}, "
                                    "{{new_message_content}}, {{tools}}, {{metadata}}, plus any "
                                    "names declared in request_variables or captured by "
                                    "setup_requests. A whole-value placeholder preserves "
                                    "arrays/objects; embedded placeholders become strings. Use "
                                    "{{thread_id}} only for opaque session/user namespaces (such "
                                    "as a dynamically created session user). When the endpoint "
                                    "validates a domain caller/entity ID (such as requester_id, "
                                    "employee_id, customer_id, or account_id) against its "
                                    "directory or store, declare it in request_variables with a "
                                    "valid fixture default and reference {{<name>}} here. "
                                    "Unknown placeholders are rejected.",
                                },
                                "response_path": {
                                    "type": "string",
                                    "description": RuntimeInterface.model_fields[
                                        "response_path"
                                    ].description,
                                },
                                "refusal_path": {
                                    "type": "string",
                                    "description": RuntimeInterface.model_fields[
                                        "refusal_path"
                                    ].description,
                                },
                                "sse": {
                                    **sse_schema,
                                    "description": RuntimeInterface.model_fields[
                                        "sse"
                                    ].description,
                                },
                                "completed_tools": CompletedToolRows.model_json_schema(),
                                "completed_tool_events": events_schema,
                                "local_auth": LocalHttpAuth.model_json_schema(),
                                "command_input": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "description": RuntimeInterface.model_fields["command_input"].description,
                                    "properties": {
                                        "mode": {
                                            "type": "string",
                                            "enum": [member.value for member in CommandInputMode],
                                            "description": CommandInput.model_fields["mode"].description,
                                        },
                                        "filename": {
                                            "type": "string",
                                            "pattern": COMMAND_INPUT_FILENAME_PATTERN,
                                            "description": CommandInput.model_fields["filename"].description,
                                        },
                                    },
                                },
                                "mode": {
                                    "type": "string",
                                    "enum": ["", "persistent"],
                                    "description": RuntimeInterface.model_fields[
                                        "mode"
                                    ].description,
                                },
                                "end_marker": {
                                    "type": "string",
                                    "maxLength": 128,
                                    "description": RuntimeInterface.model_fields[
                                        "end_marker"
                                    ].description,
                                },
                                "frames": {
                                    **sse_schema,
                                    "description": RuntimeInterface.model_fields[
                                        "frames"
                                    ].description,
                                },
                                "session_path": {
                                    "type": "string",
                                    "description": RuntimeInterface.model_fields[
                                        "session_path"
                                    ].description,
                                },
                                "setup_secrets": {
                                    "type": "object",
                                    "additionalProperties": {"type": "string"},
                                    "maxProperties": 16,
                                    "description": "Map private setup placeholder names to declared target-provider secret aliases. Values resolve privately into setup bodies/headers only. Never put credential values in this declaration.",
                                },
                                "request_variables": {
                                    "type": "object",
                                    "additionalProperties": {"type": "string"},
                                    "maxProperties": 16,
                                    "description": RuntimeInterface.model_fields[
                                        "request_variables"
                                    ].description,
                                },
                                "failure_rule": {
                                    "type": "object",
                                    "required": ["status_path"],
                                    "oneOf": [
                                        {"required": ["failure_values"]},
                                        {"required": ["success_values"]},
                                    ],
                                    "description": "Optional source-declared application failure envelope for HTTP 2xx responses only. Only set when status_path is present on every healthy HTTP 2xx response; leave null for HTTP 4xx/5xx error bodies (e.g. FastAPI detail) or optional keys absent on healthy 200 responses. Never infer failures from an arbitrary error field.",
                                    "properties": {
                                        "status_path": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 512,
                                        },
                                        "failure_values": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 32,
                                            "items": {
                                                "type": [
                                                    "string",
                                                    "number",
                                                    "boolean",
                                                    "null",
                                                ]
                                            },
                                        },
                                        "success_values": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 32,
                                            "items": {
                                                "type": [
                                                    "string",
                                                    "number",
                                                    "boolean",
                                                    "null",
                                                ]
                                            },
                                            "description": "Alternative to failure_values. Any status outside this explicit successful set fails, including missing status fields. Preserve JSON scalar types: [null] for JSON null, [0] for numeric zero, [false] for boolean false. An empty list is invalid.",
                                        },
                                        "message_path": {
                                            "type": "string",
                                            "maxLength": 512,
                                        },
                                    },
                                },
                                "headers_template": {
                                    "type": "object",
                                    "additionalProperties": {"type": "string"},
                                    "maxProperties": 32,
                                    "description": RuntimeInterface.model_fields[
                                        "headers_template"
                                    ].description,
                                },
                                "setup_requests": {
                                    "type": "array",
                                    "maxItems": 8,
                                    "description": "Source-evidenced HTTP requests that must run "
                                    "once before the first turn, such as creating a session. Paths "
                                    "and JSON bodies accept the same placeholders. If a response "
                                    "creates an identifier, capture it by dotted response path and "
                                    "use the capture name as {{name}} in later templates.",
                                    "items": {
                                        "type": "object",
                                        "required": ["path"],
                                        "properties": {
                                            "method": {
                                                "type": "string",
                                                "enum": ["GET", "POST", "PUT", "PATCH"],
                                            },
                                            "path": {"type": "string"},
                                            "body_template": {},
                                            "encoding": {
                                                "type": "string",
                                                "enum": ["json", "form"],
                                            },
                                            "headers_template": {
                                                "type": "object",
                                                "description": RuntimeHttpSetupRequest.model_fields[
                                                    "headers_template"
                                                ].description,
                                                "additionalProperties": {
                                                    "type": "string"
                                                },
                                                "maxProperties": 32,
                                            },
                                            "capture_headers": {
                                                "type": "object",
                                                "additionalProperties": {
                                                    "type": "string"
                                                },
                                                "maxProperties": 16,
                                                "description": "Map placeholder names to response header names. Use capture for JSON response fields; cookies are automatic.",
                                            },
                                            "failure_rule": {
                                                **RuntimeHttpFailureRule.model_json_schema(),
                                                "oneOf": [
                                                    {"required": ["failure_values"]},
                                                    {"required": ["success_values"]},
                                                ],
                                                "description": "Optional source-declared application status rule for this setup response. Checked after HTTP status and before captures or the next request. Use it when HTTP success can contain application failure.",
                                            },
                                            "accepted_statuses": {
                                                "type": "array",
                                                "items": {"type": "integer"},
                                                "maxItems": 16,
                                            },
                                            "capture": {
                                                "type": "object",
                                                "description": "Map safe placeholder names to "
                                                "dotted/list paths in this setup response, for "
                                                'example {"session_id": "id"}.',
                                                "additionalProperties": {
                                                    "type": "string"
                                                },
                                                "maxProperties": 16,
                                            },
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
            [],
        ),
    )
    async def submit_contract(args: dict[str, Any]) -> dict[str, Any]:
        payload = dict(unwrapped(args))
        if provider_profile is not None:
            # The provider's definition is what runs, so repository lines can't be the prompt.
            payload.pop("system_prompt_from", None)
        # The quote as the contract will read it: under any alias, a list joined.
        excerpt = prompt_quote(_without_nulls(payload))
        if not excerpt.strip():
            excerpt = ""
        # Held before anything can send this call back (a nudge, a refusal, a schema problem), so
        # lines named later without a quote are checked against the reading's latest one. A short
        # quote is held only while nothing longer is: it says less.
        if quote_pieces(excerpt) or (
            says_something(excerpt) and not quote_pieces(held.get("prompt-quote", ""))
        ):
            held["prompt-quote"] = excerpt
        # What this call was already asked, as it stood when the call was sent: a call sent in the
        # same message as one that is refused hasn't seen that refusal yet.
        asked_before = set(nudged)
        receipt = payload.pop(SECOND_LOOK_READ, None) or (
            args.get(SECOND_LOOK_READ) if isinstance(args, dict) else None
        )
        nonlocal refused, found, cut, sent, saved

        def _end_the_stage(worn: ChildKeepsEnding) -> dict[str, Any]:
            nonlocal refused
            # Set first, as for the agent-type refusal: no resubmission gets through.
            refused = True
            write_failure_file(
                HarnessFailure(
                    domain=FailureDomain.AGENT,
                    stage=HarnessStage.UNDERSTANDING_AGENT,
                    code="save_checks_child_keeps_ending",
                    message=str(worn),
                    retryable=False,
                    details={"deaths": worn.deaths},
                ),
                destination,
            )
            return _ok(_stop_message(destination))

        # Taken before the scan's wait: a call already running when a look went out hasn't read it.
        looked_before = second_look.given
        sent += 1
        mine = sent
        if refused or (destination / FAILURE_FILE).is_file():
            return _ok(_stop_message(destination))
        # One deadline for everything this call waits on, so waiting on the scan leaves the
        # checks less time rather than starting the clock again.
        deadline = asyncio.get_running_loop().time() + SAVE_DEADLINE
        # Likewise one count of the session's failures: one that lands while this call scans is
        # this call's to report when it checks, not one to send again and find cut.
        seen = checker.failures_seen()
        if found is None:
            try:
                answer = await checker.scan(deadline=deadline, seen=seen)
            except ChildKeepsEnding as worn:
                return _end_the_stage(worn)
            if isinstance(answer, NotInTime):
                return answer.response
            found, cut = answer.found, answer.cut
            # A call running alongside this one may have refused while this one waited.
            if refused or (destination / FAILURE_FILE).is_file():
                return _ok(_stop_message(destination))
        if declared_surface is not None:
            # For remote CUA endpoints the job's surface metadata is authoritative: discard any
            # model-guessed modality or environment_needs, skip the source-oriented second-look
            # gate, and forbid customer-defined tools (actions come from the harness surface tools).
            payload.pop("environment_needs", None)
            if payload.get("tools"):
                return _problems(
                    [
                        f"a remote CUA endpoint has no tools of its own; its actions are the "
                        f"harness's {declared_surface} tools. Submit with an empty `tools` list."
                    ]
                )
            payload["modality"] = "chat"
            payload["environment_needs"] = [declared_surface]
            _merge_job_surface_defaults(
                payload,
                destination=destination,
                env_needs=payload["environment_needs"],
            )
            if declared_surface == BROWSER and not isinstance(
                payload.get("surface"), dict
            ):
                payload["surface"] = {
                    "sites": [],
                    "desktop_apps": [],
                    "collateral_kinds": [],
                }
        else:
            if declared_modality is not None:
                payload["modality"] = declared_modality
            claimed = modality_text(payload.get("modality"))
            if claimed and not is_browser(claimed) and claimed not in known_modalities():
                return _problems(
                    [
                        f"{claimed!r} is not a modality. Use voice or chat; browser if its main job "
                        "is work done by driving a web browser; computer_use if it acts through a "
                        "screen; crawler if it fetches pages by rule."
                    ]
                )
            verdict = second_look.verdict(
                claimed, receipt, found, given_before=looked_before, cut=cut
            )
            if verdict == "refuse":
                # Set first: if the write fails, the model must not get a resubmission through.
                refused = True
                # First: an earlier reading in this folder would otherwise build the agent just
                # refused, even if the write below fails.
                try:
                    (destination / "contract.json").unlink(missing_ok=True)
                finally:
                    write_failure_file(
                        agent_type_failure(found, reading_kind(claimed)), destination
                    )
                return _ok(_stop_message(destination))
            if verdict == "second_look":
                return _problems(
                    [second_look.issue(claimed, found, _new_receipt(), cut=cut)]
                )
            # What the agent needs from its environment is set here, after the look, and nowhere
            # else. A browser or computer-use agent is reached as a chat agent is, so every chat check below runs.
            raw_requested_needs = payload.pop("environment_needs", None)
            work_kind = reading_kind(claimed)
            if work_kind in ENVIRONMENT_NEED_FOR_KIND:
                payload["modality"] = "chat"
                needs_set: set[str] = {ENVIRONMENT_NEED_FOR_KIND[work_kind]}
                valid_surface_needs = {BROWSER, DESKTOP}
                requested_valid: set[str] = set()
                if isinstance(raw_requested_needs, (list, tuple)):
                    requested_valid = {
                        str(n).strip().lower()
                        for n in raw_requested_needs
                        if isinstance(n, str)
                        and str(n).strip().lower() in valid_surface_needs
                    }
                # Allow hybrid ["browser", "desktop"] when explicitly declared on a CUA reading or
                # when the source scan detects both browser and computer-use tools.
                if requested_valid == valid_surface_needs:
                    needs_set.update(valid_surface_needs)
                elif tools_of(BROWSER, found) and tools_of(COMPUTER_USE, found):
                    raw_surface = payload.get("surface")
                    desktop_explicit_empty_sites = (
                        work_kind == COMPUTER_USE
                        and isinstance(raw_surface, dict)
                        and "sites" in raw_surface
                        and not raw_surface.get("sites")
                    )
                    if not desktop_explicit_empty_sites:
                        needs_set.update(valid_surface_needs)
                payload["environment_needs"] = [
                    need for need in (BROWSER, DESKTOP) if need in needs_set
                ]
                _merge_job_surface_defaults(
                    payload,
                    destination=destination,
                    env_needs=payload["environment_needs"],
                )
        data_store = payload.get("data_store")
        if not isinstance(data_store, dict):
            data_store = {}
        try:
            parse_schema_from_entries(data_store.get("schema_from"))
        except ValueError as exc:
            return _problems([str(exc)])
        source_has_seed_loader = bool(
            str(data_store.get("loaded_by") or "").strip()
            or str(data_store.get("loader_module") or "").strip()
        )
        data_schema = payload.get("data_schema")
        if not isinstance(data_schema, dict):
            data_schema = {}
        base_environment = payload.get("base_environment")
        if not isinstance(base_environment, dict):
            base_environment = {}
        schema_collections = {
            str(name).strip().lower().replace("-", "_").replace(" ", "_")
            for name in data_schema
        }
        starting_collections = {
            str(name).strip().lower().replace("-", "_").replace(" ", "_")
            for name in base_environment
        }
        collection_overlap = schema_collections & starting_collections
        store_kind = str(data_store.get("kind") or "").strip().lower()
        structured_seed_store = any(
            marker in store_kind
            for marker in ("sqlite", "postgres", "mysql", "mariadb", "clickhouse")
        )
        badly_aligned_seed = (
            source_has_seed_loader
            and structured_seed_store
            and len(schema_collections) > 1
            and bool(starting_collections)
            and len(collection_overlap) * 2 < len(starting_collections)
        )
        if badly_aligned_seed:
            return _problems(
                [
                    "base_environment does not use enough of the collections declared by "
                    "data_schema. Record source fixture rows under their exact collection/table "
                    "names (for example hotel_rooms, hotel_bookings, "
                    "restaurant_reservations), preserving real IDs and values. Semantic "
                    "summaries such as rooms, notable_bookings, pricing or restaurant_slots "
                    "cannot seed or verify a structured submitted store. This is a correctness "
                    "requirement for a source-loaded structured store; submit a corrected "
                    "contract rather than the same summary again."
                ]
            )

        def rows_for(collection: str) -> list[dict[str, Any]]:
            value = base_environment.get(collection, [])
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
            if isinstance(value, dict):
                return [value]
            return []

        missing_fk_parents: list[str] = []
        if source_has_seed_loader and structured_seed_store:
            for collection, fields in data_schema.items():
                if not isinstance(fields, dict):
                    continue
                for field, specification in fields.items():
                    words = (
                        str(specification).replace("(", " ").replace(")", " ").split()
                    )
                    try:
                        marker = next(
                            index
                            for index, word in enumerate(words)
                            if word.upper() == "FK"
                        )
                    except StopIteration:
                        continue
                    if marker + 1 >= len(words):
                        continue
                    target_reference = words[marker + 1].strip("`'\".,:;")
                    if "." in target_reference:
                        target, target_key = target_reference.rsplit(".", 1)
                    else:
                        target = target_reference
                        inferred_key = str(field).rsplit("_", 1)[-1]
                        target_fields = data_schema.get(target)
                        if (
                            isinstance(target_fields, dict)
                            and inferred_key in target_fields
                        ):
                            target_key = inferred_key
                        elif (
                            isinstance(target_fields, dict)
                            and str(field) in target_fields
                        ):
                            # A same-named key such as payment_methods.rider_id ->
                            # users.rider_id must not be shortened blindly to users.id.
                            target_key = str(field)
                        else:
                            target_key = inferred_key
                    target_values = {
                        row.get(target_key)
                        for row in rows_for(target)
                        if row.get(target_key) not in (None, "")
                    }
                    for row in rows_for(str(collection)):
                        value = row.get(field)
                        if value not in (None, "") and value not in target_values:
                            missing_fk_parents.append(
                                f"{collection}.{field}={value!r} -> {target}.{target_key}"
                            )
        if missing_fk_parents:
            examples = ", ".join(sorted(set(missing_fk_parents))[:8])
            return _problems(
                [
                    "base_environment is not referentially closed: "
                    + examples
                    + ". Include the exact submitted parent rows for every represented FK. "
                    "Downstream environment generation must never invent a stub row that the "
                    "target's source loader does not contain."
                ]
            )

        # Refused rather than dropped: dropping leaves the run judged by fewer evals than claimed.
        asked_evals = payload.get("chosen_evals")
        if isinstance(asked_evals, str):
            asked_evals = [asked_evals]
        if isinstance(asked_evals, list):
            wanted: list[str] = []
            for one in asked_evals:
                name = str(one).strip()
                if name and name not in wanted:
                    wanted.append(name)
            unknown = [name for name in wanted if offered and name not in offered]
            if unknown:
                return _problems(
                    [
                        "chosen_evals names evals the platform did not offer: "
                        + ", ".join(unknown)
                        + ". Choose only from the catalogue in your briefing, by exact name."
                    ]
                )
            if not offered and wanted:
                return _problems(
                    [
                        "chosen_evals was given but this job carries no eval catalogue, so there "
                        "is nothing to choose from. Leave it out."
                    ]
                )
            claimed = str(payload.get("modality") or "").strip().lower()
            mismatched = [
                f"{name} (applies to {offered_modality[name]})"
                for name in wanted
                if offered_modality.get(name)
                and offered_modality[name] not in ("any", claimed)
            ]
            if mismatched:
                return _problems(
                    [
                        f"chosen_evals names evals belonging to another modality than {claimed!r}: "
                        + ", ".join(mismatched)
                        + ". The platform refuses those, so choose only from the section of the "
                        "catalogue matching the modality you recorded."
                    ]
                )
            if len(wanted) > MOST_CHOSEN_EVALS:
                return _problems(
                    [
                        f"chosen_evals has {len(wanted)} evals and at most {MOST_CHOSEN_EVALS} may "
                        "be chosen. Keep the ones that judge conduct this agent's own checks "
                        "cannot see, and drop the rest."
                    ]
                )
            payload["chosen_evals"] = wanted

        thin = [
            (
                "prompt",
                # As the contract will read the flag: only a false opts out, null is the default.
                conversational_flag(payload)
                # Rules under any name the contract accepts for them, and not blank.
                and not has_text(field_value(payload, "hard_constraints"))
                and not excerpt
                # Lines named are the prompt, found: copied whole, with no quote needed.
                and not payload.get("system_prompt_from")
                # A provider's whole prompt is copied at the save, so it is not missing.
                and provider_prompt is None
                # A remote CUA endpoint has no source or prompt to inspect.
                and declared_surface is None,
                (
                    PROMPT_ASK_FROM_DEFINITION
                    if provider_profile
                    # Named by the build but unreadable: in force, empty, and never shown.
                    else PROMPT_ASK_UNREADABLE_DEFINITION
                    if provider_profile is not None
                    else PROMPT_ASK_FROM_SOURCE
                ),
            ),
            (
                "data",
                bool(payload.get("tools"))
                and structured_seed_store
                and not payload.get("data_schema")
                and not payload.get("base_environment"),
                "no data_schema and no base_environment, although data_store declares a "
                "structured database. Record the source-owned schema and any existing records "
                "the tools require, using real source identifiers and values. An initially "
                "empty database may be correct; do not invent records or schema to satisfy "
                "this warning.",
            ),
            (
                "starting-data",
                bool(payload.get("tools"))
                and bool(payload.get("data_schema"))
                and not payload.get("base_environment")
                and source_has_seed_loader,
                "data_schema is present but base_environment is empty even though data_store "
                "records a source seed loader. Read that fixture and record its real starting "
                "identifiers and values: the whole dataset when small, or a representative "
                "sample that includes every branch likely to be tested. Downstream scenarios "
                "must use those exact records; a plausible invented identifier creates a world "
                "the submitted agent does not have.",
            ),
            (
                "starting-data-collections",
                source_has_seed_loader
                and len(schema_collections) > 1
                and bool(starting_collections)
                and len(collection_overlap) < min(2, len(schema_collections)),
                "base_environment does not use the collections declared by data_schema. Record "
                "the source fixture rows under their exact collection/table names (for example "
                "hotel_rooms, hotel_bookings, restaurant_reservations), preserving real IDs and "
                "values. Semantic summaries such as rooms, notable_bookings or restaurant_slots "
                "cannot seed or verify the submitted store.",
            ),
            (
                # A quote may stop short of the whole prompt; lines are copied whole. Asked once,
                # since a prompt built at run time has no lines to name, and its quote is kept.
                "prompt-lines",
                source_root is not None
                # With a provider's definition in force, repository lines are not its prompt.
                and provider_profile is None
                and bool(excerpt)
                and not payload.get("system_prompt_from")
                # Asked already, with the "prompt" nudge or a refusal of named lines: the lines
                # aren't asked for twice.
                and not asked_before & {"prompt", "prompt-quote", "prompt-lines-alone"},
                "system_prompt_excerpt is a quote, and system_prompt_from names no lines. If the "
                "prompt is written in the source, name its lines in system_prompt_from so it is "
                "copied whole.",
            ),
        ]
        # Asked with the nudges above when one is sent back, so it costs no call of its own; the
        # save asks it otherwise. Either way once.
        sent_runtime = payload.get("runtime")
        if sent_runtime is None and subfolder:
            # A job that names the agent's folder gets a runtime from the save anyway.
            sent_runtime = {}
        unanswered = (
            _settings_unanswered(sent_runtime, source_root, subfolder)
            if isinstance(sent_runtime, dict)
            else None
        )
        if unanswered and any(
            when and key not in asked_before for key, when, _ in thin
        ):
            thin.append(("required-environment", True, unanswered))
        # All of them together, and each only once. Nudging in sequence would cost a turn per
        # nudge and read as though the requirements were being invented one at a time.
        say = [said for key, when, said in thin if when and key not in asked_before]
        nudged.update(key for key, when, _ in thin if when)
        if say:
            return _problems(
                say + ["If any of these genuinely does not apply, submit again as is."]
            )
        # A malformed payload is answered here, without waiting on the checks that read files.
        quick = _quick_schema(payload, sorted(payload))
        if quick is not None:
            nudged.update(asked_before)
            return quick
        # The checks read the customer's files, which can take seconds on a crafted one, so they
        # run where the deadline can stop them. The write stays here, after a refusal that came
        # meanwhile.
        try:
            checked = await checker.check(
                payload,
                require_setup_contract=require_setup_contract,
                provider_owned_tools=provider_owned_tools,
                asked=asked_before,
                held=held,
                deadline=deadline,
                seen=seen,
            )
        except ChildKeepsEnding as worn:
            nudged.update(asked_before)
            return _end_the_stage(worn)
        # Whatever this call asked is asked for the calls sent after it.
        nudged.update(asked_before)
        if not isinstance(checked, Saved):
            # Refused, or not checked in time: either way nothing is saved.
            return checked.response
        if refused or (destination / FAILURE_FILE).is_file():
            return _ok(_stop_message(destination))
        if mine < saved:
            return _ok(
                "Not saved: a contract submitted after this one, in the same turn, was saved "
                "instead. Don't submit this one again."
            )
        kept = (
            without_local_state(checked.contract)
            if provider_owned_state
            else checked.contract
        )
        to_save = _provider_prompt_copied(kept, provider_prompt)
        if "agent-document" not in asked_before:
            from pydantic import ValidationError as PydanticValidationError

            from ..providers.agent import AgentBuildError
            from .scenario_source import authored_agent_document

            log = logging.getLogger(__name__)
            harness_internal_details = frozenset(
                {
                    "setup_hash_mismatch",
                    "subfolder_mismatch",
                    "provider_ref_required",
                    "provider_ref_not_allowed",
                }
            )
            try:
                authored_agent_document(
                    json.dumps(to_save.model_dump(mode="json")),
                    subfolder=None if provider_owned_state else (subfolder or None),
                    framework=None,
                    source=None,
                )
            except AgentBuildError as exc:
                if exc.detail in harness_internal_details:
                    log.warning(
                        "submit_contract: internal agent document check detail=%s",
                        exc.detail,
                    )
                else:
                    nudged.add("agent-document")
                    where = f": {exc.detail}" if exc.detail else ""
                    return _problems(
                        [
                            f"Contract failed agent document validation ({exc.code}{where}). "
                            "Fix the offending contract field (for example modality, tools, "
                            "workers, or instrumentation) and submit again. "
                            "If this genuinely does not apply, submit again as is."
                        ]
                    )
            except PydanticValidationError as exc:
                first_loc = "/".join(
                    str(part) for part in (exc.errors()[0].get("loc") or ())
                )
                nudged.add("agent-document")
                where = f" at {first_loc}" if first_loc else ""
                return _problems(
                    [
                        f"Contract failed agent document validation{where}. "
                        "Fix the offending contract field and submit again. "
                        "If this genuinely does not apply, submit again as is."
                    ]
                )
            except Exception:  # noqa: BLE001 - never crash submit_contract on unexpected preview errors
                log.warning(
                    "submit_contract: agent document pre-check raised unexpectedly",
                    exc_info=True,
                )
        result = _save_contract(to_save, destination)
        # After the write: if it raised, nothing was saved for an earlier call to defer to.
        saved = mine
        return result

    if scan_root is not None or source_root is not None:
        checker.start()
        # On the handler, not the server: every copy of the server the session makes keeps the
        # handler, so the child ends only when the last of them is gone.
        weakref.finalize(submit_contract.handler, checker.close)
        save_checker._OPEN.add(checker)
    return tool_server(name=CONTRACT_SERVER, version="0.1.0", tools=[submit_contract])


def _merge_job_surface_defaults(
    payload: dict[str, Any],
    *,
    destination: Path,
    env_needs: list[str],
) -> None:
    """Merge job.json ``simulated_sites`` and ``browser_allowed_sites`` into ``payload['surface']``.

    Platform/user job metadata takes precedence over model guesses for host modes, while keeping
    richer site purpose/key_flows declared by the reading. Desktop-only agents receive an empty
    ``surface`` object when none was supplied.
    """
    from .browser_environment import SIMULATED_SITES, simulated_site_hosts
    from .browser_runtime import read_surface_config
    from .process_runtime import read_job_json

    work_dir: Path | None = None
    for candidate in (destination.parent, destination):
        if (candidate / "job.json").is_file():
            work_dir = candidate
            break

    job_sim_hosts: tuple[str, ...] = ()
    job_sim_names: dict[str, str] = {}
    job_live_hosts: list[str] = []
    if work_dir is not None:
        cfg = read_surface_config(work_dir)
        raw_job = read_job_json(work_dir, lambda msg: ValueError(msg))
        job_meta = (
            raw_job.get("metadata")
            if isinstance(raw_job, dict) and isinstance(raw_job.get("metadata"), dict)
            else {}
        )
        job_sim_hosts = simulated_site_hosts(job_meta)
        raw_sim = job_meta.get(SIMULATED_SITES)
        if isinstance(raw_sim, list):
            for entry in raw_sim:
                if isinstance(entry, dict) and isinstance(entry.get("host"), str):
                    h = entry["host"].strip().lower().rstrip(".")
                    if isinstance(entry.get("name"), str) and entry["name"].strip():
                        job_sim_names[h] = entry["name"].strip()
        sim_set = set(job_sim_hosts)
        if cfg is not None:
            for host in cfg.allowed_sites:
                if host not in sim_set and host not in job_live_hosts:
                    job_live_hosts.append(host)

    raw_surface = payload.get("surface")
    has_payload_surface = isinstance(raw_surface, dict)
    if not has_payload_surface and not job_sim_hosts and not job_live_hosts:
        if "desktop" in env_needs and "browser" not in env_needs:
            payload["surface"] = {
                "sites": [],
                "desktop_apps": [],
                "collateral_kinds": [],
            }
        return

    surface: dict[str, Any] = (
        dict(raw_surface)
        if has_payload_surface
        else {"sites": [], "desktop_apps": [], "collateral_kinds": []}
    )
    existing_sites = [
        dict(item) for item in (surface.get("sites") or []) if isinstance(item, dict)
    ]
    by_host: dict[str, dict[str, Any]] = {}
    ordered_sites: list[dict[str, Any]] = []
    for entry in existing_sites:
        host_key = str(entry.get("host") or "").strip().lower().rstrip(".")
        ordered_sites.append(entry)
        if host_key:
            by_host[host_key] = entry

    for host in job_sim_hosts:
        if host in by_host:
            by_host[host]["mode"] = "simulated"
        else:
            site_entry = {
                "name": job_sim_names.get(host) or host.split(".", 1)[0],
                "purpose": f"Simulated site {host}",
                "host": host,
                "mode": "simulated",
                "key_flows": [],
            }
            ordered_sites.append(site_entry)
            by_host[host] = site_entry

    for host in job_live_hosts:
        if host in by_host:
            by_host[host]["mode"] = "live"
        else:
            site_entry = {
                "name": host.removeprefix("*.").split(".", 1)[0],
                "purpose": f"Allowlisted live site {host}",
                "host": host,
                "mode": "live",
                "key_flows": [],
            }
            ordered_sites.append(site_entry)
            by_host[host] = site_entry

    surface["sites"] = ordered_sites
    surface.setdefault("desktop_apps", [])
    surface.setdefault("collateral_kinds", [])
    payload["surface"] = surface


_JSON_TYPES = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


def schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """A tool's inputs, described well enough to be filled in correctly the first time.

    Two things this exists for.

    **Required means required.** Handing the decorator a plain ``{name: type}`` mapping marks
    every parameter mandatory, so a tool with an optional field refuses any call that leaves it
    out — "Input validation error: 'seed' is a required property" — for a field the tool itself
    treats as optional.

    **A schema is documentation, not just validation.** It is shown to the model before it calls
    anything, so a property carrying only ``{"type": "array"}`` says nothing about what belongs
    in it, and the model discovers the shape by being rejected. That is a full turn per guess and
    it is avoidable: pass a full JSON-schema fragment instead of a bare type wherever the shape
    is not obvious from the name, and it is right on the first call.

        schema({"name": str,
                "size": {"type": "string", "enum": ["S", "M", "L"]}}, ["name"])
    """
    wanted = list(required)
    return {
        "type": "object",
        "properties": {
            name: _schema_fragment(dict(kind), optional=name not in wanted)
            if isinstance(kind, dict)
            else _typed(_JSON_TYPES.get(kind, "string"), optional=name not in wanted)
            for name, kind in properties.items()
        },
        "required": wanted,
    }


def _schema_fragment(fragment: dict[str, Any], *, optional: bool) -> dict[str, Any]:
    """Make every non-required object property nullable before the SDK validates it.

    Tool input validation happens before our handler. Models correctly use null for optional
    nested fields, so allowing null at only the top level still rejects useful payloads such as
    ``{"tool_entrypoints": [{"module": null}]}`` before normalization can omit the value.
    """
    result = dict(fragment)
    if result.get("type") == "object" and isinstance(result.get("properties"), dict):
        required = set(result.get("required") or [])
        result["properties"] = {
            name: _schema_fragment(dict(value), optional=name not in required)
            for name, value in result["properties"].items()
        }
    elif result.get("type") == "array" and isinstance(result.get("items"), dict):
        result["items"] = _schema_fragment(dict(result["items"]), optional=False)
    if optional:
        kind = result.get("type")
        if isinstance(kind, str):
            result["type"] = [kind, "null"]
        if isinstance(result.get("enum"), list) and None not in result["enum"]:
            result["enum"] = [*result["enum"], None]
    return result


def _typed(kind: str, *, optional: bool) -> dict[str, Any]:
    """One property's type, letting an optional field be null.

    Filling a field that does not apply with null is what a model does, and it is not wrong: the
    alternative is inventing a value. Rejecting it costs a whole turn, and the rejection does not
    even say which field was at fault: "None is not of type 'string'" is the entire message.
    """
    return {"type": [kind, "null"]} if optional else {"type": kind}


def brief(value: Any, limit: int = 1800) -> str:
    """What a call returned, shortened only when it has to be.

    Generous, and explicit when it cuts. A record from a real agent's data is long, and a reply
    trimmed silently in the middle of it reads as though the field being looked for is absent:
    the answer is then six more calls working around something that was there all along.

    Shared, because every stage that shows a caller what a tool answered has the same problem and
    they were not agreeing about it: one showed 1800 characters and said when it cut, the other
    showed 200 and said nothing, so the stage that most needs to read a record was the one that
    could not.
    """
    rendered = value if isinstance(value, str) else json.dumps(value, default=str)
    if len(rendered) <= limit:
        return rendered
    return (
        rendered[:limit]
        + f"\n... cut here, {len(rendered) - limit} more characters. Ask for one record rather "
        "than many if you need the whole of it."
    )
