"""Submit source to the platform and copy a completed reading into local run layout."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import tarfile
import json
import os
import re
import tempfile
import time
import uuid
from types import SimpleNamespace as NS
from pathlib import Path
import sys
from typing import Any, Literal

from fi.alk import _mode
from . import outbound
from .submit_secrets import SecretPlan, describe, plan_secrets
from .source_files import SOURCE_IGNORED, source_files as _source_files


WAIT_TIMEOUT = 3600.0
POLL_INTERVAL = 5.0
POLL_RETRIES = 3
BUNDLE_UPLOAD_TIMEOUT = 600.0
_ERROR_CODE_PATTERN = re.compile(r'[a-z][a-z0-9_]{0,63}')
_MAX_PLATFORM_MESSAGE_LENGTH = 300


class SubmitError(RuntimeError):
    def __init__(self, step: Literal['connect', 'upload_bundle', 'upload_source', 'secrets', 'agent_version',
                                     'create_job', 'wait', 'download'],
                 message: str | None = None):
        self.step = step
        super().__init__(message or f'platform submission failed at {step}')


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _json(obj: Any) -> Any:
    return obj.model_dump(mode='json') if hasattr(obj, 'model_dump') else obj


@dataclass(frozen=True)
class LocalBundle:
    path: Path
    digest: str
    source_digest: str
    built_at: str
    generator_version: str
    stale: bool


def find_local_bundle(out_root: Path, source: Path) -> LocalBundle | None:
    """Find the frozen V2 output; never substitute an un-certified export."""
    from .provision import source_fingerprint

    path = out_root / 'generic-harness' / 'certified-bundle'
    manifest = path / 'manifest.json'
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text())
        provenance = data['provenance']
        if (data['schema_version'] != 'futureagi.environment-bundle.v2'
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', data['digest'])
                or not re.fullmatch(r'[0-9a-f]{64}', provenance['source_digest'])
                or not provenance['generator_version']):
            return None
        return LocalBundle(path, data['digest'], provenance['source_digest'],
                           datetime.fromtimestamp(manifest.stat().st_mtime, timezone.utc).isoformat(),
                           provenance['generator_version'],
                           provenance['source_digest'] != source_fingerprint(source, exclude=out_root))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _choose_bundle(bundle: LocalBundle | None, *, interactive: bool,
                   use_bundle: bool, fresh_build: bool) -> bool:
    if use_bundle and fresh_build:
        raise SubmitError('upload_source')
    if not bundle or fresh_build:
        return False
    if bundle.stale:
        print('warning: this bundle was certified from different source files (or with an older ALK); '
              're-run harness auto locally to re-certify, or use --fresh-build')
    if use_bundle:
        return True
    if interactive:
        return input(f'Upload the existing bundle (built {bundle.built_at}) or do a fresh build '
                     'on the platform? [B/f] ').strip().lower() in ('', 'b')
    if bundle.stale:
        print('Using a fresh build on the platform because the bundle source fingerprint does not match.')
        return False
    return True


def _upload_bundle(jobs: Any, bundle: LocalBundle, authoring: Path) -> Any:
    """Upload only authoring inputs plus the exact locally certified bundle."""
    try:
        from fi.platform import RequestOptions
    except ImportError:
        # Injected clients also work without the optional SDK.
        from types import SimpleNamespace as RequestOptions

    if not (authoring / 'contract.json').is_file():
        raise SubmitError('upload_bundle')
    ignored = SOURCE_IGNORED | {'outbound-spool', 'telemetry'}
    sealed_files = {record['path'] for record in
                    json.loads((bundle.path / 'manifest.json').read_text()).get('files', [])}
    with tempfile.TemporaryFile(suffix='.tar.gz') as stream:
        with tarfile.open(fileobj=stream, mode='w:gz') as archive:
            for root, target in [(authoring / name, name) for name in
                                 ('contract.json', 'scenarios', 'handlers', 'schema.sql')] + [
                                     (bundle.path, 'environment-bundle')]:
                if not root.exists():
                    continue
                paths = [root, *sorted(root.rglob('*'))] if root.is_dir() else [root]
                # Only links at or below the uploaded folders count; ancestors such as macOS /tmp may be links.
                base = authoring if root.is_relative_to(authoring) else root
                for path in paths:
                    relative = Path(target) / path.relative_to(root) if path != root else Path(target)
                    if any(part in ignored for part in relative.parts):
                        if root == bundle.path and path.relative_to(root).as_posix() in sealed_files:
                            # Removing a sealed input would invalidate the certified digest.
                            raise SubmitError('upload_bundle', 'platform submission failed at upload_bundle: '
                                              'rebuild the bundle without caches or spools')
                        continue
                    if any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(base)):
                        raise SubmitError('upload_bundle')
                    if not path.is_file() or path.name == 'runtime-validation.json':
                        continue
                    archive.add(path, arcname=relative.as_posix(), recursive=False)
        stream.seek(0)
        return jobs.upload_bundle(file=('authoring.tar.gz', stream),
                                  options=RequestOptions(timeout=BUNDLE_UPLOAD_TIMEOUT))


def _upload_sources(jobs: Any, source: Path, excluded: set[Path], name: str) -> Any:
    """Validate the selected tree, then let the SDK read each path with its own context."""
    from .public_material import inspect_public_file

    entries = list(_source_files(source, excluded))
    if not entries:
        raise SubmitError('upload_source')
    for path, relative in entries:
        try:
            inspect_public_file(path)
        except ValueError:
            raise SubmitError('upload_source', 'platform submission failed at upload_source: '
                              f'secret material detected in source file {relative!r}; '
                              'remove it before uploading') from None
    # FileInput accepts Path objects. The SDK's _file_tuple opens, reads and closes
    # one path at a time, so the descriptor count is independent of source file count.
    return jobs.upload_sources(files=[path for path, _ in entries],
                               paths=[relative for _, relative in entries], name=name)


def _version_mismatch(exc: Exception) -> bool:
    return getattr(exc, 'status_code', None) == 409 and getattr(exc, 'code', None) == 'bundle_version_mismatch'


def _report_version_mismatch(exc: Exception) -> None:
    # Render only version-shaped fields, never SDK exception text or response bodies.
    body = getattr(exc, 'body', {})
    # The platform flattens error details into the body; older shapes nest them.
    detail = body.get('details', body.get('detail', body)) if isinstance(body, dict) else {}
    def version(key):
        value = detail.get(key) if isinstance(detail, dict) else None
        if not isinstance(value, str) or len(value) > 1024:
            return 'unknown'
        parts = value.split(',') if key == 'expected' else [value]
        return ', '.join(part.strip() for part in parts) if all(
            re.fullmatch(r'[0-9][0-9A-Za-z.+_-]{0,63}', part.strip()) for part in parts
        ) else 'unknown'
    print(f'Bundle version mismatch: expected {version("expected")}, got {version("got")}; using a fresh build on the platform.')


def _pair_check(exc: Exception) -> str | None:
    """The check job a run waits on (409 pair_validating), else None."""
    body = getattr(exc, 'body', None)
    check = body.get('check') if isinstance(body, dict) else None
    job_id = check.get('job_id') if isinstance(check, dict) else None
    if (getattr(exc, 'status_code', None) == 409 and getattr(exc, 'code', None) == 'pair_validating'
            and isinstance(job_id, str) and re.fullmatch(r'[0-9A-Za-z-]{1,64}', job_id)):
        return job_id
    return None


def _platform_reason(exc: Exception, plan: SecretPlan | None) -> str:
    """The platform's own code and message, or '' when there is nothing safe to show."""
    raw_code = getattr(exc, 'code', None)
    code = raw_code if isinstance(raw_code, str) and _ERROR_CODE_PATTERN.fullmatch(raw_code) else ''
    body = getattr(exc, 'body', None)
    raw_message = body.get('message') if isinstance(body, dict) else None
    message = ''
    if isinstance(raw_message, str):
        declared_secrets = (
            tuple(value for value in plan.values.values() if isinstance(value, str) and value)
            if plan is not None
            else ()
        )
        cleaned = outbound.redact_outbound_text(raw_message, declared_secrets)
        one_line = ' '.join(cleaned.split())
        if not any(secret in cleaned or secret in one_line for secret in declared_secrets):
            message = one_line[:_MAX_PLATFORM_MESSAGE_LENGTH].rstrip()
    text = ': '.join(part for part in (code, message) if part)
    status = getattr(exc, 'status_code', None)
    valid_status = isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599
    if text and valid_status:
        return f'{text} (HTTP {status})'
    if text:
        return text
    if valid_status:
        return f'HTTP {status}'
    return ''


def _bundle_default_version(environments: Any, jobs: Any, env_id: str) -> tuple[Any, str] | None:
    """The default agent version of an environment made from an uploaded bundle, with the code
    fingerprint the bundle was certified for; None for any other environment."""
    versions = environments.versions.list(env_id)
    default = next((v for v in _get(versions, 'agent') or [] if _get(v, 'is_default')), None)
    if default is None:
        return None
    if _get(_get(default, 'source') or {}, 'kind') != 'bundle':
        return None  # a platform-built environment: nothing more to read
    setup_job = _get(jobs.get(env_id), 'job') or {}
    certified = _get(_get(setup_job, 'metadata') or {}, 'bundle_source_digest')
    if not isinstance(certified, str) or not re.fullmatch(r'[0-9a-f]{64}', certified):
        raise SubmitError('agent_version', 'platform submission failed at agent_version: '
                          'the environment does not record the code its bundle was built for')
    return default, certified


async def _until_terminal(jobs: Any, job_id: str) -> dict | None:
    """Poll a job until it ends; None when WAIT_TIMEOUT passes first."""
    deadline = time.monotonic() + WAIT_TIMEOUT
    while True:
        for attempt in range(POLL_RETRIES + 1):
            try:
                document = jobs.get(job_id)
                break
            except Exception as exc:
                # A dropped connection or a 5xx must not abandon a job that keeps running.
                status = getattr(exc, 'status_code', None)
                transient = (isinstance(status, int) and 500 <= status < 600) or (
                    status is None and (isinstance(exc, (ConnectionError, TimeoutError))
                                        or type(exc).__name__ in {'APIConnectionError', 'ConnectError', 'ConnectTimeout'})
                )
                if not transient or attempt == POLL_RETRIES:
                    raise
                await asyncio.sleep(POLL_INTERVAL * 2 ** attempt)
        if document['status']['state'] in {'completed', 'failed', 'canceled', 'cancelled'}:
            return document
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(POLL_INTERVAL, remaining))


def _base_url() -> str:
    return os.environ.get('HARNESS_PLATFORM_URL') or os.environ.get('FI_BASE_URL') or 'https://api.futureagi.com'


def _host() -> str:
    from urllib.parse import urlsplit

    try:
        return urlsplit(_base_url()).hostname or 'the platform'
    except ValueError:
        return 'the platform'


def _job_url(job_id: str) -> str:
    return f'{_base_url().rstrip("/")}/simulate/api/harness-jobs/{job_id}/'


def _component(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', value):
        raise SubmitError('download')
    return value


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def _confirm_secret_upload(names: set[str], name: str, *, existing: bool,
                           interactive: bool, yes: bool) -> bool:
    if not names or yes:
        return True
    listed = ', '.join(sorted(names))
    untouched = 'no secrets were stored' if existing else 'nothing was uploaded'
    if not interactive:
        kind = 'existing' if existing else 'new'
        print(f'--on platform would upload these secrets for {kind} environment "{name}": {listed}. '
              f'Pass --yes to confirm; {untouched}.', file=sys.stderr)
        return False
    print(f'These secrets from your .env will be stored on Future AGI: {listed}')
    if input(f'Upload these secrets to Future AGI for environment "{name}"? [y/N] ').strip().lower() != 'y':
        print(f'Platform submission cancelled; {untouched}.', file=sys.stderr)
        return False
    return True


def _download(client: Any, document: dict, out: Path) -> None:
    job = document['job']
    receipts = document['receipts']
    run_id = _component(job['run_id'])
    if not isinstance(receipts, list) or not receipts:
        raise SubmitError('download')
    run_name = run_id if run_id.startswith('run-') else f'run-{run_id}'
    root = out / 'runs' / run_name
    cases = {}
    for receipt in receipts:
        scenario = _component(receipt['scenario_key'])
        cases[scenario] = {'result': dict(receipt, scenario=scenario,
                                        passed=receipt['status'] == 'passed'),
                           'transcripts': [], 'calls': []}
    # The job's registrations bind call ids to scenario keys; call detail also carries
    # source_scenario_key. Never associate multiple scenarios by response ordering.
    call_scenarios = {row['call_execution_id']: row['scenario_key']
                      for row in document.get('scenarios', []) if row.get('call_execution_id')}
    for call in client.simulation.executions.list_calls(job['test_execution_id']):
        call_id = _component(_get(call, 'id'))
        detail = client.simulation.calls.get(call_id)
        _write(out / 'transcripts' / f'{call_id}.json', detail)
        scenario = (call_scenarios.get(call_id) or _get(detail, 'source_scenario_key')
                    or _get(detail, 'scenario_key') or _get(call, 'source_scenario_key')
                    or _get(call, 'scenario_key'))
        if scenario is None and len(cases) == 1:
            scenario = next(iter(cases))
        if scenario not in cases:
            continue  # Keep unmatched raw calls without attributing them to the wrong case.
        case = cases[scenario]
        transcript = _get(detail, 'transcript') or _get(detail, 'transcripts') or ''
        if isinstance(transcript, list):
            transcript = '\n'.join(
                f"{_get(turn, 'speaker_role') or _get(turn, 'role') or _get(turn, 'speaker') or 'unknown'}: "
                f"{_get(turn, 'content') or _get(turn, 'text') or ''}" for turn in transcript)
        if transcript:
            case['transcripts'].append(transcript)
        case['calls'].extend(_get(detail, 'function_calls') or _get(detail, 'tool_calls') or [])
    results = []
    for scenario, case in cases.items():
        folder = root / scenario
        result = case['result']
        result.setdefault('checkpoints', result.get('sub_goals') or [])
        transcript = '\n\n'.join(case['transcripts']) or result.get('transcript') or ''
        result['transcript'] = transcript
        _write(folder / 'result.json', result)
        (folder / 'transcript.txt').write_text(transcript, encoding='utf-8')
        _write(folder / 'calls.json', case['calls'])
        results.append(result)
    _write(root / 'run.json', {'run_id': run_name, 'aborted': None, 'receipts': receipts,
                              'scenarios': len(results),
                              'passed': sum(one['passed'] for one in results),
                              'results': results})
    _write(out / 'runs.json', results)
    _write(out / 'job.json', job)


async def submit(*, source: Path, out: Path, name: str, count: int,
                 client: Any | None = None, interactive: bool,
                 keep_platform_secrets: bool = False, yes: bool = False,
                 use_bundle: bool = False, fresh_build: bool = False) -> int:
    owned = client is None
    step = 'upload_source'
    job_id = None
    plan: SecretPlan | None = None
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
        bundle = find_local_bundle(out, source)
        reuse_output = (out / 'contract.json').is_file() and (out / 'generic-harness/certified-bundle').is_dir()
        if out.is_symlink() or (out.exists() and (not out.is_dir() or (any(out.iterdir()) and not reuse_output))):
            raise SubmitError('download')
        _load_connection_env(source)
        plan = plan_secrets(source, os.environ)
        jobs = client.simulation.jobs
        environments = client.simulation.environments
        step = 'connect'
        try:
            listed = environments.list()
        except Exception as exc:
            if isinstance(exc, OSError) or type(exc).__name__ in {'APIConnectionError', 'ConnectError', 'ConnectTimeout'}:
                raise SubmitError(step, f'platform submission failed at {step}: could not reach {_host()}') from None
            raise
        step = 'secrets'
        matches = [env for env in listed if _get(env, 'name') == name]
        if len(matches) > 1:
            ids = ', '.join(str(_get(env, 'id')) for env in matches)
            print(f'Multiple environments named "{name}" found: {ids}. '
                  'Use a unique environment name.', file=sys.stderr)
            return 2
        existing = matches[0] if matches else None
        bundle_default = None
        if existing:
            # An environment made from an uploaded bundle takes no new agent source: it reruns as
            # it is, and only for the agent code its bundle was certified for.
            step = 'agent_version'
            bundle_default = _bundle_default_version(environments, jobs, _get(existing, 'id'))
            if bundle_default is not None:
                from .provision import source_fingerprint

                certified = bundle_default[1]
                if certified != source_fingerprint(source, exclude=out):
                    print(f'"{name}" was created from a bundle built for different agent code. '
                          'Rebuild the bundle locally and use a new --name, or use --fresh-build '
                          'with a new --name so the platform builds it.', file=sys.stderr)
                    return 2
        names = set(plan.values) | set(plan.files)
        if not existing:
            # A new environment takes every declared secret: ask once, before the first upload.
            if not _confirm_secret_upload(names, name, existing=False, interactive=interactive, yes=yes):
                return 2
        source_id = None
        if bundle_default is None:
            step = 'upload_source'
            excluded = {p.resolve() for p in plan.files.values()}
            if out.resolve().is_relative_to(source):
                excluded.add(out.resolve())
            uploaded = _upload_sources(jobs, source, excluded, name)
            source_id = _get(uploaded, 'source_id')
            if not source_id:
                raise SubmitError(step)
        job_source = {'kind': 'archive', 'archive_artifact_id': source_id}
        selected = not existing and _choose_bundle(
            bundle, interactive=interactive, use_bundle=use_bundle, fresh_build=fresh_build)
        if selected:
            step = 'upload_bundle'
            uploaded_bundle = _upload_bundle(jobs, bundle, out)
            bundle_id = _get(uploaded_bundle, 'bundle_artifact_id')
            if not bundle_id:
                raise SubmitError(step)
            job_source.update(kind='bundle', bundle_artifact_id=bundle_id)
        step = 'secrets'
        metadata = {'agent_name': name}
        next_version = None
        if existing:
            env_id = _get(existing, 'id')
            if bundle_default is not None:
                version = NS(agent_version=bundle_default[0])
            else:
                # Bind the fresh source to a version so kept secrets remain server-side.
                step = 'agent_version'
                try:
                    version = environments.versions.create_agent(env_id, archive_artifact_id=source_id)
                except Exception as exc:
                    if getattr(exc, 'code', None) == 'agent_change_unsupported':
                        raise SubmitError(step, f'platform submission failed at {step}: environment '
                                          f"{name} doesn't take a new agent version from uploaded "
                                          'code; use a new --name') from None
                    raise
                step = 'secrets'
            version_id = _get(_get(version, 'agent_version'), 'id')
            number = re.fullmatch(r'v([0-9]+)', _get(_get(version, 'agent_version'), 'label', '') or '')
            # A replacement adds one version on top of the source version just created.
            next_version = int(number[1]) + 1 if number else None
        comparison = {}
        if existing:
            candidates = dict(plan.values)
            # Text credentials compare against their file contents, never their local path.
            # Binary files cannot be represented by this JSON string endpoint.
            binary_files = set()
            for alias, path in plan.files.items():
                try:
                    candidates[alias] = path.read_bytes().decode('utf-8')
                except UnicodeDecodeError:
                    binary_files.add(alias)
            if candidates:
                comparison = _json(environments.secrets.compare(env_id, values=candidates))
                if not isinstance(comparison, dict) or any(
                    comparison.get(alias) not in {'new', 'unchanged', 'different'} for alias in candidates
                ):
                    raise SubmitError(step)
            if binary_files:
                versions = environments.versions.list(env_id)
                current = next(v for v in _get(versions, 'agent') if _get(v, 'is_default'))
                stored = set(_get(current, 'credential_names') or [])
                comparison.update({alias: 'different' if alias in stored else 'new' for alias in binary_files})
            new_names = {alias for alias in names if comparison.get(alias) == 'new'}
            if not _confirm_secret_upload(new_names, name, existing=True, interactive=interactive, yes=yes):
                return 2
        values, file_refs = {}, {}
        for alias in sorted(set(plan.values) | set(plan.files)):
            status = comparison.get(alias, 'new')
            if status == 'unchanged':
                continue
            if status == 'different':
                if keep_platform_secrets:
                    continue
                if next_version is None:
                    raise SubmitError(step)
                print(f'{alias} already exists on environment "{name}" with a different value. '
                      f'It will be replaced (creates agent version {next_version}). '
                      'Use --keep-platform-secrets to keep the stored value.')
                if interactive and input(f'Replace {alias}? [y/N] ').strip().lower() != 'y':
                    continue
            if alias in plan.files:
                with plan.files[alias].open('rb') as stream:
                    result = jobs.upload_secret_file(file=stream, environment_name=alias)
                file_refs[alias] = _json(_get(result, 'secret_ref'))
            else:
                values[alias] = plan.values[alias]
        uploaded_names = set(values) | set(file_refs)
        skipped = sorted(set(plan.skipped) | ((set(plan.values) | set(plan.files)) - uploaded_names))
        print(describe(SecretPlan(values, {alias: plan.files[alias] for alias in file_refs}, skipped)))
        if existing:
            if values or file_refs:
                version = jobs.set_secret_values(environment_id=env_id, environment_values=values,
                                                 files=list(file_refs.values()))
                version_id = _get(_get(version, 'agent_version'), 'id')
            if not version_id:
                raise SubmitError(step)
            checked = client.simulation.wait_for_agent_version(env_id, version_id)
            if _get(checked, 'preflight_status') != 'passed':
                raise SubmitError(step)
        step = 'create_job'

        async def start_run(env_id, version_id=None):
            nonlocal job_id
            # Without a version the environment runs its defaults.
            picks = {'agent_version_id': version_id} if version_id else {}

            def run_environment():
                try:
                    return environments.run(env_id, idempotency_key=uuid.uuid4().hex, **picks)
                except Exception as exc:
                    if (getattr(exc, 'status_code', None) == 422
                            and getattr(exc, 'code', None) == 'version_not_pickable'):
                        raise SubmitError(
                            'create_job', f'environment {name} is still being built on the platform; '
                            'wait for the build to finish, then rerun') from None
                    raise
            try:
                created = run_environment()
            except Exception as exc:
                check = _pair_check(exc)
                if not check:
                    raise
                # A new agent version is checked with the environment before it can run.
                job_id = check
                print(f'Waiting for the platform to check this agent version with the environment '
                      f'(job {check}): {_job_url(check)}', flush=True)
                if await _until_terminal(jobs, check) is None:
                    raise SubmitError('create_job')
                created = run_environment()
            started = _component(_get(created, 'job_id'))
            print(f'Platform job {started}: {_job_url(started)}', flush=True)
            return started

        if existing:
            # An uploaded bundle's environment refuses version picks: its new default is run.
            job_id = await start_run(env_id, None if bundle_default is not None else version_id)
        else:
            payload = dict(agent={'connector': 'auto', 'secret_refs': file_refs},
                           artifacts={'level': 'full'}, source=job_source,
                           scenario_count=count, metadata=metadata,
                           credential_values=values)
            try:
                from fi.platform import RequestOptions
            except ImportError:
                # Injected clients can run without the optional platform SDK installed.
                # An owned client has already required that import above.
                from types import SimpleNamespace as RequestOptions

            # The platform requires a distinct Idempotency-Key for each distinct body.
            def create_job():
                return jobs.create(**payload, options=RequestOptions(idempotency_key=uuid.uuid4().hex))
            try:
                created = create_job()
            except Exception as exc:
                if not selected or not _version_mismatch(exc):
                    raise
                _report_version_mismatch(exc)
                selected = False
                payload['source'] = {'kind': 'archive', 'archive_artifact_id': source_id}
                created = create_job()
            job_id = _component(created['job']['job_id'])
            print(f'Platform job {job_id}: {_job_url(job_id)}', flush=True)
        step = 'wait'
        document = await _until_terminal(jobs, job_id)
        if document is None:
            raise SubmitError(step)
        if document['status']['state'] != 'completed':
            raise SubmitError(step)
        if not existing and not document.get('receipts') and document.get('scenarios'):
            # A new environment's first job only sets it up and registers its scenarios; they
            # run as a second job on that environment, exactly as a rerun does.
            print(f'Environment "{name}" is set up; its scenarios are now running.')
            step = 'create_job'
            created_env = next((env for env in environments.list() if _get(env, 'name') == name), None)
            if created_env is None:
                raise SubmitError(step)
            # Its defaults are what was just set up; an uploaded bundle's environment has no
            # pinned versions, so the platform refuses any pick on it.
            job_id = await start_run(_get(created_env, 'id'))
            step = 'wait'
            document = await _until_terminal(jobs, job_id)
            if document is None or document['status']['state'] != 'completed':
                raise SubmitError(step)
        if not document.get('receipts'):
            raise SubmitError(step, 'the platform job completed without running any scenarios')
        step = 'download'
        if reuse_output:
            out = out / 'platform-runs' / job_id
        from .sessions import record_run

        url = _job_url(job_id)
        bundle_digest = bundle.digest if selected else _get(_get(document.get('job', {}), 'metadata', {}), 'bundle_digest')
        if not isinstance(bundle_digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', bundle_digest):
            bundle_digest = None
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.alk-submit-', dir=out.parent) as temporary:
            staged = Path(temporary) / 'results'
            if _mode.current().telemetry is not _mode.Telemetry.OFF:
                _download(client, document, staged)
            record_run(staged, identifier=out.name, name=name, source=source, where='platform',
                       stage='completed', bundle_digest=bundle_digest,
                       job_id=job_id, url=url)
            # Publish results and provenance together; preserve any existing reading.
            staged.replace(out)
        print(f'Platform run: {url} · local record: {out}')
        errored = any(r.get('status') == 'errored' for r in document['receipts'])
        return 2 if document['status'].get('failed_scenarios') or errored else 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        if not job_id:
            raise
        print(f'\njob {job_id} is still running on the platform: {_job_url(job_id)}\n'
              f'fetch it later with fi.platform: Client().simulation.jobs.get("{job_id}")', file=sys.stderr)
        return 130
    except Exception as exc:
        if isinstance(exc, SubmitError):
            failure = exc
        else:
            reason = _platform_reason(exc, plan)
            failure = SubmitError(step, f'platform submission failed at {step}: {reason}' if reason else None)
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
