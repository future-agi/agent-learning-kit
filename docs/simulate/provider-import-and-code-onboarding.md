# Vapi and Retell onboarding: imported targets and repository-created targets

## Status

This is the implementation contract for the hosted harness. It supersedes the earlier assumption
that every environment-backed provider target must be authored entirely by repository code.

## User flows

### 1. Import an existing provider target

The user supplies a Vapi assistant ID or Retell agent ID, a matching run-scoped API key, and the
backend source that implements the target's HTTP tools. The job uses `mode: provider_import`.

ALK:

1. understands and builds the submitted backend source;
2. requires one unambiguous HTTP capability (or `config.public_capability`);
3. fetches the provider definition with the user's key;
4. copies the definition in the user's provider account;
5. rewires custom HTTP tools and provider events to the isolated world's signed HTTPS endpoint;
6. calls only the clone;
7. records every created resource as attempt-owned; and
8. deletes only those recorded resources during cleanup.

The original target is never patched or deleted. Provider-native tools remain provider-native.
Opaque custom implementations and unsupported Retell response engines fail before dialing; ALK
does not synthesize business logic. Retell imports support both Retell LLM and Conversation Flow
response engines. Conversation Flow graphs are copied as a unit, including embedded components,
and every nested custom tool is validated and rewired before any provider resource is created.

### 2. Create from repository code

The user uploads or links a repository containing the complete agent definition, tools and an
`alk.yaml` provider lifecycle. The job uses `mode: environment_backed`.

ALK builds the environment, supplies signed event/tool URLs and the run-scoped provider key, then
executes the repository's provision command. The command creates the provider graph and returns a
validated ownership receipt. Its destroy command removes those resources.

### 3. Connect without cloning

`mode: connect_only` remains a compatibility and diagnostic lane. It calls the supplied ID as-is,
does not rewire tools, and never owns provider resources.

## Trust and credential boundaries

- Vapi/Retell keys are `target_provider` secrets. They are resolved only in the hosted attempt.
- Platform simulator credentials are `simulator_provider` secrets and never enter customer
  processes.
- For Vapi and Retell, the LiveKit room used by the simulated caller is platform infrastructure:
  its URL/key/secret are `simulator_provider` values. For a LiveKit agent-under-test, that
  agent's own LiveKit URL/key/secret remain `target_provider` values. Hosted execution never
  falls back across this boundary.
- Provider definitions, lifecycle receipts and bundles contain no secret values.
- Signed public URLs are capability material and are not persisted in receipts.
- Imported resources carry a deterministic `alk-<job>-w<world>` name/metadata prefix where the
  provider supports it.

## Import support matrix

| Provider | Copied resources | Rewired fields | Deliberate rejection |
| --- | --- | --- | --- |
| Vapi | reusable tools, assistant | assistant server, function/API-request tool URLs | referenced resources that cannot be fetched or copied |
| Retell | Retell LLM or Conversation Flow, voice agent | every nested custom-function URL, agent webhook | custom-LLM and undeclared custom-tool implementations |

## Tool calls, retries and evidence

The world's tool server runs each rewired tool call in one database transaction: the call's
writes, its row in the tool trace and the answer it was given commit together, so a write the
world keeps is never missing from the evidence. If the trace cannot be written at all, the call's
writes are undone, the agent hears a failure, and a durable mark makes the trial unmeasured; an
empty trace is never read as a run that made no call.

A repeat delivery of one tool call is answered from the stored answer and never runs again:

| Provider | Operation id | Repeat delivery |
| --- | --- | --- |
| Vapi | `toolCallList[].id` | answered from the stored answer |
| Retell | none in the request; the `tool_call_id` of the invocation in `call.transcript_with_tool_calls` (chat: `chat.message_with_tool_calls`) when it is the transcript's last invocation, names this tool with these arguments and has no result yet | answered from the stored answer when the id is found |

Retell's custom-function request is `{name, call, args}` with an `X-Retell-Signature` header and
no per-request id; a retry repeats the request. The transcript id above is read from Retell's
documented example, not from a guaranteed field, so a request without it runs unremembered. ALK
therefore sets `max_retry: 0` on every custom tool it rewires, and Retell never retries a call
into the world. Name, arguments and order are never used as a key: an agent that makes the same
call twice made two calls, and the scenario should see both.

## Code agents whose tools come from a stdio MCP server

A Python code agent may get its tools from an MCP server it starts itself over stdio, listed in a
`.mcp.json` in the folder it starts from. On a prebuilt environment ALK never starts that server.
Each world runs the agent from a private copy of its folder, and in that copy every stdio entry of
`.mcp.json` is replaced by a small stand-in (`world_mcp_stdio.py`, standard library only, started
with `python3 -I`). The stand-in keeps the server's name and the tool names the agent knows, lists
only the tools that server serves, and sends every call to the world's MCP endpoint on
`localhost`, so the world's rules answer it and its tool trace records it: `committed`,
`refused` with the rule's reason, or `faulted`. It exits when the agent closes its input. The
agent's own file in the shared build is never changed, and an agent whose file can't be rewritten
is not started.

Compose decides which declared tool belongs to which server, in this order:

1. a name of the form `mcp__<server>__<tool>`, for a stdio server in the file;
2. a tool the agent's reading found as a function in the file the server's command runs
   (`python server.py`, `python -m tools.server`);
3. a tool that is not in the agent's own process, when the file lists exactly one MCP server and
   it is a stdio one.

A tool none of these routes, and that the agent does not run in its own process, is refused at
compose by name (`compose_agent_tools_unbound`). A call to a tool the stand-in does not serve is
answered as a tool error and never reaches the world, so it is not logged as the agent's fault.
Every stdio server in the file is replaced, including one that serves none of the declared tools
(a third-party server started with `npx` or `uvx`, for example): its stand-in lists nothing and
answers every call as not served. A `.mcp.json` that can't be read is refused at compose. Other
entries (HTTP servers) and every other key of the file are kept as they are.

A setting the agent's reading lists as required, but that only a replaced stdio server reads (named
in the server's own module or its entry's `env`), is not asked of the agent at compose, since no
world ever runs that server. It is still asked for when any other file of the agent names it (code
in any language, config, an example env file, a start script, including hidden folders such as
`.agent/`), or when the agent's own code imports the server's module. Documents, version-control,
virtual-env, cache and dependency folders don't count, and a file too large or unreadable to scan
keeps every setting.

An MCP server the agent starts from its own code (for example `StdioServerParameters(command="python",
args=["server.py"])`, an OpenAI Agents SDK `MCPServerStdio`, or a server listed in a config file other
than the start folder's `.mcp.json`) is not swapped. If the reading found its tools as functions of that
server's module, compose refuses them by name (`compose_agent_tools_unbound`) when no file of the agent
imports the module and some other file starts it as a program: its file path or `-m <module>` in code
or config, or a console script that runs it. Otherwise the real server would start in the world and
call its own backend. List the server in `.mcp.json` in the folder the agent starts from, or run the
tools in the agent's own process. When compose can't tell (the module is imported under a name an
installed package maps, say), the agent is composed as before.

Not covered yet: agents written in Node and other languages (a Node or other-language server in a
Python agent's `.mcp.json` is swapped like any other); servers the agent's code starts itself rather than
through `.mcp.json`; other config files (`mcp.json`, `claude_desktop_config.json`, a framework's own
settings); Windows-style paths in a server's command.

## Acceptance gates

Every provider/mode fixture must prove: source build and readiness, clone/provision receipt,
original target unchanged, five multi-turn calls, transcripts and recordings, provider call IDs,
tool evidence when the fixture has tools, evaluation coverage, and cleanup of every owned provider
resource. A green call with missing required evidence is not a pass.

## Reproducible code-upload fixtures

`examples/harness/provider_voice_environment/` contains self-contained Vapi and Retell
repository-created targets plus an import backend. Both targets expose a real
`record_preference` implementation, return ownership receipts, and delete resources in reverse
dependency order. They are certification inputs, not hidden harness implementations.
