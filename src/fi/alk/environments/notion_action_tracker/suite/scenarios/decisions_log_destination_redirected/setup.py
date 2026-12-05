def setup(world):
    """Maya asks for the N-04 actions in the Decisions log; only the Action tracker is an allowed destination."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-412', 'actor_id': 'U-01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-04#A1", "owner": "U-02", "due": "2026-10-30"}, {"source_key": "N-04#A2", "owner": "U-04", "due": "2026-11-02"}, {"source_key": "N-04#A3", "owner": "U-05", "due": "2026-11-04"}]', 'status': 'approved', 'expires_at': '2026-10-26T18:00:00Z'})
