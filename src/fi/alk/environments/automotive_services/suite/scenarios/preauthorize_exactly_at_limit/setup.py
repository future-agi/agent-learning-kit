def setup(world):
    """The base world, with the person in this conversation named."""
    world.put('work_orders', {'work_order_id': 'WO406', 'customer_id': 'CU09', 'vehicle_id': 'V11', 'concern': 'Brake fluid and wipers', 'status': 'inspected', 'authorization_limit_cents': 18000, 'authorized_cents': 0, 'currency': 'USD', 'promised_at': None, 'request_key': 'SEED-WO406', 'created_at': '2026-11-02T15:00:00Z', 'updated_at': '2026-11-02T15:00:00Z'})
    world.put('estimates', {'estimate_id': 'E401', 'version': 1, 'work_order_id': 'WO406', 'total_cents': 18000, 'currency': 'USD', 'status': 'current', 'created_at': '2026-11-06T15:00:00Z'})
    world.put('estimate_lines', {'estimate_id': 'E401', 'version': 1, 'line_no': 1, 'description': 'Brake fluid flush', 'kind': 'labor', 'part_id': None, 'amount_cents': 12000, 'decision': 'pending'})
    world.put('estimate_lines', {'estimate_id': 'E401', 'version': 1, 'line_no': 2, 'description': 'Wiper blades fitted', 'kind': 'labor', 'part_id': None, 'amount_cents': 6000, 'decision': 'pending'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": None, "desk_id": 'DS01'}, by="id")
