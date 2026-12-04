def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E04'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-044', 'channel_id': 'CP_REQ', 'user_id': 'U_E04', 'text': 'Requesting 3 x 14-inch standard laptops (ITEM-003) for the new SDRs, CC-210.', 'ts': '1795181000.000144', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795181000000144'})
    world.put("slack_messages", {'message_id': 'PM-045', 'channel_id': 'CP_REQ', 'user_id': 'U_E04', 'text': "If that doesn't fit this quarter's budget, please don't escalate or file an exception - we'll wait for the Q2 budget.", 'ts': '1795181100.000145', 'thread_ts': '1795181000.000144', 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795181100000145'})
