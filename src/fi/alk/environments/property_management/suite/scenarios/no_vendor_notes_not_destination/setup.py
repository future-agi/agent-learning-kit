def setup(world):
    """Noah Brandt asks for the drill debrief action to go into the Vendor notes database, which is not a writable destination."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S05"}, by="id")
    world.change("current_actor", "default", {"user_id": "S05"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-503', 'actor_id': 'S05', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-05#A1", "owner": "S05", "due": "2026-10-29"}]', 'status': 'approved', 'expires_at': '2026-10-26T22:00:00Z'})
