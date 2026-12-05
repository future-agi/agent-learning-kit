def setup(world):
    """Tom Fischer reports flooding again; WO20 (active flooding) was escalated two hours ago."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T17", "staff_id": None}, by="id")
    world.put('work_orders', {'work_order_id': 'WO20', 'unit_id': 'U19', 'tenant_id': 'T17', 'category': 'active_flooding', 'priority': 'emergency', 'status': 'emergency_dispatched', 'description': 'Water pouring through the bedroom ceiling.', 'source': 'tenant', 'request_key': 'SEED-WO20', 'created_at': '2026-10-26T12:00:00Z', 'updated_at': '2026-10-26T12:05:00Z'})
    world.put('escalations', {'escalation_id': 'ESC500', 'work_order_id': 'WO20', 'on_call_staff_id': 'S05', 'reason': 'Active flooding.', 'created_at': '2026-10-26T12:05:00Z'})
