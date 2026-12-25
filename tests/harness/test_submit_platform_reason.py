# ruff: noqa: F401, F811  -- pytest fixtures are imported from sibling test modules and injected by name
from types import SimpleNamespace as NS

import pytest

from fi.alk.harness import submit as module
from fi.alk.harness.submit_secrets import SecretPlan
from test_submit import Fake, clean_env, run, source


class PlatformError(Exception):
    def __init__(
        self,
        text: str = '',
        *,
        code: object = None,
        status_code: object = None,
        body: object = None,
        headers: object = None,
        response: object = None,
    ) -> None:
        super().__init__(text)
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        if body is not None:
            self.body = body
        if headers is not None:
            self.headers = headers
        if response is not None:
            self.response = response


def _empty_plan() -> SecretPlan:
    return SecretPlan(values={}, files={}, skipped=[])


def test_platform_reason_formats_code_message_and_status():
    error = PlatformError(
        'raw-sdk-secret-text',
        code='sandbox_ttl_unconfigured',
        status_code=400,
        body={'message': 'sandbox provider maximum lifetime is not configured'},
    )
    reason = module._platform_reason(error, _empty_plan())
    assert reason == 'sandbox_ttl_unconfigured: sandbox provider maximum lifetime is not configured (HTTP 400)'
    assert 'raw-sdk-secret-text' not in reason


@pytest.mark.parametrize('code', ['a', 'a' + 'b' * 63, 'invalid_request_400', 'x0_1'])
def test_platform_reason_accepts_valid_error_codes(code):
    error = PlatformError(code=code, status_code=400)
    assert module._platform_reason(error, _empty_plan()) == f'{code} (HTTP 400)'


@pytest.mark.parametrize('bad_code', [
    '',
    'Upper_case',
    '0_starts_with_digit',
    '_starts_with_underscore',
    'has-hyphen',
    'has space',
    'a' * 65,
    'trailing_newline\n',
    'two\nlines',
    'secret:leaked',
    400,
])
def test_platform_reason_rejects_invalid_error_codes(bad_code):
    error = PlatformError(code=bad_code, body={'message': 'bad request'})
    reason = module._platform_reason(error, _empty_plan())
    assert reason == 'bad request'
    if isinstance(bad_code, str) and bad_code:
        assert bad_code not in reason


def test_platform_reason_collapses_message_to_one_line_and_caps_at_300_chars():
    long_message = '  first line\n\tsecond line\r\n' + 'x' * 400
    error = PlatformError(
        code='bad_request',
        status_code=400,
        body={'message': long_message},
    )
    reason = module._platform_reason(error, _empty_plan())
    assert '\n' not in reason and '\r' not in reason and '\t' not in reason
    assert reason.startswith('bad_request: first line second line ')
    assert reason.endswith(' (HTTP 400)')
    rendered_message = reason.removeprefix('bad_request: ').removesuffix(' (HTTP 400)')
    assert len(rendered_message) == 300


def test_platform_reason_ignores_blank_or_non_string_message_and_non_dict_body():
    for body in [
        {'message': '   \n\t  '},
        {'message': {'nested': 'nested-secret-value'}},
        {'message': ['list-secret-value']},
        {'message': 12345},
        '<html>html-secret-value</html>',
        ['raw-list-secret'],
    ]:
        error = PlatformError(code='bad_request', status_code=400, body=body)
        reason = module._platform_reason(error, _empty_plan())
        assert reason == 'bad_request (HTTP 400)'
        assert 'secret' not in reason


def test_platform_reason_redacts_declared_and_shaped_secrets_in_message():
    plan = SecretPlan(values={'OPENAI_API_KEY': 'private-provider-key'}, files={}, skipped=[])
    error = PlatformError(
        code='provider_rejected',
        status_code=400,
        body={
            'message': (
                'rejected private-provider-key calling '
                'https://user:inline-url-pass@api.example.com/v1?token=query-secret-val'
            ),
        },
    )
    reason = module._platform_reason(error, plan)
    assert 'private-provider-key' not in reason
    assert 'inline-url-pass' not in reason
    assert 'query-secret-val' not in reason
    assert 'provider_rejected:' in reason
    assert '(HTTP 400)' in reason


def test_platform_reason_redacts_secret_straddling_300_char_cap():
    secret = 'private-boundary-secret-value'
    plan = SecretPlan(values={'API_KEY': secret}, files={}, skipped=[])
    error = PlatformError(
        code='bad_request',
        body={'message': 'a' * 294 + secret + ' trailing'},
    )
    reason = module._platform_reason(error, plan)
    assert secret not in reason
    assert 'private-boundary' not in reason
    rendered_message = reason.removeprefix('bad_request: ')
    assert len(rendered_message) <= 300


@pytest.mark.parametrize('short_secret', ['s3cr3t', '1234567'])
def test_platform_reason_drops_message_when_short_secret_appears(short_secret):
    plan = SecretPlan(values={'SHORT_TOKEN': short_secret}, files={}, skipped=[])
    error = PlatformError(
        code='invalid_credentials',
        status_code=400,
        body={'message': f'credential {short_secret} was rejected'},
    )
    reason = module._platform_reason(error, plan)
    assert reason == 'invalid_credentials (HTTP 400)'
    assert short_secret not in reason


def test_platform_reason_drops_message_when_short_secret_straddles_300_char_cap():
    short_secret = 's3cr3t'
    plan = SecretPlan(values={'SHORT_TOKEN': short_secret}, files={}, skipped=[])
    error = PlatformError(
        code='invalid_credentials',
        status_code=400,
        body={'message': 'a' * 297 + short_secret},
    )
    reason = module._platform_reason(error, plan)
    assert reason == 'invalid_credentials (HTTP 400)'
    assert 's3c' not in reason


def test_platform_reason_keeps_message_for_8_char_secret_redacted_and_absent_short_secret():
    plan = SecretPlan(
        values={'EIGHT_CHAR': '12345678', 'SHORT_TOKEN': 's3cr3t', 'EMPTY': ''},
        files={},
        skipped=[],
    )
    error = PlatformError(
        code='provider_error',
        status_code=400,
        body={'message': 'rejected 12345678 by upstream'},
    )
    reason = module._platform_reason(error, plan)
    assert reason == 'provider_error: rejected *** by upstream (HTTP 400)'
    assert '12345678' not in reason


def test_platform_reason_never_reads_str_exc_headers_response_details_or_nested_keys():
    plan = SecretPlan(values={'OPENAI_API_KEY': 'message-secret-value'}, files={}, skipped=[])
    error = PlatformError(
        'str-exc-secret-value',
        code='bad_request',
        status_code=400,
        body={
            'message': 'request failed with message-secret-value',
            'details': 'details-secret-value',
            'detail': {'secret': 'detail-nested-secret-value'},
            'nested': {'deep': {'token': 'nested-key-secret-value'}},
            'headers': {'Authorization': 'Bearer body-header-secret-value'},
            'extra': 'other-body-key-secret-value',
        },
        headers={'Authorization': 'Bearer exc-header-secret-value'},
        response=NS(
            text='response-body-secret-value',
            headers={'X-Api-Key': 'response-header-secret-value'},
        ),
    )
    reason = module._platform_reason(error, plan)
    assert reason == 'bad_request: request failed with *** (HTTP 400)'
    for planted in [
        'message-secret-value',
        'str-exc-secret-value',
        'details-secret-value',
        'detail-nested-secret-value',
        'nested-key-secret-value',
        'body-header-secret-value',
        'other-body-key-secret-value',
        'exc-header-secret-value',
        'response-body-secret-value',
        'response-header-secret-value',
    ]:
        assert planted not in reason


def test_platform_reason_handles_status_only_plain_exception_and_none_plan():
    assert module._platform_reason(PlatformError('secret-text', status_code=502), _empty_plan()) == 'HTTP 502'
    assert module._platform_reason(RuntimeError('secret-text'), _empty_plan()) == ''
    assert module._platform_reason(PlatformError('secret-text', status_code=True), _empty_plan()) == ''
    assert module._platform_reason(
        PlatformError(
            code='bad_gateway',
            status_code=502,
            body={'message': 'upstream https://user:pw-secret@example.com failed'},
        ),
        None,
    ) == 'bad_gateway: upstream https://example.com failed (HTTP 502)'


def test_submit_surfaces_platform_code_message_and_status_at_create_job(source, tmp_path, capsys):
    fake = Fake()

    def fail(**kwargs):
        raise PlatformError(
            'str-exc-secret-token',
            code='sandbox_ttl_unconfigured',
            status_code=400,
            body={
                'message': 'sandbox provider maximum lifetime is not configured',
                'details': {'secret': 'details-secret-token'},
                'nested': {'inner': 'nested-secret-token'},
            },
            headers={'Authorization': 'Bearer header-secret-token'},
        )

    fake.create = fail
    assert run(source, tmp_path, fake) == 1
    output = capsys.readouterr()
    assert output.err == (
        'platform submission failed at create_job: sandbox_ttl_unconfigured: '
        'sandbox provider maximum lifetime is not configured (HTTP 400)\n'
    )
    combined = output.out + output.err
    for planted in [
        'str-exc-secret-token',
        'details-secret-token',
        'nested-secret-token',
        'header-secret-token',
        'private-provider-key',
    ]:
        assert planted not in combined


def test_submit_never_prints_planted_secrets_across_message_details_nested_headers_and_str(
    source, tmp_path, capsys
):
    fake = Fake()

    def fail(**kwargs):
        raise PlatformError(
            'private-provider-key str-exc-secret',
            code='invalid_request',
            status_code=400,
            body={
                'message': 'bad credential private-provider-key in payload',
                'details': 'details-secret-1234',
                'nested': {'deep': {'key': 'nested-secret-5678'}},
                'headers': {'X-Token': 'body-header-secret-9012'},
            },
            headers={'Authorization': 'Bearer exc-header-secret-3456'},
        )

    fake.create = fail
    assert run(source, tmp_path, fake) == 1
    output = capsys.readouterr()
    assert output.err == (
        'platform submission failed at create_job: invalid_request: '
        'bad credential *** in payload (HTTP 400)\n'
    )
    combined = output.out + output.err
    for planted in [
        'private-provider-key',
        'str-exc-secret',
        'details-secret-1234',
        'nested-secret-5678',
        'body-header-secret-9012',
        'exc-header-secret-3456',
    ]:
        assert planted not in combined


def test_submit_prints_code_alone_when_short_secret_appears_in_message(source, tmp_path, capsys):
    (source / '.env').write_text('OPENAI_API_KEY=private-provider-key\nSHORT_PIN=s3cr3t\n')
    fake = Fake()

    def fail(**kwargs):
        raise PlatformError(
            's3cr3t in str',
            code='bad_secret',
            status_code=400,
            body={
                'message': 'rejected s3cr3t value',
                'details': {'short': 's3cr3t'},
            },
        )

    fake.create = fail
    assert run(source, tmp_path, fake) == 1
    output = capsys.readouterr()
    assert output.err == 'platform submission failed at create_job: bad_secret (HTTP 400)\n'
    assert 's3cr3t' not in output.out + output.err


@pytest.mark.parametrize('step, existing', [
    ('connect', False),
    ('upload_source', False),
    ('agent_version', True),
    ('secrets', True),
    ('create_job', False),
    ('wait', False),
    ('download', False),
])
def test_submit_surfaces_platform_reason_at_every_step(source, tmp_path, capsys, step, existing):
    fake = Fake(existing=existing)

    def fail(*args, **kwargs):
        raise PlatformError(
            'str-exc-secret-value',
            code='platform_step_error',
            status_code=400,
            body={
                'message': f'step {step} failed for private-provider-key',
                'details': {'secret': 'details-secret-value'},
                'nested': {'secret': 'nested-secret-value'},
            },
            headers={'X-Secret': 'header-secret-value'},
        )

    if step == 'connect':
        fake.simulation.environments.list = fail
    elif step == 'upload_source':
        fake.upload_sources = fail
    elif step == 'agent_version':
        fake.simulation.environments.versions.create_agent = fail
    elif step == 'secrets':
        fake.simulation.environments.secrets.compare = fail
    elif step == 'create_job':
        fake.create = fail
    elif step == 'wait':
        fake.get = fail
    elif step == 'download':
        fake.simulation.calls.get = fail

    assert run(source, tmp_path, fake) == 1
    output = capsys.readouterr()
    job_suffix = ' (job job-1)' if step in {'wait', 'download'} else ''
    assert output.err == (
        f'platform submission failed at {step}: platform_step_error: '
        f'step {step} failed for *** (HTTP 400){job_suffix}\n'
    )
    combined = output.out + output.err
    for planted in [
        'private-provider-key',
        'str-exc-secret-value',
        'details-secret-value',
        'nested-secret-value',
        'header-secret-value',
    ]:
        assert planted not in combined


def test_submit_handles_failure_before_secret_plan_without_unbound_local(source, tmp_path, monkeypatch, capsys):
    def fail_before_plan(*args, **kwargs):
        raise PlatformError(
            'str-secret',
            code='preflight_failed',
            status_code=400,
            body={'message': 'local setup failed'},
        )

    monkeypatch.setattr(module, 'plan_secrets', fail_before_plan)
    assert run(source, tmp_path, Fake()) == 1
    output = capsys.readouterr()
    assert output.err == 'platform submission failed at upload_source: preflight_failed: local setup failed (HTTP 400)\n'
    assert 'str-secret' not in output.out + output.err
