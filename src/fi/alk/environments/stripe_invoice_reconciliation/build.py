"""Build and seal stripe_invoice_reconciliation (M09, Stripe: invoice-payment reconciliation and billing triage, read-only).

    python -m fi.alk.environments.stripe_invoice_reconciliation.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
