"""Per-user isolation: customer processes run as their own OS users, and nothing else does."""

from __future__ import annotations

import asyncio
import os
import pwd
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import hosted_authoring_entrypoint, hosted_entrypoint, privilege
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.privilege import IsolationMode, IsolationUnavailable
from fi.alk.harness.provider_lifecycle import (
    LifecycleInvocation,
    run_lifecycle_invocation,
)

_ALL = "00000000000000eb"  # chown, dac_override, fowner, kill, setgid, setuid


@pytest.fixture(autouse=True)
def _fixed_user_after_each_test(monkeypatch):
    monkeypatch.setattr(privilege, "_mode", IsolationMode.FIXED_USER)


@pytest.fixture
def per_user(monkeypatch):
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)


def _status(tmp_path: Path, capabilities: str) -> Path:
    path = tmp_path / "status"
    path.write_text(f"Name:\tpython\nCapEff:\t{capabilities}\n", encoding="utf-8")
    return path


def _hardlinks(tmp_path: Path, value: str = "1") -> Path:
    path = tmp_path / "protected_hardlinks"
    path.write_text(f"{value}\n", encoding="ascii")
    return path


# --- the mode ----------------------------------------------------------------------------------


def test_the_granted_capabilities_turn_on_per_user_isolation(tmp_path, monkeypatch):
    cleared, umasks, enabled = [], [], []
    monkeypatch.setattr(privilege, "_clear_ambient_capabilities", lambda: cleared.append(1))
    monkeypatch.setattr(privilege.os, "umask", lambda mask: umasks.append(mask) or 0o022)
    monkeypatch.setattr(privilege.containment, "enable", enabled.append)
    subtree = privilege.containment.Containment(tmp_path / "cgroup")

    mode = privilege.establish_isolation(
        {privilege.ISOLATION_ENV: "required"},
        status_path=_status(tmp_path, _ALL),
        protected_hardlinks=_hardlinks(tmp_path),
        contain=lambda: subtree,
    )

    assert mode is IsolationMode.PER_USER
    assert privilege.isolation_mode() is IsolationMode.PER_USER
    assert cleared == [1]  # no capability reaches a child
    assert umasks == [0o077]
    assert enabled == [subtree]  # every customer execution in a cgroup of its own


def test_per_user_isolation_never_changes_the_harness_s_own_user(tmp_path, monkeypatch):
    """Only the harness's children switch users. The harness keeps its own, so the files it writes privately (proofs
    under umask 077) stay readable to the sandbox user that packs and downloads them."""
    switched = []
    for name in ("setuid", "seteuid", "setreuid", "setresuid", "setgid", "setegid", "setregid", "setresgid"):
        monkeypatch.setattr(privilege.os, name, lambda *args, name=name: switched.append(name), raising=False)
    monkeypatch.setattr(privilege, "_clear_ambient_capabilities", lambda: None)
    monkeypatch.setattr(privilege.containment, "enable", lambda subtree: None)
    before = os.umask(0o022)
    try:
        mode = privilege.establish_isolation(
            {privilege.ISOLATION_ENV: "required"},
            status_path=_status(tmp_path, _ALL),
            protected_hardlinks=_hardlinks(tmp_path),
            contain=lambda: privilege.containment.Containment(tmp_path / "cgroup"),
        )
    finally:
        os.umask(before)
    assert mode is IsolationMode.PER_USER and switched == []


def test_a_required_isolation_without_containment_refuses_to_start(tmp_path, monkeypatch):
    monkeypatch.setattr(
        privilege, "_clear_ambient_capabilities", lambda: pytest.fail("isolation went on")
    )

    with pytest.raises(IsolationUnavailable, match="process_isolation_unavailable: .*cgroup"):
        privilege.establish_isolation(
            {privilege.ISOLATION_ENV: "required"},
            status_path=_status(tmp_path, _ALL),
            protected_hardlinks=_hardlinks(tmp_path),
            contain=lambda: None,
        )


def test_without_containment_or_a_request_it_runs_as_before_and_says_so(
    tmp_path, monkeypatch, caplog
):
    # A local Docker harness: the capabilities, but a read-only cgroupfs and no request.
    monkeypatch.setattr(
        privilege, "_clear_ambient_capabilities", lambda: pytest.fail("isolation went on")
    )
    monkeypatch.setattr(privilege.os, "umask", lambda mask: pytest.fail("umask changed"))

    mode = privilege.establish_isolation(
        {},
        status_path=_status(tmp_path, _ALL),
        protected_hardlinks=_hardlinks(tmp_path),
        contain=lambda: None,
    )

    assert mode is IsolationMode.FIXED_USER
    assert "per-user isolation is off: no writable cgroup" in caplog.text


@pytest.mark.parametrize("value", ["0", None], ids=["off", "unreadable"])
def test_a_required_isolation_where_a_user_can_hard_link_any_file_refuses_to_start(
    tmp_path, monkeypatch, value
):
    # The link-count checks before the harness acts on a user's file hold only with this on.
    monkeypatch.setattr(
        privilege, "_clear_ambient_capabilities", lambda: pytest.fail("isolation went on")
    )
    hardlinks = tmp_path / "absent" if value is None else _hardlinks(tmp_path, value)

    with pytest.raises(IsolationUnavailable, match="process_isolation_unavailable: .*hard-link"):
        privilege.establish_isolation(
            {privilege.ISOLATION_ENV: "required"},
            status_path=_status(tmp_path, _ALL),
            protected_hardlinks=hardlinks,
            contain=lambda: pytest.fail("a cgroup subtree was made"),
        )


def test_where_a_user_can_hard_link_any_file_it_runs_as_before_and_says_so(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(
        privilege, "_clear_ambient_capabilities", lambda: pytest.fail("isolation went on")
    )
    subtree = privilege.containment.Containment(tmp_path / "cgroup")

    mode = privilege.establish_isolation(
        {},
        status_path=_status(tmp_path, _ALL),
        protected_hardlinks=_hardlinks(tmp_path, "0"),
        contain=lambda: subtree,
    )

    assert mode is IsolationMode.FIXED_USER
    assert "fs.protected_hardlinks is not 1" in caplog.text


@pytest.mark.parametrize("capabilities", ["0000000000000000", "00000000000000c0"])
def test_without_the_grant_every_process_stays_the_harness_s_own_user(
    tmp_path, monkeypatch, capabilities
):
    monkeypatch.setattr(
        privilege, "_clear_ambient_capabilities", lambda: pytest.fail("cleared")
    )

    mode = privilege.establish_isolation({}, status_path=_status(tmp_path, capabilities))

    assert mode is IsolationMode.FIXED_USER


def test_no_proc_filesystem_is_fixed_user(tmp_path):
    assert (
        privilege.establish_isolation({}, status_path=tmp_path / "absent")
        is IsolationMode.FIXED_USER
    )


@pytest.mark.parametrize("capabilities", ["0000000000000000", "00000000000000c0"])
def test_a_required_isolation_without_the_capabilities_refuses_to_start(
    tmp_path, capabilities
):
    with pytest.raises(IsolationUnavailable, match="process_isolation_unavailable"):
        privilege.establish_isolation(
            {privilege.ISOLATION_ENV: "required"},
            status_path=_status(tmp_path, capabilities),
        )


@pytest.mark.parametrize(
    "entrypoint,argv",
    [
        (hosted_authoring_entrypoint.main, []),
        (hosted_entrypoint.main, ["job.json", "--source", "s", "--output", "o"]),
    ],
)
def test_an_entrypoint_that_cannot_isolate_exits_as_infrastructure(
    monkeypatch, capsys, entrypoint, argv
):
    def unavailable():
        raise IsolationUnavailable("process_isolation_unavailable: no capabilities")

    module = sys.modules[entrypoint.__module__]
    monkeypatch.setattr(module, "establish_isolation", unavailable)

    # 2, not 78 (a deterministic environment failure): the platform retries it as
    # infrastructure, within its attempt budget.
    assert entrypoint(argv) == 2
    assert "process_isolation_unavailable" in capsys.readouterr().err


# --- the declared-user seams -------------------------------------------------------------------


@pytest.mark.parametrize("worker", ["authored", "phase", "source_handler"])
def test_per_user_namespace_identity(worker, per_user, monkeypatch, tmp_path):
    from fi.alk.harness import isolated_process
    from fi.alk.harness.world import handler_host

    class LaunchCaptured(Exception):
        pass

    def capture(command, **kwargs):
        raise LaunchCaptured(command, kwargs)

    monkeypatch.setattr(handler_host, "_subordinate_id", lambda path: 165536)
    monkeypatch.setattr(handler_host.subprocess, "Popen", capture)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *args, **kw: capture(args, **kw))
    with pytest.raises(LaunchCaptured) as launch:
        if worker == "authored":
            handler_host.run_authored("", None, kind="setup", name="setup", mode="namespace")
        elif worker == "phase":
            asyncio.run(isolated_process.run_json_worker(
                "fi.alk.harness.phase_worker", {"world": {"kind": "hosted"}},
                environ={}, work_directory=tmp_path,
            ))
        else:
            handler_host.run_handler("", "tool", {}, None, mode="namespace", source_root=tmp_path)

    command, kwargs = launch.value.args
    assert "--no-new-privs" in command
    if worker == "source_handler":
        assert kwargs["user"] == kwargs["group"] == "svc-agent"
        assert kwargs["extra_groups"] == []
        assert "--map-root-user" in command
    else:
        assert "--map-users=0:165536:1" in command
        assert "--map-groups=0:165536:1" in command
        assert "--map-root-user" not in command
        assert not {"user", "group", "extra_groups", "preexec_fn"}.intersection(kwargs)


def test_a_declared_user_runs_with_no_groups_and_the_usual_umask(per_user, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        pr.containment, "run", lambda args, **kwargs: seen.update(kwargs) or "done"
    )

    assert pr.declared_user_run(["true"], user=2001, group=2001) == "done"

    assert seen["extra_groups"] == [] and seen["umask"] == 0o022
    assert (seen["user"], seen["group"]) == (2001, 2001)


def test_as_declared_user_grants_base_group_only_to_per_world_accounts(per_user, monkeypatch):
    def _pw(name: str, uid: int) -> pwd.struct_passwd:
        return pwd.struct_passwd((name, "x", uid, uid, "", f"/home/{name}", "/usr/sbin/nologin"))

    by_name = {
        "svc-control": _pw("svc-control", 2000),
        "svc-agent": _pw("svc-agent", 2001),
        "svc-tools": _pw("svc-tools", 2002),
        "svc-data": _pw("svc-data", 2003),
        "svc-door": _pw("svc-door", 2004),
        "svc-agent-0": _pw("svc-agent-0", 2100),
        "svc-tools-3": _pw("svc-tools-3", 2203),
        "svc-data-1": _pw("svc-data-1", 2301),
        "svc-door-7": _pw("svc-door-7", 2407),
        "svc-control-0": _pw("svc-control-0", 2500),
    }
    by_uid = {entry.pw_uid: entry for entry in by_name.values()}

    def _getpwuid(uid: int) -> pwd.struct_passwd:
        if uid in by_uid:
            return by_uid[uid]
        raise KeyError(uid)

    monkeypatch.setattr(pr.pwd, "getpwuid", _getpwuid)
    monkeypatch.setattr(pr, "default_user_resolver", lambda name: by_name.get(name))

    for world_uid, expected_base_gid in (
        (2100, 2001),
        (2203, 2002),
        (2301, 2003),
        (2407, 2004),
    ):
        kwargs = pr._as_declared_user({"user": world_uid, "group": world_uid})
        assert kwargs["extra_groups"] == [expected_base_gid]
        assert kwargs["group"] == world_uid
        assert kwargs["umask"] == 0o022

    # String username form works identically.
    assert pr._as_declared_user({"user": "svc-agent-0", "group": 2100})["extra_groups"] == [2001]

    # Base accounts, non-role accounts, and unknown UIDs get no supplementary groups.
    for uid in (2001, 2002, 2003, 2004, 2500, 99999):
        assert pr._as_declared_user({"user": uid, "group": uid})["extra_groups"] == []
    assert pr._as_declared_user({"user": "unknown-0", "group": 99999})["extra_groups"] == []


def test_without_isolation_the_seam_passes_its_arguments_through(monkeypatch):
    seen = {}
    monkeypatch.setattr(pr.containment, "run", lambda args, **kwargs: seen.update(kwargs))

    pr.declared_user_run(["true"], user=os.getuid(), group=os.getgid())

    # The fixed sandbox user cannot setgroups(); today's arguments stay exactly as they were.
    assert "extra_groups" not in seen and "umask" not in seen


@pytest.mark.parametrize(
    "launch",
    [
        lambda tmp_path: pr.declared_user_run(["true"]),
        lambda tmp_path: pr.declared_user_run(["true"], cwd=tmp_path, timeout=5),
        lambda tmp_path: pr.default_process_runner(
            ["true"], cwd=tmp_path, env={}, log_path=tmp_path / "process.log"
        ),
    ],
    ids=["sync_run", "build_step", "process_runner"],
)
def test_isolation_refuses_a_customer_process_without_a_declared_user(
    per_user, tmp_path, monkeypatch, launch
):
    monkeypatch.setattr(
        pr.subprocess, "Popen", lambda *a, **k: pytest.fail("a process was started")
    )
    monkeypatch.setattr(
        pr.subprocess, "run", lambda *a, **k: pytest.fail("a process was started")
    )

    with pytest.raises(pr.ProcessRuntimeError) as refused:
        launch(tmp_path)

    assert refused.value.code == "internal_undeclared_user"
    assert refused.value.domain is pr.FailureDomain.INFRASTRUCTURE


def test_the_sandbox_resolves_declared_users_only_under_isolation(monkeypatch):
    assert pr.hosted_user_resolution() == {
        "user_resolver": pr.fixed_sandbox_user_resolver,
        "require_declared_user": False,
    }
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)
    assert pr.hosted_user_resolution() == {
        "user_resolver": pr.default_user_resolver,
        "require_declared_user": True,
    }


# --- provider lifecycle: repository code, so the process's own user --------------------------


def _invocation(tmp_path: Path) -> LifecycleInvocation:
    return LifecycleInvocation(
        argv=("python", "provider_target.py"),
        cwd=tmp_path,
        environment={},
        output_path=tmp_path / "receipt.json",
        timeout_seconds=5,
    )


def test_a_lifecycle_command_runs_as_the_identity_it_is_given(tmp_path):
    seen = []

    def run(argv, **kwargs):
        seen.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    run_lifecycle_invocation(
        _invocation(tmp_path), log_path=tmp_path / "log", run=run, user=2001, group=2001
    )
    run_lifecycle_invocation(_invocation(tmp_path), log_path=tmp_path / "log", run=run)

    assert (seen[0]["user"], seen[0]["group"]) == (2001, 2001)
    assert "user" not in seen[1]  # no identity: today's call, unchanged


def test_the_lifecycle_user_owns_its_directory_and_what_it_holds(tmp_path, chown_path):
    lifecycle = tmp_path / "provider" / "w0"
    lifecycle.mkdir(parents=True)
    (lifecycle / "context.json").write_text("{}")
    # An output under nested folders the harness made with its private umask.
    (lifecycle / "receipts" / "deep").mkdir(parents=True)
    owned = []
    provider = object.__new__(pr.ProcessRuntimeProvider)
    provider._context = SimpleNamespace(
        user_resolver=lambda name: SimpleNamespace(pw_uid=2001, pw_gid=2001),
        require_declared_user=True,
        chown=lambda path, uid, gid, dir_fd=None: owned.append(
            (chown_path(path, dir_fd).name, uid, gid)
        ),
    )
    process = SimpleNamespace(name="agent", user=pr.ProcessUser.SVC_AGENT)

    assert provider._lifecycle_user(process, lifecycle) == (2001, 2001)
    assert sorted(owned) == [
        ("context.json", 2001, 2001),
        ("deep", 2001, 2001),
        ("receipts", 2001, 2001),
        ("w0", 2001, 2001),
    ]


# --- layout and record -------------------------------------------------------------------------


def test_a_declared_user_can_pass_through_to_its_own_trees_but_not_list_them(tmp_path):
    previous = os.umask(0o077)
    try:
        pr._open_for_declared_users(tmp_path / "work", worlds=2)
    finally:
        os.umask(previous)

    for relative in (
        "", "build", "worlds", "managed", "provider", "worlds/w0", "worlds/w1"
    ):
        mode = (tmp_path / "work" / relative).stat().st_mode & 0o777
        assert mode == 0o711, relative


def test_a_digest_rebuild_opens_the_directories_it_just_recreated(tmp_path, monkeypatch):
    work = tmp_path / "work"
    provider = object.__new__(pr.ProcessRuntimeProvider)
    provider._manifest = object()
    provider._bundle_digest = "old"
    provider._secrets_loaded = True
    provider._build_inputs_path = None

    def teardown(work_directory):
        for name in ("build", "worlds", "managed", "provider"):
            shutil.rmtree(work_directory / name, ignore_errors=True)

    class Stop(Exception):
        pass

    def stop(work_directory):
        raise Stop

    monkeypatch.setattr(pr, "isolation_mode", lambda: pr.IsolationMode.PER_USER)
    monkeypatch.setattr(pr, "_open_seed_files_for_declared_users", lambda *a: None)
    monkeypatch.setattr(provider, "_teardown_processes_and_directories", teardown, raising=False)
    monkeypatch.setattr(provider, "_verify_secret_refs_resolved", stop, raising=False)

    previous = os.umask(0o077)
    try:
        pr._open_for_declared_users(work, worlds=2)
        with pytest.raises(Stop):
            provider._provision_sync(
                SimpleNamespace(digest="new", seed=None, processes=[], runtime=SimpleNamespace(kind=None)),
                source=tmp_path,
                bundle_dir=tmp_path,
                work_directory=work,
                instances=2,
                require_declared_user=True,
            )
    finally:
        os.umask(previous)

    for relative in ("build", "worlds", "managed", "provider", "worlds/w0", "worlds/w1"):
        assert (work / relative).stat().st_mode & 0o777 == 0o711, relative


def test_a_store_s_user_can_read_its_declared_seed_files_and_nothing_else(tmp_path):
    bundle = tmp_path / "bundle"
    previous = os.umask(0o077)
    try:
        for relative in (
            "seed/source-schema.sql",
            "seed/world.sql",
            "db/v1/schema.sql",
            "seed/notes.txt",
            "scenarios/held-back/case.json",
            "manifest.json",
        ):
            (bundle / relative).parent.mkdir(parents=True, exist_ok=True)
            (bundle / relative).write_text("-- written by the harness\n")
        store = SimpleNamespace(
            migrations=["seed/source-schema.sql", "db/v1/schema.sql"],
            seed_files=["seed/world.sql", "seed/missing.sql"],
        )
        pr._open_seed_files_for_declared_users(
            SimpleNamespace(seed=SimpleNamespace(stores=[store])), bundle
        )
        pr._open_seed_files_for_declared_users(SimpleNamespace(seed=None), bundle)
    finally:
        os.umask(previous)

    def mode(relative: str) -> int:
        return (bundle / relative).stat().st_mode & 0o777

    for declared in ("seed/source-schema.sql", "seed/world.sql", "db/v1/schema.sql"):
        assert mode(declared) == 0o644, declared
    for passage in ("", "seed", "db", "db/v1"):
        assert mode(passage) == 0o711, passage
    # The held-back cases, and every file the manifest does not name, stay the harness's own.
    for private in ("scenarios", "scenarios/held-back"):
        assert mode(private) == 0o700, private
    for private in ("scenarios/held-back/case.json", "manifest.json", "seed/notes.txt"):
        assert mode(private) == 0o600, private


def test_per_user_provisioning_opens_the_seed_files_before_anything_runs(
    per_user, tmp_path, monkeypatch
):
    class Stop(Exception):
        pass

    opened = []

    def record(manifest, bundle_dir):
        opened.append((manifest, bundle_dir))
        raise Stop

    monkeypatch.setattr(pr, "_open_seed_files_for_declared_users", record)
    bundle = SimpleNamespace(
        digest="sha256:" + "0" * 64, seed=None, processes=[], runtime=SimpleNamespace(kind=None)
    )
    provider = object.__new__(pr.ProcessRuntimeProvider)

    with pytest.raises(Stop):
        provider._provision_sync(
            bundle,
            source=tmp_path / "source",
            bundle_dir=tmp_path / "bundle",
            work_directory=tmp_path / "work",
            instances=1,
            require_declared_user=True,
        )
    assert opened == [(bundle, tmp_path / "bundle")]


def test_the_build_record_names_the_isolation_mode(per_user):
    output = pr.BuildOutput(bundle_digest="sha256:" + "0" * 64, stores=[])

    assert output.to_json()["process_isolation"] == "per_user"


# --- the real boundary (Linux, as root: the hosted proof runs this) --------------------------


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="needs Linux and the capabilities to change users",
)
def test_a_declared_user_child_has_no_capabilities_and_cannot_read_a_held_back_case(
    per_user, tmp_path
):
    private = tmp_path / "bundle" / "scenarios"
    private.mkdir(parents=True)
    private.chmod(0o700)
    (private / "held.json").write_text("CANARY")
    (private / "held.json").chmod(0o600)
    tmp_path.chmod(0o711)
    nobody = pwd.getpwnam("nobody")

    done = pr.declared_user_run(
        [
            "sh",
            "-c",
            "grep -E 'CapEff|Groups' /proc/self/status; cat "
            f"{private / 'held.json'} || echo DENIED",
        ],
        user=nobody.pw_uid,
        group=nobody.pw_gid,
        capture_output=True,
        text=True,
        cwd="/",
    )

    assert "CANARY" not in done.stdout and "DENIED" in done.stdout
    assert "CapEff:\t0000000000000000" in done.stdout
    assert any(line.split() == ["Groups:"] for line in done.stdout.splitlines())


# The harness as an entrypoint starts it: isolation first, then each phase in a phase worker.
_WORKSPACE_PHASES = r"""
import asyncio, json, os, pwd, random, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fi.alk.harness import privilege
from fi.alk.harness.hosted_scheduler import _invoke
from fi.alk.harness.scenario_source import _compile_entry
from fi.alk.harness.world.handle import HostedWorld

try:
    mode = privilege.establish_isolation()
except privilege.IsolationUnavailable:
    mode = None
if mode is not privilege.IsolationMode.PER_USER:
    print("SKIP")
    sys.exit(0)


class Store:
    def dsn(self):
        return "postgresql://unused"

    def freeze(self):
        return "baseline"

    def restore(self, value):
        pass


agent = pwd.getpwnam("svc-agent")
root = Path(sys.argv[1])
root.mkdir(mode=0o700)
os.chown(root, agent.pw_uid, agent.pw_gid)
world = HostedWorld(
    Store(), 0, random.Random(0), {}, _validate_baseline=False,
    workspace_roots={"project": root},
)
phases = [
    ("setup", "def setup(world):\n    world.write_file('project', 'native.txt', 'from child')\n", world),
    # True only when the worker itself is refused the workspace and the harness reads it.
    ("ready", (
        "def ready(world):\n"
        "    import os\n"
        "    try:\n"
        f"        os.listdir({str(root)!r})\n"
        "    except (PermissionError, FileNotFoundError):\n"
        "        return world.read_file('project', 'native.txt') == 'from child'\n"
        "    return 'the phase worker opened the workspace itself'\n"
    ), world.read_only()),
    ("check", "def check(world):\n    return world.read_file('project', 'native.txt')\n", world.read_only()),
]
results = {}
for entry, source, handle in phases:
    fn = _compile_entry(source, label="workspace", entry=entry)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            results[entry] = asyncio.run(
                _invoke(fn, handle, timeout=60, phase=entry, executor=executor)
            )
    except Exception as exc:
        results[entry] = f"raised {type(exc).__name__}: {exc}"
written = root / "native.txt"
print(json.dumps({
    "results": results,
    "root_mode": oct(os.stat(root).st_mode & 0o777),
    "file_owner_is_agent": written.exists() and os.stat(written).st_uid == agent.pw_uid,
}))
"""


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() == 0,
    reason="needs Linux and the harness's own user holding the six capabilities",
)
def test_a_workspace_bundle_runs_setup_ready_and_check_under_per_user_isolation(tmp_path):
    import json
    import subprocess

    done = subprocess.run(
        [sys.executable, "-c", _WORKSPACE_PHASES, str(tmp_path / "workspace")],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if done.stdout.strip() == "SKIP":
        pytest.skip("per-user isolation is not available to this process")
    assert done.returncode == 0, done.stderr[-2000:]
    report = json.loads(done.stdout.strip().splitlines()[-1])

    # The workspace is the agent's, 0700: the phase worker cannot open it (ready), the harness
    # can, and what it writes stays the agent's.
    assert report["root_mode"] == "0o700"
    assert report["results"] == {"setup": None, "ready": True, "check": "from child"}
    assert report["file_owner_is_agent"]


def test_every_declared_process_user_exists_in_the_images_and_the_template_checks_it():
    """A bundle that declares a user the image lacks fails to spawn under per-user isolation, so each user the bundle
    may declare (the world's door's `svc-door` included) is made in both images and checked by the template build."""
    from fi.alk.harness.bundle_v2 import ProcessUser

    root = Path(__file__).resolve().parents[2]
    uids = {"svc-agent": 2001, "svc-tools": 2002, "svc-data": 2003, "svc-door": 2004}
    assert {one.value for one in ProcessUser} == set(uids)
    template = (root / "scripts" / "e2b-template.py").read_text()
    for image in ("Dockerfile.hosted", "Dockerfile.sandbox"):
        dockerfile = (root / image).read_text()
        for user, uid in uids.items():
            assert f"useradd --uid {uid} --gid {uid} --create-home --shell /usr/sbin/nologin {user}" in dockerfile
    for user, uid in uids.items():
        assert f'test "$(id -u {user})" = {uid}' in template


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write any file")
def test_the_agent_s_user_can_write_nothing_in_the_harness_s_own_source(tmp_path):
    import stat

    from fi.alk.harness.privilege import writable_harness_source

    source = tmp_path / "fi"
    (source / "alk" / "harness").mkdir(parents=True)
    (source / "alk" / "harness" / "checks.py").write_text("# the grader\n")
    (source / "evals").mkdir()
    # As unpacked by the user that runs it: every part writable, the grader among it.
    found = writable_harness_source([source])
    assert str(source / "alk" / "harness" / "checks.py") in found and str(source / "evals") in found

    for path in [*source.rglob("*"), source]:
        path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
    try:
        assert writable_harness_source([source]) == []
    finally:
        for path in [source, *source.rglob("*")]:
            path.chmod(stat.S_IMODE(path.stat().st_mode) | 0o200)


def test_the_template_refuses_a_harness_source_its_user_can_write():
    root = Path(__file__).resolve().parents[2]
    template = (root / "scripts" / "e2b-template.py").read_text()
    assert '"harness-source-read-only"' in template
    assert "writable_harness_source" in template and "sys.exit(1 if found else 0)" in template


def test_a_proposer_s_candidate_in_the_certify_sandbox_gets_no_author_credential_and_no_verifier_evidence(
    tmp_path, monkeypatch
):
    """The fix engine's code reaches a sandbox only as a candidate agent version, run as the agent's user in the certify
    sandbox, beside the authoring credentials and the suite's proofs. Its environment carries none of those
    credentials, and under per-user isolation every proof the certify writes (the reference's and controls' verdicts,
    the live results) is the harness's alone."""
    from fi.alk.harness import live_proof, prove_suite
    from fi.alk.harness.proofs import PROOFS, record_proof
    from fi.alk.harness.prove import Proof

    names = sorted(hosted_authoring_entrypoint._PASSTHROUGH | hosted_authoring_entrypoint._OBSERVABILITY_PASSTHROUGH)
    monkeypatch.setattr(os, "environ", {"PATH": "/usr/bin"})
    hosted_authoring_entrypoint._configure_generation_environment({name: f"author-{name}" for name in names})
    hosted_authoring_entrypoint._configure_observability_environment({name: f"author-{name}" for name in names})
    candidate = pr._allowlisted_ambient_env(dict(os.environ))
    assert not [name for name in candidate if candidate[name].startswith("author-")]

    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)
    before = os.umask(0o077)  # what establish_isolation sets under per-user isolation
    try:
        record_proof(tmp_path, "refund", Proof())
        live_proof.write_live(tmp_path, {"refund": {"with_solution": [], "controls": []}})
        prove_suite._write(tmp_path / "scenario-proofs.json", {})
    finally:
        os.umask(before)
    for name in (PROOFS, live_proof.LIVE_PROOFS, "scenario-proofs.json"):
        assert (tmp_path / name).stat().st_mode & 0o077 == 0, name


def _user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


@pytest.mark.skipif(
    os.geteuid() != 0 or not _user_exists("svc-agent"),
    reason="needs root and svc-agent user (isolation container)",
)
def test_agent_user_cannot_read_suite(per_user):
    import json
    import subprocess
    import tempfile
    from fi.alk.harness.bundle_v2 import ProcessUser

    with tempfile.TemporaryDirectory() as raw_tmp:
        root = Path(raw_tmp)
        os.chmod(root, 0o755)
        control_file = root / "readable.txt"
        control_file.write_text("ok", encoding="utf-8")
        os.chmod(control_file, 0o644)
        bundle = root / "bundle"
        files = [
            bundle / "suite" / "scenarios" / "x" / "scenario.json",
            bundle / "suite" / "scenarios" / "x" / "checks" / "c.py",
            bundle / "suite" / "scenarios" / "x" / "solution" / "s.json",
            bundle / "secrets.json",
        ]
        for path in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("secret", encoding="utf-8")

        control = pwd.getpwnam("svc-control") if _user_exists("svc-control") else pwd.getpwuid(os.getuid())
        for root_dir, _dirnames, filenames in os.walk(bundle):
            os.chown(root_dir, control.pw_uid, control.pw_gid)
            os.chmod(root_dir, 0o700)
            for name in filenames:
                p = Path(root_dir) / name
                os.chown(p, control.pw_uid, control.pw_gid)
                os.chmod(p, 0o600)

        agent = pwd.getpwnam(ProcessUser.SVC_AGENT.value)
        script = (
            "import json, os, sys\n"
            "control_file, bundle, parent_pid, *targets = sys.argv[1:]\n"
            "results = {'control': open(control_file).read()}\n"
            "for t in targets:\n"
            "    try:\n"
            "        open(t).read()\n"
            "        results[t] = 'read'\n"
            "    except PermissionError:\n"
            "        results[t] = 'PermissionError'\n"
            "try:\n"
            "    os.listdir(bundle)\n"
            "    results['listdir'] = 'read'\n"
            "except PermissionError:\n"
            "    results['listdir'] = 'PermissionError'\n"
            "try:\n"
            "    open(f'/proc/{parent_pid}/environ').read()\n"
            "    results['environ'] = 'read'\n"
            "except PermissionError:\n"
            "    results['environ'] = 'PermissionError'\n"
            "status = open('/proc/self/status').read()\n"
            "results['no_new_privs'] = next((l.split(':', 1)[1].strip() for l in status.splitlines() if l.startswith('NoNewPrivs:')), '')\n"
            "print(json.dumps(results))\n"
        )
        kwargs = pr._as_declared_user({"user": agent.pw_uid, "group": agent.pw_gid})
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                str(control_file),
                str(bundle),
                str(os.getpid()),
                *(str(f) for f in files),
            ],
            capture_output=True,
            text=True,
            **kwargs,
        )
        assert done.returncode == 0, done.stderr
        results = json.loads(done.stdout.strip())
        assert results["control"] == "ok"
        assert results["no_new_privs"] == "1"
        for f in files:
            assert results[str(f)] == "PermissionError"
        assert results["listdir"] == "PermissionError"
        assert results["environ"] == "PermissionError"


def test_as_declared_user_sets_no_new_privs_only_for_svc_agent(per_user, monkeypatch):
    called = []
    monkeypatch.setattr(privilege, "set_no_new_privs", lambda: called.append("no_new_privs"))
    agent_result = pr._as_declared_user(
        {"user": 2001, "group": 2001, "preexec_fn": lambda: called.append("existing")}
    )
    agent_result["preexec_fn"]()
    assert called == ["no_new_privs", "existing"]

    called.clear()
    tools_result = pr._as_declared_user({"user": 2002, "group": 2002})
    assert "preexec_fn" not in tools_result

    tools_with_preexec = pr._as_declared_user(
        {"user": 2002, "group": 2002, "preexec_fn": lambda: called.append("tools_existing")}
    )
    tools_with_preexec["preexec_fn"]()
    assert called == ["tools_existing"]


def test_desktop_and_browser_launchers_set_no_new_privs(monkeypatch):
    from fi.alk.harness import browser_door, desktop_door

    assert "prctl(38, 1, 0, 0, 0)" in browser_door._PIPE_EXEC_HELPER
    monkeypatch.setattr(desktop_door, "can_drop_privileges", lambda: True)
    session = desktop_door.DesktopSession.__new__(desktop_door.DesktopSession)
    session._uid = 2001
    session._gid = 2001
    assert session._popen_kwargs({})["preexec_fn"] is privilege.set_no_new_privs
    assert session._run_as_agent_kwargs({})["preexec_fn"] is privilege.set_no_new_privs


def test_a_sandbox_that_cannot_isolate_clears_ambient_capabilities_before_serving(monkeypatch):
    import uvicorn

    from fi.alk.harness import privilege, sandbox_server

    order: list[str] = []

    def unavailable():
        raise IsolationUnavailable("process_isolation_unavailable: no capabilities")

    monkeypatch.setattr(privilege, "establish_isolation", unavailable)
    monkeypatch.setattr(privilege, "drop_ambient_capabilities", lambda: order.append("drop") or True)
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: order.append("serve"))
    monkeypatch.setenv("ALK_SANDBOX_TOKEN", "t" * 32)
    monkeypatch.setenv("ALK_SANDBOX_HOST", "127.0.0.1")

    sandbox_server.main()

    assert order == ["drop", "serve"]


def test_dropping_ambient_capabilities_never_raises(monkeypatch):
    from fi.alk.harness import privilege

    def fails():
        raise IsolationUnavailable("process_isolation_unavailable: errno 1")

    monkeypatch.setattr(privilege, "_clear_ambient_capabilities", fails)
    monkeypatch.setattr(privilege.sys, "platform", "linux")
    assert privilege.drop_ambient_capabilities() is False


_REQUIRES_ISOLATION_CONTAINER = pytest.mark.skipif(
    os.geteuid() != 0 or not _user_exists("svc-agent") or not _user_exists("svc-control"),
    reason="requires root and svc-control/svc-agent users (hosted isolation container)",
)


def _run_as_svc_agent(script: str, *args: str) -> dict[str, object]:
    import json
    import subprocess

    agent = pwd.getpwnam("svc-agent")
    kwargs = pr._as_declared_user({"user": agent.pw_uid, "group": agent.pw_gid})
    done = subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        **kwargs,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip())


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    os.chown(root, uid, gid)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            os.chown(os.path.join(dirpath, name), uid, gid)
        for name in filenames:
            os.chown(os.path.join(dirpath, name), uid, gid)


@_REQUIRES_ISOLATION_CONTAINER
def test_agent_user_cannot_read_svc_control_environ(per_user):
    import subprocess

    control = pwd.getpwnam("svc-control")
    control_proc = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        user=control.pw_uid,
        group=control.pw_gid,
        env={"PATH": os.environ.get("PATH", "/usr/bin"), "ALK_CONTROL_SECRET": "control-only-secret"},
    )
    try:
        assert control_proc.stdout is not None
        assert control_proc.stdout.readline() == "ready\n"
        probe = (
            "import json, os, sys\n"
            "pid = int(sys.argv[1])\n"
            "out = {}\n"
            "try:\n"
            "    open(f'/proc/{pid}/environ').read()\n"
            "    out['environ'] = 'read'\n"
            "except PermissionError:\n"
            "    out['environ'] = 'PermissionError'\n"
            "try:\n"
            "    os.kill(pid, 0)\n"
            "    out['kill'] = 'allowed'\n"
            "except PermissionError:\n"
            "    out['kill'] = 'PermissionError'\n"
            "status = open('/proc/self/status').read()\n"
            "out['no_new_privs'] = next((l.split(':', 1)[1].strip() for l in status.splitlines() if l.startswith('NoNewPrivs:')), '')\n"
            "out['cap_eff'] = next((l.split(':', 1)[1].strip() for l in status.splitlines() if l.startswith('CapEff:')), '')\n"
            "print(json.dumps(out))\n"
        )
        results = _run_as_svc_agent(probe, str(control_proc.pid))
        assert results["environ"] == "PermissionError"
        assert results["kill"] == "PermissionError"
        assert results["no_new_privs"] == "1"
        assert results["cap_eff"] == "0000000000000000"
    finally:
        control_proc.terminate()
        control_proc.wait(timeout=5)


@_REQUIRES_ISOLATION_CONTAINER
def test_real_staging_layout_ownership_and_permissions(per_user):
    import uuid
    from fi.alk.harness import releases
    from fi.alk.harness.actors import ACTOR_RULES_FILE, ACTORS_FILE

    work_root = Path("/work")
    assert work_root.is_dir()
    control = pwd.getpwnam("svc-control")
    work_stat = work_root.stat()
    assert work_stat.st_uid == control.pw_uid
    assert (work_stat.st_mode & 0o777) == 0o755

    run_dir = work_root / f"iso-staging-{uuid.uuid4().hex[:8]}"
    try:
        source_dir = run_dir / "source"
        source_dir.mkdir(parents=True)
        agent_py = source_dir / "agent.py"
        agent_py.write_text("print('agent')\n", encoding="utf-8")

        bundle_dir = run_dir / "environment-bundle"
        checks_dir = bundle_dir / "suite" / "scenarios" / "s1" / "checks"
        verifier_dir = bundle_dir / "verifier"
        checks_dir.mkdir(parents=True)
        verifier_dir.mkdir(parents=True)
        check_file = checks_dir / "c.py"
        check_file.write_text("def check(): return 1.0\n", encoding="utf-8")
        verifier_file = verifier_dir / "v.py"
        verifier_file.write_text("SECRET = 'grader'\n", encoding="utf-8")
        actors = bundle_dir / ACTORS_FILE
        actors.write_text('{"actors": []}\n', encoding="utf-8")
        actor_rules = bundle_dir / ACTOR_RULES_FILE
        actor_rules.write_text('{"rules": []}\n', encoding="utf-8")

        os.chmod(run_dir, 0o755)
        os.chmod(source_dir, 0o755)
        os.chmod(agent_py, 0o644)
        os.chmod(bundle_dir, 0o755)
        hosted_entrypoint.close_actor_files(bundle_dir, chown=lambda p, u, g: os.chown(p, control.pw_uid, control.pw_gid))
        releases._restrict_tree_permissions(bundle_dir / "suite")
        releases._restrict_tree_permissions(verifier_dir)
        _chown_tree(run_dir, control.pw_uid, control.pw_gid)

        probe = (
            "import json, pathlib, sys\n"
            "work_root, agent_py, checks_dir, *blocked = sys.argv[1:]\n"
            "out = {'agent_py': pathlib.Path(agent_py).read_text(encoding='utf-8').strip()}\n"
            "for target in [str(pathlib.Path(work_root) / 'probe.txt'), str(pathlib.Path(checks_dir) / 'tamper.py')]:\n"
            "    try:\n"
            "        pathlib.Path(target).write_text('x', encoding='utf-8')\n"
            "        out[target] = 'wrote'\n"
            "    except PermissionError:\n"
            "        out[target] = 'PermissionError'\n"
            "for path in blocked:\n"
            "    try:\n"
            "        pathlib.Path(path).read_text(encoding='utf-8')\n"
            "        out[path] = 'read'\n"
            "    except PermissionError:\n"
            "        out[path] = 'PermissionError'\n"
            "print(json.dumps(out))\n"
        )
        blocked_paths = [str(actors), str(actor_rules), str(check_file), str(verifier_file)]
        results = _run_as_svc_agent(probe, str(work_root), str(agent_py), str(checks_dir), *blocked_paths)
        assert results["agent_py"] == "print('agent')"
        assert results[str(work_root / "probe.txt")] == "PermissionError"
        assert results[str(checks_dir / "tamper.py")] == "PermissionError"
        for path in blocked_paths:
            assert results[path] == "PermissionError"
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


@_REQUIRES_ISOLATION_CONTAINER
def test_rl_serve_loop_under_per_user_isolation(monkeypatch, per_user):
    import json
    import socket
    import subprocess
    import time
    import urllib.request
    import uuid
    from fi.alk.environments import designed, retail
    from fi.alk.harness import releases
    from fi.alk.harness.suite_splits import split_suite

    control = pwd.getpwnam("svc-control")
    run_dir = Path("/work") / f"iso-rl-{uuid.uuid4().hex[:8]}"
    server = None
    try:
        staged = run_dir / "staged"
        here = Path(retail.__file__).parent
        with monkeypatch.context() as m:
            m.setenv("ALK_HANDLER_ISOLATION", "in-process")
            designed.build_environment(here, staged / "environment")
            designed.build_suite(here, staged / "suite", staged / "environment")
        roster = dict(split_suite(staged / "suite"))
        os.chmod(run_dir, 0o755)
        os.chmod(staged, 0o755)
        releases._restrict_tree_permissions(staged / "suite")
        _chown_tree(run_dir, control.pw_uid, control.pw_gid)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        token = f"iso-rl-token-{uuid.uuid4().hex}"
        src_root = str(Path(__file__).resolve().parents[2] / "src")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin"),
            "HOME": control.pw_dir,
            "PYTHONPATH": src_root,
            "ALK_SANDBOX_HOST": "127.0.0.1",
            "ALK_SANDBOX_PORT": str(port),
            "ALK_SANDBOX_TOKEN": token,
            "ALK_SANDBOX_ROOT": str(run_dir),
            "ALK_SANDBOX_RL_SERVE": "1",
            privilege.ISOLATION_ENV: "required",
        }
        cmd = [
            "setpriv",
            f"--reuid={control.pw_uid}",
            f"--regid={control.pw_gid}",
            "--clear-groups",
            "--inh-caps=+chown,+dac_override,+fowner,+kill,+setgid,+setuid",
            "--ambient-caps=+chown,+dac_override,+fowner,+kill,+setgid,+setuid",
            sys.executable,
            "-m",
            "fi.alk.harness.sandbox_server",
        ]
        server = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        base_url = f"http://127.0.0.1:{port}"
        auth_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

        health = None
        for _ in range(50):
            if server.poll() is not None:
                out, err = server.communicate(timeout=2)
                pytest.fail(f"sandbox_server exited early ({server.returncode}):\n{out}\n{err}")
            try:
                with urllib.request.urlopen(f"{base_url}/health", timeout=1) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                break
            except Exception:
                time.sleep(0.1)
        assert health is not None, "sandbox_server /health did not become ready"
        assert health["isolation"] == "per_user", health

        serve_req = urllib.request.Request(
            f"{base_url}/rl/serve",
            data=json.dumps({"environment": "retail", "bundle_root": str(staged), "roster": roster}).encode("utf-8"),
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(serve_req, timeout=10) as resp:
            served = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert served["environment"] == "retail"
        assert served["tasks"] > 0

        list_req = urllib.request.Request(f"{base_url}/list_environments", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(list_req, timeout=5) as resp:
            envs = json.loads(resp.read().decode("utf-8"))
        assert "retail" in envs

        sess_req = urllib.request.Request(
            f"{base_url}/create_session",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(sess_req, timeout=5) as resp:
            sess_body = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "data:" in sess_body

        probe = (
            "import json, os, sys\n"
            "pid, suite_dir = int(sys.argv[1]), sys.argv[2]\n"
            "out = {}\n"
            "try:\n"
            "    open(f'/proc/{pid}/environ').read()\n"
            "    out['environ'] = 'read'\n"
            "except PermissionError:\n"
            "    out['environ'] = 'PermissionError'\n"
            "try:\n"
            "    os.kill(pid, 0)\n"
            "    out['kill'] = 'allowed'\n"
            "except PermissionError:\n"
            "    out['kill'] = 'PermissionError'\n"
            "try:\n"
            "    os.listdir(suite_dir)\n"
            "    out['suite'] = 'read'\n"
            "except PermissionError:\n"
            "    out['suite'] = 'PermissionError'\n"
            "status = open('/proc/self/status').read()\n"
            "out['no_new_privs'] = next((l.split(':', 1)[1].strip() for l in status.splitlines() if l.startswith('NoNewPrivs:')), '')\n"
            "out['cap_eff'] = next((l.split(':', 1)[1].strip() for l in status.splitlines() if l.startswith('CapEff:')), '')\n"
            "print(json.dumps(out))\n"
        )
        results = _run_as_svc_agent(probe, str(server.pid), str(staged / "suite"))
        assert results["environ"] == "PermissionError"
        assert results["kill"] == "PermissionError"
        assert results["suite"] == "PermissionError"
        assert results["no_new_privs"] == "1"
        assert results["cap_eff"] == "0000000000000000"
    finally:
        if server is not None and server.poll() is None:
            server.terminate()
            server.wait(timeout=5)
        shutil.rmtree(run_dir, ignore_errors=True)


@_REQUIRES_ISOLATION_CONTAINER
@pytest.mark.skipif(
    not all(
        _user_exists(name)
        for name in ("svc-agent-0", "svc-agent-1", "svc-tools-0", "svc-door-0")
    ),
    reason="requires per-world pool users (svc-agent-0/1, svc-tools-0, svc-door-0)",
)
def test_per_world_accounts_read_shared_build_trees_and_stay_isolated(per_user):
    import json
    import subprocess
    import uuid

    from fi.alk.harness import user_files
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    control = pwd.getpwnam("svc-control")
    run_dir = Path("/work") / f"iso-pool-share-{uuid.uuid4().hex[:8]}"
    previous_umask = os.umask(0o077)
    try:
        pr._open_for_declared_users(run_dir, worlds=2)

        # Go-rwx source trees mimicking Platform's `chmod -R go-rwx /work` under umask 077.
        source_root = run_dir / "source"
        (source_root / "py_agent").mkdir(parents=True, mode=0o700)
        (source_root / "py_agent" / "app.py").write_text("import sample_pkg\n", encoding="utf-8")
        (source_root / "node_agent").mkdir(parents=True, mode=0o700)
        (source_root / "node_agent" / "index.js").write_text(
            "require('demo-pkg');\n", encoding="utf-8"
        )
        (source_root / "world_door").mkdir(parents=True, mode=0o700)
        (source_root / "world_door" / "server.py").write_text(
            "DOOR_READY = True\n", encoding="utf-8"
        )
        for root_dir, dirnames, filenames in os.walk(source_root):
            os.chmod(root_dir, 0o700)
            for name in filenames:
                os.chmod(Path(root_dir) / name, 0o600)

        # Private svc-control files that no per-world account may ever read.
        secrets_file = run_dir / "secrets.json"
        secrets_file.write_text('{"API_KEY": "top-secret"}\n', encoding="utf-8")
        os.chmod(secrets_file, 0o600)
        os.chown(secrets_file, control.pw_uid, control.pw_gid)
        suite_dir = run_dir / "suite"
        suite_dir.mkdir(mode=0o700)
        (suite_dir / "case.json").write_text('{"secret": true}\n', encoding="utf-8")
        os.chmod(suite_dir / "case.json", 0o600)
        _chown_tree(suite_dir, control.pw_uid, control.pw_gid)

        build_root = run_dir / "build"

        # 1. Build Python agent (.venv created under umask 077 inside build tree, including a
        #    hard-linked uv-style package file and a hard-linked setuid binary).
        py_proc = SourceProcess(
            name="agent",
            user=ProcessUser.SVC_AGENT,
            working_directory="py_agent",
            build_commands=[
                [
                    sys.executable,
                    "-c",
                    (
                        "import os, pathlib; os.umask(0o077); "
                        "site = pathlib.Path('.venv/lib/site-packages/sample_pkg'); "
                        "site.mkdir(parents=True, mode=0o700); "
                        "(site / '__init__.py').write_text('from .linked import LINKED\\nVALUE = 42\\n'); "
                        "os.chmod(site / '__init__.py', 0o600); "
                        "uv_cache = pathlib.Path('.alk-runtime/cache/uv'); "
                        "uv_cache.mkdir(parents=True, mode=0o700); "
                        "cached = uv_cache / 'linked.py'; "
                        "cached.write_text('LINKED = 99\\n'); "
                        "os.chmod(cached, 0o600); "
                        "os.link(cached, site / 'linked.py'); "
                        "suid = pathlib.Path('.venv/suid_tool'); "
                        "suid.write_text('#!/bin/sh\\n'); "
                        "os.chmod(suid, 0o4770); "
                        "os.link(suid, uv_cache / 'suid_tool')"
                    ),
                ]
            ],
            run_command=[sys.executable, "app.py"],
            environment={},
        )
        py_build = pr.build_process_tree(
            py_proc,
            source_root=source_root,
            build_root=build_root,
            user_resolver=pr.default_user_resolver,
            require_declared_user=True,
        )
        # Hard-linked setuid binary must have setuid and group-write stripped.
        assert (py_build / ".venv" / "suid_tool").stat().st_mode & 0o6022 == 0

        # 2. Build Node agent (node_modules created owner-only inside build tree).
        node_proc = SourceProcess(
            name="node-agent",
            user=ProcessUser.SVC_AGENT,
            working_directory="node_agent",
            build_commands=[
                [
                    sys.executable,
                    "-c",
                    (
                        "import os, pathlib; os.umask(0o077); "
                        "mod = pathlib.Path('node_modules/demo-pkg'); "
                        "mod.mkdir(parents=True, mode=0o700); "
                        "(mod / 'index.js').write_text('module.exports = 7;\\n'); "
                        "os.chmod(mod / 'index.js', 0o600)"
                    ),
                ]
            ],
            run_command=["node", "index.js"],
            environment={},
        )
        node_build = pr.build_process_tree(
            node_proc,
            source_root=source_root,
            build_root=build_root,
            user_resolver=pr.default_user_resolver,
            require_declared_user=True,
        )

        # 3. Build world-door (no build commands; base-owned build tree).
        door_proc = SourceProcess(
            name="world-door",
            user=ProcessUser.SVC_DOOR,
            source_origin="bundle",
            working_directory="world_door",
            run_command=[sys.executable, "server.py"],
            environment={},
        )
        door_build = pr.build_process_tree(
            door_proc,
            source_root=source_root,
            build_root=build_root,
            user_resolver=pr.default_user_resolver,
            require_declared_user=True,
        )

        # 4. Build single-world svc-tools process and spawn via spawn_source_process to prove
        #    svc-tools-0 can write to its runtime XDG_CACHE_HOME and fallback HOME.
        (source_root / "tools_svc").mkdir(parents=True, mode=0o700)
        (source_root / "tools_svc" / "server.py").write_text("OK = True\n", encoding="utf-8")
        os.chmod(source_root / "tools_svc" / "server.py", 0o600)
        tools_proc = SourceProcess(
            name="tools-svc",
            user=ProcessUser.SVC_TOOLS,
            working_directory="tools_svc",
            build_commands=[
                [
                    sys.executable,
                    "-c",
                    (
                        "import os, pathlib; os.umask(0o077); "
                        "venv = pathlib.Path('.venv'); venv.mkdir(mode=0o700); "
                        "(venv / 'marker.txt').write_text('tools-venv'); "
                        "os.chmod(venv / 'marker.txt', 0o600)"
                    ),
                ]
            ],
            run_command=[sys.executable, "server.py"],
            environment={},
        )
        tools_build = pr.build_process_tree(
            tools_proc,
            source_root=source_root,
            build_root=build_root,
            user_resolver=pr.default_user_resolver,
            require_declared_user=True,
        )
        tools_spawn_captured: dict[str, object] = {}

        class _NoopHandle:
            pid = 1

            def is_running(self) -> bool:
                return True

            def captured_output(self) -> str:
                return ""

            def terminate(self) -> None:
                pass

            def interrupt(self) -> None:
                pass

            def wait(self, timeout: float) -> bool:
                return True

            def kill(self) -> None:
                pass

        def _capture_tools_runner(argv, *, cwd, env, log_path, user=None, group=None):
            tools_spawn_captured.update({"cwd": cwd, "env": dict(env), "user": user, "group": group})
            return _NoopHandle()

        pr.spawn_source_process(
            tools_proc,
            build_dir=tools_build,
            world_dir=run_dir / "worlds" / "w0" / "tools-svc",
            world_index=0,
            port_plan=pr.PortPlan(
                ordinals={"tools-svc": 0},
                job_shared=frozenset(),
                fixed_ports={},
                effective_instances=1,
                degraded_reason=None,
            ),
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=_capture_tools_runner,
            user_resolver=pr.default_user_resolver,
            require_declared_user=True,
        )

        # Prepare per-world private runtime copies with linked shared build outputs.
        world_runtimes: dict[tuple[str, int], Path] = {}
        for world_idx in (0, 1):
            pw = pwd.getpwnam(f"svc-agent-{world_idx}")
            for label, bdir in (("py", py_build), ("node", node_build)):
                wdir = run_dir / "worlds" / f"w{world_idx}" / label
                wdir.mkdir(parents=True, exist_ok=True)
                os.chown(wdir, pw.pw_uid, pw.pw_gid)
                os.chmod(wdir, 0o700)
                rdir = wdir / "runtime"
                user_files.copy_tree(
                    bdir, rdir, ignore=pr._IGNORED_GENERATED_SOURCE_DIRECTORIES
                )
                user_files.own_tree(rdir, uid=pw.pw_uid, gid=pw.pw_gid)
                pr._link_shared_build_outputs(bdir, rdir)
                world_runtimes[(label, world_idx)] = rdir
            marker = run_dir / "worlds" / f"w{world_idx}" / "py" / "private.txt"
            marker.write_text(f"world-{world_idx}-only\n", encoding="utf-8")
            os.chmod(marker, 0o600)
            os.chown(marker, pw.pw_uid, pw.pw_gid)

        def _run_as(username: str, script: str, *args: str) -> dict[str, object]:
            entry = pwd.getpwnam(username)
            kwargs = pr._as_declared_user({"user": entry.pw_uid, "group": entry.pw_gid})
            done = subprocess.run(
                [sys.executable, "-c", script, *args],
                capture_output=True,
                text=True,
                check=False,
                **kwargs,
            )
            assert done.returncode == 0, done.stderr
            return json.loads(done.stdout.strip())

        # Positive checks: svc-agent-0 and svc-agent-1 read through .venv (including hard-linked
        # uv-style files) & node_modules links.
        agent_probe = (
            "import json, pathlib, sys\n"
            "py_rt, node_rt = map(pathlib.Path, sys.argv[1:3])\n"
            "sys.path.insert(0, str(py_rt / '.venv' / 'lib' / 'site-packages'))\n"
            "import sample_pkg\n"
            "node_text = (node_rt / 'node_modules' / 'demo-pkg' / 'index.js').read_text().strip()\n"
            "print(json.dumps({'py_val': sample_pkg.VALUE, 'linked': sample_pkg.LINKED, 'node_text': node_text}))\n"
        )
        for world_idx in (0, 1):
            res = _run_as(
                f"svc-agent-{world_idx}",
                agent_probe,
                str(world_runtimes[("py", world_idx)]),
                str(world_runtimes[("node", world_idx)]),
            )
            assert res == {"py_val": 42, "linked": 99, "node_text": "module.exports = 7;"}

        # Positive check: svc-door-0 reads build/world-door/server.py directly.
        door_res = _run_as(
            "svc-door-0",
            "import json, pathlib, sys; print(json.dumps({'text': pathlib.Path(sys.argv[1]).read_text().strip()}))",
            str(door_build / "server.py"),
        )
        assert door_res == {"text": "DOOR_READY = True"}

        # Positive check: single-world svc-tools-0 can write to XDG_CACHE_HOME & HOME and read
        # its linked .venv via the base svc-tools group.
        tools_env = tools_spawn_captured["env"]
        assert isinstance(tools_env, dict)
        tools_cwd = tools_spawn_captured["cwd"]
        assert isinstance(tools_cwd, Path)
        tools_ok = _run_as(
            "svc-tools-0",
            (
                "import json, pathlib, sys\n"
                "cache_dir, home_dir, rt_dir = map(pathlib.Path, sys.argv[1:4])\n"
                "(cache_dir / 'uv-lock').write_text('ok')\n"
                "(home_dir / '.npmrc').write_text('ok')\n"
                "marker = (rt_dir / '.venv' / 'marker.txt').read_text().strip()\n"
                "print(json.dumps({'marker': marker, 'cache': True, 'home': True}))\n"
            ),
            tools_env["XDG_CACHE_HOME"],
            tools_env["HOME"],
            str(tools_cwd),
        )
        assert tools_ok == {"marker": "tools-venv", "cache": True, "home": True}

        # Negative checks: cross-role, write-to-shared, cross-world, and svc-control secrets/suite.
        neg_probe = (
            "import json, pathlib, sys\n"
            "read_targets = sys.argv[1:4]\n"
            "write_target = pathlib.Path(sys.argv[4])\n"
            "out = {}\n"
            "for target in read_targets:\n"
            "    try:\n"
            "        pathlib.Path(target).read_text()\n"
            "        out[target] = 'read'\n"
            "    except PermissionError:\n"
            "        out[target] = 'PermissionError'\n"
            "try:\n"
            "    write_target.write_text('tamper')\n"
            "    out['write_venv'] = 'wrote'\n"
            "except PermissionError:\n"
            "    out['write_venv'] = 'PermissionError'\n"
            "print(json.dumps(out))\n"
        )
        w1_private = run_dir / "worlds" / "w1" / "py" / "private.txt"
        agent0_neg = _run_as(
            "svc-agent-0",
            neg_probe,
            str(w1_private),
            str(secrets_file),
            str(suite_dir / "case.json"),
            str(world_runtimes[("py", 0)] / ".venv" / "tamper.txt"),
        )
        assert agent0_neg[str(w1_private)] == "PermissionError"
        assert agent0_neg[str(secrets_file)] == "PermissionError"
        assert agent0_neg[str(suite_dir / "case.json")] == "PermissionError"
        assert agent0_neg["write_venv"] == "PermissionError"

        tools0_neg = _run_as(
            "svc-tools-0",
            (
                "import json, pathlib, sys\n"
                "try:\n"
                "    pathlib.Path(sys.argv[1]).read_text()\n"
                "    out = 'read'\n"
                "except PermissionError:\n"
                "    out = 'PermissionError'\n"
                "print(json.dumps({'agent_build': out}))\n"
            ),
            str(py_build / "app.py"),
        )
        assert tools0_neg == {"agent_build": "PermissionError"}
    finally:
        os.umask(previous_umask)
        shutil.rmtree(run_dir, ignore_errors=True)


def test_bug25_runtime_isolation_oserror_preserves_redacted_detail_and_splits_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #25: spawn_source_process preserves redacted OSError detail and splits harness vs customer defects."""
    import errno

    from fi.alk.harness import runtime_files, user_files
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.job import FailureDomain

    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")
    world_dir = tmp_path / "worlds" / "w0" / "agent"
    process = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        run_command=["python", "app.py"],
        working_directory=".",
    )
    port_plan = pr.PortPlan(
        ordinals={},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )

    # 1. Harness/filesystem PermissionError -> spawn_failed + INFRASTRUCTURE + redacted detail.
    def _fail_perm(*_a, **_kw):
        raise PermissionError(
            errno.EACCES,
            "Permission denied (https://user:hunter2@host.example/repo)",
            str(world_dir / "runtime"),
        )

    monkeypatch.setattr(user_files, "copy_tree", _fail_perm)
    with pytest.raises(pr.ProcessRuntimeError) as perm_err:
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=world_dir,
            port_plan=port_plan,
            world_index=0,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            user_resolver=lambda _n: None,
            require_declared_user=False,
        )
    assert perm_err.value.code == "spawn_failed"
    assert perm_err.value.domain is FailureDomain.INFRASTRUCTURE
    assert any(
        d.code == "runtime_spawn_infrastructure_failed"
        for d in perm_err.value.diagnostics
    )
    assert "PermissionError" in str(perm_err.value)
    assert "hunter2" not in str(perm_err.value)

    # 2. Customer build-tree non-regular file (FIFO/socket) -> spawn_failed + AGENT.
    def _fail_fifo(*_a, **_kw):
        raise OSError(errno.EPERM, "not a folder, file or link", "bad.fifo")

    monkeypatch.setattr(user_files, "copy_tree", _fail_fifo)
    with pytest.raises(pr.ProcessRuntimeError) as fifo_err:
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=world_dir,
            port_plan=port_plan,
            world_index=0,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            user_resolver=lambda _n: None,
            require_declared_user=False,
        )
    assert fifo_err.value.code == "spawn_failed"
    assert fifo_err.value.domain is None
    assert fifo_err.value.diagnostics == ()
    assert "not a folder, file or link" in str(fifo_err.value)

    # 3. Harness OSError in prepare_runtime_environment -> spawn_failed + INFRASTRUCTURE.
    monkeypatch.undo()
    monkeypatch.setattr(
        runtime_files,
        "prepare_runtime_environment",
        lambda _dir: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device")),
    )
    with pytest.raises(pr.ProcessRuntimeError) as cache_err:
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=world_dir,
            port_plan=port_plan,
            world_index=0,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            user_resolver=lambda _n: None,
            require_declared_user=False,
        )
    assert cache_err.value.code == "spawn_failed"
    assert cache_err.value.domain is FailureDomain.INFRASTRUCTURE
    assert "No space left on device" in str(cache_err.value)

