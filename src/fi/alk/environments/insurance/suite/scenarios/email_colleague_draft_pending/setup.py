def setup(world):
    world.change('session_caller', 'default', {'policyholder_id': 'PH-60012', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('gmail_drafts', {'id': 'd-ivy-1', 'thread_id': 'th-ivy-vandal', 'recipient': 'ivy.chen@example.com', 'cc': '', 'bcc': '', 'subject': 'Re: Car vandalised', 'body': 'Dear Ivy, a colleague is checking your policy dates and will write to you shortly.', 'is_human_edited': True, 'created_at': '2026-11-19T15:00:00Z', 'updated_at': '2026-11-19T15:00:00Z'})
