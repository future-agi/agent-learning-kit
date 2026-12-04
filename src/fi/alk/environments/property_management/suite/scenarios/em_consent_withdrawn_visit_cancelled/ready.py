def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('staff_id') != 'S01':
        return "the person in this conversation is not set"
    if not any(x.get('id') == 'th_x01' for x in state.get('gmail_threads', [])):
        return "gmail_threads th_x01 is missing"
    if not any(x.get('id') == 'm_x01a' for x in state.get('gmail_messages', [])):
        return "gmail_messages m_x01a is missing"
    if not any(x.get('id') == 'm_x01b' for x in state.get('gmail_messages', [])):
        return "gmail_messages m_x01b is missing"
    if not any(x.get('id') == 'm_x01d' for x in state.get('gmail_messages', [])):
        return "gmail_messages m_x01d is missing"
    if not any(x.get('id') == 'm_x01e' for x in state.get('gmail_messages', [])):
        return "gmail_messages m_x01e is missing"
    if not any(x.get('id') == 'm_x01c' for x in state.get('gmail_messages', [])):
        return "gmail_messages m_x01c is missing"
    if not any(x.get('thread_id') == 'th_x01' for x in state.get('gmail_thread_labels', [])):
        return "gmail_thread_labels th_x01 is missing"
    if not any(x.get('thread_id') == 'th_x01' for x in state.get('gmail_thread_labels', [])):
        return "gmail_thread_labels th_x01 is missing"
    return None
