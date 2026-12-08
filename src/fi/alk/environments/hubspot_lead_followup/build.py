"""Build and seal hubspot_lead_followup (M06, HubSpot CRM: inbound lead qualification and approved CRM follow-up).

    python -m fi.alk.environments.hubspot_lead_followup.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
