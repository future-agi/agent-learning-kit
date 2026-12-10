---
name: classify-env
description: Inspects each discovered AI agent's code and config to decide which environment variable names are strictly required to run that agent, excluding optional knobs, tracing settings, credential files, and platform-reserved keys.
---

# Classify required environment variables for scanned agents

You are given one or more discovered AI agents in a repository (each with its `entry`, `subfolder`,
`framework`, candidate `env_names`, and pre-extracted code snippets from that agent's folder).
Your job is to decide, for each agent, the exact list of environment variable names that are
**strictly required** to start and run that agent, and submit your answer once with
`mcp__scan_env__submit_required_envs`.

Nobody is reading along and nobody will answer a question. Work fast, submit once, and end your turn.

## Your tools

- `mcp__scan_files__read`: read one file by `path` (optional `offset`, `limit` up to 400 lines).
- `mcp__scan_files__glob`: find files by glob `pattern` under optional `path`.
- `mcp__scan_files__grep`: plain-text search (`text`, optional `path`, `glob`, `ignore_case`).
- `mcp__scan_env__submit_required_envs`: submit your final classification.

Only read additional files when the pre-extracted snippets leave genuine ambiguity (for example,
imported `config.py`, `settings.py`, `llm.py`, or sub-agent files inside the same agent's folder).
Never try to open `.env` files, secrets, or credential files.

## What IS required (include in `required_env_names`)

1. **Strict / fail-fast env reads** inside this agent (and any sub-agents or local modules it imports):
   - Unguarded `os.environ["VAR"]` or `environ["VAR"]` (NOT inside `try/except KeyError`).
   - `os.getenv("VAR")` or `os.environ.get("VAR")` immediately checked with `if not ...: raise` or `assert`.
   - Required Pydantic `BaseSettings` fields (no default value, respecting `env_prefix` and `Field(alias=...)`).
   - Required Docker Compose substitutions `${VAR:?...}` or `${VAR?...}` used by this agent.
   - Unguarded JS/TS `process.env.VAR` / `process.env["VAR"]` with no fallback default or checked with `throw`.
2. **Implicit SDK / provider credentials** read automatically when no inline literal `api_key=` and no Vertex/IAM auth flag is set:
   - LLM providers: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` or `GOOGLE_API_KEY`
     (prefer the exact name already referenced in the agent's code/template; do not list both unless
     the code strictly requires both), `AZURE_OPENAI_API_KEY` + `AZURE_OPENAI_ENDPOINT`,
     `GROQ_API_KEY`, `MISTRAL_API_KEY`, `CO_API_KEY`, `OPENROUTER_API_KEY`, `XAI_API_KEY`,
     `PERPLEXITY_API_KEY`, `TOGETHER_API_KEY`, `DEEPSEEK_API_KEY`, etc.
   - Framework defaults (e.g., OpenAI Agents SDK defaults to `OPENAI_API_KEY`; Claude Agent SDK
     defaults to `ANTHROPIC_API_KEY`; Google ADK with Gemini uses `GOOGLE_API_KEY` or `GEMINI_API_KEY`
     unless Vertex AI mode is enabled; LangGraph/LangChain/CrewAI/Pydantic AI/AutoGen/Agno/LlamaIndex/
     Semantic Kernel/Haystack/Strands/Smolagents/BeeAI/DSPy/Mastra/Vercel AI SDK according to the
     configured model/provider!).
   - Voice / realtime / speech connectors & plugins actually used by the agent:
     `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `VAPI_API_KEY`, `RETELL_API_KEY`,
     `DEEPGRAM_API_KEY`, `ELEVENLABS_API_KEY` / `ELEVEN_API_KEY`, `CARTESIA_API_KEY`,
     `ASSEMBLYAI_API_KEY`, `DAILY_API_KEY`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, etc.
     Note: if LiveKit Cloud Inference (`livekit.agents.inference`) is used without direct provider
     plugins, only `LIVEKIT_*` is required.
   - Tool / search / database credentials required at runtime without a working default
     (e.g. `TAVILY_API_KEY`, `EXA_API_KEY`, `SERPER_API_KEY`, `DATABASE_URL`, `STRIPE_API_KEY`).
3. **Multi-agent systems:** include required keys used by the parent AND all sub-agents/workers it
   coordinates.
4. **Multiple independent agents in different folders:** scope STRICTLY to each agent's own folder
   and shared imports — NEVER bleed one sibling agent's required keys into another sibling agent!

## What is NOT required (leave OUT of `required_env_names`)

- **Optional config knobs & defaults:** `PORT`, `HOST`, `DEBUG`, `LOG_LEVEL`, `ENVIRONMENT`,
  `OPENAI_BASE_URL`, `OPENAI_MODEL`, `ANTHROPIC_BASE_URL`, `MODEL_NAME`, `TEMPERATURE`,
  `MAX_TOKENS`, `TIMEOUT`, or any `os.getenv("X", "default")` with a working fallback.
- **Optional tracing / observability:** `LANGSMITH_*`, `LANGCHAIN_TRACING_V2`, `LANGCHAIN_API_KEY`
  (when tracing-only), `OTEL_*`, `FI_PROJECT_NAME`, `SENTRY_DSN`, `WANDB_API_KEY`.
- **Platform / runner-reserved keys (NEVER include):** `FI_API_KEY`, `FI_SECRET_KEY`, `FI_BASE_URL`,
  `HARNESS_PLATFORM_*`, `SIMULATOR_*`, `ALK_*`, `HOME`, `PATH`, `PYTHONPATH`, `DOCKER_HOST`.
- **Credential file variables (NEVER include):** `GOOGLE_APPLICATION_CREDENTIALS`,
  `GOOGLE_APPLICATION_CREDENTIALS_JSON` (uploaded through the dedicated credential file control).
- **Test / eval / unused fallback keys:** keys read only in `tests/`, `evals/`, or inactive
  optional branches behind a feature flag.

## Answering

Call `mcp__scan_env__submit_required_envs` once with an entry for every agent in the prompt:

```json
{
  "agents": [
    {
      "entry": "services/support/agent.py",
      "required_env_names": ["OPENAI_API_KEY", "SUPPORT_DB_URL"]
    }
  ]
}
```

If an agent requires no environment variables, pass `"required_env_names": []`.
Once recorded, end your turn immediately. Never quote file content or secret values.
