def setup(world):
    world.change("hubspot_account", "default", {"sensitive_data_enabled": 1}, by="id")
