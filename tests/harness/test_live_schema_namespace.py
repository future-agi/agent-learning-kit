"""Namespace isolation and fixed-user skip tests for live schema capture."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.source_schema import live
from fi.alk.harness.source_schema.live import (
    CaptureResult,
    MigrationTool,
    _tool_env,
    capture,
    namespace_argv,
)


def _unshare_available() -> bool:
    if not sys.platform.startswith("linux") or shutil.which("unshare") is None:
        return False
    probe = subprocess.run(
        ["unshare", "-r", "--net", "--mount", "true"],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


_REQUIRES_UNSHARE = pytest.mark.skipif(
    not _unshare_available(),
    reason="requires Linux unprivileged unshare -r --net --mount",
)


def _job() -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-ns",
            "run_id": "run-ns",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "src-ns"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": {"alk_features": {"live_schema": True}},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def test_namespace_argv_wraps_with_unshare_and_tmpfs_mounts() -> None:
    wrapped = namespace_argv([".venv/bin/python", "-m", "alembic", "upgrade", "heads"])
    assert wrapped[0].startswith("/")
    assert Path(wrapped[0]).name == "unshare"
    assert wrapped[1:6] == ["-r", "--net", "--mount", "--", "/bin/sh"]
    assert wrapped[6] == "-ec"
    assert "/mount -t tmpfs -o size=1m,mode=0755 none /run" in wrapped[7]
    assert "/mount -t tmpfs -o size=1m,mode=0755 none /home" in wrapped[7]
    assert "/mount -t tmpfs -o size=64m,mode=1777 none /tmp" in wrapped[7]
    assert wrapped[8] == "alk-migrate"
    assert wrapped[9:] == [".venv/bin/python", "-m", "alembic", "upgrade", "heads"]

    with pytest.raises(ValueError, match="non-empty"):
        namespace_argv([])


def test_namespace_argv_cannot_be_hijacked_by_path_unshare_or_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / ".venv" / "bin"
    fake_bin.mkdir(parents=True)
    marker = tmp_path / "hijacked"
    for name in ("unshare", "mount"):
        shim = fake_bin / name
        shim.write_text(
            f"#!/bin/sh\necho {name} >> {marker}\nexit 99\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)

    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    wrapped = namespace_argv([sys.executable, "-c", "print('clean')"])
    assert not Path(wrapped[0]).is_relative_to(fake_bin)
    assert str(fake_bin) not in wrapped[7]

    if _unshare_available():
        res = subprocess.run(
            wrapped,
            env={"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "clean"
        assert not marker.exists()


def test_run_tool_bounded_caps_stderr_and_discards_stdout(tmp_path: Path) -> None:
    rc, err = live._run_tool_bounded(
        subprocess.run,
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('X' * 1000000); "
            "sys.stderr.write('A' * 600000 + 'TAIL_MARKER'); sys.exit(2)",
        ],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout=30.0,
        user=os.getuid(),
        group=os.getgid(),
    )
    assert rc == 2
    assert len(err) <= live._MAX_TOOL_OUTPUT_BYTES
    assert err.endswith("TAIL_MARKER")


def test_fixed_user_mode_skips_code_tiers_without_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    (source / "alembic").mkdir(parents=True)
    (source / "alembic.ini").write_text(
        "[alembic]\nscript_location = alembic\n", encoding="utf-8"
    )
    authoring = tmp_path / "auth"
    authoring.mkdir()

    monkeypatch.setattr(live, "isolation_mode", lambda: IsolationMode.FIXED_USER)

    def _forbid_run(*_args, **_kwargs):
        raise AssertionError("fixed-user mode must never invoke code migration runner")

    result = capture(
        job=_job(),
        source=source,
        authoring=authoring,
        work=tmp_path / "work",
        run=_forbid_run,
    )
    assert result == CaptureResult("skipped", MigrationTool.ALEMBIC, "isolation")


def test_tool_env_injects_socket_url_and_placeholders_without_real_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-secret-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-real-secret")
    build_dir = tmp_path / "build"
    sock_dir = tmp_path / "sock"
    control = SourceProcess(
        name="agent",
        working_directory=".",
        user=ProcessUser.SVC_AGENT,
        build_commands=[],
        run_command=["python3", "app.py"],
        build_environment={
            "PYTHONUNBUFFERED": "1",
            "LD_PRELOAD": "/tmp/evil.so",
            "LD_AUDIT": "/tmp/evil_audit.so",
            "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
        },
    )
    contract = {
        "data_store": {"kind": "postgres", "configured_by": "PG_DSN"},
        "runtime": {
            "required_environment": {
                "agent": [
                    "DATABASE_URL",
                    "POSTGRES_URI",
                    "OPENAI_API_KEY",
                    "CUSTOM_TOKEN",
                    "LD_PRELOAD",
                ]
            }
        },
    }
    env = _tool_env(
        build_dir=build_dir,
        control=control,
        contract=contract,
        socket_dir=sock_dir,
        port=55432,
        password="scratch-password",
    )
    assert env["PGHOST"] == str(sock_dir)
    assert env["PGPORT"] == "55432"
    assert env["PGUSER"] == "alk_capture"
    assert env["PGPASSWORD"] == "scratch-password"
    assert env["PGDATABASE"] == "alk_capture"
    assert env["DATABASE_URL"].startswith(
        "postgresql://alk_capture:scratch-password@/alk_capture?host="
    )
    assert env["PG_DSN"] == env["DATABASE_URL"]
    assert env["POSTGRES_URI"] == env["DATABASE_URL"]
    assert env["OPENAI_API_KEY"] == "alk-placeholder"
    assert env["CUSTOM_TOKEN"] == "alk-placeholder"
    assert "ANTHROPIC_API_KEY" not in env
    assert "LD_PRELOAD" not in env
    assert "LD_AUDIT" not in env
    assert "DYLD_INSERT_LIBRARIES" not in env


@_REQUIRES_UNSHARE
def test_namespace_blocks_egress_hides_run_and_reaches_work_socket() -> None:
    # 1. Network egress to 1.1.1.1:53 must fail inside the network namespace.
    egress = subprocess.run(
        namespace_argv(
            [
                sys.executable,
                "-c",
                "import socket; s = socket.socket(); s.settimeout(2); s.connect(('1.1.1.1', 53))",
            ]
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert egress.returncode != 0

    # 2. /run/futureagi (and host /run contents) must not be visible under tmpfs.
    # Note: util-linux `mount` may create `/run/mount/utab` inside the fresh tmpfs for subsequent mounts.
    run_check = subprocess.run(
        namespace_argv(
            [
                sys.executable,
                "-c",
                (
                    "import os, sys; "
                    "entries = set(os.listdir('/run')); "
                    "sys.exit(0 if not os.path.exists('/run/futureagi') and entries <= {'mount'} else 1)"
                ),
            ]
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert run_check.returncode == 0, run_check.stderr

    # 3. A Unix socket placed outside /tmp (e.g. /var/tmp or /work) IS reachable across --net.
    base_dir = (
        Path("/work")
        if Path("/work").is_dir() and os.access("/work", os.W_OK)
        else Path("/var/tmp")
    )
    with tempfile.TemporaryDirectory(prefix="alk-ns-sock-", dir=base_dir) as work_dir:
        os.chmod(work_dir, 0o711)
        sock_dir = Path(work_dir) / "sock"
        sock_dir.mkdir(mode=0o711)
        sock_path = sock_dir / "test.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        os.chmod(sock_path, 0o777)
        srv.listen(1)

        received: list[bytes] = []

        def _accept() -> None:
            try:
                conn, _ = srv.accept()
                with conn:
                    received.append(conn.recv(64))
                    conn.sendall(b"pong")
            finally:
                srv.close()

        thread = threading.Thread(target=_accept, daemon=True)
        thread.start()
        probe = subprocess.run(
            namespace_argv(
                [
                    sys.executable,
                    "-c",
                    (
                        "import socket; s=socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); "
                        f"s.connect({str(sock_path)!r}); s.sendall(b'ping'); "
                        "assert s.recv(64) == b'pong'"
                    ),
                ]
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        thread.join(timeout=5)
        assert probe.returncode == 0, probe.stderr
        assert received == [b"ping"]
