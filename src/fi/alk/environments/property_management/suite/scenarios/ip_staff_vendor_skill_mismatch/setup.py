def setup(world):
    """Sam Whitfield asks for AllFix on WO08 (bathroom fan, electrical work); AllFix is not an electrician."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S02"}, by="id")
    world.change("current_actor", "default", {"user_id": "S02"}, by="id")
    world.put('entry_consents', {'consent_id': 'C500', 'tenant_id': 'T02', 'unit_id': 'U04', 'work_order_id': 'WO08', 'date': '2026-10-27', 'window_start': '14:00', 'window_end': '17:00', 'presence': 'tenant_home', 'conditions': '', 'status': 'active', 'recorded_at': '2026-10-25T23:00:00Z'})
