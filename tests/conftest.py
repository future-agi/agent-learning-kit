"""Suite-wide fixtures.

The telemetry run ledger is always-on for real users; without an override the
test suite would append hundreds of rows to the developer's real ledger at
``~/.agent-learning/ledger/`` (and could leave a stale ``sync.cursor``).
Point every test at an ephemeral ledger directory instead. Tests that assert
ledger behaviour explicitly set ``AGENT_LEARNING_LEDGER_PATH`` themselves via
``monkeypatch``, which takes precedence over this session-scoped default.
"""

from __future__ import annotations

import os
import tempfile

import pytest


@pytest.fixture(scope="session", autouse=True)
def _offline_telemetry_mode():
    """Phase 14: pin the W&B-style sync mode to ``local`` for the whole suite so
    NO test or gate subprocess makes a surprise network emit, even if the dev's
    env has FI keys exported (the P8 "stray key" concern). Set via ``os.environ``
    (not monkeypatch) so spawned lane subprocesses inherit it. Tests that exercise
    the keyed/auto path set ``AGENT_LEARNING_SYNC=auto`` themselves via monkeypatch.
    """

    prior = os.environ.get("AGENT_LEARNING_SYNC")
    if prior is None:
        os.environ["AGENT_LEARNING_SYNC"] = "local"
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop("AGENT_LEARNING_SYNC", None)


@pytest.fixture(scope="session", autouse=True)
def _handlers_in_process_by_default():
    """Unset, ALK_HANDLER_ISOLATION means a user namespace, which a developer's machine or CI
    runner rarely has. The suite's own handlers are its own code, so they run in process unless a
    test (or the host, such as the hosted image) asks for more. Set via ``os.environ`` so spawned
    processes inherit it; tests of the setting itself use ``monkeypatch``."""

    prior = os.environ.get("ALK_HANDLER_ISOLATION")
    if not (prior or "").strip():
        os.environ["ALK_HANDLER_ISOLATION"] = "in-process"
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop("ALK_HANDLER_ISOLATION", None)
        else:
            os.environ["ALK_HANDLER_ISOLATION"] = prior


@pytest.fixture(scope="session", autouse=True)
def _isolated_run_ledger():
    if os.environ.get("AGENT_LEARNING_LEDGER_PATH"):
        yield
        return
    # ignore_cleanup_errors: a real engine run writes ledger rows concurrently,
    # which can leave the dir "not empty" at teardown on some platforms — the
    # isolation goal (keep rows out of the dev's real ledger) is met regardless.
    with tempfile.TemporaryDirectory(
        prefix="agent-learning-test-ledger-", ignore_cleanup_errors=True
    ) as tmp:
        os.environ["AGENT_LEARNING_LEDGER_PATH"] = tmp
        try:
            yield
        finally:
            os.environ.pop("AGENT_LEARNING_LEDGER_PATH", None)


@pytest.fixture(autouse=True)
def _no_published_actors_switch():
    """A hosted entrypoint publishes its job's actors switch to the process; each test starts and ends without one.
    Not through `monkeypatch`: requesting it here would undo a test's patches after the other fixtures' teardown."""
    from fi.alk.harness.job import ACTORS_SWITCH_ENV

    os.environ.pop(ACTORS_SWITCH_ENV, None)
    yield
    os.environ.pop(ACTORS_SWITCH_ENV, None)


@pytest.fixture(autouse=True)
def _no_controller_mark_left_behind():
    # Hosted entrypoints mark their process as a sandbox controller and may load a .env into
    # the runtime namespace. Kept at suite root so tests outside tests/harness/ also never
    # leave controller marks behind for subsequent bare-CLI tests.
    marks = ("ALK_RUNTIME_CONFIGURATION_NAMES", "ALK_TARGET_PROVIDER_ALIASES")
    marked = {name for name in marks if name in os.environ}
    runtime = {name for name in os.environ if name.startswith("ALK_RUNTIME_VALUE_")}
    yield
    for name in marks:
        if name not in marked:
            os.environ.pop(name, None)
    for name in [
        n for n in os.environ if n.startswith("ALK_RUNTIME_VALUE_") and n not in runtime
    ]:
        del os.environ[name]
