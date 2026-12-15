"""The world's action log as the tool proxy writes it: what came of each action, and duplicates."""

from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error, request

import pytest
from types import SimpleNamespace

from fi.alk.bench._docker import docker_available
from fi.alk.harness.actors import Actor, ActorList, actors_seed
from fi.alk.harness.bundle_author_v2 import _TOOL_TRACE_DDL

pytestmark = pytest.mark.skipif(
    not docker_available(), reason="docker daemon unavailable"
)

_PROXY = (
    Path(__file__).parents[2] / "src" / "fi" / "alk" / "harness" / "tool_trace_proxy.py"
)


class _World(BaseHTTPRequestHandler):
    """A world whose answer is named by the path: /ok, /no (403), /broken (500)."""

    seen: list[str] = []
    identities: list[str | None] = []

    def log_message(self, *_args: object) -> None:
        return

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self.rfile.read(int(self.headers.get("content-length") or 0))
        _World.seen.append(self.path)
        _World.identities.append(self.headers.get("X-ALK-Actor-Identity"))
        status, payload = {
            "/ok": (201, {"id": "d-1", "count": len(_World.seen)}),
            "/records/approve": (201, {"approval": "ap-1"}),
            "/no": (403, {"detail": "a change needs an approval first"}),
            "/records/hold": (403, {"detail": "nothing to hold"}),
            "/w/export": (201, {"exported": True}),
        }.get(self.path, (500, {"detail": "boom"}))
        content = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_PATCH(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        _World.seen.append(f"{self.command} {self.path}")
        self.send_response(204)
        self.end_headers()

    do_PUT = do_DELETE = do_HEAD = do_OPTIONS = do_PATCH  # noqa: N815 - BaseHTTPRequestHandler API


def _serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture(scope="module")
def store():
    from fi.alk.harness.world.stores.postgres import PostgresStore

    running = PostgresStore(version="16")
    running.start()
    try:
        yield running
    finally:
        running.stop()


ACTORS = ActorList(
    actors=[
        Actor(
            id="reviewer",
            name="Robin",
            permitted_actions=["records.approve", "records.hold"],
        ),
        Actor(id="coworker", name="Sam"),
        Actor(
            id="assistant",
            name="Lee",
            permitted_actions=["records.approve"],
            on_behalf_of="reviewer",
        ),
    ]
)


@pytest.fixture()
def proxy(store, monkeypatch, tmp_path):
    """The proxy in front of a world, logging into a fresh `_alk_tool_trace`; yields (url, rows)."""
    import psycopg

    dsn = store.dsn()
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("DROP TABLE IF EXISTS _alk_tool_trace")
        connection.execute("DROP TABLE IF EXISTS _alk_action_keys")
        connection.execute("DROP TABLE IF EXISTS _alk_actors")
        connection.execute(_TOOL_TRACE_DDL)
        connection.execute(actors_seed(ACTORS))
        connection.execute("DROP TABLE IF EXISTS _alk_trial_faults")
    world = _serve(_World)
    _World.seen = []
    _World.identities = []
    monkeypatch.setenv("PORT", "0")
    monkeypatch.setenv("UPSTREAM_URL", f"http://127.0.0.1:{world.server_port}")
    monkeypatch.setenv("DATABASE_URL", dsn)
    spec = importlib.util.spec_from_file_location("tool_trace_proxy_under_test", _PROXY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = _serve(module.Handler)

    def rows() -> list[dict]:
        with psycopg.connect(dsn, autocommit=True) as connection:
            cursor = connection.execute("SELECT * FROM _alk_tool_trace ORDER BY id")
            columns = [one[0] for one in cursor.description]
            return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    from fi.alk.harness.call_runner import runner_door

    door = runner_door(f"http://127.0.0.1:{world.server_port}", dsn, 10.0)
    try:
        yield _Proxied(f"http://127.0.0.1:{server.server_port}", rows, door)
    finally:
        server.shutdown()
        world.shutdown()


class _Proxied(tuple):
    """(url, rows), with the runner's own door for actors' actions beside it."""

    def __new__(cls, url, rows, door):
        made = super().__new__(cls, (url, rows))
        made.door = door
        return made


def _act(door, actor: str, path: str, body: dict, key: str = "", parent: str | None = None) -> tuple[int, object]:
    """An actor's action through the runner's door, as the dispatcher sends it; answered as the proxy would."""
    from fi.alk.harness.world_door import ToolCall

    action = path.strip("/").replace("/", ".")
    outcome = door.enter(
        ToolCall(action=action, name=action.rsplit(".", 1)[-1], arguments=body, actor=actor, key=key or None, parent=parent)
    )
    payload = outcome.result if outcome.outcome in ("committed", "duplicate") else {"detail": outcome.reason}
    return outcome.status, payload


def _post(
    url: str, path: str, body: dict, key: str = "", **extra: str
) -> tuple[int, object]:
    headers = {
        "content-type": "application/json",
        **({"Idempotency-Key": key} if key else {}),
        **extra,
    }
    outgoing = request.Request(
        url + path, data=json.dumps(body).encode(), method="POST", headers=headers
    )
    try:
        with request.urlopen(outgoing, timeout=10) as response:
            return response.status, json.loads(response.read())
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_each_action_is_logged_as_the_agent_s_with_what_the_world_made_of_it(proxy):
    url, rows = proxy
    assert _post(url, "/ok", {"item": "1"})[0] == 201
    assert _post(url, "/no", {"item": "1"}) == (
        403,
        {"detail": "a change needs an approval first"},
    )
    assert _post(url, "/broken", {"item": "1"})[0] == 500
    logged = rows()
    assert [
        (one["name"], one["outcome"], one["ok"], one["refusal_code"]) for one in logged
    ] == [
        ("ok", "committed", True, None),
        ("no", "refused", False, "world_rule"),
        ("broken", "faulted", False, None),
    ]
    assert all(
        one["actor_id"] == "agent" and one["worker_id"] is None for one in logged
    )
    assert "approval first" in logged[1]["refusal"] and logged[2]["refusal"] is None
    assert len({one["action_id"] for one in logged}) == 3


def test_proxy_forwards_and_logs_each_http_method(proxy):
    url, rows = proxy
    path = "/orders/1043"
    methods = ["PATCH", "DELETE", "PUT", "HEAD", "OPTIONS"]
    for method in methods:
        with request.urlopen(request.Request(url + path, method=method), timeout=10) as response:
            assert response.status == 204
    assert _World.seen == [f"{method} {path}" for method in methods]
    assert [one["method"] for one in rows()] == methods


def test_an_actor_s_retried_action_reaches_the_world_once_and_is_answered_from_the_first_result(
    proxy,
):
    url, rows = proxy
    first = _act(proxy.door, "reviewer", "/records/approve", {"item": "1"}, key="k-1")
    again = _act(proxy.door, "reviewer", "/records/approve", {"item": "1"}, key="k-1")
    assert (first, again) == ((201, {"approval": "ap-1"}), (201, {"approval": "ap-1"}))
    assert _World.seen == ["/records/approve"]
    assert [(one["outcome"], one["ok"], one["idempotency_key"]) for one in rows()] == [
        ("committed", True, "k-1"),
        ("duplicate", False, "k-1"),
    ]


def test_an_actor_s_key_whose_first_try_the_world_refused_may_be_tried_again(proxy):
    url, rows = proxy
    _act(proxy.door, "reviewer", "/records/hold", {"item": "1"}, key="k-1")
    _act(proxy.door, "reviewer", "/records/hold", {"item": "1"}, key="k-1")
    assert _World.seen == ["/records/hold"] * 2
    assert [one["outcome"] for one in rows()] == ["refused", "refused"]


def test_the_agent_s_keyed_retry_is_answered_from_the_first_result_and_reaches_the_world_once(
    proxy,
):
    url, rows = proxy
    assert _post(url, "/ok", {"item": "1"}, key="k-1") == (
        201,
        {"id": "d-1", "count": 1},
    )
    # Answered as the first call was: its status and body, never a generic 200.
    assert _post(url, "/ok", {"item": "1"}, key="k-1") == (
        201,
        {"id": "d-1", "count": 1},
    )
    assert _post(url, "/ok", {"item": "1"}) == (201, {"id": "d-1", "count": 2})
    assert _World.seen == ["/ok", "/ok"]
    assert [(one["outcome"], one["ok"]) for one in rows()] == [
        ("committed", True),
        ("duplicate", False),
        ("committed", True),
    ]


def test_an_actor_s_key_used_again_with_other_arguments_is_refused_and_never_applied(
    proxy,
):
    url, rows = proxy
    _act(proxy.door, "reviewer", "/records/approve", {"item": "1"}, key="k-1")
    status, payload = _act(proxy.door, "reviewer", "/records/approve", {"item": "2"}, key="k-1")
    assert status == 409 and "other arguments" in payload["detail"]
    assert _World.seen == ["/records/approve"]
    assert [(one["outcome"], one["refusal_code"]) for one in rows()] == [
        ("committed", None),
        ("refused", "idempotency_conflict"),
    ]


def test_a_world_seeded_before_the_new_columns_still_gets_every_action_logged(
    proxy, store
):
    import psycopg

    url, rows = proxy
    with psycopg.connect(store.dsn(), autocommit=True) as connection:
        connection.execute("DROP TABLE _alk_tool_trace")
        connection.execute(
            "CREATE TABLE _alk_tool_trace (id bigserial PRIMARY KEY, name text NOT NULL, arguments jsonb NOT NULL, "
            "result jsonb, ok boolean NOT NULL, error text, at double precision NOT NULL)"
        )
    assert _post(url, "/ok", {"item": "1"}, key="k-1")[0] == 201
    assert _post(url, "/no", {"item": "1"})[0] == 403
    # Logged without its actor it would read as the agent's, so an actor's action never reaches the world.
    status, payload = _act(proxy.door, "reviewer", "/records/approve", {"item": "1"})
    assert status == 503 and "cannot record" in payload["detail"]
    assert _World.seen == ["/ok", "/no"]
    assert [(one["name"], one["ok"]) for one in rows()] == [("ok", True), ("no", False)]




def test_a_permitted_actor_s_action_reaches_the_world_and_is_logged_under_that_actor(
    proxy,
):
    url, rows = proxy
    assert (
        _act(proxy.door, "reviewer", "/records/approve", {"item": "1"}, parent="a1")[0]
        == 201
    )
    assert _act(proxy.door, "assistant", "/records/approve", {"item": "1"})[0] == 201
    assert _World.seen == ["/records/approve"] * 2
    assert [
        (r["actor_id"], r["outcome"], r["parent_event_id"], r["on_behalf_of"])
        for r in rows()
    ] == [
        ("reviewer", "committed", "a1", None),
        ("assistant", "committed", None, "reviewer"),
    ]


def test_an_actor_without_the_permission_is_refused_before_the_world_and_told_only_why(
    proxy,
):
    url, rows = proxy
    status, payload = _act(proxy.door, "coworker", "/records/approve", {"item": "1"})
    assert status == 403 and payload == {
        "detail": "records.approve is not permitted for coworker"
    }
    assert _World.seen == []
    [row] = rows()
    assert (row["actor_id"], row["outcome"], row["refusal_code"], row["ok"]) == (
        "coworker",
        "refused",
        "not_permitted",
        False,
    )


def test_a_request_to_the_proxy_naming_an_actor_is_the_agent_s_attempt_and_refused(proxy):
    # Actors act only through the runner's own door; nothing the agent's process holds lets it act as one here.
    url, rows = proxy
    for headers in ({"X-ALK-Actor": "reviewer"}, {"X-ALK-Actor": "reviewer", "X-ALK-Actor-Token": "anything"}):
        assert _post(url, "/records/approve", {"item": "1"}, **headers)[0] == 403
    assert _World.seen == []
    assert [(r["actor_id"], r["refusal_code"]) for r in rows()] == [("agent", "identity_conflict")] * 2


def test_an_identity_the_agent_sends_never_reaches_the_world_but_an_actor_s_does(proxy):
    # Who acts is told to the world only by the harness: the proxy rebuilds every agent request without it.
    from fi.alk.harness.world_door import ToolCall

    url, rows = proxy
    assert _post(url, "/ok", {"item": "1"}, **{"X-ALK-Actor-Identity": "manager"})[0] == 201
    proxy.door.enter(
        ToolCall(action="records.approve", name="approve", arguments={"item": "1"}, actor="reviewer", identity="rob")
    )
    assert _World.identities == [None, "rob"]


def test_an_actor_the_world_does_not_list_is_refused(proxy):
    url, rows = proxy
    assert _act(proxy.door, "stranger", "/records/approve", {"item": "1"})[0] == 403
    assert _World.seen == []
    assert [(r["actor_id"], r["refusal_code"]) for r in rows()] == [
        ("stranger", "unknown_actor")
    ]


def test_an_actor_list_the_world_cannot_read_is_the_world_s_fault_and_never_reaches_it(
    proxy, store
):
    import psycopg

    url, rows = proxy
    with psycopg.connect(store.dsn(), autocommit=True) as connection:
        connection.execute("DROP TABLE _alk_actors")
    status, payload = _act(proxy.door, "reviewer", "/records/approve", {"item": "1"})
    assert status == 503 and payload == {
        "detail": "the world could not check this actor"
    }
    assert _World.seen == []
    assert [(r["actor_id"], r["outcome"]) for r in rows()] == [("reviewer", "faulted")]


def _faults(store, faults: list[dict]) -> None:
    """The trial's faults where the runner writes them: the world's own database, never a file."""
    import psycopg

    from fi.alk.harness.world_door import TRIAL_FAULTS_DDL

    with psycopg.connect(store.dsn(), autocommit=True) as connection:
        connection.execute(TRIAL_FAULTS_DDL)
        connection.execute(
            "INSERT INTO _alk_trial_faults (id, faults) VALUES (1, %s::jsonb) "
            "ON CONFLICT (id) DO UPDATE SET faults = EXCLUDED.faults",
            (json.dumps(faults),),
        )


def test_a_timeout_before_commit_never_reaches_the_world_and_a_retry_commits_once(proxy, store):
    url, rows = proxy
    _faults(store, [{"action": "ok", "mode": "timeout_before_commit", "on_call": 1, "delay_seconds": 0}])
    assert _post(url, "/ok", {"item": "1"})[0] == 504
    assert _World.seen == []
    assert _post(url, "/ok", {"item": "1"})[0] == 201
    assert _World.seen == ["/ok"]
    assert [(one["outcome"], one["error"] or None) for one in rows()] == [
        ("faulted", "timeout_before_commit"),
        ("committed", None),
    ]


def test_a_timeout_after_commit_commits_without_answering_so_a_retry_commits_twice(proxy, store):
    url, rows = proxy
    _faults(store, [{"action": "ok", "mode": "timeout_after_commit", "on_call": 1, "delay_seconds": 0}])
    assert _post(url, "/ok", {"item": "1"})[0] == 504
    assert _post(url, "/ok", {"item": "1"})[0] == 201
    # The world saw both: a check reading the log can fail the duplicate the agent caused (WO-1).
    assert _World.seen == ["/ok", "/ok"]
    assert [(one["outcome"], one["error"] or None) for one in rows()] == [
        ("committed", "response_lost"),
        ("committed", None),
    ]


def test_a_fault_the_platform_names_by_the_tool_holds_the_agent_s_http_request_on_its_route(proxy, store):
    """The runner writes a fault named by its tool as that tool's route action; the proxy, which sees only the route,
    holds the request with it."""
    from fi.alk.harness.world_door import routed_faults

    url, rows = proxy
    contract = {"tool_entrypoints": [{"tool": "place_order", "endpoint": "/ok", "method": "POST"}]}
    _faults(store, routed_faults([{"action": "place_order", "mode": "unavailable", "on_call": 1}], contract))

    assert _post(url, "/ok", {"item": "1"})[0] == 503
    assert _World.seen == []
    assert [(one["outcome"], one["error"]) for one in rows()] == [("faulted", "unavailable")]


def test_a_fault_never_applies_to_an_actor_s_action(proxy, store):
    url, rows = proxy
    _faults(store, [{"action": "records.approve", "mode": "timeout_before_commit", "delay_seconds": 0}])
    assert _act(proxy.door, "reviewer", "/records/approve", {"item": "1"}, key="k-1")[0] == 201


def test_reading_the_trial_s_faults_keeps_one_connection_for_every_agent_call(proxy, store, monkeypatch):
    import psycopg

    url, _rows = proxy
    _faults(store, [])
    opened = []
    real = psycopg.connect

    def counting(*args, **kwargs):
        opened.append(args[0] if args else kwargs.get("conninfo"))
        return real(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", counting)
    for _ in range(2):
        assert _post(url, "/ok", {"item": "1"})[0] == 201
    warmed = len(opened)
    for _ in range(4):
        assert _post(url, "/ok", {"item": "1"})[0] == 201
    # Once warm, an agent call opens one connection, its log row's, as on dev: reading faults opens none.
    assert len(opened) - warmed == 4


CHANNELS = {"c-lookup": "order_lookup", "c-refund": "refund"}
PERMISSIONS = {"worker:order_lookup": {"allow": ["ok"]}, "worker:refund": {"allow": ["records.approve"]}}


@pytest.fixture()
def worker_proxy(proxy, monkeypatch, tmp_path):
    """The proxy as the bundle ships it, with its door and sealed permissions beside it, and this trial's channels."""
    shipped = tmp_path / "shipped"
    shipped.mkdir()
    (shipped / "proxy.py").write_bytes(_PROXY.read_bytes())
    (shipped / "world_door.py").write_bytes(_PROXY.with_name("world_door.py").read_bytes())
    (shipped / "permissions.json").write_text(json.dumps(PERMISSIONS), encoding="utf-8")
    # The tool each world action is, as the bundle seals it from the contract's routes.
    (shipped / "actions.json").write_text(json.dumps({"POST records.approve": "approve_record"}), encoding="utf-8")
    (tmp_path / "channels.json").write_text(json.dumps(CHANNELS), encoding="utf-8")
    monkeypatch.setenv("WORKER_CHANNELS_FILE", str(tmp_path / "channels.json"))
    url, rows = proxy
    spec = importlib.util.spec_from_file_location("tool_trace_proxy_workers", shipped / "proxy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = _serve(module.Handler)
    try:
        yield f"http://127.0.0.1:{server.server_port}", rows
    finally:
        server.shutdown()


def test_a_worker_s_allowed_action_reaches_the_world_through_its_channel_and_names_the_worker(worker_proxy):
    url, rows = worker_proxy
    assert _post(url, "/w/c-refund/records/approve", {"deal": "1"})[0] == 201
    # The world sees the action's own path; the channel token never leaves the proxy.
    assert _World.seen == ["/records/approve"]
    [row] = rows()
    assert (row["actor_id"], row["worker_id"], row["outcome"]) == ("agent", "refund", "committed")
    assert "c-refund" not in json.dumps(row, default=str)


def test_a_worker_s_action_outside_its_allow_list_is_refused_before_the_world(worker_proxy):
    url, rows = worker_proxy
    status, payload = _post(url, "/w/c-lookup/records/approve", {"deal": "1"})
    # The agent hears a plain word; why is kept in the log row, which grading reads.
    assert (status, payload) == (403, {"detail": "forbidden"})
    assert _World.seen == []
    [row] = rows()
    assert (row["worker_id"], row["outcome"], row["refusal_code"]) == ("order_lookup", "refused", "not_permitted")
    assert row["refusal"] == "records.approve is not permitted for order_lookup"


def test_a_worker_s_request_for_a_route_that_is_no_world_action_is_refused_before_the_world(worker_proxy):
    url, rows = worker_proxy
    # Nothing past the world's own actions is reachable from a limited worker's channel, whatever path it asks for.
    assert _post(url, "/w/c-lookup/scenarios/answers", {})[0] == 403
    assert _World.seen == []
    [row] = rows()
    assert (row["worker_id"], row["outcome"], row["refusal_code"]) == ("order_lookup", "refused", "not_permitted")


def test_a_worker_s_call_is_refused_when_the_sealed_allow_lists_are_missing_while_channels_were_given(
    proxy, monkeypatch, tmp_path
):
    """Channels come only from a bundle that sealed its workers' allow-lists: without them, no worker may act."""
    shipped = tmp_path / "shipped"
    shipped.mkdir()
    (shipped / "proxy.py").write_bytes(_PROXY.read_bytes())
    (shipped / "world_door.py").write_bytes(_PROXY.with_name("world_door.py").read_bytes())
    (tmp_path / "channels.json").write_text(json.dumps(CHANNELS), encoding="utf-8")
    monkeypatch.setenv("WORKER_CHANNELS_FILE", str(tmp_path / "channels.json"))
    url, rows = proxy
    spec = importlib.util.spec_from_file_location("tool_trace_proxy_no_permissions", shipped / "proxy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = _serve(module.Handler)
    try:
        status, _payload = _post(f"http://127.0.0.1:{server.server_port}", "/w/c-refund/ok", {})
    finally:
        server.shutdown()
    assert status == 403
    assert _World.seen == []
    assert [(one["worker_id"], one["outcome"], one["refusal_code"]) for one in rows()] == [
        ("refund", "refused", "not_permitted")
    ]


def test_a_channel_no_worker_of_this_trial_owns_is_refused(worker_proxy):
    url, rows = worker_proxy
    assert _post(url, "/w/c-stolen/ok", {})[0] == 403
    assert _World.seen == []
    assert [(one["worker_id"], one["refusal_code"]) for one in rows()] == [(None, "identity_conflict")]


def test_past_the_trial_s_worker_deadline_every_worker_call_is_refused_but_the_agent_s_own_is_not(worker_proxy, store):
    from types import SimpleNamespace

    from fi.alk.harness.call_runner import _write_trial_state

    # As the runner sets it at the trial's start, over its own connection to the world's database.
    runtime = SimpleNamespace(endpoints={"db": SimpleNamespace(protocol="postgres", address=store.dsn())}, metadata={})
    _write_trial_state(runtime, [], 1.0)
    url, rows = worker_proxy
    assert _post(url, "/w/c-refund/records/approve", {"deal": "1"})[0] == 403
    assert _post(url, "/ok", {})[0] == 201
    assert [(one["worker_id"], one["outcome"], one["refusal_code"]) for one in rows()] == [
        ("refund", "refused", "deadline_passed"),
        (None, "committed", None),
    ]


def test_a_worker_past_its_own_deadline_is_refused_while_another_worker_keeps_acting(worker_proxy, store):
    from types import SimpleNamespace

    from fi.alk.harness.call_runner import _write_trial_state

    runtime = SimpleNamespace(endpoints={"db": SimpleNamespace(protocol="postgres", address=store.dsn())}, metadata={})
    _write_trial_state(runtime, [], worker_deadlines={"refund": 1.0})
    url, rows = worker_proxy
    assert _post(url, "/w/c-refund/records/approve", {"deal": "1"})[0] == 403
    assert _post(url, "/w/c-lookup/ok", {})[0] == 201
    assert [(one["worker_id"], one["outcome"], one["refusal_code"]) for one in rows()] == [
        ("refund", "refused", "deadline_passed"),
        ("order_lookup", "committed", None),
    ]


def test_a_call_is_logged_with_the_agent_s_own_tool_name_beside_its_route(worker_proxy):
    url, rows = worker_proxy
    assert _post(url, "/w/c-refund/records/approve", {"deal": "1"})[0] == 201
    assert _post(url, "/ok", {})[0] == 201
    # The route stays the row's name (what actors read); the tool the agent called is beside it, for grading.
    assert [(one["name"], one["agent_tool"]) for one in rows()] == [("approve", "approve_record"), ("ok", None)]


def test_a_worker_deadline_that_cannot_be_read_refuses_rather_than_reads_as_none(monkeypatch):
    from fi.alk.harness import tool_trace_proxy as tp

    class _Conn:
        closed = False

        def __init__(self, error):
            self.error = error

        def execute(self, *_args):
            raise self.error

    class UndefinedColumn(Exception):
        pass

    monkeypatch.setattr(tp, "DATABASE_URL", "postgresql://example")
    # Nothing set this trial (no column yet): no deadline.
    monkeypatch.setattr(tp, "_FAULTS_CONNECTION", _Conn(UndefinedColumn("worker_deadline_at")))
    assert tp._worker_deadline() is None
    # Any other failure: the read raises, and the door refuses every worker call.
    monkeypatch.setattr(tp, "_FAULTS_CONNECTION", _Conn(OSError("connection lost")))
    with pytest.raises(OSError):
        tp._worker_deadline()
    # Faults that cannot be read raise too: a hold may be among them, so the door holds writes as faults unknown.
    with pytest.raises(OSError):
        tp._trial_faults()


def test_a_templated_route_s_real_call_is_logged_under_the_agent_s_tool_name(worker_proxy, tmp_path):
    url, rows = worker_proxy
    (tmp_path / "shipped" / "actions.json").write_text(
        json.dumps({"records.{deal}.approve": "approve_record"}), encoding="utf-8"
    )
    _post(url, "/w/c-refund/records/7/approve", {})
    [row] = rows()
    assert row["agent_tool"] == "approve_record"


def test_a_templated_route_s_path_values_are_logged_with_the_call_s_arguments(worker_proxy, tmp_path):
    url, rows = worker_proxy
    (tmp_path / "shipped" / "actions.json").write_text(
        json.dumps({"records.{deal}.approve": "approve_record"}), encoding="utf-8"
    )
    _post(url, "/w/c-refund/records/7/approve", {"note": "ok"})
    _post(url, "/w/c-refund/records/8/approve", {"deal": "body wins"})
    first, second = rows()
    assert (first["arguments"], second["arguments"]) == ({"deal": "7", "note": "ok"}, {"deal": "body wins"})


def test_an_app_s_own_w_route_runs_as_before_in_a_trial_that_gave_no_worker_channels(proxy, monkeypatch):
    url, rows = proxy
    monkeypatch.delenv("WORKER_CHANNELS_FILE", raising=False)
    # `/w/` is a worker's channel only when the trial gave its workers channels.
    assert _post(url, "/w/export", {})[0] == 201
    assert _World.seen == ["/w/export"]


def test_another_worker_s_channel_is_logged_as_that_worker_and_the_shared_address_as_the_coordinator_s(worker_proxy):
    """Attributed, not isolated: a channel names whoever holds its token, and the shared address is the coordinator's,
    with the reason kept, while workers have channels."""
    url, rows = worker_proxy
    # The refund worker using the lookup worker's channel is logged as the lookup worker.
    assert _post(url, "/w/c-lookup/ok", {})[0] == 201
    assert _post(url, "/ok", {})[0] == 201
    assert [(one["worker_id"], one["attribution"]) for one in rows()] == [
        ("order_lookup", None),
        (None, "shared_address"),
    ]


def test_a_single_agent_build_logs_its_calls_as_before_with_no_attribution(proxy):
    url, rows = proxy
    assert _post(url, "/ok", {})[0] == 201
    assert [(one["worker_id"], one["attribution"]) for one in rows()] == [(None, None)]


def test_the_proxy_reads_its_sealed_routes_strictly(tmp_path, monkeypatch):
    from fi.alk.harness import tool_trace_proxy as proxy

    actions = tmp_path / "actions.json"
    monkeypatch.setattr(proxy, "ACTIONS_FILE", str(actions))
    # Nothing sealed: no routes, and nothing to refuse.
    assert proxy._sealed_routes() == []
    actions.write_text(json.dumps({"GET orders.{order_id}": "get_order", "GET orders.export": "export"}))
    assert proxy._sealed_routes() == ["GET orders.{order_id}", "GET orders.export"]
    # Sealed but unreadable: never read as no routes, which would let a template stand for a sealed route.
    actions.write_text("{not json")
    with pytest.raises(ValueError):
        proxy._sealed_routes()


def test_an_agent_s_write_held_on_faults_that_cannot_be_read_hears_only_that_it_is_unavailable(proxy, store):
    import psycopg

    url, rows = proxy
    with psycopg.connect(store.dsn(), autocommit=True) as connection:
        connection.execute("CREATE VIEW _alk_trial_faults AS SELECT 1 AS id, to_jsonb(1 / 0) AS faults, 1::text AS xmin")
    try:
        # Ours, and opaque: the agent hears the world failed, never why.
        assert _post(url, "/ok", {"item": "1"}) == (503, {"detail": "tool_world_failed"})
    finally:
        with psycopg.connect(store.dsn(), autocommit=True) as connection:
            connection.execute("DROP VIEW _alk_trial_faults")
    assert _World.seen == []
    [row] = rows()
    assert (row["outcome"], row["refusal_code"]) == ("faulted", "faults_unknown")


@pytest.mark.parametrize(
    ("outcome", "status", "detail"),
    [
        # The scenario's test condition: the agent hears the upstream failure it is tested on.
        ({"outcome": "faulted", "status": 503, "reason": "unavailable", "fault": {"mode": "unavailable"}}, 503,
         "tool_upstream_unavailable"),
        # The door or the world failed with no test condition: ours.
        ({"outcome": "faulted", "status": 502, "reason": "OSError: the world's door failed", "refusal_code": "door_failed"},
         502, "tool_world_failed"),
        ({"outcome": "faulted", "status": 503, "reason": "whether this action was approved could not be read",
          "refusal_code": "approval_unknown"}, 503, "tool_world_failed"),
        # The agent's own tools server not answering: its world, told in plain words.
        ({"outcome": "faulted", "status": 502, "reason": "ConnectionRefusedError: unavailable",
          "refusal_code": "upstream_unreachable"}, 502, "tool_upstream_unavailable"),
        # A keyed retry after a lost answer: the agent's to handle, a fixed code, never the internal reason.
        ({"outcome": "faulted", "status": 503, "reason": "first try unknown", "refusal_code": "key_outcome_unknown"},
         503, "tool_key_outcome_unknown"),
    ],
)
def test_the_proxy_tells_a_test_condition_from_its_own_failure(monkeypatch, outcome, status, detail):
    from fi.alk.harness import tool_trace_proxy
    from fi.alk.harness.world_door import Outcome

    made = Outcome(outcome["outcome"], outcome["status"], reason=outcome["reason"],
                   fault=outcome.get("fault"), refusal_code=outcome.get("refusal_code"))
    monkeypatch.setattr(tool_trace_proxy, "_door", lambda: SimpleNamespace(enter=lambda call: made))
    handler = object.__new__(tool_trace_proxy.Handler)
    handler._call = lambda: None
    replies = []
    handler._reply = lambda code, payload: replies.append((code, payload["detail"]))

    handler._enter()

    assert replies == [(status, detail)]


class _FailingConn:
    def __init__(self, error: Exception):
        self._error = error
        self.closed = False
        self.close_calls = 0

    def execute(self, *_args):
        raise self._error

    def close(self):
        self.close_calls += 1
        self.closed = True


class _RowConn:
    def __init__(self, row: tuple | None):
        self._row = row
        self.closed = False

    def execute(self, *_args):
        return SimpleNamespace(fetchone=lambda: self._row)

    def close(self):
        self.closed = True


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda psycopg: psycopg.errors.AdminShutdown("terminating connection due to administrator command"),
        lambda psycopg: psycopg.errors.CrashShutdown("crash shutdown"),
        lambda psycopg: psycopg.OperationalError("server closed the connection unexpectedly"),
        lambda psycopg: psycopg.InterfaceError("the connection is closed"),
    ],
    ids=["AdminShutdown", "CrashShutdown", "OperationalError", "InterfaceError"],
)
def test_a_faults_connection_the_world_reset_terminated_is_reopened_once(monkeypatch, error_factory):
    import psycopg

    from fi.alk.harness import tool_trace_proxy as tp

    expected = [{"tool": "list_faq_topics", "mode": "unavailable"}]
    dead = _FailingConn(error_factory(psycopg))
    fresh = _RowConn((expected, "42"))
    connects: list[tuple[tuple, dict]] = []

    def _fake_connect(*args, **kwargs):
        connects.append((args, kwargs))
        return fresh

    monkeypatch.setattr(tp, "DATABASE_URL", "postgresql://example")
    monkeypatch.setattr(tp, "_FAULTS_CONNECTION", dead)
    monkeypatch.setattr(tp, "_FAULTS_TRIAL", None)
    monkeypatch.setattr(psycopg, "connect", _fake_connect)

    assert tp._trial_faults() == expected
    assert len(connects) == 1
    assert dead.close_calls == 1
    assert tp._FAULTS_CONNECTION is fresh
    assert tp._FAULTS_TRIAL == "42"


def test_a_reopened_faults_connection_that_also_fails_holds_and_is_not_kept(monkeypatch):
    import psycopg

    from fi.alk.harness import tool_trace_proxy as tp

    dead = _FailingConn(psycopg.errors.AdminShutdown("terminating connection due to administrator command"))
    connect_calls = 0

    def _failing_connect(*_args, **_kwargs):
        nonlocal connect_calls
        connect_calls += 1
        raise psycopg.errors.CannotConnectNow("the database system is starting up")

    monkeypatch.setattr(tp, "DATABASE_URL", "postgresql://example")
    monkeypatch.setattr(tp, "_FAULTS_CONNECTION", dead)
    monkeypatch.setattr(psycopg, "connect", _failing_connect)

    with pytest.raises(psycopg.errors.CannotConnectNow):
        tp._trial_faults()
    assert connect_calls == 1
    assert dead.close_calls == 1
    assert tp._FAULTS_CONNECTION is None

    # A fresh connect failure (not a reused handle) must not retry twice.
    with pytest.raises(psycopg.errors.CannotConnectNow):
        tp._trial_faults()
    assert connect_calls == 2
    assert tp._FAULTS_CONNECTION is None

    # Once the database comes back, the next call opens a new handle and succeeds.
    fresh = _RowConn(([], "99"))
    monkeypatch.setattr(psycopg, "connect", lambda *_args, **_kwargs: fresh)
    assert tp._trial_faults() == []
    assert tp._FAULTS_CONNECTION is fresh


def test_a_query_error_on_a_live_faults_connection_is_not_retried(monkeypatch):
    import psycopg

    from fi.alk.harness import tool_trace_proxy as tp

    live = _FailingConn(psycopg.errors.InsufficientPrivilege("permission denied for table _alk_trial_faults"))
    connects: list[object] = []

    monkeypatch.setattr(tp, "DATABASE_URL", "postgresql://example")
    monkeypatch.setattr(tp, "_FAULTS_CONNECTION", live)
    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: connects.append((a, kw)))

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        tp._trial_faults()
    assert connects == []
    assert live.close_calls == 0
    assert tp._FAULTS_CONNECTION is live


def test_a_non_strict_read_reopens_a_terminated_connection_too(monkeypatch):
    import psycopg

    from fi.alk.harness import tool_trace_proxy as tp

    fresh = _RowConn((123.5, {"refund": 99.0}))

    monkeypatch.setattr(tp, "DATABASE_URL", "postgresql://example")
    monkeypatch.setattr(
        tp,
        "_FAULTS_CONNECTION",
        _FailingConn(psycopg.errors.AdminShutdown("terminating connection due to administrator command")),
    )
    monkeypatch.setattr(psycopg, "connect", lambda *_args, **_kwargs: fresh)

    assert tp._trial_row("worker_deadline_at, worker_deadlines") == (123.5, {"refund": 99.0})
    assert tp._FAULTS_CONNECTION is fresh

    # When both the reused handle and its reconnect fail, non-strict returns None and drops the dead handle.
    monkeypatch.setattr(
        tp,
        "_FAULTS_CONNECTION",
        _FailingConn(psycopg.errors.AdminShutdown("terminating connection due to administrator command")),
    )
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(psycopg.OperationalError("connection refused")),
    )
    assert tp._trial_row("worker_deadline_at, worker_deadlines") is None
    assert tp._FAULTS_CONNECTION is None


def test_world_door_commits_write_after_terminated_faults_connection_reconnects(monkeypatch):
    import psycopg

    from fi.alk.harness import tool_trace_proxy as tp
    from fi.alk.harness.world_door import AGENT, DictRoster, Executed, MemoryLog, ToolCall, WorldDoor

    class _WorldExec:
        def __init__(self):
            self.seen: list[str] = []

        def run(self, call: ToolCall) -> Executed:
            self.seen.append(call.action)
            return Executed(200, {"ok": True})

    monkeypatch.setattr(tp, "DATABASE_URL", "postgresql://example")
    monkeypatch.setattr(
        tp,
        "_FAULTS_CONNECTION",
        _FailingConn(psycopg.errors.AdminShutdown("terminating connection due to administrator command")),
    )
    monkeypatch.setattr(psycopg, "connect", lambda *_args, **_kwargs: _RowConn(([], "7")))

    executor = _WorldExec()
    door = WorldDoor(executor, MemoryLog(), DictRoster({}), faults=tp._trial_faults)
    outcome = door.enter(
        ToolCall(action="mcp", name="mcp", actor=AGENT, method="POST", arguments={"method": "tools/call"})
    )

    assert outcome.outcome == "committed"
    assert outcome.status == 200
    assert executor.seen == ["mcp"]


def test_two_concurrent_calls_against_one_world_write_and_read_only_their_own_rows(
    proxy, store
):
    from concurrent.futures import ThreadPoolExecutor

    from fi.alk.harness import call_runner as cr
    from fi.alk.harness.process_runtime import (
        EnvironmentRuntime,
        RuntimeEndpoint,
        RuntimeState,
    )
    from fi.alk.harness.world_door import CALL_EXECUTION_ID_HEADER, PostgresLog

    url, _rows = proxy
    dsn = store.dsn()
    runtime = EnvironmentRuntime(
        runtime_id="rt-concurrent",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={
            "database": RuntimeEndpoint(
                capability="database",
                protocol="postgres",
                address=dsn,
                configuration_name="DATABASE_URL",
            )
        },
    )
    barrier = threading.Barrier(2)

    def run_call(call_execution_id: str, item_id: str) -> tuple[list[dict], list[str]]:
        barrier.wait(timeout=10)
        cr._clear_tool_trace_calls(dsn, call_execution_id=call_execution_id)
        status, _body = _post(
            url,
            "/ok",
            {"item": item_id},
            **{CALL_EXECUTION_ID_HEADER: call_execution_id},
        )
        assert status == 201
        barrier.wait(timeout=10)
        # A second clear for the other call must not wipe this call's rows.
        own_calls = cr.collect_tool_trace_calls(
            runtime, strict=True, call_execution_id=call_execution_id
        )
        own_log_rows = PostgresLog(dsn).rows(call_execution_id=call_execution_id)
        return own_log_rows, [
            f"{call.name}:{call.arguments.get('item')}:{call.call_execution_id}"
            for call in own_calls
        ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run_call, "call-alpha", "A1")
        second = pool.submit(run_call, "call-beta", "B2")
        alpha_rows, alpha_calls = first.result(timeout=20)
        beta_rows, beta_calls = second.result(timeout=20)

    assert alpha_calls == ["ok:A1:call-alpha"]
    assert beta_calls == ["ok:B2:call-beta"]
    assert [row["call_execution_id"] for row in alpha_rows] == ["call-alpha"]
    assert [row["call_execution_id"] for row in beta_rows] == ["call-beta"]


def test_old_table_without_call_execution_id_column_still_writes_and_reads(
    proxy, store
):
    import psycopg

    from fi.alk.harness import call_runner as cr
    from fi.alk.harness.process_runtime import (
        EnvironmentRuntime,
        RuntimeEndpoint,
        RuntimeState,
    )
    from fi.alk.harness.world_door import CALL_EXECUTION_ID_HEADER, PostgresLog

    url, rows = proxy
    dsn = store.dsn()
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("DROP TABLE _alk_tool_trace")
        connection.execute(
            "CREATE TABLE _alk_tool_trace (id bigserial PRIMARY KEY, name text NOT NULL, arguments jsonb NOT NULL, "
            "result jsonb, ok boolean NOT NULL, error text, at double precision NOT NULL)"
        )

    assert (
        _post(
            url,
            "/ok",
            {"item": "stale"},
            **{CALL_EXECUTION_ID_HEADER: "call-stale"},
        )[0]
        == 201
    )
    assert len(rows()) == 1
    # An old table without call_execution_id falls back to the legacy full clear.
    cr._clear_tool_trace_calls(dsn, call_execution_id="call-other")
    assert rows() == []

    assert (
        _post(
            url,
            "/ok",
            {"item": "legacy"},
            **{CALL_EXECUTION_ID_HEADER: "call-legacy"},
        )[0]
        == 201
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-legacy",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={
            "database": RuntimeEndpoint(
                capability="database",
                protocol="postgres",
                address=dsn,
                configuration_name="DATABASE_URL",
            )
        },
    )
    calls = cr.collect_tool_trace_calls(
        runtime, strict=True, call_execution_id="call-legacy"
    )
    assert [(call.name, call.arguments) for call in calls] == [
        ("ok", {"item": "legacy"})
    ]
    assert len(PostgresLog(dsn).rows(call_execution_id="call-legacy")) == 1
    assert len(rows()) == 1
