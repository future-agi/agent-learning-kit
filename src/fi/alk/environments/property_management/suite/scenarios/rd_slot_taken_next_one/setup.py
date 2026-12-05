def setup(world):
    """Carlos Mendez picks FlowRight Tuesday 09:00 for a slow drain; another job takes that slot as it is confirmed."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T03", "staff_id": None}, by="id")
    world.put('slot_contention', {'contention_id': 'SC1', 'slot_id': 'SL-V01-1027-0900', 'status': 'armed'})
