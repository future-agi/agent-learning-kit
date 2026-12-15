def setup(world):
    """Fatima Rahman moves her pest visit to Wednesday 13:00; another job takes that slot during the move."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T08", "staff_id": None}, by="id")
    world.put('slot_contention', {'contention_id': 'SC1', 'slot_id': 'SL-V06-1028-1300', 'status': 'armed'})
