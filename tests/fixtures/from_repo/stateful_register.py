"""Stateful F2P repository fixture for R5-P2-1 canary-order determinism tests.

Creates a two-commit git repository whose fix commit adds a stateful F2P test
(``tests/test_registry.py::test_register_unique``) that mutates process-global
module state (``registry._REGISTERED``) without cleanup.

- During ``verify_candidate``, each contrast run executes pytest in a fresh
  subprocess, so ``test_register_unique`` passes cleanly every time.
- Inside the emitted ``tests/test.sh``, two native canaries execute in the same
  pytest process as ``test_register_unique``. When both canaries run *after*
  the real F2P test (under a lucky random order), the stateful task falsely
  passes oracle verification; when ``ALK_VERIFIER_CANARY_ORDER=first`` places
  both canaries at positions 0 and 1, the stateful task is deterministically
  caught and dropped on 100% of generations.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

BASE_REGISTRY_PY = """\
_REGISTERED: set[str] = set()


def is_ready() -> bool:
    return True


def register(name: str) -> str:
    # Bug: fails to record or return the registered name.
    return ""
"""

FIX_REGISTRY_PY = """\
_REGISTERED: set[str] = set()


def is_ready() -> bool:
    return True


def register(name: str) -> str:
    if name in _REGISTERED:
        raise ValueError(f"already registered: {name}")
    _REGISTERED.add(name)
    return name
"""

BASE_TEST_REGISTRY_PY = """\
from registry import is_ready


def test_smoke():
    assert is_ready() is True
"""

FIX_TEST_REGISTRY_PY = """\
from registry import is_ready, register


def test_smoke():
    assert is_ready() is True


def test_register_unique():
    assert register("alpha") == "alpha"
"""


def build_stateful_register_repo(repo_dir: Path) -> Path:
    """Materialize a two-commit git repo with a stateful F2P test at ``repo_dir``."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "Test Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.com",
        "GIT_COMMITTER_NAME": "Test Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.com",
    }

    def _git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=repo_dir,
            env=env,
            check=True,
            capture_output=True,
        )

    _git("init", "-b", "main")
    (repo_dir / "registry.py").write_text(BASE_REGISTRY_PY, encoding="utf-8")
    (repo_dir / "tests").mkdir(exist_ok=True)
    (repo_dir / "tests" / "test_registry.py").write_text(
        BASE_TEST_REGISTRY_PY, encoding="utf-8"
    )
    _git("add", ".")
    _git("commit", "-m", "Initial buggy registry implementation")

    (repo_dir / "registry.py").write_text(FIX_REGISTRY_PY, encoding="utf-8")
    (repo_dir / "tests" / "test_registry.py").write_text(
        FIX_TEST_REGISTRY_PY, encoding="utf-8"
    )
    _git("add", ".")
    _git("commit", "-m", "Fix register() to reject duplicates and return registered name")
    return repo_dir
