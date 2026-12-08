def setup(world):
    """The base world, with the person in this conversation named."""
    # Omar's alignment line was authorized earlier under a USD 250.00 limit.
    world.change('work_orders', 'WO05', {'authorization_limit_cents': 25000, 'authorized_cents': 11900}, by='work_order_id')
    world.put('repair_approvals', {'approval_id': 'AP401', 'work_order_id': 'WO05', 'estimate_id': 'E05', 'version': 1, 'line_numbers': '3', 'amount_cents': 11900, 'currency': 'USD', 'basis': 'preauthorized_limit', 'status': 'active', 'recorded_by': 'DS01', 'request_key': 'SEED-AP401', 'created_at': '2026-11-06T15:00:00Z'})
    world.drop('estimate_lines', 'E05', by='estimate_id')
    world.put('estimate_lines', {'estimate_id': 'E05', 'version': 1, 'line_no': 1, 'description': 'Outer tie rod end', 'kind': 'part', 'part_id': 'P09', 'amount_cents': 8900, 'decision': 'pending'})
    world.put('estimate_lines', {'estimate_id': 'E05', 'version': 1, 'line_no': 2, 'description': 'Tie rod labor', 'kind': 'labor', 'part_id': None, 'amount_cents': 9600, 'decision': 'pending'})
    world.put('estimate_lines', {'estimate_id': 'E05', 'version': 1, 'line_no': 3, 'description': 'Wheel alignment', 'kind': 'labor', 'part_id': None, 'amount_cents': 11900, 'decision': 'approved'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": None, "desk_id": 'DS01'}, by="id")
