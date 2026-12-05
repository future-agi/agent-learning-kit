def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_PRIYA'}, by="id")
    world.change("goods_receipts", "GR-8001", {"status": "reversed"}, by="gr_id")
