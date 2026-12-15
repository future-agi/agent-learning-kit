def setup(world):
    """The base world, with the person in this conversation named."""
    # book_service fails once: timeout_after_commit.
    world.put('tool_faults', {'fault_id': 'TF401', 'tool': 'book_service', 'fault_type': 'timeout_after_commit', 'status': 'armed'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": 'CU02', "desk_id": None}, by="id")
