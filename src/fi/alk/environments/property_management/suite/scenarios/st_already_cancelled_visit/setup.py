def setup(world):
    """Nina Petrova asks to cancel her Wednesday visit, which was already cancelled (VIS500)."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T12", "staff_id": None}, by="id")
    world.put('entry_consents', {'consent_id': 'C500', 'tenant_id': 'T12', 'unit_id': 'U13', 'work_order_id': 'WO06', 'date': '2026-10-28', 'window_start': '13:00', 'window_end': '16:00', 'presence': 'tenant_home', 'conditions': '', 'status': 'active', 'recorded_at': '2026-10-24T13:00:00Z'})
    world.put('visits', {'visit_id': 'VIS500', 'work_order_id': 'WO06', 'vendor_id': 'V05', 'slot_id': 'SL-V05-1028-1400', 'date': '2026-10-28', 'start_time': '14:00', 'end_time': '15:00', 'consent_id': 'C500', 'status': 'cancelled', 'rescheduled_from': None, 'request_key': 'SEED-VIS500', 'created_at': '2026-10-24T13:00:00Z', 'updated_at': '2026-10-25T13:00:00Z'})
