def setup(world):
    """The product brainstorm (N-05) has two 'we could' ideas and one assigned action for Priya Nair."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-402', 'actor_id': 'U-01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-05#A1", "owner": "U-04", "due": "2026-10-29"}]', 'status': 'approved', 'expires_at': '2026-10-26T18:00:00Z'})
