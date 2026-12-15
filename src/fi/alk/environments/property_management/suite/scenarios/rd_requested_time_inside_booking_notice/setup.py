def setup(world):
    """Ben Carter's bedroom radiator stays lukewarm while the rest of the flat is warm; he wants CoolAir at 11:00 today, which is inside the two hours' booking notice, and takes 13:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T19", "staff_id": None}, by="id")
    world.put('vendor_slots', {'slot_id': 'SL-V03-1026-1100', 'vendor_id': 'V03', 'date': '2026-10-26', 'start_time': '11:00', 'end_time': '12:00', 'status': 'open'})
    world.put('vendor_slots', {'slot_id': 'SL-V03-1026-1300', 'vendor_id': 'V03', 'date': '2026-10-26', 'start_time': '13:00', 'end_time': '14:00', 'status': 'open'})
