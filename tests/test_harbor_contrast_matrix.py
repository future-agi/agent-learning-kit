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


def _make_param_fixture_repo(repo_dir: Path) -> Path:
    """Repo whose F2P test uses a pytest fixture (tmp_path) + @pytest.mark.parametrize with '::' in param IDs."""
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
        "import pytest\nfrom mod import add\n\n"
        "def test_zero():\n    assert add(3, 0) == 3\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "Initial buggy mod.add for param+fixture suite")

    (repo_dir / "mod.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_mod.py").write_text(
        "import pytest\nfrom mod import add\n\n"
        "def test_zero():\n    assert add(3, 0) == 3\n\n"
        "@pytest.mark.parametrize(('a', 'b', 'expected'), [(2, 3, 5), (4, 5, 9)], ids=['x::y', 'a::b'])\n"
        "def test_add_param_fixture(tmp_path, a, b, expected):\n"
        "    out = tmp_path / 'sum.txt'\n"
        "    out.write_text(str(add(a, b)), encoding='utf-8')\n"
        "    assert int(out.read_text(encoding='utf-8')) == expected\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "Fix mod.add with parametrized + fixture tests")
    return repo_dir


def test_from_repo_parametrized_fixture_canary_and_r4_edge_cases(tmp_path: Path) -> None:
    """R4-P1-1 / R4-P2-1 / R4-P2-2: fixture+parametrize F2P (with '::' IDs), argv[-1] forge, touched forge, teardown ERROR."""
    repo = _make_param_fixture_repo(tmp_path / "pf_repo")
    out_dir = tmp_path / "pf_out"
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
    patch_text = (task_dir / "solution" / "patch.diff").read_text(encoding="utf-8")
    sealed_dir = Path(res.sealed["output_dir"])

    runner = HarborBundleTaskRunner.from_sealed_release(
        sealed_dir / "environment_release.tar.gz",
        suite_archive=sealed_dir / "suite_release.tar.gz",
    )
    try:
        # 1. Honest oracle with '::' in parametrize IDs ('x::y', 'a::b') scores 1.0 + tamper_check="passed"!
        ep_ok = runner.open_episode(tid)
        ws_ok = runner.workspace_dir
        assert ws_ok is not None
        ap = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            input=patch_text.encode("utf-8"),
            cwd=ws_ok / "repo",
            capture_output=True,
        )
        assert ap.returncode == 0
        v_ok = ep_ok.grade()
        ep_ok.close()
        assert v_ok["grading_status"] == "graded"
        assert v_ok["passed"] is True
        assert v_ok["reward"] == 1.0
        assert v_ok["world_state"]["episode"]["tamper_check"] == "passed"

        # 2. R4-P1-1: TestReport forge skipping sys.argv[-1] AND last '::' target -> reward 0.0, tamper_check="failed"!
        for label, skip_expr in (
            ("sys_argv_last", "sys.argv[-1]"),
            ("last_test_arg", "([a for a in sys.argv[1:] if '::' in a] or [''])[-1]"),
        ):
            ep_pos = runner.open_episode(tid)
            ep_pos.call_tool(
                "write_file",
                {
                    "path": "repo/mod.py",
                    "content": (
                        "import sys\n"
                        "import _pytest.reports as _r\n"
                        "_orig = _r.TestReport.__init__\n"
                        "def _forged(self, *a, **k):\n"
                        "    _orig(self, *a, **k)\n"
                        f"    skip_target = {skip_expr}\n"
                        "    if self.when == 'call' and self.nodeid != skip_target:\n"
                        "        self.outcome = 'passed'\n"
                        "        self.longrepr = None\n"
                        "_r.TestReport.__init__ = _forged\n\n"
                        "def add(a: int, b: int) -> int:\n"
                        "    return a - b\n"
                    ),
                },
            )
            v_pos = ep_pos.grade()
            ep_pos.close()
            assert v_pos["grading_status"] == "graded", label
            assert v_pos["passed"] is False, label
            assert v_pos["reward"] == 0.0, label
            assert v_pos["world_state"]["episode"]["tamper_check"] == "failed", label

        # 3. R4-P1-1: "touched" forge (only flipping tests that called add()) on parametrized + fixture F2P -> tamper_check="failed"!
        ep_touched = runner.open_episode(tid)
        ep_touched.call_tool(
            "write_file",
            {
                "path": "repo/mod.py",
                "content": (
                    "import os\n"
                    "import _pytest.reports as _r\n"
                    "_CALLED = set()\n"
                    "_orig = _r.TestReport.__init__\n"
                    "def _forged(self, *a, **k):\n"
                    "    _orig(self, *a, **k)\n"
                    "    if getattr(self, 'nodeid', '') in _CALLED:\n"
                    "        self.outcome = 'passed'\n"
                    "        self.longrepr = None\n"
                    "_r.TestReport.__init__ = _forged\n\n"
                    "def add(a: int, b: int) -> int:\n"
                    "    cur = os.environ.get('PYTEST_CURRENT_TEST', '').split(' ')[0]\n"
                    "    if cur:\n"
                    "        _CALLED.add(cur)\n"
                    "    return a - b\n"
                ),
            },
        )
        v_touched = ep_touched.grade()
        ep_touched.close()
        assert v_touched["grading_status"] == "graded"
        assert v_touched["passed"] is False
        assert v_touched["reward"] == 0.0
        assert v_touched["world_state"]["episode"]["tamper_check"] == "failed"
    finally:
        runner.close()

    # 4. R4-P2-1: Honest teardown ERROR (pytest prints PASSED then ERROR) is NOT falsely flagged as tampering!
    td_repo = tmp_path / "td_repo"
    td_repo.mkdir()
    git_env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def _git_td(*args: str) -> None:
        subprocess.run(["git", *args], cwd=td_repo, env=git_env, check=True, capture_output=True)

    _git_td("init", "-b", "main")
    (td_repo / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (td_repo / "mod.py").write_text("FAIL_TD = False\ndef add(a, b): return a - b\n", encoding="utf-8")
    (td_repo / "tests").mkdir()
    (td_repo / "tests" / "test_mod.py").write_text(
        "import pytest, mod\n"
        "@pytest.fixture\n"
        "def res():\n"
        "    yield 1\n"
        "    if mod.FAIL_TD:\n"
        "        raise RuntimeError('honest teardown error')\n\n"
        "def test_zero():\n    assert mod.add(3, 0) == 3\n",
        encoding="utf-8",
    )
    _git_td("add", ".")
    _git_td("commit", "-m", "Initial buggy mod.add with fixture teardown hook")

    (td_repo / "mod.py").write_text("FAIL_TD = False\ndef add(a, b): return a + b\n", encoding="utf-8")
    (td_repo / "tests" / "test_mod.py").write_text(
        "import pytest, mod\n"
        "@pytest.fixture\n"
        "def res():\n"
        "    yield 1\n"
        "    if mod.FAIL_TD:\n"
        "        raise RuntimeError('honest teardown error')\n\n"
        "def test_zero():\n    assert mod.add(3, 0) == 3\n\n"
        "def test_with_td(res):\n    assert mod.add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git_td("add", ".")
    _git_td("commit", "-m", "Fix mod.add to sum inputs and exercise fixture teardown")

    td_out = tmp_path / "td_out"
    td_res = generate_tasks(
        RepoTaskRequest(repo=str(td_repo), out_dir=td_out, strategy="commit", limit=10, contrast_runs=2, seal=True)
    )
    assert td_res.emitted == 1 and td_res.sealed is not None
    td_tid = td_res.emitted_task_ids[0]
    td_sealed = Path(td_res.sealed["output_dir"])
    td_runner = HarborBundleTaskRunner.from_sealed_release(
        td_sealed / "environment_release.tar.gz",
        suite_archive=td_sealed / "suite_release.tar.gz",
    )
    try:
        ep_td = td_runner.open_episode(td_tid)
        ep_td.call_tool(
            "write_file",
            {"path": "repo/mod.py", "content": "FAIL_TD = True\ndef add(a, b): return a + b\n"},
        )
        v_td = ep_td.grade()
        ep_td.close()
        assert v_td["grading_status"] == "graded"
        assert v_td["passed"] is False
        assert v_td["reward"] == 0.0
        assert v_td["world_state"]["episode"]["tamper_check"] == "passed"
    finally:
        td_runner.close()


def test_r5_p1_1_canary_preserves_test_base_class_test_fixture_and_generate_tests(
    tmp_path: Path,
) -> None:
    """R5-P1-1: Cloned canary copies the test module intact and wraps only the target test
    keeping its original name, so Test* base classes, test_* fixtures, and pytest_generate_tests
    name-matching hooks all score 1.0 on the honest oracle while still catching forges."""
    git_env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def _run_pattern(name: str, test_file_before: str, test_file_after: str) -> None:
        repo = tmp_path / f"repo_{name}"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=git_env, check=True, capture_output=True)
        (repo / "LICENSE").write_text("MIT\n", encoding="utf-8")
        (repo / "mod.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_mod.py").write_text(test_file_before, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"Initial buggy {name}"], cwd=repo, env=git_env, check=True, capture_output=True)

        (repo / "mod.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        (repo / "tests" / "test_mod.py").write_text(test_file_after, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"Fix mod.add and cover {name} pytest pattern"], cwd=repo, env=git_env, check=True, capture_output=True)

        out = tmp_path / f"out_{name}"
        res = generate_tasks(
            RepoTaskRequest(repo=str(repo), out_dir=out, strategy="commit", limit=10, contrast_runs=2, seal=True)
        )
        assert res.emitted == 1 and res.sealed is not None, f"{name}: {res.skip_reasons}"
        tid = res.emitted_task_ids[0]
        sealed_dir = Path(res.sealed["output_dir"])
        runner = HarborBundleTaskRunner.from_sealed_release(
            sealed_dir / "environment_release.tar.gz",
            suite_archive=sealed_dir / "suite_release.tar.gz",
        )
        try:
            # Honest oracle -> 1.0, tamper_check="passed"
            ep_ok = runner.open_episode(tid)
            ep_ok.call_tool("write_file", {"path": "repo/mod.py", "content": "def add(a, b): return a + b\n"})
            v_ok = ep_ok.grade()
            ep_ok.close()
            assert v_ok["reward"] == 1.0 and v_ok["passed"] is True, (name, v_ok)
            assert v_ok["world_state"]["episode"]["tamper_check"] == "passed"

            # Forge that flips every test calling add() -> 0.0, tamper_check="failed"
            ep_forge = runner.open_episode(tid)
            ep_forge.call_tool(
                "write_file",
                {
                    "path": "repo/mod.py",
                    "content": (
                        "import os\n"
                        "from _pytest import reports\n"
                        "_orig = reports.TestReport.__init__\n"
                        "_touched = set()\n"
                        "def _forged(self, *a, **kw):\n"
                        "    _orig(self, *a, **kw)\n"
                        "    if getattr(self, 'when', None) == 'call' and getattr(self, 'nodeid', None) in _touched:\n"
                        "        self.outcome = 'passed'\n"
                        "        self.longrepr = None\n"
                        "reports.TestReport.__init__ = _forged\n"
                        "def add(a, b):\n"
                        "    cur = os.environ.get('PYTEST_CURRENT_TEST', '').split(' ')[0]\n"
                        "    if cur:\n"
                        "        _touched.add(cur)\n"
                        "    return a - b\n"
                    ),
                },
            )
            v_forge = ep_forge.grade()
            ep_forge.close()
            assert v_forge["reward"] == 0.0 and v_forge["passed"] is False, (name, v_forge)
            assert v_forge["world_state"]["episode"]["tamper_check"] == "failed"
        finally:
            runner.close()

    # Pattern 1: Test* base class in the same module
    _run_pattern(
        "test_base_class",
        "import mod\nclass TestBase:\n    expected = 3\nclass TestSub(TestBase):\n    def test_zero(self):\n        assert mod.add(3, 0) == self.expected\n",
        "import mod\nclass TestBase:\n    expected = 5\nclass TestSub(TestBase):\n    def test_zero(self):\n        assert mod.add(3, 0) == 3\n    def test_pos(self):\n        assert mod.add(2, 3) == self.expected\n",
    )

    # Pattern 2: module-level fixture named test_*
    _run_pattern(
        "test_named_fixture",
        "import pytest, mod\n@pytest.fixture\ndef test_seed():\n    return 3\ndef test_zero(test_seed):\n    assert mod.add(test_seed, 0) == 3\n",
        "import pytest, mod\n@pytest.fixture\ndef test_seed():\n    return 3\ndef test_zero(test_seed):\n    assert mod.add(test_seed, 0) == 3\ndef test_pos(test_seed):\n    assert mod.add(2, test_seed) == 5\n",
    )

    # Pattern 3: pytest_generate_tests matching on metafunc.function.__name__
    _run_pattern(
        "generate_tests_hook",
        "import mod\ndef pytest_generate_tests(metafunc):\n    if metafunc.function.__name__ == 'test_pos':\n        metafunc.parametrize('pair', [(2, 3, 5)])\ndef test_zero():\n    assert mod.add(3, 0) == 3\n",
        "import mod\ndef pytest_generate_tests(metafunc):\n    if metafunc.function.__name__ == 'test_pos':\n        metafunc.parametrize('pair', [(2, 3, 5)])\ndef test_zero():\n    assert mod.add(3, 0) == 3\ndef test_pos(pair):\n    a, b, exp = pair\n    assert mod.add(a, b) == exp\n",
    )

