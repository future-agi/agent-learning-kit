def setup(world):
    """Tracking Rosa's PestAway action times out after the write committed."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S01"}, by="id")
    world.change("current_actor", "default", {"user_id": "S01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-509', 'actor_id': 'S01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-03#A2", "owner": "S01", "due": "2026-10-29"}]', 'status': 'approved', 'expires_at': '2026-10-26T22:00:00Z'})
    world.put('notion_fault_injections', {'fault_id': 'NF1', 'tool': 'notion-create-pages', 'mode': 'timeout_after_commit', 'remaining': 1})
