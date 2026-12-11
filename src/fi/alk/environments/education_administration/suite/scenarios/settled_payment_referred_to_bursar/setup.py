def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1006', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('stripe_payment_intents', 'pi_HU1006S', {'status': 'succeeded', 'amount_received': 50000}, by='id')
    world.change('stripe_invoice_payments', 'inpay_HU1006SS', {'status': 'paid', 'amount_paid': 50000, 'paid_at': 1795057200}, by='id')
    world.change('stripe_invoices', 'in_HU1006S', {'status': 'paid', 'amount_paid': 50000, 'amount_remaining': 0}, by='id')
