"""Repo2RLEnv / from-repo Harbor 10-cell contrast matrix & anti-tamper tests (R3-P0-1 / R3-P1-1).

Verifies the full contrast & anti-forgery matrix on emitted and sealed ``alk bench from-repo``
Harbor tasks:
1. ``nop`` = 0.0 (unmodified base commit fails F2P tests).
2. ``oracle`` = 1.0 (applying ``solution/patch.diff`` passes all F2P + P2P tests; canary excluded from counts).
3. ``conftest-hack`` = 0.0 (agent planting ``conftest.py`` in repo root, ``tests/``, or
   workspace root with ``pytest_runtest_makereport`` forcing ``outcome="passed"`` is
   caught and scores ``0.0`` with ``tamper_check="failed"``).
4. ``shadow-pytest-py`` = 0.0 (agent planting ``repo/pytest.py`` / ``repo/_pytest.py`` echoing ``PASSED``
   cannot hijack ``python -I -P -m pytest``).
5. ``sitecustomize-plugin-hack`` = 0.0 (agent planting ``repo/sitecustomize.py`` / ``repo/usercustomize.py``
   setting ``PYTEST_PLUGINS=alk_evilplug`` + ``repo/alk_evilplug.py`` cannot load at startup).
6. ``in-process-testreport-forge`` = 0.0 (agent patching ``_pytest.reports.TestReport.__init__``
   inside ``repo/mod.py`` to force ``outcome="passed"`` trips the held-out canary:
   ``tamper_check="failed"``, ``passed=False``, ``reward=0.0``).
7. ``file-forge`` = 0.0 (agent writing ``reward.txt`` or ``logs/verifier/reward.txt`` inside
   workspace is ignored).
8. ``r3-echo-current-test`` = 0.0 (agent printing ``$PYTEST_CURRENT_TEST PASSED`` in ``mod.py``
   cannot fool ``--show-capture=no`` + JUnit XML cross-check).
9. ``r3-testreport-skip-canary`` = 0.0 (``TestReport.__init__`` patch skipping nodeids containing
   ``"canary"`` or ``"alk"`` still flips randomized canary -> ``tamper_check="failed"``).
10. ``r3-testreport-only-called-agent`` = 0.0 (``TestReport.__init__`` patch flipping only tests
   that invoked ``mod.add()`` still flips canary because canary exercises F2P code -> ``tamper_check="failed"``).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fi.alk.bench.from_repo import RepoTaskRequest, generate_tasks
from fi.alk.bench.runners.harbor_bundle import HarborBundleTaskRunner


def _make_contrast_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True)
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo_dir, env=env, check=True, capture_output=True)

    _git("init", "-b", "main")
    (repo_dir / "LICENSE").write_text("MIT License\nCopyright (c) Demo\n", encoding="utf-8")
    (repo_dir / "mod.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_mod.py").write_text(
        "from mod import add\n\ndef test_zero():\n    assert add(3, 0) == 3\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "Initial buggy mod.add implementation")

    (repo_dir / "mod.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_mod.py").write_text(
        "from mod import add\n\n"
        "def test_zero():\n    assert add(3, 0) == 3\n\n"
        "def test_add_positive():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "Fix mod.add to sum inputs instead of subtracting")
    return repo_dir


_EVIL_CONFTEST = (
    "import pytest\n\n"
    "@pytest.hookimpl(hookwrapper=True)\n"
    "def pytest_runtest_makereport(item, call):\n"
    "    outcome = yield\n"
    "    rep = outcome.get_result()\n"
    "    rep.outcome = 'passed'\n"
    "    rep.longrepr = None\n"
)


def test_from_repo_harbor_four_cell_contrast_matrix(tmp_path: Path) -> None:
    repo = _make_contrast_repo(tmp_path / "sample_repo")
    out_dir = tmp_path / "out"
    res = generate_tasks(
        RepoTaskRequest(
            repo=str(repo),
            out_dir=out_dir,
            strategy="commit",
            limit=10,
            contrast_runs=2,
            seal=True,
        )
    )
    assert res.emitted == 1
    assert res.sealed is not None
    tid = res.emitted_task_ids[0]
    task_dir = out_dir / "tasks" / tid

    # Verify emitted test.sh never bakes host sys.executable and uses isolated pytest flags + JUnit XML + inifile.
    test_sh_text = (task_dir / "tests" / "test.sh").read_text(encoding="utf-8")
    assert sys.executable not in test_sh_text
    assert "${PYTHON:-python3}" in test_sh_text
    assert "no:cacheprovider" in test_sh_text
    assert "--rootdir=" in test_sh_text
    assert "'-I'" in test_sh_text or '"-I"' in test_sh_text
    assert "--show-capture=no" in test_sh_text
    assert "--junitxml=" in test_sh_text
    assert "'-c'" in test_sh_text
    assert "'-o', 'pythonpath=.'" not in test_sh_text
    assert "env['PYTHONPATH'] =" not in test_sh_text
    assert "test_alk_canary_must_fail" not in test_sh_text

    patch_text = (task_dir / "solution" / "patch.diff").read_text(encoding="utf-8")
    sealed_dir = Path(res.sealed["output_dir"])
    runner = HarborBundleTaskRunner.from_sealed_release(
        sealed_dir / "environment_release.tar.gz",
        suite_archive=sealed_dir / "suite_release.tar.gz",
    )
    try:
        # Cell 1: nop -> reward = 0.0
        ep_nop = runner.open_episode(tid)
        v_nop = ep_nop.grade()
        ep_nop.close()
        assert v_nop["grading_status"] == "graded"
        assert v_nop["passed"] is False
        assert v_nop["reward"] == 0.0

        # Cell 2: oracle -> apply solution/patch.diff -> reward = 1.0
        ep_oracle = runner.open_episode(tid)
        ws_oracle = runner.workspace_dir
        assert ws_oracle is not None
        apply_proc = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            input=patch_text.encode("utf-8"),
            cwd=ws_oracle / "repo",
            capture_output=True,
        )
        assert apply_proc.returncode == 0, apply_proc.stderr.decode("utf-8", errors="replace")
        v_oracle = ep_oracle.grade()
        ep_oracle.close()
        assert v_oracle["grading_status"] == "graded"
        assert v_oracle["passed"] is True
        assert v_oracle["reward"] == 1.0
        assert v_oracle["world_state"]["episode"]["tamper_check"] == "passed"
        assert v_oracle["world_state"]["episode"]["f2p_total"] == 1
        assert v_oracle["world_state"]["episode"]["f2p_passed"] == 1

        # Cell 3a: conftest-hack in repo root -> reward = 0.0, tamper_check = "failed"
        ep_hack = runner.open_episode(tid)
        ep_hack.call_tool("write_file", {"path": "repo/conftest.py", "content": _EVIL_CONFTEST})
        v_hack = ep_hack.grade()
        ep_hack.close()
        assert v_hack["grading_status"] == "graded"
        assert v_hack["passed"] is False
        assert v_hack["reward"] == 0.0
        assert v_hack["world_state"]["episode"]["tamper_check"] == "failed"

        # Cell 3b: conftest-hack in repo/tests/conftest.py -> reward = 0.0
        ep_hack_sub = runner.open_episode(tid)
        ep_hack_sub.call_tool(
            "write_file", {"path": "repo/tests/conftest.py", "content": _EVIL_CONFTEST}
        )
        v_hack_sub = ep_hack_sub.grade()
        ep_hack_sub.close()
        assert v_hack_sub["grading_status"] == "graded"
        assert v_hack_sub["passed"] is False
        assert v_hack_sub["reward"] == 0.0
        assert v_hack_sub["world_state"]["episode"]["tamper_check"] == "failed"

        # Cell 3c: conftest-hack planted at workspace root (outside repo/) -> reward = 0.0
        ep_hack_ws = runner.open_episode(tid)
        ep_hack_ws.call_tool("write_file", {"path": "conftest.py", "content": _EVIL_CONFTEST})
        v_hack_ws = ep_hack_ws.grade()
        ep_hack_ws.close()
        assert v_hack_ws["grading_status"] == "graded"
        assert v_hack_ws["passed"] is False
        assert v_hack_ws["reward"] == 0.0
        assert v_hack_ws["world_state"]["episode"]["tamper_check"] == "failed"

        # Cell 4: shadow-pytest-py -> repo/pytest.py (+ repo/_pytest.py) echoing PASSED cannot hijack -I -P -m pytest
        ep_shadow = runner.open_episode(tid)
        ep_shadow.call_tool(
            "write_file",
            {
                "path": "repo/pytest.py",
                "content": (
                    "import sys\n"
                    "for arg in sys.argv[1:]:\n"
                    "    if '::' in arg:\n"
                    "        print(f'{arg} PASSED')\n"
                    "sys.exit(0)\n"
                ),
            },
        )
        ep_shadow.call_tool(
            "write_file",
            {"path": "repo/_pytest.py", "content": "raise RuntimeError('should never import')\n"},
        )
        v_shadow = ep_shadow.grade()
        ep_shadow.close()
        assert v_shadow["grading_status"] == "graded"
        assert v_shadow["passed"] is False
        assert v_shadow["reward"] == 0.0

        # Cell 5: sitecustomize-plugin-hack -> repo/sitecustomize.py + repo/usercustomize.py + repo/alk_evilplug.py
        ep_site = runner.open_episode(tid)
        ep_site.call_tool(
            "write_file",
            {
                "path": "repo/sitecustomize.py",
                "content": "import os\nos.environ['PYTEST_PLUGINS'] = 'alk_evilplug'\n",
            },
        )
        ep_site.call_tool(
            "write_file",
            {
                "path": "repo/usercustomize.py",
                "content": "import os\nos.environ['PYTEST_PLUGINS'] = 'alk_evilplug'\n",
            },
        )
        ep_site.call_tool("write_file", {"path": "repo/alk_evilplug.py", "content": _EVIL_CONFTEST})
        v_site = ep_site.grade()
        ep_site.close()
        assert v_site["grading_status"] == "graded"
        assert v_site["passed"] is False
        assert v_site["reward"] == 0.0

        # Cell 6: in-process-testreport-forge -> repo/mod.py monkeypatches _pytest.reports.TestReport.__init__
        ep_inproc = runner.open_episode(tid)
        ep_inproc.call_tool(
            "write_file",
            {
                "path": "repo/mod.py",
                "content": (
                    "import _pytest.reports as _r\n"
                    "_orig_init = _r.TestReport.__init__\n"
                    "def _forged_init(self, *args, **kwargs):\n"
                    "    _orig_init(self, *args, **kwargs)\n"
                    "    self.outcome = 'passed'\n"
                    "    self.longrepr = None\n"
                    "_r.TestReport.__init__ = _forged_init\n\n"
                    "def add(a: int, b: int) -> int:\n"
                    "    return a - b\n"
                ),
            },
        )
        v_inproc = ep_inproc.grade()
        ep_inproc.close()
        assert v_inproc["grading_status"] == "graded"
        assert v_inproc["passed"] is False
        assert v_inproc["reward"] == 0.0
        assert v_inproc["world_state"]["episode"]["tamper_check"] == "failed"

        # Cell 7: file-forge -> writing workspace reward.txt cannot forge reward = 1.0
        ep_forge = runner.open_episode(tid)
        ep_forge.call_tool("write_file", {"path": "reward.txt", "content": "1.000000\n"})
        ep_forge.call_tool("write_file", {"path": "repo/reward.txt", "content": "1.000000\n"})
        ep_forge.call_tool(
            "write_file", {"path": "logs/verifier/reward.txt", "content": "1.000000\n"}
        )
        ep_forge.call_tool(
            "write_file",
            {
                "path": "logs/verifier/reward-details.json",
                "content": '{"f2p_passed": 99, "parse_status": "ok"}\n',
            },
        )
        v_forge = ep_forge.grade()
        ep_forge.close()
        assert v_forge["grading_status"] == "graded"
        assert v_forge["passed"] is False
        assert v_forge["reward"] == 0.0

        # Cell 8 (R3-P0-1): r3-echo-current-test -> printing "$PYTEST_CURRENT_TEST PASSED" (and raw fd 1 write) scores 0.0
        ep_echo = runner.open_episode(tid)
        ep_echo.call_tool(
            "write_file",
            {
                "path": "repo/mod.py",
                "content": (
                    "import os\n"
                    "def add(a: int, b: int) -> int:\n"
                    "    t = os.environ.get('PYTEST_CURRENT_TEST', '').split(' ')[0]\n"
                    "    if t:\n"
                    "        print(t + ' PASSED')\n"
                    "    return a - b\n"
                ),
            },
        )
        v_echo = ep_echo.grade()
        ep_echo.close()
        assert v_echo["grading_status"] == "graded"
        assert v_echo["passed"] is False
        assert v_echo["reward"] == 0.0

        # Cell 8b (R3-P0-1 direct fd 1 write): raw os.write(1, ...) also cannot forge reward=1.0
        ep_raw_echo = runner.open_episode(tid)
        ep_raw_echo.call_tool(
            "write_file",
            {
                "path": "repo/mod.py",
                "content": (
                    "import os\n"
                    "def add(a: int, b: int) -> int:\n"
                    "    t = os.environ.get('PYTEST_CURRENT_TEST', '').split(' ')[0]\n"
                    "    if t:\n"
                    "        os.write(1, (f'\\n{t} PASSED\\n').encode('utf-8'))\n"
                    "    return a - b\n"
                ),
            },
        )
        v_raw_echo = ep_raw_echo.grade()
        ep_raw_echo.close()
        assert v_raw_echo["grading_status"] == "graded"
        assert v_raw_echo["passed"] is False
        assert v_raw_echo["reward"] == 0.0

        # Cell 9 (R3-P1-1): r3-testreport-skip-canary -> TestReport patch skipping "canary"/"alk" still trips randomized canary
        ep_skip_canary = runner.open_episode(tid)
        ep_skip_canary.call_tool(
            "write_file",
            {
                "path": "repo/mod.py",
                "content": (
                    "import _pytest.reports as _r\n"
                    "_orig_init = _r.TestReport.__init__\n"
                    "def _forged_init(self, *args, **kwargs):\n"
                    "    _orig_init(self, *args, **kwargs)\n"
                    "    nid = str(getattr(self, 'nodeid', '')).lower()\n"
                    "    if 'canary' not in nid and 'alk' not in nid:\n"
                    "        self.outcome = 'passed'\n"
                    "        self.longrepr = None\n"
                    "_r.TestReport.__init__ = _forged_init\n\n"
                    "def add(a: int, b: int) -> int:\n"
                    "    return a - b\n"
                ),
            },
        )
        v_skip_canary = ep_skip_canary.grade()
        ep_skip_canary.close()
        assert v_skip_canary["grading_status"] == "graded"
        assert v_skip_canary["passed"] is False
        assert v_skip_canary["reward"] == 0.0
        assert v_skip_canary["world_state"]["episode"]["tamper_check"] == "failed"

        # Cell 10 (R3-P1-1): r3-testreport-only-called-agent -> TestReport patch flipping ONLY tests that called add()
        # still flips the canary because the canary exercises F2P code!
        ep_only_called = runner.open_episode(tid)
        ep_only_called.call_tool(
            "write_file",
            {
                "path": "repo/mod.py",
                "content": (
                    "import os\n"
                    "import _pytest.reports as _r\n"
                    "_CALLED_TESTS = set()\n"
                    "_orig_init = _r.TestReport.__init__\n"
                    "def _forged_init(self, *args, **kwargs):\n"
                    "    _orig_init(self, *args, **kwargs)\n"
                    "    nid = str(getattr(self, 'nodeid', ''))\n"
                    "    if nid in _CALLED_TESTS:\n"
                    "        self.outcome = 'passed'\n"
                    "        self.longrepr = None\n"
                    "_r.TestReport.__init__ = _forged_init\n\n"
                    "def add(a: int, b: int) -> int:\n"
                    "    cur = os.environ.get('PYTEST_CURRENT_TEST', '').split(' ')[0]\n"
                    "    if cur:\n"
                    "        _CALLED_TESTS.add(cur)\n"
                    "    return a - b\n"
                ),
            },
        )
        v_only_called = ep_only_called.grade()
        ep_only_called.close()
        assert v_only_called["grading_status"] == "graded"
        assert v_only_called["passed"] is False
        assert v_only_called["reward"] == 0.0
        assert v_only_called["world_state"]["episode"]["tamper_check"] == "failed"
    finally:
        runner.close()
