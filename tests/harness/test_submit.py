import asyncio
import builtins
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from fi.alk.harness import cli, submit as module

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


class Fake:
    """Synchronous SDK resources; explicit keyword signatures mirror resources/base.py."""
    def __init__(self, existing=False):
        self.calls = []
        self.existing = existing
        self.credentials = None
        self.payload = None
        self.comparison = {}
        self.uploaded = {}
        self.simulation = NS(jobs=self, environments=NS(
            list=self.environments, get=self.environment, run=self.run_environment, secrets=NS(compare=self.compare),
            versions=NS(list=self.versions, create_agent=self.create_agent)),
            executions=NS(list_calls=self.list_calls), calls=NS(get=self.call),
            wait_for_agent_version=self.wait_for_agent_version)

    def upload_sources(self, *, files, paths, name=None):
        self.calls.append('upload_sources')
        # Mirror the SDK's FileInput path handling: open/read/close each file in turn.
        self.uploaded = {relative: Path(path).read_bytes() for relative, path in zip(paths, files)}
        return NS(source_id='source-1')

    def compare(self, id, *, values, extra_query=None, extra_body=None, options=None):
        assert id == 'env-1'
        self.calls.append('compare')
        self.compared_names = set(values)
        # The generated SDK response is an open model, preserving dynamic name keys.
        class Response:
            def model_dump(inner, *, mode):
                return {name: self.comparison.get(name, 'different' if name == 'OPENAI_API_KEY' else 'new')
                        for name in values}
        return Response()

    def environments(self):
        return [NS(id='env-1', name='agent')] if self.existing else []

    def environment(self, id):
        assert id == 'env-1'
        return NS(overview=NS(agent=NS(id='definition-1')))

    def versions(self, id):
        assert id == 'env-1'
        return NS(agent=[NS(id='old', is_default=True, credential_names=['OPENAI_API_KEY']),
                         NS(id='older', is_default=False, credential_names=['NEW_KEY'])])

    def create_agent(self, id, *, archive_artifact_id):
        assert id == 'env-1' and archive_artifact_id == 'source-1'
        self.calls.append('create_agent')
        return NS(agent_version=NS(id='source-version', label='v16'))

    def wait_for_agent_version(self, environment_id, version_id):
        self.calls.append('preflight')
        self.checked_version = version_id
        return NS(id=version_id, preflight_status='passed')

    def set_secret_values(self, *, environment_values, environment_id, files=None):
        self.calls.append('set_secret_values')
        self.credentials = environment_values
        return NS(agent_version=NS(id='credential-version', label='v17'))

    def upload_secret_file(self, *, file, environment_name):
        self.calls.append('upload_secret_file')
        assert file.read() == b'private-file-content'
        return NS(secret_ref={'manager': 'platform-vault', 'key': 'file-ref', 'purpose': 'target_provider'})

    def create(self, *, agent, artifacts, source, scenario_count, metadata, credential_values, options=None):
        self.calls.append('create')
        self.options = options
        self.payload = dict(agent=agent, artifacts=artifacts, source=source,
                            scenario_count=scenario_count, metadata=metadata,
                            credential_values=credential_values)
        return {'job': {'job_id': 'job-1'}}

    def run_environment(self, id, *, agent_version_id, idempotency_key):
        assert id == 'env-1'
        assert agent_version_id == self.checked_version
        assert idempotency_key
        self.calls.append('run')
        self.run_version = agent_version_id
        return NS(job_id='job-1', environment_id=id)

    def get(self, id):
        self.calls.append('get')
        assert id == 'job-1'
        return {'job': {'job_id': id, 'run_id': 'run-1', 'test_execution_id': 'execution-1'},
                'status': {'state': 'completed', 'failed_scenarios': 0},
                'receipts': [{'scenario_key': 'case-1', 'status': 'passed'}]}

    def list_calls(self, test_execution_id):
        self.calls.append('download')
        assert test_execution_id == 'execution-1'
        return [{'id': 'call-1'}]

    def call(self, call_execution_id):
        assert call_execution_id == 'call-1'
        return {'id': 'call-1', 'transcript': [{'role': 'assistant', 'content': 'hello'}]}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr(os, 'environ', {'FI_API_KEY': 'private-fi-key',
                                     'FI_SECRET_KEY': 'private-fi-secret'})


@pytest.fixture
def source(tmp_path):
    root = tmp_path / 'source'
    root.mkdir()
    (root / 'agent.py').write_text('print("hello")')
    (root / '.env').write_text('OPENAI_API_KEY=private-provider-key\nFI_API_KEY=private-repo-fi\nALK_X=private-alk\n')
    return root


def run(source, tmp_path, fake, **kwargs):
    kwargs.setdefault('yes', True)
    kwargs.setdefault('interactive', False)
    async def bounded():
        try:
            return await asyncio.wait_for(module.submit(
                source=source, out=tmp_path / 'out', name='agent', count=2,
                client=fake, **kwargs), timeout=1)
        except Exception:
            # Never expose a credential-bearing SDK exception in pytest's traceback.
            return -999
    return asyncio.run(bounded())


def test_submit_happy_path_uses_archive_source_and_downloads_layout(source, tmp_path):
    fake = Fake()
    assert run(source, tmp_path, fake) == 0
    assert fake.calls == ['upload_sources', 'create', 'get', 'download']
    assert fake.payload['source'] == {'kind': 'archive', 'archive_artifact_id': 'source-1'}
    out = tmp_path / 'out'
    assert json.loads((out / 'job.json').read_text())['job_id'] == 'job-1'
    assert (out / 'runs.json').is_file()
    assert (out / 'runs/run-1/run.json').is_file()
    assert (out / 'runs/run-1/case-1/result.json').is_file()
    assert (out / 'transcripts/call-1.json').is_file()
    from fi.alk.harness.run.simulation import read_run
    reopened = read_run(out, 'run-1')
    assert reopened['passed'] == 1
    assert reopened['scenarios'][0]['status'] == 'passed'
    assert reopened['scenarios'][0]['transcript'] == 'assistant: hello'
    from fi.alk.harness.sessions import _runs
    assert _runs(out)[0]['transcript'] == 'assistant: hello'
    from fi.alk.harness.run.simulation import every_run
    assert every_run(out)[0]['scenarios'] == 1


def test_submit_sends_the_idempotency_key_job_create_requires(source, tmp_path):
    # POST /harness-jobs/ answers 400 "Idempotency-Key header is required" without one.
    fake = Fake()
    assert run(source, tmp_path, fake) == 0
    assert fake.options.idempotency_key


@pytest.mark.parametrize('relative', ['agent.py', 'nested/settings.txt'])
def test_source_content_is_validated_before_any_upload(source, tmp_path, capsys, relative):
    from fi.alk.harness.public_material import inspect_public_file

    literal = 'sk-' + 'synthetic_review_fixture_' * 2
    path = source / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'TOKEN = {literal!r}\n')
    # Positive control: use exactly the content policy the other packagers enforce.
    with pytest.raises(ValueError, match='public_material_unreviewed_match'):
        inspect_public_file(path)
    fake = Fake()
    assert run(source, tmp_path, fake) == 1
    assert not {'upload_sources', 'upload_secret_file', 'create'} & set(fake.calls)
    output = capsys.readouterr()
    assert relative in output.err and 'secret material detected' in output.err
    assert literal not in output.out + output.err


def test_source_upload_bounds_descriptors_for_large_tree(source, tmp_path):
    resource = pytest.importorskip('resource')
    for index in range(300):
        (source / f'module_{index:03}.py').write_text(f'VALUE = {index}\n')
    fake = Fake()
    original = resource.getrlimit(resource.RLIMIT_NOFILE)
    low = 64 if original[0] == resource.RLIM_INFINITY else min(64, original[0])
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (low, original[1]))
        code = run(source, tmp_path, fake)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, original)
    assert code == 0
    assert len(fake.uploaded) == 301
    assert fake.uploaded['module_299.py'] == b'VALUE = 299\n'


@pytest.mark.parametrize('association', ['registration', 'detail', 'list'])
def test_downloaded_run_reopens_each_scenarios_conversation_and_tools(
    source, tmp_path, association
):
    from fi.alk.harness.run.simulation import every_run, read_run
    from fi.alk.harness.sessions import _runs

    fake = Fake()
    document = fake.get('job-1')
    document['receipts'] = [{'scenario_key': 'case-1', 'status': 'passed'},
                            {'scenario_key': 'case-2', 'status': 'failed'}]
    document['status']['failed_scenarios'] = 1
    if association == 'registration':
        document['scenarios'] = [
            {'scenario_key': f'case-{i}', 'call_execution_id': f'call-{i}'} for i in (1, 2)]
    fake.get = lambda _: document
    fake.simulation.executions.list_calls = lambda _: [
        {'id': f'call-{i}', **({'source_scenario_key': f'case-{i}'} if association == 'list' else {})}
        for i in (2, 1)]  # deliberately opposite to receipt ordering
    tool_calls = [{'name': 'lookup', 'arguments': {'id': 42}, 'result': {'found': True}}]
    def call(call_id):
        number = call_id[-1]
        return {'id': call_id,
                **({'source_scenario_key': f'case-{number}'} if association == 'detail' else {}),
                'transcript': [{'speaker_role': 'assistant', 'content': f'hello {number}'}],
                'function_calls': tool_calls if number == '1' else []}
    fake.simulation.calls.get = call

    assert run(source, tmp_path, fake) == 2
    out = tmp_path / 'out'
    reopened = read_run(out, 'run-1')
    first, second = reopened['scenarios']
    assert first['scenario'] == 'case-1' and first['passed']
    assert first['transcript'] == 'assistant: hello 1'
    assert first['calls_detail'] == tool_calls
    assert second['scenario'] == 'case-2' and not second['passed']
    assert second['transcript'] == 'assistant: hello 2'
    assert second['calls_detail'] == []
    assert _runs(out) == reopened['scenarios']
    assert every_run(out)[0]['scenarios'] == 2
    assert every_run(out)[0]['passed'] == 1


def test_platform_extra_requires_bundle_upload_and_secret_comparison_sdk():
    from packaging.requirements import Requirement

    project = tomllib.loads((Path(__file__).resolve().parents[2] / 'pyproject.toml').read_text())
    sdk = next(Requirement(item) for item in project['project']['optional-dependencies']['platform']
               if Requirement(item).name == 'futureagi')
    assert '0.9.0' not in sdk.specifier
    assert '0.10.0' in sdk.specifier


def test_submit_never_sends_fi_names(source, tmp_path, capsys):
    fake = Fake()
    assert run(source, tmp_path, fake) == 0
    assert set(fake.payload['credential_values']) == {'OPENAI_API_KEY'}
    assert set(fake.uploaded) == {'agent.py'}
    output = str(capsys.readouterr())
    assert not any(value in output for value in ['private-provider-key', 'private-repo-fi',
                                               'private-fi-key', 'private-fi-secret', 'private-alk'])


@pytest.mark.parametrize('keep', [False, True])
def test_rerun_with_existing_name_asks_before_replacing(source, tmp_path, capsys, keep):
    fake = Fake(existing=True)
    assert run(source, tmp_path, fake, keep_platform_secrets=keep) == 0
    assert ('set_secret_values' in fake.calls) is not keep
    assert fake.payload is None
    assert 'create' not in fake.calls
    assert fake.run_version == ('source-version' if keep else 'credential-version')
    assert fake.calls.index('create_agent') < fake.calls.index('preflight') < fake.calls.index('run')
    message = 'OPENAI_API_KEY already exists on environment "agent" with a different value. It will be replaced (creates agent version 17). Use --keep-platform-secrets to keep the stored value.'
    assert capsys.readouterr().out.count(message) == (0 if keep else 1)


@pytest.mark.parametrize('answer, replaced', [('y', True), ('', False)])
def test_interactive_replacement_defaults_to_no(source, tmp_path, monkeypatch, answer, replaced):
    fake = Fake(existing=True)
    monkeypatch.setattr(builtins, 'input', lambda prompt: answer)
    assert asyncio.run(module.submit(source=source, out=tmp_path / 'out', name='agent',
                                    count=2, interactive=True, client=fake)) == 0
    assert ('set_secret_values' in fake.calls) == replaced


NEW_SECRET_PROMPT = 'Upload these secrets to Future AGI for environment "agent"? [y/N] '


def test_new_environment_interactive_yes_uploads_after_one_prompt(source, tmp_path, monkeypatch, capsys):
    prompts = []
    monkeypatch.setattr(builtins, 'input', lambda prompt: prompts.append(prompt) or 'y')
    fake = Fake()
    assert run(source, tmp_path, fake, interactive=True, yes=False) == 0
    assert prompts == [NEW_SECRET_PROMPT]
    assert fake.payload['credential_values'] == {'OPENAI_API_KEY': 'private-provider-key'}
    output = capsys.readouterr()
    assert 'OPENAI_API_KEY' in output.out
    assert 'private-provider-key' not in output.out + output.err + ''.join(prompts)


@pytest.mark.parametrize('answer', ['', 'n'])
def test_new_environment_interactive_no_uploads_nothing(source, tmp_path, monkeypatch, capsys, answer):
    monkeypatch.setattr(builtins, 'input', lambda prompt: answer)
    fake = Fake()
    assert run(source, tmp_path, fake, interactive=True, yes=False) == 2
    assert not {'upload_sources', 'upload_bundle', 'upload_secret_file', 'create'} & set(fake.calls)
    output = capsys.readouterr()
    assert 'nothing was uploaded' in output.err
    assert 'private-provider-key' not in output.out + output.err


def test_new_environment_non_interactive_without_yes_refuses(source, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(builtins, 'input', lambda _: pytest.fail('non-interactive must not prompt'))
    fake = Fake()
    assert run(source, tmp_path, fake, yes=False) == 2
    assert not {'upload_sources', 'upload_bundle', 'upload_secret_file', 'create'} & set(fake.calls)
    output = capsys.readouterr()
    assert '--yes' in output.err and 'OPENAI_API_KEY' in output.err
    assert 'private-provider-key' not in output.out + output.err


def test_yes_skips_the_new_environment_prompt(source, tmp_path, monkeypatch):
    monkeypatch.setattr(builtins, 'input', lambda _: pytest.fail('--yes must not prompt'))
    fake = Fake()
    assert run(source, tmp_path, fake, interactive=True, yes=True) == 0
    assert fake.payload['credential_values'] == {'OPENAI_API_KEY': 'private-provider-key'}


def test_new_environment_without_secrets_needs_no_confirmation(source, tmp_path):
    (source / '.env').write_text('FI_API_KEY=private-repo-fi\n')
    fake = Fake()
    assert run(source, tmp_path, fake, yes=False) == 0
    assert fake.payload['credential_values'] == {}


def test_existing_environment_needs_no_yes(source, tmp_path):
    fake = Fake(existing=True)
    assert run(source, tmp_path, fake, yes=False) == 0
    assert 'set_secret_values' in fake.calls


def test_cli_passes_yes_to_submit(source, tmp_path, monkeypatch):
    seen = []
    async def submit(**kwargs):
        seen.append(kwargs)
        return 0
    monkeypatch.setattr(module, 'submit', submit)
    for flags, expected in [([], False), (['--yes'], True)]:
        assert cli.main(['auto', '--path', str(source), '--out', str(tmp_path / f'out{expected}'),
                         '--on', 'platform', *flags]) == 0
        assert seen[-1]['yes'] is expected


def test_file_secret_is_staged_and_excluded_from_source(source, tmp_path):
    (source / '.env').write_text('GOOGLE_APPLICATION_CREDENTIALS=key.json')
    (source / 'key.json').write_text('private-file-content')
    fake = Fake()
    assert run(source, tmp_path, fake) == 0
    assert set(fake.uploaded) == {'agent.py'}
    assert fake.payload['credential_values'] == {}
    assert fake.payload['agent']['secret_refs']['GOOGLE_APPLICATION_CREDENTIALS']['key'] == 'file-ref'


def test_source_excludes_generated_files_and_symlinks(source, tmp_path):
    for directory in ['.git', '.venv', 'node_modules', 'runs', 'environment-bundle']:
        (source / directory).mkdir()
        (source / directory / 'data').write_text('excluded')
    (source / 'link.py').symlink_to(source / 'agent.py')
    fake = Fake()
    assert run(source, tmp_path, fake) == 0
    assert set(fake.uploaded) == {'agent.py'}


def test_platform_without_keys_exits_2_with_message(source, monkeypatch, capsys):
    monkeypatch.setattr(os, 'environ', {})
    assert cli.main(['auto', '--path', str(source), '--on', 'platform']) == 2
    assert '--on platform needs FI_API_KEY and FI_SECRET_KEY' in capsys.readouterr().err


def test_on_platform_with_telemetry_off_warns(source, tmp_path, monkeypatch, capsys):
    seen = []
    async def submit(**kwargs):
        seen.append(kwargs)
        return 0
    monkeypatch.setattr(module, 'submit', submit)
    assert cli.main(['auto', '--path', str(source), '--out', str(tmp_path / 'out'),
                     '--on', 'platform', '--telemetry', 'off', '--keep-platform-secrets']) == 0
    assert seen[0]['keep_platform_secrets'] is True
    assert 'a platform run is always recorded on the platform; --telemetry off only skips copying results back' in capsys.readouterr().err


@pytest.mark.parametrize('flags', [[], ['--telemetry', 'on'], ['--telemetry', 'auto']])
def test_on_platform_refuses_under_the_kill_switch(source, tmp_path, monkeypatch, capsys, flags):
    seen = []
    async def submit(**kwargs):
        seen.append(kwargs)
        return 0
    monkeypatch.setattr(module, 'submit', submit)
    monkeypatch.setenv('AGENT_LEARNING_TELEMETRY', 'off')
    assert cli.main(['auto', '--path', str(source), '--out', str(tmp_path / 'out'), '--on', 'platform', *flags]) == 2
    assert seen == []
    assert 'AGENT_LEARNING_TELEMETRY=off' in capsys.readouterr().err


@pytest.mark.parametrize('dotenv', ['.env', '.env.local'])
@pytest.mark.parametrize('flags', [[], ['--telemetry', 'auto'], ['--telemetry', 'off']])
def test_repository_kill_switch_refuses_before_platform_access(source, tmp_path, monkeypatch, capsys, dotenv, flags):
    (source / dotenv).write_text('AGENT_LEARNING_TELEMETRY=off\n')

    async def forbidden(**kwargs):
        pytest.fail('repository kill switch must block before submit or any platform request')

    monkeypatch.setattr(module, 'submit', forbidden)
    assert cli.main(['auto', '--path', str(source), '--out', str(tmp_path / 'out'),
                     '--on', 'platform', *flags]) == 2
    assert 'AGENT_LEARNING_TELEMETRY=off' in capsys.readouterr().err
    assert not (tmp_path / 'out').exists()


def test_telemetry_off_submits_without_copying(source, tmp_path, monkeypatch):
    monkeypatch.setenv('ALK_TELEMETRY', 'off')
    fake = Fake()
    assert run(source, tmp_path, fake) == 0
    assert 'create' in fake.calls and 'get' in fake.calls and 'download' not in fake.calls
    assert (tmp_path / 'out/session.json').is_file()
    assert not (tmp_path / 'out/runs.json').exists()


def test_missing_sdk_exits_2(source, tmp_path, monkeypatch, capsys):
    original = builtins.__import__
    def no_sdk(name, *args, **kwargs):
        if name == 'fi.platform':
            raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', no_sdk)
    assert run(source, tmp_path, None) == 2
    assert 'install agent-learning-kit[platform] to use --on platform' in capsys.readouterr().err
    assert not (tmp_path / 'out').exists()


def test_submit_failure_after_upload_reports_step_and_writes_no_results(source, tmp_path, capsys):
    fake = Fake()
    def fail(**kwargs):
        raise RuntimeError('private-provider-key private-fi-key')
    fake.create = fail
    assert run(source, tmp_path, fake) == 1
    output = str(capsys.readouterr())
    assert 'create_job' in output
    assert 'private-provider-key' not in output and 'private-fi-key' not in output
    assert not (tmp_path / 'out').exists()


def test_wait_timeout_names_job_url(source, tmp_path, monkeypatch, capsys):
    fake = Fake()
    fake.get = lambda id: {'status': {'state': 'running'}}
    monkeypatch.setattr(module, 'WAIT_TIMEOUT', 0.1, raising=False)
    monkeypatch.setattr(module, 'POLL_INTERVAL', 0.01, raising=False)
    assert run(source, tmp_path, fake) == 1
    output = capsys.readouterr().err
    assert 'wait' in output and 'job-1' in output
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('method, step', [('upload_sources', 'upload_source'),
                                         ('environments', 'connect'), ('get', 'wait'),
                                         ('call', 'download')])
def test_failures_report_only_step(source, tmp_path, capsys, monkeypatch, method, step):
    fake = Fake()
    def fail(*args, **kwargs):
        raise RuntimeError('private-provider-key private-file-content')
    if method == 'environments':
        fake.simulation.environments.list = fail
    elif method == 'call':
        fake.simulation.calls.get = fail
    else:
        setattr(fake, method, fail)
    monkeypatch.setattr(module, 'POLL_INTERVAL', 0.001)
    assert run(source, tmp_path, fake) == 1
    output = str(capsys.readouterr())
    assert step in output
    assert 'private-provider-key' not in output and 'private-file-content' not in output
    assert not (tmp_path / 'out').exists()
    assert not list(tmp_path.glob('.alk-submit-*'))


def test_partial_download_never_publishes_results(source, tmp_path, capsys):
    fake = Fake()
    def calls(id):
        yield {'id': 'call-1'}
        raise RuntimeError('private-download-value')
    fake.simulation.executions.list_calls = calls
    assert run(source, tmp_path, fake) == 1
    assert 'download' in capsys.readouterr().err
    assert not (tmp_path / 'out').exists()
    assert not list(tmp_path.glob('.alk-submit-*'))


@pytest.mark.parametrize('state', ['failed', 'canceled', 'cancelled'])
def test_terminal_failure_is_not_a_completed_local_run(source, tmp_path, capsys, state):
    fake = Fake()
    fake.get = lambda id: {'status': {'state': state, 'failure': 'private-provider-key'}}
    assert run(source, tmp_path, fake) == 1
    output = capsys.readouterr().err
    assert 'wait' in output and 'private-provider-key' not in output
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('field', ['run_id', 'scenario_key', 'call_id'])
def test_unsafe_result_names_cannot_escape_staging(source, tmp_path, field):
    fake = Fake()
    document = fake.get('job-1')
    if field == 'scenario_key':
        document['receipts'][0][field] = '../../../escaped'
    elif field == 'run_id':
        document['job'][field] = '../../escaped'
    else:
        fake.simulation.executions.list_calls = lambda id: [{'id': '../../escaped'}]
    fake.get = lambda id: document
    assert run(source, tmp_path, fake) == 1
    assert not (tmp_path / 'out').exists()
    assert not (tmp_path / 'escaped').exists()


def test_existing_output_is_untouched(source, tmp_path):
    out = tmp_path / 'out'
    out.mkdir()
    (out / 'runs.json').write_text('prior result')
    fake = Fake()
    assert run(source, tmp_path, fake) == 1
    assert (out / 'runs.json').read_text() == 'prior result'
    assert not fake.calls


def test_failed_version_check_does_not_create_job(source, tmp_path):
    fake = Fake(existing=True)
    fake.simulation.wait_for_agent_version = lambda *args: NS(preflight_status='failed')
    assert run(source, tmp_path, fake) == 1
    assert 'create' not in fake.calls and 'run' not in fake.calls
    assert not (tmp_path / 'out').exists()


def test_failed_checks_return_2_after_complete_download(source, tmp_path):
    fake = Fake()
    document = fake.get('job-1')
    document['status']['failed_scenarios'] = 1
    document['receipts'][0]['status'] = 'failed'
    fake.get = lambda id: document
    assert run(source, tmp_path, fake) == 2
    assert (tmp_path / 'out/runs.json').is_file()


def test_errored_scenario_keeps_every_result_and_returns_2(source, tmp_path):
    # One errored scenario must not throw away the others' results.
    fake = Fake()
    document = fake.get('job-1')
    document['receipts'] = [{'scenario_key': 'case-1', 'status': 'passed'},
                            {'scenario_key': 'case-2', 'status': 'errored'}]
    fake.get = lambda id: document
    assert run(source, tmp_path, fake) == 2
    assert (tmp_path / 'out/runs/run-1/case-1/result.json').is_file()
    assert (tmp_path / 'out/runs/run-1/case-2/result.json').is_file()


def test_missing_results_is_not_success(source, tmp_path):
    fake = Fake()
    fake.get = lambda id: {'job': {'job_id': id}, 'status': {'state': 'completed'}}
    assert run(source, tmp_path, fake) == 1
    assert not (tmp_path / 'out').exists()


def test_completed_job_without_scenarios_says_so(source, tmp_path, capsys):
    # A job can finish its build and report completed without running any scenario.
    fake = Fake()
    fake.get = lambda id: {'job': {'job_id': id, 'run_id': 'run-1', 'test_execution_id': None},
                           'status': {'state': 'completed'}, 'receipts': []}
    assert run(source, tmp_path, fake) == 1
    err = capsys.readouterr().err
    assert 'completed without running any scenarios' in err
    assert 'failed at download' not in err
    assert not (tmp_path / 'out').exists()


def test_new_source_gets_new_credentials_before_its_check(source, tmp_path):
    with (source / '.env').open('a') as stream:
        stream.write('NEW_KEY=private-new-value\n')
    fake = Fake(existing=True)
    def check(env, version):
        assert version == 'credential-version'
        return fake.wait_for_agent_version(env, version)
    fake.simulation.wait_for_agent_version = check
    assert run(source, tmp_path, fake, keep_platform_secrets=True) == 0
    assert set(fake.credentials) == {'NEW_KEY'}


def test_publish_failure_leaves_no_completed_output(source, tmp_path, monkeypatch):
    from pathlib import Path
    def fail(*args):
        raise OSError('publish failed')
    monkeypatch.setattr(Path, 'replace', fail)
    assert run(source, tmp_path, Fake()) == 1
    assert not (tmp_path / 'out').exists()
    assert not list(tmp_path.glob('.alk-submit-*'))


def test_unchanged_secret_not_reuploaded(source, tmp_path, capsys):
    fake = Fake(existing=True)
    fake.comparison = {'OPENAI_API_KEY': 'unchanged'}
    assert run(source, tmp_path, fake) == 0
    assert fake.compared_names == {'OPENAI_API_KEY'}
    assert 'set_secret_values' not in fake.calls
    assert 'already exists' not in capsys.readouterr().out


def test_different_secret_prints_exact_replace_message(source, tmp_path, capsys):
    fake = Fake(existing=True)
    assert run(source, tmp_path, fake) == 0
    output = str(capsys.readouterr())
    assert 'OPENAI_API_KEY already exists on environment "agent" with a different value. It will be replaced (creates agent version 17). Use --keep-platform-secrets to keep the stored value.' in output
    assert not any(value in output for value in ['private-provider-key', 'private-fi-key', 'private-repo-fi'])


@pytest.mark.parametrize('interactive,yes,answer,expected', [
    (True, False, 'y', 0), (True, False, '', 2), (True, False, 'n', 2),
    (False, False, None, 2), (True, True, None, 0), (False, True, None, 0),
])
def test_new_secret_on_existing_environment_needs_confirmation(
    source, tmp_path, monkeypatch, capsys, interactive, yes, answer, expected,
):
    fake = Fake(existing=True)
    fake.comparison = {'OPENAI_API_KEY': 'new'}
    prompts = []

    def respond(prompt):
        assert interactive and not yes
        assert 'set_secret_values' not in fake.calls and 'upload_secret_file' not in fake.calls
        prompts.append(prompt)
        return answer

    monkeypatch.setattr(builtins, 'input', respond)
    assert run(source, tmp_path, fake, interactive=interactive, yes=yes, keep_platform_secrets=True) == expected
    assert prompts == ([NEW_SECRET_PROMPT] if interactive and not yes else [])
    assert ('set_secret_values' in fake.calls) == (expected == 0)
    assert ('run' in fake.calls) == (expected == 0)
    if expected == 0:
        assert set(fake.credentials) == {'OPENAI_API_KEY'}
    output = str(capsys.readouterr())
    assert 'already exists' not in output and 'private-provider-key' not in output


def test_new_file_and_value_names_are_confirmed_together_on_rerun(source, tmp_path, monkeypatch, capsys):
    (source / '.env').write_text('GOOGLE_APPLICATION_CREDENTIALS=key.json\nNEW_KEY=private-new-value\n')
    (source / 'key.json').write_bytes(b'\xffbinary')
    fake = Fake(existing=True)
    prompts = []
    monkeypatch.setattr(builtins, 'input', lambda prompt: prompts.append(prompt) or 'n')
    assert run(source, tmp_path, fake, interactive=True, yes=False) == 2
    assert prompts == [NEW_SECRET_PROMPT]
    assert not {'upload_secret_file', 'set_secret_values', 'run'} & set(fake.calls)
    output = str(capsys.readouterr())
    assert 'GOOGLE_APPLICATION_CREDENTIALS, NEW_KEY' in output
    assert 'private-new-value' not in output


def test_unchanged_file_secret_not_reuploaded(source, tmp_path):
    (source / '.env').write_text('GOOGLE_APPLICATION_CREDENTIALS=key.json')
    (source / 'key.json').write_text('private-file-content')
    fake = Fake(existing=True)
    fake.comparison = {'GOOGLE_APPLICATION_CREDENTIALS': 'unchanged'}
    assert run(source, tmp_path, fake) == 0
    assert 'upload_secret_file' not in fake.calls
    assert 'set_secret_values' not in fake.calls


def test_replace_message_shown_before_prompt_and_upload(source, tmp_path, monkeypatch, capsys):
    fake = Fake(existing=True)
    seen = {}

    def answer(prompt):
        seen['before_prompt'] = capsys.readouterr().out
        seen['uploaded_yet'] = 'set_secret_values' in fake.calls
        return 'y'

    monkeypatch.setattr(builtins, 'input', answer)
    assert asyncio.run(module.submit(source=source, out=tmp_path / 'out', name='agent',
                                    count=2, interactive=True, client=fake)) == 0
    assert ('OPENAI_API_KEY already exists on environment "agent" with a different value. '
            'It will be replaced (creates agent version 17).') in seen['before_prompt']
    assert seen['uploaded_yet'] is False


def test_duplicate_environment_names_exit_2_and_list_ids(source, tmp_path, capsys):
    fake = Fake(existing=True)
    fake.simulation.environments.list = lambda: [NS(id='env-1', name='agent'), NS(id='env-2', name='agent')]
    assert run(source, tmp_path, fake) == 2
    error = capsys.readouterr().err
    assert 'Multiple environments' in error and 'agent' in error
    assert 'env-1' in error and 'env-2' in error
    assert not {'upload_sources', 'upload_secret_file', 'create_agent', 'set_secret_values', 'create', 'run'} & set(fake.calls)


def test_rerun_does_not_need_agent_definition(source, tmp_path):
    fake = Fake(existing=True)
    fake.simulation.environments.get = lambda id: NS(overview=NS(agent=None))
    assert run(source, tmp_path, fake) == 0
    assert fake.payload is None
    assert fake.run_version == 'credential-version'


def test_injected_client_works_without_platform_extra(source, tmp_path, monkeypatch):
    original = builtins.__import__
    def no_sdk(name, *args, **kwargs):
        if name == 'fi.platform':
            raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', no_sdk)
    fake = Fake()
    assert run(source, tmp_path, fake) == 0
    assert fake.options.idempotency_key


@pytest.mark.parametrize('status, keep, interactive', [
    ('unchanged', False, False), ('different', True, False), ('different', False, True),
])
def test_no_upload_message_when_secrets_are_kept(source, tmp_path, capsys, monkeypatch, status, keep, interactive):
    fake = Fake(existing=True)
    fake.comparison = {'OPENAI_API_KEY': status}
    monkeypatch.setattr(builtins, 'input', lambda _: '')
    assert asyncio.run(module.submit(source=source, out=tmp_path / 'out', name='agent',
                                    count=2, interactive=interactive, client=fake,
                                    keep_platform_secrets=keep)) == 0
    assert 'set_secret_values' not in fake.calls
    assert 'uploading secrets:' not in capsys.readouterr().out


def test_upload_message_lists_only_selected_secrets(source, tmp_path, capsys):
    with (source / '.env').open('a') as stream:
        stream.write('NEW_KEY=private-new-value\n')
    fake = Fake(existing=True)
    fake.comparison = {'OPENAI_API_KEY': 'unchanged'}
    assert run(source, tmp_path, fake) == 0
    messages = [line for line in capsys.readouterr().out.splitlines() if line.startswith('uploading secrets:')]
    assert len(messages) == 1
    assert messages[0].split(';')[0] == 'uploading secrets: NEW_KEY'
    assert set(fake.credentials) == {'NEW_KEY'}


def test_rerun_waits_for_the_pair_check_then_runs(source, tmp_path, monkeypatch):
    # A new agent version is checked with the environment first; the run answers 409
    # pair_validating (retryable) naming the check job until that check ends.
    fake = Fake(existing=True)
    run_environment, get = fake.run_environment, fake.get
    keys, checked = [], []

    class Validating(Exception):
        status_code = 409
        code = 'pair_validating'
        body = {'error': 'pair_validating', 'retryable': True, 'retry_after': 7195,
                'check': {'job_id': 'check-1', 'deadline_at': '2026-12-01T21:04:28+00:00'}}

    def run_once_validating(id, *, agent_version_id, idempotency_key):
        keys.append(idempotency_key)
        if len(keys) == 1:
            raise Validating('private-provider-key')
        return run_environment(id, agent_version_id=agent_version_id, idempotency_key=idempotency_key)

    def get_with_check(id):
        if id == 'check-1':
            checked.append(id)
            return {'job': {'job_id': id}, 'status': {'state': 'running' if len(checked) < 2 else 'completed'}}
        return get(id)

    fake.run_environment, fake.get = run_once_validating, get_with_check
    fake.simulation.environments.run = run_once_validating
    monkeypatch.setattr(module, 'POLL_INTERVAL', 0)
    assert run(source, tmp_path, fake) == 0
    assert checked == ['check-1', 'check-1']
    assert len(keys) == 2 and keys[0] != keys[1]


@pytest.mark.parametrize('status, code, building', [
    (422, 'version_not_pickable', True),
    (409, 'version_not_pickable', False),
    (422, 'other_error', False),
])
def test_rerun_explains_environment_still_building(source, tmp_path, capsys, status, code, building):
    fake = Fake(existing=True)

    class RunError(Exception):
        status_code = status
    RunError.code = code

    def reject_run(*args, **kwargs):
        raise RunError('private-provider-key')

    fake.simulation.environments.run = reject_run
    assert run(source, tmp_path, fake) == 1
    output = capsys.readouterr()
    if building:
        assert output.err == ('environment agent is still being built on the platform; '
                              'wait for the build to finish, then rerun\n')
    else:
        assert output.err == f'platform submission failed at create_job: {code} (HTTP {status})\n'
    assert 'private-provider-key' not in output.out + output.err
    assert 'create' not in fake.calls and 'get' not in fake.calls
    assert not (tmp_path / 'out').exists()


class NewEnvironmentFake(Fake):
    """The platform's first job on a new environment sets it up and registers its scenarios
    without running them; the run is a second job on that environment."""

    def __init__(self, *, run_receipts=None):
        super().__init__()
        self.created = False
        self.checked_version = 'old'
        self.run_receipts = run_receipts if run_receipts is not None else [
            {'scenario_key': 'case-1', 'status': 'passed'},
            {'scenario_key': 'case-2', 'status': 'failed'},
        ]

    def environments(self):
        return [NS(id='env-1', name='agent')] if self.created else []

    def create(self, **kwargs):
        super().create(**kwargs)
        self.created = True
        return {'job': {'job_id': 'setup-1'}}

    def run_environment(self, id, *, idempotency_key, **picks):
        # A just-set-up environment runs its defaults: the platform refuses picks on an
        # environment that has no pinned versions (an uploaded bundle's).
        assert id == 'env-1' and idempotency_key
        assert picks == {}
        self.calls.append('run')
        self.run_version = None
        return NS(job_id='job-1', environment_id=id)

    def get(self, id):
        self.calls.append(f'get:{id}')
        if id == 'setup-1':
            return {'job': {'job_id': id, 'run_id': 'setup-run', 'test_execution_id': None},
                    'status': {'state': 'completed', 'failed_scenarios': 0},
                    'scenarios': [{'scenario_key': 'case-1', 'status': 'registered'},
                                  {'scenario_key': 'case-2', 'status': 'registered'}],
                    'receipts': []}
        assert id == 'job-1'
        failed = sum(r['status'] != 'passed' for r in self.run_receipts)
        return {'job': {'job_id': id, 'run_id': 'run-1', 'test_execution_id': 'execution-1'},
                'status': {'state': 'completed', 'failed_scenarios': failed},
                'receipts': self.run_receipts}


def test_new_environment_sets_up_then_runs_and_downloads_the_run(source, tmp_path, capsys):
    fake = NewEnvironmentFake()

    assert run(source, tmp_path, fake) == 2

    assert fake.calls == ['upload_sources', 'create', 'get:setup-1', 'run', 'get:job-1', 'download']
    assert fake.run_version is None
    assert 'is set up; its scenarios are now running' in capsys.readouterr().out
    out = tmp_path / 'out'
    assert json.loads((out / 'job.json').read_text())['job_id'] == 'job-1'
    assert [r['scenario_key'] for r in json.loads((out / 'runs.json').read_text())] == ['case-1', 'case-2']
    assert (out / 'runs/run-1/case-2/result.json').is_file()


def test_count_sets_up_the_suite_the_run_executes(source, tmp_path):
    fake = NewEnvironmentFake()

    async def bounded():
        return await asyncio.wait_for(module.submit(
            source=source, out=tmp_path / 'out', name='agent', count=5,
            interactive=False, yes=True, client=fake), timeout=1)

    asyncio.run(bounded())

    assert fake.payload['scenario_count'] == 5
    assert 'run' in fake.calls


def test_a_run_job_that_ran_nothing_is_still_an_error(source, tmp_path, capsys):
    fake = NewEnvironmentFake(run_receipts=[])

    assert run(source, tmp_path, fake) == 1

    assert 'completed without running any scenarios' in capsys.readouterr().err
    assert fake.calls.count('run') == 1
    assert not (tmp_path / 'out').exists()


def test_existing_environment_still_takes_one_job(source, tmp_path):
    fake = Fake(existing=True)
    fake.checked_version = None

    assert run(source, tmp_path, fake) in (0, 2)

    assert fake.calls.count('run') == 1
    assert 'create' not in fake.calls


class BundleEnvironmentFake(Fake):
    """An existing environment created from an uploaded bundle: its default agent version's
    source is the bundle, and its setup job records the code fingerprint it was certified for."""

    def __init__(self, certified_digest, *, comparison=None):
        super().__init__(existing=True)
        self.certified_digest = certified_digest
        self.comparison = comparison if comparison is not None else {'OPENAI_API_KEY': 'unchanged'}

    def versions(self, id):
        assert id == 'env-1'
        self.calls.append('versions')
        return NS(agent=[NS(id='bundle-v1', label='v1', is_default=True,
                            credential_names=['OPENAI_API_KEY'], source={'kind': 'bundle'})])

    def run_environment(self, id, *, idempotency_key, **picks):
        # An uploaded bundle's environment refuses version picks: it runs its defaults.
        assert id == 'env-1' and idempotency_key and picks == {}
        self.calls.append('run')
        self.run_version = None
        return NS(job_id='job-1', environment_id=id)

    def get(self, id):
        if id == 'env-1':
            self.calls.append('get:env-1')
            return {'job': {'job_id': id, 'source': {'kind': 'bundle'},
                            'metadata': {'bundle_source_digest': self.certified_digest}},
                    'status': {'state': 'completed'}, 'receipts': []}
        return super().get(id)


def _fingerprint(source, tmp_path):
    from fi.alk.harness.provision import source_fingerprint
    return source_fingerprint(source, exclude=tmp_path / 'out')


def test_bundle_environment_with_the_same_code_reruns_without_uploading(source, tmp_path):
    fake = BundleEnvironmentFake(_fingerprint(source, tmp_path))

    assert run(source, tmp_path, fake) == 0

    assert 'upload_sources' not in fake.calls
    assert 'create_agent' not in fake.calls
    assert 'set_secret_values' not in fake.calls
    assert fake.calls[-3:] == ['run', 'get', 'download']
    assert (tmp_path / 'out/runs/run-1/case-1/result.json').is_file()


def test_bundle_environment_with_changed_code_stops_before_uploading(source, tmp_path, capsys):
    fake = BundleEnvironmentFake('0' * 64)

    assert run(source, tmp_path, fake) == 2

    err = capsys.readouterr().err
    assert '"agent" was created from a bundle built for different agent code' in err
    assert '--fresh-build' in err and 'new --name' in err
    assert not {'upload_sources', 'create_agent', 'compare', 'set_secret_values', 'run'} & set(fake.calls)
    assert not (tmp_path / 'out').exists()


def test_bundle_environment_with_a_changed_secret_runs_its_new_default(source, tmp_path, capsys):
    fake = BundleEnvironmentFake(_fingerprint(source, tmp_path),
                                 comparison={'OPENAI_API_KEY': 'different'})

    assert run(source, tmp_path, fake) == 0

    assert 'upload_sources' not in fake.calls and 'create_agent' not in fake.calls
    # The new secrets version becomes the default once its check passes; the run takes it.
    assert fake.calls.index('set_secret_values') < fake.calls.index('preflight') < fake.calls.index('run')
    assert fake.checked_version == 'credential-version'
    assert 'creates agent version 2' in capsys.readouterr().out


def test_agent_version_refusal_is_named_and_readable(source, tmp_path, capsys):
    class Refused(Exception):
        status_code = 422
        code = 'agent_change_unsupported'

    fake = Fake(existing=True)

    def refuse(id, *, archive_artifact_id):
        fake.calls.append('create_agent')
        raise Refused('body with private-provider-key')

    fake.create_agent = refuse
    fake.simulation.environments.versions.create_agent = refuse

    assert run(source, tmp_path, fake) == 1

    err = capsys.readouterr().err
    assert 'failed at secrets' not in err
    assert 'agent_version' in err
    assert "doesn't take a new agent version" in err
    assert 'private-provider-key' not in err


def test_a_transient_poll_failure_is_retried(source, tmp_path, monkeypatch):
    fake = Fake()
    answer, failures = fake.get, []

    def flaky(id):
        if len(failures) < 2:
            failures.append(id)
            raise ConnectionError('private-provider-key')
        return answer(id)

    fake.get = flaky
    monkeypatch.setattr(module, 'POLL_INTERVAL', 0.001)
    assert run(source, tmp_path, fake) == 0
    assert len(failures) == 2


@pytest.mark.parametrize('error', [
    type('APIConnectionError', (Exception,), {}),
    type('ServerError', (Exception,), {'status_code': 500}),
    type('ServerError', (Exception,), {'status_code': 503}),
])
def test_poll_retries_sdk_connection_and_server_errors(monkeypatch, error):
    attempts, sleeps = [], []
    terminal = {'status': {'state': 'completed'}}

    def get(job_id):
        attempts.append(job_id)
        if len(attempts) < 3:
            raise error('synthetic failure')
        return terminal

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    assert asyncio.run(module._until_terminal(NS(get=get), 'job-1')) == terminal
    assert attempts == ['job-1'] * 3
    assert sleeps == [module.POLL_INTERVAL, module.POLL_INTERVAL * 2]


@pytest.mark.parametrize('error', [
    *(type('ClientError', (Exception,), {'status_code': status}) for status in [400, 401, 403, 404, 422, 429]),
    RuntimeError, PermissionError,
])
def test_poll_fails_fast_on_client_and_unexpected_errors(monkeypatch, error):
    attempts = []

    def get(job_id):
        attempts.append(job_id)
        raise error('synthetic failure')

    async def sleep(delay):
        pytest.fail('permanent errors must not retry')

    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    with pytest.raises(error):
        asyncio.run(module._until_terminal(NS(get=get), 'job-1'))
    assert attempts == ['job-1']


@pytest.mark.parametrize('interrupt', [KeyboardInterrupt, asyncio.CancelledError])
def test_ctrl_c_while_waiting_names_the_job_and_how_to_fetch_it(source, tmp_path, capsys, interrupt):
    fake = Fake()

    def stopped(id):
        raise interrupt()

    fake.get = stopped
    assert asyncio.run(module.submit(source=source, out=tmp_path / 'out', name='agent', count=2,
                                     interactive=False, yes=True, client=fake)) == 130
    output = capsys.readouterr()
    # The link is shown as soon as the job exists, before any wait.
    assert 'harness-jobs/job-1/' in output.out
    assert 'job job-1 is still running' in output.err
    assert 'jobs.get("job-1")' in output.err
    assert 'private-provider-key' not in output.out + output.err


@pytest.mark.parametrize('interrupt', [KeyboardInterrupt, asyncio.CancelledError])
@pytest.mark.parametrize('existing', [False, True])
def test_ctrl_c_during_pair_check_names_that_job(source, tmp_path, capsys, interrupt, existing):
    fake = Fake(existing=True) if existing else NewEnvironmentFake()

    class Validating(Exception):
        status_code = 409
        code = 'pair_validating'
        body = {'check': {'job_id': 'check-1'}}

    def validating(*args, **kwargs):
        raise Validating('synthetic failure')

    get = fake.get

    def stopped(job_id):
        if job_id == 'check-1':
            raise interrupt()
        return get(job_id)

    fake.get = stopped
    fake.simulation.environments.run = validating
    assert asyncio.run(module.submit(source=source, out=tmp_path / 'out', name='agent', count=2,
                                     interactive=False, yes=True, client=fake)) == 130
    output = capsys.readouterr()
    assert 'harness-jobs/check-1/' in output.out
    assert 'job check-1 is still running' in output.err
    assert 'harness-jobs/check-1/' in output.err
    assert 'jobs.get("check-1")' in output.err


def test_an_unreachable_platform_names_the_host_at_connect(source, tmp_path, monkeypatch, capsys):
    fake = Fake()

    def offline():
        raise ConnectionError('private-provider-key')

    fake.simulation.environments.list = offline
    monkeypatch.setitem(os.environ, 'FI_BASE_URL', 'https://report.example:8443/base')
    assert run(source, tmp_path, fake) == 1
    output = capsys.readouterr().err
    assert 'platform submission failed at connect: could not reach report.example' in output
    assert 'private-provider-key' not in output
    assert fake.calls == []
