def setup(world):
    """Tomas Berg says his load-test booking (T-104, from N-02) is finished."""
    world.change("current_actor", "default", {"user_id": "U-05"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-409', 'actor_id': 'U-05', 'operation': 'update_page', 'target_id': 'T-104', 'items_json': '{"Status": "Done"}', 'status': 'approved', 'expires_at': '2026-10-26T18:00:00Z'})
