import runpy

import pytest

from fi.alk.harness.bundle import BundleError, export_session_bundle, load_bundle
from fi.alk.harness.credentials import discover_credentials
from fi.alk.harness.generated_runtime import (
    GeneratedRuntimeError,
    _copy_sanitized_context,
)
from fi.alk.harness.packaging import inspect_packaging
from fi.alk.harness.provision import (
    local_build_fingerprint,
    source_fingerprint,
    _declared_configuration_names,
    _url_settings,
)
from fi.alk.harness.source_data_invariants import source_files
from fi.alk.harness.sources import RepoSource


@pytest.mark.parametrize("directory", ["build", "dist", "artifacts"])
def test_application_module_survives_context_and_bundle_roundtrip(tmp_path, directory):
    source = tmp_path / "source"
    module = source / "app" / directory / "service.py"
    module.parent.mkdir(parents=True)
    module.write_text("def answer():\n    return 42\n")
    copied = tmp_path / "context"
    _copy_sanitized_context(source, copied)
    root, _ = export_session_bundle(copied, tmp_path / "session", name="app")
    load_bundle(root)
    restored = root / "services/source/app" / directory / "service.py"
    assert restored.read_bytes() == module.read_bytes()
    assert runpy.run_path(str(restored))["answer"]() == 42


@pytest.mark.parametrize("directory", ["build", "dist", "artifacts"])
def test_module_participates_in_discovery_and_fingerprint(tmp_path, directory):
    path = tmp_path / "app" / directory / "config.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        'import os\nTOKEN = os.environ["REMOTE_API_KEY"]\nURL = os.getenv("SERVICE_URL", "http://service:8080")\n'
    )
    relative = path.relative_to(tmp_path).as_posix()
    assert relative in RepoSource("app", tmp_path).briefing()
    assert relative in source_files(tmp_path)
    assert "REMOTE_API_KEY" in _declared_configuration_names(tmp_path)
    assert ("SERVICE_URL", "http://service:8080") in _url_settings(tmp_path)
    manifest = discover_credentials(tmp_path)
    assert "REMOTE_API_KEY" in {item.environment_name for item in manifest.requirements}
    before = source_fingerprint(tmp_path)
    path.write_text(path.read_text() + "VALUE = 42\n")
    assert source_fingerprint(tmp_path) != before


@pytest.mark.parametrize("directory", ["build", "dist", "artifacts"])
def test_packaging_files_are_discovered_under_ordinary_directory_names(
    tmp_path, directory
):
    folder = tmp_path / directory
    folder.mkdir()
    (folder / "Dockerfile").write_text(
        'FROM python:3.11-slim\nCOPY . /app\nWORKDIR /app\nCMD ["python", "main.py"]\n'
    )
    (folder / "main.py").write_text('print("application")\n')
    assert f"{directory}/Dockerfile" in {
        candidate.path for candidate in inspect_packaging(tmp_path).candidates
    }


@pytest.mark.parametrize("directory", ["build", "dist", "artifacts"])
def test_private_material_is_rejected_in_previously_omitted_directories(
    tmp_path, directory
):
    source = tmp_path / "source"
    file = source / "app" / directory / "config.py"
    file.parent.mkdir(parents=True)
    file.write_text(
        'KEY = "-----BEGIN PRIVATE KEY-----actual-private-material-----END PRIVATE KEY-----"\n'
    )
    with pytest.raises(GeneratedRuntimeError, match="secret_material_detected"):
        _copy_sanitized_context(source, tmp_path / "context")
    with pytest.raises(BundleError, match="secret_material_detected"):
        export_session_bundle(source, tmp_path / "session", name="app")


def test_metadata_caches_stay_excluded_and_explicit_context_selection_still_works(
    tmp_path,
):
    source = tmp_path / "source"
    for name in [".git", ".venv", "node_modules", "__pycache__", "build"]:
        path = source / name / "module.py"
        path.parent.mkdir(parents=True)
        path.write_text("VALUE = 42\n")
    output = tmp_path / "context"
    _copy_sanitized_context(source, output, exclusions=("build",))
    assert not list(output.rglob("module.py"))


def test_repeated_nested_export_omits_only_owned_session(tmp_path):
    source = tmp_path / "source"
    module = source / "artifacts" / "sibling.py"
    module.parent.mkdir(parents=True)
    module.write_text("VALUE = 42\n")
    session = source / "artifacts" / "owned-session"
    first_root, first = export_session_bundle(source, session, name="app")
    assert (
        first_root / "services/source/artifacts/sibling.py"
    ).read_bytes() == module.read_bytes()
    (session / "run.log").write_text("new output")
    second_root, second = export_session_bundle(source, session, name="app")
    assert first.digest == second.digest
    assert not (second_root / "services/source/artifacts/owned-session").exists()
    before = source_fingerprint(source, exclude=session)
    module.write_text("VALUE = 43\n")
    assert source_fingerprint(source, exclude=session) != before


@pytest.mark.parametrize('changed', ['module', 'dotenv', 'symlink', 'runs_package'])
def test_nested_provision_reuses_despite_output_changes_but_not_source_changes(
    tmp_path, monkeypatch, changed
):
    import json
    from fi.alk.harness import provision as provisioning

    source = tmp_path / "source"
    module = source / "artifacts" / "sibling.py"
    module.parent.mkdir(parents=True)
    module.write_text("VALUE = 42\n")
    compose = source / "compose.yml"
    compose.write_text("services:\n  api:\n    image: example\n")
    (source / '.env').write_text('APP_VERSION=v1\n')
    (source / 'v1.txt').write_text('version 1')
    (source / 'v2.txt').write_text('version 2')
    (source / 'current.txt').symlink_to('v1.txt')
    (source / 'runs').mkdir()
    (source / 'runs/__init__.py').write_text('VALUE = 1\n')
    output = source / "artifacts" / "owned-session"
    saved = provisioning.ProvisionedEnvironment(
        source=str(source),
        compose_file=str(compose),
        project="fagi-existing",
        services=["api"],
        running=True,
        source_fingerprint=local_build_fingerprint(source, exclude=output),
    )
    saved.save(output)
    calls = []

    def run(environment, *args, **kwargs):
        calls.append((environment.project, args))
        if args[:3] == ("ps", "--status", "running"):
            return "container-id"
        if "config" in args and "--format" in args:
            return json.dumps({"services": {"api": {}}})
        return ""

    monkeypatch.setattr(provisioning, "_run", run)
    monkeypatch.setattr(provisioning, "_wait_for_endpoints", lambda *args: None)
    (output / "run.log").write_text("new output")
    assert provisioning.provision(source, output).project == "fagi-existing"
    (output / "run.log").write_text("more output")
    assert provisioning.provision(source, output).project == "fagi-existing"
    uploaded_before = source_fingerprint(source, exclude=output)
    if changed == 'module':
        module.write_text("VALUE = 43\n")
    elif changed == 'dotenv':
        (source / '.env').write_text('APP_VERSION=v2\n')
    elif changed == 'symlink':
        (source / 'current.txt').unlink()
        (source / 'current.txt').symlink_to('v2.txt')
    else:
        (source / 'runs/__init__.py').write_text('VALUE = 2\n')
    if changed != 'module':
        assert source_fingerprint(source, exclude=output) == uploaded_before
    assert provisioning.provision(source, output).project != "fagi-existing"
    assert ("fagi-existing", ("down", "--volumes", "--remove-orphans")) in calls


def test_owned_output_cannot_equal_source_and_external_exclusion_preserves_source(
    tmp_path,
):
    from fi.alk.harness.provision import ProvisionError, provision

    source = tmp_path / "source"
    source.mkdir()
    (source / "main.py").write_text("VALUE = 42\n")
    with pytest.raises(BundleError, match="bundle_session_is_source"):
        export_session_bundle(source, source, name="app")
    with pytest.raises(ProvisionError, match="provision_destination_is_source"):
        provision(source, source)
    with pytest.raises(ProvisionError, match="source_fingerprint_exclusion_is_source"):
        source_fingerprint(source, exclude=source)
    assert source_fingerprint(source, exclude=tmp_path) == source_fingerprint(source)


def _two_agents(tmp_path):
    for name in ("a", "b"):
        (tmp_path / "agents" / name).mkdir(parents=True)
        (tmp_path / "agents" / name / "agent.py").write_text("x = 1\n")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='top'\nversion='1'\n")
    return tmp_path


def test_briefing_lists_only_subfolder(tmp_path):
    root = _two_agents(tmp_path)

    briefing = RepoSource("app", root, subfolder="agents/a").briefing()

    assert "- agents/a/agent.py" in briefing
    assert "agents/b/agent.py" not in briefing
    assert "pyproject.toml" not in briefing
    assert "The agent is the folder agents/a of this repository" in briefing
    assert "Files above it, such as a project file, may apply to it." in briefing


def test_briefing_says_command_is_relative_to_workdir(tmp_path):
    briefing = RepoSource("app", _two_agents(tmp_path), subfolder="agents/a").briefing()

    assert (
        "runtime.command and workspaces are relative to runtime.workdir: the agent starts there."
        in briefing
    )
    assert "written from the repository root" in briefing


def test_briefing_on_missing_folder_says_so(tmp_path):
    briefing = RepoSource("app", _two_agents(tmp_path), subfolder="agents/zzz").briefing()

    assert "agents/zzz" in briefing and "is not in this repository" in briefing
    assert "no description can be saved" in briefing
    assert "agents/a/agent.py" not in briefing


def test_briefing_without_subfolder_is_unchanged(tmp_path):
    briefing = RepoSource("app", _two_agents(tmp_path)).briefing()

    assert "agents/a/agent.py" in briefing and "agents/b/agent.py" in briefing
    assert "The agent is the folder" not in briefing


@pytest.mark.parametrize("relative", [
    ".env", ".env.local", "nested/.env.production", ".aws/config", "credentials.json",
    "secrets.yaml", "runtime-validation.json", "runs/old/result.json",
    "generic-harness/data.json", "environment-bundle/manifest.json",
])
def test_fingerprint_ignores_files_not_uploaded(tmp_path, relative):
    (tmp_path / 'agent.py').write_text('print(42)')
    before = source_fingerprint(tmp_path)
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('excluded')
    assert source_fingerprint(tmp_path) == before
    path.write_text('edited')
    assert source_fingerprint(tmp_path) == before


def test_fingerprint_matches_uploaded_tree(tmp_path):
    from fi.alk.harness.submit import _source_files

    source = tmp_path / 'source'
    uploaded = tmp_path / 'uploaded'
    source.mkdir()
    uploaded.mkdir()
    for relative in ['agent.py', 'nested/module.py', '.env', '.env.local',
                     '.ruff_cache/data', 'runs/result.json', 'runtime-validation.json']:
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative)
    (source / 'link.py').symlink_to(source / 'agent.py')
    (source / '._agent.py').write_bytes(b'\x00\x05\x16\x07metadata')
    for path, relative in _source_files(source, set()):
        target = uploaded / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    assert source_fingerprint(source) == source_fingerprint(uploaded)


def test_fingerprint_excludes_declared_credential_file(tmp_path, monkeypatch):
    import os
    from fi.alk.harness.submit import _source_files
    from fi.alk.harness.submit_secrets import plan_secrets

    monkeypatch.setattr(os, 'environ', {})
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'agent.py').write_text('print(42)')
    expected = source_fingerprint(source)
    (source / '.env').write_text('GOOGLE_APPLICATION_CREDENTIALS=key.json')
    (source / 'key.json').write_text('private-file-content')
    assert source_fingerprint(source) == expected
    plan = plan_secrets(source, {'GOOGLE_APPLICATION_CREDENTIALS': 'key.json'})
    assert {relative for _, relative in _source_files(source, set(plan.files.values()))} == {'agent.py'}
    (source / 'key.json').write_text('changed-private-content')
    assert source_fingerprint(source) == expected


@pytest.mark.parametrize("directory", ["runs", "generic-harness", "environment-bundle"])
def test_a_nested_package_named_like_alk_output_is_uploaded_and_fingerprinted(tmp_path, directory):
    from fi.alk.harness.submit import _source_files

    (tmp_path / 'agent.py').write_text('print(42)')
    module = tmp_path / 'src' / 'app' / directory / '__init__.py'
    module.parent.mkdir(parents=True)
    module.write_text('VALUE = 1\n')
    assert f'src/app/{directory}/__init__.py' in {relative for _, relative in _source_files(tmp_path, set())}
    before = source_fingerprint(tmp_path)
    module.write_text('VALUE = 2\n')
    assert source_fingerprint(tmp_path) != before


def test_export_session_bundle_scopes_copy_to_job_subfolder(tmp_path):
    import json

    repo = tmp_path / "monorepo"
    agent_dir = repo / "agents" / "social-post"
    other_dir = repo / "other-project"
    agent_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)
    (agent_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    # Unrelated sibling project contains a secret-shaped token that would block sealing if copied.
    (other_dir / "test_fixture.py").write_text(
        'TOKEN = "ghp_' + "A" * 36 + '"\n',
        encoding="utf-8",
    )

    session = tmp_path / "session"
    session.mkdir()
    (session / "job.json").write_text(
        json.dumps(
            {
                "source": {
                    "repository": "org/monorepo",
                    "subfolder": "agents/social-post",
                }
            }
        ),
        encoding="utf-8",
    )

    bundle_dir, bundle = export_session_bundle(repo, session, name="social-post")
    assert (
        bundle_dir / "services" / "source" / "agents" / "social-post" / "app.py"
    ).is_file()
    assert not (bundle_dir / "services" / "source" / "other-project").exists()
    assert (
        "services/source/agents/social-post/app.py" in bundle.provenance.adopted_files
    )
    assert all(
        not p.startswith("services/source/other-project/")
        for p in bundle.provenance.adopted_files
    )


def test_export_session_bundle_explicit_subfolder_argument(tmp_path):
    repo = tmp_path / "monorepo"
    (repo / "agents" / "alpha").mkdir(parents=True)
    (repo / "agents" / "beta").mkdir(parents=True)
    (repo / "agents" / "alpha" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "agents" / "beta" / "main.py").write_text("x = 2\n", encoding="utf-8")
    session = tmp_path / "session"
    session.mkdir()

    bundle_dir, _ = export_session_bundle(
        repo, session, name="alpha", subfolder="agents/alpha"
    )
    assert (
        bundle_dir / "services" / "source" / "agents" / "alpha" / "main.py"
    ).is_file()
    assert not (bundle_dir / "services" / "source" / "agents" / "beta").exists()


def test_export_session_bundle_rejects_subfolder_traversal(tmp_path):
    repo = tmp_path / "monorepo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    session = tmp_path / "session"
    session.mkdir()

    for bad in ("../outside", str(outside), "does/not/exist"):
        with pytest.raises(BundleError, match="bundle_subfolder_invalid"):
            export_session_bundle(repo, session, name="bad", subfolder=bad)


def test_export_session_bundle_subfolder_includes_parent_files_imports_and_compose_refs(
    tmp_path,
):
    repo = tmp_path / "monorepo"
    agent_dir = repo / "agents" / "social-post"
    shared_pkg = repo / "shared_lib"
    other_dir = repo / "other-project"
    compose_ctx = repo / "docker_helper"
    for d in (agent_dir, shared_pkg, other_dir, compose_ctx):
        d.mkdir(parents=True)

    # Direct parent files at repo root and agents/
    (repo / "pyproject.toml").write_text('[project]\nname = "mono"\n', encoding="utf-8")
    (repo / "agents" / "common.py").write_text("COMMON = 1\n", encoding="utf-8")
    # Cross-folder imported module
    (shared_pkg / "__init__.py").write_text("", encoding="utf-8")
    (shared_pkg / "util.py").write_text("HELPER = 42\n", encoding="utf-8")
    (agent_dir / "app.py").write_text(
        "from shared_lib.util import HELPER\nVALUE = HELPER\n", encoding="utf-8"
    )
    # Compose file referencing docker_helper build context
    (compose_ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (agent_dir / "docker-compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    build:\n"
        "      context: ../../docker_helper\n"
        "      dockerfile: Dockerfile\n",
        encoding="utf-8",
    )
    # Unrelated sibling project that must stay excluded
    (other_dir / "secret_fixture.py").write_text(
        'TOKEN = "ghp_' + "B" * 36 + '"\n', encoding="utf-8"
    )

    session = tmp_path / "session"
    session.mkdir()
    bundle_dir, bundle1 = export_session_bundle(
        repo, session, name="social-post", subfolder="agents/social-post"
    )
    assert (bundle_dir / "services" / "source" / "pyproject.toml").is_file()
    assert (bundle_dir / "services" / "source" / "agents" / "common.py").is_file()
    assert (bundle_dir / "services" / "source" / "shared_lib" / "util.py").is_file()
    assert (bundle_dir / "services" / "source" / "docker_helper" / "Dockerfile").is_file()
    assert not (bundle_dir / "services" / "source" / "other-project").exists()

    # Modifying an adopted parent file changes source_digest.
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "mono-v2"\n', encoding="utf-8"
    )
    _, bundle2 = export_session_bundle(
        repo, session, name="social-post", subfolder="agents/social-post"
    )
    assert bundle2.provenance.source_digest != bundle1.provenance.source_digest


def test_export_session_bundle_rejects_compose_path_outside_source(tmp_path):
    repo = tmp_path / "monorepo"
    agent_dir = repo / "agents" / "social-post"
    agent_dir.mkdir(parents=True)
    (agent_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    (agent_dir / "docker-compose.yml").write_text(
        "services:\n  agent:\n    build: ../../../outside\n", encoding="utf-8"
    )
    session = tmp_path / "session"
    session.mkdir()

    with pytest.raises(BundleError, match="bundle_compose_path_outside_source"):
        export_session_bundle(
            repo, session, name="social-post", subfolder="agents/social-post"
        )


def test_export_session_bundle_accepts_anonymous_named_dev_null_and_long_binds(
    tmp_path,
) -> None:
    import json

    from fi.alk.harness.bundle import export_session_bundle

    source = tmp_path / "repo"
    (source / "agents" / "alpha").mkdir(parents=True)
    (source / "agents" / "alpha" / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "shared_cfg").mkdir()
    (source / "shared_cfg" / "settings.env").write_text("A=1\n", encoding="utf-8")
    (source / "shared_cfg" / "secret.txt").write_text("s\n", encoding="utf-8")
    (source / "shared_cfg" / "extra_ctx").mkdir()
    (source / "shared_cfg" / "extra_ctx" / "tool.txt").write_text("t\n", encoding="utf-8")
    (source / "shared_cfg" / "base.yml").write_text("services: {}\n", encoding="utf-8")
    (source / "agents" / "alpha" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "include:\n"
        "  - ../../shared_cfg/base.yml\n"
        "secrets:\n"
        "  api_key:\n"
        "    file: ../../shared_cfg/secret.txt\n"
        "services:\n"
        "  agent:\n"
        "    build:\n"
        "      dockerfile: Dockerfile\n"
        "      additional_contexts:\n"
        "        tools: ../../shared_cfg/extra_ctx\n"
        "    env_file: ../../shared_cfg/settings.env\n"
        "    volumes:\n"
        "      - /app/node_modules\n"
        "      - pgdata:/var/lib/postgresql/data\n"
        "      - /dev/null:/app/.env:ro\n"
        "      - type: bind\n"
        "        source: ../../shared_cfg/secret.txt\n"
        "        target: /run/secret.txt\n",
        encoding="utf-8",
    )

    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps({"runtime": {"workdir": "agents/alpha", "compose_file": "agents/alpha/compose.yml"}}),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    root, _bundle = export_session_bundle(source, session, name="alpha")
    assert (root / "services/source/agents/alpha/agent.py").is_file()
    assert (root / "services/source/agents/alpha/Dockerfile").is_file()
    assert (root / "services/source/shared_cfg/settings.env").is_file()
    assert (root / "services/source/shared_cfg/secret.txt").is_file()
    assert (root / "services/source/shared_cfg/extra_ctx/tool.txt").is_file()
    assert (root / "services/source/shared_cfg/base.yml").is_file()


def test_export_session_bundle_fails_closed_on_interpolated_compose_path(
    tmp_path,
) -> None:
    import json

    from fi.alk.harness.bundle import BundleError, export_session_bundle

    source = tmp_path / "repo"
    (source / "agents" / "alpha").mkdir(parents=True)
    (source / "agents" / "alpha" / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    image: python:3.12\n"
        "    env_file: ${EXTERNAL_ENV_FILE}\n",
        encoding="utf-8",
    )
    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps({"runtime": {"workdir": "agents/alpha", "compose_file": "agents/alpha/compose.yml"}}),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    with pytest.raises(BundleError, match="bundle_compose_path_outside_source"):
        export_session_bundle(source, session, name="alpha")


def test_export_session_bundle_falls_back_when_import_walk_is_cut(
    tmp_path,
    monkeypatch,
) -> None:
    import json

    from fi.alk.harness import credentials
    from fi.alk.harness.bundle import export_session_bundle

    source = tmp_path / "repo"
    (source / "agents" / "alpha").mkdir(parents=True)
    (source / "pyproject.toml").write_text("[project]\nname = 'repo'\n", encoding="utf-8")
    (source / "agents" / "alpha" / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "agents" / "alpha" / "broken_template.py").write_text(
        "def broken(:\n    pass\n", encoding="utf-8"
    )
    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps({"runtime": {"workdir": "agents/alpha"}}),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    def _cut_walk(_root, _sub, *, stopped=None, limit_cut=None, **_kw):
        if stopped is not None:
            stopped[0] = True
        if limit_cut is not None:
            limit_cut[0] = True
        return frozenset()

    monkeypatch.setattr(credentials, "imported_by_agent", _cut_walk)
    root, bundle = export_session_bundle(source, session, name="alpha")
    assert (root / "services/source/agents/alpha/agent.py").is_file()
    assert (root / "services/source/pyproject.toml").is_file()
    assert bundle.provenance.import_walk_fallback is True
    assert "agents/alpha/broken_template.py" in bundle.provenance.unparsed_python_files


def test_export_session_bundle_widens_source_on_short_form_interpolated_volume(
    tmp_path,
) -> None:
    import json

    from fi.alk.harness.bundle import export_session_bundle

    source = tmp_path / "repo"
    (source / "agents" / "alpha").mkdir(parents=True)
    (source / "shared_data").mkdir()
    (source / "agents" / "alpha" / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "shared_data" / "seed.txt").write_text("SEED=1\n", encoding="utf-8")
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    image: python:3.12\n"
        "    volumes:\n"
        "      - ${DATA_DIR:-./data}:/data\n",
        encoding="utf-8",
    )
    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps({"runtime": {"workdir": "agents/alpha", "compose_file": "agents/alpha/compose.yml"}}),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    root, _bundle = export_session_bundle(source, session, name="alpha")
    assert (root / "services/source/agents/alpha/agent.py").is_file()
    assert (root / "services/source/shared_data/seed.txt").is_file()


def test_export_session_bundle_recurses_compose_include_and_extends_with_cycle_guard(
    tmp_path,
) -> None:
    import json

    from fi.alk.harness.bundle import export_session_bundle

    source = tmp_path / "repo"
    (source / "agents" / "alpha").mkdir(parents=True)
    (source / "shared" / "inc").mkdir(parents=True)
    (source / "shared" / "proj").mkdir(parents=True)
    (source / "agents" / "alpha" / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "shared" / "proj" / "proj.env").write_text("A=1\n", encoding="utf-8")
    (source / "shared" / "inc" / "nested_ext.yml").write_text(
        "services:\n"
        "  ext:\n"
        "    image: python:3.12\n"
        "    env_file: ./ext.env\n",
        encoding="utf-8",
    )
    (source / "shared" / "inc" / "ext.env").write_text("B=2\n", encoding="utf-8")
    (source / "shared" / "inc" / "included.yml").write_text(
        "include:\n"
        "  - ../../agents/alpha/compose.yml\n"
        "services:\n"
        "  worker:\n"
        "    extends:\n"
        "      file: ../inc/nested_ext.yml\n"
        "      service: ext\n"
        "    env_file: ./proj.env\n",
        encoding="utf-8",
    )
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "include:\n"
        "  - path: ../../shared/inc/included.yml\n"
        "    project_directory: ../../shared/proj\n"
        "services:\n"
        "  agent:\n"
        "    image: python:3.12\n",
        encoding="utf-8",
    )
    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps({"runtime": {"workdir": "agents/alpha", "compose_file": "agents/alpha/compose.yml"}}),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    root, _bundle = export_session_bundle(source, session, name="alpha")
    assert (root / "services/source/shared/inc/included.yml").is_file()
    assert (root / "services/source/shared/proj/proj.env").is_file()
    assert (root / "services/source/shared/inc/nested_ext.yml").is_file()
    assert (root / "services/source/shared/inc/ext.env").is_file()


def test_export_session_bundle_prefers_provisioned_compose_file_on_root_bundle(
    tmp_path,
) -> None:
    import json

    from fi.alk.harness.bundle import export_session_bundle
    from fi.alk.harness.provision import ProvisionedEnvironment

    source = tmp_path / "repo"
    source.mkdir()
    (source / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "compose.yml").write_text("services:\n  root: {image: alpine}\n", encoding="utf-8")
    (source / "custom-compose.yml").write_text("services:\n  custom: {image: alpine}\n", encoding="utf-8")
    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps({"runtime": {"workdir": "."}}),
        encoding="utf-8",
    )
    ProvisionedEnvironment(
        source=str(source),
        project="root-app",
        compose_file=str(source / "custom-compose.yml"),
    ).save(session)

    root, bundle = export_session_bundle(source, session, name="root-app")
    assert bundle.runtime.document == "services/source/custom-compose.yml"
    assert "custom:" in (root / bundle.runtime.document).read_text(encoding="utf-8")


def test_export_session_bundle_widens_to_full_source_when_import_walk_cut(
    tmp_path,
    monkeypatch,
) -> None:
    import json

    from fi.alk.harness import credentials
    from fi.alk.harness.bundle import export_session_bundle

    source = tmp_path / "repo"
    (source / "agents" / "alpha").mkdir(parents=True)
    (source / "shared_lib").mkdir()
    (source / "agents" / "alpha" / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "shared_lib" / "helper.py").write_text("HELP = 2\n", encoding="utf-8")
    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps({"runtime": {"workdir": "agents/alpha"}}),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    def _cut_walk(_root, _sub, *, stopped=None, limit_cut=None, **_kw):
        if stopped is not None:
            stopped[0] = True
        if limit_cut is not None:
            limit_cut[0] = True
        return frozenset()

    monkeypatch.setattr(credentials, "imported_by_agent", _cut_walk)
    root, bundle = export_session_bundle(source, session, name="alpha")
    assert bundle.provenance.import_walk_fallback is True
    assert (root / "services/source/shared_lib/helper.py").is_file()


def test_export_session_bundle_compose_tags_label_file_extends_service_and_unreadable(
    tmp_path,
) -> None:
    import json

    from fi.alk.harness.bundle import BundleError, export_session_bundle

    source = tmp_path / "repo"
    (source / "agents" / "alpha").mkdir(parents=True)
    (source / "shared").mkdir()
    (source / "agents" / "alpha" / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "shared" / "used.env").write_text("U=1\n", encoding="utf-8")
    (source / "shared" / "unused.env").write_text("X=1\n", encoding="utf-8")
    (source / "shared" / "labels.env").write_text("L=1\n", encoding="utf-8")
    (source / "shared" / "base.yml").write_text(
        "services:\n"
        "  used_svc:\n"
        "    image: python:3.12\n"
        "    env_file: ./used.env\n"
        "  unused_svc:\n"
        "    image: python:3.12\n"
        "    env_file: ./unused.env\n",
        encoding="utf-8",
    )
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    extends:\n"
        "      file: ../../shared/base.yml\n"
        "      service: used_svc\n"
        "    label_file: ../../shared/labels.env\n"
        "    ports: !override []\n"
        "    volumes:\n"
        "      - type: volume\n"
        "        source: ${NAMED_VOL}\n"
        "        target: /data\n",
        encoding="utf-8",
    )
    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps({"runtime": {"workdir": "agents/alpha", "compose_file": "agents/alpha/compose.yml"}}),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    root, _bundle = export_session_bundle(source, session, name="alpha")
    assert (root / "services/source/shared/used.env").is_file()
    assert (root / "services/source/shared/labels.env").is_file()
    assert not (root / "services/source/shared/unused.env").exists()

    # Unparseable YAML compose file fails closed instead of silently dropping references.
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "services:\n  agent: [unclosed\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleError, match="bundle_compose_unreadable"):
        export_session_bundle(source, session, name="alpha")


def test_bundle_compose_extends_follows_same_file_extends_in_extended_file(
    tmp_path,
) -> None:
    """Same-file extends (string or dict without file) inside an extended compose file is followed."""
    import json

    from fi.alk.harness.bundle import export_session_bundle

    source = tmp_path / "repo"
    agent_dir = source / "agents" / "alpha"
    shared_dir = source / "shared"
    agent_dir.mkdir(parents=True)
    shared_dir.mkdir(parents=True)

    (agent_dir / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (shared_dir / "common.env").write_text("COMMON=1\n", encoding="utf-8")
    (shared_dir / "dict_base.env").write_text("DICT_BASE=1\n", encoding="utf-8")
    (shared_dir / "unused.env").write_text("UNUSED=1\n", encoding="utf-8")

    (shared_dir / "base.yml").write_text(
        "services:\n"
        "  common:\n"
        "    env_file: ./common.env\n"
        "  dict_base:\n"
        "    env_file: ./dict_base.env\n"
        "  used_str:\n"
        "    extends: common\n"
        "  used_dict:\n"
        "    extends:\n"
        "      service: dict_base\n"
        "  unused_svc:\n"
        "    env_file: ./unused.env\n",
        encoding="utf-8",
    )
    (agent_dir / "compose.yml").write_text(
        "services:\n"
        "  agent_a:\n"
        "    extends:\n"
        "      file: ../../shared/base.yml\n"
        "      service: used_str\n"
        "  agent_b:\n"
        "    extends:\n"
        "      file: ../../shared/base.yml\n"
        "      service: used_dict\n",
        encoding="utf-8",
    )

    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps(
            {
                "runtime": {
                    "workdir": "agents/alpha",
                    "compose_file": "agents/alpha/compose.yml",
                }
            }
        ),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    root, _bundle = export_session_bundle(source, session, name="alpha")
    assert (root / "services/source/shared/base.yml").is_file()
    assert (root / "services/source/shared/common.env").is_file()
    assert (root / "services/source/shared/dict_base.env").is_file()
    assert not (root / "services/source/shared/unused.env").exists()


def test_export_session_bundle_compose_variable_widens_but_static_escape_and_env_file_refuse(
    tmp_path,
) -> None:
    """Variable host paths widen to full source, while env_file $ and static escapes still fail closed."""
    import json

    from fi.alk.harness.bundle import BundleError, export_session_bundle

    source = tmp_path / "repo"
    (source / "agents" / "alpha").mkdir(parents=True)
    (source / "other_pkg").mkdir()
    (source / "agents" / "alpha" / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "other_pkg" / "data.txt").write_text("DATA=1\n", encoding="utf-8")
    session = tmp_path / "session"
    session.mkdir()
    (session / "contract.json").write_text(
        json.dumps(
            {
                "runtime": {
                    "workdir": "agents/alpha",
                    "compose_file": "agents/alpha/compose.yml",
                }
            }
        ),
        encoding="utf-8",
    )
    (session / "job.json").write_text(
        json.dumps({"source": {"subfolder": "agents/alpha"}}),
        encoding="utf-8",
    )

    # 1. Variable in long-syntax bind mount + build context widens to whole source cleanly.
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    build: ${BUILD_CTX:-.}\n"
        "    volumes:\n"
        "      - type: bind\n"
        "        source: ${VOL}\n"
        "        target: /data\n",
        encoding="utf-8",
    )
    root, _bundle = export_session_bundle(source, session, name="alpha")
    assert (root / "services/source/other_pkg/data.txt").is_file()

    # 2. Variable in env_file still fails closed even when another volume has a variable.
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    image: python:3.12\n"
        "    env_file: ${EXTERNAL_ENV_FILE}\n"
        "    volumes:\n"
        "      - ${DATA_DIR:-./data}:/data\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleError, match="bundle_compose_path_outside_source"):
        export_session_bundle(source, session, name="alpha")

    # 3. Static bind mount escaping source still fails closed even alongside a variable volume.
    (source / "agents" / "alpha" / "compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    image: python:3.12\n"
        "    volumes:\n"
        "      - ${DATA_DIR:-./data}:/data\n"
        "      - ../../../outside:/outside\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleError, match="bundle_compose_path_outside_source"):
        export_session_bundle(source, session, name="alpha")
