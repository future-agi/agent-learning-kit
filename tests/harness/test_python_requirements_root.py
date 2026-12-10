"""Regression tests for monorepo subfolder requirements.txt ancestor build roots (A40)."""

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
    python_requirements_root,
    python_workspace_root,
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
        "--editable ../../..",
        "--editable=../../..",
        "../../..",
        "../../../[extra]",
        "pkg @ file:../../..",
        "pkg @ file://../../..#egg=mcp-agent  # inline comment",
        "mcp-agent @ \\\n  file://../../../",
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
        "--index-url https://pypi.org/simple\n",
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
        "mcp-agent @ file:///etc/passwd",
        "mcp-agent @ file://localhost/etc/passwd",
        "/etc/passwd",
        "-e /tmp/outside",
    ],
)
def test_escaping_or_absolute_requirements_paths_are_rejected(
    tmp_path: Path, bad_line: str
) -> None:
    repo, sub = _write_mcp_agent_repo(tmp_path / "repo", bad_line + "\n")
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_requirements_path_invalid"):
        python_requirements_root(repo, sub)


def test_symlink_targets_in_requirements_block_escape_and_allow_in_repo_links(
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

    # In-repo symlink for requirements.txt (`svc/requirements.txt -> ../reqs/prod.txt`) is allowed
    (repo / "reqs").mkdir()
    (repo / "reqs" / "prod.txt").write_text("requests\n", encoding="utf-8")
    (sub / "requirements.txt").unlink()
    (sub / "requirements.txt").symlink_to(repo / "reqs" / "prod.txt")
    assert python_requirements_root(repo, sub) == sub.resolve()

    # In-repo symlink inside component (`sub/vendor -> ../../pkgs`, `-e ./vendor/x`) is allowed
    (repo / "pkgs" / "x").mkdir(parents=True)
    (sub / "vendor").symlink_to(repo / "pkgs")
    (sub / "requirements.txt").unlink()
    (sub / "requirements.txt").write_text("-e ./vendor/x\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == sub.resolve()

    # In-repo symlink outside component widens cleanly to common parent inside source
    (repo / "real_pkg").mkdir()
    (repo / "alias_pkg").symlink_to(repo / "real_pkg")
    (sub / "requirements.txt").write_text("-e ../../alias_pkg\n", encoding="utf-8")
    assert python_requirements_root(repo, sub) == repo.resolve()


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
