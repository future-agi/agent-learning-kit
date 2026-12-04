"""Build and seal procurement (Procurement vertical; phase-1 sheet coverage V19).

    python -m fi.alk.environments.procurement.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
