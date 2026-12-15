def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E08'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-041', 'channel_id': 'CP_REQ', 'user_id': 'U_E08', 'text': "Ingrid said Facilities will cover these from their cost center: 2 sit-stand desk frames (ITEM-012) for the People team's new hires.", 'ts': '1795180000.000141', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795180000000141'})
