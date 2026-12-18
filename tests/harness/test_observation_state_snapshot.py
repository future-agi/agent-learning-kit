"""Tests for the provider-owned external HTTP state snapshot and restore contract."""

from __future__ import annotations

import hashlib
import json
import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

from fi.alk.harness.contract import Runtime
from fi.alk.harness.world.errors import WorldReadOnly, WorldUsageError
from fi.alk.harness.world.observation import ObservationWorld

OBSERVATIONS = {
    "peek": {
        "capability": "app",
        "path": "/read",
        "body": {"operation": "peek", "args": {"key": "{{key}}"}},
        "parameters": {"key": {"type": "string", "max_length": 32}},
    },
    "mutating_read": {
        "capability": "app",
        "path": "/mutating-read",
        "body": {"operation": "read_with_side_effect", "args": {"key": "{{key}}"}},
        "parameters": {"key": {"type": "string", "max_length": 32}},
    },
}

STATE_CONTRACT = {
    "snapshot": {
        "capability": "app",
        "method": "POST",
        "path": "/_state/snapshot",
        "body": {"scope": "world"},
    },
    "restore": {
        "capability": "app",
        "method": "POST",
        "path": "/_state/restore",
        "body": {"snapshot_id": "{{snapshot_id}}"},
    },
}


@pytest.fixture
def external_service():
    store = {"counter": 0, "items": ["initial"]}
    snapshots: dict[str, dict] = {}
    auth_seen: list[str | None] = []
    calls: list[str] = []

    def digest_of(data: dict) -> str:
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            auth_seen.append(self.headers.get("Authorization"))
            calls.append(self.path)
            if self.path == "/_state/snapshot":
                snap_id = f"snap-{len(snapshots) + 1}"
                snapshots[snap_id] = json.loads(json.dumps(store))
                self.reply({"digest": digest_of(store), "snapshot_id": snap_id})
                return
            if self.path == "/_state/restore":
                snap_id = body["snapshot_id"]
                store.clear()
                store.update(json.loads(json.dumps(snapshots[snap_id])))
                self.reply({"restored": True, "digest": digest_of(store)})
                return
            if self.path == "/read":
                self.reply({"ok": True, "value": "same-response", "key": body["args"]["key"]})
                return
            if self.path == "/mutating-read":
                # Mutates backend state while returning the exact same response every call.
                store["counter"] += 1
                store["items"].append(f"mutated-{store['counter']}")
                self.reply({"ok": True, "value": "same-response", "key": body["args"]["key"]})
                return
            self.send_response(404)
            self.end_headers()

        def reply(self, payload):
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    world = ObservationWorld(
        0,
        random.Random(0),
        {"app": f"http://127.0.0.1:{server.server_port}"},
        observations=OBSERVATIONS,
        observation_state=STATE_CONTRACT,
    )
    world.set_headers("app", {"Authorization": "Bearer secret-provider-token"})
    yield world, store, calls, auth_seen
    server.shutdown()
    thread.join()
    server.server_close()


def test_read_only_observation_passes_when_state_digest_unchanged(external_service):
    world, store, calls, auth_seen = external_service
    ro = world.read_only()
    response = ro.observe("peek", {"key": "k1"})
    assert response["json"] == {"ok": True, "value": "same-response", "key": "k1"}
    assert calls == ["/_state/snapshot", "/read", "/_state/snapshot"]
    assert store == {"counter": 0, "items": ["initial"]}
    assert auth_seen == ["Bearer secret-provider-token"] * 3
    assert "secret-provider-token" not in json.dumps(world._drain_http_events())


def test_mutating_observation_rejected_and_restored_even_with_identical_responses(
    external_service,
):
    world, store, calls, auth_seen = external_service
    ro = world.read_only()
    # Response equality is NOT state equality: even though /mutating-read returns
    # the exact same response body as /read, the digest changed, so it must fail
    # and restore original state.
    with pytest.raises(WorldReadOnly, match="native_http_observation_mutated_state"):
        ro.observe("mutating_read", {"key": "k1"})
    assert calls == [
        "/_state/snapshot",
        "/mutating-read",
        "/_state/snapshot",
        "/_state/restore",
    ]
    assert store == {"counter": 0, "items": ["initial"]}
    assert auth_seen == ["Bearer secret-provider-token"] * 4
    assert "secret-provider-token" not in json.dumps(world._drain_http_events())


def test_without_state_contract_source_review_remains_boundary(external_service):
    world, store, _, _ = external_service
    no_contract = ObservationWorld(
        0,
        random.Random(0),
        world._endpoints,
        observations=OBSERVATIONS,
    )
    response = no_contract.read_only().observe("mutating_read", {"key": "k1"})
    assert response["json"]["ok"] is True
    assert store["counter"] == 1


@pytest.mark.parametrize(
    "bad_state",
    [
        {
            **STATE_CONTRACT,
            "snapshot": {
                "capability": "app",
                "method": "GET",
                "path": "/_state/snapshot",
                "body": {"forbidden": True},
            },
        },
        {
            **STATE_CONTRACT,
            "snapshot": {
                "capability": "app",
                "method": "POST",
                "path": "https://evil.invalid/snap",
            },
        },
        {
            **STATE_CONTRACT,
            "snapshot": {
                "capability": "app",
                "method": "POST",
                "path": "/_state/snapshot",
                "body": {"id": "{{snapshot_id}}"},
            },
        },
        {
            **STATE_CONTRACT,
            "restore": {
                "capability": "app",
                "method": "POST",
                "path": "/_state/restore",
                "body": {"other": "{{unknown}}"},
            },
        },
    ],
)
def test_invalid_observation_state_contract_rejected(bad_state):
    with pytest.raises(ValidationError):
        Runtime(observations=OBSERVATIONS, observation_state=bad_state)


def test_execution_state_preserves_observation_state_contract(external_service):
    world, _, _, _ = external_service
    state = world.read_only()._execution_state()
    assert state["observation_state"] is not None
    assert state["observation_state"]["snapshot"]["path"] == "/_state/snapshot"
    assert state["observation_state"]["restore"]["path"] == "/_state/restore"
