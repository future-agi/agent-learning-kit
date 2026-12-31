# `ai-evaluation` (Deprecated)

> **Deprecation Notice:** The `ai-evaluation` distribution on PyPI is **deprecated** and
> no longer maintained as a standalone package. It has been consolidated into
> [`agent-learning-kit`](https://pypi.org/project/agent-learning-kit/).

## Why `ai-evaluation <= 1.1.0` caused import conflicts

Versions `<= 1.1.0` of `ai-evaluation` shipped top-level `fi/__init__.py`, `fi/api/`,
`fi/utils/`, and the `fi` console script entrypoint, colliding with `futureagi` when both
packages were installed in the same Python environment.

Starting with this deprecation release (`1.2.0`), `ai-evaluation` ships **zero `fi/` files**
and delegates directly to namespace-isolated `agent-learning-kit (>=0.3.9)`.

The `fi` command that `ai-evaluation <= 1.1.0` installed crashed on every call
(`ModuleNotFoundError: No module named 'fi.cli.output'`). This release replaces it with a
retirement notice: `fi`, `fi --help` and `fi --version` print the migration steps and exit 0, and
any other `fi` command prints them and exits 1. After the migration below, the evaluation CLI runs
as `python -m fi.cli.main`.

## Migrate to `agent-learning-kit`

`ai-evaluation <= 1.1.0` lists the same `fi/` files as `agent-learning-kit` (`fi/evals/`, `fi/cli/`, ...)
and `futureagi` (`fi/__init__.py`, `fi/api/`, `fi/utils/`). Removing it with pip deletes those shared
files even though another package now owns them. That happens on `pip uninstall ai-evaluation` and on an
in-place `pip install -U ai-evaluation` (pip installs `agent-learning-kit` first, then removes the old
`ai-evaluation`), and it leaves `from fi.evals import ...` failing. Reinstall the owners' files afterwards:

```bash
pip uninstall -y ai-evaluation fi-ai-evaluation
pip install -U agent-learning-kit
pip install --force-reinstall --no-deps agent-learning-kit
```

If the Future AGI platform SDK (`futureagi`) is installed in the same environment, restore its files too:

```bash
pip install --force-reinstall --no-deps futureagi
```
