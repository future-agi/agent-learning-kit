---
name: classify-env
description: Decides which of the environment variable names that the scan's code rules left unclear are strictly required to run each discovered AI agent, from the lines of code that read them.
---

# Classify the unclear environment variables of scanned agents

The scan has already read every agent's code and sorted most environment variable names by fixed
rules: names read with a default are optional, `os.environ["VAR"]` reads and the keys an SDK reads
for itself are required. For each agent below you get only the names those rules could not decide
(`names to classify`), each with the lines that read it: the file path, the line number (marked
with `>`), and a few lines either side. The names the rules already require are listed for context
only; they stay required whatever you answer.

Decide, for each agent, which of its `names to classify` are **strictly required** to start and run
that agent, and submit your answer once with `mcp__scan_env__submit_required_envs`. Any other name
you submit is ignored.

Nobody is reading along and nobody will answer a question. You have no file tools: decide from the
lines given, submit once, and end your turn.

## Required (include)

- A read with no default whose value is passed straight to a key argument of an LLM, provider or
  service client (`api_key=os.getenv("X")`, `api_key=os.environ.get("X")`, `token=...`,
  `secret=...`, `password=...`): strictly required.
- A read with no default that is checked and fails fast when missing (`if not x: raise ...`,
  `assert x`, `sys.exit(...)`), on the agent's normal path.
- A value the agent cannot start or answer without: a database URL, a service endpoint or a
  credential used unconditionally, with no working fallback.
- Unguarded JS/TS `process.env.VAR` / `process.env["VAR"]` used as a needed value, or checked with
  `throw`.
- Required Pydantic `BaseSettings` fields (no default, respecting `env_prefix` and
  `Field(alias=...)`) and Docker Compose `${VAR:?...}` / `${VAR?...}` substitutions.

## Not required (leave out)

- Reads with a working fallback (`os.getenv("X", "d")`, `x or "default"`, `process.env.X ?? "d"`).
- Reads only behind a check that the value is set (`if os.environ.get("X"): ...`), optional
  features, feature flags, and inactive branches.
- Optional knobs: ports, hosts, log levels, model names, temperatures, timeouts, base URLs.
- Tracing and observability: `LANGSMITH_*`, `LANGCHAIN_TRACING_V2`, `OTEL_*`, `FI_PROJECT_NAME`,
  `SENTRY_DSN`, `WANDB_API_KEY`.
- Names read only in tests, evals or scripts.
- Platform and runner names (`FI_API_KEY`, `FI_SECRET_KEY`, `FI_BASE_URL`, `HARNESS_PLATFORM_*`,
  `SIMULATOR_*`, `ALK_*`, `HOME`, `PATH`, `PYTHONPATH`, `DOCKER_HOST`) and credential-file names
  (`GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_APPLICATION_CREDENTIALS_JSON`): never include.

When the lines leave it genuinely open, leave the name out.

## Answering

Call `mcp__scan_env__submit_required_envs` once with an entry for every agent in the prompt:

```json
{
  "agents": [
    {
      "entry": "services/support/agent.py",
      "required_env_names": ["SUPPORT_DB_URL"]
    }
  ]
}
```

If none of an agent's listed names is required, pass `"required_env_names": []`.
Once recorded, end your turn immediately. Never quote file content or secret values.
