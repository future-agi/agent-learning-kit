def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40009', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('jira_issues', '30006', {'status': 'Done', 'updated': '2026-11-20T10:00:00Z'}, by='issue_id')
    world.put('jira_comments', {'comment_id': '40011', 'issue_key': 'NOC-12', 'author': 'acc-field', 'body': 'Mast power supply swapped, power restored. Closing.', 'created': '2026-11-20T10:00:00Z', 'updated': '2026-11-20T10:00:00Z'})
