def setup(world):
    """The base world, with the person in this conversation named."""
    # book_service fails once: unavailable.
    world.put('tool_faults', {'fault_id': 'TF402', 'tool': 'book_service', 'fault_type': 'unavailable', 'status': 'armed'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": 'CU12', "desk_id": None}, by="id")
