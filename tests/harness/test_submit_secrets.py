
from fi.alk.harness.submit_secrets import describe, plan_secrets


def test_fi_and_alk_names_never_planned(tmp_path):
    names = ['FI_API_KEY', 'ALK_X', 'AGENTCC_API_KEY', 'FUTURE_AGI_KEY',
             'AGENT_LEARNING_KEY', 'HARNESS_PLATFORM_KEY', 'HARNESS_OBSERVABILITY',
             'HARNESS_OBSERVABILITY_API_KEY', 'HARNESS_OBSERVABILITY_URL',
             'HARNESS_PLATFORM_WORKSPACE_ID', 'SIMULATOR_TOKEN',
             'OPENAI_API_KEY', 'EMPTY']
    (tmp_path / '.env').write_text('\n'.join(f'{name}=ignored' for name in names))
    values = {name: 'private-' + name for name in names}
    values['EMPTY'] = ''
    plan = plan_secrets(tmp_path, values)
    assert set(plan.values) == {'OPENAI_API_KEY'}
    assert set(plan.skipped) == set(names) - {'OPENAI_API_KEY'}


def test_file_credentials_go_to_files(tmp_path):
    (tmp_path / '.env').write_text('GOOGLE_APPLICATION_CREDENTIALS=key.json\n')
    (tmp_path / 'key.json').write_text('private-file-content')
    plan = plan_secrets(tmp_path, {'GOOGLE_APPLICATION_CREDENTIALS': 'key.json'})
    assert plan.files == {'GOOGLE_APPLICATION_CREDENTIALS': tmp_path / 'key.json'}
    assert not plan.values


def test_describe_never_contains_values(tmp_path):
    (tmp_path / '.env').write_text('OPENAI_API_KEY=ignored\nFI_API_KEY=ignored\nFILE_KEY=ignored')
    credential = tmp_path / 'private-credential.json'
    credential.write_text('private-file-content')
    values = {'OPENAI_API_KEY': 'private-api-value', 'FI_API_KEY': 'private-fi-value',
              'FILE_KEY': str(credential)}
    output = describe(plan_secrets(tmp_path, values))
    assert output == 'uploading secrets: OPENAI_API_KEY (files: FILE_KEY); not uploaded: FI_API_KEY'
    assert not any(value in output for value in values.values())
    assert 'private-file-content' not in output


def test_empty_plan_does_not_claim_to_upload_secrets(tmp_path):
    assert 'uploading secrets:' not in describe(plan_secrets(tmp_path, {}))
