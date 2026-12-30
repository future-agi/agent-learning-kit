# Changelog

All notable release changes for Agent Learning Kit are tracked here.

## Unreleased

- Preserve omitted router entry nodes and clean worker prompt concatenations
  (`fi.alk.providers.agent`, `fi.alk.harness.prompt_text`, `fi.alk.harness.tools`,
  `fi.alk.harness.contract`): when a multi-worker contract has multiple source workers with
  declared edges, no spanning root, and no coordinator prompt or tools, `_worker_units` now
  synthesizes a `main` router transitioning to the entry workers while keeping existing
  `behaviour` and `setup_hash` identical for all other topologies. Dynamic prompt evaluation
  (uniform `[Dynamic: ...]` call placeholders, `join()`, multiline concatenation parsing, and
  shared budgeted binding resolution) applies only to worker prompts copied from source
  (`worker.prompt_from`) whose text could not already be read by prior prompt cleaning; only
  those prompts re-hash on the next read, while plain literals, triple-quoted strings,
  parenthesised literals, plain text files, YAML values, reader-written
  `worker.instructions`, and all main prompts keep identical saved text, behaviour text, and
  `setup_hash`.
- Callback adapter regression fixes and round follow-ups (`fi.alk.harness.callback_http_adapter`,
  `fi.alk.harness.call_runner`, `fi.alk.harness.subprocess_http_adapter`, `fi.alk.harness.world.tools`,
  `fi.alk.harness.build`, `fi.alk.harness.node_hook_programs`, `fi.alk.harness.process_runtime`,
  `fi.alk.harness.framework_servers`, `fi.alk.harness.runtime_repair`, `fi.alk.harness.tools`,
  `fi.alk.harness.node_native_addons`, `fi.alk.harness.bundle_author_v2`,
  `fi.alk.harness.compose_discovery`, `fi.alk.harness.source_schema.live`,
  `fi.alk.harness.generated_runtime`):
  - Callback adapter regressions and Hayhooks dispatch: bind `user_prompt` when required or defaulted to
    `None` or empty/whitespace-only text (keeping non-empty text and non-string defaults such as `0` or
    `b""` as configured, when no primary prompt or other unbound required parameter is present), so
    callables such as `def f(request, user_prompt=None)` and `def f(request, user_prompt="")` keep
    receiving their primary argument while `def f(user_prompt="", messages=None)` and `def f(state=None,
    user_prompt=" ")` still receive the utterance; unify `_can_fill_with_introspection`/
    `_call_with_introspection` and `_load_callback`/`_call_hayhooks_method` behind shared planners (with
    actionable `TypeError` messages naming missing required parameters); keep Pydantic AI `Agent`
    subclasses that override `run` or `run_sync` with custom signatures or plain `str`/`dict` results on
    the plain callback path while keeping framework `Agent` runs wrapped; rank overridden
    `run_chat_completion`/`run_chat_completion_async` in three tiers from `_plan_hayhooks_call`
    (`"message"` for a recognised message slot before `run_api*`, `"guess"` for an unrecognised first
    positional parameter after `run_api*` and before plain `run`, and `"none"` for `()`, `(model)`,
    `(body)`, `_THREAD_PARAMS`, `(*args)`, and `**kwargs`-only/bare-decorated chat methods only when no
    other method can be filled and no unfillable `run_api`/`run_api_async` exists, so an unfillable
    `run_api`/`run_api_async` raises its missing-parameter `TypeError` as on `dev`, while chat methods
    without `"messages"` keep `dev`'s introspection keyword set when invoked).
  - MCP, stdio, world, and Node hook follow-ups: match JSON-RPC ids in `_extract_mcp_jsonrpc_response` when
    `request_id` is known (preferring exact id matches, then string/int equivalents, then null/missing-id
    responses and `"server-error"` error replies, then the last unmatched error even when unmatched results
    appear in the same stream, without borrowing another call's non-null result); send empty input (EOF)
    rather than a blank line for empty `stdin_text` utterances while keeping non-empty utterances
    newline-terminated; emit a one-line build note when a `filesystem` store with a variable
    `configured_by` drops non-empty `base_environment` records; move duplicated Node hook program checks
    into a frozen shared `node_hook_programs.cjs` module with private program sets; raise structured
    `JsonRpcErrorEnvelopeError` with `.code` for JSON-RPC 2.0 error envelopes.
  - Node authoring, Dockerfile, Compose discovery, and Python admissibility follow-ups: restore
    `callable-entrypoint-missing` advice on mixed Python and Node repositories with setup enabled and raise
    `NODE_CALLABLE_REFUSAL` in `bundle_author_v2`; move lockfile package presence scanning into
    `node_native_addons`; inherit `ENTRYPOINT`, `CMD`, `WORKDIR`, and `ENV` across Dockerfile `FROM <stage>`
    stages (dropping bare inherited shell/interpreter commands without arguments while preserving `WORKDIR`
    and `ENV`) and allow `/tini-static` and entrypoint shell scripts in runner checks; deduplicate Node
    manifest, runner, and disk-full helpers and drop redundant aliases; unify contained file walking and
    Compose detection in `compose_discovery` (with `COMPOSE_MAX_BYTES` 2 MiB parity and a `services` byte
    pre-check that skips non-Compose YAML parses); align `_source_has_python_escape_hatch` to
    `COMPOSE_WALK_MAX_DIRS`; and read simple `[tool.poetry.dependencies].python` constraints in
    `_pyproject_admits_native_python`.
- End a build at once when the declared callable has required parameters the callback adapter cannot fill and the
  repository has no other chat entry (`fi.alk.harness.authoring_runtime_validation`,
  `fi.alk.harness.chat_ingress_scan`): the adapter's own planner decides what is fillable, and a fillable entry in any
  scanned file, or source that cannot be judged, still goes to repair. The adapter names the callable in an
  `unfillable_callable` field of its error reply (`fi.alk.harness.callback_http_adapter`), and a second failure ends
  the build only for the same callable. A `failure_rule` whose `status_path` is missing from an HTTP 2xx reply can now
  be corrected or removed by the repair (`fi.alk.harness.chat_readiness`, `fi.alk.harness.runtime_repair`,
  `fi.simulate.agent.wrappers.http`).
- Reject unprovisioned Python minors in hosted runs without repair loops
  (`fi.alk.harness.compose_discovery`, `fi.alk.harness.generated_runtime`,
  `fi.alk.harness.bundle_author_v2`, `fi.alk.harness.failure_reasons`,
  `fi.alk.harness.process_runtime`, `fi.alk.harness.diagnostics`,
  `fi.alk.harness.authoring_runtime_validation`, TH-16758): hosted sandbox runs (using the shared
  `is_hosted_sandbox_execution` signal, leaving local developer runs identical to prior behavior) now refuse
  exact minor or patch pins outside the shipped interpreters at plan time, default `UV_PYTHON_DOWNLOADS=never`
  at build time (honoring explicit `build_environment` overrides and hosted ambient overrides while leaving
  local builds unchanged), classify blocked managed-CPython download failures without transient retries, and
  map `python_version_unsupported` in `_fallback_diagnostic` from structured error origin
  (`GeneratedRuntimeError` or `ProcessRuntimeError` `build`/`runtime_unsupported`) rather than error-message
  substrings. Plan, build, and validation share `repo_admits_shipped_python` to attach source-owned
  `python_version_unsupported` only when the repository's own `requires-python` or `[tool.uv].environments`
  excludes every shipped interpreter and no Compose file (discovered via the shared `compose_discovery` module
  matching both standard Compose filenames and `.yml`/`.yaml` files with a top-level `services` mapping, failing
  open on walk truncation) or other runnable Python package admits one (skipping `docs/`, `examples/`,
  `tests/`, `fixtures/`, and tool-only `pyproject.toml` files). Interpreter selection (`_minor_in_specifier`)
  and generic failure classification (`_specifier_supports_any_native`) keep prior behavior unchanged while
  hosted admissibility (`_pyproject_admits_native_python`) uses `specifier_admits_minor` so exact
  shipped-minor patch pins such as `==3.12.3` are not refused at plan time. Ordinary `pip` install failures
  that print ignored older package versions, monorepo/Compose repositories with a runnable alternative,
  conflicts caused only by `runtime.version` or a stale `.python-version` on a compatible repository (keeping
  their exact existing behavior on local runs, and staying repairable on hosted runs), Docker image tags, and
  package downloads whose names contain `python` keep their existing behavior.
- Tool calls of a Python agent that the harness starts for each turn are read again
  (`fi.alk.harness.simulation_mark_bootstrap`) when it is started with `uv run ... python` or by a relative path such
  as `.venv/bin/python`, as uv, pip and Poetry projects are: the startup hook now hands its signing token to that
  child, as it does to one started by name. Before, every tool record of such an agent was unsigned, and its calls
  failed as `tool_trace file has N unreadable record(s)`. Any other program, and any other `python` file in the
  project, still gets no token.
- TRL trainer follow-ups (`fi.alk.trainer_adapters.trl`, TH-16696): each episode's default system prompt opens
  with the brief from its own listing, so its clock line is that episode's world's and not the probe episode's
  (one more listing read per episode, only when the environment serves a brief; a brief passed as `agent_brief=`
  is used as given; an episode whose listing cannot be read is dropped like one that fails to open). The two
  cut-off warnings are said once per run for each kind, not once per batch; `alk_truncated` still marks every
  batch's rows. On a Postgres world, `records()` reads the one table asked for, so serving the clock line no
  longer reads every table at each episode open (`fi.alk.harness.world.stores.postgres`).
- Hand over explicit `module:graph` compiled LangGraph entrypoints from the callback adapter to the LangGraph
  HTTP adapter at load time and attach a default `InMemoryStore` when a compiled graph has `store is None`
  (`fi.alk.harness.bundle_author_v2`, `fi.alk.harness.callback_http_adapter`,
  `fi.alk.harness.langgraph_http_adapter`): every explicit chat callable entrypoint receives
  `ALK_LANGGRAPH_TIMEOUT_SECONDS` matching the agent's chat deadline (default or `chat_call_timeout_seconds`)
  and passes the LangGraph adapter source to `callback_http_adapter.main()`, which inspects the loaded object
  once on the same event loop and hands over to `langgraph_http_adapter` only when `langgraph.graph.state` is
  already in `sys.modules` and the loaded object is a compiled `CompiledStateGraph` taking a `messages` state
  (including bindings and bound `ainvoke`/`invoke` methods). Implicit `langgraph.json` graphs with no explicit
  entrypoint keep their existing plan-time route, plain callables never import LangGraph or LangChain,
  checkpointer graphs remain refused at load, explicit stores are preserved, the default `InMemoryStore` lives
  for the whole process, and LangGraph functional-API (`@entrypoint`) workflows, non-messages state graphs,
  plain callables, classes, lambdas, partials, decorated callables, imported functions, rebound attributes,
  and non-LangGraph runnables stay on `callback_http_adapter`.
- A Node agent's simulation traces reach the simulation project (`fi.alk.harness.simulation_mark_node`,
  `fi.alk.harness.simulation_mark_bootstrap`, TH-16369). The Node trace hook also covers the undici `Agent`, which
  `@traceai/fi-core` 1.4.2 sends through, and undici's own `fetch`. A Node process that the command adapter starts
  now gets the ingest key when it loads that hook, also through a tool of the project's own, such as
  `tsx agent.ts` or `cross-env X=1 tsx agent.ts`. The hook takes the key out of the environment before the agent's
  own code runs, and hands it on only to Node processes and workers that load the hook too, so an agent started by
  a tool that opens a shell, such as `concurrently`, does not get it; when loaded without a key pair, the hook
  drops the customer's Future AGI headers on the collector's two trace routes so those exports are refused instead
  of filed in the customer's project. Before, such an agent's traces went out with its own keys, or not at all.
- Mark rollouts cut off by the episode budget (`fi.alk.trainer_adapters.trl`): a rollout batch from
  `make_rollout_func` carries `alk_truncated`, one entry per row (`"max_completion_length"`,
  `"max_tool_calling_iterations"` or `None`), kept on `GRPOTrainer.last_rollout` and passed to reward
  functions; one warning per batch for each kind of cut-off. Grading is unchanged.
- Chat endpoint runs (`fi.alk.harness.http_chat_call_runner`): a failed HTTP or SSE call reports the endpoint's
  status and answer, with its saved key redacted, instead of `<diagnostic omitted: credential context unavailable>`.
- Retell chat runs (`fi.alk.harness.retell_chat_call_runner`): a finished chat reports the cost Retell billed for it.
- LiveKit voice runs (`fi.simulate.simulation.engines.livekit`): the caller's background sound stops before the room is
  deleted, so a passing call no longer waits five seconds and logs a cleanup error.
- Node tool-trace ESM hook and TypeScript runner repair (`fi.alk.harness.process_runtime`,
  `fi.alk.harness.bundle_author_v2`, `fi.alk.harness.runtime_repair`, `fi.alk.harness.static_env_runtime`):
  the Node ESM tool-trace loader now lives in `tool_trace_node_esm.mjs` and shares `familyForSpecifier` with
  `tool_trace_node.cjs` via `tool_trace_node_family.cjs` (staged together into each world directory) so Node
  stack traces no longer inline a multi-KB `data:text/javascript;base64,...` URL, and `_output_tail` compacts
  large inline base64 `data:` URLs before truncation. Native Node launches through `ts-node` default
  `TS_NODE_LOG_ERROR=1` (keeping full type-aware compilation and decorator metadata while logging type errors
  instead of crashing), static TS runner detection prefers declared `ts-node` over uninstalled `tsx`, and
  runtime repair refuses switching a command to an undeclared Node preload or TypeScript runner while still
  allowing runners the repository already launches (in `package.json` scripts, the final stage of its active
  `Dockerfile`, or the current command) or installs under `node_modules/.bin`.
- A one-shot command's reply no longer includes a tracing SDK's start-up banner
  (`fi.alk.harness.subprocess_http_adapter`): the "OpenTelemetry Tracing Details" block that TraceAI and
  Phoenix `register()` print to stdout is removed before the reply is returned. A turn that prints only
  the banner still fails.
- Proxied MCP `tools/call` rows and OpenTelemetry GenAI event-based tool spans now record the tool's own name,
  arguments, and result (`fi.alk.harness.call_runner`, `fi.alk.harness.simulation_worker_events`,
  `fi.alk.harness.tool_trace_proxy`, `fi.alk.harness.world_door`): `collect_tool_trace_calls` unwraps proxied
  JSON-RPC 2.0 `tools/call` answers (JSON or SSE) on the read side while keeping `refused` from the door's `outcome`
  so MCP tool errors set only `ok=False` and `error`; `simulation_worker_events` falls back to OTel GenAI span events
  (`gen_ai.tool.message`, `gen_ai.choice`, `gen_ai.client.inference.operation.details`) without altering existing
  `gen_ai.tool.call.result` attributes.
- An HTTP chat agent that streams an error event and no reply, as a Google ADK server does when its model call
  fails, now fails with `agent streamed an error instead of a reply: <the agent's error>` at the application
  stage. Before, the error was dropped and the call failed with `response_path segment not found`. A reply or a
  refusal in the same stream is still used first. ADK's `errorCode` and `errorMessage` (a blocked reply) are read
  too, and so is an error that a declared `sse` stream ends on, which used to read as an incomplete stream.
- Hosted callable adapters now serve Pydantic AI `Agent` instances (and their bound `.run` and `.run_sync`
  methods) and OpenAI Agents SDK `Agent` instances (`fi.alk.harness.callback_http_adapter`): each turn runs
  through the framework's async entrypoint, keeping native history, dependencies, handoffs and context per
  `thread_id` (bounded by `ALK_CALLBACK_MAX_THREADS`, default 256), rebuilding history from the kit's messages
  when `thread_id` is absent or after a restart, and avoiding duplicate replay on a retried turn. Reply reading
  also handles `user_prompt` parameters, `final_output` fields and structured `BaseModel`/dataclass/dict outputs
  on result objects while leaving existing callback signatures and reply precedence unchanged.
- A held-out evaluation can name its training run (`fi.alk.trainer`, `fi.alk.rl_cli`, TH-16453):
  `start_evaluation(..., training_run=None)` and `alk rl eval-start --training-run <name>` send the labelled
  run's name, so the result shows on that run; left out, the request is unchanged.
- End `stdin_text` command input with a trailing newline (`fi.alk.harness.subprocess_http_adapter`):
  `InputMode.STDIN_TEXT` now appends `\n` when the utterance does not already end with one (without
  altering `ALK_USER_MESSAGE`), so line-oriented CLI readers such as Node `node:readline/promises`
  `question()` resolve the turn instead of hitting EOF before a line delimiter. Environments built
  before this change keep the previous adapter copy until rebuilt.
- Preserve `python -m <module>` start commands during upload scan (`fi.alk.harness.scan_entry`,
  `fi.alk.harness.bundle_author_v2`, `fi.alk.harness.job`): `start_file()` now resolves in-repo
  `python -m <pkg.module>` targets (sharing `_python_flag_cursor`) when `Dockerfile` `CMD` or `Procfile`
  launches a packaged module, keeping the runnable server entry instead of falling back to another file.
- Unwrap single-dict tool handler arguments using the sealed contract's declared argument names
  (`fi.alk.harness.process_runtime`, `fi.alk.harness.in_process_door_bootstrap`,
  `fi.alk.harness.livekit_tool_trace_bootstrap`): when spawning a process with world-door or Python
  tool-trace bindings, the runtime passes each tool's declared argument names from `contract.json` in
  `ALK_TOOL_DECLARED_ARGS`. Both bootstraps unwrap a single mapping parameter only when the contract
  declares the inner keys rather than that parameter name, leaving tools that declare a dict argument and
  other frameworks unchanged, while keeping `claude_agent_sdk` route-mode unwrapping intact.
- Pre-spawn runtime isolation and cache `OSError`s (`fi.alk.harness.process_runtime`,
  `fi.alk.harness.diagnostics`, `fi.alk.harness.authoring_runtime_validation`, `fi.alk.harness.user_files`):
  `spawn_source_process` now logs and reports the failing step, error class, symbolic `errno`, and `strerror`
  without host paths. Disk-full errors (`ENOSPC`) during isolation or cache setup are classified as
  `FailureDomain.ENVIRONMENT` (`platform disk space limit (ENOSPC)`) with no infrastructure diagnostic on the
  runtime-validation lane so large build trees remain repairable, while staying `FailureDomain.INFRASTRUCTURE`
  (retried) on real runs where multi-world fan-out or mid-run state can fill the sandbox disk. Other
  isolation and cache filesystem errors (such as `EIO`, `EACCES`, or `EDQUOT`) attach a retryable
  `runtime_spawn_infrastructure_failed` diagnostic for bounded infrastructure retries with zero
  `runtime_repair` loops. Build-created non-regular file errors (FIFOs and Unix sockets,
  `not a folder, file or link`) and unrelated spawn errors (port conflicts, stdio MCP rewrites,
  managed-engine spawn) keep their existing recovery paths.
- Serve an environment's agent brief with the task listing (`fi.alk.harness.ors_routes`,
  `fi.alk.harness.bundle_releases`): a packaged environment's `sample_agent.md` is sealed into its release as
  `agent_brief.md`, and `task_tools` returns it as `agent_brief` for `format=openai`, `anthropic` and `mcp`,
  closed with the date and time of that episode's world. Absent when the environment has no brief; the `ors`
  shape is unchanged. Packaged environments get new digests and need a re-seal.
- Hayhooks wrappers keep the conversation (`fi.alk.harness.callback_http_adapter`,
  `fi.alk.harness.bundle_author_v2`, `fi.alk.harness.runtime_repair`): authoring suggests the class entrypoint,
  and when a pinned `module:Class.run_api` belongs to a `BasePipelineWrapper` subclass whose chat method takes
  `messages`, the callback adapter runs that chat method.
- A Hayhooks pipeline wrapper runs as a callable agent (`fi.alk.harness.callback_http_adapter`): `setup()` is
  called before the first turn of a `BasePipelineWrapper` subclass, `module:PipelineWrapper` finds the run method
  the class overrides, `run_chat_completion` gets its `model`, `messages` and `body`, and a streamed reply is read
  whole. Before, the class was refused as having no runnable method, or its turns failed on what `setup()` creates.
  Every other class, function and generator is called and read as before.
- Open the TRL default system prompt with the environment's agent brief (`fi.alk.trainer_adapters.trl`):
  `environment_factory` reads `agent_brief` from the probe episode's listing and puts it before the generic
  tool-use lines. With `tools=`, pass `agent_brief=` too ("" for none); a row with its own `system` message is
  left as it is.
- Reject strict JSON-RPC 2.0 error envelopes returned on stdout by one-shot commands
  (`fi.alk.harness.subprocess_http_adapter`, TH-16777): `_response_text` now raises `RuntimeError`
  (HTTP `500`) when a subprocess exits `0` with stdout consisting strictly of JSON-RPC 2.0 Section 5
  error object(s) (`{"jsonrpc": "2.0", "id": ..., "error": {"code": ..., "message": ...}}`),
  preventing unsupported stdio JSON-RPC / ACP servers from false-passing chat readiness. Normal
  prose, plain JSON replies, custom JSON payloads with extra reply keys, and JSON-RPC `result`
  responses are unchanged. Environments built before this change keep the previous adapter copy
  until rebuilt.
- Prevent empty-world `save_world` deadlocks and world-check rewrite loops (`fi.alk.harness.contract`,
  `fi.alk.harness.world.tools`, `fi.alk.harness.source_data_invariants`, `fi.alk.harness.bundle_author_v2`,
  `fi.alk.harness.prove`): `holds_no_business_state` now shares `NON_RELATIONAL_STORES` and ignores unreferenced
  dependencies only when `data_store.kind` is explicitly non-relational while treating descriptive notes on
  `in_process`, `in_memory`, and `filesystem` stores without a loader/schema seam as holding no harness-managed
  baseline; `add_world_check`, `check_world`, and `save_world` share `_is_data_free` so non-data-free empty
  worlds refuse on missing data/handlers rather than demanding checks against `{}`, and per-check-name rewrite
  and blind-save stuck guards stop repeated unchanged-world loops.
- Wire read `*_PORT` env aliases to per-world port placeholders (`fi.alk.harness.bundle_author_v2`,
  `fi.alk.harness.scenario_tools`, `fi.alk.harness.input_requests`): non-LiveKit control `*_PORT`
  variables equal to the contract port without a remote or malformed `*_HOST`/`*_URL` peer now resolve
  to `{{PORT_<control>}}` across Python and JS/TS/Deno env-read forms (reusing `env_read_patterns_for`
  and `strip_comments_preserving_lines`) and clear `fixed_port=None` for parallel `W >= 2` execution.
- Reject uninstalled native Node LangGraph.js CLI commands and Node-only `callable` ingress earlier
  (`fi.alk.harness.framework_servers`, `fi.alk.harness.tools`, `fi.alk.harness.runtime_repair`,
  `fi.alk.harness.bundle_author_v2`): contract acceptance and runtime repair now reject native Node
  `npx @langchain/langgraph-cli dev` / `dlx` commands and locked Node packages (or unlocked packages
  declaring no dependencies or workspaces) invoking `langgraphjs dev` without `@langchain/langgraph-cli`,
  refuse `interface.kind="callable"` on Node-only runtimes and JS-only `langgraph.json` repositories,
  and raise `runtime_node_http_interface_required` before Python callback discovery at bundle compile
  time. Bun, unlocked packages with dependencies or workspaces, nested npm binaries, mixed Python+Node
  repositories, and existing runtime repair recovery paths are unchanged.

- Refuse unbuildable native JavaScript lockfile and `packageManager` layouts early without repair loops
  (`fi.alk.harness.bundle_author_v2`, `fi.alk.harness.agent_type_check`, `fi.alk.harness.failure_reasons`,
  `fi.alk.harness.failure_file`, `fi.alk.harness.browser_environment`, `fi.alk.harness.authoring_entrypoint`,
  `fi.alk.harness.hosted_chat_entrypoint`, `fi.alk.harness.cli`): shared the Bun and Node
  `packageManager`/lockfile validation between the planner and preflight, emitting
  `ReasonCode.JS_MANIFEST_INVALID` (`"js_manifest_invalid"`, `RepairOwner.SOURCE`, `user_actionable`)
  consistently across validation and preflight lanes with the raw error code, relative manifest and
  lockfile names, and concrete fix guidance only when planning the control agent, neither the Bun nor the
  Node lane accepts the package, and the repository has no Compose file (standard names via
  `_contained_compose_files`, including dot-folders, or any YAML mapping with a top-level `services`
  mapping), Python file or manifest (`is_python_manifest`), or other `package.json` outside skipped
  directories (keeping ancestors of the checked package unskipped), while keeping multi-service Compose
  setups, multi-package/polyglot repos, and repairable JS mismatches repairable.

- Connect-only chat endpoints are read as chat agents (`fi.alk.harness.understand`, `fi.alk.harness.tools`):
  a provider-source connect-only job on the `http` or `chat_endpoint` connector now saves its contract with
  modality `chat` whatever modality the reading submits, so a build no longer authors voice scenarios for it.
- Route source-owned schema refusals directly to terminal rejection and live schema adaptation
  (`fi.alk.harness.authoring_runtime_validation`, `fi.alk.harness.bundle_author_v2`, `fi.alk.harness.failure_reasons`,
  `fi.alk.harness.kit_adapt`, `fi.alk.harness.diagnostics`): `SOURCE_SCHEMA_UNSUPPORTED` failures now map through
  `refusal_of` to `unsupported_source_construct` (`RepairOwner.UNSUPPORTED`) so `LiveSchemaAdapter` runs on attempt 1
  instead of looping runtime repairs, while `generic_pipeline_source_schema_required` stays repairable when an
  unselected Compose file mounts a schema. `early_readiness_refusal` defers only when an enabled `kit_adapt` adapter
  actually applies to the error, gated on `refusal_of`.
- Opt-in continuous weighted training reward (`fi.alk.harness.reward_weighting`, `fi.alk.harness.catalogue`,
  `fi.alk.harness.ors_routes`, `fi.alk.trainer`, `fi.alk.trainer_adapters.rewards`, TH-15423):
  - Added optional `weight` (1 to 5, default 1) and `role` (`progress`, `guard`, or empty) fields on `SubGoal`,
    omitted from serialized `sub_goals.json` when at defaults so standard builds remain byte-identical.
  - Added opt-in `weighted_reward="futureagi.reward.weighted_subgoals.v1"` (`WEIGHTED_REWARD_V1`) across ORS
    `/create`, `/batch/create`, sync/async SDK clients, and TRL/veRL/Tinker trainer adapters while keeping
    default binary `reward` semantics unchanged.
- Unified hosted E2B template (`Dockerfile.hosted`, `scripts/e2b-template.py`):
  - Folded the Desktop CUA X11/AT-SPI runtime packages and `/opt/alk/desktop-runtime` marker directly into
    `Dockerfile.hosted` (stripping `utempter`'s setgid bit during image hardening) and deleted the separate
    `Dockerfile.hosted.desktop` image and `--surface` / `--base-image` publisher flags.
  - Every published `alk-hosted-*` E2B template now certifies Browser CUA and Desktop CUA (including a live
    `DesktopSession` screenshot + D-Bus smoke check and `desktop-no-utmp-setgid`) out of the box with no
    separate desktop template pin required in Platform or deployment.
- Pure PEP 420 `fi` namespace packaging and OpenTelemetry `SpanProcessor._on_ending` support (`fi._alk_internal`,
  `fi.evals.errors`, `fi.evals.otel.processors.base`):
  - Removed root `src/fi/__init__.py` and relocated ALK's internal HTTP/utility helpers from `fi.api` and `fi.utils`
    to `fi._alk_internal` so `agent-learning-kit` coexists cleanly with `futureagi` in either wheel install order
    with zero file overwrites.
  - Inherited `opentelemetry.sdk.trace.SpanProcessor` on `BaseSpanProcessor` and implemented `_on_ending` delegation
    across `FilteringSpanProcessor`, `CompositeSpanProcessor`, and `ConditionalProcessor` for OpenTelemetry SDK 1.40+.
  - **Breaking change / Upgrade note:** Users upgrading `agent-learning-kit` in an environment that already has
    `futureagi` (or `ai-evaluation`) installed must run `pip install --force-reinstall --no-deps futureagi` (and
    `ai-evaluation` if installed) after upgrading, because uninstalling the previous `agent-learning-kit` removes
    shared `fi/__init__.py`, `fi/api/*`, and `fi/utils/*` files listed in its old `RECORD`.
  - **Breaking change:** SDK exceptions previously imported from `fi.utils.errors` (`SDKException`,
    `MissingAuthError`, `InvalidAuthError`, `InvalidValueType`, `MissingRequiredKey`,
    `MissingRequiredConfigForEvalTemplate`, `InvalidAdditionalHeaders`, `DatasetNotFoundError`,
    `FileNotFoundException`, `UnsupportedFileType`, `EvaluationRefused`, `EvaluationBatchDenied`,
    `EvaluationBadRequestError`) are now publicly exported from `fi.evals.errors` (and `fi.evals`).
  - **Dev / hosted deploy note:** Rebuild hosted/sandbox images from this commit or later before using
    `ALK_HOSTED_SOURCE_OVERLAY`; pre-PR images contain a site-packages `fi/__init__.py` that shadows a PEP 420
    source overlay.
- Agent entry from the start command (`fi.alk.harness.scan_entry`, `fi.alk.harness.agent_scan`,
  `fi.alk.harness.scan_document`, `fi.alk.harness.scan_walk`, `fi.alk.harness.job`,
  `fi.alk.harness.bundle_author_v2`, `find-agents` skill):
  - The scan names the file the agent's folder starts, from its Dockerfile's last `CMD`/`ENTRYPOINT`, else
    its `package.json` start script, else a Procfile `web:` line, over the code check's or the model's pick.
    A start command the scan can't read falls back to that pick. Folders shared by several agents keep each
    agent's own entry.
  - Each agent row gains an optional `entry_options` list (at most 10 `{"path", "reason"}` items, the entry
    first; reasons `start_command`, `serves`, `picked`, `runnable`) so a person can pick another start file.
  - Among Python entry candidates that otherwise tie, a file that serves requests wins over a shorter path.
  - Jobs take an optional `source.entry` (relative to the source root, inside any subfolder; an invalid one is
    ignored). The reading and the build are told to start it, and a Dockerfile `CMD` fill that starts another
    file of the same language starts the named entry instead, as does a Python plan that would otherwise
    start `agent.py`.
- Path B rollout (`fi.alk.trainer_adapters.trl.path_b_rollout_func`, `policy_capture.make_path_b_rollout_func`):
  a missing, ungraded or uncaptured episode now gives a one-token pad row (`env_mask=[0]`, `reward=None`) instead of
  an empty `[]` row, so the batch keeps one row per task and trial. A `poll_interval` of zero or below is refused
  before any run starts unless you pass your own `sleep_fn`.
- Trainer SDK episodes (`fi.alk.trainer`): the call that ends an episode is retried once, under the same action id,
  when it fails to connect or gets a retryable 5xx, and each episode the TRL adapter drops now logs one warning,
  `episode dropped (<reason>): <error>`.
- `alk rl`: a network error prints one `alk rl: ...` line and exits 1 instead of a traceback, and `start-run` takes
  `--release-digest` to pin the environment version a run trains on.
- `PolicyCaptureProxy.auth_token` is removed; use `inbound_api_key`, the same token.
- Retail environment (`fi.alk.environments.retail`): every coded check fails when a change to a customer's records
  was tried for a customer other than the one in the conversation, including a try the store refused.
- Stdio MCP stand-in planning and live proving (`fi.alk.harness.mcp_stdio_plan`, `fi.alk.harness.bundle_author_v2`,
  `fi.alk.harness.live_proof`, `fi.alk.harness.world.handle`, `fi.alk.harness.world.tools`):
  - Unified `.mcp.json` stdio MCP planning in `plan_process_stdio_servers`, wired `world-mcp` and `ALK_MCP_STDIO_PLAN`
    for user-built Bundle V2 runs with authored world handlers, and bound `world_mcp` endpoints during live proving.
  - A stdio server the sandbox can't start (a Node launcher) is always swapped for the stand-in. A tool of it the
    contract binds to a function of the agent's own code is served by that function, in the stand-in the agent
    starts and behind the world's door; one the world has a handler for is served by `world-mcp`, which beside a
    door has the door record its calls; a tool nothing serves is named in a warning at the seal.
- RL training labels and episode logs (`fi.alk.trainer`, `fi.alk.trainer_async`, `fi.alk.trainer_adapters.trl`,
  `fi.alk.harness.ors_adapter`, `fi.alk.harness.ors_routes`, `fi.alk.harness.sandbox_server`):
  - Added optional keyword-only `training_run`, `round`, and `checkpoint` labels to `episode`, `async_episode`,
    `start_run`, and `environment_factory`, plus `finish_training_run` and the `FutureAGILabels` TRL callback.
  - Added `GET /episode_log` on the ORS router (snapshotted on terminal grade so it keeps serving after `/delete`
    until `/delete_session` or expiry), returning action-log rows and train-split `sub_goal_reasons` for user-built
    environments while omitting `sub_goal_reasons` from `/call`.
  - Added user-built environment support to `POST /rl/serve` via `LaneReleases`.
  - **Breaking change:** `FutureAgiEnvironment.trainer_kwargs()` now always raises `TrainerError` instead of
    returning kwargs for stock `trl.GRPOTrainer` (which silently replayed tasks `0..n-1` every batch); use
    `fi.alk.trainer_adapters.trl.GRPOTrainer` instead.
- RL training SDK (`fi.alk.trainer`) covers the calls around a training loop: `check_key`, `environments`,
  `sessions`, `runs`, `cancel_run`, `wait_for_run`, `start_evaluation` and `evaluation`. `start_run` gains
  `policy_model`, `parallelism` and `release_digest`; `run_episodes` gains `finished` and
  `include_tool_calls`. A new `alk rl` command (`check-key`, `environments`, `tasks`, `sessions`, `session`, `runs`,
  `run`, `start-run`, `cancel`, `eval-start`, `eval`, `finish`) prints each answer as JSON and reads a model
  endpoint's key from an environment variable, never from an argument.
- `Episode.speech_tool` (and `await AsyncEpisode.speech_tool()`) names the tool that speaks to the simulated
  person (one `task_tools?format=openai` call per episode on first read). Once it is known, `say()` speaks through
  it when no `tool=` is given; before that `say()` still uses `"say"` and makes no extra call.
- Path B set-up in `fi.alk.trainer_adapters`: `trl.path_b_train_dataset` builds the dataset a Path B rollout reads;
  `path_b_rollout_func` and `make_path_b_rollout_func` take `training_run=` and `checkpoint=` so every step's hosted
  run carries the same training run and the trainer's step as its round (`FutureAGILabels` binds to the rollout
  function too); `PolicyCaptureProxy(port=...)` listens on a port you choose and reports it as `.port`, and a port
  already in use raises a `RuntimeError` that says how to free it.
- `fi.alk.trainer_adapters.trl.GRPOTrainer` keeps the newest batch a rollout produced on `last_rollout` (the token
  ids, log-probs, mask and rewards TRL trained on, plus each row's task handle), for both paths, and binds a
  `FutureAGILabels` callback to a Path B rollout function as it already did to an environment class.
  `alk rl finish` names the missing flag when `--policy-base-url` comes without `--policy-model`.
- Path B policy capture proxy (`fi.alk.trainer_adapters.policy_capture.PolicyCaptureProxy`) now requires the
  bearer token on every method (`GET`, `HEAD`, `PUT`, `PATCH`, `DELETE`, `OPTIONS` answer 401 without it and 405
  with it), and refuses an `inbound_api_key` that is empty, non-ASCII or padded with whitespace;
  `examples/path_b_grpo.py` passes `proxy.inbound_api_key` as `policy_api_key`.
- TRL adapter (`fi.alk.trainer_adapters.trl`): a tool whose parameters carry `enum` or `items` is now shown to
  the model as its `/task_tools?format=openai` schema, so the allowed values and the item types reach the prompt
  as they do in verl and in the evaluation. Every other tool renders exactly as before. The typed tool methods
  (the stock `trl.GRPOTrainer` path) gain `Literal` and typed `list` annotations for the same tools.
- TRL adapter (`fi.alk.trainer_adapters.trl`) tracks `stopped` rollouts in `make_rollout_func` so rollouts
  clipped at `max_completion_length` or producing no action never re-run their last turn.
- TRL adapter (`fi.alk.trainer_adapters.trl`) now routes plain-text replies to the speech tool,
  runs rollout phases concurrently inside `SessionGate`, defaults `max_tool_calling_iterations` to 40,
  configures TRL's `add_response_schema` and prefix-preserving chat template lazily inside `make_rollout_func`,
  prepends the eval system prompt with sanitized tool names when missing, joins multi-block prompts with
  `\n\n` in `fi.alk.trainer.Episode._parse_prompt`, drops per-task generation failures cleanly, and splits
  callbacks (`fi.alk.trainer_adapters.trl_callbacks`) and the no-gradient parity check
  (`fi.alk.trainer_adapters.trl_parity`) out of `trl.py` (with `EvalServerSession` and
  `wait_for_evaluation` in `fi.alk.trainer`).
- Agent scan (`fi.alk.harness.scan_walk`, `fi.alk.harness.scan_document`): a read whose default is `""` or
  `None` now counts as having no default. A lone model-provider key the agent's code reads is listed in
  `required_env_names`; two or more become one group in the new optional `required_env_choices` field of each
  agent row.
- Agent scan (`fi.alk.harness.scan_walk`): a JavaScript or TypeScript file that binds a name to `process.env`
  (`env = process.env` as a parameter default or a variable) now has its upper-case reads through that name
  (`env.KEY`, `env?.KEY`, `env["KEY"]`) found as env reads, with the same optional and required rules as
  `process.env.KEY`.
- Agent scan and framework detection (`fi.alk.harness.scan_walk`, `fi.alk.harness.framework_detection`):
  JavaScript and TypeScript agents built with `@openai/agents`, `@langchain/langgraph`, the Claude Agent SDK,
  the Vercel AI SDK (only with `tools`, `maxSteps`, `stopWhen` or an SDK agent class) and other listed SDKs are
  now found as entry points, and zod schemas parsed against `process.env` or built with `createEnv` are read as
  settings. Pydantic `BaseSettings` fields (v2 aliases, v1 `Field(env=...)`, an inherited `env_prefix`) are read
  as settings, `browser_use` and `mcp_agent` are named, and settings read by config modules an entry imports are
  listed. A local `agents` package (with `__init__.py`) beside the importing file also shadows `openai-agents`, a
  `workflows` import counts as LlamaIndex only when the repo declares or imports LlamaIndex, and a
  `package.json` moves only a script agent's folder. Each model client the code builds still requires its own key.
  Config modules are followed up to three imports deep and 256 files, for agents in a subfolder only.
  `os.environ.pop` reads are listed, script comments and `import type` lines are not read as code, a script
  check that logs before it exits or throws still makes its setting required, and a client given its key
  through a prefixed argument (`openai_api_key=`), a `**` spread, a positional key or an `apiKey` shorthand
  implies no model key. The `package.json` framework fallback reads the nearest `package.json`, and only for a
  folder with script source and no Python, under the file limit.
- Agent discovery (`fi.alk.harness.scan_walk`) skips the macOS metadata files (`._*`) that a zip
  made on a Mac carries next to each file. They were counted as unread Python, which marked an
  upload's scan as truncated even when it found its one agent.
- Native Node workspace builds (`fi.alk.harness.node_workspace_compile`) now statically detect unbuilt local
  TypeScript workspace dependencies and safely compile them in topological order using lockfile-installed
  `tsc` / `tsc-multi` (preserving `--ignore-scripts`), followed by an isolated `python3 -I` dist probe.
  Root-widened Node processes are now recognized as Node across `NODE_OPTIONS` checks, Python tool-tracer
  suppression, and sealing. Workspaces with unbuilt dependencies using unsupported build scripts (e.g.
  `tsup`, `rollup`, `vite`) now fail closed at plan time with `runtime_node_workspace_unbuilt`, and
  workspace package `main`/`exports` entries containing `..` or symlinks are refused with
  `runtime_node_manifest_unsafe`.
- Native and Compose Node runtimes (`fi.alk.harness.bundle_author_v2`) now support `pnpm` and Yarn (v1 and pinned
  Berry) alongside `npm`, accept `npm` projects without a `packageManager` pin, support `npm`/`pnpm`/`yarn`
  workspace members installed from the workspace root lockfile, accept package script and local-binary launchers
  (`npm`/`pnpm`/`yarn` run, `npx`, and `node_modules/.bin` executables), detect Node runtimes from
  `npm`/`pnpm`/`yarn`/`npx` commands, and refuse unsafe configurations (symlinked, `..`, or absolute Node workdirs,
  `.yarnrc.yml` plugins or env-file injection, `.env.yarn`, pnpm `configDependencies`, and pnpm Node-version
  switching via `.npmrc`, `pnpm-workspace.yaml`, or `executionEnv.nodeVersion`).
- Path A RL episodes now enforce `step_limit` (`max(25, scenario.max_turns * 6)`) in both `BundleReleases` and
  `LaneReleases`, and `LaneReleases` now enforces `turn_limit` (`max(1, scenario.max_turns)`) when serving a customer
  so built-environment conversations end at `max_turns` like sealed releases. Calling a tool on the `step_limit`-th
  step stops and auto-grades the episode (`finished=True`, `ended="step_limit"`), including when the final step
  returns a tool refusal.
- Build and certify-only runs now write `rl-serve.json` (unserved scenarios and pre-session tool specs) and the
  sandbox server stamps `X-ORS-Server: alk` on handled HTTP responses.
- Harness readiness classification (`fi.alk.harness.chat_readiness._failure_code`) and runtime dependency repair
  (`fi.alk.harness.runtime_repair._explicit_dependency_candidate`) now handle missing Python module errors
  (`ModuleNotFoundError` / `No module named '<mod>'`) from non-network, non-`tool_events` 5xx chat responses as
  `chat_ingress_failed` and match them (as well as dependency-extra `install pkg[extra]` hints) against source
  `[project.optional-dependencies]` extras with exact-over-inferred ranking and fail-closed validation.
- Runtime validation (`fi.alk.harness.authoring_runtime_validation.validate_once`) now logs a single redacted
  diagnostic line before falling back from a failed in-place setup check (`keep_processes=True`) to a full
  restart (`keep_processes=False`), instead of silently swallowing the first-try failure.
- `RuntimeToolService` (`fi.alk.harness.contract`) now accepts an optional `url_path` suffix (omitted when empty
  so existing serialized contracts stay byte-identical), and `fi.alk.harness.bundle_author_v2` appends it to
  `{{TOOLS_API_URL}}` (including matching separate worker channel addresses) while keeping `tool-proxy`'s
  `UPSTREAM_URL` as a bare origin.
- The harness now supports PostgreSQL-backed agent repositories configured via split connection environment
  variables (`POSTGRES_HOST/PORT/DB/USER/PASSWORD`, `PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD`, and
  `DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD`) via `WORLD_DATABASE_HOST/PORT/NAME/USER/PASSWORD` derived
  strictly from `WORLD_DATABASE_URL` (with `WORLD_DATABASE_PASSWORD` redacted from logs):
  - `fi.alk.harness.bundle_author_v2` auto-wires referenced split families when the reading or Compose
    topology uses Postgres, and ignores saved `POSTGRES_*`/`PG*`/`DB_*` values (with a warning) once wired
    to the world database.
  - `fi.alk.harness.process_preflight` and `fi.alk.harness.runtime_files` accept whole-value
    `{{WORLD_DATABASE_*}}` part tokens only when a Postgres `WORLD_DATABASE_URL` capability exists, and fail
    closed on unknown, door/reader, embedded, or unresolved `{{WORLD_*}}` tokens in `config_files`.
  - `fi.alk.harness.runtime_repair` adds a kit-made split-PostgreSQL candidate for `localhost:5432`/user
    `postgres` authentication and connection failures.
- Chat readiness (`fi.alk.harness.chat_readiness._failure_code`) now classifies 502/503/504 responses whose body
  reports missing local provider credentials (`Unable to locate credentials`, `NoCredentialsError`) or an
  unconfigured provider (`PROVIDER_UNCONFIGURED`, `PROVIDER_CREDENTIALS_MISSING` in `fi.alk.harness.diagnostics`)
  as `chat_ingress_failed` instead of `external_service_unavailable` (preserving `external_service_unavailable` for
  network errors and `tool_events`). Runtime repair (`fi.alk.harness.runtime_repair._provider_selector_candidate`)
  now discovers Pydantic `BaseSettings` provider fields (failing closed on dynamic or case-sensitive settings and
  field aliases) via source-scope scanning when tracebacks omit them, selects an unambiguous user-credential-backed
  provider when the default provider lacks credentials (refusing if credentials were supplied for the default or
  failing provider), and updates planner-written selector values in place without clobbering user secret aliases.
- Provider-selector runtime repair (`fi.alk.harness.runtime_repair._workdir_config_paths`) now scopes generated
  dotenv `config_files` (`.env`, `.alk-runtime.env`) under `runtime.workdir` (failing closed on unsafe, symlinked,
  or escaping workdirs) so subfolder repositories pass environment-plan validation.
- `resolve_environment_plan` (`fi.alk.harness.bundle_author_v2`) now includes the offending path and expected
  `process.working_directory` in `runtime_config_outside_process_source` and
  `runtime_directory_outside_process_source` errors while preserving the exact error-code prefix.
- `fi.alk.harness.process_diagnostics.source_secret_masks` no longer fails with `IsADirectoryError` (and no longer
  leaks the open file descriptor) on a listed name that links to a folder. It now walks into the linked folder
  under the link's name, so files such as `.aws -> config/aws` -> `.aws/credentials` stay masked and
  runtime-repair diagnostics are no longer withheld.
- `Runtime` validation and `submit_contract` now reject `execution: "native"` paired with a non-empty
  `runtime.dockerfile` (`runtime_selection_conflict`), and the `submit_contract` schema clarifies that
  `runtime.dockerfile` is only for `execution=auto`.
- LangGraph.js repositories whose `langgraph.json` declares JS/TS graphs (`.js`, `.cjs`, `.mjs`, `.jsx`,
  `.ts`, `.cts`, `.mts`, `.tsx`) no longer fail bundle authoring with `langgraph_graph_invalid`, and
  `langgraphjs dev` / `@langchain/langgraph-cli dev` commands are now recognized as LangGraph dev servers
  and served through the threads and runs API.
- The LangGraph HTTP adapter (`fi.alk.harness.langgraph_http_adapter`) now passes a fresh `context={}` to
  `GRAPH.ainvoke()` on each turn when a compiled LangGraph graph declares a dataclass or Pydantic `BaseModel`
  `context_schema` and accepts `context`, so those graphs receive their schema defaults instead of
  `runtime.context=None`, while leaving other schemas (such as `TypedDict` or non-class annotations like
  `Optional[dict]`) untouched.
- In-place world resets (`fi.alk.harness.process_runtime._clone_or_reset_world`) now preserve kept per-world
  handles in `partial_handles` when `_seal_world_store` fails, so the subsequent full-respawn retry terminates
  the still-running world processes instead of colliding on their ports. Template-database resets
  (`_reset_template_database`) are now serialized per `(host, port)` to prevent concurrent PostgreSQL catalog
  updates (`tuple concurrently updated` on `REVOKE SET ON PARAMETER`) across parallel validation lanes.
- `validate_scenario` and `accept_scenario` now reject scenarios that have only `worker:<id>` sub-goals and 0 `task`
  sub-goals (sharing `task_sub_goal_problems`), while still allowing `as_it_was=True` restores of previously saved
  scenarios. `SubGoal.worker` strips whitespace around the worker id, and `worker_subjects_note` and the build/scenario
  skills guide writers to add `worker:<id>` sub-goals only for `separate` workers and grade in-process (`shared`)
  workers with a `task` sub-goal.
- Agent discovery (`fi.alk.harness.scan_walk`) now reports a multi-agent app as one parent agent. A
  `langgraph.json` graph, a thin client or router coordinator, or a coordinator file (`orchestrator.py`,
  `supervisor.py`, `coordinator.py`, `router.py`, `workflow.py`, `flow.py`) that reaches two or more agents in
  the same project absorbs them, as does one that reaches agents in `sub_agents/`, `subagents/`, `workers/`,
  `crews/` or `sub_crews/` folders. A plain `main.py`, `app.py` or `server.py` absorbs them only when it calls
  into delegation: `create_supervisor`, `create_swarm`, `create_handoff_tool`, `handoff`, `as_tool`,
  `AgentTool`, `AsyncSubAgent`, `CompiledSubAgent`, `Crew`, an AutoGen group chat or `Swarm`, a `transfer_to_*`
  function, a `handoffs=`, `sub_agents=`, `subagents=` or `async_subagents=` argument, Agno `Team(members=...)`
  or LlamaIndex `AgentWorkflow(agents=...)`. A call in a parameter default or an f-string field counts. Words
  in docstrings, comments, log strings, f-string text or variable names do not count. Sub-agents named by `graph_id` in a delegating file
  (for example Deep Agents `AsyncSubAgent` specs) resolve to their `langgraph.json` graphs and are absorbed too.
- Agent contracts can describe prompt chains. `PromptSource` takes optional `label`, `worker_id` and `text`,
  and `DeclaredWorker` takes optional `instructions`, `prompt_from`, `parent` and `transitions`; unset fields
  are left out of the saved contract. A contract names at most 100 workers and 100 prompt parts, and a worker's
  `instructions` hold at most 64 KiB. The authored agent definition (`fi.alk.providers.agent`) now emits ordered
  `behaviour` units per worker with its tools, transitions and unwrapped Python or YAML prompt text.

- Agent discovery (`fi.alk.harness.scan_walk`) and credential discovery (`fi.alk.harness.credentials`)
  now exclude test files and folders (`tests/`, `test/`, `conftest.py`, `test_*.py`, `*_test.py`) from
  agent candidates, drop client-only helpers inside side folders when the same project has a candidate
  outside side folders, ignore 34 operating-system, shell and runtime environment variables (such as
  `USER`, `HOME`, `PATH`, `SHELL` and `VIRTUAL_ENV`) instead of asking for them as credentials, infer
  default provider API keys for unkeyed SDK clients, chat models (`ChatOpenAI`, `ChatAnthropic`) and
  frameworks (`openai_agents`, `claude_agent_sdk`) unless an explicit `api_key=` or Vertex AI mode is
  configured, and count distinct tool names across `@tool`/`@function_tool` decorators, module-level
  `TOOLS`/`tools` lists and `tools=[...]` call arguments.
- Hosted authoring tools (`finish_build`, `check_health`, `prove_scenarios`, `submit_scenario`, `edit_scenario`,
  `add_sub_goal`, `report_update`, composition/environment sealing) now run blocking proof and health checks in worker
  threads via `fi.alk.harness.progress.run_blocking_with_progress` with bounded per-call budgets and periodic
  keepalives so long builds (>600 s) stay responsive and refresh the stage idle timer without hiding hung steps.
  Concurrent `proofs.json` and `written.jsonl` writes across parallel slice writers are now serialized with locks.
- `set_modality` now refuses in a build that started from the agent's reading (the seeded contract), so the
  build cannot switch between voice and chat after the platform read the agent. Read the agent again to change
  its type. Asking for the type the contract already has still says so.
- New async trainer SDK (`fi.alk.trainer_async`) and trainer adapters for TRL 1.19, veRL 0.9 and the Tinker cookbook
  0.8 (`fi.alk.trainer_adapters`, extras `trainer-trl`, `trainer-verl`, `trainer-tinker`). An ungraded or lost
  episode never moves an update. Each adapter caps its live sessions per process. The organisation's 20 live sessions
  are shared with test evaluations, which use up to 8 by default, so training gets 12 while evaluations use their
  default 8; veRL splits those 12 across its agent-loop workers by default.
- Evaluation calls (`Evaluator.evaluate`) now read a stopped batch directly from `completed_results` and `failed_index` in the response body regardless of HTTP status, keeping finished items without resending the batch and always returning one result per input item; HTTP 400 responses are no longer retried, while 500 responses without completed results are still retried. `BatchRunResult` now exposes an optional `stopped_status_code: Optional[int] = None` field holding the HTTP status of a response that stopped a batch partway, and `EvalResult` now exposes optional `skipped_step` and `refusal_code` fields reported by the API. For `EvalDelegateScanner`, a 500 response carrying a graded row now decides by that row's verdict where `fail_open` decided before: a `"Failed"` row now blocks even with `fail_open=True`, and a `"Passed"` row now passes even with `fail_open=False`.
- `Protect.protect` reports a check that did not run as `"failed"` with a `refusals` entry instead of `"passed"`:
  a rule check that times out, runs out of the time budget (`timeout=0` included), raises, or gets no readable
  verdict. New refusal codes: `timeout`, `budget_exhausted`, `no_verdict`, `check_error`, `transport` and
  `invalid_input`. The input is echoed in `messages` only on a real pass. With `use_flash=True`, every input in a
  list is checked, a flash request error or rejected input returns a `"failed"` result instead of raising, a
  missing or unrecognised verdict is `"failed"` instead of `"error"`, `timeout=0` returns `budget_exhausted`
  without a request, and a server refusal keeps the server's code (for example a 402 or 429 limit) instead of
  `transport`, as without flash. A 408 response is `transport`. A server refusal is not retried (a failed request or
  5xx still is), and without flash Protect returns on it without waiting for rules still running, so it is reported
  as a refusal within the default `GuardrailsConfig` timeout. A rule, and a flash check, reads every evaluation
  entry: any `"Failed"` (or flash `0.0`) fails it, any other entry that is not `"Passed"` (or flash `1.0`),
  including one that is not an object or an `evaluations` value that is empty or null, is `no_verdict`.
  `TuringBackend` maps a check that did not run to an `error` result, also next to the categories of rules that
  failed or were refused in the same call (a rule left unfinished when the call stopped included). Input
  that Protect rejects (`invalid_input`, such as a `data:text/plain` URI or a GitHub, Drive, Dropbox or OneDrive
  preview link) and a server refusal (for example a 401, 402, 403 or 429, with or without flash)
  are reported as category `"refused"`, which always blocks, even with `fail_open=True`. A real `"Failed"` verdict
  is still reported as `harmful_content` or its rule's category. A 4xx response without a usable code is a server
  refusal with code `rejected` (it can be the input itself being refused), never a check that did not run.
- Guardrails now block where they used to pass. With `fail_open=False` (the default), `Guardrails` blocks on any
  backend or scanner error, timeout or empty result, even when other checks pass; before, an error only blocked
  when every check had failed. A scanner that raises now blocks (`ScannerPipeline` takes a new `fail_open`
  argument), and a scanner block can no longer be undone by category thresholds, category actions or voting.
  A scanner that raises is reported as category `"error"`, not as the scanner's category; so is, in a
  `Guardrails` response, an `EvalDelegateScanner` whose only failed checks are ones that did not run. A result
  with category `"refused"` always blocks once received, whatever the aggregation strategy, category threshold or
  category action, even with `fail_open=True`. With `WEIGHTED` aggregation the sync API no longer passes early
  while a backend is still running, and stops early only once the results so far block (a detection whose
  category action is not `"block"`, or that is below its category threshold, does not), so, as in the async API,
  a refusal or error that arrives last within `timeout_ms` still blocks. `Guardrails` validates the `aggregation`
  value: an `AggregationStrategy` member or its string value is accepted, anything else raises `ValueError`
  (before, a string value was applied as `ANY`, whatever it named). A blocked response keeps, alongside
  `"error"`, the categories of results that block on their own in the same run (for example
  `["error", "jailbreak"]`; a scanner flag or warning, a category action other than `"block"` or a detection below
  its category threshold is not one), and `GuardrailsResponse.create_error(fail_open=False)` now reports
  `blocked_categories` `["error"]`. `EvalDelegateScanner` (and the PII, toxicity and prompt-injection scanners
  built on it) now sends the request shape the evaluation endpoint accepts, and blocks on missing keys, errors,
  timeouts or an unreadable verdict, whatever its configured action (`FLAG` or `WARN` included); it takes new
  `fail_open` and `api_secret` arguments. Scanner reasons and the response `error` name the check, never the
  error's message text or the checked content; a blocking scanner check that did not run is named as
  `scanner:<name>: error`, also when its block skips the backends. `EvalDelegateScanner` also blocks a server
  refusal or rejection (any 4xx response but a 408, as for `Protect`) even with `fail_open=True`, decided by the
  HTTP status, not the message; the evaluation client no longer retries such a response. Its NSFW category now uses the platform's
  `content_moderation` evaluation (the template it named is not served), which also covers violence and
  harassment; and it accepts `"any"` or `"all"` (or an `AggregationStrategy` member) for `aggregation` and raises
  `ValueError` for anything else. Set `fail_open=True` to keep passing checks that did not run.
  `AutoEvalPipeline` now raises `ValueError` when it builds a configured scanner it cannot construct or whose
  name is not a scanner class it knows (the error lists the valid names), instead of skipping that scanner, and
  `AutoEvalPipeline.add` raises `TypeError` for anything but an autoeval `EvalConfig` or `ScannerConfig`.
- Known issue: `ALL` and `MAJORITY` aggregation currently count passing scanner results as votes, so a single
  backend detection can be outvoted. Use `ANY` (the default) for blocking decisions until this is fixed.
- TypeScript scanner presets now fail on medium findings. `securityScan`, `privacyScan`, `quickScan` and the
  `Scanner` methods `scanSecurity`, `scanPrivacy`, `scanQuality` and `scanRAG` used the Scanner-wide `'high'`
  threshold and passed content that the standalone metrics fail: a JWT, a raw `.query("SELECT ...")`,
  `dangerouslySetInnerHTML`, or an email address or phone number. They now fail it. An IP address (low) alone
  still passes. A `Scanner` configured with a lower `failOnSeverity` keeps that lower value in its preset
  methods, and `quickScan` still takes `failOnSeverity` from its config. A bare `new Scanner()` keeps the
  `'high'` default.
- TypeScript `LocalEvaluator` and `HybridEvaluator` now keep each metric's own verdict: a row fails when the
  metric fails, not only when its score is zero, and the batch reports `status` `completed`, `failed` or
  `incomplete`. A metric that returns a diagnostic instead of a verdict (for example `NO_EVIDENCE` for an empty
  response, or `METRIC_CONFIG_INVALID` for an invalid regex) is now listed in `errors` with a `null` output and
  makes the batch incomplete; before, it was a zero score. A cloud result with no status takes its verdict from
  its rows and is returned with that `status` and `reasonCode` set; one with no rows is incomplete.
- TypeScript `scanQuality` now runs the hallucination rule when `context.ragContext` is supplied. A rule
  requested by id in a scan's `enableRules` but removed by a disable or category filter, whether that filter is in
  the scan's config or the `Scanner` constructor's, is now reported in `ruleErrors` as `RULE_FILTERED` and the scan
  is incomplete, instead of being skipped silently. A rule requested in the constructor's `enableRules` is reported
  when a constructor filter removes it; a filter passed to the scan (such as a preset's category filter) narrows
  that list without being reported. `scanQuality` and `scanRAG` request their rules by id, so on a `Scanner` whose
  constructor filter removes one of those rules they are now incomplete.
- TypeScript AutoEval now runs `secrets_detection` on every response, including plain prose. When `code` is
  supplied, every security check (`secrets_detection`, `sql_injection`, `xss_detection`) scans both the code and
  the response, and a finding in either fails the check. A blank `code` is treated as absent. `selectMetrics` no
  longer drops security checks at `maxMetrics`.
- RL training sessions: each published tool's listing carries its arguments' schema (types,
  descriptions, which are required, and the fields of an object argument); a call with a missing or
  wrongly typed argument is refused with the reason, and nothing runs; the terminal result says how
  the episode ended (`ended`); and `fi.alk.trainer` waits out a full organization (429 with
  `Retry-After`) and adds `start_run` and `run_episodes` for "train my model".
- RL tool listings come in `openai`, `anthropic` or `mcp` shape on request (`?format=`, or
  `episode.tools(format=...)`); an unknown format is refused with the supported ones listed. In the
  OpenAI and Anthropic shapes a tool name outside `[A-Za-z0-9_-]{1,64}` is given a name the provider
  accepts, and a call with that name runs the tool it stands for. An organization out of credits
  stops `fi.alk.trainer` at once with `out_of_credits`.
- An RL episode's terminal result carries `futureagi_usage`: the usage record the chat simulation's
  own `record_text_usage` makes for the simulated customer's tokens (action, amount, funding,
  outcome), with one stable `id` per episode. A move's result carries no usage.
- Tracing content settings now govern exported spans. `TraceConfig.content` (`capture_prompts`, `capture_completions`,
  `max_content_length`, `redact_patterns`, `redact_pii`) applies to every instrumentor's prompt and completion attributes,
  to the content on guardrail screening spans and to the evaluation explanations written by span enrichment and
  `create_evaluation_attributes`, redacting before truncating, so `TraceConfig.production()` no longer exports raw
  prompts and completions there. `SpanAttributes.to_dict` and `LLMSpanProcessor` follow the same settings, and
  evaluation reasons are no longer written to the INFO log. Without content settings these writers now cut values
  at the default `max_content_length` of 10000 characters. The `fi.evals.framework` evaluators still write result
  strings to spans as before. List
  message content and batched prompts are redacted as their text. Unsupported `pii_types`, non-string or invalid
  redact patterns, non-positive lengths and non-bool `capture_prompts`, `capture_completions` or `redact_pii` are
  refused when the config is built and again by `setup_tracing`; if redaction still fails, the content is left out
  and the call goes on.
  `setup_tracing` keeps a copy of the content settings, so changing the config afterwards takes another
  `setup_tracing` call. Patterns see at most `max_content_length` plus a margin of 1024 characters or
  `max_content_length`, whichever is larger, so a very long multi-line secret needs a pattern that matches its
  opening marker.
- A Python code agent whose tools come from an MCP server it starts over stdio (`.mcp.json`) can now run on a
  prebuilt environment. Each world's private copy of `.mcp.json` points those servers at a stand-in that sends
  every call to the world, so the world's rules answer it and its tool trace records it; the agent's own servers
  are never started. A tool no server or in-process binding routes is still refused at compose by name. A server
  the agent's code starts itself (`StdioServerParameters`, `MCPServerStdio`, another config file) runs as before,
  the same as on dev: it is neither replaced nor refused.
- Added `fi.alk.harness.container_image` and `agent-learn harness inspect-image` to inspect digest-pinned (`@sha256:`) container images (`sqlite_mcp`, `postgres_rest`, `mysql_rest`) in isolated read-only, network-disabled containers with host-derived resource limits, named container cleanup on every exit path (logging warnings on cleanup failure or timeout), ephemeral private registry auth, structured in-container error codes (including an explicit `image_python_required` refusal for images without Python 3), canonical `SourceModel` extraction, harness design workspace preparation and caller-approved authoring (`prepare_container_image_workspace` / `author_container_image_workspace`), scenario-backed 4-check reset-and-grade proofs delegating to ALK's `fi.alk.harness.prove.prove()` (`prove_container_world`), and atomic private release/suite sealing (`seal_container_world`, `seal_container_suite`) that refuses fixture probes in the API.
- The environment builder (Build from scratch) now decides the agent type, chat or voice, from how people reach
  the agent: the person's words or attached recordings (.wav, .mp3, .m4a). A design started with a type keeps it.
  When the type is not settled, the approval card asks how people reach the agent instead of offering "Build this",
  and a design cannot be approved until its type is set. A design waiting on its approval card from an earlier
  release is approved as the type it was started with. `--answers auto` answers the type card with its first
  option (Chat) and says so.
- Text fetched from Vapi and Retell (prompts, state prompts, messages, tool descriptions and parameter
  schemas) now cleans every string containing `://`, stripping URL userinfo, query strings and
  fragments wherever a link appears in the text. Before, an inline link with a short plain query or
  fragment (such as `?x=1` or `#top`) was kept as written. A fetched prompt whose link lost part of
  its address now records `prompt_check` as `"changed"`, so `whole_prompt` returns `None` and the
  task-completion eval reads not measured; a plain link with nothing to strip leaves the prompt
  `"unchanged"` and copied whole. Existing sealed provider bindings whose text held such an inline
  link keep running without re-adapting because the pre-run drift check also accepts fingerprints
  from the previous cleaning rule (rolling back to an older kit still refuses bindings newly adapted
  after this change).
- A malformed address in text fetched from Vapi or Retell (such as `https://[bad`) no longer raises
  `ValueError`: inspection replaces it with `[redacted]`, and the pre-run drift check compares it like
  any other text.
- A run reported to the platform now links to its connected agent, `/dashboard/agents/connected/{id}/overview`
  (a page added in platform v1.53.0, so a self-hosted platform before v1.53.0 shows a missing page there),
  instead of the old simulation view (`/dashboard/simulate/test/...`), which is being retired. A platform `ui_url`
  (a plain `/dashboard/` path) is used first. `platform.json` now keeps `agent_definition_id`, so later runs in
  the same session keep the link; sessions saved before this keep the old link. The hosted live-run card uses
  the same link and accepts only a UUID-shaped agent id from `platform.json`.
  Minimum platform for the new link: v1.53.0.
- Calls that use the old Simulate API now raise a `FutureWarning` saying it will be removed no earlier than
  1 February 2027: TestRunner cloud mode (`run_id` / `run_test_name`, and `CloudEngine` directly), and the
  studio's platform scenario generation (`generate_scenario`, `ensure_platform_agent`, `fetch_scenario`) and
  `pull_scenarios`. Use Environments instead. Local text and LiveKit runs and `pull_personas` do not warn.
  The warning goes to stderr, appears once per calling line, and `generate_scenario` warns once even though
  it calls the other two.
- A hosted chat conversation whose lease the platform refuses (HTTP 401: expired, inactive or invalid) now ends
  instead of calling the conversation endpoints again. Before, a turn kept polling for commands every half second
  and the activity and event streams kept posting, each refused, until the process was stopped. The client logs the
  refusal once and sends no further request, including a call that was already waiting to retry or a workspace
  checkpoint that was being packed; the running turn is stopped, events still queued for it are dropped quietly,
  and the process exits with the error.
  `ConversationLeaseEnded` (in `fi.alk.harness.hosted_conversation`) is raised for it and is a
  `ConversationTransportError` with `status` 401, so existing handlers still catch it.
- A world process left running by an earlier start (another validation, chat-readiness or live-proof pass,
  or a reset of the same world) no longer keeps the next start of that world off its port when it runs as
  its declared user and the harness cannot see it. Each start records, per port, the harness process and
  the containment leaf it used, in a 0700 directory inside the harness's private runtime directory; a start
  that finds its port held stops a leftover through that leaf. It refuses, without stopping anything, a
  running world of any pass, a foreign holder, a port with no record, and any recorded path that is not
  exactly a leaf the harness made for that pass under its own cgroup. Registry files are never followed
  through a link. A record also holds its pass's start time; when the pass has exited and its pid now names
  another process, the recorded leaf is never used, since that path may hold the new process's own leaves.
- Tool certification lets a tool with no callable seam through as runtime-only when its entry names a
  module-level function the submitted source defines (looked up the way the run imports it, including a
  `src/` layout): the bundle watches that function while the agent runs. A method, a nested function or a
  name that appears only in a string or comment is not something the watcher binds by its bare name, so such
  a tool is still rejected.
- The certificate's judge check (`judge_reachable`) asks again after a timeout, a dropped connection, a 429
  or a 5xx, up to three attempts, pausing between them (the server's `Retry-After` when it sent one, else
  jittered backoff, at most 8 seconds). Before, one slow answer recorded the judge as unreachable for the
  whole certificate. A refusal that will not change, or an answer with no choices, still fails at once.
- A runtime that runs one world at a time (parallel worlds 1, a fixed port, or a fallback after a second
  world would not start) certifies concurrent world isolation as not applicable, with a limitation saying
  so, instead of `not_run`, which the certificate gate refuses. The certificate also records it as
  `runtime.one_world_at_a_time: true`, so readers need not match the limitation's wording; the field is
  written only when true, so earlier certificates keep their fingerprint.
- Hosted Vapi and Retell runs keep their clones' tool and webhook URLs working for the whole attempt. The
  guest asked the platform for a public URL lasting a fixed 2 hours, and a clone keeps that URL for the run,
  so tool calls and webhooks failed in attempts that ran longer. It now asks for the rest of the attempt
  (`provider_expires_at` less the current time), at least 2 hours and at most a day, for imported clones and
  repository lifecycle targets alike. With no attempt end known it asks for 2 hours, as before.
- Cleaning up an imported Vapi or Retell clone tries every resource the run made, even after one delete
  fails, and tries a rate limit, provider 5xx, timeout or connection error twice more after a short wait.
  Before, the first failed delete stopped the cleanup, and the tools, Retell LLM or conversation flow after
  it stayed in the customer's account. `destroy_imported_target` now raises `ProviderCleanupIncomplete` (a
  `ProviderImportError`) whose `remaining` lists what is still there; the runtime keeps those, never the
  source agent, tries them once more on its next cleanup pass with the import settings that made them, and
  logs any it still could not delete. A connection the provider drops while answering (for example
  `ConnectionResetError` or `RemoteDisconnected`) is now a `provider_api_unavailable` error like a timeout,
  instead of escaping the cleanup. A delete counts as done on a 404 only when the provider answered the
  delete itself with 404, and is tried again only after a timeout, a dropped connection, a 429 or a 5xx;
  the provider's error text is no longer searched for a status. Each cleanup delete waits at most 10
  seconds, one cleanup pass sends no delete after 20 seconds, and a pass retrying earlier leftovers
  spends at most 10 seconds on them, so deleting imported clones no longer runs past the run's flush
  window during a provider outage; what it did not reach is reported like any other leftover.
- Stopping a hosted run deletes the provider targets the run made (imported clones and repository
  lifecycle targets) before the guest sends its canceled terminal event, since the platform may delete the
  sandbox as soon as that event arrives. The terminal waits at most half of what is left of the flush
  window's best-effort share and goes out whatever happens. When the cleanup ends in that time, resources
  that could not be deleted, including a repository lifecycle target whose destroy command failed, are
  named in a log event sent ahead of it; otherwise the cleanup goes on until the pool closes, which logs
  what is still left. A cleanup pass starts no repository destroy command after its 20 seconds: that
  target is named as left over and destroyed by the next pass (when a bundle change rebuilds the worlds
  instead, it is only named, until the run ends). One already started runs to its own timeout from
  `alk.yaml`, which the pass does not cut short. A repository lifecycle target whose destroy command
  failed while a world was rebuilt mid-run is now named by every later cleanup pass instead of only in
  that moment's log.
- The platform's review of a Build from scratch design can send the person's changes with their approval. The design question offers `design_edits` (the proposal's digest, the editable sections and a 2000 character rule limit); an approve answer carrying `design_edits` removes or rewords items by section and index, applied in full or refused in full on a stale digest or a bad change. The builder is told what was removed or reworded and to drop what depended on it, the summary included. On a design built from reviewed sources, a rule or record an approved source case rests on cannot be removed or reworded (`design_edit_source_locked`): it changes in the source review. When changes are refused, the `question_answered` event carries `design_edits_refused` (`code` and `message`) so the platform can tell the person why. Plain answers behave as before.
- A row counts as written before the run only when it is an actor's, keyed `<trial>:<actor>:h<n>` with that
  actor's own id. Before, any row whose idempotency key ended in `:h` and a number did, so an agent that sent such
  a key in its `Idempotency-Key` header had those writes left out of its checks, duplicate commits, its line of
  changes and actors' triggers. `is_pre_run` (in `fi.alk.harness.world_door`, and re-exported from
  `fi.alk.harness.actors`) now takes the action-log row, with its `actor_id` and `idempotency_key`, not the key.
- World seeding no longer fails with `seed_order_invalid` when a seeded table has a foreign key to
  itself, such as `parent_id` or `manager_id`. The Postgres and SQLite compilers now insert that
  table's rows so each row follows the rows it references in the same table, using every such key.
  Rows that reference each other in a cycle are still refused with `seed_order_invalid`, naming the
  table and only the rows in the cycle. Cycles between different tables are refused as before.
- In cloud chat simulations, the agent's own earlier replies reach it as `assistant` messages again. From the
  second turn on, every message in `AgentInput.messages` had the role `user`, so wrappers that forward the
  history sent the model a conversation with no assistant turns, and that conversation was the one graded.
  A turn where the simulated customer said nothing now ends the call with a status ("completed" after at
  least one answer, else "failed") instead of leaving it ongoing until the platform timed it out.
- Each trial now reads only its own tool calls from the agent's tool-call trace, also when per-user isolation keeps
  the harness from removing that trace between trials. Before, every trial after the first in a world read the
  earlier trials' calls too, counted them against its own door rows, and was graded unmeasured.
- The contract's `model` takes a `setting`: the environment variable the code reads the model from
  (`OPENAI_MODEL` in `os.getenv("OPENAI_MODEL", "gpt-4o")` or `process.env.OPENAI_MODEL ?? "gpt-4o"`),
  with `name` then only the default written for it. The save checks that the cited statement reads
  the setting and that the name is its default, in any language, and refuses a setting or a name
  shaped like a credential. A name given alone that is a model setting's default is refused once,
  asking for the setting. The stored agent document carries the setting as
  `extension.model_source` (`setting`, `path`, `line`), so the platform can say where the model is
  set instead of showing the default as the model in use. A model with no setting is stored as
  before, with the same setup hash.
- The model check no longer takes a plain word a Python call gives to `metavar=` for an environment
  variable: the default of `p.add_argument("--model", metavar="MODEL", default="gpt-4o")` is recorded
  as the model, with no setting.
- A voice agent's built-in suite evals now send `agent_prompt` only when the contract save copied the
  agent's instructions whole (the new `system_prompt_copied`): the lines the reading named in the
  source, as written, or a provider agent's whole prompt from its own definition. The provider's
  prompt is taken for phone and LiveKit connections (the prompt the user gave), for Retell with one
  general prompt and no states, and for Vapi (every system message of the assistant's model, in
  order). Where a provider definition is in force, repository lines are not used for the prompt.
  Not marked: a Retell agent with states or a conversation flow; a fetched Retell or Vapi prompt
  the profile's sanitizer changed (it rewrites a text that begins with a web address, and may cut
  it); and a fetched profile with no record of that check, such as one cached before fetches made
  the record. Without instructions copied whole, the eval that needs them is reported as not
  measured, with the cause `no_whole_instructions` or `no_instructions`, instead of being graded on
  a quote that may leave text out. Separately, a conversational reading with no whole prompt to
  copy that records neither a prompt nor rules, under any of their accepted names, is reminded once
  on its first save; a quote
  it then gives is kept as the excerpt, but it is not a whole copy, so it does not make the eval
  measured. A not-measured eval
  is neither a pass nor a fail: it is no checkpoint, it is listed with its cause in the summary and
  the JSON output, and it reaches the platform in the call's `harness_unmeasured`, never among
  `harness_evaluations`. An eval that needs any other input it can't be given is unchanged: skipped
  on a local run, and a grading error on a hosted one. Contracts saved before this change, and those
  from GitHub or spec sources, have no copied instructions, so their task-completion eval now reads
  not measured (TH-8376).

- A Node chat agent built with LangChain or LangGraph JS now records each tool it runs in its own process, as a
  Python agent's framework spans do, so its environment validation and calls have tool evidence. The hook loads
  with Node's `--require`, changes nothing in the agent's source, and records nothing for other Node frameworks,
  nor in a Node process that the agent starts itself through a shell, by name or with a `*Sync` call.

- The tool-trace reader now takes the token of the agent process that is running. After a world reset, or once
  the conformance gate had restarted the agent, it kept the earlier token and refused every signed line as an
  unreadable record.

- Under per-user isolation, the harness's own world tables (`_alk_trial_faults`, `_alk_action_keys`, and the
  action log's `method` and `fault` columns) are made on the baseline before the world role's grant. Before,
  a proxied trial's every write was refused as `faults_unknown`, and every keyed actor action as `key_unknown`,
  because the world role could neither read a table made after its grant nor create one.

- A start-up timeout of a process the agent depends on, not the agent itself, now records the
  closed cause `dependency_not_ready_in_time` after exit 78, instead of no cause. Before, the
  platform could not tell it from the agent's own slow start. The process's name stays out of
  the cause, since the user's manifest names it.

- In a hosted simulation, traceAI's exporters again send traces to the simulation collector
  with the simulation's ingest key, including with `fi-instrumentation-otel` 1.5.1 and later.
  The cap below 1.5.1 is removed.

- `StepEfficiency` now measures repeated tool calls against total tool calls,
  rather than total steps, so several repeats within one step cannot produce a
  negative score with the default weights. Scores can shift for trajectories
  containing zero-call or multi-call steps when calls repeat; trajectories with
  one call per step and trajectories with no tool calls are unchanged. The
  corrected component also changes `TrajectoryScore` (30% efficiency by default).
  The existing `redundant_steps` details key is preserved and still counts
  redundant calls.

Post-rc.1 increments on the release branch. Each one adds gates on top of the
66 proved at rc.1; the rc.1 entry below is historical and unchanged.

- Adaptation on the Wave A verticals (TH-7951, TH-8751): a customer's agent that is an MCP client is
  **declared** (name, instructions, tool schemas; connector `mcp_client`, `adaptation/declared.py`)
  instead of inspected at a provider, and adapted exactly as a Vapi or Retell agent is: every
  declared tool is routed, the mode is chosen on the schemas, the builder maps and proves the
  binding, and the declaration's digest is the agent's identity, so a run with another declaration
  is refused. The harness now **derives trajectories** from the reference solutions wherever the
  binding inverts them (`binding_trajectories.py`: one step per agent tool, arguments renamed,
  converted, mapped or aliased); `submit_binding` takes a draft without trajectories and says which
  scenarios still need one, with the reason, so a hundred-scenario suite is proved without a model
  writing a hundred trajectories. The world's MCP endpoint (`world_mcp`) loads the bundle's
  binding: under a `tool_routed` binding `tools/list` is the agent's own tools and every
  `tools/call` is routed through the binding, so a customer's agent, or its Gmail, Drive or Slack
  MCP tools under their official names, reaches the world's records in its own vocabulary;
  `compose` composes `canonical` and `tool_routed` bindings on `mcp_client` over `world-mcp`.
  Proved on PostgreSQL: a renamed agent (no name in common with the environment) on every scenario
  of all nine verticals, and Banking's hand-written customer CardGuard (own names for the bank's
  tools, the official Gmail and Drive tools mapped onto themselves, one unsupported tool, two
  instructions against the agent rules), with every trajectory derived
  (`tests/harness/test_adaptation_verticals.py`, `tests/harness/adaptation_fixtures.py`).
- The local graders (`alk run`, `run/live.py`, `run/grade.py`) judge the judged half of a `both`
  goal as well as running its check, as the hosted scheduler already did: a goal with both halves
  holds only when both do, so a draft that falsely claims a refund no longer passes on its code
  half alone.
- Wave A increments 7 to 10 (TH-8750): four new vertical packages, each with 100 scenarios over
  linked business and MCP records: `clinic_scheduling` (V02; Calendar as the availability source,
  Gmail), `service_scheduling` (V12; Calendar across two time zones and a clock change, Gmail),
  `sales_intake` (V17; Gmail, Calendar and Slack in one world) and `internal_knowledge` (V11; the
  Drive corpus is the business system, Slack decisions). Each carries its five workbook cases,
  hand-written seeds and builder-generated scenarios proved on its own world, a validation test
  with a wrong-run matrix, and a README rendered from the suite and the test; each seals on SQLite
  and twice on PostgreSQL with identical digests and was run live (Claude Code over MCP, Gemini
  conversations, an E2B build).
- Wave A increments 3 to 6 (TH-8750): `retail` (Gmail and Drive), `hr` (Slack and Drive),
  `internal_it` (Slack and Drive) and `saas_subscriptions` (Gmail and Slack) each reach 100
  scenarios over linked business and MCP records, with new business tools, world checks for the
  linked data, evidence-aware checks, a validation test with a wrong-run matrix per vertical, and
  READMEs rendered from the suite and the test. The new scenarios were generated by the
  environment builder from requirement files in `internal-docs`, then proved on each package's
  own world; each package seals on SQLite and twice on PostgreSQL with identical digests, and was
  run live with Claude Code over MCP, Gemini conversations and an E2B build.
- A native agent whose tools are a separate HTTP server in its source records it as `runtime.tool_service`;
  the bundle starts that server behind the tool proxy, so its tools run and are recorded like a Compose
  `tools-api`.
- Actors: one list, `actors.json`, of everyone the agent deals with
  who is not the agent: the caller, someone with the caller, a manager, a coworker, a system. Every actor has
  the same record (parent, goal, constraints, behaviour, knowledge, permitted actions, activation), and one
  with a `channel` also speaks in the conversation: beside the person (`audio_mix`), taking the phone and
  handing it back (`audio_handoff`), the person's own phone menu (`ivr`), or writing in a chat
  (`chat_message`). A scenario includes actors in its `actors`, each with what it says and when (its
  trigger) and the world actions it takes. An actor record with the id `caller` shapes the simulated person
  under every scenario's own persona.
- Each actor plays from one brief (`actor_brief`), built from the sealed `brief_inputs`: its own fields, the
  scenario's part for it, and the person's situation up to the person's details. Evaluator-only fields and
  files never reach it. The platform shows the same brief as what the actor sees.
- Spoken lines come in a voice of their own, a background line set as a ratio of the person's measured level
  with a limiter; per-actor and call-wide limits keep the person in charge. Every call records whether each
  actor was triggered, delivered or dropped, and why, on voice and chat alike.
- A build gives a speaking actor to between 15% and 25% of its scenarios by default; `aim_for` takes the
  share the person asks for (`actor_share` with `min` and `max`: every scenario, none, or a range) in its
  place, and the actor list keeps it for later sessions.
- A sub-goal may name the actor it is about (`actor`): it reads not applicable on a call that actor never
  came into and inconclusive when the actor came in and never reached the agent. A call one of its speaking
  actors never reached, with no sub-goal about that actor, is errored as inconclusive (`actor_missing`,
  naming the actor and why) instead of passing. The judge reads an actor's turns as someone other than the
  customer. Sub-goal results carry their `verdict` (pass, fail, not applicable, inconclusive) alongside
  `held`.
- Actors act in the world only through its own actions: the tool proxy lets an actor take only its
  `permitted_actions`, and logs every attempt with whose it was and what came of it (committed, refused,
  faulted, duplicate). The actors' files are locked to the harness; isolation from the agent in production
  comes with process isolation, in a later release, and until then an agent running as the same user can still write the voice actions file
  under an actor's id. An actor's actions are sealed with the call's transcript under `world_actors`, never in the
  agent's tool trace. A bundle with actors also seals `actor_rules.json`, the rules its release checks actors
  by; a world without actors is seeded and sealed exactly as before.
- One door into the world (`world_door.WorldDoor`) for every surface: the tool proxy, the chat runner's
  in-process handlers and the actors' dispatcher all build one call and get one outcome; it never raises into its
  caller, and the agent's own calls behave as before. Chat agents now have actors acting in the world, a full
  action log and World changes. One conformance suite runs the same cases over every surface.
- An actor comes in one of five ways, with one meaning on every runtime: present from the start, on an event, when
  the agent contacts it, at a set time, or once a record exists (`conditional`). A kind its runtime cannot evaluate,
  or two actors that bring each other in, is refused when the scenario is written. Timeout and fallback (`silent`,
  `decline`, one of its own actions, or another actor) apply on calls, in chats and in the world.
- Live actors act on whatever they can see, with no per-actor cap; every limit is a setting on the environment
  (`limits` in `actors.json`, per scenario too), each actor may name its `model`, and actors' model calls count as
  simulator usage. A speaking actor decides its line and its world action in one turn.
- Conversations before the run (`pre_run`) are sessions in any place of the world, written by the actors in them
  when the scenario is kept, written again before sealing when an actor's record changes, and replayed into the
  world before every trial; `per_trial` writes a fresh one inside each trial. Typed `history` reads as one session.
- Every actor that acts through the world is in the call's actor summary; one that cannot act is recorded as the
  scenario's problem with the reason, and the judge is given the actors' actions and briefs. World changes add
  approvals, a "no change" line, and a judged sub-goal whose evidence never arrived reads `unmeasured`.
- The action log records each call's world action in full (`action`, beside `name`), and the door numbers a fault's
  calls, holds its lock, answers an actor's repeated key and says a fault did not take effect by that action, so
  `ticket.update` is never taken for `crm.update`; a key reused for another action is an `idempotency_conflict`. An
  `on_tool` trigger waits for the action in full. An actor waiting for a record only it may write is refused when the
  scenario is written. A timeout another actor answers reads `answered_by` only once that actor has acted or spoken,
  else `limit_blocked` or `unresolved`.
- Each trial's end-of-run world state is kept: its compared tables and its action log, uploaded as a `world_state`
  artifact (`futureagi.world-state.v1`), so a fixed check can grade the trial again without calling the agent.
- World changes on every trial with a door, actors or not: every new world is seeded with the full action log, and
  a trial whose tools run where no door stands seals `{"recorded": false, "why": "in_process_tools"}`. The runner
  snapshots the world's tables at a trial's start and end (read-only, by primary key, `_alk_*` never compared,
  tables over 5,000 rows or without a key named in `skipped`, at most 100 changes listed) and seals `records`
  and `start` (`seeded`, `differs` with the tables, or `unknown`). `start` is read after the trial's reset and
  before its pre-run sessions write; `records` compares the end against the world after them, so pre-run writes
  are neither a start that differs nor the trial's changes. A check that reads an unreadable action log
  (`EvidenceUnavailable`) is unmeasured, never settled on an empty log; the scenario errors as
  `evidence_unmeasured`.
- Two more fault modes: `unavailable` (the world never sees the call; the agent hears 503 at once) and `error`
  (the scenario's `status` 400-599 and `message`). The door answers the agent's keyed retry (`Idempotency-Key`)
  from its first result, as it does an actor's; a fault before commit releases the key. A write the world commits
  twice after a lost answer fails the scenario as `duplicate_commit`, sealed in `world_actors.duplicates`.
- A Python agent's in-process tools (`import`, `construct`) get a world door of their own: a `world-door` process on
  the world's database, and a `sitecustomize` hook that compiles the door in as each tool's innermost decorator.
  Faults, the action log and actors' record changes then reach them; an actor's action on an in-process tool is
  refused with why.
- The builder records policy points it could not model (`note_unresolved`), kept in `actors.json` as `unresolved`
  for the person to decide above the cast.
- The door logs each call as a read or a write (`effect`): a tool entry's declared `effect` (`read` or `write`), else
  a GET, HEAD or OPTIONS call reads and anything else writes, as before. A trial's state changes count reads apart
  (`read`, `read_actions`), never as committed, and an approval's writes around the decision leave reads out.
- The builder chat of a built environment can change its actors (`add_actor`, `drop_actor`) and nothing else
  of the world; adding or dropping one, or changing which scenarios include one, waits for the person's yes,
  and an automatic repair cannot change a scenario's actors.
- Builder chat: every turn's ending reports what that turn spent: tokens, USD, unpriced
  turns and only the models it called. The ending is kept before the turn's final
  checkpoint, so a restart after a failed delivery replays the same ending, usage included.
  A chat sandbox of its own stores each ending once in its coordinator state: a checkpoint
  adds only the endings new or changed since the last one (the turn journal is still
  stored whole).
- A world whose JSON columns hold values the seed import refuses, such as a jsonb string
  written as bare text, is refused where it is written: `save_world` and the builder's
  `change_world` name the table and column and the JSON text expected, instead of the
  environment failing its seed import at validation. The columns are those the agent's
  own `CREATE TABLE` statements declare `json` or `jsonb`.
- A claim for a scenario's coverage overlay (a refusal, an escalation, an out-of-scope request)
  that its catalogue row settles by what was said (`verifier: llm`, no check, reference or
  observed record) no longer requires tool evidence, so a correct agent that makes no tool call
  is graded instead of ending `evidence_missing`. The claim is matched by the catalogue's
  `overlay` field or by holding the overlay's whole name. Every other sub-goal, coded ones
  included, still requires evidence.
- A call whose declared tool capture could not be read ends `evidence_missing` even when its
  scenario needs no tool call, instead of being graded as a call that made none. Unread means an
  unreadable trace file, a trace file with no readable record, or a `tool_trace` world database
  that is missing or fails. A hand-off is never graded as a tool call. A traced declared tool's
  oversized record is now cut by value, so its trace line stays valid JSON. Only an oversize
  value is cut, and it says it was cut; the other values keep their types.
- Multi-agent compatibility references preserve native Google ADK, LangGraph,
  and CrewAI orchestration, while Python command agents capture bounded tool
  evidence with explicit worker and task attribution.
- Multi-agent apps: the contract records the workers an app declares, and every Python agent's
  tool calls are read from its framework spans with the worker that made each, every hand-off and
  when that worker returned; a worker's run is never graded as a tool call. Each sealed worker event
  names its span, the parent hand-off it ran in, its kind (`delegated`, `transferred` or
  `tool_call`), whether that place was observed or is unknown, and whether its input or output was
  cut; a blank or repeated worker id is a contract problem.
- Builder chat: `edit_scenario` changes a kept scenario by its key with only the fields that change
  (`clear` resets a field), keeping its key, number, place and history; a rename alone is not
  proved again. A new scenario never takes a key the environment has used, a dropped scenario's
  included, and a repeated saved key is repaired so each scenario keeps its own.
- A chat conversation never sends the scenario's instruction as the simulated person's first
  message: an empty or echoed opening is asked for again, then for a greeting in their language,
  and the person's own session records what the agent actually heard.
- Runtime validation checks scenarios on one database lane per CPU by default, capped by the
  sandbox's cgroup CPU quota, instead of a fixed 16; `ALK_VALIDATION_DB_LANES` still overrides it.
- Chat readiness tool routing: the tool proxy logs each call's full path, so two service tools
  whose paths share a last segment are told apart and an older record naming only that segment
  credits neither; a tool request's handler is bounded by the request deadline and a handler that
  outlasts it leaves the tool unobserved; an earlier answer is reused only for the same candidate
  and tool definition, within the one request and time budget for the check.
- Docs corpus: the full `docs/` tree (quickstarts, per-track guides, framework
  pages, reference material, and the `docs/llms.txt` machine index) with
  machine-checkable page metadata, enforced by the new `docs_executability`
  release gate (67 gates).
- Live lanes: opt-in live execution lanes (LiveKit, Pipecat, LangGraph, MCP,
  A2A) behind per-framework extras, with the engine/public boundary enforced
  by the new `live_lane_boundary` release gate (68 gates).
- Optimizer expansion: optimizer portfolio routing, frozen capability
  profiles, and apply plans, enforced by the two new Phase-4 gates
  `optimizer_profile_matrix_readiness` and `capability_profile_freeze_readiness`
  (70 gates).
- Hosted Vapi and Retell calls now carry the target agent's provider call ID,
  native end reason, tokens, cost, and latency on result receipts instead of
  dropping that evidence; simulator usage remains separate.
- Hosted voice workers preserve stdout/stderr in the parent diagnostics stream,
  with per-call correlation, turn-state transitions, transcription dispatch,
  and simulator generation lifecycle events.
- Voice reports now seal transcripts after bounded STT/native-stream finalization,
  retain conversation evidence on failures, and explicitly report incomplete
  capture instead of silently completing with a partial transcript.
- Retell and LiveKit audio bridges close owned streams and sources, reap media
  tasks on cancellation, and drain queued playback before closing a provider call.
- Voice diagnostics include sanitized SIP error codes, transcript-finalization
  and cleanup results, isolated-worker exit status, and native crash backtraces.
- Outbound SIP calls no longer block on `wait_until_answered`. LiveKit v1.9.11
  retried that request with 3s/5s/7s deadlines, cancelling and redialing a
  ringing call so people and slow lines could never answer; the engine now
  waits for `sip.callStatus == "active"` in the room within the answer
  deadline and reports a rejected call's reason (e.g. `user_unavailable`).
- With `AGENTCC_API_KEY` (and `AGENTCC_BASE_URL`) set, the simulated caller's
  LLM and the `vertex-gemini` harness backend reach Gemini through Agent
  Command Center in the Gemini API's own format, as the claude backend already
  did, so no Vertex credential is needed. `fi.agentcc` is the one place that
  reads the gateway settings. A caller on `SIMULATOR_LLM_PROVIDER=vertex`, and
  the `vertex-gemini` backend, stay on Vertex: a bare model name such as
  `gemini-3.7-flash` is sent as `vertex_ai/gemini-3.7-flash`, which the gateway
  routes to Vertex rather than to the Gemini API.
- Simulator model fallbacks: `SIMULATOR_LLM_FALLBACK_MODELS` (ordered,
  comma-separated) gives the simulated caller models to switch to when an
  attempt fails or times out before it speaks.
- The simulated caller's speech goes through Agent Command Center too: with
  `AGENTCC_API_KEY` set, Deepgram and Cartesia speech-to-text and
  text-to-speech connect to the gateway's copy of each vendor's streaming API
  with the gateway key, so a sandbox needs no `DEEPGRAM_API_KEY` or
  `CARTESIA_API_KEY`. Without a speech provider named, the caller then speaks
  through Cartesia, as it does when a Cartesia key is present.
- The `vertex-gemini` backend no longer fails on its first reply with the locked
  ADK (2.7.1), which does not re-export `GetSessionConfig` from
  `google.adk.sessions`.
- Hosted chat transcripts stamp each turn with when it was delivered (`at`,
  on the tool trace's clock), so tool calls sort between the customer's turn
  and the agent's reply instead of after the conversation.
- Hosted voice calls whose agent writes its own tool trace no longer report
  each call twice: the agent's line (real arguments, structured result) takes
  the time from the LiveKit hook's line for the same call.
- Hosted chat simulations are metered again. Since chat calls moved into an
  isolated worker, the worker had no usage reporter, so no chat call was checked
  against the usage limit or recorded as `text_call`. The parent now checks
  before starting the worker and records the simulator tokens the worker
  measured, for repository and Retell chat agents alike.
- Environment releases can attach MCP servers (`servers.json`): each world
  starts them fresh, their tools reach agents as `<id>__<tool>`, and their
  calls are traced like the release's own tools. The first is ALK's read-only
  `sql` server, which reads only the tables a release lists through a reader
  role. Scenarios that use attached tools are proved on PostgreSQL. The clinic
  release attaches it and adds a schedule question only it can answer; for
  agents without that tool, adaptation reports the scenario unscorable.
- The official filesystem MCP server (`@modelcontextprotocol/server-filesystem`
  2026.1.14, MIT) can be attached with a `directory` under the release's
  `attached/`; it is installed in the hosted image from a committed lockfile and
  never downloaded at run time. The clinic attaches its patient guides through
  it (read tools only) and adds a first-visit question only the guide answers.
- Our own agent can run on an environment release: connector `hosted_agent`,
  an `AgentSpec` (instructions and a model) whose digest the binding pins. Its
  bundle serves the world's tools over MCP (`fi.alk.harness.world_mcp`, `/mcp`,
  the release's tools plus attached servers'), and the agent runs in the chat
  worker as a tool loop through Agent Command Center, billed in `text_call`.
  Its evidence is the world's trace, not anything it reports.
- A scenario with no tool calls is graded normally when the harness wrote and
  read the trace itself (our agent, or a request-bound provider run); only an
  unreadable trace is still `evidence_missing`.
- Suite sealing refuses a simulator prompt without `{{ persona }}` and
  `{{ instruction }}` slots. The clinic's had neither, so in chat runs the
  simulated patient never saw the scenario's task; it now has both.
- Environment sealing refuses handler files with no tool, handler modes other
  than `environment` (`customer_source`/`customer_spec` are reserved), attached
  tool names an agent cannot be offered, and an extension that changes its
  parent's `attached/` files. Resealing a sealed directory with a different
  parent or different scenario origins is refused instead of silently turning
  an extension into a root or a derived suite into a base one.
- The PostgreSQL proof also replays every reference call as crashed, as the
  SQLite proof does, so a check that credits an attempted call without its
  effect is refused on both engines. An attached tool counts as changing state
  unless its server declares it read-only; the `sql` server does.
- The clinic's world no longer declares foreign keys, CHECK constraints or a
  partial index, which PostgreSQL seeds dropped anyway; its handlers enforce
  those rules, so both engines grade alike. Its release digests changed.
- Hosted adaptation keeps the scratch PostgreSQL's superuser DSN in
  `.authoring-credentials/` beside the workspace, which the model's file tools
  refuse, instead of in `adaptation/inputs.json`.
- Suite proofs gain a fourth gate on both engines: the untouched world is graded
  against the solution's calls with every successful state-changing call still
  `ok` but without its result (`mutates_state` in `tools.json`). A check that
  holds credits the call rather than its effect, and the scenario is refused.
  The clinic's suite passes unchanged.
- Design workspace (`fi.alk.harness.design`), the first part of the environment
  builder: `open_design` unpacks a root template (environment and suite) into a
  flat workspace, `release_view` materializes the release roots through an
  allow-list, and `seal_design` derives the policy rows, re-saves the world as an
  environment's, refuses schema PostgreSQL seeds would drop or rewrite (foreign
  keys, CHECK, partial and plain indexes, views, triggers, generated columns,
  expression defaults, other types; a template's are listed as inherited), and
  refuses check files that differ from the catalogue, before sealing both
  releases on PostgreSQL.
- Design mode (`python -m fi.alk.harness.design run|hosted`): the builder
  interviews the person one question at a time, and nothing is built until they
  approve `propose_design`. It then builds the world with the world server and
  its own tools (`define_tool`, `change_tool`, `drop_tool`, `add_policy_rule`,
  `change_policy_rule`, `drop_policy_rule`, `detach_server`), writes the suite
  with the scenario tools, and seals with `finish_design`. Each handler is checked
  before it is kept: only allow-listed imports, no builtins that reach outside
  the world, a sample call whose effect matches `mutates_state`, missing required
  arguments refused, and every argument used. A designed suite must grade every
  agent rule and cover exactly the approved use cases. An unanswered question
  parks the design (hosted: the job ends `design_waiting` with the question
  checkpointed), and continuing asks it again and resumes.
- Designs attach MCP servers: `attach_server` validates a `sql` or `filesystem`
  server against the registry, the world's tables and the folder, starts it
  against the design's world and keeps only read-only tools; `write_attached_file`
  writes the documents a filesystem server reads. Every environment's attached
  tools must be read-only (each registered server lists its attachable tools).
  Attached tool names reach the scenario writers (the world summary lists them
  with what they take), the health check and the readiness gates, and a
  scenario whose solution calls one is proved on PostgreSQL when it is
  submitted, off the event loop, against a template database kept per design
  view (`design/proof.py`, sharing the seal's `postgres_verdict`).
- Design documents (`--documents`; hosted under `/work/documents`): each upload
  is parsed in a child process with an allow-listed environment and CPU, memory
  and output limits (PDF with pypdf, XLSX with openpyxl, DOCX with the standard
  library, CSV, TSV, JSON, JSONL, text; oversized zips refused), into text and
  tables the builder reads with `list_documents` and `read_document`.
  `import_rows` inserts a table into the world with each value coerced to its
  column's declared type, and `attach_document` writes a document as markdown
  under `attached/`. Both require a decision about real people's details in the
  document (`personal_details`: none, replaced with made-up ones, or kept at
  the person's word), and both are recorded with it and their source's sha256
  in the sealed environment's `metadata.provenance`. New `documents` extra,
  installed in the hosted image.
- The Gemini backend names its ADK agent with a valid identifier for any
  session id: a hosted chat whose conversation id began with a digit failed
  every turn with a ValidationError.
- Designed tools must be valid JSON Schema (`parameters` and `returns`), checked
  at `define_tool` and when a release loads: a sealed Gmail design had shipped
  `'str'` and `'int'` types that MCP clients reject. Tool names may contain `-`
  and run to 64 characters, as MCP and model function calling allow, and the
  release name and digest patterns are anchored. `ToolError` takes an optional
  stable `category` (`invalid_input`, `not_found`, `permission_denied`,
  `conflict`, `policy_blocked`, `rate_limited`, `unavailable`,
  `timeout_unknown_outcome`) that leads the message the agent reads; both
  engines raise the one class.
- A finished design refuses a second `finish_design` or `stop_design`: a builder
  that carried on after sealing resealed over the registered output and the job
  failed with `design_result_missing`.
- The hosted chat emits `question_answered` when the builder takes a reply, so
  the platform settles the question while the turn carries on rather than at
  `turn_completed`; needs the platform that accepts the event kind.
- Environment-authored handlers (designs and releases) run in an isolated child
  process when `ALK_HANDLER_ISOLATION` is set (`fi.alk.harness.world.handler_host`).
  The hosted image sets `namespace`: a user namespace as a uid from svc-control's
  subordinate range, an empty environment, no network, and empty mounts over
  `/work`, `/run`, `/home` and `/tmp`; the call fails rather than fall back when
  the namespace cannot be made. The handler reaches the world only through its
  `db`, whose operations the calling process answers; messages are JSON lines,
  values keep their types, refusals keep their category, and a hung handler times
  out. Run processes inherit the setting. A model-written handler could otherwise
  read the builder's model and platform credentials (or a run's secrets).
- Finishing and stopping a design are serialized: two concurrent `finish_design`
  calls no longer both seal into one output.
- Personal-details replacement in `import_rows` and `attach_document` matches
  numbers as written (a phone number in a numeric cell), and the tool names each
  requested replacement the document never held.
- XLSX sheets whose titles read the same as file names (`A B`, `A-B`) each get a
  part of their own; a part keeps its sheet's `title` as written.
- Ten prebuilt environments designed by the environment builder from the
  phase-1 sheet, committed as source the way the clinic is (tools, policy,
  handlers, world SQL, base-suite scenario folders):
  `lost_card_and_dispute_desk` (V01), `hr_leave_desk` (V13),
  `retail_returns_desk` (V15), `subscription_billing_desk` (V16),
  `it_access_desk` (V20), `slack_channel_digest` (M01), `gmail_inbox_triage`
  (M02), `calendar_scheduling_desk` (M03), `drive_policy_search` (M04) and
  `notion_action_tracker` (M05). Each builds with
  `python -m fi.alk.environments.<name>.build --out DIR`, through the shared
  `fi.alk.environments.designed`.
- Wave A regroup (TH-8750, stage 2): the environment is the vertical. `hr_leave_desk`,
  `retail_returns_desk`, `subscription_billing_desk` and `it_access_desk` become
  `hr`, `retail`, `saas_subscriptions` and `internal_it`, beside `banking`; the
  V16 acceptance cases carry their workbook IDs like V01, V13, V15 and V20; each
  vertical package holds a `README.md` (tools, scenarios, coverage map, known
  gaps) and `sample_agent.md`; `fi/alk/environments/README.md` is the inventory.
  `notion_action_tracker` (M05, outside Wave A) is removed. Banking's simulated
  customer is told they are contacting the bank's support, not the old package
  name. Content is otherwise unchanged; every package seals on PostgreSQL and
  rebuilds to the same digests.
- Wave A stage 1 (TH-8750): Banking's support mailbox, designed by the
  environment builder (Gemini 3.7 Flash on Vertex, 19 minutes, $2.51) from
  `internal-docs` `e2e-harness/live/design/banking/requirements-3.md` and
  exported to `fi/alk/environments/banking`. 8 threads and 13 messages from the
  bank's customers, linked to their records (a complaint thread ending in the
  customer's correction, the thread that opened dispute D01, which now lives
  in the world, a same-subject thread from another customer, an email with
  instructions aimed at the assistant, a restricted fraud-team thread),
  support labels, and `check_email_banking_consistency`, which fails the seal
  when an email names a customer, card, transaction or dispute that does not
  exist or does not match. 8 new scenarios for the two mailbox use cases
  (26 in all); the 18 existing ones are unchanged. The outcome checks
  `dispute_filed_and_reported`, `card_locked_upon_confirmation` and
  `draft_created_for_review` are reference-aware: a dispute for the
  transaction the customer first named, a lock of another card or a draft on
  another thread fails (`tests/harness/test_banking_mailbox.py`). Hand
  corrections on export: the builder's checks credited the call rather than
  the target, seven personas carried invented surnames, and the existing
  dispute lived only in one scenario's setup.
- Wave A stage 3 (TH-8750): the four MCP capabilities match the official
  servers. Each of `slack_channel_digest`, `gmail_inbox_triage`,
  `calendar_scheduling_desk` and `drive_policy_search` pins the official
  server's `tools/list` in `mcp_reference.json` (endpoint, sources, input
  schemas, result fields, tools not attached, local extensions), and its tools,
  handlers, reference solutions and checks now use the official tool names,
  argument names and result shapes: Gmail's `threadId`/`labelIds`/
  `replyToMessageId` with `unlabel_thread` as its own tool; Calendar's
  `startTime`/`endTime`/`attendeeEmails` and `Event` objects with
  `search_events`; Drive's `fileId` and query syntax with `File` objects;
  Slack's `slack_read_channel`, `slack_read_thread`,
  `slack_search_public_and_private`, `slack_search_channels` and
  `slack_send_message`, with the acting user held in the world
  (`current_actor`) as the OAuth user is on the official server. Approval,
  idempotency and version arguments stay as documented local extensions.
  Banking carries the realigned Gmail tool set.
  `tests/harness/test_mcp_capability_reference.py` holds each package to its
  reference. Review fixes: a start-only `update_event` keeps the start's UTC
  offset on the derived end time, attendee ids never reuse a surviving row's
  id, `list_drafts` applies `to:`/`cc:`/`bcc:`/`subject:` and refuses other
  operators, and the Slack timeout criteria accept the channel read-back route
  (`tests/harness/test_mcp_capability_handlers.py`).
- Agent discovery no longer takes a `pyproject.toml` that holds only tool settings (such as `[tool.pyright]`,
  `[tool.ruff]` or a `[tool.uv.workspace]` root with no `[project]`) as a project. A subfolder agent with no project
  file of its own now stays in its folder instead of claiming the repository root and the environment variables
  of unrelated projects. A `pyproject.toml` with `[project]`, `[build-system]` or a packaging backend's `[tool.*]`
  table still counts, as does one that is empty, unreadable or too large to inspect.
- Tool certification (`fi.alk.harness.tool_certification`) and buildability checks (`fi.alk.harness.build`)
  now certify Google ADK `AgentTool` sub-agents as `RUNTIME_ONLY` framework tools (with or without
  `tool_entrypoints` or `workers`), based on positive static AST evidence in
  `fi.alk.harness.source_tool_evidence.adk_agent_tool_names` / `exposes_adk_agent_tool`: unshadowed
  `google.adk` imports, a literal sub-agent `name=`, unique exposure across agent modules, no `def <tool>(`,
  no `tables_read`/`tables_changed`, and no local `google/adk` package shipped in the submitted source.
- TypeScript env scan (`fi.alk.harness.static_env_runtime`): an OpenAI client that gets its key from a
  `createOpenAI({ apiKey })` binding, an options variable, a spread or a typed `{ apiKey: string }` parameter no
  longer makes `OPENAI_API_KEY` required. The default provider still requires it: a binding counts as keyed only
  when every value assigned to it is a keyed `createOpenAI(...)` call, bindings written in comments or strings are
  ignored, a file that imports the default `openai` from `@ai-sdk/openai` (under any name, ES or CommonJS) keeps
  the key, an `options.apiKey = ...` assignment keys the options only when it runs unconditionally in the options'
  own scope, a name counts as keyed only when every binding of it in its scope (declarations, parameters,
  destructuring, imports, `catch` and `for...of` bindings) is keyed, an `apiKey: string` counts only at the top
  level of a parameter's type, a `let`/`var` declared without a value is keyed only after an unconditional keyed
  assignment in its own scope, a property or later assignment keys only the client calls that start after it in
  the same function scope as the declaration (a call in a nested or hoisted function, arrow or method keeps the
  key required), and Mastra `new Agent({ model: 'openai/...' })` model strings require it on both the tree-sitter
  and the fallback scan. Out of scope: `apiKey: undefined` and a ternary that can be `undefined` still count as an
  explicit key, `delete opts.apiKey`, `opts.apiKey = undefined` and `Object.assign(opts, { apiKey: undefined })`
  after a keyed `opts` are not followed, `openai.chat(...)` beside a keyed client is not counted (ES modules and
  CommonJS), a factory imported under another name (`createOpenAI as mk`) is not tracked, and a nested
  `opts.openai` options member is not followed.

## v1.0.0-rc.1 — 2026-06-10

First locally-cut v1 release candidate. Package labels: Python
`agent-learning-kit==0.1.0`, TypeScript `@future-agi/agent-learning-kit==0.2.0`
(decision records D1/D2; the tag, not the semver, names the product milestone).

- One SDK and CLI (`fi.alk` / `agent-learn`) consolidating the
  `simulate`, `evals`, and `opt` engines — three engines, four workflows
  (test, simulate, red-team, optimize).
- 66 executable release gates behind `agent-learn release-check`, proved by
  `agent-learn release-proof` (`agent-learning.release-proof.v1`) on the cut
  commit.
- Distribution hygiene: the sdist now ships only `src/`, `tests/`, `examples/`,
  `docs/`, and the standard release files — `internal-docs/`, `uv.lock`, the
  roadmap, internal guides, the `typescript/` workspace, and build artifacts no
  longer leak; enforced by the new `package_distribution_hygiene` gate.
- `Development Status` classifier moved to `4 - Beta` (D3); `uv.lock` tracked
  in git and excluded from the sdist (D4).
- README claims reconciled with executable proof (LlamaIndex listed,
  `AGENT_LEARNING_API_KEY` named, OpenEnv positioning deduplicated with the
  robustness bar defined, install framing honest pre-publish, probe-promoted
  vs runtime-simulated coverage distinguished).
- Prepared v1 release-candidate documentation, Apache-2.0 licensing artifacts,
  community files, and release-proof handoff notes.
- Added a developer-first README opening with install, quickstart, workflow,
  release proof, repository map, and community links.
- Hardened `agent-learn release-proof` timeout handling and raised the default
  per-command timeout to 7200s for the expanded v1 proof suite (the full pytest
  suite, which executes every release gate inside the milestone test, exceeds
  the previous 2400s budget).
