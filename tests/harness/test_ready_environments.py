"""The ready environments a release ships (`fi.alk.environments.ready`): which worlds they are,
that each archive packs to the same bytes from the same source, and what the platform reads from
an archive and the list. Sealing on PostgreSQL runs when `ALK_RELEASE_POSTGRES_DSN` is set.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tarfile
from pathlib import Path

import pytest

from fi.alk import environments
from fi.alk.environments import ready
from fi.alk.harness.releases import ReleaseError

HERE = Path(environments.__file__).parent
DSN = os.environ.get("ALK_RELEASE_POSTGRES_DSN", "")


def _vertical_packages() -> list[str]:
    """The packages of the README's "Vertical environments" table, less the clinic reference."""
    readme = (HERE / "README.md").read_text(encoding="utf-8")
    table = readme.split("## Vertical environments", 1)[1].split("\n## ", 1)[0]
    return sorted(
        name
        for name in re.findall(r"^\| `([a-z_]+)` \|", table, flags=re.MULTILINE)
        if name != "appointment_booking"
    )


def _sealed(root: Path) -> Path:
    (root / "environment/handlers").mkdir(parents=True)
    (root / "environment/release.json").write_text("{}")
    (root / "environment/handlers/get_order.py").write_text("def handle(): ...")
    (root / "suite/scenarios/refund").mkdir(parents=True)
    (root / "suite/suite.json").write_text("{}")
    (root / "suite/scenarios/refund/scenario.json").write_text("{}")
    return root


def test_the_ready_environments_are_the_readme_verticals():
    assert sorted(ready.READY_ENVIRONMENTS) == _vertical_packages()
    for name in ready.READY_ENVIRONMENTS:
        assert (HERE / name / "build.py").is_file()


def test_an_archive_packs_to_the_same_bytes(tmp_path):
    first = ready.pack(_sealed(tmp_path / "a"))
    second = ready.pack(_sealed(tmp_path / "b"))

    assert first == second
    with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as archive:
        members = archive.getmembers()
    assert [member.name for member in members] == [
        "environment/handlers/get_order.py",
        "environment/release.json",
        "suite/scenarios/refund/scenario.json",
        "suite/suite.json",
    ]
    assert all(member.isfile() and member.mtime == 0 for member in members)
    assert {member.mode for member in members} == {0o644}


def test_a_symlink_is_never_packed(tmp_path):
    root = _sealed(tmp_path)
    (root / "suite/link").symlink_to(root / "suite/suite.json")

    with pytest.raises(ReleaseError) as refused:
        ready.pack(root)

    assert refused.value.code == "ready_environment_invalid"


@pytest.mark.parametrize(
    ("limit", "value"), [("MAX_FILES", 3), ("MAX_UNPACKED_BYTES", 5)]
)
def test_an_archive_past_the_platform_unpacked_limits_is_refused(
    tmp_path, monkeypatch, limit, value
):
    monkeypatch.setattr(ready, limit, value)

    with pytest.raises(ReleaseError) as refused:
        ready.pack(_sealed(tmp_path))

    assert refused.value.code == "ready_environment_too_large"


def test_an_archive_at_the_platform_unpacked_limits_is_packed(tmp_path, monkeypatch):
    # _sealed holds 4 files, 23 bytes in all.
    monkeypatch.setattr(ready, "MAX_FILES", 4)
    monkeypatch.setattr(ready, "MAX_UNPACKED_BYTES", 23)

    assert ready.pack(_sealed(tmp_path))


def _fake_build(monkeypatch):
    def environment(here, target):
        _sealed(target.parent)
        return "sha256:" + "e" * 64

    monkeypatch.setattr(ready, "build_environment", environment)
    monkeypatch.setattr(
        ready, "build_suite", lambda *args, **kwargs: "sha256:" + "5" * 64
    )


def test_an_archive_past_the_platform_size_limit_is_refused(tmp_path, monkeypatch):
    _fake_build(monkeypatch)
    monkeypatch.setattr(ready, "MAX_ARCHIVE_BYTES", 10)

    with pytest.raises(ReleaseError) as refused:
        ready.seal("retail", tmp_path, postgres_dsn="postgresql://x")

    assert refused.value.code == "ready_environment_too_large"
    assert not list(tmp_path.iterdir())


def test_an_archive_within_the_platform_size_limit_is_sealed(tmp_path, monkeypatch):
    _fake_build(monkeypatch)

    entry = ready.seal("retail", tmp_path, postgres_dsn="postgresql://x")

    assert entry["size"] == (tmp_path / entry["archive"]).stat().st_size
    assert entry["size"] <= ready.MAX_ARCHIVE_BYTES


def test_the_limits_are_the_platform_limits():
    assert ready.MAX_ARCHIVE_BYTES == 64 * 1024 * 1024
    assert ready.MAX_UNPACKED_BYTES == 512 * 1024 * 1024
    assert ready.MAX_FILES == 20_000


def test_publishing_needs_postgres(tmp_path):
    with pytest.raises(ReleaseError) as refused:
        ready.publish(tmp_path, postgres_dsn="", version="1.0.0", revision="abc")

    assert refused.value.code == "ready_environment_unproved"


def test_publishing_needs_an_empty_folder(tmp_path):
    (tmp_path / "left-over").write_text("x")

    with pytest.raises(ReleaseError) as refused:
        ready.publish(
            tmp_path, postgres_dsn="postgresql://x", version="1", revision="a"
        )

    assert refused.value.code == "ready_environment_invalid"


def test_only_a_ready_environment_is_sealed(tmp_path):
    with pytest.raises(ReleaseError) as refused:
        ready.seal("gmail_inbox_triage", tmp_path, postgres_dsn="postgresql://x")

    assert refused.value.code == "ready_environment_unknown"


@pytest.mark.parametrize("world", ["appointment_booking", "nowhere"])
def test_only_a_ready_environment_has_its_splits_written(world):
    with pytest.raises(ReleaseError) as refused:
        ready.write_splits(world)

    assert refused.value.code == "ready_environment_unknown"


def test_the_command_line_refuses_an_unknown_world(tmp_path, capsys):
    with pytest.raises(SystemExit):
        ready.main(["--out", str(tmp_path), "--world", "nowhere"])


def test_a_world_that_cannot_be_sealed_is_held_back(tmp_path, monkeypatch):
    def seal(world, out, *, postgres_dsn):
        if world == "hr":
            raise ReleaseError("ready_environment_splits_invalid", "broken ledger")
        return {"name": world}

    monkeypatch.setattr(ready, "seal", seal)
    manifest = ready.publish(
        tmp_path / "out",
        postgres_dsn="postgresql://unused",
        version="1.2.3",
        revision="abc",
        worlds=("banking", "hr", "retail"),
    )
    assert manifest["environments"] == [{"name": "banking"}, {"name": "retail"}]
    assert manifest["held_back"] == {
        "hr": "ready_environment_splits_invalid: broken ledger"
    }
    assert manifest == json.loads((tmp_path / "out" / ready.MANIFEST).read_text())


def test_a_release_with_every_world_held_back_fails(tmp_path, monkeypatch):
    def seal(world, out, *, postgres_dsn):
        raise ReleaseError("ready_environment_splits_invalid", "broken ledger")

    monkeypatch.setattr(ready, "seal", seal)
    with pytest.raises(ReleaseError) as error:
        ready.publish(
            tmp_path / "out",
            postgres_dsn="postgresql://unused",
            version="1.2.3",
            revision="abc",
            worlds=("banking", "hr"),
        )
    assert error.value.code == "ready_environment_none"


def _threads(monkeypatch):
    """Seal in threads, so a test's fake `seal` is the one that runs."""
    import concurrent.futures

    monkeypatch.setattr(
        ready, "_executor", lambda jobs: concurrent.futures.ThreadPoolExecutor(jobs)
    )


def _slow_seal(world, out, *, postgres_dsn):
    """Later worlds finish first, so completion order is never the list's order."""
    import time

    time.sleep({"banking": 0.3, "hr": 0.2, "retail": 0.1}.get(world, 0))
    if world == "hr":
        raise ReleaseError("ready_environment_splits_invalid", "broken ledger")
    (out / ready.archive_name(world)).write_bytes(world.encode())
    return {"name": world, "archive": ready.archive_name(world)}


def test_sealing_in_parallel_lists_what_sealing_in_turn_does(tmp_path, monkeypatch):
    _threads(monkeypatch)
    monkeypatch.setattr(ready, "seal", _slow_seal)
    worlds = ("banking", "hr", "retail", "utilities")
    lists = {
        jobs: ready.publish(
            tmp_path / str(jobs),
            postgres_dsn="postgresql://unused",
            version="1.2.3",
            revision="abc",
            worlds=worlds,
            jobs=jobs,
        )
        for jobs in (1, 4)
    }
    assert lists[4] == lists[1]
    assert [entry["name"] for entry in lists[4]["environments"]] == [
        "banking",
        "retail",
        "utilities",
    ]
    assert lists[4]["held_back"] == {
        "hr": "ready_environment_splits_invalid: broken ledger"
    }
    assert (tmp_path / "4" / ready.MANIFEST).read_bytes() == (
        tmp_path / "1" / ready.MANIFEST
    ).read_bytes()


@pytest.mark.parametrize("jobs", [1, 3])
def test_a_world_that_breaks_aborts_the_release(tmp_path, monkeypatch, jobs):
    _threads(monkeypatch)
    started = []

    def seal(world, out, *, postgres_dsn):
        started.append(world)
        if world == "hr":
            raise RuntimeError("the server went away")
        return {"name": world}

    monkeypatch.setattr(ready, "seal", seal)
    with pytest.raises(RuntimeError, match="the server went away"):
        ready.publish(
            tmp_path / "out",
            postgres_dsn="postgresql://unused",
            version="1.2.3",
            revision="abc",
            worlds=("banking", "hr", "retail"),
            jobs=jobs,
        )
    assert not (tmp_path / "out" / ready.MANIFEST).exists()
    if jobs == 1:
        assert started == ["banking", "hr"]


def test_each_world_says_when_it_starts_and_how_long_it_took(
    tmp_path, monkeypatch, capsys
):
    _threads(monkeypatch)
    monkeypatch.setattr(ready, "seal", _slow_seal)
    manifest = ready.publish(
        tmp_path / "out",
        postgres_dsn="postgresql://unused",
        version="1.2.3",
        revision="abc",
        worlds=("banking", "hr", "retail"),
        jobs=3,
    )
    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    assert lines[0] == "sealing 3 ready environments, 3 at a time"
    assert {line for line in lines if line.startswith("sealing ") and "ready" not in line} == {
        "sealing banking",
        "sealing hr",
        "sealing retail",
    }
    finished = [line for line in lines if re.match(r"(sealed|held back) [a-z_]+ in ", line)]
    assert [re.search(r"\((\d)/3\)", line).group(1) for line in finished] == ["1", "2", "3"]
    assert re.fullmatch(r"sealed retail in 0m00s \(1/3\)", finished[0])
    assert re.fullmatch(
        r"held back hr in 0m00s \(2/3\): ready_environment_splits_invalid: broken ledger",
        finished[1],
    )
    assert re.fullmatch(r"sealed 2 of 3 ready environments in \d+m\d\ds", lines[-1])
    assert captured.out == ""
    assert len(manifest["environments"]) == 2


def test_worlds_held_back_in_worker_processes_are_named(tmp_path):
    """The real pool: each world in a spawned process, its reason carried back to the list."""
    with pytest.raises(ReleaseError) as error:
        ready.publish(
            tmp_path / "out",
            postgres_dsn="postgresql://unused",
            version="1.2.3",
            revision="abc",
            worlds=("nowhere", "elsewhere"),
            jobs=2,
        )
    assert error.value.code == "ready_environment_none"
    assert json.loads(error.value.detail.split(": ", 1)[1]) == {
        "elsewhere": "ready_environment_unknown: elsewhere is not a ready environment",
        "nowhere": "ready_environment_unknown: nowhere is not a ready environment",
    }


@pytest.mark.parametrize(
    ("argv", "env"), [(["--jobs", "0"], {}), ([], {"ALK_READY_JOBS": "many"})]
)
def test_the_command_line_refuses_a_bad_number_of_jobs(tmp_path, monkeypatch, argv, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit):
        ready.main(["--out", str(tmp_path), "--postgres-dsn", "postgresql://x", *argv])


def test_the_command_line_seals_with_the_jobs_it_is_given(tmp_path, monkeypatch):
    seen = {}

    def publish(out, **kwargs):
        seen.update(kwargs)
        return {"environments": [], "held_back": {}}

    monkeypatch.setattr(ready, "publish", publish)
    monkeypatch.setenv("ALK_READY_JOBS", "3")
    assert ready.main(["--out", str(tmp_path), "--postgres-dsn", "postgresql://x"]) == 0
    assert seen["jobs"] == 3
    assert ready.main(["--out", str(tmp_path), "--postgres-dsn", "x", "--jobs", "2"]) == 0
    assert seen["jobs"] == 2


@pytest.mark.skipif(not DSN, reason="set ALK_RELEASE_POSTGRES_DSN")
def test_postgres_proofs_require_namespaces_by_default(tmp_path, monkeypatch):
    from fi.alk.harness.releases import PolicyProfile, PostgresProof
    from fi.alk.harness.scenario import Scenario
    from fi.alk.harness.world import handler_host

    def unavailable(command, **kwargs):
        raise handler_host.HandlerHostError("namespace unavailable")

    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setattr(handler_host, "namespace_command", unavailable)
    here = HERE / "retail"
    environment = tmp_path / "environment"
    ready.build_environment(here, environment)
    with PostgresProof(here / "suite", environment, PolicyProfile(), DSN) as proof:
        with pytest.raises(handler_host.HandlerHostError, match="namespace unavailable"):
            proof.attempt(Scenario(name="default"), [])


@pytest.mark.skipif(not DSN, reason="set ALK_RELEASE_POSTGRES_DSN")
def test_a_published_world_is_what_the_list_names(tmp_path):
    out = tmp_path / "out"

    manifest = ready.publish(
        out, postgres_dsn=DSN, version="1.2.3", revision="abc", worlds=("retail",)
    )

    assert manifest == json.loads((out / ready.MANIFEST).read_text())
    assert manifest["schema_version"] == ready.SCHEMA
    assert (manifest["alk_version"], manifest["alk_source_revision"]) == (
        "1.2.3",
        "abc",
    )
    [entry] = manifest["environments"]
    body = (out / entry["archive"]).read_bytes()
    assert entry["archive"] == "ready-environment-retail.tar.gz"
    assert (entry["sha256"], entry["size"]) == (
        hashlib.sha256(body).hexdigest(),
        len(body),
    )
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        release = json.load(archive.extractfile("environment/release.json"))
        suite = json.load(archive.extractfile("suite/suite.json"))
        proofs = json.load(archive.extractfile("suite/proofs.json"))
        splits = json.load(archive.extractfile("suite/splits.json"))
        parts = {member.name.split("/", 1)[0] for member in archive.getmembers()}
    assert parts == {"environment", "suite"}
    assert (release["digest"], suite["digest"]) == (
        entry["environment"],
        entry["suite"],
    )
    assert suite["environment"]["digest"] == release["digest"]
    assert release["metadata"]["catalogue"]["title"]
    assert proofs["runtime"]["engine"] == "postgres"
    assert (
        entry["split_schema"] == splits["schema_version"] == "futureagi.ready-splits.v1"
    )
    assert set(splits["splits"]) == {entry["key"] for entry in suite["scenarios"]}
    assert list(splits["splits"].values()).count("test") >= 4
    assert any(file["path"] == "splits.json" for file in suite["files"])

    # The same source packs to the same archive, so an unchanged world is not registered again;
    # sealed beside another world, each in its own process and databases, it is the same still.
    again = ready.publish(
        tmp_path / "again",
        postgres_dsn=DSN,
        version="1.2.3",
        revision="abc",
        worlds=("retail", "taskly_site"),
        jobs=2,
    )
    assert again["held_back"] == {}
    assert [entry["name"] for entry in again["environments"]] == ["retail", "taskly_site"]
    assert again["environments"][0] == manifest["environments"][0]
    assert {**again, "environments": again["environments"][:1]} == manifest


def test_postgres_proof_restores_snapshot_and_batches_untouched_grades(tmp_path, monkeypatch):
    import importlib.util
    import sys
    from types import SimpleNamespace

    from fi.alk.harness import checks as checks_mod
    from fi.alk.harness.checks import Outcome
    from fi.alk.harness.releases import Attempt, PolicyProfile, PostgresProof, postgres_verdict
    from fi.alk.harness.world.runtime import Call
    from fi.alk.harness.world.stores import Snapshot, WorldResetRefused
    from fi.alk.harness.world.stores import postgres as pg_stores

    suite = tmp_path / "suite"
    env = tmp_path / "env"
    suite.mkdir()
    (env / "world" / "handlers").mkdir(parents=True)
    (suite / "sub_goals.json").write_text(json.dumps({"sub_goals": []}), encoding="utf-8")
    (env / "tools.json").write_text("[]", encoding="utf-8")

    admin_calls: list[tuple[str, ...]] = []
    restore_calls: list[Snapshot] = []
    freeze_calls = 0
    state_calls = 0
    fail_next_restore = False

    class _FakeStore:
        def __init__(self, dsn: str, admin_dsn: str | None = None, **_: object) -> None:
            self.dsn_value = dsn
            self.admin_dsn = admin_dsn

        def freeze(self) -> Snapshot:
            nonlocal freeze_calls
            freeze_calls += 1
            return Snapshot(rows={"orders": [{"id": "O1"}]}, counters={}, catalog={"v": "1"})

        def state(self) -> dict[str, list[dict[str, object]]]:
            nonlocal state_calls
            state_calls += 1
            return {"orders": [{"id": "O1"}]}

        def restore(self, snapshot: Snapshot) -> None:
            restore_calls.append(snapshot)
            if fail_next_restore:
                raise WorldResetRefused("simulated reset refusal")

    current_world: list[object] = []

    class _FakeTools:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def call(self, tool, arguments):
            current_world[-1].mark_mutated()
            op = SimpleNamespace(tool=tool, arguments=arguments, result={"ok": True})
            return SimpleNamespace(status="ok", error="", operations=[op])

        def close(self) -> None:
            pass

    if importlib.util.find_spec("psycopg") is None:
        monkeypatch.setitem(
            sys.modules,
            "psycopg",
            SimpleNamespace(conninfo=SimpleNamespace(make_conninfo=lambda dsn, **_: dsn)),
        )
        monkeypatch.setitem(
            sys.modules,
            "fi.alk.harness.world_tools",
            SimpleNamespace(
                load_handlers=lambda *_: {},
                WorldTools=_FakeTools,
                attach_servers=lambda *a, **kw: None,
                ensure_reader_login=lambda *a, **kw: "",
                reads_database=lambda *_: False,
            ),
        )
    else:
        from fi.alk.harness import world_tools as wt_mod

        monkeypatch.setattr(wt_mod, "WorldTools", _FakeTools)

    monkeypatch.setattr(pg_stores, "AttachedPostgresStore", _FakeStore)
    proof = PostgresProof(suite, env, PolicyProfile(), "postgresql://postgres@localhost/postgres")
    monkeypatch.setattr(proof, "_admin", lambda *stmts: admin_calls.append(stmts))

    # First reset initializes from template and freezes the baseline snapshot + counts.
    proof._fresh_world()
    assert len(admin_calls) == 1
    assert freeze_calls == 1
    assert state_calls == 1
    assert len(restore_calls) == 0

    # Second reset reuses store.restore(snapshot) instead of cloning template again.
    proof._fresh_world()
    assert len(admin_calls) == 1
    assert len(restore_calls) == 1

    # Refused restore falls back cleanly to cloning the template database.
    fail_next_restore = True
    proof._fresh_world()
    assert len(admin_calls) == 2
    assert len(restore_calls) == 2

    # Unpatched PostgresProof.attempt batches untouched / crashed / without_effect via grade_observed.
    prepare_calls = 0

    def fake_prepare(scenario):
        nonlocal prepare_calls
        prepare_calls += 1
        world_mutated = False

        class _FakeWorld:
            @property
            def mutated(self) -> bool:
                return world_mutated

            def mark_mutated(self) -> None:
                nonlocal world_mutated
                world_mutated = True

            def read_only(self):
                return self

        return "postgresql://world", _FakeWorld(), SimpleNamespace(ok=True, said="")

    seen_traces: list[tuple[tuple[str, ...], bool]] = []

    def fake_run_check(source, world, calls, *, name="check", reference=()):
        seen_traces.append((tuple(f"{c.name}:{c.ok}" for c in calls), world.mutated))
        held = world.mutated and any(c.name == "update" and c.ok for c in calls)
        return Outcome(name=name, held=held, said="" if held else "missing")

    def fake_prepare_tracking(scenario):
        dsn, world, ready = fake_prepare(scenario)
        current_world.append(world)
        return dsn, world, ready

    from fi.alk.harness.scenario import Step

    monkeypatch.setattr(proof, "_prepare", fake_prepare_tracking)
    monkeypatch.setattr(checks_mod, "run_check", fake_run_check)
    monkeypatch.setattr(proof, "checks", lambda s, c=None: [("g1", "def check(w, calls): pass")])
    proof.environment_tools = [SimpleNamespace(name="update", mutates_state=True)]
    scenario = SimpleNamespace(solution=[Step(tool="update", arguments={"id": "1"})])

    record, reason = postgres_verdict(proof, scenario)
    assert record["holds"] is True and reason == ""
    assert prepare_calls == 2  # solved + 1 batched grade_observed for untouched/crashed/without_effect
    assert seen_traces == [
        (("update:True",), True),
        ((), False),
        (("update:False",), False),
        (("update:True",), False),
    ]

    # When attempt() is overridden/patched, postgres_verdict falls back to per-variant attempt calls.
    attempt_calls = 0

    class _PatchedProof(PostgresProof):
        def attempt(self, scenario, calls, binding=None, *, observed=None, catalogue=None):
            nonlocal attempt_calls
            attempt_calls += 1
            if observed is None and calls:
                return Attempt(
                    SimpleNamespace(ok=True, said=""),
                    [],
                    [("g1", Outcome("g1", True))],
                    [],
                    [Call(name="update", arguments={}, ok=True)],
                )
            return Attempt(
                SimpleNamespace(ok=True, said=""),
                [],
                [("g1", Outcome("g1", False, "nope"))],
                [],
                list(observed or ()),
            )

    patched = _PatchedProof(suite, env, PolicyProfile(), "postgresql://postgres@localhost/postgres")
    patched.environment_tools = [SimpleNamespace(name="update", mutates_state=True)]
    record_p, reason_p = postgres_verdict(patched, scenario)
    assert record_p["holds"] is True and reason_p == ""
    assert attempt_calls == 4
