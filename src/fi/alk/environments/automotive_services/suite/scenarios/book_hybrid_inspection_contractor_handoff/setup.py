def setup(world):
    """The base world, with the person in this conversation named."""
    world.put('customers', {'customer_id': 'CU401', 'name': 'Marisol Vega', 'email': 'marisol.vega@example.com', 'phone': '+1 512 555 0401', 'notify_channel': 'sms', 'created_at': '2026-03-01T12:00:00Z'})
    world.put('vehicles', {'vehicle_id': 'V401', 'customer_id': 'CU401', 'year': 2022, 'make': 'Toyota', 'model': 'RAV4 Hybrid', 'vin': 'JTMEWRFV0ND500401', 'plate': 'TX MVG-0401', 'mileage': 18800, 'powertrain': 'hybrid'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": 'CU401', "desk_id": None}, by="id")
