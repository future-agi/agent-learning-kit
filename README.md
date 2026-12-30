<a id="agent-learning-kit"></a>

<div align="center">

<img src="https://raw.githubusercontent.com/future-agi/agent-learning-kit/main/docs/assets/futureagi-mark-email.png" alt="Future AGI" width="64">

**Agent Learning Kit**

# Test what your agent does, not just what it says

Use the Python SDK or CLI to check which tools your agent called, what changed, and whether the same task still passes in CI.

**[Run your first simulation](#get-started)** · [Test your own Python agent](#test-your-own-python-agent) · [Cookbooks][cookbooks]

[Python SDK: 3.10+](#get-started) · [TypeScript evaluation source](#typescript) · [Apache 2.0][license]

</div>

<a id="why-it-exists"></a>

## How it works

A support agent can say “Refund approved” while the refund is still pending. A test that looks for *approved* in the reply could pass. The kit’s [refund example][refund] checks `refund.status` instead:

| Starting state | What the agent does | Final state | Task result |
| --- | --- | --- | --- |
| `pending` | Says it inspected the request; makes no tool call | `pending` | Fail |
| `pending` | Calls `apply_world_transition` with `approve_refund` enabled | `approved` | Pass |

[Simulate a task][spec], [score the evidence][task-eval], then [compare possible fixes](#see-why-a-refund-test-fails). Once you have a case worth keeping, [replay it in CI](#run-regression-checks-in-ci). Already have a transcript, tool calls, and final state? You can [evaluate that record][task-eval] without running a new simulation.

<a id="install"></a>
<a id="quickstart"></a>

## Get started

**1. Install the kit.** Use Python 3.10 or later. After installation, the scripted example needs no model, API key, Docker, or kit checkout.

```bash
python3 -m venv .venv-alk
source .venv-alk/bin/activate
pip install agent-learning-kit
```

> **Shared environments & TLS:** Use a dedicated virtual environment when working alongside legacy `futureagi<=0.9.0` or retired `ai-evaluation` releases. Current releases ship `fi` as a PEP 420 namespace package with zero file overlap; if upgrading inside an existing shared environment, run `pip install --force-reinstall --no-deps futureagi` once. The kit works with `openai` 2 and 3. `openai` 3 verifies TLS against the OS certificate store or `SSL_CERT_FILE`, not a bundled list, so a minimal container image needs its system CA certificates (or `SSL_CERT_FILE` pointing at a bundle), as does a network behind a TLS-inspecting proxy.

Optional extras add the packages for voice simulations (`livekit`) and local entailment models (`nli`). `all` installs both, plus the packages for embeddings, feedback, and PDF inputs:

```bash
pip install "agent-learning-kit[livekit]"
pip install "agent-learning-kit[nli]"
pip install "agent-learning-kit[all]"
```

**2. Check the installation.**

```bash
agent-learn doctor --quiet
```

Expected summary: `doctor: passed — missing public modules: 0, missing engine modules: 0`.

**3. Verify the runner with a scripted reply.** Start in an empty directory:

```bash
agent-learn init . --preset run
agent-learn run manifests/run.json --output artifacts/run.json
```

Open `artifacts/run.json`. Expect `"kind": "agent-learning.run.v1"` and `"status": "passed"`. Read the transcript: “The local CLI smoke test passes.” is the reply written in `manifests/run.json`. A pass checks your runner and scorer, not your agent.

- [See why a refund test fails](#see-why-a-refund-test-fails) to watch the final state decide the result.
- [Test your own Python agent](#test-your-own-python-agent) to replace the scripted reply with your code.

<details>
<summary><b>Run the same manifest from Python</b></summary>

From the directory you just initialized:

```python
import asyncio
from fi.alk import simulate

result = asyncio.run(simulate.run_manifest_file("manifests/run.json"))
assert result["status"] == "passed"
```

If you prefer to define the scenario in Python too, use a [simulation spec and runner][spec].

</details>

## See why a refund test fails

Start in a **new empty directory**. This preset tests a simulated refund, not a payment service. The dry run shows the number of search paths and the candidate limit without running any candidate.

```bash
agent-learn init . --preset optimize
agent-learn optimize manifests/optimize.json --dry-run
agent-learn optimize manifests/optimize.json --output artifacts/optimization.json
```

Open `artifacts/optimization.json`. In `optimization.history`, compare the seed’s report and score with the entry identified by `optimization.best_candidate_id`. The seed makes no call, so the refund stays `pending`. The winner reaches `approved`. Inspect `optimization.best_config` to see why: the agent requests the transition **and** the simulated environment permits it. Changing only one is not enough.

For CI reports, add `--junit artifacts/optimization.junit.xml --sarif artifacts/optimization.sarif.json` to the final command. To change what the optimizer tries, edit `optimization.target.search_space` in `manifests/optimize.json`. The [optimization guide][optimize] uses `examples/optimization_manifest.json` from the kit checkout instead.

<a id="works-with-your-stack"></a>

## Test your own Python agent

Return to the directory initialized with `--preset run`. Put `my_agent.py` beside `manifests/`. Make sure it can import your application module, for example by adding your application’s source root to `PYTHONPATH`. Implement the [callable contract][callables]: pass the turn history to your agent and return its reply and actual tool calls. For example, if your application has a `respond(messages)` function that returns the text and a list of calls, the adapter is:

```python
# my_agent.py — import your application's respond function here.
def run_agent(agent_input):
    text, calls = respond(agent_input.messages)
    return {"content": text, "tool_calls": calls}
```

Use an empty list for no calls; otherwise each call has an `id`, a `name`, and an `arguments` object. In `manifests/run.json`, replace the value of `agent` with:

```json
{"type": "python", "callable": "../my_agent.py:run_agent"}
```

Set `scenario.dataset[0].situation` and `scenario.dataset[0].outcome` to match your task. Rerun `agent-learn run manifests/run.json --output artifacts/run.json` and inspect the transcript and evaluation in `artifacts/run.json`.

**This is a one-turn response test.** The simulated user states the requested outcome; the preset has no tool environment or final-state check. It runs your Python code, including its clients. Use test clients or a fixture database. To verify a record changed, configure test tools, initial state, and the required final state as in the [refund example][refund]. Increase `simulation.max_turns` if your agent needs to see a tool result and respond.

<a id="what-you-can-build"></a>

## Choose what to test

| Question | Example | What decides the result |
| --- | --- | --- |
| Does the answer meet a text requirement? | [Evaluate a prompt and response][task-eval] | An assertion such as whether the response contains the expected text. |
| Did the agent write the right query? | [Give a text-to-SQL agent a SQLite database][sqlite] | Whether the query returns the expected rows, not how the agent explains the query. |
| Did the agent respect a tool restriction? | [Score a scripted agent’s tool calls][safety] | The scorer checks whether the recorded calls include the forbidden tool `transfer_money`. The run fails if its evaluation falls below the threshold. To reject every high-severity finding, check the report separately. |
| Is the judge consistent across rewrites? | [Reformat or paraphrase an answer][judges] | The verdict must stay the same and the score must stay within tolerance. |

## Run regression checks in CI

The [CI quickstart][ci] generates `manifests/run.json` and `manifests/redteam.json`. **Replace the `agent` block in both files** and configure the checks for your task before using them to gate application changes. Both defaults test scripted agents. If you [promote a finding][regressions] into a regression manifest, inspect its target too: the generated example uses a canned safe reply.

- **Replay manifests** to execute their configured checks again: `agent-learn replay manifests --output artifacts/replay.json`. The file contains each manifest’s result and the combined verdict.
- **Compare against a frozen result** to detect a score drop or new finding. Use `agent-learn simulate baseline` on a reference run, then `agent-learn simulate compare` on that baseline and a new run artifact. The [regression guide][regressions] shows the inputs and thresholds.

## Framework integrations

| If you want to… | Use | What this checks |
| --- | --- | --- |
| Check a framework’s interface | [Offline adapters][adapters] | A local stand-in handles message and tool-call shapes. Your application hasn’t run. |
| Exercise a real component | [Live framework coverage][live] for LiveKit, Pipecat, LangGraph, MCP, and A2A | A framework component or protocol peer handles the test. Check the target and transport: a local fixture is not your deployed agent. |
| Generate scenarios from agent source | The [source-reading harness][source-harness] | The [support matrix][matrix] distinguishes identifying a framework, reading its agent, and running that agent from the reading. |

<a id="the-harness-point-it-at-an-agent-and-talk-to-it"></a>

**The source-reading harness** can build a test database for the agent’s tools and grade conversations against it. Its checkout setup uses `uv` and the `livekit` extra; use Python 3.11 or later for the suite runner. Model access and CLI requirements depend on the [backend][backends]: the Claude backend uses the `claude` CLI. See the [terminal][source-harness] and [web chat][chat] guides for the supported model and credential setup (`ALK_HARNESS_MODEL`, default `gemini-3.7-flash`).

<details>
<summary><b>Framework coverage by test type</b></summary>

- Framework adapter probes (probe-promoted coverage) for LangChain, LangGraph,
  LlamaIndex, AutoGen, CrewAI, LiveKit, Pipecat, Browser Use, MCP, A2A, and
  custom orchestration objects.
- Runtime-simulated coverage for PydanticAI (multi-framework runtime
  simulation) and OpenAI Agents (handoff-transcript promotion).

</details>

## TypeScript

Use the TypeScript SDK for evaluation and guardrails; simulation and optimization use Python. Install it from npm in your project, with Node.js 18 or later:

```bash
npm install @future-agi/agent-learning-kit
```

With pnpm, use `pnpm add @future-agi/agent-learning-kit`. Save the following as `check.mjs` in the same directory and run `node check.mjs`. The expected output is `1`.

```typescript
import { LocalEvaluator } from '@future-agi/agent-learning-kit/local';

const result = new LocalEvaluator().evaluate(
  'contains', [{ response: 'Hello World' }], { keyword: 'World' }
);
console.log(result.results.eval_results[0]?.output); // 1
```

To build the [SDK source][ts] instead, use the same tools as CI (Node.js 22 and pnpm 8.15.0) from the root of a kit checkout:

```bash
pnpm --dir typescript install
pnpm --dir typescript --filter @future-agi/agent-learning-kit build
```

Save the same file as `typescript/agent-learning-kit/check.mjs` inside the built package, so Node resolves the package’s own `/local` export, and run `node typescript/agent-learning-kit/check.mjs` from the checkout root.

See the [TypeScript examples][ts-examples] for local, cloud, and hybrid evaluation.

## Open source and your data

The kit is licensed under [Apache 2.0][license]; see [NOTICE][notice] for attribution. The scripted quickstart needs no server. For platform-backed evaluation, the Python SDK and CLI look for `FI_API_KEY`, then `FUTURE_AGI_API_KEY`, then `AGENT_LEARNING_API_KEY`. Set `FI_SECRET_KEY` as well: the API key alone is not enough. For the TypeScript evaluator, set both `FI_API_KEY` and `FI_SECRET_KEY` when configuring credentials through the environment.

### Telemetry

The scripted manifest run records metadata in the [local ledger][ledger], by default at `~/.agent-learning/ledger/runs.jsonl`. It does **not** automatically sync that entry. There is no anonymous analytics channel.

**Reporting is opt-in; credentials alone do not turn it on.** After you set `ALK_TELEMETRY=auto`, with both keys configured, the helpers that report a run summary attempt to export a run trace to your account: `run_benchmark`, `optimize_against_dataset`, `improve_agent_code`, and the bench suites (`agent-learn bench`, or `run_bench` and `run_bench_file` from `fi.alk.bench` in Python). The trace includes summary metrics and a span for each task or candidate.

- Set `ALK_TELEMETRY=offline` **before running any of them** to keep reporting local and retain the ledger.
- Set `AGENT_LEARNING_TELEMETRY=off` to disable both the ledger and telemetry sync. These switches do not disable calls your own agent makes.

[Manual ledger sync][sync] sends the stored row rather than the run trace. Its default payload includes metadata such as the verdict, scores, and artifact hashes, not prompts or transcripts. With credentials configured, run `agent-learn runs list`, then use an ID from the list in `agent-learn runs sync <run_id> --dry-run` to preview that row without sending it. Pick an ID that appears once; `agent-learn runs list --json` shows repeated rows.

<a id="community"></a>
<a id="deep-dive"></a>

## Support

**Find an answer:** Run `agent-learn doctor` for full diagnostics, then check the [first simulation guide][first-run], [cookbooks][cookbooks], or [documentation index][docs].

**Contact the project:** Open a [GitHub issue][issues] and choose **Bug report** or **Feature request**. For a bug, include your version and a minimal reproduction. To report a vulnerability privately, follow the [security policy][security] instead of opening an issue.

<a id="development"></a>

## Contributing

Start with the [contributing guide][contributing] and [code of conduct][conduct]. See the [roadmap][roadmap] for planned work and the [changelog][changelog] for recorded changes.

<a id="repository-map"></a>
<a id="project-status"></a>

<details>
<summary><b>Working on a release of the kit itself?</b></summary>

See the [source map][libraries] and complete the [contributor setup][contributing] before running release checks in the checkout’s development environment. The active `ai-evaluation` code is included here under `src/fi/evals`, with its TypeScript SDK source under `typescript/agent-learning-kit/src`.

OpenEnv and Gymnasium trace formats are compatibility inputs, not the product center. The kit’s environment and replay checks set the release bar. OpenEnv/Gymnasium-shaped traces remain compatibility evidence inside that bar.

From the repository root, use `agent-learn release-check --project-root .` for the local checks. For the heavier release cut, run `agent-learn release-proof --project-root .`.
It emits `agent-learning.release-proof.v1` with results from the checks, tests, and package builds.

</details>

[cookbooks]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/cookbooks/index.md
[license]: https://github.com/future-agi/agent-learning-kit/blob/main/LICENSE
[refund]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/quickstart/golden-path-optimize.md
[spec]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/simulate/spec-and-runner.md
[task-eval]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/eval/evaluate-any-task.md
[regressions]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/simulate/regression-lifecycle.md
[ci]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/quickstart/golden-path-ci.md
[sqlite]: https://github.com/future-agi/agent-learning-kit/blob/main/examples/sdk_text2sql_world.py
[safety]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/quickstart/golden-path-redteam.md
[judges]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/eval/judge-reliability.md
[optimize]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/optimize/optimize-any-agent.md
[callables]: https://github.com/future-agi/agent-learning-kit/blob/main/examples/frameworks/README.md
[adapters]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/simulate/simulate-any-framework.md
[live]: https://github.com/future-agi/agent-learning-kit/blob/main/ROADMAP.md#live-framework-lanes-opt-in-never-release-prerequisites
[source-harness]: https://github.com/future-agi/agent-learning-kit/blob/main/src/fi/alk/harness/README.md
[backends]: https://github.com/future-agi/agent-learning-kit/blob/main/src/fi/alk/harness/backends/README.md
[matrix]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/frameworks/supported.md
[chat]: https://github.com/future-agi/agent-learning-kit/blob/main/harness-ui/README.md
[ts]: https://github.com/future-agi/agent-learning-kit/blob/main/typescript/agent-learning-kit
[ts-examples]: https://github.com/future-agi/agent-learning-kit/blob/main/typescript/agent-learning-kit/examples/README.md
[notice]: https://github.com/future-agi/agent-learning-kit/blob/main/NOTICE
[ledger]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/prove/run-ledger.md
[sync]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/prove/account-sync.md
[first-run]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/quickstart/golden-path-run.md
[docs]: https://github.com/future-agi/agent-learning-kit/blob/main/docs/index.md
[issues]: https://github.com/future-agi/agent-learning-kit/issues
[security]: https://github.com/future-agi/agent-learning-kit/blob/main/SECURITY.md
[contributing]: https://github.com/future-agi/agent-learning-kit/blob/main/CONTRIBUTING.md
[conduct]: https://github.com/future-agi/agent-learning-kit/blob/main/CODE_OF_CONDUCT.md
[roadmap]: https://github.com/future-agi/agent-learning-kit/blob/main/ROADMAP.md
[changelog]: https://github.com/future-agi/agent-learning-kit/blob/main/CHANGELOG.md
[libraries]: https://github.com/future-agi/agent-learning-kit/blob/main/LIBRARIES.md
