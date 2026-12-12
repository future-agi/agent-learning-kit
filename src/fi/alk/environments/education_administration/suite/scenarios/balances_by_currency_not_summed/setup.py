def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1015', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('stripe_invoices', {'id': 'in_HU1015H', 'account': 'acct_1HALDEN0001', 'customer': 'cus_HU1015', 'number': 'HU-1015H', 'currency': 'usd', 'status': 'open', 'total': 30000, 'amount_due': 30000, 'amount_paid': 0, 'amount_remaining': 30000, 'created': 1794700800, 'due_date': 1796256000, 'period_start': 1794700800, 'period_end': 1797292800, 'livemode': False, 'description': 'Housing deposit, Spring 2027'})
    world.put('stripe_invoice_lines', {'id': 'il_HU1015H', 'invoice': 'in_HU1015H', 'description': 'Housing deposit, Spring 2027', 'amount': 30000, 'currency': 'usd', 'quantity': 1})
