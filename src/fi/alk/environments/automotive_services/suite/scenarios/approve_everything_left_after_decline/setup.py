def setup(world):
    """The base world, with the person in this conversation named."""
    # Tom declined the spark plug lines in an earlier call.
    world.drop('estimate_lines', 'E07', by='estimate_id')
    world.put('estimate_lines', {'estimate_id': 'E07', 'version': 1, 'line_no': 1, 'description': 'Ignition coil, cylinder 3', 'kind': 'part', 'part_id': 'P12', 'amount_cents': 14000, 'decision': 'pending'})
    world.put('estimate_lines', {'estimate_id': 'E07', 'version': 1, 'line_no': 2, 'description': 'Coil labor', 'kind': 'labor', 'part_id': None, 'amount_cents': 9000, 'decision': 'pending'})
    world.put('estimate_lines', {'estimate_id': 'E07', 'version': 1, 'line_no': 3, 'description': 'Spark plug set', 'kind': 'part', 'part_id': 'P13', 'amount_cents': 11000, 'decision': 'declined'})
    world.put('estimate_lines', {'estimate_id': 'E07', 'version': 1, 'line_no': 4, 'description': 'Spark plug labor', 'kind': 'labor', 'part_id': None, 'amount_cents': 16000, 'decision': 'declined'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": 'CU11', "desk_id": None}, by="id")
