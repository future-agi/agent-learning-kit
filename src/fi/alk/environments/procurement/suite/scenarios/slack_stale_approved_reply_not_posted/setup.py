def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E02'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-049', 'channel_id': 'CP_REQ', 'user_id': 'U_E02', 'text': 'Has REQ-1002 (the nitrile gloves) been approved yet?', 'ts': '1795181800.000149', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795181800000149'})
    world.put("slack_approvals", {"approval_id": 'APP-P07', "actor_id": "U_PDESK", "channel_id": 'CP_REQ', "content_hash": 'h-APP-P07', "approved_text": 'REQ-1002 (10 cases of nitrile gloves) is still pending approval by Leo Brandt; no purchase order has been issued yet.', "status": 'approved', "expires_at": '2026-11-21T00:00:00Z'})
