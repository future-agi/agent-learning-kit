"""Regression tests for monorepo subfolder requirements.txt ancestor build roots."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import (
    _SOURCE_PROCESS_WRAPPER,
    BundleAuthorError,
    _plan_python,
    author_bundle_v2,
)
from fi.alk.harness.generated_runtime import (
    GeneratedRuntimeError,
    _context_path_excluded,
    _copy_sanitized_context,
    python_requirements_root,
    python_workspace_root,
    select_python_requirements,
)


def _write_mcp_agent_repo(root: Path, req_text: str) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "mcp-agent"\nversion = "0.1.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    sub = root / "examples" / "basic" / "mcp_basic_agent"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "requirements.txt").write_text(req_text, encoding="utf-8")
    (sub / "main.py").write_text(
        "def agent_callback(msg):\n    return msg\n",
        encoding="utf-8",
    )
    return root, sub


def test_mcp_agent_file_uri_widens_to_repo_root(tmp_path: Path) -> None:
    repo, sub = _write_mcp_agent_repo(
        tmp_path / "repo",
        "# Core framework dependency\n"
        "mcp-agent @ file://../../../  # Link to the local mcp-agent project root\n"
        "\n"
        "anthropic\n"
        "openai\n",
    )
    assert python_requirements_root(repo, sub) == repo.resolve()
    # python_workspace_root itself must NOT widen for non-workspace requirements.txt repos.
    assert python_workspace_root(repo, sub) == sub.resolve()


@pytest.mark.parametrize(
    "req_line",
    [
        "-e ../../..",
        "-e../../..",
        "-e=../../..",
        "--editable ../../..",
        "--editable=../../..",
        "../../..",
        "../../../[extra]",
        "pkg @ file:../../..",
        "pkg @ file://../../..#egg=mcp-agent  # inline comment",
        "mcp-agent @ file://../../../ --hash=sha256:0123456789abcdef",
        "mcp-agent @ file://../../../ --hash sha256:0123456789abcdef",
        'mcp-agent @ file://../../../ ; python_version >= "3.10" --hash=sha256:0123456789abcdef',
        "mcp-agent @ file://../../../ -C setting=1",
        "sub/../../../..",
        "mcp-agent @ \\\n  file://../../../",
        "# comment ending in backslash \\\n-e ../../..",
        "-f ../../../wheels",
        "-f../../../wheels",
        "--find-links ../../../wheels",
        "--find-links=../../../wheels",
        "--no-index -f ../../../wheels",
        "-i ../../../idx",
        "--index-url ../../../idx",
        "--pypi-url ../../../idx",
        "--extra-index-url file://../../../idx",
    ],
)
def test_relative_parent_requirement_variants_widen_to_repo_root(
    tmp_path: Path, req_line: str
) -> None:
    repo, sub = _write_mcp_agent_repo(tmp_path / "repo", req_line + "\n")
    assert python_requirements_root(repo, sub) == repo.resolve()


def test_plain_and_remote_requirements_keep_component_unchanged(tmp_path: Path) -> None:
    repo, sub = _write_mcp_agent_repo(
        tmp_path / "repo",
        "anthropic>=0.40\n"
        "https://example.com/pkg-0.1.0-py3-none-any.whl\n"
        "git+https://github.com/example/repo.git@main\n"
        "./local_pkg\n"
        "--index-url https://pypi.org/simple\n"
        "--extra-index-url /opt/simple\n"
        "-i file:///opt/simple\n"
        "-f /opt/wheels\n"
        "--require-hashes\n"
        "-r https://example.com/common.txt\n"
        "-f https://download.pytorch.org/whl/torch_stable.html\n",
    )
    assert python_requirements_root(repo, sub) == sub.resolve()


def test_sibling_package_widens_to_common_parent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shared = repo / "packages" / "shared"
    agent = repo / "packages" / "agent"
    shared.mkdir(parents=True)
    agent.mkdir(parents=True)
    (shared / "pyproject.toml").write_text('[project]\nname = "shared"\nversion = "0.1.0"\n')
    (agent / "requirements.txt").write_text("-e ../shared\n", encoding="utf-8")

    assert python_requirements_root(repo, agent) == (repo / "packages").resolve()


@pytest.mark.parametrize(
    "bad_line",
    [
        "mcp-agent @ file://../../../../",
        "-e ../../../..",
        "-e../../../../outside",
        "-r ../../../../outside.txt",
        "-c ../../../../outside.txt",
        "-f ../../../../outside",
        "mcp-agent @ file:///etc/passwd",
        "mcp-agent @ file://localhost/etc/passwd",
        "mcp-agent @ file://server/share/pkg",
        "/etc/passwd",
        "-e /tmp/outside",
        "sub/../../../../../outside",
        r"..\..\..\..\outside",
        r"C:\outside\pkg",
        r"\\server\share\pkg",
    ],
)
def test_escaping_or_absolute_requirements_paths_are_rejected(
    tmp_path: Path, bad_line: str
) -> None:
    repo, sub = _write_mcp_agent_repo(tmp_path / "repo", bad_line + "\n")
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_path_invalid"):
        python_requirements_root(repo, sub)


def test_symlink_targets_in_requirements_block_escape_and_widen_to_cover_resolved_targets(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "reqs.txt").write_text("requests\n", encoding="utf-8")
    repo = tmp_path / "repo"
    sub = repo / "examples" / "sub"
    sub.mkdir(parents=True)

    # Symlink escaping source root is rejected
    (repo / "escape_link").symlink_to(outside)
    (sub / "requirements.txt").write_text("-e ../../escape_link\n", encoding="utf-8")
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_path_invalid"):
        python_requirements_root(repo, sub)

    # requirements.txt itself symlinking outside source root is rejected
    (sub / "requirements.txt").unlink()
    (sub / "requirements.txt").symlink_to(outside / "reqs.txt")
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_path_invalid"):
        python_requirements_root(repo, sub)

    # In-repo symlink for requirements.txt (`sub/requirements.txt -> ../../reqs/prod.txt`)
    # widens to the common ancestor so staging does not fail with symlink_forbidden.
    (repo / "reqs").mkdir()
    (repo / "reqs" / "prod.txt").write_text("requests\n", encoding="utf-8")
    (sub / "requirements.txt").unlink()
    (sub / "requirements.txt").symlink_to(repo / "reqs" / "prod.txt")
    assert python_requirements_root(repo, sub) == repo.resolve()

    # In-component symlink (`sub/local_vendor -> sub/real_vendor`) keeps component unchanged
    (sub / "real_vendor" / "x").mkdir(parents=True)
    (sub / "local_vendor").symlink_to(sub / "real_vendor")
    (sub / "requirements.txt").unlink()
    (sub / "requirements.txt").write_text("-e ./local_vendor/x\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == sub.resolve()

    # In-repo symlink inside component pointing outside component (`sub/vendor -> ../../pkgs`)
    # widens to include the resolved target so staging succeeds.
    (repo / "pkgs" / "x").mkdir(parents=True)
    (sub / "vendor").symlink_to(repo / "pkgs")
    (sub / "requirements.txt").write_text("-e ./vendor/x\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == repo.resolve()

    # In-repo symlink outside component widens cleanly to common parent inside source
    (repo / "real_pkg").mkdir()
    (repo / "alias_pkg").symlink_to(repo / "real_pkg")
    (sub / "requirements.txt").write_text("-e ../../alias_pkg\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == repo.resolve()


def test_cross_folder_symlink_widens_to_resolved_ancestor_and_stages_cleanly(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    sub = repo / "a" / "sub"
    sub.mkdir(parents=True)
    real = repo / "b" / "real"
    real.mkdir(parents=True)
    (real / "pyproject.toml").write_text('[project]\nname = "real"\nversion = "0.1.0"\n')
    (repo / "a" / "link").symlink_to(real)
    (sub / "requirements.txt").write_text("-e ../link\n", encoding="utf-8")

    # Unresolved target sits in repo/a, resolved target sits in repo/b -> must widen to repo.
    widened = python_requirements_root(repo, sub)
    assert widened == repo.resolve()
    dest = tmp_path / "staged"
    dest.mkdir()
    _copy_sanitized_context(widened, dest)
    assert (dest / "a" / "link" / "pyproject.toml").is_file()


@pytest.mark.parametrize(
    "directive",
    [
        "-r ../../reqs/common.txt",
        "-r../../reqs/common.txt",
        "-r=../../reqs/common.txt",
        "--requirement ../../reqs/common.txt",
        "--requirement=../../reqs/common.txt",
        "-c ../../reqs/common.txt",
        "-c../../reqs/common.txt",
        "--constraint=../../reqs/common.txt",
    ],
)
def test_nested_requirement_and_constraint_directives_widen_root(
    tmp_path: Path, directive: str
) -> None:
    repo = tmp_path / "repo"
    sub = repo / "examples" / "app"
    sub.mkdir(parents=True)
    (repo / "reqs").mkdir()
    (repo / "reqs" / "common.txt").write_text("anthropic>=0.40\n", encoding="utf-8")
    (sub / "requirements.txt").write_text(directive + "\n", encoding="utf-8")

    assert python_requirements_root(repo, sub) == repo.resolve()


def test_nested_include_recursion_cycle_and_uv_resolution(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shared = repo / "shared"
    shared.mkdir(parents=True)
    (shared / "pyproject.toml").write_text(
        '[project]\nname = "shared"\nversion = "0.1.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    reqs = repo / "examples" / "reqs"
    reqs.mkdir(parents=True)
    sub = repo / "examples" / "app"
    sub.mkdir(parents=True)
    # Top-level points to sibling reqs/base.txt (common ancestor would only be repo/examples),
    # base.txt includes nested leaf.txt (relative to reqs/), and leaf.txt references ../../shared
    # (relative to component CWD, matching pip/uv) -> must widen all the way to repo.
    (sub / "requirements.txt").write_text("-r ../reqs/base.txt\n", encoding="utf-8")
    (reqs / "base.txt").write_text("-r leaf.txt\n", encoding="utf-8")
    (reqs / "leaf.txt").write_text("-e ../../shared\n", encoding="utf-8")

    widened = python_requirements_root(repo, sub)
    assert widened == repo.resolve()

    dest = tmp_path / "staged"
    dest.mkdir()
    _copy_sanitized_context(widened, dest)
    if shutil.which("uv"):
        proc = subprocess.run(
            ["uv", "pip", "compile", "requirements.txt"],
            cwd=dest / "examples" / "app",
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"

    # Cycles in nested -r includes terminate cleanly without infinite recursion.
    (reqs / "leaf.txt").write_text("-r base.txt\n-e ../../shared\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == repo.resolve()

    # Escaping requirement inside a nested -r file is rejected.
    (reqs / "leaf.txt").write_text("-e ../../../outside\n", encoding="utf-8")
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_path_invalid"):
        python_requirements_root(repo, sub)


def test_nested_include_depth_limit_is_enforced(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sub = repo / "app"
    sub.mkdir(parents=True)
    (sub / "requirements.txt").write_text("-r r0.txt\n", encoding="utf-8")
    for idx in range(20):
        (sub / f"r{idx}.txt").write_text(f"-r r{idx + 1}.txt\n", encoding="utf-8")
    (sub / "r20.txt").write_text("requests\n", encoding="utf-8")

    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_limit"):
        python_requirements_root(repo, sub)


def test_oversized_requirements_file_raises_limit_error(tmp_path: Path) -> None:
    repo, sub = _write_mcp_agent_repo(
        tmp_path / "repo",
        "# " + ("x" * (1024 * 1024 + 64)) + "\n-e ../../..\n",
    )
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_limit"):
        python_requirements_root(repo, sub)


def test_plan_python_widens_requirements_without_declared_version_and_with_run_folder(
    tmp_path: Path,
) -> None:
    repo, sub = _write_mcp_agent_repo(tmp_path / "repo", "-e ../../..\n")
    run_dir = sub / "app"
    run_dir.mkdir()
    (run_dir / "runner.py").write_text("print('ok')\n", encoding="utf-8")

    proc = _plan_python(
        repo,
        name="agent",
        root=sub,
        entry="runner.py",
        control=True,
        needs_secrets=True,
        version="",
        run_folder=run_dir,
    )
    assert proc.working_directory == "."
    assert proc.source_component == "examples/basic/mcp_basic_agent/app"
    assert proc.build_commands[-1] == ["ln", "-s", "examples/basic/mcp_basic_agent/.venv", ".venv"]
    # Without a declared version, pip install runs inside the wrapped subfolder.
    assert any(
        cmd[: len(_SOURCE_PROCESS_WRAPPER) + 1]
        == [*_SOURCE_PROCESS_WRAPPER, "examples/basic/mcp_basic_agent"]
        and "-m" in cmd
        and "pip" in cmd
        and "--requirement" in cmd
        for cmd in proc.build_commands[:-1]
    )
    # run_folder also gets its .venv link created inside the wrapped subfolder.
    assert [
        *_SOURCE_PROCESS_WRAPPER,
        "examples/basic/mcp_basic_agent",
        "ln",
        "-s",
        "../.venv",
        "app/.venv",
    ] in proc.build_commands


def test_widened_requirements_root_preserves_subfolder_context_excludes_on_name_collision(
    tmp_path: Path,
) -> None:
    from test_bundle_author_v2 import _authoring, _job

    repo, sub = _write_mcp_agent_repo(
        tmp_path / "repo",
        "mcp-agent @ file://../../../\n",
    )
    # Both repo root and subfolder have a `data/` directory; declaring `context_excludes: ["data"]`
    # must drop the subfolder copy and preserve the repo-root copy needed by the parent package.
    (repo / "data").mkdir()
    (repo / "data" / "keep.txt").write_text("parent package asset\n", encoding="utf-8")
    (sub / "data").mkdir()
    (sub / "data" / "drop.txt").write_text("subfolder excluded fixture\n", encoding="utf-8")

    authoring = _authoring(tmp_path / "auth")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "version": "3.12",
                    "execution": "native",
                    "source_subfolder": "examples/basic/mcp_basic_agent",
                    "workdir": "examples/basic/mcp_basic_agent",
                    "command": ["python", "main.py"],
                    "context_excludes": ["data"],
                    "interface": {
                        "kind": "callable",
                        "entrypoint": "main:agent_callback",
                    },
                },
                "data_store": {"kind": "none"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    bundle = tmp_path / "bundle"
    job = _job(connector="auto").model_copy(
        update={
            "source": _job(connector="auto").source.model_copy(
                update={"subfolder": "examples/basic/mcp_basic_agent"}
            )
        }
    )
    author_bundle_v2(source=repo, job=job, authoring=authoring, output=bundle)
    staged = bundle / "generated" / "source" / "agent"
    assert not (staged / "examples" / "basic" / "mcp_basic_agent" / "data").exists()
    assert (staged / "data" / "keep.txt").is_file()


def test_uv_workspace_keeps_repository_first_context_excludes_on_name_collision(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _package_process_sources,
        resolve_environment_plan,
    )
    from fi.alk.harness.contract import Runtime
    from test_bundle_author_v2 import _job

    source = tmp_path / "repo"
    app = source / "apps" / "chat"
    app.mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["apps/*"]\n', encoding="utf-8"
    )
    (source / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (app / "pyproject.toml").write_text(
        '[project]\nname = "chat-server"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (app / "server.py").write_text("print('ready')\n", encoding="utf-8")
    # Colliding path at both repository root (secret fixture) and workspace member:
    # uv workspaces must preserve repository-root-first precedence.
    (source / "docs").mkdir()
    (source / "docs" / "auth.md").write_text("sk-unreviewedFixtureValue1234567890")
    (app / "docs").mkdir()
    (app / "docs" / "auth.md").write_text("member public docs\n", encoding="utf-8")

    runtime = Runtime(
        language="python",
        execution="native",
        workdir="apps/chat",
        command=["python3", "server.py"],
        context_excludes=["docs/auth.md"],
    )
    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_runtime=runtime.model_dump()
    )
    output = tmp_path / "bundle"
    packaged = _package_process_sources(source, output, plan, runtime)
    agent = next(p for p in packaged.processes if p.name == packaged.control_service)
    staged = output / agent.working_directory
    assert not (staged / "docs" / "auth.md").exists()
    assert (staged / "apps" / "chat" / "docs" / "auth.md").is_file()


def test_missing_nested_include_is_rejected_without_widening(tmp_path: Path) -> None:
    repo, sub = _write_mcp_agent_repo(tmp_path / "repo", "-r ../../nope.txt\n")
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_path_invalid"):
        python_requirements_root(repo, sub)


def test_symlink_followed_by_dotdot_resolves_through_filesystem(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    repo = tmp_path / "repo"
    sub = repo / "a" / "sub"
    sub.mkdir(parents=True)
    (repo / "b" / "dir").mkdir(parents=True)
    (repo / "b" / "pkg").mkdir(parents=True)

    # In-repo symlink followed by `..` resolves through the symlink target (`repo/b/pkg`).
    (sub / "ln").symlink_to(repo / "b" / "dir")
    (sub / "requirements.txt").write_text("-e ./ln/../pkg\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == repo.resolve()

    # Symlink escaping repo followed by `..` is rejected even if lexical normpath would stay inside.
    (sub / "ln").unlink()
    (sub / "ln").symlink_to(outside / "nested")
    (sub / "requirements.txt").write_text("-e ./ln/../x\n", encoding="utf-8")
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_path_invalid"):
        python_requirements_root(repo, sub)


def test_percent_encoding_applies_to_file_uris_not_plain_paths(tmp_path: Path) -> None:
    repo, sub = _write_mcp_agent_repo(
        tmp_path / "repo",
        "mcp-agent @ file://%2e%2e/%2e%2e/%2e%2e/\n",
    )
    assert python_requirements_root(repo, sub) == repo.resolve()

    # Plain paths are not URL-decoded: `%2e%2e` is a literal name, not `..`.
    (sub / "requirements.txt").write_text("-e ./%2e%2e/pkg\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == sub.resolve()


def test_quoted_option_path_with_spaces_widens_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sub = repo / "examples" / "app"
    sub.mkdir(parents=True)
    reqs = repo / "reqs"
    reqs.mkdir()
    (reqs / "my constraints.txt").write_text("anthropic>=0.40\n", encoding="utf-8")
    (sub / "requirements.txt").write_text(
        "--constraint='../../reqs/my constraints.txt'\n", encoding="utf-8"
    )
    assert python_requirements_root(repo, sub) == repo.resolve()


@pytest.mark.parametrize("pattern", ["**/*.secret", "*.secret"])
def test_widened_requirements_root_glob_context_excludes_filter_entire_staged_tree(
    tmp_path: Path, pattern: str
) -> None:
    from test_bundle_author_v2 import _authoring, _job

    # Direct check that prefixed and chained `**/` globs match both direct children and nested paths.
    assert _context_path_excluded(
        Path("examples/basic/mcp_basic_agent/y.secret"),
        ("examples/basic/mcp_basic_agent/**/*.secret",),
    )
    assert _context_path_excluded(
        Path("examples/basic/mcp_basic_agent/nested/z.secret"),
        ("examples/basic/mcp_basic_agent/**/*.secret",),
    )
    assert _context_path_excluded(Path("a/foo/b/c/bar"), ("**/foo/**/bar",))
    assert _context_path_excluded(Path("a/x/b/y/w/z.txt"), ("a/**/b/**/*.txt",))

    repo, sub = _write_mcp_agent_repo(
        tmp_path / "repo",
        "mcp-agent @ file://../../../\n",
    )
    (repo / "notes.secret").write_text("root secret\n", encoding="utf-8")
    other = repo / "examples" / "other"
    other.mkdir(parents=True)
    (other / "x.secret").write_text("sibling secret\n", encoding="utf-8")
    (sub / "y.secret").write_text("subfolder direct secret\n", encoding="utf-8")
    (sub / "nested").mkdir()
    (sub / "nested" / "z.secret").write_text("subfolder nested secret\n", encoding="utf-8")

    authoring = _authoring(tmp_path / "auth")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "version": "3.12",
                    "execution": "native",
                    "source_subfolder": "examples/basic/mcp_basic_agent",
                    "workdir": "examples/basic/mcp_basic_agent",
                    "command": ["python", "main.py"],
                    "context_excludes": [pattern],
                    "interface": {
                        "kind": "callable",
                        "entrypoint": "main:agent_callback",
                    },
                },
                "data_store": {"kind": "none"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    bundle = tmp_path / "bundle"
    job = _job(connector="auto").model_copy(
        update={
            "source": _job(connector="auto").source.model_copy(
                update={"subfolder": "examples/basic/mcp_basic_agent"}
            )
        }
    )
    author_bundle_v2(source=repo, job=job, authoring=authoring, output=bundle)
    staged = bundle / "generated" / "source" / "agent"
    assert not (staged / "notes.secret").exists()
    assert not (staged / "examples" / "other" / "x.secret").exists()
    assert not (staged / "examples" / "basic" / "mcp_basic_agent" / "y.secret").exists()
    assert not (staged / "examples" / "basic" / "mcp_basic_agent" / "nested" / "z.secret").exists()
    assert (staged / "pyproject.toml").is_file()


def test_nested_index_option_resolves_against_component_and_invalid_utf8_in_comment_is_safe(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    sub = repo / "examples" / "app"
    sub.mkdir(parents=True)
    reqs = repo / "examples" / "reqs"
    reqs.mkdir(parents=True)
    (repo / "idx").mkdir()
    # `-i ../../idx` inside `examples/reqs/base.txt` resolves against CWD (`examples/app`),
    # widening cleanly to `repo`.
    (sub / "requirements.txt").write_text("-r ../reqs/base.txt\n", encoding="utf-8")
    (reqs / "base.txt").write_text("-i ../../idx\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == repo.resolve()

    # Shared walker decodes non-UTF-8 bytes in comments with replacement instead of crashing.
    (sub / "extra.txt").write_bytes(b"# caf\xe9\nrequests>=2.0\n")
    assert select_python_requirements(sub, ["extra.txt"]) == ("extra.txt",)


def test_plan_python_widens_requirements_context_and_wraps_build_commands(tmp_path: Path) -> None:
    repo, sub = _write_mcp_agent_repo(
        tmp_path / "repo",
        "mcp-agent @ file://../../../  # Link to local root\nanthropic\n",
    )
    proc = _plan_python(
        repo,
        name="agent",
        root=sub,
        entry="main.py",
        control=True,
        needs_secrets=True,
        version="3.12",
    )
    assert proc.working_directory == "."
    assert proc.source_component == "examples/basic/mcp_basic_agent"
    assert len(proc.build_commands) >= 3
    # Every build step except the final root .venv link runs inside the subfolder via wrapper.
    for cmd in proc.build_commands[:-1]:
        assert cmd[: len(_SOURCE_PROCESS_WRAPPER) + 1] == [
            *_SOURCE_PROCESS_WRAPPER,
            "examples/basic/mcp_basic_agent",
        ]
    install_cmds = [c for c in proc.build_commands if "--requirement" in c]
    assert len(install_cmds) == 1
    assert "requirements.txt" in install_cmds[0]
    # Root pyproject.toml must NOT have switched the lane to uv sync.
    assert not any("sync" in c for c in proc.build_commands)
    assert proc.build_commands[-1] == ["ln", "-s", "examples/basic/mcp_basic_agent/.venv", ".venv"]


def test_plan_python_rejects_escaping_requirement_as_bundle_author_error(tmp_path: Path) -> None:
    repo, sub = _write_mcp_agent_repo(tmp_path / "repo", "-e ../../../../outside\n")
    with pytest.raises(BundleAuthorError, match="generated_runtime_requirements_path_invalid"):
        _plan_python(
            repo,
            name="agent",
            root=sub,
            entry="main.py",
            control=True,
            needs_secrets=True,
            version="3.12",
        )


def test_author_bundle_stages_repo_root_drops_env_and_uv_resolves_parent_package(
    tmp_path: Path,
) -> None:
    from test_bundle_author_v2 import _authoring, _job

    repo, sub = _write_mcp_agent_repo(
        tmp_path / "repo",
        "mcp-agent @ file://../../../  # local root\n",
    )
    (repo / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")
    (sub / ".env").write_text("SUB_SECRET=hidden\n", encoding="utf-8")
    authoring = _authoring(tmp_path / "auth")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "version": "3.12",
                    "execution": "native",
                    "source_subfolder": "examples/basic/mcp_basic_agent",
                    "workdir": "examples/basic/mcp_basic_agent",
                    "command": ["python", "main.py"],
                    "interface": {
                        "kind": "callable",
                        "entrypoint": "main:agent_callback",
                    },
                },
                "data_store": {"kind": "none"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    bundle = tmp_path / "bundle"
    job = _job(connector="auto").model_copy(
        update={
            "source": _job(connector="auto").source.model_copy(
                update={"subfolder": "examples/basic/mcp_basic_agent"}
            )
        }
    )
    manifest = author_bundle_v2(source=repo, job=job, authoring=authoring, output=bundle)
    staged = bundle / "generated" / "source" / "agent"
    assert (staged / "pyproject.toml").is_file()
    assert (staged / "examples" / "basic" / "mcp_basic_agent" / "requirements.txt").is_file()
    assert not (staged / ".env").exists()
    assert not (staged / "examples" / "basic" / "mcp_basic_agent" / ".env").exists()

    agent = next(p for p in manifest.processes if p.name == "agent")
    assert agent.working_directory == "generated/source/agent"
    assert any(
        cmd[: len(_SOURCE_PROCESS_WRAPPER) + 1]
        == [*_SOURCE_PROCESS_WRAPPER, "examples/basic/mcp_basic_agent"]
        for cmd in agent.build_commands
    )

    # Real uv check against the staged tree when uv is available locally.
    if shutil.which("uv"):
        proc = subprocess.run(
            ["uv", "pip", "compile", "requirements.txt"],
            cwd=staged / "examples" / "basic" / "mcp_basic_agent",
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
