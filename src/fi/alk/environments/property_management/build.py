"""Build and seal property_management (Property management vertical; phase-1 sheet coverage V09).

Written for Wave B; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.property_management.build --out DIR
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
