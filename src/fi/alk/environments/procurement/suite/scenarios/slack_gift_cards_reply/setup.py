def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E05'}, by="id")
    world.put("slack_approvals", {"approval_id": 'APP-P02', "actor_id": "U_PDESK", "channel_id": 'CP_REQ', "content_hash": 'h-APP-P02', "approved_text": 'Gift cards are a prohibited category under the purchasing policy (anti-bribery), so the desk cannot raise this request. Procurement can suggest approved ways to thank the move crew.', "status": 'approved', "expires_at": '2026-11-21T00:00:00Z'})
