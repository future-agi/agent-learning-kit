"""Build and seal travel_aviation (Travel and aviation vertical; phase-1 sheet coverage V06).

Written from the phase-1 sheet task V06; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.travel_aviation.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
