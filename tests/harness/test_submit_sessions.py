# ruff: noqa: F401, F811  -- pytest fixtures are imported from sibling test modules and injected by name
import asyncio
import json
from pathlib import Path

import pytest

from fi.alk.harness import cli, sessions
from fi.alk.harness.executor import HarnessExecutor
from test_submit import Fake, clean_env, source, run
from test_submit_bundle import BundleFake, bundle
from test_auto_certified_lane import auto_args, status_for


@pytest.mark.parametrize('command', [['sessions'], ['sessions', 'list'], ['list']])
def test_list_shows_local_and_platform_runs_tagged(tmp_path, capsys, command):
    base = tmp_path / 'sessions'
    local = sessions.create(agent='local-agent', base=base)
    platform = sessions.create(agent='remote-agent', base=base)
    platform.where = 'platform'
    platform.bundle_digest = 'sha256:' + 'a' * 64
    platform.job_id = 'job-1'
    platform.url = 'https://example.test/simulate/api/harness-jobs/job-1/'
    sessions.save(platform)
    assert cli.main([*command, '--out', str(base)]) == 0
    output = capsys.readouterr().out
    assert '[local]' in output and '[platform]' in output
    assert local.id in output and platform.id in output
    assert platform.bundle_digest in output and platform.url in output and platform.job_id in output
    restored = sessions.load(platform.id, base)
    assert restored.where == 'platform' and restored.bundle_digest == platform.bundle_digest
    assert restored.job_id == platform.job_id and restored.url == platform.url
    assert sessions.load(local.id, base).where == 'local'


def test_platform_submission_records_provenance(source, tmp_path, bundle, monkeypatch, capsys):
    monkeypatch.setenv('FI_BASE_URL', 'https://example.test')
    assert run(source, tmp_path, BundleFake()) == 0
    record = json.loads((bundle / 'platform-runs/job-1/session.json').read_text())
    assert record['where'] == 'platform'
    assert record['bundle_digest'] == 'sha256:' + 'a' * 64
    assert record['job_id'] == 'job-1'
    assert record['url'] == 'https://example.test/simulate/api/harness-jobs/job-1/'
    assert cli.main(['sessions', '--out', str(tmp_path)]) == 0
    assert '[platform]' in capsys.readouterr().out


def test_local_certified_run_records_digest(auto_args, monkeypatch):
    async def execute(self, job, **kwargs):
        frozen = kwargs['output'] / 'generic-harness/certified-bundle'
        frozen.mkdir(parents=True)
        (frozen / 'manifest.json').write_text(json.dumps({
            'schema_version': 'futureagi.environment-bundle.v2', 'digest': 'sha256:' + 'b' * 64}))
        return status_for(job)
    monkeypatch.setattr(HarnessExecutor, 'run', execute)
    monkeypatch.setenv('ALK_HANDLER_ISOLATION', 'process')
    assert asyncio.run(cli._auto(auto_args)) == 0
    record = json.loads((Path(auto_args.out) / 'session.json').read_text())
    assert record['where'] == 'local' and record['bundle_digest'] == 'sha256:' + 'b' * 64
    assert record['job_id'] is None and record['url'] is None


def test_old_session_defaults_to_local(tmp_path):
    path = tmp_path / 'old'
    path.mkdir()
    (path / 'session.json').write_text('{"agent": "old"}')
    record = sessions.load('old', tmp_path)
    assert record.where == 'local' and record.bundle_digest is None


def test_platform_telemetry_off_keeps_session_only(source, tmp_path, monkeypatch):
    monkeypatch.setenv('ALK_TELEMETRY', 'off')
    assert run(source, tmp_path, Fake()) == 0
    assert {p.name for p in (tmp_path / 'out').iterdir()} == {'session.json'}
    assert sessions.load('out', tmp_path).where == 'platform'


def test_fresh_platform_run_records_returned_bundle_digest(source, tmp_path):
    fake = Fake()
    document = fake.get('job-1')
    document['job']['metadata'] = {'bundle_digest': 'sha256:' + 'c' * 64}
    fake.get = lambda id: document
    assert run(source, tmp_path, fake) == 0
    assert sessions.load('out', tmp_path).bundle_digest == 'sha256:' + 'c' * 64
