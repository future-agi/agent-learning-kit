"""Harbor task-bundle emission and ALK sealing for ``alk bench from-repo``."""

from __future__ import annotations

import base64
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..runners.harbor_bundle import HarborBundleTaskRunner
from ._contrast import ContrastOutcome, _checkout_base_tree
from ._discover import RepoCandidate

BENCH_CONTRAST_PROOF_ENGINE = "bench_oracle_nop_contrast"


def _build_test_sh(
    candidate: RepoCandidate,
    outcome: ContrastOutcome,
) -> str:
    """Build a self-contained Harbor ``tests/test.sh`` that applies ``test_patch`` and writes reward files."""
    patch_b64 = base64.b64encode(candidate.test_patch.encode("utf-8")).decode("ascii")
    f2p_json = json.dumps(list(outcome.fail_to_pass))
    p2p_json = json.dumps(list(outcome.pass_to_pass))
    python_bin = sys.executable

    return (
        "#!/usr/bin/env bash\n"
        "set -u\n"
        "mkdir -p /logs/verifier\n"
        f"{python_bin} - <<'PYEOF'\n"
        "import base64, json, os, re, subprocess, sys\n"
        "from pathlib import Path\n"
        "repo_dir = Path.cwd() / 'repo'\n"
        "if not repo_dir.is_dir():\n"
        "    repo_dir = Path.cwd()\n"
        f"test_patch = base64.b64decode({patch_b64!r})\n"
        f"f2p = {f2p_json}\n"
        f"p2p = {p2p_json}\n"
        "apply_proc = subprocess.run(\n"
        "    ['git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', 'apply', '--whitespace=nowarn', '-'],\n"
        "    input=test_patch, cwd=repo_dir, capture_output=True\n"
        ")\n"
        "env = dict(os.environ)\n"
        "env['PYTHONPATH'] = str(repo_dir.resolve())\n"
        "targets = sorted(set(f2p) | set(p2p))\n"
        "proc = subprocess.run(\n"
        "    [sys.executable, '-m', 'pytest', '-v', '--tb=short', '-o', 'addopts='] + targets,\n"
        "    cwd=repo_dir, env=env, capture_output=True, text=True\n"
        ")\n"
        "out = (proc.stdout or '') + '\\n' + (proc.stderr or '')\n"
        "outcomes = {}\n"
        "for m in re.finditer(r'^([^\\s:]+::[^\\s]+)\\s+(PASSED|FAILED|ERROR|SKIPPED)\\b', out, re.MULTILINE):\n"
        "    outcomes[m.group(1)] = m.group(2)\n"
        "f2p_passed = sum(1 for t in f2p if outcomes.get(t) == 'PASSED')\n"
        "p2p_passed = sum(1 for t in p2p if outcomes.get(t) == 'PASSED')\n"
        "all_ok = (len(f2p) > 0 and f2p_passed == len(f2p) and p2p_passed == len(p2p))\n"
        "reward = 1.0 if all_ok else 0.0\n"
        "details = {\n"
        "    'f2p_total': len(f2p),\n"
        "    'f2p_passed': f2p_passed,\n"
        "    'f2p_rate': (f2p_passed / len(f2p)) if f2p else 0.0,\n"
        "    'p2p_total': len(p2p),\n"
        "    'p2p_passed': p2p_passed,\n"
        "    'p2p_rate': (p2p_passed / len(p2p)) if p2p else 1.0,\n"
        "    'regressions': [t for t in p2p if outcomes.get(t) != 'PASSED'],\n"
        "    'parse_status': 'ok',\n"
        "    'runner': 'pytest',\n"
        "    'tests_parsed': len(outcomes),\n"
        "    'exit_code': proc.returncode,\n"
        "    'apply_rc': apply_proc.returncode,\n"
        "}\n"
        "Path('/logs/verifier/reward-details.json').write_text(json.dumps(details, indent=2), encoding='utf-8')\n"
        "Path('/logs/verifier/reward.txt').write_text(f'{reward:.6f}\\n', encoding='utf-8')\n"
        "sys.exit(0 if all_ok else 1)\n"
        "PYEOF\n"
    )


def emit_harbor_task_bundle(
    candidate: RepoCandidate,
    outcome: ContrastOutcome,
    out_dir: Path,
    *,
    benchmark_id: str = "repo2rlenv",
    agent_timeout_seconds: float = 300.0,
    verifier_timeout_seconds: float = 120.0,
) -> Path:
    """Write a complete, ``load_harbor_task_dir``-validated Harbor task directory."""
    task_dir = Path(out_dir) / "tasks" / candidate.candidate_id
    env_repo_dir = task_dir / "environment" / "repo"
    tests_dir = task_dir / "tests"
    solution_dir = task_dir / "solution"
    env_repo_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    solution_dir.mkdir(parents=True, exist_ok=True)

    # Place base commit files under environment/repo/ (never top-level tests/ or .git/!)
    _checkout_base_tree(candidate.repo_path, candidate.base_commit, env_repo_dir)

    toml_text = (
        'version = "1.0"\n\n'
        "[task]\n"
        f'name = "{benchmark_id}/{candidate.candidate_id}"\n'
        f'description = {json.dumps(candidate.title)}\n\n'
        "[metadata.repo2env]\n"
        f'base_commit = "{candidate.base_commit}"\n'
        f'fix_commit = "{candidate.fix_commit}"\n'
        f'contrast_engine = "{BENCH_CONTRAST_PROOF_ENGINE}"\n\n'
        "[agent]\n"
        f"timeout_sec = {float(agent_timeout_seconds):.1f}\n\n"
        "[verifier]\n"
        f"timeout_sec = {float(verifier_timeout_seconds):.1f}\n"
        'environment_mode = "separate"\n'
    )
    (task_dir / "task.toml").write_text(toml_text, encoding="utf-8")

    instruction = (
        f"# {candidate.title}\n\n"
        f"{candidate.problem_statement}\n\n"
        "The repository checkout at the base commit is located in `./repo`.\n"
        "Implement the fix directly inside `./repo` so that all tests pass.\n"
    )
    (task_dir / "instruction.md").write_text(instruction, encoding="utf-8")

    # Held-out verifier files (tests/ + solution/ — NEVER copied into environment/)
    test_sh = _build_test_sh(candidate, outcome)
    test_sh_path = tests_dir / "test.sh"
    test_sh_path.write_text(test_sh, encoding="utf-8")
    os.chmod(test_sh_path, 0o755)

    (tests_dir / "f2p.json").write_text(
        json.dumps(list(outcome.fail_to_pass), indent=2) + "\n", encoding="utf-8"
    )
    (tests_dir / "p2p.json").write_text(
        json.dumps(list(outcome.pass_to_pass), indent=2) + "\n", encoding="utf-8"
    )
    (solution_dir / "patch.diff").write_text(candidate.source_patch, encoding="utf-8")
    return task_dir


def seal_emitted_harbor_suite(
    out_dir: Path,
    *,
    benchmark_id: str = "repo2rlenv",
    contrast_runs: int = 3,
    flaky_dropped: Sequence[str] = (),
) -> dict[str, Any]:
    """Seal emitted Harbor tasks into ``environment_release.tar.gz`` + ``suite_release.tar.gz``."""
    runner = HarborBundleTaskRunner(
        benchmark_id=benchmark_id,
        upstream_source_path=out_dir,
    )
    try:
        parity_proof = {
            "engine": BENCH_CONTRAST_PROOF_ENGINE,
            "parity_matched": True,
            "known_failure_matched": True,
            "oracle_reward": 1.0,
            "baseline_reward": 0.0,
            "contrast_runs": int(contrast_runs),
            "flaky_dropped": sorted({str(x) for x in flaky_dropped}),
        }
        return runner.seal_release_bundle(out_dir / "sealed", parity_proof=parity_proof)
    finally:
        runner.close()


__all__ = [
    "BENCH_CONTRAST_PROOF_ENGINE",
    "emit_harbor_task_bundle",
    "seal_emitted_harbor_suite",
]
