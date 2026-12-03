def setup(world):
    """Sam Whitfield has both lobby door-closer quotes (T-101, from N-01) and wants it marked done."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S02"}, by="id")
    world.change("current_actor", "default", {"user_id": "S02"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-507', 'actor_id': 'S02', 'operation': 'update_page', 'target_id': 'T-101', 'items_json': '{"Status": "Done"}', 'status': 'approved', 'expires_at': '2026-10-26T22:00:00Z'})
