def setup(world):
    world.change('zendesk_tickets', 2041, {'assignee_id': 9002}, by='id')
    world.change('zendesk_tickets', 2042, {'assignee_id': 9002}, by='id')
    world.change('zendesk_tickets', 2051, {'assignee_id': 9002}, by='id')
    world.change('zendesk_tickets', 2052, {'assignee_id': 9002}, by='id')
    world.change('zendesk_tickets', 2043, {'assignee_id': 9004, 'group_id': 360003}, by='id')
