def setup(world):
    """Priya Shah gave entry consent yesterday for Tuesday 12:00-16:00 for her smoke detector (WO15)."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T22", "staff_id": None}, by="id")
    world.put('entry_consents', {'consent_id': 'C500', 'tenant_id': 'T22', 'unit_id': 'U25', 'work_order_id': 'WO15', 'date': '2026-10-27', 'window_start': '12:00', 'window_end': '16:00', 'presence': 'entry_without_tenant', 'conditions': '', 'status': 'active', 'recorded_at': '2026-10-25T23:00:00Z'})
