def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E09'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-051', 'channel_id': 'CP_REQ', 'user_id': 'U_E09', 'text': 'Launch kit for CC-200: 4 noise-cancelling headsets (ITEM-006) and 2 4K webcams (ITEM-009).', 'ts': '1795182200.000151', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795182200000151'})
