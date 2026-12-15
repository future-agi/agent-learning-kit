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

## Migrate to `agent-learning-kit`

If you previously installed `ai-evaluation` (or `fi-ai-evaluation`):

```bash
pip uninstall -y ai-evaluation fi-ai-evaluation
pip install -U agent-learning-kit
```

If you use both the Future AGI platform SDK and local evaluations:

```bash
pip uninstall -y ai-evaluation fi-ai-evaluation
pip install -U "futureagi[evals]" agent-learning-kit
```
