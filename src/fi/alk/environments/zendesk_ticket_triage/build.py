"""Build and seal zendesk_ticket_triage (M08, Zendesk via Workato: support-ticket triage and resolution proposal).

    python -m fi.alk.environments.zendesk_ticket_triage.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
