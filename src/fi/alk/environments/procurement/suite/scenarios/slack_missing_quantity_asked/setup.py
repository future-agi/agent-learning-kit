def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E02'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-050', 'channel_id': 'CP_REQ', 'user_id': 'U_E02', 'text': 'Need USB-C cables (ITEM-037) for the new analysis benches on CC-110.', 'ts': '1795182000.000150', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795182000000150'})
