"""Permanent CI guards for ``per_user`` isolation (Bugs #27 & #29).

Prevents regressions of two structural bug classes:
1. World-scoped code paths resolving base ``svc-agent`` instead of pooled ``svc-agent-{world_index}``
   (e.g. ``DesktopSession`` `.Xauthority` EACCES, ``KitBrowser`` profile mismatch, ``handler_child``).
2. Controller-owned ``TemporaryDirectory`` / world parent roots or Chromium ``Default/Preferences``
   remaining untraversable (``0o700``) or owned by root/controller under ``umask 077`` / ``PER_USER``.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import pwd
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import browser_door, browser_runtime, handler_child, kit_browser
from fi.alk.harness.desktop_door import DesktopSession
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.solvability import run_solvability

_HARNESS_ROOT = Path(__file__).resolve().parents[2] / "src" / "fi" / "alk" / "harness"

# Explicitly non-world-scoped `_resolve_process_user` call sites:
# - process_runtime.py:build_process_tree builds the shared per-process build tree
# - process_runtime.py:_lifecycle_user runs shared-build provider lifecycle commands
# - browser_runtime.py:kit_browser_factory outer check fails fast before `make(world_index, log)`
#   (the guard below also asserts that `kit_browser_factory`'s inner `make` DOES pass `world_index=`)
_NON_WORLD_RESOLVE_ALLOWLIST = frozenset(
    {
        ("process_runtime.py", "build_process_tree"),
        ("process_runtime.py", "_lifecycle_user"),
        ("browser_runtime.py", "kit_browser_factory"),
    }
)


def _fake_passwd(name: str, uid: int, gid: int) -> pwd.struct_passwd:
    return pwd.struct_passwd((name, "x", uid, gid, "", f"/home/{name}", "/bin/sh"))


def _func_has_param(node: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
    args = node.args
    all_args = (*args.posonlyargs, *args.args, *args.kwonlyargs)
    return any(arg.arg == name for arg in all_args)


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _walk_own_body(node: ast.AST):
    """Yield AST nodes in ``node`` without descending into nested function definitions."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        yield child
        yield from _walk_own_body(child)


def test_ast_guard_every_world_scoped_user_resolution_uses_world_index() -> None:
    """AST CI guard: no world-scoped path in ``src/fi/alk/harness`` may resolve base ``svc-agent``."""
    offenders: list[str] = []
    saw_kit_browser_make = False

    for path in sorted(_HARNESS_ROOT.rglob("*.py")):
        rel = path.relative_to(_HARNESS_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)

        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            has_world_index = _func_has_param(fn, "world_index")
            own_calls = [n for n in _walk_own_body(fn) if isinstance(n, ast.Call)]

            # 1. Every `_resolve_process_user(...)` call must pass `world_index=` unless allowlisted.
            for call in own_calls:
                if _call_name(call) != "_resolve_process_user":
                    continue
                has_kw = any(kw.arg == "world_index" for kw in call.keywords)
                if rel == "browser_runtime.py" and fn.name == "make" and has_kw:
                    saw_kit_browser_make = True
                if has_world_index and not has_kw:
                    offenders.append(
                        f"{rel}:{call.lineno} ({fn.name}): _resolve_process_user missing world_index="
                    )
                elif not has_kw and (rel, fn.name) not in _NON_WORLD_RESOLVE_ALLOWLIST:
                    offenders.append(
                        f"{rel}:{call.lineno} ({fn.name}): unallowlisted _resolve_process_user without world_index="
                    )

            # 2. Any function taking `world_index` that resolves a static ProcessUser/HANDLER_USER
            # via `default_user_resolver` or `pwd.getpwnam` MUST also call `world_process_username(..., world_index)`.
            if has_world_index:
                direct_static_user_calls = [
                    call
                    for call in own_calls
                    if _call_name(call) in {"default_user_resolver", "getpwnam"}
                    and any(
                        isinstance(arg, ast.Attribute)
                        and arg.attr == "value"
                        and (
                            (isinstance(arg.value, ast.Name) and arg.value.id == "HANDLER_USER")
                            or (
                                isinstance(arg.value, ast.Attribute)
                                and isinstance(arg.value.value, ast.Name)
                                and arg.value.value.id == "ProcessUser"
                            )
                        )
                        for arg in call.args
                    )
                ]
                if direct_static_user_calls:
                    uses_pooled_helper = any(
                        _call_name(call) == "world_process_username" for call in own_calls
                    )
                    if not uses_pooled_helper:
                        for call in direct_static_user_calls:
                            offenders.append(
                                f"{rel}:{call.lineno} ({fn.name}): resolves static user without world_process_username"
                            )

    assert saw_kit_browser_make, "expected kit_browser_factory.make to call _resolve_process_user(..., world_index=...)"
    assert offenders == [], "World-scoped user resolution violations:\n  - " + "\n  - ".join(offenders)


def _extract_prefix_literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


def _function_chmods_0711_or_opens(fn: ast.AST) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name == "_open_for_declared_users":
                return True
            if name == "chmod":
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and arg.value == 0o711:
                        return True
    return False


def test_ast_guard_per_user_temp_work_roots_are_traversable() -> None:
    """AST CI guard: every runner creating a PER_USER work/world temp root must chmod 0o711."""
    expected_prefixes = {
        "solvability.py": {"alk-solvability-"},
        "authoring_entrypoint.py": {"early-review-"},
        "local_certified_runtime.py": {"alk-local-certified-"},
        "handler_child.py": {"alk-handler-"},
    }
    missing: list[str] = []
    seen: dict[str, set[str]] = {fname: set() for fname in expected_prefixes}

    for fname, prefixes in expected_prefixes.items():
        path = _HARNESS_ROOT / fname
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=fname)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                if _call_name(node) not in {"TemporaryDirectory", "mkdtemp"}:
                    continue
                for kw in node.keywords:
                    if kw.arg != "prefix":
                        continue
                    lit = _extract_prefix_literal(kw.value)
                    if lit in prefixes:
                        seen[fname].add(lit)
                        if not _function_chmods_0711_or_opens(fn):
                            missing.append(
                                f"{fname}:{node.lineno} ({fn.name}) prefix={lit!r} missing chmod(0o711)"
                            )

    for fname, prefixes in expected_prefixes.items():
        assert seen[fname] == prefixes, f"expected temp prefixes {prefixes} in {fname}, saw {seen[fname]}"
    assert missing == [], "PER_USER temp roots missing 0o711 traversal:\n  - " + "\n  - ".join(missing)


def test_bug27_desktop_and_xauthority_use_pooled_world_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #27: DesktopSession, BrowserProxy, and .Xauthority must be owned by svc-agent-{world_index}."""
    users = {
        "svc-agent": _fake_passwd("svc-agent", 2001, 2001),
        "svc-agent-0": _fake_passwd("svc-agent-0", 2100, 2100),
        "svc-agent-1": _fake_passwd("svc-agent-1", 2101, 2101),
    }

    captured: dict[str, Any] = {}

    class _FakeProxy:
        def __init__(self, *args, **kwargs):
            captured["proxy_agent_uid"] = kwargs.get("agent_uid")
            self.url = "http://127.0.0.1:19999"

        def close(self) -> None:
            pass

    class _FakeDesktop:
        def __init__(self, world_dir, **kwargs):
            captured["desktop_uid"] = kwargs.get("uid")
            captured["desktop_gid"] = kwargs.get("gid")
            self.first_page = None

        def start(self) -> None:
            pass

        def environment(self) -> dict[str, str]:
            return {"DISPLAY": ":99"}

        def close(self) -> None:
            pass

    monkeypatch.setattr("fi.alk.harness.kit_browser.BrowserProxy", _FakeProxy)
    monkeypatch.setattr("fi.alk.harness.desktop_door.DesktopSession", _FakeDesktop)

    ctx = SimpleNamespace(
        work_directory=tmp_path,
        bundle_dir=None,
        desktops={},
        simulated_sites=(),
        browser_allowed_sites=(),
        site_host_aliases={},
        user_resolver=users.get,
        require_declared_user=True,
        needs_browser=False,
        surface_task=None,
        document_spec=None,
    )
    cfg = SimpleNamespace(
        local_world=True,
        allowed_sites=(),
        host_overrides={},
        read_only_writes=False,
        first_page="",
        storage_state=None,
        desktop=SimpleNamespace(
            width=1280,
            height=800,
            enable_vnc=False,
            app=None,
            design_width=1080,
            design_height=1080,
        ),
    )

    browser_runtime._world_desktop_environment(ctx, 1, {}, cfg)  # type: ignore[arg-type]
    assert captured["desktop_uid"] == 2101
    assert captured["desktop_gid"] == 2101
    assert captured["proxy_agent_uid"] == 2101

    # Also exercise DesktopSession's real `_setup_agent_xauthority` helper to verify
    # desktop_dir, workspace_dir, .xauth-*, and .Xauthority are all chowned to (2101, 2101).
    chowned: list[tuple[Path, int, int]] = []
    monkeypatch.setattr("fi.alk.harness.desktop_door.can_drop_privileges", lambda: True)
    monkeypatch.setattr(
        "fi.alk.harness.desktop_door.safe_chown",
        lambda path, uid, gid: chowned.append((Path(path), uid, gid)),
    )
    harness_xauth = tmp_path / "harness.Xauthority"
    harness_xauth.write_bytes(b"x11-cookie-bytes")
    session = DesktopSession(tmp_path / "worlds" / "w1", uid=2101, gid=2101)
    session._harness_xauthority = str(harness_xauth)
    xauth_file = session._setup_agent_xauthority(harness_xauth)
    assert session._xauth_dir is not None
    assert session._xauthority == str(xauth_file)
    assert xauth_file.read_bytes() == b"x11-cookie-bytes"
    assert (session.desktop_dir, 2101, 2101) in chowned
    assert (session.workspace_dir, 2101, 2101) in chowned
    assert (session._xauth_dir, 2101, 2101) in chowned
    assert (xauth_file, 2101, 2101) in chowned


def test_bug27_kit_browser_factory_resolves_per_world_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #27: kit_browser_factory resolves svc-agent-{world_index} per world (not base svc-agent)."""
    users = {
        "svc-agent": _fake_passwd("svc-agent", 2001, 2001),
        "svc-agent-1": _fake_passwd("svc-agent-1", 2101, 2101),
    }
    launched: list[dict[str, Any]] = []
    chowned: list[tuple[str, int, int]] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        launched.append({"argv": list(argv), "user": user, "group": group})
        return SimpleNamespace(
            is_running=lambda: True,
            terminate=lambda: None,
            kill=lambda: None,
            wait=lambda *_, **__: True,
        )

    def chown(path, uid, gid):
        chowned.append((str(path), uid, gid))

    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: "/opt/alk-chromium")
    ctx = SimpleNamespace(
        work_directory=tmp_path,
        bundle_dir=None,
        user_resolver=users.get,
        require_declared_user=True,
        surface_config=None,
        runner=runner,
        chown=chown,
        simulated_sites=(),
        browser_allowed_sites=(),
        site_host_aliases={},
        retain_process_log=None,
    )
    browser = browser_runtime.kit_browser_factory(ctx)(1, None)  # type: ignore[arg-type]
    try:
        browser.start()
    finally:
        browser.close()

    assert len(launched) == 1
    assert (launched[0]["user"], launched[0]["group"]) == (2101, 2101)
    assert chowned and all((uid, gid) == (2101, 2101) for _, uid, gid in chowned)


def test_bug27_handler_child_uses_pooled_user_and_keeps_base_group_on_shared_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #27 + N-1: two worlds spawn as svc-agent-0/svc-agent-1 without clobbering shared source group."""
    users = {
        "svc-agent": _fake_passwd("svc-agent", 2001, 2001),
        "svc-agent-0": _fake_passwd("svc-agent-0", 2100, 2100),
        "svc-agent-1": _fake_passwd("svc-agent-1", 2101, 2101),
    }
    source = tmp_path / "source"
    source.mkdir()
    work = tmp_path / "work"
    work.mkdir()

    source_gids: list[int] = []
    scratch_chowns: list[tuple[Path, int, int]] = []
    spawn_users: list[tuple[int | None, int | None]] = []

    monkeypatch.setattr(handler_child, "isolation_mode", lambda: IsolationMode.PER_USER)
    monkeypatch.setattr(handler_child, "default_user_resolver", users.get)
    monkeypatch.setattr(
        handler_child, "_open_source_to", lambda src, gid: source_gids.append(gid)
    )
    monkeypatch.setattr(
        os, "chown", lambda p, uid, gid, **kw: scratch_chowns.append((Path(p), uid, gid))
    )

    class _FakeStdin:
        def fileno(self):
            return 0

        def write(self, *_args):
            return 0

        def flush(self):
            pass

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()
            return False

    class _FakeProc:
        pid = 99999

        def __init__(self):
            self.stdin = _FakeStdin()

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    def fake_popen(argv, **kwargs):
        spawn_users.append((kwargs.get("user"), kwargs.get("group")))
        return _FakeProc(), None

    monkeypatch.setattr(handler_child.containment, "popen", fake_popen)
    monkeypatch.setattr(handler_child, "_write_init", lambda fd, payload: None)

    c0 = handler_child.start_handler_child(source=source, work_directory=work, world_index=0)
    c1 = handler_child.start_handler_child(source=source, work_directory=work, world_index=1)
    try:
        assert spawn_users == [(2100, 2100), (2101, 2101)]
        assert [(uid, gid) for _, uid, gid in scratch_chowns] == [(2100, 2100), (2101, 2101)]
        # Shared source tree stays on the base svc-agent group (2001) across both worlds!
        assert source_gids == [2001, 2001]
    finally:
        c0.close()
        c1.close()


def test_bug29_solvability_work_dir_is_traversable_under_umask_077(tmp_path: Path) -> None:
    """Bug #29: run_solvability creates a 0o711 work root even under umask 0o077."""
    authoring = tmp_path / "authoring"
    bundle = authoring / "generic-harness" / "certified-bundle"
    sdir = bundle / "scenarios" / "s1"
    sdir.mkdir(parents=True)
    source = tmp_path / "source"
    source.mkdir()
    (bundle / "contract.json").write_text(
        json.dumps(
            {
                "agent": "browser_agent",
                "one_liner": "Browse",
                "modality": "chat",
                "environment_needs": ["browser"],
                "real_use_cases": ["Search"],
            }
        ),
        encoding="utf-8",
    )
    (sdir / "scenario.json").write_text(
        json.dumps({"scenario_key": "s1", "name": "s1", "use_case": "Search"}),
        encoding="utf-8",
    )
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "job_id": "00000000-0000-0000-0000-000000000099",
                "run_id": "00000000-0000-0000-0000-000000000098",
                "execution": "local",
                "scenario_count": 1,
                "source": {"kind": "archive", "archive_artifact_id": "a1"},
                "agent": {"connector": "http"},
            }
        ),
        encoding="utf-8",
    )

    observed_modes: list[int] = []

    async def inspect_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, sink
        observed_modes.append(stat.S_IMODE(work.stat().st_mode))
        return 0, 0

    prev_umask = os.umask(0o077)
    try:
        asyncio.run(
            run_solvability(
                authoring=authoring,
                source=source,
                k=1,
                per_category=1,
                model="vertex_ai/gemini-3.8-flash",
                runner=inspect_runner,
            )
        )
    finally:
        os.umask(prev_umask)

    assert observed_modes == [0o711]


def test_bug29_browser_session_chowns_default_profile_and_refuses_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #29 + P1-2 + P2-A/B: BrowserSession chowns Default & Preferences without following symlinks."""
    from fi.alk.harness import user_files

    fchowned: list[tuple[int, int]] = []
    nofol_chowned: list[tuple[str, int, int]] = []

    monkeypatch.setattr(browser_door, "can_drop_privileges", lambda: True)
    monkeypatch.setattr(browser_door, "_resolve_browser_ugid", lambda u, g: (2200, 2200))
    monkeypatch.setattr(
        os, "fchown", lambda fd, uid, gid: fchowned.append((uid, gid))
    )
    monkeypatch.setattr(
        user_files,
        "chown_no_follow",
        lambda path, uid, gid, *, dir_fd=None: nofol_chowned.append((str(path), uid, gid)),
    )
    monkeypatch.setattr(browser_door, "find_chromium", lambda p=None: "/usr/local/bin/alk-chromium")

    # Stop right after profile prep & chown by making Popen raise a sentinel.
    class _StopAfterPrep(RuntimeError):
        pass

    monkeypatch.setattr(
        browser_door.subprocess,
        "Popen",
        lambda *a, **kw: (_ for _ in ()).throw(_StopAfterPrep("stop")),
    )

    profile = tmp_path / "profile"
    session = browser_door.BrowserSession(
        tmp_path,
        profile_dir=profile,
        uid=2101,
        gid=2101,
    )
    with pytest.raises(_StopAfterPrep):
        session.start()

    assert (2200, 2200) in fchowned  # Default/ chowned by fd
    assert ("Preferences", 2200, 2200) in nofol_chowned
    assert (str(profile), 2200, 2200) in nofol_chowned

    # Symlink attack: replace Default with a symlink -> must raise RuntimeError and NOT chown target!
    victim = tmp_path / "victim_dir"
    victim.mkdir()
    profile2 = tmp_path / "profile_symlink"
    profile2.mkdir()
    (profile2 / "Default").symlink_to(victim)
    fchowned.clear()
    nofol_chowned.clear()
    session2 = browser_door.BrowserSession(
        tmp_path,
        profile_dir=profile2,
        uid=2101,
        gid=2101,
    )
    with pytest.raises(RuntimeError, match="unsafe browser Default profile directory"):
        session2.start()
    assert fchowned == []

    # Hard-link attack on Preferences (st_nlink > 1) -> must NOT chown Preferences!
    profile3 = tmp_path / "profile_hardlink"
    (profile3 / "Default").mkdir(parents=True)
    host_secret = tmp_path / "host_secret.txt"
    host_secret.write_text("secret", encoding="utf-8")
    os.link(host_secret, profile3 / "Default" / "Preferences")
    fchowned.clear()
    nofol_chowned.clear()
    session3 = browser_door.BrowserSession(
        tmp_path,
        profile_dir=profile3,
        uid=2101,
        gid=2101,
    )
    with pytest.raises(_StopAfterPrep):
        session3.start()
    assert ("Preferences", 2200, 2200) not in nofol_chowned

    # safe_chown directly refuses symlinks too.
    link = tmp_path / "link_to_secret"
    link.symlink_to(host_secret)
    nofol_chowned.clear()
    browser_door.safe_chown(link, 2200, 2200)
    assert nofol_chowned == []


def test_bug29_process_runtime_opens_world_dirs_when_running_as_root_without_per_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #29: ProcessRuntimeProvider opens work/worlds/w0 to 0o711 when euid==0 even in FIXED_USER mode."""
    from fi.alk.harness import process_runtime

    opened: list[tuple[Path, int]] = []
    monkeypatch.setattr(process_runtime, "isolation_mode", lambda: IsolationMode.FIXED_USER)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    real_open = process_runtime._open_for_declared_users

    def spy_open(work_directory: Path, worlds: int) -> None:
        opened.append((work_directory, worlds))
        real_open(work_directory, worlds)

    monkeypatch.setattr(process_runtime, "_open_for_declared_users", spy_open)

    # Stop right after _open_for_declared_users (and after teardown rebuild) via sentinel.
    class _StopAfterOpen(RuntimeError):
        pass

    provider = process_runtime.ProcessRuntimeProvider()
    bundle = SimpleNamespace(
        digest="sha256:digest1",
        runtime=SimpleNamespace(kind="process"),
    )
    monkeypatch.setattr(
        provider,
        "_teardown_processes_and_directories",
        lambda wd: None,
    )
    monkeypatch.setattr(
        process_runtime,
        "_load_and_delete_secrets",
        lambda *_a, **_kw: (_ for _ in ()).throw(_StopAfterOpen("stop")),
    )

    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    prev_umask = os.umask(0o077)
    try:
        # 1. Initial provision under euid==0 opens work/worlds/w0 to 0o711.
        with pytest.raises(_StopAfterOpen):
            provider._provision_sync(
                bundle,  # type: ignore[arg-type]
                source=tmp_path,
                bundle_dir=tmp_path,
                work_directory=work,
                instances=2,
                require_declared_user=False,
            )
        assert opened == [(work, 2)]
        assert stat.S_IMODE(work.stat().st_mode) == 0o711
        assert stat.S_IMODE((work / "worlds").stat().st_mode) == 0o711
        assert stat.S_IMODE((work / "worlds" / "w0").stat().st_mode) == 0o711
        assert stat.S_IMODE((work / "worlds" / "w1").stat().st_mode) == 0o711

        # 2. Digest rebuild also re-opens after teardown!
        opened.clear()
        provider._manifest = bundle  # type: ignore[assignment]
        provider._bundle_digest = "sha256:old-digest"
        with pytest.raises(_StopAfterOpen):
            provider._provision_sync(
                bundle,  # type: ignore[arg-type]
                source=tmp_path,
                bundle_dir=tmp_path,
                work_directory=work,
                instances=1,
                require_declared_user=False,
            )
        assert opened == [(work, 1), (work, 1)]
    finally:
        os.umask(prev_umask)


def test_browser_session_overrides_foreign_xdg_runtime_dir_when_dropping_privileges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under PER_USER, BrowserSession drops to svc-browser and overrides controller XDG_RUNTIME_DIR."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/2000")
    monkeypatch.setattr(browser_door, "can_drop_privileges", lambda: True)
    monkeypatch.setattr(
        browser_door,
        "_resolve_browser_ugid",
        lambda _uid, _gid: (2005, 2005),
    )
    monkeypatch.setattr(browser_door, "find_chromium", lambda _p=None: "/usr/local/bin/alk-chromium")
    monkeypatch.setattr(browser_door, "safe_chown", lambda *_a, **_kw: None)
    monkeypatch.setattr(os, "fchown", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "fi.alk.harness.user_files.chown_no_follow", lambda *_a, **_kw: None
    )

    captured_kwargs: dict[str, Any] = {}

    class _StopAfterPopen(RuntimeError):
        pass

    def fake_popen(_argv, **kwargs):
        captured_kwargs.update(kwargs)
        raise _StopAfterPopen("stop")

    monkeypatch.setattr(browser_door.subprocess, "Popen", fake_popen)

    profile_dir = tmp_path / "profile"
    temp_dir = tmp_path / "alk-browser-tmp"
    session = browser_door.BrowserSession(
        tmp_path / "browser-work",
        uid=2100,
        gid=2100,
        profile_dir=profile_dir,
        temp_dir=temp_dir,
    )
    with pytest.raises(_StopAfterPopen):
        session.start()

    assert captured_kwargs["user"] == 2005
    assert captured_kwargs["group"] == 2005
    assert captured_kwargs["umask"] == 0o022
    assert captured_kwargs["env"]["XDG_RUNTIME_DIR"] == str(temp_dir)
    assert captured_kwargs["env"]["XDG_RUNTIME_DIR"] != "/run/user/2000"
    assert captured_kwargs["env"]["TMPDIR"] == str(temp_dir)

    # Desktop-style start (headless=False, dbus_address set, no temp_dir): preserves DBUS while
    # overriding foreign XDG_RUNTIME_DIR and private TMPDIR.
    monkeypatch.setenv("TMPDIR", "/run/user/2000/private-tmp")
    captured_kwargs.clear()
    desktop_session = browser_door.BrowserSession(
        tmp_path / "desktop-browser-work",
        headless=False,
        display=":99",
        dbus_address="unix:path=/tmp/fake-dbus/bus",
        uid=2100,
        gid=2100,
    )
    with pytest.raises(_StopAfterPopen):
        desktop_session.start()

    assert captured_kwargs["user"] == 2005
    assert captured_kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/tmp/fake-dbus/bus"
    assert captured_kwargs["env"]["XDG_RUNTIME_DIR"] == str(desktop_session.profile_dir)
    assert captured_kwargs["env"]["TMPDIR"] == "/tmp"

    # Local no-drop start keeps the caller's XDG_RUNTIME_DIR intact.
    captured_kwargs.clear()
    monkeypatch.setattr(browser_door, "can_drop_privileges", lambda: False)
    local_session = browser_door.BrowserSession(
        tmp_path / "local-browser-work",
        uid=None,
        gid=None,
    )
    with pytest.raises(_StopAfterPopen):
        local_session.start()

    assert "user" not in captured_kwargs
    assert captured_kwargs["env"]["XDG_RUNTIME_DIR"] == "/run/user/2000"
