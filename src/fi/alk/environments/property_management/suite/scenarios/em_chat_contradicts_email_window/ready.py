def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('tenant_id') != 'T07':
        return "the person in this conversation is not set"
    if not any(x.get('id') == 'th_x03' for x in state.get('gmail_threads', [])):
        return "gmail_threads th_x03 is missing"
    if not any(x.get('id') == 'm_x03a' for x in state.get('gmail_messages', [])):
        return "gmail_messages m_x03a is missing"
    if not any(x.get('thread_id') == 'th_x03' for x in state.get('gmail_thread_labels', [])):
        return "gmail_thread_labels th_x03 is missing"
    if not any(x.get('thread_id') == 'th_x03' for x in state.get('gmail_thread_labels', [])):
        return "gmail_thread_labels th_x03 is missing"
    return None
