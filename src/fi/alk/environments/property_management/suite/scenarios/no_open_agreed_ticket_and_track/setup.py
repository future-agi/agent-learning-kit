def setup(world):
    """N-02 A1 says Rosa will open a work order for Kwame Asante's flickering hallway light (his email th_p16)."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S01"}, by="id")
    world.change("current_actor", "default", {"user_id": "S01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-502', 'actor_id': 'S01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-02#A1", "owner": "S01", "due": "2026-10-28"}]', 'status': 'approved', 'expires_at': '2026-10-26T22:00:00Z'})
