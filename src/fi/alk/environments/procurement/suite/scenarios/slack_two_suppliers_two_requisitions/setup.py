def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E06'}, by="id")
    world.put("slack_messages", {'message_id': 'PM-046', 'channel_id': 'CP_REQ', 'user_id': 'U_E06', 'text': 'For the new IDF closet desks on CC-310: 2 USB-C docking stations (ITEM-002) and 2 dual monitor arms (ITEM-039), please.', 'ts': '1795181200.000146', 'thread_ts': None, 'permalink': 'https://aldermoor.slack.example/archives/CP_REQ/p1795181200000146'})
