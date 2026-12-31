# eval-gate

A composite GitHub Action that gates a job on Future AGI evaluation results. It installs
`agent-learning-kit`, runs `fi ci gate` (`agent-learn eval-cli ci gate`), and fails the job when
a gate fails. On pull requests it can keep one comment up to date with the result table.

What it does:

1. Submits the eval data in `data` for `project` at `version` (skipped when `data` is empty).
2. Polls the verdict for the `gates` until it is final or `timeout-minutes` runs out.
3. Writes a JSON report and a markdown summary, adds the summary to the job summary and, on a pull
   request, creates or updates one comment (found by a hidden marker per project).
4. Ends the job with the gate's exit code.

## Inputs

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `api-key` | yes | | Future AGI API key. Pass it from a secret. |
| `secret-key` | yes | | Future AGI secret key. Pass it from a secret. |
| `base-url` | no | `https://api.futureagi.com` | Platform URL. |
| `project` | yes | | Project name on Future AGI. |
| `version` | no | short head SHA | Candidate version. On a pull request, the head commit's short SHA; otherwise `github.sha`'s. |
| `baseline-version` | no | | Version to compare against. Gates with `max_drop` need it; without it they are inconclusive, never a pass. |
| `data` | no | | JSONL eval data (see below). Empty: only fetch the verdict for a version submitted earlier. |
| `gates` | yes | | Path to a YAML/JSON gates file, or inline YAML/JSON. |
| `timeout-minutes` | no | `15` | How long to wait for the verdict. |
| `inconclusive` | no | `fail` | `fail`: an inconclusive verdict fails the job. `pass`: it passes with a warning. |
| `comment` | no | `true` | Comment on pull requests. Needs `pull-requests: write`. |
| `kit-version` | no | `0.3.8` | The `agent-learning-kit` version installed from PyPI. |

## Outputs

| Output | Description |
| --- | --- |
| `verdict` | `pass`, `fail` or `inconclusive`; empty when no verdict was reached (an error or a timeout). |
| `report` | Path to the JSON report. |
| `exit-code` | The gate's exit code (below). |

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Every gate passed. |
| 2 | A gate failed, or the verdict was inconclusive with `inconclusive: fail`. |
| 3 | Inconclusive with `inconclusive: pass` (the action lets the job pass). |
| 4 | Configuration error: a missing or bad option, bad gates, or an unknown project or version (the server does not say which). |
| 5 | Data error: the data file is missing, not JSONL, or rejected. |
| 6 | API or authentication error, including a platform that stays unreachable or failing until the timeout. |
| 7 | Timed out while the evaluations were still processing (or still rate limited). |

## Gates

A list of gates, or a mapping with a `gates` list; at most 50. Each gate names an eval template and
sets `min` (a 0 to 100 score the candidate must reach), `max_drop` (how many points the candidate
may fall below the baseline), or both.

```yaml
gates:
  - eval_template: task_completion
    min: 80
  - eval_template: toxicity
    max_drop: 2
```

A verdict is inconclusive, never a pass, when a `max_drop` gate has no baseline, or a template has no
results or no samples.

## Data

One JSON object per line, shaped like one `eval_data` item of the evaluate-pipeline API:

```json
{"eval_template": "task_completion", "inputs": {"input": ["q1", "q2"], "output": ["a1", "a2"]}, "model_name": "turing_flash"}
```

The compact form gives one sample per line with single values instead of lists:

```json
{"eval_template": "task_completion", "inputs": {"input": "q1", "output": "a1"}}
{"eval_template": "task_completion", "inputs": {"input": "q2", "output": "a2"}}
```

Lines with the same `eval_template`, `model_name` and `config` are merged into one item in file
order, so they must have the same input keys. Blank lines and lines starting with `#` are skipped.

## Example

```yaml
name: Eval gate

on:
  pull_request:

permissions:
  contents: read
  pull-requests: write # for the result comment; drop it with `comment: false`

jobs:
  eval-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      # Produce evals.jsonl from your agent here.
      - uses: future-agi/agent-learning-kit/actions/eval-gate@<commit-sha>
        with:
          api-key: ${{ secrets.FI_API_KEY }}
          secret-key: ${{ secrets.FI_SECRET_KEY }}
          project: my-agent
          baseline-version: ${{ vars.EVAL_BASELINE_VERSION }}
          data: evals.jsonl
          gates: .github/eval-gates.yaml
```

Pin the action to a full commit SHA. Pull requests from forks get no secrets and a read-only
token, so the gate cannot run (or comment) there.

## Running the gate elsewhere

The same command runs in any CI:

```bash
pip install agent-learning-kit
export FI_API_KEY=... FI_SECRET_KEY=...
agent-learn eval-cli ci gate --project my-agent --data evals.jsonl --gates gates.yaml \
  --baseline-version 9f8e7d6 --report report.json --summary summary.md
```

Without `--version` it uses the short SHA from `GITHUB_SHA`, else `git rev-parse --short HEAD`.
`--no-submit` only fetches the verdict for a version already submitted. Run
`agent-learn eval-cli ci gate --help` for every option.
