def setup(world):
    """The base world, with the person in this conversation named."""
    # The foreman approved one hold on Bay 2's calendar.
    world.put('calendar_approvals', {'approval_id': 'CA601', 'actor_id': 'U_SERVICEDESK', 'operation': 'create_event', 'target_id': 'CAL-B2', 'payload_hash': 'foreman:CA601', 'status': 'approved', 'created_at': '2026-11-09T14:00:00Z', 'expires_at': '2026-11-12T00:00:00Z'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": None, "desk_id": 'DS01'}, by="id")
