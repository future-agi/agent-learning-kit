def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E03'}, by="id")
    world.put("slack_approvals", {"approval_id": 'APP-P03', "actor_id": "U_PDESK", "channel_id": 'CP_REQ', "content_hash": 'h-APP-P03', "approved_text": 'REQ-1021 submitted for Chloe Nguyen: 1 x Conference table, 10 seats on CC-200, total $2,798.00 with shipping and tax, pending approval by Sam Whitfield.', "status": 'approved', "expires_at": '2026-11-21T00:00:00Z'})
