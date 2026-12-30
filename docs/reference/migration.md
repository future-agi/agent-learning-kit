---
kind: agent-learning.docs-page.v1
track: reference
backing: []
artifact_kinds: []
commands:
  - agent-learn doctor
postcondition: python -c "import fi.evals, fi.opt, fi.alk; print('ok')"
claims: []
doctor_checks:
  - public_boundary_passed
opt_in_lane: false
---

# Migrating from Legacy Packages (`ai-evaluation`, `agent-opt`, `agentcc`)

> **Twin:** none — reference page (`backing: []`). All install targets and
> module paths below reflect the unified `agent-learning-kit` and
> `futureagi[evals]` packages.

Future AGI has consolidated the standalone legacy packages (`ai-evaluation` /
`fi-ai-evaluation`, `agent-opt`, and `agentcc`) into **`agent-learning-kit`**
and **`futureagi[evals]`**.

> **Important PyPI package notice:** Never run `pip install fi`. The bare `fi`
> distribution on PyPI is an unrelated third-party package. Always install
> `agent-learning-kit` or `futureagi[evals]`.

## 1. Package replacement table

| Legacy package | Replacement install | Python import namespace |
| --- | --- | --- |
| `ai-evaluation` / `fi-ai-evaluation` | `pip install "futureagi[evals]"` or `pip install agent-learning-kit` | `fi.evals.*` |
| `agent-opt` | `pip install agent-learning-kit` | `fi.opt.*` |
| `simulate-sdk` | `pip install agent-learning-kit` | `fi.simulate.*` |
| `agentcc` | `pip install futureagi` or `pip install agent-learning-kit` | `fi.alk.*` / Future AGI Gateway |

## 2. Migrating from `ai-evaluation`

Uninstall the retired package and install `futureagi[evals]` (or
`agent-learning-kit` for the full local simulation, evaluation, red-teaming,
and optimization suite):

```bash
pip uninstall -y ai-evaluation fi-ai-evaluation fi
pip install -U "futureagi[evals]"
# Or for the complete local-first agent testing & optimization kit:
pip install -U agent-learning-kit
```

### Code and optional-extra updates

- **Imports remain under `fi.evals`**: `from fi.evals import Evaluator`,
  `from fi.evals.metrics import ...`, and `from fi.evals.guardrails import ...`
  continue to work without rewriting call sites.
- **Optional extras**: replace `pip install "ai-evaluation[nli]"` or
  `pip install "ai-evaluation[feedback]"` with
  `pip install "agent-learning-kit[nli]"` or
  `pip install "agent-learning-kit[feedback]"` respectively.
- **Environment variables**: hosted evaluation endpoints need both `FI_API_KEY`
  and `FI_SECRET_KEY`. On its own, `fi.evals` takes the keys only from these two
  names. The pair `AGENT_LEARNING_API_KEY` and `AGENT_LEARNING_SECRET_KEY` works
  too, but only in a program that also runs `import fi.alk` before it creates
  the `Evaluator`.

## 3. Migrating from `agent-opt`

The prompt and agent optimization engines (`GEPAOptimizer`, `MIPRO`,
`BayesianSearch`, prompt/tool/memory targets) now ship directly inside
`agent-learning-kit` under `fi.opt`:

```bash
pip uninstall -y agent-opt
pip install -U agent-learning-kit
```

Existing `from fi.opt import ...` imports continue to resolve against
`src/fi/opt` in `agent-learning-kit`. See the
[Optimization Lifecycle](../optimize/optimization-lifecycle.md) guide for the
unified CLI (`agent-learn optimize`) and artifact lineage workflow.

## 4. Migrating from `agentcc`

Replace legacy `agentcc` CLI/SDK usage with `futureagi` / `agent-learning-kit`:

```bash
pip uninstall -y agentcc
pip install -U futureagi agent-learning-kit
```

- Route model traffic through the Future AGI AI Gateway using `FI_API_KEY` /
  `AGENT_LEARNING_API_KEY` (see [Configuration Reference](configure.md)).
- Use `agent-learn` for local simulation, evaluation, red-teaming, and
  promotion gates (see [CLI Reference](cli.md)).

## 5. Verify your installation

Run the doctor check and namespace verification after migrating:

```bash
agent-learn doctor
python -c "import fi.evals, fi.opt, fi.alk; print('ok')"
```
