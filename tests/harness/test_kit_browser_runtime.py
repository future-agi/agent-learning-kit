"""How a world's processes meet the kit's browser: started for a browser agent, given to its process
alone, started anew with the world, and closed with it."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
from pathlib import Path

import pytest
from test_process_runtime import (
    FakeHandle,
    _fake_user_resolver,
    _frozen_template_database,
    _manifest,
    _provision_dirs,
    _provision_one,
    _sql_spy_provider,
)

from fi.alk.harness import browser_runtime as br
from fi.alk.harness import kit_browser
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.kit_browser import BROWSER_CDP_URL_ENV


class _FakeBrowser:
    def __init__(self, world_index: int, log) -> None:
        self.world_index = world_index
        self.log = log
        self.starts = 0
        self.stops = 0
        self.closed = False

    def environment(self) -> dict[str, str]:
        return {BROWSER_CDP_URL_ENV: f"http://127.0.0.1:9{self.world_index}22"}

    def metadata(self) -> dict[str, str]:
        return {
            "state": "started",
            "state_path": f"/kit/browser-w{self.world_index}.json",
        }

    def start(self) -> None:
        self.starts += 1

    def stop(self) -> None:
        self.stops += 1

    def close(self) -> None:
        self.closed = True


def _browser_world(tmp_path: Path, *, needs_browser: bool = True):
    manifest = _manifest(lambda body: {**body, "readiness": []})
    freeze, context, _ = _frozen_template_database(manifest, tmp_path)
    made: list[_FakeBrowser] = []
    environments: dict[str, dict[str, str]] = {}

    def runner(argv, *, cwd, env, log_path, user=None, group=None, **_):
        environments[argv[0]] = dict(env)
        return FakeHandle()

    def factory(world_index, log):
        made.append(_FakeBrowser(world_index, log))
        return made[-1]

    context = dataclasses.replace(
        context,
        runner=runner,
        browser_allowed_sites=("shop.example.com",),
        needs_browser=needs_browser,
        browser_factory=factory,
    )
    return manifest, freeze, context, made, environments


def _spawn(manifest, freeze, context, existing=None, *, keep_processes=False):
    return pr._clone_or_reset_world(
        manifest,
        0,
        context=context,
        baseline=freeze.build_output,
        job_shared_handles=freeze.job_shared_handles,
        existing_handles=existing or {},
        keep_processes=keep_processes,
    )


def test_a_browser_agent_s_process_alone_is_given_the_world_s_browser(tmp_path) -> None:
    manifest, freeze, context, made, environments = _browser_world(tmp_path)
    _spawn(manifest, freeze, context)
    [browser] = made
    assert browser.starts == 1
    # The control process is the agent (svc-agent); tools-api runs the world's tools (svc-tools).
    assert environments["python3"][BROWSER_CDP_URL_ENV] == "http://127.0.0.1:9022"
    assert BROWSER_CDP_URL_ENV not in environments["node"]


def test_each_spawn_of_the_world_starts_a_new_browser_and_a_reset_never_keeps_the_agent_s_process(
    tmp_path,
) -> None:
    manifest, freeze, context, made, _ = _browser_world(tmp_path)
    first = _spawn(manifest, freeze, context)
    agent = first.handles["agent"].handle
    _spawn(manifest, freeze, context, first.handles, keep_processes=True)
    [browser] = made
    assert browser.starts == 2
    # An agent holding a dead connection to the last browser would start the trial broken.
    assert agent.terminated


def test_a_reset_stops_the_last_browser_before_the_world_s_records_are_sealed_again(
    tmp_path, monkeypatch
) -> None:
    # A page still open in the last trial's browser must not reach the world once its records are sealed again.
    manifest, freeze, context, made, _ = _browser_world(tmp_path)
    first = _spawn(manifest, freeze, context)
    [browser] = made
    order: list[str] = []
    stop = browser.stop
    monkeypatch.setattr(
        browser, "stop", lambda: (order.append("browser stopped"), stop())[1]
    )
    seal = pr._seal_world_store
    monkeypatch.setattr(
        pr,
        "_seal_world_store",
        lambda *a, **k: (order.append("sealed"), seal(*a, **k))[1],
    )
    _spawn(manifest, freeze, context, first.handles, keep_processes=True)
    assert order and order[0] == "browser stopped"


@pytest.mark.parametrize(
    "error", [OSError("no such file"), RuntimeError("did not open its DevTools port")]
)
def test_a_browser_that_does_not_start_fails_the_spawn(tmp_path, error) -> None:
    manifest, freeze, context, _, _ = _browser_world(tmp_path)

    class _Broken:
        def start(self) -> None:
            raise error

    context = dataclasses.replace(
        context, browser_factory=lambda world_index, log: _Broken()
    )
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        _spawn(manifest, freeze, context)
    assert (raised.value.code, raised.value.domain) == (
        "spawn_failed",
        pr.FailureDomain.INFRASTRUCTURE,
    )


def test_a_browser_that_cannot_be_made_fails_the_spawn_as_the_platform_s(
    tmp_path,
) -> None:
    manifest, freeze, context, _, _ = _browser_world(tmp_path)

    def make(world_index, log):
        raise OSError("no port for the browser's relay")

    context = dataclasses.replace(context, browser_factory=make)
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        _spawn(manifest, freeze, context)
    assert (raised.value.code, raised.value.domain) == (
        "spawn_failed",
        pr.FailureDomain.INFRASTRUCTURE,
    )


def test_a_contract_that_cannot_be_read_is_logged_not_taken_silently_for_no_browser(
    tmp_path, caplog
) -> None:
    (tmp_path / "contract.json").write_text("{not json")
    assert br.contract_needs_browser(tmp_path) is False
    assert "contract" in caplog.text


@pytest.mark.parametrize(
    "text",
    [
        '{"agent": "MARKER-AGENT", "one_liner": "MARKER-LINE", "modality": "chat", "environment_needs": "MARKER-NEED"}',
        '{"agent": "MARKER-AGENT", "prompt_excerpt": "MARKER-PROMPT',
    ],
    ids=["wrong-type", "broken-json"],
)
def test_a_contract_that_cannot_be_read_never_puts_its_content_in_the_log(
    tmp_path, caplog, text
) -> None:
    # The contract is the customer's text: the log says where it is and which fields failed, never what they hold.
    (tmp_path / "contract.json").write_text(text)
    assert br.contract_needs_browser(tmp_path) is False
    assert "contract" in caplog.text
    assert "MARKER" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_sites_for_an_agent_that_needs_no_browser_start_none(tmp_path) -> None:
    manifest, freeze, context, made, environments = _browser_world(
        tmp_path, needs_browser=False
    )
    _spawn(manifest, freeze, context)
    assert made == []
    assert BROWSER_CDP_URL_ENV not in environments["python3"]


def test_the_world_s_runtime_says_what_became_of_its_browser(tmp_path) -> None:
    manifest, freeze, context, made, _ = _browser_world(tmp_path)
    _spawn(manifest, freeze, context)
    assert br.browser_metadata(context, 0) == {"browser": made[0].metadata()}
    no_need = dataclasses.replace(context, needs_browser=False)
    assert br.browser_metadata(no_need, 0) == {"browser": {"state": "not_started"}}
    assert (
        br.browser_metadata(dataclasses.replace(context, browser_allowed_sites=None), 0)
        == {}
    )


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({}, None),
        (
            {"browser_allowed_sites": ["shop.example.com", "*.cdn.example.com"]},
            ("shop.example.com", "*.cdn.example.com"),
        ),
    ],
)
def test_the_job_s_browser_sites_are_read_for_the_spawn(
    tmp_path, metadata, expected
) -> None:
    (tmp_path / "job.json").write_text(json.dumps({"metadata": metadata}))
    assert br.read_browser_allowed_sites(tmp_path) == expected


def test_browser_sites_that_are_wrong_fail_the_spawn(tmp_path) -> None:
    (tmp_path / "job.json").write_text(
        json.dumps({"metadata": {"browser_allowed_sites": ["http://x.com/"]}})
    )
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        br.read_browser_allowed_sites(tmp_path)
    assert raised.value.code == "spawn_failed"


def test_the_contract_says_whether_the_agent_needs_a_browser(tmp_path) -> None:
    assert br.contract_needs_browser(tmp_path) is False
    contract = {
        "agent": "shopper",
        "one_liner": "Buys things on websites.",
        "modality": "chat",
    }
    (tmp_path / "contract.json").write_text(json.dumps(contract))
    assert br.contract_needs_browser(tmp_path) is False
    (tmp_path / "contract.json").write_text(
        json.dumps({**contract, "environment_needs": ["browser"]})
    )
    assert br.contract_needs_browser(tmp_path) is True
    (tmp_path / "contract.json").write_text("{not json")
    assert br.contract_needs_browser(tmp_path) is False


def test_closing_the_world_s_browsers_closes_each(tmp_path) -> None:
    manifest, freeze, context, made, _ = _browser_world(tmp_path)
    _spawn(manifest, freeze, context)
    br.close_browsers(context)
    assert made[0].closed
    assert context.browsers == {}


def test_removing_one_world_closes_that_world_s_browser_alone(tmp_path) -> None:
    manifest, freeze, context, made, _ = _browser_world(tmp_path)
    _spawn(manifest, freeze, context)
    other = _FakeBrowser(1, None)
    context.browsers[1] = other
    br.close_browsers(context, 0)
    assert made[0].closed and not other.closed
    assert context.browsers == {1: other}


# The browser the kit makes for a world


def _factory_context(tmp_path, *, resolver, require=False):
    manifest, freeze, context, _, _ = _browser_world(tmp_path)
    launched: list[dict] = []
    chowned: list[tuple[str, int, int]] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None, **_):
        launched.append(
            {"argv": list(argv), "env": dict(env), "user": user, "group": group}
        )
        # Stands in for Chromium: it writes the port it chose into its profile.
        (Path(cwd) / "DevToolsActivePort").write_text("9333\n/devtools/browser/x\n")
        return FakeHandle()

    return (
        dataclasses.replace(
            context,
            runner=runner,
            browser_factory=None,
            user_resolver=resolver,
            require_declared_user=require,
            chown=lambda path, uid, gid, dir_fd=None: chowned.append(
                (str(path), uid, gid)
            ),
        ),
        launched,
        chowned,
    )


def test_the_kit_runs_the_browser_as_the_agent_s_user_with_nothing_of_its_own(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: "/opt/alk-chromium")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    context, launched, chowned = _factory_context(
        tmp_path, resolver=_fake_user_resolver({"svc-agent": (1234, 5678)})
    )
    browser = br.kit_browser_factory(context)(0, None)
    try:
        browser.start()
    finally:
        browser.close()
    [launch] = launched
    assert launch["argv"][0] == "/opt/alk-chromium"
    assert (launch["user"], launch["group"]) == (1234, 5678)
    assert set(launch["env"]) <= {"PATH", "HOME", "TMPDIR", "LANG", "FONTCONFIG_PATH"}
    profile = next(
        one.split("=", 1)[1]
        for one in launch["argv"]
        if one.startswith("--user-data-dir=")
    )
    assert sorted(chowned) == sorted(
        [(profile, 1234, 5678), (launch["env"]["TMPDIR"], 1234, 5678)]
    )
    # Its state is where the kit writes and the agent's user does not.
    assert browser.metadata()["state_path"] == str(
        tmp_path / "browser-state" / "w0.json"
    )


def test_a_world_under_a_long_work_folder_starts_its_browser_on_linux(
    tmp_path, monkeypatch
) -> None:
    # A local run's work folder is a long temporary name; the browser's socket must not depend on it.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: "/opt/alk-chromium")
    work = tmp_path / ("alk-local-certified-0123abcd-" + "x" * 60)
    work.mkdir()
    context, launched, _ = _factory_context(
        work, resolver=_fake_user_resolver({"svc-agent": (1234, 5678)})
    )
    browser = br.kit_browser_factory(context)(0, None)
    try:
        browser.start()
    finally:
        browser.close()
    [launch] = launched
    assert (
        len(os.fsencode(launch["env"]["TMPDIR"]))
        + len("/org.chromium.Chromium.XXXXXX/SingletonSocket")
        <= 107
    )


def test_a_hosted_world_with_no_agent_user_starts_no_browser(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: "/opt/alk-chromium")
    context, launched, _ = _factory_context(
        tmp_path, resolver=lambda name: None, require=True
    )
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        br.kit_browser_factory(context)
    assert raised.value.code == "spawn_failed"
    assert launched == []


def test_a_world_process_named_browser_keeps_its_folder_when_the_kit_s_browser_starts(
    tmp_path, monkeypatch
) -> None:
    import re

    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: "/opt/alk-chromium")
    context, _, _ = _factory_context(
        tmp_path, resolver=_fake_user_resolver({"svc-agent": (1234, 5678)})
    )
    # A bundle may name a world process `browser`; its folder holds its own files and must outlive the kit's browser.
    theirs = pr.world_scratch_dir(context.work_directory, 0, "browser")
    theirs.mkdir(parents=True)
    (theirs / "uploads.db").write_text("the process's own data")
    browser = br.kit_browser_factory(context)(0, None)
    try:
        browser.start()
        browser.stop()
        browser.start()
    finally:
        browser.close()
    assert (theirs / "uploads.db").read_text() == "the process's own data"
    # The kit's folder has a name no world process can have.
    assert not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", Path(browser.directory).name)


def test_an_image_with_no_browser_fails_the_spawn(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: None)
    context, _, _ = _factory_context(tmp_path, resolver=lambda name: None)
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        br.kit_browser_factory(context)
    assert raised.value.code == "spawn_failed"


# The provider: the job's sites and the contract in, the runtime's metadata out, the browser closed with its world


def _browser_provider(tmp_path, monkeypatch):
    made: list[_FakeBrowser] = []
    environments: dict[str, dict[str, str]] = {}

    def factory(world_index, log):
        made.append(_FakeBrowser(world_index, log))
        return made[-1]

    def runner(argv, *, cwd, env, log_path, user=None, group=None, **_):
        environments[argv[0]] = dict(env)
        return FakeHandle()

    monkeypatch.setattr(br, "kit_browser_factory", lambda context: factory)
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "agent": "shopper",
                "one_liner": "Buys things on websites.",
                "modality": "chat",
                "environment_needs": ["browser"],
            }
        )
    )
    (tmp_path / "job.json").write_text(
        json.dumps({"metadata": {"browser_allowed_sites": ["shop.example.com"]}})
    )
    provider = _sql_spy_provider(runner=runner)
    [runtime] = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    return provider, runtime, made, environments


def test_a_provisioned_browser_world_gives_its_agent_the_browser_and_says_so(
    tmp_path, monkeypatch
) -> None:
    provider, runtime, made, environments = _browser_provider(tmp_path, monkeypatch)
    [browser] = made
    assert runtime.metadata["browser"] == browser.metadata()
    assert environments["python3"][BROWSER_CDP_URL_ENV] == "http://127.0.0.1:9022"
    provider._teardown_world(0)
    assert browser.closed


def test_a_job_with_no_browser_sites_never_reads_the_contract(
    tmp_path, monkeypatch
) -> None:
    read: list[object] = []
    monkeypatch.setattr(
        pr, "contract_needs_browser", lambda bundle_dir: read.append(bundle_dir) or True
    )
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    (tmp_path / "job.json").write_text(json.dumps({"metadata": {}}))
    provider = _sql_spy_provider(runner=lambda argv, **_: FakeHandle())
    [runtime] = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    assert read == []
    assert "browser" not in runtime.metadata


def test_closing_the_provider_closes_every_world_s_browser(
    tmp_path, monkeypatch
) -> None:
    provider, _, made, _ = _browser_provider(tmp_path, monkeypatch)
    asyncio.run(provider.close(work_directory=tmp_path))
    assert made and all(browser.closed for browser in made)


def test_closing_the_provider_closes_each_browser_before_the_worlds_folders_go(
    tmp_path, monkeypatch
) -> None:
    provider, _, made, _ = _browser_provider(tmp_path, monkeypatch)
    worlds = tmp_path / "worlds"
    assert made and worlds.is_dir()
    seen: list[bool] = []
    for browser in made:
        browser.close = lambda: seen.append(worlds.is_dir())
    asyncio.run(provider.close(work_directory=tmp_path))
    assert seen == [True] * len(made)
    assert not worlds.exists()


# Simulated websites in browser_runtime: start without live browser_allowed_sites, rotate SITE_KEY into proxy only


def test_read_browser_allowed_sites_and_simulated_sites_from_bundle_metadata(
    tmp_path,
) -> None:
    bundle_meta = {
        "simulated_sites": [
            {"host": "app.taskly.test", "capability": "site", "version": "1.0"}
        ]
    }
    # Even with no job.json at all, bundle simulated_sites enables the browser for the simulated host.
    assert br.read_simulated_sites(bundle_meta) == (("app.taskly.test", "site"),)
    assert br.read_browser_allowed_sites(tmp_path, bundle_metadata=bundle_meta) == (
        "app.taskly.test",
    )

    # With job.json having empty metadata (no browser_allowed_sites) and empty egress, still valid.
    (tmp_path / "job.json").write_text(
        json.dumps({"metadata": {"egress_allowed_hosts": []}})
    )
    assert br.read_browser_allowed_sites(tmp_path, bundle_metadata=bundle_meta) == (
        "app.taskly.test",
    )

    # Invalid host in bundle simulated_sites fails closed.
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        br.read_simulated_sites(
            {"simulated_sites": [{"host": "github.com", "capability": "site"}]}
        )
    assert raised.value.code == "spawn_failed"


def test_simulated_site_routes_fail_closed_without_site_key_or_endpoint(
    tmp_path,
) -> None:
    _, _, context, _, _ = _browser_world(tmp_path)
    context = dataclasses.replace(
        context,
        browser_allowed_sites=None,
        simulated_sites=(("app.taskly.test", "site"),),
    )
    assert br.browser_started(context) is True

    site_endpoint = pr.RuntimeEndpoint(
        capability="site", protocol="http", address="http://127.0.0.1:18080"
    )
    # Missing SITE_KEY fails closed.
    with pytest.raises(pr.ProcessRuntimeError, match="SITE_KEY"):
        br.simulated_site_routes(context, 0, {"site": site_endpoint})

    # Missing site endpoint fails closed.
    context.site_keys[0] = "lease-key-1"
    with pytest.raises(pr.ProcessRuntimeError, match="has no endpoint"):
        br.simulated_site_routes(context, 0, {})

    # Non-loopback endpoint fails closed.
    remote_endpoint = pr.RuntimeEndpoint(
        capability="site", protocol="http", address="http://10.0.0.5:8080"
    )
    with pytest.raises(pr.ProcessRuntimeError, match="loopback HTTP"):
        br.simulated_site_routes(context, 0, {"site": remote_endpoint})

    # Valid loopback endpoint + SITE_KEY resolves cleanly.
    assert br.simulated_site_routes(context, 0, {"site": site_endpoint}) == {
        "app.taskly.test": (18080, "lease-key-1")
    }


def test_provisioned_simulated_site_bundle_starts_browser_without_live_sites_and_rotates_proxy_key(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: "/opt/alk-chromium")
    launched_browsers: list[dict] = []
    spawned_processes: list[tuple[str, dict[str, str]]] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None, **_):
        if argv[0] == "/opt/alk-chromium":
            launched_browsers.append({"argv": list(argv), "env": dict(env)})
            (Path(cwd) / "DevToolsActivePort").write_text("9333\n/devtools/browser/1\n")
        else:
            # The agent runs from its private copy, `worlds/w<N>/agent/runtime` (TH-12092).
            name = Path(cwd).parent.name if Path(cwd).name == "runtime" else Path(cwd).name
            spawned_processes.append((name, dict(env)))
        return FakeHandle()

    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                *body["processes"],
                {
                    "name": "site-server",
                    "kind": "source",
                    "working_directory": ".",
                    "source_origin": "bundle",
                    "run_command": ["python3", "-m", "fi.alk.harness.site_server"],
                    "environment": {
                        "PORT": "{{PORT_site-server}}",
                        "SITE_KEY": "{{SITE_KEY}}",
                    },
                    "user": "svc-tools",
                    "depends_on": ["postgres"],
                },
            ],
            "capabilities": {
                **body["capabilities"],
                "site": {
                    "protocol": "http",
                    "service": "site-server",
                    "container_port": 8080,
                    "configuration_name": "SITE_URL",
                },
            },
            "readiness": [],
            "metadata": {
                "simulated_sites": [
                    {
                        "host": "app.taskly.test",
                        "name": "taskly",
                        "capability": "site",
                        "version": "1.0",
                    }
                ]
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "agent": "taskly-browser",
                "one_liner": "Uses Taskly in a browser.",
                "modality": "chat",
                "environment_needs": ["browser"],
            }
        )
    )
    # No browser_allowed_sites in job.json at all!
    (tmp_path / "job.json").write_text(
        json.dumps({"metadata": {"egress_allowed_hosts": []}})
    )

    provider = _sql_spy_provider(runner=runner)
    try:
        [runtime] = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
        context = provider._context
        assert context is not None
        assert context.simulated_sites == (("app.taskly.test", "site"),)
        assert context.browser_allowed_sites == ("app.taskly.test",)
        assert context.needs_browser is True
        assert runtime.metadata["browser"]["state"] == "started"

        browser = context.browsers[0]
        first_key = context.site_keys[0]
        site_port = pr._split_host_port(runtime.endpoints["site"].address)[1]
        # Proxy has app.taskly.test ONLY in routes (not live allowed sites), with first_key.
        assert browser.proxy.allowed == ()
        assert browser.proxy._routes == {"app.taskly.test": (site_port, first_key)}

        # Neither agent env nor Chromium env/argv contains SITE_KEY.
        agent_envs = [env for name, env in spawned_processes if name == "agent"]
        site_envs = [env for name, env in spawned_processes if name == "site-server"]
        assert agent_envs and all(BROWSER_CDP_URL_ENV in env for env in agent_envs)
        assert all(
            "SITE_KEY" not in env and first_key not in env.values()
            for env in agent_envs
        )
        assert site_envs[-1]["SITE_KEY"] == first_key
        assert launched_browsers
        assert all(first_key not in b["env"].values() for b in launched_browsers)
        assert all(first_key not in " ".join(b["argv"]) for b in launched_browsers)

        # Fast in-place reset (keep_processes=True) keeps SITE_KEY stable per world lifetime.
        asyncio.run(
            provider.reset(runtime, work_directory=tmp_path, keep_processes=True)
        )
        assert context.site_keys[0] == first_key
        assert context.browsers[0] is browser
        assert browser.proxy._routes == {"app.taskly.test": (site_port, first_key)}

        # Full respawn reset (keep_processes=False) rotates SITE_KEY and updates the existing KitBrowser's proxy routes.
        asyncio.run(
            provider.reset(runtime, work_directory=tmp_path, keep_processes=False)
        )
        second_key = context.site_keys[0]
        assert second_key and second_key != first_key
        assert context.browsers[0] is browser
        assert browser.proxy._routes == {"app.taskly.test": (site_port, second_key)}
        site_envs_after = [
            env for name, env in spawned_processes if name == "site-server"
        ]
        agent_envs_after = [env for name, env in spawned_processes if name == "agent"]
        assert site_envs_after[-1]["SITE_KEY"] == second_key
        assert all(
            second_key not in env.values() and "SITE_KEY" not in env
            for env in agent_envs_after
        )
    finally:
        asyncio.run(provider.close(work_directory=tmp_path))


def test_a_path_b_run_on_a_simulated_site_bundle_reaches_its_relay_beside_the_browser_and_counts_the_call(
    tmp_path, monkeypatch
) -> None:
    """RL path B on a bundle with a simulated site: the agent gets the browser, the egress proxy and its world's
    relay together; the relay is on loopback, so a client that honours NO_PROXY and one that sends everything
    through the proxy both reach it; the call reaches the trainer labelled with the episode and is counted for the
    receipt; and neither the trainer's key nor the site key reaches the agent."""
    import urllib.request

    from test_policy_relay import TRAINER_KEY, _Trainer

    from fi.alk.harness import privilege
    from fi.alk.harness.policy_relay import EPISODE_HEADER
    from fi.alk.harness.privilege import IsolationMode

    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: "/opt/alk-chromium")
    trainer = _Trainer()
    real_read = pr._read_policy_endpoint

    def read_then_point_at_the_stub(work_directory, secret_values, secret_purposes):
        # The real check runs on the job's https endpoint under per-user isolation; only then is the relay pointed
        # at the in-process trainer, which the check would refuse as loopback.
        monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)
        try:
            found = real_read(work_directory, secret_values, secret_purposes)
        finally:
            monkeypatch.setattr(privilege, "_mode", IsolationMode.FIXED_USER)
        assert found == ("https://trainer.example/v1", TRAINER_KEY, "header")
        return trainer.url, found[1]

    monkeypatch.setattr(pr, "_read_policy_endpoint", read_then_point_at_the_stub)
    spawned: list[tuple[str, dict[str, str]]] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None, **_):
        if argv[0] == "/opt/alk-chromium":
            (Path(cwd) / "DevToolsActivePort").write_text("9333\n/devtools/browser/1\n")
        else:
            # The agent runs from its private copy, `worlds/w<N>/agent/runtime` (TH-12092).
            name = Path(cwd).parent.name if Path(cwd).name == "runtime" else Path(cwd).name
            spawned.append((name, dict(env)))
        return FakeHandle()

    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                *body["processes"],
                {
                    "name": "site-server",
                    "kind": "source",
                    "working_directory": ".",
                    "source_origin": "bundle",
                    "run_command": ["python3", "-m", "fi.alk.harness.site_server"],
                    "environment": {
                        "PORT": "{{PORT_site-server}}",
                        "SITE_KEY": "{{SITE_KEY}}",
                    },
                    "user": "svc-tools",
                    "depends_on": ["postgres"],
                },
            ],
            "capabilities": {
                **body["capabilities"],
                "site": {
                    "protocol": "http",
                    "service": "site-server",
                    "container_port": 8080,
                    "configuration_name": "SITE_URL",
                },
            },
            "readiness": [],
            "metadata": {
                "simulated_sites": [
                    {
                        "host": "app.taskly.test",
                        "name": "taskly",
                        "capability": "site",
                        "version": "1.0",
                    }
                ]
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "agent": "taskly-browser",
                "one_liner": "Uses Taskly in a browser.",
                "modality": "chat",
                "environment_needs": ["browser"],
            }
        )
    )
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "metadata": {
                    "egress_allowed_hosts": [],
                    "policy_endpoint": {"base_url": "https://trainer.example/v1"},
                }
            }
        )
    )
    provider = _sql_spy_provider(runner=runner)
    provider._secret_values = {
        "OPENAI_API_KEY": "customer-key",
        "FI_POLICY_API_KEY": TRAINER_KEY,
    }
    provider._secret_purposes = {
        "OPENAI_API_KEY": "target_provider",
        "FI_POLICY_API_KEY": "policy_endpoint",
    }
    provider._secrets_loaded = True
    try:
        [runtime] = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
        context = provider._context
        assert context is not None and runtime.metadata["browser"]["state"] == "started"
        relay = context.policy_relays[0]
        [agent] = [env for name, env in spawned if name == "agent"]

        # All three settings reach the agent together, the relay's applied last over the agent's own model settings.
        assert BROWSER_CDP_URL_ENV in agent
        assert agent["HTTP_PROXY"] == context.egress_proxies[0].url
        assert agent["OPENAI_BASE_URL"] == agent["OPENAI_API_BASE"] == relay.url
        assert (
            agent["OPENAI_API_KEY"]
            == relay.environment()["OPENAI_API_KEY"]
            != "customer-key"
        )
        site_key = context.site_keys[0]
        for _, env in spawned:
            assert TRAINER_KEY not in json.dumps(env)
        assert "SITE_KEY" not in agent and site_key not in agent.values()

        # The relay is on loopback, which the run's NO_PROXY always names.
        relay_host = relay.url.split("//", 1)[1].split(":", 1)[0]
        assert relay_host == "127.0.0.1"
        assert urllib.request.proxy_bypass_environment(
            relay_host, proxies={"no": agent["NO_PROXY"]}
        )

        call_file = pr.simulation_call_file(tmp_path, 0)
        call_file.parent.mkdir(parents=True, exist_ok=True)
        call_file.write_text("call-execution-7")
        body = json.dumps(
            {"model": "policy", "messages": [{"role": "user", "content": "add a task"}]}
        ).encode()

        def call(opener: urllib.request.OpenerDirector) -> dict:
            request = urllib.request.Request(
                relay.url.rstrip("/") + "/chat/completions",
                data=body,
                headers={
                    "Authorization": f"Bearer {agent['OPENAI_API_KEY']}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with opener.open(request, timeout=5) as answer:
                return json.loads(answer.read())

        # A client that honours NO_PROXY goes straight to the relay...
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        assert call(direct)["choices"][0]["message"]["content"] == "hi"
        # ...and one that sends everything through the run's proxy is let through to it as well.
        proxied = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": agent["HTTP_PROXY"]})
        )
        assert call(proxied)["choices"][0]["message"]["content"] == "hi"

        assert [seen["headers"].get(EPISODE_HEADER) for seen in trainer.seen] == [
            "call-execution-7"
        ] * 2
        assert all(
            seen["headers"]["Authorization"] == f"Bearer {TRAINER_KEY}"
            for seen in trainer.seen
        )
        assert provider.policy_calls("call-execution-7") == 2
        assert provider.policy_calls("another-episode") == 0

        # In-place reset keeps SITE_KEY and the world's relay; full respawn rotates SITE_KEY while keeping the relay.
        asyncio.run(
            provider.reset(runtime, work_directory=tmp_path, keep_processes=True)
        )
        assert context.site_keys[0] == site_key
        assert context.policy_relays[0] is relay
        asyncio.run(
            provider.reset(runtime, work_directory=tmp_path, keep_processes=False)
        )
        assert context.site_keys[0] != site_key
        assert context.policy_relays[0] is relay
    finally:
        asyncio.run(provider.close(work_directory=tmp_path))
        trainer.server.shutdown()
    assert context.policy_relays == {}
