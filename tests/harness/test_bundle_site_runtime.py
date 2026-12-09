"""Tests for Step 3.5: shared releases.site_runtime used by both compose_bundle and author_bundle_v2."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fi.alk import environments
from fi.alk.harness.browser_runtime import read_simulated_sites
from fi.alk.harness.bundle_author_v2 import author_bundle_v2
from fi.alk.harness.bundle_v2 import (
    CapabilityProtocol,
    ProcessUser,
    load_bundle_v2,
)
from fi.alk.harness.cua_site_builder import scaffold_site
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.releases import (
    SITE_CAPABILITY,
    SITE_SERVER,
    TOOL_SERVER_DIRECTORY,
    load_site_manifest,
    site_runtime,
)

TASKLY_SOURCE = Path(environments.__file__).parent / "taskly_site"


def test_site_runtime_matches_taskly_site_compose_block() -> None:
    site = load_site_manifest(TASKLY_SOURCE)
    assert site is not None
    release_digest = "sha256:" + "a" * 64
    rt = site_runtime(
        site,
        interpreter=sys.executable,
        needs_reader=False,
        release_digest=release_digest,
        surface_needs=["browser"],
    )

    assert len(rt.processes) == 1
    proc = rt.processes[0]
    assert proc.name == SITE_SERVER
    assert proc.working_directory == TOOL_SERVER_DIRECTORY
    assert proc.source_origin == "bundle"
    assert proc.run_command == [sys.executable, "-m", "fi.alk.harness.site_server"]
    assert proc.environment == {
        "PORT": f"{{{{PORT_{SITE_SERVER}}}}}",
        "DATABASE_URL": "{{WORLD_DATABASE_URL}}",
        "SITE_KEY": "{{SITE_KEY}}",
    }
    assert proc.user is ProcessUser.SVC_TOOLS
    assert proc.depends_on == ["world-db"]

    assert set(rt.capabilities) == {SITE_CAPABILITY}
    cap = rt.capabilities[SITE_CAPABILITY]
    assert cap.protocol is CapabilityProtocol.HTTP
    assert cap.service == SITE_SERVER
    assert cap.container_port == 8080
    assert cap.configuration_name == "SITE_URL"

    assert len(rt.readiness) == 1
    assert rt.readiness[0].capability == SITE_CAPABILITY
    assert rt.readiness[0].path == "/healthz"

    assert rt.metadata == {
        "simulated_sites": [
            {
                "host": "app.taskly.test",
                "name": "Taskly",
                "capability": SITE_CAPABILITY,
                "release": release_digest,
                "version": "1.0",
            }
        ],
        "environment_needs": ["browser"],
    }
    assert rt.workspaces == {"desktop": "desktop", "downloads": "downloads"}
    assert read_simulated_sites(rt.metadata) == (("app.taskly.test", SITE_CAPABILITY),)


def test_site_runtime_empty_for_non_surface() -> None:
    rt = site_runtime(
        None,
        interpreter=sys.executable,
        needs_reader=False,
        release_digest="sha256:" + "0" * 64,
        surface_needs=(),
    )
    assert rt.processes == ()
    assert rt.capabilities == {}
    assert rt.readiness == ()
    assert rt.metadata == {}
    assert rt.workspaces == {}


def _make_source_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "agent.py").write_text(
        "def agent_callback(messages, **kwargs):\n    return {'content': 'done'}\n",
        encoding="utf-8",
    )
    return root


def _make_job(modality: str = "chat") -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "00000000-0000-0000-0000-000000000001",
            "run_id": "00000000-0000-0000-0000-000000000002",
            "execution": "local",
            "scenario_count": 1,
            "source": {"kind": "archive", "archive_artifact_id": "demo-archive"},
            "agent": {"connector": "http" if modality == "chat" else "livekit"},
        }
    )


def _write_minimal_scenario(authoring: Path) -> None:
    scen_dir = authoring / "scenarios" / "basic_case"
    scen_dir.mkdir(parents=True, exist_ok=True)
    (scen_dir / "scenario.json").write_text(
        json.dumps(
            {
                "name": "basic_case",
                "persona": {"name": "Alex", "role": "operator"},
                "situation": "Run workflow",
                "goal": "Complete task",
            }
        ),
        encoding="utf-8",
    )
    (scen_dir / "setup.py").write_text(
        "def setup(world):\n    pass\n", encoding="utf-8"
    )
    (scen_dir / "ready.py").write_text(
        "def ready(world):\n    return True\n", encoding="utf-8"
    )


def test_author_bundle_v2_browser_emits_site_server_and_voice_has_none(
    tmp_path: Path,
) -> None:
    source = _make_source_repo(tmp_path / "src")

    # 1. Browser authoring directory with scaffolded site
    browser_auth = tmp_path / "browser_auth"
    browser_auth.mkdir()
    _write_minimal_scenario(browser_auth)
    (browser_auth / "contract.json").write_text(
        json.dumps(
            {
                "agent": "browser_demo",
                "one_liner": "Drives demo site",
                "modality": "chat",
                "environment_needs": ["browser"],
                "surface": {
                    "sites": [
                        {
                            "name": "Demo",
                            "purpose": "Orders",
                            "host": "demo.acme.test",
                            "mode": "simulated",
                        }
                    ]
                },
                "tools": [{"name": "approve_order", "args": ["order_id"]}],
                "real_use_cases": ["Approve order"],
            }
        ),
        encoding="utf-8",
    )
    files = scaffold_site(
        {"approve_order": {"args": ["order_id"]}},
        {"orders": ["id", "status"]},
        host="demo.acme.test",
        name="Demo",
    )
    (browser_auth / "site.json").write_text(files["site.json"], encoding="utf-8")
    (browser_auth / "site").mkdir()
    for fname, body in files.items():
        if fname != "site.json":
            (browser_auth / "site" / fname).write_text(body, encoding="utf-8")

    browser_out = tmp_path / "browser_bundle"
    author_bundle_v2(
        source=source,
        job=_make_job("chat"),
        authoring=browser_auth,
        output=browser_out,
        include_scenarios=True,
    )
    loaded_browser = load_bundle_v2(browser_out)
    assert any(p.name == SITE_SERVER for p in loaded_browser.processes)
    assert SITE_CAPABILITY in loaded_browser.capabilities
    assert read_simulated_sites(loaded_browser.metadata) == (
        ("demo.acme.test", SITE_CAPABILITY),
    )
    assert loaded_browser.metadata["environment_needs"] == ["browser"]
    assert loaded_browser.metadata["surface_workspaces"] == {
        "desktop": "desktop",
        "downloads": "downloads",
    }
    sealed_contract = json.loads(
        (browser_out / "contract.json").read_text(encoding="utf-8")
    )
    assert sealed_contract["runtime"]["workspaces"]["desktop"] == "desktop"
    assert sealed_contract["runtime"]["workspaces"]["downloads"] == "downloads"

    # 2. Voice authoring directory has NONE of the three
    voice_auth = tmp_path / "voice_auth"
    voice_auth.mkdir()
    _write_minimal_scenario(voice_auth)
    (voice_auth / "contract.json").write_text(
        json.dumps(
            {
                "agent": "voice_demo",
                "one_liner": "Answers calls",
                "modality": "voice",
                "environment_needs": [],
                "real_use_cases": ["Answer call"],
            }
        ),
        encoding="utf-8",
    )
    voice_out = tmp_path / "voice_bundle"
    author_bundle_v2(
        source=source,
        job=_make_job("voice"),
        authoring=voice_auth,
        output=voice_out,
        include_scenarios=True,
    )
    loaded_voice = load_bundle_v2(voice_out)
    assert not any(p.name == SITE_SERVER for p in loaded_voice.processes)
    assert "simulated_sites" not in loaded_voice.metadata
    assert "environment_needs" not in loaded_voice.metadata
    assert "surface_workspaces" not in loaded_voice.metadata


def test_compose_bundle_wires_surface_workspaces_identically_to_author_bundle_v2(
    tmp_path: Path,
) -> None:
    import shutil

    from fi.alk.environments import designed
    from fi.alk.harness.adaptation.profile import profile_from_file
    from fi.alk.harness.releases import (
        RELEASES_ENVIRONMENT,
        RELEASES_SUITE,
        BindingMode,
        SuiteReleaseV1,
        compose_bundle,
        list_files,
        load_environment_release,
        object_digest,
        seal_agent_binding,
        seal_run_manifest,
    )

    releases_root = tmp_path / "releases"
    env_tmp = tmp_path / "env_build"
    suite_dir = releases_root / RELEASES_SUITE
    designed.build_environment(TASKLY_SOURCE, env_tmp)
    designed.build_suite(TASKLY_SOURCE, suite_dir, env_tmp)

    # Mark suite runtime proof for offline compose unit test
    proofs_path = suite_dir / "proofs.json"
    suite_path = suite_dir / "suite.json"
    proofs = json.loads(proofs_path.read_text(encoding="utf-8"))
    proofs["runtime"] = {
        "engine": "postgres",
        "server_version": "16.0",
        "scenarios": {key: {"holds": True} for key in proofs["scenarios"]},
    }
    proofs_path.write_text(
        json.dumps(proofs, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    suite_raw = json.loads(suite_path.read_text(encoding="utf-8"))
    suite_raw["files"] = [
        rec.model_dump() for rec in list_files(suite_dir, "suite.json")
    ]
    suite_model = SuiteReleaseV1.model_validate(suite_raw)
    suite_model = suite_model.model_copy(update={"digest": object_digest(suite_model)})
    suite_path.write_text(
        json.dumps(suite_model.model_dump(mode="json", by_alias=True), indent=2) + "\n",
        encoding="utf-8",
    )

    env_release = load_environment_release(env_tmp)
    env_dir = (
        releases_root
        / RELEASES_ENVIRONMENT
        / env_release.digest.removeprefix("sha256:")
    )
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(env_tmp), str(env_dir))

    profile = profile_from_file(
        {
            "provider": "declared",
            "name": "Browser Todo Agent",
            "instructions": "Manage todos in Taskly through the browser.",
            "tools": [],
        }
    )
    binding = seal_agent_binding(
        {
            "agent": profile.agent.model_dump(mode="json"),
            "mode": BindingMode.CANONICAL.value,
            "agent_tools": [],
            "tools": [],
            "fixtures": {},
            "aliases": {},
            "rendering": {},
            "prompt_changes": [],
        },
        environment_root=env_dir,
        agent_tools=[],
    )
    binding_path = tmp_path / "binding.json"
    binding_path.write_text(binding.model_dump_json(indent=2), encoding="utf-8")

    manifest = seal_run_manifest(
        {
            "environment": [{"digest": env_release.digest, "name": env_release.name}],
            "suite": {"digest": suite_model.digest},
            "binding": {"digest": binding.digest},
            "agent": profile.agent.model_dump(mode="json"),
            "selection": {"scenario_keys": ["add-todo-to-work-list"], "trials": 1},
            "simulator": {"llm": {"provider": "vertex", "model": "gemini-2.5-flash"}},
            "scorer": {"alk_version": "0.3.8"},
            "runtime": {
                "provider": "e2b",
                "image_name": "alk",
                "image_digest": "sha256:" + "1" * 64,
            },
        }
    )
    manifest_path = tmp_path / "run_manifest.json"
    manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    source_dir = _make_source_repo(tmp_path / "agent_src")
    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps(
            {
                "job_id": "job-ws-1",
                "run_id": "run-ws-1",
                "execution": "hosted",
                "source": {"kind": "archive", "archive_artifact_id": "src-1"},
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {
                    "connector": "mcp_client",
                    "config": {
                        "name": "Browser Todo Agent",
                        "instructions": "Manage todos in Taskly through the browser.",
                        "tools": [],
                    },
                },
                "metadata": {
                    "code_agent": {
                        "runtime": {
                            "language": "python",
                            "start_command": ["python", "agent.py"],
                            "interface": {
                                "kind": "http",
                                "port": 8080,
                                "health_path": "/health",
                                "path": "/chat",
                                "include_tools": False,
                            },
                        },
                        "tool_entrypoints": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    bundle_dir = tmp_path / "composed_bundle"
    bundle = compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=bundle_dir,
        source=source_dir,
    )
    assert bundle.metadata["surface_workspaces"] == {
        "desktop": "desktop",
        "downloads": "downloads",
    }
    sealed_contract = json.loads(
        (bundle_dir / "contract.json").read_text(encoding="utf-8")
    )
    assert sealed_contract["runtime"]["workspaces"] == {
        "desktop": "desktop",
        "downloads": "downloads",
    }


def _make_schema_validated_world():
    from fi.alk.harness.bindings import BoundResult, operation_problems
    from fi.alk.harness.releases import ToolDefinition

    tools = [
        ToolDefinition(
            name="accept_review",
            description="Accept a review by integer id.",
            mutates_state=True,
            parameters={
                "type": "object",
                "properties": {
                    "review_id": {"type": "integer"},
                    "score": {"type": "number"},
                    "notify": {"type": "boolean"},
                    "note": {"type": "string"},
                },
                "required": ["review_id"],
                "additionalProperties": False,
            },
        )
    ]

    class _FakeWorld:
        database_url = "postgresql://unused"
        environment_tools = tools
        calls: list[tuple[str, dict[str, object]]] = []

        def call(self, tool_name: str, arguments: dict[str, object]) -> BoundResult:
            self.calls.append((tool_name, dict(arguments)))
            tool_def = next(t for t in self.environment_tools if t.name == tool_name)
            problems = operation_problems(tool_def, arguments)
            if problems:
                err = f"{tool_name} does not take these arguments: {'; '.join(problems)}"
                return BoundResult(status="refused", content=err, error=err)
            payload = {"accepted": arguments}
            return BoundResult(status="ok", content=json.dumps(payload), result=payload)

        def close(self) -> None:
            return None

    return _FakeWorld()


def test_form_string_ids_are_coerced_to_schema_integers(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from fi.alk.harness.releases import SITE_KEY_HEADER
    from fi.alk.harness.site_server import build_app

    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    world = _make_schema_validated_world()
    app = build_app(
        world,  # type: ignore[arg-type]
        site_dir=site_dir,
        site_key="test-key",
        on_direct_access=lambda *_a: None,
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/accept_review",
            headers={SITE_KEY_HEADER: "test-key"},
            json={
                "review_id": "0",
                "score": "4.5",
                "notify": "true",
                "note": "123",
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["result"]["accepted"] == {
        "review_id": 0,
        "score": 4.5,
        "notify": True,
        "note": "123",
    }
    assert type(body["result"]["accepted"]["review_id"]) is int
    assert type(body["result"]["accepted"]["score"]) is float
    assert body["result"]["accepted"]["notify"] is True
    assert type(body["result"]["accepted"]["note"]) is str


def test_non_numeric_string_for_integer_is_still_refused(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from fi.alk.harness.releases import SITE_KEY_HEADER
    from fi.alk.harness.site_server import build_app

    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    world = _make_schema_validated_world()
    app = build_app(
        world,  # type: ignore[arg-type]
        site_dir=site_dir,
        site_key="test-key",
        on_direct_access=lambda *_a: None,
    )
    with TestClient(app) as client:
        for bad in ("abc", "0.5", "true", ""):
            resp = client.post(
                "/api/accept_review",
                headers={SITE_KEY_HEADER: "test-key"},
                json={"review_id": bad},
            )
            assert resp.status_code == 422
            assert resp.json()["ok"] is False


def test_scaffold_site_emits_number_inputs_for_numeric_schema_fields() -> None:
    from fi.alk.harness.cua_site_builder import scaffold_site

    files = scaffold_site(
        {
            "accept_review": {
                "description": "Accept a review",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "review_id": {"type": "integer"},
                        "amount": {"type": "number"},
                        "reason": {"type": "string"},
                    },
                },
            }
        },
        {"reviews": ["id", "status"]},
        host="acme.test",
        name="Acme",
    )
    html_src = files["index.html"]
    assert 'name="review_id" type="number" step="1"' in html_src
    assert 'name="amount" type="number" step="any"' in html_src
    assert 'name="reason" type="text"' in html_src
