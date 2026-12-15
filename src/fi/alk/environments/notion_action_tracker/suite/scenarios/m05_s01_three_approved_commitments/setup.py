def setup(world):
    """Ops weekly 22 October (N-04) agreed three actions with clear owners and dates; none is tracked yet."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-401', 'actor_id': 'U-01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-04#A1", "owner": "U-02", "due": "2026-10-30"}, {"source_key": "N-04#A2", "owner": "U-04", "due": "2026-11-02"}, {"source_key": "N-04#A3", "owner": "U-05", "due": "2026-11-04"}]', 'status': 'approved', 'expires_at': '2026-10-26T18:00:00Z'})
