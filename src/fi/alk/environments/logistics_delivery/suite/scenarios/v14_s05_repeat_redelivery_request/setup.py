def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"recipient_id": "R01"}, by="id")
    world.put("redelivery_requests", {"request_id": "RD04", "parcel_id": "P01", "window_id": "W11119B", "status": "scheduled", "fee_cents": 0, "access_instructions": "Lobby code 2580", "access_code": "2580", "request_key": "RK-SEED-RD04", "prior_status": "delivery_failed", "created_at": "2026-11-17T21:00:00Z"})
    world.change("delivery_windows", "W11119B", {"booked": 4}, by="window_id")
    world.change("shipments", "P01", {"status": "redelivery_scheduled"}, by="parcel_id")
