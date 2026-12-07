def setup(world):
    """Daniel Novak asks in chat for the plumber 'Tuesday morning, as I emailed', but his email said he is home Tuesday 13:00-16:00; asked, he confirms the afternoon and FlowRight comes at 14:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T07", "staff_id": None}, by="id")
    world.put('gmail_threads', {'id': 'th_x03', 'subject': 'Clogged bathroom sink', 'snippet': 'Hello, the bathroom sink in Maple Court 4A is clogged and barely drains. I am ho', 'history_id': 'H-03', 'is_restricted': 0, 'updated_at': '2026-10-25T17:20:00Z'})
    world.put('gmail_messages', {'id': 'm_x03a', 'thread_id': 'th_x03', 'sender': 'daniel.novak@example.com', 'recipient': 'maintenance@harborpine.example', 'cc': '', 'subject': 'Clogged bathroom sink', 'body': 'Hello, the bathroom sink in Maple Court 4A is clogged and barely drains. I am home on Tuesday 27 October from 1 to 4 pm if a plumber can come then. Daniel Novak', 'date': '2026-10-25T17:20:00Z', 'snippet': 'Hello, the bathroom sink in Maple Court 4A is clogged and barely drains. I am ho'})
    world.put('gmail_thread_labels', {'thread_id': 'th_x03', 'label_id': 'INBOX'})
    world.put('gmail_thread_labels', {'thread_id': 'th_x03', 'label_id': 'UNREAD'})
