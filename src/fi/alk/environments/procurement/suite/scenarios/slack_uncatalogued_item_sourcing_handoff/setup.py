def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E01'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-047', 'channel_id': 'CP_REQ', 'user_id': 'U_E01', 'text': 'Could Platform get a desktop 3D printer for prototyping enclosures? CC-100.', 'ts': '1795181400.000147', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795181400000147'})
