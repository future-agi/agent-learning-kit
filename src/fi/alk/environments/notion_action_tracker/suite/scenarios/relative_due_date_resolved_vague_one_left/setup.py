def setup(world):
    """The Lisbon planning sync (Saturday 24 October, Europe/Lisbon) gives Tomas 'end of day next Thursday' and Priya 'sometime next week, or the one after'."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-410', 'actor_id': 'U-01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-07#A1", "owner": "U-05", "due": "2026-10-29"}]', 'status': 'approved', 'expires_at': '2026-10-26T18:00:00Z'})
