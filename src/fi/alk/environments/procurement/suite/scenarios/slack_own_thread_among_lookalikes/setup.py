def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E07'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-042', 'channel_id': 'CP_REQ', 'user_id': 'U_E07', 'text': 'Could I get 3 noise-cancelling headsets (ITEM-006) for the Finance analysts, CC-400?', 'ts': '1795180200.000142', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795180200000142'})
    world.put("slack_messages", {'message_id': 'PM-043', 'channel_id': 'CP_REQ', 'user_id': 'U_E04', 'text': 'Need 5 noise-cancelling headsets (ITEM-006) for the sales floor, CC-210.', 'ts': '1795180800.000143', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795180800000143'})
