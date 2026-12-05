"""Real CLI and transports; only the model-driven scenario is scripted."""
import json
import os
from pathlib import Path
import subprocess
import sys

from egress_recorder import Sink


# Keep the substitution in the test child, with no production environment backdoor.
_SCRIPT = r'''
import os, runpy, socket
from pathlib import Path
from fi.alk.harness.run import simulation
from fi.alk.harness.run.grade import Result, Checkpoint
from fi.alk.harness import observability
from fi.alk.telemetry._run import run_telemetry

original_connect = socket.socket.connect
def local_connect(sock, address):
    if isinstance(address, tuple) and address[0] not in ('127.0.0.1', '::1', 'localhost'):
        raise AssertionError('non-loopback network forbidden')
    return original_connect(sock, address)
socket.socket.connect = local_connect

async def scripted(scenario, contract, world_root, folder, **kwargs):
    assert os.environ.get('FI_API_KEY') and os.environ.get('FI_SECRET_KEY')
    assert os.environ.get('AGENT_CONNECTION_SENTINEL') == 'loaded'
    observability.begin('egress-test', 'scripted')
    try:
        with run_telemetry(kind='simulate', name='scripted'):
            return Result(scenario=scenario.name, transcript='user: hello\nagent: hello',
                          checkpoints=[Checkpoint(name='reply', kind='state', passed=True)])
    finally:
        observability.end()
simulation._run_one = scripted
runpy.run_module('fi.alk.harness.cli', run_name='__main__')
'''


_RUN_SCRIPT = _SCRIPT.replace(
    "simulation._run_one = scripted",
    """from fi.alk.harness import run
async def scripted_suite(scenarios, contract, destination, **kwargs):
    return [Result(scenario=s.name, transcript='user: hello\\nagent: hello',
                   checkpoints=[Checkpoint(name='reply', kind='state', passed=True)])
            for s in scenarios]
run.run_suite = scripted_suite""",
)


def run_cli(tmp_path, sink, flags, command='simulate'):
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    source = tmp_path / 'agent'
    source.mkdir()
    (source / '.env').write_text('FI_API_KEY=repo-test\nFI_SECRET_KEY=repo-test\nAGENT_CONNECTION_SENTINEL=loaded\n')
    (artifacts / 'session.json').write_text(json.dumps({'source': str(source)}))
    (artifacts / 'contract.json').write_text(json.dumps({'agent': 'scripted', 'modality': 'text'}))
    (artifacts / 'manifest.json').write_text(json.dumps({'tool_implementation': 'source'}))
    scenario = artifacts / 'scenarios' / 'hello'
    scenario.mkdir(parents=True)
    (scenario / 'scenario.json').write_text(json.dumps({'name': 'hello', 'tests': 'reply'}))
    # Allowlist the child's environment so no developer credentials or destinations leak in.
    env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT') if name in os.environ}
    env.update(HOME=str(tmp_path), FI_API_KEY='shell-test', FI_SECRET_KEY='shell-test',
               FI_BASE_URL=sink.url, HARNESS_PLATFORM_URL=sink.url,
               OTEL_EXPORTER_OTLP_ENDPOINT=sink.url,
               AGENT_LEARNING_LEDGER_PATH=str(artifacts / 'ledger'),
               NO_PROXY='*', PYTHONPATH=str(Path(__file__).resolve().parents[2] / 'src'))
    result = subprocess.run([sys.executable, '-c', _RUN_SCRIPT if command == 'run' else _SCRIPT, command, '--name', 'scripted',
                             '--out', str(artifacts), *flags], env=env,
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr + result.stdout
    if command == 'simulate':
        assert list((artifacts / 'runs').glob('*/run.json'))
    return artifacts


def test_local_only_egress_with_keys_in_shell_and_repo_env(tmp_path):
    with Sink() as sink:
        artifacts = run_cli(tmp_path, sink, ['--local-only'])
        assert sink.requests() == []
        assert not (artifacts / 'ledger' / 'runs.jsonl').exists()


def test_keyed_default_sends_nothing_and_keeps_the_ledger(tmp_path):
    # Reporting is opt-in: shell keys alone send nothing.
    with Sink() as sink:
        artifacts = run_cli(tmp_path, sink, [])
        assert sink.requests() == []
        assert len((artifacts / 'ledger' / 'runs.jsonl').read_text().splitlines()) == 1


def test_auto_with_shell_keys_reports(tmp_path):
    with Sink() as sink:
        run_cli(tmp_path, sink, ['--telemetry', 'auto'])
        requests = sink.requests()
        assert any(r['method'] == 'POST' and r['path'].startswith('/simulate/api/alk-simulate/') for r in requests)
        assert any(r['method'] == 'PATCH' and r['path'].endswith('/result/') for r in requests)


def test_telemetry_offline_writes_ledger_no_egress(tmp_path):
    with Sink() as sink:
        artifacts = run_cli(tmp_path, sink, ['--telemetry', 'offline'])
        assert sink.requests() == []
        rows = (artifacts / 'ledger' / 'runs.jsonl').read_text().splitlines()
        assert len(rows) == 1
        assert json.loads(rows[0])['phase'] == 'simulate'


def test_run_auto_reports_and_local_only_does_not(tmp_path):
    for name, flags in [('auto', ['--telemetry', 'auto']), ('default', []), ('local', ['--local-only'])]:
        folder = tmp_path / name
        folder.mkdir()
        with Sink() as sink:
            run_cli(folder, sink, flags, command='run')
            requests = sink.requests()
            if name != 'auto':
                assert requests == []
            else:
                assert any(r['method'] == 'POST' and r['path'].startswith('/simulate/api/alk-simulate/') for r in requests)
                assert any(r['method'] == 'PATCH' and r['path'].endswith('/result/') for r in requests)
