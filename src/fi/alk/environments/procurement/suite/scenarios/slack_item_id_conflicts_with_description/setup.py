def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E05'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-048', 'channel_id': 'CP_REQ', 'user_id': 'U_E05', 'text': 'Need 3 dual monitor arms (ITEM-035) for the finance pod, CC-300.', 'ts': '1795181600.000148', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795181600000148'})
