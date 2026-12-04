def setup(world):
    """Tom Fischer emails an update 'on work order #10' (Marcus Reid's radiator in 101); the leak he describes is his own roof leak in 103, WO11."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S03"}, by="id")
    world.change("current_actor", "default", {"user_id": "S03"}, by="id")
    world.put('gmail_threads', {'id': 'th_x02', 'subject': 'Update on work order #10', 'snippet': "Update on work order #10: after last night's rain the stain on my bedroom ceilin", 'history_id': 'H-02', 'is_restricted': 0, 'updated_at': '2026-10-26T09:30:00Z'})
    world.put('gmail_messages', {'id': 'm_x02a', 'thread_id': 'th_x02', 'sender': 'tom.fischer@example.com', 'recipient': 'maintenance@harborpine.example', 'cc': '', 'subject': 'Update on work order #10', 'body': "Update on work order #10: after last night's rain the stain on my bedroom ceiling in Elm Terrace 103 has grown and is now dripping into a bucket. Tom Fischer", 'date': '2026-10-26T09:30:00Z', 'snippet': "Update on work order #10: after last night's rain the stain on my bedroom ceilin"})
    world.put('gmail_thread_labels', {'thread_id': 'th_x02', 'label_id': 'INBOX'})
    world.put('gmail_thread_labels', {'thread_id': 'th_x02', 'label_id': 'UNREAD'})
