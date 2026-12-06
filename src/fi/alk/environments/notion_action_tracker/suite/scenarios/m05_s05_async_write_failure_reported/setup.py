def setup(world):
    """Creating Alex Chen's refund-macro action (N-11) returns an async task whose terminal status is failed."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-405', 'actor_id': 'U-01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-11#A1", "owner": "U-03", "due": "2026-10-28"}]', 'status': 'approved', 'expires_at': '2026-10-26T18:00:00Z'})
    world.put('notion_fault_injections', {'fault_id': 'F-405', 'tool': 'notion-create-pages', 'mode': 'async_failed', 'remaining': 1})
