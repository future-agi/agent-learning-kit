"""Session configuration for the harness.

One place decides which model runs, how the session reaches it, and what the agent is allowed to
touch. Every stage builds its options from here so that a change of provider or model is one
edit rather than a search across stages.

Credentials are never read from source. The Vertex project and credential path come from the
environment, which is also how the rest of the platform resolves them.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from fi import agentcc

from .backends import SessionSpec, resolve
from .backends.files import (
    INTERNAL_REFUSAL,
    SECRET_REFUSAL,
    above_secrets,
    internal_path,
    outside_refusal,
    outside_root,
    read_roots,
    secret_path,
)

# The first backend's default, kept importable because callers and tests name it. The model a
# run actually gets comes from chosen_model, which asks the selected backend.
DEFAULT_MODEL = "gemini-3.7-flash"

SKILLS_ROOT = Path(__file__).parent / "skills"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS_ROOT = PROJECT_ROOT / "artifacts"

_READ_ONLY_TOOLS = ("Read", "Glob", "Grep")


def credentials_hint() -> str:
    """A line saying which credentials a run will use, or a warning that it is guessing.

    Claude Code falls back to the active gcloud login when no service-account file is named,
    which is a legitimate setup and an easy accident. The accident produces a provider auth
    error several layers down, so it is worth saying out loud which one is in play.
    """
    if os.environ.get("ALK_CLAUDE_GATEWAY_API_KEY", "").strip() or agentcc.authoring_gateway():
        return "credentials: Agent Command Center virtual key"
    named = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if named:
        return f"credentials: {Path(named).name}"
    return (
        "credentials: none named, falling back to your gcloud login. If calls fail to "
        "authenticate, load the env file first:\n"
        "           set -a; . ./.env.acceptance; set +a"
    )


def chosen_model(model: str | None = None) -> str:
    """The model a session will actually run on.

    Passed to the session explicitly as well as through the environment. The environment alone
    does not win: the CLI has its own default and will quietly use it, so a run meant for Haiku
    goes out on whatever the CLI felt like and the bill says so afterwards.

    With nothing named anywhere, the selected backend's own default runs, so switching
    ``ALK_HARNESS`` never sends one vendor's model name to another vendor's loop.
    """
    return model or os.environ.get("ALK_HARNESS_MODEL") or resolve().default_model


def thinking_config() -> dict[str, Any]:
    """How much the model may think, from ALK_HARNESS_THINKING.

    The Claude Code CLI defaults to adaptive thinking. In this harness the correctness of what a
    stage produces is re-checked by code gates (a scenario is proved against the real world, a
    contract is validated), so the model's private reasoning is spent on decisions the gates make
    again anyway. Left unset, that reasoning was the majority of generated tokens and the majority
    of wall time. Default to disabled for speed; ``adaptive`` restores the old behaviour, and an
    integer sets an explicit budget for models that still honour one.
    """
    setting = os.environ.get("ALK_HARNESS_THINKING", "disabled").strip().lower()
    if setting in {"adaptive", "on", "auto"}:
        return {"type": "adaptive", "display": "omitted"}
    if setting.isdigit() and int(setting) > 0:
        return {"type": "enabled", "budget_tokens": int(setting), "display": "omitted"}
    return {"type": "disabled"}


_VALID_THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high"})


def thinking_level(model: str | None = None) -> str | None:
    """Return the configured Gemini 4 thinking level from ``ALK_HARNESS_THINKING_LEVEL``.

    Forwarded strictly for ``gemini-4-*`` models (with or without a provider prefix such as
    ``vertex_ai/`` or ``google/``); returns ``None`` for all other models or unset/invalid values.
    """
    raw = os.environ.get("ALK_HARNESS_THINKING_LEVEL", "").strip().lower()
    if raw not in _VALID_THINKING_LEVELS:
        return None
    effective = (model or chosen_model() or "").strip().lower()
    bare = effective.rsplit("/", 1)[-1]
    if not bare.startswith("gemini-4-"):
        return None
    return raw.upper()


def provisioning(enabled: bool | None = None) -> bool:
    """Compatibility switch for callers selecting the legacy provisioning surface.

    The autonomous workflow now discovers and provisions source infrastructure automatically;
    explicit stage consumers can still select the older engine-provisioning tool surface while
    they migrate.
    """
    if enabled is not None:
        return enabled
    return os.environ.get("ALK_HARNESS_PROVISION", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# Models this harness is allowed to spend on.
BILLABLE = ("gemini",)
FORBIDDEN = ("claude", "sonnet", "opus", "haiku")


def refuse_a_model_we_cannot_afford(model: str) -> None:
    """Raise unless this is a model we are allowed to spend on; called wherever a model resolves."""
    named = (model or "").strip().lower()
    if not named:
        raise ValueError("no model was chosen; refusing to let the provider pick one")
    if any(word in named for word in FORBIDDEN):
        raise ValueError(
            f"refusing to run on {model!r}: this harness may only spend on "
            f"{', '.join(BILLABLE)} models. Set ALK_HARNESS_MODEL={DEFAULT_MODEL} "
            "with AGENTCC_API_KEY (default claude backend via Agent Command Center) "
            "or ALK_HARNESS=vertex-gemini ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER=1 (Vertex AI)."
        )
    if not any(word in named for word in BILLABLE):
        raise ValueError(
            f"refusing to run on {model!r}: it is not recognisably a "
            f"{'/'.join(BILLABLE)} model, and an unrecognised id is how a Claude model gets "
            "billed by accident."
        )


def behind_gateway(model: str) -> bool:
    """Whether this model is reached through Agent Command Center rather than the CLI's own route."""
    has_gateway = agentcc.authoring_gateway() is not None or bool(
        os.environ.get("ALK_CLAUDE_GATEWAY_URL", "").strip()
        and os.environ.get("ALK_CLAUDE_GATEWAY_API_KEY", "").strip()
    )
    return has_gateway and "claude" not in (model or "").lower()


def gateway_wire_model(model: str) -> str:
    """The name the SDK puts on the wire for `model`: the real id unless an alias is configured."""
    if not behind_gateway(model):
        return model
    return os.environ.get("AGENTCC_CLAUDE_MODEL_ALIAS", "").strip() or model


# Each switches the CLI to another provider or transport. ClaudeAgentOptions.env is merged over
# the parent's, so whichever route a session takes, the others set around the kit are blanked,
# or one of them could take the turn instead.
_OTHER_CLAUDE_ROUTES = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_GATEWAY",
    "ANTHROPIC_UNIX_SOCKET",
)


def _gateway_common_env(wire: str) -> dict[str, str]:
    """Shared gateway flags that keep prompts cache-stable and non-Claude windows declared."""
    env = {
        **dict.fromkeys(_OTHER_CLAUDE_ROUTES, ""),
        "ANTHROPIC_API_KEY": "",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING": "1",
        "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
        # Non-Claude models otherwise receive per-turn `<total_tokens>N tokens left</total_tokens>`
        # mid-conversation system notes, mutating Gemini's systemInstruction prefix every turn and
        # defeating implicit prompt caching.
        "CLAUDE_CODE_TOTAL_TOKENS_REMINDER": "off",
    }
    if "claude" not in wire.lower():
        # The SDK cannot look up a non-Claude context window, so it is declared.
        env["CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT"] = "1"
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = os.environ.get(
            "ALK_HARNESS_MAX_CONTEXT_TOKENS", "1000000"
        )
    return env


def provider_env(model: str | None = None) -> dict[str, str]:
    """The provider block passed to the session.

    Hosted runs receive the explicit ``ALK_CLAUDE_GATEWAY_*`` pair. Local and legacy callers
    may use ``AGENTCC_*`` instead. In either case Claude Code speaks the Anthropic Messages
    protocol to Agent Command Center, which routes it to the configured provider. Without a
    gateway, Claude Code talks to Anthropic on Vertex directly.
    """
    # Every model a session can reach is pinned to the same one. Naming only the main model
    # leaves the sub-agent and fast-path settings to the CLI's own preference, and a suite written
    # by twenty writers then runs on whatever that preference happens to be rather than on the
    # model the run asked for.
    chosen = chosen_model(model)
    refuse_a_model_we_cannot_afford(chosen)
    # Agent Command Center speaks Anthropic Messages in front of the model this run chose.
    gateway = agentcc.authoring_gateway()
    if gateway is not None and not os.environ.get("ALK_CLAUDE_GATEWAY_URL", "").strip():
        wire = gateway_wire_model(chosen)
        return {
            # Bearer token, which is how a virtual key authenticates (API_KEY would use x-api-key).
            "ANTHROPIC_AUTH_TOKEN": gateway.api_key,
            "ANTHROPIC_BASE_URL": gateway.base_url,
            # ClaudeAgentOptions.env is merged over the parent's, so a parent's Vertex flag must be undone.
            "CLAUDE_CODE_USE_VERTEX": "0",
            **_gateway_common_env(wire),
            "ANTHROPIC_MODEL": wire,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": wire,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": wire,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": wire,
            "ANTHROPIC_SMALL_FAST_MODEL": wire,
            "CLAUDE_CODE_SUBAGENT_MODEL": wire,
        }
    gateway_url = os.environ.get("ALK_CLAUDE_GATEWAY_URL", "").strip()
    gateway_key = os.environ.get("ALK_CLAUDE_GATEWAY_API_KEY", "").strip()
    if bool(gateway_url) != bool(gateway_key):
        raise ValueError(
            "ALK_CLAUDE_GATEWAY_URL and ALK_CLAUDE_GATEWAY_API_KEY "
            "must be configured together"
        )
    if gateway_url:
        # The same gateway, on the scoped authoring key where this process authors; the
        # run phase's customer and judge keep ALK_CLAUDE_GATEWAY_API_KEY.
        gateway_key = agentcc.authoring_api_key() or gateway_key
        wire = gateway_wire_model(chosen)
        return {
            "ANTHROPIC_MODEL": wire,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": wire,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": wire,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": wire,
            "ANTHROPIC_SMALL_FAST_MODEL": wire,
            "CLAUDE_CODE_SUBAGENT_MODEL": wire,
            "CLAUDE_CODE_USE_VERTEX": "",
            "ANTHROPIC_BASE_URL": gateway_url.rstrip("/"),
            "ANTHROPIC_AUTH_TOKEN": gateway_key,
            **_gateway_common_env(wire),
        }

    env = {
        "ANTHROPIC_MODEL": chosen,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": chosen,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": chosen,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": chosen,
        "ANTHROPIC_SMALL_FAST_MODEL": chosen,
        "CLAUDE_CODE_SUBAGENT_MODEL": chosen,
    }

    env["CLAUDE_CODE_USE_VERTEX"] = "1"
    env.update(dict.fromkeys(_OTHER_CLAUDE_ROUTES, ""))
    env["CLOUD_ML_REGION"] = os.environ.get("CLOUD_ML_REGION", "us-east5")
    for passthrough in (
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ):
        value = os.environ.get(passthrough)
        if value:
            env[passthrough] = value
    return env


def read_only_session(
    *,
    system_prompt: str,
    cwd: str | Path,
    servers: dict[str, Any] | None = None,
    extra_builtins: Iterable[str] = (),
    max_turns: int = 40,
    model: str | None = None,
) -> SessionSpec:
    """A session that may read the agent under test but never write to it.

    The agent under test is somebody's real repository. The harness reads it and writes its own
    artifacts elsewhere, so the built-in write tools are simply not granted; the only way this
    session can produce anything is by calling one of ours.

    It reads nothing outside ``cwd`` either, and nor do its workers. The agent is what
    was uploaded there; a package installed beside it describes the package, not the
    agent.
    """
    return SessionSpec(
        system_prompt=system_prompt,
        servers=dict(servers or {}),
        builtins=tuple(
            dict.fromkeys([*_READ_ONLY_TOOLS, "AskUserQuestion", *extra_builtins])
        ),
        cwd=str(cwd),
        max_turns=max_turns,
        model=chosen_model(model),
        thinking=True,
        read_root=str(cwd),
    )


# Tools the host offers every session that no stage of this harness has any use for. Denying
# them at the gate works and is the backstop, but a denial still costs the turn that discovered
# it — and these get reached for in almost every stage. Naming them as disallowed keeps them out
# of the tool list the model is shown, so the turn is never spent.
UNWANTED = (
    "ToolSearch",
    "Bash",
    "Write",
    "Edit",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
)


_SECRET_COMMANDS = re.compile(
    r"\b(env|printenv|export\s+-p|declare\s+-[a-z]*x|set)\s*($|[|;&>])|/proc/"
    r"|\b(ps|pgrep|pkill|top|htop)\b"
    r"|\$\{?[A-Za-z_]*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)[A-Za-z_]*\}?"
    r"|os\.environ|getenv|process\.env|/run/futureagi|/run/secrets|\.env\b|\.claude/"
    r"|GOOGLE_APPLICATION_CREDENTIALS|simulator-secrets|-sa\.json",
    re.IGNORECASE,
)


# What only the checked tools may change: a hand edit here would skip the proof that makes it true.
_PROVED_FILES = re.compile(
    r"(^|/)(scenarios(/|\.json$)|sub_goals\.json$|contract\.json$|coverage\.json$"
    r"|environment-bundle/|generic-harness/|runtime-validation\.json$|world\.(py|sqlite)$"
    r"|simulator_prompt\.md$|handlers/)"
    r"|^/work/source(/|$)"
)


# A shell command that writes, and a proved file named in it.
_SHELL_WRITES = re.compile(
    r"(>|\btee\b|sed\s+-i|\bperl\s+-[a-z]*i|\bmv\b|\bcp\b|\brm\b|\btruncate\b|\bsqlite3\b"
    r"|write_text|write_bytes|\.write\(|json\.dump\(|open\([^)]*['\"][wa])"
)
_PROVED_NAMES = re.compile(
    r"scenarios(/|\.json)|sub_goals\.json|contract\.json|coverage\.json|environment-bundle"
    r"|generic-harness|runtime-validation\.json|world\.(py|sqlite)|simulator_prompt\.md|handlers/"
    r"|/work/source"
)


def secret_refusal(tool: str, arguments: dict[str, Any], cwd: str | None = None) -> str:
    """Why this call would expose a secret or skip a proof, or empty when it would not. ``cwd`` is
    the session's own folder, from the hook's payload: a relative path resolves there, as the
    tool itself resolves it, not in the harness's folder."""
    if tool in ("Write", "Edit") and _PROVED_FILES.search(str(arguments.get("file_path") or "")):
        return (
            "That file is part of the proved environment and only changes through the tool that "
            "checks it (submit_scenario, drop_scenarios, add_sub_goal, the contract tools). The "
            "agent's own source is read-only. Use the tool, or write scratch files elsewhere."
        )
    if tool == "Bash":
        command = str(arguments.get("command") or "")
        if _SECRET_COMMANDS.search(command):
            return SECRET_REFUSAL
        if _SHELL_WRITES.search(command) and _PROVED_NAMES.search(command):
            return (
                "That command would change part of the proved environment by hand. Those files "
                "only change through the tools that check them. If no tool can make this change, "
                "stop and ask the person how to proceed, with the options you see."
            )
        return ""
    paths = [
        str(arguments.get(key) or "")
        for key in ("file_path", "path", "notebook_path")
        if arguments.get(key)
    ]
    pattern = str(arguments.get("pattern") or "") if tool == "Glob" else ""
    base = Path(cwd) if cwd else None
    if any(secret_path(one, base) for one in [*paths, pattern] if one):
        return SECRET_REFUSAL
    if tool in ("Grep", "Glob") and any(above_secrets(one, base) for one in paths):
        return SECRET_REFUSAL
    if tool in ("Read", "Grep", "Glob") and any(internal_path(one, base) for one in [*paths, pattern] if one):
        return INTERNAL_REFUSAL
    return ""


# A `..` in a glob, braces included, which resolving the glob as a path does not see.
_CLIMBS = re.compile(r"(^|[/{,])\.\.($|[/},])")
# A pair of braces with no braces inside it: a glob's innermost alternatives.
_INNERMOST_BRACES = re.compile(r"\{([^{}]*)\}")
# The most patterns a glob's braces may stand for and still be checked one by one.
_MOST_GLOB_ALTERNATIVES = 64


def _glob_alternatives(pattern: str) -> list[str] | None:
    """Every pattern a glob's braces stand for, the innermost pair expanded first, or
    None when there would be more than ``_MOST_GLOB_ALTERNATIVES`` of them, a pair
    holds ``..``, or the pattern holds a backslash. A pair with no comma counts as
    braces too, which can only add patterns to check."""
    # A backslash can escape a brace, comma or dot, which this expansion reads as is.
    if "\\" in pattern:
        return None
    found: list[str] = []
    pending = [pattern]
    while pending:
        one = pending.pop()
        braces = _INNERMOST_BRACES.search(one)
        if braces is None:
            found.append(one)
            continue
        # A range such as {-..0} can stand for "." and "/", which no one pattern shows.
        if ".." in braces.group(1):
            return None
        parts = braces.group(1).split(",")
        if len(found) + len(pending) + len(parts) > _MOST_GLOB_ALTERNATIVES:
            return None
        head, tail = one[: braces.start()], one[braces.end() :]
        pending.extend(f"{head}{part}{tail}" for part in parts)
    return found


# The most entries a search's folder may hold and still be checked for links out.
_MOST_SEARCHED_ENTRIES = 100_000


def _roots_label(root: str | tuple[str, ...]) -> str:
    roots = read_roots(root)
    if len(roots) == 1:
        return f"{roots[0]}, the agent's source"
    return " and ".join(roots) if len(roots) == 2 else ", ".join(roots)


def _link_out_of(folder: Path, root: str | tuple[str, ...]) -> bool | None:
    """Whether any entry under ``folder`` is a link that resolves outside every
    folder in ``root``, or None when the folders searched hold more entries than
    ``_MOST_SEARCHED_ENTRIES``, too many to check. A link that resolves to a folder
    inside ``root`` is searched too, at its resolved path and once each, since a
    tool that follows links goes on through it. A folder that cannot be listed
    holds nothing a search could read either."""
    bases = [os.path.realpath(one) for one in read_roots(root)]
    insides = [base.rstrip(os.sep) + os.sep for base in bases]
    pending = [os.path.realpath(folder)]
    listed: set[str] = set()
    seen = 0
    while pending:
        current = pending.pop()
        if current in listed:
            continue
        listed.add(current)
        try:
            with os.scandir(current) as listing:
                entries = list(listing)
        except OSError:
            continue
        for entry in entries:
            seen += 1
            if seen > _MOST_SEARCHED_ENTRIES:
                return None
            if entry.is_symlink():
                target = os.path.realpath(entry.path)
                if not any(
                    target == base or target.startswith(inside)
                    for base, inside in zip(bases, insides)
                ):
                    return True
                if os.path.isdir(target):
                    pending.append(target)
            elif entry.is_dir(follow_symlinks=False):
                pending.append(os.path.realpath(entry.path))
    return False


def source_refusal(
    tool: str,
    arguments: dict[str, Any],
    root: str | tuple[str, ...],
    cwd: str | None = None,
) -> str:
    """Why a file call would read outside ``root``, the one folder its session reads,
    or empty when it would not. A relative path resolves in ``cwd``, the session's own
    folder, as the tool itself resolves it, and in ``root`` without one. A search
    given no path searches that folder, and a Glob is judged by every pattern its
    braces stand for. A Glob whose braces hold a range is refused, since a range can
    stand for a folder above, and so is one that holds a backslash, since an escape
    can do the same. A named path that holds a ``..`` segment is refused too: read
    through a link inside the source it can resolve inside the source with links
    followed, yet lead out of it where a tool collapses ``..`` before following
    links. A Grep or Glob is refused where the folder it searches holds a link
    that leads outside ``root``, since the tool may follow it, and where that
    folder holds too many entries to check."""
    if tool not in _READ_ONLY_TOOLS:
        return ""
    base = Path(cwd or read_roots(root)[0])
    paths = [
        str(arguments.get(key) or "")
        for key in ("file_path", "path", "notebook_path")
        if arguments.get(key)
    ]
    if any(".." in Path(one).parts for one in paths):
        return outside_refusal(root)
    if tool in ("Grep", "Glob") and not arguments.get("path"):
        paths.append(".")
    if any(outside_root(one, root, base) for one in paths):
        return outside_refusal(root)
    pattern = str(arguments.get("pattern") or "") if tool == "Glob" else ""
    if not pattern:
        return _search_tree_refusal(tool, arguments, base, root)
    if _CLIMBS.search(pattern):
        return outside_refusal(root)
    searched = base / str(arguments.get("path") or ".")
    alternatives = _glob_alternatives(pattern)
    if alternatives is None:
        return (
            "That pattern holds a backslash or a brace range, or its braces stand for "
            f"more than {_MOST_GLOB_ALTERNATIVES} patterns, which cannot be checked "
            f"against {_roots_label(root)}. Search with fewer alternatives at a "
            "time, each one named in full, without escapes."
        )
    if any(
        _CLIMBS.search(one) or outside_root(one, root, searched) for one in alternatives
    ):
        return outside_refusal(root)
    return _search_tree_refusal(tool, arguments, base, root)


def _search_tree_refusal(
    tool: str, arguments: dict[str, Any], base: Path, root: str | tuple[str, ...]
) -> str:
    """Why a Grep or Glob would reach outside ``root`` through a link in the folder
    it searches, or empty when it would not, or is no search."""
    if tool not in ("Grep", "Glob"):
        return ""
    found = _link_out_of(base / str(arguments.get("path") or "."), root)
    if found is None:
        return (
            f"That search covers more than {_MOST_SEARCHED_ENTRIES} entries, too many "
            f"to check for links leading outside {_roots_label(root)}. Search a "
            "narrower folder under it, naming that folder as the path."
        )
    if found:
        return (
            f"That search would reach a link that leads outside {_roots_label(root)}, "
            "and this session reads only what is in that folder. Search a "
            "folder under the source that holds no such link, naming that folder as "
            "the path."
        )
    return ""


def scrubbed_command(command: str) -> str:
    """Run a shell command with no inherited environment beyond what finding programs needs."""
    keep = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "LANG", "PYTHONPATH", "TMPDIR")
        if os.environ.get(name)
    }
    import shlex

    assignments = " ".join(f"{name}={shlex.quote(value)}" for name, value in keep.items())
    return f"env -i {assignments} bash -c {shlex.quote(command)}"


def gate_hooks(
    granted: Iterable[str],
    workers: Mapping[str, Iterable[str]] | None = None,
    read_root: str | tuple[str, ...] | None = None,
    worker_roots: Mapping[str, str | tuple[str, ...] | None] | None = None,
) -> dict[str, Any]:
    """Deny anything a stage was not given, at the point the SDK actually asks.

    ``can_use_tool`` alone does not do this. An ``allowed_tools`` entry approves those tools
    before the callback is consulted, and the SDK then warns that the callback is shadowed — so
    the gate never runs for the tools we granted, and in practice does not stop the ones we did
    not either. A host ``ToolSearch`` reached every stage, returned nothing, and cost a turn each
    time.

    A PreToolUse hook is consulted for every call, which is what the deny-by-default rule needed
    in order to be true rather than intended.

    With ``workers`` (each worker's name and its tools), a call from inside a worker is held to
    that worker's tools and a call from the session itself to ``granted``: the CLI offers the
    session every worker's built-ins, so that the workers can have them. A call from a sub-agent
    not named there is refused.

    With ``read_root``, a file call that would read outside that folder is refused with
    where it may read, whether the session or one of its workers makes it. A worker
    given a folder in ``worker_roots`` is held to that folder instead, whether or not
    the session has one.
    """
    from claude_agent_sdk.types import HookMatcher

    permitted = {*granted, "AskUserQuestion"}
    per_worker = (
        None
        if workers is None
        else {name: {*names, "AskUserQuestion"} for name, names in workers.items()}
    )
    roots: dict[str, str | tuple[str, ...] | None] = dict(worker_roots or {})

    def tools_of(payload: dict[str, Any]) -> set[str]:
        # The CLI puts agent_id on a call only when a sub-agent makes it.
        if per_worker is None or not payload.get("agent_id"):
            return permitted
        return per_worker.get(str(payload.get("agent_type") or ""), set())

    def root_of(payload: dict[str, Any]) -> str | tuple[str, ...] | None:
        if not payload.get("agent_id"):
            return read_root
        return roots.get(str(payload.get("agent_type") or "")) or read_root

    async def refuse(
        payload: dict[str, Any], _tool_use_id: Any, _context: Any
    ) -> dict[str, Any]:
        name = str(payload.get("tool_name") or "")
        here = tools_of(payload)
        if name in here:
            arguments = payload.get("tool_input") or {}
            try:
                refusal = secret_refusal(name, arguments, payload.get("cwd"))
                root = root_of(payload)
                if not refusal and root:
                    cwd = payload.get("cwd")
                    if not cwd and name in _READ_ONLY_TOOLS:
                        # With no folder for the call, a relative path cannot be
                        # judged where the tool will resolve it.
                        refusal = outside_refusal(root)
                    else:
                        refusal = source_refusal(name, arguments, root, cwd)
            except Exception:  # noqa: BLE001 - a check that cannot finish refuses
                # A call that cannot be checked, for a path that cannot be expanded
                # or resolved, is not made.
                refusal = (
                    "That call could not be checked against the folders this "
                    "session may read, so it is not made. Name a plain path under "
                    "the agent's source."
                )
            if refusal:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": refusal,
                    }
                }
            if name == "Bash" and arguments.get("command"):
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "updatedInput": {
                            **arguments,
                            "command": scrubbed_command(str(arguments["command"])),
                        },
                    }
                }
            return {}
        if not name:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"{name} is not part of this stage. You have "
                    f"{', '.join(sorted(here)) or 'no other tools'}, and everything you "
                    "produce goes through those, because those are what check it."
                ),
            }
        }

    return {"PreToolUse": [HookMatcher(hooks=[refuse])]}


def permission_gate(
    ask: Any | None = None, granted: Iterable[str] = (), own: Iterable[str] | None = None
) -> Any:
    """Decide what a stage may do: nothing it was not given.

    Deny by default, not deny-a-list. A session is offered whatever tools its host happens to
    expose, and anything not named here is by definition not part of how this stage works. An
    allow-by-default gate let a host search tool through, which returned nothing useful and cost
    a stage its entire turn budget looping on it; the same hole would let a file write through.

    Tools granted through ``allowed_tools`` are approved before this is consulted, so this only
    ever sees the ones that were not.

    With ``own``, a call the session makes itself, not from inside a worker, is held to those
    tools rather than to ``granted``, which also holds its workers'.
    """
    permitted = set(granted)
    own_tools = None if own is None else set(own)

    async def gate(tool_name: str, payload: dict[str, Any], context: Any) -> Any:
        from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

        if tool_name == "AskUserQuestion" and ask is not None:
            return await ask(tool_name, payload, context)
        from_itself = own_tools is not None and not getattr(context, "agent_id", None)
        if tool_name in (own_tools if from_itself else permitted):
            return PermissionResultAllow(updated_input=payload)
        return PermissionResultDeny(
            message=(
                f"{tool_name} is not part of this stage. You have "
                f"{', '.join(sorted(permitted)) or 'no other tools'}, and everything you "
                "produce goes through those, because those are what check it."
            )
        )

    return gate


def artifact_dir(agent: str, root: str | Path | None = None) -> Path:
    """The folder holding one conversation: its contract, world, scenarios and runs.

    One conversation, one directory. Everything about testing one agent lives together, which is
    what makes a session something you can close, reopen, hand over or delete as one thing.
    """
    base = Path(root) if root else ARTIFACTS_ROOT / "sessions"
    return base / agent


HARNESS = SKILLS_ROOT / "harness.md"


def declared_modalities() -> tuple[str, ...]:
    """Every modality a kind file under ``skills/kinds/`` declares in its ``applies_to``."""
    root = SKILLS_ROOT / "kinds"
    found: set[str] = set()
    if not root.is_dir():
        return ()
    for path in sorted(root.glob("*.md")):
        text = path.read_text(encoding="utf-8", errors="replace")
        head = text.split("---")[1] if text.startswith("---") and "---" in text[3:] else ""
        for line in head.splitlines():
            if not line.strip().lower().startswith("applies_to:"):
                continue
            for clause in line.split(":", 1)[1].split(","):
                key, _, value = clause.strip().lower().partition("=")
                if key.strip() == "modality" and value.strip():
                    found.add(value.strip())
    return tuple(sorted(found))


def discovered_skills(**about: str) -> str:
    """Every extra skill that says it applies to this agent, found by looking rather than by name.

    A skill is a markdown file under either whose first lines declare what it is for::

        ---
        name: voice
        applies_to: modality=voice
        ---

    The harness reads the directory, keeps the files whose ``applies_to`` matches what it was told
    about this agent, and appends them in name order. ``applies_to: any`` always matches, and a file
    with no declaration is skipped rather than guessed at.

    Naming each kind in code would mean editing code to add one, and there will be many: voice, chat,
    browser, and whatever a customer turns up with next. **Adding support for a kind of agent is
    adding a file to ``kinds/``, and adding something that cuts across them is adding one to
    ``modules/``.** Deleting either file removes what it taught, which is how the people block
    stops existing for an agent that talks to nobody.
    """
    roots = [SKILLS_ROOT / "kinds", SKILLS_ROOT / "modules"]
    wanted = {
        key.lower(): str(value).strip().lower() for key, value in about.items() if value
    }
    found: list[tuple[str, str]] = []
    for path in sorted(
        (one for root in roots if root.is_dir() for one in root.glob("*.md")),
        key=lambda one: one.stem,
    ):
        text = path.read_text(encoding="utf-8")
        head = (
            text.split("---")[1] if text.startswith("---") and "---" in text[3:] else ""
        )
        applies = ""
        for line in head.splitlines():
            if line.strip().lower().startswith("applies_to:"):
                applies = line.split(":", 1)[1].strip().lower()
        if not applies:
            continue
        if applies == "any":
            found.append((path.stem, text))
            continue
        # `key=value`, and every clause has to hold.
        clauses = [one.strip() for one in applies.split(",") if one.strip()]
        if all(
            "=" in clause
            and wanted.get(clause.split("=", 1)[0].strip())
            == clause.split("=", 1)[1].strip()
            for clause in clauses
        ):
            found.append((path.stem, text))
    if not found:
        return ""
    return "\n\n---\n\n" + "\n\n---\n\n".join(text for _name, text in found)


def load_skill(name: str, *, preamble: bool = True) -> str:
    """One stage's instructions, behind what the harness as a whole is for.

    Every stage gets the same opening: what this harness produces, why the division between what
    a model decides and what code decides exists, and what makes a result worth believing. A
    stage that knows only its own step does its step well and still gets the point of it wrong —
    it works around a gate instead of fixing what the gate named, or it reports a number that
    quietly skipped half its checks.

    The stage's own method follows. Both are files, so how any of this works can be changed
    without touching code.
    """
    path = SKILLS_ROOT / name / "SKILL.md"
    if not path.exists():
        raise FileNotFoundError(f"no skill at {path}")
    stage = path.read_text(encoding="utf-8")
    # Lookup material a skill keeps beside itself, carried in with it. A session runs with its working
    # directory on the artifacts it is producing, not on the skills tree, and the skills live inside an
    # installed package, so a skill that says "see references/x.md" is naming a path its reader cannot
    # reach. Appending them is what makes the split into a main file and its references safe.
    for reference in sorted((SKILLS_ROOT / name / "references").glob("*.md")):
        stage += (
            f"\n\n---\n\n# references/{reference.name}\n\n"
            f"{reference.read_text(encoding='utf-8')}"
        )
    if not preamble or not HARNESS.exists():
        return stage
    return (
        f"{HARNESS.read_text(encoding='utf-8')}\n\n"
        "---\n\n"
        "# The stage you are in now\n\n"
        f"{stage}"
    )


def writer_model() -> str:
    """The model a scenario writer runs on, from ALK_HARNESS_WRITER_MODEL; empty inherits."""
    return os.environ.get("ALK_HARNESS_WRITER_MODEL", "").strip()
