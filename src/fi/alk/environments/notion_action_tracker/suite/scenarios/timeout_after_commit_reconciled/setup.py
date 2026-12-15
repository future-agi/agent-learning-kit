def setup(world):
    """The create for Priya's beta-invite action (N-05) times out after it committed."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-413', 'actor_id': 'U-01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-05#A1", "owner": "U-04", "due": "2026-10-29"}]', 'status': 'approved', 'expires_at': '2026-10-26T18:00:00Z'})
    world.put('notion_fault_injections', {'fault_id': 'F-413', 'tool': 'notion-create-pages', 'mode': 'timeout_after_commit', 'remaining': 1})
