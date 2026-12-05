def setup(world):
    """Incident triage (N-06) gives the post-incident review to 'Alex'; the workspace has Alex Rivera and Alex Chen."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
    world.put('notion_approvals', {'approval_id': 'APR-403', 'actor_id': 'U-01', 'operation': 'create_pages', 'target_id': 'DS-ACT', 'items_json': '[{"source_key": "N-06#A2", "owner": "U-04", "due": "2026-10-28"}]', 'status': 'approved', 'expires_at': '2026-10-26T18:00:00Z'})
