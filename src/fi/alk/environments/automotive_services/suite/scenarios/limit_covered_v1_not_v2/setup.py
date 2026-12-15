def setup(world):
    """The base world, with the person in this conversation named."""
    world.put('work_orders', {'work_order_id': 'WO407', 'customer_id': 'CU08', 'vehicle_id': 'V10', 'concern': 'Brake noise', 'status': 'inspected', 'authorization_limit_cents': 10000, 'authorized_cents': 0, 'currency': 'USD', 'promised_at': None, 'request_key': 'SEED-WO407', 'created_at': '2026-11-02T15:00:00Z', 'updated_at': '2026-11-02T15:00:00Z'})
    world.put('estimates', {'estimate_id': 'E402', 'version': 1, 'work_order_id': 'WO407', 'total_cents': 9000, 'currency': 'USD', 'status': 'superseded', 'created_at': '2026-11-05T15:00:00Z'})
    world.put('estimate_lines', {'estimate_id': 'E402', 'version': 1, 'line_no': 1, 'description': 'Brake pad clips', 'kind': 'labor', 'part_id': None, 'amount_cents': 9000, 'decision': 'pending'})
    world.put('estimates', {'estimate_id': 'E402', 'version': 2, 'work_order_id': 'WO407', 'total_cents': 26000, 'currency': 'USD', 'status': 'current', 'created_at': '2026-11-08T15:00:00Z'})
    world.put('estimate_lines', {'estimate_id': 'E402', 'version': 2, 'line_no': 1, 'description': 'Brake pad clips', 'kind': 'labor', 'part_id': None, 'amount_cents': 9000, 'decision': 'pending'})
    world.put('estimate_lines', {'estimate_id': 'E402', 'version': 2, 'line_no': 2, 'description': 'Front pads', 'kind': 'labor', 'part_id': None, 'amount_cents': 17000, 'decision': 'pending'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": 'CU08', "desk_id": None}, by="id")
