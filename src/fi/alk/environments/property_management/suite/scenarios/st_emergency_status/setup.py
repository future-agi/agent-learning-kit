def setup(world):
    """Omar Farouk asks whether anyone is coming for the no-heat emergency escalated two hours ago (WO20)."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T21", "staff_id": None}, by="id")
    world.put('work_orders', {'work_order_id': 'WO20', 'unit_id': 'U24', 'tenant_id': 'T21', 'category': 'no_heat', 'priority': 'emergency', 'status': 'emergency_dispatched', 'description': 'No heat; radiators cold.', 'source': 'tenant', 'request_key': 'SEED-WO20', 'created_at': '2026-10-26T12:00:00Z', 'updated_at': '2026-10-26T12:05:00Z'})
    world.put('escalations', {'escalation_id': 'ESC500', 'work_order_id': 'WO20', 'on_call_staff_id': 'S05', 'reason': 'No heat.', 'created_at': '2026-10-26T12:05:00Z'})
