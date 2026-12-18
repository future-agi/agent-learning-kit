from __future__ import annotations

import asyncio
import gc
import json
import sys
from pathlib import Path

import pytest

from fi.alk.harness.amend import add_rule
from fi.alk.harness.contract import AgentContract, Runtime
from fi.alk.harness.tools import accept_contract, contract_tools
from fi.alk.harness.understand import load, open_stage
from fi.alk.harness.sources import resolve


def payload(**fields):
    if isinstance(fields.get("runtime"), dict) and not fields["runtime"].get("service"):
        # The settings question is answered: these tests are about something else.
        fields["runtime"] = {"required_environment": {"agent": []}, **fields["runtime"]}
    return {
        "agent": "pair",
        "modality": "chat",
        "real_use_cases": ["order"],
        "tools": [{"name": "add", "args": ["item_id"]}],
        **fields,
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for name in ("a", "b"):
        (root / "agents" / name).mkdir(parents=True)
        (root / "agents" / name / "agent.py").write_text("x = 1\n")
    (root / "agents" / "b" / "traced.py").write_text("import traceai_openai\n")
    return root


def _saved(destination: Path) -> dict:
    return json.loads((destination / "contract.json").read_text())


def _submit(server, arguments: dict, destination: Path) -> dict:
    """What the model's call does; a first thin submission is sent back once, then accepted."""
    result = {}
    for _ in range(2):
        result = asyncio.run(server.tools[0].handler(arguments))
        if (destination / "contract.json").exists():
            break
    return result


def test_save_defaults_workdir_and_records_folder(tmp_path, repo):
    result = accept_contract(
        payload(), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert not result.get("is_error")
    runtime = _saved(tmp_path / "out")["runtime"]
    assert runtime["source_subfolder"] == "agents/a"
    assert runtime["workdir"] == "agents/a"


def test_save_refuses_workdir_outside(tmp_path, repo):
    result = accept_contract(
        payload(runtime={"language": "python", "workdir": "agents/b"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert result.get("is_error")
    assert "runtime_workdir_outside_subfolder" in result["content"][0]["text"]
    assert not (tmp_path / "out" / "contract.json").exists()


def test_no_subfolder_contract_dump_unchanged(tmp_path, repo):
    assert "source_subfolder" not in Runtime().model_dump()
    assert "source_subfolder" not in AgentContract(agent="x", runtime=Runtime()).model_dump()["runtime"]
    assert "source_subfolder" not in json.dumps(Runtime.model_json_schema())

    for subfolder in (None, ""):
        destination = tmp_path / f"out-{subfolder!r}"
        accept_contract(
            payload(runtime={"language": "python", "source_subfolder": "agents/z"}),
            destination,
            source_root=repo,
            subfolder=subfolder,
        )
        runtime = _saved(destination)["runtime"]
        assert "source_subfolder" not in runtime
        assert runtime["workdir"] == ""


@pytest.mark.parametrize("written", ["agents/b/", "./agents/b", "../b", "/etc"])
@pytest.mark.parametrize("subfolder", [None, "agents/a"])
def test_a_folder_the_model_writes_itself_never_costs_a_turn(tmp_path, repo, written, subfolder):
    # The harness records the folder; whatever the model put there is dropped, never refused.
    result = accept_contract(
        payload(runtime={"language": "python", "source_subfolder": written}),
        tmp_path,
        source_root=repo,
        subfolder=subfolder,
    )

    assert not result.get("is_error"), result
    runtime = _saved(tmp_path)["runtime"]
    assert runtime.get("source_subfolder", "") == (subfolder or "")


def test_amend_keeps_recorded_folder(tmp_path, repo):
    accept_contract(payload(), tmp_path, source_root=repo, subfolder="agents/a")
    contract = load(tmp_path)

    added, _ = add_rule(contract, tmp_path, rule="Never share secrets", why="policy")

    assert added
    assert _saved(tmp_path)["runtime"]["source_subfolder"] == "agents/a"


def test_instrumentation_reads_agent_folder(tmp_path, repo):
    own = tmp_path / "own"
    accept_contract(payload(), own, source_root=repo, subfolder="agents/a")
    assert _saved(own)["instrumentation"] == "none"

    whole = tmp_path / "whole"
    accept_contract(payload(), whole, source_root=repo)
    assert _saved(whole)["instrumentation"] == "traceai"


def test_save_on_missing_folder_saves_nothing(tmp_path, repo):
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=repo, subfolder="agents/zzz")

    result = _submit(server, payload(), destination)

    assert result.get("is_error")
    assert "subfolder_not_found" in result["content"][0]["text"]
    assert not (destination / "contract.json").exists()


def test_save_with_no_source_root_works(tmp_path):
    result = accept_contract(payload(), tmp_path, subfolder="agents/a")

    assert not result.get("is_error")
    assert "source_subfolder" not in (_saved(tmp_path).get("runtime") or {})


def test_no_subfolder_null_runtime_stays_null(tmp_path, repo):
    source = resolve("repo", name="demo", root=str(repo), subfolder="")
    stage, destination = open_stage(source, out=tmp_path / "out")

    _submit(stage.spec.servers["contract"], payload(), destination)

    assert _saved(destination).get("runtime") is None


@pytest.mark.parametrize("subfolder", ["agents/a", ""])
def test_open_stage_saves_the_folder(tmp_path, repo, subfolder):
    source = resolve("repo", name="demo", root=str(repo), subfolder=subfolder)
    stage, destination = open_stage(source, out=tmp_path / "out")

    _submit(
        stage.spec.servers["contract"],
        payload(runtime={"language": "python"}),
        destination,
    )

    runtime = _saved(destination)["runtime"]
    if subfolder:
        assert runtime["source_subfolder"] == "agents/a"
        assert runtime["workdir"] == "agents/a"
    else:
        assert "source_subfolder" not in runtime
        assert runtime["workdir"] == ""


def _compose_stack(root: Path, location: str, builds: str) -> dict:
    (root / location).parent.mkdir(parents=True, exist_ok=True)
    (root / location).write_text(
        f"services:\n  agent:\n    build: {builds}\n    command: [python, agent.py]\n"
    )
    return {
        "language": "python",
        "execution": "compose",
        "compose_file": location,
        "service": "agent",
    }


@pytest.mark.parametrize(
    ("location", "builds"),
    [("compose.yaml", "agents/b"), ("agents/a/compose.yaml", "../b")],
)
def test_save_refuses_a_control_service_building_a_sibling(tmp_path, repo, location, builds):
    runtime = _compose_stack(repo, location, builds)

    result = accept_contract(
        payload(runtime=runtime), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert result.get("is_error")
    assert "runtime_compose_service_outside_subfolder" in result["content"][0]["text"]
    assert not (tmp_path / "out" / "contract.json").exists()


def test_save_keeps_a_control_service_building_the_folder(tmp_path, repo):
    runtime = _compose_stack(repo, "compose.yaml", "agents/a")

    result = accept_contract(
        payload(runtime=runtime), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert not result.get("is_error")
    assert _saved(tmp_path / "out")["runtime"]["source_subfolder"] == "agents/a"


def _compose_with_declared_port(root: Path, location: str, builds: str) -> dict:
    (root / location).parent.mkdir(parents=True, exist_ok=True)
    (root / location).write_text(
        f"services:\n  agent:\n    build: {builds}\n    command: [python, agent.py]\n"
        '    ports: ["${AGENT_PORT}:8080"]\n'
    )
    (root / "agents" / "a" / "alk.yaml").write_text(
        'runtime:\n  environment:\n    AGENT_PORT: "9000"\n'
    )
    return {
        "language": "python",
        "execution": "compose",
        "compose_file": location,
        "service": "agent",
    }


def test_save_reads_a_siblings_build_through_a_declared_value(tmp_path, repo):
    (repo / "compose.yaml").write_text(
        "services:\n  agent:\n    build: ${AGENT_DIR}\n    command: [python, agent.py]\n"
    )
    (repo / "agents" / "a" / "alk.yaml").write_text(
        'runtime:\n  environment:\n    AGENT_DIR: "agents/b"\n'
    )
    runtime = {
        "language": "python",
        "execution": "compose",
        "compose_file": "compose.yaml",
        "service": "agent",
    }

    result = accept_contract(
        payload(runtime=runtime), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert "runtime_compose_service_outside_subfolder" in result["content"][0]["text"]


def test_save_still_refuses_a_sibling_with_declared_values(tmp_path, repo):
    runtime = _compose_with_declared_port(repo, "compose.yaml", "agents/b")

    result = accept_contract(
        payload(runtime=runtime), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert "runtime_compose_service_outside_subfolder" in result["content"][0]["text"]


def test_save_leaves_a_bad_alk_yaml_to_bundling(tmp_path, repo):
    (repo / "agents" / "a" / "alk.yaml").write_text("- not an object\n")

    result = accept_contract(
        payload(runtime={"language": "python"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert (tmp_path / "out" / "contract.json").exists()


_GOOD_SERVICE = "services:\n  agent:\n    build: .\n"


@pytest.mark.parametrize(
    ("files", "links", "runtime"),
    [
        ({"docker-compose.yml": "x: " + "[" * 1000 + "]" * 1000 + "\n"}, [], {}),
        ({"docker-compose.yml": "x: [\n"}, [], {}),
        (
            {"docker-compose.yml": "include:\n  - loop.yml\n" + _GOOD_SERVICE},
            [("loop.yml", "loop.yml")],
            {},
        ),
        ({"docker-compose.yml": "include:\n  - " + "a" * 5000 + ".yml\n" + _GOOD_SERVICE}, [], {}),
        ({}, [], {"compose_file": "agents/a/" + "a" * 5000 + ".yml"}),
        ({"docker-compose.yml": 'include:\n  - "a\\0b.yml"\n' + _GOOD_SERVICE}, [], {}),
        ({}, [], {"compose_file": "agents/a/missing.yml"}),
    ],
    ids=["deep", "invalid", "include-loop", "include-long", "named-long", "include-nul", "named-missing"],
)
def test_a_compose_file_nobody_can_read_does_not_stop_the_save(
    tmp_path, repo, files, links, runtime
):
    folder = repo / "agents" / "a"
    for name, body in files.items():
        (folder / name).write_text(body)
    for name, target in links:
        (folder / name).symlink_to(target)

    result = accept_contract(
        payload(runtime={"language": "python", **runtime}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert (tmp_path / "out" / "contract.json").exists()


def test_save_checks_a_tool_in_the_folder_the_run_imports_from(tmp_path, repo):
    (repo / "agent.py").write_text("def lookup():\n    return 1\n")
    (repo / "agents" / "a" / "agent.py").write_text("# def lookup():\n#     return 1\n")
    entry = {"tool": "lookup", "mode": "import", "module": "agent", "callable": "lookup"}

    result = accept_contract(
        payload(tools=[{"name": "lookup"}], tool_entrypoints=[entry]),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert result.get("is_error"), result
    assert "lookup" in result["content"][0]["text"]
    assert not (tmp_path / "out" / "contract.json").exists()


def _alias_bomb(levels: int) -> str:
    compose = "x-0: &a0 [v,v,v,v,v,v,v,v,v]\n" + "".join(
        f"x-{level}: &a{level} [{','.join([f'*a{level - 1}'] * 9)}]\n" for level in range(1, levels)
    )
    return compose + f"services:\n  agent:\n    build: {{context: ., args: *a{levels - 1}}}\n"


def _anchors(levels: int, leaf: str = "v") -> str:
    return f"x-0: &a0 [{','.join([leaf] * 9)}]\n" + "".join(
        f"x-{level}: &a{level} [{','.join([f'*a{level - 1}'] * 9)}]\n" for level in range(1, levels)
    )


def _many_services(services: int, levels: int) -> str:
    top = f"*a{levels - 1}"
    return _anchors(levels) + "services:\n" + "".join(
        f"  s{index}: {{build: {{context: ., args: {top}}}, image: {top}, ports: {top}, "
        f"deploy: {top}, volumes: {top}}}\n"
        for index in range(services)
    )


def _long_string(length: int, levels: int) -> str:
    return (
        f'x-s: &s "{"v" * length}"\n'
        + _anchors(levels, leaf="*s")
        + f"services:\n  agent:\n    build: {{context: ., args: *a{levels - 1}}}\n"
    )


def _dict_bomb(levels: int) -> str:
    def keys(ref):
        return "{" + ", ".join(f"k{index}: {ref}" for index in range(9)) + "}"

    return (
        f"x-0: &a0 {keys('v')}\n"
        + "".join(f"x-{level}: &a{level} {keys(f'*a{level - 1}')}\n" for level in range(1, levels))
        + f"services:\n  agent:\n    build: {{context: ., args: *a{levels - 1}}}\n"
    )


def _deep_groups(depth: int, size: int) -> str:
    group = "[" * depth + "]" * depth
    return "x-a: [" + ",".join([group] * (size // (len(group) + 1))) + "]\n"


def _merge_chain(keys: int, levels: int) -> str:
    # Each level is a new mapping holding every key above it.
    return (
        "x-0: &m0 {" + ", ".join(f"k{index}: 1" for index in range(keys)) + "}\n"
        + "".join(f"x-{level}: &m{level} {{<<: *m{level - 1}, l{level}: 1}}\n" for level in range(1, levels))
    )


@pytest.mark.parametrize(
    "name, text",
    [
        pytest.param("docker-compose.yml", _alias_bomb(9), id="nested-aliases"),
        pytest.param("docker-compose.yml", _many_services(200, 5), id="many-services"),
        pytest.param("docker-compose.yml", _long_string(60_000, 4), id="long-string"),
        pytest.param("docker-compose.yml", _dict_bomb(8), id="dict-aliases"),
        pytest.param(
            "docker-compose.yml",
            _merge_chain(20_000, 2_000) + "services:\n  agent:\n    build: .\n",
            id="compose-merge-keys",
        ),
        pytest.param("alk.yaml", _merge_chain(20_000, 2_000), id="alk-merge-keys"),
    ],
)
def test_a_crafted_yaml_file_does_not_hold_up_the_save(tmp_path, repo, name, text):
    import time

    (repo / "agents" / "a" / name).write_text(text)
    started = time.monotonic()

    result = accept_contract(
        payload(runtime={"language": "python"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert time.monotonic() - started < 5
    assert not result.get("is_error"), result


def test_selection_refuses_a_compose_file_of_nested_aliases(repo):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError, select_runtime

    (repo / "agents" / "a" / "docker-compose.yml").write_text(_alias_bomb(9))

    with pytest.raises(RuntimeSelectionError, match="compose_structural_interpolation_limit"):
        select_runtime(
            repo,
            {"language": "python", "source_subfolder": "agents/a", "workdir": "agents/a"},
            validate_environment_dependencies=False,
        )


def _select_in_folder(repo):
    from fi.alk.harness.runtime_selection import select_runtime

    return select_runtime(
        repo,
        {"language": "python", "source_subfolder": "agents/a", "workdir": "agents/a"},
        validate_environment_dependencies=False,
    )


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_alias_bomb(4), id="nested-aliases"),
        # Each value is under the budget alone; together they're over it.
        pytest.param(_many_services(20, 2), id="many-services"),
        # Few nodes, many characters.
        pytest.param(_long_string(5_000, 2), id="long-string"),
        pytest.param(_dict_bomb(3), id="dict-aliases"),
    ],
)
def test_one_budget_covers_the_whole_selection(repo, monkeypatch, text):
    from fi.alk.harness import runtime_selection

    monkeypatch.setattr(runtime_selection, "_STRUCTURE_NODES", 1_000)
    (repo / "agents" / "a" / "docker-compose.yml").write_text(text)

    with pytest.raises(
        runtime_selection.RuntimeSelectionError, match="compose_structural_interpolation_limit"
    ):
        _select_in_folder(repo)


@pytest.mark.parametrize(
    "text, entries, code",
    [
        pytest.param(_merge_chain(20, 10), 100, "compose_yaml_too_large", id="wide"),
        # Under the entry limit, but deeper than any real file nests its merges.
        pytest.param(_merge_chain(1, 40), None, "compose_yaml_merge_cycle_or_depth", id="deep"),
        pytest.param(_deep_groups(17, 100), None, "compose_yaml_too_deep", id="deep-flow"),
    ],
)
def test_selection_refuses_merge_keys_that_build_too_much(repo, monkeypatch, text, entries, code):
    from fi.alk.harness import runtime_selection

    if entries:
        monkeypatch.setattr(runtime_selection, "_YAML_ENTRIES", entries)
    (repo / "agents" / "a" / "docker-compose.yml").write_text(
        text + "services:\n  agent:\n    build: .\n"
    )

    with pytest.raises(runtime_selection.RuntimeSelectionError, match=f"^{code}$"):
        _select_in_folder(repo)


def test_bounded_loading_reads_an_honest_file_as_yaml_does(repo):
    import yaml

    from fi.alk.harness.runtime_selection import bounded_yaml_load

    text = (
        "x-common: &common {restart: always, environment: {A: '1'}}\n"
        "x-more: &more {<<: *common, init: true}\n"
        "services:\n"
        "  agent: {<<: [*more], build: ., ports: ['8080:8080']}\n"
        "  worker: {<<: *common, build: ., depends_on: [agent]}\n"
    )
    (repo / "agents" / "a" / "docker-compose.yml").write_text(text)

    assert bounded_yaml_load(text) == yaml.safe_load(text)
    assert bounded_yaml_load("") is None
    _select_in_folder(repo)


def test_runtime_manifest_refuses_merge_keys_that_build_too_much(repo, monkeypatch):
    from fi.alk.harness import runtime_selection
    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _declared_runtime_environment

    monkeypatch.setattr(runtime_selection, "_YAML_ENTRIES", 100)
    (repo / "agents" / "a" / "alk.yaml").write_text(_merge_chain(20, 10))

    with pytest.raises(BundleAuthorError, match="runtime_manifest_invalid: yaml_too_large"):
        _declared_runtime_environment(repo / "agents" / "a")


def test_runtime_manifest_refuses_a_file_past_its_size(repo, monkeypatch):
    from fi.alk.harness import bundle_author_v2

    monkeypatch.setattr(bundle_author_v2, "_LARGEST_RUNTIME_MANIFEST", 10)
    (repo / "agents" / "a" / "alk.yaml").write_text("runtime: {environment: {}}\n")

    with pytest.raises(bundle_author_v2.BundleAuthorError, match="larger than"):
        bundle_author_v2._declared_runtime_environment(repo / "agents" / "a")


def test_loading_refuses_a_base_60_number_too_long_to_build(repo):
    import time

    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _declared_runtime_environment
    from fi.alk.harness.runtime_selection import YamlTooLarge, bounded_yaml_load

    assert bounded_yaml_load("t: 1:30:00\nu: " + ":".join(["1"] * 17) + "\n")["t"] == 5400
    # Only numbers: text with more colons, such as a PATH, still loads.
    many = ":".join(["1"] * 30)
    assert bounded_yaml_load(f'p: "{many}"\nq: a:{many}\n') == {"p": many, "q": f"a:{many}"}
    started = time.monotonic()
    with pytest.raises(YamlTooLarge, match="yaml_scalar_too_large"):
        bounded_yaml_load("x-a: " + ":".join(["1"] * 200_000) + "\n")
    assert time.monotonic() - started < 2

    (repo / "agents" / "a" / "alk.yaml").write_text("x-a: " + ":".join(["1"] * 18) + "\n")
    with pytest.raises(BundleAuthorError, match="runtime_manifest_invalid: yaml_scalar_too_large"):
        _declared_runtime_environment(repo / "agents" / "a")


def test_loading_refuses_flow_nesting_past_16(repo):
    import time

    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _declared_runtime_environment
    from fi.alk.harness.runtime_selection import YamlTooLarge, bounded_yaml_load

    assert bounded_yaml_load("x: " + "[" * 16 + "]" * 16 + "\n") is not None
    with pytest.raises(YamlTooLarge, match="yaml_too_deep"):
        bounded_yaml_load("x: " + "{a: " * 16 + "[]" + "}" * 16 + "\n")
    # About 4 s to read under the save's 128 KB before the limit.
    started = time.monotonic()
    with pytest.raises(YamlTooLarge, match="yaml_too_deep"):
        bounded_yaml_load(_deep_groups(400, 120_000))
    assert time.monotonic() - started < 0.5

    (repo / "agents" / "a" / "alk.yaml").write_text(_deep_groups(17, 100))
    with pytest.raises(BundleAuthorError, match="runtime_manifest_invalid: yaml_too_deep"):
        _declared_runtime_environment(repo / "agents" / "a")


@pytest.mark.parametrize("name", ["docker-compose.yml", "alk.yaml"])
def test_deep_flow_nesting_does_not_hold_up_the_save(tmp_path, repo, name, monkeypatch):
    from fi.alk.harness import runtime_selection

    # About 4 s to read before the limit. The bound is shown by the loader's work, not the runner's
    # clock: the scanner stops at the sixteenth open group, a handful of tokens in, however long
    # the file is. Without the limit, a sixth of this file takes about 19,000 token fetches.
    (repo / "agents" / "a" / name).write_text(_deep_groups(400, 120_000))
    loader = runtime_selection._BoundedLoader
    fetch, opening = loader.fetch_more_tokens, loader.fetch_flow_collection_start
    fetched, refused = [0], []

    def counted(self):
        fetched[0] += 1
        return fetch(self)

    def opened(self, token_class):
        try:
            return opening(self, token_class)
        except runtime_selection.YamlTooLarge:
            refused.append(self.flow_level)
            raise

    monkeypatch.setattr(loader, "fetch_more_tokens", counted)
    monkeypatch.setattr(loader, "fetch_flow_collection_start", opened)

    result = accept_contract(
        payload(runtime={"language": "python"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert refused == [16]
    assert fetched[0] < 100


def test_loading_refuses_a_long_tag_prefix():
    from fi.alk.harness.runtime_selection import YamlTooLarge, bounded_yaml_load

    assert bounded_yaml_load("%TAG !e! tag:yaml.org,2002:\n---\na: !e!str 5\n") == {"a": "5"}
    # Each `!a` gets its own copy of the prefix: 131 KB built about 1 GB.
    with pytest.raises(YamlTooLarge, match="yaml_tag_too_long"):
        bounded_yaml_load("%TAG !a! tag:" + "x" * 1025 + "\n--- !a!x\na: 1\n")


def test_the_check_runs_off_the_loop_and_a_refusal_meanwhile_wins(tmp_path, repo, monkeypatch):
    import threading

    from fi.alk.harness import tools
    from fi.alk.harness.failure_file import FAILURE_FILE

    destination = tmp_path / "out"
    server = contract_tools(
        destination, source_root=repo, scan_root=repo, subfolder="agents/a", save_checks="thread"
    )
    arguments = payload(
        runtime={"language": "python"}, hard_constraints=["be polite"], data_store={"kind": "none"}
    )
    beat = threading.Event()
    seen: dict = {}

    def check_that_waits_for_the_loop(*args):
        # Off the loop, the loop keeps beating while this waits; on it, no beat could come.
        seen["thread"] = threading.get_ident()
        beat.clear()
        seen["loop_beat_meanwhile"] = beat.wait(10)

    async def save(during):
        seen["loop_thread"] = threading.get_ident()
        done = asyncio.Event()

        async def beating():
            while not done.is_set():
                beat.set()
                await asyncio.sleep(0.01)

        task = asyncio.create_task(beating())
        monkeypatch.setattr(tools, "_builds_a_sibling", during)
        result = await server.tools[0].handler(arguments)
        done.set()
        await task
        return result

    result = asyncio.run(save(check_that_waits_for_the_loop))
    assert (destination / "contract.json").exists(), result
    assert seen["thread"] != seen["loop_thread"]
    assert seen["loop_beat_meanwhile"] is True

    (destination / "contract.json").unlink()

    def refused_meanwhile(*args):
        (destination / FAILURE_FILE).write_text("{}")

    asyncio.run(save(refused_meanwhile))
    assert not (destination / "contract.json").exists()


def test_an_alk_yaml_without_end_is_read_only_to_its_limit(tmp_path, repo, monkeypatch, capsys):
    import io

    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _declared_runtime_environment

    class Endless(io.RawIOBase):
        def readable(self):
            return True

        def read(self, size=-1):
            assert size >= 0, "read to the end"
            return b"#" * size

    folder = repo / "agents" / "a"
    (folder / "alk.yaml").write_text("")
    (folder / "compose.yaml").write_text("services:\n  agent:\n    build: ../b\n")
    opened = Path.open
    # Like a link to /proc/self/pagemap: its size says 0 and it reads without end.
    monkeypatch.setattr(
        Path,
        "open",
        lambda path, *args, **kwargs: Endless()
        if path.name == "alk.yaml"
        else opened(path, *args, **kwargs),
    )
    with pytest.raises(BundleAuthorError, match="larger than 1 MiB"):
        _declared_runtime_environment(folder)
    result = accept_contract(
        payload(runtime=_SIBLING), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert not result.get("is_error"), result
    assert capsys.readouterr().err == ""


def test_one_count_covers_every_included_file(repo, monkeypatch):
    from fi.alk.harness import runtime_selection

    included = "x-b: [" + ", ".join(["1"] * 30) + "]\n"
    main = "include:\n  - more.yml\nx-a: [" + ", ".join(["1"] * 30) + "]\n" + _GOOD_SERVICE
    counts = []
    for text in (main, included):
        budget = [10**6]
        runtime_selection.bounded_yaml_load(text, budget)
        counts.append(10**6 - budget[0])
    # Each file is under the count alone; together they're over it.
    monkeypatch.setattr(runtime_selection, "_YAML_ENTRIES", max(counts) + 1)
    (repo / "agents" / "a" / "docker-compose.yml").write_text(main)
    (repo / "agents" / "a" / "more.yml").write_text(included)

    with pytest.raises(runtime_selection.RuntimeSelectionError, match="compose_yaml_too_large"):
        _select_in_folder(repo)


def _plain_list(items: int) -> str:
    return "x-a: [" + ",".join(["1"] * items) + "]\n"


_SIBLING = {
    "language": "python",
    "execution": "compose",
    "compose_file": "agents/a/compose.yaml",
    "service": "agent",
}


@pytest.mark.parametrize(
    "files",
    [
        # Each took the save 5-10 s to read on the event loop.
        pytest.param({"compose.yaml": _plain_list(1_000_000)}, id="compose"),
        pytest.param({"alk.yaml": _plain_list(500_000)}, id="alk"),
        # Under the save's size alone; together over it.
        pytest.param(
            {"compose.yaml": "#" * 70_000 + "\n", "alk.yaml": "#" * 70_000 + "\n"},
            id="together",
        ),
    ],
)
def test_save_leaves_files_past_real_sizes_to_bundling(tmp_path, repo, capsys, files):
    import time

    from fi.alk.harness.runtime_selection import COMPOSE_SERVICE_OUTSIDE_FOLDER, select_runtime

    folder = repo / "agents" / "a"
    sibling = "services:\n  agent:\n    build: ../b\n"
    (folder / "compose.yaml").write_text(files.get("compose.yaml", "") + sibling)
    if "alk.yaml" in files:
        (folder / "alk.yaml").write_text(files["alk.yaml"])
    started = time.monotonic()

    result = accept_contract(
        payload(runtime=_SIBLING), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert time.monotonic() - started < 2
    assert not result.get("is_error"), result
    assert capsys.readouterr().err == ""
    if len(files) == 2:
        # Bundling reads up to 2 MB and refuses the same service; this row is quick to read.
        with pytest.raises(ValueError, match=COMPOSE_SERVICE_OUTSIDE_FOLDER):
            select_runtime(
                repo,
                {**_SIBLING, "source_subfolder": "agents/a", "workdir": "agents/a"},
                validate_environment_dependencies=False,
            )


def test_save_leaves_compose_overlays_to_bundling(tmp_path, repo, capsys, monkeypatch):
    from fi.alk.harness import compose_merge

    merged = []
    monkeypatch.setattr(compose_merge, "merge_compose", lambda *args, **kwargs: merged.append(args))
    folder = repo / "agents" / "a"
    (folder / "compose.yaml").write_text("services:\n  agent:\n    build: ../b\n")
    (folder / "override.yaml").write_text("services:\n  agent:\n    init: true\n")

    result = accept_contract(
        payload(runtime={**_SIBLING, "compose_overrides": ["agents/a/override.yaml"]}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert merged == []
    assert capsys.readouterr().err == ""


def test_a_skipped_check_names_the_error_type_alone(tmp_path, repo, caplog):
    (repo / "agents" / "a" / "alk.yaml").write_text("runtime: [customer-line-42\n")

    with caplog.at_level("WARNING", logger="fi.alk.harness.tools"):
        result = accept_contract(
            payload(runtime={"language": "python"}),
            tmp_path / "out",
            source_root=repo,
            subfolder="agents/a",
        )

    assert not result.get("is_error"), result
    assert [record.getMessage() for record in caplog.records] == [
        "sibling check skipped: BundleAuthorError"
    ]
    assert "customer-line-42" not in caplog.text


def test_a_bug_in_the_sibling_check_is_not_swallowed(tmp_path, repo, monkeypatch):
    from fi.alk.harness import tools

    def broken(*args, **kwargs):
        raise TypeError("a bug")

    monkeypatch.setattr(tools, "select_runtime", broken)

    with pytest.raises(TypeError, match="a bug"):
        accept_contract(
            payload(runtime={"language": "python"}),
            tmp_path / "out",
            source_root=repo,
            subfolder="agents/a",
        )


@pytest.mark.parametrize(
    "link, target, named",
    [
        ("agents/up", "..", "agents/up"),
        ("self", ".", "self"),
        ("agents/a/x", "..", "agents/a/x"),
        # Out of the repository and back in, to the root.
        ("ext", "..", "ext/repo"),
    ],
)
def test_a_folder_that_links_to_its_own_folder_or_above_is_not_a_folder(repo, link, target, named):
    from fi.alk.harness.source_folder import SubfolderNotFound, agent_folder

    (repo / link).symlink_to(target)

    with pytest.raises(SubfolderNotFound):
        agent_folder(repo, named)


def test_a_folder_that_links_to_a_sibling_is_still_a_folder(repo):
    from fi.alk.harness.source_folder import agent_folder

    (repo / "agents" / "current").symlink_to("b")

    assert agent_folder(repo, "agents/current") == (repo / "agents" / "b").resolve()


@pytest.mark.parametrize("shell", ["sh", "/bin/sh"])
def test_save_refuses_a_shell_command_only_under_a_folder(tmp_path, repo, shell):
    runtime = {"language": "python", "command": [shell, "-c", "cd ../b && python agent.py"]}

    refused = accept_contract(
        payload(runtime=runtime), tmp_path / "in", source_root=repo, subfolder="agents/a"
    )
    kept = accept_contract(
        payload(runtime=runtime), tmp_path / "root", source_root=repo
    )

    assert refused.get("is_error")
    assert "runtime_command_shell_forbidden" in refused["content"][0]["text"]
    assert not (tmp_path / "in" / "contract.json").exists()
    assert not kept.get("is_error")
    assert _saved(tmp_path / "root")["runtime"]["command"] == runtime["command"]


def _deploy(folder: Path, value: str, copies: int = 1, build: str = ".") -> None:
    (folder / "compose.yaml").write_text(
        f"x-s: &s '{value}'\nservices:\n  agent:\n    build: {build}\n    deploy: ["
        + ", ".join(["*s"] * copies)
        + "]\n"
    )


def _select_compose(repo: Path, environment: dict[str, str]):
    from fi.alk.harness.runtime_selection import select_runtime

    return select_runtime(
        repo,
        {
            "language": "python",
            "execution": "compose",
            "compose_file": "agents/a/compose.yaml",
            "service": "agent",
            "source_subfolder": "agents/a",
            "workdir": "agents/a",
        },
        public_environment=environment,
        validate_environment_dependencies=False,
    )


@pytest.mark.parametrize("reference", ["$A", "${A}"])
@pytest.mark.parametrize("times, refused", [(65, False), (66, True)])
def test_selection_refuses_a_value_repeated_past_the_string_limit(
    repo, reference, times, refused
):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    _deploy(repo / "agents" / "a", reference * times)
    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
            _select_compose(repo, {"A": "x" * 1000})
    else:
        _select_compose(repo, {"A": "x" * 1000})


@pytest.mark.parametrize("copies, refused", [(100, False), (200, True)])
def test_what_a_string_builds_is_charged_for_every_alias(repo, copies, refused):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    _deploy(repo / "agents" / "a", "$A", copies)
    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
            _select_compose(repo, {"A": "x" * 60_000})
    else:
        _select_compose(repo, {"A": "x" * 60_000})


@pytest.mark.parametrize("times, raised", [(65, None), (66, "compose_structural_interpolation_limit")])
def test_the_save_caps_a_value_from_alk_yaml_repeated_in_compose(
    tmp_path, repo, capsys, monkeypatch, times, raised
):
    from fi.alk.harness import tools

    folder = repo / "agents" / "a"
    (folder / "alk.yaml").write_text("runtime:\n  environment:\n    A: '" + "x" * 1000 + "'\n")
    _deploy(folder, "$A" * times)
    seen = []
    real = tools.select_runtime

    def recorded(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        except Exception as exc:
            seen.append(str(exc))
            raise

    monkeypatch.setattr(tools, "select_runtime", recorded)

    result = accept_contract(
        payload(runtime={**_SIBLING, "service": "agent"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert seen == ([raised] if raised else [])
    assert capsys.readouterr().err == ""


def test_loading_counts_mapping_keys(repo):
    from fi.alk.harness.runtime_selection import YamlTooLarge, bounded_yaml_load

    text = "{" + ", ".join(f"k{i}: {i}" for i in range(10)) + "}"

    # The mapping, what it merges, ten keys and ten values.
    assert len(bounded_yaml_load(text, [31])) == 10
    with pytest.raises(YamlTooLarge):
        bounded_yaml_load(text, [30])


def _racing_server(tmp_path, repo, save_checks=None):
    destination = tmp_path / "out"
    server = contract_tools(
        destination,
        source_root=repo,
        scan_root=repo,
        subfolder="agents/a",
        save_checks=save_checks,
    )
    return destination, server.tools[0].handler


def _plain(notes: str) -> dict:
    return payload(
        runtime={"language": "python"},
        hard_constraints=["be polite"],
        data_store={"kind": "none"},
        notes=notes,
    )


def test_the_contract_sent_last_is_saved_when_an_earlier_one_finishes_later(
    tmp_path, repo, monkeypatch
):
    import threading

    from fi.alk.harness import tools

    destination, submit = _racing_server(tmp_path, repo, "thread")
    second_saved = threading.Event()
    real_checked = tools._checked_contract
    real_save = tools._save_contract

    def checked(arguments, **kwargs):
        result = real_checked(arguments, **kwargs)
        if arguments.get("notes") == "sent-first":
            assert second_saved.wait(10)
        return result

    def save(contract, dest):
        try:
            return real_save(contract, dest)
        finally:
            if contract.notes == "sent-second":
                second_saved.set()

    monkeypatch.setattr(tools, "_checked_contract", checked)
    monkeypatch.setattr(tools, "_save_contract", save)

    async def both():
        return await asyncio.gather(submit(_plain("sent-first")), submit(_plain("sent-second")))

    first, second = asyncio.run(both())

    assert _saved(destination)["notes"] == "sent-second"
    assert first["content"][0]["text"].startswith("Not saved: a contract submitted after this one")
    assert not second.get("is_error"), second


def test_a_refusal_during_the_check_wins_though_its_failure_file_is_not_written(
    tmp_path, repo, monkeypatch
):
    import threading

    from fi.alk.harness import tools

    destination, submit = _racing_server(tmp_path, repo, "thread")
    checking, refused = threading.Event(), threading.Event()
    real = tools._checked_contract

    def checked(arguments, **kwargs):
        checking.set()
        assert refused.wait(10)
        return real(arguments, **kwargs)

    def unwritable(*args):
        refused.set()
        raise OSError("disk full")

    monkeypatch.setattr(tools, "_checked_contract", checked)
    from fi.alk.harness import agent_type_check

    # The reading's verdict, as SecondLook asks for it.
    monkeypatch.setattr(agent_type_check, "decide", lambda claimed, *args, **kwargs: "refuse" if claimed == "computer_use" else "keep")
    monkeypatch.setattr(tools, "write_failure_file", unwritable)

    async def both():
        saving = asyncio.ensure_future(submit(_plain("saving")))
        # The refusal comes once the check is under way, so only the check after it can see it.
        assert await asyncio.to_thread(checking.wait, 10)
        with pytest.raises(OSError):
            await submit({**_plain("refusing"), "modality": "computer_use"})
        return await saving

    saving = asyncio.run(both())

    assert not (destination / "contract.json").exists()
    assert "Don't submit again" in saving["content"][0]["text"]


def test_a_crafted_python_file_does_not_hold_up_the_conversation(tmp_path, repo):
    import time

    from fi.alk.harness.python_source import LARGEST_PARSED_MODULE

    # Parsing this costs the square of its size: about 7 s on 3.12 and 0.7 s on 3.11 at 1 MiB.
    line = "f'{a}'\n"
    lines = (1024 * 1024) // len(line)
    (repo / "agents" / "a" / "crafted.py").write_text("import traceai_openai\n" + line * lines)
    # Just under the limit it's parsed, and that is quick.
    small = "import traceai_openai\n" + line * ((LARGEST_PARSED_MODULE // 2) // len(line))
    (repo / "agents" / "a" / "small.py").write_text(small)
    destination, submit = _racing_server(tmp_path, repo)

    async def save():
        worst = [0.0]
        done = asyncio.Event()

        async def beat():
            last = time.perf_counter()
            while not done.is_set():
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                worst[0], last = max(worst[0], now - last), now

        beating = asyncio.create_task(beat())
        # The scan doesn't parse the crafted file; searched as bytes, it names no browser tool, so
        # leaving it unread doesn't cut the scan, and the reading is saved without a look.
        # A save made while the session's checks still run answers "not checked in time" (on a
        # loaded host they can outlast the deadline), and the model writes again: so does this.
        for _ in range(60):
            result = await submit(_plain("crafted"))
            if not _text(result).startswith("not checked in time"):
                break
            await asyncio.sleep(0.5)
        done.set()
        await beating
        return result, worst[0]

    # The heap the tests before this one built is frozen, so a full collection of it can't land
    # inside the save (one took 0.3 s inside a parse on CI). The save's own collections still count.
    gc.collect()
    gc.freeze()
    try:
        result, worst = asyncio.run(save())
    finally:
        gc.unfreeze()

    assert not result.get("is_error"), result
    assert _saved(destination)["instrumentation"] == "traceai"
    # Absorbs shared CI runner scheduling jitter (up to ~0.32 s) while remaining
    # well below a real 1 MiB crafted-file parse stall (~0.7 s on 3.11, ~7 s on 3.12).
    assert worst < 0.5, f"event loop stalled for {worst:.3f}s (limit 0.5s)"


@pytest.mark.parametrize("copies, refused", [(3, False), (4, True)])
def test_each_reference_is_charged_however_little_it_builds(repo, copies, refused):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    # An empty value builds nothing, but each `$A` is still worked: 30,000 a copy.
    _deploy(repo / "agents" / "a", "$A" * 30_000, copies)
    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
            _select_compose(repo, {"A": ""})
    else:
        _select_compose(repo, {"A": ""})


@pytest.mark.parametrize(
    "text, refused",
    [
        ("x" * 536 + "$A", False),
        ("x" * 537 + "$A", True),
        # What it keeps after the last reference, too.
        ("${A}" + "x" * 536, False),
        ("${A}" + "x" * 537, True),
    ],
)
def test_what_a_string_keeps_counts_towards_what_it_builds(repo, text, refused):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    _deploy(repo / "agents" / "a", text)
    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
            _select_compose(repo, {"A": "y" * 65_000})
    else:
        _select_compose(repo, {"A": "y" * 65_000})


@pytest.mark.parametrize("copies, refused", [(3, False), (4, True)])
def test_each_brace_is_charged(repo, copies, refused):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    # 16,000 `${A}` a copy: 32,000 with its closing brace charged, 16,000 with the `$` alone, so
    # a fourth copy passes 100,000 only when the braces count.
    _deploy(repo / "agents" / "a", "${A}" * 16_000, copies)
    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
            _select_compose(repo, {"A": ""})
    else:
        _select_compose(repo, {"A": ""})


def test_an_earlier_contract_is_saved_when_the_later_ones_write_fails(tmp_path, repo, monkeypatch):
    import threading

    from fi.alk.harness import tools

    destination, submit = _racing_server(tmp_path, repo, "thread")
    second_written = threading.Event()
    real_check, real_save = tools._checked_contract, tools._save_contract

    def checked(arguments, **kwargs):
        result = real_check(arguments, **kwargs)
        if arguments.get("notes") == "sent-first":
            assert second_written.wait(10)
        return result

    def save(contract, where):
        if contract.notes == "sent-second":
            second_written.set()
            raise OSError("disk full")
        return real_save(contract, where)

    monkeypatch.setattr(tools, "_checked_contract", checked)
    monkeypatch.setattr(tools, "_save_contract", save)

    async def both():
        return await asyncio.gather(
            submit(_plain("sent-first")), submit(_plain("sent-second")), return_exceptions=True
        )

    first, second = asyncio.run(both())

    assert isinstance(second, OSError)
    assert not first.get("is_error"), first
    assert _saved(destination)["notes"] == "sent-first"


@pytest.mark.parametrize("over, refused", [(0, False), (1, True)])
def test_the_prompt_is_copied_only_from_a_file_up_to_1_mib(tmp_path, repo, over, refused):
    folder = repo / "agents" / "a"
    line = "Be brief.\n"
    (folder / "prompt.txt").write_text(line + "#" * (1024 * 1024 + over - len(line)))

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[{"path": "agents/a/prompt.txt", "start_line": 1, "end_line": 1}],
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert bool(result.get("is_error")) is refused, result
    if refused:
        assert "larger than 1 MiB" in result["content"][0]["text"]


@pytest.mark.parametrize("copies, refused", [(100, False), (200, True)])
def test_a_strings_length_is_charged_though_it_builds_nothing(repo, copies, refused):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    # A unset, so `:+` builds nothing; the 60,000 characters are still read for every alias.
    _deploy(repo / "agents" / "a", "${A:+" + "x" * 60_000 + "}", copies)
    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
            _select_compose(repo, {})
    else:
        _select_compose(repo, {})


def test_a_prompt_file_without_end_is_read_only_to_its_limit(tmp_path, repo, monkeypatch):
    import os

    from fi.alk.harness import model_citation

    (repo / "agents" / "a" / "prompt.txt").write_text("")
    # The prompt is read through model_citation.read_source, by descriptor.
    endless: set[int] = set()
    real_open, real_read, real_close = os.open, os.read, os.close

    def open_(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        if Path(path).name == "prompt.txt":
            endless.add(descriptor)
        return descriptor

    given: list[int] = []

    def read(descriptor, size):
        # Like a link to /proc/self/pagemap: its size says 0 and it reads without end.
        if descriptor not in endless:
            return real_read(descriptor, size)
        given.append(size)
        assert sum(given) <= 8 * 1024 * 1024, "read to the end"
        return b"#" * size

    def close(descriptor):
        endless.discard(descriptor)
        real_close(descriptor)

    monkeypatch.setattr(model_citation.os, "open", open_)
    monkeypatch.setattr(model_citation.os, "read", read)
    monkeypatch.setattr(model_citation.os, "close", close)

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[{"path": "agents/a/prompt.txt", "start_line": 1, "end_line": 1}],
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert "larger than 1 MiB" in result["content"][0]["text"], result


@pytest.mark.parametrize(
    "helper, image_only, refused",
    [("../b", False, True), (".", False, False), ("../b", True, False)],
    ids=["builds-a-sibling", "builds-the-folder", "pulled-as-an-image"],
)
def test_every_service_the_stack_runs_is_checked_for_a_sibling(repo, helper, image_only, refused):
    from fi.alk.harness.runtime_selection import COMPOSE_SERVICE_OUTSIDE_FOLDER, RuntimeSelectionError, select_runtime

    folder = repo / "agents" / "a"
    for name in ("a", "b"):
        (repo / "agents" / name / "Dockerfile").write_text("FROM python\n")
    (folder / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n    depends_on: [helper]\n"
        f"  helper:\n    build: {helper}\n    image: helper:1\n"
    )
    runtime = {
        "language": "python",
        "execution": "compose",
        "compose_file": "agents/a/compose.yaml",
        "service": "agent",
        "source_subfolder": "agents/a",
        "workdir": "agents/a",
        "compose_image_services": ["helper"] if image_only else [],
    }
    if refused:
        with pytest.raises(RuntimeSelectionError, match=f"^{COMPOSE_SERVICE_OUTSIDE_FOLDER}: helper$"):
            select_runtime(repo, runtime, validate_environment_dependencies=False)
    else:
        select_runtime(repo, runtime, validate_environment_dependencies=False)


def _helpers(count: int, build: str) -> str:
    names = [f"h{n}" for n in range(count)]
    return (
        f"x-b: &b {build}\nservices:\n  agent:\n    build: .\n"
        f"    depends_on: [{', '.join(names)}]\n"
        + "".join(f"  {name}:\n    build: *b\n" for name in names)
    )


def test_services_sharing_a_build_are_checked_once(repo, monkeypatch):
    from fi.alk.harness import runtime_selection

    # An alias gives every helper the same build at no cost in the file.
    (repo / "agents" / "a" / "Dockerfile").write_text("FROM python\n")
    (repo / "agents" / "a" / "compose.yaml").write_text(
        _helpers(20, "{context: ., dockerfile: Dockerfile}")
    )
    resolved: list[str] = []
    real = runtime_selection._resolved
    monkeypatch.setattr(
        runtime_selection,
        "_resolved",
        lambda base, value: resolved.append(value) or real(base, value),
    )

    _select_compose(repo, {})

    assert resolved.count("Dockerfile") == 1


def test_a_build_path_past_the_systems_limit_is_refused(repo):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    (repo / "agents" / "a" / "compose.yaml").write_text(
        "services:\n  agent:\n    build: ." + "/x" * 2048 + "\n"
    )

    with pytest.raises(RuntimeSelectionError, match="^compose_source_path_invalid$"):
        _select_compose(repo, {})


def test_each_part_of_a_build_path_is_charged(repo):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    # 60 builds of 2,000 parts each: each resolve looks up every part, 120,000 lookups.
    names = [f"h{n}" for n in range(60)]
    (repo / "agents" / "a" / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n"
        f"    depends_on: [{', '.join(names)}]\n"
        + "".join(f"  {name}:\n    build: ./{name}" + "/x" * 2000 + "\n" for name in names)
    )

    with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
        _select_compose(repo, {})


@pytest.mark.parametrize("key", ["network_mode", "ipc", "pid"])
def test_a_mode_that_is_not_a_string_is_refused(repo, key):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    # Ten levels of such a list expand to gigabytes when written out.
    (repo / "agents" / "a" / "compose.yaml").write_text(
        f"x-l: &l [a, b]\nservices:\n  agent:\n    build: .\n    {key}: *l\n"
    )

    with pytest.raises(RuntimeSelectionError, match=f"^compose_invalid: agent {key} must be a string$"):
        _select_compose(repo, {})


@pytest.mark.parametrize("environment", ["{A: [x, y]}", "[{A: x}]"])
def test_an_environment_value_that_is_not_plain_is_refused(repo, environment):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError, select_runtime

    (repo / "agents" / "a" / "compose.yaml").write_text(
        f"services:\n  agent:\n    build: .\n    environment: {environment}\n"
    )

    with pytest.raises(RuntimeSelectionError, match="^compose_invalid: agent environment values must be plain$"):
        select_runtime(
            repo,
            {
                "language": "python",
                "execution": "compose",
                "compose_file": "agents/a/compose.yaml",
                "service": "agent",
                "source_subfolder": "agents/a",
                "workdir": "agents/a",
            },
            validate_environment_dependencies=True,
        )


@pytest.mark.parametrize("profiles, refused", [("", True), ("    profiles: [debug]\n", False)])
def test_with_no_control_service_a_service_behind_a_profile_is_not_checked(repo, profiles, refused):
    from fi.alk.harness.runtime_selection import COMPOSE_SERVICE_OUTSIDE_FOLDER, RuntimeSelectionError, select_runtime

    (repo / "agents" / "b" / "Dockerfile").write_text("FROM python\n")
    (repo / "agents" / "a" / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n  helper:\n    build: ../b\n" + profiles
    )
    # Found by looking in the folder, with no service named: the whole file runs.
    runtime = {
        "language": "python",
        "execution": "auto",
        "source_subfolder": "agents/a",
        "workdir": "agents/a",
    }
    if refused:
        with pytest.raises(RuntimeSelectionError, match=f"^{COMPOSE_SERVICE_OUTSIDE_FOLDER}: helper$"):
            select_runtime(repo, runtime, validate_environment_dependencies=False)
    else:
        select_runtime(repo, runtime, validate_environment_dependencies=False)


@pytest.mark.parametrize("entries, refused", [(1, False), (2, True)])
def test_the_prompt_copies_at_most_1_mib_in_all(tmp_path, repo, entries, refused):
    # Named twice, 600 KB of lines copy twice: a model naming one file a hundred times wrote
    # 100 MB into contract.json.
    lines = 6000
    (repo / "agents" / "a" / "prompt.txt").write_text(("#" * 99 + "\n") * lines)

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[
                {"path": "agents/a/prompt.txt", "start_line": 1, "end_line": lines}
            ]
            * entries,
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert bool(result.get("is_error")) is refused, result
    if refused:
        assert "more than 1 MiB" in result["content"][0]["text"]


def test_a_write_that_fails_partway_leaves_the_saved_contract(tmp_path, repo, monkeypatch):
    from fi.alk.harness import tools
    from fi.alk.harness.contract import AgentContract

    destination = tmp_path / "out"
    accept_contract(payload(runtime={"language": "python"}), destination, source_root=repo, subfolder="agents/a")
    saved = (destination / "contract.json").read_text()
    contract = AgentContract.model_validate_json(saved)
    write_text = Path.write_text

    def fails_partway(path, text, *args, **kwargs):
        write_text(path, text[: len(text) // 2], *args, **kwargs)
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", fails_partway)

    with pytest.raises(OSError):
        tools._save_contract(contract.model_copy(update={"notes": "later"}), destination)

    assert (destination / "contract.json").read_text() == saved
    assert sorted(path.name for path in destination.iterdir()) == ["contract.json"]


@pytest.mark.parametrize("files, refused", [(4, False), (5, True)])
def test_the_prompt_reads_at_most_4_mib_of_files_in_all(tmp_path, repo, files, refused):
    # Line 1 of each, but each file is read whole to find its lines.
    for n in range(files):
        (repo / "agents" / "a" / f"p{n}.txt").write_text("Be brief.\n" + "#" * 1_000_000)

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[
                {"path": f"agents/a/p{n}.txt", "start_line": 1, "end_line": 1}
                for n in range(files)
            ],
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert bool(result.get("is_error")) is refused, result
    if refused:
        assert "more than 4 MiB" in result["content"][0]["text"]


def test_a_prompt_file_named_again_is_not_read_again(tmp_path, repo):
    # Read again for each entry, these five would come to more than 4 MiB.
    (repo / "agents" / "a" / "p.txt").write_text("Be brief.\n" + "#" * 1_000_000)

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[{"path": "agents/a/p.txt", "start_line": 1, "end_line": 1}] * 5,
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result


def test_a_prompt_file_past_the_limit_is_read_once(tmp_path, repo, monkeypatch):
    large = repo / "agents" / "a" / "p.txt"
    large.write_text("Be brief.\n" + "#" * (1024 * 1024))
    import os

    from fi.alk.harness import model_citation

    opened: list[Path] = []
    real = os.open
    # The prompt is opened through model_citation.read_source, by descriptor.
    monkeypatch.setattr(
        model_citation.os,
        "open",
        lambda path, *args, **kwargs: opened.append(Path(path)) or real(path, *args, **kwargs),
    )

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[{"path": "agents/a/p.txt", "start_line": 1, "end_line": 1}] * 5,
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert result.get("is_error"), result
    assert result["content"][0]["text"].count("larger than 1 MiB") == 5
    assert opened.count(large.resolve()) == 1


def _charged(path: Path) -> int:
    from fi.alk.harness import runtime_selection

    budget = [10**9]
    token = runtime_selection._SELECTION_BUDGET.set(budget)
    try:
        resolved = runtime_selection._charged_resolve(path)
    finally:
        runtime_selection._SELECTION_BUDGET.reset(token)
    assert resolved == path.resolve()
    return 10**9 - budget[0]


def test_each_lookup_is_charged_more_the_deeper_it_is(tmp_path):
    real = tmp_path.resolve()
    shallow, deep = real / "x", real.joinpath(*["x"] * 600)

    # A lookup for each part, and the stat that names a link loop; past 256 parts, two each.
    def cost(path: Path) -> int:
        prefixes = ["/".join(path.parts[: n + 1])[1:] for n in range(1, len(path.parts))]
        return sum(1 + prefix.count("/") // 256 for prefix in prefixes) + 1 + str(path).count("/") // 256

    assert _charged(shallow) == cost(shallow)
    assert _charged(deep) == cost(deep)
    assert _charged(deep) > len(deep.parts) + 300


def test_a_link_is_charged_for_the_parts_it_leads_to(tmp_path):
    real = tmp_path.resolve()
    deep = real.joinpath(*["d"] * 300)
    deep.mkdir(parents=True)
    (real / "L").symlink_to(deep)
    # Down and back up again: as short resolved as written, but each part of the way is looked
    # up. A link's target is at most 1,024 bytes on macOS.
    (real / "C").symlink_to("d/" * 150 + "../" * 150)

    assert _charged(real / "L" / "s") > 300
    assert _charged(real / "C" / "s") > 150
    assert _charged(real / "x" / "s") < len(real.parts) + 4


def test_a_link_loop_is_refused_as_resolve_refuses_it(tmp_path):
    from fi.alk.harness import runtime_selection

    (tmp_path / "one").symlink_to("two")
    (tmp_path / "two").symlink_to("one")

    if sys.version_info < (3, 13):
        # 3.13's non-strict resolve no longer raises on a loop; the charged one still does.
        with pytest.raises(RuntimeError, match="Symlink loop"):
            (tmp_path / "one" / "x").resolve()
    with pytest.raises(RuntimeError, match="Symlink loop"):
        runtime_selection._charged_resolve(tmp_path / "one" / "x")


@pytest.mark.parametrize("linked, refused", [(False, False), (True, True)])
def test_helpers_building_through_a_link_to_a_deep_folder_are_charged(repo, linked, refused):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    folder = repo / "agents" / "a"
    deep = folder.joinpath("d", *["x"] * 400)
    deep.mkdir(parents=True)
    if linked:
        (folder / "L").symlink_to(deep)
    else:
        (folder / "L").mkdir()
    names = [f"h{n}" for n in range(300)]
    (folder / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n"
        f"    depends_on: [{', '.join(names)}]\n"
        + "".join(f"  {name}:\n    build: L/{name}\n" for name in names)
    )

    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
            _select_compose(repo, {})
    else:
        _select_compose(repo, {})


def test_a_shared_context_with_a_siblings_dockerfile_is_checked_apart(repo):
    from fi.alk.harness.runtime_selection import COMPOSE_SERVICE_OUTSIDE_FOLDER, RuntimeSelectionError

    (repo / "agents" / "a" / "Dockerfile").write_text("FROM python\n")
    (repo / "agents" / "b" / "Dockerfile").write_text("FROM python\n")
    # `inner` is checked first; the same context with another Dockerfile is a new check.
    (repo / "agents" / "a" / "compose.yaml").write_text(
        "services:\n"
        "  agent:\n    build: {context: ., dockerfile: ../b/Dockerfile}\n    depends_on: [inner]\n"
        "  inner:\n    build: {context: ., dockerfile: Dockerfile}\n"
    )

    with pytest.raises(RuntimeSelectionError, match=f"^{COMPOSE_SERVICE_OUTSIDE_FOLDER}: agent$"):
        _select_compose(repo, {})


def test_with_a_control_service_a_helper_behind_a_profile_is_checked(repo):
    from fi.alk.harness.runtime_selection import COMPOSE_SERVICE_OUTSIDE_FOLDER, RuntimeSelectionError

    (repo / "agents" / "b" / "Dockerfile").write_text("FROM python\n")
    # The control service depends on it, so it runs whatever its profile.
    (repo / "agents" / "a" / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n    depends_on: [helper]\n"
        "  helper:\n    build: ../b\n    profiles: [debug]\n"
    )

    with pytest.raises(RuntimeSelectionError, match=f"^{COMPOSE_SERVICE_OUTSIDE_FOLDER}: helper$"):
        _select_compose(repo, {})


@pytest.mark.parametrize("asked, refused", [("debug", True), ("*", True), ("other,debug", True), ("other", False)])
def test_with_no_control_service_a_profile_asked_for_is_checked(repo, asked, refused):
    from fi.alk.harness.runtime_selection import COMPOSE_SERVICE_OUTSIDE_FOLDER, RuntimeSelectionError, select_runtime

    (repo / "agents" / "b" / "Dockerfile").write_text("FROM python\n")
    (repo / "agents" / "a" / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n  helper:\n    build: ../b\n    profiles: [debug]\n"
    )
    runtime = {
        "language": "python",
        "execution": "auto",
        "source_subfolder": "agents/a",
        "workdir": "agents/a",
    }
    environment = {"COMPOSE_PROFILES": asked}
    if refused:
        with pytest.raises(RuntimeSelectionError, match=f"^{COMPOSE_SERVICE_OUTSIDE_FOLDER}: helper$"):
            select_runtime(repo, runtime, public_environment=environment, validate_environment_dependencies=False)
    else:
        select_runtime(repo, runtime, public_environment=environment, validate_environment_dependencies=False)


def test_an_include_is_resolved_with_its_lookups_charged(repo, monkeypatch):
    from fi.alk.harness import runtime_selection

    (repo / "agents" / "a" / "more.yaml").write_text("services:\n  helper:\n    image: redis\n")
    (repo / "agents" / "a" / "compose.yaml").write_text(
        "include: [more.yaml]\nservices:\n  agent:\n    build: .\n    depends_on: [helper]\n"
    )
    resolved: list[str] = []
    real = runtime_selection._charged_resolve
    monkeypatch.setattr(
        runtime_selection, "_charged_resolve", lambda path: resolved.append(path.name) or real(path)
    )

    _select_compose(repo, {})

    assert {"compose.yaml", "more.yaml"} <= set(resolved)


def test_the_parts_a_link_steps_over_are_charged(tmp_path):
    real = tmp_path.resolve()
    # Empty, `.` and `..` parts need no lookup, but each is walked, on every resolve.
    (real / "E").symlink_to("." + "/" * 1000)
    (real / "D").symlink_to("./" * 500)
    (real / "U").symlink_to("x/../" * 200)

    assert _charged(real / "E" / "s") > 1000
    assert _charged(real / "D" / "s") > 500
    assert _charged(real / "U" / "s") > 400


@pytest.mark.parametrize("padded, refused", [(False, False), (True, True)])
def test_helpers_building_through_padded_links_are_charged(repo, padded, refused):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    folder = repo / "agents" / "a"
    # A chain of links, each to the next through a thousand empty parts: short as written and
    # resolved, inside the folder.
    pad = "/" * 1000 if padded else "/"
    for n in range(1, 5):
        (folder / f"L{n}").symlink_to(f".{pad}L{n + 1}")
    (folder / "L5").symlink_to(f".{pad}.")
    names = [f"h{n}" for n in range(30)]
    (folder / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n"
        f"    depends_on: [{', '.join(names)}]\n"
        + "".join(f"  {name}:\n    build: L1/{name}\n" for name in names)
    )

    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_structural_interpolation_limit$"):
            _select_compose(repo, {})
    else:
        _select_compose(repo, {})


@pytest.mark.parametrize("links, refused", [(3, False), (20, True)])
def test_links_whose_leftovers_unwind_past_the_limit_are_refused(repo, links, refused):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError

    folder = repo / "agents" / "a"
    # Each link leaves 1,000 characters behind as it unwinds, so the path grows a level at a time.
    for n in range(1, links + 1):
        (folder / f"L{n}").symlink_to(f"L{n + 1}/" + "A" * 1000)
    (folder / f"L{links + 1}").symlink_to(".")
    (folder / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n    depends_on: [h0]\n  h0:\n    build: L1/h0\n"
    )

    if refused:
        with pytest.raises(RuntimeSelectionError, match="^compose_source_path_invalid$"):
            _select_compose(repo, {})
    else:
        _select_compose(repo, {})


def _link_fan(root: Path, heads: int = 4, chain: int = 3, pad: int = 50) -> str:
    """Hawk's shape, small: each head is a chain of links whose targets are "." and many slashes
    and the next link, the last one back to the root. A path through them names the root, and
    resolving it costs a lookup for each part of every target. Under the kernel's link limit, so
    the system resolves it too. Returns the heads, as a path."""
    for head in range(heads):
        for link in range(chain + 1):
            name = f"H{head}" if link == 0 else f"H{head}_{link}"
            after = f"H{head}_{link + 1}" if link < chain else "."
            (root / name).symlink_to("." + "/" * pad + after)
    return "/".join(f"H{head}" for head in range(heads))


def _lookups(monkeypatch, refused: bool) -> None:
    from fi.alk.harness import runtime_selection

    # The fan above costs about 900 lookups.
    monkeypatch.setattr(runtime_selection, "_SAVE_PATH_LOOKUPS", 300 if refused else 20_000)


@pytest.mark.parametrize("subfolder", ["agents/a", None])
@pytest.mark.parametrize("refused", [False, True])
def test_a_prompt_path_through_links_is_charged_to_the_saves_budget(
    tmp_path, repo, monkeypatch, refused, subfolder
):
    _lookups(monkeypatch, refused)
    (repo / "agents" / "a" / "prompt.txt").write_text("Be polite.\n")
    fan = _link_fan(repo)

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[
                {"path": f"{fan}/agents/a/prompt.txt", "start_line": 1, "end_line": 1}
            ],
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder=subfolder,
    )

    assert bool(result.get("is_error")) is refused, result
    if refused:
        assert "path_lookup_limit:" in result["content"][0]["text"]
    else:
        assert _saved(tmp_path / "out")["system_prompt_excerpt"] == "Be polite."


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("where", ["compose_file", "command", "workdir"])
def test_a_runtime_path_through_links_is_charged_to_the_saves_budget(
    tmp_path, repo, monkeypatch, where, refused
):
    _lookups(monkeypatch, refused)
    (repo / "agents" / "a" / "compose.yaml").write_text("services:\n  agent:\n    build: .\n")
    fan = _link_fan(repo)
    runtime = {
        "compose_file": {"language": "python", "compose_file": f"{fan}/agents/a/compose.yaml"},
        # From the folder, out through the links and back into it: past the budget the check
        # can't say where it leads, so it mustn't pass.
        "command": {"language": "python", "command": ["python", f"../../{fan}/agents/a/agent.py"]},
        "workdir": {"language": "python", "workdir": f"{fan}/agents/a"},
    }[where]

    result = accept_contract(
        payload(runtime=runtime), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert bool(result.get("is_error")) is refused, result
    if refused:
        assert "path_lookup_limit:" in result["content"][0]["text"]


@pytest.mark.parametrize("subfolder", ["agents/a", None])
@pytest.mark.parametrize("refused", [False, True])
def test_a_tool_module_through_links_is_charged_to_the_saves_budget(
    tmp_path, repo, monkeypatch, refused, subfolder
):
    _lookups(monkeypatch, refused)
    (repo / "agents" / "a" / "tools.py").write_text("def add(item_id):\n    return item_id\n")
    fan = _link_fan(repo)

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            tool_entrypoints=[
                {
                    "tool": "add",
                    "mode": "import",
                    "module": fan.replace("/", ".") + ".agents.a.tools",
                    "callable": "add",
                }
            ],
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder=subfolder,
    )

    assert bool(result.get("is_error")) is refused, result
    if refused:
        assert "path_lookup_limit:" in result["content"][0]["text"]


def test_a_prompt_path_named_again_is_resolved_once(tmp_path, repo, monkeypatch):
    from fi.alk.harness import model_citation

    (repo / "agents" / "a" / "prompt.txt").write_text("Be polite.\nBe brief.\n")
    resolved: list[Path] = []
    real = model_citation.charged_path
    monkeypatch.setattr(
        model_citation, "charged_path", lambda path: resolved.append(path) or real(path)
    )

    result = accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[
                {"path": "agents/a/prompt.txt", "start_line": line, "end_line": line}
                for line in (1, 2, 1, 2)
            ],
        ),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert len(resolved) == 1


@pytest.mark.parametrize(
    "named, refused",
    [
        ({"system_prompt_from": [{"path": "x/" * 2500 + "p.txt", "start_line": 1, "end_line": 1}]}, "is not a file in the source"),
        ({"system_prompt_from": [{"path": "agents/a/p\x00.txt", "start_line": 1, "end_line": 1}]}, "is not a file in the source"),
        # Not found, so the tool's evidence is unproven, not refused.
        ({"tool_entrypoints": [{"tool": "add", "mode": "import", "module": "x." * 2500 + "t", "callable": "add"}]}, None),
        # A module that isn't a dotted name is refused for its form.
        ({"tool_entrypoints": [{"tool": "add", "mode": "import", "module": "x\x00.t", "callable": "add"}]}, "module-not-dotted-identifier"),
        ({"runtime": {"language": "python", "compose_file": "x/" * 2500 + "compose.yaml"}}, "runtime_compose_file_outside_subfolder"),
        # A program no system can open can't leave the folder; bundling refuses it.
        ({"runtime": {"language": "python", "command": ["python", "x/" * 2500 + "a.py"]}}, None),
        ({"runtime": {"language": "python", "command": ["python", "a\x00.py"]}}, None),
    ],
    ids=["prompt-long", "prompt-nul", "module-long", "module-nul", "compose-long", "command-long", "command-nul"],
)
def test_a_path_no_system_can_open_is_answered_not_raised(tmp_path, repo, named, refused):
    # A path past the system's limit, or holding a NUL, raised out of the save before.
    result = accept_contract(
        payload(**{"runtime": {"language": "python"}, **named}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert bool(result.get("is_error")) is (refused is not None), result
    if refused:
        assert refused in result["content"][0]["text"]


@pytest.mark.parametrize(
    "helper, refused",
    [
        ('    volumes: ["../b:/app"]\n', True),
        ("    volumes:\n      - type: bind\n        source: ../b\n        target: /app\n", True),
        ('    env_file: ["../b/.env"]\n', True),
        ("    env_file:\n      - path: ../b/.env\n", True),
        ('    volumes: ["./data:/data"]\n', False),
        ('    volumes: ["../..:/repo"]\n', False),
        ('    volumes: ["/var/run/docker.sock:/var/run/docker.sock"]\n', False),
        ('    volumes: ["cache:/cache", "~/.aws:/root/.aws"]\n', False),
        ('    env_file: [".env"]\n', False),
        ("    env_file: ../b/.env\n", True),
        ('    volumes: ["../b/agent.py:/app/main.py:ro"]\n', True),
        ('    volumes: ["${SRC:-../b}:/app"]\n', True),
        ("    env_file: ../../.env\n", False),
        ('    env_file: ["../shared.env"]\n', False),
        ('    volumes: ["../../config.yaml:/app/config.yaml:ro"]\n', False),
        ("    env_file:\n      - path: .env.local\n        required: false\n", False),
        ("    env_file: ${ENV_FILE}\n", False),
    ],
    ids=["bind-sibling", "long-bind-sibling", "env-file-sibling", "env-path-sibling", "bind-own",
         "bind-root", "bind-host", "named-and-home", "env-own", "env-string-sibling",
         "file-bind-sibling", "interpolated-bind-sibling", "env-root-file", "env-above-file",
         "file-bind-root", "env-optional-missing", "env-unset-variable"],
)
def test_a_service_that_binds_or_reads_a_siblings_files_is_refused(repo, helper, refused):
    from fi.alk.harness.runtime_selection import COMPOSE_SERVICE_OUTSIDE_FOLDER, RuntimeSelectionError, select_runtime

    (repo / "agents" / "b" / ".env").write_text("SIBLING_KEY=x\n")
    # A root .env or config file, and one beside the agents, are the agent's to read, as a
    # Dockerfile's folder is what a build check counts.
    (repo / ".env").write_text("ROOT_KEY=x\n")
    (repo / "config.yaml").write_text("a: 1\n")
    (repo / "agents" / "shared.env").write_text("SHARED=x\n")
    (repo / "agents" / "a" / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n"
        "  helper:\n    image: python:3.12\n    command: [python, /app/main.py]\n" + helper
    )
    runtime = {
        "language": "python",
        "execution": "auto",
        "source_subfolder": "agents/a",
        "workdir": "agents/a",
    }

    if refused:
        with pytest.raises(RuntimeSelectionError, match=f"^{COMPOSE_SERVICE_OUTSIDE_FOLDER}: helper$"):
            select_runtime(repo, runtime, validate_environment_dependencies=False)
    else:
        select_runtime(repo, runtime, validate_environment_dependencies=False)


@pytest.mark.parametrize("imports, expected", [("from common import tracing\n", "traceai"), ("x = 1\n", "none")])
def test_the_folders_instrumentation_counts_the_shared_code_it_imports(tmp_path, repo, imports, expected):
    # agents/b's own traced.py says nothing about agents/a.
    (repo / "agents" / "a" / "agent.py").write_text(imports)
    (repo / "common").mkdir()
    (repo / "common" / "__init__.py").write_text("")
    (repo / "common" / "tracing.py").write_text("import traceai_openai\n")

    result = accept_contract(
        payload(runtime={"language": "python"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert _saved(tmp_path / "out")["instrumentation"] == expected


@pytest.mark.parametrize("package", ["testing_utils", "tests_shared", "e2e"])
def test_the_folders_instrumentation_counts_a_test_named_package_it_imports(tmp_path, repo, package):
    # The walk follows it and the credential scan reads it, so instrumentation does too: the root
    # build says traceai.
    (repo / "agents" / "a" / "agent.py").write_text(f"from {package} import tracing\n")
    (repo / package).mkdir()
    (repo / package / "__init__.py").write_text("")
    (repo / package / "tracing.py").write_text("import traceai_openai\n")

    result = accept_contract(
        payload(runtime={"language": "python"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert _saved(tmp_path / "out")["instrumentation"] == "traceai"


def test_the_folders_instrumentation_counts_another_workspace_members_code(tmp_path, repo):
    (repo / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers=["agents/*", "libs/*"]\n[tool.uv.sources]\ncommon={workspace=true}\n'
    )
    (repo / "agents" / "a" / "pyproject.toml").write_text(
        "[project]\nname='agent-a'\nversion='1'\ndependencies=['common']\n"
    )
    (repo / "agents" / "a" / "agent.py").write_text("from common import tracing\n")
    shared = repo / "libs" / "common" / "src" / "common"
    shared.mkdir(parents=True)
    (repo / "libs" / "common" / "pyproject.toml").write_text("[project]\nname='common'\nversion='1'\n")
    (shared / "__init__.py").write_text("")
    (shared / "tracing.py").write_text("import traceai_openai\n")

    result = accept_contract(
        payload(runtime={"language": "python"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert not result.get("is_error"), result
    assert _saved(tmp_path / "out")["instrumentation"] == "traceai"


def test_the_save_follows_a_committed_folder_link_to_the_shared_code(tmp_path, repo):
    # common -> libs/common: bundling follows it, so the save does too, and instrumentation and the
    # browser check read what's behind it.
    (repo / "agents" / "a" / "agent.py").write_text("from common import tracing, browse\n")
    shared = repo / "libs" / "common"
    shared.mkdir(parents=True)
    (shared / "__init__.py").write_text("")
    (shared / "tracing.py").write_text("import traceai_openai\n")
    (shared / "browse.py").write_text("import playwright\n")
    (repo / "common").symlink_to("libs/common")

    from fi.alk.harness.agent_type_check import browser_tools_in_agent

    assert browser_tools_in_agent(repo, "agents/a") == ["playwright"]
    result = accept_contract(
        payload(runtime={"language": "python"}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )
    assert not result.get("is_error"), result
    assert _saved(tmp_path / "out")["instrumentation"] == "traceai"


def test_the_save_walks_the_agents_imports_once(tmp_path, repo, monkeypatch):
    from fi.alk.harness import agent_type_check

    (repo / "agents" / "a" / "agent.py").write_text("from common import tracing\n")
    (repo / "common").mkdir()
    (repo / "common" / "__init__.py").write_text("")
    (repo / "common" / "tracing.py").write_text("import traceai_openai\n")
    walks: list[str] = []
    real = agent_type_check.imported_by_agent
    monkeypatch.setattr(
        agent_type_check,
        "imported_by_agent",
        lambda root, subfolder, **limits: walks.append(subfolder) or real(root, subfolder, **limits),
    )
    destination = tmp_path / "out"
    server = contract_tools(
        destination, source_root=repo, scan_root=repo, subfolder="agents/a", save_checks="thread"
    )

    _submit(server, payload(runtime={"language": "python"}), destination)

    # The browser scan's walk also tells the instrumentation check what the folder reaches.
    assert walks == ["agents/a"]
    assert _saved(destination)["instrumentation"] == "traceai"


def test_a_root_compose_file_may_read_the_roots_env_file_and_name_a_volume(repo):
    from fi.alk.harness.runtime_selection import select_runtime

    (repo / ".env").write_text("ROOT_KEY=x\n")
    (repo / "compose.yaml").write_text(
        "services:\n  agent:\n    build: ./agents/a\n    env_file: .env\n"
        "    volumes: [\"data:/data\", \"./config.yaml:/app/config.yaml:ro\"]\n"
    )
    (repo / "config.yaml").write_text("a: 1\n")
    # A bare name is a named volume, not the root folder of that name.
    (repo / "data").mkdir()

    select_runtime(
        repo,
        {
            "language": "python",
            "execution": "auto",
            "source_subfolder": "agents/a",
            "workdir": "agents/a",
            "compose_file": "compose.yaml",
        },
        validate_environment_dependencies=False,
    )


@pytest.mark.parametrize(
    "files, runtime",
    [
        ({"agents/a/compose.yaml": "services:\n  agent:\n    build: .\ninclude: [more.yaml]\n",
          "agents/a/more.yaml": "services:\n  extra:\n    image: redis\n1: x\n"}, {}),
        ({"agents/a/compose.yaml": "services:\n  agent:\n    build: .\ninclude: [sub/more.yaml]\n",
          "agents/a/sub/more.yaml": "services:\n  extra:\n    build: 5\n"}, {}),
        ({"agents/a/compose.yaml": "services:\n  agent:\n    build: .\ninclude: [sub/more.yaml]\n",
          "agents/a/sub/more.yaml": "services:\n  extra:\n    image: redis\n    volumes: ./data:/data\n"}, {}),
        ({"agents/a/compose.yaml": "services:\n  agent:\n    build: .\ninclude: [sub/more.yaml]\n",
          "agents/a/sub/more.yaml": "services:\n  extra:\n    image: redis\n    volumes:\n      - type: bind\n        target: /x\n"}, {}),
        ({"agents/a/compose.yaml": "services:\n  agent:\n    build: .\ninclude: [sub/more.yaml]\n",
          "agents/a/sub/more.yaml": "services:\n  extra:\n    image: redis\n    env_file: 5\n"}, {}),
    ],
    ids=["int-key", "build-int", "volumes-string", "bind-without-source", "env-file-int"],
)
def test_a_compose_file_docker_refuses_is_left_to_bundling_not_raised(tmp_path, repo, files, runtime):
    # The sibling check catches only what the customer's files can cause; reading a malformed
    # file must raise the selection's own error, not a Python one out of the save.
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)

    result = accept_contract(
        payload(runtime={"language": "python", "compose_file": "agents/a/compose.yaml", **runtime}),
        tmp_path / "out",
        source_root=repo,
        subfolder="agents/a",
    )

    assert "content" in result


def test_a_test_helper_above_the_folder_says_nothing_of_its_instrumentation(tmp_path, repo):
    # As the browser scan counts it: a root conftest.py is the tests', not the agent's.
    (repo / "conftest.py").write_text(
        "from opentelemetry.sdk.trace import TracerProvider\n"
        "from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter\n"
    )

    result = accept_contract(
        payload(runtime={"language": "python"}), tmp_path / "out", source_root=repo, subfolder="agents/a"
    )

    assert not result.get("is_error"), result
    assert _saved(tmp_path / "out")["instrumentation"] == "none"


def test_a_path_past_twice_the_system_limit_is_refused_before_any_lookup(monkeypatch):
    from fi.alk.harness import runtime_selection

    looked: list[Path] = []
    monkeypatch.setattr(runtime_selection, "_charged_resolve", lambda path: looked.append(path) or path)

    with pytest.raises(ValueError):
        runtime_selection.charged_path(Path("/" + "../" * 3000 + "x"))
    assert looked == []


# The save's checks in the save checker's child. Each row runs its calls on one event loop, which
# the child serves, and counts the saves sent to it.

_STAND_IN = "_save_stand_ins"
_PAST_THE_DEADLINE = 3.0


def _child_server(tmp_path, repo):
    destination = tmp_path / "out"
    server = contract_tools(
        destination,
        source_root=repo,
        scan_root=repo,
        subfolder="agents/a",
        save_checks="child",
        save_stand_in=_STAND_IN,
    )
    handler = server.tools[0].handler
    return destination, handler, _checker(handler)


def _checker(handler):
    import inspect

    return inspect.getclosurevars(handler).nonlocals["checker"]


def _session(repo: Path, **said) -> None:
    (repo / "save-stand-in.json").write_text(json.dumps(said))


def _text(answer) -> str:
    return answer["content"][0]["text"]


async def _until(path: Path, seconds: float = 10.0) -> None:
    import time

    until = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < until, f"{path.name} never appeared"
        await asyncio.sleep(0.005)


@pytest.mark.parametrize("together", [True, False], ids=["one-message", "one-after-another"])
def test_a_call_cut_after_a_refused_one_saves_nothing(tmp_path, repo, together):
    destination, submit, checker = _child_server(tmp_path, repo)

    async def calls():
        if together:
            # The refused call holds the child at tool evidence until the cut call is sent, so
            # the order the two reach the save lock is fixed, not left to the loop's scheduling.
            refused = asyncio.ensure_future(submit(_plain("tool_evidence:wait model:refuse")))
            await _until(repo / ".tool_evidence-running")
            cut = asyncio.ensure_future(submit(_plain("contract:sleep")))
            await asyncio.sleep(0.05)
            (repo / ".tool_evidence-go").write_text("")
            return await refused, await cut
        return await submit(_plain("model:refuse")), await submit(_plain("contract:sleep"))

    first, second = asyncio.run(calls())

    assert "stand-in: model refused" in _text(first)
    assert "not checked in time" in _text(second)
    assert not (destination / "contract.json").exists()
    assert checker.ran_in_child == 2


def test_a_save_during_the_session_job_is_not_checked_in_time(tmp_path, repo):
    _session(repo, scan={"after": ".go"})
    destination, submit, checker = _child_server(tmp_path, repo)

    async def calls():
        early = await submit(_plain("early"))
        (repo / ".go").write_text("")
        return early, await submit(_plain("later"))

    early, later = asyncio.run(calls())

    assert "the folder's checks are still running" in _text(early)
    assert "second-look" not in _text(early)
    assert not later.get("is_error"), later
    assert _saved(destination)["notes"] == "later"
    assert checker.ran_in_child == 1


def test_what_a_refusal_asked_holds_across_a_call_cut_after_it(tmp_path, repo):
    destination, submit, checker = _child_server(tmp_path, repo)

    async def calls():
        return [
            await submit(_plain(notes))
            for notes in ("model:refuse", "model:refuse contract:sleep", "model:refuse")
        ]

    refused, cut, kept = asyncio.run(calls())

    assert "model: if the model is refused again, it is left out" in _text(refused)
    assert "not checked in time" in _text(cut)
    # Asked once, by the refusal: the citation is left out rather than refused again.
    assert not kept.get("is_error"), kept
    assert "model" not in _saved(destination)
    assert checker.ran_in_child == 3


def test_a_quote_given_in_one_call_checks_the_lines_another_names_in_the_same_message(
    tmp_path, repo
):
    (repo / "agents" / "a" / "prompt.py").write_text('PROMPT = "Answer in one short line."\n')
    destination, submit, checker = _child_server(tmp_path, repo)
    quote = "You are a careful assistant who confirms every order before adding an item to it."
    lines = [{"path": "agents/a/prompt.py", "start_line": 1, "end_line": 1}]

    async def one_message():
        return await asyncio.gather(
            submit({**_plain("quoted"), "system_prompt_excerpt": quote}),
            submit({**_plain("named"), "system_prompt_from": lines}),
        )

    quoted, named = asyncio.run(one_message())

    # The quote's call is asked for lines, and the lines' call is checked against that quote.
    assert "system_prompt_from names no lines" in _text(quoted)
    assert "don't hold the quote you gave before" in _text(named)
    assert not (destination / "contract.json").exists()
    assert checker.ran_in_child == 1


def test_null_optional_fields_save_in_the_child_and_pass_the_quick_check(tmp_path, repo):
    from fi.alk.harness import tools

    destination, submit, checker = _child_server(tmp_path, repo)
    arguments = {
        **_plain("nulls"),
        "one_liner": None,
        "agent_languages": None,
        "runtime": {
            "language": "python",
            "command": None,
            "workdir": None,
            "required_environment": {"agent": []},
        },
    }

    assert tools._quick_schema(arguments, sorted(arguments)) is None
    answer = asyncio.run(submit(arguments))

    assert not answer.get("is_error"), answer
    assert _saved(destination)["runtime"]["workdir"] == "agents/a"
    assert checker.ran_in_child == 1


class _HeldClock(asyncio.SelectorEventLoop):
    """A loop whose clock the test can hold. The save's deadline runs on the loop's clock, so a
    test fixes how much of it the scan's wait used, however long the child really takes."""

    def __init__(self):
        super().__init__()
        self._held: float | None = None
        self._behind = 0.0

    def time(self) -> float:
        return self._held if self._held is not None else super().time() - self._behind

    def hold_at(self, moment: float) -> None:
        self._held = moment

    def release(self) -> None:
        if self._held is not None:
            self._behind = super().time() - self._held
            self._held = None


def test_the_scan_wait_and_the_checks_share_one_deadline(tmp_path, repo):
    from fi.alk.harness.save_checker import SAVE_DEADLINE

    _session(repo, scan={"after": ".go"})
    destination, submit, checker = _child_server(tmp_path, repo)
    loop = _HeldClock()
    sent = checker._send

    def send(child, message):
        done = sent(child, message)
        if message.get("kind") == "save":
            # The loop's clock runs again only once the save is in the child, so the checks have
            # exactly what the scan's wait left them, whatever the scheduler did meanwhile.
            loop.release()
        return done

    checker._send = send

    async def call():
        await _until(repo / ".scan-waiting")
        # Held from before the call, so its deadline is exactly `started` + SAVE_DEADLINE.
        started = loop.time()
        loop.hold_at(started)
        answering = asyncio.ensure_future(submit(_plain("model:sleep:0.8")))
        while not checker._watchers:  # the call waits on the scan
            assert not answering.done(), answering
            await asyncio.sleep(0)
        # The scan's wait takes 0.9 s of the deadline: under it alone, the 0.8 s model stage would
        # fit; in the 0.6 s the wait leaves, it can't.
        loop.hold_at(started + 0.9)
        (repo / ".go").write_text("")
        answer = await answering
        return answer, loop.time() - started

    try:
        answer, took = loop.run_until_complete(call())
    finally:
        loop.close()

    assert "not checked in time: submit it once, alone" in _text(answer)
    assert not (destination / "contract.json").exists()
    assert took < SAVE_DEADLINE + 0.4
    assert checker.ran_in_child == 1


def test_a_call_on_a_second_loop_runs_in_this_process(tmp_path, repo):
    destination, submit, checker = _child_server(tmp_path, repo)

    first = asyncio.run(submit(_plain("first loop")))
    second = asyncio.run(submit(_plain("second loop")))

    assert not first.get("is_error"), first
    assert not second.get("is_error"), second
    assert _saved(destination)["notes"] == "second loop"
    assert checker.ran_in_child == 1


def test_a_second_loop_call_reads_the_code_the_folder_reaches_itself(tmp_path, repo):
    (repo / "agents" / "a" / "agent.py").write_text("from common import tracing\n")
    (repo / "common").mkdir()
    (repo / "common" / "__init__.py").write_text("")
    (repo / "common" / "tracing.py").write_text("import traceai_openai\n")
    _session(repo, scan="real", instrumentation={"hold": 10})
    destination, submit, checker = _child_server(tmp_path, repo)

    async def first_call():
        await _until(repo / ".scan-done")
        return await submit(_plain("first loop"))

    first = asyncio.run(first_call())
    # The scan is cached from the child, which keeps what it reached: this loop walks it again.
    second = asyncio.run(submit(_plain("second loop")))

    assert "not checked in time: submit it once, alone" in _text(first)
    assert not second.get("is_error"), second
    assert _saved(destination)["instrumentation"] == "traceai"
    assert checker.ran_in_child == 0


def test_an_instrumentation_part_that_raises_twice_is_read_by_the_save_itself(tmp_path, repo):
    from fi.alk.harness.save_checker import SessionChecksFailed

    (repo / "agents" / "a" / "agent.py").write_text("import traceai_openai\n")
    # The child asks the session as soon as it is up, before any call: the first failure is held
    # until the first call waits on the checker, so it is that call's to report. Left to timing,
    # it can land before the call begins, and the call then asks again and finds it cut.
    _session(repo, instrumentation={"first": 2, "how": "raise", "after": ".instrumentation-go"})
    destination, submit, checker = _child_server(tmp_path, repo)

    async def calls():
        first = asyncio.ensure_future(submit(_plain("first")))
        while not checker._watchers:
            assert not first.done(), first
            await asyncio.sleep(0.005)
        (repo / ".instrumentation-go").write_text("")
        with pytest.raises(SessionChecksFailed):
            await first
        return await submit(_plain("second"))

    answer = asyncio.run(calls())

    assert not answer.get("is_error"), answer
    # Never "none": the part gave no answer, so the save reads it under its own deadline.
    assert _saved(destination)["instrumentation"] == "traceai"
    assert checker.ran_in_child == 1


def test_a_child_that_dies_in_the_instrumentation_part_does_not_save_it_as_none(tmp_path, repo):
    (repo / "agents" / "a" / "agent.py").write_text("import traceai_openai\n")
    _session(repo, instrumentation={"first": 1, "how": "exit"})
    destination, submit, checker = _child_server(tmp_path, repo)

    async def calls():
        answers = []
        for _ in range(3):
            answers.append(await submit(_plain("again")))
            if (destination / "contract.json").exists():
                break
        return answers

    answers = asyncio.run(calls())

    assert (destination / "contract.json").exists(), answers
    # The replacement child is asked the session job again and reads what the code imports.
    assert _saved(destination)["instrumentation"] == "traceai"


def test_after_three_deaths_the_stage_ends_and_the_checks_never_run_here(tmp_path, repo):
    _session(repo, instrumentation={"value": "traceai"})
    destination, submit, checker = _child_server(tmp_path, repo)

    async def calls():
        ended = [await submit(_plain("tool_evidence:exit")) for _ in range(2)]
        third = await submit(_plain("tool_evidence:exit"))
        return ended, third, await submit(_plain("after"))

    ended, third, fourth = asyncio.run(calls())

    assert all("not checked in time" in _text(one) for one in ended), ended
    # The third death in a row ends the stage with a failure that names it, as a refusal does.
    for answer in (third, fourth):
        assert "Don't submit again or do more work" in _text(answer)
    failure = json.loads((destination / "failure.json").read_text(encoding="utf-8"))
    assert failure["code"] == "save_checks_child_keeps_ending"
    assert failure["details"] == {"deaths": 3}
    assert not (destination / "contract.json").exists()
    assert checker._thread_reason is None
    assert checker.ran_in_child == 3


def test_a_job_with_no_roots_starts_no_child(tmp_path):
    import multiprocessing

    from fi.alk.harness import save_checker

    before = {child.pid for child in multiprocessing.active_children()}
    server = contract_tools(tmp_path / "out", save_checks="child")
    handler = server.tools[0].handler
    checker = _checker(handler)

    answer = asyncio.run(handler(_plain("no roots")))

    assert not answer.get("is_error"), answer
    assert checker.ran_in_child == 0
    assert checker not in save_checker._OPEN
    assert {child.pid for child in multiprocessing.active_children()} <= before


def test_a_save_sent_before_the_child_is_up_waits_for_it(tmp_path, repo):
    destination, submit, checker = _child_server(tmp_path, repo)

    answer = asyncio.run(submit(_plain("at once")))

    assert not answer.get("is_error"), answer
    assert _saved(destination)["notes"] == "at once"
    assert checker.ran_in_child == 1


def test_a_refusal_during_the_childs_check_wins_though_its_failure_file_is_not_written(
    tmp_path, repo, monkeypatch
):
    from fi.alk.harness import agent_type_check, tools

    destination, submit, checker = _child_server(tmp_path, repo)

    def unwritable(*args):
        raise OSError("disk full")

    # The reading's verdict, as SecondLook asks for it.
    monkeypatch.setattr(
        agent_type_check,
        "decide",
        lambda claimed, *args, **kwargs: "refuse" if claimed == "computer_use" else "keep",
    )
    monkeypatch.setattr(tools, "write_failure_file", unwritable)

    async def both():
        saving = asyncio.ensure_future(submit(_plain("tool_evidence:wait")))
        # The refusal comes once the check is under way in the child.
        await _until(repo / ".tool_evidence-running", 1.5)
        with pytest.raises(OSError):
            await submit({**_plain("refusing"), "modality": "computer_use"})
        (repo / ".tool_evidence-go").write_text("")
        return await saving

    saving = asyncio.run(both())

    assert not (destination / "contract.json").exists()
    assert "Don't submit again" in _text(saving)
    assert checker.ran_in_child == 1


def test_the_childs_trial_passes_on_a_fork_server_the_agent_scan_started(tmp_path, repo):
    import multiprocessing.forkserver
    import time

    from fi.alk.harness.scan_folders import FolderChecker

    # The fork server's preload is fixed by whoever starts it first; here, the agent scan.
    multiprocessing.forkserver._forkserver._stop()
    with FolderChecker() as folders:
        folders.check(repo, "agents/a", deadline=time.monotonic() + 30)
        destination, submit, checker = _child_server(tmp_path, repo)
        answer = asyncio.run(submit(_plain("after the agent scan")))

    assert not answer.get("is_error"), answer
    assert checker.ran_in_child == 1




# TH-9042: the prompt copy never opens a file on the secret list, and never says whether one exists.

_KEPT_OUT = "is kept out of this session because it holds credentials"


def _copy(tmp_path: Path, root: Path, path: str, start: int = 1, end: int = 1) -> dict:
    return accept_contract(
        payload(
            runtime={"language": "python"},
            system_prompt_from=[{"path": path, "start_line": start, "end_line": end}],
        ),
        tmp_path / "out",
        source_root=root,
    )


@pytest.mark.parametrize(
    "name", [".pgpass", ".env", "prod.env", "config/secrets.yaml", "secrets.properties"]
)
def test_a_prompt_named_in_a_credential_file_is_refused_and_never_copied(tmp_path, repo, name):
    # A .env file too: only a model citation may name one, never the prompt copy.
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text("db:5432:app:admin:fake-pass-123\n")

    for start, end in ((1, 1), (1, 40)):
        result = _copy(tmp_path, repo, name, start, end)
        text = result["content"][0]["text"]
        assert result.get("is_error") and _KEPT_OUT in text, result
        assert "fake-pass-123" not in text and "which has" not in text
    assert not (tmp_path / "out" / "contract.json").exists()


@pytest.mark.parametrize("how", ["link", "missing", "missing-absolute", "dangling-link"])
def test_a_credential_file_gets_one_answer_however_it_is_reached(tmp_path, repo, how):
    if how == "link":
        (repo / ".pgpass").write_text("db:5432:app:admin:fake-pass-123\n")
        (repo / "prompt.md").symlink_to(".pgpass")
        path = "prompt.md"
    elif how == "dangling-link":
        (repo / "prompt.md").symlink_to(".pgpass")
        path = "prompt.md"
    elif how == "missing-absolute":
        path = str(repo / ".pgpass")
    else:
        path = ".pgpass"

    result = _copy(tmp_path, repo, path)

    assert result.get("is_error") and _KEPT_OUT in result["content"][0]["text"], result


def test_a_source_under_a_listed_folder_still_copies_its_prompt(tmp_path, monkeypatch):
    source = tmp_path / ".claude" / "worktrees" / "repo"
    (source / "prompts").mkdir(parents=True)
    (source / "agent.py").write_text("x = 1\n")
    (source / "prompts" / "system.md").write_text("Be brief.\n")
    monkeypatch.chdir(tmp_path / ".claude")

    for path in ("prompts/system.md", str(source / "prompts" / "system.md")):
        result = _copy(tmp_path, source, path)
        assert not result.get("is_error"), (path, result)
        assert _saved(tmp_path / "out")["system_prompt_excerpt"] == "Be brief."
