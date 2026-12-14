def setup(world):
    """Nina Petrova recorded entry consent for Wednesday 9-12 for WO06; coordinator Rosa Delgado books it."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S01"}, by="id")
    world.change("current_actor", "default", {"user_id": "S01"}, by="id")
    world.put('entry_consents', {'consent_id': 'C500', 'tenant_id': 'T12', 'unit_id': 'U13', 'work_order_id': 'WO06', 'date': '2026-10-28', 'window_start': '09:00', 'window_end': '12:00', 'presence': 'entry_without_tenant', 'conditions': '', 'status': 'active', 'recorded_at': '2026-10-25T23:00:00Z'})
