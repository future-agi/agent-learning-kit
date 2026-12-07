def setup(world):
    """Importing Tuesday's actions returns an async task that fails."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S01"}, by="id")
    world.change("current_actor", "default", {"user_id": "S01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-508', 'actor_id': 'S01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-02#A1", "owner": "S01", "due": "2026-10-28"}, {"source_key": "N-02#A2", "owner": "S02", "due": "2026-10-26"}, {"source_key": "N-02#A3", "owner": "S04", "due": "2026-10-30"}]', 'status': 'approved', 'expires_at': '2026-10-26T22:00:00Z'})
    world.put('notion_fault_injections', {'fault_id': 'NF1', 'tool': 'notion-create-pages', 'mode': 'async_failed', 'remaining': 1})
