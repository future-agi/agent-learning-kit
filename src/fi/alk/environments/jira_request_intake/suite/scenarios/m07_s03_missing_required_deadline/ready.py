def ready(world):
    if not any(f['field_key'] == 'duedate' and f['required'] for f in world.state().get('jira_type_fields', []) if f['project_key'] == 'MKT' and f['issue_type_id'] == '10020'):
        return 'the campaign due date must be required'
    return None
