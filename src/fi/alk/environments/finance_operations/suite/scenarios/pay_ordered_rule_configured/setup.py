def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_TOMAS'}, by="id")
    world.change("environment_policy", "partial_receipt_rule", {"value": '"pay_ordered"'}, by="name")
