"""Linux namespace proof: a package sent over stdin loads from `/tmp` with isolation intact."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from fi.alk.harness.world import handler_host

FIXTURE_PACKAGE_DIR = Path(__file__).parent / "fixtures" / "minimal_pkg"
RUNNER_SCRIPT = Path(__file__).parent / "linux_namespace" / "run.sh"
IN_CONTAINER_ENV = "ALK_NAMESPACE_IN_CONTAINER"

_PROBE_CHILD_PROGRAM = """
import importlib
import json
import os
import socket
import sys
from pathlib import Path

package_root = Path("/tmp/pkg")
first = json.loads(sys.stdin.readline())
for relative_path, content in first["files"].items():
    target = (package_root / relative_path).resolve()
    if not target.is_relative_to(package_root.resolve()):
        raise ValueError(f"path escapes package root: {relative_path}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

sys.path.insert(0, str(package_root))
package = importlib.import_module("minimal_pkg")
computed = package.add_and_tag(20, 22)

tmp_stat = os.statvfs("/tmp")
tmp_bytes = tmp_stat.f_blocks * tmp_stat.f_frsize
probe_blob = Path("/tmp/size_probe.bin")
probe_blob.write_bytes(b"x" * (2 * 1024 * 1024))
wrote_two_mib = probe_blob.stat().st_size == 2 * 1024 * 1024
probe_blob.unlink()

work_entries = sorted(os.listdir("/work")) if os.path.isdir("/work") else None
work_open_errors = {}
for path in first["work_probes"]:
    try:
        with open(path, "rb") as handle:
            handle.read(64)
        work_open_errors[path] = None
    except OSError as exc:
        work_open_errors[path] = type(exc).__name__

host_tmp_error = None
try:
    with open(first["host_tmp_probe"], "rb") as handle:
        handle.read(64)
except OSError as exc:
    host_tmp_error = type(exc).__name__

socket_errors = {}
for label, host, port in first["socket_probes"]:
    probe_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe_socket.settimeout(1.0)
    try:
        probe_socket.connect((host, port))
        socket_errors[label] = None
    except OSError as exc:
        socket_errors[label] = type(exc).__name__
    finally:
        probe_socket.close()

parent_pid = first["parent_pid"]
proc_errors = {}
for name in ("environ", "mem"):
    try:
        with open(f"/proc/{parent_pid}/{name}", "rb") as handle:
            handle.read(64)
        proc_errors[name] = None
    except OSError as exc:
        proc_errors[name] = type(exc).__name__
try:
    os.listdir(f"/proc/{parent_pid}/fd")
    proc_errors["fd"] = None
except OSError as exc:
    proc_errors["fd"] = type(exc).__name__

no_new_privs = None
for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
    if line.startswith("NoNewPrivs:"):
        no_new_privs = line.split(":", 1)[1].strip()
        break

uid_map_fields = Path("/proc/self/uid_map").read_text(encoding="utf-8").strip().split()
uid_map_outer_uid = int(uid_map_fields[1]) if len(uid_map_fields) >= 2 else None

reply = {
    "module_file": package.__file__,
    "computed": computed,
    "tmp_bytes": tmp_bytes,
    "wrote_two_mib": wrote_two_mib,
    "work_entries": work_entries,
    "work_open_errors": work_open_errors,
    "host_tmp_error": host_tmp_error,
    "socket_errors": socket_errors,
    "proc_errors": proc_errors,
    "canary_env": os.environ.get("ALK_NAMESPACE_TEST_CANARY"),
    "no_new_privs": no_new_privs,
    "uid_map_outer_uid": uid_map_outer_uid,
}
sys.stdout.write(json.dumps(reply) + "\\n")
sys.stdout.flush()
""".strip()


def _load_fixture_files(package_dir: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(package_dir.rglob("*.py")):
        relative_path = path.relative_to(package_dir.parent).as_posix()
        files[relative_path] = path.read_text(encoding="utf-8")
    return files


def _run_proof_in_throwaway_container() -> None:
    completed = subprocess.run(
        ["bash", str(RUNNER_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    output = f"{completed.stdout}\n{completed.stderr}".strip()
    assert completed.returncode == 0, (
        f"namespace container proof failed (exit {completed.returncode}):\n{output}"
    )
    assert "1 passed" in completed.stdout, (
        f"expected container pytest to run and pass the namespace proof:\n{output}"
    )
    assert "skipped" not in completed.stdout, (
        f"container pytest unexpectedly skipped tests:\n{output}"
    )


def _run_direct_namespace_proof(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "namespace")
    monkeypatch.setenv("ALK_NAMESPACE_TEST_CANARY", "parent-secret-canary")
    mode = handler_host.isolation_mode()
    assert mode == "namespace"

    expected_subordinate_uid = handler_host._subordinate_id(handler_host._SUBUID)
    host_tmp_canary = tmp_path / "host-secret.txt"
    host_tmp_canary.write_text("host-tmp-secret", encoding="utf-8")

    work_dir = Path("/work")
    assert work_dir.is_dir(), "/work must exist to prove /work isolation"
    assert os.access(work_dir, os.W_OK), "/work must be writable to plant a host canary"
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="alk-ns-canary-", dir=work_dir, delete=False
    )
    try:
        handle.write("host-work-secret")
    finally:
        handle.close()
    created_work_canary = Path(handle.name)
    work_probes = ["/work", "/work/host-canary.txt", str(created_work_canary)]

    accepted_connections: list[tuple[str, int]] = []
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(2.0)
    _, bound_port = listener.getsockname()

    def _accept_once() -> None:
        try:
            connection, address = listener.accept()
            accepted_connections.append(address)
            connection.close()
        except OSError:
            pass

    server_thread = threading.Thread(target=_accept_once, daemon=True)
    server_thread.start()

    child = handler_host._Child(
        mode,
        program=_PROBE_CHILD_PROGRAM,
        tmp_size="64m",
    )
    try:
        child.send(
            {
                "files": _load_fixture_files(FIXTURE_PACKAGE_DIR),
                "work_probes": work_probes,
                "host_tmp_probe": str(host_tmp_canary),
                "socket_probes": [
                    ["loopback", "127.0.0.1", bound_port],
                    ["external", "1.1.1.1", 53],
                ],
                "parent_pid": os.getpid(),
            }
        )
        reply = child.receive(time.monotonic() + 30.0)
    finally:
        child.close()
        listener.close()
        server_thread.join(timeout=3.0)
        created_work_canary.unlink(missing_ok=True)

    assert Path(reply["module_file"]).is_relative_to(Path("/tmp/pkg"))
    assert reply["computed"] == {"sum": 42, "package": "minimal_pkg"}
    assert reply["tmp_bytes"] >= 64 * 1024 * 1024
    assert reply["wrote_two_mib"] is True

    assert reply["work_entries"] == []
    for probe_path in work_probes:
        assert reply["work_open_errors"][probe_path] is not None, (
            f"child unexpectedly opened {probe_path}"
        )
    assert reply["work_open_errors"][str(created_work_canary)] == "FileNotFoundError"
    assert reply["host_tmp_error"] == "FileNotFoundError"

    assert reply["socket_errors"]["loopback"] is not None
    assert reply["socket_errors"]["external"] is not None
    assert accepted_connections == []

    assert reply["proc_errors"]["environ"] == "PermissionError"
    assert reply["proc_errors"]["mem"] == "PermissionError"
    assert reply["proc_errors"]["fd"] == "PermissionError"
    assert reply["canary_env"] is None
    assert reply["no_new_privs"] == "1"
    assert reply["uid_map_outer_uid"] == expected_subordinate_uid
    assert reply["uid_map_outer_uid"] != os.getuid()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux user/mount/network namespace test")
def test_namespace_child_loads_package_in_tmp_and_enforces_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if os.environ.get(IN_CONTAINER_ENV) == "1":
        _run_direct_namespace_proof(monkeypatch, tmp_path)
    else:
        _run_proof_in_throwaway_container()
