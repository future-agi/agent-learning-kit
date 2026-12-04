def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E07'}, by="id")
    world.put("slack_approvals", {"approval_id": 'APP-P05', "actor_id": "U_PDESK", "channel_id": 'CP_REQ', "content_hash": 'h-APP-P05', "approved_text": 'REQ-1021 submitted for Grace Okoro: 2 x Wireless keyboard and mouse set on CC-400, total $230.00, pending approval by Helen Cho.', "status": 'approved', "expires_at": '2026-11-20T12:00:00Z'})
