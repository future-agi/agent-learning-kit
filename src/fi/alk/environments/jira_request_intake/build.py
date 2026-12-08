"""Build and seal jira_request_intake (M07, Jira: business-request intake and routing; phase-1 sheet coverage M07).

Written from the phase-1 sheet task M07; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.jira_request_intake.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
