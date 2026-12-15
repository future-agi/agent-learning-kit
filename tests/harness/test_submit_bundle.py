# ruff: noqa: F401, F811  -- pytest fixtures are imported from sibling test modules and injected by name
import asyncio
import builtins
import io
import json
import tarfile
from types import SimpleNamespace as NS

import pytest

from fi.alk.harness import cli, submit as module
from fi.alk.harness.provision import source_fingerprint
from test_submit import Fake, source, clean_env, run


@pytest.fixture
def bundle(source, tmp_path):
    out = tmp_path / 'out'
    frozen = out / 'generic-harness/certified-bundle'
    frozen.mkdir(parents=True)
    manifest = {'schema_version': 'futureagi.environment-bundle.v2',
                'digest': 'sha256:' + 'a' * 64,
                'provenance': {'source_digest': source_fingerprint(source), 'generator_version': '2'}}
    (frozen / 'manifest.json').write_text(json.dumps(manifest))
    for relative in ['contract.json', 'scenarios/case/scenario.json', 'handlers/tool.py', 'schema.sql',
                     'runs/local/run.json', 'runtime-validation.json',
                     'generic-harness/private.json', 'handlers/runtime-validation.json',
                     'generic-harness/certified-bundle/runtime-validation.json']:
        path = out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}')
    return out


class BundleFake(Fake):
    def upload_bundle(self, *, file, extra_query=None, extra_body=None, options=None):
        self.calls.append('upload_bundle')
        self.bundle_filename, stream = file
        self.bundle_options = options
        with tarfile.open(fileobj=io.BytesIO(stream.read()), mode='r:gz') as archive:
            self.bundle_files = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}
        return NS(bundle_artifact_id='bundle-1', digest='sha256:' + 'a' * 64,
                  source_digest='b' * 64, generator_version='2')


def test_no_local_bundle_uses_fresh_build(source, tmp_path):
    assert module.find_local_bundle(tmp_path / 'out', source) is None
    fake = BundleFake()
    assert run(source, tmp_path, fake) == 0
    assert fake.payload['source']['kind'] == 'archive'


def test_existing_bundle_uploaded_by_default_non_interactive(source, tmp_path, bundle):
    found = module.find_local_bundle(bundle, source)
    assert found.path == bundle / 'generic-harness/certified-bundle'
    assert not found.stale and found.generator_version == '2' and found.built_at
    fake = BundleFake()
    assert run(source, tmp_path, fake) == 0
    assert fake.payload['source'] == {'kind': 'bundle', 'bundle_artifact_id': 'bundle-1', 'archive_artifact_id': 'source-1'}
    assert set(fake.bundle_files) == {'contract.json', 'scenarios/case/scenario.json', 'handlers/tool.py',
                                     'schema.sql', 'environment-bundle/manifest.json'}
    assert fake.bundle_filename == 'authoring.tar.gz'
    assert fake.bundle_options.timeout == 600.0
    assert (bundle / 'runs/local/run.json').read_text() == '{}'
    assert (bundle / 'platform-runs/job-1/runs.json').exists()


@pytest.mark.parametrize('mismatch', ['changed_source', 'old_fingerprint'])
def test_stale_bundle_prompts_and_defaults_to_fresh_in_ci_when_digest_differs(source, tmp_path, bundle, capsys, monkeypatch, mismatch):
    if mismatch == 'changed_source':
        (source / 'agent.py').write_text('changed')
    else:
        manifest = bundle / 'generic-harness/certified-bundle/manifest.json'
        data = json.loads(manifest.read_text())
        data['provenance']['source_digest'] = 'b' * 64
        manifest.write_text(json.dumps(data))
    message = ('this bundle was certified from different source files (or with an older ALK); '
               're-run harness auto locally to re-certify, or use --fresh-build')
    assert module.find_local_bundle(bundle, source).stale
    fake = BundleFake()
    assert run(source, tmp_path, fake) == 0
    assert fake.payload['source']['kind'] == 'archive'
    assert message in capsys.readouterr().out
    assert 'upload_bundle' not in fake.calls
    prompts = []
    monkeypatch.setattr(builtins, 'input', lambda prompt: prompts.append(prompt) or 'f')
    fake = BundleFake()
    fake.get = lambda id: {'status': {'state': 'failed'}}
    assert asyncio.run(module.submit(source=source, out=bundle, name='agent', count=1,
                                    interactive=True, yes=True, client=fake)) == 1
    assert any('Upload the existing bundle (built ' in p and '[B/f]' in p for p in prompts)
    assert message in capsys.readouterr().out


@pytest.mark.parametrize('body', [
    {'error': 'bundle_version_mismatch', 'details': {'expected': '3', 'got': '2'}},
    # The live platform flattens HostedHarnessError details into the body.
    {'error': 'bundle_version_mismatch', 'message': 'Rebuild', 'retryable': False, 'expected': '3', 'got': '2'},
    {'error': 'bundle_version_mismatch', 'expected': '3, 4.0', 'got': '2'},
])
def test_version_mismatch_falls_back_to_fresh_build(source, tmp_path, bundle, capsys, body):
    fake = BundleFake()
    create = fake.create
    attempted, keys = [], []
    class Conflict(Exception):
        status_code = 409
        code = 'bundle_version_mismatch'
    Conflict.body = body
    def create_with_mismatch(**kwargs):
        attempted.append(kwargs['source']['kind'])
        keys.append(kwargs['options'].idempotency_key)
        if kwargs['source']['kind'] == 'bundle':
            raise Conflict('private-provider-key')
        return create(**kwargs)
    fake.create = create_with_mismatch
    assert run(source, tmp_path, fake) == 0
    assert attempted == ['bundle', 'archive']
    assert all(keys) and keys[0] != keys[1]  # a different body needs a fresh key
    output = str(capsys.readouterr())
    assert 'expected 3' in output and 'got 2' in output and 'fresh build' in output
    if ',' in body.get('expected', ''):
        assert 'expected 3, 4.0' in output
    assert 'private-provider-key' not in output


@pytest.mark.parametrize('expected', ['3,not a version', '3,', '3,' + '4' * 1024])
def test_version_mismatch_rejects_unsafe_or_unbounded_versions(expected, capsys):
    module._report_version_mismatch(NS(body={'expected': expected, 'got': '2'}))
    output = capsys.readouterr().out
    assert 'expected unknown, got 2' in output
    assert expected not in output


def test_use_bundle_and_fresh_build_are_exclusive():
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(['auto', '--path', '.', '--use-bundle', '--fresh-build'])
    assert error.value.code == 2
    assert cli.build_parser().parse_args(['auto', '--path', '.', '--use-bundle']).use_bundle


@pytest.mark.parametrize('flag, kind', [('fresh_build', 'archive'), ('use_bundle', 'bundle')])
def test_explicit_bundle_choice(source, tmp_path, bundle, flag, kind, monkeypatch):
    (source / 'agent.py').write_text('changed')
    monkeypatch.setattr(builtins, 'input', lambda _: pytest.fail('unexpected prompt'))
    fake = BundleFake()
    assert run(source, tmp_path, fake, **{flag: True}) == 0
    assert fake.payload['source']['kind'] == kind


def test_v1_bundle_is_not_uploaded(source, tmp_path, bundle):
    path = bundle / 'generic-harness/certified-bundle/manifest.json'
    data = json.loads(path.read_text())
    data['schema_version'] = 'futureagi.environment-bundle.v1'
    path.write_text(json.dumps(data))
    assert module.find_local_bundle(bundle, source) is None


def test_existing_environment_uses_archive_version_even_with_local_bundle(source, tmp_path, bundle):
    fake = BundleFake(existing=True)
    assert run(source, tmp_path, fake, use_bundle=True) == 0
    assert 'upload_bundle' not in fake.calls and 'create' not in fake.calls
    assert fake.run_version == 'credential-version'


def test_secret_edits_do_not_mark_bundle_stale(source, bundle):
    (source / '.env').write_text('OPENAI_API_KEY=changed')
    (source / '.env.local').write_text('OPENAI_MODEL=changed')
    assert not module.find_local_bundle(bundle, source).stale
    (source / 'agent.py').write_text('changed code')
    assert module.find_local_bundle(bundle, source).stale


def test_nested_output_is_excluded_from_the_source_upload(source, tmp_path, bundle):
    out = source / 'artifacts' / 'alk-out'
    out.parent.mkdir()
    bundle.rename(out)
    for relative in ['session.json', 'runs/run-1/result.json', 'transcripts/call-1.json',
                     'generic-harness/private.json']:
        path = out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}')
    sibling = out.parent / 'app.py'
    sibling.write_text('VALUE = 42')
    fake = BundleFake()
    assert asyncio.run(module.submit(source=source, out=out, name='agent', count=1,
                                    interactive=False, yes=True, fresh_build=True, client=fake)) == 0
    assert set(fake.uploaded) == {'agent.py', 'artifacts/app.py'}
    assert (out / 'session.json').is_file()
    assert (out / 'platform-runs/job-1/session.json').is_file()


def test_bundle_upload_omits_caches_and_spools_at_any_depth(source, bundle):
    for relative in ['handlers/__pycache__/tool.pyc', 'scenarios/case/outbound-spool/row.json',
                     'scenarios/case/telemetry/events.json', 'handlers/.pytest_cache/state',
                     'generic-harness/certified-bundle/__pycache__/tool.pyc',
                     'generic-harness/certified-bundle/services/app/outbound-spool/row.json']:
        path = bundle / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}')
    fake = BundleFake()
    module._upload_bundle(fake, module.find_local_bundle(bundle, source), bundle)
    assert set(fake.bundle_files) == {'contract.json', 'scenarios/case/scenario.json', 'handlers/tool.py',
                                     'schema.sql', 'environment-bundle/manifest.json'}


@pytest.mark.parametrize('relative', ['__pycache__/tool.pyc', 'services/app/outbound-spool/row.json'])
def test_bundle_upload_refuses_to_remove_manifest_listed_inputs(source, bundle, relative):
    frozen = bundle / 'generic-harness/certified-bundle'
    path = frozen / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{}')
    manifest_path = frozen / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['files'] = [{'path': relative, 'sha256': 'a' * 64, 'size': 2}]
    manifest_path.write_text(json.dumps(manifest))
    fake = BundleFake()
    with pytest.raises(module.SubmitError, match='rebuild the bundle without caches or spools'):
        module._upload_bundle(fake, module.find_local_bundle(bundle, source), bundle)
    assert 'upload_bundle' not in fake.calls


def test_bundle_uploads_from_an_out_under_a_symlinked_directory(tmp_path, bundle):
    # macOS /tmp and /var/folders are symlinks; so is a project linked from ~/code.
    linked = tmp_path / 'linked'
    linked.symlink_to(tmp_path.parent)
    out = linked / tmp_path.name / 'out'
    found = module.LocalBundle(out / 'generic-harness/certified-bundle', 'sha256:' + 'a' * 64, 'b' * 64, 'now', '2', False)
    fake = BundleFake()
    module._upload_bundle(fake, found, out)
    assert 'environment-bundle/manifest.json' in fake.bundle_files


def test_a_symlinked_bundle_or_a_symlink_inside_it_is_refused(tmp_path, bundle):
    frozen = bundle / 'generic-harness/certified-bundle'
    (frozen / 'leak.json').symlink_to(bundle / 'contract.json')
    found = module.LocalBundle(frozen, 'sha256:' + 'a' * 64, 'b' * 64, 'now', '2', False)
    with pytest.raises(module.SubmitError):
        module._upload_bundle(BundleFake(), found, bundle)
    (frozen / 'leak.json').unlink()
    elsewhere = tmp_path / 'elsewhere'
    frozen.rename(elsewhere)
    frozen.symlink_to(elsewhere)
    with pytest.raises(module.SubmitError):
        module._upload_bundle(BundleFake(), found, bundle)
