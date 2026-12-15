"""Per-world OS user pool isolation tests."""

from __future__ import annotations

import pwd
from pathlib import Path

from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_v2 import (
    ManagedEngine,
    ManagedProcess,
    ProcessUser,
    SourceProcess,
)


def _fake_passwd(name: str, uid: int) -> pwd.struct_passwd:
    return pwd.struct_passwd((name, "x", uid, uid, "", f"/home/{name}", "/usr/sbin/nologin"))


def _pool_resolver(username: str) -> pwd.struct_passwd | None:
    entries = {
        "svc-agent": _fake_passwd("svc-agent", 2001),
        "svc-tools": _fake_passwd("svc-tools", 2002),
        "svc-data": _fake_passwd("svc-data", 2003),
        "svc-door": _fake_passwd("svc-door", 2004),
        "svc-agent-0": _fake_passwd("svc-agent-0", 2100),
        "svc-agent-1": _fake_passwd("svc-agent-1", 2101),
        "svc-tools-0": _fake_passwd("svc-tools-0", 2200),
        "svc-tools-1": _fake_passwd("svc-tools-1", 2201),
        "svc-data-0": _fake_passwd("svc-data-0", 2300),
        "svc-data-1": _fake_passwd("svc-data-1", 2301),
    }
    return entries.get(username)


class _FakeHandle:
    pid = 4242

    def exit_code(self) -> int | None:
        return None

    def terminate(self, *, timeout: float = 5.0) -> None:
        pass


def test_world_process_username_formats_pooled_and_base_names() -> None:
    assert pr.world_process_username(ProcessUser.SVC_AGENT, 0) == "svc-agent-0"
    assert pr.world_process_username(ProcessUser.SVC_TOOLS, 3) == "svc-tools-3"
    assert pr.world_process_username(ProcessUser.SVC_DATA, None) == "svc-data"


def test_spawn_source_process_isolates_worlds_with_distinct_pool_uids(tmp_path: Path) -> None:
    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")

    process = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        run_command=["python3", "app.py"],
        environment={},
    )
    port_plan = pr.PortPlan(ordinals={"agent": 0}, job_shared=frozenset(), fixed_ports={}, effective_instances=2, degraded_reason=None)

    spawned_users: dict[int, tuple[int | None, int | None]] = {}
    chowned: dict[int, list[tuple[Path, int, int]]] = {0: [], 1: []}

    for world_idx in (0, 1):
        world_dir = tmp_path / f"w{world_idx}" / "agent"

        def _runner(argv, *, cwd, env, log_path, user=None, group=None, _w=world_idx):
            spawned_users[_w] = (user, group)
            return _FakeHandle()

        def _chown(path, uid, gid, *, dir_fd=None, _w=world_idx):
            chowned[_w].append((Path(path), uid, gid))

        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=world_dir,
            world_index=world_idx,
            port_plan=port_plan,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=_runner,
            user_resolver=_pool_resolver,
            require_declared_user=True,
            chown=_chown,
        )

    assert spawned_users[0] == (2100, 2100)
    assert spawned_users[1] == (2101, 2101)
    assert spawned_users[0] != spawned_users[1]
    assert any(uid == 2100 and gid == 2100 for _, uid, gid in chowned[0])
    assert any(uid == 2101 and gid == 2101 for _, uid, gid in chowned[1])


def test_spawn_managed_process_uses_per_world_pool_uid_for_non_shared_store(tmp_path: Path) -> None:
    process = ManagedProcess(
        name="cache",
        engine=ManagedEngine.REDIS,
        version="7",
        user=ProcessUser.SVC_DATA,
    )
    spawned: dict[int | None, tuple[int | None, int | None]] = {}

    for world_idx in (None, 0, 1):
        data_dir = tmp_path / f"redis-{world_idx}"

        def _runner(argv, *, cwd, env, log_path, user=None, group=None, _w=world_idx):
            spawned[_w] = (user, group)
            return _FakeHandle()

        pr.spawn_managed_process(
            process,
            port=15300 + (0 if world_idx is None else world_idx + 1),
            data_dir=data_dir,
            credentials=None,
            runner=_runner,
            user_resolver=_pool_resolver,
            require_declared_user=True,
            chown=lambda path, uid, gid, *, dir_fd=None: None,
            world_index=world_idx,
        )

    assert spawned[None] == (2003, 2003)
    assert spawned[0] == (2300, 2300)
    assert spawned[1] == (2301, 2301)


def test_is_agent_user_matches_pooled_agent_users(monkeypatch) -> None:
    assert pr._is_agent_user("svc-agent")
    assert pr._is_agent_user("svc-agent-0")
    assert pr._is_agent_user("svc-agent-7")
    assert not pr._is_agent_user("svc-tools-0")
    assert not pr._is_agent_user("svc-data-1")

    monkeypatch.setattr(
        pr.pwd,
        "getpwuid",
        lambda uid: _fake_passwd("svc-agent-1", 2101) if uid == 2101 else (_ for _ in ()).throw(KeyError(uid)),
    )
    assert pr._is_agent_user(2101)


def test_resolve_process_user_falls_back_to_base_user_when_pool_absent() -> None:
    def _base_only(username: str) -> pwd.struct_passwd | None:
        if username == "svc-agent":
            return _fake_passwd("svc-agent", 2001)
        return None

    resolved = pr._resolve_process_user(
        ProcessUser.SVC_AGENT,
        resolver=_base_only,
        require=True,
        process_name="agent",
        stage="spawn",
        domain=pr.FailureDomain.AGENT,
        world_index=2,
    )
    assert resolved is not None
    assert resolved.pw_name == "svc-agent"
    assert resolved.pw_uid == 2001


def test_dockerfiles_define_world_uid_pool() -> None:
    root = Path(__file__).resolve().parents[2]
    for image in ("Dockerfile.hosted", "Dockerfile.sandbox"):
        text = (root / image).read_text(encoding="utf-8")
        assert "svc-agent-$i" in text
        assert "svc-tools-$i" in text
        assert "svc-data-$i" in text
        assert "svc-door-$i" in text
