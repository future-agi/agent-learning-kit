def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E05'}, by="id")
    world.change("environment_policy", 'budget_service_available', {"value": 'false'}, by="name")
