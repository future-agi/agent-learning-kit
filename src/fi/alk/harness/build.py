"""Stage two: build the world the agent's tools run against.

Reads the contract stage one produced and builds a database behind the agent's action space,
then freezes it. The frozen snapshot is the base state every scenario restores from; a scenario
adds only the rows it additionally needs.

The stage stays open, because a world is usually right on the second look. Correcting a handler
is the next thing said, and the tool is re-run on the spot.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .backends import SessionSpec
from .catalogue import Catalogue
from .config import (
    artifact_dir,
    chosen_model,
    discovered_skills,
    load_skill,
    provisioning,
)
from .contract import AgentContract, runtime_owns_tools
from .session import Stage
from .world.snapshot import saved as world_saved
from .world.tools import (
    WORLD_SERVER,
    _is_replay_site,
    _requires_simulated_site,
    _website_track,
    ignored_filesystem_base_data_note,
    world_tools,
)

SKILL = "build-environment"

# A site handler is written and tried on SQLite, which numbers rows by itself, and runs on PostgreSQL.
_OWN_ROW_IDS = (
    "A handler gives every row it inserts its own key, for example the highest id plus one: the "
    "database the finished environment runs on does not number rows by itself."
)


def uses_native_runtime(contract: AgentContract, source_root: str) -> bool:
    from .compose_integration import enabled
    from .runtime_selection import ComposeSelection, select_runtime

    from .contract import runtime_public_environment

    if not source_root or not contract.runtime or not enabled():
        return False
    runtime = contract.runtime.model_dump()
    return isinstance(
        select_runtime(
            Path(source_root),
            runtime,
            public_environment=runtime_public_environment(runtime),
            validate_environment_dependencies=False,
        ),
        ComposeSelection,
    )


def blockers(
    contract: AgentContract,
    source_root: str = "",
    *,
    external_runtime: bool = False,
    native_runtime: bool = False,
) -> list[str]:
    """Reasons the real agent implementation cannot be put in a test environment.

    These are terminal for environment creation.  Synthesising a handler would make the suite
    test the harness's interpretation of the agent, so the only honest response is to name the
    missing seam and let the agent owner expose it.
    """
    # In connect-only provider mode the provider owns the already-deployed tool runtime.  The
    # harness must exercise those exact endpoints through the live agent; asking for a local
    # import/service entrypoint would silently turn an optional source upload into a requirement.
    # This exemption is intentionally explicit and is never inferred for repository-backed jobs.
    if external_runtime:
        return []
    if native_runtime:
        return (
            [] if source_root else ["native runtime requires the submitted source path"]
        )

    problems: list[str] = []
    if contract.runtime and contract.runtime.execution == "compose":
        problems.append(
            "runtime.execution='compose' requires managed Compose execution, which is not "
            "enabled in this local session; re-run `understand` for native startup or "
            "enable managed Compose"
        )
        return problems
    if contract.tools and not source_root:
        problems.append(
            "the agent source path was not preserved; reopen the session with the repository "
            "path (or pass --path) so its shipped implementation can be run"
        )
    # The provisioning stage still has to prove that the submitted worker can be packaged.
    runtime_owned = runtime_owns_tools(contract)
    entries = {entry.tool: entry for entry in contract.tool_entrypoints}
    source_path = Path(source_root) if source_root else None
    adk_tools = None
    for tool in contract.tools:
        entry = entries.get(tool.name)
        if entry is None or entry.mode in ("", "generate", "unreachable"):
            if runtime_owned:
                continue
            if source_path is not None:
                from .tool_certification import (
                    adk_agent_tool_lookup,
                    framework_coordination,
                    mcp_framework_tool,
                    traced_framework_tool,
                )

                if adk_tools is None:
                    adk_tools = adk_agent_tool_lookup(source_path)
                if framework_coordination(
                    tool, entry, contract, source_path, adk_tools=adk_tools
                ):
                    # The framework provides it (injected middleware or ADK AgentTool);
                    # its calls are observed in the run.
                    continue
                if entry is not None and traced_framework_tool(entry, source_path):
                    # The agent runs it; bundle_author_v2's source bindings trace its calls.
                    continue
                if entry is not None and mcp_framework_tool(entry, source_path):
                    # Registered on an MCP/FastMCP server inside a method/factory; observed at runtime.
                    continue
            problems.append(
                f"{tool.name}: no runnable shipped entrypoint was identified; expose the real "
                "implementation as an importable callable or an HTTP service, then point the "
                "harness at that seam"
            )
            continue
        if runtime_owned:
            continue
        if entry.mode in ("import", "construct") and not (
            entry.module and entry.callable
        ):
            problems.append(
                f"{tool.name}: {entry.mode} entrypoint needs both module and callable"
            )
        if entry.mode == "service" and not contract.dependencies:
            problems.append(
                f"{tool.name}: service entrypoint has no service dependency describing what "
                "must be started and which configuration points the agent to it"
            )
    return problems


def require_buildable(
    contract: AgentContract,
    source_root: str = "",
    *,
    external_runtime: bool = False,
    native_runtime: bool = False,
) -> None:
    problems = blockers(
        contract,
        source_root,
        external_runtime=external_runtime,
        native_runtime=native_runtime,
    )
    if problems:
        raise RuntimeError(
            "Cannot create a truthful test environment without reimplementing agent behavior:\n"
            "  - " + "\n  - ".join(problems)
        )


def turns_for(contract: AgentContract) -> int:
    """A turn budget that grows with the agent being built for.

    A fixed ceiling silently truncates the work. The budget follows the number of real tool
    bindings that must be exercised rather than a number that happened to fit the first agent.
    """
    return max(80, len(contract.tools or []) * 8 + 40)


DEFAULT_HOSTED_ENVIRONMENT_MAX_TURNS = 200


def environment_turns_for(
    contract: AgentContract, *, requested: int = 0, deferred_runtime: bool = False
) -> int:
    """Bound unattended hosted correction without changing local authoring.

    Local interactive/Compose authoring retains the size-aware budget. Hosted authoring has no
    operator present and must not spend unbounded turns trying variations when the runtime or
    adapter cannot satisfy a validation gate. The ceiling matches what the size-aware budget
    allows a twenty-tool agent, so a normal agent is bounded rather than starved. An explicit
    lower requested budget still wins; an explicit larger one remains capped in the Dockerless
    hosted lane.
    """
    budget = requested or turns_for(contract)
    if not deferred_runtime:
        return budget
    raw_limit = os.getenv(
        "ALK_HOSTED_ENVIRONMENT_MAX_TURNS",
        str(DEFAULT_HOSTED_ENVIRONMENT_MAX_TURNS),
    )
    try:
        limit = int(raw_limit)
    except ValueError:
        limit = DEFAULT_HOSTED_ENVIRONMENT_MAX_TURNS
    if limit < 1:
        limit = DEFAULT_HOSTED_ENVIRONMENT_MAX_TURNS
    return min(budget, limit)


def _is_hybrid_overlay_world(contract: AgentContract, destination: Path) -> bool:
    """Whether ``destination`` / ``contract`` represents a URL-to-Gym Hybrid overlay build."""
    import json

    has_replay_manifest = (destination / "replay" / "manifest.json").is_file()
    has_blueprint = any(
        candidate.is_file()
        for candidate in (
            destination / "blueprint" / "blueprint.json",
            destination.parent / "blueprint" / "blueprint.json",
            destination.parent / "generic-harness" / "blueprint" / "blueprint.json",
        )
    )
    url_gym = (
        contract.base_environment.get("url_gym")
        if isinstance(contract.base_environment, dict)
        else None
    )
    track = (
        str(url_gym.get("track") or "").strip().lower()
        if isinstance(url_gym, dict)
        else ""
    )
    if track == "hybrid":
        return True
    if track == "replay":
        return False
    if has_replay_manifest:
        return True
    if has_blueprint:
        site_manifest_path = destination / "site.json"
        if site_manifest_path.is_file():
            try:
                raw_site = json.loads(site_manifest_path.read_text(encoding="utf-8"))
                if (
                    isinstance(raw_site, dict)
                    and str(raw_site.get("kind") or "").strip().lower() == "replay"
                ):
                    return True
            except (OSError, ValueError):
                pass
        surface = getattr(contract, "surface", None)
        if surface is not None and any(
            str(getattr(site, "mode", "") or "").strip().lower() in ("replay", "hybrid")
            or "hybrid" in str(getattr(site, "purpose", "") or "").lower()
            for site in (getattr(surface, "sites", None) or ())
        ):
            return True
    return False


def open_stage(
    contract: AgentContract,
    *,
    out: Path | None = None,
    ask: Callable[..., Any] | None = None,
    source_root: str = "",
    max_turns: int = 0,
    deferred_runtime: bool = False,
    external_runtime: bool = False,
    catalogue: Catalogue | None = None,
    native_runtime: bool = False,
    isolate_source: bool | None = None,
    keep_contract_tools: bool = False,
) -> tuple[Stage, Path]:
    """A live build-the-world stage, and where it will write."""
    native_runtime = native_runtime or uses_native_runtime(contract, source_root)
    destination = out or artifact_dir(contract.agent)
    from .provision import ProvisionedEnvironment

    provisioned = ProvisionedEnvironment.load(destination)
    environment_note = ""
    declared_store = str(
        getattr(getattr(contract, "data_store", None), "kind", "") or ""
    ).strip()
    # The authoring store does not enforce the agent's types, so a structured column written as
    # text survives here and is rejected on the first real call.
    declared_store_note = (
        "\n\nThis agent stores its records in "
        + declared_store
        + ", and the baseline seeded here is replayed into that engine before the first call. "
        "Seed structured columns as real lists and objects, never as JSON text."
        if any(
            marker in declared_store.lower()
            for marker in ("postgres", "mysql", "mariadb", "clickhouse")
        )
        else ""
    )
    if provisioned is not None and provisioned.running:
        service_tools = [
            entry.tool for entry in contract.tool_entrypoints if entry.mode == "service"
        ]
        runtime_tools = (
            contract.tool_names()
            if provisioned.runtime_services and contract.modality == "voice"
            else [
                entry.tool
                for entry in contract.tool_entrypoints
                if entry.mode in ("import", "construct")
            ]
        )
        from .provision import redact_url_password

        environment_note = (
            "\n\n## Already provisioned from the agent's repository\n\n"
            f"Compose project: {provisioned.project}\n"
            f"Services: {', '.join(provisioned.services)}\n"
            "Point the agent at these endpoints by changing only these settings:\n"
            + (
                "\n".join(
                    f"- {name}={redact_url_password(value)}"
                    for name, value in sorted(provisioned.overrides.items())
                )
                or (
                    "- This is a harness-managed dependency environment; the submitted runtime "
                    "already receives its internal datastore connection. Bind importable tools "
                    "to the attached real store."
                    if provisioned.managed
                    else "- No URL override could be inferred. Stop and report the missing config seam."
                )
            )
            + "\n\nThe source-backed world has already bound these service tools through the "
            "submitted HTTP service: "
            + (", ".join(service_tools) or "none")
            + "\nThese tools execute inside the submitted worker and are intentionally not "
            "environment endpoints: "
            + (", ".join(runtime_tools) or "none")
            + "\nDo not adopt either group, inspect their source again, or recreate any service "
            "or behavior. Do not use run_env_command for source discovery. The contract already "
            "contains that evidence. Inspect the live data once. Preserve useful repository seed "
            "rows. If the submitted schema is empty or lacks the records needed to exercise the "
            "contract's branches, add a small varied realistic baseline through seed only; never "
            "invent or replace schema, migrations, services, or tool behavior. Avoid placeholder "
            "names/addresses and predictable secrets such as 123456. Scenario-specific people, "
            "credentials and edge states belong in scenario setup rather than the shared base. "
            "Your remaining work is the simulator prompt, observable sub-goals/world checks, "
            + (
                "check_world, and save_world. Do not declare a build-time sequence for "
                "runtime-internal tools: their stateful ordering is proven by real calls."
                if provisioned.runtime_services and contract.modality == "voice"
                else "one truthful service-backed sequence, check_world, and save_world."
            )
        )
    elif native_runtime:
        environment_note = (
            "\nNative Compose runtime. Author declarations only. Do not create schema, seed a "
            "shadow database, import tools, or execute reference calls locally. Preserve "
            "deterministic checks against actual native tool results or world.request responses. "
            "Scenario setup/ready must use the real API through world.request(capability, "
            "method, relative_path, json=payload), using capability target_http for the chat service. GET/HEAD are available to checks; mutation is allowed only in setup. "
            " Use form=fields instead of json for form login; never both. Cookies persist privately "
            "per capability across setup/ready/checks. In setup, world.set_headers(capability, "
            "{header: value}) sets private default auth headers from a real login response. "
            "request(headers=...) overrides defaults for that request only. Use "
            "capture_headers=[name] to read selected response headers via response['headers']. "
            "No session credentials enter public world state or artifacts. "
            "No secret access or redirects. Local proof is DEFERRED; "
            "live setup, ready and chat ingress must pass before execution. Fixture values "
            "must be declared ahead of time; setup cannot update simulator fixture slots. "
            "Save the simulator prompt and sub-goals without manufacturing state."
        )
    elif external_runtime:
        environment_note = (
            "\n\n## Existing external provider runtime\n\n"
            "The connected provider agent and its deployed HTTP tools are the runtime under "
            "test. There is no repository or harness-controlled datastore. Do not create a "
            "schema, seed records, adopt or bind tools, declare tool sequences, or invent a "
            "local representation of external state. Build an empty conversation-only world, "
            "write a concrete simulator prompt, and define reusable judged sub-goals from "
            "observable conversation and provider tool events. The real calls, not a local "
            "stand-in, exercise the provider tools."
        )
    elif deferred_runtime and not _website_track(contract):
        environment_note = (
            "\n\n## Runtime deferred to hosted execution\n\n"
            "The submitted repository processes and declared services will be built, started "
            "and validated in the hosted execution sandbox. Do not start containers here. "
            "Runtime tools belong to the submitted process for every modality: do not replace, "
            "bind or smoke-call them in this credentialed control process. "
            "Write the simulator prompt and sub-goals. Create schema and seed baseline records "
            "only for a source-backed datastore the target actually uses. For filesystem, "
            "command or API tools without such a datastore, keep the authoring world empty; "
            "do not create tables to represent files, tool calls or remote state. A table named "
            "files does not create files in the target workspace. Seed task files only through "
            "a declared runtime.workspaces binding in scenario setup and verify them in ready; "
            "without that binding, use self-contained tasks that create their own inputs."
            + declared_store_note
            + "\n\nChecks may inspect completed native tool results whose schema is established "
            "by source, declared runtime observations, or real bound state. Do not guess result "
            "fields or manufacture shadow state to make checks run locally. Local authoring "
            "does not prove these checks: private runtime readiness and real scenario chats "
            "must verify actual tool execution and outcomes before acceptance."
        )
    has_simulated_site = _requires_simulated_site(contract) or bool(
        contract.environment_needs
        and getattr(contract, "surface", None) is not None
        and any(
            getattr(site, "mode", "simulated") == "simulated"
            for site in contract.surface.sites
        )
    )
    if _is_replay_site(contract):
        environment_note += (
            "\n\n## URL-to-Gym Replay World\n\n"
            "This environment serves the captured site from `replay/` as it is, and the site is "
            "already built. It has no backend, so keep the world empty: do not create tables, "
            "seed records or write site handlers. Do not call scaffold_site, write_site_file or "
            "build_site_bundle, because they replace the captured site. Use `inspect_blueprint` "
            "(`summary`, `states`, `flows`) to see the captured pages, write the simulator prompt "
            "and the sub-goals, then call `save_site` and `save_world`."
        )
    elif has_simulated_site and _website_track(contract) != "hybrid":
        environment_note += (
            "\n\nThis browser agent targets a simulated site declared in contract.surface.sites. "
            "Create realistic domain database tables with create_schema and seed varied baseline "
            "records with seed, author one backend /api/<name> handler per site key_flow via "
            "write_site_handler (when contract.tools is empty or the site needs UI actions), "
            "then call scaffold_site. Next, use write_site_file to make the simulated site look "
            "and behave like a real, domain-authentic interactive web app (clear navigation, "
            "realistic copy and seeded data, interactive forms/buttons/filters/sub-pages matching "
            "key_flows, CSP-safe external styles.css and app.js with zero inline scripts/styles or "
            "empty placeholders). Remember: site_server ONLY accepts POST /api/<tool> with JSON "
            'body and returns {"ok": true, "result": <handler_dict>} (always unwrap data.result, '
            "never use GET /api/<tool>). Call save_site before save_world."
        )
    if _website_track(contract) == "clone":
        environment_note += (
            "\n\n## URL-to-Gym Clone World\n\n"
            "This environment is a rebuilt copy of a captured website. Read the captured pages with "
            "`inspect_blueprint` (`summary`, `states`, `flows`, `endpoints`, `mutations`) and write "
            "each captured route as its own page with write_site_file (`/products` is "
            "`products/index.html`), with the headings, links, buttons and layout of the capture: the "
            "finished environment is compared with the captured pages. " + _OWN_ROW_IDS
        )
    if _is_hybrid_overlay_world(contract, destination):
        environment_note += (
            "\n\n## URL-to-Gym Hybrid Overlay World\n\n"
            "This environment serves the captured site from `replay/` with a Postgres-backed "
            "write overlay for mutating routes and read-after-write GET routes. The site is already "
            "built: do not call scaffold_site, write_site_file or build_site_bundle, because they "
            "replace the captured site. Follow these steps:\n"
            "1. Use `inspect_blueprint` (`summary`, `endpoints`, `mutations`, `exchanges`, `flows`) "
            "to inspect captured mutation endpoints, `overlay_reads`, and exact captured JSON "
            "response shapes without guessing.\n"
            "2. Call `create_schema` ONLY for entities touched by the overlay (e.g. cart, order, "
            "booking) and `seed` scrubbed catalog rows extracted from captured JSON so SKUs, IDs, "
            "and prices match the replayed UI.\n"
            "3. Call `write_site_handler` for every mutation endpoint AND every `overlay_reads` "
            "GET endpoint (so read-after-write reflects Postgres state instead of stale replay), "
            'returning the exact captured JSON response key shape (`response="tool_result"`). '
            + _OWN_ROW_IDS
            + "\n"
            "4. Call `save_route_aliases` to bind each overlay route to its handler in "
            "`replay/manifest.json` `write_overlay` (excluding CSRF/session headers from `args`), "
            "then call `save_site` and `save_world`.\n"
            "5. Hybrid scenarios must use `browser_*` actions only — never direct site tool calls."
        )
    if contract.environment_needs:
        from .scenario_tools import _contract_has_cua_surface, _service_tools

        if _contract_has_cua_surface(contract) and not _service_tools(contract):
            environment_note += (
                "\n\nThis browser/desktop agent executes its surface tools in-process; its "
                "browser/desktop actions are NOT recorded in `calls`. Never write sub-goal "
                "`check(world, calls, ...)` code that reads `calls` — verify simulated-site "
                "database state via `world.state()` or author `judged` sub-goals (per-scenario "
                "URL/DOM/DB/file verifiers are attached via `surface_task` in the scenario stage)."
            )
    if ignored_fs_note := ignored_filesystem_base_data_note(contract):
        environment_note += f"\n\n{ignored_fs_note}"
    server, _world = world_tools(
        contract,
        destination,
        source_root=source_root,
        deferred_runtime=deferred_runtime,
        external_runtime=external_runtime,
        catalogue=catalogue,
        native_runtime=native_runtime,
        include_site_tools=bool(contract.environment_needs),
        isolate_source=isolate_source,
        keep_contract_tools=keep_contract_tools,
    )
    spec = SessionSpec(
        system_prompt=(
            f"{load_skill(SKILL)}\n\n## This agent\n\n{contract.brief(with_data=True)}"
            + environment_note
            # The stage that can add actors is told when one is worth adding.
            + discovered_skills()
        ),
        # No file tools and no shell. Everything this stage can do goes through a tool that
        # executes it and reports back, which is what makes the guardrails meaningful.
        servers={WORLD_SERVER: server},
        builtins=("AskUserQuestion",),
        cwd=str(destination.parent if destination.parent.exists() else Path.cwd()),
        max_turns=environment_turns_for(
            contract,
            requested=max_turns,
            deferred_runtime=deferred_runtime,
        ),
        model=chosen_model(),
        ask=ask,
        thinking=True,
    )
    return Stage(spec, name=SKILL), destination


def opening(
    contract: AgentContract,
    *,
    provisioned: bool = False,
    deferred_runtime: bool = False,
    external_runtime: bool = False,
    native_runtime: bool = False,
) -> str:
    if native_runtime:
        return (
            f"Declare native runtime tests for {contract.agent!r}. Do not seed or replay "
            "a local world. Add deterministic native response checks and a simulator prompt, "
            "then check_world and save_world. Live fixture and chat validation is mandatory."
        )
    if provisioning():
        return (
            f"Provision the environment for {contract.agent!r}.\n\n"
            "Stand up the engine it already uses, run its OWN migrations into it, and seed "
            "from the contract's real data. Do not write a schema and do not touch the "
            "agent — you are building what it connects to, not a copy of it."
        )
    if provisioned:
        sequence_instruction = (
            "Do not declare or smoke-call runtime-internal tools outside their voice session; "
            "the real scenarios prove their stateful ordering. "
            if contract.modality == "voice" and contract.runtime
            else "Declare one sequence using already-bound service endpoints with real required "
            "arguments. "
        )
        return (
            f"Finish the already-provisioned source-backed world for {contract.agent!r}.\n\n"
            "The submitted Compose services, seed data, HTTP service-tool bindings, and "
            "worker-internal tools are already authoritative and must not be rebuilt or adopted. "
            "Inspect existing state once; keep useful submitted seed rows, and only seed missing "
            "baseline records into existing collections when the world would otherwise be too "
            "empty to exercise the contract. Use varied realistic values, never demo placeholders "
            "or predictable credentials. Write the simulator prompt, add "
            "observable sub-goals and world checks. "
            + sequence_instruction
            + "Then check_world and save_world. "
            "Do not read source, run shell commands, or investigate runtime-internal tools."
        )
    if external_runtime:
        return (
            f"Build the black-box test world for {contract.agent!r}.\n\n"
            "Keep it empty: the existing provider agent owns its tools and external state. "
            "Do not seed a shadow database or replay provider tools here. Add shared judged "
            "conversation/tool-observation sub-goals, write the simulator prompt, check the "
            "empty world, and save it."
        )
    if deferred_runtime and _website_track(contract):
        return (
            f"Build the {_website_track(contract)} environment of the captured website for "
            f"{contract.agent!r}.\n\n"
            "Follow the URL-to-Gym steps in your instructions. Write the simulator prompt, the "
            "shared sub-goals and any world checks, then call save_site, check_world and save_world."
        )
    if deferred_runtime:
        return (
            f"Build the logical baseline for {contract.agent!r}.\n\n"
            "The submitted runtime and all of its tools are built later by the isolated process "
            "runtime. Do not adopt or smoke-call those tools here. Seed only source-backed "
            "datastore records. Keep the world empty for runtime tools without such a store; "
            "do not create tables for files or remote state. Write the simulator prompt and "
            "checks against actual bound state or source-grounded completed native tool results, "
            "then check_world and save_world. Runtime tool coverage and "
            "stateful ordering are proven by the real generated scenarios."
        )
    return (
        f"Build the world for {contract.agent!r}.\n\n"
        "Use only the runtime, services, migrations, data loaders and tool implementations the "
        "agent ships. Bind one handler per tool to each real implementation and verify its "
        "refusals with run_tool. If any real "
        "implementation cannot be reached, state the exact missing seam and stop; never write a "
        "replacement. Declare at least one stateful sequence, then check_world and save_world."
    )


async def build(
    contract: AgentContract,
    *,
    out: Path | None = None,
    source_root: str = "",
    follow_ups: list[str] | None = None,
    on_event: Callable[..., Any] | None = None,
    ask: Callable[..., Any] | None = None,
    max_turns: int = 0,
) -> Path | None:
    """Run the stage start to finish. Returns where the world was written, or None."""
    native_runtime = uses_native_runtime(contract, source_root)
    require_buildable(contract, source_root, native_runtime=native_runtime)
    destination = out or artifact_dir(contract.agent)
    from .provision import provision_if_present

    provisioned = (
        None
        if native_runtime
        else await asyncio.to_thread(
            provision_if_present, source_root, destination, contract
        )
    )
    stage, destination = open_stage(
        contract,
        out=destination,
        ask=ask,
        source_root=source_root,
        max_turns=max_turns,
        native_runtime=native_runtime,
    )
    async with stage:
        await stage.say(
            opening(
                contract,
                provisioned=provisioned is not None,
                native_runtime=native_runtime,
            ),
            on_event=on_event,
        )
        for follow_up in follow_ups or []:
            await stage.say(follow_up, on_event=on_event)
    return destination if world_saved(destination) else None
