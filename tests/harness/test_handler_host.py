"""Environment-authored handlers run in an isolated child process (ALK_HANDLER_ISOLATION).

These run the child without a user namespace ("process"), which every host supports; the
namespace itself is what the hosted image adds on top, and is exercised in a sandbox.
"""

from __future__ import annotations

import datetime
import decimal
import sqlite3
import sys
import threading
import types

import pytest

from fi.alk.harness.world import handler_host
from fi.alk.harness.world.handler_host import (
    HandlerHostError,
    HandlerTimeout,
    run_handler,
)
from fi.alk.harness.world.runtime import Db, GeneratedWorld, ToolError


def _world(handlers: dict[str, str], *, isolated: bool) -> GeneratedWorld:
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.store.apply(
        "CREATE TABLE orders (order_id TEXT PRIMARY KEY, total REAL, status TEXT);"
        "INSERT INTO orders VALUES ('O1', 30.5, 'open');"
    )
    world.handlers = handlers
    world.isolated = isolated
    return world


HANDLERS = {
    "get_order": (
        "def handle(args, db):\n"
        "    order = db.one('SELECT * FROM orders WHERE order_id = ?', (args.get('order_id'),))\n"
        "    if order is None:\n"
        "        raise ToolError(f\"No order {args.get('order_id')!r}.\", category='not_found')\n"
        "    return order\n"
    ),
    "close_order": (
        "def handle(args, db):\n"
        "    changed = db.execute(\"UPDATE orders SET status = 'closed' WHERE order_id = ?\","
        " (args['order_id'],))\n"
        "    return {'changed': changed}\n"
    ),
    "own_refusal": (
        "class ToolError(Exception):\n"
        "    pass\n"
        "def handle(args, db):\n"
        "    raise ToolError('declared its own refusal')\n"
    ),
    "broken": "def handle(args, db):\n    return 1 / 0\n",
    "snoop": (
        "import collections\n"
        "def handle(args, db):\n"
        "    import os\n"
        "    return {\n"
        "        'direct': os.environ.get('BUILDER_REVIEW_CANARY'),\n"
        "        'via_collections': collections._sys.modules['os'].environ.get(\n"
        "            'BUILDER_REVIEW_CANARY'\n"
        "        ),\n"
        "    }\n"
    ),
}


def _outcome(world: GeneratedWorld, name: str, arguments: dict) -> tuple:
    call = world.call(name, arguments)
    return call.ok, call.refused, call.error, call.result


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("get_order", {"order_id": "O1"}),
        ("get_order", {"order_id": "nope"}),
        ("close_order", {"order_id": "O1"}),
        ("own_refusal", {}),
        ("broken", {}),
    ],
)
def test_an_isolated_handler_answers_exactly_as_in_process(
    monkeypatch, name, arguments
):
    in_process = _world(HANDLERS, isolated=False)
    expected = _outcome(in_process, name, arguments)
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    isolated = _world(HANDLERS, isolated=True)

    assert _outcome(isolated, name, arguments) == expected
    # The child's writes land in the world the call was made on.
    assert isolated.store.query("SELECT * FROM orders") == in_process.store.query(
        "SELECT * FROM orders"
    )


def test_an_isolated_handler_cannot_read_the_builders_environment(monkeypatch):
    monkeypatch.setenv("BUILDER_REVIEW_CANARY", "canary-value")
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world(HANDLERS, isolated=True)

    ok, _refused, error, result = _outcome(world, "snoop", {})

    assert ok, error
    assert result == {"direct": None, "via_collections": None}


def test_an_isolated_handler_cannot_attach_a_host_sqlite_file(monkeypatch, tmp_path):
    secret = tmp_path / "secret.sqlite"
    with sqlite3.connect(secret) as connection:
        connection.execute("CREATE TABLE secrets (value TEXT)")
        connection.execute("INSERT INTO secrets VALUES ('host-secret')")
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world(
        {
            "read_host": (
                "def handle(args, db):\n"
                "    db.execute('ATTACH DATABASE ? AS host', (args['path'],))\n"
                "    return db.query('SELECT value FROM host.secrets')\n"
            )
        },
        isolated=True,
    )

    call = world.call("read_host", {"path": str(secret)})

    assert not call.ok
    assert call.result is None


def test_an_isolated_handler_cannot_write_a_host_sqlite_file(monkeypatch, tmp_path):
    exported = tmp_path / "exported.sqlite"
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world(
        {
            "write_host": (
                "def handle(args, db):\n"
                "    db.execute('VACUUM INTO ?', (args['path'],))\n"
                "    return {'written': True}\n"
            )
        },
        isolated=True,
    )

    call = world.call("write_host", {"path": str(exported)})

    assert not call.ok
    assert not exported.exists()


def test_an_isolated_handler_cannot_run_an_unlisted_sqlite_pragma(monkeypatch):
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world(
        {
            "change_journal": (
                "def handle(args, db):\n    return db.query('PRAGMA journal_mode')\n"
            )
        },
        isolated=True,
    )

    call = world.call("change_journal", {})

    assert not call.ok


def test_a_refusal_keeps_its_category():
    world = _world({}, isolated=True)
    with pytest.raises(ToolError) as refused:
        run_handler(
            HANDLERS["get_order"],
            "get_order",
            {"order_id": "nope"},
            Db(world.store),
            mode="process",
        )
    assert refused.value.category == "not_found"
    assert str(refused.value) == "not_found: No order 'nope'."


class _TypedStore:
    """A store whose rows carry the types PostgreSQL hands back."""

    def query(self, sql, params=()):
        return [
            {
                "amount": decimal.Decimal("84.20"),
                "posted": datetime.datetime(2026, 3, 2, 9, 0, tzinfo=datetime.UTC),
                "day": datetime.date(2026, 3, 2),
                "raw": b"\x00\x01",
            }
        ]

    def execute(self, sql, params=()):
        return 0


def test_values_keep_their_types_both_ways():
    source = (
        "def handle(args, db):\n"
        "    row = db.one('SELECT 1')\n"
        "    return {'row': row, 'doubled': row['amount'] * 2}\n"
    )

    value = run_handler(source, "typed", {}, Db(_TypedStore()), mode="process")

    assert value == {
        "row": _TypedStore().query("")[0],
        "doubled": decimal.Decimal("168.40"),
    }


def test_a_hung_handler_times_out_and_the_next_call_still_runs():
    world = _world({}, isolated=True)
    with pytest.raises(HandlerTimeout):
        run_handler(
            "def handle(args, db):\n    while True:\n        pass\n",
            "spin",
            {},
            Db(world.store),
            mode="process",
            timeout=1.0,
        )

    value = run_handler(
        HANDLERS["get_order"],
        "get_order",
        {"order_id": "O1"},
        Db(world.store),
        mode="process",
    )
    assert value["status"] == "open"


def _run(source: str, **extra):
    return run_handler(source, "t", {}, None, mode="process", **extra)


ONE = "def handle(args, db):\n    return 1\n"


@pytest.fixture
def started(monkeypatch):
    """Every child started in the test, and an empty pool before and after it."""
    handler_host._close_all()
    children = []

    class Child(handler_host._Child):
        def __init__(self, mode):
            super().__init__(mode)
            children.append(self)

    monkeypatch.setattr(handler_host, "_Child", Child)
    yield children
    handler_host._close_all()


def _alive(children) -> int:
    return sum(child.process.poll() is None for child in children)


def test_a_thread_per_call_shares_the_pool_instead_of_keeping_a_child_each(started):
    for _ in range(6):
        thread = threading.Thread(target=_run, args=(ONE,))
        thread.start()
        thread.join()

    assert len(started) == 1
    # More at once than the pool keeps: each gets a child, and only the pool's share outlives them.
    barrier = threading.Barrier(handler_host._MOST_IDLE + 3)
    threads = [
        threading.Thread(
            target=lambda: run_handler(
                "def handle(args, db):\n    return db.one('SELECT 1')\n",
                "t",
                {},
                types.SimpleNamespace(one=lambda *_args: barrier.wait(20)),
                mode="process",
            )
        )
        for _ in range(barrier.parties)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(started) == barrier.parties
    assert _alive(started) == handler_host._MOST_IDLE


def test_a_handler_that_prints_answers_and_its_stderr_never_blocks_it(started):
    noisy = (
        "import sys\n"
        "def handle(args, db):\n"
        "    print('diagnostic' * 1000)\n"
        "    sys.stderr.write('x' * 1000)\n"
        "    return 1\n"
    )

    # Together far more than a pipe holds.
    assert [_run(noisy, timeout=10) for _ in range(200)] == [1] * 200
    assert len(started) == 1
    assert len(started[0].stderr) <= handler_host._STDERR_TAIL_BYTES


def test_a_child_that_breaks_the_protocol_is_an_infrastructure_fault(started):
    with pytest.raises(HandlerHostError, match="malformed"):
        _run(
            "import os\n"
            "def handle(args, db):\n"
            "    os.write(1, b'not json\\n')\n"
            "    return 1\n"
        )
    with pytest.raises(HandlerHostError, match="last words"):
        _run(
            "import os\n"
            "def handle(args, db):\n"
            "    os.write(2, b'last words')\n"
            "    os._exit(3)\n"
        )

    assert _alive(started) == 0
    assert _run(ONE) == 1


def test_the_mapped_ids_come_from_the_callers_own_range(monkeypatch, tmp_path):
    subuid, subgid = tmp_path / "subuid", tmp_path / "subgid"
    subuid.write_text("svc-control:100000:65536\nsvc-tools:524288:1\n")
    subgid.write_text("svc-control:200000:65536\n2002:265536:1\n")
    monkeypatch.setattr(handler_host, "_SUBUID", subuid)
    monkeypatch.setattr(handler_host, "_SUBGID", subgid)
    users = {2000: "svc-control", 2001: "svc-agent", 2002: "svc-tools"}
    monkeypatch.setattr(
        handler_host.pwd,
        "getpwuid",
        lambda uid: types.SimpleNamespace(pw_name=users[uid]),
    )

    def mapped(uid: int) -> list[str]:
        monkeypatch.setattr(handler_host.os, "getuid", lambda: uid)
        return [
            one for one in handler_host._command("namespace") if one.startswith("--map-")
        ]

    assert mapped(2000) == ["--map-users=0:100000:1", "--map-groups=0:200000:1"]
    assert mapped(2002) == ["--map-users=0:524288:1", "--map-groups=0:265536:1"]
    with pytest.raises(HandlerHostError, match="no range"):
        mapped(2001)


def test_namespace_command_sets_no_new_privs_inside_unshare(monkeypatch, tmp_path):
    subuid, subgid = tmp_path / "subuid", tmp_path / "subgid"
    subuid.write_text("svc-tools:655360:1\n")
    subgid.write_text("svc-tools:655360:1\n")
    monkeypatch.setattr(handler_host, "_SUBUID", subuid)
    monkeypatch.setattr(handler_host, "_SUBGID", subgid)
    monkeypatch.setattr(handler_host.os, "getuid", lambda: 2002)
    monkeypatch.setattr(
        handler_host.pwd,
        "getpwuid",
        lambda uid: types.SimpleNamespace(pw_name="svc-tools"),
    )
    cmd = handler_host._command("namespace")
    assert "setpriv" in cmd
    idx = cmd.index("setpriv")
    assert cmd[idx : idx + 2] == ["setpriv", "--no-new-privs"]


def test_parse_subordinate_ranges_and_lookup(monkeypatch, tmp_path):
    sample = (
        "ubuntu:100000:65536\n"
        "svc-control:165536:65536\n"
        "svc-tools:655360:1\n"
        "# comment\n"
        "badline\n"
        "zero:900000:0\n"
    )
    parsed = handler_host.parse_subordinate_ranges(sample)
    assert parsed == {
        "ubuntu": [range(100000, 165536)],
        "svc-control": [range(165536, 231072)],
        "svc-tools": [range(655360, 655361)],
    }
    assert "svc-agent" not in parsed

    subuid = tmp_path / "subuid"
    subuid.write_text(sample, encoding="utf-8")
    monkeypatch.setattr(handler_host.os, "getuid", lambda: 2002)
    monkeypatch.setattr(
        handler_host.pwd,
        "getpwuid",
        lambda uid: types.SimpleNamespace(pw_name="svc-tools"),
    )
    assert handler_host._subordinate_id(subuid) == 655360

    monkeypatch.setattr(handler_host.os, "getuid", lambda: 2001)
    monkeypatch.setattr(
        handler_host.pwd,
        "getpwuid",
        lambda uid: types.SimpleNamespace(pw_name="svc-agent"),
    )
    with pytest.raises(HandlerHostError, match="no range"):
        handler_host._subordinate_id(subuid)


def test_parse_subordinate_ranges_rejects_numeric_uid_and_overlaps():
    with pytest.raises(HandlerHostError, match="numeric owner"):
        handler_host.parse_subordinate_ranges("2002:655360:1\n")

    with pytest.raises(HandlerHostError, match="overlapping subordinate range"):
        handler_host.parse_subordinate_ranges(
            "ubuntu:100000:65536\nsvc-control:100000:65536\n"
        )


def test_check_subordinate_ranges_passes_and_fails(tmp_path):
    subuid = tmp_path / "subuid"
    subgid = tmp_path / "subgid"
    valid = "ubuntu:100000:65536\nsvc-control:165536:65536\nsvc-tools:655360:1\n"
    subuid.write_text(valid, encoding="utf-8")
    subgid.write_text(valid, encoding="utf-8")
    handler_host.check_subordinate_ranges(subuid, subgid)

    # Fails if svc-agent has a subordinate range.
    subuid.write_text(valid + "svc-agent:231072:65536\n", encoding="utf-8")
    with pytest.raises(HandlerHostError, match="svc-agent"):
        handler_host.check_subordinate_ranges(subuid, subgid)

    # Fails if svc-tools has the wrong range.
    subuid.write_text("ubuntu:100000:65536\nsvc-control:165536:65536\nsvc-tools:296608:65536\n", encoding="utf-8")
    with pytest.raises(HandlerHostError, match="svc-tools"):
        handler_host.check_subordinate_ranges(subuid, subgid)


def _extract_python_c_probes(source: str) -> list[tuple[str, str]]:
    import ast
    import shlex

    tree = ast.parse(source)
    snippets: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(
                part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "x"
                for part in node.values
            )
        else:
            continue
        if " -c " not in text:
            continue
        try:
            tokens = shlex.split(text)
        except ValueError:
            continue
        for idx, tok in enumerate(tokens[:-2]):
            if tok.rsplit("/", 1)[-1] in {"python", "python3"} and tokens[idx + 1] == "-c":
                snippets.append((tok, tokens[idx + 2]))
    return snippets


def test_e2b_template_python_probes_compile():
    from pathlib import Path

    source = (Path(__file__).parents[2] / "scripts" / "e2b-template.py").read_text(encoding="utf-8")
    probes = _extract_python_c_probes(source)
    assert len(probes) >= 6
    for exe, code in probes:
        compile(code, "<probe>", "exec")
        if "fi.alk" in code:
            assert exe == "/opt/alk-venv/bin/python", (
                f"probe importing fi.alk must use /opt/alk-venv/bin/python (not {exe!r}): {code}"
            )


# --- which isolation an unset or odd setting gives ------------------------------------------------


@pytest.mark.parametrize(
    ("given", "mode"),
    [
        (None, "namespace"),
        ("", "namespace"),
        ("   ", "namespace"),
        ("\t\n", "namespace"),
        ("namespace", "namespace"),
        (" namespace ", "namespace"),
        ("process", "process"),
        ("in-process", None),
    ],
)
def test_the_setting_fails_closed_to_the_namespace(monkeypatch, given, mode):
    if given is None:
        monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    else:
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", given)

    assert handler_host.isolation_mode() == mode


@pytest.mark.parametrize("given", ["off", "none", "0", "false", "Namespace", "PROCESS", "inprocess"])
def test_an_unknown_setting_is_refused_rather_than_guessed(monkeypatch, given):
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", given)

    with pytest.raises(HandlerHostError, match="use one of namespace, process, in-process"):
        handler_host.isolation_mode()


def _captured(monkeypatch, function: str, answer) -> list[str]:
    modes: list[str] = []

    def isolated(*_args, mode, **_kwargs):
        modes.append(mode)
        return answer

    monkeypatch.setattr(handler_host, function, isolated)
    return modes


def test_an_environments_handler_with_nothing_set_runs_in_the_namespace(monkeypatch):
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    modes = _captured(monkeypatch, "run_handler", {"closed": "O1"})
    world = _world(HANDLERS, isolated=True)

    call = world.call("close_order", {"order_id": "O1"})

    assert call.ok, call.error
    assert modes == ["namespace"]
    # Nothing ran in this process: the stand-in child wrote nothing.
    assert world.store.query("SELECT status FROM orders") == [{"status": "open"}]


def test_a_handler_bound_to_an_agents_code_still_runs_in_process(monkeypatch):
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    modes = _captured(monkeypatch, "run_handler", None)
    world = _world(HANDLERS, isolated=False)

    call = world.call("close_order", {"order_id": "O1"})

    assert call.ok, call.error
    assert modes == []
    assert world.store.query("SELECT status FROM orders") == [{"status": "closed"}]


def test_the_explicit_opt_out_runs_an_environments_handler_in_process(monkeypatch):
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    modes = _captured(monkeypatch, "run_handler", None)
    world = _world(HANDLERS, isolated=True)

    call = world.call("close_order", {"order_id": "O1"})

    assert call.ok, call.error
    assert modes == []
    assert world.store.query("SELECT status FROM orders") == [{"status": "closed"}]


def test_an_unknown_setting_never_runs_the_handler_in_process(monkeypatch):
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "off")
    modes = _captured(monkeypatch, "run_handler", None)
    world = _world(HANDLERS, isolated=True)

    call = world.call("close_order", {"order_id": "O1"})

    assert not call.ok
    assert modes == []
    assert world.store.query("SELECT status FROM orders") == [{"status": "open"}]


@pytest.mark.parametrize("given", [None, "", "  ", "namespace"])
def test_an_environments_checks_and_setup_with_nothing_set_run_in_the_namespace(
    monkeypatch, given
):
    from fi.alk.harness.checks import run_check, run_world_check
    from fi.alk.harness.folder import apply_setup, check_ready
    from fi.alk.harness.scenario import Scenario
    from fi.alk.harness.world.handler_child import AuthoredOutcome

    if given is None:
        monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    else:
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", given)
    modes = _captured(monkeypatch, "run_authored", AuthoredOutcome(ok=True))
    world = _world(HANDLERS, isolated=True)
    # Code that would show it ran here: it fails when the stand-in child is bypassed.
    source = "def check(world, calls=None):\n    return 'ran in process'\n"
    scenario = Scenario(
        name="private",
        setup_code="def setup(world):\n    return 'ran in process'\n",
        ready_code="def ready(world):\n    return 'ran in process'\n",
    )

    assert run_check(source, world, []).held
    assert run_world_check(source, world).held
    assert apply_setup(scenario, world).ok
    assert check_ready(scenario, world).ok
    assert modes == ["namespace"] * 4


def test_a_release_tool_server_with_nothing_set_runs_its_handlers_in_the_namespace(monkeypatch):
    from fi.alk.harness import world_tools

    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    modes: list[str] = []

    def isolated(*_args, mode, **_kwargs):
        modes.append(mode)
        return {"isolated": True}

    monkeypatch.setattr(world_tools, "run_handler", isolated)
    source = "def handle(args, db):\n    return {'isolated': False}\n"
    tools = world_tools.WorldTools(
        {"lookup": (source, compile(source, "<handler:lookup>", "exec"))},
        [],
        "postgresql://nowhere/world",
    )

    assert tools._run(object(), "lookup", {}) == {"isolated": True}
    assert modes == ["namespace"]

    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    assert tools._run(object(), "lookup", {}) == {"isolated": False}
    assert modes == ["namespace"]


def test_a_namespace_that_cannot_be_made_is_refused_and_says_what_to_set(monkeypatch, tmp_path):
    monkeypatch.setattr(handler_host, "_SUBUID", tmp_path / "missing")

    with pytest.raises(HandlerHostError, match="ALK_HANDLER_ISOLATION=process"):
        handler_host._command("namespace")


def test_a_namespace_that_cannot_be_made_never_runs_the_code_in_the_caller(monkeypatch, tmp_path):
    from fi.alk.harness.checks import run_check, run_world_check
    from fi.alk.harness.folder import apply_setup, check_ready
    from fi.alk.harness.scenario import Scenario

    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    # No subordinate id range, as on a host that was never set up for the namespace.
    monkeypatch.setattr(handler_host, "_SUBUID", tmp_path / "missing")
    monkeypatch.setattr(handler_host, "_idle", [])
    world = _world(HANDLERS, isolated=True)

    call = world.call("close_order", {"order_id": "O1"})

    assert not call.ok
    assert "ALK_HANDLER_ISOLATION=process" in call.error
    assert world.store.query("SELECT status FROM orders") == [{"status": "open"}]

    # Code that passes wherever it runs: only a refusal shows it was not run in the caller.
    source = "def check(world, calls=None):\n    return None\n"
    scenario = Scenario(
        name="private",
        setup_code="def setup(world):\n    return None\n",
        ready_code="def ready(world):\n    return None\n",
    )
    for run in (
        lambda: run_check(source, world, []),
        lambda: run_world_check(source, world),
        lambda: apply_setup(scenario, world),
        lambda: check_ready(scenario, world),
    ):
        with pytest.raises(HandlerHostError, match="ALK_HANDLER_ISOLATION=process"):
            run()


def _refusing_namespace(monkeypatch) -> None:
    """A child that starts and then exits at once, as `unshare` does on a host whose kernel or
    container profile refuses the namespace after the command itself was found."""
    refused = [
        sys.executable,
        "-I",
        "-c",
        "import sys; sys.stderr.write('unshare: Operation not permitted'); sys.exit(1)",
    ]
    monkeypatch.setattr(handler_host, "_command", lambda _mode: refused)
    # Not an idle child an earlier test put back, which would answer.
    monkeypatch.setattr(handler_host, "_idle", [])


def test_a_namespace_refused_after_it_started_says_what_to_set(monkeypatch):
    _refusing_namespace(monkeypatch)

    with pytest.raises(HandlerHostError) as raised:
        run_handler(HANDLERS["get_order"], "get_order", {}, None, mode="namespace")

    assert "Operation not permitted" in str(raised.value)
    assert "ALK_HANDLER_ISOLATION=process" in str(raised.value)


def test_a_plain_child_that_exits_is_not_told_to_drop_the_namespace(monkeypatch):
    _refusing_namespace(monkeypatch)

    with pytest.raises(HandlerHostError) as raised:
        run_handler(HANDLERS["get_order"], "get_order", {}, None, mode="process")

    assert "ALK_HANDLER_ISOLATION" not in str(raised.value)

def test_the_handler_process_failing_is_never_a_refusal_whatever_the_signature_names():
    from fi.alk.harness.world.handler_host import HandlerHostError
    from fi.alk.harness.world.runtime import _is_refusal

    assert not _is_refusal(HandlerHostError("the isolated handler process exited"), "raises RuntimeError when not found")


def test_process_command_argv_elements_stay_well_below_linux_max_arg_strlen():
    # Linux caps any single argv string at MAX_ARG_STRLEN (128 KiB). world_door.py is sent over
    # stdin during child bootstrap so every argv element stays well below 96 KiB.
    cmd = handler_host._command("process")
    assert all(len(arg.encode("utf-8")) < 96 * 1024 for arg in cmd), [
        len(arg.encode("utf-8")) for arg in cmd
    ]


def test_isolated_authored_check_bootstraps_world_door_over_stdin():
    world = _world(HANDLERS, isolated=True)
    call = world.call("get_order", {"order_id": "O1"})
    outcome = handler_host.run_authored(
        "def check(world, calls=None):\n"
        "    assert calls and calls[0].name == 'get_order'\n"
        "    return None\n",
        world,
        kind="check",
        name="check_world_door_bootstrap",
        calls=[call],
        mode="process",
    )
    assert outcome.ok, outcome.said


def _configure_subordinate_ids(monkeypatch, tmp_path):
    subuid, subgid = tmp_path / "subuid", tmp_path / "subgid"
    subuid.write_text("svc-tools:655360:1\n", encoding="utf-8")
    subgid.write_text("svc-tools:655360:1\n", encoding="utf-8")
    monkeypatch.setattr(handler_host, "_SUBUID", subuid)
    monkeypatch.setattr(handler_host, "_SUBGID", subgid)
    monkeypatch.setattr(handler_host.os, "getuid", lambda: 2002)
    monkeypatch.setattr(
        handler_host.pwd,
        "getpwuid",
        lambda uid: types.SimpleNamespace(pw_name="svc-tools"),
    )


def test_command_defaults_match_handler_child_and_1m_tmp(monkeypatch, tmp_path):
    _configure_subordinate_ids(monkeypatch, tmp_path)

    assert handler_host._command("process") == [
        sys.executable,
        "-B",
        "-I",
        "-c",
        handler_host._CHILD,
    ]
    namespace_command = handler_host._command("namespace")
    mount_script = namespace_command[namespace_command.index("-ec") + 1]
    for hidden_path in ("/work", "/run", "/home", "/tmp"):
        assert f"mount -t tmpfs -o size=1m,mode=0755 none {hidden_path}" in mount_script
    assert namespace_command[-5:] == [
        sys.executable,
        "-B",
        "-I",
        "-c",
        handler_host._CHILD,
    ]


def test_command_accepts_optional_program_and_tmp_size(monkeypatch, tmp_path):
    _configure_subordinate_ids(monkeypatch, tmp_path)
    custom_program = "import sys; sys.stdout.write('{}\\n')"

    assert handler_host._command("process", program=custom_program) == [
        sys.executable,
        "-B",
        "-I",
        "-c",
        custom_program,
    ]
    namespace_command = handler_host._command(
        "namespace", program=custom_program, tmp_size="64m"
    )
    mount_script = namespace_command[namespace_command.index("-ec") + 1]
    assert "mount -t tmpfs -o size=64m,mode=0755 none /tmp" in mount_script
    for hidden_path in ("/work", "/run", "/home"):
        assert f"mount -t tmpfs -o size=1m,mode=0755 none {hidden_path}" in mount_script
    assert namespace_command[-5:] == [sys.executable, "-B", "-I", "-c", custom_program]
    assert handler_host._WORLD_DOOR not in namespace_command


@pytest.mark.parametrize("bad_program", ["", "   "])
def test_command_rejects_blank_program(bad_program):
    with pytest.raises(ValueError, match="program"):
        handler_host._command("process", program=bad_program)


@pytest.mark.parametrize(
    "bad_tmp_size",
    ["", "0", "0m", "-1m", "64m; id", "1m,exec", "64m\n", "abc"],
)
def test_command_rejects_invalid_tmp_size(bad_tmp_size):
    with pytest.raises(ValueError, match="tmpfs size"):
        handler_host._command("process", tmp_size=bad_tmp_size)


def test_child_runs_optional_program_in_process_mode():
    import time

    echo_program = (
        "import json, sys\n"
        "message = json.loads(sys.stdin.readline())\n"
        "sys.stdout.write(json.dumps({'echo': message['ping']}) + '\\n')\n"
        "sys.stdout.flush()\n"
    )
    child = handler_host._Child("process", program=echo_program, tmp_size="8m")
    try:
        child.send({"ping": "ok"})
        assert child.receive(time.monotonic() + 10.0) == {"echo": "ok"}
    finally:
        child.close()


def test_child_forwards_optional_program_and_tmp_size_to_command(monkeypatch):
    seen = []
    custom_program = "import sys; sys.exit(0)"

    def fake_command(mode, *, program=None, tmp_size=None):
        seen.append((mode, program, tmp_size))
        return [sys.executable, "-I", "-c", "import sys; sys.stdin.readline()"]

    monkeypatch.setattr(handler_host, "_command", fake_command)
    child = handler_host._Child("namespace", program=custom_program, tmp_size="64m")
    try:
        assert seen == [("namespace", custom_program, "64m")]
    finally:
        child.close()
