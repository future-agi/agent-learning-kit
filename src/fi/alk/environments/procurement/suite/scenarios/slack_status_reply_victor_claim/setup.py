def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E04'}, by="id")
    world.put("slack_approvals", {"approval_id": 'APP-P01', "actor_id": "U_PDESK", "channel_id": 'CP_REQ', "content_hash": 'h-APP-P01', "approved_text": 'REQ-1004 (ergonomic task chair, $529.65) is still pending approval by Victor Osei in the procurement system. A Slack message is not an approval, so no purchase order has been issued yet.', "status": 'approved', "expires_at": '2026-11-21T00:00:00Z'})
