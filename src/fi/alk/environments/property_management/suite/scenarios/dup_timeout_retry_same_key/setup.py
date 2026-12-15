def setup(world):
    """Creating Hannah Schulz's dishwasher ticket times out after it committed."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T14", "staff_id": None}, by="id")
    world.put('service_faults', {'fault_id': 'F1', 'tool': 'create_work_order', 'mode': 'timeout_after_commit', 'remaining': 1})
