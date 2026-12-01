"""Submit source to the platform and copy a completed reading into local run layout."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
import re
import tempfile
import time
from pathlib import Path
import sys
from typing import Any, Literal

from fi.alk import _mode
from .submit_secrets import describe, plan_secrets


WAIT_TIMEOUT = 3600.0
POLL_INTERVAL = 5.0


class SubmitError(RuntimeError):
    def __init__(self, step: Literal['upload_source', 'secrets', 'create_job', 'wait', 'download']):
        self.step = step
        super().__init__(f'platform submission failed at {step}')


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _json(obj: Any) -> Any:
    return obj.model_dump(mode='json') if hasattr(obj, 'model_dump') else obj


def _source_files(source: Path, excluded: set[Path]):
    from .backends.files import secret_text

    ignored = {'.git', '.venv', 'node_modules', '__pycache__', '.pytest_cache',
               'environment-bundle', 'runs', 'generic-harness'}
    for root, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in ignored and not (Path(root) / d).is_symlink())
        for name in sorted(files):
            path = Path(root) / name
            relative = path.relative_to(source).as_posix()
            if (path.is_symlink() or path.resolve() in excluded or secret_text(relative)
                    or name == 'runtime-validation.json'):
                continue
            yield path, relative


def _component(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', value):
        raise SubmitError('download')
    return value


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def _download(client: Any, document: dict, out: Path) -> None:
    job = document['job']
    receipts = document['receipts']
    run_id = _component(job['run_id'])
    if not isinstance(receipts, list) or not receipts:
        raise SubmitError('download')
    run_name = run_id if run_id.startswith('run-') else f'run-{run_id}'
    root = out / 'runs' / run_name
    for receipt in receipts:
        _write(root / _component(receipt['scenario_key']) / 'result.json', receipt)
    for call in client.simulation.executions.list_calls(job['test_execution_id']):
        call_id = _component(_get(call, 'id'))
        detail = client.simulation.calls.get(call_id)
        _write(out / 'transcripts' / f'{call_id}.json', detail)
    _write(root / 'run.json', {'run_id': run_name, 'aborted': None, 'receipts': receipts})
    _write(out / 'runs.json', receipts)
    _write(out / 'job.json', job)


async def submit(*, source: Path, out: Path, name: str, count: int,
                 client: Any | None = None, interactive: bool,
                 keep_platform_secrets: bool = False) -> int:
    owned = client is None
    step = 'upload_source'
    job_id = None
    try:
        if owned:
            try:
                from fi.platform import Client
            except ImportError:
                print('install agent-learning-kit[platform] to use --on platform', file=sys.stderr)
                return 2
            excluded = set(os.environ.get('ALK_REPOSITORY_ENV_NAMES', '').split(','))
            def key(names):
                return next((os.environ[n] for n in names if n not in excluded and os.environ.get(n)), None)
            client = Client(api_key=key(_mode.PLATFORM_KEY_NAMES[::2]),
                            secret_key=key(_mode.PLATFORM_KEY_NAMES[1::2]),
                            base_url=os.environ.get('HARNESS_PLATFORM_URL') or os.environ.get('FI_BASE_URL'))

        from .cli import _load_connection_env

        source = source.expanduser().resolve()
        out = out.expanduser().absolute()
        if not source.is_dir() or count < 1 or not name.strip():
            raise SubmitError(step)
        if out.is_symlink() or (out.exists() and (not out.is_dir() or any(out.iterdir()))):
            raise SubmitError('download')
        _load_connection_env(source)
        plan = plan_secrets(source, os.environ)
        print(describe(plan))
        jobs = client.simulation.jobs
        with ExitStack() as stack:
            entries = list(_source_files(source, {p.resolve() for p in plan.files.values()}))
            if not entries:
                raise SubmitError(step)
            uploaded = jobs.upload_sources(
                files=[stack.enter_context(p.open('rb')) for p, _ in entries],
                paths=[relative for _, relative in entries], name=name)
        source_id = _get(uploaded, 'source_id')
        if not source_id:
            raise SubmitError(step)
        step = 'secrets'
        environments = client.simulation.environments
        matches = [env for env in environments.list() if _get(env, 'name') == name]
        if len(matches) > 1:
            raise SubmitError('secrets')
        existing = matches[0] if matches else None
        stored = set()
        if existing:
            env_id = _get(existing, 'id')
            versions = environments.versions.list(env_id)
            current = next(v for v in _get(versions, 'agent') if _get(v, 'is_default'))
            stored = set(_get(current, 'credential_names') or [])
        values, file_refs = {}, {}
        for alias in sorted(set(plan.values) | set(plan.files)):
            if alias in stored:
                if keep_platform_secrets:
                    continue
                print(f'{alias} already exists on environment "{name}"; it will be replaced '
                      '(creates a new agent version). Use --keep-platform-secrets to keep the stored value.')
                if interactive and input('Replace? [y/N] ').strip().lower() != 'y':
                    continue
            if alias in plan.files:
                with plan.files[alias].open('rb') as stream:
                    result = jobs.upload_secret_file(file=stream, environment_name=alias)
                file_refs[alias] = _json(_get(result, 'secret_ref'))
            else:
                values[alias] = plan.values[alias]
        metadata = {'agent_name': name}
        if existing:
            # Bind the fresh source to a version so kept secrets remain server-side.
            detail = environments.get(env_id)
            metadata['agent_definition_id'] = _get(_get(_get(detail, 'overview'), 'agent'), 'id')
            version = environments.versions.create_agent(env_id, archive_artifact_id=source_id)
            version_id = _get(_get(version, 'agent_version'), 'id')
            if values or file_refs:
                version = jobs.set_secret_values(environment_id=env_id, environment_values=values,
                                                 files=list(file_refs.values()))
                version_id = _get(_get(version, 'agent_version'), 'id')
            checked = client.simulation.wait_for_agent_version(env_id, version_id)
            if _get(checked, 'preflight_status') != 'passed':
                raise SubmitError(step)
            metadata['agent_version_id'] = version_id
        step = 'create_job'
        created = jobs.create(agent={'connector': 'auto', 'secret_refs': file_refs if not existing else {}},
                              artifacts={'level': 'full'},
                              source={'kind': 'archive', 'archive_artifact_id': source_id},
                              scenario_count=count, metadata=metadata,
                              credential_values=values if not existing else {})
        job_id = _component(created['job']['job_id'])
        step = 'wait'
        deadline = time.monotonic() + WAIT_TIMEOUT
        while True:
            document = jobs.get(job_id)
            if document['status']['state'] in {'completed', 'failed', 'canceled', 'cancelled'}:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SubmitError(step)
            await asyncio.sleep(min(POLL_INTERVAL, remaining))
        if document['status']['state'] != 'completed':
            raise SubmitError(step)
        if any(r.get('status') == 'errored' for r in document.get('receipts', [])):
            raise SubmitError(step)
        step = 'download'
        if _mode.current().telemetry is not _mode.Telemetry.OFF:
            out.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.alk-submit-', dir=out.parent) as temporary:
                staged = Path(temporary) / 'results'
                _download(client, document, staged)
                # Rename on the same filesystem publishes the complete reading at once.
                # An existing nonempty output (including a concurrent writer) is never replaced.
                staged.replace(out)
        return 2 if document['status'].get('failed_scenarios') else 0
    except Exception as exc:
        failure = exc if isinstance(exc, SubmitError) else SubmitError(step)
        suffix = f' (job {job_id})' if job_id else ''
        # SDK exceptions can include request bodies and echoed credentials: never render them.
        print(f'{failure}{suffix}', file=sys.stderr)
        return 1
    finally:
        if owned and client is not None:
            try:
                client.close()
            except Exception:
                pass
